"""Error-mapping tests: Transient, DataIntegrity, Conflict, lifecycle."""
from __future__ import annotations

import sqlite3

import pytest

from livingmemory.ports.errors import (
    ConflictError,
    DataIntegrityError,
    InvalidRequestError,
    TransientError,
)
from livingmemory.storage import create_document_store

pytestmark = pytest.mark.asyncio


async def test_busy_writer_maps_to_transient(tmp_path, text_processor, doc_factory):
    store = create_document_store(
        str(tmp_path / "busy.db"), text_processor=text_processor, busy_timeout_ms=100
    )
    await store.initialize()
    await store.migrate()
    blocker = sqlite3.connect(str(tmp_path / "busy.db"))
    try:
        blocker.execute("BEGIN IMMEDIATE")
        with pytest.raises(TransientError):
            await store.upsert(doc_factory(1))
    finally:
        blocker.rollback()
        blocker.close()
        await store.close()


async def test_corrupt_database_maps_to_data_integrity(tmp_path, text_processor):
    path = tmp_path / "corrupt.db"
    store = create_document_store(str(path), text_processor=text_processor)
    await store.initialize()
    await store.migrate()
    await store.close()
    path.write_bytes(b"this is definitely not a sqlite database" * 32)
    broken = create_document_store(str(path), text_processor=text_processor)
    try:
        with pytest.raises(DataIntegrityError):
            await broken.initialize()
    finally:
        # close() must stay usable even though initialize failed
        await broken.close()


async def test_checksum_tamper_maps_to_data_integrity(tmp_path, text_processor):
    path = tmp_path / "tamper.db"
    store = create_document_store(str(path), text_processor=text_processor)
    await store.initialize()
    await store.migrate()
    raw = sqlite3.connect(str(path))
    raw.execute("UPDATE lm_schema_version SET checksum = ?", ("deadbeef",))
    raw.commit()
    raw.close()
    try:
        with pytest.raises(DataIntegrityError):
            await store.migrate()
    finally:
        await store.close()


async def test_unique_violation_outside_upsert_maps_to_conflict(store):
    # the vector generation fingerprint uniqueness flows through translation
    from livingmemory.ports.types import IndexMetadata
    import time

    base = dict(
        embedding_model="m",
        dimension=4,
        version="v",
        fingerprint="dup",
        generation=0,
        created_at=time.time(),
        count=0,
    )
    await store.create_vector_generation(IndexMetadata(**base))
    with pytest.raises(ConflictError):
        await store.create_vector_generation(IndexMetadata(**base))


async def test_error_messages_do_not_leak_memory_text(store, doc_factory):
    first = doc_factory(2)
    first_id = await store.upsert(first)
    second = doc_factory(3)
    second_id = await store.upsert(second)
    try:
        await store.upsert(
            __import__("dataclasses").replace(
                second, memory_id=second_id, doc_id=first.doc_id
            )
        )
    except ConflictError as exc:
        assert "secret-token-text" not in str(exc)