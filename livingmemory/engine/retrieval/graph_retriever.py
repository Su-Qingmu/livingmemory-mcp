"""Hybrid retrieval inside the graph-memory route.

Upstream core/retrieval/graph_retriever.py re-homed (W2b2, ADR-027).

Copy-on-extract port: the RRF fusion call, the four graph weights
(graph_score_alpha 0.55, graph_score_beta 0.2, graph_score_gamma 0.15,
graph_score_delta 0.1), the decay rate (0.01), the atom level TTL factor and
the score breakdown keys are copied unchanged.

Host seams replaced
-------------------
* the upstream GraphVectorRetriever -> optional.  Since W2c (ADR-029) the
  composition root wires the ported graph vector retriever when an embedding
  provider is configured; without one the route runs the keyword leg only.
  That is the upstream degradation branch: the fusion receives an empty
  vector list and the keyword ranking is preserved.
* the upstream ``core.utils.number_utils`` helpers -> the copies that live in
  livingmemory/engine/retrieval/hybrid_retriever.py.
* the upstream scope parameter (session_id) -> the standalone space_ids tuple.
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from typing import Any

from livingmemory.models.memory_atom import compute_decay_score

from .hybrid_retriever import (
    clamp_float,
    record_route,
    safe_float,
    safe_json_dict,
)
from .route_execution import timed_route
from .rrf_fusion import RRFFusion


@dataclass(slots=True)
class GraphResult:
    """Combined graph-route result mapped to one memory document."""

    doc_id: int
    final_score: float
    rrf_score: float
    keyword_score: float | None
    vector_score: float | None
    content: str
    metadata: dict[str, Any]
    score_breakdown: dict[str, float] | None = None


class GraphRetriever:
    """Fuse graph keyword and graph vector retrieval results."""

    def __init__(
        self,
        keyword_retriever: Any,
        vector_retriever: Any = None,
        rrf_fusion: RRFFusion | None = None,
        config: dict[str, Any] | None = None,
    ):
        self.keyword_retriever = keyword_retriever
        self.vector_retriever = vector_retriever
        self.rrf_fusion = rrf_fusion if rrf_fusion is not None else RRFFusion()
        self.config = config or {}
        self.decay_rate = float(self.config.get("decay_rate", 0.01))
        self.score_alpha = float(self.config.get("graph_score_alpha", 0.55))
        self.score_beta = float(self.config.get("graph_score_beta", 0.2))
        self.score_gamma = float(self.config.get("graph_score_gamma", 0.15))
        self.score_delta = float(self.config.get("graph_score_delta", 0.1))

    @property
    def vector_enabled(self) -> bool:
        if self.vector_retriever is None:
            return False
        return bool(getattr(self.vector_retriever, "enabled", True))

    async def search(
        self,
        query: str,
        k: int = 10,
        space_ids: tuple[str, ...] | None = None,
        persona_id: str | None = None,
        diagnostics: dict[str, Any] | None = None,
        statuses: tuple[str, ...] = ("active",),
        *,
        relevance_only: bool = False,
    ) -> list[GraphResult]:
        """Run graph keyword and vector retrieval in parallel."""
        if not query or not query.strip():
            return []

        timeout = self.config.get("retrieval_timeout_seconds", 10.0)
        keyword_options: dict[str, Any] = {"statuses": statuses}
        if diagnostics is not None:
            keyword_options["stages"] = {}
        keyword_coro = timed_route(
            "graph keyword",
            self.keyword_retriever.search(
                query, k, space_ids, persona_id, **keyword_options
            ),
            timeout,
        )
        if self.vector_retriever is None:
            (
                keyword_results,
                keyword_error,
                keyword_ms,
            ) = await keyword_coro
            vector_results: list[Any] = []
            vector_error: Exception | None = None
            vector_ms = 0.0
        else:
            vector_coro = timed_route(
                "graph vector",
                self.vector_retriever.search(
                    query, k, space_ids, persona_id, statuses=statuses
                ),
                timeout,
            )
            (
                (keyword_results, keyword_error, keyword_ms),
                (vector_results, vector_error, vector_ms),
            ) = await asyncio.gather(keyword_coro, vector_coro)
        if diagnostics is not None:
            details = diagnostics.setdefault("route_details", {})
            for name, results, error, ms in (
                ("keyword", keyword_results, keyword_error, keyword_ms),
                ("vector", vector_results, vector_error, vector_ms),
            ):
                record_route(diagnostics, name, error)
                details[name] = {
                    "candidates": len(results),
                    "ms": ms,
                    "timeout_s": timeout,
                }
                if error is not None:
                    details[name]["error_type"] = type(error).__name__
            details["keyword"].update(keyword_options)
            diagnostics["candidate_limited"] = (
                len(keyword_results) >= k
                or len(vector_results) >= k
                or len(
                    {r.doc_id for r in keyword_results}
                    | {r.doc_id for r in vector_results}
                )
                > k
            )

        if not keyword_results and not vector_results:
            return []

        fused = self.rrf_fusion.fuse(keyword_results, vector_results, top_k=k)
        if not fused:
            return []

        max_rrf = max(item.rrf_score for item in fused) or 1.0
        current_time = time.time()
        results: list[GraphResult] = []

        for item in fused:
            metadata = safe_json_dict(item.metadata)

            importance = clamp_float(metadata.get("importance"), default=0.5)
            create_time = safe_float(metadata.get("create_time"), current_time)
            last_access_time = safe_float(metadata.get("last_access_time"), create_time)
            if last_access_time <= 0:
                last_access_time = create_time
            reference_time = max(create_time, last_access_time)
            days_old = max(0.0, (current_time - reference_time) / 86400)
            recency_weight = math.exp(-self.decay_rate * days_old)
            graph_confidence = clamp_float(
                metadata.get("graph_confidence"), default=0.7
            )
            rrf_normalized = item.rrf_score / max_rrf

            # Temporal decay: use atom-level TTL when available
            atom_ttl = safe_float(metadata.get("ttl_days"), 0.0)
            temporal_factor = 1.0
            decay_type = str(metadata.get("decay_type", ""))
            if atom_ttl > 0:
                days_since_access = max(
                    0.0, (current_time - last_access_time) / 86400.0
                )
                temporal_factor = compute_decay_score(
                    decay_type,
                    atom_ttl,
                    days_since_access,
                )

            final_score = (
                self.score_alpha * rrf_normalized
                + self.score_beta * importance
                + self.score_gamma * recency_weight
                + self.score_delta * graph_confidence
            ) * temporal_factor
            if relevance_only:
                final_score = rrf_normalized

            results.append(
                GraphResult(
                    doc_id=item.doc_id,
                    final_score=final_score,
                    rrf_score=item.rrf_score,
                    keyword_score=item.bm25_score,
                    vector_score=item.vector_score,
                    content=item.content,
                    metadata=metadata,
                    score_breakdown={
                        "graph_rrf_normalized": round(rrf_normalized, 4),
                        "graph_importance": round(importance, 4),
                        "graph_recency_weight": round(recency_weight, 4),
                        "graph_confidence": round(graph_confidence, 4),
                        "graph_temporal_factor": round(temporal_factor, 4),
                        "graph_final_score": round(final_score, 4),
                        **(
                            {"agentic_relevance": final_score} if relevance_only else {}
                        ),
                    },
                )
            )

        results.sort(key=lambda item: item.final_score, reverse=True)
        return results[:k]


__all__ = ["GraphRetriever", "GraphResult"]
