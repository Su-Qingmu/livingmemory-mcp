"""Contract tests: recall / search / write semantics against fakes."""

from __future__ import annotations

import pytest

from livingmemory.ports import (
    CapabilityUnavailableError,
    IdempotencyConflictError,
    InvalidRequestError,
    MemoryPatch,
    MemoryWrite,
    NotFoundError,
    PermissionDeniedError,
    SearchSpec,
)

from .fakes_ports import FakeStack, make_ctx, make_identity

pytestmark = pytest.mark.contract


# ---------------------------------------------------------------------------
# recall / search contract
# ---------------------------------------------------------------------------
async def test_recall_and_search_input_validation():
    async with FakeStack() as stack:
        ctx = make_ctx()
        with pytest.raises(InvalidRequestError):
            await stack.recall.recall(ctx, "   ")
        with pytest.raises(InvalidRequestError):
            await stack.recall.recall(ctx, "q", k=0)
        with pytest.raises(InvalidRequestError):
            await stack.recall.recall(ctx, "q", k=21)
        with pytest.raises(InvalidRequestError):
            await stack.recall.recent(ctx, limit=0)
        with pytest.raises(InvalidRequestError):
            await stack.search.search(ctx, SearchSpec(query="", k=5))
        with pytest.raises(InvalidRequestError):
            await stack.search.search(ctx, SearchSpec(query="q", k=101))


async def test_recall_scope_filtering_and_403():
    async with FakeStack(vector_enabled=False) as stack:
        alice = make_identity(
            "alice", spaces=(("shared:main", True, True), ("private:a", True, True))
        )
        bob = make_identity("bob", spaces=(("shared:main", True, True),))
        await stack.write.write(
            make_ctx(alice), MemoryWrite(text="secret of alice", space_id="private:a")
        )
        await stack.write.write(
            make_ctx(alice), MemoryWrite(text="shared note", space_id="shared:main")
        )
        r_bob = await stack.recall.recall(make_ctx(bob), "secret")
        # The fake BM25 has no "secret" hit in bob's readable spaces, so the
        # result may be empty - the frozen guarantee is that alice's private
        # memory never leaks, not that a hit is returned.
        assert not any("secret of alice" in h.text for h in r_bob.hits)
        assert all(h.space_id == "shared:main" for h in r_bob.hits)
        # A positive control: a query matching shared content does return hits,
        # and they are all scoped to spaces bob can read.
        r_shared = await stack.recall.recall(make_ctx(bob), "shared")
        assert r_shared.hits, "positive control failed: shared note not recalled"
        assert all(h.space_id == "shared:main" for h in r_shared.hits)
        with pytest.raises(PermissionDeniedError):
            await stack.recall.recall(make_ctx(bob), "secret", space_ids=["private:a"])


async def test_recall_budget_tokens_drops_whole_hits():
    async with FakeStack() as stack:
        ctx = make_ctx()
        for i in range(3):
            await stack.write.write(
                ctx,
                MemoryWrite(
                    text=f"budget item {i} " + "x" * 80, space_id="shared:main"
                ),
            )
        result = await stack.recall.recall(ctx, "budget", k=5, budget_tokens=60)
        assert len(result.hits) < 3
        assert len(result.hits) >= 1


async def test_get_404_never_leaks_existence():
    async with FakeStack() as stack:
        alice = make_identity(
            "alice", spaces=(("shared:main", True, True), ("private:a", True, True))
        )
        bob = make_identity("bob", spaces=(("shared:main", True, True),))
        res = await stack.write.write(
            make_ctx(alice), MemoryWrite(text="private fact", space_id="private:a")
        )
        with pytest.raises(NotFoundError):
            await stack.search.get(make_ctx(bob), res.memory_id)
        with pytest.raises(NotFoundError):
            await stack.search.get(make_ctx(alice), 424242)
        detail = await stack.search.get(make_ctx(alice), res.memory_id)
        assert detail.memory_id == res.memory_id


async def test_search_list_pagination():
    async with FakeStack() as stack:
        ctx = make_ctx()
        for i in range(5):
            await stack.write.write(
                ctx, MemoryWrite(text=f"page item {i}", space_id="shared:main")
            )
        page1 = await stack.search.list(ctx, limit=2)
        assert len(page1.items) == 2 and page1.next_cursor is not None
        page2 = await stack.search.list(ctx, limit=2, cursor=page1.next_cursor)
        assert len(page2.items) == 2
        ids1 = {h.memory_id for h in page1.items}
        ids2 = {h.memory_id for h in page2.items}
        assert not (ids1 & ids2)
        with pytest.raises(InvalidRequestError):
            await stack.search.list(ctx, limit=0)


async def test_stats_ctx_none_admin_path():
    async with FakeStack() as stack:
        ctx = make_ctx()
        await stack.write.write(ctx, MemoryWrite(text="s1", space_id="shared:main"))
        stats = await stack.search.stats(None)
        assert stats.documents_total >= 1
        assert stats.vector_enabled is True


# ---------------------------------------------------------------------------
# write contract: idempotency, dedup, dual temporal, supersede
# ---------------------------------------------------------------------------
async def test_write_idempotent_replay_and_conflict():
    async with FakeStack() as stack:
        ctx = make_ctx()
        atom = MemoryWrite(text="idem note", space_id="shared:main")
        r1 = await stack.write.write(ctx, atom, idempotency_key="k-1")
        assert r1.idempotent_replay is False
        r2 = await stack.write.write(ctx, atom, idempotency_key="k-1")
        assert r2.idempotent_replay is True
        assert r2.memory_id == r1.memory_id
        with pytest.raises(IdempotencyConflictError):
            await stack.write.write(
                ctx,
                MemoryWrite(text="different", space_id="shared:main"),
                idempotency_key="k-1",
            )


async def test_write_validation_and_space_authorization():
    async with FakeStack() as stack:
        ctx = make_ctx()
        with pytest.raises(InvalidRequestError):
            await stack.write.write(ctx, MemoryWrite(text="  ", space_id="shared:main"))
        with pytest.raises(InvalidRequestError):
            await stack.write.write(
                ctx, MemoryWrite(text="t", space_id="shared:main", importance=1.5)
            )
        with pytest.raises(InvalidRequestError):
            await stack.write.write(
                ctx,
                MemoryWrite(
                    text="t", space_id="shared:main", valid_from=10.0, valid_to=5.0
                ),
            )
        with pytest.raises(PermissionDeniedError):
            await stack.write.write(ctx, MemoryWrite(text="t", space_id="no-grant"))


async def test_write_bm25_only_degradation():
    """Vector disabled (no faiss/provider): write must still succeed, degraded=True on reads."""
    async with FakeStack(vector_enabled=False) as stack:
        ctx = make_ctx()
        result = await stack.write.write(
            ctx, MemoryWrite(text="no vector note", space_id="shared:main")
        )
        assert result.action == "created"
        assert result.vector_indexed is False
        recall = await stack.recall.recall(ctx, "vector note")
        assert recall.vector_status == "disabled"
        assert recall.degraded is True
        assert len(recall.hits) == 1
        with pytest.raises(CapabilityUnavailableError):
            await stack.vector.search_by_vector([0.1, 0.2, 0.3, 0.4])


async def test_write_dedup_duplicate_action():
    async with FakeStack() as stack:
        ctx = make_ctx()
        r1 = await stack.write.write(
            ctx, MemoryWrite(text="duplicate me exactly", space_id="shared:main")
        )
        r2 = await stack.write.write(
            ctx, MemoryWrite(text="duplicate me exactly", space_id="shared:main")
        )
        assert r1.action == "created" and r2.action == "duplicate"
        assert r2.memory_id == r1.memory_id


async def test_update_rebuilds_fts_when_text_changes():
    async with FakeStack() as stack:
        ctx = make_ctx()
        r = await stack.write.write(
            ctx, MemoryWrite(text="original text", space_id="shared:main")
        )
        await stack.write.update(ctx, r.memory_id, MemoryPatch(text="revised text"))
        hits = await stack.store.search_fts("revised")
        assert any(h.memory_id == r.memory_id for h in hits)
        with pytest.raises(NotFoundError):
            await stack.write.update(ctx, 777, MemoryPatch(importance=0.5))


async def test_supersede_dual_temporal_and_chain():
    async with FakeStack() as stack:
        ctx = make_ctx()
        old = await stack.write.write(
            ctx, MemoryWrite(text="old fact", space_id="shared:main", valid_from=100.0)
        )
        new = await stack.write.write(
            ctx, MemoryWrite(text="new fact", space_id="shared:main")
        )
        await stack.write.supersede(ctx, old.memory_id, by_memory_id=new.memory_id)
        row = await stack.store.get(old.memory_id)
        assert row.status == "superseded"
        assert row.superseded_by == new.memory_id
        assert row.superseded_at is not None and row.tx_to is not None
        await stack.write.supersede(ctx, old.memory_id, by_memory_id=new.memory_id)
        row2 = await stack.store.get(old.memory_id)
        assert row2.status == "superseded"
        result = await stack.recall.recall(ctx, "fact")
        assert all(h.memory_id != old.memory_id for h in result.hits)


async def test_archive_and_forget():
    async with FakeStack() as stack:
        ctx = make_ctx()
        a = await stack.write.write(
            ctx, MemoryWrite(text="to archive", space_id="shared:main")
        )
        b = await stack.write.write(
            ctx, MemoryWrite(text="to forget", space_id="shared:main")
        )
        assert await stack.write.archive(ctx, [a.memory_id]) == 1
        assert (await stack.store.get(a.memory_id)).status == "archived"
        assert await stack.write.forget(ctx, [b.memory_id]) == 1
        row = await stack.store.get(b.memory_id)
        assert row.status == "deleted" and row.tx_to is not None
        assert await stack.vector.stats() is not None
