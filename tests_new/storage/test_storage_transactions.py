"""Transaction semantics: commit, rollback, nesting, concurrency, handles."""

from __future__ import annotations

import asyncio

import pytest

from livingmemory.ports.errors import TransactionBoundaryError
from livingmemory.storage import create_document_store

pytestmark = pytest.mark.asyncio


class Boom(Exception):
    pass


async def test_transaction_commits_on_normal_exit(store, doc_factory):
    doc = doc_factory(1)
    async with store.transaction() as tx:
        memory_id = await store.upsert(doc, tx=tx)
    got = await store.get(memory_id)
    assert got is not None and got.doc_id == doc.doc_id


async def test_transaction_rolls_back_and_reraises_original(store, doc_factory):
    doc = doc_factory(1)
    sentinel = Boom("rollback me")
    with pytest.raises(Boom) as caught:
        async with store.transaction() as tx:
            await store.upsert(doc, tx=tx)
            raise sentinel
    assert caught.value is sentinel
    assert await store.get_by_doc_id(doc.doc_id) is None


async def test_uncommitted_writes_invisible_to_other_connections(store, doc_factory):
    doc = doc_factory(2)

    async def body():
        async with store.transaction() as tx:
            await store.upsert(doc, tx=tx)
            await asyncio.sleep(0.2)

    task = asyncio.create_task(body())
    await asyncio.sleep(0.05)
    # the reader connection must not see the uncommitted row
    assert await store.get_by_doc_id(doc.doc_id) is None
    await task
    assert await store.get_by_doc_id(doc.doc_id) is not None


async def test_nested_transaction_raises(store):
    async with store.transaction():
        with pytest.raises(TransactionBoundaryError):
            async with store.transaction():
                pass


async def test_concurrent_transactions_exactly_one_wins(store):
    errors = []

    async def holder():
        async with store.transaction():
            await asyncio.sleep(0.2)

    async def contender():
        await asyncio.sleep(0.02)
        try:
            async with store.transaction():
                pass
        except TransactionBoundaryError as exc:
            errors.append(exc)

    await asyncio.gather(holder(), contender())
    assert len(errors) == 1


async def test_write_method_without_tx_inside_own_tx_raises(store, doc_factory):
    doc = doc_factory(3)
    async with store.transaction():
        with pytest.raises(TransactionBoundaryError):
            await store.upsert(doc)  # would deadlock: must raise instead


async def test_committed_handle_reuse_raises(store, doc_factory):
    doc = doc_factory(4)
    async with store.transaction() as tx:
        pass
    with pytest.raises(TransactionBoundaryError):
        await store.upsert(doc, tx=tx)


async def test_foreign_store_handle_raises(tmp_path, text_processor, doc_factory):
    other = create_document_store(
        str(tmp_path / "other.db"), text_processor=text_processor
    )
    store2 = create_document_store(
        str(tmp_path / "store2.db"), text_processor=text_processor
    )
    await other.initialize()
    await other.migrate()
    await store2.initialize()
    await store2.migrate()
    try:
        doc = doc_factory(5)
        async with other.transaction() as tx:
            with pytest.raises(TransactionBoundaryError):
                await store2.upsert(doc, tx=tx)
    finally:
        await other.close()
        await store2.close()


async def test_arbitrary_object_as_tx_raises(store, doc_factory):
    doc = doc_factory(6)
    with pytest.raises(TransactionBoundaryError):
        await store.upsert(doc, tx=object())


async def test_concurrent_writes_serialize(store, doc_factory):
    results = await asyncio.gather(*(store.upsert(doc_factory(i)) for i in range(10)))
    assert sorted(results) == sorted(set(results))
    assert await store.count() == 10


async def test_cancelled_transaction_rolls_back(store, doc_factory):
    doc = doc_factory(7)
    keep = doc_factory(8)
    await store.upsert(keep)

    async def body():
        async with store.transaction() as tx:
            await store.upsert(doc, tx=tx)
            await asyncio.sleep(10)

    task = asyncio.create_task(body())
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await store.get_by_doc_id(doc.doc_id) is None
    assert await store.get_by_doc_id(keep.doc_id) is not None


async def test_bad_sql_inside_transaction_rolls_back(store):
    from livingmemory.ports.errors import DataIntegrityError

    with pytest.raises(DataIntegrityError):
        async with store.transaction():
            await store._execute(store._writer, "INSERT INTO no_such_table VALUES (1)")
