"""招聘交付 Agent 独立微服务 FastAPI 入口（Port 8004，W30）。"""

import json
import os
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.db.session import get_session
from app.domain.models import Principal, Role
from app.observability import RequestIdMiddleware
from services.agent.graph import (
    get_agent_run_detail,
    resume_recruitment_agent,
    run_recruitment_agent,
)

app = FastAPI(
    title="RDA Agent Service",
    version="1.0.0",
    description="LangGraph 风格招聘交付 Agent 独立微服务（状态图、检查点持久化、MCP 工具调用）",
)
app.add_middleware(RequestIdMiddleware, service_name="rda-agent")


def extract_principal(
    x_internal_token: Annotated[str | None, Header()] = None,
    x_principal_user_id: Annotated[str | None, Header()] = None,
    x_principal_tenant_id: Annotated[str | None, Header()] = None,
    x_principal_role: Annotated[str | None, Header()] = None,
    x_principal_projects: Annotated[str | None, Header()] = None,
) -> Principal:
    expected = os.environ.get(
        "RDA_INTERNAL_SERVICE_TOKEN", "dev-internal-service-token"
    )
    if not x_internal_token or x_internal_token.strip() != expected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid internal service token",
        )
    if not x_principal_user_id or not x_principal_tenant_id or not x_principal_role:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing principal headers",
        )
    return Principal(
        user_id=x_principal_user_id.strip(),
        tenant_id=x_principal_tenant_id.strip(),
        role=Role(x_principal_role.strip()),
        project_ids=frozenset(
            p.strip() for p in (x_principal_projects or "").split(",") if p.strip()
        ),
    )


class AgentRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_order_id: str = Field(min_length=1, max_length=64)
    raw_jd: str = Field(min_length=5, max_length=20000)
    max_steps: int = Field(default=8, ge=1, le=20)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "agent"}


@app.post("/internal/agent/runs")
def start_run(
    body: AgentRunRequest,
    principal: Annotated[Principal, Depends(extract_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    try:
        detail = run_recruitment_agent(
            session,
            principal=principal,
            job_order_id=body.job_order_id,
            raw_jd=body.raw_jd,
            max_steps=body.max_steps,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    session.commit()
    return detail


@app.get("/internal/agent/runs/{run_id}")
def read_run(
    run_id: str,
    principal: Annotated[Principal, Depends(extract_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    try:
        return get_agent_run_detail(
            session, tenant_id=principal.tenant_id, run_id=run_id
        )
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@app.post("/internal/agent/runs/{run_id}/resume")
def resume_run(
    run_id: str,
    principal: Annotated[Principal, Depends(extract_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    try:
        detail = resume_recruitment_agent(session, principal=principal, run_id=run_id)
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    session.commit()
    return json.loads(json.dumps(detail, ensure_ascii=False))
