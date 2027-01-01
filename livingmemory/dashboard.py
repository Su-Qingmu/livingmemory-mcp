"""Read-only dashboard for the standalone memory service.

A single server-rendered page (stdlib only, no new dependency) showing:

* health (``MemoryService.health()``);
* counts: documents / atoms / graph nodes / edges / entries
  (``service.search.stats()``; edges come from ``store.graph_stats()``
  because ``MemoryStats`` does not carry them yet);
* the memory list for one ``namespace`` (``service.search.list()``);
* a recall diagnostic: query in, hits + per-hit route + route stats out
  (``service.search.search()`` with ``track_access=False``, so viewing
  the page never writes anything).

Read-only by construction: only ``GET``/``HEAD`` are served, every other
method is ``405``, and the request context grants ``can_read`` only.
All user-controlled values (memory text, namespace, query) are escaped
with :func:`html.escape` before they reach the page.

Mounting (for whoever wires the HTTP transport into ``mcp_server``)::

    from livingmemory.dashboard import create_dashboard_app

    dashboard = create_dashboard_app(service, mount_path="/dashboard")
    # Starlette/FastAPI:  app.mount("/dashboard", dashboard)
    # bare ASGI router:   await dashboard(scope, receive, send)
    # framework-free:     resp = await dashboard.handle("GET", "/dashboard",
    #                                                    "namespace=ns-a")

The handler accepts paths with or without the mount prefix (and honours
ASGI ``root_path``), so it works both mounted and standalone.  Routes,
relative to the mount point: ``/`` (HTML), ``/health``,
``/api/stats``, ``/api/memories``, ``/api/recall`` (JSON).

There is deliberately no authentication here: the dashboard exposes
memory contents, so whoever mounts it must put it behind the same
token / reverse-proxy gate as the rest of the HTTP surface and must
not bind it to a public interface unauthenticated.  Note the dashboard
grants itself read access to whichever namespace is requested, so on a
multi-token HTTP surface the integrator must also pass ``authorize``
(a ``namespace -> bool`` callable, e.g. checking the current token's
grants) or restrict the dashboard to an operator-only token;
authentication alone does not scope it to a token's namespaces.

License: AGPL-3.0.  Source code (AGPL section 13):
https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import html
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlencode

from livingmemory.brand import FAVICON_LINK, logo_img
from livingmemory.engine.service import MemoryService
from livingmemory.ports.context import AgentIdentity, RequestContext, SpaceGrant
from livingmemory.ports.types import SearchSpec

SOURCE_URL = "https://github.com/Su-Qingmu/livingmemory-mcp"
DEFAULT_NAMESPACE = "default"
_ROUTES = ("hybrid", "bm25", "vector", "graph")
_MAX_NAMESPACE_LEN = 256
_MAX_QUERY_LEN = 500

_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    (
        "content-security-policy",
        "default-src 'none'; style-src 'unsafe-inline'; "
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


def _ctx(namespace: str) -> RequestContext:
    """Read-only grant for exactly the requested namespace."""
    identity = AgentIdentity(
        agent_id="dashboard-readonly",
        token_id="dashboard-readonly",
        grants=(SpaceGrant(namespace, can_read=True, can_write=False),),
        default_space_id=namespace,
    )
    return RequestContext(identity=identity, request_id=uuid.uuid4().hex)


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
    # Metadata is intentionally not exposed: the dashboard is a
    # diagnostic view, and metadata may carry caller-private fields.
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
    """Invalid query parameter; rendered as HTTP 400."""


class _Forbidden(Exception):
    """Namespace rejected by the integrator's authorize hook; HTTP 403."""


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


class DashboardApp:
    """ASGI app + framework-free handler for the read-only dashboard."""

    def __init__(
        self,
        service: MemoryService,
        *,
        default_namespace: str = DEFAULT_NAMESPACE,
        mount_path: str = "/dashboard",
        authorize: Callable[[str], bool] | None = None,
        db_path: str | None = None,
    ) -> None:
        self.service = service
        self.db_path = db_path
        self.default_namespace = default_namespace
        self.mount_path = "/" + mount_path.strip("/") if mount_path.strip("/") else ""
        # None = trusted-operator mount (any namespace readable).  On a
        # multi-token surface pass a grant check; see module docstring.
        self.authorize = authorize

    # -- data (read paths only) -------------------------------------------
    def _namespace(self, params: dict[str, list[str]]) -> str:
        namespace = _param(params, "namespace", self.default_namespace).strip()
        if not namespace:
            raise _BadRequest("namespace must be non-empty")
        if len(namespace) > _MAX_NAMESPACE_LEN:
            raise _BadRequest(f"namespace longer than {_MAX_NAMESPACE_LEN} chars")
        if self.authorize is not None and not self.authorize(namespace):
            raise _Forbidden(f"namespace {namespace!r} is not readable")
        return namespace

    async def _stats_payload(self, namespace: str) -> dict[str, Any]:
        # Grant-scoped counts (A9): only this namespace is counted, so
        # the dashboard never leaks other namespaces' totals.
        stats = await self.service.search.stats(_ctx(namespace), space_ids=(namespace,))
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
            _ctx(namespace),
            space_ids=(namespace,),
            limit=limit,
            cursor=cursor,
        )
        return {
            "namespace": namespace,
            "items": [_hit_dict(item) for item in page.items],
            "next_cursor": page.next_cursor,
        }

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
        result = await self.service.search.search(_ctx(namespace), spec)
        return {
            "namespace": namespace,
            "query": query,
            "route": route,
            "hits": [_hit_dict(hit) for hit in result.hits],
            "route_stats": result.route_stats,
            "degraded": result.degraded,
            "vector_status": result.vector_status,
        }

    # -- HTML ---------------------------------------------------------------
    async def _render_page(self, params: dict[str, list[str]]) -> str:
        namespace = self._namespace(params)
        limit = _int_param(params, "limit", 20, 1, 100)
        query = _param(params, "q", "").strip()
        if len(query) > _MAX_QUERY_LEN:
            raise _BadRequest(f"q longer than {_MAX_QUERY_LEN} chars")
        k = _int_param(params, "k", 5, 1, 20)
        route = _param(params, "route", "hybrid")
        if route not in _ROUTES:
            raise _BadRequest(f"route must be one of {', '.join(_ROUTES)}")

        health = await self.service.health()
        stats = await self._stats_payload(namespace)
        memories = await self._memories_payload(params)
        recall = await self._recall_payload(params) if query else None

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

        def table(rows: list[tuple[str, Any]]) -> str:
            cells = "".join(
                f"<tr><th>{_esc(name)}</th><td>{_esc(value)}</td></tr>"
                for name, value in rows
            )
            return f"<table>{cells}</table>"

        def hit_list(hits: list[dict[str, Any]], show_route: bool) -> str:
            if not hits:
                return "<p>（无）</p>"
            items = []
            for hit in hits:
                meta = [f"#{_esc(hit['id'])}", _esc(hit["namespace"])]
                if show_route:
                    meta.append(f"route={_esc(hit['route'])}")
                    score = _fmt_score(hit["score"])
                    if score:
                        meta.append(f"score={score}")
                when = _fmt_time(hit["created_at"])
                if when:
                    meta.append(when)
                items.append(
                    "<li><div class='meta'>"
                    + " · ".join(meta)
                    + f"</div><div>{_esc(hit['text'])}</div></li>"
                )
            return "<ol>" + "".join(items) + "</ol>"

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
                    "limit": limit,
                    "cursor": memories["next_cursor"],
                }
            )
            next_link = f"<p><a href='?{_esc(qs)}'>下一页 →</a></p>"

        recall_section = ""
        if recall is not None:
            route_stats = ", ".join(
                f"{_esc(name)}={_esc(count)}"
                for name, count in sorted(recall["route_stats"].items())
            )
            recall_section = (
                "<h2>召回诊断结果</h2>"
                f"<p>query=<code>{_esc(recall['query'])}</code> "
                f"route={_esc(recall['route'])} "
                f"degraded={_esc(recall['degraded'])} "
                f"vector_status={_esc(recall['vector_status'])}<br>"
                f"route_stats: {route_stats}</p>"
                + hit_list(recall["hits"], show_route=True)
            )

        return (
            "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>LivingMemory Dashboard（只读）</title>"
            + FAVICON_LINK
            + "<style>body{font-family:system-ui,sans-serif;margin:2rem auto;"
            "max-width:56rem;padding:0 1rem;line-height:1.5}"
            "table{border-collapse:collapse}th,td{border:1px solid #ccc;"
            "padding:.25rem .75rem;text-align:left}"
            ".meta{color:#666;font-size:.85em}li{margin:.5rem 0}"
            "input,select{margin:.25rem}</style></head><body>"
            "<h1>" + logo_img() + "LivingMemory Dashboard（只读）</h1>"
            f"<p>namespace=<code>{_esc(namespace)}</code>；本页无写操作。"
            f"源码（AGPL-3.0）：<a href='{_esc(SOURCE_URL)}'>"
            f"{_esc(SOURCE_URL)}</a></p>"
            "<form method='get' action=''>"
            f"<label>namespace <input name='namespace' "
            f"value='{_esc(namespace)}'></label>"
            f"<label>limit <input name='limit' type='number' min='1' "
            f"max='100' value='{_esc(limit)}'></label>"
            f"<label>召回 query <input name='q' value='{_esc(query)}'></label>"
            f"<label>k <input name='k' type='number' min='1' max='20' "
            f"value='{_esc(k)}'></label>"
            f"<label>route <select name='route'>{route_options}</select></label>"
            "<button type='submit'>查看</button></form>"
            + recall_section
            + "<h2>Health</h2>"
            + table(health_rows)
            + f"<h2>统计（namespace={_esc(namespace)}，按 grant 收口）</h2>"
            + table(stat_rows)
            + f"<h2>记忆列表（namespace={_esc(namespace)}）</h2>"
            + hit_list(memories["items"], show_route=False)
            + next_link
            + "</body></html>"
        )

    # -- routing --------------------------------------------------------------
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

    async def handle(
        self, method: str, path: str, query_string: str = ""
    ) -> DashboardResponse:
        """Framework-free entry point: method + path + raw query string."""
        if method.upper() not in ("GET", "HEAD"):
            return DashboardResponse(
                status=405,
                body=b"method not allowed: dashboard is read-only",
                content_type="text/plain; charset=utf-8",
                headers=(("allow", "GET, HEAD"),),
            )
        params = parse_qs(query_string, keep_blank_values=True)
        route = self._relative_path(path)
        try:
            if route == "/":
                body = (await self._render_page(params)).encode("utf-8")
                return DashboardResponse(status=200, body=body)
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
            if route == "/api/recall":
                return self._json(200, await self._recall_payload(params))
            if route == "/api/cross-audit":
                # 跨域调取审计（多 Agent beta）：只含元数据，不含内容
                if not self.db_path:
                    return self._json(200, {"items": []})
                from livingmemory.multi_agent import CrossDomainAudit

                limit = _int_param(params, "limit", 100, 1, 500)
                items = CrossDomainAudit(self.db_path).list_recent(limit)
                return self._json(200, {"items": items})
        except _Forbidden as exc:
            if route.startswith("/api/") or route == "/health":
                return self._json(403, {"error": str(exc)})
            return DashboardResponse(
                status=403,
                body=f"forbidden: {html.escape(str(exc))}".encode(),
                content_type="text/plain; charset=utf-8",
            )
        except _BadRequest as exc:
            if route.startswith("/api/") or route == "/health":
                return self._json(400, {"error": str(exc)})
            return DashboardResponse(
                status=400,
                body=f"bad request: {html.escape(str(exc))}".encode(),
                content_type="text/plain; charset=utf-8",
            )
        return DashboardResponse(
            status=404,
            body=b"not found",
            content_type="text/plain; charset=utf-8",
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
        response = await self.handle(method, path, query)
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
        body = b"" if method.upper() == "HEAD" else response.body
        await send({"type": "http.response.body", "body": body})


def create_dashboard_app(
    service: MemoryService,
    *,
    default_namespace: str = DEFAULT_NAMESPACE,
    mount_path: str = "/dashboard",
    authorize: Callable[[str], bool] | None = None,
    db_path: str | None = None,
) -> DashboardApp:
    """Build the dashboard ASGI app bound to an initialized service."""
    return DashboardApp(
        service,
        default_namespace=default_namespace,
        mount_path=mount_path,
        authorize=authorize,
        db_path=db_path,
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
) -> DashboardResponse:
    """One-shot handler for non-ASGI hosts (builds a throwaway app)."""
    app = create_dashboard_app(
        service,
        default_namespace=default_namespace,
        mount_path=mount_path,
        authorize=authorize,
    )
    return await app.handle(method, path, query_string)


__all__ = [
    "DEFAULT_NAMESPACE",
    "SOURCE_URL",
    "DashboardApp",
    "DashboardResponse",
    "create_dashboard_app",
    "handle_dashboard",
]
