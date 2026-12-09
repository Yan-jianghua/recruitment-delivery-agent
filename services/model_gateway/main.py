"""模型网关微服务 FastAPI 入口（Port 8001）。

对外（仅对内网其他微服务）提供 OpenAI 兼容协议：
- POST /v1/chat/completions（支持 stream=false 和 SSE stream=true）
- POST /v1/embeddings
- POST /v1/rerank
- GET  /v1/usage/{tenant_id}
- GET  /health

安全边界：
- 强制校验内部服务令牌（Authorization: Bearer <token> 或 X-Internal-Token），缺失或无效返回 401；
- 唯一读取厂商 API Key，不向调用方或日志泄露任何密钥与提示词原文。
"""

import json
import uuid
from collections.abc import Iterator
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.observability import RequestIdMiddleware
from services.model_gateway.config import GatewaySettings, get_gateway_settings
from services.model_gateway.providers import (
    BudgetExceededError,
    ModelGatewayEngine,
    UpstreamError,
    build_default_engine,
    compute_local_embedding,
    compute_local_rerank,
    estimate_tokens,
)

app = FastAPI(
    title="RDA Model Gateway",
    version="1.0.0",
    description="统一大模型网关（百炼为主、DeepSeek 为备、重试、主备切换、记账与预算上限）",
)
app.add_middleware(RequestIdMiddleware, service_name="rda-model-gateway")

_default_engine: ModelGatewayEngine | None = None


def get_engine() -> ModelGatewayEngine:
    """获取或延迟初始化网关引擎（测试可用 dependency_overrides 替换为假上游）。"""
    global _default_engine
    if _default_engine is None:
        _default_engine = build_default_engine(get_gateway_settings())
    return _default_engine


def verify_internal_token(
    settings: Annotated[GatewaySettings, Depends(get_gateway_settings)],
    authorization: Annotated[str | None, Header()] = None,
    x_internal_token: Annotated[str | None, Header()] = None,
) -> None:
    """服务间认证：未带有效内部令牌一律返回 401。"""
    candidate_token = ""
    if x_internal_token:
        candidate_token = x_internal_token.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        candidate_token = authorization[7:].strip()

    if not candidate_token or candidate_token != settings.mgw_internal_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid internal service token",
            headers={"WWW-Authenticate": "Bearer"},
        )


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: str = Field(pattern="^(system|user|assistant|tool)$")
    content: str = Field(min_length=1, max_length=20000)


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = "qwen-plus"
    messages: list[ChatMessage] = Field(min_length=1)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    stream: bool = False
    tenant_id: str = Field(default="tenant-1", min_length=1, max_length=64)


class EmbeddingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = "text-embedding-v3"
    input: str | list[str]
    tenant_id: str = Field(default="tenant-1", min_length=1, max_length=64)


class RerankRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = "gte-rerank"
    query: str = Field(min_length=1, max_length=2000)
    documents: list[str] = Field(min_length=1, max_length=100)
    top_n: int | None = Field(default=None, ge=1, le=100)
    tenant_id: str = Field(default="tenant-1", min_length=1, max_length=64)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "model_gateway"}


@app.post("/v1/chat/completions", response_model=None)
def chat_completions(
    body: ChatCompletionRequest,
    _: Annotated[None, Depends(verify_internal_token)],
    engine: Annotated[ModelGatewayEngine, Depends(get_engine)],
) -> dict[str, Any] | StreamingResponse:
    """OpenAI 兼容对话补全接口，支持非流式与 SSE 流式输出。"""
    msg_dicts = [{"role": m.role, "content": m.content} for m in body.messages]
    try:
        result = engine.complete_chat(
            tenant_id=body.tenant_id,
            messages=msg_dicts,
            temperature=body.temperature,
        )
    except BudgetExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
        ) from exc
    except UpstreamError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Model upstream unavailable",
        ) from exc

    completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"

    if body.stream:

        def _sse_stream() -> Iterator[str]:
            # 按小段输出 SSE 事件，便于前端或 curl 逐段渲染
            step = 8
            for idx in range(0, len(result.content), step):
                chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "model": result.model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": result.content[idx : idx + step]},
                            "finish_reason": None,
                        }
                    ],
                }
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            final_chunk = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "model": result.model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "gateway": {
                    "provider": result.provider,
                    "retries": result.retries,
                    "failover": result.failover,
                    "cost_usd": result.cost_usd,
                },
            }
            yield f"data: {json.dumps(final_chunk, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(_sse_stream(), media_type="text/event-stream")

    return {
        "id": completion_id,
        "object": "chat.completion",
        "model": result.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": result.content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "total_tokens": result.prompt_tokens + result.completion_tokens,
        },
        "gateway": {
            "provider": result.provider,
            "retries": result.retries,
            "failover": result.failover,
            "cost_usd": result.cost_usd,
        },
    }


@app.post("/v1/embeddings")
def create_embeddings(
    body: EmbeddingRequest,
    _: Annotated[None, Depends(verify_internal_token)],
    engine: Annotated[ModelGatewayEngine, Depends(get_engine)],
) -> dict[str, Any]:
    """OpenAI 兼容向量接口，并将向量化费用计入租户账本（W18）。"""
    try:
        engine.ledger.check_budget(body.tenant_id)
    except BudgetExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
        ) from exc

    inputs = [body.input] if isinstance(body.input, str) else body.input
    data_items: list[dict[str, Any]] = []
    total_tokens = 0
    for idx, text in enumerate(inputs):
        vec = compute_local_embedding(text)
        total_tokens += estimate_tokens(text)
        data_items.append({"object": "embedding", "index": idx, "embedding": vec})

    cost = engine.ledger.record_embedding(
        tenant_id=body.tenant_id,
        provider="dashscope",
        model=body.model,
        tokens=total_tokens,
    )
    return {
        "object": "list",
        "model": body.model,
        "data": data_items,
        "usage": {"prompt_tokens": total_tokens, "total_tokens": total_tokens},
        "gateway": {"provider": "dashscope", "cost_usd": cost},
    }


@app.post("/v1/rerank")
def rerank_documents(
    body: RerankRequest,
    _: Annotated[None, Depends(verify_internal_token)],
    engine: Annotated[ModelGatewayEngine, Depends(get_engine)],
) -> dict[str, Any]:
    """重排接口（W22），对混合检索候选片段做二次精排并计入账本。"""
    try:
        engine.ledger.check_budget(body.tenant_id)
    except BudgetExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
        ) from exc

    ranked = compute_local_rerank(body.query, body.documents, top_n=body.top_n)
    cost = engine.ledger.record_rerank(
        tenant_id=body.tenant_id,
        provider="dashscope",
        model=body.model,
        doc_count=len(body.documents),
    )
    return {
        "model": body.model,
        "results": [{"index": idx, "relevance_score": score} for idx, score in ranked],
        "gateway": {"provider": "dashscope", "cost_usd": cost},
    }


@app.get("/v1/usage/{tenant_id}")
def get_tenant_usage(
    tenant_id: str,
    _: Annotated[None, Depends(verify_internal_token)],
    engine: Annotated[ModelGatewayEngine, Depends(get_engine)],
) -> dict[str, Any]:
    """查询指定租户当日 token 消耗、费用与预算余额。"""
    usage = engine.ledger.get_usage(tenant_id)
    budget = engine.ledger.get_budget(tenant_id)
    return {
        "tenant_id": tenant_id,
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "embedding_tokens": usage.embedding_tokens,
        "rerank_calls": usage.rerank_calls,
        "request_count": usage.request_count,
        "total_cost_usd": usage.total_cost_usd,
        "daily_budget_usd": budget,
        "remaining_budget_usd": round(max(0.0, budget - usage.total_cost_usd), 8),
    }
