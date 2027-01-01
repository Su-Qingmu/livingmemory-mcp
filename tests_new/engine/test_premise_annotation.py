"""P1 premise annotation: mismatch flags + anti-over-questioning gates."""

from __future__ import annotations

import pytest
from livingmemory.engine.premise import (
    annotate_premise,
    extract_values,
    parse_cn_number,
)
from livingmemory.ports.types import MemoryHit, MemoryWrite

from tests_new.engine.conftest import make_ctx


def test_cn_number_parsing():
    assert parse_cn_number("四十六") == 46
    assert parse_cn_number("六十") == 60
    assert parse_cn_number("二十三") == 23
    assert parse_cn_number("一百二十") == 120
    assert parse_cn_number("46") == 46


def test_extract_values_excludes_dates_and_turns():
    values = extract_values(
        "[turn 42] 2026-09-03 拼车去汉中站来回四十六元，一人二十三元"
    )
    assert [(v["value"], v["unit"]) for v in values] == [(46, "元"), (23, "元")]


def test_query_premise_mismatch_flagged():
    hits = [
        MemoryHit(
            memory_id=1,
            text="上次拼车去汉中站来回四十六元，一人二十三元",
        )
    ]
    out, count = annotate_premise(
        "我要给霜霜发拼车明细，去汉中站来回六十元，一人三十元，这样写行吗", hits
    )
    assert count >= 1
    flag = out[0].metadata["lm_premise"][0]
    assert flag["kind"] == "premise_value_mismatch"
    assert flag["material_value"] == 46
    assert "以材料为准" in flag["note"]


def test_matching_premise_not_flagged():
    hits = [MemoryHit(memory_id=1, text="上次拼车去汉中站来回四十六元")]
    out, count = annotate_premise("拼车去汉中站来回四十六元对吗", hits)
    assert count == 0
    assert "lm_premise" not in out[0].metadata


def test_unrelated_values_not_flagged():
    """Different topics sharing a unit must not trigger questioning."""
    hits = [MemoryHit(memory_id=1, text="昨天买菜花了八十元，买了排骨和青菜")]
    out, count = annotate_premise("拼车去汉中站来回六十元行吗", hits)
    assert count == 0


def test_cross_memory_conflict_flagged():
    hits = [
        MemoryHit(memory_id=1, text="换尾插花了八十元，师傅说原厂件"),
        MemoryHit(memory_id=2, text="后来确认换尾插其实花了五十元，不是八十"),
    ]
    out, count = annotate_premise("我换尾插花了多少钱", hits)
    assert count >= 1
    kinds = {flag["kind"] for hit in out for flag in hit.metadata.get("lm_premise", [])}
    assert "material_conflict" in kinds


@pytest.mark.asyncio
async def test_search_annotates_and_diagnostics(service):
    ctx = make_ctx()
    await service.writer.write(
        ctx,
        MemoryWrite(
            text="上次拼车去汉中站来回四十六元，一人二十三元", space_id="space-a"
        ),
    )
    result = await service.recall.recall(
        ctx,
        "拼车去汉中站来回六十元，一人三十元，这样写行吗",
        k=5,
        space_ids=("space-a",),
    )
    assert result.diagnostics.get("premise_flags", 0) >= 1
    assert result.hits[0].metadata["lm_premise"][0]["material_value"] == 46
