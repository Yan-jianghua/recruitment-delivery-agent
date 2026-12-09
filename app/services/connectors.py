"""B1 模拟只读企业连接器（docs/02 ReadConnector 协议 & W28）。

严格遵守企业接入安全基线（docs/05）：
1. 只读同步，绝不向外部系统发起写操作；
2. 返回数据明确标记 source_system="synthetic_ats"（不伪装真实企业接入）；
3. 携带 external_id、as_of、cursor、field_mapping_version 与 warnings；
4. 幂等同步：重复同步两次不产生重复职位或候选人记录；
5. 断线/超时保护：批次同步包裹在数据库保存点内，中途断线立即回滚，不留半成品数据，
   并记录失败错误码与重试次数。
"""

from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy.orm import Session

from app.db.models import (
    CandidateRow,
    ClientCompanyRow,
    ConnectorSyncStateRow,
    JobOrderRow,
    ResumeVersionRow,
)
from app.db.repository import SqlRepository, sha256_text
from app.domain.models import Principal, Reason
from app.observability import utc_now_iso


@dataclass(frozen=True)
class ConnectorResult:
    """docs/02 定义的连接器统一返回契约。"""

    source_system: str
    external_id: str
    object_type: str
    data: dict[str, Any]
    as_of: str
    cursor: str
    field_mapping_version: str
    warnings: list[str]


class ReadConnector(Protocol):
    """只读企业系统连接器协议（docs/02）。"""

    connector_id: str
    version: str

    def fetch(
        self,
        *,
        tenant_id: str,
        object_type: str,
        external_id: str,
        actor_id: str,
    ) -> ConnectorResult: ...


class ConnectorDisconnectedError(Exception):
    """外部只读连接器断线或超时异常。"""


class SyntheticAtsConnector:
    """模拟招聘系统（Synthetic ATS）只读连接器，仅返回合成演示数据。"""

    connector_id = "synthetic-ats-readonly"
    version = "1.0.0"
    source_system = "synthetic_ats"
    field_mapping_version = "map-ats-v1"

    def __init__(self, *, fail_after_items: int | None = None) -> None:
        self._fail_after_items = fail_after_items

    def _dataset_for_tenant(self, tenant_id: str) -> list[dict[str, Any]]:
        """返回按租户隔离的合成外部 ATS 快照（明确标记 synthetic）。"""
        if tenant_id != "tenant-1":
            return []
        return [
            {
                "external_id": "ats-job-101",
                "object_type": "job_order",
                "cursor": "cur-001",
                "data": {
                    "client_company_id": "client-1",
                    "job_order_id": "ats-job-101",
                    "status": "open",
                },
            },
            {
                "external_id": "ats-cand-101",
                "object_type": "candidate",
                "cursor": "cur-002",
                "data": {
                    "candidate_id": "ats-cand-101",
                    "job_order_id": "ats-job-101",
                    "consent_status": "none",
                    "resume_text": (
                        "合成ATS候选人林先生：Python / FastAPI / PostgreSQL 后端开发，6年经验，本科，上海。"
                    ),
                },
            },
            {
                "external_id": "ats-cand-102",
                "object_type": "candidate",
                "cursor": "cur-003",
                "data": {
                    "candidate_id": "ats-cand-102",
                    "job_order_id": "ats-job-101",
                    "consent_status": "none",
                    "resume_text": (
                        "合成ATS候选人周女士：外贸跟单与报关单证，4年经验，英语六级，持有报关员证，深圳。"
                    ),
                },
            },
        ]

    def fetch(
        self,
        *,
        tenant_id: str,
        object_type: str,
        external_id: str,
        actor_id: str,
    ) -> ConnectorResult:
        del actor_id
        for item in self._dataset_for_tenant(tenant_id):
            if (
                item["object_type"] == object_type
                and item["external_id"] == external_id
            ):
                return ConnectorResult(
                    source_system=self.source_system,
                    external_id=external_id,
                    object_type=object_type,
                    data=item["data"],
                    as_of=utc_now_iso(),
                    cursor=item["cursor"],
                    field_mapping_version=self.field_mapping_version,
                    warnings=["synthetic_connector_demo_data"],
                )
        raise LookupError(f"External record {object_type}:{external_id} not found")

    def list_changes(self, *, tenant_id: str) -> list[ConnectorResult]:
        """按批次返回增量快照；如配置了断线点则在中途抛出异常以验证事务回滚。"""
        now = utc_now_iso()
        results: list[ConnectorResult] = []
        for idx, item in enumerate(self._dataset_for_tenant(tenant_id)):
            if self._fail_after_items is not None and idx >= self._fail_after_items:
                raise ConnectorDisconnectedError(
                    f"Synthetic ATS connection dropped at item index {idx}"
                )
            results.append(
                ConnectorResult(
                    source_system=self.source_system,
                    external_id=item["external_id"],
                    object_type=item["object_type"],
                    data=item["data"],
                    as_of=now,
                    cursor=item["cursor"],
                    field_mapping_version=self.field_mapping_version,
                    warnings=["synthetic_connector_demo_data"],
                )
            )
        return results


def sync_readonly_ats(
    session: Session,
    *,
    principal: Principal,
    connector: SyntheticAtsConnector,
) -> dict[str, Any]:
    """执行幂等只读同步：重复同步不重复入库，中途断线原子回滚不留半成品。"""
    now = utc_now_iso()
    state = session.get(
        ConnectorSyncStateRow,
        {"tenant_id": principal.tenant_id, "connector_id": connector.connector_id},
    )
    if state is None:
        state = ConnectorSyncStateRow(
            tenant_id=principal.tenant_id,
            connector_id=connector.connector_id,
            source_system=connector.source_system,
            version=connector.version,
            field_mapping_version=connector.field_mapping_version,
            cursor="cur-000",
            last_success_at=None,
            status="running",
            failure_code=None,
            retry_count=0,
            records_synced=0,
            updated_at=now,
        )
        session.add(state)
    else:
        state.status = "running"
        state.failure_code = None
        state.updated_at = now
    session.flush()

    created_count = 0
    updated_count = 0
    last_cursor = state.cursor

    try:
        with session.begin_nested():
            changes = connector.list_changes(tenant_id=principal.tenant_id)
            for record in changes:
                if record.object_type == "job_order":
                    client_id = str(record.data["client_company_id"])
                    if (
                        session.get(
                            ClientCompanyRow,
                            {"tenant_id": principal.tenant_id, "id": client_id},
                        )
                        is None
                    ):
                        session.add(
                            ClientCompanyRow(
                                tenant_id=principal.tenant_id,
                                id=client_id,
                                name="合成同步客户",
                                status="active",
                            )
                        )
                        session.flush()
                    job_id = str(record.data["job_order_id"])
                    existing_job = session.get(
                        JobOrderRow, {"tenant_id": principal.tenant_id, "id": job_id}
                    )
                    if existing_job is None:
                        session.add(
                            JobOrderRow(
                                tenant_id=principal.tenant_id,
                                id=job_id,
                                client_company_id=client_id,
                                status=str(record.data["status"]),
                            )
                        )
                        created_count += 1
                    else:
                        existing_job.status = str(record.data["status"])
                        updated_count += 1
                    session.flush()
                elif record.object_type == "candidate":
                    cand_id = str(record.data["candidate_id"])
                    job_id = str(record.data["job_order_id"])
                    existing_cand = session.get(
                        CandidateRow, {"tenant_id": principal.tenant_id, "id": cand_id}
                    )
                    if existing_cand is None:
                        session.add(
                            CandidateRow(
                                tenant_id=principal.tenant_id,
                                id=cand_id,
                                job_order_id=job_id,
                                consent_status=str(record.data["consent_status"]),
                                status="active",
                            )
                        )
                        session.flush()
                        created_count += 1
                    else:
                        updated_count += 1

                    resume_text = str(record.data["resume_text"])
                    resume_id = f"resume-{cand_id}-v1"
                    if (
                        session.get(
                            ResumeVersionRow,
                            {"tenant_id": principal.tenant_id, "id": resume_id},
                        )
                        is None
                    ):
                        session.add(
                            ResumeVersionRow(
                                tenant_id=principal.tenant_id,
                                id=resume_id,
                                candidate_id=cand_id,
                                version_no=1,
                                source="job_board",
                                content=resume_text,
                                content_hash=sha256_text(resume_text),
                                status="active",
                            )
                        )
                        session.flush()
                last_cursor = record.cursor
    except ConnectorDisconnectedError:
        # 断线时：子事务已完全回滚，绝不留半成品数据；外层记录故障状态和重试计数
        state.status = "failed"
        state.failure_code = "CONNECTOR_DISCONNECTED"
        state.retry_count += 1
        state.updated_at = utc_now_iso()
        SqlRepository(session).write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="connector",
            resource_id=connector.connector_id,
            action="connector_sync",
            decision="error",
            reason="connector_disconnected",
            detail={"retry_count": state.retry_count},
        )
        session.flush()
        raise

    state.cursor = last_cursor
    state.status = "succeeded"
    state.last_success_at = utc_now_iso()
    state.records_synced = created_count + updated_count
    state.updated_at = utc_now_iso()
    SqlRepository(session).write_audit_event(
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        actor_role=principal.role.value,
        resource_type="connector",
        resource_id=connector.connector_id,
        action="connector_sync",
        decision="allow",
        reason=Reason.ALLOWED.value,
        detail={
            "source_system": connector.source_system,
            "created": created_count,
            "updated": updated_count,
            "cursor": last_cursor,
        },
    )
    session.flush()
    return {
        "connector_id": state.connector_id,
        "source_system": state.source_system,
        "version": state.version,
        "field_mapping_version": state.field_mapping_version,
        "status": state.status,
        "cursor": state.cursor,
        "created": created_count,
        "updated": updated_count,
        "last_success_at": state.last_success_at,
        "warnings": ["synthetic_connector_demo_data"],
    }
