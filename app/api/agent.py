"""招聘交付 Agent 业务网关接口（含 SSE 实时流、检查点查询与断点恢复，W30~W35 & W41）。"""

import json
from collections.abc import Iterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import get_current_principal
from app.db.session import get_session
from app.domain.models import Principal
from services.agent.graph import (
    get_agent_run_detail,
    resume_recruitment_agent,
    run_recruitment_agent,
    stream_recruitment_agent_run,
)

router = APIRouter()


class RunAgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_order_id: str = Field(min_length=1, max_length=64)
    raw_jd: str = Field(min_length=5, max_length=20000)
    max_steps: int = Field(default=8, ge=1, le=20)
    # 供 W34 中断恢复测试模拟在指定节点宕机；正常业务为 None
    simulate_crash_at_node: str | None = Field(default=None, max_length=64)


@router.post("/agent/runs")
def post_agent_run(
    body: RunAgentRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """同步运行招聘交付 Agent，返回筛选、面试包、推荐预览与检查点轨迹。"""
    try:
        detail = run_recruitment_agent(
            session,
            principal=principal,
            job_order_id=body.job_order_id,
            raw_jd=body.raw_jd,
            max_steps=body.max_steps,
            fail_on_node=body.simulate_crash_at_node,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    session.commit()
    return detail


@router.post("/agent/runs/stream")
def post_agent_run_stream(
    body: RunAgentRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> StreamingResponse:
    """SSE 流式运行招聘交付 Agent，供 React 前端实时展示每一步节点状态（W41）。"""
    if body.job_order_id not in principal.project_ids:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not allowed to run agent for this job order",
        )

    def _event_stream() -> Iterator[str]:
        for step in stream_recruitment_agent_run(
            session,
            principal=principal,
            job_order_id=body.job_order_id,
            raw_jd=body.raw_jd,
            max_steps=body.max_steps,
            fail_on_node=body.simulate_crash_at_node,
        ):
            payload = {
                "step_no": step.step_no,
                "node_name": step.node_name,
                "status": step.status,
                "summary": step.summary,
                "data": step.data,
            }
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        session.commit()
        yield "data: [DONE]\n\n"

    return StreamingResponse(_event_stream(), media_type="text/event-stream")


@router.get("/agent/runs/{run_id}")
def get_agent_run(
    run_id: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """查询单次 Agent 运行结果与全部持久化检查点。"""
    try:
        return get_agent_run_detail(
            session, tenant_id=principal.tenant_id, run_id=run_id
        )
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.post("/agent/runs/{run_id}/resume")
def post_resume_agent_run(
    run_id: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """从数据库检查点断点续跑（W34：模拟服务重启后接着跑完剩余节点）。"""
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
    return detail
