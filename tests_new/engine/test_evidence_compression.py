"""P1 evidence compression: sentence trimming, dedupe, token accounting."""

from __future__ import annotations

import pytest

from livingmemory.engine.evidence import compress_text
from livingmemory.ports.types import MemoryWrite
from tests_new.engine.conftest import make_ctx

FILLER = "今天天气不错，风也挺舒服的，出门走了一圈，心情还可以。"
LONG = (
    "[turn 42] 2026-09-03 用户：聊聊汤团的项圈。"
    + FILLER * 6
    + "汤团的铃铛项圈我给它起名叫小铃铛，花了46块钱。"
    + FILLER * 4
    + "后来改成叫叮当，因为小铃铛太普通了。"
    + FILLER * 4
)


def test_short_text_untouched():
    text = "汤团的项圈叫小铃铛。"
    presented, annotation = compress_text(text, "项圈叫什么")
    assert presented == text
    assert annotation is None


def test_long_text_keeps_evidence_drops_filler():
    presented, annotation = compress_text(LONG, "汤团项圈起过哪几个名字")
    assert annotation is not None
    assert "小铃铛" in presented
    assert "叮当" in presented
    assert "46" in presented
    assert len(presented) < len(LONG) * 0.6
    assert annotation["est_tokens_after"] < annotation["est_tokens_before"]
    assert annotation["sentences_kept"] < annotation["sentences_total"]
    # Anchor sentence survives (context / turn marker).
    assert "[turn 42]" in presented


def test_evidence_sentence_presented_first():
    presented, _ = compress_text(LONG, "铃铛项圈花了多少钱")
    first = presented.split(" … ")[0]
    assert "46" in first or "[turn 42]" in first


def test_cross_hit_verbatim_dedupe():
    seen: set[str] = set()
    _, ann1 = compress_text(LONG, "汤团项圈名字", seen_sentences=seen)
    assert ann1 is not None
    presented2, ann2 = compress_text(LONG, "汤团项圈名字", seen_sentences=seen)
    assert ann2 is not None
    # The evidence sentence was already presented by the first hit.
    assert presented2.count("小铃铛，花了46块钱") == 0


@pytest.mark.asyncio
async def test_search_compresses_and_reports_token_impact(service):
    ctx = make_ctx()
    await service.writer.write(ctx, MemoryWrite(text=LONG, space_id="space-a"))
    result = await service.recall.recall(
        ctx, "汤团项圈起过哪几个名字", k=5, space_ids=("space-a",)
    )
    hit = result.hits[0]
    assert hit.metadata["lm_evidence"]["compressed"] is True
    impact = result.diagnostics["evidence_compression"]
    assert impact["hits_compressed"] == 1
    assert impact["est_tokens_after"] < impact["est_tokens_before"]
    # Stored memory is untouched: detail read returns the original text.
    detail = await service.search.get(ctx, hit.memory_id)
    assert detail.text == LONG
