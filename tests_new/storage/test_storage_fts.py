"""FTS sync, search_fts filters, and rebuild_fts (resumable, idempotent)."""

from __future__ import annotations

import aiosqlite
import pytest

from livingmemory.ports.errors import InvalidRequestError
from livingmemory.ports.types import DocumentQuery

pytestmark = pytest.mark.asyncio


async def _fts_rows(store):
    async with aiosqlite.connect(store._db_path) as db:
        cursor = await db.execute(
            "SELECT rowid, doc_id, content FROM livingmemory_memories_fts ORDER BY rowid"
        )
        return list(await cursor.fetchall())


async def test_upsert_syncs_fts_rowid_and_doc_id(
    store, doc_factory, match_expr_factory
):
    doc = doc_factory(1, text="南通理工学院附近有好吃的面馆")
    memory_id = await store.upsert(doc)
    rows = await _fts_rows(store)
    assert len(rows) == 1
    rowid, doc_id, content = rows[0]
    assert rowid == memory_id
    assert doc_id == memory_id
    assert content  # preprocessed tokens stored, not raw text
    hits = await store.search_fts(match_expr_factory(doc.text))
    assert hits and hits[0].memory_id == memory_id


async def test_search_fts_does_not_tokenize(store, doc_factory, text_processor):
    # index side uses the injected processor; a raw bigram that only exists
    # because of CJK bigram expansion must still match (retrieval layer
    # tokenises, the store must not re-tokenise).
    doc = doc_factory(2, text="绝赞美味的拉面")
    memory_id = await store.upsert(doc)
    hits = await store.search_fts(chr(34) + "美味" + chr(34))
    assert [h.memory_id for h in hits] == [memory_id]
    # a han char absent from the text never matches (no fuzzy/substring hits;
    # the store does not re-tokenise the query)
    assert await store.search_fts(chr(34) + "香" + chr(34)) == []
    assert await store.search_fts(chr(34) + "面条" + chr(34)) == []


async def test_search_fts_status_and_space_filters(
    store, doc_factory, match_expr_factory
):
    doc1 = doc_factory(3, text="space alpha payload", space_id="alpha")
    doc2 = doc_factory(4, text="space beta payload", space_id="beta")
    id1 = await store.upsert(doc1)
    id2 = await store.upsert(doc2)
    expr = match_expr_factory("payload")
    assert len(await store.search_fts(expr)) == 2
    hits = await store.search_fts(expr, query=DocumentQuery(space_ids=("beta",)))
    assert [h.memory_id for h in hits] == [id2]
    await store.delete(id2)
    hits = await store.search_fts(expr)
    assert [h.memory_id for h in hits] == [id1]
    # explicit deleted-status query returns nothing (FTS row was removed)
    assert (
        await store.search_fts(expr, query=DocumentQuery(statuses=("deleted",))) == []
    )


async def test_search_fts_limit_and_rank_order(store, doc_factory, match_expr_factory):
    ids = []
    for i in range(5):
        ids.append(
            await store.upsert(doc_factory(5 + i, text=f"ranking study target {i}"))
        )
    hits = await store.search_fts(match_expr_factory("ranking study target"), limit=3)
    assert len(hits) == 3
    assert all(h.memory_id in ids for h in hits)
    assert [h.rank for h in hits] == sorted(h.rank for h in hits)  # lower is better


async def test_update_text_resyncs_fts(store, doc_factory, match_expr_factory):
    from dataclasses import replace

    doc = doc_factory(10, text="旧关键词完全不同的话题")
    memory_id = await store.upsert(doc)
    # replacement text shares no token (char or bigram) with the old one
    new_text = "咖啡烘焙与手冲技巧交流"
    await store.upsert(replace(doc, memory_id=memory_id, text=new_text))
    assert await store.search_fts(match_expr_factory(doc.text)) == []
    hits = await store.search_fts(match_expr_factory(new_text))
    assert [h.memory_id for h in hits] == [memory_id]


async def test_soft_delete_removes_fts_row_and_hard_delete_too(store, doc_factory):
    soft_id = await store.upsert(doc_factory(11))
    hard_id = await store.upsert(doc_factory(12))
    await store.delete(soft_id)
    await store.delete(hard_id, hard=True)
    rows = await _fts_rows(store)
    assert rows == []


async def test_rebuild_full_from_scratch(store, doc_factory, match_expr_factory):
    docs = [doc_factory(20 + i, text=f"重建测试文档第{i}篇") for i in range(5)]
    ids = []
    for doc in docs:
        ids.append(await store.upsert(doc))
    # simulate drift: wipe the FTS table behind the store's back
    async with aiosqlite.connect(store._db_path) as db:
        await db.execute("DELETE FROM livingmemory_memories_fts")
        await db.commit()
    report = await store.rebuild_fts(resume=False, batch_size=2)
    assert report.total == 5
    assert report.indexed == 5
    assert report.completed is True
    assert report.resumed_from is None
    rows = await _fts_rows(store)
    assert len(rows) == 5
    for doc, memory_id in zip(docs, ids):
        hits = await store.search_fts(match_expr_factory(doc.text))
        assert memory_id in [h.memory_id for h in hits]


async def test_rebuild_resume_after_interruption(store, doc_factory):
    docs = [doc_factory(30 + i, text=f"断点续跑样本第{i}号") for i in range(7)]
    for doc in docs:
        await store.upsert(doc)
    async with aiosqlite.connect(store._db_path) as db:
        await db.execute("DELETE FROM livingmemory_memories_fts")
        await db.commit()

    progress_calls = []

    def progress(indexed, total):
        progress_calls.append((indexed, total))
        if len(progress_calls) == 2:
            raise RuntimeError("simulated interruption")

    with pytest.raises(RuntimeError):
        await store.rebuild_fts(batch_size=3, resume=True, on_progress=progress)
    assert progress_calls == [(3, 7), (6, 7)]
    rows = await _fts_rows(store)
    assert len(rows) == 6  # first two batches committed atomically

    resumed = await store.rebuild_fts(batch_size=3, resume=True)
    assert resumed.indexed == 1
    assert resumed.resumed_from == 7
    assert resumed.completed is True
    rows = await _fts_rows(store)
    assert len(rows) == 7  # no duplicates, nothing missing
    all_ids = sorted(d.memory_id for d in await store.list(None))
    assert sorted(r[0] for r in rows) == all_ids


async def test_rebuild_is_idempotent(store, doc_factory):
    for i in range(4):
        await store.upsert(doc_factory(40 + i))
    first = await store.rebuild_fts(resume=False, batch_size=2)
    second = await store.rebuild_fts(resume=False, batch_size=2)
    third = await store.rebuild_fts(resume=True)
    assert (first.indexed, second.indexed, third.indexed) == (4, 4, 0)
    assert third.resumed_from is None  # nothing missing
    rows = await _fts_rows(store)
    assert len(rows) == 4  # exactly one row per document


async def test_rebuild_skips_deleted_and_cleans_orphans(store, doc_factory):
    keep_id = await store.upsert(doc_factory(50))
    gone_id = await store.upsert(doc_factory(51))
    await store.delete(gone_id)
    report = await store.rebuild_fts(resume=False)
    assert report.total == 1
    rows = await _fts_rows(store)
    assert [r[0] for r in rows] == [keep_id]
    # orphan FTS row (rowid not a live document) is cleaned up
    async with aiosqlite.connect(store._db_path) as db:
        await db.execute(
            "INSERT INTO livingmemory_memories_fts(rowid, doc_id, content) VALUES (9999, 9999, ?)",
            ("orphan tokens",),
        )
        await db.commit()
    await store.rebuild_fts(resume=True)
    rows = await _fts_rows(store)
    assert [r[0] for r in rows] == [keep_id]


async def test_rebuild_validates_arguments(store):
    with pytest.raises(InvalidRequestError):
        await store.rebuild_fts(batch_size=0)
    with pytest.raises(InvalidRequestError):
        await store.rebuild_fts(on_progress=42)


async def test_search_fts_validates_arguments(store):
    with pytest.raises(InvalidRequestError):
        await store.search_fts("")
    with pytest.raises(InvalidRequestError):
        await store.search_fts("   ")
    with pytest.raises(InvalidRequestError):
        await store.search_fts("ok", limit=-1)


async def test_search_fts_malformed_match_expr_is_invalid_request(store, doc_factory):
    await store.upsert(doc_factory(60))
    with pytest.raises(InvalidRequestError):
        await store.search_fts("AND AND ((")  # fts5 syntax error -> 400
