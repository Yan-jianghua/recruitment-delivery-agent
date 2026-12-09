"""add audit, rag, connector, agent, and approval tables

Revision ID: 8f3a1c9e4b20
Revises: 30e0d9b87d1d
Create Date: 2026-12-09 08:00:00.000000+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "8f3a1c9e4b20"
down_revision: str | Sequence[str] | None = "30e0d9b87d1d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """升级数据库结构：新增审计、职位解析、RAG 文档、连接器、Agent 与审批表。"""
    op.create_table(
        "audit_events",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("trace_id", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=False),
        sa.Column("actor_role", sa.Text(), nullable=False),
        sa.Column("resource_type", sa.Text(), nullable=False),
        sa.Column("resource_id", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("policy_version", sa.Text(), nullable=False),
        sa.Column("detail_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "decision IN ('allow', 'deny', 'error', 'executed', 'compensated')",
            name=op.f("audit_events_decision_check"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("audit_events_pkey")),
    )
    op.create_index(
        "ix_audit_events_tenant_request",
        "audit_events",
        ["tenant_id", "request_id"],
        unique=False,
    )

    op.create_table(
        "job_requirements",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("job_order_id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("raw_jd", sa.Text(), nullable=False),
        sa.Column("must_have_skills_json", sa.Text(), nullable=False),
        sa.Column("nice_to_have_skills_json", sa.Text(), nullable=False),
        sa.Column("min_years", sa.Integer(), nullable=False),
        sa.Column("education", sa.Text(), nullable=False),
        sa.Column("location", sa.Text(), nullable=False),
        sa.Column("salary_range", sa.Text(), nullable=False),
        sa.Column("shift_info", sa.Text(), nullable=False),
        sa.Column("language_req", sa.Text(), nullable=False),
        sa.Column("certifications_json", sa.Text(), nullable=False),
        sa.Column("forbidden_conditions_json", sa.Text(), nullable=False),
        sa.Column("pending_confirmation_json", sa.Text(), nullable=False),
        sa.Column("field_sources_json", sa.Text(), nullable=False),
        sa.Column("client_confirmed", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "min_years >= 0", name=op.f("job_requirements_min_years_check")
        ),
        sa.CheckConstraint("version >= 1", name=op.f("job_requirements_version_check")),
        sa.ForeignKeyConstraint(
            ["tenant_id", "job_order_id"],
            ["job_orders.tenant_id", "job_orders.id"],
            name=op.f("job_requirements_tenant_id_job_order_id_fkey"),
        ),
        sa.PrimaryKeyConstraint("tenant_id", "id", name=op.f("job_requirements_pkey")),
    )

    op.create_table(
        "documents",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("source_system", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("classification", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "classification IN ('internal', 'confidential', 'restricted')",
            name=op.f("documents_classification_check"),
        ),
        sa.CheckConstraint(
            "status IN ('received', 'parsing', 'indexing', 'ready', 'failed', 'revoked')",
            name=op.f("documents_status_check"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("documents_tenant_id_fkey")
        ),
        sa.PrimaryKeyConstraint("tenant_id", "id", name=op.f("documents_pkey")),
    )

    op.create_table(
        "document_versions",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("document_id", sa.Text(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("storage_key", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("normalized_text", sa.Text(), nullable=False),
        sa.Column("line_count", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("as_of", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "line_count >= 1", name=op.f("document_versions_line_count_check")
        ),
        sa.CheckConstraint(
            "status IN ('active', 'revoked', 'failed')",
            name=op.f("document_versions_status_check"),
        ),
        sa.CheckConstraint(
            "version_no >= 1", name=op.f("document_versions_version_no_check")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.id"],
            name=op.f("document_versions_tenant_id_document_id_fkey"),
        ),
        sa.PrimaryKeyConstraint("tenant_id", "id", name=op.f("document_versions_pkey")),
        sa.UniqueConstraint(
            "tenant_id",
            "document_id",
            "version_no",
            name=op.f("document_versions_tenant_id_document_id_version_no_key"),
        ),
    )

    op.create_table(
        "document_acls",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("document_id", sa.Text(), nullable=False),
        sa.Column("subject_type", sa.Text(), nullable=False),
        sa.Column("subject_id", sa.Text(), nullable=False),
        sa.Column("permission", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "permission IN ('read')", name=op.f("document_acls_permission_check")
        ),
        sa.CheckConstraint(
            "status IN ('active', 'revoked')", name=op.f("document_acls_status_check")
        ),
        sa.CheckConstraint(
            "subject_type IN ('user')", name=op.f("document_acls_subject_type_check")
        ),
        sa.CheckConstraint("version >= 1", name=op.f("document_acls_version_check")),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.id"],
            name=op.f("document_acls_tenant_id_document_id_fkey"),
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id",
            "document_id",
            "subject_type",
            "subject_id",
            "permission",
            name=op.f("document_acls_pkey"),
        ),
    )

    op.create_table(
        "document_chunks",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("document_id", sa.Text(), nullable=False),
        sa.Column("version_id", sa.Text(), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("span_hash", sa.Text(), nullable=False),
        sa.Column("embedding_json", sa.Text(), nullable=False),
        sa.Column("candidate_id", sa.Text(), nullable=True),
        sa.Column("job_order_id", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "end_line >= start_line", name=op.f("document_chunks_end_line_check")
        ),
        sa.CheckConstraint(
            "start_line >= 1", name=op.f("document_chunks_start_line_check")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.id"],
            name=op.f("document_chunks_tenant_id_document_id_fkey"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "version_id"],
            ["document_versions.tenant_id", "document_versions.id"],
            name=op.f("document_chunks_tenant_id_version_id_fkey"),
        ),
        sa.PrimaryKeyConstraint("tenant_id", "id", name=op.f("document_chunks_pkey")),
    )
    op.create_index(
        "ix_document_chunks_tenant_doc",
        "document_chunks",
        ["tenant_id", "document_id"],
        unique=False,
    )

    # PostgreSQL 环境下若已安装 pgvector 扩展，自动创建 vector(64) 列与 HNSW 索引及全文索引
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        has_vector = bind.execute(
            sa.text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
        ).first()
        if has_vector is not None:
            op.execute("CREATE EXTENSION IF NOT EXISTS vector")
            op.execute(
                "ALTER TABLE document_chunks ADD COLUMN embedding_vec vector(64)"
            )
            op.execute(
                "CREATE INDEX ix_document_chunks_embedding_hnsw "
                "ON document_chunks USING hnsw (embedding_vec vector_cosine_ops)"
            )
        op.execute(
            "CREATE INDEX ix_document_chunks_fts "
            "ON document_chunks USING gin (to_tsvector('simple', text))"
        )

    op.create_table(
        "ingestion_jobs",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("document_id", sa.Text(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("lease_owner", sa.Text(), nullable=False),
        sa.Column("lease_version", sa.Integer(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("attempts >= 0", name=op.f("ingestion_jobs_attempts_check")),
        sa.CheckConstraint(
            "lease_version >= 1", name=op.f("ingestion_jobs_lease_version_check")
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'received', 'parsing', 'indexing', 'ready', 'failed', 'cancelled')",
            name=op.f("ingestion_jobs_status_check"),
        ),
        sa.PrimaryKeyConstraint("tenant_id", "id", name=op.f("ingestion_jobs_pkey")),
    )

    op.create_table(
        "connector_sync_states",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("connector_id", sa.Text(), nullable=False),
        sa.Column("source_system", sa.Text(), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.Column("field_mapping_version", sa.Text(), nullable=False),
        sa.Column("cursor", sa.Text(), nullable=False),
        sa.Column("last_success_at", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("failure_code", sa.Text(), nullable=True),
        sa.Column("retry_count", sa.Integer(), nullable=False),
        sa.Column("records_synced", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "records_synced >= 0",
            name=op.f("connector_sync_states_records_synced_check"),
        ),
        sa.CheckConstraint(
            "retry_count >= 0", name=op.f("connector_sync_states_retry_count_check")
        ),
        sa.CheckConstraint(
            "status IN ('idle', 'running', 'succeeded', 'failed')",
            name=op.f("connector_sync_states_status_check"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("connector_sync_states_tenant_id_fkey"),
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id", "connector_id", name=op.f("connector_sync_states_pkey")
        ),
    )

    op.create_table(
        "agent_runs",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("job_order_id", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("current_step", sa.Text(), nullable=False),
        sa.Column("step_count", sa.Integer(), nullable=False),
        sa.Column("max_steps", sa.Integer(), nullable=False),
        sa.Column("total_cost_usd", sa.Float(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("state_json", sa.Text(), nullable=False),
        sa.Column("result_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("max_steps >= 1", name=op.f("agent_runs_max_steps_check")),
        sa.CheckConstraint(
            "status IN ('running', 'awaiting_approval', 'completed', 'failed', 'rejected')",
            name=op.f("agent_runs_status_check"),
        ),
        sa.CheckConstraint("step_count >= 0", name=op.f("agent_runs_step_count_check")),
        sa.PrimaryKeyConstraint("tenant_id", "id", name=op.f("agent_runs_pkey")),
    )

    op.create_table(
        "agent_checkpoints",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("step_no", sa.Integer(), nullable=False),
        sa.Column("node_name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("state_snapshot_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "step_no >= 1", name=op.f("agent_checkpoints_step_no_check")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "run_id"],
            ["agent_runs.tenant_id", "agent_runs.id"],
            name=op.f("agent_checkpoints_tenant_id_run_id_fkey"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("agent_checkpoints_pkey")),
        sa.UniqueConstraint(
            "tenant_id",
            "run_id",
            "step_no",
            name=op.f("agent_checkpoints_tenant_id_run_id_step_no_key"),
        ),
    )

    op.create_table(
        "approval_requests",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("payload_hash", sa.Text(), nullable=False),
        sa.Column("action_type", sa.Text(), nullable=False),
        sa.Column("target_system", sa.Text(), nullable=False),
        sa.Column("target_resource_type", sa.Text(), nullable=False),
        sa.Column("target_resource_id", sa.Text(), nullable=False),
        sa.Column("object_version", sa.Integer(), nullable=False),
        sa.Column("policy_version", sa.Text(), nullable=False),
        sa.Column("preview_json", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("requested_by", sa.Text(), nullable=False),
        sa.Column("approved_by", sa.Text(), nullable=True),
        sa.Column("decision_comment", sa.Text(), nullable=True),
        sa.Column("execution_result_json", sa.Text(), nullable=True),
        sa.Column("compensation_result_json", sa.Text(), nullable=True),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "action_type IN ('add_to_shortlist', 'create_follow_up_task', 'send_recommendation_preview')",
            name=op.f("approval_requests_action_type_check"),
        ),
        sa.CheckConstraint(
            "object_version >= 1", name=op.f("approval_requests_object_version_check")
        ),
        sa.CheckConstraint(
            "status IN ('pending_approval', 'approved', 'rejected', 'executed', 'verified', 'compensated', 'failed')",
            name=op.f("approval_requests_status_check"),
        ),
        sa.PrimaryKeyConstraint("tenant_id", "id", name=op.f("approval_requests_pkey")),
        sa.UniqueConstraint(
            "tenant_id",
            "idempotency_key",
            name=op.f("approval_requests_tenant_id_idempotency_key_key"),
        ),
    )

    op.create_table(
        "shortlist_entries",
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("job_order_id", sa.Text(), nullable=False),
        sa.Column("candidate_id", sa.Text(), nullable=False),
        sa.Column("approval_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("recommendation_summary", sa.Text(), nullable=False),
        sa.Column("citations_json", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "status IN ('active', 'reverted')",
            name=op.f("shortlist_entries_status_check"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "candidate_id"],
            ["candidates.tenant_id", "candidates.id"],
            name=op.f("shortlist_entries_tenant_id_candidate_id_fkey"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "job_order_id"],
            ["job_orders.tenant_id", "job_orders.id"],
            name=op.f("shortlist_entries_tenant_id_job_order_id_fkey"),
        ),
        sa.PrimaryKeyConstraint("tenant_id", "id", name=op.f("shortlist_entries_pkey")),
    )


def downgrade() -> None:
    """降级数据库结构：按外键依赖逆序删除新增的 12 张表。"""
    op.drop_table("shortlist_entries")
    op.drop_table("approval_requests")
    op.drop_table("agent_checkpoints")
    op.drop_table("agent_runs")
    op.drop_table("connector_sync_states")
    op.drop_table("ingestion_jobs")
    op.drop_index("ix_document_chunks_tenant_doc", table_name="document_chunks")
    op.drop_table("document_chunks")
    op.drop_table("document_acls")
    op.drop_table("document_versions")
    op.drop_table("documents")
    op.drop_table("job_requirements")
    op.drop_index("ix_audit_events_tenant_request", table_name="audit_events")
    op.drop_table("audit_events")
