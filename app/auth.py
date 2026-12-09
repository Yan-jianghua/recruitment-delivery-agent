"""认证模块：支持 B0 演示令牌与 B1 企业 JWT/OIDC 令牌双模式验证。

安全原则（ADR-02 & W27）：
1. 服务端根据可信令牌确定 user_id、tenant_id、role 与 project_ids；
2. 客户端在查询参数、请求头或请求体中自行提交的身份字段一律忽略（RDA-007）；
3. JWT 强制校验四项：签名（HMAC-SHA256）、签发者（iss）、受众（aud）与过期时间（exp）；
4. 缺少令牌、签名错误、已过期或签发者/受众不匹配时，统一返回 401 与 WWW-Authenticate: Bearer。
"""

import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict

from app.domain.models import Principal, Role

TOKENS_FILE_ENV = "RDA_DEMO_TOKENS_FILE"
JWT_SECRET_ENV = "RDA_JWT_SECRET"
JWT_ISSUER_ENV = "RDA_JWT_ISSUER"
JWT_AUDIENCE_ENV = "RDA_JWT_AUDIENCE"


class TokenIdentity(BaseModel):
    """令牌文件里，一个演示令牌对应的身份。Pydantic 按严格字段校验内容。"""

    model_config = ConfigDict(extra="forbid")

    user_id: str
    tenant_id: str
    role: Role
    project_ids: list[str]


class TokenFile(BaseModel):
    """整个令牌文件的格式：{"tokens": {"<令牌>": {身份}}}。"""

    model_config = ConfigDict(extra="forbid")
    tokens: dict[str, TokenIdentity]


@dataclass(frozen=True)
class JwtVerifierConfig:
    """JWT 验证参数（对应 Keycloak OIDC / 企业 IdP 配置）。"""

    secret: str
    issuer: str = "https://idp.rda.local/realms/rda"
    audience: str = "rda-api"


class JwtVerificationError(Exception):
    """JWT 签名、签发者、受众、过期时间或声明字段校验失败。"""


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def encode_hs256_jwt(payload: dict[str, Any], *, secret: str) -> str:
    """签发标准 HS256 JWT（供 B1 集成测试与本地模拟 IdP 使用）。"""
    header = {"alg": "HS256", "typ": "JWT"}
    header_b64 = _b64url_encode(
        json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    payload_b64 = _b64url_encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(signature)}"


def verify_jwt_token(
    token: str,
    config: JwtVerifierConfig,
    *,
    now_ts: int | None = None,
) -> Principal:
    """严格校验 JWT 的签名、算法、签发者（iss）、受众（aud）与过期时间（exp）。"""
    parts = token.split(".")
    if len(parts) != 3:
        raise JwtVerificationError("Malformed JWT")
    header_b64, payload_b64, sig_b64 = parts

    try:
        header = json.loads(_b64url_decode(header_b64))
        payload = json.loads(_b64url_decode(payload_b64))
        provided_sig = _b64url_decode(sig_b64)
    except Exception as exc:
        raise JwtVerificationError("Invalid JWT encoding") from exc

    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise JwtVerificationError("Unsupported JWT algorithm")
    if not isinstance(payload, dict):
        raise JwtVerificationError("Invalid JWT claims")

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_sig = hmac.new(
        config.secret.encode("utf-8"), signing_input, hashlib.sha256
    ).digest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise JwtVerificationError("Invalid JWT signature")

    if payload.get("iss") != config.issuer:
        raise JwtVerificationError("Invalid JWT issuer")

    aud = payload.get("aud")
    valid_aud = aud == config.audience or (
        isinstance(aud, list) and config.audience in aud
    )
    if not valid_aud:
        raise JwtVerificationError("Invalid JWT audience")

    exp = payload.get("exp")
    current_time = int(time.time()) if now_ts is None else now_ts
    if not isinstance(exp, int | float) or current_time >= int(exp):
        raise JwtVerificationError("JWT expired")

    sub = payload.get("sub")
    tenant_id = payload.get("tenant_id")
    role_raw = payload.get("role")
    project_ids_raw = payload.get("project_ids", [])

    if (
        not isinstance(sub, str)
        or not sub
        or not isinstance(tenant_id, str)
        or not tenant_id
        or not isinstance(role_raw, str)
        or not isinstance(project_ids_raw, list)
        or not all(isinstance(p, str) for p in project_ids_raw)
    ):
        raise JwtVerificationError("Missing required identity claims in JWT")

    try:
        role = Role(role_raw)
    except ValueError as exc:
        raise JwtVerificationError("Invalid role claim in JWT") from exc

    return Principal(
        user_id=sub,
        tenant_id=tenant_id,
        role=role,
        project_ids=frozenset(project_ids_raw),
    )


def load_token_table(path: Path) -> dict[str, Principal]:
    """读取演示令牌文件并校验格式，转换成"令牌 -> 身份"对照表。"""
    token_file = TokenFile.model_validate_json(path.read_text(encoding="utf-8"))
    table: dict[str, Principal] = {}
    for token, identity in token_file.tokens.items():
        table[token] = Principal(
            user_id=identity.user_id,
            tenant_id=identity.tenant_id,
            role=identity.role,
            project_ids=frozenset(identity.project_ids),
        )
    return table


def get_token_table() -> dict[str, Principal]:
    path = os.environ.get(TOKENS_FILE_ENV)
    if not path:
        return {}
    return load_token_table(Path(path))


def get_jwt_config() -> JwtVerifierConfig | None:
    """读取 JWT 验证配置；未配置 RDA_JWT_SECRET 时返回 None（不开启 HS256 JWT）。"""
    secret = os.environ.get(JWT_SECRET_ENV, "").strip()
    if not secret:
        return None
    return JwtVerifierConfig(
        secret=secret,
        issuer=os.environ.get(JWT_ISSUER_ENV, "https://idp.rda.local/realms/rda"),
        audience=os.environ.get(JWT_AUDIENCE_ENV, "rda-api"),
    )


bearer_scheme = HTTPBearer()


def get_current_principal(
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(bearer_scheme)],
    token_table: Annotated[dict[str, Principal], Depends(get_token_table)],
    jwt_config: Annotated[JwtVerifierConfig | None, Depends(get_jwt_config)],
) -> Principal:
    """认证依赖：优先匹配演示令牌表，若未命中且启用了 JWT 配置则校验 JWT。"""
    raw_token = credentials.credentials
    principal = token_table.get(raw_token)
    if principal is not None:
        return principal

    if jwt_config is not None:
        try:
            return verify_jwt_token(raw_token, jwt_config)
        except JwtVerificationError:
            pass

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )
