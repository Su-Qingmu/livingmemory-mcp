"""Dashboard read paths: list / stats / recall / graph / escaping.

Write paths live in test_dashboard_edit.py.  Example data is fictional.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import json
from urllib.parse import urlencode

import pytest
import pytest_asyncio
from livingmemory.dashboard import create_dashboard_app, handle_dashboard
from livingmemory.engine.service import MemoryService
from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.mcp_server import MemoryTools

XSS = "<script>alert('xss')</script>"


@pytest_asyncio.fixture()
async def dashboard(tmp_path):
    svc = MemoryService(
        str(tmp_path / "dashboard.db"),
        text_processor=TextProcessor(tokenizer="builtin"),
    )
    await svc.initialize()
    tools = MemoryTools(svc)
    await tools.remember(f"阿青喜欢星野书店的窗边座位 {XSS}", namespace="ns-a")
    await tools.remember("另一空间的秘密记忆", namespace="ns-b")
    try:
        yield create_dashboard_app(svc)
    finally:
        await svc.close()


def _body(response) -> str:
    return response.body.decode("utf-8")


@pytest.mark.asyncio
async def test_page_lists_only_requested_namespace(dashboard):
    response = await dashboard.handle("GET", "/dashboard", "namespace=ns-a")
    assert response.status == 200
    body = _body(response)
    assert "星野书店" in body
    assert "秘密记忆" not in body
    # Simple mode (default) shows common fields only: no health table.
    assert "Health" not in body
    assert "图谱视图" in body
    geek = await dashboard.handle("GET", "/dashboard", "namespace=ns-a&mode=geek")
    geek_body = _body(geek)
    assert "Health" in geek_body
    assert "graph_nodes" in geek_body
    assert "graph_edges" in geek_body
    assert "graph_entries" in geek_body


@pytest.mark.asyncio
async def test_page_escapes_memory_text_and_query(dashboard):
    query = urlencode({"namespace": "ns-a", "q": XSS})
    response = await dashboard.handle("GET", "/dashboard", query)
    assert response.status == 200
    body = _body(response)
    assert XSS not in body
    assert "&lt;script&gt;" in body


@pytest.mark.asyncio
async def test_stats_and_health_json(dashboard):
    stats = await dashboard.handle("GET", "/dashboard/api/stats", "namespace=ns-a")
    assert stats.status == 200
    payload = json.loads(stats.body)
    # A9: counts are namespace-scoped; ns-b's memory must not be counted.
    assert payload["documents_active"] == 1
    assert payload["documents_total"] == 1
    assert payload["scope"] == "namespace"
    assert isinstance(payload["graph_nodes"], int)
    assert isinstance(payload["graph_edges"], int)
    assert isinstance(payload["graph_entries"], int)
    assert payload["health"]["vector"] == "disabled"

    health = await dashboard.handle("GET", "/health")
    assert health.status == 200
    assert json.loads(health.body)["ok"] is True


@pytest.mark.asyncio
async def test_memories_json_is_namespace_scoped(dashboard):
    response = await dashboard.handle("GET", "/api/memories", "namespace=ns-b&limit=10")
    assert response.status == 200
    payload = json.loads(response.body)
    assert [item["namespace"] for item in payload["items"]] == ["ns-b"]
    assert "秘密记忆" in payload["items"][0]["text"]


@pytest.mark.asyncio
async def test_recall_diagnostic_shows_hits_and_route(dashboard):
    query = urlencode(
        {"namespace": "ns-a", "q": "星野书店", "route": "bm25", "mode": "geek"}
    )
    response = await dashboard.handle("GET", "/api/recall", query)
    assert response.status == 200
    payload = json.loads(response.body)
    assert payload["hits"]
    assert payload["hits"][0]["route"] == "bm25"
    assert "bm25" in payload["route_stats"]
    assert payload["vector_status"] == "disabled"

    page = await dashboard.handle("GET", "/", query)
    assert "搜索结果" in _body(page)
    assert "route=bm25" in _body(page)
    assert "route_stats" in _body(page)


@pytest.mark.asyncio
async def test_write_methods_and_bad_params(dashboard):
    for method in ("PUT", "DELETE", "PATCH"):
        response = await dashboard.handle(method, "/dashboard")
        assert response.status == 405
        assert ("allow", "GET, HEAD, POST") in response.headers
    # No identity provider and no authorize_write hook: writes denied
    # by default, never assumed from read access.
    denied = await dashboard.handle(
        "POST",
        "/api/memories",
        "",
        b'{"namespace": "ns-a", "text": "x"}',
        "application/json",
    )
    assert denied.status == 403

    bad_route = await dashboard.handle(
        "GET", "/api/recall", "namespace=ns-a&q=x&route=nope"
    )
    assert bad_route.status == 400
    bad_limit = await dashboard.handle("GET", "/api/memories", "namespace=ns-a&limit=0")
    assert bad_limit.status == 400
    missing_q = await dashboard.handle("GET", "/api/recall", "namespace=ns-a")
    assert missing_q.status == 400
    assert (await dashboard.handle("GET", "/nope")).status == 404


@pytest.mark.asyncio
async def test_asgi_call_and_head(dashboard):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "HEAD",
        "path": "/dashboard",
        "root_path": "",
        "query_string": b"namespace=ns-a",
        "headers": [],
    }
    await dashboard(scope, receive, send)
    assert sent[0]["status"] == 200
    headers = dict(sent[0]["headers"])
    assert int(headers[b"content-length"]) > 0
    assert b"content-security-policy" in headers
    assert sent[1]["body"] == b""


@pytest.mark.asyncio
async def test_authorize_hook_scopes_namespaces(dashboard):
    scoped = create_dashboard_app(
        dashboard.service, authorize=lambda namespace: namespace == "ns-a"
    )
    assert (await scoped.handle("GET", "/api/memories", "namespace=ns-a")).status == 200
    denied = await scoped.handle("GET", "/api/memories", "namespace=ns-b")
    assert denied.status == 403
    assert (await scoped.handle("GET", "/", "namespace=ns-b")).status == 403


@pytest.mark.asyncio
async def test_handle_dashboard_one_shot(dashboard):
    response = await handle_dashboard(dashboard.service, "GET", "/dashboard/health")
    assert response.status == 200
