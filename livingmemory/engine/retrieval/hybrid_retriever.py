"""Hybrid retriever - upstream ``core/retrieval/hybrid_retriever.py`` re-homed.

Port of the fusion and scoring stage (W2a, ADR-025 §3).  The route execution
(BM25 + vector), the score fusion (RRF or normalised score fusion), the
relevance weighting (alpha / beta / gamma, decay rate) and the MMR
de-duplication are copied unchanged, including their default parameters.

The upstream rerank stage is not wired: the standalone service has no rerank
provider, so ``rerank_enabled`` stays False and the "no rerank provider"
branch of the upstream code is the one in use.

Route isolation is upstream's ``search_route`` helper: an ordinary failure
in one route degrades that route instead of failing the request, while
cancellation propagates.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from dataclasses import dataclass
from typing import Any

from livingmemory.logging import logger
from livingmemory.ports.context import RequestContext

from .bm25_retriever import BM25Retriever, is_single_han
from .rrf_fusion import FusedResult, RRFFusion


def safe_float(value: Any, default: float = 0.0) -> float:
    """Return a finite float or a default for legacy/non-numeric metadata."""
    if value is None or value == "":
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def clamp_float(
    value: Any,
    *,
    default: float = 0.0,
    minimum: float = 0.0,
    maximum: float = 1.0,
) -> float:
    """Read a float and clamp it into the requested range."""
    parsed = safe_float(value, default)
    return max(minimum, min(maximum, parsed))


def safe_json_dict(value: Any) -> dict[str, Any]:
    """Coerce persisted metadata into a dict (upstream json helper semantics)."""
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes, bytearray)):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


async def search_route(name, awaitable, timeout=10.0):
    """Execute one route without allowing an ordinary failure to escape.

    Returns:
        A pair of results and an optional exception. Cancellation propagates.
    """
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout), None
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "Retrieval route %s failed (timeout=%gs): %r",
            name,
            timeout,
            exc,
        )
        return [], exc


def record_route(
    diagnostics: dict[str, Any] | None, name: str, error: Exception | None
) -> None:
    """Record a route outcome in the optional diagnostics dict."""
    if diagnostics is None:
        return
    diagnostics.setdefault("routes", {})[name] = error is None
    if error is not None:
        diagnostics.setdefault("route_errors", {})[name] = (
            "timeout" if isinstance(error, asyncio.TimeoutError) else "unavailable"
        )


@dataclass
class HybridResult:
    """混合检索结果"""

    doc_id: int
    final_score: float  # 加权后的最终分数
    rrf_score: float  # RRF融合分数
    bm25_score: float | None  # BM25分数
    vector_score: float | None  # 向量分数
    content: str
    metadata: dict[str, Any]
    score_breakdown: dict[str, float] | None = None  # 各维度分数明细


class HybridRetriever:
    """
    混合检索器

    结合BM25稀疏检索和向量密集检索,通过RRF融合结果,
    并应用重要性和时间衰减加权策略。

    主要特性:
    1. 并行执行BM25和向量检索(使用asyncio.gather)
    2. 使用RRF算法融合两路结果
    3. 应用重要性加权和时间衰减
    4. 支持退化机制(某一路失败时使用另一路)
    5. 确保两个索引中doc_id的一致性
    """

    def __init__(
        self,
        bm25_retriever: BM25Retriever,
        vector_retriever: Any,
        rrf_fusion: RRFFusion,
        config: dict[str, Any] | None = None,
        rerank_provider_resolver: Any = None,
    ):
        """
        初始化混合检索器

        Args:
            bm25_retriever: BM25检索器实例
            vector_retriever: 向量检索器实例
            rrf_fusion: RRF融合器实例
            config: 配置字典（参数与上游一致）
            rerank_provider_resolver: 可选的重排序 provider 解析器
        """
        self.bm25_retriever = bm25_retriever
        self.vector_retriever = vector_retriever
        self.rrf_fusion = rrf_fusion
        self.rerank_provider_resolver = rerank_provider_resolver
        self.apply_config(config or {})

    def apply_config(self, config: dict[str, Any]) -> None:
        """Apply the same retrieval settings at startup and on live reload."""
        self.config = config
        if "rrf_k" in config:
            self.rrf_fusion.k = int(config["rrf_k"])

        self.decay_rate = self.config.get("decay_rate", 0.01)
        self.importance_weight = self.config.get("importance_weight", 1.0)
        self.fallback_enabled = self.config.get("fallback_enabled", True)

        # Rerank重排序参数
        self.rerank_enabled = bool(self.config.get("rerank_enabled", False))
        self.rerank_candidates = max(
            2, min(100, int(self.config.get("rerank_candidates", 20) or 20))
        )

        # 加权求和各维度权重（可通过配置覆盖）
        self.score_alpha = self.config.get("score_alpha", 0.5)  # 检索相关性
        self.score_beta = self.config.get("score_beta", 0.25)  # 重要性
        self.score_gamma = self.config.get("score_gamma", 0.25)  # 时间新鲜度

        # MMR 多样性参数
        self.mmr_lambda = self.config.get("mmr_lambda", 0.7)  # 相关性 vs 多样性权衡

        # 融合策略：score=分数归一化加权融合（默认），rrf=排名级 RRF
        self.fusion_mode = str(
            self.config.get("fusion_mode", "score") or "score"
        ).lower()
        self.fusion_bm25_weight = min(
            1.0, max(0.0, float(self.config.get("fusion_bm25_weight", 0.5)))
        )
        # 每路召回 k 的多少倍候选再融合：只取 k 会让融合在很小的候选池里重排
        self.candidate_multiplier = max(
            1, min(10, int(self.config.get("recall_candidate_multiplier", 3) or 1))
        )
        # 两路共识奖励：中文改写查询上明显提升首位命中
        self.fusion_agreement_bonus = min(
            1.0, max(0.0, float(self.config.get("fusion_agreement_bonus", 0.25)))
        )

    async def _search_route(self, route_name: str, search_coro):
        """Run one retrieval route and convert ordinary failures into route errors."""
        return await search_route(
            route_name, search_coro, self.config.get("retrieval_timeout_seconds", 10.0)
        )

    async def search(
        self,
        ctx: RequestContext,
        query: str,
        k: int = 10,
        space_ids: tuple[str, ...] | None = None,
        persona_id: str | None = None,
        diagnostics: dict[str, Any] | None = None,
        route_counts: dict[str, int] | None = None,
        statuses: tuple[str, ...] = ("active",),
        *,
        relevance_only: bool = False,
        allow_rerank: bool = True,
    ) -> list[HybridResult]:
        """
        执行混合检索

        Args:
            ctx: 请求上下文
            query: 查询字符串
            k: 返回的结果数量
            space_ids: 允许读取的 space
            persona_id: 人格过滤（可选）
            diagnostics: 可选路线故障输出

        Returns:
            List[HybridResult]: 混合检索结果,按最终分数降序排列
        """
        if not query or not query.strip():
            return []

        candidate_k = max(k, k * self.candidate_multiplier)
        if allow_rerank and self.rerank_enabled:
            candidate_k = max(candidate_k, self.rerank_candidates)
        keyword_search = self._search_route(
            "BM25",
            self.bm25_retriever.search(
                ctx, query, candidate_k, space_ids, persona_id, statuses=statuses
            ),
        )

        def vector_search():
            return self._search_route(
                "向量",
                self.vector_retriever.search(
                    ctx,
                    query,
                    candidate_k,
                    space_ids,
                    persona_id,
                    statuses=statuses,
                ),
            )

        # A single Han character can be an explicit lexical lookup. Avoid
        # diluting a literal hit with an unrelated one-character embedding.
        if is_single_han(query):
            bm25_results, bm25_error = await keyword_search
            vector_results, vector_error = (
                ([], None) if bm25_results else await vector_search()
            )
            if not bm25_results:
                record_route(diagnostics, "vector", vector_error)
        else:
            (
                (bm25_results, bm25_error),
                (vector_results, vector_error),
            ) = await asyncio.gather(keyword_search, vector_search())
            record_route(diagnostics, "vector", vector_error)
        record_route(diagnostics, "bm25", bm25_error)
        if route_counts is not None:
            route_counts["bm25"] = len(bm25_results)
            route_counts["vector"] = len(vector_results)
        if diagnostics is not None:
            diagnostics["candidate_limited"] = (
                len(bm25_results) >= candidate_k or len(vector_results) >= candidate_k
            )

        # 3. 融合
        if bm25_error:
            if self.fallback_enabled and vector_results:
                return self._fallback_vector_only(vector_results, k)
            return []
        if vector_error:
            if self.fallback_enabled and bm25_results:
                return self._fallback_bm25_only(bm25_results, k)
            return []

        if not bm25_results and not vector_results:
            return []
        if self.fusion_mode == "rrf":
            fused_results = self.rrf_fusion.fuse(bm25_results, vector_results, top_k=k)
        else:
            fused_results = self.rrf_fusion.fuse_scores(
                bm25_results,
                vector_results,
                top_k=k,
                bm25_weight=self.fusion_bm25_weight,
                agreement_bonus=self.fusion_agreement_bonus,
            )
        if not fused_results:
            return []

        if relevance_only:
            # Beta 在任何新鲜度截断前使用相关性。
            return self._apply_relevance(fused_results)[:k]

        # 4. 应用加权（通过线程池卸载 CPU 密集型 json.loads + 循环）
        current_time = time.time()
        weighted_results = await asyncio.to_thread(
            self._apply_weighting, fused_results, current_time
        )

        # 5. MMR 去重（通过线程池卸载 O(k*n) Jaccard 集合运算）
        if len(weighted_results) > 1:
            weighted_results = await asyncio.to_thread(
                self._apply_mmr, weighted_results, k
            )

        return weighted_results

    def _apply_weighting(
        self, fused_results: list[FusedResult], current_time: float
    ) -> list[HybridResult]:
        """加权：相关性 + 重要性 + 时间新鲜度。"""
        if not fused_results:
            return []
        max_rrf = max((item.rrf_score for item in fused_results), default=1.0) or 1.0

        hybrid_results = []

        for result in fused_results:
            metadata = safe_json_dict(result.metadata)

            # 获取重要性(默认0.5)，限制在 [0, 1]
            importance = clamp_float(metadata.get("importance"), default=0.5)

            # 时间衰减：取 create_time 与 last_access_time 的较大值
            # 高频访问的记忆衰减更慢，符合"记忆强化"认知规律
            create_time = safe_float(metadata.get("create_time"), current_time)
            last_access_time = safe_float(metadata.get("last_access_time"), 0.0)
            reference_time = max(create_time, last_access_time)
            days_old = max(0.0, (current_time - reference_time) / 86400)
            recency_weight = math.exp(-self.decay_rate * days_old)

            # 归一化 RRF 分数
            rrf_normalized = result.rrf_score / max_rrf

            # 相关性项：启用重排序时以 Rerank 相关性分数替代 RRF 归一化排名
            if result.rerank_score is not None:
                relevance_score = clamp_float(
                    result.rerank_score, default=rrf_normalized
                )
            else:
                relevance_score = rrf_normalized

            # 加权求和：各维度互补而非互斥
            final_score = (
                self.score_alpha * relevance_score
                + self.score_beta * importance
                + self.score_gamma * recency_weight
            )

            score_breakdown = {
                "rrf_normalized": round(rrf_normalized, 4),
                "importance": round(importance, 4),
                "recency_weight": round(recency_weight, 4),
                "days_old": round(days_old, 2),
                "final_score": round(final_score, 4),
            }
            if result.rerank_score is not None:
                score_breakdown["rerank"] = round(relevance_score, 4)

            hybrid_results.append(
                HybridResult(
                    doc_id=result.doc_id,
                    final_score=final_score,
                    rrf_score=result.rrf_score,
                    bm25_score=result.bm25_score,
                    vector_score=result.vector_score,
                    content=result.content,
                    metadata=metadata,
                    score_breakdown=score_breakdown,
                )
            )

        # 按最终分数降序排序
        hybrid_results.sort(key=lambda x: x.final_score, reverse=True)

        return hybrid_results

    def _apply_relevance(self, fused_results: list[FusedResult]) -> list[HybridResult]:
        """只用相关性排序（不引入新鲜度截断）。"""
        converted = {
            item.doc_id: item
            for item in self._apply_weighting(fused_results, time.time())
        }
        max_rrf = max((item.rrf_score for item in fused_results), default=1.0) or 1.0
        results = []
        for item in fused_results:
            result = converted[item.doc_id]
            relevance = (
                item.rerank_score
                if item.rerank_score is not None
                else item.rrf_score / max_rrf
            )
            result.final_score = relevance
            result.score_breakdown["agentic_relevance"] = relevance
            results.append(result)
        results.sort(key=lambda result: result.final_score, reverse=True)
        return results

    def _apply_mmr(self, results: list[HybridResult], k: int) -> list[HybridResult]:
        """
        最大边际相关性（MMR）去重，避免多条语义重复的记忆占据 Top-K。

        使用内容词袋相似度作为轻量代理（无需额外向量计算）。
        mmr_lambda 越高越偏向相关性，越低越偏向多样性。
        """
        if len(results) <= k:
            return results

        def _token_set(text: str) -> set[str]:
            lowered = (text or "").lower()
            tokens: set[str] = set(re.findall(r"[a-z0-9]+", lowered))
            for match in re.finditer(r"[\u4e00-\u9fff]+", lowered):
                run = match.group(0)
                if len(run) == 1:
                    tokens.add(run)
                else:
                    tokens.update(run[i : i + 2] for i in range(len(run) - 1))
            return tokens if tokens else {"<empty>"}

        token_sets = {id(item): _token_set(item.content) for item in results}
        candidates = list(results)
        selected: list[HybridResult] = []

        while candidates and len(selected) < k:
            if not selected:
                # 第一条直接选最高分
                selected.append(candidates.pop(0))
                continue

            best_idx = -1
            best_mmr = -1.0
            selected_tokens = [token_sets[id(s)] for s in selected]
            for i, cand in enumerate(candidates):
                cand_tokens = token_sets[id(cand)]
                # 与已选结果的最大 Jaccard 相似度
                max_sim = max(
                    len(cand_tokens & st) / max(len(cand_tokens | st), 1)
                    for st in selected_tokens
                )
                mmr_score = (
                    self.mmr_lambda * cand.final_score - (1 - self.mmr_lambda) * max_sim
                )
                if mmr_score > best_mmr:
                    best_mmr = mmr_score
                    best_idx = i

            if best_idx >= 0:
                selected.append(candidates.pop(best_idx))
            else:
                break
        return selected

    def _fallback_bm25_only(self, bm25_results: list, k: int) -> list[HybridResult]:
        """BM25退化:仅使用BM25结果"""
        fused_results = self.rrf_fusion._convert_bm25_only(bm25_results, k)
        current_time = time.time()
        return self._apply_weighting(fused_results, current_time)

    def _fallback_vector_only(self, vector_results: list, k: int) -> list[HybridResult]:
        """向量退化:仅使用向量结果"""
        fused_results = self.rrf_fusion._convert_vector_only(vector_results, k)
        current_time = time.time()
        return self._apply_weighting(fused_results, current_time)
