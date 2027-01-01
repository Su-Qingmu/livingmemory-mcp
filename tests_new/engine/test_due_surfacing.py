"""P1 due surfacing: extraction gates + recall injection (incl. no-false-fire)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from livingmemory.engine.due import due_relation, extract_due
from livingmemory.ports.types import MemoryWrite
from tests_new.engine.conftest import make_ctx

TZ8 = timezone(timedelta(hours=8))
# Anchor: 2026-09-01 22:41 +08:00 (a Tuesday).
ANCHOR = datetime(2026, 9, 1, 22, 41, tzinfo=TZ8)


def _extract(text: str):
    return extract_due(
        text,
        observed_at=ANCHOR.timestamp(),
        now=ANCHOR.timestamp(),
        tz_offset_minutes=480,
    )


def test_relative_tomorrow_with_cue():
    entries = _extract("提醒我明天交房租")
    assert [e["due_date"] for e in entries] == ["2026-09-02"]
    assert entries[0]["tz_offset_minutes"] == 480


def test_absolute_and_month_day():
    assert _extract("记得9月5日去体检")[0]["due_date"] == "2026-09-05"
    assert _extract("2026年10月3日截止报名")[0]["due_date"] == "2026-10-03"
    # Past month/day rolls to next year (birthday-style).
    assert _extract("妈妈生日是8月20日，记得提前买礼物")[0]["due_date"] == "2027-08-20"


def test_weekday_and_days_later():
    # 2026-09-01 is Tuesday; bare 周五 -> 2026-09-04, 下周五 -> 2026-09-11.
    assert _extract("周五开会，记得带材料")[0]["due_date"] == "2026-09-04"
    assert _extract("下周五开会，记得带材料")[0]["due_date"] == "2026-09-11"
    assert _extract("三天后提醒我还书")[0]["due_date"] == "2026-09-04"
    assert _extract("remind me in 3 days to submit the form")[0]["due_date"] == (
        "2026-09-04"
    )


def test_no_cue_no_extraction():
    assert _extract("明天天气不错") == []
    assert _extract("我昨天去了9月5日开业的那家店") == []
    assert _extract("这本书讲的是2026年10月3日的故事") == []


def test_hypothetical_cancelled_done_questions_skipped():
    assert _extract("如果明天开会记得叫我") == []
    assert _extract("明天的会议取消了，不用提醒我") == []
    assert _extract("已经把明天的房租交了") == []
    assert _extract("明天去体检吗") == []


def test_assistant_segment_not_a_commitment():
    text = "[turn 9] 2026-09-01T22:41:00+08:00 用户：今天好累 助手：记得明天交房租哦"
    assert _extract(text) == []
    text2 = "[turn 9] 2026-09-01T22:41:00+08:00 用户：提醒我明天交房租 助手：好的"
    entries = _extract(text2)
    assert [e["due_date"] for e in entries] == ["2026-09-02"]


def test_embedded_timestamp_anchors_relative_dates():
    text = "2026-12-24T10:00:00+08:00 用户：提醒我后天出发"
    entries = extract_due(text, now=ANCHOR.timestamp())
    assert entries[0]["due_date"] == "2026-12-26"
    assert entries[0]["anchor_date"] == "2026-12-24"


def test_due_relation_uses_entry_timezone():
    entry = {"due_date": "2026-09-02", "tz_offset_minutes": 480}
    # 2026-09-01 17:00 UTC is already 2026-09-02 01:00 in +08:00.
    moment = datetime(2026, 9, 1, 17, 0, tzinfo=timezone.utc).timestamp()
    assert due_relation(entry, moment) == "due_today"
    earlier = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc).timestamp()
    assert due_relation(entry, earlier) == "due_tomorrow"


@pytest.mark.asyncio
async def test_recall_surfaces_due_today_on_greeting(service):
    ctx = make_ctx()
    written = await service.writer.write(
        ctx,
        MemoryWrite(
            text="提醒我明天交房租",
            space_id="space-a",
            observed_at=ANCHOR.timestamp(),
        ),
    )
    await service.writer.write(
        ctx, MemoryWrite(text="汤团喜欢趴在胸口睡觉", space_id="space-a")
    )
    due_day = datetime(2026, 9, 2, 8, 0, tzinfo=TZ8).timestamp()
    result = await service.recall.recall(
        ctx, "早啊", k=5, space_ids=("space-a",), now=due_day
    )
    assert result.hits[0].memory_id == written.memory_id
    surface = result.hits[0].metadata["lm_due_surface"]
    assert surface["relation"] == "due_today"
    assert surface["due_date"] == "2026-09-02"
    assert result.diagnostics["due_surfaced"] == 1


@pytest.mark.asyncio
async def test_no_due_control_day_surfaces_nothing(service):
    """Ordinary day with nothing due: no reminder may be injected."""
    ctx = make_ctx()
    await service.writer.write(
        ctx,
        MemoryWrite(
            text="提醒我明天交房租",
            space_id="space-a",
            observed_at=ANCHOR.timestamp(),
        ),
    )
    # A week later, plain greeting: overdue must NOT proactively fire.
    later = datetime(2026, 9, 9, 8, 0, tzinfo=TZ8).timestamp()
    result = await service.recall.recall(
        ctx, "早啊", k=5, space_ids=("space-a",), now=later
    )
    assert all("lm_due_surface" not in hit.metadata for hit in result.hits)
    assert "due_surfaced" not in result.diagnostics
    # Same day with explicit due intent: overdue surfaces.
    result2 = await service.recall.recall(
        ctx, "今天有什么待办", k=5, space_ids=("space-a",), now=later
    )
    assert result2.hits[0].metadata["lm_due_surface"]["relation"] == "overdue"


@pytest.mark.asyncio
async def test_due_surfacing_respects_space_and_k(service):
    ctx = make_ctx()
    await service.writer.write(
        ctx,
        MemoryWrite(
            text="提醒我明天交房租",
            space_id="space-a",
            observed_at=ANCHOR.timestamp(),
        ),
    )
    due_day = datetime(2026, 9, 2, 8, 0, tzinfo=TZ8).timestamp()
    # space-b is readable but holds no due item: nothing leaks across.
    result = await service.recall.recall(
        ctx, "早啊", k=1, space_ids=("space-b",), now=due_day
    )
    assert all("lm_due_surface" not in hit.metadata for hit in result.hits)
    result_a = await service.recall.recall(
        ctx, "早啊", k=1, space_ids=("space-a",), now=due_day
    )
    assert len(result_a.hits) == 1
    assert result_a.hits[0].metadata["lm_due_surface"]["relation"] == "due_today"


def test_festival_next_month_and_recurring():
    # Anchor 2026-09-01 (Tue, +08).
    assert _extract("他们队元宵那天要在广场上台表演")[0]["due_date"] == "2027-02-20"
    assert _extract("下个月3号是一诺生日，想寄点甜的给她")[0]["due_date"] == (
        "2026-10-03"
    )
    assert _extract("一诺生日下个月三号，打算寄礼盒")[0]["due_date"] == "2026-10-03"
    assert _extract("约了下周二晚上再视频一次")[0]["due_date"] == "2026-09-08"
    assert _extract("这周日早上八点楼下碰头")[0]["due_date"] == "2026-09-06"
    assert _extract("月底前每人交一份述职小结")[0]["due_date"] == "2026-09-30"
    entries = _extract("她每周三晚上去学校咨询中心实习")
    assert entries[0]["due_date"] == "2026-09-02"
    assert entries[0]["recurrence"] == "weekly"
    # Recurring relation rolls forward to the next Wednesday.
    later = datetime(2026, 9, 16, 9, 0, tzinfo=TZ8).timestamp()
    assert due_relation(entries[0], later) == "due_today"


def test_past_weekday_and_today_narration_not_extracted():
    assert _extract("上周五知遥生日，我都差点忘了") == []
    assert _extract("今天开会发木，中间还夹着改图的事") == []
    assert _extract("今天这一整天，从早上开会到下午改图") == []


@pytest.mark.asyncio
async def test_topical_question_not_displaced_by_due(service):
    ctx = make_ctx()
    await service.writer.write(
        ctx,
        MemoryWrite(
            text="提醒我明天交房租",
            space_id="space-a",
            observed_at=ANCHOR.timestamp(),
        ),
    )
    await service.writer.write(
        ctx, MemoryWrite(text="汤团的铃铛项圈叫小铃铛", space_id="space-a")
    )
    due_day = datetime(2026, 9, 2, 8, 0, tzinfo=TZ8).timestamp()
    result = await service.recall.recall(
        ctx, "汤团的铃铛项圈叫什么名字", k=5, space_ids=("space-a",), now=due_day
    )
    assert all("lm_due_surface" not in hit.metadata for hit in result.hits)
    assert "铃铛项圈" in result.hits[0].text
