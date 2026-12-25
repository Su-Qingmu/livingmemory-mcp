"""The six vector generation methods (ADR-017 amendment A1)."""

from __future__ import annotations

import time

import pytest

from livingmemory.ports.errors import ConflictError, InvalidRequestError, NotFoundError
from livingmemory.ports.types import IndexMetadata

pytestmark = pytest.mark.asyncio


def meta(seq, *, state="building", fingerprint=None, **overrides):
    params = {
        "embedding_model": "text-embedding-test",
        "dimension": 8,
        "version": "faiss-v1",
        "fingerprint": fingerprint or f"fp-{seq}",
        "generation": 0,
        "created_at": time.time(),
        "state": state,
        "count": 0,
    }
    params.update(overrides)
    return IndexMetadata(**params)


async def test_create_returns_generation_id(store):
    generation = await store.create_vector_generation(meta(1))
    assert isinstance(generation, int) and generation > 0
    got = await store.get_vector_generation(generation)
    assert got is not None
    assert got.state == "building"
    assert got.embedding_model == "text-embedding-test"
    assert got.dimension == 8
    assert got.version == "faiss-v1"
    assert got.fingerprint == "fp-1"
    assert got.count == 0
    assert await store.get_vector_generation() is None  # no active yet


async def test_checkpoint_cursor_accepts_zero(store):
    """ADR-017 cursor semantics: 0 means "nothing processed yet" and is valid.

    The VectorIndex adapter stores last_memory_id=0 before the first batch and
    filters the remaining source rows with `memory_id > cursor`; rejecting 0
    would make a real FAISS rebuild fail on the very first checkpoint.
    """
    generation = await store.create_vector_generation(meta(7))
    await store.update_vector_generation(generation, last_memory_id=0, built_count=0)
    with pytest.raises(InvalidRequestError):
        await store.update_vector_generation(generation, last_memory_id=-1)


async def test_duplicate_building_same_fingerprint_conflicts(store):
    await store.create_vector_generation(meta(2, fingerprint="same"))
    with pytest.raises(ConflictError):
        await store.create_vector_generation(meta(3, fingerprint="same"))


async def test_second_active_conflicts(store):
    first = await store.create_vector_generation(meta(4))
    await store.activate_vector_generation(first)
    with pytest.raises(ConflictError):
        await store.create_vector_generation(meta(5, state="active"))


async def test_update_counters_and_checkpoint(store):
    generation = await store.create_vector_generation(meta(6))
    await store.update_vector_generation(
        generation,
        built_count=42,
        total_count=100,
        last_memory_id=7,
        vector_updated_at=123.5,
    )
    got = await store.get_vector_generation(generation)
    assert got.count == 42
    assert got.vector_updated_at == 123.5
    await store.update_vector_generation(generation, state="failed", error="boom")
    got = await store.get_vector_generation(generation)
    assert got.state == "failed"
    await store.update_vector_generation(generation)  # no-op is fine
    with pytest.raises(InvalidRequestError):
        await store.update_vector_generation(generation, state="bogus")
    with pytest.raises(InvalidRequestError):
        await store.update_vector_generation(0)


async def test_activate_is_atomic_switch(store):
    first = await store.create_vector_generation(meta(7))
    second = await store.create_vector_generation(meta(8))
    await store.activate_vector_generation(first)
    active = await store.get_vector_generation()
    assert active.generation == first
    await store.activate_vector_generation(second)
    active = await store.get_vector_generation()
    assert active.generation == second
    assert active.state == "active"
    rows = {m.generation: m for m in await store.list_vector_generations()}
    assert rows[first].state == "retired"
    assert rows[second].state == "active"
    with pytest.raises(NotFoundError):
        await store.activate_vector_generation(424242)


async def test_get_none_returns_active(store):
    first = await store.create_vector_generation(meta(9))
    assert await store.get_vector_generation() is None
    await store.activate_vector_generation(first)
    active = await store.get_vector_generation()
    assert active is not None and active.generation == first
    assert await store.get_vector_generation(424242) is None


async def test_list_newest_first_and_state_filter(store):
    g1 = await store.create_vector_generation(meta(10))
    g2 = await store.create_vector_generation(meta(11))
    g3 = await store.create_vector_generation(meta(12))
    listed = await store.list_vector_generations()
    assert [m.generation for m in listed] == [g3, g2, g1]  # newest first
    await store.activate_vector_generation(g1)
    building = await store.list_vector_generations(states=("building",))
    assert [m.generation for m in building] == [g3, g2]
    await store.activate_vector_generation(g2)  # g1 (active) becomes retired
    retired = await store.list_vector_generations(states=("retired",))
    assert [m.generation for m in retired] == [g1]
    with pytest.raises(InvalidRequestError):
        await store.list_vector_generations(states=("bogus",))


async def test_delete_rules(store):
    building = await store.create_vector_generation(meta(13))
    with pytest.raises(ConflictError):
        await store.delete_vector_generation(building)  # only retired/failed deletable

    active = await store.create_vector_generation(meta(14))
    await store.activate_vector_generation(active)
    with pytest.raises(ConflictError):
        await store.delete_vector_generation(active)

    await store.activate_vector_generation(
        building
    )  # building->active, active->retired
    failed = await store.create_vector_generation(meta(15))
    await store.update_vector_generation(failed, state="failed")
    assert await store.delete_vector_generation(failed) is True
    assert await store.delete_vector_generation(424242) is False
    # 'active' is retired now and deletable
    assert await store.delete_vector_generation(active) is True
    # 'building' is the active one: retire it via a fresh generation first
    newer = await store.create_vector_generation(meta(16))
    await store.activate_vector_generation(newer)
    assert await store.delete_vector_generation(building) is True


async def test_create_validates_meta(store):
    with pytest.raises(InvalidRequestError):
        await store.create_vector_generation(meta(16, dimension=0))
    with pytest.raises(InvalidRequestError):
        await store.create_vector_generation(meta(17, state="bogus"))
    with pytest.raises(InvalidRequestError):
        await store.create_vector_generation("not-a-meta")
