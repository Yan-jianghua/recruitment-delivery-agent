"""数据库表模型：每个类代表一张表，类的每个对象代表表里的一行。

表的设计分两批：
1. 基础 B0 九张表（见 docs/10_B0数据表设计.md，对应首个迁移 30e0d9b87d1d）：
   tenants、users、client_companies、job_orders、candidates、
   consent_records、resume_versions、resource_acls、job_order_members。
2. 完整 B0~B3 业务与治理表（对应第二个迁移 8f3a1c9e4b20）：
   audit_events、job_requirements、documents、document_versions、document_acls、
   document_chunks、ingestion_jobs、connector_sync_states、agent_runs、
   agent_checkpoints、approval_requests、shortlist_entries。
"""

from typing import ClassVar

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    MetaData,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# 约束命名规则，与 PostgreSQL 默认命名习惯对齐，便于 Alembic 升级与降级定位约束
NAMING_CONVENTION = {
    "pk": "%(table_name)s_pkey",
    "fk": "%(table_name)s_%(column_0_N_name)s_fkey",
    "uq": "%(table_name)s_%(column_0_N_name)s_key",
    "ck": "%(table_name)s_%(constraint_name)s_check",
}


class Base(DeclarativeBase):
    """所有表模型的共同父类。"""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    # 标注成 Mapped[str] 的列统一建成 text 类型
    type_annotation_map: ClassVar = {str: Text()}


# =====================================================================
# 第一批：基础 B0 九张表（RDA-B0-001）
# =====================================================================


class TenantRow(Base):
    """tenants 表：招聘公司（租户）。"""

    __tablename__ = "tenants"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'disabled')", name="status"),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    status: Mapped[str]


class UserRow(Base):
    """users 表：招聘公司的员工（招聘顾问、项目管理员）。"""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('recruiter', 'project_admin')", name="role"),
        CheckConstraint("status IN ('active', 'disabled')", name="status"),
    )

    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    role: Mapped[str]
    status: Mapped[str]


class ClientCompanyRow(Base):
    """client_companies 表：客户公司（把职位交给招聘公司去招人的甲方）。"""

    __tablename__ = "client_companies"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'disabled')", name="status"),
    )

    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    status: Mapped[str]


class JobOrderRow(Base):
    """job_orders 表：职位订单，也就是代码里说的客户项目。"""

    __tablename__ = "job_orders"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "client_company_id"],
            ["client_companies.tenant_id", "client_companies.id"],
        ),
        CheckConstraint("status IN ('open', 'closed')", name="status"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    client_company_id: Mapped[str]
    status: Mapped[str]


class CandidateRow(Base):
    """candidates 表：候选人。不放姓名、电话，这些只写在简历正文里。"""

    __tablename__ = "candidates"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "job_order_id"],
            ["job_orders.tenant_id", "job_orders.id"],
        ),
        CheckConstraint(
            "consent_status IN ('none', 'active', 'withdrawn')", name="consent_status"
        ),
        CheckConstraint("status IN ('active', 'archived')", name="status"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    job_order_id: Mapped[str]
    consent_status: Mapped[str]
    status: Mapped[str]


class ConsentRecordRow(Base):
    """consent_records 表：同意记录。门卫第 4 关（RDA-004、RDA-005）查这张表。"""

    __tablename__ = "consent_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "candidate_id"],
            ["candidates.tenant_id", "candidates.id"],
        ),
        # 唯一约束：同一个候选人、同一个用途、同一版只能有一行（RDA-008 幂等保障）
        UniqueConstraint("tenant_id", "candidate_id", "purpose", "version"),
        CheckConstraint("purpose IN ('resume_review')", name="purpose"),
        CheckConstraint("scope IN ('tenant')", name="scope"),
        CheckConstraint("status IN ('active', 'withdrawn')", name="status"),
        CheckConstraint("version >= 1", name="version"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    candidate_id: Mapped[str]
    purpose: Mapped[str]
    scope: Mapped[str]
    status: Mapped[str]
    version: Mapped[int]


class ResumeVersionRow(Base):
    """resume_versions 表：简历版本。"""

    __tablename__ = "resume_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "candidate_id"],
            ["candidates.tenant_id", "candidates.id"],
        ),
        UniqueConstraint("tenant_id", "candidate_id", "version_no"),
        CheckConstraint("version_no >= 1", name="version_no"),
        CheckConstraint("source IN ('upload', 'job_board')", name="source"),
        CheckConstraint("status IN ('active', 'archived')", name="status"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    candidate_id: Mapped[str]
    version_no: Mapped[int]
    source: Mapped[str]
    content: Mapped[str]
    content_hash: Mapped[str]
    status: Mapped[str]


class ResourceAclRow(Base):
    """resource_acls 表：授权记录。门卫第 3 关（RDA-006）查这张表。"""

    __tablename__ = "resource_acls"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "subject_id"],
            ["users.tenant_id", "users.id"],
        ),
        CheckConstraint("resource_type IN ('candidate')", name="resource_type"),
        CheckConstraint("action IN ('read_resume')", name="action"),
        CheckConstraint("status IN ('active', 'revoked')", name="status"),
        CheckConstraint("version >= 1", name="version"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    resource_type: Mapped[str] = mapped_column(primary_key=True)
    resource_id: Mapped[str] = mapped_column(primary_key=True)
    subject_id: Mapped[str] = mapped_column(primary_key=True)
    action: Mapped[str] = mapped_column(primary_key=True)
    status: Mapped[str]
    version: Mapped[int]


class JobOrderMemberRow(Base):
    """job_order_members 表：项目成员。门卫第 2 关（RDA-003）查这张表。"""

    __tablename__ = "job_order_members"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "job_order_id"],
            ["job_orders.tenant_id", "job_orders.id"],
        ),
        ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["users.tenant_id", "users.id"],
        ),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    job_order_id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(primary_key=True)


# =====================================================================
# 第二批：审计、职位解析、权限治理 RAG、连接器、Agent 与受控写入表
# =====================================================================


class AuditEventRow(Base):
    """audit_events 表：追加写（不可修改）的统一安全与业务审计事件。

    禁止记录访问令牌、密钥或简历/文档正文全文。
    """

    __tablename__ = "audit_events"
    __table_args__ = (
        CheckConstraint(
            "decision IN ('allow', 'deny', 'error', 'executed', 'compensated')",
            name="decision",
        ),
        Index("ix_audit_events_tenant_request", "tenant_id", "request_id"),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    tenant_id: Mapped[str]
    request_id: Mapped[str]
    trace_id: Mapped[str]
    actor_id: Mapped[str]
    actor_role: Mapped[str]
    resource_type: Mapped[str]
    resource_id: Mapped[str]
    action: Mapped[str]
    decision: Mapped[str]
    reason: Mapped[str]
    policy_version: Mapped[str]
    detail_json: Mapped[str]
    created_at: Mapped[str]


class JobRequirementRow(Base):
    """job_requirements 表：结构化职位解析结果（HR-01 / W16）。"""

    __tablename__ = "job_requirements"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "job_order_id"],
            ["job_orders.tenant_id", "job_orders.id"],
        ),
        CheckConstraint("min_years >= 0", name="min_years"),
        CheckConstraint("version >= 1", name="version"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    job_order_id: Mapped[str]
    title: Mapped[str]
    raw_jd: Mapped[str]
    must_have_skills_json: Mapped[str]
    nice_to_have_skills_json: Mapped[str]
    min_years: Mapped[int]
    education: Mapped[str]
    location: Mapped[str]
    salary_range: Mapped[str]
    shift_info: Mapped[str]
    language_req: Mapped[str]
    certifications_json: Mapped[str]
    forbidden_conditions_json: Mapped[str]
    pending_confirmation_json: Mapped[str]
    field_sources_json: Mapped[str]
    client_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    version: Mapped[int]
    created_at: Mapped[str]


class DocumentRow(Base):
    """documents 表：知识库文档主表（docs/02 ADR-03 & 状态机）。"""

    __tablename__ = "documents"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        CheckConstraint(
            "status IN ('received', 'parsing', 'indexing', 'ready', 'failed', 'revoked')",
            name="status",
        ),
        CheckConstraint(
            "classification IN ('internal', 'confidential', 'restricted')",
            name="classification",
        ),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    title: Mapped[str]
    source_system: Mapped[str]
    status: Mapped[str]
    classification: Mapped[str]
    created_by: Mapped[str]
    created_at: Mapped[str]
    updated_at: Mapped[str]


class DocumentVersionRow(Base):
    """document_versions 表：不可变文档版本，保存规范化文本与内容哈希。"""

    __tablename__ = "document_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.id"],
        ),
        UniqueConstraint("tenant_id", "document_id", "version_no"),
        CheckConstraint("version_no >= 1", name="version_no"),
        CheckConstraint("line_count >= 1", name="line_count"),
        CheckConstraint(
            "status IN ('active', 'revoked', 'failed')",
            name="status",
        ),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    document_id: Mapped[str]
    version_no: Mapped[int]
    storage_key: Mapped[str]
    content_hash: Mapped[str]
    normalized_text: Mapped[str]
    line_count: Mapped[int]
    status: Mapped[str]
    error_message: Mapped[str | None]
    as_of: Mapped[str]
    created_at: Mapped[str]


class DocumentAclRow(Base):
    """document_acls 表：文档级阅读授权。管理员不自动获得正文阅读权。"""

    __tablename__ = "document_acls"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.id"],
        ),
        CheckConstraint("subject_type IN ('user')", name="subject_type"),
        CheckConstraint("permission IN ('read')", name="permission"),
        CheckConstraint("status IN ('active', 'revoked')", name="status"),
        CheckConstraint("version >= 1", name="version"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    document_id: Mapped[str] = mapped_column(primary_key=True)
    subject_type: Mapped[str] = mapped_column(primary_key=True)
    subject_id: Mapped[str] = mapped_column(primary_key=True)
    permission: Mapped[str] = mapped_column(primary_key=True)
    status: Mapped[str]
    version: Mapped[int]
    updated_at: Mapped[str]


class DocumentChunkRow(Base):
    """document_chunks 表：按行号定位的可检索片段，保存行范围、span_hash 与向量。"""

    __tablename__ = "document_chunks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.id"],
        ),
        ForeignKeyConstraint(
            ["tenant_id", "version_id"],
            ["document_versions.tenant_id", "document_versions.id"],
        ),
        CheckConstraint("start_line >= 1", name="start_line"),
        CheckConstraint("end_line >= start_line", name="end_line"),
        Index("ix_document_chunks_tenant_doc", "tenant_id", "document_id"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    document_id: Mapped[str]
    version_id: Mapped[str]
    chunk_index: Mapped[int]
    start_line: Mapped[int]
    end_line: Mapped[int]
    text: Mapped[str]
    span_hash: Mapped[str]
    embedding_json: Mapped[str]
    # 候选人简历分块时绑定 candidate_id 和 job_order_id，供 HR-02/W25 候选人证据检索使用
    candidate_id: Mapped[str | None]
    job_order_id: Mapped[str | None]
    created_at: Mapped[str]


class IngestionJobRow(Base):
    """ingestion_jobs 表：后台导入任务状态机，支持租约防覆盖与失败恢复（RDA-B0-10）。"""

    __tablename__ = "ingestion_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'received', 'parsing', 'indexing', 'ready', 'failed', 'cancelled')",
            name="status",
        ),
        CheckConstraint("lease_version >= 1", name="lease_version"),
        CheckConstraint("attempts >= 0", name="attempts"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    document_id: Mapped[str]
    version_no: Mapped[int]
    status: Mapped[str]
    lease_owner: Mapped[str]
    lease_version: Mapped[int]
    attempts: Mapped[int]
    error_message: Mapped[str | None]
    created_at: Mapped[str]
    updated_at: Mapped[str]


class ConnectorSyncStateRow(Base):
    """connector_sync_states 表：B1 模拟只读连接器的游标、映射版本与故障状态。"""

    __tablename__ = "connector_sync_states"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        CheckConstraint(
            "status IN ('idle', 'running', 'succeeded', 'failed')",
            name="status",
        ),
        CheckConstraint("retry_count >= 0", name="retry_count"),
        CheckConstraint("records_synced >= 0", name="records_synced"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    connector_id: Mapped[str] = mapped_column(primary_key=True)
    source_system: Mapped[str]
    version: Mapped[str]
    field_mapping_version: Mapped[str]
    cursor: Mapped[str]
    last_success_at: Mapped[str | None]
    status: Mapped[str]
    failure_code: Mapped[str | None]
    retry_count: Mapped[int]
    records_synced: Mapped[int]
    updated_at: Mapped[str]


class AgentRunRow(Base):
    """agent_runs 表：招聘交付 Agent 的运行主记录（W30 / W34）。"""

    __tablename__ = "agent_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'awaiting_approval', 'completed', 'failed', 'rejected')",
            name="status",
        ),
        CheckConstraint("step_count >= 0", name="step_count"),
        CheckConstraint("max_steps >= 1", name="max_steps"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    job_order_id: Mapped[str]
    actor_id: Mapped[str]
    status: Mapped[str]
    current_step: Mapped[str]
    step_count: Mapped[int]
    max_steps: Mapped[int]
    total_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    request_id: Mapped[str]
    state_json: Mapped[str]
    result_json: Mapped[str]
    created_at: Mapped[str]
    updated_at: Mapped[str]


class AgentCheckpointRow(Base):
    """agent_checkpoints 表：LangGraph 风格的状态检查点，支持中断与重启恢复（W34）。"""

    __tablename__ = "agent_checkpoints"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "run_id"],
            ["agent_runs.tenant_id", "agent_runs.id"],
        ),
        UniqueConstraint("tenant_id", "run_id", "step_no"),
        CheckConstraint("step_no >= 1", name="step_no"),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    tenant_id: Mapped[str]
    run_id: Mapped[str]
    step_no: Mapped[int]
    node_name: Mapped[str]
    status: Mapped[str]
    state_snapshot_json: Mapped[str]
    created_at: Mapped[str]


class ApprovalRequestRow(Base):
    """approval_requests 表：B3 受控写入审批单（plan→preview→approve→execute→verify→compensate）。"""

    __tablename__ = "approval_requests"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key"),
        CheckConstraint(
            "action_type IN ('add_to_shortlist', 'create_follow_up_task', 'send_recommendation_preview')",
            name="action_type",
        ),
        CheckConstraint(
            "status IN ('pending_approval', 'approved', 'rejected', 'executed', 'verified', 'compensated', 'failed')",
            name="status",
        ),
        CheckConstraint("object_version >= 1", name="object_version"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    idempotency_key: Mapped[str]
    payload_hash: Mapped[str]
    action_type: Mapped[str]
    target_system: Mapped[str]
    target_resource_type: Mapped[str]
    target_resource_id: Mapped[str]
    object_version: Mapped[int]
    policy_version: Mapped[str]
    preview_json: Mapped[str]
    status: Mapped[str]
    requested_by: Mapped[str]
    approved_by: Mapped[str | None]
    decision_comment: Mapped[str | None]
    execution_result_json: Mapped[str | None]
    compensation_result_json: Mapped[str | None]
    request_id: Mapped[str]
    created_at: Mapped[str]
    updated_at: Mapped[str]


class ShortlistEntryRow(Base):
    """shortlist_entries 表：受控写入的目标业务表，仅通过审批执行写入，并支持幂等补偿回滚。"""

    __tablename__ = "shortlist_entries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "job_order_id"],
            ["job_orders.tenant_id", "job_orders.id"],
        ),
        ForeignKeyConstraint(
            ["tenant_id", "candidate_id"],
            ["candidates.tenant_id", "candidates.id"],
        ),
        CheckConstraint("status IN ('active', 'reverted')", name="status"),
    )

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    job_order_id: Mapped[str]
    candidate_id: Mapped[str]
    approval_id: Mapped[str]
    status: Mapped[str]
    recommendation_summary: Mapped[str]
    citations_json: Mapped[str]
    created_by: Mapped[str]
    created_at: Mapped[str]
    updated_at: Mapped[str]
