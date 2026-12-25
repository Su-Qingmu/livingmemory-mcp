"""WritePort behaviour (W2a)."""

from __future__ import annotations

import pytest

from livingmemory.ports.errors import (
    IdempotencyConflictError,
    InvalidRequestError,
    PermissionDeniedError,
)
from livingmemory.ports.types import MemoryWrite

from .conftest import make_ctx


@pytest.mark.asyncio
async def test_empty_text_is_rejected(service):
    ctx = make_ctx()
    with pytest.raises(InvalidRequestError):
        await service.writer.write(ctx, MemoryWrite(text="   ", space_id="space-a"))


@pytest.mark.asyncio
async def test_write_without_grant_is_denied(service):
    ctx = make_ctx(agent_id="agent-x", grants=(), default_space_id=None)
    with pytest.raises(PermissionDeniedError):
        await service.writer.write(
            ctx, MemoryWrite(text="越权写入", space_id="space-a")
        )


@pytest.mark.asyncio
async def test_idempotent_replay_returns_the_first_result(service):
    ctx = make_ctx()
    first = await service.writer.write(
        ctx,
        MemoryWrite(text="幂等写入的记忆", space_id="space-a"),
        idempotency_key="key-1",
    )
    replay = await service.writer.write(
        ctx,
        MemoryWrite(text="幂等写入的记忆", space_id="space-a"),
        idempotency_key="key-1",
    )
    assert replay.idempotent_replay is True
    assert replay.memory_id == first.memory_id
    assert replay.doc_id == first.doc_id


@pytest.mark.asyncio
async def test_idempotency_key_with_different_payload_conflicts(service):
    ctx = make_ctx()
    await service.writer.write(
        ctx,
        MemoryWrite(text="第一份载荷", space_id="space-a"),
        idempotency_key="key-2",
    )
    with pytest.raises(IdempotencyConflictError):
        await service.writer.write(
            ctx,
            MemoryWrite(text="第二份载荷", space_id="space-a"),
            idempotency_key="key-2",
        )


@pytest.mark.asyncio
async def test_update_rebuilds_the_fts_row(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx, MemoryWrite(text="原始的记忆文本", space_id="space-a")
    )
    await service.writer.update(ctx, written.memory_id, _patch(text="更新后的记忆文本"))

    old_hits = await service.recall.recall(ctx, "原始", k=5)
    assert written.memory_id not in [hit.memory_id for hit in old_hits.hits]
    new_hits = await service.recall.recall(ctx, "更新后", k=5)
    assert written.memory_id in [hit.memory_id for hit in new_hits.hits]


def _patch(**kwargs):
    from livingmemory.ports.types import MemoryPatch

    return MemoryPatch(**kwargs)


@pytest.mark.asyncio
async def test_forget_removes_the_row_from_recall(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx, MemoryWrite(text="待删除的记忆内容", space_id="space-a")
    )
    changed = await service.writer.forget(ctx, [written.memory_id])
    assert changed == 1
    result = await service.recall.recall(ctx, "删除", k=5)
    assert written.memory_id not in [hit.memory_id for hit in result.hits]


@pytest.mark.asyncio
async def test_supersede_keeps_the_old_row(service):
    ctx = make_ctx()
    old = await service.writer.write(
        ctx, MemoryWrite(text="旧记忆", space_id="space-a")
    )
    new = await service.writer.write(
        ctx, MemoryWrite(text="新记忆", space_id="space-a")
    )
    await service.writer.supersede(ctx, old.memory_id, by_memory_id=new.memory_id)
    detail = await service.search.get(ctx, old.memory_id)
    assert detail.status == "superseded"
    assert detail.superseded_by == new.memory_id
    assert detail.tx_to is not None
