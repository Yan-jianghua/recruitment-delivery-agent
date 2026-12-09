"""B1 模拟只读企业连接器接口（W28）。

- POST /api/v1/connectors/ats/sync：触发只读同步（仅 project_admin 可触发）
- GET  /api/v1/connectors/ats/status：查询同步游标、映射版本与故障状态
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import get_current_principal
from app.db.models import ConnectorSyncStateRow
from app.db.session import get_session
from app.domain.models import Principal, Role
from app.services.connectors import (
    ConnectorDisconnectedError,
    SyntheticAtsConnector,
    sync_readonly_ats,
)

router = APIRouter()


class ConnectorSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 供断线故障演练测试使用：正常请求为 None
    simulate_disconnect_at: int | None = Field(default=None, ge=0, le=10)


@router.post("/connectors/ats/sync")
def trigger_ats_sync(
    body: ConnectorSyncRequest,
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """仅管理员可触发只读 ATS 连接器同步；断线返回 503 且不留半成品数据。"""
    if principal.role != Role.PROJECT_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only project_admin can trigger connector sync",
        )

    connector = SyntheticAtsConnector(fail_after_items=body.simulate_disconnect_at)
    try:
        result = sync_readonly_ats(session, principal=principal, connector=connector)
    except ConnectorDisconnectedError as exc:
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Read-only ATS connector disconnected; batch rolled back",
        ) from exc

    session.commit()
    return result


@router.get("/connectors/ats/status")
def get_ats_sync_status(
    principal: Annotated[Principal, Depends(get_current_principal)],
    session: Annotated[Session, Depends(get_session)],
) -> dict[str, Any]:
    """查询本租户模拟只读 ATS 连接器的最新同步状态。"""
    state = session.get(
        ConnectorSyncStateRow,
        {
            "tenant_id": principal.tenant_id,
            "connector_id": SyntheticAtsConnector.connector_id,
        },
    )
    if state is None:
        return {
            "connector_id": SyntheticAtsConnector.connector_id,
            "source_system": SyntheticAtsConnector.source_system,
            "status": "idle",
            "cursor": "cur-000",
            "retry_count": 0,
            "records_synced": 0,
        }
    return {
        "connector_id": state.connector_id,
        "source_system": state.source_system,
        "version": state.version,
        "field_mapping_version": state.field_mapping_version,
        "status": state.status,
        "cursor": state.cursor,
        "failure_code": state.failure_code,
        "retry_count": state.retry_count,
        "records_synced": state.records_synced,
        "last_success_at": state.last_success_at,
        "updated_at": state.updated_at,
    }
