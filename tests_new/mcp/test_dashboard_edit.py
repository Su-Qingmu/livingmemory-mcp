"""Editable dashboard (P2): CRUD, confirmation, grant isolation, modes.

All example data is fictional (阿青/小舟/星野书店/月亮邮局).

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import json
from urllib.parse import urlencode

import pytest
import pytest_asyncio
from livingmemory.dashboard import create_dashboard_app
from livingmemory.engine.service import MemoryService
from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.mcp_server import MemoryTools
from livingmemory.models.graph_models import GraphEdge, GraphEntry, GraphNode
from livingmemory.ports.context import AgentIdentity, SpaceGrant


def _identity(grants):
    return AgentIdentity(
        agent_id="dash-user",
        token_id="dash-token",
        grants=tuple(
            SpaceGrant(space, can_read=read, can_write=write)
            for space, read, write in grants
        ),
        default_space_id=grants[0][0] if grants else None,
    )


# ns-a read+write, ns-b read-only: the cross-space probe identity.
RW_A = _identity([("ns-a", True, True), ("ns-b", True, False)])
READ_ONLY = _identity([("ns-a", True, False), ("ns-b", True, False)])


@pytest_asyncio.fixture()
async def env(tmp_path):
    svc = MemoryService(
        str(tmp_path / "dashboard-edit.db"),
        text_processor=TextProcessor(tokenizer="builtin"),
    )
    await svc.initialize()
    tools = MemoryTools(svc)
    a = await tools.remember("阿青在星野书店买了纸飞机", namespace="ns-a")
    b = await tools.remember("小舟在月亮邮局寄了明信片", namespace="ns-b")
    state = {"identity": RW_A}
    app = create_dashboard_app(svc, identity_provider=lambda: state["identity"])
    try:
        yield app, svc, state, a["id"], b["id"]
    finally:
        await svc.close()


def _json(response):
    return json.loads(response.body)


async def _post(app, path, payload):
    return await app.handle(
        "POST", path, "", json.dumps(payload).encode(), "application/json"
    )


async def _list_ids(app, namespace="ns-a"):
    response = await app.handle("GET", "/api/memories", f"namespace={namespace}")
    assert response.status == 200
    return [item["id"] for item in _json(response)["items"]]


@pytest.mark.asyncio
async def test_create_search_and_detail(env):
    app, _svc, _state, _a, _b = env
    created = await _post(
        app, "/api/memories", {"namespace": "ns-a", "text": "阿青把纸飞机放进抽屉"}
    )
    assert created.status == 201
    new_id = _json(created)["id"]
    assert new_id in await _list_ids(app)
    found = await app.handle(
        "GET", "/api/recall", urlencode({"namespace": "ns-a", "q": "纸飞机抽屉"})
    )
    assert new_id in [hit["id"] for hit in _json(found)["hits"]]
    detail = await app.handle("GET", "/api/memory", f"namespace=ns-a&id={new_id}")
    assert _json(detail)["text"] == "阿青把纸飞机放进抽屉"
    assert _json(detail)["can_write"] is True


@pytest.mark.asyncio
async def test_write_grant_isolation(env):
    app, _svc, state, _a, b_id = env
    # ns-b is read-only for this identity: create/update/delete all 403.
    assert (
        await _post(app, "/api/memories", {"namespace": "ns-b", "text": "越权写入"})
    ).status == 403
    assert (
        await _post(
            app,
            "/api/memories/update",
            {"namespace": "ns-b", "id": b_id, "text": "越权修改"},
        )
    ).status == 403
    assert (
        await _post(
            app,
            "/api/memories/delete",
            {"namespace": "ns-b", "ids": [b_id], "confirm": f"DELETE:{b_id}"},
        )
    ).status == 403
    # Forged pair: writable namespace + other space's id -> 404, unchanged.
    forged = await _post(
        app,
        "/api/memories/update",
        {"namespace": "ns-a", "id": b_id, "text": "伪造命名空间修改"},
    )
    assert forged.status == 404
    detail = await app.handle("GET", "/api/memory", f"namespace=ns-b&id={b_id}")
    assert _json(detail)["text"] == "小舟在月亮邮局寄了明信片"
    # Read-only identity cannot write anywhere; no identity at all -> 403.
    state["identity"] = READ_ONLY
    assert (
        await _post(app, "/api/memories", {"namespace": "ns-a", "text": "只读写入"})
    ).status == 403
    state["identity"] = None
    assert (await app.handle("GET", "/api/memories", "namespace=ns-a")).status == 403
    assert (
        await _post(app, "/api/memories", {"namespace": "ns-a", "text": "无身份"})
    ).status == 403


@pytest.mark.asyncio
async def test_update_modes_and_status_confirmation(env):
    app, _svc, _state, a_id, _b = env
    updated = await _post(
        app,
        "/api/memories/update",
        {"namespace": "ns-a", "id": a_id, "text": "阿青在星野书店买了蓝纸飞机"},
    )
    assert updated.status == 200
    # Simple mode rejects geek-only fields instead of silently applying.
    rejected = await _post(
        app,
        "/api/memories/update",
        {"namespace": "ns-a", "id": a_id, "importance": 0.9},
    )
    assert rejected.status == 400
    geek = await _post(
        app,
        "/api/memories/update",
        {
            "namespace": "ns-a",
            "id": a_id,
            "mode": "geek",
            "importance": 0.9,
            "topics": ["纸飞机", "星野书店"],
        },
    )
    assert geek.status == 200
    detail = await app.handle(
        "GET", "/api/memory", f"namespace=ns-a&id={a_id}&mode=geek"
    )
    assert _json(detail)["importance"] == 0.9
    assert _json(detail)["topics"] == ["纸飞机", "星野书店"]
    # Status change is dangerous: needs explicit confirmation.
    no_confirm = await _post(
        app,
        "/api/memories/update",
        {"namespace": "ns-a", "id": a_id, "mode": "geek", "status": "archived"},
    )
    assert no_confirm.status == 400
    assert a_id in await _list_ids(app)
    confirmed = await _post(
        app,
        "/api/memories/update",
        {
            "namespace": "ns-a",
            "id": a_id,
            "mode": "geek",
            "status": "archived",
            "confirm": f"STATUS:{a_id}",
        },
    )
    assert confirmed.status == 200
    assert a_id not in await _list_ids(app)


@pytest.mark.asyncio
async def test_delete_and_archive_require_confirmation(env):
    app, _svc, _state, a_id, _b = env
    for payload in (
        {"namespace": "ns-a", "ids": [a_id]},
        {"namespace": "ns-a", "ids": [a_id], "confirm": "DELETE"},
        {"namespace": "ns-a", "ids": [a_id], "confirm": "DELETE:999"},
    ):
        assert (await _post(app, "/api/memories/delete", payload)).status == 400
        assert a_id in await _list_ids(app)
    archived = await _post(
        app,
        "/api/memories/archive",
        {"namespace": "ns-a", "ids": [a_id], "confirm": f"ARCHIVE:{a_id}"},
    )
    assert archived.status == 200
    assert _json(archived)["changed"] == 1
    assert a_id not in await _list_ids(app)


@pytest.mark.asyncio
async def test_batch_delete_confirmation_and_atomic_scope(env):
    app, _svc, _state, a_id, b_id = env
    second = _json(
        await _post(
            app, "/api/memories", {"namespace": "ns-a", "text": "第二条虚构记忆"}
        )
    )["id"]
    ids = [a_id, second]
    # Batch needs confirm token AND confirm_count.
    missing_count = await _post(
        app,
        "/api/memories/delete",
        {
            "namespace": "ns-a",
            "ids": ids,
            "confirm": f"DELETE:{a_id},{second}",
        },
    )
    assert missing_count.status == 400
    # A batch containing another space's id changes nothing.
    cross = await _post(
        app,
        "/api/memories/delete",
        {
            "namespace": "ns-a",
            "ids": [a_id, b_id],
            "confirm": f"DELETE:{a_id},{b_id}",
            "confirm_count": "2",
        },
    )
    assert cross.status == 404
    assert set(await _list_ids(app)) == set(ids)
    done = await _post(
        app,
        "/api/memories/delete",
        {
            "namespace": "ns-a",
            "ids": ids,
            "confirm": f"DELETE:{a_id},{second}",
            "confirm_count": "2",
        },
    )
    assert done.status == 200
    assert _json(done)["changed"] == 2
    assert await _list_ids(app) == []
    # ns-b untouched.
    assert await _list_ids(app, "ns-b") == [b_id]


@pytest.mark.asyncio
async def test_server_side_validation(env):
    app, _svc, _state, a_id, _b = env
    cases = [
        ("/api/memories", {"namespace": "ns-a", "text": "  "}),
        ("/api/memories", {"namespace": "ns-a", "text": "x" * 20001}),
        (
            "/api/memories",
            {"namespace": "ns-a", "text": "ok", "mode": "geek", "importance": 2},
        ),
        (
            "/api/memories",
            {"namespace": "ns-a", "text": "ok", "mode": "geek", "topics": ["t"] * 21},
        ),
        ("/api/memories/update", {"namespace": "ns-a", "id": a_id}),
        ("/api/memories/update", {"namespace": "ns-a", "id": "abc", "text": "x"}),
        (
            "/api/memories/delete",
            {
                "namespace": "ns-a",
                "ids": list(range(1, 52)),
                "confirm": "DELETE:" + ",".join(str(i) for i in range(1, 52)),
                "confirm_count": "51",
            },
        ),
        ("/api/memories", {"namespace": "ns-a", "text": "ok", "mode": "nope"}),
    ]
    for path, payload in cases:
        response = await _post(app, path, payload)
        assert response.status == 400, (path, payload, response.body)
    bad_json = await app.handle(
        "POST", "/api/memories", "", b"{not json", "application/json"
    )
    assert bad_json.status == 400


@pytest.mark.asyncio
async def test_graph_api_is_namespace_scoped(env):
    app, svc, _state, a_id, _b = env
    node_a = GraphNode(node_type="person", value="阿青", canonical_value="阿青")
    node_b = GraphNode(node_type="place", value="星野书店", canonical_value="星野书店")
    edge = GraphEdge(
        source_key=node_a.node_key,
        target_key=node_b.node_key,
        relation_type="visits",
        source_memory_id=a_id,
    )
    entry = GraphEntry(
        entry_key="dash-graph-1",
        source_memory_id=a_id,
        session_id="ns-a",
        persona_id=None,
        entry_type="fact",
        content="阿青常去星野书店",
        metadata={},
        node_keys=[node_a.node_key, node_b.node_key],
        relation_type="visits",
    )
    await svc.store.store_graph_structure([node_a, node_b], [edge], [entry])
    graph_a = _json(await app.handle("GET", "/api/graph", "namespace=ns-a"))
    labels = {node["label"] for node in graph_a["nodes"]}
    assert {"阿青", "星野书店"} <= labels
    assert any(e["relation"] == "visits" for e in graph_a["edges"])
    graph_b = _json(await app.handle("GET", "/api/graph", "namespace=ns-b"))
    labels_b = {node["label"] for node in graph_b["nodes"]}
    assert "阿青" not in labels_b
    assert all(e["relation"] != "visits" for e in graph_b["edges"])


@pytest.mark.asyncio
async def test_page_modes_and_form_flow(env):
    app, _svc, state, a_id, _b = env
    simple = await app.handle("GET", "/dashboard", "namespace=ns-a")
    body = simple.body.decode()
    assert simple.status == 200
    assert "简易模式" in body and "新增记忆" in body
    assert "Health" not in body
    assert "批量操作" not in body
    assert "name='importance'" not in body
    assert "图谱视图" in body and "<svg" in body

    geek = await app.handle("GET", "/dashboard", "namespace=ns-a&mode=geek")
    geek_body = geek.body.decode()
    assert "Health" in geek_body
    assert "批量操作" in geek_body
    assert "name='importance'" in geek_body
    assert "跨域审计" in geek_body

    # Form create -> 303 back to the page.
    created = await app.handle(
        "POST",
        "/dashboard/memories",
        "",
        urlencode(
            {"namespace": "ns-a", "mode": "simple", "text": "表单新增的虚构记忆"}
        ).encode(),
        "application/x-www-form-urlencoded",
    )
    assert created.status == 303
    assert dict(created.headers)["location"].startswith("/dashboard/?")

    # Two-step delete: first POST only renders confirmation.
    confirm_page = await app.handle(
        "POST",
        "/dashboard/memories/delete",
        "",
        urlencode({"namespace": "ns-a", "mode": "simple", "id": a_id}).encode(),
        "application/x-www-form-urlencoded",
    )
    assert confirm_page.status == 200
    confirm_body = confirm_page.body.decode()
    assert f"DELETE:{a_id}" in confirm_body
    assert a_id in await _list_ids(app)
    deleted = await app.handle(
        "POST",
        "/dashboard/memories/delete",
        "",
        urlencode(
            {
                "namespace": "ns-a",
                "mode": "simple",
                "ids": a_id,
                "confirm": f"DELETE:{a_id}",
            }
        ).encode(),
        "application/x-www-form-urlencoded",
    )
    assert deleted.status == 303
    assert a_id not in await _list_ids(app)

    # Read-only identity sees no edit forms.
    state["identity"] = READ_ONLY
    readonly = await app.handle("GET", "/dashboard", "namespace=ns-a")
    readonly_body = readonly.body.decode()
    assert "只读" in readonly_body
    assert "新增记忆" not in readonly_body


@pytest.mark.asyncio
async def test_authorize_write_hook_and_asgi_post(env):
    _app, svc, _state, _a, _b = env
    hooked = create_dashboard_app(
        svc,
        authorize=lambda ns: ns == "ns-a",
        authorize_write=lambda ns: ns == "ns-a",
    )
    created = await _post(
        hooked, "/api/memories", {"namespace": "ns-a", "text": "钩子授权写入"}
    )
    assert created.status == 201
    assert (
        await _post(hooked, "/api/memories", {"namespace": "ns-b", "text": "x"})
    ).status == 403

    # ASGI transport carries the POST body + content type through.
    sent = []
    payload = json.dumps({"namespace": "ns-a", "text": "ASGI 写入"}).encode()

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    async def send(message):
        sent.append(message)

    await hooked(
        {
            "type": "http",
            "method": "POST",
            "path": "/dashboard/api/memories",
            "root_path": "",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        },
        receive,
        send,
    )
    assert sent[0]["status"] == 201
