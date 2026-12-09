"""权限治理 RAG 业务编排服务（W19~W26）。

核心职责：
1. 文档导入与版本治理（UTF-8 严格校验、空文件/超大文件拦截、SHA-256 去重、私有存储、状态机与失败回滚）；
2. 文档级 ACL 授权与即时撤权（管理员不自动拥有阅读权）；
3. AuthorizedRetriever（LangChain Runnable 风格自定义检索器）：先查租户 + ready + ACL 白名单，再调用混合检索；
4. 引用打开复验（重新检查租户、ready 状态、ACL/同意书、行号边界与 span_hash）；
5. 带引用的问答链（严格引用校验 + 无依据拒答）；
6. 候选人简历证据检索（W25：强制经过门卫 check_resume_access，撤回同意立即失效）。
"""

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (
    CandidateRow,
    DocumentAclRow,
    DocumentChunkRow,
    DocumentRow,
    DocumentVersionRow,
    IngestionJobRow,
    UserRow,
)
from app.db.repository import SqlRepository
from app.domain.models import Action, Principal, Reason, Role
from app.domain.policy import check_resume_access
from app.observability import utc_now_iso
from services.retrieval.engine import (
    HybridSearchResult,
    IndexedChunk,
    SearchHit,
    chunk_lines,
    hybrid_search_authorized_chunks,
    normalize_text,
    verify_and_extract_citation_lines,
    verify_answer_citations,
)

# 单个 TXT 文档大小上限（2 MB）
MAX_IMPORT_BYTES = 2 * 1024 * 1024


class ImportValidationError(Exception):
    """文档导入输入校验失败（空文件、非法 UTF-8 等，对应 HTTP 422）。"""


class ImportTooLargeError(Exception):
    """上传文件超过允许大小上限（对应 HTTP 413）。"""


class IndexingFailedError(Exception):
    """解析或向量化阶段失败（文档进入 failed 状态且不留半成品片段）。"""


def import_txt_document(
    session: Session,
    *,
    principal: Principal,
    title: str,
    raw_bytes: bytes,
    storage_dir: Path,
    source_system: str = "synthetic_upload",
    classification: str = "internal",
    document_id: str | None = None,
    candidate_id: str | None = None,
    job_order_id: str | None = None,
    embedder: Callable[[str], list[float]] | None = None,
) -> tuple[DocumentRow, DocumentVersionRow, bool]:
    """导入 UTF-8 TXT 文档，执行状态机 received → parsing → indexing → ready | failed。

    若在 parsing/indexing 阶段出错，通过子事务回滚不留下任何半成品片段，并将文档记为 failed。
    """
    if len(raw_bytes) == 0:
        raise ImportValidationError("Document file is empty")
    if len(raw_bytes) > MAX_IMPORT_BYTES:
        raise ImportTooLargeError("Document exceeds 2MB size limit")

    try:
        decoded = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ImportValidationError("Document must be valid UTF-8 text") from exc

    if not decoded.strip():
        raise ImportValidationError("Document content is blank")

    content_hash = hashlib.sha256(raw_bytes).hexdigest()
    now = utc_now_iso()

    # 同租户、同内容哈希去重（RDA-B0-02：重复请求不重复发布版本）
    dup_stmt = (
        select(DocumentVersionRow)
        .where(
            DocumentVersionRow.tenant_id == principal.tenant_id,
            DocumentVersionRow.content_hash == content_hash,
            DocumentVersionRow.status == "active",
        )
        .limit(1)
    )
    existing_ver = session.scalars(dup_stmt).first()
    if existing_ver is not None:
        existing_doc = session.get(
            DocumentRow,
            {"tenant_id": principal.tenant_id, "id": existing_ver.document_id},
        )
        if existing_doc is not None and existing_doc.status == "ready":
            return existing_doc, existing_ver, True

    doc_id = document_id or f"doc-{uuid.uuid4().hex[:12]}"
    doc_row = session.get(DocumentRow, {"tenant_id": principal.tenant_id, "id": doc_id})
    if doc_row is None:
        doc_row = DocumentRow(
            tenant_id=principal.tenant_id,
            id=doc_id,
            title=title.strip() or "未命名文档",
            source_system=source_system,
            status="received",
            classification=classification,
            created_by=principal.user_id,
            created_at=now,
            updated_at=now,
        )
        session.add(doc_row)
        session.flush()
    else:
        doc_row.status = "received"
        doc_row.updated_at = now
        session.flush()

    latest_ver_no = session.scalars(
        select(DocumentVersionRow.version_no)
        .where(
            DocumentVersionRow.tenant_id == principal.tenant_id,
            DocumentVersionRow.document_id == doc_id,
        )
        .order_by(DocumentVersionRow.version_no.desc())
        .limit(1)
    ).first()
    next_version_no = 1 if latest_ver_no is None else latest_ver_no + 1

    # 原始文件写入私有存储目录（仅服务端可访问）
    storage_dir.mkdir(parents=True, exist_ok=True)
    storage_key = (
        f"{principal.tenant_id}/{doc_id}/v{next_version_no}_{content_hash[:12]}.txt"
    )
    target_path = storage_dir / storage_key
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_bytes(raw_bytes)

    normalized = normalize_text(decoded)
    line_count = len(normalized.split("\n"))
    version_id = f"ver-{uuid.uuid4().hex[:12]}"

    # 创建导入任务记录，支持状态追踪与恢复
    job_row = IngestionJobRow(
        tenant_id=principal.tenant_id,
        id=f"ing-{uuid.uuid4().hex[:12]}",
        document_id=doc_id,
        version_no=next_version_no,
        status="parsing",
        lease_owner="api-sync-worker",
        lease_version=1,
        attempts=1,
        error_message=None,
        created_at=now,
        updated_at=now,
    )
    session.add(job_row)
    doc_row.status = "parsing"
    session.flush()

    # 将版本创建、分块向量化与发布到 ready 放在原子保存点内；失败则彻底回滚片段
    try:
        with session.begin_nested():
            ver_row = DocumentVersionRow(
                tenant_id=principal.tenant_id,
                id=version_id,
                document_id=doc_id,
                version_no=next_version_no,
                storage_key=storage_key,
                content_hash=content_hash,
                normalized_text=normalized,
                line_count=line_count,
                status="active",
                error_message=None,
                as_of=now,
                created_at=now,
            )
            session.add(ver_row)
            doc_row.status = "indexing"
            job_row.status = "indexing"
            session.flush()

            drafts = chunk_lines(normalized, embedder=embedder)
            for draft in drafts:
                chunk_row = DocumentChunkRow(
                    tenant_id=principal.tenant_id,
                    id=f"chk-{uuid.uuid4().hex[:12]}",
                    document_id=doc_id,
                    version_id=version_id,
                    chunk_index=draft.chunk_index,
                    start_line=draft.start_line,
                    end_line=draft.end_line,
                    text=draft.text,
                    span_hash=draft.span_hash,
                    embedding_json=json.dumps(draft.embedding),
                    candidate_id=candidate_id,
                    job_order_id=job_order_id,
                    created_at=now,
                )
                session.add(chunk_row)

            doc_row.status = "ready"
            doc_row.updated_at = utc_now_iso()
            job_row.status = "ready"
            job_row.updated_at = utc_now_iso()
            session.flush()
    except Exception as exc:
        # 失败时：子事务已自动回滚所有半成品片段；明确记录文档与任务为 failed
        doc_row.status = "failed"
        doc_row.updated_at = utc_now_iso()
        job_row.status = "failed"
        job_row.error_message = "Indexing pipeline failed"
        job_row.updated_at = utc_now_iso()
        session.flush()
        raise IndexingFailedError(
            "Document indexing failed; no partial chunks published"
        ) from exc

    return doc_row, ver_row, False


def grant_document_read_acl(
    session: Session,
    *,
    tenant_id: str,
    document_id: str,
    subject_id: str,
) -> DocumentAclRow:
    """为同租户员工授予指定文档的 read 权限（管理员也不默认拥有，需显式授权）。"""
    doc = session.get(DocumentRow, {"tenant_id": tenant_id, "id": document_id})
    if doc is None:
        raise LookupError("Document not found")

    user = session.get(UserRow, {"tenant_id": tenant_id, "id": subject_id})
    if user is None:
        raise LookupError("Subject user not found in tenant")

    acl = session.get(
        DocumentAclRow,
        {
            "tenant_id": tenant_id,
            "document_id": document_id,
            "subject_type": "user",
            "subject_id": subject_id,
            "permission": "read",
        },
    )
    now = utc_now_iso()
    if acl is None:
        acl = DocumentAclRow(
            tenant_id=tenant_id,
            document_id=document_id,
            subject_type="user",
            subject_id=subject_id,
            permission="read",
            status="active",
            version=1,
            updated_at=now,
        )
        session.add(acl)
    else:
        acl.status = "active"
        acl.version += 1
        acl.updated_at = now
    session.flush()
    return acl


def revoke_document_read_acl(
    session: Session,
    *,
    tenant_id: str,
    document_id: str,
    subject_id: str,
) -> DocumentAclRow:
    """撤销员工对文档的 read 权限：递增权限版本号，新检索与历史引用立即阻断。"""
    acl = session.get(
        DocumentAclRow,
        {
            "tenant_id": tenant_id,
            "document_id": document_id,
            "subject_type": "user",
            "subject_id": subject_id,
            "permission": "read",
        },
    )
    if acl is None:
        raise LookupError("ACL entry not found")
    acl.status = "revoked"
    acl.version += 1
    acl.updated_at = utc_now_iso()
    session.flush()
    return acl


def list_authorized_document_chunks(
    session: Session, *, principal: Principal
) -> list[IndexedChunk]:
    """【先授权】仅加载当前主体有权阅读、且状态为 ready 的同租户普通知识库片段。"""
    # 第 1 步：只查当前租户、状态 ready、且当前用户有 active read 授权的文档 ID
    auth_doc_stmt = (
        select(DocumentRow.id, DocumentRow.title)
        .join(
            DocumentAclRow,
            (DocumentAclRow.tenant_id == DocumentRow.tenant_id)
            & (DocumentAclRow.document_id == DocumentRow.id),
        )
        .where(
            DocumentRow.tenant_id == principal.tenant_id,
            DocumentRow.status == "ready",
            DocumentAclRow.subject_type == "user",
            DocumentAclRow.subject_id == principal.user_id,
            DocumentAclRow.permission == "read",
            DocumentAclRow.status == "active",
        )
    )
    authorized_docs = {
        doc_id: title for doc_id, title in session.execute(auth_doc_stmt)
    }
    if not authorized_docs:
        return []

    # 第 2 步：仅加载已授权文档的 active 版本下的片段（绝不扫描未授权文档）
    chunk_stmt = (
        select(DocumentChunkRow, DocumentVersionRow)
        .join(
            DocumentVersionRow,
            (DocumentVersionRow.tenant_id == DocumentChunkRow.tenant_id)
            & (DocumentVersionRow.id == DocumentChunkRow.version_id),
        )
        .where(
            DocumentChunkRow.tenant_id == principal.tenant_id,
            DocumentChunkRow.document_id.in_(list(authorized_docs.keys())),
            DocumentVersionRow.status == "active",
            DocumentChunkRow.candidate_id.is_(None),
        )
        .order_by(DocumentChunkRow.document_id, DocumentChunkRow.chunk_index)
    )

    chunks: list[IndexedChunk] = []
    for chunk_row, ver_row in session.execute(chunk_stmt):
        chunks.append(
            IndexedChunk(
                chunk_id=chunk_row.id,
                tenant_id=chunk_row.tenant_id,
                document_id=chunk_row.document_id,
                document_title=authorized_docs[chunk_row.document_id],
                version_id=ver_row.id,
                version_no=ver_row.version_no,
                start_line=chunk_row.start_line,
                end_line=chunk_row.end_line,
                text=chunk_row.text,
                span_hash=chunk_row.span_hash,
                as_of=ver_row.as_of,
                embedding=json.loads(chunk_row.embedding_json),
            )
        )
    return chunks


def list_authorized_candidate_evidence_chunks(
    session: Session,
    *,
    principal: Principal,
    job_order_id: str,
) -> list[IndexedChunk]:
    """【W25 候选人证据前置授权】逐一通过门卫 check_resume_access，再加载对应简历片段。

    若候选人撤回同意（RDA-005）、无授权（RDA-006）、跨项目（RDA-003）或跨租户（RDA-002），
    其片段根本不会进入检索集合。
    """
    repo = SqlRepository(session)
    cand_rows = session.scalars(
        select(CandidateRow).where(
            CandidateRow.tenant_id == principal.tenant_id,
            CandidateRow.job_order_id == job_order_id,
            CandidateRow.status == "active",
        )
    ).all()

    allowed_candidate_ids: list[str] = []
    for cand_row in cand_rows:
        candidate = repo.get_candidate(principal.tenant_id, cand_row.id)
        if candidate is None:
            continue
        decision = check_resume_access(
            principal,
            candidate,
            repo.get_consent(principal.tenant_id, cand_row.id),
            repo.list_acl_entries(principal.tenant_id, cand_row.id),
        )
        if decision.allowed:
            allowed_candidate_ids.append(cand_row.id)

    if not allowed_candidate_ids:
        return []

    chunk_stmt = (
        select(DocumentChunkRow, DocumentVersionRow, DocumentRow)
        .join(
            DocumentVersionRow,
            (DocumentVersionRow.tenant_id == DocumentChunkRow.tenant_id)
            & (DocumentVersionRow.id == DocumentChunkRow.version_id),
        )
        .join(
            DocumentRow,
            (DocumentRow.tenant_id == DocumentChunkRow.tenant_id)
            & (DocumentRow.id == DocumentChunkRow.document_id),
        )
        .where(
            DocumentChunkRow.tenant_id == principal.tenant_id,
            DocumentChunkRow.job_order_id == job_order_id,
            DocumentChunkRow.candidate_id.in_(allowed_candidate_ids),
            DocumentRow.status == "ready",
            DocumentVersionRow.status == "active",
        )
    )
    results: list[IndexedChunk] = []
    for chunk_row, ver_row, doc_row in session.execute(chunk_stmt):
        results.append(
            IndexedChunk(
                chunk_id=chunk_row.id,
                tenant_id=chunk_row.tenant_id,
                document_id=chunk_row.document_id,
                document_title=doc_row.title,
                version_id=ver_row.id,
                version_no=ver_row.version_no,
                start_line=chunk_row.start_line,
                end_line=chunk_row.end_line,
                text=chunk_row.text,
                span_hash=chunk_row.span_hash,
                as_of=ver_row.as_of,
                embedding=json.loads(chunk_row.embedding_json),
                candidate_id=chunk_row.candidate_id,
                job_order_id=chunk_row.job_order_id,
            )
        )
    return results


@dataclass
class AuthorizedRetriever:
    """LangChain Retriever 风格的权限前置检索器（W24）。

    无论在问答链还是 Agent 中调用，都强制先过滤授权集合，再执行混合检索与重排。
    """

    session: Session
    principal: Principal
    reranker: Callable[[str, list[str], int], list[tuple[int, float]]] | None = None

    def invoke(self, query: str, *, top_k: int = 5) -> HybridSearchResult:
        authorized = list_authorized_document_chunks(
            self.session, principal=self.principal
        )
        return hybrid_search_authorized_chunks(
            query=query,
            authorized_chunks=authorized,
            top_k=top_k,
            reranker=self.reranker,
        )


def open_verified_citation(
    session: Session, *, principal: Principal, chunk_id: str
) -> dict[str, Any]:
    """打开引用时重新校验全部权限、文档状态、同意书与行号定位一致性（W23 / RDA-B0-06）。"""
    chunk = session.get(
        DocumentChunkRow, {"tenant_id": principal.tenant_id, "id": chunk_id}
    )
    if chunk is None:
        raise LookupError("Citation not found")

    doc = session.get(
        DocumentRow, {"tenant_id": principal.tenant_id, "id": chunk.document_id}
    )
    ver = session.get(
        DocumentVersionRow, {"tenant_id": principal.tenant_id, "id": chunk.version_id}
    )
    if doc is None or ver is None or doc.status != "ready" or ver.status != "active":
        raise PermissionError(Reason.DOCUMENT_NOT_READY.value)

    if chunk.candidate_id is not None:
        # 候选人简历引用：重新跑一遍门卫（撤回同意或撤回授权后立即阻断！）
        repo = SqlRepository(session)
        candidate = repo.get_candidate(principal.tenant_id, chunk.candidate_id)
        if candidate is None:
            raise LookupError("Citation not found")
        decision = check_resume_access(
            principal,
            candidate,
            repo.get_consent(principal.tenant_id, chunk.candidate_id),
            repo.list_acl_entries(principal.tenant_id, chunk.candidate_id),
        )
        if not decision.allowed:
            raise PermissionError(decision.reason.value)
    else:
        # 普通知识库文档引用：重新查 document_acls
        acl = session.get(
            DocumentAclRow,
            {
                "tenant_id": principal.tenant_id,
                "document_id": chunk.document_id,
                "subject_type": "user",
                "subject_id": principal.user_id,
                "permission": "read",
            },
        )
        if acl is None or acl.status != "active":
            raise PermissionError(Reason.NO_GRANT.value)

    verified_text = verify_and_extract_citation_lines(
        ver.normalized_text,
        start_line=chunk.start_line,
        end_line=chunk.end_line,
        expected_span_hash=chunk.span_hash,
    )
    return {
        "chunk_id": chunk.id,
        "document_id": doc.id,
        "document_title": doc.title,
        "version_id": ver.id,
        "version_no": ver.version_no,
        "locator": {"start_line": chunk.start_line, "end_line": chunk.end_line},
        "span_hash": chunk.span_hash,
        "as_of": ver.as_of,
        "text": verified_text,
        "candidate_id": chunk.candidate_id,
    }


def answer_with_citations(
    session: Session,
    *,
    principal: Principal,
    question: str,
    top_k: int = 3,
    llm_synthesizer: Callable[[str, list[SearchHit]], str] | None = None,
) -> dict[str, Any]:
    """带引用校验与无依据拒答的授权问答链（W23 & W24）。"""
    retriever = AuthorizedRetriever(session=session, principal=principal)
    search_result = retriever.invoke(question, top_k=top_k)

    if not search_result.hits:
        return {
            "answer": "当前在您有权访问的已发布资料中未找到相关依据，无法回答该问题。",
            "refused": True,
            "status": "insufficient_evidence",
            "citations": [],
            "citation_check": {
                "cited_ids": [],
                "valid_cited_ids": [],
                "fabricated_ids": [],
                "citation_support_rate": 0.0,
                "is_valid": True,
            },
        }

    # 要求核心词与命中片段具备实际语义相关性，避免胡编答案
    top_hits = search_result.hits[:top_k]
    if llm_synthesizer is not None:
        raw_answer = llm_synthesizer(question, top_hits)
    else:
        bullet_lines = [
            f"- 根据《{h.document_title}》v{h.version_no}（第 {h.start_line}-{h.end_line} 行）："
            f"{h.text.replace(chr(10), ' ')} [{h.chunk_id}]"
            for h in top_hits
        ]
        raw_answer = "基于已授权资料检索结果：\n" + "\n".join(bullet_lines)

    check = verify_answer_citations(raw_answer, top_hits)
    if check["fabricated_ids"]:
        return {
            "answer": "检测到回答中包含未在本次授权检索结果中出现的引用，已按安全策略拦截并转待核验。",
            "refused": True,
            "status": "citation_verification_failed",
            "citations": [],
            "citation_check": check,
        }

    return {
        "answer": raw_answer,
        "refused": False,
        "status": "answered",
        "citations": [
            {
                "chunk_id": h.chunk_id,
                "document_id": h.document_id,
                "document_title": h.document_title,
                "version_id": h.version_id,
                "version_no": h.version_no,
                "locator": {"start_line": h.start_line, "end_line": h.end_line},
                "span_hash": h.span_hash,
                "as_of": h.as_of,
            }
            for h in top_hits
            if h.chunk_id in set(check["valid_cited_ids"])
        ],
        "citation_check": check,
    }


def index_candidate_resume_for_evidence(
    session: Session,
    *,
    principal: Principal,
    candidate_id: str,
    storage_dir: Path,
) -> tuple[DocumentRow, DocumentVersionRow, bool]:
    """将候选人最新简历切块向量化，挂到对应职位订单下供 W25 候选人证据检索。"""
    repo = SqlRepository(session)
    candidate = repo.get_candidate(principal.tenant_id, candidate_id)
    if candidate is None:
        raise LookupError("Candidate not found")
    if candidate.project_id not in principal.project_ids:
        raise PermissionError(Reason.PROJECT_MISMATCH.value)
    resume = repo.get_resume(principal.tenant_id, candidate_id)
    if resume is None:
        raise LookupError("Resume not found")

    return import_txt_document(
        session,
        principal=principal,
        title=f"候选人简历-{candidate_id}-v{resume.version_no}",
        raw_bytes=resume.content.encode("utf-8"),
        storage_dir=storage_dir,
        source_system="candidate_resume",
        classification="confidential",
        document_id=f"doc-resume-{candidate_id}",
        candidate_id=candidate_id,
        job_order_id=candidate.project_id,
    )


def ensure_admin_can_import(principal: Principal) -> None:
    """校验仅 project_admin 可导入或配置文档 ACL，普通招聘顾问一律拒绝（B0-02）。"""
    if principal.role != Role.PROJECT_ADMIN:
        raise PermissionError(Reason.ROLE_DENIED.value)


def audit_rag_action(
    session: Session,
    *,
    principal: Principal,
    resource_type: str,
    resource_id: str,
    action: Action,
    decision: str,
    reason: str,
    detail: dict[str, Any] | None = None,
) -> None:
    """统一写入 RAG 审计事件（不记录正文）。"""
    SqlRepository(session).write_audit_event(
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        actor_role=principal.role.value,
        resource_type=resource_type,
        resource_id=resource_id,
        action=action.value,
        decision=decision,
        reason=reason,
        detail=detail,
    )
