"""领域模型：门卫、授权治理 RAG、工具分级与受控写入共用的不可变数据结构。

这个文件只定义"数据长什么样"，不写判断规则，规则在 policy.py 等业务模块里。
- 枚举（StrEnum）：固定的几个选项，避免拼写错误悄悄放行。
- 数据类（dataclass）：使用 frozen=True 防止判断过程中被意外篡改。
"""

from dataclasses import dataclass
from enum import StrEnum

# 当前生效的安全策略版本号，写入审计与审批记录
POLICY_VERSION = "policy-v1.0.0"


class Role(StrEnum):
    """员工在系统里的角色。"""

    RECRUITER = "recruiter"  # 招聘顾问
    PROJECT_ADMIN = "project_admin"  # 项目管理员
    AUDITOR = "auditor"  # 审计员（只读审计事件）
    INTERVIEWER = "interviewer"  # 面试官（仅看岗位相关资料与面试包）


class Action(StrEnum):
    """授权记录里允许做的动作。"""

    READ_RESUME = "read_resume"  # 查看简历
    READ_DOCUMENT = "read"  # 阅读知识库文档
    REVOKE_ACL = "revoke_acl"  # 撤销授权
    IMPORT_DOCUMENT = "import_document"  # 导入文档
    SEARCH = "search"  # 检索
    OPEN_CITATION = "open_citation"  # 打开引用
    MANAGE_CONSENT = "manage_consent"  # 管理候选人同意
    INVOKE_TOOL = "invoke_tool"  # 调用工具
    APPROVE_WRITE = "approve_write"  # 审批写入
    EXECUTE_WRITE = "execute_write"  # 执行写入
    COMPENSATE_WRITE = "compensate_write"  # 补偿/回滚写入
    READ_AUDIT = "read_audit"  # 查看审计日志


class ConsentStatus(StrEnum):
    """候选人同意书的状态。只有 ACTIVE（有效）才允许查看简历与证据检索。"""

    ACTIVE = "active"  # 有效
    WITHDRAWN = "withdrawn"  # 已撤回


class Reason(StrEnum):
    """门卫给出的判断原因。每种拒绝对应一条规则，方便接口返回、审计和调试。"""

    ALLOWED = "allowed"  # 允许
    # 跨公司时假装"查无此人"，不让对方知道别家公司有这个人（RDA-002）。
    NOT_FOUND = "not_found"  # 查无此人
    PROJECT_MISMATCH = "project_mismatch"  # 不在这个项目中
    NO_GRANT = "no_grant"  # 授权记录里找不到查看授权
    NO_CONSENT = "no_consent"  # 没有同意书
    CONSENT_WITHDRAWN = "consent_withdrawn"  # 同意书已撤回
    ROLE_DENIED = "role_denied"  # 角色无权执行该操作
    DOCUMENT_NOT_READY = "document_not_ready"  # 文档未就绪或已撤销
    TOOL_FORBIDDEN = "tool_forbidden"  # 工具等级禁止（T3）或未授权
    PROMPT_INJECTION_BLOCKED = "prompt_injection_blocked"  # 拦截提示词注入
    APPROVAL_REQUIRED = "approval_required"  # 缺少有效人工审批


class ToolTier(StrEnum):
    """企业接入安全基线定义的工具分级（docs/05）。"""

    T0 = "T0"  # 只读查询
    T1 = "T1"  # 低风险草稿/预览，不改外部系统
    T2 = "T2"  # 高风险写入，强制审批、幂等、执行后验证与补偿
    T3 = "T3"  # 永久禁止（删除生产数据、全量导出敏感信息、任意代码/SQL）


@dataclass(frozen=True)
class Principal:
    """正在发请求的员工（Principal 意为"主体"）。

    身份由服务端验证令牌或 JWT 后认定，绝不相信请求里客户端自填的身份（RDA-007）。
    """

    user_id: str  # 用户编号
    tenant_id: str  # 所属租户
    role: Role  # 角色身份
    project_ids: frozenset[str]  # 参与的客户项目（职位订单）


@dataclass(frozen=True)
class Candidate:
    """被查看的候选人。门卫只需要知道他属于哪家公司、哪个项目。"""

    candidate_id: str  # 候选人编号
    tenant_id: str  # 所属租户
    project_id: str  # 所属客户项目


@dataclass(frozen=True)
class ConsentRecord:
    """候选人签的同意书：同意公司查看、使用他的简历。"""

    candidate_id: str  # 候选人
    tenant_id: str  # 租户
    status: ConsentStatus  # 状态
    version: int  # 版本号（从 1 开始）
    consent_id: str = ""  # 同意记录编号
    purpose: str = "resume_review"  # 用途
    scope: str = "tenant"  # 范围


@dataclass(frozen=True)
class AclEntry:
    """一条授权记录（ACL = Access Control List）。"""

    tenant_id: str  # 租户
    subject_id: str  # 被授权的员工
    resource_id: str  # 被访问的资源编号
    action: Action  # 允许执行的动作


@dataclass(frozen=True)
class Decision:
    """门卫的判断结果：是否放行 + 原因。"""

    allowed: bool  # 是否允许
    reason: Reason  # 原因


@dataclass(frozen=True)
class Resume:
    """候选人的简历正文。只有门卫放行以后，接口才会读取并返回。"""

    candidate_id: str
    tenant_id: str
    content: str
    version_no: int = 1
    content_hash: str = ""
    resume_id: str = ""


@dataclass(frozen=True)
class AuditRecord:
    """只读审计事件对象，不含令牌、密钥和简历全文。"""

    id: str
    tenant_id: str
    request_id: str
    trace_id: str
    actor_id: str
    actor_role: str
    resource_type: str
    resource_id: str
    action: str
    decision: str
    reason: str
    policy_version: str
    created_at: str
