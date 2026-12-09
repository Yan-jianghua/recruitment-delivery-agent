"""B3 受控写入预览、人工审批、执行核验与补偿回滚接口（W36~W37）。"""

import json
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import get_current_principal
from app.db.models import ApprovalRequestRow, ShortlistEntryRow
from app.db.session import get_session
from app.domain.models import Principal
from app.services.approvals import (
    ApprovalStateError,
    IdempotencyConflictError,
    compensate_approved_write,
    create_write_preview,
    decide_and_execute_approval,
)

router = APIRouter()


class ApprovalPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(min_length=3, max_length=128)
    action_type: Literal[
        "add_to_shortlist", "create_follow_up_task", "send_recommendation_preview"
    ] = "add_to_shortlist"
    job_order_id: str = Field(min_length=1, max_length=64)
    candidate_id: str = Field(min_length=1, max_length=64)
    object_version: int = Field(default=1, ge=1)
    summary: str = Field(min_length=1, max_length=2000)
    citations: list[dict[str, Any]] = Field(default_factory=list)


class ApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]
    comment: str = Field(default="", max_length=500)


class CompensationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="Rollback requested", min_length=1, max_length=500)


@router.post("/approvals/preview")
def post_approval_preview(
    body: ApprovalPreviewRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """生成带幂等键的受控写入预览单，不修改目标业务表或外部系统。"""
    try:
        res = create_write_preview(
            session,
            principal=principal,
            idempotency_key=body.idempotency_key,
            action_type=body.action_type,
            job_order_id=body.job_order_id,
            candidate_id=body.candidate_id,
            object_version=body.object_version,
            summary=body.summary,
            citations=body.citations,
        )
    except PermissionError as exc:
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except IdempotencyConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    session.commit()
    return res


@router.get("/approvals")
def list_approvals(
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """查询本租户全部受控写入审批单。"""
    rows = session.scalars(
        select(ApprovalRequestRow)
        .where(ApprovalRequestRow.tenant_id == principal.tenant_id)
        .order_by(ApprovalRequestRow.created_at.desc())
        .limit(100)
    ).all()
    return {
        "items": [
            {
                "approval_id": r.id,
                "idempotency_key": r.idempotency_key,
                "action_type": r.action_type,
                "target_resource_id": r.target_resource_id,
                "status": r.status,
                "requested_by": r.requested_by,
                "approved_by": r.approved_by,
                "preview": json.loads(r.preview_json),
                "execution_result": (
                    json.loads(r.execution_result_json)
                    if r.execution_result_json
                    else None
                ),
                "compensation_result": (
                    json.loads(r.compensation_result_json)
                    if r.compensation_result_json
                    else None
                ),
                "created_at": r.created_at,
                "updated_at": r.updated_at,
            }
            for r in rows
        ]
    }


@router.post("/approvals/{approval_id}/decision")
def post_approval_decision(
    approval_id: str,
    body: ApprovalDecisionRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """审批人批准或拒绝；批准后自动执行并读回验证。"""
    try:
        res = decide_and_execute_approval(
            session,
            principal=principal,
            approval_id=approval_id,
            decision=body.decision,
            comment=body.comment,
        )
    except PermissionError as exc:
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except ApprovalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    session.commit()
    return res


@router.post("/approvals/{approval_id}/compensate")
def post_approval_compensate(
    approval_id: str,
    body: CompensationRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """幂等补偿/回滚已执行的受控写入。"""
    try:
        res = compensate_approved_write(
            session,
            principal=principal,
            approval_id=approval_id,
            reason_text=body.reason,
        )
    except PermissionError as exc:
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except ApprovalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    session.commit()
    return res


@router.get("/shortlist")
def list_shortlist(
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """查询本租户、本人参与项目下的推荐名单（用于核验执行与补偿回滚结果）。"""
    rows = session.scalars(
        select(ShortlistEntryRow)
        .where(
            ShortlistEntryRow.tenant_id == principal.tenant_id,
            ShortlistEntryRow.job_order_id.in_(list(principal.project_ids)),
        )
        .order_by(ShortlistEntryRow.created_at.desc())
    ).all()
    return {
        "items": [
            {
                "id": r.id,
                "job_order_id": r.job_order_id,
                "candidate_id": r.candidate_id,
                "approval_id": r.approval_id,
                "status": r.status,
                "recommendation_summary": r.recommendation_summary,
                "citations": json.loads(r.citations_json),
                "created_by": r.created_by,
                "created_at": r.created_at,
                "updated_at": r.updated_at,
            }
            for r in rows
        ]
    }
