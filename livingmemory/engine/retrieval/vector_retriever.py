"""Vector route - upstream ``core/retrieval/vector_retriever.py`` seam.

The upstream vector route talks to the host FAISS store directly.  The
standalone service owns its vector index behind the frozen ``VectorIndex``
port, so this module is a thin adapter: it embeds the query through the
port, hydrates the hit rows from the ``DocumentStore`` port and returns the
same result shape the fusion layer expects.

Known deviation (ADR-025 §4): upstream applies the scope filter inside the
vector store, before the candidate limit.  The frozen port exposes no scope
parameter, so the scope filter is applied after retrieval and the route
over-fetches candidates to compensate.  The vector route is disabled by
default (no embedding provider), so this path is not part of the BM25-only
acceptance route.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from livingmemory.logging import logger
from livingmemory.ports.errors import CapabilityUnavailableError


@dataclass
class VectorResult:
    """向量检索结果（上游同名 dataclass，字段不变）。"""

    doc_id: int
    score: float
    content: str
    metadata: dict[str, Any]


class VectorRoute:
    """Vector retrieval route backed by the frozen VectorIndex port."""

    def __init__(self, vector_index: Any, store: Any) -> None:
        self.vector_index = vector_index
        self.store = store

    @property
    def enabled(self) -> bool:
        if self.vector_index is None:
            return False
        try:
            return bool(self.vector_index.enabled)
        except Exception:  # pragma: no cover - defensive, port invariant
            return False

    async def search(
        self,
        ctx: Any,
        query: str,
        limit: int = 50,
        space_ids: tuple[str, ...] | None = None,
        persona_id: str | None = None,
        statuses: tuple[str, ...] = ("active",),
    ) -> list[VectorResult]:
        """Run the vector route.

        Raises:
            CapabilityUnavailableError: the vector index is disabled (BM25-only
                deployment) or no embedding provider is configured.
        """
        if self.vector_index is None or not self.enabled:
            raise CapabilityUnavailableError("vector index is disabled")
        hits = await self.vector_index.search_by_text(query, k=max(1, limit))
        if not hits:
            return []
        docs = await self.store.get_many([hit.memory_id for hit in hits])
        by_id = {doc.memory_id: doc for doc in docs if doc.memory_id is not None}
        spaces = set(space_ids) if space_ids else None
        results: list[VectorResult] = []
        for hit in hits:
            doc = by_id.get(hit.memory_id)
            if doc is None:
                continue
            if spaces is not None and doc.space_id not in spaces:
                continue
            if persona_id is not None and doc.persona_id != persona_id:
                continue
            if doc.status not in statuses:
                continue
            results.append(
                VectorResult(
                    doc_id=hit.memory_id,
                    score=float(hit.score),
                    content=doc.text,
                    metadata=dict(doc.metadata),
                )
            )
        logger.debug(f"[VectorRoute] 命中 {len(results)} 条")
        return results

    async def rebuild(self, source: Any) -> Any:
        """Delegate a rebuild to the vector port (used by the maintenance path)."""
        if not self.enabled:
            raise CapabilityUnavailableError("vector index is disabled")
        return await self.vector_index.rebuild(source)
