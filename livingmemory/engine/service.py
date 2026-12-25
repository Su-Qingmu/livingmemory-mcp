"""Engine assembly: the standalone service wiring (W2a).

Lifecycle order follows ports-contract §6:

    DocumentStore.initialize() -> DocumentStore.migrate() -> VectorIndex.initialize()
      -> RecallPort / SearchPort / WritePort ready

The service is host-free: no AstrBot import, no SQLite access above the
storage layer, no FAISS access above the vector layer.
"""

from __future__ import annotations

from typing import Any

from livingmemory.engine.retrieval.bm25_retriever import BM25Retriever
from livingmemory.engine.retrieval.graph_keyword_retriever import GraphKeywordRetriever
from livingmemory.engine.retrieval.graph_retriever import GraphRetriever
from livingmemory.engine.retrieval.hybrid_retriever import HybridRetriever
from livingmemory.engine.retrieval.rrf_fusion import RRFFusion
from livingmemory.engine.retrieval.vector_retriever import VectorRoute
from livingmemory.engine.search import MemoryRecall, MemorySearch
from livingmemory.engine.write import MemoryWriter
from livingmemory.kernel.graph_extractor import GraphExtractor
from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.logging import logger
from livingmemory.storage import create_document_store


class MemoryService:
    """Standalone memory engine: storage + retrieval + write path."""

    def __init__(
        self,
        db_path: str,
        *,
        text_processor: TextProcessor | None = None,
        vector_index: Any = None,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.config = config or {}
        self._text_processor = text_processor or TextProcessor(tokenizer="jieba")
        self._store = create_document_store(
            db_path, text_processor=self._text_processor
        )
        self._vector_index = vector_index
        self._bm25 = BM25Retriever(self._store, self._text_processor, self.config)
        self._vector_route = VectorRoute(vector_index, self._store)
        self._fusion = RRFFusion(k=int(self.config.get("rrf_k", 60)))
        self._hybrid = HybridRetriever(
            self._bm25, self._vector_route, self._fusion, self.config
        )
        # W2b2: the graph route (extractor -> store -> keyword retrieval).
        # The graph vector leg arrives with W2c; until then the route runs the
        # keyword leg only, which is the upstream degradation branch.
        self._graph_extractor = GraphExtractor(self.config)
        self._graph_keyword = GraphKeywordRetriever(
            self._store, self._text_processor, self.config
        )
        self._graph = GraphRetriever(
            self._graph_keyword, None, self._fusion, self.config
        )
        self._writer = MemoryWriter(
            self._store,
            vector_index,
            self.config,
            graph_extractor=self._graph_extractor,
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
        self._initialized = False
        self._closed = False

    # -- lifecycle ----------------------------------------------------------
    async def initialize(self) -> None:
        """Open the store, apply the schema and warm the tokenizer."""
        if self._initialized:
            return
        await self._store.initialize()
        await self._store.migrate()
        if self._vector_index is not None:
            await self._vector_index.initialize()
        warmup = getattr(self._text_processor, "warmup_async", None)
        if warmup is not None:
            await warmup()
        self._initialized = True
        self._closed = False
        logger.info("[Service] 记忆引擎已就绪")

    async def close(self) -> None:
        """Close the vector index and the store (reverse order)."""
        if self._closed:
            return
        self._closed = True
        self._initialized = False
        if self._vector_index is not None:
            try:
                await self._vector_index.close()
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
    def vector_index(self):
        return self._vector_index

    # -- diagnostics --------------------------------------------------------
    async def health(self) -> dict[str, Any]:
        """Health snapshot; `vector` is explicitly "disabled" in BM25-only mode."""
        storage = await self._store.health()
        vector_enabled = bool(
            self._vector_index is not None
            and getattr(self._vector_index, "enabled", False)
        )
        return {
            "ok": bool(storage.ok),
            "initialized": self._initialized,
            "vector": "enabled" if vector_enabled else "disabled",
            "vector_enabled": vector_enabled,
            "degraded": not vector_enabled,
            "storage": {
                "ok": bool(storage.ok),
                "journal_mode": storage.journal_mode,
                "schema_version": storage.schema_version,
                "documents_total": storage.documents_total,
                "fts_rows": storage.fts_rows,
                "integrity": storage.integrity,
            },
        }
