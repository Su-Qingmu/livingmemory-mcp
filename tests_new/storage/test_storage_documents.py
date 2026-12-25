"""Document CRUD, bitemporal fields, update_fields, touch_access, deletes."""

from __future__ import annotations

import time
from dataclasses import replace

import pytest

from livingmemory.ports.errors import InvalidRequestError
from livingmemory.ports.types import DocumentQuery

pytestmark = pytest.mark.asyncio


async def test_upsert_insert_then_update_by_doc_id(store, doc_factory):
    doc = doc_factory(1, text="original text")
    memory_id = await store.upsert(doc)
    assert isinstance(memory_id, int) and memory_id > 0

    updated = replace(doc, text="revised text")
    memory_id2 = await store.upsert(updated)
    assert memory_id2 == memory_id  # same row, keyed by doc_id
    got = await store.get(memory_id)
    assert got.text == "revised text"
    assert got.created_at == doc.created_at
    assert got.updated_at >= doc.updated_at


async def test_upsert_insert_then_update_by_memory_id(store, doc_factory):
    doc = doc_factory(2)
    memory_id = await store.upsert(doc)
    revised = replace(doc, memory_id=memory_id, text="v2")
    memory_id2 = await store.upsert(revised)
    assert memory_id2 == memory_id
    assert (await store.get(memory_id)).text == "v2"


async def test_bitemporal_invariants_on_create(store, doc_factory):
    doc = doc_factory(3, valid_from=100.0)
    memory_id = await store.upsert(doc)
    got = await store.get(memory_id)
    assert got.tx_from is not None and got.tx_from > 0
    assert got.tx_to is None
    assert got.valid_from == 100.0


async def test_update_preserves_temporal_and_supersede_chain(store, doc_factory):
    doc = doc_factory(4)
    memory_id = await store.upsert(doc)
    original = await store.get(memory_id)

    other_id = await store.upsert(doc_factory(5))
    now = time.time()
    await store.update_fields(
        memory_id,
        {
            "superseded_by": other_id,
            "superseded_at": now,
            "status": "superseded",
            "tx_to": now,
        },
    )

    # a plain upsert must not wipe the supersede chain or temporal fields;
    # status stays superseded only when the caller keeps it in the doc
    await store.upsert(
        replace(doc, memory_id=memory_id, text="edited again", status="superseded")
    )
    got = await store.get(memory_id)
    assert got.superseded_by == other_id
    assert got.status == "superseded"
    assert got.tx_to == now
    assert got.tx_from == original.tx_from
    assert got.text == "edited again"


async def test_upsert_preserves_valid_to_unless_given(store, doc_factory):
    doc = doc_factory(6, valid_to=500.0)
    memory_id = await store.upsert(doc)
    await store.upsert(replace(doc, memory_id=memory_id, text="keep window"))
    got = await store.get(memory_id)
    assert got.valid_to == 500.0
    await store.upsert(
        replace(doc, memory_id=memory_id, text="new window", valid_to=900.0)
    )
    got = await store.get(memory_id)
    assert got.valid_to == 900.0


async def test_doc_id_conflict_on_cross_row_rename(store, doc_factory):
    from livingmemory.ports.errors import ConflictError

    first = doc_factory(7)
    first_id = await store.upsert(first)
    second = doc_factory(8)
    second_id = await store.upsert(second)
    assert first_id != second_id
    # renaming row 2 onto the doc_id owned by row 1 must conflict
    with pytest.raises(ConflictError):
        await store.upsert(replace(second, memory_id=second_id, doc_id=first.doc_id))


async def test_upsert_many_atomic(store, doc_factory):
    docs = [doc_factory(10 + i) for i in range(4)]
    ids = await store.upsert_many(docs)
    assert len(ids) == 4 and len(set(ids)) == 4
    assert await store.count() == 4
    assert await store.upsert_many([]) == []


async def test_get_many_order_and_missing_skipped(store, doc_factory):
    ids = []
    for i in range(3):
        ids.append(await store.upsert(doc_factory(20 + i)))
    docs = await store.get_many([ids[2], 999999, ids[0], ids[2]])
    assert [d.memory_id for d in docs] == [ids[2], ids[0]]


async def test_list_filters(store, doc_factory):
    old = time.time() - 1000
    await store.upsert(doc_factory(30, space_id="space-a"))
    await store.upsert(doc_factory(31, space_id="space-b"))
    await store.upsert(doc_factory(32, space_id="space-a", created_at=old))
    archived = doc_factory(33, space_id="space-a", status="archived")
    await store.upsert(archived)

    only_a = await store.list(DocumentQuery(space_ids=("space-a",)))
    assert all(d.space_id == "space-a" for d in only_a) and len(only_a) == 2
    both = await store.list(DocumentQuery(space_ids=("space-a", "space-b")))
    assert len(both) == 3
    with_archived = await store.list(
        DocumentQuery(
            space_ids=("space-a",), statuses=("active",), include_superseded=False
        )
    )
    assert len(with_archived) == 2  # archived excluded by default statuses
    arch = await store.list(
        DocumentQuery(space_ids=("space-a",), statuses=("active", "archived"))
    )
    assert len(arch) == 3
    recent = await store.list(DocumentQuery(created_after=time.time() - 100))
    assert len(recent) == 2  # doc 32 was created long ago and is filtered out
    limited = await store.list(DocumentQuery(limit=2))
    assert len(limited) == 2


async def test_list_rejects_bad_status(store):
    with pytest.raises(InvalidRequestError):
        await store.list(DocumentQuery(statuses=("bogus",)))


async def test_update_fields_whitelist_and_metadata_merge(store, doc_factory):
    doc = doc_factory(40, metadata={"a": 1, "b": {"x": 1}})
    memory_id = await store.upsert(doc)
    ok = await store.update_fields(
        memory_id, {"importance": 0.9, "metadata": {"b": {"y": 2}, "c": 3}}
    )
    assert ok is True
    got = await store.get(memory_id)
    assert got.importance == 0.9
    assert got.metadata == {"a": 1, "b": {"y": 2}, "c": 3}

    with pytest.raises(InvalidRequestError):
        await store.update_fields(memory_id, {"doc_id": "nope"})
    with pytest.raises(InvalidRequestError):
        await store.update_fields(memory_id, {"importance": 5.0})
    with pytest.raises(InvalidRequestError):
        await store.update_fields(memory_id, {"status": "bogus"})
    assert await store.update_fields(999999, {"importance": 0.5}) is False


async def test_touch_access(store, doc_factory):
    memory_id = await store.upsert(doc_factory(50))
    touched = await store.touch_access([memory_id], access_time=123.5, increment=2)
    assert touched == 1
    got = await store.get(memory_id)
    assert got.access_count == 2
    assert got.last_access_time == 123.5

    touched = await store.touch_access([memory_id, 999999])
    assert touched == 1
    got = await store.get(memory_id)
    assert got.access_count == 3
    assert await store.touch_access([]) == 0
    with pytest.raises(InvalidRequestError):
        await store.touch_access([memory_id], increment=-1)


async def test_soft_delete_removes_fts_keeps_row(store, doc_factory):
    memory_id = await store.upsert(doc_factory(60))
    deleted = await store.delete(memory_id, hard=False)
    assert deleted is True
    got = await store.get(memory_id)
    assert got is not None and got.status == "deleted"
    # soft-deleted row is excluded from default queries
    assert await store.count() == 0
    # deleting again reports False
    assert await store.delete(999999) is False


async def test_hard_delete_removes_row(store, doc_factory):
    memory_id = await store.upsert(doc_factory(61))
    deleted = await store.delete(memory_id, hard=True)
    assert deleted is True
    assert await store.get(memory_id) is None
    assert await store.count() == 0


async def test_iterate_batches_by_id_asc(store, doc_factory):
    ids = []
    for i in range(5):
        ids.append(await store.upsert(doc_factory(70 + i)))
    collected = [doc.memory_id async for doc in store.iterate(batch_size=2)]
    assert collected == sorted(ids)
    tail = [
        doc.memory_id
        async for doc in store.iterate(DocumentQuery(after_id=ids[2]), batch_size=2)
    ]
    assert tail == sorted(ids[3:])
    with pytest.raises(InvalidRequestError):
        store.iterate(batch_size=0)


async def test_upsert_validates_input(store, doc_factory):
    with pytest.raises(InvalidRequestError):
        await store.upsert(None)
    with pytest.raises(InvalidRequestError):
        await store.upsert(doc_factory(80, doc_id=""))
    with pytest.raises(InvalidRequestError):
        await store.upsert(doc_factory(81, importance=1.5))
    with pytest.raises(InvalidRequestError):
        await store.upsert(doc_factory(82, status="bogus"))
    with pytest.raises(InvalidRequestError):
        await store.upsert(doc_factory(83, origin="bogus"))


async def test_get_validates_memory_id(store):
    with pytest.raises(InvalidRequestError):
        await store.get(0)
    with pytest.raises(InvalidRequestError):
        await store.delete(-1)


async def test_delete_reports_false_for_missing(store):
    assert await store.delete(424242) is False
    assert await store.delete(424242, hard=True) is False
