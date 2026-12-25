"""Lifecycle, disabled branch, CRUD, validation, transaction and reconcile tests."""

from __future__ import annotations

import importlib

import pytest

from livingmemory.ports import VectorIndex
from livingmemory.ports.errors import (
    CapabilityUnavailableError,
    ClosedError,
    DataIntegrityError,
    InvalidRequestError,
)

DIM = 64


def basis(index: int, dim: int = DIM) -> list[float]:
    vector = [0.0] * dim
    vector[index] = 1.0
    return vector


@pytest.mark.asyncio
async def test_protocol_runtime_check_and_initial_metadata(vector_index, provider):
    assert isinstance(vector_index, VectorIndex)
    assert vector_index.enabled is True
    assert vector_index.dimension == provider.get_dim() == DIM
    assert await vector_index.metadata() is None
    stats = await vector_index.stats()
    assert stats.enabled is True
    assert stats.dimension == DIM
    assert stats.count == 0
    assert stats.generation is None
    assert stats.metadata is None
    assert stats.persisted is False
    assert stats.index_type == "IndexIDMap2(IndexFlatL2)"
    assert await vector_index.checkpoint() is None


@pytest.mark.asyncio
async def test_lifecycle_before_initialize_and_after_close(make_index, provider):
    index = make_index(provider=provider)
    assert index.enabled is False
    assert index.dimension == 0
    with pytest.raises(ClosedError):
        await index.stats()
    with pytest.raises(ClosedError):
        await index.add([1], [basis(0)])

    await index.initialize()
    await index.initialize()
    assert index.enabled is True

    await index.close()
    await index.close()
    assert index.enabled is False
    with pytest.raises(ClosedError):
        await index.search_by_vector(basis(0))
    with pytest.raises(ClosedError):
        await index.initialize()


@pytest.mark.asyncio
async def test_disabled_branch_without_provider(disabled_index):
    assert disabled_index.enabled is False
    assert disabled_index.dimension == 0
    assert await disabled_index.metadata() is None
    stats = await disabled_index.stats()
    assert stats.enabled is False
    assert stats.dimension == 0
    assert stats.count == 0
    assert stats.generation is None
    assert stats.persisted is False
    assert await disabled_index.checkpoint() is None
    assert await disabled_index.add_texts([1], ["hello"]) == 0
    assert await disabled_index.remove([1]) is None
    assert await disabled_index.reconcile({1, 2}) == {
        "missing": 2,
        "orphan": 0,
        "repaired": 0,
    }

    with pytest.raises(CapabilityUnavailableError):
        await disabled_index.add([1], [basis(0)])
    with pytest.raises(CapabilityUnavailableError):
        await disabled_index.search_by_vector(basis(0))
    with pytest.raises(CapabilityUnavailableError):
        await disabled_index.search_by_text("hello")
    with pytest.raises(CapabilityUnavailableError):
        await disabled_index.rebuild([(1, "hello")])


@pytest.mark.asyncio
async def test_disabled_when_faiss_runtime_missing(monkeypatch, make_index, provider):
    module = importlib.import_module("livingmemory.vector.faiss_index")
    monkeypatch.setattr(module, "_faiss", None)
    index = make_index(provider=provider)
    await index.initialize()
    assert index.enabled is False
    assert index.dimension == 0
    with pytest.raises(CapabilityUnavailableError):
        await index.search_by_vector(basis(0, dim=4))
    await index.close()


@pytest.mark.asyncio
async def test_add_search_replace_remove_and_restart(
    vector_index, make_index, provider, data_dir
):
    e1, e2, e3 = basis(0), basis(1), basis(2)
    await vector_index.add([1, 2, 3], [e1, e2, e3])

    stats = await vector_index.stats()
    assert stats.count == 3
    assert stats.persisted is True
    meta = await vector_index.metadata()
    assert meta is not None
    assert meta.state == "active"
    assert meta.count == 3
    assert meta.embedding_model == provider.model
    assert meta.dimension == DIM
    assert meta.version == "flat-idmap-v1"
    generation = meta.generation

    hits = await vector_index.search_by_vector(e1, k=3)
    assert len(hits) == 3
    assert hits[0].memory_id == 1
    assert {hit.memory_id for hit in hits[1:]} == {2, 3}
    assert hits[0].distance == pytest.approx(0.0, abs=1e-6)
    assert hits[0].score == pytest.approx(1.0, abs=1e-6)
    hit2 = next(hit for hit in hits if hit.memory_id == 2)
    assert hit2.distance == pytest.approx(2.0, abs=1e-5)
    assert hit2.score == pytest.approx(0.0, abs=1e-5)
    for hit in hits:
        assert hit.score == pytest.approx(1.0 - hit.distance / 2.0, abs=1e-6)

    filtered = await vector_index.search_by_vector(e1, k=2, allowed_ids={2, 3})
    assert {hit.memory_id for hit in filtered} == {2, 3}
    assert await vector_index.search_by_vector(e1, k=2, allowed_ids=set()) == []

    # Replacing an existing id must not duplicate rows.
    await vector_index.add([1], [e2])
    assert (await vector_index.stats()).count == 3
    hits2 = await vector_index.search_by_vector(e2, k=3)
    assert {hit.memory_id for hit in hits2[:2]} == {1, 2}
    assert hits2[0].distance == pytest.approx(0.0, abs=1e-6)
    assert hits2[1].distance == pytest.approx(0.0, abs=1e-6)

    await vector_index.remove([2])
    await vector_index.remove([999])
    await vector_index.remove([])
    assert (await vector_index.stats()).count == 2
    after = await vector_index.search_by_vector(e2, k=5)
    assert 2 not in {hit.memory_id for hit in after}
    assert 1 in {hit.memory_id for hit in after}

    await vector_index.close()
    reopened = make_index(provider=provider)
    await reopened.initialize()
    try:
        assert reopened.enabled is True
        assert (await reopened.stats()).count == 2
        assert (await reopened.metadata()).generation == generation
        by_e2 = await reopened.search_by_vector(e2, k=1)
        assert [hit.memory_id for hit in by_e2] == [1]
        by_e3 = await reopened.search_by_vector(e3, k=1)
        assert [hit.memory_id for hit in by_e3] == [3]
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_add_texts_and_search_by_text(vector_index, provider):
    ids = [10, 11, 12]
    texts = ["alpha beta gamma", "中文记忆测试", "delta epsilon"]
    assert await vector_index.add_texts(ids, texts) == 3
    assert (await vector_index.stats()).count == 3
    for memory_id, text in zip(ids, texts):
        hits = await vector_index.search_by_text(text, k=3)
        assert hits
        assert hits[0].memory_id == memory_id
        assert hits[0].score == pytest.approx(1.0, abs=1e-6)

    calls = []

    async def embed(batch):
        calls.append(list(batch))
        return await provider.embed_texts(batch)

    assert (
        await vector_index.add_texts([13], ["custom callback text"], embed=embed) == 1
    )
    assert calls == [["custom callback text"]]
    assert (await vector_index.stats()).count == 4
    query = (await provider.embed_texts(["custom callback text"]))[0]
    hits = await vector_index.search_by_vector(query, k=1)
    assert hits[0].memory_id == 13
    assert await vector_index.add_texts([], []) == 0
    with pytest.raises(InvalidRequestError):
        await vector_index.search_by_text("   ")
    with pytest.raises(InvalidRequestError):
        await vector_index.add_texts([1], ["a", "b"])


@pytest.mark.asyncio
async def test_add_texts_forwards_tx_to_generation_metadata(vector_index, store):
    class FakeTx:
        active = True

    tx = FakeTx()
    await vector_index.add_texts([1, 2], ["one", "two"], tx=tx)
    forwarded = [call for call in store.update_calls if call["tx"] is tx]
    assert forwarded
    meta = await vector_index.metadata()
    assert meta is not None
    assert forwarded[-1]["generation"] == meta.generation
    assert forwarded[-1]["built_count"] == 2


@pytest.mark.asyncio
async def test_caller_validation_dimension_mismatch_and_k_bounds(vector_index):
    with pytest.raises(InvalidRequestError):
        await vector_index.search_by_vector(basis(0), allowed_ids={-5})

    with pytest.raises(InvalidRequestError):
        await vector_index.add([1], [basis(0, dim=8)])
    assert (await vector_index.stats()).count == 0
    with pytest.raises(InvalidRequestError):
        await vector_index.add([1, 2], [basis(0)])
    with pytest.raises(InvalidRequestError):
        await vector_index.add([0], [basis(0)])
    with pytest.raises(InvalidRequestError):
        await vector_index.add([True], [basis(0)])
    with pytest.raises(InvalidRequestError):
        await vector_index.add([1, 1], [basis(0), basis(1)])
    with pytest.raises(InvalidRequestError):
        await vector_index.add([1], [[float("nan")] * DIM])
    with pytest.raises(InvalidRequestError):
        await vector_index.add([1], [[float("inf")] * DIM])
    assert (await vector_index.stats()).count == 0

    await vector_index.add([1], [basis(0)])
    for bad_k in (0, 101, -1, True, 1.5):
        with pytest.raises(InvalidRequestError):
            await vector_index.search_by_vector(basis(0), k=bad_k)
    with pytest.raises(InvalidRequestError):
        await vector_index.search_by_vector(basis(0, dim=8))
    with pytest.raises(InvalidRequestError):
        await vector_index.search_by_vector(basis(0), allowed_ids={0})
    assert [
        hit.memory_id for hit in await vector_index.search_by_vector(basis(0), k=1)
    ] == [1]
    assert [
        hit.memory_id for hit in await vector_index.search_by_vector(basis(0), k=100)
    ] == [1]


@pytest.mark.asyncio
async def test_provider_output_dimension_and_count_mismatch(vector_index):
    async def wrong_dim(batch):
        return [[1.0, 0.0, 0.0] for _ in batch]

    async def wrong_count(batch):
        return [[0.0] * DIM for _ in batch][: max(0, len(batch) - 1)]

    async def non_finite(batch):
        return [[float("nan")] * DIM for _ in batch]

    for embed in (wrong_dim, wrong_count, non_finite):
        with pytest.raises(DataIntegrityError):
            await vector_index.add_texts([1, 2], ["one", "two"], embed=embed)
    assert (await vector_index.stats()).count == 0


@pytest.mark.asyncio
async def test_reconcile_reports_missing_and_removes_orphans(
    vector_index, make_index, provider
):
    await vector_index.add([1, 2, 3], [basis(0), basis(1), basis(2)])
    first = await vector_index.reconcile({2, 3, 4})
    assert first == {"missing": 1, "orphan": 1, "repaired": 1}
    assert (await vector_index.stats()).count == 2
    remaining = {
        hit.memory_id for hit in await vector_index.search_by_vector(basis(0), k=100)
    }
    assert remaining == {2, 3}
    assert await vector_index.reconcile({2, 3, 4}) == {
        "missing": 1,
        "orphan": 0,
        "repaired": 0,
    }

    await vector_index.add([5], [basis(4)])
    kept = await vector_index.reconcile({2, 3}, remove_orphans=False)
    assert kept == {"missing": 0, "orphan": 1, "repaired": 0}
    assert (await vector_index.stats()).count == 3
    repaired = await vector_index.reconcile({2, 3})
    assert repaired == {"missing": 0, "orphan": 1, "repaired": 1}
    assert (await vector_index.stats()).count == 2

    await vector_index.close()
    reopened = make_index(provider=provider)
    await reopened.initialize()
    try:
        assert (await reopened.stats()).count == 2
        ids = {
            hit.memory_id for hit in await reopened.search_by_vector(basis(0), k=100)
        }
        assert ids == {2, 3}
    finally:
        await reopened.close()
