"""Vector retrieval for the graph-memory route.

Upstream ``core/retrieval/graph_vector_retriever.py`` re-homed (W2c,
ADR-029).  Copy-on-extract port: the per-memory aggregation (dedupe entry
contents, join, cap at 4000 chars, ``graph_vector_granularity`` /
``graph_entry_count`` metadata), the batch insert shape and the
delete-by-ids semantics are copied unchanged.

Host seams replaced
-------------------
* the upstream dedicated graph FAISS store (``faiss_db`` with its own
  document table) -> a second ``VectorIndex`` port instance owned by the
  composition root, backed by its own data directory and generation
  metadata.  The engine layer never imports faiss (ADR-022 gate 2).
* upstream vector document ids are allocated by the host store; the frozen
  port takes caller-chosen ids, so the aggregated per-memory vector uses
  ``source_memory_id`` as its id.  That id is what the write path persists
  as ``graph_entries.vector_doc_id`` (on the first entry, exactly like the
  upstream manager), and re-indexing a memory replaces its vector in place.
* upstream metadata filters (session/persona) inside the vector store ->
  scope pre-filter: the candidate set comes from
  ``DocumentStore.list_graph_vector_entries`` (SQL scope filter before any
  vector limit, A8) and is passed as the port's ``allowed_ids`` selector.
  The scope column carries the standalone space_id (ADR-027 section 3).
* no embedding provider -> ``enabled`` is False, ``search`` returns the
  upstream degradation result (empty vector leg) and the add methods return
  None so the write path leaves ``vector_doc_id`` NULL (ADR-016).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from livingmemory.logging import logger
from livingmemory.ports.errors import CapabilityUnavailableError


@dataclass(slots=True)
class GraphVectorResult:
    """Vector match aggregated to one source memory."""

    doc_id: int
    score: float
    content: str
    metadata: dict[str, Any]


class GraphVectorRetriever:
    """Wrap a vector index dedicated to graph-memory entries."""

    _MAX_MEMORY_VECTOR_CHARS = 4000

    def __init__(
        self,
        vector_index: Any = None,
        store: Any = None,
        config: dict[str, Any] | None = None,
    ):
        self.vector_index = vector_index
        self.store = store
        self.config = config or {}

    @property
    def enabled(self) -> bool:
        if self.vector_index is None:
            return False
        try:
            return bool(self.vector_index.enabled)
        except Exception:  # pragma: no cover - defensive, port invariant
            return False

    # -- write side ----------------------------------------------------------
    async def add_entry(self, content: str, metadata: dict[str, Any]) -> int | None:
        """Insert one graph entry into the vector index.

        The vector id is the entry's ``source_memory_id`` (see module
        docstring); returns None when the vector leg is disabled.
        """
        if not self.enabled:
            return None
        source_memory_id = metadata.get("source_memory_id")
        if source_memory_id is None:
            raise ValueError("graph vector entry metadata must carry source_memory_id")
        prefix = str(self.config.get("embedding_doc_prefix") or "")
        await self.vector_index.add_texts([int(source_memory_id)], [prefix + content])
        return int(source_memory_id)

    async def add_entries(self, entries: list[tuple[str, dict[str, Any]]]) -> list[int]:
        """Insert one source memory as one aggregated graph vector."""
        if not entries:
            return []
        vector_doc_id = await self.add_memory_entries(entries)
        return [] if vector_doc_id is None else [vector_doc_id]

    @classmethod
    def _aggregate_memory_entries(
        cls,
        entries: list[tuple[str, dict[str, Any]]],
    ) -> tuple[str, dict[str, Any]]:
        """Build one bounded vector document from a memory's graph entries."""
        if not entries:
            raise ValueError("graph entries cannot be empty")

        unique_contents = list(
            dict.fromkeys(content.strip() for content, _ in entries if content.strip())
        )
        if not unique_contents:
            raise ValueError("graph entries contain no searchable content")

        content = "\n".join(unique_contents)
        if len(content) > cls._MAX_MEMORY_VECTOR_CHARS:
            content = content[: cls._MAX_MEMORY_VECTOR_CHARS]

        metadata = dict(entries[0][1])
        metadata.update(
            {
                "graph_vector_granularity": "memory",
                "graph_entry_count": len(entries),
            }
        )
        return content, metadata

    async def add_memory_entries(
        self,
        entries: list[tuple[str, dict[str, Any]]],
    ) -> int | None:
        """Insert one source memory's aggregated graph vector."""
        ids = await self.add_memory_entries_batch([entries])
        if len(ids) != 1:
            raise RuntimeError(f"expected one graph vector id, got {len(ids)}")
        return ids[0]

    async def add_memory_entries_batch(
        self,
        memories: list[list[tuple[str, dict[str, Any]]]],
    ) -> list[int | None]:
        """Insert many source memories with one vector-index write.

        Returns one vector_doc_id per memory (None entries when disabled).
        """
        if not memories:
            return []
        aggregated = [self._aggregate_memory_entries(entries) for entries in memories]
        if not self.enabled:
            return [None] * len(aggregated)
        prefix = str(self.config.get("embedding_doc_prefix") or "")
        ids: list[int] = []
        contents: list[str] = []
        for content, metadata in aggregated:
            source_memory_id = metadata.get("source_memory_id")
            if source_memory_id is None:
                raise ValueError(
                    "graph vector entry metadata must carry source_memory_id"
                )
            ids.append(int(source_memory_id))
            contents.append(prefix + content)
        await self.vector_index.add_texts(ids, contents)
        return list(ids)

    async def clear_all(self, known_vector_doc_ids: list[int]) -> None:
        """Clear the dedicated graph-vector index entries by id."""
        await self.delete_entries_batch({0: known_vector_doc_ids})

    # -- read side -----------------------------------------------------------
    async def search(
        self,
        query: str,
        k: int = 10,
        space_ids: tuple[str, ...] | None = None,
        persona_id: str | None = None,
        statuses: tuple[str, ...] = ("active",),
    ) -> list[GraphVectorResult]:
        """Search graph entries through vector similarity.

        Scope is applied before the vector limit: the candidate ids are the
        in-scope entries carrying a vector_doc_id (A8), passed to the port
        as ``allowed_ids``.  Disabled vector leg -> empty list (the upstream
        degradation branch the graph fusion already handles).
        """
        if not query or not query.strip():
            return []
        if not self.enabled:
            return []
        if space_ids is not None and len(space_ids) == 0:
            return []
        # P2 latency: ids-only scope pre-filter, details only for hits
        # (fetching every in-scope entry's content/metadata per query
        # dominated this leg's local cost).  Stores without the ids
        # method fall back to the full listing, same semantics.
        list_ids = getattr(self.store, "list_graph_vector_entry_ids", None)
        if list_ids is not None:
            allowed_ids = set(
                await list_ids(
                    space_ids=space_ids,
                    persona_id=persona_id,
                    statuses=statuses,
                )
            )
            if not allowed_ids:
                return []
            prefix = str(self.config.get("embedding_query_prefix") or "")
            hits = await self.vector_index.search_by_text(
                prefix + query,
                k=max(1, k),
                allowed_ids=allowed_ids,
            )
            if not hits:
                return []
            rows = await self.store.get_graph_vector_entries(
                [int(hit.memory_id) for hit in hits],
                space_ids=space_ids,
                persona_id=persona_id,
                statuses=statuses,
            )
        else:  # pragma: no cover - foreign store fallback
            rows = await self.store.list_graph_vector_entries(
                space_ids=space_ids, persona_id=persona_id, statuses=statuses
            )
            if not rows:
                return []
            prefix = str(self.config.get("embedding_query_prefix") or "")
            hits = await self.vector_index.search_by_text(
                prefix + query,
                k=max(1, k),
                allowed_ids={int(row["vector_doc_id"]) for row in rows},
            )
        by_vector_id = {int(row["vector_doc_id"]): row for row in rows}
        results: list[GraphVectorResult] = []
        for hit in hits:
            row = by_vector_id.get(int(hit.memory_id))
            if row is None:
                continue
            metadata = dict(row.get("metadata") or {})
            metadata.setdefault("source_memory_id", int(row["source_memory_id"]))
            metadata["graph_entry_id"] = int(row["entry_id"])
            metadata["graph_vector_doc_id"] = int(row["vector_doc_id"])
            results.append(
                GraphVectorResult(
                    doc_id=int(row["source_memory_id"]),
                    score=float(hit.score),
                    content=str(row.get("content") or ""),
                    metadata=metadata,
                )
            )
        logger.debug(f"[GraphVector] 命中 {len(results)} 条")
        return results

    # -- deletes / maintenance ----------------------------------------------
    async def delete_entry(self, vector_doc_id: int) -> bool:
        """Delete one graph vector from the index (idempotent)."""
        if not self.enabled:
            return False
        await self.vector_index.remove([int(vector_doc_id)])
        return True

    async def delete_entries(
        self,
        source_memory_id: int,
        vector_doc_ids: list[int],
    ) -> None:
        """Delete one source memory's graph vectors."""
        if not vector_doc_ids:
            return
        await self.delete_entries_by_ids(vector_doc_ids, missing_ok=True)

    async def list_all_document_ids(self) -> list[int]:
        """Every vector_doc_id referenced by a graph entry (reconcile input)."""
        rows = await self.store.list_graph_vector_entries()
        return sorted({int(row["vector_doc_id"]) for row in rows})

    async def delete_entries_by_ids(
        self,
        vector_doc_ids: list[int],
        *,
        missing_ok: bool = False,
    ) -> int:
        """Delete explicit vector document IDs; returns the id count.

        The frozen port's remove is idempotent and does not report which ids
        existed, so ``missing_ok=False`` cannot be honoured exactly; the
        count returned is the number of unique ids handed to the index.
        """
        unique_ids = list(dict.fromkeys(int(doc_id) for doc_id in vector_doc_ids))
        if not unique_ids:
            return 0
        if self.enabled:
            await self.vector_index.remove(unique_ids)
        return len(unique_ids)

    async def delete_entries_batch(
        self,
        entries_by_source: dict[int, list[int]],
        *,
        missing_ok: bool = False,
    ) -> int:
        """Delete several source memories' graph vectors in one call."""
        vector_doc_ids = [
            vector_doc_id
            for source_ids in entries_by_source.values()
            for vector_doc_id in source_ids
        ]
        if not vector_doc_ids:
            return 0
        return await self.delete_entries_by_ids(vector_doc_ids, missing_ok=missing_ok)

    async def update_metadata(
        self, vector_doc_id: int, metadata: dict[str, Any]
    ) -> bool:
        """Upstream seam that has no standalone counterpart.

        Upstream stores a metadata copy inside the vector document; here the
        authoritative metadata lives on ``graph_entries`` and is read back
        at search time, so there is no vector-side copy to update.
        """
        raise CapabilityUnavailableError(
            "graph vector metadata is stored on graph_entries; "
            "update it through the document store"
        )


__all__ = ["GraphVectorRetriever", "GraphVectorResult"]
