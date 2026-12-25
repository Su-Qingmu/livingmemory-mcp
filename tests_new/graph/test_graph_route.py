"""W2b2: the graph route is wired end to end (write -> index -> recall)."""

from __future__ import annotations

import pytest

from livingmemory.ports.context import SpaceGrant
from livingmemory.ports.types import MemoryWrite, SearchSpec

from .conftest import make_ctx


@pytest.mark.asyncio
async def test_the_graph_route_returns_the_written_memory(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx, MemoryWrite(text="我在南通理工学院读书", space_id="space-a")
    )
    result = await service.search.search(
        ctx, SearchSpec(query="南通", routes=("graph",))
    )
    assert [hit.memory_id for hit in result.hits] == [written.memory_id]
    assert result.route_stats["graph"] == 1
    assert result.hits[0].route == "graph"


@pytest.mark.asyncio
async def test_the_graph_route_is_scoped_to_the_readable_spaces(service):
    writer_ctx = make_ctx(
        grants=(
            SpaceGrant("space-a", can_read=True, can_write=True),
            SpaceGrant("space-b", can_read=True, can_write=True),
        ),
    )
    await service.writer.write(
        writer_ctx, MemoryWrite(text="另一个空间的南通记忆", space_id="space-b")
    )
    reader_ctx = make_ctx(
        agent_id="agent-2",
        grants=(SpaceGrant("space-a", can_read=True, can_write=True),),
    )
    result = await service.search.search(
        reader_ctx, SearchSpec(query="南通", routes=("graph",))
    )
    assert result.hits == ()


@pytest.mark.asyncio
async def test_the_graph_write_joins_the_document_transaction(service, monkeypatch):
    """A failing graph write rolls the whole write set back (contract §5)."""
    ctx = make_ctx()

    async def boom(*args, **kwargs):
        raise RuntimeError("graph store failed")

    monkeypatch.setattr(service.store, "store_graph_structure", boom)
    with pytest.raises(RuntimeError):
        await service.writer.write(
            ctx, MemoryWrite(text="会回滚的记忆", space_id="space-a")
        )
    rows = await service.store._fetchall(
        service.store._reader, "SELECT COUNT(*) FROM documents", ()
    )
    assert rows[0][0] == 0
    stats = await service.store.graph_stats()
    assert stats["graph_entries"] == 0


@pytest.mark.asyncio
async def test_forget_removes_the_graph_artifacts(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx, MemoryWrite(text="我在南通理工学院读书", space_id="space-a")
    )
    stats = await service.store.graph_stats()
    assert stats["graph_entries"] >= 1
    assert stats["graph_nodes"] >= 1

    await service.writer.forget(ctx, [written.memory_id])
    stats = await service.store.graph_stats()
    assert stats["graph_entries"] == 0
    assert stats["graph_nodes"] == 0


@pytest.mark.asyncio
async def test_the_stats_expose_the_graph_counts(service):
    ctx = make_ctx()
    await service.writer.write(
        ctx, MemoryWrite(text="我在南通理工学院读书", space_id="space-a")
    )
    stats = await service.search.stats(ctx)
    assert stats.graph_entries >= 1
    assert stats.graph_nodes >= 1


@pytest.mark.asyncio
async def test_an_atom_memory_produces_one_entry_per_atom(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx,
        MemoryWrite(
            text="图书馆位于永兴路211号",
            space_id="space-a",
            atoms=(
                {"content": "图书馆位于永兴路211号", "atom_type": "factual"},
                {"content": "图书馆属于南通理工学院", "atom_type": "factual"},
            ),
        ),
    )
    stats = await service.store.graph_stats()
    assert stats["graph_entries"] >= 2
    result = await service.search.search(
        ctx, SearchSpec(query="永兴路", routes=("graph",))
    )
    assert [hit.memory_id for hit in result.hits] == [written.memory_id]
