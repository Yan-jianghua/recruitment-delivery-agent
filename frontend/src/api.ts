/**
 * 后端 API 统一封装：自动携带 Authorization Bearer 令牌与请求关联 ID。
 * 令牌仅存于当前浏览器内存状态，不硬编码真实凭据。
 */

const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "http://127.0.0.1:8000";

export interface MeIdentity {
  user_id: string;
  tenant_id: string;
  role: string;
}

export interface SearchHitItem {
  chunk_id: string;
  document_id: string;
  document_title: string;
  version_id: string;
  version_no: number;
  locator: { start_line: number; end_line: number };
  text: string;
  span_hash: string;
  as_of: string;
  score: number;
}

export interface CitationDetail {
  chunk_id: string;
  document_id: string;
  document_title: string;
  version_id: string;
  version_no: number;
  locator: { start_line: number; end_line: number };
  span_hash: string;
  as_of: string;
  text: string;
}

export interface AgentStepChunk {
  step_no: number;
  node_name: string;
  status: string;
  summary: string;
  data: Record<string, unknown>;
}

export async function apiRequest<T>(
  path: string,
  token: string,
  options: RequestInit = {},
): Promise<{ ok: boolean; status: number; requestId: string; data: T }> {
  const headers = new Headers(options.headers);
  if (token.trim()) {
    headers.set("Authorization", `Bearer ${token.trim()}`);
  }
  if (!headers.has("Content-Type") && options.body) {
    headers.set("Content-Type", "application/json");
  }
  const resp = await fetch(`${API_BASE}${path}`, { ...options, headers });
  const requestId = resp.headers.get("X-Request-Id") ?? "";
  const data = (await resp.json().catch(() => ({}))) as T;
  return { ok: resp.ok, status: resp.status, requestId, data };
}

export async function streamAgentRun(
  token: string,
  jobOrderId: string,
  rawJd: string,
  onEvent: (ev: AgentStepChunk) => void,
): Promise<void> {
  const resp = await fetch(`${API_BASE}/api/v1/agent/runs/stream`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token.trim()}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ job_order_id: jobOrderId, raw_jd: rawJd }),
  });

  if (!resp.ok || !resp.body) {
    const err = await resp.json().catch(() => ({ detail: `HTTP ${resp.status}` }));
    throw new Error(typeof err.detail === "string" ? err.detail : `HTTP ${resp.status}`);
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const parts = buffer.split("\n\n");
    buffer = parts.pop() ?? "";
    for (const part of parts) {
      const line = part.trim();
      if (!line.startsWith("data:")) continue;
      const payload = line.slice(5).trim();
      if (payload === "[DONE]") return;
      onEvent(JSON.parse(payload) as AgentStepChunk);
    }
  }
}
