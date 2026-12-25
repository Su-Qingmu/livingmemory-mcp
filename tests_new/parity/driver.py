"""Same-source parity driver (W2c, ADR-015 / ADR-028).

Loads one deterministic corpus (tests_new/parity/corpus.py) into BOTH sides:

* the new standalone service (real storage + BM25 / Vector / Graph / Hybrid
  routes, hashing embedding provider so the run is offline and exact);
* the upstream legacy BM25 route, driven in-process from this repository's
  read-only ``core/`` tree with only the host logger stubbed
  (``astrbot.api.logger`` -> stdlib logging).  The legacy side gets the same
  documents in an upstream-shaped ``documents`` table and indexes them
  through the upstream ``BM25Retriever.add_document``.

Every query then runs on all four new routes plus the legacy route.
Recall@5 is computed against the source document of each query; the legacy
ranking is the reference for the top-5 overlap accounting.  This replaces
the old placeholder skip: the trigger condition is simply that the upstream
``core/`` tree is present in this repository (it is, read-only) and faiss is
installed for the vector legs.
"""

from __future__ import annotations

import importlib
import json
import logging
import sqlite3
import sys
import types
from collections import Counter
from pathlib import Path
from typing import Any

from livingmemory.engine.service import MemoryService
from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.ports.context import AgentIdentity, RequestContext, SpaceGrant
from livingmemory.ports.types import MemoryWrite, SearchSpec
from livingmemory.vector import HashingEmbedder
from tests_new.parity.corpus import generate_corpus
from tests_new.parity.metrics import QueryParity, evaluate_parity, recall_at_k

_REPO_ROOT = Path(__file__).resolve().parents[2]
SPACE = "space-a"
ROUTES = ("bm25", "vector", "graph", "hybrid")


def _load_upstream_bm25():
    """Import the upstream BM25 retriever with only the host logger stubbed."""
    if "astrbot" not in sys.modules:
        astrbot = types.ModuleType("astrbot")
        api = types.ModuleType("astrbot.api")
        api.logger = logging.getLogger("astrbot-stub")
        astrbot.api = api
        sys.modules["astrbot"] = astrbot
        sys.modules["astrbot.api"] = api
    if "lm_upstream" not in sys.modules:
        package = types.ModuleType("lm_upstream")
        package.__path__ = [str(_REPO_ROOT)]
        sys.modules["lm_upstream"] = package
    module = importlib.import_module("lm_upstream.core.retrieval.bm25_retriever")
    text_module = importlib.import_module("lm_upstream.core.processors.text_processor")
    return module.BM25Retriever, text_module.TextProcessor


def _ctx() -> RequestContext:
    return RequestContext(
        identity=AgentIdentity(
            agent_id="parity-agent",
            token_id="parity-token",
            grants=(SpaceGrant(SPACE, can_read=True, can_write=True),),
            default_space_id=SPACE,
        ),
        request_id="parity-req",
    )


async def run_parity(
    workdir: Path, *, n_docs: int = 400, n_queries: int = 200
) -> dict[str, Any]:
    """Run the full same-source parity comparison; returns the report dict.

    The corpus carries twice as many documents as queries: the unqueried
    half shares the same people/places/items vocabulary and acts as
    distractors in every route's candidate pool.
    """
    docs, all_queries = generate_corpus(n_docs)
    step = max(1, len(all_queries) // n_queries)
    queries = all_queries[::step][:n_queries]
    ctx = _ctx()

    # -- new service side ----------------------------------------------------
    service = MemoryService(
        str(workdir / "new.db"),
        text_processor=TextProcessor(tokenizer="jieba"),
        embedding_provider=HashingEmbedder(dim=512),
        vector_data_dir=str(workdir / "vector"),
    )
    await service.initialize()
    new_ids: list[int] = []
    try:
        for doc in docs:
            written = await service.writer.write(
                ctx,
                MemoryWrite(
                    text=doc.text,
                    space_id=SPACE,
                    topics=doc.topics,
                    key_facts=doc.key_facts,
                ),
            )
            new_ids.append(int(written.memory_id))

        # -- legacy side: same documents, upstream BM25 ----------------------
        legacy_db = workdir / "legacy.db"
        conn = sqlite3.connect(legacy_db)
        try:
            conn.execute(
                "CREATE TABLE documents (id INTEGER PRIMARY KEY, "
                "doc_id TEXT, text TEXT NOT NULL, metadata TEXT)"
            )
            for doc, memory_id in zip(docs, new_ids, strict=True):
                metadata = {
                    "session_id": SPACE,
                    "persona_id": None,
                    "status": "active",
                    "importance": 0.5,
                }
                conn.execute(
                    "INSERT INTO documents (id, doc_id, text, metadata) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        memory_id,
                        f"parity-{doc.index}",
                        doc.text,
                        json.dumps(metadata, ensure_ascii=False),
                    ),
                )
            conn.commit()
        finally:
            conn.close()
        BM25Retriever, UpstreamTextProcessor = _load_upstream_bm25()
        legacy = BM25Retriever(
            str(legacy_db), UpstreamTextProcessor(tokenizer="jieba"), {}
        )
        await legacy.initialize()
        try:
            for doc, memory_id in zip(docs, new_ids, strict=True):
                await legacy.add_document(memory_id, doc.text, {})

            entries: list[QueryParity] = []
            legacy_recalls: list[float] = []
            recall1: dict[str, list[float]] = {route: [] for route in ROUTES}
            legacy_recall1: list[float] = []
            per_category: dict[str, dict[str, list[float]]] = {}
            misses: list[dict[str, Any]] = []
            for query in queries:
                expected = new_ids[query.doc_index]
                hits_per_route: dict[str, tuple[int, ...]] = {}
                for route in ROUTES:
                    result = await service.search.search(
                        ctx,
                        SearchSpec(
                            query=query.query,
                            k=5,
                            routes=(route,),
                            space_ids=(SPACE,),
                        ),
                    )
                    hits_per_route[route] = tuple(
                        int(hit.memory_id) for hit in result.hits
                    )
                legacy_hits = tuple(
                    int(hit.doc_id)
                    for hit in await legacy.search(
                        query.query, limit=5, session_id=SPACE
                    )
                )
                legacy_recalls.append(recall_at_k({expected}, legacy_hits))
                legacy_recall1.append(recall_at_k({expected}, legacy_hits, k=1))
                for route in ROUTES:
                    recall1[route].append(
                        recall_at_k({expected}, hits_per_route[route], k=1)
                    )
                entries.append(
                    QueryParity(
                        query=query.query,
                        expected=(expected,),
                        hits_per_route=hits_per_route,
                        legacy_hits=legacy_hits,
                    )
                )
                bucket = per_category.setdefault(
                    query.category, {route: [] for route in ROUTES}
                )
                for route in ROUTES:
                    value = recall_at_k({expected}, hits_per_route[route])
                    bucket[route].append(value)
                    if value < 1.0:
                        misses.append(
                            {
                                "query": query.query,
                                "category": query.category,
                                "route": route,
                                "expected": expected,
                                "got": list(hits_per_route[route]),
                            }
                        )
        finally:
            await legacy.close()
    finally:
        await service.close()

    report = evaluate_parity(entries)
    payload = report.to_dict()
    payload["legacy_bm25_recall5"] = round(sum(legacy_recalls) / len(legacy_recalls), 6)
    # Recall@1 is reported for ranking signal only; the ADR-015 gate is @5.
    payload["per_route_recall1"] = {
        route: round(sum(values) / len(values), 6) for route, values in recall1.items()
    }
    payload["legacy_bm25_recall1"] = round(sum(legacy_recall1) / len(legacy_recall1), 6)
    payload["categories"] = dict(Counter(q.category for q in queries))
    payload["per_category"] = {
        category: {
            route: round(sum(values) / len(values), 6)
            for route, values in routes.items()
        }
        for category, routes in sorted(per_category.items())
    }
    payload["misses"] = misses
    payload["corpus"] = {
        "documents": len(docs),
        "queries": len(queries),
        "embedding": "hashing-embedder-v1 dim=512 (offline, deterministic)",
        "legacy_driver": "upstream core/retrieval/bm25_retriever.py in-process, "
        "astrbot logger stubbed",
    }
    return payload
