"""P2 recall latency: embedding cache/singleflight + parallel routes.

Timing assertions use generous margins (sleep-based fakes) so they
pin concurrency, not machine speed.  Example data is fictional.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from livingmemory.engine.retrieval.rrf_fusion import RRFFusion
from livingmemory.engine.search import MemorySearch
from livingmemory.ports.types import SearchSpec
from livingmemory.vector.embedding import CachingEmbeddingProvider, HashingEmbedder

from .conftest import make_ctx


class CountingEmbedder:
    def __init__(self, delay=0.05, fail_first=False):
        self._inner = HashingEmbedder(dim=32)
        self.model = self._inner.model
        self.delay = delay
        self.calls = 0
        self.fail_first = fail_first

    def get_dim(self):
        return self._inner.get_dim()

    async def embed_texts(self, texts):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail_first and self.calls == 1:
            raise RuntimeError("provider down")
        return await self._inner.embed_texts(texts)


@pytest.mark.asyncio
async def test_embedding_singleflight_and_cache():
    inner = CountingEmbedder()
    provider = CachingEmbeddingProvider(inner)
    # Five concurrent identical queries share one provider call.
    results = await asyncio.gather(
        *(provider.embed_texts(["星野书店的纸飞机"]) for _ in range(5))
    )
    assert inner.calls == 1
    assert all(result == results[0] for result in results)
    # Later repeat hits the cache, still one call.
    await provider.embed_texts(["星野书店的纸飞机"])
    assert inner.calls == 1
    assert provider.cache_hits >= 1
    # Batch with one cached + one new text only fetches the new one.
    await provider.embed_texts(["星野书店的纸飞机", "月亮邮局的明信片"])
    assert inner.calls == 2


@pytest.mark.asyncio
async def test_embedding_cache_ttl_eviction_and_errors():
    inner = CountingEmbedder(delay=0)
    now = [1000.0]
    provider = CachingEmbeddingProvider(
        inner, max_size=2, ttl_seconds=10, clock=lambda: now[0]
    )
    await provider.embed_texts(["甲"])
    await provider.embed_texts(["乙"])
    await provider.embed_texts(["丙"])  # evicts 甲 (LRU, size 2)
    assert inner.calls == 3
    await provider.embed_texts(["甲"])
    assert inner.calls == 4
    now[0] += 11  # TTL expiry
    await provider.embed_texts(["丙"])
    assert inner.calls == 5

    failing = CountingEmbedder(delay=0, fail_first=True)
    provider = CachingEmbeddingProvider(failing)
    with pytest.raises(RuntimeError):
        await provider.embed_texts(["丁"])
    # Errors are not cached: the retry reaches the provider and works.
    assert await provider.embed_texts(["丁"])
    assert failing.calls == 2


def _item(doc_id, score, final=False):
    item = SimpleNamespace(doc_id=doc_id, content=f"虚构记忆{doc_id}", metadata={})
    if final:
        item.final_score = score
    else:
        item.score = score
    return item


class FakeStore:
    async def get_many(self, ids):
        return [
            SimpleNamespace(
                memory_id=i,
                space_id="space-a",
                created_at=1000.0 + i,
                importance=0.5,
                doc_id=f"doc-{i}",
            )
            for i in ids
        ]

    async def list_due_documents(self, **kwargs):
        return []


class SlowRoute:
    def __init__(self, items, delay=0.25):
        self.items = items
        self.delay = delay

    async def search(self, *args, **kwargs):
        await asyncio.sleep(self.delay)
        return self.items


def _make_search(config=None, hybrid_delay=0.25, graph_delay=0.25):
    hybrid = SlowRoute([_item(1, 0.9, final=True)], hybrid_delay)
    hybrid.vector_retriever = SlowRoute([], 0)
    hybrid.rrf_fusion = RRFFusion(k=60)
    return MemorySearch(
        store=FakeStore(),
        bm25_retriever=SlowRoute([], 0),
        hybrid_retriever=hybrid,
        vector_index=SimpleNamespace(enabled=True),
        config=config or {},
        graph_retriever=SlowRoute([_item(2, 0.8, final=True)], graph_delay),
    )


@pytest.mark.asyncio
async def test_hybrid_and_graph_routes_run_concurrently():
    search = _make_search()
    started = time.perf_counter()
    result = await search.search(
        make_ctx(),
        SearchSpec(query="纸飞机", k=5, routes=("hybrid", "graph")),
    )
    elapsed = time.perf_counter() - started
    # Serial would be >= 0.5s; concurrent is ~0.25s.  Generous bound.
    assert elapsed < 0.45
    assert {hit.memory_id for hit in result.hits} == {1, 2}
    assert result.route_stats["hybrid"] == 1
    assert result.route_stats["graph"] == 1


@pytest.mark.asyncio
async def test_route_timeout_fallback_degrades_slow_route():
    search = _make_search(
        config={"route_timeout_seconds": 0.05},
        hybrid_delay=0.0,
        graph_delay=0.5,
    )
    result = await search.search(
        make_ctx(),
        SearchSpec(query="纸飞机", k=5, routes=("hybrid", "graph")),
    )
    assert [hit.memory_id for hit in result.hits] == [1]
    assert result.diagnostics["route_timeouts"] == ["graph"]
    assert result.route_stats["graph"] == 0


@pytest.mark.asyncio
async def test_route_error_still_propagates():
    class Boom:
        async def search(self, *args, **kwargs):
            raise RuntimeError("graph down")

    search = _make_search(hybrid_delay=0.0)
    search.graph_retriever = Boom()
    with pytest.raises(RuntimeError, match="graph down"):
        await search.search(
            make_ctx(),
            SearchSpec(query="纸飞机", k=5, routes=("hybrid", "graph")),
        )
