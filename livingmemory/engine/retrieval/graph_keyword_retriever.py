"""Keyword retrieval for the graph-memory route.

Upstream core/retrieval/graph_keyword_retriever.py re-homed (W2b2, ADR-027).

Copy-on-extract port: the retrieval stages (tokenize -> FTS hit -> node match
-> one-hop / two-hop expansion), the aggregation weights (1.0 direct, 0.7
neighbour, 0.7 edge neighbour, graph_second_hop_weight 0.4), the score cap at
1.0, the incremental merge rule and the tie-break on doc_id are copied
unchanged.

Host seams replaced
-------------------
* the upstream GraphStore -> the frozen DocumentStore port (the engine layer
  must not touch SQLite, ADR-022 gate 2);
* ``from astrbot.api import logger`` -> ``livingmemory.logging.logger``;
* the upstream scope parameter (session_id) -> the standalone space_ids
  tuple (ADR-025 scope mapping).

Index convention: the graph entry FTS payload uses the kernel preprocessing
(jieba tokens + CJK bigrams), the same convention the documents and atoms
indexes use (ADR-026 section 3).  The query side keeps the upstream
expansion rule (a CJK token of three characters or more is expanded into its
adjacent bigrams).
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Any

from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.logging import logger
from livingmemory.ports.document_store import DocumentStore

from .bm25_retriever import with_cjk_bigrams

# Same range as upstream: CJK Unified Ideographs (U+4E00 - U+9FFF).
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")


@dataclass(slots=True)
class GraphKeywordResult:
    """Keyword match aggregated to one source memory."""

    doc_id: int
    score: float
    content: str
    metadata: dict[str, Any]


class GraphKeywordRetriever:
    """Retrieve graph-memory candidates with FTS and one-hop expansion."""

    def __init__(
        self,
        store: DocumentStore,
        text_processor: TextProcessor,
        config: dict[str, Any] | None = None,
    ):
        self.store = store
        self.text_processor = text_processor
        self.config = config or {}
        self.expansion_limit = int(self.config.get("graph_expansion_limit", 24))
        self.expansion_hops = max(
            1,
            min(2, int(self.config.get("graph_expansion_hops", 1))),
        )
        self.second_hop_weight = float(self.config.get("graph_second_hop_weight", 0.4))

    async def search(
        self,
        query: str,
        limit: int = 10,
        space_ids: tuple[str, ...] | None = None,
        persona_id: str | None = None,
        *,
        stages: dict[str, dict[str, Any]] | None = None,
        statuses: tuple[str, ...] = ("active",),
    ) -> list[GraphKeywordResult]:
        """Search the graph route with keyword matching."""
        if not query or not query.strip():
            return []

        async def measure(name, operation):
            if stages is None:
                return await operation
            started = time.perf_counter()
            detail = stages[name] = {}
            try:
                rows = await operation
                detail["count"] = len(rows)
                return rows
            finally:
                # Cancellation leaves the interrupted stage without a result count.
                detail["ms"] = round((time.perf_counter() - started) * 1000, 2)

        tokens = await measure(
            "tokenize", self.text_processor.tokenize_async(query, remove_stopwords=True)
        )
        if not tokens:
            return []

        # 与入口 FTS 的索引口径一致：jieba 词元 + 中文连续段的二字组。
        # 上游的「≥3 字词元展开二字组」规则是这一集合的子集，改用内核口径
        # 后索引侧与查询侧同口径，且在无 jieba 的降级分词器下同样可用
        # (ADR-027 section 4)。
        fts_terms: list[str] = with_cjk_bigrams(list(tokens), query)
        # The built-in tokenizer emits every character; keep the same guard the
        # document route uses so a fallback tokenizer does not OR every
        # character of a phrase (W2a convention, ADR-025).
        if self.text_processor.tokenizer == "builtin":
            singles = {c for w in _CJK_RUN.findall(query) if len(w) <= 2 for c in w}
            fts_terms = [
                term
                for term in fts_terms
                if len(term) > 1 or term in singles or not _CJK_RUN.fullmatch(term)
            ]
        if not fts_terms:
            return []

        escaped_tokens = ['"' + token.replace('"', '""') + '"' for token in fts_terms]
        fts_query = " OR ".join(escaped_tokens)

        # Direct FTS and node matching are independent (P2 latency):
        # run concurrently, keep the FTS-failure degradation and the
        # node-error propagation exactly as the serial version.
        async def _direct() -> list[dict[str, Any]]:
            try:
                return await measure(
                    "fts",
                    self.store.search_graph_entries(
                        fts_query,
                        limit=max(limit * 3, 12),
                        space_ids=space_ids,
                        persona_id=persona_id,
                        statuses=statuses,
                    ),
                )
            except Exception as exc:
                # Node expansion remains usable if FTS is unavailable.
                logger.warning("Graph FTS failed (%s): %s", type(exc).__name__, exc)
                if stages is not None:
                    stages["fts"]["error_type"] = type(exc).__name__
                return []

        direct_hits, matched_node_ids = await asyncio.gather(
            _direct(),
            measure(
                "nodes",
                self.store.search_graph_node_ids(
                    tokens,
                    limit=max(limit * 3, 12),
                    space_ids=space_ids,
                    persona_id=persona_id,
                    statuses=statuses,
                ),
            ),
        )
        expansion_limit = max(self.expansion_limit, limit * 3)
        edge_neighbor_hits: list[dict[str, Any]] = []
        second_hop_hits: list[dict[str, Any]] = []
        if matched_node_ids:
            # Entry expansion and neighbour lookup both depend only on
            # the matched nodes: concurrent, same limits/order.
            expansion_hits, first_hop_node_ids = await asyncio.gather(
                measure(
                    "entries",
                    self.store.list_graph_entries_for_nodes(
                        matched_node_ids,
                        limit=expansion_limit,
                        space_ids=space_ids,
                        persona_id=persona_id,
                    ),
                ),
                measure(
                    "neighbors",
                    self.store.list_graph_neighbor_node_ids(
                        matched_node_ids,
                        limit=expansion_limit,
                        space_ids=space_ids,
                        persona_id=persona_id,
                        statuses=statuses,
                    ),
                ),
            )
        else:
            expansion_hits = await measure(
                "entries",
                self.store.list_graph_entries_for_nodes(
                    matched_node_ids,
                    limit=expansion_limit,
                    space_ids=space_ids,
                    persona_id=persona_id,
                ),
            )
            first_hop_node_ids = []
        if matched_node_ids:
            edge_neighbor_hits = await measure(
                "neighbor_entries",
                self.store.list_graph_entries_for_nodes(
                    first_hop_node_ids,
                    limit=expansion_limit,
                    space_ids=space_ids,
                    persona_id=persona_id,
                    statuses=statuses,
                ),
            )

            if self.expansion_hops >= 2 and first_hop_node_ids:
                second_hop_node_ids = await measure(
                    "second_hop",
                    self.store.list_graph_neighbor_node_ids(
                        first_hop_node_ids,
                        limit=expansion_limit,
                        space_ids=space_ids,
                        persona_id=persona_id,
                        statuses=statuses,
                    ),
                )
                excluded_node_ids = set(matched_node_ids)
                second_hop_node_ids = [
                    node_id
                    for node_id in second_hop_node_ids
                    if node_id not in excluded_node_ids
                ]
                second_hop_hits = await measure(
                    "second_hop_entries",
                    self.store.list_graph_entries_for_nodes(
                        second_hop_node_ids,
                        limit=expansion_limit,
                        space_ids=space_ids,
                        persona_id=persona_id,
                        statuses=statuses,
                    ),
                )

        aggregated: dict[int, GraphKeywordResult] = {}

        def merge_hit(hit: dict[str, Any], weight: float, match_source: str) -> None:
            doc_id = int(hit["source_memory_id"])
            weighted_score = max(0.0, min(1.0, float(hit["score"]) * weight))
            current = aggregated.get(doc_id)
            if current is None or weighted_score > current.score:
                hit_metadata = dict(hit.get("metadata") or {})
                hit_metadata["graph_match_source"] = match_source
                hit_metadata["graph_entry_type"] = hit.get("entry_type")
                hit_metadata["graph_relation_type"] = hit.get("relation_type")
                aggregated[doc_id] = GraphKeywordResult(
                    doc_id=doc_id,
                    score=weighted_score,
                    content=str(hit.get("content") or ""),
                    metadata=hit_metadata,
                )
                return
            current.score = min(1.0, current.score + weighted_score * 0.35)
            if "graph_match_source" in current.metadata:
                current.metadata["graph_match_source"] = (
                    f"{current.metadata['graph_match_source']}+{match_source}"
                )

        for hit in direct_hits:
            merge_hit(hit, weight=1.0, match_source="graph_keyword")

        for hit in expansion_hits:
            merge_hit(hit, weight=0.7, match_source="graph_neighbor")

        for hit in edge_neighbor_hits:
            merge_hit(hit, weight=0.7, match_source="graph_edge_neighbor")

        for hit in second_hop_hits:
            merge_hit(
                hit,
                weight=max(0.0, min(1.0, self.second_hop_weight)),
                match_source="graph_second_hop",
            )

        # Tie-break equal scores by doc_id so ordering never depends on dict insertion order.
        results = sorted(
            aggregated.values(),
            key=lambda item: (item.score, item.doc_id),
            reverse=True,
        )
        return results[:limit]


__all__ = ["GraphKeywordRetriever", "GraphKeywordResult"]
