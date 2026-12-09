"""异步文档导入与租约防覆盖任务处理器（W38 / RDA-B0-10）。

设计要点：
1. 导入接口先登记 ingestion_jobs（status='queued'）并立刻返回 job_id；
2. Worker 抢占租约并递增 lease_version，执行 parsing → indexing → ready | failed；
3. 旧 Worker 若带过期 lease_version 试图回写状态，直接拒绝（StaleLeaseError），
   防止崩溃重启后的旧任务覆盖新任务结果（RDA-B0-10 / 场景 8）。
"""

import uuid
from pathlib import Path

from sqlalchemy.orm import Session

from app.db.models import DocumentRow, IngestionJobRow
from app.domain.models import Principal
from app.observability import get_structured_logger, utc_now_iso
from app.services.rag import import_txt_document

logger = get_structured_logger("rda-worker")


class StaleLeaseError(Exception):
    """过期租约的旧 Worker 试图覆盖已由新 Worker 接管的任务状态。"""


def enqueue_ingestion_job(
    session: Session,
    *,
    principal: Principal,
    document_id: str,
    version_no: int = 1,
) -> IngestionJobRow:
    """登记异步导入任务，状态为 queued。"""
    now = utc_now_iso()
    job = IngestionJobRow(
        tenant_id=principal.tenant_id,
        id=f"job-{uuid.uuid4().hex[:12]}",
        document_id=document_id,
        version_no=version_no,
        status="queued",
        lease_owner="unassigned",
        lease_version=1,
        attempts=0,
        error_message=None,
        created_at=now,
        updated_at=now,
    )
    session.add(job)
    session.flush()
    return job


def acquire_job_lease(
    session: Session,
    *,
    tenant_id: str,
    job_id: str,
    worker_id: str,
) -> int:
    """Worker 抢占或接管中断任务的租约，递增 lease_version 与 attempts。"""
    job = session.get(IngestionJobRow, {"tenant_id": tenant_id, "id": job_id})
    if job is None:
        raise LookupError("Ingestion job not found")
    if job.status in {"ready", "cancelled"}:
        raise ValueError(f"Job already in terminal state '{job.status}'")

    job.lease_owner = worker_id
    job.lease_version += 1
    job.attempts += 1
    job.status = "received"
    job.updated_at = utc_now_iso()
    session.flush()
    return job.lease_version


def complete_job_with_lease_guard(
    session: Session,
    *,
    tenant_id: str,
    job_id: str,
    expected_lease_version: int,
    new_status: str,
    error_message: str | None = None,
) -> IngestionJobRow:
    """按租约版本校验更新任务状态；旧租约提交直接拒绝，防止覆盖新 Worker 结果。"""
    job = session.get(IngestionJobRow, {"tenant_id": tenant_id, "id": job_id})
    if job is None:
        raise LookupError("Ingestion job not found")
    if job.lease_version != expected_lease_version:
        raise StaleLeaseError(
            f"Stale worker lease {expected_lease_version} != current {job.lease_version}"
        )
    job.status = new_status
    job.error_message = error_message
    job.updated_at = utc_now_iso()
    session.flush()
    return job


def run_queued_ingestion_job(
    session: Session,
    *,
    principal: Principal,
    job_id: str,
    title: str,
    raw_bytes: bytes,
    storage_dir: Path,
    worker_id: str = "worker-local-1",
) -> IngestionJobRow:
    """执行已排队的导入任务，并将结果写回 ingestion_jobs。"""
    job = session.get(IngestionJobRow, {"tenant_id": principal.tenant_id, "id": job_id})
    if job is None:
        raise LookupError("Ingestion job not found")

    lease_ver = acquire_job_lease(
        session,
        tenant_id=principal.tenant_id,
        job_id=job_id,
        worker_id=worker_id,
    )
    try:
        doc, ver, _ = import_txt_document(
            session,
            principal=principal,
            title=title,
            raw_bytes=raw_bytes,
            storage_dir=storage_dir,
            document_id=job.document_id,
        )
        job.document_id = doc.id
        job.version_no = ver.version_no
        complete_job_with_lease_guard(
            session,
            tenant_id=principal.tenant_id,
            job_id=job_id,
            expected_lease_version=lease_ver,
            new_status="ready",
        )
        logger.info(
            "ingestion_job_completed",
            extra={
                "extra_fields": {
                    "job_id": job_id,
                    "document_id": doc.id,
                    "worker_id": worker_id,
                }
            },
        )
    except Exception as exc:  # noqa: BLE001 - 后台任务边界：将任意导入失败记录到任务状态机
        complete_job_with_lease_guard(
            session,
            tenant_id=principal.tenant_id,
            job_id=job_id,
            expected_lease_version=lease_ver,
            new_status="failed",
            error_message=str(exc),
        )
        doc_row = session.get(
            DocumentRow, {"tenant_id": principal.tenant_id, "id": job.document_id}
        )
        if doc_row is not None:
            doc_row.status = "failed"
            doc_row.updated_at = utc_now_iso()
        session.flush()
    return job
