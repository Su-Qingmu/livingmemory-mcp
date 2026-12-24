"""Shared fixtures for the graph layer tests (W2b2)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import pytest_asyncio

WORKTREE_ROOT = Path(__file__).resolve().parents[2]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from livingmemory.engine.service import MemoryService
from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.ports.context import AgentIdentity, RequestContext, SpaceGrant
from livingmemory.storage import create_document_store


@pytest.fixture()
def text_processor() -> TextProcessor:
    """Deterministic built-in processor (no jieba dictionary load latency)."""
    return TextProcessor(tokenizer="builtin")


@pytest_asyncio.fixture()
async def store(tmp_path, text_processor):
    """A migrated DocumentStore with the graph tables in place."""
    st = create_document_store(str(tmp_path / "graph.db"), text_processor=text_processor)
    await st.initialize()
    await st.migrate()
    try:
        yield st
    finally:
        try:
            await st.close()
        except Exception:
            pass


@pytest_asyncio.fixture()
async def service(tmp_path, text_processor):
    """The full engine (storage + BM25 + graph route)."""
    svc = MemoryService(str(tmp_path / "engine.db"), text_processor=text_processor)
    await svc.initialize()
    try:
        yield svc
    finally:
        try:
            await svc.close()
        except Exception:
            pass


def make_ctx(
    agent_id: str = "agent-1",
    grants: tuple[SpaceGrant, ...] | None = None,
    default_space_id: str | None = "space-a",
) -> RequestContext:
    if grants is None:
        grants = (
            SpaceGrant("space-a", can_read=True, can_write=True),
            SpaceGrant("space-b", can_read=True, can_write=False),
        )
    identity = AgentIdentity(
        agent_id=agent_id,
        token_id=f"token-{agent_id}",
        grants=grants,
        default_space_id=default_space_id,
    )
    return RequestContext(identity=identity, request_id=f"req-{agent_id}")