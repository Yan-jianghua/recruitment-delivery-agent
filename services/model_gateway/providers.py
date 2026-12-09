"""模型网关核心引擎：上游路由、重试、指数退避、主备切换、记账与预算上限。

覆盖 W13~W15 与 W18、W22 的全部要求：
- 重试策略：仅对超时、429、5xx 做指数退避重试；400/401/403 直接失败，不盲目重试。
- 主备切换：百炼（dashscope）失败后自动切换到 DeepSeek（deepseek）。
- 记账与预算：按 tenant_id 累计对话、embedding、rerank 的 token 与费用，超预算拒绝。
- 安全边界：日志绝不打印提示词原文或厂商 API Key。
"""

import hashlib
import json
import math
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from app.observability import get_structured_logger, utc_now_iso
from services.model_gateway.config import GatewaySettings

logger = get_structured_logger("rda-model-gateway")

# 参考单价（美元 / 1K tokens，用于演示预算核算；接入真实账单前按官方文档核对）
MODEL_PRICING_PER_1K: dict[str, tuple[float, float]] = {
    "qwen-plus": (0.0004, 0.0012),
    "deepseek-chat": (0.00027, 0.0011),
    "text-embedding-v3": (0.00007, 0.0),
    "gte-rerank": (0.0001, 0.0),
}

# 用于提取中英文混合词元（保留编号如 ORD-1001、技术词如 Python/PostgreSQL 以及过滤停用词后的中文词元）
_ASCII_TOKEN_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+#-]*")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_CJK_STOP_CHARS = frozenset(
    "的是在了吗呢什么多少哪些如何怎样会可以有和与为要对被谁将这那于都也把啊呀哦之哪几"
)


class UpstreamError(Exception):
    """上游模型厂商返回错误。"""

    def __init__(self, message: str, *, status_code: int, retryable: bool) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class BudgetExceededError(Exception):
    """租户当日模型预算耗尽。"""


class ChatUpstream(Protocol):
    """上游对话模型抽象协议，便于真实 HTTP 调用与测试假上游替换。"""

    provider_name: str
    model_name: str

    def chat(
        self, messages: list[dict[str, str]], *, temperature: float = 0.0
    ) -> tuple[str, int, int]: ...


@dataclass
class TenantUsage:
    """单租户累计用量与当日预算账本。"""

    tenant_id: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    embedding_tokens: int = 0
    rerank_calls: int = 0
    request_count: int = 0
    total_cost_usd: float = 0.0
    traces: list[dict[str, Any]] = field(default_factory=list)


class UsageLedger:
    """按租户统计 token、费用与调用轨迹（可对接 Langfuse 上报）。"""

    def __init__(self, default_daily_budget_usd: float = 5.0) -> None:
        self._default_budget = default_daily_budget_usd
        self._custom_budgets: dict[str, float] = {}
        self._usage: dict[str, TenantUsage] = {}

    def set_budget(self, tenant_id: str, budget_usd: float) -> None:
        """为指定租户设置每日预算上限。"""
        self._custom_budgets[tenant_id] = budget_usd

    def get_budget(self, tenant_id: str) -> float:
        return self._custom_budgets.get(tenant_id, self._default_budget)

    def get_usage(self, tenant_id: str) -> TenantUsage:
        if tenant_id not in self._usage:
            self._usage[tenant_id] = TenantUsage(tenant_id=tenant_id)
        return self._usage[tenant_id]

    def check_budget(self, tenant_id: str) -> None:
        """调用模型前检查预算，超额立即阻断。"""
        usage = self.get_usage(tenant_id)
        limit = self.get_budget(tenant_id)
        if usage.total_cost_usd >= limit:
            raise BudgetExceededError(
                f"Tenant {tenant_id} exceeded daily budget (${limit:.4f})"
            )

    def record_chat(
        self,
        *,
        tenant_id: str,
        provider: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        retries: int,
        failover: bool,
        latency_ms: float,
    ) -> float:
        in_price, out_price = MODEL_PRICING_PER_1K.get(model, (0.0005, 0.0015))
        cost = (prompt_tokens / 1000.0) * in_price + (
            completion_tokens / 1000.0
        ) * out_price
        usage = self.get_usage(tenant_id)
        usage.prompt_tokens += prompt_tokens
        usage.completion_tokens += completion_tokens
        usage.request_count += 1
        usage.total_cost_usd = round(usage.total_cost_usd + cost, 8)
        usage.traces.append(
            {
                "kind": "chat",
                "provider": provider,
                "model": model,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "retries": retries,
                "failover": failover,
                "latency_ms": round(latency_ms, 2),
                "cost_usd": round(cost, 8),
                "timestamp": utc_now_iso(),
            }
        )
        return cost

    def record_embedding(
        self, *, tenant_id: str, provider: str, model: str, tokens: int
    ) -> float:
        in_price, _ = MODEL_PRICING_PER_1K.get(model, (0.00007, 0.0))
        cost = (tokens / 1000.0) * in_price
        usage = self.get_usage(tenant_id)
        usage.embedding_tokens += tokens
        usage.request_count += 1
        usage.total_cost_usd = round(usage.total_cost_usd + cost, 8)
        usage.traces.append(
            {
                "kind": "embedding",
                "provider": provider,
                "model": model,
                "tokens": tokens,
                "cost_usd": round(cost, 8),
                "timestamp": utc_now_iso(),
            }
        )
        return cost

    def record_rerank(
        self, *, tenant_id: str, provider: str, model: str, doc_count: int
    ) -> float:
        cost = 0.0001 * max(1, doc_count) / 10.0
        usage = self.get_usage(tenant_id)
        usage.rerank_calls += 1
        usage.request_count += 1
        usage.total_cost_usd = round(usage.total_cost_usd + cost, 8)
        usage.traces.append(
            {
                "kind": "rerank",
                "provider": provider,
                "model": model,
                "doc_count": doc_count,
                "cost_usd": round(cost, 8),
                "timestamp": utc_now_iso(),
            }
        )
        return cost

    def reset(self) -> None:
        self._usage.clear()
        self._custom_budgets.clear()


def tokenize_for_embedding(text: str) -> list[str]:
    """切分中英文混合文本：英文/编号按词保留，中文过滤虚词后按双字词切分以提升区分度。"""
    tokens: list[str] = list(_ASCII_TOKEN_RE.findall(text.lower()))
    for run in _CJK_RUN_RE.findall(text):
        # 按停用虚词切出实词片段，避免"的是多少什么"制造虚假重叠
        segments: list[str] = []
        buf: list[str] = []
        for ch in run:
            if ch in _CJK_STOP_CHARS:
                if buf:
                    segments.append("".join(buf))
                    buf = []
            else:
                buf.append(ch)
        if buf:
            segments.append("".join(buf))

        for seg in segments:
            if len(seg) == 1:
                tokens.append(seg)
            else:
                for i in range(len(seg) - 1):
                    tokens.append(seg[i : i + 2])
    return tokens


def compute_local_embedding(text: str, dims: int = 64) -> list[float]:
    """确定性 64 维哈希语义向量（用于离线/CI/本地演示，零外部费用）。

    同一个文本永远得到相同的单位向量，语义/词汇相近的句子余弦相似度明显高于无关句子。
    """
    vec = [0.0] * dims
    tokens = tokenize_for_embedding(text)
    if not tokens:
        return vec
    counts: dict[str, int] = defaultdict(int)
    for tok in tokens:
        counts[tok] += 1
    for tok, freq in counts.items():
        digest = hashlib.sha256(tok.encode("utf-8")).digest()
        # 每个词元映射到 3 个带符号维度，减少哈希碰撞并保留词频权重
        weight = 1.0 + math.log(freq)
        for slot in range(3):
            idx = digest[slot] % dims
            sign = 1.0 if (digest[slot + 3] % 2 == 0) else -1.0
            vec[idx] += sign * weight
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        return vec
    return [round(v / norm, 6) for v in vec]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """计算两个向量的余弦相似度。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def compute_local_rerank(
    query: str, documents: list[str], top_n: int | None = None
) -> list[tuple[int, float]]:
    """本地确定性重排器：结合精确子串、词元覆盖率与向量余弦相似度打分。"""
    q_lower = query.strip().lower()
    q_tokens = set(tokenize_for_embedding(query))
    q_vec = compute_local_embedding(query)
    scored: list[tuple[int, float]] = []
    for idx, doc in enumerate(documents):
        doc_lower = doc.lower()
        doc_tokens = set(tokenize_for_embedding(doc))
        overlap = (len(q_tokens & doc_tokens) / len(q_tokens)) if q_tokens else 0.0
        exact_bonus = 0.35 if (q_lower and q_lower in doc_lower) else 0.0
        vec_sim = max(0.0, cosine_similarity(q_vec, compute_local_embedding(doc)))
        score = round(0.45 * overlap + 0.35 * vec_sim + exact_bonus, 6)
        scored.append((idx, score))
    scored.sort(key=lambda item: (-item[1], item[0]))
    if top_n is not None:
        return scored[:top_n]
    return scored


def estimate_tokens(text: str) -> int:
    """估算文本 token 数（粗略按字符长度折算，至少为 1）。"""
    return max(1, len(text) // 2)


class OpenAICompatibleUpstream:
    """调用支持 OpenAI 兼容协议的真实上游（阿里云百炼 DashScope / DeepSeek）。"""

    def __init__(
        self,
        *,
        provider_name: str,
        base_url: str,
        api_key: str,
        model_name: str,
        timeout_seconds: float = 15.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.provider_name = provider_name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model_name = model_name
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    def chat(
        self, messages: list[dict[str, str]], *, temperature: float = 0.0
    ) -> tuple[str, int, int]:
        if not self.api_key:
            raise UpstreamError(
                f"{self.provider_name} api key missing",
                status_code=401,
                retryable=False,
            )
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model_name,
            "messages": messages,
            "temperature": temperature,
        }
        try:
            with httpx.Client(
                timeout=self.timeout_seconds, transport=self._transport
            ) as client:
                resp = client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                )
        except httpx.TimeoutException as exc:
            raise UpstreamError(
                f"{self.provider_name} request timed out",
                status_code=504,
                retryable=True,
            ) from exc
        except httpx.HTTPError as exc:
            raise UpstreamError(
                f"{self.provider_name} network error",
                status_code=503,
                retryable=True,
            ) from exc

        if resp.status_code in {429} or resp.status_code >= 500:
            raise UpstreamError(
                f"{self.provider_name} transient HTTP {resp.status_code}",
                status_code=resp.status_code,
                retryable=True,
            )
        if resp.status_code >= 400:
            raise UpstreamError(
                f"{self.provider_name} non-retryable HTTP {resp.status_code}",
                status_code=resp.status_code,
                retryable=False,
            )

        data = resp.json()
        content = str(data["choices"][0]["message"]["content"])
        usage = data.get("usage", {})
        prompt_tokens = int(usage.get("prompt_tokens", estimate_tokens(str(messages))))
        completion_tokens = int(
            usage.get("completion_tokens", estimate_tokens(content))
        )
        return content, prompt_tokens, completion_tokens


class DeterministicMockUpstream:
    """离线/测试用的确定性模拟上游，不消耗外部 API 费用。"""

    def __init__(self, provider_name: str, model_name: str) -> None:
        self.provider_name = provider_name
        self.model_name = model_name

    def chat(
        self, messages: list[dict[str, str]], *, temperature: float = 0.0
    ) -> tuple[str, int, int]:
        del temperature
        last_user = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                last_user = msg.get("content", "")
                break
        prompt_tokens = sum(estimate_tokens(m.get("content", "")) for m in messages)
        if "JSON_SCHEMA_JOB_PARSE" in last_user:
            reply = json.dumps(
                {
                    "title": "高级后端工程师",
                    "must_have_skills": ["Python", "PostgreSQL"],
                    "nice_to_have_skills": ["FastAPI", "Docker"],
                    "min_years": 3,
                    "education": "本科及以上",
                    "location": "上海",
                    "salary_range": "25k-35k",
                    "shift_info": "待确认",
                    "language_req": "英语可读写技术文档",
                    "certifications": [],
                    "forbidden_conditions": [],
                    "pending_confirmation": ["shift_info"],
                },
                ensure_ascii=False,
            )
        else:
            summary = last_user.strip().splitlines()[0][:80] if last_user else "空请求"
            reply = f"[{self.provider_name}/{self.model_name}] 已基于授权上下文完成处理：{summary}"
        completion_tokens = estimate_tokens(reply)
        return reply, prompt_tokens, completion_tokens


@dataclass
class ChatGatewayResult:
    """网关一次对话请求的标准化返回结果。"""

    content: str
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    retries: int
    failover: bool
    cost_usd: float


class ModelGatewayEngine:
    """模型网关调度核心：负责预算检查、重试、指数退避、主备切换和审计日志。"""

    def __init__(
        self,
        *,
        primary: ChatUpstream,
        fallback: ChatUpstream | None,
        ledger: UsageLedger,
        max_retries: int = 2,
        backoff_base_seconds: float = 0.02,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.ledger = ledger
        self.max_retries = max_retries
        self.backoff_base_seconds = backoff_base_seconds

    def complete_chat(
        self,
        *,
        tenant_id: str,
        messages: list[dict[str, str]],
        temperature: float = 0.0,
    ) -> ChatGatewayResult:
        """执行带预算校验、重试与主备切换的对话调用。"""
        self.ledger.check_budget(tenant_id)
        started = time.perf_counter()

        total_retries = 0
        last_error: UpstreamError | None = None

        # 先尝试主模型（百炼 DashScope）
        for attempt in range(self.max_retries + 1):
            try:
                content, p_tok, c_tok = self.primary.chat(
                    messages, temperature=temperature
                )
                latency_ms = (time.perf_counter() - started) * 1000.0
                cost = self.ledger.record_chat(
                    tenant_id=tenant_id,
                    provider=self.primary.provider_name,
                    model=self.primary.model_name,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    retries=total_retries,
                    failover=False,
                    latency_ms=latency_ms,
                )
                logger.info(
                    "gateway_chat_succeeded",
                    extra={
                        "extra_fields": {
                            "tenant_id": tenant_id,
                            "provider": self.primary.provider_name,
                            "model": self.primary.model_name,
                            "retries": total_retries,
                            "failover": False,
                            "prompt_tokens": p_tok,
                            "completion_tokens": c_tok,
                        }
                    },
                )
                return ChatGatewayResult(
                    content=content,
                    provider=self.primary.provider_name,
                    model=self.primary.model_name,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    retries=total_retries,
                    failover=False,
                    cost_usd=cost,
                )
            except UpstreamError as exc:
                last_error = exc
                if not exc.retryable:
                    # 401/403/400 等非可重试错误不重试，但如配置了备选厂商仍可尝试主备切换
                    break
                if attempt < self.max_retries:
                    total_retries += 1
                    time.sleep(self.backoff_base_seconds * (2**attempt))

        # 主模型失败后切换到备用模型（DeepSeek）
        if self.fallback is not None:
            for attempt in range(self.max_retries + 1):
                try:
                    content, p_tok, c_tok = self.fallback.chat(
                        messages, temperature=temperature
                    )
                    latency_ms = (time.perf_counter() - started) * 1000.0
                    cost = self.ledger.record_chat(
                        tenant_id=tenant_id,
                        provider=self.fallback.provider_name,
                        model=self.fallback.model_name,
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        retries=total_retries,
                        failover=True,
                        latency_ms=latency_ms,
                    )
                    logger.info(
                        "gateway_chat_failover_succeeded",
                        extra={
                            "extra_fields": {
                                "tenant_id": tenant_id,
                                "provider": self.fallback.provider_name,
                                "model": self.fallback.model_name,
                                "retries": total_retries,
                                "failover": True,
                            }
                        },
                    )
                    return ChatGatewayResult(
                        content=content,
                        provider=self.fallback.provider_name,
                        model=self.fallback.model_name,
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        retries=total_retries,
                        failover=True,
                        cost_usd=cost,
                    )
                except UpstreamError as exc:
                    last_error = exc
                    if not exc.retryable:
                        break
                    if attempt < self.max_retries:
                        total_retries += 1
                        time.sleep(self.backoff_base_seconds * (2**attempt))

        assert last_error is not None
        raise last_error


def build_default_engine(settings: GatewaySettings) -> ModelGatewayEngine:
    """根据配置构建默认网关引擎（优先遵循 mock 模式或真实密钥可用性）。"""
    ledger = UsageLedger(default_daily_budget_usd=settings.mgw_daily_budget_usd)
    use_real_dashscope = (not settings.mgw_mock_mode) and bool(
        settings.dashscope_api_key
    )
    use_real_deepseek = (not settings.mgw_mock_mode) and bool(settings.deepseek_api_key)

    primary: ChatUpstream = (
        OpenAICompatibleUpstream(
            provider_name="dashscope",
            base_url=settings.dashscope_base_url,
            api_key=settings.dashscope_api_key,
            model_name=settings.dashscope_chat_model,
            timeout_seconds=settings.mgw_timeout_seconds,
        )
        if use_real_dashscope
        else DeterministicMockUpstream("dashscope", settings.dashscope_chat_model)
    )
    fallback: ChatUpstream = (
        OpenAICompatibleUpstream(
            provider_name="deepseek",
            base_url=settings.deepseek_base_url,
            api_key=settings.deepseek_api_key,
            model_name=settings.deepseek_chat_model,
            timeout_seconds=settings.mgw_timeout_seconds,
        )
        if use_real_deepseek
        else DeterministicMockUpstream("deepseek", settings.deepseek_chat_model)
    )
    return ModelGatewayEngine(
        primary=primary,
        fallback=fallback,
        ledger=ledger,
        max_retries=settings.mgw_max_retries,
        backoff_base_seconds=settings.mgw_backoff_base_seconds,
    )
