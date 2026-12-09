# 运行与故障处置手册（Runbook）

本手册面向开发与平台运维，覆盖全栈启动、数据库迁移、故障排查、安全应急与 B3 受控写入回滚演练。

## 1. 本地与容器启动

### 方式一：本地开发（最小依赖）

```powershell
# 1. 复制环境变量模板并填入本机数据库密码（绝不提交 .env）
Copy-Item .env.example .env

# 2. 启动 PostgreSQL 18 (pgvector) 与 Redis
docker compose up -d db redis

# 3. 执行数据库迁移并写入合成演示数据
python -m alembic upgrade head
python -m app.db.seed

# 4. 启动业务与认证主服务（8000）
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### 方式二：全套微服务编排启动

```powershell
# 启动核心后端微服务栈（db、redis、model-gateway、retrieval、mcp-tools、agent、api）
docker compose up -d --build

# 如需同时启动 Keycloak 模拟 IdP 与 React 前端控制台
docker compose --profile full up -d --build
```

检查全部服务健康状态：

- 业务主服务：`GET http://127.0.0.1:8000/health`
- 模型网关：`GET http://127.0.0.1:8001/health`
- 检索服务：`GET http://127.0.0.1:8002/health`
- MCP 工具服务：`GET http://127.0.0.1:8003/health`
- Agent 服务：`GET http://127.0.0.1:8004/health`
- React 前端：`http://127.0.0.1:5173`

## 2. 数据库迁移升降级校验

```powershell
python -m alembic upgrade head
python -m alembic downgrade base
python -m alembic upgrade head
```

## 3. 常见故障处置

| 现象 | 排查方式 | 处置措施 |
| --- | --- | --- |
| 依赖服务不可用返回 503 | 检查 `docker compose ps` 与对应容器日志 | 修复上游或数据库后重试；系统不会把 503 伪装成 200 空结果 |
| 模型网关主厂商超时或 5xx | 查看网关结构化日志中的 `provider`、`retries`、`failover` | 自动指数退避重试并切换至 DeepSeek；检查租户每日预算 `/v1/usage/{tenant_id}` |
| 文档导入卡在非 `ready` 状态 | 查询 `GET /api/v1/ingestion-jobs/{job_id}` | 检查 `error_message` 与 `lease_version`；失败文档不会暴露半成品片段 |
| B1 只读连接器断线 | 查询 `GET /api/v1/connectors/ats/status` | 批次已自动回滚无半成品；恢复网络后重新触发幂等同步 |
| Agent 运行中断 | 查询 `GET /api/v1/agent/runs/{run_id}` 的 `checkpoints` | 调用 `POST /api/v1/agent/runs/{run_id}/resume` 从最新检查点续跑 |
| 候选人撤回同意或员工离职 | 触发撤回接口或撤销 `document_acls` | 新检索、简历读取、候选人证据和历史引用立即返回 403 |

## 4. B3 受控写入回滚演练步骤

1. **发起预览**：招聘顾问调用 `POST /api/v1/approvals/preview`（携带唯一 `idempotency_key`），核验 `shortlist_entries` 仍为 0 行。
2. **管理员审批执行**：`project_admin` 调用 `POST /api/v1/approvals/{approval_id}/decision`（`decision=approve`），核验状态变为 `verified`，`GET /api/v1/shortlist` 可见 1 条 `status=active` 记录。
3. **触发幂等补偿回滚**：`project_admin` 调用 `POST /api/v1/approvals/{approval_id}/compensate` 并填写原因。
4. **回滚核验**：
   - 响应 `status == "compensated"` 且 `compensation_result.verified_reverted == true`；
   - 查询 `GET /api/v1/shortlist`，该条记录状态变为 `reverted`，活跃推荐条目回到执行前数量（0）；
   - 再次调用同一 `compensate` 接口，返回 `idempotent_replay=true`，不产生二次副作用；
   - 查询 `GET /api/v1/audit/events`，确认存在 `action=compensate_write`、`decision=compensated` 的不可变审计记录。

## 5. 隐私与安全红线

- `.env`、`local/demo_tokens.json` 与外部厂商 API Key 永不进入 Git 仓库、日志或错误响应。
- 审计表为追加写且不含简历全文与访问令牌，普通员工无法查询或篡改。
- 当前全部演示数据与模拟 ATS 连接器均明确标注 `synthetic`，真实企业接入需另行完成甲方安全评审与签收。
