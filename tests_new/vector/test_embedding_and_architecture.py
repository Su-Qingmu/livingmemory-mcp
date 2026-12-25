"""Embedding helper and architecture import-boundary tests."""

from __future__ import annotations

import ast
import math
from pathlib import Path

import pytest

from livingmemory.ports.errors import DataIntegrityError
from livingmemory.vector import HashingEmbedder, OpenAICompatEmbedder


def _import_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    return roots


@pytest.mark.asyncio
async def test_hashing_embedder_is_deterministic_and_unit_normalized():
    embedder = HashingEmbedder(dim=32, model="hashing-unit")
    vectors = await embedder.embed_texts(["hello world", "hello world", "中文测试"])
    assert len(vectors) == 3
    assert vectors[0] == vectors[1]
    assert vectors[0] != vectors[2]
    for vector in vectors:
        assert len(vector) == 32
        assert math.isclose(
            math.sqrt(sum(v * v for v in vector)), 1.0, rel_tol=1e-9, abs_tol=1e-9
        )

    empty = (await embedder.embed_texts([""]))[0]
    assert len(empty) == 32
    assert all(value == pytest.approx(1.0 / math.sqrt(32)) for value in empty)
    assert embedder.get_dim() == 32
    assert embedder.model == "hashing-unit"


def test_hashing_embedder_rejects_bad_configuration():
    with pytest.raises(ValueError):
        HashingEmbedder(dim=0)
    with pytest.raises(ValueError):
        HashingEmbedder(dim=True)
    with pytest.raises(ValueError):
        HashingEmbedder(model="")


def test_openai_compat_embedder_parse_orders_and_validates_vectors():
    embedder = OpenAICompatEmbedder(
        "https://example.invalid/v1",
        "test-key",
        "text-embedding-test",
        3,
        timeout=1.0,
    )
    payload = {
        "data": [
            {"index": 1, "embedding": [0.0, 1.0, 0.0]},
            {"index": 0, "embedding": [1.0, 0.0, 0.0]},
        ]
    }
    assert embedder._parse(payload, 2) == [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]

    bad_payloads = [
        None,
        {"data": "nope"},
        {"data": []},
        {"data": [{"index": 0, "embedding": [1.0, 0.0]}]},
        {"data": [{"index": 0, "embedding": [1.0, float("nan"), 0.0]}]},
        {"data": [{"index": 0, "embedding": ["x", 0.0, 0.0]}]},
        {"data": [{"index": 0}]},
    ]
    for payload in bad_payloads:
        with pytest.raises(DataIntegrityError):
            embedder._parse(payload, 1)
    with pytest.raises(DataIntegrityError):
        embedder._parse({"data": [{"index": 0, "embedding": [1.0, 0.0, 0.0]}]}, 2)


def test_vector_import_boundaries():
    root = Path(__file__).resolve().parents[2]
    vector_dir = root / "livingmemory" / "vector"
    files = sorted(vector_dir.glob("*.py"))
    assert len(files) >= 5

    faiss_importers: set[str] = set()
    for path in files:
        imports = _import_roots(path)
        assert not ({"sqlite3", "aiosqlite", "astrbot"} & imports), path
        if "faiss" in imports:
            faiss_importers.add(path.name)
    assert faiss_importers == {"faiss_index.py"}

    ports_dir = root / "livingmemory" / "ports"
    for path in sorted(ports_dir.glob("*.py")):
        imports = _import_roots(path)
        assert not ({"faiss", "sqlite3", "aiosqlite", "astrbot"} & imports), path
