"""The BM25-only write -> recall closed loop (M1 DoD item 2, ADR-016)."""
from __future__ import annotations

import pytest

from livingmemory.ports.context import SpaceGrant
from livingmemory.ports.errors import PermissionDeniedError
from livingmemory.ports.types import MemoryWrite

from .conftest import make_ctx


@pytest.mark.asyncio
async def test_write_then_recall_returns_the_memory(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx,
        MemoryWrite(text="南通理工学院的图书馆在永兴路211号", space_id="space-a"),
    )
    assert written.action == "created"
    assert written.memory_id > 0
    assert written.vector_indexed is False

    result = await service.recall.recall(ctx, "图书馆", k=5)
    assert result.hits, "the written memory must be retrievable"
    assert result.hits[0].memory_id == written.memory_id
    assert result.hits[0].text == "南通理工学院的图书馆在永兴路211号"
    assert result.hits[0].score is not None


@pytest.mark.asyncio
async def test_recall_degrades_without_vector_index(service):
    ctx = make_ctx()
    await service.writer.write(
        ctx, MemoryWrite(text="崇川区永兴路211号", space_id="space-a")
    )
    result = await service.recall.recall(ctx, "永兴路", k=5)
    assert result.degraded is True
    assert result.vector_status == "disabled"
    assert result.route_stats["vector"] == 0


@pytest.mark.asyncio
async def test_health_reports_vector_disabled(service):
    health = await service.health()
    assert health["vector"] == "disabled"
    assert health["vector_enabled"] is False
    assert health["degraded"] is True
    assert health["storage"]["ok"] is True


@pytest.mark.asyncio
async def test_recall_does_not_leak_other_spaces(service):
    writer_ctx = make_ctx(
        grants=(
            SpaceGrant("space-a", can_read=True, can_write=True),
            SpaceGrant("space-b", can_read=True, can_write=True),
        ),
    )
    await service.writer.write(
        writer_ctx,
        MemoryWrite(text="只属于另一个空间的机密记忆", space_id="space-b"),
    )
    reader_ctx = make_ctx(
        agent_id="agent-2",
        grants=(
            SpaceGrant("space-a", can_read=True, can_write=True),
        ),
    )
    result = await service.recall.recall(reader_ctx, "机密", k=5)
    assert result.hits == ()


@pytest.mark.asyncio
async def test_recall_without_readable_space_is_denied(service):
    ctx = make_ctx(agent_id="agent-3", grants=(), default_space_id=None)
    with pytest.raises(PermissionDeniedError):
        await service.recall.recall(ctx, "任意", k=5)


@pytest.mark.asyncio
async def test_superseded_and_archived_rows_are_not_recalled(service):
    ctx = make_ctx()
    first = await service.writer.write(
        ctx, MemoryWrite(text="会被取代的记忆内容", space_id="space-a")
    )
    second = await service.writer.write(
        ctx, MemoryWrite(text="取代它的新记忆内容", space_id="space-a")
    )
    await service.writer.supersede(ctx, first.memory_id, by_memory_id=second.memory_id)
    result = await service.recall.recall(ctx, "记忆", k=5)
    ids = [hit.memory_id for hit in result.hits]
    assert second.memory_id in ids
    assert first.memory_id not in ids

    third = await service.writer.write(
        ctx, MemoryWrite(text="会被归档的记忆内容", space_id="space-a")
    )
    await service.writer.archive(ctx, [third.memory_id])
    result = await service.recall.recall(ctx, "归档", k=5)
    assert third.memory_id not in [hit.memory_id for hit in result.hits]
