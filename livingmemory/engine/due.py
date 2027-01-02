"""Deterministic commitment / due-date extraction (P1, presentation layer).

This is orchestration metadata, not a memory-algorithm change: extraction
only *annotates* a memory with ``metadata["lm_due"]`` entries so recall can
surface commitments that fall due today / tomorrow.  No ranking parameter,
TTL or decay rule is touched.

Design rules (false positives are the enemy - a wrong "due today" reminder
is worse than a missed one):

* a date alone is never enough; the same sentence must carry a commitment
  cue (提醒/记得/截止/预约/要交/deadline/remind/...);
* hypothetical (如果/假如/if), cancelled (取消/不用了/cancelled) and
  already-done (已经...了/done) sentences are skipped;
* when the text carries speaker markers (``用户：`` / ``助手：``) only the
  user segments are scanned - assistant suggestions are not commitments;
* relative dates anchor at ``observed_at`` when given, else at an embedded
  ISO timestamp in the text, else at write time.  The anchor timezone is
  kept on each entry so "today" is judged in the speaker's timezone.

An LLM extractor may be injected later; the deterministic path is the
default and the only one wired in (no provider call, no cost).
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

MAX_DUE_PER_MEMORY = 5

_CUE_RE = re.compile(
    r"提醒|记得|别忘|不要忘|约定|答应|说好|截止|到期|期限|预约|报名|"
    r"要交|得交|交作业|交报告|交房租|还款|缴费|交费|开会|会议|面试|考试|"
    r"体检|复查|取快递|取件|送去|送到|去拿|还书|还钱|付尾款|付款|"
    r"生日|纪念日|出发|航班|火车|高铁|check-?in|入住|退房|"
    r"约了|约好|碰头|见面|打算|计划|实习|表演|上台|寄给|寄出|提交|"
    r"交一份|交个|要去|得去|别主动|别问|满一百|"
    r"remind|deadline|due\b|appointment|scheduled|submit|pay\b|meeting|"
    r"don't forget|do not forget|remember to",
    re.IGNORECASE,
)
_SKIP_RE = re.compile(
    r"如果|假如|要是|万一|取消|不用了|不去了|改期|推迟|已经[^。！？\n]{0,12}了|"
    r"cancelled|canceled|postponed|already done|if we|if i",
    re.IGNORECASE,
)
_ISO_TS_RE = re.compile(
    r"(\d{4})-(\d{1,2})-(\d{1,2})[T ](\d{1,2}):(\d{2})(?::(\d{2}))?"
    r"\s*(Z|[+-]\d{2}:?\d{2})?"
)
_SENTENCE_RE = re.compile(r"[^。！？!?\n;；，,、]+[。！？!?;；，,、]?")

_CN_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}
_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_EN_WEEKDAY = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}
_EN_MONTH = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


# Lunar festival dates (Gregorian) - deterministic lookup, 2025-2028.
_FESTIVALS: dict[str, dict[int, date]] = {
    "春节": {
        2025: date(2025, 1, 29),
        2026: date(2026, 2, 17),
        2027: date(2027, 2, 6),
        2028: date(2028, 1, 26),
    },
    "除夕": {
        2025: date(2025, 1, 28),
        2026: date(2026, 2, 16),
        2027: date(2027, 2, 5),
        2028: date(2028, 1, 25),
    },
    "元宵": {
        2025: date(2025, 2, 12),
        2026: date(2026, 3, 3),
        2027: date(2027, 2, 20),
        2028: date(2028, 2, 9),
    },
    "端午": {
        2025: date(2025, 5, 31),
        2026: date(2026, 6, 19),
        2027: date(2027, 6, 9),
        2028: date(2028, 5, 28),
    },
    "七夕": {
        2025: date(2025, 8, 29),
        2026: date(2026, 8, 19),
        2027: date(2027, 8, 8),
        2028: date(2028, 8, 26),
    },
    "中秋": {
        2025: date(2025, 10, 6),
        2026: date(2026, 9, 25),
        2027: date(2027, 9, 15),
        2028: date(2028, 10, 3),
    },
    "重阳": {
        2025: date(2025, 10, 29),
        2026: date(2026, 10, 18),
        2027: date(2027, 10, 8),
        2028: date(2028, 10, 26),
    },
}


def _cn_number(raw: str) -> int | None:
    raw = raw.strip()
    if raw.isdigit():
        return int(raw)
    if raw in _CN_DIGITS:
        return _CN_DIGITS[raw]
    if raw.startswith("十") and len(raw) == 2 and raw[1] in _CN_DIGITS:
        return 10 + _CN_DIGITS[raw[1]]
    if raw.endswith("十") and len(raw) == 2 and raw[0] in _CN_DIGITS:
        return _CN_DIGITS[raw[0]] * 10
    if len(raw) == 3 and raw[1] == "十":
        return _CN_DIGITS.get(raw[0], 0) * 10 + _CN_DIGITS.get(raw[2], 0)
    return None


def parse_anchor(
    text: str,
    observed_at: float | None,
    now: float,
    tz_offset_minutes: int | None = None,
) -> datetime:
    """Anchor datetime (tz-aware) for relative dates in ``text``.

    An embedded ISO timestamp carries its own offset and wins; otherwise
    the configured speaker offset (``timezone_offset_minutes``) applies,
    falling back to the server-local timezone.
    """
    configured = (
        timezone(timedelta(minutes=int(tz_offset_minutes)))
        if tz_offset_minutes is not None
        else _local_tz()
    )
    if observed_at is not None:
        return datetime.fromtimestamp(observed_at, tz=timezone.utc).astimezone(
            configured
        )
    match = _ISO_TS_RE.search(text or "")
    if match:
        year, month, day, hour, minute = (int(match.group(i)) for i in range(1, 6))
        second = int(match.group(6) or 0)
        tz = _parse_tz(match.group(7))
        try:
            return datetime(year, month, day, hour, minute, second, tzinfo=tz)
        except ValueError:
            pass
    return datetime.fromtimestamp(now, tz=timezone.utc).astimezone(configured)


def _local_tz() -> timezone:
    offset = datetime.now().astimezone().utcoffset() or timedelta(0)
    return timezone(offset)


def _parse_tz(raw: str | None) -> timezone:
    if not raw:
        return _local_tz()
    if raw == "Z":
        return timezone.utc
    sign = 1 if raw[0] == "+" else -1
    digits = raw[1:].replace(":", "")
    hours, minutes = int(digits[:2]), int(digits[2:4])
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


def _user_segments(text: str) -> str:
    """Only user-spoken segments when speaker markers are present."""
    if "用户：" not in text and "用户:" not in text:
        return text
    parts = re.split(r"(用户[：:]|助手[：:]|assistant[：:]|user[：:])", text)
    kept: list[str] = []
    speaker = None
    for part in parts:
        if part in ("用户：", "用户:", "user：", "user:"):
            speaker = "user"
            continue
        if part in ("助手：", "助手:", "assistant：", "assistant:"):
            speaker = "assistant"
            continue
        if speaker == "user":
            kept.append(part)
    return "\n".join(kept) if kept else text


def _next_weekday(anchor: date, weekday: int, *, next_week: bool) -> date:
    delta = (weekday - anchor.weekday()) % 7
    if next_week:
        delta += 7 if delta == 0 or weekday <= anchor.weekday() else 0
        # "下周X" from Mon-Fri usually means the coming week's X; when X is
        # still ahead this week some speakers mean this week - take the
        # later reading only when X already passed this week.
        if weekday > anchor.weekday():
            delta = weekday - anchor.weekday() + 7
    elif delta == 0:
        delta = 7  # bare "周五" said on Friday means next Friday, not today
    return anchor + timedelta(days=delta)


def _dates_in_sentence(sentence: str, anchor: datetime) -> list[date]:
    today = anchor.date()
    found: list[date] = []

    def add(value: date | None) -> None:
        if value is not None and value not in found:
            found.append(value)

    # Absolute ISO / Chinese dates.
    for m in re.finditer(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?", sentence):
        try:
            add(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            continue
    # Month/day without year: this year, rolling to next year if past.
    for m in re.finditer(r"(?<!\d)(\d{1,2})月(\d{1,2})[日号]", sentence):
        try:
            candidate = date(today.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            continue
        if candidate < today - timedelta(days=1):
            try:
                candidate = date(today.year + 1, candidate.month, candidate.day)
            except ValueError:
                continue
        add(candidate)
    # English month names.
    for m in re.finditer(
        r"\b(january|february|march|april|may|june|july|august|september|"
        r"october|november|december|jan|feb|mar|apr|jun|jul|aug|sept?|oct|"
        r"nov|dec)\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?",
        sentence,
        re.IGNORECASE,
    ):
        month = _EN_MONTH[m.group(1).lower()]
        year = int(m.group(3)) if m.group(3) else today.year
        try:
            candidate = date(year, month, int(m.group(2)))
        except ValueError:
            continue
        if not m.group(3) and candidate < today - timedelta(days=1):
            candidate = date(year + 1, month, candidate.day)
        add(candidate)

    # Relative day words.
    for word, delta in (
        ("大后天", 3),
        ("后天", 2),
        ("明天", 1),
        ("明早", 1),
        ("明晚", 1),
        ("今晚", 0),
        ("tomorrow", 1),
        ("tonight", 0),
    ):
        if word in sentence.lower():
            add(today + timedelta(days=delta))
    for m in re.finditer(r"([0-9一二两三四五六七八九十]{1,3})\s*天后", sentence):
        n = _cn_number(m.group(1))
        if n is not None and 0 < n <= 366:
            add(today + timedelta(days=n))
    for m in re.finditer(r"\bin\s+(\d{1,3})\s+days?\b", sentence, re.IGNORECASE):
        n = int(m.group(1))
        if 0 < n <= 366:
            add(today + timedelta(days=n))
    for m in re.finditer(r"([0-9一二两三四五六七八九十]{1,3})\s*周后", sentence):
        n = _cn_number(m.group(1))
        if n is not None and 0 < n <= 52:
            add(today + timedelta(days=7 * n))

    # Weekdays.
    for m in re.finditer(
        r"(下下周|下周|下星期|这周|本周|(?<!上)周|(?<!上)星期)([一二三四五六日天])",
        sentence,
    ):
        prefix, weekday = m.group(1), _WEEKDAY[m.group(2)]
        if prefix == "下下周":
            add(_next_weekday(today, weekday, next_week=True) + timedelta(days=7))
        elif prefix in ("下周", "下星期"):
            add(_next_weekday(today, weekday, next_week=True))
        elif prefix in ("这周", "本周"):
            delta = (weekday - today.weekday()) % 7
            add(today + timedelta(days=delta))
        else:
            add(_next_weekday(today, weekday, next_week=False))
    for m in re.finditer(
        r"\b(next\s+)?(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
        sentence,
        re.IGNORECASE,
    ):
        weekday = _EN_WEEKDAY[m.group(2).lower()]
        add(_next_weekday(today, weekday, next_week=bool(m.group(1))))

    # Day-of-month ("15号截止"): this month, rolling forward if past.
    if not found:
        for m in re.finditer(r"(?<![\d月])(\d{1,2})[号日](?![\d])", sentence):
            day = int(m.group(1))
            if not 1 <= day <= 31:
                continue
            year, month = today.year, today.month
            for _ in range(2):
                try:
                    candidate = date(year, month, day)
                except ValueError:
                    candidate = None
                if candidate is not None and candidate >= today:
                    add(candidate)
                    break
                month += 1
                if month > 12:
                    month, year = 1, year + 1
    # Next/this month day-of-month (Arabic or Chinese numerals).
    for m in re.finditer(
        r"(下个月|下月|这个月|本月)([0-9一二三四五六七八九十]{1,3})[号日]", sentence
    ):
        day = _cn_number(m.group(2))
        if day is None or not 1 <= day <= 31:
            continue
        year, month = today.year, today.month
        if m.group(1) in ("下个月", "下月"):
            month += 1
            if month > 12:
                month, year = 1, year + 1
        try:
            add(date(year, month, day))
        except ValueError:
            continue
    # Lunar festivals (deterministic table; next occurrence on/after anchor).
    for name, month_day in _FESTIVALS.items():
        if name in sentence:
            for year in (today.year, today.year + 1):
                candidate = month_day.get(year)
                if candidate is not None and candidate >= today:
                    add(candidate)
                    break
    if "月底" in sentence:
        if today.month == 12:
            add(date(today.year, 12, 31))
        else:
            add(date(today.year, today.month + 1, 1) - timedelta(days=1))
    return found


def extract_due(
    text: str,
    *,
    observed_at: float | None = None,
    now: float,
    extra_texts: tuple[str, ...] = (),
    tz_offset_minutes: int | None = None,
) -> list[dict[str, Any]]:
    """Extract commitment due entries from one memory text.

    Returns ``[{due_date, due_at, commitment, anchor_date,
    tz_offset_minutes, source}]`` capped at :data:`MAX_DUE_PER_MEMORY`.
    Past dates (before the anchor day) are dropped: surfacing them would
    be a false reminder about something already over when spoken.
    """
    anchor = parse_anchor(text, observed_at, now, tz_offset_minutes)
    offset_minutes = int((anchor.utcoffset() or timedelta(0)).total_seconds() // 60)
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    sources = [_user_segments(text), *extra_texts]
    for source in sources:
        for raw in _SENTENCE_RE.findall(source or ""):
            sentence = raw.strip()
            if len(sentence) < 4 or not _CUE_RE.search(sentence):
                continue
            if _SKIP_RE.search(sentence):
                continue
            if (
                sentence.rstrip("。！？!?").endswith(("吗", "么"))
                and "提醒" not in sentence
            ):
                continue  # a question about a plan is not a commitment
            for due in _dates_in_sentence(sentence, anchor):
                if due < anchor.date():
                    continue
                key = (due.isoformat(), sentence[:80])
                if key in seen:
                    continue
                seen.add(key)
                due_at = datetime(
                    due.year, due.month, due.day, tzinfo=anchor.tzinfo
                ).timestamp()
                entry = {
                    "due_date": due.isoformat(),
                    "due_at": due_at,
                    "commitment": sentence[:200],
                    "anchor_date": anchor.date().isoformat(),
                    "tz_offset_minutes": offset_minutes,
                    "source": "deterministic",
                }
                if re.search(r"每(周|星期)[一二三四五六日天]", sentence):
                    entry["recurrence"] = "weekly"
                entries.append(entry)
                if len(entries) >= MAX_DUE_PER_MEMORY:
                    return entries
    return entries


_DUE_INTENT_RE = re.compile(
    r"今天|今日|待办|提醒|到期|截止|安排|计划|日程|有什么事|要做什么|"
    r"today|due|todo|to-do|remind|schedule|agenda",
    re.IGNORECASE,
)


def has_due_intent(query: str) -> bool:
    return bool(_DUE_INTENT_RE.search(query or ""))


def due_relation(entry: dict[str, Any], now: float) -> str | None:
    """'overdue' | 'due_today' | 'due_tomorrow' | 'upcoming' | None.

    Judged on calendar dates in the entry's own timezone, so a commitment
    made in +08:00 surfaces on the +08:00 date even from a UTC server.
    """
    try:
        due = date.fromisoformat(str(entry.get("due_date")))
    except (ValueError, TypeError):
        return None
    offset = entry.get("tz_offset_minutes")
    tz = (
        timezone(timedelta(minutes=int(offset)))
        if isinstance(offset, (int, float)) and not isinstance(offset, bool)
        else _local_tz()
    )
    today = datetime.fromtimestamp(now, tz=timezone.utc).astimezone(tz).date()
    if entry.get("recurrence") == "weekly" and due < today:
        # Roll a recurring weekly commitment to its next occurrence.
        weeks = (today - due).days // 7
        due = due + timedelta(days=7 * weeks)
        if due < today:
            due = due + timedelta(days=7)
    delta = (due - today).days
    if delta < 0:
        return "overdue"
    if delta == 0:
        return "due_today"
    if delta == 1:
        return "due_tomorrow"
    return "upcoming"


_GREETING_RE = re.compile(
    r"^\s*(早|早上好|上午好|下午好|晚上好|晚安|你好|在吗|刚醒|洗完澡|"
    r"好困|想睡|hi\b|hello\b|hey\b|good morning|good night)",
    re.IGNORECASE,
)
_INTERROGATIVE_RE = re.compile(
    r"什么|怎么|为什么|哪|吗|多少|几|谁|何时|when|what|how|which|who"
)


def should_surface_due(query: str) -> bool:
    """Proactive surfacing gate: greetings / due intent / short non-questions.

    A topical question must not have its evidence displaced by an
    unrelated reminder; greetings and check-ins are where proactive
    surfacing belongs.
    """
    text = (query or "").strip()
    if not text:
        return False
    if has_due_intent(text) or _GREETING_RE.search(text):
        return True
    return len(text) <= 30 and not _INTERROGATIVE_RE.search(text)
