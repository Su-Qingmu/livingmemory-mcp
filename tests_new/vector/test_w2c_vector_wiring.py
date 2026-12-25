"""W2c: vector scope pre-filter, embedding provider wiring, graph vector half.

Covers Issue #3 scope items 1-3:
* scope narrows the FAISS candidate set BEFORE the top-k (A8 allowed_ids),
  so other spaces cannot crowd out in-scope hits;
* the OpenAI-compatible provider is configuration driven (env / constructor),
  with mock-HTTP tests, and no provider means BM25-only + vector=disabled;
* the graph vector retriever writes graph_entries.vector_doc_id and the
  graph route fuses its leg; without a provider it degrades to keyword only.
"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from livingmemory.engine.retrieval.graph_vector_retriever import (
    GraphVectorRetriever,
)
from livingmemory.engine.retrieval.vector_retriever import VectorRoute
from livingmemory.engine.service import MemoryService
from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.ports.context import AgentIdentity, RequestContext, SpaceGrant
from livingmemory.ports.errors import (
    AuthenticationError,
    CapabilityUnavailableError,
    DataIntegrityError,
    RateLimitedError,
    TransientError,
)
from livingmemory.ports.types import MemoryWrite, SearchSpec, VectorHit
from livingmemory.vector import HashingEmbedder, OpenAICompatEmbedder
from livingmemory.vector.embedding import provider_from_config, provider_from_env


def make_ctx(grants=None, default="space-a"):
    if grants is None:
        grants = (
            SpaceGrant("space-a", can_read=True, can_write=True),
            SpaceGrant("space-b", can_read=True, can_write=True),
        )
    return RequestContext(
        identity=AgentIdentity(
            agent_id="agent-1",
            token_id="token-1",
            grants=grants,
            default_space_id=default,
        ),
        request_id="req-1",
    )


async def make_service(tmp_path, *, provider=None, name="w2c.db"):
    svc = MemoryService(
        str(tmp_path / name),
        text_processor=TextProcessor(tokenizer="builtin"),
        embedding_provider=provider,
        vector_data_dir=str(tmp_path / "vector"),
    )
    await svc.initialize()
    return svc


# ---------------------------------------------------------------------------
# 1. scope pre-filter
# ---------------------------------------------------------------------------
class RecordingIndex:
    """VectorIndex stand-in recording the allowed_ids it was handed."""

    enabled = True

    def __init__(self, hits):
        self._hits = hits
        self.seen_allowed = "unset"
        self.seen_k = None

    async def search_by_text(self, text, *, k=5, allowed_ids=None):
        self.seen_allowed = allowed_ids
        self.seen_k = k
        hits = self._hits
        if allowed_ids is not None:
            hits = [h for h in hits if h.memory_id in allowed_ids]
        return hits[:k]


@pytest.mark.asyncio
async def test_vector_scope_is_applied_before_the_limit(tmp_path):
    """Other-space hits ranked first must not crowd out in-scope hits.

    Regression shape for the W2a deviation: post-filtering the top-5 would
    return nothing here (the first five hits are all space-b); the A8
    pre-filter returns the full in-scope set.
    """
    svc = await make_service(tmp_path)
    try:
        ctx = make_ctx()
        b_ids = []
        for i in range(8):
            written = await svc.writer.write(
                ctx, MemoryWrite(text=f"南通的天气记录{i}", space_id="space-b")
            )
            b_ids.append(written.memory_id)
        a_ids = []
        for i in range(3):
            written = await svc.writer.write(
                ctx, MemoryWrite(text=f"南通的天气记录甲{i}", space_id="space-a")
            )
            a_ids.append(written.memory_id)
        hits = [VectorHit(memory_id=i, score=0.9) for i in b_ids + a_ids]
        index = RecordingIndex(hits)
        route = VectorRoute(index, svc.store)
        results = await route.search(ctx, "南通天气", limit=5, space_ids=("space-a",))
        assert [r.doc_id for r in results] == a_ids
        # the candidate set handed to FAISS is exactly the in-scope ids
        assert index.seen_allowed == set(a_ids)
        assert index.seen_k == 5
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_vector_scope_candidate_shortage_and_empty_scope(tmp_path):
    svc = await make_service(tmp_path)
    try:
        ctx = make_ctx()
        written = await svc.writer.write(
            ctx, MemoryWrite(text="只有一条的记忆", space_id="space-a")
        )
        index = RecordingIndex([VectorHit(memory_id=written.memory_id, score=1.0)])
        route = VectorRoute(index, svc.store)
        # fewer candidates than k: return what exists, no padding, no error
        results = await route.search(ctx, "记忆", limit=5, space_ids=("space-a",))
        assert [r.doc_id for r in results] == [written.memory_id]
        # empty space tuple = no readable space, never an unscoped search
        assert await route.search(ctx, "记忆", limit=5, space_ids=()) == []
        # a space with no documents yields no candidates and no FAISS call
        index.seen_allowed = "unset"
        assert await route.search(ctx, "记忆", limit=5, space_ids=("space-b",)) == []
        assert index.seen_allowed == "unset"
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_vector_scope_persona_and_status_prefilter(tmp_path):
    svc = await make_service(tmp_path)
    try:
        ctx = make_ctx()
        mine = await svc.writer.write(
            ctx,
            MemoryWrite(text="人格甲的记忆", space_id="space-a", persona_id="p1"),
        )
        other = await svc.writer.write(
            ctx,
            MemoryWrite(text="人格乙的记忆", space_id="space-a", persona_id="p2"),
        )
        index = RecordingIndex(
            [
                VectorHit(memory_id=other.memory_id, score=0.9),
                VectorHit(memory_id=mine.memory_id, score=0.8),
            ]
        )
        route = VectorRoute(index, svc.store)
        results = await route.search(
            ctx, "记忆", limit=5, space_ids=("space-a",), persona_id="p1"
        )
        assert [r.doc_id for r in results] == [mine.memory_id]
        assert index.seen_allowed == {mine.memory_id}
        # superseded rows leave the default candidate set
        await svc.store.update_fields(mine.memory_id, {"status": "superseded"})
        assert (
            await route.search(
                ctx, "记忆", limit=5, space_ids=("space-a",), persona_id="p1"
            )
            == []
        )
        results = await route.search(
            ctx,
            "记忆",
            limit=5,
            space_ids=("space-a",),
            persona_id="p1",
            statuses=("active", "superseded"),
        )
        assert [r.doc_id for r in results] == [mine.memory_id]
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_real_faiss_vector_route_is_scoped(tmp_path):
    """End to end with the real FAISS index and hashing provider."""
    svc = await make_service(tmp_path, provider=HashingEmbedder(dim=256))
    try:
        ctx = make_ctx()
        for i in range(6):
            await svc.writer.write(
                ctx, MemoryWrite(text="南通理工学院的图书馆", space_id="space-b")
            )
        a_ids = []
        for i in range(2):
            written = await svc.writer.write(
                ctx, MemoryWrite(text="南通理工学院的图书馆", space_id="space-a")
            )
            a_ids.append(written.memory_id)
        result = await svc.search.search(
            ctx,
            SearchSpec(
                query="南通理工学院的图书馆",
                k=5,
                routes=("vector",),
                space_ids=("space-a",),
            ),
        )
        assert {hit.memory_id for hit in result.hits} == set(a_ids)
        assert result.vector_status == "enabled"
        assert result.degraded is False
    finally:
        await svc.close()


# ---------------------------------------------------------------------------
# 2. embedding provider wiring
# ---------------------------------------------------------------------------
def test_provider_factory_no_config_means_disabled():
    assert provider_from_env({}) is None
    assert provider_from_config(None) is None
    assert provider_from_config({}) is None


def test_provider_factory_half_configured_fails_fast():
    with pytest.raises(ValueError, match="half-configured"):
        provider_from_env({"LM_EMBEDDING_BASE_URL": "https://example.invalid/v1"})
    with pytest.raises(ValueError, match="unknown embedding_provider"):
        provider_from_env({"LM_EMBEDDING_PROVIDER": "some-vendor"})


def test_provider_factory_from_env_and_config():
    provider = provider_from_env(
        {
            "LM_EMBEDDING_BASE_URL": "https://example.invalid/v1/",
            "LM_EMBEDDING_API_KEY": "test-key",
            "LM_EMBEDDING_MODEL": "embed-model",
            "LM_EMBEDDING_DIM": "4",
        }
    )
    assert isinstance(provider, OpenAICompatEmbedder)
    assert provider.model == "embed-model"
    assert provider.get_dim() == 4
    hashing = provider_from_config(
        {"embedding_provider": "hashing", "embedding_dim": 32}
    )
    assert isinstance(hashing, HashingEmbedder)
    assert hashing.get_dim() == 32


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _mock_urlopen(monkeypatch, payload, captured):
    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.header_items())
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _FakeResponse(json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(
        "livingmemory.vector.embedding.urllib.request.urlopen", fake_urlopen
    )


@pytest.mark.asyncio
async def test_openai_compat_provider_mock_http(monkeypatch):
    captured = {}
    _mock_urlopen(
        monkeypatch,
        {
            "data": [
                {"index": 1, "embedding": [0.0, 1.0]},
                {"index": 0, "embedding": [1.0, 0.0]},
            ]
        },
        captured,
    )
    provider = OpenAICompatEmbedder(
        "https://example.invalid/v1", "secret-key", "embed-model", 2, timeout=7
    )
    vectors = await provider.embed_texts(["甲", "乙"])
    # rows are reordered by their index field
    assert vectors == [[1.0, 0.0], [0.0, 1.0]]
    assert captured["url"] == "https://example.invalid/v1/embeddings"
    assert captured["payload"]["model"] == "embed-model"
    assert captured["payload"]["input"] == ["甲", "乙"]
    assert captured["timeout"] == 7
    headers = {k.lower(): v for k, v in captured["headers"].items()}
    assert headers["authorization"] == "Bearer secret-key"


@pytest.mark.asyncio
async def test_openai_compat_provider_error_mapping(monkeypatch):
    provider = OpenAICompatEmbedder(
        "https://example.invalid/v1", "secret-key", "embed-model", 2
    )

    def raise_http(code):
        def fake_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(
                request.full_url, code, "error", hdrs=None, fp=None
            )

        return fake_urlopen

    for code, error in (
        (401, AuthenticationError),
        (403, AuthenticationError),
        (429, RateLimitedError),
        (500, TransientError),
    ):
        monkeypatch.setattr(
            "livingmemory.vector.embedding.urllib.request.urlopen",
            raise_http(code),
        )
        with pytest.raises(error) as excinfo:
            await provider.embed_texts(["甲"])
        assert "secret-key" not in str(excinfo.value)

    captured = {}
    _mock_urlopen(monkeypatch, {"data": [{"index": 0, "embedding": [1.0]}]}, captured)
    with pytest.raises(DataIntegrityError):
        await provider.embed_texts(["甲"])
    _mock_urlopen(monkeypatch, {"nope": []}, captured)
    with pytest.raises(DataIntegrityError):
        await provider.embed_texts(["甲"])


@pytest.mark.asyncio
async def test_no_provider_bm25_only_health_disabled(tmp_path):
    svc = await make_service(tmp_path)
    try:
        ctx = make_ctx()
        await svc.writer.write(
            ctx, MemoryWrite(text="我在南通理工学院读书", space_id="space-a")
        )
        health = await svc.health()
        assert health["vector"] == "disabled"
        assert health["graph_vector"] == "disabled"
        assert health["degraded"] is True
        result = await svc.search.search(
            ctx, SearchSpec(query="南通", routes=("bm25", "graph"))
        )
        assert result.hits
        assert result.vector_status == "disabled"
        # graph entries exist but carry no vector_doc_id without a provider
        assert await svc.store.list_graph_vector_entries() == []
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_service_from_env_without_variables_is_bm25_only(tmp_path):
    svc = MemoryService.from_env(
        str(tmp_path / "env.db"),
        env={},
        text_processor=TextProcessor(tokenizer="builtin"),
    )
    await svc.initialize()
    try:
        assert svc.embedding_provider is None
        assert (await svc.health())["vector"] == "disabled"
    finally:
        await svc.close()


# ---------------------------------------------------------------------------
# 3. graph vector half
# ---------------------------------------------------------------------------
def test_graph_vector_aggregation_matches_upstream():
    content, metadata = GraphVectorRetriever._aggregate_memory_entries(
        [
            (" 第一条 ", {"source_memory_id": 7, "importance": 0.5}),
            ("第一条", {"source_memory_id": 7}),
            ("第二条", {"source_memory_id": 7}),
        ]
    )
    assert content == "第一条\n第二条"
    assert metadata["graph_vector_granularity"] == "memory"
    assert metadata["graph_entry_count"] == 3
    long_content, _ = GraphVectorRetriever._aggregate_memory_entries(
        [("长" * 5000, {"source_memory_id": 1})]
    )
    assert len(long_content) == 4000
    with pytest.raises(ValueError):
        GraphVectorRetriever._aggregate_memory_entries([])
    with pytest.raises(ValueError):
        GraphVectorRetriever._aggregate_memory_entries([("  ", {})])


@pytest.mark.asyncio
async def test_graph_vector_disabled_degrades():
    retriever = GraphVectorRetriever(None, None, {})
    assert retriever.enabled is False
    assert await retriever.search("南通") == []
    assert (
        await retriever.add_memory_entries([("内容", {"source_memory_id": 1})]) is None
    )
    assert await retriever.add_entries([("内容", {"source_memory_id": 1})]) == []
    assert await retriever.delete_entry(1) is False
    with pytest.raises(CapabilityUnavailableError):
        await retriever.update_metadata(1, {})


@pytest.mark.asyncio
async def test_graph_vector_write_path_and_route(tmp_path):
    svc = await make_service(tmp_path, provider=HashingEmbedder(dim=256))
    try:
        ctx = make_ctx()
        written = await svc.writer.write(
            ctx, MemoryWrite(text="我在南通理工学院读书", space_id="space-a")
        )
        assert written.graph_entries >= 1
        rows = await svc.store.list_graph_vector_entries(space_ids=("space-a",))
        assert len(rows) == 1
        assert rows[0]["source_memory_id"] == written.memory_id
        # upstream convention: the aggregated vector id sits on the first entry
        assert rows[0]["vector_doc_id"] == written.memory_id
        # scope pre-filter: the other space sees no graph vector candidates
        assert await svc.store.list_graph_vector_entries(space_ids=("space-b",)) == []

        health = await svc.health()
        assert health["vector"] == "enabled"
        assert health["graph_vector"] == "enabled"

        result = await svc.search.search(
            ctx, SearchSpec(query="南通理工学院", routes=("graph",))
        )
        assert [hit.memory_id for hit in result.hits] == [written.memory_id]

        # forget removes the graph artifacts and the graph vector
        await svc.writer.forget(ctx, [written.memory_id])
        assert await svc.store.list_graph_vector_entries() == []
        result = await svc.search.search(
            ctx, SearchSpec(query="南通理工学院", routes=("graph",))
        )
        assert result.hits == ()
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_graph_vector_index_survives_restart(tmp_path):
    provider = HashingEmbedder(dim=128)
    svc = await make_service(tmp_path, provider=provider)
    ctx = make_ctx()
    written = await svc.writer.write(
        ctx, MemoryWrite(text="重启后仍可召回的图记忆", space_id="space-a")
    )
    await svc.close()

    svc2 = await make_service(tmp_path, provider=provider)
    try:
        rows = await svc2.store.list_graph_vector_entries(space_ids=("space-a",))
        assert [row["source_memory_id"] for row in rows] == [written.memory_id]
        result = await svc2.search.search(
            ctx, SearchSpec(query="图记忆", routes=("graph",))
        )
        assert written.memory_id in [hit.memory_id for hit in result.hits]
        # document vector index also reloaded its generation
        assert (await svc2.health())["vector"] == "enabled"
    finally:
        await svc2.close()
