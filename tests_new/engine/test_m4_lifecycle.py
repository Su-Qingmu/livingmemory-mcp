"""M4 completion: conflict supersession + decay scheduler + due backfill."""

from __future__ import annotations

import time

import pytest

from livingmemory.ports.types import MemoryDoc, MemoryWrite
from tests_new.engine.conftest import make_ctx


@pytest.mark.asyncio
async def test_rename_supersedes_old_memory(service):
    ctx = make_ctx()
    old = await service.writer.write(
        ctx, MemoryWrite(text="汤团的铃铛项圈叫小铃铛", space_id="space-a")
    )
    new = await service.writer.write(
        ctx, MemoryWrite(text="汤团的铃铛项圈改成叫叮当了", space_id="space-a")
    )
    assert new.superseded_ids == (old.memory_id,)
    detail = await service.search.get(ctx, old.memory_id)
    assert detail.status == "superseded"
    assert detail.superseded_by == new.memory_id
    # Recall only serves the current name.
    result = await service.recall.recall(
        ctx, "汤团项圈叫什么", k=5, space_ids=("space-a",)
    )
    assert old.memory_id not in {hit.memory_id for hit in result.hits}
    assert new.memory_id in {hit.memory_id for hit in result.hits}


@pytest.mark.asyncio
async def test_value_correction_supersedes(service):
    ctx = make_ctx()
    old = await service.writer.write(
        ctx, MemoryWrite(text="换尾插花了八十元", space_id="space-a")
    )
    new = await service.writer.write(
        ctx, MemoryWrite(text="更正一下，换尾插其实花了五十元", space_id="space-a")
    )
    assert new.superseded_ids == (old.memory_id,)


@pytest.mark.asyncio
async def test_no_change_marker_no_supersession(service):
    ctx = make_ctx()
    old = await service.writer.write(
        ctx, MemoryWrite(text="换尾插花了八十元", space_id="space-a")
    )
    new = await service.writer.write(
        ctx, MemoryWrite(text="今天又去问了换尾插的价格，要五十元", space_id="space-a")
    )
    assert new.superseded_ids == ()
    assert (await service.search.get(ctx, old.memory_id)).status == "active"


@pytest.mark.asyncio
async def test_unrelated_change_does_not_supersede(service):
    ctx = make_ctx()
    old = await service.writer.write(
        ctx, MemoryWrite(text="汤团的铃铛项圈叫小铃铛", space_id="space-a")
    )
    new = await service.writer.write(
        ctx, MemoryWrite(text="我的手机铃声改成叫醒服务的音乐了", space_id="space-a")
    )
    assert new.superseded_ids == ()
    assert (await service.search.get(ctx, old.memory_id)).status == "active"


@pytest.mark.asyncio
async def test_decay_tick_expires_atoms_and_archives_valid(service):
    ctx = make_ctx()
    now = time.time()
    written = await service.writer.write(
        ctx,
        MemoryWrite(
            text="一条带原子的记忆",
            space_id="space-a",
            atoms=(
                {
                    "atom_type": "episodic",
                    "content": "昨天的事",
                    "entities": ["昨天"],
                },
            ),
            valid_to=now - 40 * 86400,
        ),
    )
    assert written.atoms_written == 1
    # Far future: atom past TTL -> expired; doc validity long ended -> archived.
    report = await service.run_lifecycle_tick(now + 400 * 86400)
    assert report["atoms"]["expired"] >= 1
    assert report["archived"] >= 1
    detail = await service.search.get(ctx, written.memory_id, include_atoms=True)
    assert detail.status == "archived"
    assert detail.atoms[0]["status"] == "expired"


@pytest.mark.asyncio
async def test_decay_tick_within_grace_keeps_active(service):
    ctx = make_ctx()
    now = time.time()
    written = await service.writer.write(
        ctx,
        MemoryWrite(text="刚过期的事实", space_id="space-a", valid_to=now - 86400),
    )
    report = await service.run_lifecycle_tick(now)
    assert report["archived"] == 0
    assert (await service.search.get(ctx, written.memory_id)).status == "active"


@pytest.mark.asyncio
async def test_due_backfill_for_legacy_memory(service):
    # Simulate a pre-P1 memory: raw store row without due annotation.
    now = time.time()
    memory_id = await service.store.upsert(
        MemoryDoc(
            doc_id="legacy-1",
            text="提醒我明天交房租",
            created_at=now,
            updated_at=now,
            space_id="space-a",
            tx_from=now,
            metadata={},
        )
    )
    written = type("W", (), {"memory_id": memory_id})()
    report = await service.run_lifecycle_tick()
    assert report["due_backfilled"] >= 1
    doc = await service.store.get(written.memory_id)
    assert doc.metadata["lm_due_scanned"] is True
    assert doc.metadata["lm_due"][0]["commitment"].startswith("提醒我明天交房租")
    # Second tick: already scanned, nothing to backfill.
    report2 = await service.run_lifecycle_tick()
    assert report2["due_backfilled"] == 0


@pytest.mark.asyncio
async def test_long_narrative_does_not_supersede(service):
    ctx = make_ctx()
    old = await service.writer.write(
        ctx, MemoryWrite(text="换尾插花了八十元", space_id="space-a")
    )
    narrative = (
        "今天聊了好多事。" * 40
        + "更正一下，换尾插其实花了五十元。"
        + "后来又聊了别的。" * 20
    )
    new = await service.writer.write(
        ctx, MemoryWrite(text=narrative, space_id="space-a")
    )
    assert new.superseded_ids == ()
    assert (await service.search.get(ctx, old.memory_id)).status == "active"
