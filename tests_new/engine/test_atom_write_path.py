"""W2b1: the write side now stores atoms and source messages too."""
from __future__ import annotations

import pytest

from livingmemory.models.memory_atom import AtomType, compute_ttl
from livingmemory.ports.types import DocumentQuery, MemoryWrite

from .conftest import make_ctx


def _atom(content: str, **overrides):
    payload = {"content": content, "atom_type": "factual", "importance": 0.5}
    payload.update(overrides)
    return payload


@pytest.mark.asyncio
async def test_write_persists_atoms_with_the_upstream_ttl(service):
    ctx = make_ctx()
    result = await service.writer.write(
        ctx,
        MemoryWrite(
            text="南通理工学院的图书馆在永兴路211号",
            space_id="space-a",
            atoms=(
                _atom("图书馆位于永兴路211号"),
                _atom("图书馆属于南通理工学院", atom_type="episodic", importance=0.8),
            ),
        ),
    )
    assert result.atoms_written == 2

    atoms = await service.store.list_atoms_by_parent(result.memory_id)
    assert len(atoms) == 2
    assert [atom.parent_memory_id for atom in atoms] == [result.memory_id] * 2
    assert atoms[0].atom_type == AtomType.FACTUAL
    assert atoms[1].atom_type == AtomType.EPISODIC

    expected_ttl, expected_decay = compute_ttl(AtomType.FACTUAL, 0.5, 0)
    assert atoms[0].ttl_days == pytest.approx(expected_ttl)
    assert atoms[0].decay_type == expected_decay
    assert atoms[0].expires_at > atoms[0].created_at
    # upstream computes the ttl from the atom type table
    assert atoms[0].ttl_days == pytest.approx(180.0)


@pytest.mark.asyncio
async def test_write_persists_one_atom_fts_row_per_atom(service):
    ctx = make_ctx()
    result = await service.writer.write(
        ctx,
        MemoryWrite(
            text="带原子的记忆",
            space_id="space-a",
            atoms=(_atom("图书馆在永兴路"), _atom("图书馆属于理工学院")),
        ),
    )
    rows = await service.store._fetchall(
        service.store._reader, "SELECT COUNT(*) FROM memory_atoms_fts", ()
    )
    assert int(rows[0][0]) == 2


@pytest.mark.asyncio
async def test_write_persists_the_source_record(service):
    ctx = make_ctx()
    result = await service.writer.write(
        ctx,
        MemoryWrite(
            text="带原文的记忆",
            space_id="space-a",
            source={"role": "user", "content": "图书馆在永兴路"},
        ),
    )
    stored = await service.store.get_memory_source(result.memory_id)
    assert stored == [{"role": "user", "content": "图书馆在永兴路"}]


@pytest.mark.asyncio
async def test_detail_can_include_atoms_and_source(service):
    ctx = make_ctx()
    result = await service.writer.write(
        ctx,
        MemoryWrite(
            text="可读出原子的记忆",
            space_id="space-a",
            atoms=(_atom("图书馆在永兴路"),),
            source={"role": "user", "content": "原文"},
        ),
    )
    detail = await service.search.get(
        ctx, result.memory_id, include_atoms=True, include_source=True
    )
    assert len(detail.atoms) == 1
    assert detail.atoms[0]["content"] == "图书馆在永兴路"
    assert detail.atoms[0]["atom_type"] == "factual"
    assert detail.source == ({"role": "user", "content": "原文"},)


@pytest.mark.asyncio
async def test_an_atom_failure_rolls_back_the_whole_write(service, monkeypatch):
    ctx = make_ctx()

    async def failing_insert(*args, **kwargs):
        raise RuntimeError("atom insert failed")

    monkeypatch.setattr(service.store, "insert_atoms", failing_insert)
    with pytest.raises(RuntimeError):
        await service.writer.write(
            ctx,
            MemoryWrite(
                text="会回滚的记忆",
                space_id="space-a",
                atoms=(_atom("图书馆在永兴路"),),
            ),
        )
    assert await service.store.count(DocumentQuery()) == 0
    health = await service.store.health()
    assert health.fts_rows == 0


@pytest.mark.asyncio
async def test_forget_removes_the_atoms_and_the_source(service):
    ctx = make_ctx()
    result = await service.writer.write(
        ctx,
        MemoryWrite(
            text="待遗忘的记忆",
            space_id="space-a",
            atoms=(_atom("图书馆在永兴路"),),
            source={"role": "user", "content": "原文"},
        ),
    )
    assert await service.writer.forget(ctx, [result.memory_id]) == 1
    assert await service.store.list_atoms_by_parent(result.memory_id) == []
    assert await service.store.get_memory_source(result.memory_id) is None
    rows = await service.store._fetchall(
        service.store._reader, "SELECT COUNT(*) FROM memory_atoms_fts", ()
    )
    assert int(rows[0][0]) == 0


@pytest.mark.asyncio
async def test_an_idempotent_replay_writes_the_atoms_once(service):
    ctx = make_ctx()
    payload = MemoryWrite(
        text="幂等写入带原子的记忆",
        space_id="space-a",
        atoms=(_atom("图书馆在永兴路"),),
    )
    first = await service.writer.write(ctx, payload, idempotency_key="atom-key")
    replay = await service.writer.write(ctx, payload, idempotency_key="atom-key")
    assert replay.idempotent_replay is True
    assert replay.memory_id == first.memory_id
    atoms = await service.store.list_atoms_by_parent(first.memory_id)
    assert len(atoms) == 1


@pytest.mark.asyncio
async def test_a_legacy_atom_type_falls_back_to_unknown(service):
    ctx = make_ctx()
    result = await service.writer.write(
        ctx,
        MemoryWrite(
            text="带旧类型原子的记忆",
            space_id="space-a",
            atoms=(_atom("旧版本原子", atom_type="rule"),),
        ),
    )
    atoms = await service.store.list_atoms_by_parent(result.memory_id)
    assert atoms[0].atom_type == AtomType.UNKNOWN


@pytest.mark.asyncio
async def test_count_atoms_reflects_the_written_atoms(service):
    ctx = make_ctx()
    assert await service.store.count_atoms() == 0
    await service.writer.write(
        ctx,
        MemoryWrite(
            text="统计原子的记忆",
            space_id="space-a",
            atoms=(_atom("甲"), _atom("乙")),
        ),
    )
    assert await service.store.count_atoms() == 2
