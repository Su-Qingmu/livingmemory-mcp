"""Editable dashboard for the standalone memory service (P2).

Server-rendered page + JSON API, stdlib only (no frontend framework:
the page is plain HTML forms + one inline SVG for the graph view, so
there is no JS bundle to build, audit or keep in sync; the trade-off
is full-page reloads instead of SPA interactions).

Modes (简易/极客双模式, same vocabulary as setup/settings):

* ``simple`` (default): search, create, edit text, delete/archive with
  confirmation, graph summary.  Only common fields are shown.
* ``geek``: everything simple has, plus health/stats tables, route/k
  recall diagnostics, importance/topics/status editing, batch
  archive/delete, full graph node/edge tables, cross-domain audit.
  Mode is a display preference, **not** an authorization boundary:
  dangerous operations need confirmation + server-side validation in
  both modes, and grant checks apply identically.

Authorization (grant/namespace isolation):

* ``identity_provider`` (wired by ``mcp_server.build_http_app`` to the
  AuthMiddleware-resolved identity): reads require ``can_read`` and
  writes require ``can_write`` on the *requested* namespace, checked
  here and again inside the engine (``ctx.check_write`` on the
  memory's own space), so a forged namespace/id pair cannot edit
  another space's memory.
* Without an identity provider, ``authorize`` (read) / ``authorize_write``
  hooks decide; with neither, reads keep the legacy trusted-operator
  behaviour but **writes are denied by default**.
* There is still no authentication in this module: whoever mounts it
  must put it behind the token / reverse-proxy gate (see
  ``mcp_server.build_http_app``).  Bearer-token auth is not cookie
  auth, so classic CSRF does not apply; the two-step confirmation for
  delete/archive/batch is a misclick guard, enforced server-side.

Routes, relative to the mount point: ``/`` (HTML), ``/health``,
``/api/stats``, ``/api/memories``, ``/api/memory``, ``/api/recall``,
``/api/graph``, ``/api/cross-audit`` (GET JSON);
``POST /api/memories`` (create), ``POST /api/memories/update``,
``POST /api/memories/delete``, ``POST /api/memories/archive`` (JSON);
``POST /memories``, ``/memories/update``, ``/memories/delete``,
``/memories/archive`` (form-encoded, 303 redirect back to the page).
Delete/archive (single or batch) require ``confirm`` to equal
``DELETE:<id,...>`` / ``ARCHIVE:<id,...>`` exactly; the HTML flow
renders a confirmation page first.  Other methods are 405.

All user-controlled values are escaped with :func:`html.escape`.

License: AGPL-3.0.  Source code (AGPL section 13):
https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import html
import json
import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlencode

from livingmemory.brand import FAVICON_LINK, logo_img
from livingmemory.engine.service import MemoryService
from livingmemory.ports.context import AgentIdentity, RequestContext, SpaceGrant
from livingmemory.ports.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
)
from livingmemory.ports.types import MemoryPatch, MemoryWrite, SearchSpec

SOURCE_URL = "https://github.com/Su-Qingmu/livingmemory-mcp"
DEFAULT_NAMESPACE = "default"
MODES = ("simple", "geek")
_ROUTES = ("hybrid", "bm25", "vector", "graph")
_MAX_NAMESPACE_LEN = 256
_MAX_QUERY_LEN = 500
_MAX_TEXT_LEN = 20000
_MAX_TOPICS = 20
_MAX_TOPIC_LEN = 100
_MAX_BATCH = 50
_MAX_BODY_BYTES = 256 * 1024
# Geek-only update fields; simple mode rejects them instead of silently
# applying a field the UI never showed (mode is display, not authz, but
# the server still validates what it accepts per mode).
_GEEK_FIELDS = ("importance", "topics", "status", "confidence")

_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    (
        "content-security-policy",
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    ),
    ("x-content-type-options", "nosniff"),
    ("referrer-policy", "no-referrer"),
    ("cache-control", "no-store"),
)


@dataclass(frozen=True)
class DashboardResponse:
    """Transport-free response returned by :meth:`DashboardApp.handle`."""

    status: int
    body: bytes
    content_type: str = "text/html; charset=utf-8"
    headers: tuple[tuple[str, str], ...] = field(default_factory=tuple)


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _fmt_time(value: Any) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return ""
    try:
        return datetime.fromtimestamp(value, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OverflowError, OSError, ValueError):
        return ""


def _fmt_score(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:.4f}"
    return ""


def _hit_dict(hit: Any) -> dict[str, Any]:
    # Metadata is intentionally not exposed in list/recall payloads:
    # it may carry caller-private fields.  The geek detail endpoint
    # exposes a whitelisted subset instead (see _detail_payload).
    return {
        "id": hit.memory_id,
        "text": hit.text,
        "score": hit.score,
        "namespace": hit.space_id,
        "route": hit.route,
        "created_at": hit.created_at,
        "importance": hit.importance,
    }


class _BadRequest(ValueError):
    """Invalid parameter; rendered as HTTP 400."""


class _Forbidden(Exception):
    """Namespace rejected by grant/authorize checks; HTTP 403."""


class _NotFound(Exception):
    """Memory missing or outside the caller's grants; HTTP 404."""


def _param(params: dict[str, list[str]], name: str, default: str = "") -> str:
    values = params.get(name)
    return values[0] if values else default


def _int_param(
    params: dict[str, list[str]], name: str, default: int, lo: int, hi: int
) -> int:
    raw = _param(params, name, "")
    if raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise _BadRequest(f"{name} must be an integer") from None
    if not lo <= value <= hi:
        raise _BadRequest(f"{name} must be within [{lo}, {hi}]")
    return value


def _confirm_token(action: str, ids: list[int]) -> str:
    return f"{action}:" + ",".join(str(i) for i in ids)


class DashboardApp:
    """ASGI app + framework-free handler for the editable dashboard."""

    def __init__(
        self,
        service: MemoryService,
        *,
        default_namespace: str = DEFAULT_NAMESPACE,
        mount_path: str = "/dashboard",
        authorize: Callable[[str], bool] | None = None,
        authorize_write: Callable[[str], bool] | None = None,
        identity_provider: Callable[[], AgentIdentity | None] | None = None,
        db_path: str | None = None,
        default_mode: str = "simple",
    ) -> None:
        self.service = service
        self.db_path = db_path
        self.default_namespace = default_namespace
        self.mount_path = "/" + mount_path.strip("/") if mount_path.strip("/") else ""
        self.authorize = authorize
        self.authorize_write = authorize_write
        self.identity_provider = identity_provider
        self.default_mode = default_mode if default_mode in MODES else "simple"

    # -- authorization ------------------------------------------------------
    def _mode(self, params: dict[str, list[str]]) -> str:
        mode = _param(params, "mode", self.default_mode)
        if mode not in MODES:
            raise _BadRequest(f"mode must be one of {', '.join(MODES)}")
        return mode

    @staticmethod
    def _check_namespace_name(namespace: str) -> str:
        namespace = namespace.strip()
        if not namespace:
            raise _BadRequest("namespace must be non-empty")
        if len(namespace) > _MAX_NAMESPACE_LEN:
            raise _BadRequest(f"namespace longer than {_MAX_NAMESPACE_LEN} chars")
        return namespace

    def _namespace(self, params: dict[str, list[str]]) -> str:
        return self._check_namespace_name(
            _param(params, "namespace", self.default_namespace)
        )

    def _ctx(self, namespace: str, *, write: bool) -> RequestContext:
        """Grant-checked context for exactly ``namespace``.

        With an identity provider the caller's real grants decide
        (read and write separately).  Without one, the authorize hooks
        decide; no write hook means writes are denied, never assumed.
        """
        if self.identity_provider is not None:
            identity = self.identity_provider()
            if identity is None:
                raise _Forbidden("authentication required")
            grant = identity.grant_for(namespace)
            allowed = bool(grant and (grant.can_write if write else grant.can_read))
            if not allowed:
                need = "write" if write else "read"
                raise _Forbidden(f"no {need} grant for namespace {namespace!r}")
            return RequestContext(identity=identity, request_id=uuid.uuid4().hex)
        if write:
            if self.authorize_write is None or not self.authorize_write(namespace):
                raise _Forbidden(
                    f"namespace {namespace!r} is not writable via dashboard"
                )
        elif self.authorize is not None and not self.authorize(namespace):
            raise _Forbidden(f"namespace {namespace!r} is not readable")
        identity = AgentIdentity(
            agent_id="dashboard",
            token_id="dashboard",
            grants=(SpaceGrant(namespace, can_read=True, can_write=write),),
            default_space_id=namespace,
        )
        return RequestContext(identity=identity, request_id=uuid.uuid4().hex)

    def _can_write(self, namespace: str) -> bool:
        try:
            self._ctx(namespace, write=True)
        except _Forbidden:
            return False
        return True

    # -- read payloads --------------------------------------------------------
    async def _stats_payload(self, namespace: str) -> dict[str, Any]:
        ctx = self._ctx(namespace, write=False)
        stats = await self.service.search.stats(ctx, space_ids=(namespace,))
        graph_edges: int | None = None
        graph_stats = getattr(self.service.store, "graph_stats", None)
        if graph_stats is not None:
            try:
                counts = await graph_stats(space_ids=(namespace,))
                graph_edges = int(counts.get("graph_edges", 0))
            except Exception:
                graph_edges = None
        return {
            "namespace": namespace,
            "scope": "namespace",
            "documents_total": stats.documents_total,
            "documents_active": stats.documents_active,
            "documents_archived": stats.documents_archived,
            "documents_superseded": stats.documents_superseded,
            "atoms_total": stats.atoms_total,
            "graph_nodes": stats.graph_nodes,
            "graph_edges": graph_edges,
            "graph_entries": stats.graph_entries,
            "vector_enabled": stats.vector_enabled,
            "vector_count": stats.vector_count,
            "vector_generation": stats.vector_generation,
        }

    async def _memories_payload(self, params: dict[str, list[str]]) -> dict[str, Any]:
        namespace = self._namespace(params)
        limit = _int_param(params, "limit", 20, 1, 100)
        cursor = _param(params, "cursor", "") or None
        page = await self.service.search.list(
            self._ctx(namespace, write=False),
            space_ids=(namespace,),
            limit=limit,
            cursor=cursor,
        )
        return {
            "namespace": namespace,
            "items": [_hit_dict(item) for item in page.items],
            "next_cursor": page.next_cursor,
            "can_write": self._can_write(namespace),
        }

    async def _detail_payload(self, params: dict[str, list[str]]) -> dict[str, Any]:
        namespace = self._namespace(params)
        mode = self._mode(params)
        memory_id = _int_param(params, "id", 0, 1, 2**63 - 1)
        if not memory_id:
            raise _BadRequest("id is required")
        try:
            detail = await self.service.search.get(
                self._ctx(namespace, write=False), memory_id
            )
        except NotFoundError:
            raise _NotFound(f"memory {memory_id} not found") from None
        if detail.space_id != namespace:
            # Grant check passed for the requested namespace, but the
            # memory lives elsewhere: do not leak its existence/content.
            raise _NotFound(f"memory {memory_id} not found")
        payload: dict[str, Any] = {
            "id": detail.memory_id,
            "text": detail.text,
            "namespace": detail.space_id,
            "status": detail.status,
            "importance": detail.importance,
            "created_at": detail.created_at,
            "updated_at": detail.updated_at,
            "can_write": self._can_write(namespace),
        }
        if mode == "geek":
            meta = detail.metadata or {}
            payload["topics"] = list(meta.get("topics") or [])
            payload["confidence"] = detail.confidence
            payload["metadata"] = {
                key: meta[key]
                for key in (
                    "lm_domain",
                    "lm_sensitivity",
                    "lm_kind",
                    "lm_title",
                    "lm_summary",
                    "lm_status",
                    "status",
                )
                if key in meta
            }
        return payload

    async def _recall_payload(self, params: dict[str, list[str]]) -> dict[str, Any]:
        namespace = self._namespace(params)
        query = _param(params, "q", "").strip()
        if not query:
            raise _BadRequest("q must be a non-empty query")
        if len(query) > _MAX_QUERY_LEN:
            raise _BadRequest(f"q longer than {_MAX_QUERY_LEN} chars")
        k = _int_param(params, "k", 5, 1, 20)
        route = _param(params, "route", "hybrid")
        if route not in _ROUTES:
            raise _BadRequest(f"route must be one of {', '.join(_ROUTES)}")
        spec = SearchSpec(
            query=query,
            k=k,
            space_ids=(namespace,),
            routes=(route,),  # type: ignore[arg-type]
            track_access=False,  # diagnostic view must not write
        )
        result = await self.service.search.search(
            self._ctx(namespace, write=False), spec
        )
        return {
            "namespace": namespace,
            "query": query,
            "route": route,
            "hits": [_hit_dict(hit) for hit in result.hits],
            "route_stats": result.route_stats,
            "degraded": result.degraded,
            "vector_status": result.vector_status,
        }

    async def _graph_payload(self, params: dict[str, list[str]]) -> dict[str, Any]:
        namespace = self._namespace(params)
        self._ctx(namespace, write=False)  # grant check before any graph read
        limit = _int_param(params, "limit", 60, 1, 200)
        snapshot = getattr(self.service.store, "graph_snapshot", None)
        if snapshot is None:
            return {"namespace": namespace, "nodes": [], "edges": []}
        data = await snapshot(space_ids=(namespace,), limit=limit)
        return {"namespace": namespace, **data}

    # -- write payloads -------------------------------------------------------
    @staticmethod
    def _validate_text(value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            raise _BadRequest("text must be a non-empty string")
        if len(value) > _MAX_TEXT_LEN:
            raise _BadRequest(f"text longer than {_MAX_TEXT_LEN} chars")
        return value

    @staticmethod
    def _validate_importance(value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise _BadRequest("importance must be a number") from None
        value = float(value)
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise _BadRequest("importance must be within [0, 1]")
        return value

    @staticmethod
    def _validate_topics(value: Any) -> tuple[str, ...]:
        if isinstance(value, str):
            items = [part.strip() for part in value.replace("，", ",").split(",")]
            items = [item for item in items if item]
        elif isinstance(value, list):
            items = value
        else:
            raise _BadRequest("topics must be a list or comma-separated string")
        if len(items) > _MAX_TOPICS:
            raise _BadRequest(f"topics limited to {_MAX_TOPICS}")
        topics: list[str] = []
        for item in items:
            if not isinstance(item, str) or not item.strip():
                raise _BadRequest("each topic must be a non-empty string")
            if len(item) > _MAX_TOPIC_LEN:
                raise _BadRequest(f"topic longer than {_MAX_TOPIC_LEN} chars")
            topics.append(item.strip())
        return tuple(topics)

    @staticmethod
    def _validate_ids(value: Any) -> list[int]:
        if isinstance(value, (int, str)):
            value = [value]
        if not isinstance(value, list) or not value:
            raise _BadRequest("ids must be a non-empty list")
        if len(value) > _MAX_BATCH:
            raise _BadRequest(f"batch limited to {_MAX_BATCH} memories")
        ids: list[int] = []
        for item in value:
            if isinstance(item, bool):
                raise _BadRequest("ids must be positive integers")
            try:
                memory_id = int(item)
            except (TypeError, ValueError):
                raise _BadRequest("ids must be positive integers") from None
            if memory_id <= 0 or str(item).strip() != str(memory_id):
                raise _BadRequest("ids must be positive integers")
            if memory_id not in ids:
                ids.append(memory_id)
        return ids

    async def _create_payload(self, data: dict[str, Any]) -> dict[str, Any]:
        namespace = self._check_namespace_name(
            str(data.get("namespace") or self.default_namespace)
        )
        mode = str(data.get("mode") or self.default_mode)
        if mode not in MODES:
            raise _BadRequest(f"mode must be one of {', '.join(MODES)}")
        text = self._validate_text(data.get("text"))
        importance = None
        topics: tuple[str, ...] = ()
        if mode == "simple":
            for name in _GEEK_FIELDS:
                if data.get(name) not in (None, ""):
                    raise _BadRequest(f"{name} is a geek-mode field")
        else:
            if data.get("importance") not in (None, ""):
                importance = self._validate_importance(data["importance"])
            if data.get("topics") not in (None, ""):
                topics = self._validate_topics(data["topics"])
        ctx = self._ctx(namespace, write=True)
        result = await self.service.writer.write(
            ctx,
            MemoryWrite(
                text=text,
                space_id=namespace,
                importance=importance,
                topics=topics,
            ),
        )
        return {
            "id": result.memory_id,
            "action": result.action,
            "namespace": namespace,
            "graph_entries": result.graph_entries,
            "vector_indexed": result.vector_indexed,
        }

    async def _update_payload(self, data: dict[str, Any]) -> dict[str, Any]:
        namespace = self._check_namespace_name(
            str(data.get("namespace") or self.default_namespace)
        )
        mode = str(data.get("mode") or self.default_mode)
        if mode not in MODES:
            raise _BadRequest(f"mode must be one of {', '.join(MODES)}")
        ids = self._validate_ids(data.get("id"))
        if len(ids) != 1:
            raise _BadRequest("update takes exactly one id")
        memory_id = ids[0]
        if mode == "simple":
            for name in _GEEK_FIELDS:
                if data.get(name) not in (None, ""):
                    raise _BadRequest(f"{name} is a geek-mode field")
        patch_kwargs: dict[str, Any] = {}
        if data.get("text") is not None:
            patch_kwargs["text"] = self._validate_text(data["text"])
        if mode == "geek":
            if data.get("importance") not in (None, ""):
                patch_kwargs["importance"] = self._validate_importance(
                    data["importance"]
                )
            if data.get("topics") is not None:
                patch_kwargs["topics"] = self._validate_topics(data["topics"])
            if data.get("confidence") not in (None, ""):
                patch_kwargs["confidence"] = self._validate_importance(
                    data["confidence"]
                )
            status = data.get("status")
            if status not in (None, ""):
                if status not in ("active", "archived"):
                    raise _BadRequest(
                        "status must be active or archived "
                        "(use delete/archive endpoints for removal)"
                    )
                # Status change is a dangerous operation: same explicit
                # confirmation discipline as archive/delete.
                expected = _confirm_token("STATUS", [memory_id])
                if str(data.get("confirm") or "") != expected:
                    raise _BadRequest(f"status change requires confirm={expected!r}")
                patch_kwargs["status"] = status
        if not patch_kwargs:
            raise _BadRequest("nothing to update")
        ctx = self._ctx(namespace, write=True)
        # Existence/space check first so cross-space ids 404 instead of
        # leaking through engine error differences; the engine repeats
        # the write-grant check on the memory's own space regardless.
        await self._detail_payload(
            {"namespace": [namespace], "id": [str(memory_id)], "mode": [mode]}
        )
        try:
            result = await self.service.writer.update(
                ctx, memory_id, MemoryPatch(**patch_kwargs)
            )
        except NotFoundError:
            raise _NotFound(f"memory {memory_id} not found") from None
        except PermissionDeniedError as exc:
            raise _Forbidden(str(exc)) from None
        except (InvalidRequestError, ConflictError) as exc:
            raise _BadRequest(str(exc)) from None
        return {
            "id": result.memory_id,
            "action": result.action,
            "namespace": namespace,
            "graph_entries": result.graph_entries,
            "vector_indexed": result.vector_indexed,
        }

    async def _remove_payload(
        self, data: dict[str, Any], *, action: str
    ) -> dict[str, Any]:
        """action: DELETE (forget) or ARCHIVE; confirmation is mandatory."""
        namespace = self._check_namespace_name(
            str(data.get("namespace") or self.default_namespace)
        )
        raw_ids = data.get("ids", data.get("id"))
        if isinstance(raw_ids, str) and "," in raw_ids:
            raw_ids = [part.strip() for part in raw_ids.split(",") if part.strip()]
        ids = self._validate_ids(raw_ids)
        expected = _confirm_token(action, ids)
        if str(data.get("confirm") or "") != expected:
            raise _BadRequest(
                f"{action.lower()} requires confirm={expected!r} "
                "(two-step confirmation; nothing was changed)"
            )
        if len(ids) > 1 and str(data.get("confirm_count") or "") != str(len(ids)):
            raise _BadRequest(
                f"batch {action.lower()} also requires confirm_count={len(ids)}"
            )
        ctx = self._ctx(namespace, write=True)
        # Every id must belong to this namespace before anything is
        # touched, so a batch cannot partially apply across spaces.
        for memory_id in ids:
            await self._detail_payload(
                {"namespace": [namespace], "id": [str(memory_id)]}
            )
        try:
            if action == "DELETE":
                changed = await self.service.writer.forget(ctx, ids)
            else:
                changed = await self.service.writer.archive(ctx, ids)
        except PermissionDeniedError as exc:
            raise _Forbidden(str(exc)) from None
        return {
            "namespace": namespace,
            "ids": ids,
            "changed": changed,
            "action": action.lower(),
        }

    # -- HTML -----------------------------------------------------------------
    @staticmethod
    def _graph_svg(graph: dict[str, Any], *, max_nodes: int = 30) -> str:
        nodes = list(graph.get("nodes") or [])[:max_nodes]
        if not nodes:
            return "<p>（暂无图谱节点）</p>"
        visible = {node["id"] for node in nodes}
        edges = [
            edge
            for edge in (graph.get("edges") or [])
            if edge["source"] in visible and edge["target"] in visible
        ]
        size, center, radius = 520, 260, 200
        positions: dict[int, tuple[float, float]] = {}
        for index, node in enumerate(nodes):
            angle = 2 * math.pi * index / max(1, len(nodes))
            positions[node["id"]] = (
                center + radius * math.cos(angle),
                center + radius * math.sin(angle),
            )
        parts = [
            f"<svg width='{size}' height='{size}' viewBox='0 0 {size} {size}' "
            "role='img' aria-label='记忆图谱'>"
        ]
        for edge in edges:
            x1, y1 = positions[edge["source"]]
            x2, y2 = positions[edge["target"]]
            parts.append(
                f"<line x1='{x1:.1f}' y1='{y1:.1f}' x2='{x2:.1f}' y2='{y2:.1f}' "
                "stroke='#999' stroke-width='1'/>"
            )
        for node in nodes:
            x, y = positions[node["id"]]
            label = str(node.get("label") or "")[:12]
            parts.append(
                f"<circle cx='{x:.1f}' cy='{y:.1f}' r='7' fill='#4a7'/>"
                f"<text x='{x + 9:.1f}' y='{y + 4:.1f}' font-size='11'>"
                f"{_esc(label)}</text>"
            )
        parts.append("</svg>")
        return "".join(parts)

    async def _render_page(self, params: dict[str, list[str]]) -> str:
        namespace = self._namespace(params)
        mode = self._mode(params)
        geek = mode == "geek"
        limit = _int_param(params, "limit", 20, 1, 100)
        query = _param(params, "q", "").strip()
        if len(query) > _MAX_QUERY_LEN:
            raise _BadRequest(f"q longer than {_MAX_QUERY_LEN} chars")
        k = _int_param(params, "k", 5, 1, 20)
        route = _param(params, "route", "hybrid")
        if route not in _ROUTES:
            raise _BadRequest(f"route must be one of {', '.join(_ROUTES)}")
        can_write = self._can_write(namespace)

        health = await self.service.health()
        stats = await self._stats_payload(namespace)
        memories = await self._memories_payload(params)
        graph = await self._graph_payload(
            {"namespace": [namespace], "limit": ["60" if geek else "30"]}
        )
        recall = await self._recall_payload(params) if query else None

        def table(rows: list[tuple[str, Any]]) -> str:
            cells = "".join(
                f"<tr><th>{_esc(name)}</th><td>{_esc(value)}</td></tr>"
                for name, value in rows
            )
            return f"<table>{cells}</table>"

        def hit_meta(hit: dict[str, Any], show_route: bool) -> str:
            meta = [f"#{_esc(hit['id'])}", _esc(hit["namespace"])]
            if show_route:
                meta.append(f"route={_esc(hit['route'])}")
                score = _fmt_score(hit["score"])
                if score:
                    meta.append(f"score={score}")
            if geek and hit.get("importance") is not None:
                meta.append(f"importance={_esc(hit['importance'])}")
            when = _fmt_time(hit["created_at"])
            if when:
                meta.append(when)
            return " · ".join(meta)

        def memory_item(hit: dict[str, Any]) -> str:
            parts = [
                "<li><div class='meta'>",
                hit_meta(hit, show_route=False),
                f"</div><div>{_esc(hit['text'])}</div>",
            ]
            if can_write:
                hidden = (
                    f"<input type='hidden' name='namespace' value='{_esc(namespace)}'>"
                    f"<input type='hidden' name='mode' value='{_esc(mode)}'>"
                    f"<input type='hidden' name='id' value='{_esc(hit['id'])}'>"
                )
                parts.append(
                    "<form method='post' action='memories/update'>"
                    + hidden
                    + "<label>编辑 <textarea name='text' rows='2' cols='60'>"
                    + _esc(hit["text"])
                    + "</textarea></label>"
                )
                if geek:
                    parts.append(
                        "<label>importance <input name='importance' "
                        f"value='{_esc(hit.get('importance') if hit.get('importance') is not None else '')}'></label>"
                        "<label>topics（逗号分隔） <input name='topics' value=''></label>"
                        "<label>status <select name='status'>"
                        "<option value=''>不变</option>"
                        "<option value='active'>active</option>"
                        "<option value='archived'>archived</option></select></label>"
                        "<label>status 确认（改 status 时填 "
                        f"STATUS:{_esc(hit['id'])}） "
                        "<input name='confirm' value=''></label>"
                    )
                parts.append("<button type='submit'>保存</button></form>")
                for action, label in (("archive", "归档"), ("delete", "删除")):
                    parts.append(
                        f"<form method='post' action='memories/{action}'>"
                        + hidden
                        + f"<button type='submit'>{label}…</button></form>"
                    )
                if geek:
                    parts.append(
                        f"<label><input type='checkbox' name='ids' "
                        f"value='{_esc(hit['id'])}' form='batch-form'> "
                        "加入批量</label>"
                    )
            parts.append("</li>")
            return "".join(parts)

        mode_links = " · ".join(
            f"<a href='?{_esc(urlencode({'namespace': namespace, 'mode': name}))}'>"
            f"{'简易模式' if name == 'simple' else '极客模式'}</a>"
            + ("（当前）" if name == mode else "")
            for name in MODES
        )
        route_options = "".join(
            f"<option value='{_esc(name)}'"
            + (" selected" if name == route else "")
            + f">{_esc(name)}</option>"
            for name in _ROUTES
        )
        next_link = ""
        if memories["next_cursor"]:
            qs = urlencode(
                {
                    "namespace": namespace,
                    "mode": mode,
                    "limit": limit,
                    "cursor": memories["next_cursor"],
                }
            )
            next_link = f"<p><a href='?{_esc(qs)}'>下一页 →</a></p>"

        recall_section = ""
        if recall is not None:
            items = "".join(
                "<li><div class='meta'>"
                + hit_meta(hit, show_route=True)
                + f"</div><div>{_esc(hit['text'])}</div></li>"
                for hit in recall["hits"]
            )
            recall_section = "<h2>搜索结果</h2>" + (
                f"<ol>{items}</ol>" if items else "<p>（无）</p>"
            )
            if geek:
                route_stats = ", ".join(
                    f"{_esc(name)}={_esc(count)}"
                    for name, count in sorted(recall["route_stats"].items())
                )
                recall_section += (
                    f"<p>route={_esc(recall['route'])} "
                    f"degraded={_esc(recall['degraded'])} "
                    f"vector_status={_esc(recall['vector_status'])}<br>"
                    f"route_stats: {route_stats}</p>"
                )

        create_section = ""
        if can_write:
            geek_fields = ""
            if geek:
                geek_fields = (
                    "<label>importance（0-1） <input name='importance'></label>"
                    "<label>topics（逗号分隔） <input name='topics'></label>"
                )
            create_section = (
                "<h2>新增记忆</h2>"
                "<form method='post' action='memories'>"
                f"<input type='hidden' name='namespace' value='{_esc(namespace)}'>"
                f"<input type='hidden' name='mode' value='{_esc(mode)}'>"
                "<label>内容 <textarea name='text' rows='3' cols='60' "
                "required></textarea></label>"
                + geek_fields
                + "<button type='submit'>保存记忆</button></form>"
            )
        else:
            create_section = "<p>当前身份对该 namespace 无写权限，页面只读。</p>"

        batch_section = ""
        if geek and can_write:
            batch_section = (
                "<h2>批量操作（极客）</h2>"
                "<form id='batch-form' method='post' action='memories/archive'>"
                f"<input type='hidden' name='namespace' value='{_esc(namespace)}'>"
                f"<input type='hidden' name='mode' value='{_esc(mode)}'>"
                "<p>勾选上方记忆后选择操作，下一步会要求二次确认。</p>"
                "<button type='submit' formaction='memories/archive'>"
                "批量归档…</button> "
                "<button type='submit' formaction='memories/delete'>"
                "批量删除…</button></form>"
            )

        graph_section = (
            "<h2>图谱视图</h2>"
            f"<p>节点 {_esc(len(graph['nodes']))} · 边 {_esc(len(graph['edges']))}"
            f"（namespace={_esc(namespace)}）</p>" + self._graph_svg(graph)
        )
        if geek:
            node_rows = "".join(
                f"<tr><td>{_esc(n['id'])}</td><td>{_esc(n['type'])}</td>"
                f"<td>{_esc(n['label'])}</td><td>{_esc(n['degree'])}</td></tr>"
                for n in graph["nodes"]
            )
            edge_rows = "".join(
                f"<tr><td>{_esc(e['source'])}</td><td>{_esc(e['relation'])}</td>"
                f"<td>{_esc(e['target'])}</td><td>{_esc(e['weight'])}</td></tr>"
                for e in graph["edges"]
            )
            graph_section += (
                "<h3>节点</h3><table><tr><th>id</th><th>type</th>"
                f"<th>label</th><th>degree</th></tr>{node_rows}</table>"
                "<h3>边</h3><table><tr><th>source</th><th>relation</th>"
                f"<th>target</th><th>weight</th></tr>{edge_rows}</table>"
                f"<p><a href='api/graph?{_esc(urlencode({'namespace': namespace}))}'>"
                "图谱 JSON</a> · "
                "<a href='api/cross-audit'>跨域审计 JSON</a></p>"
            )

        detail_section = ""
        if geek:
            storage = health.get("storage") or {}
            health_rows = [
                ("ok", health.get("ok")),
                ("initialized", health.get("initialized")),
                ("vector", health.get("vector")),
                ("graph_vector", health.get("graph_vector")),
                ("embedding_model", health.get("embedding_model")),
                ("degraded", health.get("degraded")),
                ("journal_mode", storage.get("journal_mode")),
                ("schema_version", storage.get("schema_version")),
                ("fts_rows", storage.get("fts_rows")),
                ("integrity", storage.get("integrity")),
            ]
            edges = stats["graph_edges"]
            stat_rows = [
                ("documents_total", stats["documents_total"]),
                ("documents_active", stats["documents_active"]),
                ("documents_archived", stats["documents_archived"]),
                ("documents_superseded", stats["documents_superseded"]),
                ("atoms_total", stats["atoms_total"]),
                ("graph_nodes", stats["graph_nodes"]),
                ("graph_edges", "n/a" if edges is None else edges),
                ("graph_entries", stats["graph_entries"]),
                ("vector_enabled", stats["vector_enabled"]),
                ("vector_count", stats["vector_count"]),
            ]
            detail_section = (
                "<h2>Health</h2>"
                + table(health_rows)
                + f"<h2>统计（namespace={_esc(namespace)}，按 grant 收口）</h2>"
                + table(stat_rows)
            )
        else:
            detail_section = (
                f"<p>共 {_esc(stats['documents_active'])} 条生效记忆 · "
                f"图谱节点 {_esc(stats['graph_nodes'])} · "
                f"向量 {'已启用' if stats['vector_enabled'] else '未启用（BM25）'} · "
                f"服务 {'正常' if health.get('ok') else '异常'}</p>"
            )

        search_controls = (
            f"<label>namespace <input name='namespace' value='{_esc(namespace)}'></label>"
            f"<input type='hidden' name='mode' value='{_esc(mode)}'>"
            f"<label>搜索 <input name='q' value='{_esc(query)}'></label>"
        )
        if geek:
            search_controls += (
                f"<label>limit <input name='limit' type='number' min='1' "
                f"max='100' value='{_esc(limit)}'></label>"
                f"<label>k <input name='k' type='number' min='1' max='20' "
                f"value='{_esc(k)}'></label>"
                f"<label>route <select name='route'>{route_options}</select></label>"
            )

        items_html = "".join(memory_item(item) for item in memories["items"])
        return (
            "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>LivingMemory Dashboard</title>"
            + FAVICON_LINK
            + "<style>body{font-family:system-ui,sans-serif;margin:2rem auto;"
            "max-width:56rem;padding:0 1rem;line-height:1.5}"
            "table{border-collapse:collapse}th,td{border:1px solid #ccc;"
            "padding:.25rem .75rem;text-align:left}"
            ".meta{color:#666;font-size:.85em}li{margin:.5rem 0}"
            "input,select,textarea{margin:.25rem}label{display:block}"
            ".danger{color:#b00020;font-weight:600}</style></head><body>"
            "<h1>" + logo_img() + "LivingMemory Dashboard</h1>"
            f"<p>namespace=<code>{_esc(namespace)}</code> · {mode_links} · "
            f"{'可编辑' if can_write else '只读'}。"
            f"源码（AGPL-3.0）：<a href='{_esc(SOURCE_URL)}'>"
            f"{_esc(SOURCE_URL)}</a></p>"
            "<form method='get' action=''>"
            + search_controls
            + "<button type='submit'>查看</button></form>"
            + recall_section
            + create_section
            + detail_section
            + f"<h2>记忆列表（namespace={_esc(namespace)}）</h2>"
            + (f"<ol>{items_html}</ol>" if items_html else "<p>（无）</p>")
            + next_link
            + batch_section
            + graph_section
            + "</body></html>"
        )

    def _render_confirm(
        self,
        *,
        namespace: str,
        mode: str,
        action: str,
        ids: list[int],
        previews: list[str],
    ) -> str:
        verb = "删除" if action == "DELETE" else "归档"
        token = _confirm_token(action, ids)
        items = "".join(f"<li>{_esc(text[:200])}</li>" for text in previews)
        batch_field = ""
        if len(ids) > 1:
            batch_field = (
                f"<label>批量确认：请输入条数 {_esc(len(ids))} "
                "<input name='confirm_count' required></label>"
            )
        return (
            "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<title>确认操作</title>"
            + FAVICON_LINK
            + "<style>body{font-family:system-ui,sans-serif;margin:2rem auto;"
            "max-width:42rem;padding:0 1rem;line-height:1.5}"
            ".danger{color:#b00020;font-weight:600}label{display:block}</style>"
            "</head><body>"
            f"<h1 class='danger'>确认{verb} {len(ids)} 条记忆？</h1>"
            f"<p>namespace=<code>{_esc(namespace)}</code>，"
            f"id={_esc(','.join(str(i) for i in ids))}。"
            + (
                "删除后不可恢复（软删除+清理图谱/原子）。"
                if action == "DELETE"
                else "归档后默认召回不再出现。"
            )
            + f"</p><ol>{items}</ol>"
            f"<form method='post' action='{_esc(action.lower())}'>"
            f"<input type='hidden' name='namespace' value='{_esc(namespace)}'>"
            f"<input type='hidden' name='mode' value='{_esc(mode)}'>"
            + "".join(
                f"<input type='hidden' name='ids' value='{_esc(i)}'>" for i in ids
            )
            + f"<label>请输入确认口令 <code>{_esc(token)}</code> "
            "<input name='confirm' required></label>"
            + batch_field
            + f"<button type='submit'>确认{verb}</button></form>"
            f"<p><a href='../?{_esc(urlencode({'namespace': namespace, 'mode': mode}))}'>"
            "取消，返回列表</a></p>"
            "</body></html>"
        )

    # -- routing ----------------------------------------------------------------
    def _relative_path(self, path: str) -> str:
        path = "/" + path.strip("/") if path.strip("/") else "/"
        if self.mount_path and (
            path == self.mount_path or path.startswith(self.mount_path + "/")
        ):
            path = path[len(self.mount_path) :] or "/"
        return path

    @staticmethod
    def _json(status: int, payload: dict[str, Any]) -> DashboardResponse:
        return DashboardResponse(
            status=status,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            content_type="application/json; charset=utf-8",
        )

    @staticmethod
    def _error(status: int, message: str, *, as_json: bool) -> DashboardResponse:
        if as_json:
            return DashboardApp._json(status, {"error": message})
        return DashboardResponse(
            status=status,
            body=(
                "<!DOCTYPE html><html lang='zh-CN'><meta charset='utf-8'>"
                f"<p>{_esc(message)}</p></html>"
            ).encode("utf-8"),
        )

    @staticmethod
    def _parse_body(body: bytes, content_type: str) -> dict[str, Any]:
        if len(body) > _MAX_BODY_BYTES:
            raise _BadRequest(f"body larger than {_MAX_BODY_BYTES} bytes")
        if not body:
            return {}
        if "application/json" in content_type:
            try:
                data = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise _BadRequest(f"invalid JSON body: {exc}") from None
            if not isinstance(data, dict):
                raise _BadRequest("JSON body must be an object")
            return data
        form = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
        data: dict[str, Any] = {}
        for key, values in form.items():
            data[key] = values if key in ("ids",) and len(values) > 1 else values[0]
            if key == "ids" and len(values) == 1:
                data[key] = [values[0]]
        return data

    async def _handle_post(self, route: str, data: dict[str, Any]) -> DashboardResponse:
        api = route.startswith("/api/")
        action_route = route[len("/api") :] if api else route
        if action_route == "/memories":
            payload = await self._create_payload(data)
            if api:
                return self._json(201, payload)
            return self._redirect(data)
        if action_route == "/memories/update":
            payload = await self._update_payload(data)
            if api:
                return self._json(200, payload)
            return self._redirect(data)
        if action_route in ("/memories/delete", "/memories/archive"):
            action = "DELETE" if action_route.endswith("delete") else "ARCHIVE"
            if not api and not data.get("confirm"):
                # HTML two-step: first POST renders the confirmation
                # page; only the second POST (with confirm) mutates.
                namespace = self._check_namespace_name(
                    str(data.get("namespace") or self.default_namespace)
                )
                mode = str(data.get("mode") or self.default_mode)
                if mode not in MODES:
                    raise _BadRequest(f"mode must be one of {', '.join(MODES)}")
                raw_ids = data.get("ids", data.get("id"))
                ids = self._validate_ids(raw_ids)
                self._ctx(namespace, write=True)
                previews = []
                for memory_id in ids:
                    detail = await self._detail_payload(
                        {"namespace": [namespace], "id": [str(memory_id)]}
                    )
                    previews.append(str(detail["text"]))
                body = self._render_confirm(
                    namespace=namespace,
                    mode=mode,
                    action=action,
                    ids=ids,
                    previews=previews,
                ).encode("utf-8")
                return DashboardResponse(status=200, body=body)
            payload = await self._remove_payload(data, action=action)
            if api:
                return self._json(200, payload)
            return self._redirect(data)
        return DashboardResponse(
            status=404, body=b"not found", content_type="text/plain; charset=utf-8"
        )

    def _redirect(self, data: dict[str, Any]) -> DashboardResponse:
        namespace = str(data.get("namespace") or self.default_namespace)
        mode = str(data.get("mode") or self.default_mode)
        if mode not in MODES:
            mode = self.default_mode
        location = (
            f"{self.mount_path}/?{urlencode({'namespace': namespace, 'mode': mode})}"
        )
        return DashboardResponse(
            status=303,
            body=b"",
            content_type="text/plain; charset=utf-8",
            headers=(("location", location),),
        )

    async def handle(
        self,
        method: str,
        path: str,
        query_string: str = "",
        body: bytes = b"",
        content_type: str = "",
    ) -> DashboardResponse:
        """Framework-free entry point: method + path + query + body."""
        method = method.upper()
        route = self._relative_path(path)
        as_json = route.startswith("/api/") or route == "/health"
        try:
            if method == "POST":
                data = self._parse_body(body, content_type)
                return await self._handle_post(route, data)
            if method not in ("GET", "HEAD"):
                return DashboardResponse(
                    status=405,
                    body=b"method not allowed",
                    content_type="text/plain; charset=utf-8",
                    headers=(("allow", "GET, HEAD, POST"),),
                )
            params = parse_qs(query_string, keep_blank_values=True)
            if route == "/":
                return DashboardResponse(
                    status=200, body=(await self._render_page(params)).encode()
                )
            if route == "/health":
                health = await self.service.health()
                return self._json(200 if health.get("ok") else 503, health)
            if route == "/api/stats":
                namespace = self._namespace(params)
                payload = await self._stats_payload(namespace)
                payload["health"] = await self.service.health()
                return self._json(200, payload)
            if route == "/api/memories":
                return self._json(200, await self._memories_payload(params))
            if route == "/api/memory":
                return self._json(200, await self._detail_payload(params))
            if route == "/api/recall":
                return self._json(200, await self._recall_payload(params))
            if route == "/api/graph":
                return self._json(200, await self._graph_payload(params))
            if route == "/api/cross-audit":
                # 跨域调取审计（多 Agent beta）：只含元数据，不含内容
                if not self.db_path:
                    return self._json(200, {"items": []})
                from livingmemory.multi_agent import CrossDomainAudit

                limit = _int_param(params, "limit", 100, 1, 500)
                items = CrossDomainAudit(self.db_path).list_recent(limit)
                return self._json(200, {"items": items})
        except _Forbidden as exc:
            return self._error(403, str(exc), as_json=as_json)
        except _NotFound as exc:
            return self._error(404, str(exc), as_json=as_json)
        except _BadRequest as exc:
            return self._error(400, str(exc), as_json=as_json)
        except PermissionDeniedError as exc:
            return self._error(403, str(exc), as_json=as_json)
        except NotFoundError as exc:
            return self._error(404, str(exc), as_json=as_json)
        except (InvalidRequestError, ConflictError) as exc:
            return self._error(400, str(exc), as_json=as_json)
        return DashboardResponse(
            status=404, body=b"not found", content_type="text/plain; charset=utf-8"
        )

    # -- ASGI -------------------------------------------------------------------
    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope_type == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope_type != "http":
            return
        path = scope.get("path", "/")
        root_path = scope.get("root_path", "")
        if root_path and path.startswith(root_path):
            path = path[len(root_path) :] or "/"
        query = scope.get("query_string", b"")
        if isinstance(query, bytes):
            query = query.decode("latin-1")
        method = scope.get("method", "GET")
        body = b""
        content_type = ""
        for name, value in scope.get("headers", []):
            if name.lower() == b"content-type":
                content_type = value.decode("latin-1")
        if method.upper() == "POST":
            while True:
                message = await receive()
                if message.get("type") == "http.disconnect":
                    break
                body += message.get("body", b"")
                if len(body) > _MAX_BODY_BYTES:
                    break
                if not message.get("more_body"):
                    break
        response = await self.handle(method, path, query, body, content_type)
        headers = [
            (b"content-type", response.content_type.encode("latin-1")),
            (b"content-length", str(len(response.body)).encode("latin-1")),
        ]
        headers += [
            (name.encode("latin-1"), value.encode("latin-1"))
            for name, value in (*_SECURITY_HEADERS, *response.headers)
        ]
        await send(
            {
                "type": "http.response.start",
                "status": response.status,
                "headers": headers,
            }
        )
        payload = b"" if method.upper() == "HEAD" else response.body
        await send({"type": "http.response.body", "body": payload})


def create_dashboard_app(
    service: MemoryService,
    *,
    default_namespace: str = DEFAULT_NAMESPACE,
    mount_path: str = "/dashboard",
    authorize: Callable[[str], bool] | None = None,
    authorize_write: Callable[[str], bool] | None = None,
    identity_provider: Callable[[], AgentIdentity | None] | None = None,
    db_path: str | None = None,
    default_mode: str = "simple",
) -> DashboardApp:
    """Build the dashboard ASGI app bound to an initialized service."""
    return DashboardApp(
        service,
        default_namespace=default_namespace,
        mount_path=mount_path,
        authorize=authorize,
        authorize_write=authorize_write,
        identity_provider=identity_provider,
        db_path=db_path,
        default_mode=default_mode,
    )


async def handle_dashboard(
    service: MemoryService,
    method: str,
    path: str,
    query_string: str = "",
    *,
    default_namespace: str = DEFAULT_NAMESPACE,
    mount_path: str = "/dashboard",
    authorize: Callable[[str], bool] | None = None,
    authorize_write: Callable[[str], bool] | None = None,
    identity_provider: Callable[[], AgentIdentity | None] | None = None,
    body: bytes = b"",
    content_type: str = "",
) -> DashboardResponse:
    """One-shot handler for non-ASGI hosts (builds a throwaway app)."""
    app = create_dashboard_app(
        service,
        default_namespace=default_namespace,
        mount_path=mount_path,
        authorize=authorize,
        authorize_write=authorize_write,
        identity_provider=identity_provider,
    )
    return await app.handle(method, path, query_string, body, content_type)


__all__ = [
    "DEFAULT_NAMESPACE",
    "MODES",
    "SOURCE_URL",
    "DashboardApp",
    "DashboardResponse",
    "create_dashboard_app",
    "handle_dashboard",
]
