"""候选人相关接口：查看简历、幂等提交同意书（RDA-008）、撤回同意、上传简历版本。

接口自己不做权限例外：
- 先由服务端认证确定当前主体（不信任客户端提交的 tenant_id / user_id）；
- 再由门卫 check_resume_access 判断权限；
- 每次放行或拒绝都写入不可变审计事件（不记录简历正文或令牌）。
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from app.auth import get_current_principal
from app.db.repository import ConsentConflictError
from app.domain.models import POLICY_VERSION, Action, Principal, Reason
from app.domain.policy import check_resume_access
from app.repository import Repository, get_repository

router = APIRouter()


class ResumeResponse(BaseModel):
    """查看简历的响应：只返回授权字段，不暴露内部项目、同意书或授权明细。"""

    candidate_id: str
    content: str


class ConsentCreateRequest(BaseModel):
    """提交候选人同意书请求（RDA-008）。禁止额外字段。"""

    model_config = ConfigDict(extra="forbid")

    purpose: Literal["resume_review"] = "resume_review"
    scope: Literal["tenant"] = "tenant"
    version: int = Field(ge=1)


class ConsentResponse(BaseModel):
    """同意书响应。"""

    consent_id: str
    candidate_id: str
    purpose: str
    scope: str
    status: str
    version: int
    idempotent_replay: bool = False


class ResumeCreateRequest(BaseModel):
    """新增简历版本请求，带内容哈希去重。"""

    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=50000)
    source: Literal["upload", "job_board"] = "upload"


class ResumeVersionResponse(BaseModel):
    """简历版本响应（不返回无关租户信息）。"""

    resume_id: str
    candidate_id: str
    version_no: int
    content_hash: str
    deduplicated: bool


def candidate_not_found() -> HTTPException:
    """查无此人的 404。别家公司候选人与不存在的候选人使用完全一致的响应。"""
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="Candidate not found"
    )


@router.get("/candidates/{candidate_id}/resume")
def read_resume(
    candidate_id: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    repo: Annotated[Repository, Depends(get_repository)],
) -> ResumeResponse:
    """查看候选人简历的正文。身份只认服务端令牌/JWT，每次访问均留审计。"""
    candidate = repo.get_candidate(principal.tenant_id, candidate_id)
    if candidate is None:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="candidate",
            resource_id=candidate_id,
            action=Action.READ_RESUME.value,
            decision="deny",
            reason=Reason.NOT_FOUND.value,
            policy_version=POLICY_VERSION,
        )
        repo.commit()
        raise candidate_not_found()

    decision = check_resume_access(
        principal,
        candidate,
        repo.get_consent(principal.tenant_id, candidate_id),
        repo.list_acl_entries(principal.tenant_id, candidate_id),
    )
    if decision.reason == Reason.NOT_FOUND:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="candidate",
            resource_id=candidate_id,
            action=Action.READ_RESUME.value,
            decision="deny",
            reason=decision.reason.value,
            policy_version=POLICY_VERSION,
        )
        repo.commit()
        raise candidate_not_found()

    if not decision.allowed:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="candidate",
            resource_id=candidate_id,
            action=Action.READ_RESUME.value,
            decision="deny",
            reason=decision.reason.value,
            policy_version=POLICY_VERSION,
        )
        repo.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not allowed to read this resume",
        )

    resume = repo.get_resume(principal.tenant_id, candidate_id)
    if resume is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Resume not found"
        )

    repo.write_audit_event(
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        actor_role=principal.role.value,
        resource_type="candidate",
        resource_id=candidate_id,
        action=Action.READ_RESUME.value,
        decision="allow",
        reason=Reason.ALLOWED.value,
        policy_version=POLICY_VERSION,
        detail={"resume_version_no": resume.version_no},
    )
    repo.commit()
    return ResumeResponse(candidate_id=candidate_id, content=resume.content)


@router.post("/candidates/{candidate_id}/consents")
def submit_consent(
    candidate_id: str,
    body: ConsentCreateRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    repo: Annotated[Repository, Depends(get_repository)],
) -> ConsentResponse:
    """幂等提交候选人同意书（RDA-008）：重复提交同一版本返回首次结果。"""
    candidate = repo.get_candidate(principal.tenant_id, candidate_id)
    if candidate is None:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="candidate",
            resource_id=candidate_id,
            action=Action.MANAGE_CONSENT.value,
            decision="deny",
            reason=Reason.NOT_FOUND.value,
        )
        repo.commit()
        raise candidate_not_found()

    if candidate.project_id not in principal.project_ids:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="candidate",
            resource_id=candidate_id,
            action=Action.MANAGE_CONSENT.value,
            decision="deny",
            reason=Reason.PROJECT_MISMATCH.value,
        )
        repo.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not allowed to manage consent for this candidate",
        )

    try:
        record, created = repo.create_or_get_consent(
            tenant_id=principal.tenant_id,
            candidate_id=candidate_id,
            purpose=body.purpose,
            scope=body.scope,
            version=body.version,
        )
    except ConsentConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    repo.write_audit_event(
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        actor_role=principal.role.value,
        resource_type="consent_record",
        resource_id=record.consent_id or f"{candidate_id}:v{record.version}",
        action=Action.MANAGE_CONSENT.value,
        decision="allow",
        reason=Reason.ALLOWED.value,
        detail={"version": record.version, "created": created},
    )
    repo.commit()
    return ConsentResponse(
        consent_id=record.consent_id,
        candidate_id=record.candidate_id,
        purpose=record.purpose,
        scope=record.scope,
        status=record.status.value,
        version=record.version,
        idempotent_replay=not created,
    )


@router.post("/candidates/{candidate_id}/consents/withdraw")
def withdraw_consent(
    candidate_id: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    repo: Annotated[Repository, Depends(get_repository)],
) -> ConsentResponse:
    """撤回候选人同意书：立即阻断后续简历查看、证据检索与历史引用。"""
    candidate = repo.get_candidate(principal.tenant_id, candidate_id)
    if candidate is None:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="candidate",
            resource_id=candidate_id,
            action=Action.MANAGE_CONSENT.value,
            decision="deny",
            reason=Reason.NOT_FOUND.value,
        )
        repo.commit()
        raise candidate_not_found()

    if candidate.project_id not in principal.project_ids:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="candidate",
            resource_id=candidate_id,
            action=Action.MANAGE_CONSENT.value,
            decision="deny",
            reason=Reason.PROJECT_MISMATCH.value,
        )
        repo.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not allowed to manage consent for this candidate",
        )

    record = repo.withdraw_consent(
        tenant_id=principal.tenant_id,
        candidate_id=candidate_id,
    )
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Consent record not found"
        )

    repo.write_audit_event(
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        actor_role=principal.role.value,
        resource_type="consent_record",
        resource_id=record.consent_id or f"{candidate_id}:v{record.version}",
        action="withdraw_consent",
        decision="allow",
        reason=Reason.ALLOWED.value,
        detail={"version": record.version, "new_status": record.status.value},
    )
    repo.commit()
    return ConsentResponse(
        consent_id=record.consent_id,
        candidate_id=record.candidate_id,
        purpose=record.purpose,
        scope=record.scope,
        status=record.status.value,
        version=record.version,
        idempotent_replay=False,
    )


@router.post("/candidates/{candidate_id}/resumes")
def upload_resume_version(
    candidate_id: str,
    body: ResumeCreateRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    repo: Annotated[Repository, Depends(get_repository)],
) -> ResumeVersionResponse:
    """上传候选人简历新版本（SHA-256 指纹去重，仅同租户同项目成员可上传）。"""
    candidate = repo.get_candidate(principal.tenant_id, candidate_id)
    if candidate is None:
        raise candidate_not_found()
    if candidate.project_id not in principal.project_ids:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not allowed to update resume for this candidate",
        )

    resume, created = repo.add_resume_version(
        tenant_id=principal.tenant_id,
        candidate_id=candidate_id,
        content=body.content,
        source=body.source,
    )
    repo.write_audit_event(
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        actor_role=principal.role.value,
        resource_type="resume_version",
        resource_id=resume.resume_id or f"{candidate_id}:v{resume.version_no}",
        action="upload_resume",
        decision="allow",
        reason=Reason.ALLOWED.value,
        detail={"version_no": resume.version_no, "deduplicated": not created},
    )
    repo.commit()
    return ResumeVersionResponse(
        resume_id=resume.resume_id,
        candidate_id=resume.candidate_id,
        version_no=resume.version_no,
        content_hash=resume.content_hash,
        deduplicated=not created,
    )
