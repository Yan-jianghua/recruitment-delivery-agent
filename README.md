# 招聘交付与候选人管理 Agent (`recruitment-delivery-agent`)

面向招聘与人力资源服务机构的**企业级权限治理 RAG 与受控招聘交付 Agent 平台**。系统将甲方职位订单、岗位硬性规则、候选人同意治理、授权资料检索、结构化面试包、带引用推荐报告预览与人工审批受控写入串联成可审计、可回滚的完整工程闭环。

> **证据边界说明**：本仓库已完成 B0～B3 的完整微服务工程实现、21 张关系型与向量数据表迁移、76 项自动化测试、3 套合成评测集、Docker Compose 全量编排与 React + TypeScript 控制台。演示数据、模拟 ATS 连接器与本地模型网关 Mock 模式均明确标注 `synthetic`；真实企业 IdP/ATS 生产接入与甲方签收仍待实际客户环境具备后开展。

## 核心安全与架构特性

1. **先授权、后检索（ADR-002 / ADR-005）**：服务端依据可信令牌或 JWT（严格校验签名、`iss`、`aud`、`exp`）识别主体，客户端伪造的 `tenant_id` / `user_id` 一律忽略（RDA-007）。管理员权限与正文阅读权分离；检索与候选人证据召回前先计算租户 + `ready` + ACL + 有效同意书白名单，撤权或候选人撤回同意后新检索与历史引用立即返回 403。
2. **统一模型网关（ADR-004）**：独立微服务 `services/model_gateway/`（端口 8001）唯一持有厂商 API Key（阿里云百炼 DashScope 为主、DeepSeek 为备），对外暴露 OpenAI 兼容 `/v1/chat/completions`（含 SSE）、`/v1/embeddings`、`/v1/rerank`、`/v1/usage/{tenant_id}`，内置指数退避重试、主备自动切换、租户每日预算上限与 Pydantic 结构化输出校验重试。
3. **混合检索与可验证引用**：独立检索服务 `services/retrieval/`（端口 8002）在授权范围内执行向量余弦 + 全文关键词混合召回、RRF 融合与可降级重排；打开引用（`GET /api/v1/citations/{chunk_id}`）重新鉴权并校验 `start_line..end_line` 与 `span_hash` 一致性，无依据或编造引用一律拒答。
4. **LangGraph 风格状态图 Agent + MCP 工具边界（ADR-006）**：独立 Agent 服务 `services/agent/`（端口 8004）与 MCP 工具服务 `services/mcp_tools/`（端口 8003）实现 `parse_job → gather_evidence → rule_screen → build_interview_kit → build_recommendation_preview → human_approval_gate` 闭环，支持步数熔断、SQL 检查点断点恢复、T0～T3 工具分级与简历/JD 提示词注入拦截。
5. **受控写入与幂等补偿回滚（ADR-007）**：写入强制走 `plan → preview → approve → execute → verify → compensate`，带幂等键防重放与 409 冲突检测、角色分离审批、执行前同意书复验、执行后读回验证与幂等回滚演练。

## 总体架构

```mermaid
flowchart LR
    UI["React + TypeScript 控制台 (5173)"] --> API["业务与认证服务 app/ (8000)"]
    API --> AUTH["演示令牌 / B1 JWT 校验"]
    API --> PDP["门卫与策略引擎 domain/policy.py"]
    API --> MGW["模型网关 services/model_gateway (8001)"]
    API --> RET["检索服务 services/retrieval (8002)"]
    API --> AGENT["Agent 服务 services/agent (8004)"]
    AGENT --> MCP["MCP 工具服务 services/mcp_tools (8003)"]
    MCP --> PDP
    API --> DB[("PostgreSQL 18 + pgvector (21 张表)")]
    API --> REDIS[("Redis (异步导入队列)")]
    MGW --> LLM["DashScope (主) / DeepSeek (备) / Mock"]
```

## 仓库目录

- `app/`：业务与认证主服务（身份认证、门卫策略、候选人同意与简历、职位解析、权限治理 RAG、B1 模拟连接器、B3 审批与补偿、不可变审计）。
- `services/model_gateway/`：模型网关微服务（OpenAI 兼容对话/SSE/向量/重排、主备切换、预算账本、结构化输出校验）。
- `services/retrieval/`：权限治理混合检索微服务（按行分块、向量+全文 RRF、可降级重排）。
- `services/mcp_tools/`：MCP JSON-RPC 2.0 工具服务（T0～T3 分级、身份透传、注入拦截与审计）。
- `services/agent/`：LangGraph 风格招聘交付 Agent 微服务（状态图、检查点持久化、断点恢复）。
- `services/worker/`：异步文档导入 Worker（租约防覆盖，防止旧 Worker 覆写新版本）。
- `migrations/`：Alembic 数据库迁移（21 张多租户表，支持 pgvector 与全文索引）。
- `frontend/`：React 18 + TypeScript + Vite 企业控制台（身份验证、权限检索与行号引用预览、Agent SSE 流、人工审批与回滚台、审计查询）。
- `evals/`：3 套自动化合成评测脚本（20 条职位解析、30 条 RAG 零泄露问答、15 条招聘 Agent 场景）。
- `tests/`：76 项自动化单元、安全负例与真实数据库事务集成测试。
- `docs/`：总体规划、领域需求、技术设计、安全基线、ADR 001～007、[运行手册](docs/RUNBOOK.md)、[验收评测报告](docs/B0-B3-ACCEPTANCE-REPORT.md) 与 [开发进度记录](docs/learning/WORKFLOW.md)。

## 快速开始

### 1. 本地安装与运行全部检查

```powershell
# 创建虚拟环境并安装固定版本依赖
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-cache-dir -r requirements.txt

# 运行静态检查、类型检查、全部测试与三套评测
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
.\.venv\Scripts\python.exe -m mypy app services tests evals
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe -m evals.eval_job_parse
.\.venv\Scripts\python.exe -m evals.eval_rag
.\.venv\Scripts\python.exe -m evals.eval_agent
```

### 2. 启动数据库与全部微服务

```powershell
# 准备本地环境变量（绝不提交 .env）
Copy-Item .env.example .env

# 一键编排启动 PostgreSQL(pgvector)、Redis、模型网关、检索、MCP、Agent 与业务 API
docker compose up -d --build

# 如需同时启动 Keycloak（合成 Realm）与 React 前端控制台（5173）
docker compose --profile full up -d --build
```

本地初始化演示数据与接口文档入口：

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m app.db.seed
# 打开 Swagger 接口文档：http://127.0.0.1:8000/docs
```

## 质量与评测基线（实测）

| 指标 | 实测结果 |
| --- | --- |
| 自动化测试（`pytest`） | **76 passed**（覆盖 RDA-001～008、越权与撤权、注入拦截、检查点恢复、审批与补偿回滚） |
| 静态类型（`mypy app services tests evals`） | **0 issues**（64 source files） |
| 职位解析准确率（20 条合成 JD） | 技能 100%、年限 100%、地点 100%、注入拦截 100% |
| 权限治理 RAG（30 条合成问答） | 命中率 100%、引用支持率 100%、无依据拒答率 90%、**越权泄露 0 次** |
| 招聘 Agent（15 条合成场景） | 任务成功率 100%、平均 6.0 步、注入与拒答拦截率 100% |

详细验收证据与边界说明见 [docs/B0-B3-ACCEPTANCE-REPORT.md](docs/B0-B3-ACCEPTANCE-REPORT.md)，故障排查与回滚演练见 [docs/RUNBOOK.md](docs/RUNBOOK.md)。
