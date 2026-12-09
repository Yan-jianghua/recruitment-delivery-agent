"""模型网关微服务与结构化输出测试（W13~W15、W18、W22）。"""

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from services.model_gateway.main import app as gateway_app
from services.model_gateway.main import get_engine
from services.model_gateway.providers import (
    DeterministicMockUpstream,
    ModelGatewayEngine,
    UpstreamError,
    UsageLedger,
)
from services.model_gateway.structured import (
    StructuredOutputError,
    generate_structured_output,
)

INTERNAL_HEADERS = {"Authorization": "Bearer dev-internal-service-token"}


class FlakyUpstream:
    """假上游：可配置前 N 次抛出指定错误，之后返回成功。"""

    def __init__(
        self,
        provider_name: str,
        model_name: str,
        *,
        failures: list[UpstreamError],
        reply: str = "recovered-reply",
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self._failures = list(failures)
        self._reply = reply
        self.calls = 0

    def chat(
        self, messages: list[dict[str, str]], *, temperature: float = 0.0
    ) -> tuple[str, int, int]:
        del messages, temperature
        self.calls += 1
        if self._failures:
            raise self._failures.pop(0)
        return self._reply, 20, 10


def test_gateway_rejects_missing_or_wrong_internal_token() -> None:
    """W13：没带内部令牌或令牌错误的请求一律返回 401。"""
    client = TestClient(gateway_app)
    r1 = client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert r1.status_code == 401

    r2 = client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer wrong-token"},
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert r2.status_code == 401


def test_gateway_retry_on_timeout_then_succeed() -> None:
    """W14：第一次超时、第二次成功，验证重试次数与主厂商路由。"""
    primary = FlakyUpstream(
        "dashscope",
        "qwen-plus",
        failures=[UpstreamError("timeout", status_code=504, retryable=True)],
        reply="ok-after-retry",
    )
    fallback = DeterministicMockUpstream("deepseek", "deepseek-chat")
    engine = ModelGatewayEngine(
        primary=primary,
        fallback=fallback,
        ledger=UsageLedger(default_daily_budget_usd=5.0),
        max_retries=2,
        backoff_base_seconds=0.001,
    )
    gateway_app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(gateway_app)
        resp = client.post(
            "/v1/chat/completions",
            headers=INTERNAL_HEADERS,
            json={
                "tenant_id": "tenant-1",
                "messages": [{"role": "user", "content": "你好"}],
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["choices"][0]["message"]["content"] == "ok-after-retry"
        assert body["gateway"]["provider"] == "dashscope"
        assert body["gateway"]["retries"] == 1
        assert body["gateway"]["failover"] is False
    finally:
        gateway_app.dependency_overrides.pop(get_engine, None)


def test_gateway_failover_from_dashscope_to_deepseek() -> None:
    """W14：主模型百炼持续失败时自动切换到备用模型 DeepSeek。"""
    primary = FlakyUpstream(
        "dashscope",
        "qwen-plus",
        failures=[
            UpstreamError("503", status_code=503, retryable=True),
            UpstreamError("503", status_code=503, retryable=True),
        ],
    )
    fallback = FlakyUpstream(
        "deepseek", "deepseek-chat", failures=[], reply="served-by-deepseek"
    )
    engine = ModelGatewayEngine(
        primary=primary,
        fallback=fallback,
        ledger=UsageLedger(default_daily_budget_usd=5.0),
        max_retries=1,
        backoff_base_seconds=0.001,
    )
    gateway_app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(gateway_app)
        resp = client.post(
            "/v1/chat/completions",
            headers=INTERNAL_HEADERS,
            json={
                "tenant_id": "tenant-1",
                "messages": [{"role": "user", "content": "测试主备切换"}],
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["choices"][0]["message"]["content"] == "served-by-deepseek"
        assert body["gateway"]["provider"] == "deepseek"
        assert body["gateway"]["failover"] is True
        assert primary.calls == 2
        assert fallback.calls == 1
    finally:
        gateway_app.dependency_overrides.pop(get_engine, None)


def test_gateway_enforces_daily_tenant_budget() -> None:
    """W14：租户每日预算用完时返回 429，不再调用上游。"""
    ledger = UsageLedger(default_daily_budget_usd=0.00001)
    engine = ModelGatewayEngine(
        primary=DeterministicMockUpstream("dashscope", "qwen-plus"),
        fallback=DeterministicMockUpstream("deepseek", "deepseek-chat"),
        ledger=ledger,
    )
    gateway_app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(gateway_app)
        # 第一次消耗少量费用，使租户超过极低预算
        first = client.post(
            "/v1/chat/completions",
            headers=INTERNAL_HEADERS,
            json={
                "tenant_id": "tenant-budget",
                "messages": [{"role": "user", "content": "x" * 200}],
            },
        )
        assert first.status_code == 200

        # 第二次在预算检查阶段即返回 429
        second = client.post(
            "/v1/chat/completions",
            headers=INTERNAL_HEADERS,
            json={
                "tenant_id": "tenant-budget",
                "messages": [{"role": "user", "content": "再次调用"}],
            },
        )
        assert second.status_code == 429
    finally:
        gateway_app.dependency_overrides.pop(get_engine, None)


def test_gateway_streaming_embeddings_rerank_and_usage() -> None:
    """W15 / W18 / W22：验证 SSE 流式输出、向量接口、重排接口及统一记账。"""
    engine = ModelGatewayEngine(
        primary=DeterministicMockUpstream("dashscope", "qwen-plus"),
        fallback=DeterministicMockUpstream("deepseek", "deepseek-chat"),
        ledger=UsageLedger(default_daily_budget_usd=5.0),
    )
    gateway_app.dependency_overrides[get_engine] = lambda: engine
    try:
        client = TestClient(gateway_app)
        # 1. SSE 流式输出
        stream_resp = client.post(
            "/v1/chat/completions",
            headers=INTERNAL_HEADERS,
            json={
                "tenant_id": "tenant-stream",
                "stream": True,
                "messages": [{"role": "user", "content": "你好世界"}],
            },
        )
        assert stream_resp.status_code == 200
        assert "text/event-stream" in stream_resp.headers["content-type"]
        assert "data: [DONE]" in stream_resp.text

        # 2. Embedding 接口
        emb_resp = client.post(
            "/v1/embeddings",
            headers=INTERNAL_HEADERS,
            json={
                "tenant_id": "tenant-stream",
                "input": ["Python 后端开发", "跨境电商跟单"],
            },
        )
        assert emb_resp.status_code == 200
        assert len(emb_resp.json()["data"]) == 2
        assert len(emb_resp.json()["data"][0]["embedding"]) == 64

        # 3. Rerank 接口
        rerank_resp = client.post(
            "/v1/rerank",
            headers=INTERNAL_HEADERS,
            json={
                "tenant_id": "tenant-stream",
                "query": "Python PostgreSQL",
                "documents": ["厨师三年经验", "高级 Python 和 PostgreSQL 开发工程师"],
                "top_n": 2,
            },
        )
        assert rerank_resp.status_code == 200
        assert rerank_resp.json()["results"][0]["index"] == 1

        # 4. 统一账本验证（chat + embedding + rerank 都已记账）
        usage_resp = client.get("/v1/usage/tenant-stream", headers=INTERNAL_HEADERS)
        assert usage_resp.status_code == 200
        usage = usage_resp.json()
        assert usage["request_count"] == 3
        assert usage["embedding_tokens"] > 0
        assert usage["rerank_calls"] == 1
        assert usage["total_cost_usd"] > 0
    finally:
        gateway_app.dependency_overrides.pop(get_engine, None)


class _SampleOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    min_years: int


def test_structured_output_success_retry_and_failure() -> None:
    """W15：覆盖结构化输出一次成功、重试后成功、彻底失败三种路径。"""
    # 1. 一次成功
    parsed, retries = generate_structured_output(
        prompt="parse",
        schema_cls=_SampleOut,
        call_llm=lambda _p: '```json\n{"title": "Python开发", "min_years": 3}\n```',
    )
    assert parsed.title == "Python开发"
    assert retries == 0

    # 2. 第一次格式错误，第二次重试成功
    answers = iter(['{"title": "缺字段"}', '{"title": "后端开发", "min_years": 5}'])
    parsed2, retries2 = generate_structured_output(
        prompt="parse",
        schema_cls=_SampleOut,
        call_llm=lambda _p: next(answers),
        max_retries=1,
    )
    assert parsed2.min_years == 5
    assert retries2 == 1

    # 3. 持续非法输出，抛出 StructuredOutputError
    with pytest.raises(StructuredOutputError):
        generate_structured_output(
            prompt="parse",
            schema_cls=_SampleOut,
            call_llm=lambda _p: "not valid json",
            max_retries=1,
        )
