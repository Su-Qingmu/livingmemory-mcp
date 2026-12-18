"""End-to-end integration tests over the REAL storage/vector adapters.

Status: PLACEHOLDER SKIPS (M1 W3).  The real adapters are owned by W1-core
and have not landed yet - `livingmemory/` currently contains only `ports/`.
These tests stop skipping as soon as the modules import successfully; the
trigger condition is the module itself, not a date.

Trigger conditions:
* `livingmemory.storage` exists (real DocumentStore adapter, W1-core)
* `livingmemory.vector` exists (real VectorIndex adapter, W1-core)

When they activate, the tests run the frozen ADR-016 / ADR-017 flow over the
two low-level ports directly (the high-level ports have no real adapter yet):
  migrate -> upsert -> FTS -> FAISS rebuild (injected deterministic embed)
  -> vector search -> BM25-only degradation (no provider / no embed).
The adapter constructors are assumed to take the database path as their first
positional argument; if W1-core chooses a different shape, adjust the two
`_make_*` helpers - the assertions themselves are frozen-contract derived.
"""
from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from livingmemory.ports import CapabilityUnavailableError, DocumentStore, MemoryDoc, VectorIndex

storage_mod = pytest.importorskip(
    "livingmemory.storage",
    reason="real storage adapter (livingmemory.storage) not landed yet (W1-core); auto-activates when the module exists",
)
vector_mod = pytest.importorskip(
    "livingmemory.vector",
    reason="real vector adapter (livingmemory.vector) not landed yet (W1-core); auto-activates when the module exists",
)

pytestmark = pytest.mark.integration


def _protocol_members(port) -> set:
    members = set()
    for name, member in vars(port).items():
        if name.startswith("_"):
            continue
        if callable(member) or isinstance(member, property):
            members.add(name)
    return members


def _class_defines(cls, members: set) -> bool:
    return members.issubset({name for name in vars(cls) if not name.startswith("_")})


def _find_adapter(module, port, *, keyword: str):
    """Find the concrete adapter class in `module` implementing the frozen port.

    Matching is structural (class members cover the protocol members); no
    instance is created, so unknown constructor signatures do not matter here.
    """
    members = _protocol_members(port)
    package = module.__name__
    candidates = [
        obj
        for name, obj in vars(module).items()
        if inspect.isclass(obj)
        # The adapter may be re-exported from a submodule (e.g.
        # livingmemory.storage.document_store -> livingmemory.storage), so accept
        # classes defined inside the package as well as in the package itself.
        and (obj.__module__ == package or obj.__module__.startswith(package + "."))
        and keyword.lower() in name.lower()
        and _class_defines(obj, members)
    ]
    if not candidates:
        pytest.fail(
            f"{module.__name__} landed but no class matching {keyword!r} implements the "
            f"frozen {port.__name__} protocol; W1-core deliverable incomplete.",
        )
    return candidates[0]


def _make_store(tmp_path: Path):
    cls = _find_adapter(storage_mod, DocumentStore, keyword="store")
    return cls(str(tmp_path / "lm-storage.db"))


def _make_vector(store, tmp_path: Path, provider=None):
    cls = _find_adapter(vector_mod, VectorIndex, keyword="index")
    path = str(tmp_path / "lm-vector")
    # Constructor shapes differ between adapters; try the documented ones and
    # report the real failure instead of a bare TypeError.
    attempts = []
    if provider is not None:
        attempts.append(lambda: cls(path, store, provider=provider))
        attempts.append(lambda: cls(data_dir=path, store=store, provider=provider))
        attempts.append(lambda: cls(store=store, path=path, provider=provider))
    attempts.append(lambda: cls(path, store))
    attempts.append(lambda: cls(data_dir=path, store=store))
    attempts.append(lambda: cls(store=store, path=path))
    attempts.append(lambda: cls(store=store, data_dir=path))
    last_error: TypeError | None = None
    for build in attempts:
        try:
            return build()
        except TypeError as exc:
            last_error = exc
    raise AssertionError(f"cannot construct {cls.__name__}: {last_error}")


def _embedder(dim: int = 8):
    """Return a deterministic embedder exposed by the vector adapter, if any.

    The frozen VectorIndex contract requires a configured provider to know the
    embedding dimension (otherwise the adapter stays in BM25-only mode), so an
    end-to-end vector test must inject one.
    """
    for name in ("HashingEmbedder", "HashingEmbeddings", "SimpleEmbedder"):
        cls = getattr(vector_mod, name, None)
        if cls is None:
            continue
        try:
            return cls(dim=dim)
        except TypeError:
            return cls(dim)
    return None


@pytest.mark.asyncio
async def test_migrate_write_fts_faiss_end_to_end(tmp_path):
    """migrate() -> upsert -> FTS -> rebuild(embed) -> search_by_vector."""
    store = _make_store(tmp_path)
    await store.initialize()
    try:
        report = await store.migrate()
        assert report.to_version >= 1 and report.checksum_ok
        mid = await store.upsert(
            MemoryDoc(doc_id="e2e-1", text="番茄工作法安排早晨任务", created_at=1.0, updated_at=1.0, space_id="shared:main")
        )
        await store.upsert(
            MemoryDoc(doc_id="e2e-2", text="部署窗口在每周二", created_at=2.0, updated_at=2.0, space_id="shared:main")
        )
        hits = await store.search_fts("番茄")
        assert any(h.memory_id == mid for h in hits)

        provider = _embedder(8)
        vector = _make_vector(store, tmp_path, provider=provider)
        await vector.initialize()
        try:
            if provider is not None:
                async def embed(texts):
                    return await provider.embed_texts(texts)
            else:
                async def embed(texts):
                    return [[float(sum(ord(c) for c in t) % 97) / 97.0] * 8 for t in texts]

            rows = [(row.memory_id, row.text) for row in await store.list()]
            rebuild_report = await vector.rebuild(rows, embed=embed)
            assert rebuild_report.completed is True and rebuild_report.processed == len(rows)
            assert vector.enabled is True
            query_vector = (await embed(["番茄工作法安排早晨任务"]))[0]
            vec_hits = await vector.search_by_vector(query_vector, k=2)
            assert vec_hits and vec_hits[0].memory_id == mid
        finally:
            await vector.close()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_bm25_only_degradation_end_to_end(tmp_path):
    """No embedding provider: writes still succeed, vector calls raise 503 semantics."""
    store = _make_store(tmp_path)
    await store.initialize()
    try:
        await store.migrate()
        mid = await store.upsert(
            MemoryDoc(doc_id="e2e-bm25", text="无向量模式下的纯 BM25 检索", created_at=1.0, updated_at=1.0, space_id="shared:main")
        )
        hits = await store.search_fts("BM25")
        assert any(h.memory_id == mid for h in hits)

        vector = _make_vector(store, tmp_path)
        await vector.initialize()
        try:
            # No provider configured -> the frozen initialize() contract never
            # raises; it degrades to enabled=False / dimension=0 (ADR-016).
            assert vector.enabled is False
            assert vector.dimension == 0
            with pytest.raises(CapabilityUnavailableError):
                await vector.rebuild([(mid, "无向量模式下的纯 BM25 检索")])
            with pytest.raises(CapabilityUnavailableError):
                await vector.search_by_vector([0.1] * 8)
        finally:
            await vector.close()
    finally:
        await store.close()