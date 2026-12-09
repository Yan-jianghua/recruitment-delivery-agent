"""MCP 工具微服务 FastAPI 入口（Port 8003，W32）。

支持标准 JSON-RPC 2.0 MCP 接口（POST /mcp：tools/list、tools/call）以及 REST 入口。
没有服务端注入身份或内部令牌的调用一律返回 401。
"""

import os
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.db.session import get_session
from app.domain.models import Principal, Role
from app.observability import RequestIdMiddleware
from services.mcp_tools.registry import ToolDeniedError, invoke_mcp_tool, list_mcp_tools

app = FastAPI(
    title="RDA MCP Tools Server",
    version="1.0.0",
    description="遵循 MCP 协议的受控工具服务（T0/T1/T2/T3 分级、权限复验与审计）",
)
app.add_middleware(RequestIdMiddleware, service_name="rda-mcp-tools")


def extract_propagated_principal(
    x_internal_token: Annotated[str | None, Header()] = None,
    x_principal_user_id: Annotated[str | None, Header()] = None,
    x_principal_tenant_id: Annotated[str | None, Header()] = None,
    x_principal_role: Annotated[str | None, Header()] = None,
    x_principal_projects: Annotated[str | None, Header()] = None,
) -> Principal:
    """校验内部服务令牌与透传的服务端主体上下文；无身份的 MCP 调用返回 401。"""
    expected = os.environ.get(
        "RDA_INTERNAL_SERVICE_TOKEN", "dev-internal-service-token"
    )
    if not x_internal_token or x_internal_token.strip() != expected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid internal service token",
        )
    if not x_principal_user_id or not x_principal_tenant_id or not x_principal_role:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authenticated principal identity headers",
        )
    try:
        role = Role(x_principal_role.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid principal role header",
        ) from exc

    projects = frozenset(
        p.strip() for p in (x_principal_projects or "").split(",") if p.strip()
    )
    return Principal(
        user_id=x_principal_user_id.strip(),
        tenant_id=x_principal_tenant_id.strip(),
        role=role,
        project_ids=projects,
    )


class JsonRpcRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jsonrpc: str = "2.0"
    id: str | int = 1
    method: str
    params: dict[str, Any] = {}


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "mcp_tools"}


@app.get("/mcp/tools")
def rest_list_tools(
    _: Annotated[Principal, Depends(extract_propagated_principal)],
) -> dict[str, Any]:
    return {"tools": list_mcp_tools()}


@app.post("/mcp")
def jsonrpc_mcp(
    body: JsonRpcRequest,
    principal: Annotated[Principal, Depends(extract_propagated_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """MCP JSON-RPC 2.0 入口：支持 tools/list 与 tools/call。"""
    if body.method == "tools/list":
        return {"jsonrpc": "2.0", "id": body.id, "result": {"tools": list_mcp_tools()}}

    if body.method == "tools/call":
        tool_name = str(body.params.get("name", ""))
        arguments = body.params.get("arguments", {})
        if not isinstance(arguments, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="arguments must be an object",
            )
        try:
            output = invoke_mcp_tool(
                session,
                principal=principal,
                tool_name=tool_name,
                arguments=arguments,
            )
            session.commit()
            return {"jsonrpc": "2.0", "id": body.id, "result": output}
        except ToolDeniedError as exc:
            session.commit()
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"reason": exc.reason.value, "message": str(exc)},
            ) from exc

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"Unsupported MCP method: {body.method}",
    )
