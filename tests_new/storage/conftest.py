"""Shared fixtures for the storage unit tests (W1-core)."""
from __future__ import annotations

import sys
import time
import uuid
from pathlib import Path

import pytest
import pytest_asyncio

WORKTREE_ROOT = Path(__file__).resolve().parents[2]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.ports.types import MemoryDoc
from livingmemory.storage import create_document_store


@pytest.fixture()
def text_processor() -> TextProcessor:
    """Deterministic built-in processor (no jieba dictionary load latency)."""
    return TextProcessor(tokenizer="builtin")


@pytest_asyncio.fixture()
async def store(tmp_path, text_processor):
    s = create_document_store(str(tmp_path / "store.db"), text_processor=text_processor)
    try:
        await s.initialize()
        await s.migrate()
        yield s
    finally:
        try:
            await s.close()
        except Exception:
            pass


@pytest.fixture()
def doc_factory():
    def make(seq: int, *, text: str | None = None, **overrides) -> MemoryDoc:
        now = time.time()
        params = dict(
            doc_id=f"doc-{seq:03d}-{uuid.uuid4().hex[:8]}",
            text=text if text is not None else f"memory number {seq} about topic {seq}",
            created_at=now,
            updated_at=now,
        )
        params.update(overrides)
        return MemoryDoc(**params)

    return make


@pytest.fixture()
def match_expr_factory(text_processor):
    """Simulate the retrieval layer: tokenise + CJK bigrams + OR-join."""
    def build(text: str) -> str:
        from livingmemory.kernel.text_processor import with_cjk_bigrams

        tokens = text_processor.tokenize(text, remove_stopwords=True)
        tokens = with_cjk_bigrams(tokens, text)
        quoted = [chr(34) + token.replace(chr(34), chr(34) * 2) + chr(34) for token in tokens]
        return " OR ".join(quoted)

    return build