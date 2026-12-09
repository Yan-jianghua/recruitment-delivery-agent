"""只读审计事件查询接口：GET /api/v1/audit/events。

按安全基线（docs/05）：
- 审计事件只能追加、不能由普通员工修改；
- 审计查询本身受权限控制，仅允许 project_admin 或 auditor 查询本租户事件；
- 支持按 request_id 或 resource_id 追溯完整调用链。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel

from app.auth import get_current_principal
from app.domain.models import Action, Principal, Reason, Role
from app.repository import Repository, get_repository

router = APIRouter()


class AuditEventItem(BaseModel):
    """审计事件响应条目（不含任何密钥、令牌或简历正文）。"""

    id: str
    tenant_id: str
    request_id: str
    trace_id: str
    actor_id: str
    actor_role: str
    resource_type: str
    resource_id: str
    action: str
    decision: str
    reason: str
    policy_version: str
    created_at: str


class AuditEventListResponse(BaseModel):
    items: list[AuditEventItem]


@router.get("/audit/events")
def list_audit_events(
    principal: Annotated[Principal, Depends(get_current_principal)],
    repo: Annotated[Repository, Depends(get_repository)],
    request_id: str | None = Query(default=None, max_length=64),
    resource_id: str | None = Query(default=None, max_length=128),
    limit: int = Query(default=50, ge=1, le=200),
) -> AuditEventListResponse:
    """查询本租户的不可变审计事件（仅管理员与审计员可读）。"""
    if principal.role not in {Role.PROJECT_ADMIN, Role.AUDITOR}:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="audit_events",
            resource_id="*",
            action=Action.READ_AUDIT.value,
            decision="deny",
            reason=Reason.ROLE_DENIED.value,
        )
        repo.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only project_admin or auditor can query audit events",
        )

    events = repo.list_audit_events(
        tenant_id=principal.tenant_id,
        request_id=request_id,
        resource_id=resource_id,
        limit=limit,
    )
    return AuditEventListResponse(
        items=[
            AuditEventItem(
                id=e.id,
                tenant_id=e.tenant_id,
                request_id=e.request_id,
                trace_id=e.trace_id,
                actor_id=e.actor_id,
                actor_role=e.actor_role,
                resource_type=e.resource_type,
                resource_id=e.resource_id,
                action=e.action,
                decision=e.decision,
                reason=e.reason,
                policy_version=e.policy_version,
                created_at=e.created_at,
            )
            for e in events
        ]
    )
