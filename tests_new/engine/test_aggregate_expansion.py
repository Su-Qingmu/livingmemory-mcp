"""P1 aggregate multi-hop: intent gate, entity second hop, noise cap."""

from __future__ import annotations

import pytest
from livingmemory.engine.aggregate import extract_entities, has_aggregate_intent
from livingmemory.ports.types import MemoryHit, MemoryWrite

from tests_new.engine.conftest import make_ctx


def test_intent_detection():
    assert has_aggregate_intent("汤团的项圈前前后后起过哪几个名字")
    assert has_aggregate_intent("我在米朵那儿试的新东西一共有几样")
    assert has_aggregate_intent("how many times did we meet in total")
    assert not has_aggregate_intent("汤团的项圈叫什么名字")
    assert not has_aggregate_intent("那次换尾插花了多少钱")


def test_entity_extraction_prefers_metadata_and_recurring():
    hits = [
        MemoryHit(
            memory_id=1,
            text="汤团的铃铛项圈叫小铃铛",
            metadata={"topics": ["铃铛项圈"]},
        ),
        MemoryHit(memory_id=2, text="铃铛项圈后来改名了，汤团不太习惯"),
        MemoryHit(memory_id=3, text="今天给汤团洗了澡"),
    ]
    entities = extract_entities(hits, "项圈起过哪几个名字")
    assert entities
    assert "铃铛项圈" in entities or "汤团" in entities
    assert all(e not in "项圈起过哪几个名字" for e in entities)


@pytest.mark.asyncio
async def test_second_hop_pulls_scattered_evidence(service):
    ctx = make_ctx()
    ids = []
    for text in (
        "汤团的铃铛项圈我给它起名叫小铃铛",
        "汤团的铃铛项圈后来改成叫叮当",
        "汤团的铃铛项圈又换了个名字叫小满",
        "今天天气不错，带汤团出门散步",
        "晚饭做了番茄炒蛋，味道还行",
    ):
        result = await service.writer.write(
            ctx, MemoryWrite(text=text, space_id="space-a")
        )
        ids.append(result.memory_id)
    result = await service.recall.recall(
        ctx, "汤团的铃铛项圈前前后后起过哪几个名字", k=5, space_ids=("space-a",)
    )
    got = {hit.memory_id for hit in result.hits}
    assert set(ids[:3]) <= got
    assert len(result.hits) <= 5  # k is not inflated


@pytest.mark.asyncio
async def test_non_aggregate_query_not_expanded(service):
    ctx = make_ctx()
    for text in ("汤团的铃铛项圈叫小铃铛", "汤团的铃铛项圈改成叫叮当"):
        await service.writer.write(ctx, MemoryWrite(text=text, space_id="space-a"))
    result = await service.recall.recall(
        ctx, "汤团的项圈叫什么", k=5, space_ids=("space-a",)
    )
    assert "aggregate_expansion" not in result.diagnostics
    assert all(
        "lm_aggregate" not in hit.metadata for hit in result.hits
    )
