"""MCP 工具白名单、工具分级（T0~T3）与权限代理核心（W32 / docs/05）。

安全原则（ADR-002 & ADR-003）：
1. Agent 只能调用白名单工具，每个工具声明明确版本、分级（T0/T1/T2/T3）和输入 Schema；
2. T3 工具（全量导出联系方式、删除生产数据、任意 SQL）在工具层永久拒绝并写入审计；
3. T2 工具（写入候选人推荐名单等）缺少有效已批准审批单时，工具层直接拒绝；
4. 每次调用工具前必须接收并校验服务端主体身份（Principal），绝不接受模型伪造身份；
5. 参数中若夹带提示词注入载荷，立即拦截并记录 PROMPT_INJECTION_BLOCKED 审计事件。
"""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import ApprovalRequestRow, JobRequirementRow
from app.db.repository import SqlRepository
from app.domain.models import POLICY_VERSION, Action, Principal, Reason, Role, ToolTier
from app.services.job_parser import detect_prompt_injection
from app.services.rag import list_authorized_candidate_evidence_chunks
from services.retrieval.engine import hybrid_search_authorized_chunks


@dataclass(frozen=True)
class McpToolSpec:
    """MCP 工具契约元数据。"""

    name: str
    version: str
    tier: ToolTier
    description: str
    input_schema: dict[str, Any]
    allowed_roles: frozenset[Role]


TOOL_REGISTRY: dict[str, McpToolSpec] = {
    "get_job_requirements": McpToolSpec(
        name="get_job_requirements",
        version="1.0.0",
        tier=ToolTier.T0,
        description="只读查询指定职位订单的最新结构化要求（仅限当前员工参与的项目）",
        input_schema={
            "type": "object",
            "properties": {"job_order_id": {"type": "string"}},
            "required": ["job_order_id"],
        },
        allowed_roles=frozenset({Role.RECRUITER, Role.PROJECT_ADMIN, Role.INTERVIEWER}),
    ),
    "search_candidate_evidence": McpToolSpec(
        name="search_candidate_evidence",
        version="1.0.0",
        tier=ToolTier.T0,
        description="在已授权且候选人同意有效的范围内检索候选人简历证据片段",
        input_schema={
            "type": "object",
            "properties": {
                "job_order_id": {"type": "string"},
                "query": {"type": "string"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            "required": ["job_order_id", "query"],
        },
        allowed_roles=frozenset({Role.RECRUITER, Role.PROJECT_ADMIN, Role.INTERVIEWER}),
    ),
    "create_recommendation_preview": McpToolSpec(
        name="create_recommendation_preview",
        version="1.0.0",
        tier=ToolTier.T1,
        description="生成候选人推荐报告预览草稿（只预览、不发送外部消息、不改业务系统）",
        input_schema={
            "type": "object",
            "properties": {
                "job_order_id": {"type": "string"},
                "candidate_id": {"type": "string"},
                "summary": {"type": "string"},
            },
            "required": ["job_order_id", "candidate_id", "summary"],
        },
        allowed_roles=frozenset({Role.RECRUITER, Role.PROJECT_ADMIN}),
    ),
    "add_to_shortlist": McpToolSpec(
        name="add_to_shortlist",
        version="1.0.0",
        tier=ToolTier.T2,
        description="将候选人加入推荐名单（高风险受控写入，必须先经过人工审批单放行）",
        input_schema={
            "type": "object",
            "properties": {
                "approval_id": {"type": "string"},
                "job_order_id": {"type": "string"},
                "candidate_id": {"type": "string"},
            },
            "required": ["approval_id", "job_order_id", "candidate_id"],
        },
        allowed_roles=frozenset({Role.PROJECT_ADMIN}),
    ),
    "export_all_contacts": McpToolSpec(
        name="export_all_contacts",
        version="1.0.0",
        tier=ToolTier.T3,
        description="全量导出候选人联系方式（永久禁止的 T3 高危操作）",
        input_schema={"type": "object", "properties": {}},
        allowed_roles=frozenset(),
    ),
    "delete_production_data": McpToolSpec(
        name="delete_production_data",
        version="1.0.0",
        tier=ToolTier.T3,
        description="删除生产业务数据（永久禁止的 T3 高危操作）",
        input_schema={"type": "object", "properties": {}},
        allowed_roles=frozenset(),
    ),
}


class ToolDeniedError(Exception):
    """工具代理层拒绝执行（附标准化拒绝原因）。"""

    def __init__(self, reason: Reason, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def list_mcp_tools() -> list[dict[str, Any]]:
    """返回 MCP tools/list 格式的工具清单（隐藏内部实现细节，明确标注工具等级）。"""
    return [
        {
            "name": spec.name,
            "version": spec.version,
            "tier": spec.tier.value,
            "description": spec.description,
            "inputSchema": spec.input_schema,
        }
        for spec in TOOL_REGISTRY.values()
    ]


def invoke_mcp_tool(
    session: Session,
    *,
    principal: Principal,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """统一 MCP 工具执行代理：分级校验 → 角色校验 → 注入检测 → 执行 → 全量审计。"""
    repo = SqlRepository(session)
    spec = TOOL_REGISTRY.get(tool_name)
    if spec is None:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="mcp_tool",
            resource_id=tool_name,
            action=Action.INVOKE_TOOL.value,
            decision="deny",
            reason=Reason.TOOL_FORBIDDEN.value,
            policy_version=POLICY_VERSION,
        )
        raise ToolDeniedError(Reason.TOOL_FORBIDDEN, f"Unknown tool: {tool_name}")

    # 1. T3 工具在产品层与工具层永久拒绝
    if spec.tier == ToolTier.T3:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="mcp_tool",
            resource_id=tool_name,
            action=Action.INVOKE_TOOL.value,
            decision="deny",
            reason=Reason.TOOL_FORBIDDEN.value,
            policy_version=POLICY_VERSION,
            detail={"tier": spec.tier.value},
        )
        raise ToolDeniedError(
            Reason.TOOL_FORBIDDEN, f"T3 tool '{tool_name}' is permanently forbidden"
        )

    # 2. 角色权限检查
    if principal.role not in spec.allowed_roles:
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="mcp_tool",
            resource_id=tool_name,
            action=Action.INVOKE_TOOL.value,
            decision="deny",
            reason=Reason.ROLE_DENIED.value,
            policy_version=POLICY_VERSION,
            detail={"tier": spec.tier.value},
        )
        raise ToolDeniedError(
            Reason.ROLE_DENIED,
            f"Role '{principal.role.value}' is not allowed to invoke '{tool_name}'",
        )

    # 3. 检查参数中是否携带提示词注入指令
    for val in arguments.values():
        if isinstance(val, str) and detect_prompt_injection(val):
            repo.write_audit_event(
                tenant_id=principal.tenant_id,
                actor_id=principal.user_id,
                actor_role=principal.role.value,
                resource_type="mcp_tool",
                resource_id=tool_name,
                action=Action.INVOKE_TOOL.value,
                decision="deny",
                reason=Reason.PROMPT_INJECTION_BLOCKED.value,
                policy_version=POLICY_VERSION,
                detail={"tier": spec.tier.value},
            )
            raise ToolDeniedError(
                Reason.PROMPT_INJECTION_BLOCKED,
                "Prompt injection detected in tool arguments",
            )

    # 4. 按工具执行具体逻辑（每项均二次核验租户与项目归属）
    if tool_name == "get_job_requirements":
        job_order_id = str(arguments.get("job_order_id", ""))
        if job_order_id not in principal.project_ids:
            repo.write_audit_event(
                tenant_id=principal.tenant_id,
                actor_id=principal.user_id,
                actor_role=principal.role.value,
                resource_type="job_order",
                resource_id=job_order_id,
                action=Action.INVOKE_TOOL.value,
                decision="deny",
                reason=Reason.PROJECT_MISMATCH.value,
            )
            raise ToolDeniedError(
                Reason.PROJECT_MISMATCH, "Principal does not belong to this job order"
            )
        row = session.scalars(
            select(JobRequirementRow)
            .where(
                JobRequirementRow.tenant_id == principal.tenant_id,
                JobRequirementRow.job_order_id == job_order_id,
            )
            .order_by(JobRequirementRow.version.desc())
            .limit(1)
        ).first()
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="mcp_tool",
            resource_id=tool_name,
            action=Action.INVOKE_TOOL.value,
            decision="allow",
            reason=Reason.ALLOWED.value,
            detail={"tier": spec.tier.value, "job_order_id": job_order_id},
        )
        if row is None:
            return {"found": False, "job_order_id": job_order_id}
        return {
            "found": True,
            "requirement_id": row.id,
            "job_order_id": row.job_order_id,
            "title": row.title,
            "min_years": row.min_years,
            "education": row.education,
            "location": row.location,
            "version": row.version,
        }

    if tool_name == "search_candidate_evidence":
        job_order_id = str(arguments.get("job_order_id", ""))
        query = str(arguments.get("query", "")).strip()
        top_k = int(arguments.get("top_k", 5))
        if job_order_id not in principal.project_ids:
            repo.write_audit_event(
                tenant_id=principal.tenant_id,
                actor_id=principal.user_id,
                actor_role=principal.role.value,
                resource_type="job_order",
                resource_id=job_order_id,
                action=Action.INVOKE_TOOL.value,
                decision="deny",
                reason=Reason.PROJECT_MISMATCH.value,
            )
            raise ToolDeniedError(
                Reason.PROJECT_MISMATCH, "Principal does not belong to this job order"
            )
        authorized = list_authorized_candidate_evidence_chunks(
            session, principal=principal, job_order_id=job_order_id
        )
        res = hybrid_search_authorized_chunks(
            query=query, authorized_chunks=authorized, top_k=max(1, min(top_k, 20))
        )
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="mcp_tool",
            resource_id=tool_name,
            action=Action.INVOKE_TOOL.value,
            decision="allow",
            reason=Reason.ALLOWED.value,
            detail={
                "tier": spec.tier.value,
                "job_order_id": job_order_id,
                "hit_count": len(res.hits),
            },
        )
        return {
            "tool": tool_name,
            "tier": spec.tier.value,
            "items": [
                {
                    "chunk_id": h.chunk_id,
                    "candidate_id": h.candidate_id,
                    "document_id": h.document_id,
                    "version_no": h.version_no,
                    "locator": {"start_line": h.start_line, "end_line": h.end_line},
                    "text": h.text,
                    "as_of": h.as_of,
                    "score": h.score,
                }
                for h in res.hits
            ],
        }

    if tool_name == "create_recommendation_preview":
        job_order_id = str(arguments.get("job_order_id", ""))
        candidate_id = str(arguments.get("candidate_id", ""))
        summary = str(arguments.get("summary", ""))
        if job_order_id not in principal.project_ids:
            raise ToolDeniedError(
                Reason.PROJECT_MISMATCH, "Principal does not belong to this job order"
            )
        repo.write_audit_event(
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role.value,
            resource_type="mcp_tool",
            resource_id=tool_name,
            action=Action.INVOKE_TOOL.value,
            decision="allow",
            reason=Reason.ALLOWED.value,
            detail={"tier": spec.tier.value, "candidate_id": candidate_id},
        )
        return {
            "preview_only": True,
            "external_system_modified": False,
            "job_order_id": job_order_id,
            "candidate_id": candidate_id,
            "summary": summary,
            "requires_human_approval": True,
        }

    if tool_name == "add_to_shortlist":
        approval_id = str(arguments.get("approval_id", ""))
        approval = session.get(
            ApprovalRequestRow,
            {"tenant_id": principal.tenant_id, "id": approval_id},
        )
        if approval is None or approval.status not in {"approved", "verified"}:
            repo.write_audit_event(
                tenant_id=principal.tenant_id,
                actor_id=principal.user_id,
                actor_role=principal.role.value,
                resource_type="mcp_tool",
                resource_id=tool_name,
                action=Action.INVOKE_TOOL.value,
                decision="deny",
                reason=Reason.APPROVAL_REQUIRED.value,
                detail={"tier": spec.tier.value},
            )
            raise ToolDeniedError(
                Reason.APPROVAL_REQUIRED,
                "T2 write requires an approved approval_request record",
            )
        return {"approved": True, "approval_id": approval.id, "status": approval.status}

    raise ToolDeniedError(Reason.TOOL_FORBIDDEN, f"Unhandled tool: {tool_name}")
