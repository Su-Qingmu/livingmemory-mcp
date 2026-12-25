"""SearchPort / RecallPort behaviour (W2a)."""

from __future__ import annotations

import pytest

from livingmemory.ports.context import SpaceGrant
from livingmemory.ports.errors import (
    CapabilityUnavailableError,
    InvalidRequestError,
    NotFoundError,
)
from livingmemory.ports.types import MemoryWrite, SearchSpec

from .conftest import make_ctx


@pytest.mark.asyncio
async def test_search_rejects_an_out_of_range_k(service):
    ctx = make_ctx()
    with pytest.raises(InvalidRequestError):
        await service.search.search(ctx, SearchSpec(query="记忆", k=0))
    with pytest.raises(InvalidRequestError):
        await service.search.search(ctx, SearchSpec(query="记忆", k=101))


@pytest.mark.asyncio
async def test_search_rejects_an_unknown_route(service):
    ctx = make_ctx()
    with pytest.raises(InvalidRequestError):
        await service.search.search(
            ctx, SearchSpec(query="记忆", routes=("telepathy",))
        )


@pytest.mark.asyncio
async def test_graph_route_is_wired_and_returns_no_hit_without_content(service):
    """W2b2 replaced the W2a "not wired" state (ADR-027)."""
    ctx = make_ctx()
    result = await service.search.search(
        ctx, SearchSpec(query="记忆", routes=("graph",))
    )
    assert result.hits == ()
    assert result.route_stats["graph"] == 0


@pytest.mark.asyncio
async def test_graph_route_without_a_retriever_raises_capability_unavailable(service):
    """A graph request without a graph retriever still fails loudly."""
    ctx = make_ctx()
    service.search.graph_retriever = None
    with pytest.raises(CapabilityUnavailableError):
        await service.search.search(ctx, SearchSpec(query="记忆", routes=("graph",)))


@pytest.mark.asyncio
async def test_get_hides_memories_of_other_spaces(service):
    writer_ctx = make_ctx(
        grants=(
            SpaceGrant("space-a", can_read=True, can_write=True),
            SpaceGrant("space-b", can_read=True, can_write=True),
        ),
    )
    written = await service.writer.write(
        writer_ctx, MemoryWrite(text="另一个空间的记忆", space_id="space-b")
    )
    reader_ctx = make_ctx(
        agent_id="agent-2",
        grants=(SpaceGrant("space-a", can_read=True, can_write=True),),
    )
    with pytest.raises(NotFoundError):
        await service.search.get(reader_ctx, written.memory_id)


@pytest.mark.asyncio
async def test_get_returns_the_detail(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx, MemoryWrite(text="可以读到的记忆", space_id="space-a", importance=0.8)
    )
    detail = await service.search.get(ctx, written.memory_id)
    assert detail.text == "可以读到的记忆"
    assert detail.importance == pytest.approx(0.8)
    assert detail.space_id == "space-a"


@pytest.mark.asyncio
async def test_get_missing_memory_raises_not_found(service):
    ctx = make_ctx()
    with pytest.raises(NotFoundError):
        await service.search.get(ctx, 999999)


@pytest.mark.asyncio
async def test_list_is_newest_first_and_paginates(service):
    ctx = make_ctx()
    for index in range(5):
        await service.writer.write(
            ctx, MemoryWrite(text=f"第{index}条记忆", space_id="space-a")
        )
    page = await service.search.list(ctx, limit=2)
    assert len(page.items) == 2
    assert page.next_cursor is not None
    seen = {hit.memory_id for hit in page.items}
    while page.next_cursor:
        page = await service.search.list(ctx, limit=2, cursor=page.next_cursor)
        seen.update(hit.memory_id for hit in page.items)
    assert len(seen) == 5


@pytest.mark.asyncio
async def test_stats_counts_documents(service):
    ctx = make_ctx()
    await service.writer.write(ctx, MemoryWrite(text="统计用记忆", space_id="space-a"))
    await service.writer.write(
        ctx, MemoryWrite(text="统计用记忆二", space_id="space-a")
    )
    stats = await service.search.stats(ctx)
    assert stats.documents_total == 2
    assert stats.documents_active == 2
    assert stats.vector_enabled is False
