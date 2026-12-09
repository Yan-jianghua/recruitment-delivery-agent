"""职位需求结构化解析接口（HR-01 / W16 & W17）。

- POST /api/v1/jobs/{job_order_id}/parse：解析甲方 JD、保存结构化职位画像并写审计；
- GET  /api/v1/jobs/{job_order_id}/requirements：查询本租户、本人参与项目的最新职位画像。
"""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import get_current_principal
from app.db.models import JobOrderRow, JobRequirementRow
from app.db.repository import SqlRepository
from app.db.session import get_session
from app.domain.models import Principal, Reason
from app.services.job_parser import (
    ParsedJobSchema,
    RunnableJobParseChain,
    save_parsed_job_requirement,
)

router = APIRouter()


class ParseJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    raw_jd: str = Field(min_length=5, max_length=20000)


class JobRequirementResponse(BaseModel):
    requirement_id: str
    job_order_id: str
    version: int
    client_confirmed: bool
    parsed: ParsedJobSchema
    created_at: str


def _row_to_response(row: JobRequirementRow) -> JobRequirementResponse:
    return JobRequirementResponse(
        requirement_id=row.id,
        job_order_id=row.job_order_id,
        version=row.version,
        client_confirmed=row.client_confirmed,
        parsed=ParsedJobSchema(
            title=row.title,
            must_have_skills=json.loads(row.must_have_skills_json),
            nice_to_have_skills=json.loads(row.nice_to_have_skills_json),
            min_years=row.min_years,
            education=row.education,
            location=row.location,
            salary_range=row.salary_range,
            shift_info=row.shift_info,
            language_req=row.language_req,
            certifications=json.loads(row.certifications_json),
            forbidden_conditions=json.loads(row.forbidden_conditions_json),
            pending_confirmation=json.loads(row.pending_confirmation_json),
            field_sources=json.loads(row.field_sources_json),
            injection_detected=False,
        ),
        created_at=row.created_at,
    )


@router.post("/jobs/{job_order_id}/parse")
def parse_job_order(
    job_order_id: str,
    body: ParseJobRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> JobRequirementResponse:
    """解析职位 JD 并保存结构化结果（跨租户返回 404，跨项目返回 403）。"""
    repo = SqlRepository(session)
    job_order = session.get(
        JobOrderRow, {"tenant_id": principal.tenant_id, "id": job_order_id}
    )
    if job_order is None:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="job_order",
            resource_id=job_order_id,
            action="parse_job",
            decision="deny",
            reason=Reason.NOT_FOUND.value,
        )
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Job order not found"
        )

    if job_order_id not in principal.project_ids:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="job_order",
            resource_id=job_order_id,
            action="parse_job",
            decision="deny",
            reason=Reason.PROJECT_MISMATCH.value,
        )
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not allowed to access this job order",
        )

    chain = RunnableJobParseChain()
    parsed = chain.invoke(body.raw_jd)
    row = save_parsed_job_requirement(
        session,
        tenant_id=principal.tenant_id,
        job_order_id=job_order_id,
        raw_jd=body.raw_jd,
        parsed=parsed,
    )
    repo.write_audit_event(
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        actor_role=principal.role.value,
        resource_type="job_requirement",
        resource_id=row.id,
        action="parse_job",
        decision="allow",
        reason=(
            Reason.PROMPT_INJECTION_BLOCKED.value
            if parsed.injection_detected
            else Reason.ALLOWED.value
        ),
        detail={
            "job_order_id": job_order_id,
            "version": row.version,
            "injection_detected": parsed.injection_detected,
        },
    )
    session.commit()
    resp = _row_to_response(row)
    resp.parsed = parsed
    return resp


@router.get("/jobs/{job_order_id}/requirements")
def get_job_requirements(
    job_order_id: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> JobRequirementResponse:
    """获取本租户指定职位订单的最新结构化要求。"""
    job_order = session.get(
        JobOrderRow, {"tenant_id": principal.tenant_id, "id": job_order_id}
    )
    if job_order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Job order not found"
        )
    if job_order_id not in principal.project_ids:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not allowed to access this job order",
        )
    stmt = (
        select(JobRequirementRow)
        .where(
            JobRequirementRow.tenant_id == principal.tenant_id,
            JobRequirementRow.job_order_id == job_order_id,
        )
        .order_by(JobRequirementRow.version.desc())
        .limit(1)
    )
    row = session.scalars(stmt).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Job requirement not parsed"
        )
    return _row_to_response(row)
