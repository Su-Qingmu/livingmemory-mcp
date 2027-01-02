"""Search / Recall ports - upstream ``core/managers/memory_engine_queries.py``.

Port (W2a, ADR-025 §7).  The engine reads through the frozen ports only:

* the upstream BM25 / vector / hybrid retrievers (ported under
  ``livingmemory.engine.retrieval``) produce the candidates;
* the upstream route isolation (`search_route`) turns a route failure into a
  degradation instead of an error - a disabled vector index therefore never
  fails a recall, it only marks the result as degraded (ADR-016);
* space visibility is decided by ``ctx.resolve_read_spaces``, never by
  client supplied values.

When more than one route contributes candidates (e.g. ``bm25`` + ``graph``
or ``hybrid`` + ``graph``) the per-route lists are fused by reciprocal rank
with the same RRF constant the hybrid retriever uses (``rrf_k``, default
60); a single contributing route keeps its original order and scores.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import inspect
import json
import math
import time
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any

from livingmemory.engine.aggregate import (
    MAX_ENTITY_QUERIES,
    extract_entities,
    has_aggregate_intent,
)
from livingmemory.engine.due import due_relation, has_due_intent, should_surface_due
from livingmemory.engine.evidence import compress_text, estimate_tokens
from livingmemory.engine.premise import annotate_premise
from livingmemory.engine.retrieval.rrf_fusion import RRFFusion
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

    async def search(
        self, ctx: RequestContext, spec: SearchSpec, *, now: float | None = None
    ) -> SearchResult:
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
        if spec.include_superseded or has_aggregate_intent(spec.query or ""):
            # Aggregate/history questions ("起过哪几个名字") need the
            # superseded versions too; ordinary recall stays active-only.
            statuses = ("active", "superseded")

        diagnostics: dict[str, Any] = {}
        route_counts: dict[str, int] = {"bm25": 0, "vector": 0, "graph": 0}
        # Per-route candidate lists in execution order.  Keeping the routes
        # separate (instead of concatenating) is what lets the fusion below
        # rank by position within each route; concatenating and slicing
        # [:k] silently starved every route after the first.
        route_candidates: list[tuple[str, list[MemoryHit]]] = []

        # Routes run concurrently (P2 latency): hybrid's internal
        # bm25+vector legs already gathered, but hybrid vs graph (and
        # explicit bm25 vs vector vs graph) used to run back to back,
        # serializing two embedding calls.  Candidate order, fusion
        # and error semantics are unchanged: results are reassembled
        # in route order and the first route-order exception re-raises
        # after every route settles.  Optional per-route timeout
        # (config route_timeout_seconds, unset = no extra timeout
        # beyond the hybrid/graph internal retrieval timeout) degrades
        # a slow route to empty instead of failing the recall.
        async def _run_hybrid() -> tuple[str, list[MemoryHit]]:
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
            hits_ = [
                MemoryHit(
                    memory_id=item.doc_id,
                    text=item.content,
                    score=item.final_score,
                    route="hybrid",
                    metadata=dict(item.metadata),
                )
                for item in hybrid_results
            ]
            route_counts["hybrid"] = len(hits_)
            return "hybrid", hits_

        async def _run_bm25() -> tuple[str, list[MemoryHit]]:
            bm25_results = await self.bm25_retriever.search(
                ctx,
                spec.query,
                limit=max(spec.k, spec.k * 3),
                space_ids=spaces,
                persona_id=spec.persona_id,
                statuses=statuses,
            )
            route_counts["bm25"] = len(bm25_results)
            return "bm25", [
                MemoryHit(
                    memory_id=item.doc_id,
                    text=item.content,
                    score=item.score,
                    route="bm25",
                    metadata=dict(item.metadata),
                )
                for item in bm25_results
            ]

        async def _run_vector() -> tuple[str, list[MemoryHit]]:
            vector_results = await self._vector_route().search(
                ctx,
                spec.query,
                limit=max(spec.k, spec.k * 3),
                space_ids=spaces,
                persona_id=spec.persona_id,
                statuses=statuses,
            )
            route_counts["vector"] = len(vector_results)
            return "vector", [
                MemoryHit(
                    memory_id=item.doc_id,
                    text=item.content,
                    score=item.score,
                    route="vector",
                    metadata=dict(item.metadata),
                )
                for item in vector_results
            ]

        async def _run_graph() -> tuple[str, list[MemoryHit]]:
            graph_results = await self.graph_retriever.search(
                spec.query,
                k=max(spec.k, spec.k * 3),
                space_ids=spaces,
                persona_id=spec.persona_id,
                diagnostics=diagnostics,
                statuses=statuses,
            )
            route_counts["graph"] = len(graph_results)
            return "graph", [
                MemoryHit(
                    memory_id=item.doc_id,
                    text=item.content,
                    score=item.final_score,
                    route="graph",
                    metadata=dict(item.metadata),
                )
                for item in graph_results
            ]

        route_jobs: list[tuple[str, Any]] = []
        if "hybrid" in routes and self.hybrid_retriever is not None:
            route_jobs.append(("hybrid", _run_hybrid()))
        else:
            if "bm25" in routes:
                route_jobs.append(("bm25", _run_bm25()))
            if "vector" in routes:
                if not self.vector_enabled:
                    logger.info("[Search] 向量索引未启用，向量路线降级")
                else:
                    route_jobs.append(("vector", _run_vector()))
        if "graph" in routes:
            route_jobs.append(("graph", _run_graph()))

        timeout = self.config.get("route_timeout_seconds")
        if timeout is not None:
            try:
                timeout = float(timeout)
            except (TypeError, ValueError):
                timeout = None
            if timeout is not None and timeout <= 0:
                timeout = None

        async def _with_timeout(name: str, coro: Any) -> tuple[str, list[MemoryHit]]:
            if timeout is None:
                return await coro
            try:
                return await asyncio.wait_for(coro, timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning("[Search] 路线 %s 超时 %.3gs，已降级为空", name, timeout)
                diagnostics.setdefault("route_timeouts", []).append(name)
                route_counts[name] = 0
                return name, []

        settled = await asyncio.gather(
            *(_with_timeout(name, coro) for name, coro in route_jobs),
            return_exceptions=True,
        )
        for outcome in settled:
            if isinstance(outcome, BaseException):
                raise outcome
        route_candidates = list(settled)  # type: ignore[arg-type]

        # -- hydrate the authoritative row fields (space / time / importance) --
        all_ids = list(
            dict.fromkeys(
                hit.memory_id for _, hits_ in route_candidates for hit in hits_
            )
        )
        if all_ids:
            doc_map = {
                doc.memory_id: doc
                for doc in await self.store.get_many(all_ids)
                if doc.memory_id is not None
            }
            route_candidates = [
                (
                    route,
                    [
                        replace(
                            hit,
                            space_id=doc_map[hit.memory_id].space_id,
                            created_at=doc_map[hit.memory_id].created_at,
                            importance=doc_map[hit.memory_id].importance,
                            doc_id=doc_map[hit.memory_id].doc_id,
                        )
                        for hit in hits_
                        if hit.memory_id in doc_map
                    ],
                )
                for route, hits_ in route_candidates
            ]

        # -- filters, applied per route before fusion so a filtered-out hit
        #    neither occupies a rank nor boosts a duplicate in another route.
        #    min_similarity only ever gated the vector route: a hit below the
        #    threshold loses its vector contribution, but may still enter via
        #    bm25/graph/hybrid (unchanged from the pre-fusion behaviour).
        excluded = set(spec.exclude_ids or ())
        start = spec.time_range.start if spec.time_range is not None else None
        end = spec.time_range.end if spec.time_range is not None else None

        def _kept(route: str, hit: MemoryHit) -> bool:
            if hit.memory_id in excluded:
                return False
            if (
                route == "vector"
                and spec.min_similarity is not None
                and (hit.score or 0.0) < spec.min_similarity
            ):
                return False
            if spec.time_range is not None and not (
                (start is None or (hit.created_at or 0.0) >= start)
                and (end is None or (hit.created_at or 0.0) < end)
            ):
                return False
            return True

        route_candidates = [
            (route, [hit for hit in hits_ if _kept(route, hit)])
            for route, hits_ in route_candidates
        ]
        contributing = [(route, hits_) for route, hits_ in route_candidates if hits_]

        if len(contributing) <= 1:
            # Single contributing route (or none): original order and scores,
            # byte-identical to the pre-fusion behaviour.
            hits = list(contributing[0][1]) if contributing else []
        else:
            hits = self._fuse_routes(contributing)

        hits = await self._expand_aggregate(
            ctx, spec, spaces, hits, statuses=statuses, diagnostics=diagnostics
        )
        hits = hits[: spec.k]
        hits = await self._surface_due(
            spec, spaces, hits, now=now, diagnostics=diagnostics
        )
        if self.config.get("premise_annotation", True) is not False:
            hits, premise_flags = annotate_premise(spec.query or "", hits)
            if premise_flags:
                diagnostics["premise_flags"] = premise_flags
        hits = self._compress_evidence(spec, hits, diagnostics=diagnostics)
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

    async def _expand_aggregate(
        self,
        ctx: RequestContext,
        spec: SearchSpec,
        spaces: tuple[str, ...],
        hits: list[MemoryHit],
        *,
        statuses: tuple[str, ...],
        diagnostics: dict[str, Any],
    ) -> list[MemoryHit]:
        """P1 aggregate second hop: first-hop entities -> more evidence.

        Bounded (<=3 entity queries, second-hop hits must contain the
        entity verbatim) and k-neutral: the caller truncates to spec.k
        afterwards.  Merge keeps the top half of the first hop, then
        second-hop evidence, then the first-hop tail.
        """
        if self.config.get("aggregate_expansion", True) is False:
            return hits
        if not has_aggregate_intent(spec.query or "") or len(hits) < 2:
            return hits
        first = hits[: spec.k]
        entities = extract_entities(first, spec.query or "")
        if not entities:
            return hits
        known = {hit.memory_id for hit in hits}
        excluded = set(spec.exclude_ids or ())
        second: list[MemoryHit] = []
        used_entities: list[str] = []
        # Entity queries are independent: run them concurrently (P2),
        # then merge in entity order with the same caps/noise gate and
        # the same stop-on-first-failure outcome as the serial loop.
        entity_batch = entities[:MAX_ENTITY_QUERIES]
        settled = await asyncio.gather(
            *(
                self.bm25_retriever.search(
                    ctx,
                    entity,
                    limit=spec.k,
                    space_ids=spaces,
                    persona_id=spec.persona_id,
                    statuses=statuses,
                )
                for entity in entity_batch
            ),
            return_exceptions=True,
        )
        for entity, outcome in zip(entity_batch, settled, strict=True):
            if len(second) >= spec.k:
                break
            if isinstance(outcome, BaseException):
                logger.warning(
                    "[Search] aggregate 二跳失败，已跳过",
                    exc_info=outcome if isinstance(outcome, Exception) else None,
                )
                break
            results = outcome
            added_for_entity = 0
            for item in results:
                if item.doc_id in known or item.doc_id in excluded:
                    continue
                if entity not in (item.content or ""):
                    continue  # noise gate: entity must appear verbatim
                known.add(item.doc_id)
                metadata = dict(item.metadata)
                metadata["lm_aggregate"] = {"hop": 2, "entity": entity}
                second.append(
                    MemoryHit(
                        memory_id=item.doc_id,
                        text=item.content,
                        score=item.score,
                        route="bm25",
                        metadata=metadata,
                    )
                )
                added_for_entity += 1
                if len(second) >= spec.k:
                    break
            if added_for_entity:
                used_entities.append(entity)
        if not second:
            return hits
        # Hydrate space/time for second-hop hits like the main routes.
        doc_map = {
            doc.memory_id: doc
            for doc in await self.store.get_many([hit.memory_id for hit in second])
            if doc.memory_id is not None
        }
        second = [
            replace(
                hit,
                space_id=doc_map[hit.memory_id].space_id,
                created_at=doc_map[hit.memory_id].created_at,
                importance=doc_map[hit.memory_id].importance,
                doc_id=doc_map[hit.memory_id].doc_id,
            )
            for hit in second
            if hit.memory_id in doc_map
        ]
        diagnostics["aggregate_expansion"] = {
            "entities": used_entities,
            "added": len(second),
        }
        keep_head = max(1, (spec.k + 1) // 2)
        return first[:keep_head] + second + first[keep_head:] + hits[spec.k :]

    def _compress_evidence(
        self,
        spec: SearchSpec,
        hits: list[MemoryHit],
        *,
        diagnostics: dict[str, Any],
    ) -> list[MemoryHit]:
        """P1 sentence-level evidence compression of presented material.

        Presentation only: stored text, ranking and k are unchanged.
        Diagnostics carry the aggregate material-token impact.
        """
        if self.config.get("evidence_compression", True) is False:
            return hits
        seen: set[str] = set()
        out: list[MemoryHit] = []
        before = after = 0
        changed = 0
        for hit in hits:
            presented, annotation = compress_text(
                hit.text, spec.query or "", seen_sentences=seen
            )
            before += estimate_tokens(hit.text)
            after += estimate_tokens(presented)
            if annotation is None:
                out.append(hit)
                continue
            changed += 1
            metadata = dict(hit.metadata or {})
            metadata["lm_evidence"] = annotation
            out.append(replace(hit, text=presented, metadata=metadata))
        if changed:
            diagnostics["evidence_compression"] = {
                "hits_compressed": changed,
                "est_tokens_before": before,
                "est_tokens_after": after,
            }
        return out

    async def _surface_due(
        self,
        spec: SearchSpec,
        spaces: tuple[str, ...],
        hits: list[MemoryHit],
        *,
        now: float | None,
        diagnostics: dict[str, Any],
    ) -> list[MemoryHit]:
        """P1 proactive due surfacing (orchestration, not ranking).

        Commitments due today/tomorrow (in their own timezone) are placed
        first, capped at 2, inside the existing k.  Overdue/upcoming items
        surface only when the query shows due intent - that date gate is
        what keeps ordinary days (no_due_control) free of reminders.
        Explicit historical queries (time_range) never get surfacing.
        """
        if self.config.get("due_surfacing", True) is False:
            return hits
        if spec.time_range is not None:
            return hits
        if not should_surface_due(spec.query or ""):
            return hits
        lister = getattr(self.store, "list_due_documents", None)
        if lister is None:
            return hits
        moment = time.time() if now is None else float(now)
        intent = has_due_intent(spec.query or "")
        today_utc = datetime.fromtimestamp(moment, tz=timezone.utc).date()
        span_before = 8 if intent else 1
        span_after = 8 if intent else 2
        try:
            docs = await lister(
                space_ids=spaces,
                date_from=(today_utc - timedelta(days=span_before)).isoformat(),
                date_to=(today_utc + timedelta(days=span_after)).isoformat(),
                limit=50,
            )
        except Exception:
            logger.warning("[Search] 到期浮现查询失败，已跳过", exc_info=True)
            return hits
        excluded = set(spec.exclude_ids or ())
        priority = {"due_today": 0, "due_tomorrow": 1, "overdue": 2, "upcoming": 3}
        surfaced: list[tuple[int, str, Any, dict[str, Any], str]] = []
        for doc in docs:
            if doc.memory_id is None or doc.memory_id in excluded:
                continue
            if (
                spec.persona_id is not None
                and doc.persona_id is not None
                and doc.persona_id != spec.persona_id
            ):
                continue
            entries = (doc.metadata or {}).get("lm_due")
            if not isinstance(entries, list):
                continue
            best: tuple[int, str, dict[str, Any], str] | None = None
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                relation = due_relation(entry, moment)
                if relation is None:
                    continue
                if relation in ("overdue", "upcoming"):
                    if not intent:
                        continue
                    try:
                        delta = abs(
                            (
                                date.fromisoformat(str(entry["due_date"])) - today_utc
                            ).days
                        )
                    except (ValueError, KeyError):
                        continue
                    if delta > 7:
                        continue
                candidate = (
                    priority[relation],
                    str(entry.get("due_date") or ""),
                    entry,
                    relation,
                )
                if best is None or candidate[:2] < best[:2]:
                    best = candidate
            if best is not None:
                surfaced.append((best[0], best[1], doc, best[2], best[3]))
        if not surfaced:
            return hits
        surfaced.sort(key=lambda item: (item[0], item[1], item[2].memory_id))
        surfaced = surfaced[: 2 if intent else 1]
        diagnostics["due_surfaced"] = len(surfaced)
        by_id = {hit.memory_id: hit for hit in hits}
        front: list[MemoryHit] = []
        for _prio, _due, doc, entry, relation in surfaced:
            annotation = {
                "relation": relation,
                "due_date": entry.get("due_date"),
                "commitment": entry.get("commitment"),
            }
            existing = by_id.get(doc.memory_id)
            if existing is not None:
                metadata = dict(existing.metadata or {})
                metadata["lm_due_surface"] = annotation
                front.append(replace(existing, metadata=metadata))
            else:
                metadata = dict(doc.metadata or {})
                metadata["lm_due_surface"] = annotation
                front.append(
                    MemoryHit(
                        memory_id=int(doc.memory_id),
                        text=doc.text,
                        score=None,
                        space_id=doc.space_id,
                        created_at=doc.created_at,
                        importance=doc.importance,
                        route=None,
                        doc_id=doc.doc_id,
                        metadata=metadata,
                    )
                )
        front_ids = {hit.memory_id for hit in front}
        merged = front + [hit for hit in hits if hit.memory_id not in front_ids]
        return merged[: spec.k]

    def _rrf_k(self) -> int:
        """The RRF constant already configured for the hybrid retriever.

        Reusing it (upstream default 60) keeps multi-route fusion on the
        same tuning as hybrid's internal bm25+vector fusion instead of
        introducing a second, independently tuned constant.
        """
        configured = getattr(
            getattr(self.hybrid_retriever, "rrf_fusion", None), "k", None
        )
        if isinstance(configured, int) and not isinstance(configured, bool):
            if configured > 0:
                return configured
        return RRFFusion().k

    def _fuse_routes(
        self, contributing: list[tuple[str, list[MemoryHit]]]
    ) -> list[MemoryHit]:
        """Reciprocal-rank fusion of per-route candidate lists.

        Score is ``sum(1 / (rrf_k + rank))`` over the routes that returned
        the memory, rank 1-based within each route - the same formula as
        ``RRFFusion.fuse``.  A memory returned by several routes is merged
        into one hit and boosted by every contribution.  Ties break by best
        single-route rank, then route execution order, then memory_id, so
        the result is deterministic.  The merged hit keeps the first
        contributing route as its ``route`` label (the frozen port type only
        allows single-route names) and records every contributing route,
        rank and original score in metadata.
        """
        rrf_k = self._rrf_k()
        # memory_id -> [rrf score, best rank, first route index, base hit,
        #               {route: rank}, {route: original score}]
        merged: dict[int, list[Any]] = {}
        for route_index, (route, hits_) in enumerate(contributing):
            seen_in_route: set[int] = set()
            rank = 0
            for hit in hits_:
                if hit.memory_id in seen_in_route:
                    continue  # within-route duplicate: first (best) wins
                seen_in_route.add(hit.memory_id)
                rank += 1
                entry = merged.get(hit.memory_id)
                if entry is None:
                    entry = [0.0, rank, route_index, hit, {}, {}]
                    merged[hit.memory_id] = entry
                entry[0] += 1.0 / (rrf_k + rank)
                entry[1] = min(entry[1], rank)
                entry[4][route] = rank
                entry[5][route] = hit.score

        ordered = sorted(
            merged.items(),
            key=lambda item: (-item[1][0], item[1][1], item[1][2], item[0]),
        )
        fused: list[MemoryHit] = []
        for _memory_id, (score, _best, _first, base, ranks, scores) in ordered:
            metadata = dict(base.metadata or {})
            metadata["fusion_routes"] = list(ranks)
            metadata["fusion_ranks"] = dict(ranks)
            metadata["fusion_route_scores"] = dict(scores)
            fused.append(replace(base, score=score, metadata=metadata))
        return fused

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

    async def stats(
        self,
        ctx: RequestContext | None = None,
        *,
        space_ids: Sequence[str] | None = None,
    ) -> MemoryStats:
        """Counts for health/diagnostics, scoped by grant (A9).

        ``ctx=None`` is the trusted local admin path (whole store).  With
        a ctx every count is restricted to readable spaces (``space_ids``
        narrows further, each id checked); no readable space -> zeroes.
        """
        spaces: tuple[str, ...] | None
        if ctx is None:
            spaces = tuple(space_ids) if space_ids is not None else None
        else:
            spaces = ctx.resolve_read_spaces(space_ids)
        if spaces is not None and len(spaces) == 0:
            return MemoryStats(vector_enabled=self.vector_enabled)
        active = await self.store.count(
            DocumentQuery(space_ids=spaces, statuses=("active",))
        )
        archived = await self.store.count(
            DocumentQuery(space_ids=spaces, statuses=("archived",))
        )
        superseded = await self.store.count(
            DocumentQuery(space_ids=spaces, statuses=("superseded",))
        )
        deleted = await self.store.count(
            DocumentQuery(space_ids=spaces, statuses=("deleted",))
        )
        total = active + archived + superseded + deleted
        vector_enabled = self.vector_enabled
        vector_count = 0
        vector_generation = None
        if vector_enabled and self.vector_index is not None:
            try:
                if spaces is None:
                    stats = await self.vector_index.stats()
                else:
                    allowed = set(
                        await self.store.list_document_ids(
                            space_ids=spaces,
                            statuses=("active", "archived", "superseded", "deleted"),
                        )
                    )
                    try:
                        stats = await self.vector_index.stats(allowed_ids=allowed)
                    except TypeError:
                        # Foreign index without A9 support: never leak the
                        # global count to a scoped caller.
                        stats = None
                if stats is not None:
                    vector_count = int(getattr(stats, "count", 0) or 0)
                meta = self.vector_index.metadata()
                if inspect.isawaitable(meta):
                    meta = await meta
                vector_generation = getattr(meta, "generation", None)
            except Exception:
                logger.warning("[Search] 向量统计读取失败", exc_info=True)
        atoms_total = 0
        graph_nodes = 0
        graph_entries = 0
        try:
            atoms_total = await self.store.count_atoms(space_ids=spaces)
            graph_counts = await self.store.graph_stats(space_ids=spaces)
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
        now: float | None = None,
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
        return await self.search.search(ctx, spec, now=now)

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
