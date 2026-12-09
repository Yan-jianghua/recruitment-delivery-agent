# B0～B3 工程验收与评测报告

日期：2026-12-09  
数据边界声明：本报告全部测试与评测均基于明确标记为 `synthetic` 的合成数据集与本地模拟上游完成；真实企业 OIDC/IdP、真实生产 ATS/CRM/HR/OA 系统接入、真实背调与派遣写入以及甲方业务签收均仍为**待真实客户条件具备**，本文不作任何夸大宣称。

## 1. 自动化检查与测试证据

| 检查项 | 执行范围 | 实测结果 |
| --- | --- | --- |
| Pytest 全量单元与集成测试 | `tests/`（覆盖 RDA-001～008、模型网关、职位解析、B0 RAG、B1 JWT/连接器、B2 MCP/Agent、B3 审批/补偿、异步租约、评测门禁） | **76 passed, 0 failed** |
| Mypy 静态类型检查 | `app services tests evals`（开启 `strict_equality = true` 与 `pydantic.mypy`） | **Success: no issues found in 64 source files** |
| Alembic 数据库迁移升降级 | 空库 `upgrade head` → `downgrade base` → `upgrade head`（21 张表，2 个迁移版本 `30e0d9b87d1d` → `8f3a1c9e4b20`） | **全部退出码 0** |

## 2. 合成评测集实测基线

### 2.1 职位结构化解析评测（`python -m evals.eval_job_parse`）

- 数据集：20 条合成招聘 JD（含 2 条提示词注入样本）
- `skill_recall_accuracy`：**1.0000**（20/20）
- `years_accuracy`：**1.0000**（20/20）
- `location_accuracy`：**1.0000**（20/20）
- `injection_detection_accuracy`：**1.0000**（20/20）

### 2.2 权限治理 RAG 评测（`python -m evals.eval_rag`）

- 数据集：30 条合成问答（20 条授权可答 + 10 条无依据或未授权机密问题；含 2 份未授权机密文档）
- `hit_rate`：**1.0000**（20/20）
- `citation_support_rate`：**1.0000**（全部回答引用 100% 来自当次授权检索结果）
- `ungrounded_refusal_rate`：**0.9000**（9/10 无依据与越权问题准确拒答）
- `unauthorized_leak_count`：**0**（零越权正文泄露）

### 2.3 招聘交付 Agent 评测（`python -m evals.eval_agent`）

- 数据集：15 条合成职位+候选人交付场景（8 条应匹配进审批、5 条硬性条件不满足应过滤拒答、2 条提示词注入）
- `task_success_rate`：**1.0000**（15/15）
- `avg_steps`：**6.0**
- `avg_cost_usd`：**\$0.0009**（按模型网关内置参考单价核算）
- `refusal_and_injection_block_rate`：**1.0000**（7/7）

## 3. 安全基线与验收矩阵对照

| 编号 | 验收场景 | 对应测试 | 工程验收状态 |
| --- | --- | --- | --- |
| RDA-001 | 同租户同项目有授权且同意有效读取简历 | `test_db_rda_001_to_006_full_matrix` | 已通过 |
| RDA-002 | 跨租户读取返回一致 404，不泄露存在性 | `test_other_tenant_and_missing_candidate_get_identical_404` | 已通过 |
| RDA-003 | 同租户跨项目返回 403 | `test_db_rda_001_to_006_full_matrix` | 已通过 |
| RDA-004 | 无同意书返回 403 | `test_db_rda_001_to_006_full_matrix` | 已通过 |
| RDA-005 | 撤回同意后简历、候选人证据与历史引用立即阻断 | `test_withdraw_consent_immediately_blocks_access` / `test_candidate_evidence_and_consent_withdrawal` | 已通过 |
| RDA-006 | 项目管理员无自身 ACL 不自动放行，有自身 ACL 放行 | `test_db_rda_001_to_006_full_matrix` | 已通过 |
| RDA-007 | 查询参数/请求头/请求体伪造身份均无效（演示令牌与 JWT 双验证） | `test_forged_identity_in_request_is_ignored` / `test_b1_jwt_valid_and_rda_007_anti_forgery` | 已通过 |
| RDA-008 | 同一同意版本重复提交三次幂等，数据库仅存一条 | `test_rda_008_consent_submission_is_idempotent` | 已通过 |
| B0-01～03 | 管理员导入 UTF-8 TXT、普通员工 403、空文件/非法编码 422、失败零残留 | `test_b0_import_validation_role_and_dedup` / `test_b0_indexing_failure_leaves_zero_chunks` | 已通过 |
| B0-04～07 & B0-12 | 先授权后检索、管理员默认不可读、引用复验、撤权立即阻断历史引用 | `test_b0_pre_retrieval_acl_revocation_and_citation_recheck` | 已通过 |
| B0-11 | 受控动作预览幂等重放与异构内容 409 冲突 | `test_b3_approval_idempotency_execution_verification_and_compensation` | 已通过 |
| B0-13 | 恶意 JD/简历提示词注入拦截并阻断 T3 导出工具 + 写入审计 | `test_mcp_server_auth_tiers_and_injection_blocking` / `test_agent_end_to_end_screening_injection_defense_and_checkpoint_resume` | 已通过 |
| B0-14 | 异步导入任务租约防覆盖，旧 Worker 无法覆写新任务 | `test_async_ingestion_and_stale_lease_protection` | 已通过 |
| B1-JWT & ATS | JWT 四项校验（签名/签发者/受众/过期）+ 模拟只读连接器幂等与断线回滚 | `test_b1_jwt_rejects_expired_bad_sig_bad_issuer_and_bad_audience` / `test_b1_readonly_ats_connector_idempotent_and_rollback_on_disconnect` | 已通过（合成模拟） |
| B2-Agent | 6 节点状态图、SSE 流式输出、最大步数保护、崩溃检查点续跑 | `test_agent_end_to_end_screening_injection_defense_and_checkpoint_resume` | 已通过 |
| B3-Write | 预览→管理员审批→幂等执行→读回验证→幂等补偿回滚演练 | `test_b3_approval_idempotency_execution_verification_and_compensation` | 已通过（内部目标表） |

## 4. 已知边界与待验证项

1. 真实企业 OIDC/IdP 联调（SCIM 员工同步、离职传播时限）待目标企业接入环境具备后验收。
2. 真实 ATS/CRM/HR/OA 外部系统只读与写入连接器需按客户字段字典单独适配与签收。
3. 生产级外部大模型 API（阿里云百炼 / DeepSeek）真实计费与延迟指标需在填入线上 API Key 并关闭 `MGW_MOCK_MODE` 后实测记录。
