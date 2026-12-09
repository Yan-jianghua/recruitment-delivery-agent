"""权限治理 RAG 接口（B0 核心路径：导入、授权/撤权、混合检索、引用复验、带引用问答与候选人证据）。

接口契约严格遵循 docs/02_B0技术设计.md 与 docs/01_B0需求与验收.md：
- POST   /api/v1/documents/import           管理员导入 UTF-8 TXT 文档（员工返回 403）
- POST   /api/v1/documents/{doc_id}/acl     管理员授予同租户员工阅读权限
- DELETE /api/v1/documents/{doc_id}/acl/{subject_id} 撤销阅读权限（立即失效）
- POST   /api/v1/search                     先授权后检索（严格校验 query/top_k，拒绝额外字段）
- GET    /api/v1/citations/{chunk_id}       打开引用并重新校验权限与 span_hash
- POST   /api/v1/qa                         带引用校验与无依据拒答的 RAG 问答
- POST   /api/v1/candidates/{candidate_id}/index-resume  将候选人简历建索引
- POST   /api/v1/jobs/{job_order_id}/candidate-evidence  检索授权候选人证据（撤回同意立即失效）
"""

from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.orm import Session

from app.auth import get_current_principal
from app.db.session import get_session
from app.domain.models import Action, Principal, Reason
from app.services.rag import (
    AuthorizedRetriever,
    ImportTooLargeError,
    ImportValidationError,
    IndexingFailedError,
    answer_with_citations,
    audit_rag_action,
    ensure_admin_can_import,
    grant_document_read_acl,
    import_txt_document,
    index_candidate_resume_for_evidence,
    list_authorized_candidate_evidence_chunks,
    open_verified_citation,
    revoke_document_read_acl,
)
from services.retrieval.engine import hybrid_search_authorized_chunks

router = APIRouter()

# 默认私有存储目录（可在测试中通过依赖覆盖为 tmp_path）
DEFAULT_STORAGE_DIR = Path("data/private_storage")


def get_storage_dir() -> Path:
    return DEFAULT_STORAGE_DIR


class SearchRequest(BaseModel):
    """docs/02 检索接口严格输入约定：只接受 query 与 top_k，拒绝额外字段。"""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=10, ge=1, le=20)

    @field_validator("query")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 2000:
            raise ValueError("query must be 1 to 2000 non-whitespace characters")
        return cleaned


class DocumentImportJsonRequest(BaseModel):
    """JSON 形式导入 TXT 文档请求体。"""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    content: str
    classification: Literal["internal", "confidential", "restricted"] = "internal"
    source_system: str = Field(default="synthetic_upload", min_length=1, max_length=64)


class GrantAclRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_id: str = Field(min_length=1, max_length=64)


class QaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=3, ge=1, le=10)


class CandidateEvidenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=20)


@router.post("/documents/import")
async def import_document(
    request: Request,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
    storage_dir: Annotated[Path, Depends(get_storage_dir)],
) -> dict[str, Any]:
    """管理员导入 UTF-8 TXT 文档（支持 text/plain 原始字节或 application/json）。"""
    try:
        ensure_admin_can_import(principal)
    except PermissionError:
        audit_rag_action(
            session,
            principal=principal,
            resource_type="document",
            resource_id="new",
            action=Action.IMPORT_DOCUMENT,
            decision="deny",
            reason=Reason.ROLE_DENIED.value,
        )
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only project_admin can import documents",
        ) from None

    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        raw_body = await request.body()
        try:
            payload = DocumentImportJsonRequest.model_validate_json(raw_body)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Invalid import payload",
            ) from exc
        title = payload.title
        raw_bytes = payload.content.encode("utf-8")
        classification = payload.classification
        source_system = payload.source_system
    else:
        raw_bytes = await request.body()
        title = (
            request.headers.get("X-Document-Title", "导入文档").strip() or "导入文档"
        )
        classification = "internal"
        source_system = "synthetic_upload"

    try:
        doc, ver, deduplicated = import_txt_document(
            session,
            principal=principal,
            title=title,
            raw_bytes=raw_bytes,
            storage_dir=storage_dir,
            source_system=source_system,
            classification=classification,
        )
    except ImportTooLargeError as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)
        ) from exc
    except ImportValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    except IndexingFailedError as exc:
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc

    audit_rag_action(
        session,
        principal=principal,
        resource_type="document",
        resource_id=doc.id,
        action=Action.IMPORT_DOCUMENT,
        decision="allow",
        reason=Reason.ALLOWED.value,
        detail={"version_no": ver.version_no, "deduplicated": deduplicated},
    )
    session.commit()
    return {
        "document_id": doc.id,
        "title": doc.title,
        "status": doc.status,
        "version_id": ver.id,
        "version_no": ver.version_no,
        "content_hash": ver.content_hash,
        "line_count": ver.line_count,
        "deduplicated": deduplicated,
    }


@router.post("/documents/{document_id}/acl")
def grant_document_acl(
    document_id: str,
    body: GrantAclRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """管理员为同租户员工授予文档阅读权。"""
    try:
        ensure_admin_can_import(principal)
    except PermissionError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only project_admin can manage document ACL",
        ) from None

    try:
        acl = grant_document_read_acl(
            session,
            tenant_id=principal.tenant_id,
            document_id=document_id,
            subject_id=body.subject_id,
        )
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc

    audit_rag_action(
        session,
        principal=principal,
        resource_type="document_acl",
        resource_id=f"{document_id}:{body.subject_id}",
        action=Action.READ_DOCUMENT,
        decision="allow",
        reason=Reason.ALLOWED.value,
        detail={"acl_version": acl.version, "acl_status": acl.status},
    )
    session.commit()
    return {
        "document_id": acl.document_id,
        "subject_id": acl.subject_id,
        "permission": acl.permission,
        "status": acl.status,
        "version": acl.version,
    }


@router.delete("/documents/{document_id}/acl/{subject_id}")
def revoke_document_acl(
    document_id: str,
    subject_id: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """撤销员工文档阅读权：历史答案、新检索和引用立即失效（B0-12）。"""
    try:
        ensure_admin_can_import(principal)
    except PermissionError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only project_admin can manage document ACL",
        ) from None

    try:
        acl = revoke_document_read_acl(
            session,
            tenant_id=principal.tenant_id,
            document_id=document_id,
            subject_id=subject_id,
        )
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc

    audit_rag_action(
        session,
        principal=principal,
        resource_type="document_acl",
        resource_id=f"{document_id}:{subject_id}",
        action=Action.REVOKE_ACL,
        decision="allow",
        reason=Reason.ALLOWED.value,
        detail={"acl_version": acl.version, "acl_status": acl.status},
    )
    session.commit()
    return {
        "document_id": acl.document_id,
        "subject_id": acl.subject_id,
        "status": acl.status,
        "version": acl.version,
    }


@router.post("/search")
def search_documents(
    body: SearchRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """授权范围内混合检索（docs/02 响应约定：只返回已授权且 ready 的片段）。"""
    retriever = AuthorizedRetriever(session=session, principal=principal)
    result = retriever.invoke(body.query, top_k=body.top_k)

    audit_rag_action(
        session,
        principal=principal,
        resource_type="search",
        resource_id="knowledge_base",
        action=Action.SEARCH,
        decision="allow",
        reason=Reason.ALLOWED.value,
        detail={
            "top_k": body.top_k,
            "hit_count": len(result.hits),
            "rerank_degraded": result.rerank_degraded,
        },
    )
    session.commit()

    return {
        "items": [
            {
                "chunk_id": h.chunk_id,
                "document_id": h.document_id,
                "document_title": h.document_title,
                "version_id": h.version_id,
                "version_no": h.version_no,
                "locator": {"start_line": h.start_line, "end_line": h.end_line},
                "text": h.text,
                "span_hash": h.span_hash,
                "as_of": h.as_of,
                "score": h.score,
            }
            for h in result.hits
        ]
    }


@router.get("/citations/{chunk_id}")
def get_citation(
    chunk_id: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """打开引用并重新校验租户、状态、ACL/同意书与行号定位（B0-06 / B0-07 / B0-12）。"""
    try:
        citation = open_verified_citation(
            session, principal=principal, chunk_id=chunk_id
        )
    except LookupError:
        audit_rag_action(
            session,
            principal=principal,
            resource_type="citation",
            resource_id=chunk_id,
            action=Action.OPEN_CITATION,
            decision="deny",
            reason=Reason.NOT_FOUND.value,
        )
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Citation not found"
        ) from None
    except PermissionError as exc:
        audit_rag_action(
            session,
            principal=principal,
            resource_type="citation",
            resource_id=chunk_id,
            action=Action.OPEN_CITATION,
            decision="deny",
            reason=str(exc),
        )
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not allowed to open this citation",
        ) from None
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    audit_rag_action(
        session,
        principal=principal,
        resource_type="citation",
        resource_id=chunk_id,
        action=Action.OPEN_CITATION,
        decision="allow",
        reason=Reason.ALLOWED.value,
        detail={"document_id": citation["document_id"]},
    )
    session.commit()
    return citation


@router.post("/qa")
def rag_qa(
    body: QaRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """权限治理带引用问答接口：每句附来源，无依据或编造引用时拒答（W23）。"""
    result = answer_with_citations(
        session,
        principal=principal,
        question=body.question,
        top_k=body.top_k,
    )
    audit_rag_action(
        session,
        principal=principal,
        resource_type="qa",
        resource_id="knowledge_base",
        action=Action.SEARCH,
        decision="allow",
        reason="refused_no_evidence" if result["refused"] else Reason.ALLOWED.value,
        detail={"citation_count": len(result["citations"])},
    )
    session.commit()
    return result


@router.post("/candidates/{candidate_id}/index-resume")
def index_candidate_resume(
    candidate_id: str,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
    storage_dir: Annotated[Path, Depends(get_storage_dir)],
) -> dict[str, Any]:
    """将候选人当前有效简历分块向量化，供招聘证据检索使用（W25）。"""
    try:
        doc, ver, dedup = index_candidate_resume_for_evidence(
            session,
            principal=principal,
            candidate_id=candidate_id,
            storage_dir=storage_dir,
        )
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except PermissionError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not allowed to index this candidate resume",
        ) from None
    session.commit()
    return {
        "candidate_id": candidate_id,
        "document_id": doc.id,
        "version_id": ver.id,
        "status": doc.status,
        "deduplicated": dedup,
    }


@router.post("/jobs/{job_order_id}/candidate-evidence")
def search_candidate_evidence(
    job_order_id: str,
    body: CandidateEvidenceRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """按职位检索已授权且同意有效的候选人证据（撤回同意后立即不可检索，W25）。"""
    if job_order_id not in principal.project_ids:
        audit_rag_action(
            session,
            principal=principal,
            resource_type="job_order",
            resource_id=job_order_id,
            action=Action.SEARCH,
            decision="deny",
            reason=Reason.PROJECT_MISMATCH.value,
        )
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not allowed to search evidence for this job order",
        )

    authorized_chunks = list_authorized_candidate_evidence_chunks(
        session, principal=principal, job_order_id=job_order_id
    )
    result = hybrid_search_authorized_chunks(
        query=body.query,
        authorized_chunks=authorized_chunks,
        top_k=body.top_k,
    )
    audit_rag_action(
        session,
        principal=principal,
        resource_type="job_order",
        resource_id=job_order_id,
        action=Action.SEARCH,
        decision="allow",
        reason=Reason.ALLOWED.value,
        detail={"evidence_hits": len(result.hits)},
    )
    session.commit()
    return {
        "job_order_id": job_order_id,
        "items": [
            {
                "chunk_id": h.chunk_id,
                "candidate_id": h.candidate_id,
                "document_id": h.document_id,
                "version_id": h.version_id,
                "version_no": h.version_no,
                "locator": {"start_line": h.start_line, "end_line": h.end_line},
                "text": h.text,
                "span_hash": h.span_hash,
                "as_of": h.as_of,
                "score": h.score,
            }
            for h in result.hits
        ],
    }
