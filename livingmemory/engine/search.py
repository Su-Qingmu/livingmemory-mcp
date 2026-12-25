"""Search / Recall ports - upstream ``core/managers/memory_engine_queries.py``.

Port (W2a, ADR-025 §7).  The engine reads through the frozen ports only:

* the upstream BM25 / vector / hybrid retrievers (ported under
  ``livingmemory.engine.retrieval``) produce the candidates;
* the upstream route isolation (`search_route`) turns a route failure into a
  degradation instead of an error - a disabled vector index therefore never
  fails a recall, it only marks the result as degraded (ADR-016);
* space visibility is decided by ``ctx.resolve_read_spaces``, never by
  client supplied values.

The graph route is not wired yet (W2b): asking for it explicitly raises
CapabilityUnavailableError instead of silently returning nothing.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from livingmemory.logging import logger
from livingmemory.ports.context import RequestContext
from livingmemory.ports.errors import (
    CapabilityUnavailableError,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
)
from livingmemory.ports.types import (
    DocumentQuery,
    MemoryDetail,
    MemoryHit,
    MemoryPage,
    MemoryStats,
    SearchResult,
    SearchSpec,
)

_KNOWN_ROUTES = {"bm25", "vector", "graph", "hybrid", "recent"}
_QUERY_ROUTES = {"bm25", "vector", "graph", "hybrid"}


def _estimate_tokens(text: str) -> int:
    """Rough token estimate used only for the recall token budget."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def _encode_cursor(created_at: float, memory_id: int) -> str:
    raw = json.dumps({"created_at": created_at, "id": memory_id}).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _atom_to_dict(atom: Any) -> dict[str, Any]:
    """Public shape of one memory atom (upstream MemoryAtom field names)."""
    return {
        "atom_id": atom.atom_id,
        "parent_memory_id": atom.parent_memory_id,
        "atom_type": getattr(atom.atom_type, "value", str(atom.atom_type)),
        "content": atom.content,
        "entities": list(atom.entities),
        "importance": atom.importance,
        "confidence": atom.confidence,
        "created_at": atom.created_at,
        "last_accessed_at": atom.last_accessed_at,
        "last_reinforced_at": atom.last_reinforced_at,
        "event_time": atom.event_time,
        "ttl_days": atom.ttl_days,
        "expires_at": atom.expires_at,
        "status": getattr(atom.status, "value", str(atom.status)),
        "reinforcement_count": atom.reinforcement_count,
        "decay_type": getattr(atom.decay_type, "value", str(atom.decay_type)),
        "session_id": atom.session_id,
        "persona_id": atom.persona_id,
        "metadata": dict(atom.metadata or {}),
    }


def _decode_cursor(cursor: str) -> tuple[float, int]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        return float(payload["created_at"]), int(payload["id"])
    except (ValueError, KeyError, TypeError, binascii.Error) as exc:
        raise InvalidRequestError("malformed cursor") from exc


class MemorySearch:
    """SearchPort implementation over the frozen storage + retrieval ports."""

    def __init__(
        self,
        store: Any,
        bm25_retriever: Any,
        hybrid_retriever: Any = None,
        vector_index: Any = None,
        config: dict[str, Any] | None = None,
        graph_retriever: Any = None,
    ) -> None:
        self.store = store
        self.bm25_retriever = bm25_retriever
        self.hybrid_retriever = hybrid_retriever
        self.vector_index = vector_index
        self.config = config or {}
        # W2b2: the graph route is optional; without it an explicit graph
        # request still fails loudly instead of silently returning nothing.
        self.graph_retriever = graph_retriever

    @property
    def vector_enabled(self) -> bool:
        if self.vector_index is None:
            return False
        try:
            return bool(self.vector_index.enabled)
        except Exception:  # pragma: no cover - defensive
            return False

    async def search(self, ctx: RequestContext, spec: SearchSpec) -> SearchResult:
        """Run the configured retrieval stack (BM25 / vector / hybrid / recent)."""
        if (
            isinstance(spec.k, bool)
            or not isinstance(spec.k, int)
            or not 1 <= spec.k <= 100
        ):
            raise InvalidRequestError("k must be an integer within [1, 100]")
        routes = tuple(spec.routes or ("hybrid",))
        for route in routes:
            if route not in _KNOWN_ROUTES:
                raise InvalidRequestError(f"unknown route {route!r}")
        if "graph" in routes and self.graph_retriever is None:
            raise CapabilityUnavailableError(
                "the graph route is not wired (no graph retriever configured)"
            )
        if set(routes) & _QUERY_ROUTES and not (spec.query or "").strip():
            raise InvalidRequestError(
                "query must be a non-empty string for query routes"
            )

        if spec.persona_id is not None and (
            not isinstance(spec.persona_id, str) or not spec.persona_id.strip()
        ):
            raise InvalidRequestError("persona_id must be a non-empty string or None")
        spaces = ctx.resolve_read_spaces(spec.space_ids)
        if not spaces:
            raise PermissionDeniedError("caller has no readable space")

        statuses: tuple[str, ...] = ("active",)
        if spec.include_superseded:
            statuses = ("active", "superseded")

        diagnostics: dict[str, Any] = {}
        route_counts: dict[str, int] = {"bm25": 0, "vector": 0, "graph": 0}
        candidates: list[tuple[MemoryHit, str]] = []

        if "hybrid" in routes and self.hybrid_retriever is not None:
            hybrid_results = await self.hybrid_retriever.search(
                ctx,
                spec.query,
                k=spec.k,
                space_ids=spaces,
                persona_id=spec.persona_id,
                diagnostics=diagnostics,
                route_counts=route_counts,
                statuses=statuses,
            )
            for item in hybrid_results:
                candidates.append(
                    (
                        MemoryHit(
                            memory_id=item.doc_id,
                            text=item.content,
                            score=item.final_score,
                            route="hybrid",
                            metadata=dict(item.metadata),
                        ),
                        "hybrid",
                    )
                )
            route_counts["hybrid"] = len(candidates)
        else:
            if "bm25" in routes:
                bm25_results = await self.bm25_retriever.search(
                    ctx,
                    spec.query,
                    limit=max(spec.k, spec.k * 3),
                    space_ids=spaces,
                    persona_id=spec.persona_id,
                    statuses=statuses,
                )
                route_counts["bm25"] = len(bm25_results)
                for item in bm25_results:
                    candidates.append(
                        (
                            MemoryHit(
                                memory_id=item.doc_id,
                                text=item.content,
                                score=item.score,
                                route="bm25",
                                metadata=dict(item.metadata),
                            ),
                            "bm25",
                        )
                    )
            if "vector" in routes:
                if not self.vector_enabled:
                    logger.info("[Search] 向量索引未启用，向量路线降级")
                else:
                    vector_results = await self._vector_route().search(
                        ctx,
                        spec.query,
                        limit=max(spec.k, spec.k * 3),
                        space_ids=spaces,
                        persona_id=spec.persona_id,
                        statuses=statuses,
                    )
                    route_counts["vector"] = len(vector_results)
                    for item in vector_results:
                        candidates.append(
                            (
                                MemoryHit(
                                    memory_id=item.doc_id,
                                    text=item.content,
                                    score=item.score,
                                    route="vector",
                                    metadata=dict(item.metadata),
                                ),
                                "vector",
                            )
                        )

        if "graph" in routes:
            graph_results = await self.graph_retriever.search(
                spec.query,
                k=max(spec.k, spec.k * 3),
                space_ids=spaces,
                persona_id=spec.persona_id,
                diagnostics=diagnostics,
                statuses=statuses,
            )
            route_counts["graph"] = len(graph_results)
            for item in graph_results:
                candidates.append(
                    (
                        MemoryHit(
                            memory_id=item.doc_id,
                            text=item.content,
                            score=item.final_score,
                            route="graph",
                            metadata=dict(item.metadata),
                        ),
                        "graph",
                    )
                )

        # -- hydrate the authoritative row fields (space / time / importance) --
        if candidates:
            doc_map = {
                doc.memory_id: doc
                for doc in await self.store.get_many(
                    [hit.memory_id for hit, _ in candidates]
                )
                if doc.memory_id is not None
            }
            enriched: list[tuple[MemoryHit, str]] = []
            for hit, route in candidates:
                doc = doc_map.get(hit.memory_id)
                if doc is None:
                    continue
                enriched.append(
                    (
                        replace(
                            hit,
                            space_id=doc.space_id,
                            created_at=doc.created_at,
                            importance=doc.importance,
                            doc_id=doc.doc_id,
                        ),
                        route,
                    )
                )
            candidates = enriched

        # -- filters that do not change the ranking ---------------------------
        if spec.exclude_ids:
            excluded = set(spec.exclude_ids)
            candidates = [
                item for item in candidates if item[0].memory_id not in excluded
            ]
        if spec.min_similarity is not None:
            candidates = [
                item
                for item in candidates
                if item[1] != "vector" or (item[0].score or 0.0) >= spec.min_similarity
            ]

        hits = [item[0] for item in candidates]
        if spec.time_range is not None:
            start = spec.time_range.start
            end = spec.time_range.end
            hits = [
                hit
                for hit in hits
                if (start is None or (hit.created_at or 0.0) >= start)
                and (end is None or (hit.created_at or 0.0) < end)
            ]

        hits = hits[: spec.k]
        if spec.budget_tokens is not None:
            budget = int(spec.budget_tokens)
            kept: list[MemoryHit] = []
            used = 0
            for hit in hits:
                cost = _estimate_tokens(hit.text)
                if used + cost > budget and kept:
                    break
                kept.append(hit)
                used += cost
            hits = kept

        # -- access reinforcement (separate short write, never fatal) ---------
        if spec.track_access and hits:
            try:
                await self.store.touch_access([hit.memory_id for hit in hits])
            except Exception:
                logger.warning("[Search] 访问计数更新失败，已忽略", exc_info=True)

        return SearchResult(
            hits=tuple(hits),
            route_stats={
                "bm25": route_counts.get("bm25", 0),
                "vector": route_counts.get("vector", 0),
                "graph": route_counts.get("graph", 0),
                "hybrid": route_counts.get("hybrid", 0),
            },
            degraded=not self.vector_enabled,
            vector_status="enabled" if self.vector_enabled else "disabled",
            diagnostics=diagnostics,
        )

    def _vector_route(self):
        route = getattr(self.hybrid_retriever, "vector_retriever", None)
        if route is None:
            raise CapabilityUnavailableError("vector route is not wired")
        return route

    async def get(
        self,
        ctx: RequestContext,
        memory_id: int,
        *,
        include_source: bool = False,
        include_atoms: bool = False,
    ) -> MemoryDetail:
        """Read one memory.  Raises NotFoundError when missing or not visible."""
        doc = await self.store.get(memory_id)
        if doc is None:
            raise NotFoundError(f"memory {memory_id} not found")
        spaces = ctx.resolve_read_spaces(None)
        if doc.space_id is not None and doc.space_id not in spaces:
            raise NotFoundError(f"memory {memory_id} not found")
        metadata = dict(doc.metadata or {})
        if doc.persona_id is not None:
            metadata.setdefault("persona_id", doc.persona_id)
        if doc.session_id is not None:
            metadata.setdefault("session_id", doc.session_id)
        metadata.setdefault("status", doc.status)
        atoms_out: tuple[dict[str, Any], ...] = ()
        if include_atoms:
            atoms = await self.store.list_atoms_by_parent(memory_id)
            atoms_out = tuple(_atom_to_dict(item) for item in atoms)
        source_out: tuple[dict[str, Any], ...] = ()
        if include_source:
            stored = await self.store.get_memory_source(memory_id)
            source_out = tuple(stored or ())
        return MemoryDetail(
            memory_id=memory_id,
            text=doc.text,
            space_id=doc.space_id,
            status=doc.status,
            importance=doc.importance,
            created_at=doc.created_at,
            updated_at=doc.updated_at,
            valid_from=doc.valid_from,
            valid_to=doc.valid_to,
            tx_from=doc.tx_from,
            tx_to=doc.tx_to,
            superseded_by=doc.superseded_by,
            superseded_at=doc.superseded_at,
            origin=doc.origin,
            source_agent=doc.source_agent,
            confidence=doc.confidence,
            doc_id=doc.doc_id,
            metadata=metadata,
            atoms=atoms_out,
            source=source_out,
        )

    async def list(
        self,
        ctx: RequestContext,
        *,
        space_ids: Sequence[str] | None = None,
        limit: int = 20,
        cursor: str | None = None,
        statuses: Sequence[str] = ("active",),
    ) -> MemoryPage:
        """Cursor-paginated listing, newest first; limit 1..100."""
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 100
        ):
            raise InvalidRequestError("limit must be an integer within [1, 100]")
        spaces = ctx.resolve_read_spaces(space_ids)
        if not spaces:
            raise PermissionDeniedError("caller has no readable space")
        query = DocumentQuery(
            space_ids=spaces,
            statuses=tuple(statuses) if statuses else ("active",),
            limit=limit + 1,
        )
        if cursor:
            created_at, memory_id = _decode_cursor(cursor)
            query = DocumentQuery(
                space_ids=spaces,
                statuses=tuple(statuses) if statuses else ("active",),
                limit=limit + 1,
                before=(created_at, memory_id),
            )
        docs = await self.store.list(query)
        has_more = len(docs) > limit
        page = docs[:limit]
        items = tuple(
            MemoryHit(
                memory_id=doc.memory_id,
                text=doc.text,
                score=None,
                space_id=doc.space_id,
                created_at=doc.created_at,
                importance=doc.importance,
                route="recent",
                doc_id=doc.doc_id,
                metadata=dict(doc.metadata or {}),
            )
            for doc in page
            if doc.memory_id is not None
        )
        next_cursor = None
        if has_more and page:
            last = page[-1]
            next_cursor = _encode_cursor(last.created_at, int(last.memory_id))
        return MemoryPage(items=items, next_cursor=next_cursor, total=None)

    async def stats(self, ctx: RequestContext | None = None) -> MemoryStats:
        """Counts for health/diagnostics."""
        active = await self.store.count(DocumentQuery(statuses=("active",)))
        archived = await self.store.count(DocumentQuery(statuses=("archived",)))
        superseded = await self.store.count(DocumentQuery(statuses=("superseded",)))
        deleted = await self.store.count(DocumentQuery(statuses=("deleted",)))
        total = active + archived + superseded + deleted
        vector_enabled = self.vector_enabled
        vector_count = 0
        vector_generation = None
        if vector_enabled and self.vector_index is not None:
            try:
                stats = await self.vector_index.stats()
                vector_count = int(getattr(stats, "count", 0) or 0)
                meta = self.vector_index.metadata()
                vector_generation = getattr(meta, "generation", None)
            except Exception:
                logger.warning("[Search] 向量统计读取失败", exc_info=True)
        atoms_total = 0
        graph_nodes = 0
        graph_entries = 0
        try:
            atoms_total = await self.store.count_atoms()
            graph_counts = await self.store.graph_stats()
            graph_nodes = int(graph_counts.get("graph_nodes", 0))
            graph_entries = int(graph_counts.get("graph_entries", 0))
        except Exception:
            logger.warning("[Search] 图谱/原子统计读取失败", exc_info=True)
        return MemoryStats(
            documents_total=total,
            documents_active=active,
            documents_archived=archived,
            documents_superseded=superseded,
            atoms_total=atoms_total,
            graph_nodes=graph_nodes,
            graph_entries=graph_entries,
            vector_enabled=vector_enabled,
            vector_generation=vector_generation,
            vector_count=vector_count,
        )


class MemoryRecall:
    """RecallPort implementation (the high level read path)."""

    def __init__(self, search: MemorySearch, store: Any) -> None:
        self.search = search
        self.store = store

    async def recall(
        self,
        ctx: RequestContext,
        query: str,
        *,
        k: int = 5,
        space_ids: Sequence[str] | None = None,
        cursor: str | None = None,
        budget_tokens: int | None = None,
        track_access: bool = True,
        persona_id: str | None = None,
    ) -> SearchResult:
        """Rank memories relevant to `query`."""
        if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= 20:
            raise InvalidRequestError("k must be an integer within [1, 20]")
        if not isinstance(query, str) or not query.strip():
            raise InvalidRequestError("query must be a non-empty string")
        spec = SearchSpec(
            query=query,
            k=k,
            space_ids=tuple(space_ids) if space_ids is not None else None,
            routes=("hybrid",),
            budget_tokens=budget_tokens,
            track_access=track_access,
            cursor=cursor,
            persona_id=persona_id,
        )
        return await self.search.search(ctx, spec)

    async def recent(
        self,
        ctx: RequestContext,
        *,
        limit: int = 10,
        space_ids: Sequence[str] | None = None,
        track_access: bool = False,
    ) -> SearchResult:
        """Newest-first chronological read (limit 1..20, scores are None)."""
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 20
        ):
            raise InvalidRequestError("limit must be an integer within [1, 20]")
        page = await self.search.list(ctx, space_ids=space_ids, limit=limit)
        return SearchResult(
            hits=page.items,
            route_stats={"bm25": 0, "vector": 0, "graph": 0, "hybrid": 0},
            degraded=not self.search.vector_enabled,
            vector_status="enabled" if self.search.vector_enabled else "disabled",
            next_cursor=page.next_cursor,
        )
