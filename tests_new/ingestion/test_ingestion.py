"""M4 ingestion worker tests: all summarizers are mocks, no network."""

from __future__ import annotations

import sqlite3

import pytest

from livingmemory.engine.service import MemoryService
from livingmemory.ingestion import (
    ExtractedMemory,
    IngestionConflictError,
    IngestionWorker,
    OpenAICompatSummarizer,
    SummaryConfig,
    summary_health,
)
from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.ports.context import AgentIdentity, RequestContext, SpaceGrant

MESSAGES = [
    {"role": "user", "content": "我下周三要去南通理工学院参加答辩"},
    {"role": "assistant", "content": "好的，记得带身份证"},
]


class MockSummarizer:
    model = "mock-summary"

    def __init__(self, entries=None):
        self.entries = entries or [
            ExtractedMemory(
                text="苏清沐下周三去南通理工学院参加答辩",
                importance=0.8,
                topics=("答辩",),
            )
        ]
        self.calls = 0
        self.seen = []

    async def summarize(self, messages):
        self.calls += 1
        self.seen.append(messages)
        return list(self.entries)


def make_ctx(namespace: str) -> RequestContext:
    identity = AgentIdentity(
        agent_id="tester",
        token_id="tester",
        grants=(SpaceGrant(namespace, can_read=True, can_write=True),),
        default_space_id=namespace,
    )
    return RequestContext(identity=identity, request_id="req-test")


@pytest.fixture()
async def service(tmp_path):
    svc = MemoryService(
        str(tmp_path / "memory.db"),
        text_processor=TextProcessor(tokenizer="builtin"),
    )
    await svc.initialize()
    try:
        yield svc, str(tmp_path / "memory.db")
    finally:
        await svc.close()


async def test_ingest_process_then_recall(service):
    svc, db_path = service
    summarizer = MockSummarizer()
    worker = IngestionWorker(db_path, svc.writer, summarizer=summarizer, env={})
    await worker.initialize()

    receipt = await worker.ingest_conversation("space-a", MESSAGES, "conv-1")
    assert receipt.status == "pending"
    assert receipt.duplicate is False

    report = await worker.process_pending(limit=10)
    assert report.done == 1
    assert report.failed == 0
    assert report.memories_written == 1
    assert summarizer.calls == 1
    assert summarizer.seen[0][0]["content"] == MESSAGES[0]["content"]

    task = await worker.get_task(receipt.task_id)
    assert task["status"] == "done"
    assert task["result"]["memory_ids"] == list(report.memory_ids)

    result = await svc.recall.recall(
        make_ctx("space-a"), "答辩", k=5, space_ids=("space-a",)
    )
    assert [hit.memory_id for hit in result.hits] == list(report.memory_ids)
    assert "南通理工学院" in result.hits[0].text
    assert result.hits[0].metadata["ingestion_marker"] == "ingestion:space-a:conv-1:0"

    # Namespace isolation: another space sees nothing.
    other = await svc.recall.recall(
        make_ctx("space-b"), "答辩", k=5, space_ids=("space-b",)
    )
    assert other.hits == ()


async def test_duplicate_ingest_does_not_duplicate_memories(service):
    svc, db_path = service
    summarizer = MockSummarizer()
    worker = IngestionWorker(db_path, svc.writer, summarizer=summarizer, env={})
    await worker.initialize()

    first = await worker.ingest_conversation("space-a", MESSAGES, "conv-1")
    again = await worker.ingest_conversation("space-a", MESSAGES, "conv-1")
    assert again.duplicate is True
    assert again.task_id == first.task_id

    await worker.process_pending()
    # Re-feed after completion + re-run: still exactly one memory, one call.
    after_done = await worker.ingest_conversation("space-a", MESSAGES, "conv-1")
    assert after_done.duplicate is True
    assert after_done.status == "done"
    report = await worker.process_pending()
    assert report.claimed == 0
    assert summarizer.calls == 1
    stats = await svc.search.stats(make_ctx("space-a"))
    assert stats.documents_total == 1

    # Same key, different payload: conflict, not a silent second task.
    with pytest.raises(IngestionConflictError):
        await worker.ingest_conversation(
            "space-a", [{"role": "user", "content": "完全不同的对话"}], "conv-1"
        )


async def test_no_summary_config_disables_worker_but_queues(service):
    svc, db_path = service
    assert summary_health({}) == {"summary": "disabled", "summary_model": None}
    assert SummaryConfig.from_env({}) is None

    worker = IngestionWorker(db_path, svc.writer, env={})
    assert worker.enabled is False
    await worker.initialize()
    receipt = await worker.ingest_conversation("space-a", MESSAGES, "conv-1")

    report = await worker.process_pending()
    assert report.summary == "disabled"
    assert report.done == 0
    assert report.deferred == 1

    task = await worker.get_task(receipt.task_id)
    assert task["status"] == "pending"
    assert task["deferred_reason"] == "summary_disabled"

    health = await worker.health()
    assert health["summary"] == "disabled"
    assert health["ingestion_tasks"]["pending"] == 1
    stats = await svc.search.stats(make_ctx("space-a"))
    assert stats.documents_total == 0


class CrashWriter:
    """Writes the first entry, then dies like kill -9 (BaseException)."""

    def __init__(self, inner):
        self._inner = inner
        self.writes = 0

    async def write(self, ctx, atom, *, idempotency_key=None):
        self.writes += 1
        if self.writes == 2:
            raise KeyboardInterrupt
        return await self._inner.write(ctx, atom, idempotency_key=idempotency_key)


async def test_crash_recovery_reuses_extraction_without_duplicates(service):
    svc, db_path = service
    summarizer = MockSummarizer(
        entries=[
            ExtractedMemory(text="第一条被抽取的记忆内容"),
            ExtractedMemory(text="第二条被抽取的记忆内容"),
        ]
    )
    worker = IngestionWorker(
        db_path, CrashWriter(svc.writer), summarizer=summarizer, env={}
    )
    await worker.initialize()
    receipt = await worker.ingest_conversation("space-a", MESSAGES, "conv-crash")

    with pytest.raises(KeyboardInterrupt):
        await worker.process_pending()
    crashed = await worker.get_task(receipt.task_id)
    assert crashed["status"] == "running"  # left behind by the "crash"
    stats = await svc.search.stats(make_ctx("space-a"))
    assert stats.documents_total == 1  # first entry already landed

    # Restart: a fresh worker resets running -> pending and finishes the job.
    restarted = IngestionWorker(db_path, svc.writer, summarizer=summarizer, env={})
    assert await restarted.initialize() == 1
    report = await restarted.process_pending()
    assert report.done == 1
    assert len(report.memory_ids) == 2
    # Extraction was persisted before writing: no second summarizer call,
    # and the first entry replayed instead of duplicating.
    assert summarizer.calls == 1
    stats = await svc.search.stats(make_ctx("space-a"))
    assert stats.documents_total == 2
    task = await restarted.get_task(receipt.task_id)
    assert task["status"] == "done"


async def test_stale_running_task_recovers_without_restart(service):
    svc, db_path = service
    summarizer = MockSummarizer()
    worker = IngestionWorker(
        db_path,
        svc.writer,
        summarizer=summarizer,
        env={},
        running_timeout_seconds=60,
    )
    await worker.initialize()
    receipt = await worker.ingest_conversation("space-a", MESSAGES, "conv-stale")
    # Simulate a worker that claimed the task long ago and vanished.
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE lm_ingestion_tasks SET status='running', attempts=1, "
            "updated_at=updated_at-3600 WHERE task_id=?",
            (receipt.task_id,),
        )
    report = await worker.process_pending()
    assert report.done == 1
    task = await worker.get_task(receipt.task_id)
    assert task["status"] == "done"


async def test_daily_limit_defers_and_persists_counter(service):
    svc, db_path = service
    summarizer = MockSummarizer()
    env = {"LM_SUMMARY_DAILY_LIMIT": "1"}
    worker = IngestionWorker(db_path, svc.writer, summarizer=summarizer, env=env)
    await worker.initialize()
    first = await worker.ingest_conversation("space-a", MESSAGES, "conv-1")
    second = await worker.ingest_conversation(
        "space-a", [{"role": "user", "content": "另一段对话"}], "conv-2"
    )

    report = await worker.process_pending(limit=10)
    assert report.done == 1
    assert report.deferred == 1
    assert summarizer.calls == 1
    assert (await worker.get_task(first.task_id))["status"] == "done"
    deferred = await worker.get_task(second.task_id)
    assert deferred["status"] == "pending"
    assert deferred["deferred_reason"] == "daily_limit"
    assert deferred["attempts"] == 0  # deferral does not burn an attempt

    health = await worker.health()
    assert health["daily_limit"] == 1
    assert health["summary_calls_today"] == 1

    # Counter survives a restart: still gated, no extra call.
    restarted = IngestionWorker(db_path, svc.writer, summarizer=summarizer, env=env)
    await restarted.initialize()
    report = await restarted.process_pending(limit=10)
    assert report.done == 0
    assert report.deferred == 1
    assert summarizer.calls == 1


async def test_summarizer_failure_marks_failed_after_attempts(service):
    svc, db_path = service

    class Boom:
        model = "boom"

        async def summarize(self, messages):
            raise RuntimeError("provider exploded")

    worker = IngestionWorker(
        db_path, svc.writer, summarizer=Boom(), env={}, max_attempts=1
    )
    await worker.initialize()
    receipt = await worker.ingest_conversation("space-a", MESSAGES, "conv-boom")
    report = await worker.process_pending()
    assert report.failed == 1
    task = await worker.get_task(receipt.task_id)
    assert task["status"] == "failed"
    assert "provider exploded" in task["last_error"]


async def test_openai_compat_summarizer_env_and_payload():
    env = {
        "LM_SUMMARY_BASE_URL": "http://localhost:11434/v1",
        "LM_SUMMARY_API_KEY": "test-key",
        "LM_SUMMARY_MODEL": "some-model",
    }
    assert summary_health(env) == {
        "summary": "enabled",
        "summary_model": "some-model",
    }
    seen = {}

    def transport(payload):
        seen.update(payload)
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"memories": [{"text": "一条记忆", '
                            '"importance": 0.9, "topics": ["t"]}]}'
                        )
                    }
                }
            ]
        }

    summarizer = OpenAICompatSummarizer(
        SummaryConfig.from_env(env), transport=transport
    )
    entries = await summarizer.summarize(MESSAGES)
    assert seen["model"] == "some-model"
    assert "南通理工学院" in seen["messages"][1]["content"]
    assert entries[0].text == "一条记忆"
    assert entries[0].importance == 0.9
    assert entries[0].topics == ("t",)
    # Bare-list and fenced replies parse too.
    assert OpenAICompatSummarizer.parse_content('```json\n[{"text": "x"}]\n```') == [
        {"text": "x"}
    ]
