import { useState } from "react";
import {
  AgentStepChunk,
  CitationDetail,
  MeIdentity,
  SearchHitItem,
  apiRequest,
  streamAgentRun,
} from "./api";

type TabKey = "rag" | "candidate" | "agent" | "audit";

export default function App() {
  const [token, setToken] = useState("");
  const [me, setMe] = useState<MeIdentity | null>(null);
  const [authMsg, setAuthMsg] = useState("请输入本地演示令牌或 JWT 后点击验证身份");
  const [tab, setTab] = useState<TabKey>("rag");

  // RAG 状态
  const [docTitle, setDocTitle] = useState("招聘交付与报销规范");
  const [docContent, setDocContent] = useState(
    "第1条：推荐报告必须附候选人有效同意记录与简历版本。\n第2条：一线城市差旅住宿报销标准为每晚 600 元。\n第3条：订单 ORD-1001 需在出货前核验装箱单和原产地证。",
  );
  const [importedDocId, setImportedDocId] = useState("");
  const [aclSubject, setAclSubject] = useState("user-a");
  const [query, setQuery] = useState("ORD-1001");
  const [hits, setHits] = useState<SearchHitItem[]>([]);
  const [citation, setCitation] = useState<CitationDetail | null>(null);
  const [ragStatus, setRagStatus] = useState("");

  // 候选人状态
  const [candidateId, setCandidateId] = useState("cand-1");
  const [candidateOutput, setCandidateOutput] = useState("");

  // Agent & 审批状态
  const [jobOrderId, setJobOrderId] = useState("project-1");
  const [rawJd, setRawJd] = useState(
    "职位：高级 Python 工程师\n必备技能：Python、PostgreSQL\n年限：3年以上\n地点：上海",
  );
  const [agentSteps, setAgentSteps] = useState<AgentStepChunk[]>([]);
  const [agentResult, setAgentResult] = useState<Record<string, unknown> | null>(null);
  const [approvals, setApprovals] = useState<Array<Record<string, unknown>>>([]);
  const [approvalMsg, setApprovalMsg] = useState("");

  // 审计日志状态
  const [auditReqFilter, setAuditReqFilter] = useState("");
  const [auditItems, setAuditItems] = useState<Array<Record<string, unknown>>>([]);
  const [auditMsg, setAuditMsg] = useState("");

  async function verifyLogin() {
    const res = await apiRequest<MeIdentity & { detail?: string }>("/api/v1/me", token);
    if (res.ok) {
      setMe(res.data);
      setAuthMsg(`已验证：${res.data.user_id}（租户 ${res.data.tenant_id} / 角色 ${res.data.role}）`);
    } else {
      setMe(null);
      setAuthMsg(`认证失败（HTTP ${res.status}）：${res.data.detail ?? "请检查令牌"}`);
    }
  }

  async function handleImportDoc() {
    const res = await apiRequest<Record<string, unknown>>("/api/v1/documents/import", token, {
      method: "POST",
      body: JSON.stringify({ title: docTitle, content: docContent }),
    });
    if (res.ok) {
      setImportedDocId(String(res.data.document_id ?? ""));
      setRagStatus(`导入成功：document_id=${res.data.document_id}，status=${res.data.status}`);
    } else {
      setRagStatus(`导入被拒（HTTP ${res.status}）：${JSON.stringify(res.data)}`);
    }
  }

  async function handleGrantAcl() {
    if (!importedDocId) return;
    const res = await apiRequest<Record<string, unknown>>(
      `/api/v1/documents/${importedDocId}/acl`,
      token,
      { method: "POST", body: JSON.stringify({ subject_id: aclSubject }) },
    );
    setRagStatus(
      res.ok ? `已授权 ${aclSubject} 阅读 ${importedDocId}` : `授权失败（HTTP ${res.status}）`,
    );
  }

  async function handleRevokeAcl() {
    if (!importedDocId) return;
    const res = await apiRequest<Record<string, unknown>>(
      `/api/v1/documents/${importedDocId}/acl/${aclSubject}`,
      token,
      { method: "DELETE" },
    );
    setRagStatus(
      res.ok ? `已撤销 ${aclSubject} 对 ${importedDocId} 的阅读权` : `撤权失败（HTTP ${res.status}）`,
    );
  }

  async function handleSearch() {
    setCitation(null);
    const res = await apiRequest<{ items?: SearchHitItem[]; detail?: string }>(
      "/api/v1/search",
      token,
      { method: "POST", body: JSON.stringify({ query, top_k: 5 }) },
    );
    if (res.ok) {
      const items = res.data.items ?? [];
      setHits(items);
      setRagStatus(`检索完成（Request-Id: ${res.requestId}），共返回 ${items.length} 条已授权片段`);
    } else {
      setHits([]);
      setRagStatus(`检索失败（HTTP ${res.status}）：${res.data.detail ?? ""}`);
    }
  }

  async function handleOpenCitation(chunkId: string) {
    const res = await apiRequest<CitationDetail & { detail?: string }>(
      `/api/v1/citations/${chunkId}`,
      token,
    );
    if (res.ok) {
      setCitation(res.data);
      setRagStatus(`引用复验通过（行 ${res.data.locator.start_line}-${res.data.locator.end_line}）`);
    } else {
      setCitation(null);
      setRagStatus(`引用访问被拒（HTTP ${res.status}）：权限不足或已被撤销`);
    }
  }

  async function handleReadResume() {
    const res = await apiRequest<Record<string, unknown>>(
      `/api/v1/candidates/${candidateId}/resume`,
      token,
    );
    setCandidateOutput(
      `HTTP ${res.status} (X-Request-Id: ${res.requestId})\n${JSON.stringify(res.data, null, 2)}`,
    );
  }

  async function handleConsentSubmit() {
    const res = await apiRequest<Record<string, unknown>>(
      `/api/v1/candidates/${candidateId}/consents`,
      token,
      { method: "POST", body: JSON.stringify({ purpose: "resume_review", scope: "tenant", version: 1 }) },
    );
    setCandidateOutput(`HTTP ${res.status}\n${JSON.stringify(res.data, null, 2)}`);
  }

  async function handleConsentWithdraw() {
    const res = await apiRequest<Record<string, unknown>>(
      `/api/v1/candidates/${candidateId}/consents/withdraw`,
      token,
      { method: "POST" },
    );
    setCandidateOutput(`HTTP ${res.status}\n${JSON.stringify(res.data, null, 2)}`);
  }

  async function handleRunAgentStream() {
    setAgentSteps([]);
    setAgentResult(null);
    setApprovalMsg("");
    try {
      await streamAgentRun(token, jobOrderId, rawJd, (ev) => {
        setAgentSteps((prev) => [...prev, ev]);
        if (ev.node_name === "END") {
          setAgentResult(ev.data);
        }
      });
    } catch (err) {
      setApprovalMsg(`Agent 运行失败：${String(err)}`);
    }
  }

  async function handleCreatePreview() {
    const idemKey = `ui-shortlist-${jobOrderId}-${candidateId}-${Date.now()}`;
    const res = await apiRequest<Record<string, unknown>>("/api/v1/approvals/preview", token, {
      method: "POST",
      body: JSON.stringify({
        idempotency_key: idemKey,
        action_type: "add_to_shortlist",
        job_order_id: jobOrderId,
        candidate_id: candidateId,
        object_version: 1,
        summary: `将候选人 ${candidateId} 加入 ${jobOrderId} 推荐名单（需管理员审批）`,
        citations: [],
      }),
    });
    setApprovalMsg(
      res.ok ? `已创建审批预览：${res.data.approval_id}` : `预览创建失败（HTTP ${res.status}）`,
    );
    await loadApprovals();
  }

  async function loadApprovals() {
    const res = await apiRequest<{ items?: Array<Record<string, unknown>> }>(
      "/api/v1/approvals",
      token,
    );
    if (res.ok) {
      setApprovals(res.data.items ?? []);
    }
  }

  async function handleApproveAction(approvalId: string, decision: "approve" | "reject") {
    const res = await apiRequest<Record<string, unknown>>(
      `/api/v1/approvals/${approvalId}/decision`,
      token,
      { method: "POST", body: JSON.stringify({ decision, comment: "控制台人工审批" }) },
    );
    setApprovalMsg(
      res.ok
        ? `审批操作完成：状态 ${res.data.status}`
        : `审批被拒（HTTP ${res.status}）：仅 project_admin 可审批`,
    );
    await loadApprovals();
  }

  async function handleCompensate(approvalId: string) {
    const res = await apiRequest<Record<string, unknown>>(
      `/api/v1/approvals/${approvalId}/compensate`,
      token,
      { method: "POST", body: JSON.stringify({ reason: "控制台触发幂等补偿回滚" }) },
    );
    setApprovalMsg(
      res.ok ? `补偿回滚完成：状态 ${res.data.status}` : `补偿失败（HTTP ${res.status}）`,
    );
    await loadApprovals();
  }

  async function loadAuditEvents() {
    const qs = auditReqFilter.trim()
      ? `?request_id=${encodeURIComponent(auditReqFilter.trim())}`
      : "";
    const res = await apiRequest<{ items?: Array<Record<string, unknown>>; detail?: string }>(
      `/api/v1/audit/events${qs}`,
      token,
    );
    if (res.ok) {
      setAuditItems(res.data.items ?? []);
      setAuditMsg(`查询到 ${res.data.items?.length ?? 0} 条不可变审计事件`);
    } else {
      setAuditItems([]);
      setAuditMsg(`审计查询被拒（HTTP ${res.status}）：${res.data.detail ?? ""}`);
    }
  }

  return (
    <div className="layout">
      <header className="topbar">
        <div>
          <h1>招聘交付与候选人证据 Agent 控制台</h1>
          <div className="subtitle">先授权后检索 · 候选人同意治理 · LangGraph Agent · 人工审批写入</div>
        </div>
        <div className="auth-bar">
          <input
            type="password"
            placeholder="输入演示令牌或 JWT"
            value={token}
            onChange={(e) => setToken(e.target.value)}
            style={{ width: 230 }}
          />
          <button onClick={verifyLogin}>验证身份</button>
          {me ? (
            <span className="badge ok">
              {me.user_id} · {me.tenant_id} · {me.role}
            </span>
          ) : (
            <span className="badge warn">未登录</span>
          )}
        </div>
      </header>
      <div className="notice">{authMsg}</div>

      <nav className="tabs" style={{ marginTop: 14 }}>
        <button className={`tab-btn ${tab === "rag" ? "active" : ""}`} onClick={() => setTab("rag")}>
          1. 权限治理 RAG 与引用预览
        </button>
        <button
          className={`tab-btn ${tab === "candidate" ? "active" : ""}`}
          onClick={() => setTab("candidate")}
        >
          2. 候选人简历与同意治理
        </button>
        <button
          className={`tab-btn ${tab === "agent" ? "active" : ""}`}
          onClick={() => {
            setTab("agent");
            void loadApprovals();
          }}
        >
          3. Agent 运行与人工审批台
        </button>
        <button
          className={`tab-btn ${tab === "audit" ? "active" : ""}`}
          onClick={() => setTab("audit")}
        >
          4. 不可变审计追踪
        </button>
      </nav>

      {tab === "rag" && (
        <div className="grid">
          <section className="card">
            <h2>管理员文档导入与 ACL 授权</h2>
            <div className="row">
              <input
                value={docTitle}
                onChange={(e) => setDocTitle(e.target.value)}
                placeholder="文档标题"
                style={{ flex: 1 }}
              />
            </div>
            <div style={{ marginTop: 8 }}>
              <textarea value={docContent} onChange={(e) => setDocContent(e.target.value)} />
            </div>
            <div className="row">
              <button onClick={handleImportDoc}>导入 TXT 文档</button>
              <input
                value={aclSubject}
                onChange={(e) => setAclSubject(e.target.value)}
                placeholder="员工 ID"
                style={{ width: 110 }}
              />
              <button className="success" onClick={handleGrantAcl}>
                授予阅读权
              </button>
              <button className="danger" onClick={handleRevokeAcl}>
                撤销阅读权
              </button>
            </div>
            {ragStatus && <div className="notice">{ragStatus}</div>}
          </section>

          <section className="card">
            <h2>授权检索与带行号引用复验</h2>
            <div className="row">
              <input
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="输入检索关键词或编号"
                style={{ flex: 1 }}
              />
              <button onClick={handleSearch}>混合检索</button>
            </div>
            {hits.map((h) => (
              <div key={h.chunk_id} className="hit-item">
                <div>
                  <strong>{h.document_title}</strong> v{h.version_no} · 行 {h.locator.start_line}-
                  {h.locator.end_line} · 分数 {h.score}
                </div>
                <div style={{ fontSize: 13, marginTop: 4 }}>{h.text}</div>
                <div className="row">
                  <button className="secondary" onClick={() => handleOpenCitation(h.chunk_id)}>
                    打开引用复验原文
                  </button>
                </div>
              </div>
            ))}
            {citation && (
              <div style={{ marginTop: 12 }}>
                <h3>引用原文核验（行 {citation.locator.start_line}-{citation.locator.end_line}）</h3>
                <div className="code-box">{citation.text}</div>
              </div>
            )}
          </section>
        </div>
      )}

      {tab === "candidate" && (
        <section className="card">
          <h2>候选人简历查看、幂等提交同意（RDA-008）与撤回同意</h2>
          <div className="row">
            <input
              value={candidateId}
              onChange={(e) => setCandidateId(e.target.value)}
              placeholder="候选人编号（如 cand-1）"
            />
            <button onClick={handleReadResume}>查看简历</button>
            <button className="success" onClick={handleConsentSubmit}>
              幂等提交同意书 v1
            </button>
            <button className="danger" onClick={handleConsentWithdraw}>
              撤回同意书
            </button>
          </div>
          <div className="code-box" style={{ marginTop: 12 }}>
            {candidateOutput || "点击上方按钮查看服务端权限判断与返回结果"}
          </div>
        </section>
      )}

      {tab === "agent" && (
        <div className="grid">
          <section className="card">
            <h2>招聘交付 Agent（SSE 实时流）</h2>
            <div className="row">
              <input
                value={jobOrderId}
                onChange={(e) => setJobOrderId(e.target.value)}
                placeholder="职位项目编号"
              />
              <button onClick={handleRunAgentStream}>流式运行 Agent</button>
              <button className="secondary" onClick={handleCreatePreview}>
                生成审批预览单
              </button>
            </div>
            <div style={{ marginTop: 8 }}>
              <textarea value={rawJd} onChange={(e) => setRawJd(e.target.value)} />
            </div>
            {agentSteps.map((s) => (
              <div key={`${s.step_no}-${s.node_name}`} className="hit-item">
                <span className="badge ok">Step {s.step_no}</span> <strong>{s.node_name}</strong> ·{" "}
                {s.summary}
              </div>
            ))}
            {agentResult && (
              <div className="code-box" style={{ marginTop: 10 }}>
                {JSON.stringify(agentResult, null, 2)}
              </div>
            )}
          </section>

          <section className="card">
            <h2>B3 人工审批、执行验证与补偿回滚台</h2>
            <div className="row">
              <button className="secondary" onClick={loadApprovals}>
                刷新审批列表
              </button>
            </div>
            {approvalMsg && <div className="notice">{approvalMsg}</div>}
            {approvals.map((a) => {
              const id = String(a.approval_id);
              const st = String(a.status);
              return (
                <div key={id} className="hit-item">
                  <div>
                    <strong>{id}</strong> · <span className="badge">{st}</span> · 候选人{" "}
                    {String(a.target_resource_id)}
                  </div>
                  <div className="row">
                    {st === "pending_approval" && (
                      <>
                        <button className="success" onClick={() => handleApproveAction(id, "approve")}>
                          批准并执行核验
                        </button>
                        <button className="danger" onClick={() => handleApproveAction(id, "reject")}>
                          拒绝
                        </button>
                      </>
                    )}
                    {st === "verified" && (
                      <button className="danger" onClick={() => handleCompensate(id)}>
                        执行幂等补偿回滚
                      </button>
                    )}
                  </div>
                </div>
              );
            })}
          </section>
        </div>
      )}

      {tab === "audit" && (
        <section className="card">
          <h2>只读不可变审计事件查询（仅管理员/审计员）</h2>
          <div className="row">
            <input
              value={auditReqFilter}
              onChange={(e) => setAuditReqFilter(e.target.value)}
              placeholder="按 X-Request-Id 过滤（留空查最近记录）"
              style={{ flex: 1 }}
            />
            <button onClick={loadAuditEvents}>查询审计</button>
          </div>
          {auditMsg && <div className="notice">{auditMsg}</div>}
          <div className="code-box" style={{ marginTop: 10 }}>
            {JSON.stringify(auditItems, null, 2)}
          </div>
        </section>
      )}
    </div>
  );
}
