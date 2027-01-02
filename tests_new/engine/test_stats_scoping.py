"""Grant-scoped stats (A9): counts must never leak other spaces' totals.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import pytest
from livingmemory.mcp_server import MemoryTools
from livingmemory.ports.context import SpaceGrant
from livingmemory.ports.errors import PermissionDeniedError
from livingmemory.ports.types import MemoryWrite

from .conftest import make_ctx


async def _seed(service):
    writer_ctx = make_ctx(
        grants=(
            SpaceGrant("space-a", can_read=True, can_write=True),
            SpaceGrant("space-b", can_read=True, can_write=True),
        )
    )
    await service.writer.write(
        writer_ctx,
        MemoryWrite(
            text="甲空间的记忆，图书馆位于永兴路211号",
            space_id="space-a",
            atoms=({"content": "图书馆位于永兴路211号", "atom_type": "factual"},),
        ),
    )
    for i in range(3):
        await service.writer.write(
            writer_ctx,
            MemoryWrite(
                text=f"乙空间的秘密记忆第{i}条，我在南通理工学院读书",
                space_id="space-b",
                atoms=(
                    {"content": "我在南通理工学院读书", "atom_type": "factual"},
                    {"content": "南通理工学院在南通", "atom_type": "factual"},
                ),
            ),
        )


@pytest.mark.asyncio
async def test_stats_counts_only_readable_spaces(service):
    await _seed(service)
    only_a = make_ctx(grants=(SpaceGrant("space-a", can_read=True, can_write=True),))
    stats = await service.search.stats(only_a)
    assert stats.documents_total == 1
    assert stats.documents_active == 1
    assert stats.atoms_total == 1
    # Graph counts come only from space-a's source document.
    scoped = await service.store.graph_stats(space_ids=("space-a",))
    assert stats.graph_entries == scoped["graph_entries"]
    assert stats.graph_nodes == scoped["graph_nodes"]
    global_graph = await service.store.graph_stats()
    assert global_graph["graph_entries"] > scoped["graph_entries"]


@pytest.mark.asyncio
async def test_stats_space_ids_narrows_and_checks_grant(service):
    await _seed(service)
    both = make_ctx()  # read a + b
    stats_b = await service.search.stats(both, space_ids=("space-b",))
    assert stats_b.documents_total == 3
    assert stats_b.atoms_total == 6
    only_a = make_ctx(grants=(SpaceGrant("space-a", can_read=True, can_write=True),))
    with pytest.raises(PermissionDeniedError):
        await service.search.stats(only_a, space_ids=("space-b",))


@pytest.mark.asyncio
async def test_stats_no_readable_space_is_zeroes_not_global(service):
    await _seed(service)
    write_only = make_ctx(
        grants=(SpaceGrant("space-a", can_read=False, can_write=True),)
    )
    stats = await service.search.stats(write_only)
    assert stats.documents_total == 0
    assert stats.atoms_total == 0
    assert stats.graph_entries == 0
    assert stats.vector_count == 0


@pytest.mark.asyncio
async def test_stats_admin_path_still_counts_whole_store(service):
    await _seed(service)
    stats = await service.search.stats(None)
    assert stats.documents_total == 4
    assert stats.atoms_total == 7


@pytest.mark.asyncio
async def test_mcp_stats_tool_is_namespace_scoped(service):
    await _seed(service)
    tools = MemoryTools(service)
    out_a = await tools.stats(namespace="space-a")
    assert out_a["scope"] == "namespace"
    assert out_a["documents_total"] == 1
    out_b = await tools.stats(namespace="space-b")
    assert out_b["documents_total"] == 3
