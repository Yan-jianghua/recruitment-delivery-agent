"""B1 企业身份（JWT/OIDC）与模拟只读 ATS 连接器测试（W27 & W28）。"""

import time

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import JwtVerifierConfig, encode_hs256_jwt, get_jwt_config
from app.db.models import CandidateRow, JobOrderRow
from app.main import app

TEST_JWT_CFG = JwtVerifierConfig(
    secret="unit-test-jwt-secret-key",
    issuer="https://idp.rda.local/realms/rda",
    audience="rda-api",
)
ADMIN_HEADERS = {"Authorization": "Bearer test-token-admin"}
EMPLOYEE_A_HEADERS = {"Authorization": "Bearer test-token-a"}


def _make_jwt(
    *,
    sub: str = "user-a",
    tenant_id: str = "tenant-1",
    role: str = "recruiter",
    project_ids: list[str] | None = None,
    iss: str = TEST_JWT_CFG.issuer,
    aud: str = TEST_JWT_CFG.audience,
    exp_offset: int = 300,
    secret: str = TEST_JWT_CFG.secret,
) -> str:
    return encode_hs256_jwt(
        {
            "sub": sub,
            "tenant_id": tenant_id,
            "role": role,
            "project_ids": ["project-1"] if project_ids is None else project_ids,
            "iss": iss,
            "aud": aud,
            "exp": int(time.time()) + exp_offset,
        },
        secret=secret,
    )


def test_b1_jwt_valid_and_rda_007_anti_forgery(db_client: TestClient) -> None:
    """W27：有效 JWT 通过认证，且 RDA-001~007 防伪造规则全部成立。"""
    app.dependency_overrides[get_jwt_config] = lambda: TEST_JWT_CFG
    try:
        token = _make_jwt()
        headers = {"Authorization": f"Bearer {token}"}

        me = db_client.get("/api/v1/me", headers=headers)
        assert me.status_code == 200
        assert me.json() == {
            "user_id": "user-a",
            "tenant_id": "tenant-1",
            "role": "recruiter",
        }

        # RDA-001 允许，RDA-002 跨租户 404，RDA-007 伪造请求头无效
        ok = db_client.get(
            "/api/v1/candidates/cand-1/resume",
            headers={**headers, "X-Tenant-Id": "tenant-2", "X-User-Id": "admin-1"},
            params={"tenant_id": "tenant-2"},
        )
        assert ok.status_code == 200
        assert "小王" in ok.json()["content"]

        cross = db_client.get("/api/v1/candidates/cand-9/resume", headers=headers)
        assert cross.status_code == 404
    finally:
        app.dependency_overrides.pop(get_jwt_config, None)


def test_b1_jwt_rejects_expired_bad_sig_bad_issuer_and_bad_audience(
    db_client: TestClient,
) -> None:
    """W27：过期、签名不对、签发者不对、受众不对的 JWT 全部返回 401。"""
    app.dependency_overrides[get_jwt_config] = lambda: TEST_JWT_CFG
    try:
        bad_tokens = [
            _make_jwt(exp_offset=-10),  # 已过期
            _make_jwt(secret="wrong-secret"),  # 签名不对
            _make_jwt(iss="https://evil.example/realm"),  # 签发者不对
            _make_jwt(aud="other-api"),  # 受众不对
            "not.a.valid.jwt.token",  # 格式非法
        ]
        for tok in bad_tokens:
            resp = db_client.get(
                "/api/v1/me", headers={"Authorization": f"Bearer {tok}"}
            )
            assert resp.status_code == 401
            assert resp.headers["www-authenticate"] == "Bearer"
    finally:
        app.dependency_overrides.pop(get_jwt_config, None)


def test_b1_readonly_ats_connector_idempotent_and_rollback_on_disconnect(
    db_client: TestClient, db_session: Session
) -> None:
    """W28：模拟只读连接器幂等同步不重复；断线时整批回滚不留半成品数据。"""
    # 普通员工无权触发同步
    assert (
        db_client.post(
            "/api/v1/connectors/ats/sync", headers=EMPLOYEE_A_HEADERS, json={}
        ).status_code
        == 403
    )

    # 1. 模拟中途断线（在第 2 条候选人处断开）→ 返回 503 且第 1 条 job_order 也被回滚！
    fail_resp = db_client.post(
        "/api/v1/connectors/ats/sync",
        headers=ADMIN_HEADERS,
        json={"simulate_disconnect_at": 1},
    )
    assert fail_resp.status_code == 503
    half_job = db_session.get(
        JobOrderRow, {"tenant_id": "tenant-1", "id": "ats-job-101"}
    )
    assert half_job is None  # 绝不留半成品数据！

    st_failed = db_client.get("/api/v1/connectors/ats/status", headers=ADMIN_HEADERS)
    assert st_failed.json()["status"] == "failed"
    assert st_failed.json()["retry_count"] == 1

    # 2. 正常同步两次 → 数据完整且不重复
    sync1 = db_client.post(
        "/api/v1/connectors/ats/sync", headers=ADMIN_HEADERS, json={}
    )
    assert sync1.status_code == 200
    assert sync1.json()["source_system"] == "synthetic_ats"
    assert sync1.json()["created"] == 3

    sync2 = db_client.post(
        "/api/v1/connectors/ats/sync", headers=ADMIN_HEADERS, json={}
    )
    assert sync2.status_code == 200
    assert sync2.json()["created"] == 0
    assert sync2.json()["updated"] == 3

    cand_count = db_session.scalar(
        select(func.count())
        .select_from(CandidateRow)
        .where(
            CandidateRow.tenant_id == "tenant-1",
            CandidateRow.job_order_id == "ats-job-101",
        )
    )
    assert cand_count == 2
