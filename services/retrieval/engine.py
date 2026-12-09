"""混合检索核心引擎：按行分块、向量召回、全文关键词召回、RRF 融合与可降级重排。

核心架构决策（ADR-002 & ADR-005）：
1. 权限过滤必须在检索之前完成（Pre-Retrieval Filtering）：调用方先确定允许访问的文档/候选人集合，
   检索引擎只在该白名单集合内执行向量与关键词打分，绝不先召回全库再过滤。
2. 混合检索（W22）：
   - 向量路：余弦相似度（捕捉语义相近内容）；
   - 关键词路：精确词元与编号匹配（捕捉 ORD-1001、cand-1、Python 等专有名词与编号）；
   - RRF（Reciprocal Rank Fusion）：合并两路排名；
   - Rerank：调用模型网关重排；若重排服务失败，自动退回到 RRF 结果，不中断检索。
"""

import hashlib
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from services.model_gateway.providers import (
    compute_local_embedding,
    compute_local_rerank,
    cosine_similarity,
    tokenize_for_embedding,
)

# 识别查询中显式指定的业务编号（例如 ORD-1001、CEO-SECRET-9988）
_EXPLICIT_CODE_RE = re.compile(r"[A-Za-z]+-[A-Za-z0-9-]+")


@dataclass(frozen=True)
class ChunkDraft:
    """按完整行切分后的片段草稿，符合 docs/02 原文定位规则（行号从 1 开始，首尾包含）。"""

    chunk_index: int
    start_line: int
    end_line: int
    text: str
    span_hash: str
    embedding: list[float]


@dataclass(frozen=True)
class IndexedChunk:
    """参与检索打分的已授权片段（已通过前置租户与 ACL 过滤）。"""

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


@dataclass(frozen=True)
class SearchHit:
    """单条带来源与定位的检索命中结果。"""

    chunk_id: str
    document_id: str
    document_title: str
    version_id: str
    version_no: int
    start_line: int
    end_line: int
    text: str
    span_hash: str
    as_of: str
    score: float
    candidate_id: str | None = None


@dataclass(frozen=True)
class HybridSearchResult:
    """混合检索输出，同时标记重排是否降级，便于审计与可观测。"""

    hits: list[SearchHit]
    rerank_degraded: bool = False


def normalize_text(raw_text: str) -> str:
    """按 docs/02 规则：将 CRLF 与 CR 统一为 LF，其余正文内容保持不变。"""
    return raw_text.replace("\r\n", "\n").replace("\r", "\n")


def compute_span_hash(text: str) -> str:
    """计算片段文本的 SHA-256 指纹，供打开引用时校验原文一致性。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def chunk_lines(
    normalized_text: str,
    *,
    lines_per_chunk: int = 4,
    overlap_lines: int = 1,
    embedder: Callable[[str], list[float]] | None = None,
) -> list[ChunkDraft]:
    """按完整行组织片段并生成向量（不在单行内部切分，保留空行，行号从 1 开始）。"""
    if lines_per_chunk < 1:
        raise ValueError("lines_per_chunk must be >= 1")
    if overlap_lines < 0 or overlap_lines >= lines_per_chunk:
        raise ValueError("overlap_lines must be in [0, lines_per_chunk - 1]")

    embed_fn = embedder or compute_local_embedding
    lines = normalized_text.split("\n")
    total_lines = len(lines)
    step = lines_per_chunk - overlap_lines
    chunks: list[ChunkDraft] = []
    start_idx = 0
    chunk_idx = 0

    while start_idx < total_lines:
        end_idx = min(total_lines, start_idx + lines_per_chunk)
        slice_text = "\n".join(lines[start_idx:end_idx])
        chunks.append(
            ChunkDraft(
                chunk_index=chunk_idx,
                start_line=start_idx + 1,
                end_line=end_idx,
                text=slice_text,
                span_hash=compute_span_hash(slice_text),
                embedding=embed_fn(slice_text),
            )
        )
        chunk_idx += 1
        if end_idx >= total_lines:
            break
        start_idx += step

    return chunks


def _lexical_score(query: str, text: str) -> tuple[float, float]:
    """全文关键词打分，返回 (综合分, 词元覆盖率)。"""
    q_clean = query.strip().lower()
    t_lower = text.lower()
    if not q_clean:
        return 0.0, 0.0

    # 如果查询明确提到特定编号（如 ORD-1001 或 CEO-SECRET-9988），候选片段必须包含该编号
    explicit_codes = [c.lower() for c in _EXPLICIT_CODE_RE.findall(query)]
    if explicit_codes and not all(code in t_lower for code in explicit_codes):
        return 0.0, 0.0

    score = 0.0
    if q_clean in t_lower:
        score += 2.0
    q_tokens = tokenize_for_embedding(query)
    if not q_tokens:
        return score, (1.0 if score > 0 else 0.0)
    t_tokens = tokenize_for_embedding(text)
    t_set = set(t_tokens)
    q_unique = set(q_tokens)
    matched = sum(1 for tok in q_unique if tok in t_set)
    coverage = matched / len(q_unique)
    if matched > 0:
        tf_bonus = sum(
            math.log1p(t_tokens.count(tok)) for tok in q_unique if tok in t_set
        )
        score += coverage * 1.5 + min(1.0, tf_bonus * 0.2)
    return round(score, 6), round(coverage, 4)


def hybrid_search_authorized_chunks(
    *,
    query: str,
    authorized_chunks: list[IndexedChunk],
    top_k: int = 10,
    rrf_k: int = 60,
    embedder: Callable[[str], list[float]] | None = None,
    reranker: Callable[[str, list[str], int], list[tuple[int, float]]] | None = None,
    min_score_threshold: float = 0.30,
) -> HybridSearchResult:
    """在已授权片段集合内执行【向量检索 + 关键词检索 → RRF 融合 → 可降级 Rerank】。"""
    if not authorized_chunks or not query.strip():
        return HybridSearchResult(hits=[], rerank_degraded=False)

    explicit_codes = [c.lower() for c in _EXPLICIT_CODE_RE.findall(query)]
    embed_fn = embedder or compute_local_embedding
    q_vec = embed_fn(query)

    # 1. 向量召回（仅在 authorized_chunks 内；若查询带特定编号则要求片段包含该编号）
    vec_scored: list[tuple[int, float]] = []
    for idx, chunk in enumerate(authorized_chunks):
        if explicit_codes and not all(
            code in chunk.text.lower() for code in explicit_codes
        ):
            continue
        sim = cosine_similarity(q_vec, chunk.embedding)
        if sim > 0.0:
            vec_scored.append((idx, sim))
    vec_scored.sort(key=lambda pair: (-pair[1], pair[0]))

    # 2. 全文关键词召回（仅在 authorized_chunks 内）
    lex_scored: list[tuple[int, float]] = []
    lex_coverage: dict[int, float] = {}
    for idx, chunk in enumerate(authorized_chunks):
        lscore, cov = _lexical_score(query, chunk.text)
        if lscore > 0.0:
            lex_scored.append((idx, lscore))
            lex_coverage[idx] = cov
    lex_scored.sort(key=lambda pair: (-pair[1], pair[0]))

    # 3. 过滤明显无关的纯噪声结果，确保无依据查询能准确拒答
    vec_map = dict(vec_scored)
    lex_map = dict(lex_scored)
    candidate_indices: set[int] = set()
    for idx, sim in vec_scored:
        if sim >= min_score_threshold:
            candidate_indices.add(idx)
    for idx, lscore in lex_scored:
        if lscore >= 2.0 or lex_coverage.get(idx, 0.0) >= 0.25:
            candidate_indices.add(idx)

    if not candidate_indices:
        return HybridSearchResult(hits=[], rerank_degraded=False)

    # 4. RRF 融合两路排名
    vec_rank = {idx: rank for rank, (idx, _) in enumerate(vec_scored, start=1)}
    lex_rank = {idx: rank for rank, (idx, _) in enumerate(lex_scored, start=1)}
    rrf_scores: dict[int, float] = {}
    for idx in candidate_indices:
        score = 0.0
        if idx in vec_rank:
            score += 1.0 / (rrf_k + vec_rank[idx])
        if idx in lex_rank:
            score += 1.0 / (rrf_k + lex_rank[idx])
        # 给精确关键词命中适度加权，保证编号类查询排在首位
        if lex_map.get(idx, 0.0) >= 2.0:
            score += 0.02
        rrf_scores[idx] = round(score, 6)

    rrf_ordered = sorted(
        candidate_indices,
        key=lambda i: (-rrf_scores[i], -lex_map.get(i, 0.0), -vec_map.get(i, 0.0), i),
    )[: max(top_k * 2, 10)]

    # 5. Rerank 精排（失败时自动降级回 RRF 顺序）
    rerank_degraded = False
    final_pairs: list[tuple[int, float]] = []
    docs_for_rerank = [authorized_chunks[i].text for i in rrf_ordered]

    try:
        rerank_fn = reranker or (lambda q, ds, n: compute_local_rerank(q, ds, top_n=n))
        ranked = rerank_fn(query, docs_for_rerank, top_k)
        for local_idx, r_score in ranked:
            orig_idx = rrf_ordered[local_idx]
            final_pairs.append((orig_idx, round(float(r_score), 6)))
    except Exception:  # noqa: BLE001 - 重排服务异常时自动降级回 RRF 结果
        rerank_degraded = True
        for orig_idx in rrf_ordered[:top_k]:
            final_pairs.append((orig_idx, rrf_scores[orig_idx]))

    hits: list[SearchHit] = []
    for orig_idx, score in final_pairs[:top_k]:
        c = authorized_chunks[orig_idx]
        hits.append(
            SearchHit(
                chunk_id=c.chunk_id,
                document_id=c.document_id,
                document_title=c.document_title,
                version_id=c.version_id,
                version_no=c.version_no,
                start_line=c.start_line,
                end_line=c.end_line,
                text=c.text,
                span_hash=c.span_hash,
                as_of=c.as_of,
                score=score,
                candidate_id=c.candidate_id,
            )
        )
    return HybridSearchResult(hits=hits, rerank_degraded=rerank_degraded)


def verify_and_extract_citation_lines(
    normalized_text: str, *, start_line: int, end_line: int, expected_span_hash: str
) -> str:
    """按服务端保存的 locator 从不可变原文提取指定行并核验 span_hash 一致性。"""
    lines = normalized_text.split("\n")
    if start_line < 1 or end_line < start_line or end_line > len(lines):
        raise ValueError("Citation locator out of bounds")
    extracted = "\n".join(lines[start_line - 1 : end_line])
    if compute_span_hash(extracted) != expected_span_hash:
        raise ValueError("Citation span_hash mismatch against normalized_text")
    return extracted


def verify_answer_citations(
    answer_text: str, retrieved_hits: list[SearchHit]
) -> dict[str, Any]:
    """核验回答中的 [chunk_id] 引用是否全部来自本次检索结果，拦截编造引用（W23）。"""
    import re

    valid_ids = {hit.chunk_id for hit in retrieved_hits}
    cited_ids = list(dict.fromkeys(re.findall(r"\[([A-Za-z0-9_-]+)\]", answer_text)))
    valid_cited = [cid for cid in cited_ids if cid in valid_ids]
    fabricated = [cid for cid in cited_ids if cid not in valid_ids]
    support_rate = round(len(valid_cited) / len(cited_ids), 4) if cited_ids else 0.0
    return {
        "cited_ids": cited_ids,
        "valid_cited_ids": valid_cited,
        "fabricated_ids": fabricated,
        "citation_support_rate": support_rate,
        "is_valid": len(fabricated) == 0 and len(valid_cited) > 0,
    }
