"""异步文档导入与任务状态查询接口（W38 / RDA-B0-10）。"""

import uuid
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.documents import get_storage_dir
from app.auth import get_current_principal
from app.db.models import IngestionJobRow
from app.db.session import get_session
from app.domain.models import Principal
from app.services.rag import ensure_admin_can_import
from services.worker.tasks import enqueue_ingestion_job, run_queued_ingestion_job

router = APIRouter()


class AsyncImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=200000)


@router.post("/documents/import-async", status_code=status.HTTP_202_ACCEPTED)
def import_document_async(
    body: AsyncImportRequest,
    background_tasks: BackgroundTasks,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
    storage_dir: Annotated[Path, Depends(get_storage_dir)],
) -> dict[str, Any]:
    """异步受理 TXT 导入：立即返回 202 与 job_id，后台执行分块与向量化。"""
    try:
        ensure_admin_can_import(principal)
    except PermissionError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only project_admin can import documents",
        ) from None

    doc_id = f"doc-{uuid.uuid4().hex[:12]}"
    job = enqueue_ingestion_job(session, principal=principal, document_id=doc_id)
    session.commit()

    def _run_bg() -> None:
        run_queued_ingestion_job(
            session,
            principal=principal,
            job_id=job.id,
            title=body.title,
            raw_bytes=body.content.encode("utf-8"),
            storage_dir=storage_dir,
        )
        session.commit()

    background_tasks.add_task(_run_bg)
    return {
        "job_id": job.id,
        "document_id": job.document_id,
        "status": "queued",
    }


@router.get("/ingestion-jobs/{job_id}")
def get_ingestion_job(
    job_id: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """查询本租户后台导入任务状态（含尝试次数、租约版本和失败原因）。"""
    job = session.get(IngestionJobRow, {"tenant_id": principal.tenant_id, "id": job_id})
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Ingestion job not found"
        )
    return {
        "job_id": job.id,
        "document_id": job.document_id,
        "version_no": job.version_no,
        "status": job.status,
        "lease_owner": job.lease_owner,
        "lease_version": job.lease_version,
        "attempts": job.attempts,
        "error_message": job.error_message,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
    }
