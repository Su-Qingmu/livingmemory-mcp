"""Contract tests: dialogue ingestion, reflection queue, vector index."""

from __future__ import annotations

import pytest

from livingmemory.ports import (
    CapabilityUnavailableError,
    ConflictError,
    DialogueMessage,
    InvalidRequestError,
    MemoryWrite,
    NotFoundError,
    ReflectionResult,
    ReflectionTaskDraft,
    SessionRef,
)

from .fakes_ports import FakeStack, make_ctx, make_identity

pytestmark = pytest.mark.contract


# ---------------------------------------------------------------------------
# dialogue ingestion contract
# ---------------------------------------------------------------------------
async def test_dialogue_append_dedup_and_reflection_enqueue():
    async with FakeStack() as stack:
        ctx = make_ctx()
        session = SessionRef(
            session_id="sess-1", platform="test", space_id="shared:main"
        )
        msgs = [
            DialogueMessage(role="user", content=f"turn {i}", message_id=f"m-{i}")
            for i in range(10)
        ]
        r1 = await stack.dialogue.append(ctx, session, msgs)
        assert r1.appended == 10 and r1.skipped_duplicates == 0
        assert r1.total_messages == 10
        r2 = await stack.dialogue.append(ctx, session, msgs)
        assert r2.appended == 0 and r2.skipped_duplicates == 10
        assert r2.reflection_enqueued is False
        info = await stack.dialogue.get_session(ctx, "sess-1")
        assert info.message_count == 10
        stored = await stack.dialogue.get_messages(ctx, "sess-1", after_index=7)
        assert [m.message_index for m in stored] == [8, 9]
        with pytest.raises(InvalidRequestError):
            await stack.dialogue.append(ctx, session, [])
        with pytest.raises(InvalidRequestError):
            await stack.dialogue.append(
                ctx, session, [DialogueMessage(role="wizard", content="x")]
            )
        with pytest.raises(InvalidRequestError):
            await stack.dialogue.get_messages(ctx, "sess-1", limit=501)


async def test_dialogue_session_visibility_404():
    async with FakeStack() as stack:
        alice = make_identity(
            "alice", spaces=(("shared:main", True, True), ("private:a", True, True))
        )
        bob = make_identity("bob", spaces=(("shared:main", True, True),))
        await stack.dialogue.ensure_session(
            make_ctx(alice), SessionRef(session_id="s-priv", space_id="private:a")
        )
        with pytest.raises(NotFoundError):
            await stack.dialogue.get_session(make_ctx(bob), "s-priv")
        info = await stack.dialogue.get_session(make_ctx(alice), "s-priv")
        assert info.session_id == "s-priv"


# ---------------------------------------------------------------------------
# reflection queue contract
# ---------------------------------------------------------------------------
async def test_queue_enqueue_idempotency_key():
    async with FakeStack() as stack:
        draft = ReflectionTaskDraft(
            session_id="s1",
            space_id="shared:main",
            window_start_index=0,
            window_end_index=9,
            window_end_message_id=10,
        )
        e1 = await stack.queue.enqueue(draft)
        assert e1.created is True and e1.state == "pending"
        e2 = await stack.queue.enqueue(draft)
        assert e2.created is False and e2.task_id == e1.task_id
        draft_other = ReflectionTaskDraft(
            session_id="s1",
            space_id="shared:main",
            window_start_index=0,
            window_end_index=19,
            window_end_message_id=20,
        )
        e3 = await stack.queue.enqueue(draft_other)
        assert e3.task_id != e1.task_id


async def test_queue_claim_is_atomic_across_workers():
    async with FakeStack() as stack:
        for i in range(3):
            await stack.queue.enqueue(
                ReflectionTaskDraft(
                    session_id=f"s{i}",
                    space_id="shared:main",
                    window_start_index=0,
                    window_end_index=9,
                    window_end_message_id=i + 1,
                )
            )
        t_w1 = await stack.queue.claim("w1", limit=2)
        t_w2 = await stack.queue.claim("w2", limit=2)
        assert len(t_w1) == 2 and len(t_w2) == 1
        ids_w1 = {t.task_id for t in t_w1}
        ids_w2 = {t.task_id for t in t_w2}
        assert not (ids_w1 & ids_w2)
        assert all(t.state == "claimed" and t.attempts == 1 for t in t_w1 + t_w2)
        assert await stack.queue.claim("w3") == ()


async def test_queue_complete_fail_and_backoff():
    async with FakeStack() as stack:
        await stack.queue.enqueue(
            ReflectionTaskDraft(
                session_id="s1",
                space_id="shared:main",
                window_start_index=0,
                window_end_index=9,
                window_end_message_id=10,
            )
        )
        (task,) = await stack.queue.claim("w1")
        with pytest.raises(ConflictError):
            await stack.queue.complete(
                task.task_id, "w2", ReflectionResult(task_id=task.task_id)
            )
        await stack.queue.fail(
            task.task_id, "w1", "transient provider timeout", retry_after=0.0
        )
        again = await stack.queue.get(task.task_id)
        assert again.state == "pending" and again.attempts == 1
        (task2,) = await stack.queue.claim("w2")
        await stack.queue.complete(
            task2.task_id,
            "w2",
            ReflectionResult(task_id=task2.task_id, memories_written=(1,)),
        )
        done = await stack.queue.get(task2.task_id)
        assert done.state == "done"
        await stack.queue.complete(
            task2.task_id, "w2", ReflectionResult(task_id=task2.task_id)
        )


async def test_queue_dead_after_max_attempts():
    async with FakeStack() as stack:
        await stack.queue.enqueue(
            ReflectionTaskDraft(
                session_id="s1",
                space_id="shared:main",
                window_start_index=0,
                window_end_index=9,
                window_end_message_id=10,
                max_attempts=2,
            )
        )
        (t,) = await stack.queue.claim("w1")
        await stack.queue.fail(t.task_id, "w1", "boom")
        (t,) = await stack.queue.claim("w1")
        assert t.attempts == 2
        await stack.queue.fail(t.task_id, "w1", "boom again")
        dead = await stack.queue.get(t.task_id)
        assert dead.state == "dead"
        await stack.queue.enqueue(
            ReflectionTaskDraft(
                session_id="s2",
                space_id="shared:main",
                window_start_index=0,
                window_end_index=9,
                window_end_message_id=1,
            )
        )
        (t2,) = await stack.queue.claim("w1")
        await stack.queue.fail(t2.task_id, "w1", "fatal", permanent=True)
        assert (await stack.queue.get(t2.task_id)).state == "dead"


async def test_queue_heartbeat_lease_expiry_and_crash_recovery():
    clock = {"t": 1000.0}

    def advance():
        return clock["t"]

    async with FakeStack() as stack:
        stack.queue._clock = advance
        await stack.queue.enqueue(
            ReflectionTaskDraft(
                session_id="s1",
                space_id="shared:main",
                window_start_index=0,
                window_end_index=9,
                window_end_message_id=10,
            )
        )
        (t,) = await stack.queue.claim("w1", lease_seconds=60)
        assert await stack.queue.heartbeat(t.task_id, "w1", lease_seconds=60) is True
        clock["t"] += 3600
        assert await stack.queue.heartbeat(t.task_id, "w1") is False
        n = await stack.queue.requeue_expired()
        assert n == 1
        recovered = await stack.queue.get(t.task_id)
        assert recovered.state == "pending" and recovered.lease_owner is None


async def test_queue_invalid_inputs():
    async with FakeStack() as stack:
        with pytest.raises(InvalidRequestError):
            await stack.queue.claim("w1", lease_seconds=0)
        with pytest.raises(NotFoundError):
            await stack.queue.complete(
                "no-such-task", "w1", ReflectionResult(task_id="no-such-task")
            )


# ---------------------------------------------------------------------------
# vector index contract
# ---------------------------------------------------------------------------
async def test_vector_add_search_and_validation():
    async with FakeStack() as stack:
        assert stack.vector.enabled is True
        assert stack.vector.dimension == 4
        await stack.vector.add([1], [[1.0, 0.0, 0.0, 0.0]])
        await stack.vector.add([2], [[0.0, 1.0, 0.0, 0.0]])
        hits = await stack.vector.search_by_vector([1.0, 0.0, 0.0, 0.0], k=2)
        assert hits[0].memory_id == 1
        with pytest.raises(InvalidRequestError):
            await stack.vector.add([3], [[1.0, 2.0]])
        with pytest.raises(InvalidRequestError):
            await stack.vector.search_by_vector([1.0, 0.0, 0.0, 0.0], k=0)


async def test_vector_remove_is_idempotent_and_scope_filter():
    async with FakeStack() as stack:
        await stack.vector.add([1, 2], [[1.0, 0, 0, 0], [0.0, 1, 0, 0]])
        await stack.vector.remove([1])
        await stack.vector.remove([1])
        hits = await stack.vector.search_by_vector([1.0, 0, 0, 0], k=5)
        assert all(h.memory_id != 1 for h in hits)
        await stack.vector.add([3], [[0.9, 0.1, 0, 0]])
        scoped = await stack.vector.search_by_vector(
            [1.0, 0, 0, 0], k=5, allowed_ids={2}
        )
        assert all(h.memory_id != 3 for h in scoped)


async def test_vector_rebuild_with_injected_embed_callback():
    async with FakeStack() as stack:

        async def embed(texts):
            return [[float(len(t)) / 10.0] * 4 for t in texts]

        progress = []
        report = await stack.vector.rebuild(
            [(1, "aaaaa"), (2, "bb")],
            embed=embed,
            batch_size=1,
            on_progress=lambda done, total: progress.append((done, total)),
        )
        assert report.processed == 2
        assert report.completed is True and report.failed == 0
        assert progress == [(1, 2), (2, 2)]  # batch_size=1 -> one callback per item
        meta = await stack.vector.metadata()
        assert meta.generation >= 1 and meta.dimension == 4
        assert (
            meta.state == "active" and meta.count == 2
        )  # completed generation is active
        stats = await stack.vector.stats()
        assert stats.enabled is True and stats.count == 2
        assert report.generation == meta.generation
        assert (
            await stack.vector.checkpoint() is None
        )  # nothing in flight after completion
        with pytest.raises(CapabilityUnavailableError):
            await stack.vector.rebuild([(3, "x")])
        # A failed rebuild must not create a new generation (frozen ADR-017 rule).
        after = await stack.vector.metadata()
        assert after.generation == meta.generation


async def test_vector_reconcile_reports_missing_and_orphans():
    async with FakeStack() as stack:
        await stack.vector.add(
            [1, 2, 3], [[1.0, 0, 0, 0], [0.0, 1, 0, 0], [0.0, 0, 1, 0]]
        )
        report = await stack.vector.reconcile({2, 3, 4}, remove_orphans=True)
        assert report["orphan"] == 1
        assert report["missing"] == 1
        assert report["repaired"] == 1


# ---------------------------------------------------------------------------
# cross-cutting: concurrency sanity
# ---------------------------------------------------------------------------
async def test_concurrent_writes_all_succeed():
    import asyncio as _aio

    async with FakeStack() as stack:
        ctx = make_ctx()
        results = await _aio.gather(
            *[
                stack.write.write(
                    ctx, MemoryWrite(text=f"concurrent {i}", space_id="shared:main")
                )
                for i in range(8)
            ]
        )
        assert len(results) == 8
        assert len({r.memory_id for r in results}) == 8
