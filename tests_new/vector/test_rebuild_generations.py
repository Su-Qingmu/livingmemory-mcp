"""Rebuild generations, checkpoint/resume, idempotency and fingerprint tests."""

from __future__ import annotations

import shutil

import pytest

from livingmemory.ports.errors import (
    ConflictError,
    DataIntegrityError,
    InvalidRequestError,
    TransientError,
)
from livingmemory.ports.types import IndexMetadata
from livingmemory.vector import HashingEmbedder
from livingmemory.vector.generations import compute_fingerprint

DIM = 64
ITEMS = [
    (1, "alpha one"),
    (2, "beta two"),
    (3, "gamma three"),
    (4, "delta four"),
    (5, "epsilon five"),
]


def basis(index: int, dim: int = DIM) -> list[float]:
    vector = [0.0] * dim
    vector[index] = 1.0
    return vector


class CountingProvider:
    """Wraps HashingEmbedder and records calls; can fail once on a chosen call."""

    def __init__(self, base, *, fail_on_call: int | None = None) -> None:
        self._base = base
        self.model = base.model
        self.calls: list[list[str]] = []
        self._fail_on_call = fail_on_call
        self._failed = False

    def get_dim(self) -> int:
        return self._base.get_dim()

    async def embed_texts(self, texts):
        self.calls.append(list(texts))
        if (
            self._fail_on_call is not None
            and len(self.calls) == self._fail_on_call
            and not self._failed
        ):
            self._failed = True
            raise RuntimeError("simulated provider outage")
        return await self._base.embed_texts(texts)


@pytest.mark.asyncio
async def test_rebuild_builds_active_generation_with_progress(
    vector_index, provider, store, data_dir
):
    progress = []
    report = await vector_index.rebuild(
        ITEMS,
        batch_size=2,
        on_progress=lambda done, total: progress.append((done, total)),
    )
    assert report.completed is True
    assert report.processed == 5
    assert report.failed == 0
    assert report.skipped == 0
    assert report.dimension == DIM
    assert report.embedding_model == provider.model
    assert report.index_version == "flat-idmap-v1"
    assert report.resumed_from is None
    assert report.error is None
    assert report.duration_ms >= 0.0
    assert report.generation >= 1
    assert progress == [(2, 5), (4, 5), (5, 5)]

    assert await vector_index.checkpoint() is None
    meta = await vector_index.metadata()
    assert meta is not None
    assert meta.generation == report.generation
    assert meta.state == "active"
    assert meta.count == 5
    assert meta.embedding_model == provider.model
    assert meta.dimension == DIM
    assert meta.version == "flat-idmap-v1"
    assert meta.fingerprint == compute_fingerprint(provider.model, DIM, "flat-idmap-v1")

    stats = await vector_index.stats()
    assert stats.enabled is True
    assert stats.count == 5
    assert stats.generation == report.generation
    assert stats.persisted is True

    row = store.row(report.generation)
    assert row["state"] == "active"
    assert row["built_count"] == 5
    assert row["total_count"] == 5
    assert row["last_memory_id"] == 5
    assert row["error"] is None

    faiss_dir = data_dir / "faiss"
    assert (faiss_dir / (f"index-{report.generation:d}.index")).is_file()
    assert not (faiss_dir / (f"building-{report.generation:d}.index")).exists()
    assert not (faiss_dir / "rebuild-checkpoint.json").exists()

    for memory_id, text in ITEMS:
        hits = await vector_index.search_by_text(text, k=1)
        assert hits
        assert hits[0].memory_id == memory_id
        assert hits[0].score == pytest.approx(1.0, abs=1e-6)


@pytest.mark.asyncio
async def test_rebuild_accepts_async_source_and_deduplicates_ids(vector_index):
    async def source():
        yield (2, "beta two")
        yield (1, "alpha one")
        yield (2, "beta two updated")

    report = await vector_index.rebuild(source(), batch_size=1)
    assert report.processed == 2
    assert (await vector_index.stats()).count == 2
    hits = await vector_index.search_by_text("beta two updated", k=1)
    assert hits[0].memory_id == 2
    assert hits[0].score == pytest.approx(1.0, abs=1e-6)


@pytest.mark.asyncio
async def test_rebuild_empty_source_creates_active_empty_generation(vector_index):
    report = await vector_index.rebuild([])
    assert report.processed == 0
    assert report.completed is True
    meta = await vector_index.metadata()
    assert meta is not None
    assert meta.state == "active"
    assert meta.count == 0
    stats = await vector_index.stats()
    assert stats.count == 0
    assert stats.generation == report.generation
    assert await vector_index.search_by_vector(basis(0), k=5) == []


@pytest.mark.asyncio
async def test_repeated_rebuild_is_idempotent_and_retires_old_generations(
    vector_index, store, data_dir
):
    first = await vector_index.rebuild(ITEMS, batch_size=2)
    first_hits = {}
    for memory_id, text in ITEMS:
        hits = await vector_index.search_by_text(text, k=3)
        first_hits[memory_id] = [hit.memory_id for hit in hits]

    second = await vector_index.rebuild(ITEMS, batch_size=2)
    assert second.generation != first.generation
    assert second.processed == len(ITEMS)
    assert second.resumed_from is None
    assert (await vector_index.stats()).count == len(ITEMS)
    meta = await vector_index.metadata()
    assert meta is not None
    assert meta.generation == second.generation
    assert meta.state == "active"
    assert store.row(first.generation)["state"] == "retired"
    assert store.row(second.generation)["state"] == "active"

    for memory_id, text in ITEMS:
        hits = await vector_index.search_by_text(text, k=3)
        assert [hit.memory_id for hit in hits] == first_hits[memory_id]
        assert hits[0].memory_id == memory_id

    third = await vector_index.rebuild(ITEMS, batch_size=2)
    assert third.generation != second.generation
    assert store.row(third.generation)["state"] == "active"
    assert store.row(second.generation)["state"] == "retired"
    assert store.row(first.generation)["state"] == "retired"

    faiss_dir = data_dir / "faiss"
    assert (faiss_dir / (f"index-{first.generation:d}.index")).is_file()
    assert (faiss_dir / (f"index-{second.generation:d}.index")).is_file()
    assert (faiss_dir / (f"index-{third.generation:d}.index")).is_file()

    deleted = await vector_index.cleanup_generations(keep=1)
    assert deleted == 1
    assert first.generation not in store.states()
    assert store.row(second.generation)["state"] == "retired"
    assert store.row(third.generation)["state"] == "active"
    assert not (faiss_dir / (f"index-{first.generation:d}.index")).exists()
    assert (faiss_dir / (f"index-{second.generation:d}.index")).is_file()
    assert (faiss_dir / (f"index-{third.generation:d}.index")).is_file()
    assert await vector_index.cleanup_generations(keep=1) == 0


@pytest.mark.asyncio
async def test_rebuild_interrupt_and_resume_same_instance(
    vector_index, provider, store
):
    calls = []
    state = {"fail": True}

    async def flaky_embed(texts):
        calls.append(list(texts))
        if state["fail"] and len(calls) == 2:
            state["fail"] = False
            raise RuntimeError("simulated provider drop")
        return await provider.embed_texts(texts)

    with pytest.raises(TransientError) as excinfo:
        await vector_index.rebuild(ITEMS, embed=flaky_embed, batch_size=2)
    assert "interrupted" in str(excinfo.value)
    assert calls == [["alpha one", "beta two"], ["gamma three", "delta four"]]

    checkpoint = await vector_index.checkpoint()
    assert checkpoint is not None
    assert checkpoint.processed == 2
    assert checkpoint.last_memory_id == 2
    assert checkpoint.total == 5
    assert checkpoint.dimension == DIM
    assert checkpoint.embedding_model == provider.model
    assert checkpoint.fingerprint == compute_fingerprint(
        provider.model, DIM, "flat-idmap-v1"
    )
    generation = checkpoint.generation

    row = store.row(generation)
    assert row["state"] == "building"
    assert row["built_count"] == 2
    assert row["total_count"] == 5
    assert row["last_memory_id"] == 2
    assert row["error"] is not None
    assert "RuntimeError" in row["error"]
    assert await vector_index.metadata() is None
    assert (await vector_index.stats()).count == 0

    calls.clear()
    report = await vector_index.rebuild(ITEMS, embed=flaky_embed, batch_size=2)
    assert calls == [["gamma three", "delta four"], ["epsilon five"]]
    assert report.generation == generation
    assert report.processed == 5
    assert report.completed is True
    assert report.resumed_from is not None
    assert report.resumed_from.generation == generation
    assert report.resumed_from.processed == 2
    assert report.resumed_from.last_memory_id == 2
    assert await vector_index.checkpoint() is None
    assert (await vector_index.stats()).count == 5
    assert (await vector_index.metadata()).generation == generation
    assert store.row(generation)["state"] == "active"
    for memory_id, text in ITEMS:
        hits = await vector_index.search_by_text(text, k=1)
        assert hits[0].memory_id == memory_id


@pytest.mark.asyncio
async def test_rebuild_resume_after_index_restart(make_index, provider, data_dir):
    counting = CountingProvider(provider, fail_on_call=2)
    first_index = make_index(provider=counting)
    await first_index.initialize()
    with pytest.raises(TransientError):
        await first_index.rebuild(ITEMS, batch_size=2)
    checkpoint = await first_index.checkpoint()
    assert checkpoint is not None
    assert checkpoint.processed == 2
    await first_index.close()

    faiss_dir = data_dir / "faiss"
    assert (faiss_dir / (f"building-{checkpoint.generation:d}.index")).is_file()
    assert (faiss_dir / "rebuild-checkpoint.json").is_file()
    assert counting.calls == [["alpha one", "beta two"], ["gamma three", "delta four"]]

    second_index = make_index(provider=counting)
    await second_index.initialize()
    try:
        assert second_index.enabled is True
        assert await second_index.checkpoint() == checkpoint
        report = await second_index.rebuild(ITEMS, batch_size=2)
        assert report.generation == checkpoint.generation
        assert report.processed == 5
        assert report.resumed_from is not None
        assert counting.calls[2:] == [["gamma three", "delta four"], ["epsilon five"]]
        assert (await second_index.stats()).count == 5
        assert (await second_index.metadata()).generation == checkpoint.generation
    finally:
        await second_index.close()


@pytest.mark.asyncio
async def test_rebuild_resume_false_discards_building_generation(
    vector_index, provider, store
):
    calls = 0

    async def fail_second(texts):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated drop")
        return await provider.embed_texts(texts)

    with pytest.raises(TransientError):
        await vector_index.rebuild(ITEMS, embed=fail_second, batch_size=2)
    checkpoint = await vector_index.checkpoint()
    assert checkpoint is not None
    old_generation = checkpoint.generation

    report = await vector_index.rebuild(ITEMS, batch_size=2, resume=False)
    assert report.generation != old_generation
    assert report.resumed_from is None
    assert report.processed == 5
    assert store.row(old_generation)["state"] == "failed"
    assert store.row(report.generation)["state"] == "active"
    assert (await vector_index.stats()).count == 5
    assert await vector_index.checkpoint() is None


@pytest.mark.asyncio
async def test_rebuild_provider_dimension_mismatch_fails_generation(
    vector_index, store, data_dir
):
    async def bad_embed(texts):
        return [[1.0, 0.0, 0.0] for _ in texts]

    with pytest.raises(DataIntegrityError):
        await vector_index.rebuild(ITEMS, embed=bad_embed, batch_size=2)

    rows = store.rows()
    assert len(rows) == 1
    failed = rows[0]
    assert failed["state"] == "failed"
    assert failed["error"] is not None
    assert "DataIntegrityError" in failed["error"]
    assert await vector_index.checkpoint() is None
    assert await vector_index.metadata() is None
    assert (await vector_index.stats()).count == 0

    faiss_dir = data_dir / "faiss"
    assert not (faiss_dir / (f"building-{failed['generation']:d}.index")).exists()
    assert not (faiss_dir / "rebuild-checkpoint.json").exists()

    report = await vector_index.rebuild(ITEMS, batch_size=2)
    assert report.generation != failed["generation"]
    assert report.processed == 5
    assert (await vector_index.metadata()).generation == report.generation
    assert store.row(failed["generation"])["state"] == "failed"


@pytest.mark.asyncio
async def test_fingerprint_change_after_interruption_starts_new_generation(
    make_index, store, data_dir
):
    provider_a = HashingEmbedder(dim=DIM, model="model-a")
    provider_b = HashingEmbedder(dim=DIM, model="model-b")
    index_a = make_index(provider=provider_a)
    await index_a.initialize()
    calls = 0

    async def fail_second(texts):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated drop")
        return await provider_a.embed_texts(texts)

    with pytest.raises(TransientError):
        await index_a.rebuild(ITEMS, embed=fail_second, batch_size=2)
    checkpoint = await index_a.checkpoint()
    assert checkpoint is not None
    old_generation = checkpoint.generation
    assert checkpoint.fingerprint == compute_fingerprint(
        "model-a", DIM, "flat-idmap-v1"
    )
    await index_a.close()

    index_b = make_index(provider=provider_b)
    await index_b.initialize()
    try:
        assert index_b.enabled is True
        assert await index_b.metadata() is None
        report = await index_b.rebuild(ITEMS, batch_size=2)
        assert report.generation != old_generation
        assert report.processed == 5
        assert report.resumed_from is None
        assert report.embedding_model == "model-b"

        meta = await index_b.metadata()
        assert meta is not None
        assert meta.generation == report.generation
        assert meta.embedding_model == "model-b"
        assert meta.fingerprint == compute_fingerprint("model-b", DIM, "flat-idmap-v1")
        assert meta.state == "active"

        old_row = store.row(old_generation)
        assert old_row["state"] == "failed"
        assert old_row["error"] is not None
        faiss_dir = data_dir / "faiss"
        assert not (faiss_dir / (f"building-{old_generation:d}.index")).exists()
        assert await index_b.checkpoint() is None
        assert (await index_b.stats()).count == 5
    finally:
        await index_b.close()


@pytest.mark.asyncio
async def test_initialize_active_fingerprint_mismatch_raises(make_index, provider):
    index_a = make_index(provider=provider)
    await index_a.initialize()
    await index_a.rebuild(ITEMS, batch_size=2)
    await index_a.close()

    index_b = make_index(provider=HashingEmbedder(dim=DIM, model="other-model"))
    with pytest.raises(DataIntegrityError):
        await index_b.initialize()
    await index_b.close()


@pytest.mark.asyncio
async def test_initialize_persisted_index_dimension_mismatch_raises(
    make_index, store, tmp_path
):
    dir_a = tmp_path / "dim-a"
    dir_b = tmp_path / "dim-b"
    store_b = type(store)()
    provider_a = HashingEmbedder(dim=DIM, model="same-model")
    provider_b = HashingEmbedder(dim=32, model="same-model")
    index_a = make_index(provider=provider_a, data_dir_override=dir_a)
    index_b = make_index(
        provider=provider_b, store_override=store_b, data_dir_override=dir_b
    )
    await index_a.initialize()
    await index_b.initialize()
    try:
        await index_a.add([1], [basis(0, DIM)])
        await index_b.add([1], [basis(0, 32)])
    finally:
        await index_a.close()
        await index_b.close()

    source = dir_b / "faiss" / "index-1.index"
    target = dir_a / "faiss" / "index-1.index"
    assert source.is_file() and target.is_file()
    shutil.copyfile(source, target)

    reopened = make_index(provider=provider_a, data_dir_override=dir_a)
    with pytest.raises(DataIntegrityError):
        await reopened.initialize()
    await reopened.close()


@pytest.mark.asyncio
async def test_activate_generation_promotes_building_shadow(
    vector_index, provider, store, data_dir
):
    calls = 0

    async def fail_second(texts):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated drop")
        return await provider.embed_texts(texts)

    with pytest.raises(TransientError):
        await vector_index.rebuild(ITEMS, embed=fail_second, batch_size=2)
    checkpoint = await vector_index.checkpoint()
    assert checkpoint is not None
    generation = checkpoint.generation

    faiss_dir = data_dir / "faiss"
    assert (faiss_dir / (f"building-{generation:d}.index")).is_file()
    await vector_index.activate_generation(generation)
    assert await vector_index.checkpoint() is None
    assert not (faiss_dir / (f"building-{generation:d}.index")).exists()
    assert (faiss_dir / (f"index-{generation:d}.index")).is_file()
    meta = await vector_index.metadata()
    assert meta is not None
    assert meta.generation == generation
    assert meta.state == "active"
    stats = await vector_index.stats()
    assert stats.count == 2
    assert stats.generation == generation
    assert store.row(generation)["state"] == "active"

    query = (await provider.embed_texts(["epsilon five"]))[0]
    hits = await vector_index.search_by_vector(query, k=10)
    assert {hit.memory_id for hit in hits} == {1, 2}

    with pytest.raises(ConflictError):
        await vector_index.activate_generation(generation)
    with pytest.raises(InvalidRequestError):
        await vector_index.activate_generation(9999)
    with pytest.raises(InvalidRequestError):
        await vector_index.activate_generation("bad")


@pytest.mark.asyncio
async def test_activate_generation_missing_shadow_file_raises(
    vector_index, store, provider
):
    dim = provider.get_dim()
    meta = IndexMetadata(
        embedding_model=provider.model,
        dimension=dim,
        version="flat-idmap-v1",
        fingerprint=compute_fingerprint(provider.model, dim, "flat-idmap-v1"),
        generation=0,
        created_at=0.0,
        state="building",
        count=0,
    )
    generation = await store.create_vector_generation(meta)
    with pytest.raises(DataIntegrityError):
        await vector_index.activate_generation(generation)


@pytest.mark.asyncio
async def test_rebuild_validation_errors(vector_index):
    with pytest.raises(InvalidRequestError):
        await vector_index.rebuild(ITEMS, batch_size=0)
    with pytest.raises(InvalidRequestError):
        await vector_index.rebuild(ITEMS, batch_size=True)
    with pytest.raises(InvalidRequestError):
        await vector_index.rebuild(ITEMS, on_progress=123)
    with pytest.raises(InvalidRequestError):
        await vector_index.rebuild(None)
    with pytest.raises(InvalidRequestError):
        await vector_index.rebuild([(0, "bad id")])
    with pytest.raises(InvalidRequestError):
        await vector_index.rebuild([(1, 123)])
    with pytest.raises(InvalidRequestError):
        await vector_index.rebuild([("not-a-pair",)])
    with pytest.raises(InvalidRequestError):
        await vector_index.cleanup_generations(keep=0)
    assert (await vector_index.stats()).count == 0
