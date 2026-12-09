"""独立权限治理检索微服务 FastAPI 入口（Port 8002，W20~W22）。

该服务不直接面向浏览器暴露，仅接受带内部服务令牌的调用方（业务服务 / Agent / MCP），
负责：
- POST /internal/chunk-and-embed：将规范化文本按行分块并生成向量；
- POST /internal/hybrid-search：在调用方已鉴权的片段集合中执行向量+全文混合检索、RRF 与重排；
- GET  /health：健康检查。
"""

import os
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from app.observability import RequestIdMiddleware
from services.retrieval.engine import (
    IndexedChunk,
    chunk_lines,
    hybrid_search_authorized_chunks,
    normalize_text,
)

app = FastAPI(
    title="RDA Retrieval Service",
    version="1.0.0",
    description="权限治理混合检索微服务（先授权后检索、向量+全文 RRF、可降级重排）",
)
app.add_middleware(RequestIdMiddleware, service_name="rda-retrieval")


def verify_internal_token(
    authorization: Annotated[str | None, Header()] = None,
    x_internal_token: Annotated[str | None, Header()] = None,
) -> None:
    expected = os.environ.get(
        "RDA_INTERNAL_SERVICE_TOKEN", "dev-internal-service-token"
    )
    token = ""
    if x_internal_token:
        token = x_internal_token.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not token or token != expected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid internal service token",
        )


class ChunkAndEmbedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    raw_text: str = Field(min_length=1, max_length=200000)
    lines_per_chunk: int = Field(default=4, ge=1, le=50)
    overlap_lines: int = Field(default=1, ge=0, le=20)


class CandidateChunkPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    tenant_id: str
    document_id: str
    document_title: str
    version_id: str
    version_no: int
    start_line: int
    end_line: int
    text: str
    span_hash: str
    as_of: str
    embedding: list[float]
    candidate_id: str | None = None
    job_order_id: str | None = None


class HybridSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=10, ge=1, le=20)
    authorized_chunks: list[CandidateChunkPayload]


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "retrieval"}


@app.post("/internal/chunk-and-embed")
def api_chunk_and_embed(
    body: ChunkAndEmbedRequest,
    _: Annotated[None, Depends(verify_internal_token)],
) -> dict[str, Any]:
    normalized = normalize_text(body.raw_text)
    drafts = chunk_lines(
        normalized,
        lines_per_chunk=body.lines_per_chunk,
        overlap_lines=body.overlap_lines,
    )
    return {
        "normalized_text": normalized,
        "line_count": len(normalized.split("\n")),
        "chunks": [
            {
                "chunk_index": d.chunk_index,
                "start_line": d.start_line,
                "end_line": d.end_line,
                "text": d.text,
                "span_hash": d.span_hash,
                "embedding": d.embedding,
            }
            for d in drafts
        ],
    }


@app.post("/internal/hybrid-search")
def api_hybrid_search(
    body: HybridSearchRequest,
    _: Annotated[None, Depends(verify_internal_token)],
) -> dict[str, Any]:
    chunks = [
        IndexedChunk(
            chunk_id=c.chunk_id,
            tenant_id=c.tenant_id,
            document_id=c.document_id,
            document_title=c.document_title,
            version_id=c.version_id,
            version_no=c.version_no,
            start_line=c.start_line,
            end_line=c.end_line,
            text=c.text,
            span_hash=c.span_hash,
            as_of=c.as_of,
            embedding=c.embedding,
            candidate_id=c.candidate_id,
            job_order_id=c.job_order_id,
        )
        for c in body.authorized_chunks
    ]
    result = hybrid_search_authorized_chunks(
        query=body.query,
        authorized_chunks=chunks,
        top_k=body.top_k,
    )
    return {
        "rerank_degraded": result.rerank_degraded,
        "items": [
            {
                "chunk_id": h.chunk_id,
                "document_id": h.document_id,
                "document_title": h.document_title,
                "version_id": h.version_id,
                "version_no": h.version_no,
                "locator": {"start_line": h.start_line, "end_line": h.end_line},
                "text": h.text,
                "span_hash": h.span_hash,
                "as_of": h.as_of,
                "score": h.score,
                "candidate_id": h.candidate_id,
            }
            for h in result.hits
        ],
    }
