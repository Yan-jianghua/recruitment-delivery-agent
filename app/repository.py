"""数据仓库：把"查/写数据"的代码包在统一协议后面。

这个文件里有三样东西：
- Repository：仓库协议，规定所有数据读写方法；
- InMemoryRepository 和演示数据：供轻量单元测试和导入脚本使用；
- get_repository：FastAPI 依赖，默认返回数据库仓库 SqlRepository。
"""

import uuid
from dataclasses import dataclass, field
from typing import Annotated, Any, Protocol

from fastapi import Depends
from sqlalchemy.orm import Session

from app.db.repository import ConsentConflictError, SqlRepository, sha256_text
from app.db.session import get_session
from app.domain.models import (
    POLICY_VERSION,
    AclEntry,
    Action,
    AuditRecord,
    Candidate,
    ConsentRecord,
    ConsentStatus,
    Resume,
)
from app.observability import current_request_id, current_trace_id, utc_now_iso


class Repository(Protocol):
    """仓库协议：接口层只依赖这份约定，不关心底层是内存还是 PostgreSQL。"""

    def get_candidate(self, tenant_id: str, candidate_id: str) -> Candidate | None: ...

    def get_resume(self, tenant_id: str, candidate_id: str) -> Resume | None: ...

    def get_consent(
        self, tenant_id: str, candidate_id: str
    ) -> ConsentRecord | None: ...

    def list_acl_entries(self, tenant_id: str, candidate_id: str) -> list[AclEntry]: ...

    def create_or_get_consent(
        self,
        *,
        tenant_id: str,
        candidate_id: str,
        purpose: str,
        scope: str,
        version: int,
    ) -> tuple[ConsentRecord, bool]: ...

    def withdraw_consent(
        self, *, tenant_id: str, candidate_id: str, purpose: str = "resume_review"
    ) -> ConsentRecord | None: ...

    def add_resume_version(
        self,
        *,
        tenant_id: str,
        candidate_id: str,
        content: str,
        source: str = "upload",
    ) -> tuple[Resume, bool]: ...

    def write_audit_event(
        self,
        *,
        tenant_id: str,
        actor_id: str,
        actor_role: str,
        resource_type: str,
        resource_id: str,
        action: str,
        decision: str,
        reason: str,
        policy_version: str = POLICY_VERSION,
        detail: dict[str, Any] | None = None,
    ) -> AuditRecord: ...

    def list_audit_events(
        self,
        *,
        tenant_id: str,
        request_id: str | None = None,
        resource_id: str | None = None,
        limit: int = 100,
    ) -> list[AuditRecord]: ...

    def commit(self) -> None: ...


@dataclass
class InMemoryRepository:
    """把数据放在内存列表里的仓库，供轻量单元测试使用。"""

    candidates: list[Candidate]
    resumes: list[Resume]
    consents: list[ConsentRecord]
    acl_entries: list[AclEntry]
    audit_events: list[AuditRecord] = field(default_factory=list)

    def get_candidate(self, tenant_id: str, candidate_id: str) -> Candidate | None:
        """按公司和编号找候选人。找不到就返回 None。"""
        for candidate in self.candidates:
            if (
                candidate.tenant_id == tenant_id
                and candidate.candidate_id == candidate_id
            ):
                return candidate
        return None

    def get_resume(self, tenant_id: str, candidate_id: str) -> Resume | None:
        """按公司和候选人编号找最新一份简历。找不到就返回 None。"""
        matched = [
            r
            for r in self.resumes
            if r.tenant_id == tenant_id and r.candidate_id == candidate_id
        ]
        if not matched:
            return None
        return max(matched, key=lambda r: r.version_no)

    def get_consent(self, tenant_id: str, candidate_id: str) -> ConsentRecord | None:
        """按公司和候选人编号找最新版同意书。候选人没签过就返回 None。"""
        matched = [
            c
            for c in self.consents
            if c.tenant_id == tenant_id
            and c.candidate_id == candidate_id
            and c.purpose == "resume_review"
        ]
        if not matched:
            return None
        return max(matched, key=lambda c: c.version)

    def list_acl_entries(self, tenant_id: str, candidate_id: str) -> list[AclEntry]:
        """找出这家公司里、和这个候选人有关的全部授权记录。"""
        return [
            entry
            for entry in self.acl_entries
            if entry.tenant_id == tenant_id and entry.resource_id == candidate_id
        ]

    def create_or_get_consent(
        self,
        *,
        tenant_id: str,
        candidate_id: str,
        purpose: str,
        scope: str,
        version: int,
    ) -> tuple[ConsentRecord, bool]:
        if self.get_candidate(tenant_id, candidate_id) is None:
            raise LookupError("Candidate not found")
        for existing in self.consents:
            if (
                existing.tenant_id == tenant_id
                and existing.candidate_id == candidate_id
                and existing.purpose == purpose
                and existing.version == version
            ):
                if existing.scope != scope:
                    raise ConsentConflictError(
                        "Same consent version already exists with different scope"
                    )
                return existing, False
        record = ConsentRecord(
            candidate_id=candidate_id,
            tenant_id=tenant_id,
            status=ConsentStatus.ACTIVE,
            version=version,
            consent_id=f"consent-{candidate_id}-v{version}",
            purpose=purpose,
            scope=scope,
        )
        self.consents.append(record)
        return record, True

    def withdraw_consent(
        self, *, tenant_id: str, candidate_id: str, purpose: str = "resume_review"
    ) -> ConsentRecord | None:
        latest_idx: int | None = None
        latest_ver = -1
        for idx, consent in enumerate(self.consents):
            if (
                consent.tenant_id == tenant_id
                and consent.candidate_id == candidate_id
                and consent.purpose == purpose
                and consent.version > latest_ver
            ):
                latest_idx = idx
                latest_ver = consent.version
        if latest_idx is None:
            return None
        old = self.consents[latest_idx]
        updated = ConsentRecord(
            candidate_id=old.candidate_id,
            tenant_id=old.tenant_id,
            status=ConsentStatus.WITHDRAWN,
            version=old.version,
            consent_id=old.consent_id,
            purpose=old.purpose,
            scope=old.scope,
        )
        self.consents[latest_idx] = updated
        return updated

    def add_resume_version(
        self,
        *,
        tenant_id: str,
        candidate_id: str,
        content: str,
        source: str = "upload",
    ) -> tuple[Resume, bool]:
        del source
        if self.get_candidate(tenant_id, candidate_id) is None:
            raise LookupError("Candidate not found")
        digest = sha256_text(content)
        latest = self.get_resume(tenant_id, candidate_id)
        if latest is not None and latest.content_hash == digest:
            return latest, False
        next_ver = 1 if latest is None else latest.version_no + 1
        resume = Resume(
            candidate_id=candidate_id,
            tenant_id=tenant_id,
            content=content,
            version_no=next_ver,
            content_hash=digest,
            resume_id=f"resume-{candidate_id}-v{next_ver}",
        )
        self.resumes.append(resume)
        return resume, True

    def write_audit_event(
        self,
        *,
        tenant_id: str,
        actor_id: str,
        actor_role: str,
        resource_type: str,
        resource_id: str,
        action: str,
        decision: str,
        reason: str,
        policy_version: str = POLICY_VERSION,
        detail: dict[str, Any] | None = None,
    ) -> AuditRecord:
        del detail
        event = AuditRecord(
            id=f"aud-{uuid.uuid4().hex[:16]}",
            tenant_id=tenant_id,
            request_id=current_request_id(),
            trace_id=current_trace_id(),
            actor_id=actor_id,
            actor_role=actor_role,
            resource_type=resource_type,
            resource_id=resource_id,
            action=action,
            decision=decision,
            reason=reason,
            policy_version=policy_version,
            created_at=utc_now_iso(),
        )
        self.audit_events.append(event)
        return event

    def list_audit_events(
        self,
        *,
        tenant_id: str,
        request_id: str | None = None,
        resource_id: str | None = None,
        limit: int = 100,
    ) -> list[AuditRecord]:
        items = [e for e in self.audit_events if e.tenant_id == tenant_id]
        if request_id:
            items = [e for e in items if e.request_id == request_id]
        if resource_id:
            items = [e for e in items if e.resource_id == resource_id]
        return list(reversed(items))[:limit]

    def commit(self) -> None:
        return None


# ===== 演示数据（全部是编造的合成数据）=====
DEMO_CANDIDATES = [
    Candidate("cand-1", "tenant-2", "project-9"),  # 别家公司也有一个 cand-1
    Candidate("cand-9", "tenant-2", "project-9"),  # 只有别家公司有（RDA-002）
    Candidate("cand-1", "tenant-1", "project-1"),  # 员工甲能看（RDA-001）
    Candidate("cand-2", "tenant-1", "project-1"),  # 没签同意书（RDA-004）
    Candidate("cand-3", "tenant-1", "project-2"),  # 员工甲没参与这个项目（RDA-003）
    Candidate("cand-4", "tenant-1", "project-1"),  # 同意书已撤回（RDA-005）
    Candidate("cand-5", "tenant-1", "project-1"),  # 只有管理员有授权（RDA-006）
]

DEMO_RESUMES = [
    Resume("cand-1", "tenant-2", "别家公司的 cand-1：Java 开发，3 年经验"),
    Resume("cand-9", "tenant-2", "别家公司的 cand-9：测试工程师，2 年经验"),
    Resume("cand-1", "tenant-1", "小王：Python 开发，5 年经验"),
    Resume("cand-2", "tenant-1", "小李：前端开发，4 年经验"),
    Resume("cand-3", "tenant-1", "小张：数据分析，3 年经验"),
    Resume("cand-4", "tenant-1", "小赵：运维工程师，6 年经验"),
    Resume("cand-5", "tenant-1", "小孙：产品经理，7 年经验"),
]

DEMO_CONSENTS = [
    ConsentRecord("cand-9", "tenant-2", ConsentStatus.ACTIVE, 1),
    ConsentRecord("cand-1", "tenant-1", ConsentStatus.ACTIVE, 1),
    ConsentRecord("cand-3", "tenant-1", ConsentStatus.ACTIVE, 1),
    ConsentRecord("cand-4", "tenant-1", ConsentStatus.WITHDRAWN, 1),
    ConsentRecord("cand-5", "tenant-1", ConsentStatus.ACTIVE, 1),
]

DEMO_ACL_ENTRIES = [
    AclEntry("tenant-2", "user-a", "cand-9", Action.READ_RESUME),
    AclEntry("tenant-1", "user-a", "cand-1", Action.READ_RESUME),
    AclEntry("tenant-1", "user-a", "cand-2", Action.READ_RESUME),
    AclEntry("tenant-1", "user-a", "cand-3", Action.READ_RESUME),
    AclEntry("tenant-1", "user-a", "cand-4", Action.READ_RESUME),
    AclEntry("tenant-1", "admin-1", "cand-5", Action.READ_RESUME),
]

DEMO_REPOSITORY = InMemoryRepository(
    candidates=DEMO_CANDIDATES,
    resumes=DEMO_RESUMES,
    consents=DEMO_CONSENTS,
    acl_entries=DEMO_ACL_ENTRIES,
)


def get_repository(
    session: Annotated[Session, Depends(get_session)],
) -> Repository:
    """依赖：接口要查数据时声明依赖它，默认返回数据库仓库 SqlRepository。"""
    return SqlRepository(session)
