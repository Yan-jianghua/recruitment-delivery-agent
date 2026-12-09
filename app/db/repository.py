"""数据库版仓库：与内存仓库提供一致的领域方法，数据存储在关系型数据库中。

接口和门卫只认识 app/domain/models.py 里的不可变领域对象，不直接依赖表模型。
写操作（提交同意书、撤回同意、新增简历版本、写入审计事件）均在同一会话事务内完成，
并利用数据库唯一约束保证 RDA-008 的幂等性。
"""

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    AuditEventRow,
    CandidateRow,
    ConsentRecordRow,
    JobOrderMemberRow,
    ResourceAclRow,
    ResumeVersionRow,
)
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
from app.observability import (
    current_request_id,
    current_trace_id,
    sanitize_metadata,
    utc_now_iso,
)


class ConsentConflictError(Exception):
    """同一候选人、同一用途、同一同意版本以不同内容重复提交时抛出（对应 HTTP 409）。"""


def sha256_text(content: str) -> str:
    """计算 UTF-8 文本的 SHA-256 十六进制指纹。"""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


@dataclass
class SqlRepository:
    """从数据库读写数据的仓库。每个请求创建一个实例，使用该请求自己的会话。"""

    session: Session

    def get_candidate(self, tenant_id: str, candidate_id: str) -> Candidate | None:
        """按公司和编号找候选人。找不到就返回 None。"""
        row = self.session.get(
            CandidateRow, {"tenant_id": tenant_id, "id": candidate_id}
        )
        if row is None:
            return None
        return Candidate(
            candidate_id=row.id, tenant_id=row.tenant_id, project_id=row.job_order_id
        )

    def get_resume(self, tenant_id: str, candidate_id: str) -> Resume | None:
        """找这个候选人最新的一份有效简历。没有就返回 None。"""
        stmt = (
            select(ResumeVersionRow)
            .where(
                ResumeVersionRow.tenant_id == tenant_id,
                ResumeVersionRow.candidate_id == candidate_id,
                ResumeVersionRow.status == "active",
            )
            .order_by(ResumeVersionRow.version_no.desc())
            .limit(1)
        )
        row = self.session.scalars(stmt).first()
        if row is None:
            return None
        return Resume(
            candidate_id=row.candidate_id,
            tenant_id=row.tenant_id,
            content=row.content,
            version_no=row.version_no,
            content_hash=row.content_hash,
            resume_id=row.id,
        )

    def get_consent(self, tenant_id: str, candidate_id: str) -> ConsentRecord | None:
        """找这个候选人"查看简历"用途的最新一版同意书。没签过就返回 None。"""
        stmt = (
            select(ConsentRecordRow)
            .where(
                ConsentRecordRow.tenant_id == tenant_id,
                ConsentRecordRow.candidate_id == candidate_id,
                ConsentRecordRow.purpose == "resume_review",
            )
            .order_by(ConsentRecordRow.version.desc())
            .limit(1)
        )
        row = self.session.scalars(stmt).first()
        if row is None:
            return None
        return ConsentRecord(
            candidate_id=row.candidate_id,
            tenant_id=row.tenant_id,
            status=ConsentStatus(row.status),
            version=row.version,
            consent_id=row.id,
            purpose=row.purpose,
            scope=row.scope,
        )

    def list_acl_entries(self, tenant_id: str, candidate_id: str) -> list[AclEntry]:
        """找出这家公司里、对这个候选人仍然有效的全部授权。一条都没有就返回空列表。"""
        stmt = (
            select(ResourceAclRow)
            .where(
                ResourceAclRow.tenant_id == tenant_id,
                ResourceAclRow.resource_type == "candidate",
                ResourceAclRow.resource_id == candidate_id,
                ResourceAclRow.status == "active",
            )
            .order_by(ResourceAclRow.subject_id)
        )
        return [
            AclEntry(
                tenant_id=row.tenant_id,
                subject_id=row.subject_id,
                resource_id=row.resource_id,
                action=Action(row.action),
            )
            for row in self.session.scalars(stmt)
        ]

    def list_user_project_ids(self, tenant_id: str, user_id: str) -> frozenset[str]:
        """从 job_order_members 表查询员工当前参与的全部职位项目编号。"""
        stmt = select(JobOrderMemberRow.job_order_id).where(
            JobOrderMemberRow.tenant_id == tenant_id,
            JobOrderMemberRow.user_id == user_id,
        )
        return frozenset(self.session.scalars(stmt).all())

    def create_or_get_consent(
        self,
        *,
        tenant_id: str,
        candidate_id: str,
        purpose: str,
        scope: str,
        version: int,
    ) -> tuple[ConsentRecord, bool]:
        """幂等提交候选人同意记录（RDA-008）。

        - 先查 (tenant_id, candidate_id, purpose, version)：
          - 若已存在且 scope 一致，直接返回原记录，created=False；
          - 若已存在但 scope 不同，抛出 ConsentConflictError（409）；
        - 若不存在，插入新记录并同步更新 candidates.consent_status='active'；
        - 并发场景触发数据库唯一约束时，回滚子事务并重查返回，保证严格幂等。
        """
        existing_stmt = select(ConsentRecordRow).where(
            ConsentRecordRow.tenant_id == tenant_id,
            ConsentRecordRow.candidate_id == candidate_id,
            ConsentRecordRow.purpose == purpose,
            ConsentRecordRow.version == version,
        )
        existing = self.session.scalars(existing_stmt).first()
        if existing is not None:
            if existing.scope != scope:
                raise ConsentConflictError(
                    "Same consent version already exists with different scope"
                )
            return (
                ConsentRecord(
                    candidate_id=existing.candidate_id,
                    tenant_id=existing.tenant_id,
                    status=ConsentStatus(existing.status),
                    version=existing.version,
                    consent_id=existing.id,
                    purpose=existing.purpose,
                    scope=existing.scope,
                ),
                False,
            )

        candidate_row = self.session.get(
            CandidateRow, {"tenant_id": tenant_id, "id": candidate_id}
        )
        if candidate_row is None:
            raise LookupError("Candidate not found")

        consent_id = f"consent-{candidate_id}-v{version}"
        row = ConsentRecordRow(
            tenant_id=tenant_id,
            id=consent_id,
            candidate_id=candidate_id,
            purpose=purpose,
            scope=scope,
            status=ConsentStatus.ACTIVE.value,
            version=version,
        )
        try:
            with self.session.begin_nested():
                self.session.add(row)
                candidate_row.consent_status = ConsentStatus.ACTIVE.value
                self.session.flush()
        except IntegrityError as exc:
            # 并发冲突兜底：唯一约束拦下重复插入后重新查询
            raced = self.session.scalars(existing_stmt).first()
            if raced is None:
                raise
            if raced.scope != scope:
                raise ConsentConflictError(
                    "Same consent version already exists with different scope"
                ) from exc
            return (
                ConsentRecord(
                    candidate_id=raced.candidate_id,
                    tenant_id=raced.tenant_id,
                    status=ConsentStatus(raced.status),
                    version=raced.version,
                    consent_id=raced.id,
                    purpose=raced.purpose,
                    scope=raced.scope,
                ),
                False,
            )

        return (
            ConsentRecord(
                candidate_id=row.candidate_id,
                tenant_id=row.tenant_id,
                status=ConsentStatus(row.status),
                version=row.version,
                consent_id=row.id,
                purpose=row.purpose,
                scope=row.scope,
            ),
            True,
        )

    def withdraw_consent(
        self, *, tenant_id: str, candidate_id: str, purpose: str = "resume_review"
    ) -> ConsentRecord | None:
        """撤回候选人最新一版同意书，并在同一事务里更新 candidates.consent_status。

        撤回后，新请求、候选人证据检索与历史引用入口都会立即阻断（RDA-005）。
        """
        stmt = (
            select(ConsentRecordRow)
            .where(
                ConsentRecordRow.tenant_id == tenant_id,
                ConsentRecordRow.candidate_id == candidate_id,
                ConsentRecordRow.purpose == purpose,
            )
            .order_by(ConsentRecordRow.version.desc())
            .limit(1)
        )
        row = self.session.scalars(stmt).first()
        if row is None:
            return None

        row.status = ConsentStatus.WITHDRAWN.value
        candidate_row = self.session.get(
            CandidateRow, {"tenant_id": tenant_id, "id": candidate_id}
        )
        if candidate_row is not None:
            candidate_row.consent_status = ConsentStatus.WITHDRAWN.value
        self.session.flush()
        return ConsentRecord(
            candidate_id=row.candidate_id,
            tenant_id=row.tenant_id,
            status=ConsentStatus.WITHDRAWN,
            version=row.version,
            consent_id=row.id,
            purpose=row.purpose,
            scope=row.scope,
        )

    def add_resume_version(
        self,
        *,
        tenant_id: str,
        candidate_id: str,
        content: str,
        source: str = "upload",
    ) -> tuple[Resume, bool]:
        """为候选人添加新简历版本；若与最新版本内容哈希一致，则幂等去重返回已有版本。"""
        candidate_row = self.session.get(
            CandidateRow, {"tenant_id": tenant_id, "id": candidate_id}
        )
        if candidate_row is None:
            raise LookupError("Candidate not found")

        digest = sha256_text(content)
        latest_stmt = (
            select(ResumeVersionRow)
            .where(
                ResumeVersionRow.tenant_id == tenant_id,
                ResumeVersionRow.candidate_id == candidate_id,
            )
            .order_by(ResumeVersionRow.version_no.desc())
            .limit(1)
        )
        latest = self.session.scalars(latest_stmt).first()
        if latest is not None and latest.content_hash == digest:
            return (
                Resume(
                    candidate_id=latest.candidate_id,
                    tenant_id=latest.tenant_id,
                    content=latest.content,
                    version_no=latest.version_no,
                    content_hash=latest.content_hash,
                    resume_id=latest.id,
                ),
                False,
            )

        next_version = 1 if latest is None else latest.version_no + 1
        row = ResumeVersionRow(
            tenant_id=tenant_id,
            id=f"resume-{candidate_id}-v{next_version}",
            candidate_id=candidate_id,
            version_no=next_version,
            source=source,
            content=content,
            content_hash=digest,
            status="active",
        )
        self.session.add(row)
        self.session.flush()
        return (
            Resume(
                candidate_id=row.candidate_id,
                tenant_id=row.tenant_id,
                content=row.content,
                version_no=row.version_no,
                content_hash=row.content_hash,
                resume_id=row.id,
            ),
            True,
        )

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
        """追加写入一条不可变审计记录（自动脱敏，不记录简历正文或密钥）。"""
        safe_detail = sanitize_metadata(detail or {})
        row = AuditEventRow(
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
            detail_json=json.dumps(safe_detail, ensure_ascii=False),
            created_at=utc_now_iso(),
        )
        self.session.add(row)
        self.session.flush()
        return AuditRecord(
            id=row.id,
            tenant_id=row.tenant_id,
            request_id=row.request_id,
            trace_id=row.trace_id,
            actor_id=row.actor_id,
            actor_role=row.actor_role,
            resource_type=row.resource_type,
            resource_id=row.resource_id,
            action=row.action,
            decision=row.decision,
            reason=row.reason,
            policy_version=row.policy_version,
            created_at=row.created_at,
        )

    def list_audit_events(
        self,
        *,
        tenant_id: str,
        request_id: str | None = None,
        resource_id: str | None = None,
        limit: int = 100,
    ) -> list[AuditRecord]:
        """按租户隔离查询只读审计记录。"""
        stmt = select(AuditEventRow).where(AuditEventRow.tenant_id == tenant_id)
        if request_id:
            stmt = stmt.where(AuditEventRow.request_id == request_id)
        if resource_id:
            stmt = stmt.where(AuditEventRow.resource_id == resource_id)
        stmt = stmt.order_by(AuditEventRow.created_at.desc()).limit(limit)
        return [
            AuditRecord(
                id=row.id,
                tenant_id=row.tenant_id,
                request_id=row.request_id,
                trace_id=row.trace_id,
                actor_id=row.actor_id,
                actor_role=row.actor_role,
                resource_type=row.resource_type,
                resource_id=row.resource_id,
                action=row.action,
                decision=row.decision,
                reason=row.reason,
                policy_version=row.policy_version,
                created_at=row.created_at,
            )
            for row in self.session.scalars(stmt)
        ]

    def commit(self) -> None:
        """提交当前事务（测试事务夹具中由外层连接控制回滚，生产会话中提交）。"""
        self.session.commit()
