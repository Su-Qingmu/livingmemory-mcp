"""Lifecycle, migrate() and health() tests for the storage DocumentStore."""

from __future__ import annotations

import pytest

from livingmemory.ports.document_store import DocumentStore
from livingmemory.ports.errors import ClosedError, InvalidRequestError
from livingmemory.ports.types import DocumentQuery, MemoryDoc
from livingmemory.storage import SQLiteDocumentStore, create_document_store

pytestmark = pytest.mark.asyncio


async def test_isinstance_frozen_port(store):
    assert isinstance(store, DocumentStore)
    assert isinstance(store, SQLiteDocumentStore)


async def test_migrate_fresh_then_idempotent(tmp_path, text_processor):
    # the shared fixture already migrated its store; use a virgin database
    s = create_document_store(str(tmp_path / "fresh.db"), text_processor=text_processor)
    await s.initialize()
    try:
        report = await s.migrate()
        assert report.from_version == 0
        assert report.to_version == 1
        assert report.applied == (1,)
        assert report.checksum_ok is True
        assert report.already_current is False

        again = await s.migrate()
        assert again.applied == ()
        assert again.already_current is True
        assert again.to_version == 1
    finally:
        await s.close()


async def test_close_is_idempotent_and_reopenable(tmp_path, text_processor):
    s = create_document_store(
        str(tmp_path / "reopen.db"), text_processor=text_processor
    )
    await s.initialize()
    await s.migrate()
    await s.close()
    await s.close()  # idempotent
    # re-initialize after close must work again
    await s.initialize()
    doc = await s.upsert(
        MemoryDoc(doc_id="re-1", text="hello again", created_at=1.0, updated_at=1.0)
    )
    assert isinstance(doc, int)
    await s.close()


async def test_methods_before_initialize_raise_closed(tmp_path, text_processor):
    s = create_document_store(str(tmp_path / "never.db"), text_processor=text_processor)
    with pytest.raises(ClosedError):
        await s.get(1)
    with pytest.raises(ClosedError):
        await s.count()
    with pytest.raises(ClosedError):
        s.transaction()
    with pytest.raises(ClosedError):
        await s.migrate()


async def test_methods_after_close_raise_closed(tmp_path, text_processor):
    s = create_document_store(
        str(tmp_path / "closed.db"), text_processor=text_processor
    )
    await s.initialize()
    await s.migrate()
    await s.close()
    with pytest.raises(ClosedError):
        await s.get(1)
    with pytest.raises(ClosedError):
        await s.upsert(None)
    with pytest.raises(ClosedError):
        s.transaction()
    with pytest.raises(ClosedError):
        await s.health()


async def test_close_before_initialize_is_noop(tmp_path, text_processor):
    s = create_document_store(str(tmp_path / "noop.db"), text_processor=text_processor)
    await s.close()  # nothing open: idempotent no-op


async def test_factory_rejects_bad_arguments(tmp_path):
    with pytest.raises(InvalidRequestError):
        create_document_store("")
    with pytest.raises(InvalidRequestError):
        create_document_store(str(tmp_path / "x.db"), busy_timeout_ms=0)
    with pytest.raises(InvalidRequestError):
        create_document_store(str(tmp_path / "x.db"), text_processor=object())


async def test_health_snapshot(store, doc_factory):
    for i in range(3):
        await store.upsert(doc_factory(i))
    health = await store.health()
    assert health.ok is True
    assert health.integrity == "ok"
    assert health.schema_version == 1
    assert health.documents_total == 3
    assert health.fts_rows == 3
    assert health.journal_mode.upper() in {"WAL", "DELETE"}
    assert health.size_bytes is not None and health.size_bytes > 0
    assert health.busy_timeout_ms == 10000


async def test_list_accepts_none_query(store, doc_factory):
    await store.upsert(doc_factory(1))
    docs = await store.list(None)
    assert len(docs) == 1
    counted = await store.count(None)
    assert counted == 1


async def test_list_rejects_negative_limit(store):
    with pytest.raises(InvalidRequestError):
        await store.list(DocumentQuery(limit=-1))
