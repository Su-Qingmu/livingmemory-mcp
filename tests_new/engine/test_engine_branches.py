"""Engine branch tests: the filters and write paths the closed loop misses (W2a)."""

from __future__ import annotations

import time

import pytest

from livingmemory.ports.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
)
from livingmemory.ports.types import MemoryPatch, MemoryWrite, SearchSpec, TimeRange

from .conftest import make_ctx
from .test_retrieval_algorithms import FakeVectorIndex


@pytest.mark.asyncio
async def test_search_applies_the_time_range(service):
    ctx = make_ctx()
    old = await service.writer.write(
        ctx, MemoryWrite(text="很久以前的记忆内容", space_id="space-a")
    )
    # age the row itself: the time range filter reads the physical created_at
    await service.store.update_fields(
        old.memory_id, {"created_at": time.time() - 86400 * 30}
    )
    await service.writer.write(
        ctx, MemoryWrite(text="刚刚写入的记忆内容", space_id="space-a")
    )

    result = await service.search.search(
        ctx,
        SearchSpec(
            query="记忆内容",
            k=10,
            routes=("bm25",),
            time_range=TimeRange(start=time.time() - 3600),
        ),
    )
    assert old.memory_id not in [hit.memory_id for hit in result.hits]


@pytest.mark.asyncio
async def test_search_drops_excluded_ids(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx, MemoryWrite(text="可以被排除的记忆", space_id="space-a")
    )
    result = await service.search.search(
        ctx,
        SearchSpec(
            query="排除", k=5, routes=("bm25",), exclude_ids=(written.memory_id,)
        ),
    )
    assert written.memory_id not in [hit.memory_id for hit in result.hits]


@pytest.mark.asyncio
async def test_search_truncates_to_the_token_budget(service):
    ctx = make_ctx()
    for index in range(4):
        await service.writer.write(
            ctx, MemoryWrite(text=f"预算测试的记忆内容第{index}条", space_id="space-a")
        )
    result = await service.search.search(
        ctx,
        SearchSpec(query="预算测试", k=4, routes=("bm25",), budget_tokens=6),
    )
    assert 0 < len(result.hits) < 4


@pytest.mark.asyncio
async def test_search_can_include_superseded_rows(service):
    ctx = make_ctx()
    old = await service.writer.write(
        ctx, MemoryWrite(text="被取代但仍可见的记忆", space_id="space-a")
    )
    new = await service.writer.write(
        ctx, MemoryWrite(text="取代它的新记忆", space_id="space-a")
    )
    await service.writer.supersede(ctx, old.memory_id, by_memory_id=new.memory_id)

    without = await service.search.search(
        ctx, SearchSpec(query="可见", k=10, routes=("bm25",))
    )
    assert old.memory_id not in [hit.memory_id for hit in without.hits]

    with_superseded = await service.search.search(
        ctx, SearchSpec(query="可见", k=10, routes=("bm25",), include_superseded=True)
    )
    assert old.memory_id in [hit.memory_id for hit in with_superseded.hits]


@pytest.mark.asyncio
async def test_recent_returns_the_newest_rows_without_scores(service):
    ctx = make_ctx()
    for index in range(3):
        await service.writer.write(
            ctx, MemoryWrite(text=f"最近记忆第{index}条", space_id="space-a")
        )
    result = await service.recall.recent(ctx, limit=2)
    assert len(result.hits) == 2
    assert all(hit.score is None for hit in result.hits)
    assert result.degraded is True


@pytest.mark.asyncio
async def test_stats_reports_the_vector_index_when_enabled(tmp_path):
    from livingmemory.engine.service import MemoryService
    from livingmemory.kernel.text_processor import TextProcessor
    from livingmemory.ports.types import VectorHit

    index = FakeVectorIndex([VectorHit(memory_id=1, score=0.9)])
    svc = MemoryService(
        str(tmp_path / "stats.db"),
        text_processor=TextProcessor(tokenizer="builtin"),
        vector_index=index,
    )
    await svc.initialize()
    try:
        ctx = make_ctx()
        await svc.writer.write(
            ctx, MemoryWrite(text="统计用的记忆", space_id="space-a")
        )
        stats = await svc.search.stats(ctx)
        assert stats.vector_enabled is True
        assert stats.vector_count == 1
        assert stats.vector_generation == 7
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_update_changes_importance_status_and_metadata(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx, MemoryWrite(text="可更新的记忆内容", space_id="space-a")
    )
    await service.writer.update(
        ctx,
        written.memory_id,
        MemoryPatch(importance=0.9, topics=["主题"], metadata={"tag": "x"}),
    )
    detail = await service.search.get(ctx, written.memory_id)
    assert detail.importance == pytest.approx(0.9)
    assert detail.metadata["topics"] == ["主题"]
    assert detail.metadata["tag"] == "x"
    assert detail.metadata["importance"] == pytest.approx(0.9)


@pytest.mark.asyncio
async def test_update_rejects_an_out_of_range_importance(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx, MemoryWrite(text="范围校验的记忆", space_id="space-a")
    )
    with pytest.raises(InvalidRequestError):
        await service.writer.update(ctx, written.memory_id, MemoryPatch(importance=1.5))
    with pytest.raises(InvalidRequestError):
        await service.writer.update(ctx, written.memory_id, MemoryPatch(confidence=2.0))


@pytest.mark.asyncio
async def test_update_on_a_superseded_row_needs_reindex(service):
    ctx = make_ctx()
    old = await service.writer.write(
        ctx, MemoryWrite(text="被取代的记忆", space_id="space-a")
    )
    new = await service.writer.write(
        ctx, MemoryWrite(text="新记忆", space_id="space-a")
    )
    await service.writer.supersede(ctx, old.memory_id, by_memory_id=new.memory_id)
    with pytest.raises(ConflictError):
        await service.writer.update(
            ctx, old.memory_id, MemoryPatch(text="试图修改", reindex=False)
        )
    result = await service.writer.update(
        ctx, old.memory_id, MemoryPatch(text="允许修改", reindex=True)
    )
    assert result.action == "updated"


@pytest.mark.asyncio
async def test_supersede_requires_both_rows(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx, MemoryWrite(text="孤立的记忆", space_id="space-a")
    )
    with pytest.raises(NotFoundError):
        await service.writer.supersede(ctx, written.memory_id, by_memory_id=999999)


@pytest.mark.asyncio
async def test_archive_and_forget_are_idempotent(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx, MemoryWrite(text="归档与删除的记忆", space_id="space-a")
    )
    assert await service.writer.archive(ctx, [written.memory_id]) == 1
    assert await service.writer.archive(ctx, [written.memory_id]) == 0
    assert await service.writer.forget(ctx, [written.memory_id]) == 1
    assert await service.writer.forget(ctx, [written.memory_id]) == 0


@pytest.mark.asyncio
async def test_write_rejects_an_inverted_valid_range(service):
    ctx = make_ctx()
    with pytest.raises(InvalidRequestError):
        await service.writer.write(
            ctx,
            MemoryWrite(
                text="时间区间颠倒的记忆",
                space_id="space-a",
                valid_from=100.0,
                valid_to=50.0,
            ),
        )


@pytest.mark.asyncio
async def test_list_rejects_an_out_of_range_limit(service):
    ctx = make_ctx()
    with pytest.raises(InvalidRequestError):
        await service.search.list(ctx, limit=0)
    with pytest.raises(InvalidRequestError):
        await service.search.list(ctx, limit=101)
    with pytest.raises(InvalidRequestError):
        await service.search.list(ctx, cursor="not-a-cursor")
