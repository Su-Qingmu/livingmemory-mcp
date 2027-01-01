"""MCP server tools + legacy space alias (Issue #4, ADR-030)."""

from __future__ import annotations

import pytest
import pytest_asyncio
from livingmemory.engine.service import MemoryService
from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.mcp_server import MemoryTools, build_server


@pytest_asyncio.fixture()
async def tools(tmp_path):
    svc = MemoryService(
        str(tmp_path / "mcp.db"),
        text_processor=TextProcessor(tokenizer="builtin"),
    )
    await svc.initialize()
    try:
        yield MemoryTools(svc)
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_six_tools_flow_and_namespace_isolation(tools):
    stored = await tools.remember("苏清沐喜欢故宫配色的建筑", namespace="ns-a")
    assert stored["id"] > 0
    await tools.remember("另一空间的秘密记忆", namespace="ns-b")

    recalled = await tools.recall("故宫配色", namespace="ns-a")
    assert any("故宫" in h["text"] for h in recalled["hits"])
    # namespace isolation: ns-b cannot see ns-a memory and vice versa
    other = await tools.recall("故宫配色", namespace="ns-b")
    assert all("故宫" not in h["text"] for h in other["hits"])

    searched = await tools.search("故宫", namespace="ns-a", routes=["bm25"])
    assert searched["hits"]

    listed = await tools.list(namespace="ns-a")
    assert [i["id"] for i in listed["items"]] == [stored["id"]]

    stats = await tools.stats(namespace="ns-a")
    # A9: namespace-scoped; ns-b's memory is not counted here.
    assert stats["documents_active"] == 1
    assert stats["scope"] == "namespace"
    assert stats["health"]["vector"] == "disabled"

    forgotten = await tools.forget(stored["id"], namespace="ns-a")
    assert forgotten["forgotten"] == 1
    after = await tools.recall("故宫配色", namespace="ns-a")
    assert all(h["id"] != stored["id"] for h in after["hits"])


@pytest.mark.asyncio
async def test_server_registers_tools(tools):
    server = build_server(tools)
    listed = await server.list_tools()
    names = {t.name for t in listed}
    assert names == {
        "remember",
        "recall",
        "search",
        "forget",
        "list",
        "stats",
        "ingest_conversation",
        "process_ingestion",
    }


@pytest.mark.asyncio
async def test_legacy_alias_addresses_umo_graph_entries(tools):
    """ADR-030: graph entry with session_id=<umo> visible via legacy:<umo>,
    invisible from a real namespace, history not rewritten."""
    svc = tools.service
    stored = await tools.remember("北京的秋天很适合散步", namespace="ns-a")
    # Simulate migrated legacy entry: rewrite scope to an AstrBot UMO
    # directly in storage (what M1.5 migration produces).
    import sqlite3

    db_path = svc.store._db_path  # noqa: SLF001 - test fixture access
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE graph_entries SET session_id = ? WHERE source_memory_id = ?",
        ("aiocqhttp:GroupMessage:12345", stored["id"]),
    )
    conn.commit()
    conn.close()
    legacy = await tools.search(
        "北京秋天",
        namespace="legacy:aiocqhttp:GroupMessage:12345",
        routes=["graph"],
    )
    assert any(h["id"] == stored["id"] for h in legacy["hits"]), legacy
    real = await tools.search("北京秋天", namespace="ns-a", routes=["graph"])
    assert all(h["id"] != stored["id"] for h in real["hits"])
