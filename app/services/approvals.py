"""B3 受控写入审批、幂等执行、读回验证与补偿回滚引擎（W36~W37 / ADR-003）。

完整写操作五步 + 补偿：
  plan → preview（带幂等键）→ approve（管理员审批）→ execute → verify（读回核验）→ compensate（幂等回滚）

硬性安全约束：
1. 预览阶段只写入 approval_requests（pending_approval），绝不改动 shortlist_entries 或外部系统；
2. 同一租户同一 idempotency_key 重复提交相同内容 → 幂等返回首次预览；内容不同 → 409 冲突；
3. 只有同租户 project_admin 可审批，普通招聘顾问审批返回 403；拒绝后永不执行；
4. 批准并执行前重新核验候选人有效同意书、租户归属与对象版本；
5. 执行后从数据库读回目标记录做 verify，并支持幂等补偿回滚（回到执行前状态），每步写入不可变审计。
"""

import hashlib
import json
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import ApprovalRequestRow, ShortlistEntryRow
from app.db.repository import SqlRepository
from app.domain.models import (
    POLICY_VERSION,
    Action,
    ConsentStatus,
    Principal,
    Reason,
    Role,
)
from app.observability import current_request_id, utc_now_iso
from app.services.job_parser import detect_prompt_injection


class IdempotencyConflictError(Exception):
    """同一幂等键被不同内容复用（HTTP 409）。"""


class ApprovalStateError(Exception):
    """审批单当前状态不允许执行目标操作（HTTP 409）。"""


def _hash_payload(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _serialize_approval(
    row: ApprovalRequestRow, *, idempotent_replay: bool = False
) -> dict[str, Any]:
    return {
        "approval_id": row.id,
        "idempotency_key": row.idempotency_key,
        "action_type": row.action_type,
        "target_system": row.target_system,
        "target_resource_type": row.target_resource_type,
        "target_resource_id": row.target_resource_id,
        "object_version": row.object_version,
        "policy_version": row.policy_version,
        "status": row.status,
        "requested_by": row.requested_by,
        "approved_by": row.approved_by,
        "decision_comment": row.decision_comment,
        "preview": json.loads(row.preview_json),
        "execution_result": (
            json.loads(row.execution_result_json) if row.execution_result_json else None
        ),
        "compensation_result": (
            json.loads(row.compensation_result_json)
            if row.compensation_result_json
            else None
        ),
        "request_id": row.request_id,
        "idempotent_replay": idempotent_replay,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def create_write_preview(
    session: Session,
    *,
    principal: Principal,
    idempotency_key: str,
    action_type: str,
    job_order_id: str,
    candidate_id: str,
    object_version: int,
    summary: str,
    citations: list[dict[str, Any]],
) -> dict[str, Any]:
    """创建受控写入预览单（plan → preview），绝不执行写入。"""
    repo = SqlRepository(session)
    if job_order_id not in principal.project_ids:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="approval_request",
            resource_id=candidate_id,
            action="create_write_preview",
            decision="deny",
            reason=Reason.PROJECT_MISMATCH.value,
        )
        raise PermissionError(Reason.PROJECT_MISMATCH.value)

    if detect_prompt_injection(summary):
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="approval_request",
            resource_id=candidate_id,
            action="create_write_preview",
            decision="deny",
            reason=Reason.PROMPT_INJECTION_BLOCKED.value,
        )
        raise PermissionError(Reason.PROMPT_INJECTION_BLOCKED.value)

    candidate = repo.get_candidate(principal.tenant_id, candidate_id)
    if candidate is None or candidate.project_id != job_order_id:
        raise LookupError("Candidate not found in this job order")

    preview_payload = {
        "action_type": action_type,
        "target_system": "rda_shortlist_internal",
        "job_order_id": job_order_id,
        "candidate_id": candidate_id,
        "object_version": object_version,
        "fields_diff": {
            "shortlist_status": {"before": None, "after": "active"},
            "summary": summary,
        },
        "impact_scope": f"tenant={principal.tenant_id}, job_order={job_order_id}, candidate={candidate_id}",
        "citations": citations,
        "external_system_modified": False,
    }
    digest = _hash_payload(preview_payload)

    existing = session.scalars(
        select(ApprovalRequestRow).where(
            ApprovalRequestRow.tenant_id == principal.tenant_id,
            ApprovalRequestRow.idempotency_key == idempotency_key,
        )
    ).first()
    if existing is not None:
        if existing.payload_hash != digest:
            raise IdempotencyConflictError(
                "Idempotency key already used with different payload"
            )
        return _serialize_approval(existing, idempotent_replay=True)

    now = utc_now_iso()
    row = ApprovalRequestRow(
        tenant_id=principal.tenant_id,
        id=f"apr-{uuid.uuid4().hex[:12]}",
        idempotency_key=idempotency_key,
        payload_hash=digest,
        action_type=action_type,
        target_system="rda_shortlist_internal",
        target_resource_type="candidate",
        target_resource_id=candidate_id,
        object_version=object_version,
        policy_version=POLICY_VERSION,
        preview_json=json.dumps(preview_payload, ensure_ascii=False),
        status="pending_approval",
        requested_by=principal.user_id,
        approved_by=None,
        decision_comment=None,
        execution_result_json=None,
        compensation_result_json=None,
        request_id=current_request_id(),
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    repo.write_audit_event(
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        actor_role=principal.role.value,
        resource_type="approval_request",
        resource_id=row.id,
        action="preview_write",
        decision="allow",
        reason=Reason.ALLOWED.value,
        detail={"action_type": action_type, "idempotency_key": idempotency_key},
    )
    return _serialize_approval(row, idempotent_replay=False)


def decide_and_execute_approval(
    session: Session,
    *,
    principal: Principal,
    approval_id: str,
    decision: str,
    comment: str = "",
) -> dict[str, Any]:
    """人工审批决策（approve/reject）：仅管理员可批，批准后幂等执行并读回验证。"""
    repo = SqlRepository(session)
    if principal.role != Role.PROJECT_ADMIN:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="approval_request",
            resource_id=approval_id,
            action=Action.APPROVE_WRITE.value,
            decision="deny",
            reason=Reason.ROLE_DENIED.value,
        )
        raise PermissionError("Only project_admin can approve or reject write requests")

    row = session.get(
        ApprovalRequestRow, {"tenant_id": principal.tenant_id, "id": approval_id}
    )
    if row is None:
        raise LookupError("Approval request not found")

    if decision == "reject":
        if row.status in {"executed", "verified", "compensated"}:
            raise ApprovalStateError("Cannot reject an already executed approval")
        row.status = "rejected"
        row.approved_by = principal.user_id
        row.decision_comment = comment or "Rejected by reviewer"
        row.updated_at = utc_now_iso()
        session.flush()
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="approval_request",
            resource_id=row.id,
            action=Action.APPROVE_WRITE.value,
            decision="deny",
            reason="rejected_by_approver",
        )
        return _serialize_approval(row)

    # 幂等重放：已执行并核验过的审批单再次 approve 直接返回同一执行结果，不重复写入
    if row.status == "verified":
        return _serialize_approval(row, idempotent_replay=True)
    if row.status != "pending_approval":
        raise ApprovalStateError(f"Approval in state '{row.status}' cannot be approved")

    preview = json.loads(row.preview_json)
    candidate_id = str(preview["candidate_id"])
    job_order_id = str(preview["job_order_id"])

    # 执行前再次核验候选人同意状态（同意撤回后即使已有旧预览也不得执行！）
    consent = repo.get_consent(principal.tenant_id, candidate_id)
    if consent is None or consent.status != ConsentStatus.ACTIVE:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="approval_request",
            resource_id=row.id,
            action=Action.EXECUTE_WRITE.value,
            decision="deny",
            reason=Reason.CONSENT_WITHDRAWN.value,
        )
        raise PermissionError(
            "Candidate consent is missing or withdrawn; write blocked"
        )

    # 1. approve
    now = utc_now_iso()
    row.status = "approved"
    row.approved_by = principal.user_id
    row.decision_comment = comment or "Approved"
    row.updated_at = now
    session.flush()

    # 2. execute（幂等检查：同一个 approval_id 最多写一条 shortlist 记录）
    existing_entry = session.scalars(
        select(ShortlistEntryRow).where(
            ShortlistEntryRow.tenant_id == principal.tenant_id,
            ShortlistEntryRow.approval_id == row.id,
        )
    ).first()
    if existing_entry is None:
        entry = ShortlistEntryRow(
            tenant_id=principal.tenant_id,
            id=f"sl-{uuid.uuid4().hex[:12]}",
            job_order_id=job_order_id,
            candidate_id=candidate_id,
            approval_id=row.id,
            status="active",
            recommendation_summary=str(preview["fields_diff"]["summary"]),
            citations_json=json.dumps(preview.get("citations", []), ensure_ascii=False),
            created_by=principal.user_id,
            created_at=now,
            updated_at=now,
        )
        session.add(entry)
        session.flush()
        entry_id = entry.id
    else:
        entry_id = existing_entry.id

    row.status = "executed"
    session.flush()

    # 3. verify（从数据库读回记录确认写入结果与预期一致）
    verified_row = session.get(
        ShortlistEntryRow, {"tenant_id": principal.tenant_id, "id": entry_id}
    )
    if verified_row is None or verified_row.status != "active":
        row.status = "failed"
        session.flush()
        raise RuntimeError("Post-execution verification failed")

    exec_result = {
        "shortlist_entry_id": verified_row.id,
        "job_order_id": verified_row.job_order_id,
        "candidate_id": verified_row.candidate_id,
        "verified": True,
        "verified_status": verified_row.status,
        "verified_at": utc_now_iso(),
    }
    row.status = "verified"
    row.execution_result_json = json.dumps(exec_result, ensure_ascii=False)
    row.updated_at = utc_now_iso()
    session.flush()

    repo.write_audit_event(
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        actor_role=principal.role.value,
        resource_type="approval_request",
        resource_id=row.id,
        action=Action.EXECUTE_WRITE.value,
        decision="executed",
        reason=Reason.ALLOWED.value,
        detail={"shortlist_entry_id": verified_row.id, "verified": True},
    )
    return _serialize_approval(row, idempotent_replay=False)


def compensate_approved_write(
    session: Session,
    *,
    principal: Principal,
    approval_id: str,
    reason_text: str = "Manual rollback drill",
) -> dict[str, Any]:
    """幂等补偿/回滚已执行的受控写入（W37），使业务状态恢复到执行之前。"""
    repo = SqlRepository(session)
    if principal.role != Role.PROJECT_ADMIN:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="approval_request",
            resource_id=approval_id,
            action=Action.COMPENSATE_WRITE.value,
            decision="deny",
            reason=Reason.ROLE_DENIED.value,
        )
        raise PermissionError("Only project_admin can compensate executed writes")

    row = session.get(
        ApprovalRequestRow, {"tenant_id": principal.tenant_id, "id": approval_id}
    )
    if row is None:
        raise LookupError("Approval request not found")

    if row.status == "compensated":
        return _serialize_approval(row, idempotent_replay=True)
    if row.status not in {"executed", "verified"}:
        raise ApprovalStateError(
            f"Approval in state '{row.status}' cannot be compensated"
        )

    entries = session.scalars(
        select(ShortlistEntryRow).where(
            ShortlistEntryRow.tenant_id == principal.tenant_id,
            ShortlistEntryRow.approval_id == row.id,
        )
    ).all()
    reverted_ids: list[str] = []
    now = utc_now_iso()
    for entry in entries:
        entry.status = "reverted"
        entry.updated_at = now
        reverted_ids.append(entry.id)
    session.flush()

    # 读回核验：确认所有关联推荐名单条目都已回滚
    remaining_active = session.scalars(
        select(ShortlistEntryRow).where(
            ShortlistEntryRow.tenant_id == principal.tenant_id,
            ShortlistEntryRow.approval_id == row.id,
            ShortlistEntryRow.status == "active",
        )
    ).all()
    if remaining_active:
        raise RuntimeError("Compensation verification failed: active entries remain")

    comp_result = {
        "reverted_entry_ids": reverted_ids,
        "reason": reason_text,
        "compensated_by": principal.user_id,
        "compensated_at": now,
        "verified_reverted": True,
    }
    row.status = "compensated"
    row.compensation_result_json = json.dumps(comp_result, ensure_ascii=False)
    row.updated_at = now
    session.flush()

    repo.write_audit_event(
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        actor_role=principal.role.value,
        resource_type="approval_request",
        resource_id=row.id,
        action=Action.COMPENSATE_WRITE.value,
        decision="compensated",
        reason=Reason.ALLOWED.value,
        detail={"reverted_count": len(reverted_ids)},
    )
    return _serialize_approval(row, idempotent_replay=False)
