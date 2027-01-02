"""Engine assembly: the standalone service wiring (W2a, W2c vector wiring).

Lifecycle order follows ports-contract §6:

    DocumentStore.initialize() -> DocumentStore.migrate() -> VectorIndex.initialize()
      -> RecallPort / SearchPort / WritePort ready

The service is host-free: no AstrBot import, no SQLite access above the
storage layer, no FAISS access above the vector layer.  This module is the
composition root, so it is the one engine module allowed to build the
storage and vector implementations.

Embedding provider (W2c, ADR-016/029): configuration only, no vendor is
hardcoded.  Pass ``embedding_provider`` explicitly, put the
``embedding_*`` keys in ``config``, or build the service with
:meth:`MemoryService.from_env` to read ``LM_EMBEDDING_*`` environment
variables.  With no provider the service runs BM25-only (+ graph keyword)
and health reports ``vector="disabled"``.
"""

from __future__ import annotations

import os
from typing import Any

from livingmemory.engine.lifecycle import LifecycleScheduler
from livingmemory.engine.retrieval.bm25_retriever import BM25Retriever
from livingmemory.engine.retrieval.graph_keyword_retriever import (
    GraphKeywordRetriever,
)
from livingmemory.engine.retrieval.graph_retriever import GraphRetriever
from livingmemory.engine.retrieval.graph_vector_retriever import (
    GraphVectorRetriever,
)
from livingmemory.engine.retrieval.hybrid_retriever import HybridRetriever
from livingmemory.engine.retrieval.rrf_fusion import RRFFusion
from livingmemory.engine.retrieval.vector_retriever import VectorRoute
from livingmemory.engine.search import MemoryRecall, MemorySearch
from livingmemory.engine.write import MemoryWriter
from livingmemory.kernel.graph_extractor import GraphExtractor
from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.logging import logger
from livingmemory.storage import create_document_store
from livingmemory.vector import (
    CachingEmbeddingProvider,
    FaissVectorIndex,
    FileGenerationStore,
    provider_from_config,
    provider_from_env,
)


class MemoryService:
    """Standalone memory engine: storage + retrieval + write path."""

    def __init__(
        self,
        db_path: str,
        *,
        text_processor: TextProcessor | None = None,
        vector_index: Any = None,
        graph_vector_index: Any = None,
        embedding_provider: Any = None,
        vector_data_dir: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.config = config or {}
        self._text_processor = text_processor or TextProcessor(tokenizer="jieba")
        self._store = create_document_store(
            db_path, text_processor=self._text_processor
        )
        provider = embedding_provider
        if provider is None:
            provider = provider_from_config(self.config)
        if provider is not None and not isinstance(provider, CachingEmbeddingProvider):
            # P2: one recall may embed the same query twice (document
            # vector + graph vector routes); cache + singleflight share
            # one provider call.  embedding_cache_size=0 keeps
            # singleflight only; embedding_cache_ttl_seconds<=0 too.
            provider = CachingEmbeddingProvider(
                provider,
                max_size=int(self.config.get("embedding_cache_size", 512)),
                ttl_seconds=float(
                    self.config.get("embedding_cache_ttl_seconds", 300.0)
                ),
            )
        self._embedding_provider = provider
        data_dir = vector_data_dir or os.path.join(
            os.path.dirname(os.path.abspath(db_path)) or ".", "vector"
        )
        if vector_index is None and provider is not None:
            vector_index = FaissVectorIndex(data_dir, self._store, provider=provider)
        if graph_vector_index is None and provider is not None:
            graph_dir = os.path.join(data_dir, "graph")
            graph_vector_index = FaissVectorIndex(
                graph_dir,
                FileGenerationStore(os.path.join(graph_dir, "generations.json")),
                provider=provider,
            )
        self._vector_index = vector_index
        self._graph_vector_index = graph_vector_index
        self._bm25 = BM25Retriever(self._store, self._text_processor, self.config)
        self._vector_route = VectorRoute(vector_index, self._store)
        self._fusion = RRFFusion(k=int(self.config.get("rrf_k", 60)))
        self._hybrid = HybridRetriever(
            self._bm25, self._vector_route, self._fusion, self.config
        )
        # Graph route: extractor -> store -> keyword + vector retrieval.
        # Without a provider the vector leg is absent and the route runs the
        # keyword leg only, which is the upstream degradation branch.
        self._graph_extractor = GraphExtractor(self.config)
        self._graph_keyword = GraphKeywordRetriever(
            self._store, self._text_processor, self.config
        )
        self._graph_vector = (
            GraphVectorRetriever(graph_vector_index, self._store, self.config)
            if graph_vector_index is not None
            else None
        )
        self._graph = GraphRetriever(
            self._graph_keyword, self._graph_vector, self._fusion, self.config
        )
        self._writer = MemoryWriter(
            self._store,
            vector_index,
            self.config,
            graph_extractor=self._graph_extractor,
            graph_vector_retriever=self._graph_vector,
        )
        self._search = MemorySearch(
            self._store,
            self._bm25,
            self._hybrid,
            vector_index,
            self.config,
            graph_retriever=self._graph,
        )
        self._recall = MemoryRecall(self._search, self._store)
        self._lifecycle = LifecycleScheduler(self._store, self.config)
        self._initialized = False
        self._closed = False

    @classmethod
    def from_env(
        cls,
        db_path: str,
        *,
        env: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> MemoryService:
        """Build the service with the embedding provider from LM_EMBEDDING_*.

        No variables set -> no provider -> BM25-only (ADR-016).  Explicit
        keyword arguments win over the environment.
        """
        if "embedding_provider" not in kwargs:
            kwargs["embedding_provider"] = provider_from_env(env)
        return cls(db_path, **kwargs)

    # -- lifecycle ----------------------------------------------------------
    async def initialize(self) -> None:
        """Open the store, apply the schema and warm the tokenizer."""
        if self._initialized:
            return
        await self._store.initialize()
        await self._store.migrate()
        if self._vector_index is not None:
            await self._vector_index.initialize()
        if self._graph_vector_index is not None:
            await self._graph_vector_index.initialize()
        warmup = getattr(self._text_processor, "warmup_async", None)
        if warmup is not None:
            await warmup()
        self._initialized = True
        self._closed = False
        self._lifecycle.start()
        logger.info("[Service] 记忆引擎已就绪")

    async def close(self) -> None:
        """Close the vector indexes and the store (reverse order)."""
        if self._closed:
            return
        self._closed = True
        self._initialized = False
        await self._lifecycle.stop()
        for index in (self._graph_vector_index, self._vector_index):
            if index is not None:
                try:
                    await index.close()
                except Exception:
                    logger.warning("[Service] 向量索引关闭失败", exc_info=True)
        await self._store.close()

    # -- ports --------------------------------------------------------------
    @property
    def store(self):
        return self._store

    @property
    def writer(self) -> MemoryWriter:
        return self._writer

    @property
    def search(self) -> MemorySearch:
        return self._search

    @property
    def recall(self) -> MemoryRecall:
        return self._recall

    @property
    def lifecycle(self) -> LifecycleScheduler:
        return self._lifecycle

    async def run_lifecycle_tick(self, now: float | None = None) -> dict[str, Any]:
        """Run one decay/backfill tick now (admin + tests)."""
        return await self._lifecycle.tick(now)

    @property
    def vector_index(self):
        return self._vector_index

    @property
    def graph_vector_index(self):
        return self._graph_vector_index

    @property
    def embedding_provider(self):
        return self._embedding_provider

    # -- diagnostics --------------------------------------------------------
    async def health(self) -> dict[str, Any]:
        """Health snapshot; `vector` is explicitly "disabled" in BM25-only mode."""
        storage = await self._store.health()
        vector_enabled = bool(
            self._vector_index is not None
            and getattr(self._vector_index, "enabled", False)
        )
        graph_vector_enabled = bool(
            self._graph_vector_index is not None
            and getattr(self._graph_vector_index, "enabled", False)
        )
        return {
            "ok": bool(storage.ok),
            "initialized": self._initialized,
            "vector": "enabled" if vector_enabled else "disabled",
            "vector_enabled": vector_enabled,
            "graph_vector": "enabled" if graph_vector_enabled else "disabled",
            "graph_vector_enabled": graph_vector_enabled,
            "embedding_model": (
                getattr(self._embedding_provider, "model", None)
                if self._embedding_provider is not None
                else None
            ),
            "degraded": not vector_enabled,
            "lifecycle": self._lifecycle.last_report,
            "storage": {
                "ok": bool(storage.ok),
                "journal_mode": storage.journal_mode,
                "schema_version": storage.schema_version,
                "documents_total": storage.documents_total,
                "fts_rows": storage.fts_rows,
                "integrity": storage.integrity,
            },
        }
