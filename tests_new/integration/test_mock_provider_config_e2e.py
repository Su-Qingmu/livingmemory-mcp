"""Mock-provider end-to-end through the real product config path (P0).

No real API key exists in CI, so a local mock OpenAI-compatible server
stands in for the embedding + summary providers.  Everything else is
the production path: ``lm-config.json`` -> ``config.resolve`` ->
``apply_to_env`` -> ``LM_EMBEDDING_*`` / ``LM_SUMMARY_*`` ->
``MemoryService.from_env`` / ``IngestionWorker(env=...)`` -> remember /
vector recall / ingestion extraction.

NOT covered here (needs a real key, explicitly untested): a real
provider's model quality, dimension, rate limits, billing, and any
vendor-specific payload quirks beyond the OpenAI-compatible shape.

License: AGPL-3.0.  Source: https://github.com/Su-Qingmu/livingmemory-mcp
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from livingmemory.config import apply_to_env, resolve, save_config
from livingmemory.engine.service import MemoryService
from livingmemory.ingestion import IngestionWorker
from livingmemory.kernel.text_processor import TextProcessor
from livingmemory.mcp_server import MemoryTools
from livingmemory.vector.embedding import HashingEmbedder, provider_from_env

DIM = 32
EMBED_MODEL = "mock-embedding-model"
SUMMARY_MODEL = "mock-summary-model"


class _MockProviderHandler(BaseHTTPRequestHandler):
    requests: list[dict] = []

    def log_message(self, *args):  # silence
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        type(self).requests.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "model": payload.get("model"),
            }
        )
        if self.path.endswith("/embeddings"):
            embedder = HashingEmbedder(dim=DIM, model=EMBED_MODEL)
            inputs = payload.get("input") or []
            if isinstance(inputs, str):
                inputs = [inputs]
            body = {
                "data": [
                    {"index": i, "embedding": embedder._embed_one(str(text))}
                    for i, text in enumerate(inputs)
                ]
            }
        elif self.path.endswith("/chat/completions"):
            content = json.dumps(
                {
                    "memories": [
                        {
                            "text": "苏清沐喜欢故宫配色的建筑",
                            "importance": 0.8,
                            "topics": ["偏好"],
                            "key_facts": ["喜欢故宫配色"],
                        }
                    ]
                },
                ensure_ascii=False,
            )
            body = {"choices": [{"message": {"content": content}}]}
        else:
            self.send_response(404)
            self.end_headers()
            return
        raw = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture()
def mock_provider():
    _MockProviderHandler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockProviderHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_config_file_to_vector_recall_and_ingestion(tmp_path, mock_provider):
    db = str(tmp_path / "memory.db")
    config_path = tmp_path / "lm-config.json"
    save_config(
        config_path,
        {
            "mode": "geek",
            "db_path": db,
            "embedding_provider": "openai-compatible",
            "embedding_base_url": mock_provider,
            "embedding_api_key": "mock-key-not-real",
            "embedding_model": EMBED_MODEL,
            "embedding_dim": DIM,
            "summary_base_url": mock_provider,
            "summary_api_key": "mock-key-not-real",
            "summary_model": SUMMARY_MODEL,
        },
    )
    env: dict[str, str] = {"LM_CONFIG": str(config_path)}
    resolved = resolve(db, env)
    assert resolved["embedding_model"]["source"] == "配置文件"
    apply_to_env(resolved, env)
    assert env["LM_EMBEDDING_MODEL"] == EMBED_MODEL
    assert env["LM_SUMMARY_MODEL"] == SUMMARY_MODEL

    svc = MemoryService.from_env(
        db, env=env, text_processor=TextProcessor(tokenizer="builtin")
    )
    await svc.initialize()
    try:
        health = await svc.health()
        assert health["vector"] == "enabled"
        assert health["embedding_model"] == EMBED_MODEL

        tools = MemoryTools(svc, db)
        stored = await tools.remember("故宫的红墙黄瓦很好看", namespace="ns-a")
        assert stored["id"] > 0
        recalled = await tools.search("故宫红墙", namespace="ns-a", routes=["vector"])
        assert any("故宫" in hit["text"] for hit in recalled["hits"])
        stats = await tools.stats(namespace="ns-a")
        assert stats["vector_enabled"] is True
        assert stats["vector_count"] >= 1

        worker = IngestionWorker(db, svc.writer, env=env)
        assert worker.enabled is True
        await worker.initialize()
        receipt = await tools.ingest_conversation(
            [{"role": "user", "content": "我喜欢故宫配色的建筑"}],
            "mock-e2e-1",
            namespace="ns-a",
        )
        assert receipt["status"] == "pending"
        # Route through the same env-configured worker the tools build.
        tools._ingestion = worker
        report = await tools.process_ingestion(namespace="ns-a")
        assert report["done"] == 1
        assert report["memories_written"] == 1
        hits = await tools.recall("故宫配色", namespace="ns-a")
        assert any("故宫配色" in hit["text"] for hit in hits["hits"])
    finally:
        await svc.close()

    paths = [r["path"] for r in _MockProviderHandler.requests]
    assert any(p.endswith("/embeddings") for p in paths)
    assert any(p.endswith("/chat/completions") for p in paths)
    assert all(
        r["authorization"] == "Bearer mock-key-not-real"
        for r in _MockProviderHandler.requests
    )
    models = {r["model"] for r in _MockProviderHandler.requests}
    assert EMBED_MODEL in models
    assert SUMMARY_MODEL in models


def test_half_configured_embedding_fails_fast():
    with pytest.raises(ValueError, match="half-configured"):
        provider_from_env(
            {
                "LM_EMBEDDING_PROVIDER": "openai-compatible",
                "LM_EMBEDDING_BASE_URL": "http://127.0.0.1:9/v1",
            }
        )
    assert provider_from_env({}) is None  # unconfigured -> BM25-only
