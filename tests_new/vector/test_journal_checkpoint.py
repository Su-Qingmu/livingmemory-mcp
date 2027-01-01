"""WAL journal + throttled checkpoint (A10): crash recovery & write cost.

A "crash" here = abandoning the index object without close() (no
shutdown flush) and opening a fresh instance over the same data dir +
generation store.  Confirmed writes must survive via journal replay.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import asyncio

import pytest
from livingmemory.vector import FaissVectorIndex
from livingmemory.vector.journal import VectorJournal

DIM = 64


def basis(index: int) -> list[float]:
    vector = [0.0] * DIM
    vector[index] = 1.0
    return vector


def _journal_path(data_dir):
    return data_dir / "faiss" / "faiss-journal.bin"


@pytest.mark.asyncio
async def test_confirmed_writes_survive_crash_without_close(
    make_index, provider, data_dir
):
    index = make_index(provider=provider)
    await index.initialize()
    await index.add([1, 2, 3], [basis(0), basis(1), basis(2)])
    await index.remove([2])
    assert _journal_path(data_dir).stat().st_size > 0
    # Crash: no close(), no checkpoint.  The timer must not fire either.
    index._cancel_checkpoint_timer()
    del index

    reopened = make_index(provider=provider)
    await reopened.initialize()
    try:
        assert (await reopened.stats()).count == 2
        hits = await reopened.search_by_vector(basis(0), k=3)
        assert hits[0].memory_id == 1
        hits = await reopened.search_by_vector(basis(1), k=3)
        assert all(hit.memory_id != 2 for hit in hits)
    finally:
        await reopened.close()
    # Shutdown flush checkpointed and truncated the journal.
    assert _journal_path(data_dir).stat().st_size == 0


@pytest.mark.asyncio
async def test_torn_journal_tail_is_dropped_not_fatal(
    make_index, provider, data_dir
):
    index = make_index(provider=provider)
    await index.initialize()
    await index.add([1], [basis(0)])
    index._cancel_checkpoint_timer()
    del index
    # Simulate a crash mid-append: garbage tail after the good record.
    with open(_journal_path(data_dir), "ab") as fh:
        fh.write(b"\x00\x00\x10\x00partial-record-never-confirmed")

    reopened = make_index(provider=provider)
    await reopened.initialize()
    try:
        assert (await reopened.stats()).count == 1
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_writes_do_not_rewrite_full_index_each_time(
    make_index, provider, data_dir, monkeypatch
):
    import livingmemory.vector.faiss_index as faiss_mod

    writes = []
    original = faiss_mod._write_index_atomic

    def counting(index, path):
        writes.append(path)
        return original(index, path)

    monkeypatch.setattr(faiss_mod, "_write_index_atomic", counting)
    index = make_index(provider=provider)
    await index.initialize()
    for i in range(1, 21):
        await index.add([i], [basis(i % DIM)])
    # One write to create the generation file; the 20 mutations are
    # journal appends only (previously: 20 full O(n) rewrites).
    assert len(writes) == 1
    assert (await index.stats()).count == 20
    await index.flush()
    assert len(writes) == 2
    assert _journal_path(data_dir).stat().st_size == 0
    await index.close()


@pytest.mark.asyncio
async def test_checkpoint_threshold_by_ops(store, data_dir, provider):
    index = FaissVectorIndex(
        str(data_dir),
        store,
        provider=provider,
        journal_max_ops=4,
        journal_max_age_seconds=3600.0,
    )
    await index.initialize()
    for i in range(1, 5):
        await index.add([i], [basis(i)])
    # 4th journaled op hit the threshold -> checkpointed, journal empty.
    assert _journal_path(data_dir).stat().st_size == 0
    await index.add([5], [basis(5)])
    assert _journal_path(data_dir).stat().st_size > 0
    await index.close()
    assert _journal_path(data_dir).stat().st_size == 0

    reopened = FaissVectorIndex(str(data_dir), store, provider=provider)
    await reopened.initialize()
    try:
        assert (await reopened.stats()).count == 5
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_checkpoint_by_age(store, data_dir, provider):
    index = FaissVectorIndex(
        str(data_dir),
        store,
        provider=provider,
        journal_max_ops=1000,
        journal_max_age_seconds=0.05,
    )
    await index.initialize()
    await index.add([1], [basis(0)])
    assert _journal_path(data_dir).stat().st_size > 0
    await asyncio.sleep(0.3)
    assert _journal_path(data_dir).stat().st_size == 0
    await index.close()


def test_journal_record_roundtrip_and_crc(tmp_path):
    journal = VectorJournal(str(tmp_path / "j.bin"))
    journal.append_remove(3, [7, 8])
    records, good, total = journal.replay()
    assert good == total > 0
    assert records[0].generation == 3
    assert records[0].ids == (7, 8)
    # Corrupt the payload: replay must stop before it.
    data = bytearray((tmp_path / "j.bin").read_bytes())
    data[6] ^= 0xFF
    (tmp_path / "j.bin").write_bytes(bytes(data))
    records, good, total = journal.replay()
    assert records == []
    assert good == 0
    assert total > 0
