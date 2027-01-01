"""Embedding providers for the FAISS vector adapter (W1-vector).

No provider is wired by default: the service constructs the index without one
and the vector layer reports enabled=False (BM25-only, ADR-016).  Two
implementations ship here:

* HashingEmbedder      - deterministic signed feature-hashing embedder
  producing unit vectors (dim=64 by default).  For tests and offline
  development only; no network, no model download.
* OpenAICompatEmbedder - optional OpenAI-compatible /v1/embeddings client,
  fully configuration driven (base URL, API key, model, dimension, timeout).
  The blocking HTTP call runs in a worker thread.

Error mapping follows the frozen port taxonomy:

* timeout / unreachable / HTTP 5xx -> TransientError (retryable)
* HTTP 401/403                     -> AuthenticationError
* HTTP 429                         -> RateLimitedError (with retry_after)
* malformed payload (wrong count/dimension, non-finite)
                                   -> DataIntegrityError

Error messages never echo request payloads or credentials.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from livingmemory.ports.errors import (
    AuthenticationError,
    DataIntegrityError,
    RateLimitedError,
    TransientError,
)

#: Upstream truncates embedding input (prefix + content) at 2000 characters.
MAX_EMBED_TEXT_CHARS = 2000


class EmbeddingProvider(Protocol):
    """Minimal async provider contract consumed by the vector index."""

    model: str

    def get_dim(self) -> int:
        """Embedding dimension (stable for the provider lifetime)."""
        ...

    async def embed_texts(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        """Return one vector per input text, in input order."""
        ...


_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")


def _feature_tokens(text: str) -> list[str]:
    """Deterministic tokens: latin/digit words plus CJK characters."""
    return _TOKEN_RE.findall(text.lower())[:512]


class HashingEmbedder:
    """Deterministic signed feature-hashing embedder (tests / offline dev).

    Each token hashes into one dimension bucket with a +/- sign (hashing
    trick); the result is L2-normalised so the upstream similarity metric
    1 - L2^2 / 2 behaves exactly as with real providers.  Equal inputs always
    produce equal vectors, which makes checkpoint/resume tests exact.
    """

    def __init__(self, dim: int = 64, *, model: str = "hashing-embedder-v1") -> None:
        if not isinstance(dim, int) or isinstance(dim, bool) or dim <= 0:
            raise ValueError("dim must be a positive integer")
        if not model:
            raise ValueError("model must be a non-empty string")
        self.model = model
        self._dim = int(dim)

    def get_dim(self) -> int:
        return self._dim

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self._dim
        for token in _feature_tokens(text[:MAX_EMBED_TEXT_CHARS]):
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=9).digest()
            bucket = int.from_bytes(digest[:8], "big") % self._dim
            sign = 1.0 if digest[8] & 1 else -1.0
            vec[bucket] += sign
        norm = math.sqrt(sum(value * value for value in vec))
        if norm <= 0.0:
            return [1.0 / math.sqrt(self._dim)] * self._dim
        return [value / norm for value in vec]

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed_one(str(text)) for text in texts]


class OpenAICompatEmbedder:
    """Optional OpenAI-compatible /v1/embeddings client (config driven).

    All settings come from explicit configuration; nothing is auto-detected.
    dim must be configured to match the served model; the adapter itself
    validates returned vectors against get_dim().
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        dim: int,
        *,
        timeout: float = 30.0,
        query_prefix: str = "",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        if not base_url:
            raise ValueError("base_url is required")
        if not model:
            raise ValueError("model is required")
        if not isinstance(dim, int) or isinstance(dim, bool) or dim <= 0:
            raise ValueError("dim must be a positive integer")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.model = model
        self._dim = int(dim)
        self._timeout = float(timeout)
        self._query_prefix = str(query_prefix)
        self._url = base_url.rstrip("/") + "/embeddings"
        self._headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key,
        }
        if extra_headers:
            self._headers.update(extra_headers)

    def get_dim(self) -> int:
        return self._dim

    # -- blocking HTTP (runs in a worker thread) ----------------------------
    def _post(self, texts: list[str]) -> Any:
        payload = {
            "model": self.model,
            "input": texts,
            "encoding_format": "float",
        }
        request = urllib.request.Request(
            self._url,
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self._timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    # -- provider contract ---------------------------------------------------
    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        cleaned = [
            (self._query_prefix + str(text))[:MAX_EMBED_TEXT_CHARS] for text in texts
        ]
        try:
            payload = await asyncio.to_thread(self._post, cleaned)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise AuthenticationError(
                    f"embedding provider rejected credentials (HTTP {exc.code:d})"
                ) from exc
            if exc.code == 429:
                raise RateLimitedError(
                    "embedding provider rate limited", retry_after=1.0
                ) from exc
            raise TransientError(f"embedding provider HTTP error {exc.code:d}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TransientError(
                "embedding provider unreachable (" + exc.__class__.__name__ + ")"
            ) from exc
        return self._parse(payload, len(cleaned))

    def _parse(self, payload: Any, expected_count: int) -> list[list[float]]:
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise DataIntegrityError("embedding provider payload missing data")
        rows = payload["data"]
        if len(rows) != expected_count:
            raise DataIntegrityError(
                "embedding provider returned mismatched vector count"
            )
        try:
            rows = sorted(rows, key=lambda row: int(row.get("index", 0)))
        except (TypeError, ValueError) as exc:
            raise DataIntegrityError("embedding provider sent invalid indexes") from exc
        vectors: list[list[float]] = []
        for row in rows:
            if not isinstance(row, dict) or "embedding" not in row:
                raise DataIntegrityError("embedding provider sent invalid rows")
            raw = row["embedding"]
            if not isinstance(raw, list) or len(raw) != self._dim:
                got = str(len(raw)) if isinstance(raw, list) else "non-list"
                raise DataIntegrityError(
                    "embedding dimension mismatch: expected "
                    + str(self._dim)
                    + ", got "
                    + got
                )
            vector: list[float] = []
            for value in raw:
                try:
                    number = float(value)
                except (TypeError, ValueError) as exc:
                    raise DataIntegrityError(
                        "embedding provider sent non-numeric vectors"
                    ) from exc
                if not math.isfinite(number):
                    raise DataIntegrityError(
                        "embedding provider sent non-finite vectors"
                    )
                vector.append(number)
            vectors.append(vector)
        return vectors


class CachingEmbeddingProvider:
    """LRU + TTL + singleflight cache around an embedding provider (P2).

    Why: one recall can embed the same query text twice (document
    vector route + graph vector route), and repeated queries re-embed
    identical text every time.  With a remote provider each call is
    the dominant recall latency, so identical texts share one call:
    concurrent duplicates join the in-flight request (singleflight),
    later duplicates hit the cache until TTL expiry.

    Keys are SHA-256(model + text) digests — raw text is never stored.
    Errors are not cached.  ``max_size=0`` disables caching (but keeps
    singleflight).  Algorithm parameters are untouched: cached vectors
    are byte-identical to what the inner provider returned.
    """

    def __init__(
        self,
        inner: EmbeddingProvider,
        *,
        max_size: int = 512,
        ttl_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner
        self.model = inner.model
        self._max_size = max(0, int(max_size))
        self._ttl = float(ttl_seconds)
        self._clock = clock
        self._cache: OrderedDict[str, tuple[float, tuple[float, ...]]] = OrderedDict()
        self._inflight: dict[str, asyncio.Future[tuple[float, ...]]] = {}
        self._lock = asyncio.Lock()
        self.cache_hits = 0
        self.cache_misses = 0
        self.singleflight_joins = 0

    def get_dim(self) -> int:
        return self._inner.get_dim()

    def _key(self, text: str) -> str:
        return hashlib.sha256((self.model + "\x00" + text).encode("utf-8")).hexdigest()

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        texts = [str(text) for text in texts]
        if not texts:
            return []
        results: list[tuple[float, ...] | None] = [None] * len(texts)
        # key -> (future we own, [positions]) for texts we must fetch;
        # key -> [positions] for texts joining someone else's fetch.
        owned: dict[str, tuple[asyncio.Future, list[int]]] = {}
        joined: dict[str, tuple[asyncio.Future, list[int]]] = {}
        async with self._lock:
            now = self._clock()
            for position, text in enumerate(texts):
                key = self._key(text)
                cached = self._cache.get(key)
                if cached is not None and cached[0] > now:
                    self._cache.move_to_end(key)
                    results[position] = cached[1]
                    self.cache_hits += 1
                    continue
                if cached is not None:
                    del self._cache[key]
                if key in owned:
                    owned[key][1].append(position)
                    self.singleflight_joins += 1
                    continue
                if key in joined:
                    joined[key][1].append(position)
                    self.singleflight_joins += 1
                    continue
                future = self._inflight.get(key)
                if future is not None:
                    joined[key] = (future, [position])
                    self.singleflight_joins += 1
                    continue
                future = asyncio.get_running_loop().create_future()
                # Retrieve exceptions even when nobody joined, so an
                # owner-only failure does not log "never retrieved";
                # awaiters still see the exception via the future.
                future.add_done_callback(
                    lambda done: None if done.cancelled() else done.exception()
                )
                self._inflight[key] = future
                owned[key] = (future, [position])
                self.cache_misses += 1
        if owned:
            fetch_texts = [texts[positions[0]] for _f, positions in owned.values()]
            try:
                vectors = await self._inner.embed_texts(fetch_texts)
                if len(vectors) != len(fetch_texts):
                    raise DataIntegrityError(
                        "embedding provider returned mismatched vector count"
                    )
            except BaseException as exc:
                async with self._lock:
                    for key, (future, _positions) in owned.items():
                        self._inflight.pop(key, None)
                        if not future.done():
                            future.set_exception(exc)
                raise
            async with self._lock:
                expires = self._clock() + self._ttl
                for (key, (future, positions)), vector in zip(
                    owned.items(), vectors, strict=True
                ):
                    frozen = tuple(float(value) for value in vector)
                    if self._max_size > 0 and self._ttl > 0:
                        self._cache[key] = (expires, frozen)
                        self._cache.move_to_end(key)
                        while len(self._cache) > self._max_size:
                            self._cache.popitem(last=False)
                    self._inflight.pop(key, None)
                    if not future.done():
                        future.set_result(frozen)
                    for position in positions:
                        results[position] = frozen
        for _key, (future, positions) in joined.items():
            frozen = await future
            for position in positions:
                results[position] = frozen
        if any(vector is None for vector in results):  # pragma: no cover
            raise DataIntegrityError("embedding cache lost a vector")
        return [list(vector) for vector in results if vector is not None]


# ---------------------------------------------------------------------------
# Configuration factory (W2c, ADR-016): environment / explicit config only.
# No vendor is hardcoded and nothing is auto-detected: with no configuration
# the factory returns None and the service runs BM25-only with
# health vector=disabled.  A half-configured provider is a configuration
# error (fail fast at startup) rather than a silent degradation, and error
# messages name the missing keys without echoing any values.
# ---------------------------------------------------------------------------

#: Environment variables read by :func:`provider_from_env`.
ENV_PROVIDER = "LM_EMBEDDING_PROVIDER"
ENV_BASE_URL = "LM_EMBEDDING_BASE_URL"
ENV_API_KEY = "LM_EMBEDDING_API_KEY"
ENV_MODEL = "LM_EMBEDDING_MODEL"
ENV_DIM = "LM_EMBEDDING_DIM"
ENV_TIMEOUT = "LM_EMBEDDING_TIMEOUT"
ENV_QUERY_PREFIX = "LM_EMBEDDING_QUERY_PREFIX"


def provider_from_config(
    config: dict[str, Any] | None,
) -> EmbeddingProvider | None:
    """Build a provider from an explicit config mapping (or return None).

    Recognised keys: ``embedding_provider`` ("" / "openai-compatible" /
    "hashing"), ``embedding_base_url``, ``embedding_api_key``,
    ``embedding_model``, ``embedding_dim``, ``embedding_timeout``,
    ``embedding_query_prefix``.  An empty provider with no other embedding
    keys means "not configured" -> None (BM25-only, ADR-016).
    """
    cfg = dict(config or {})
    kind = str(cfg.get("embedding_provider") or "").strip().lower()
    base_url = str(cfg.get("embedding_base_url") or "").strip()
    if not kind:
        kind = "openai-compatible" if base_url else ""
    if not kind:
        return None
    if kind == "hashing":
        dim = cfg.get("embedding_dim") or 64
        return HashingEmbedder(
            int(dim), model=str(cfg.get("embedding_model") or "hashing-embedder-v1")
        )
    if kind != "openai-compatible":
        raise ValueError(
            "unknown embedding_provider "
            f"{kind!r}: expected 'openai-compatible' or 'hashing'"
        )
    missing = [
        name
        for name, value in (
            ("embedding_base_url", base_url),
            ("embedding_api_key", cfg.get("embedding_api_key")),
            ("embedding_model", cfg.get("embedding_model")),
            ("embedding_dim", cfg.get("embedding_dim")),
        )
        if value in (None, "")
    ]
    if missing:
        raise ValueError(
            "embedding provider is half-configured; missing: " + ", ".join(missing)
        )
    return OpenAICompatEmbedder(
        base_url,
        str(cfg["embedding_api_key"]),
        str(cfg["embedding_model"]),
        int(cfg["embedding_dim"]),
        timeout=float(cfg.get("embedding_timeout") or 30.0),
        query_prefix=str(cfg.get("embedding_query_prefix") or ""),
    )


def provider_from_env(
    env: dict[str, str] | None = None,
) -> EmbeddingProvider | None:
    """Build a provider from LM_EMBEDDING_* environment variables.

    ``env=None`` reads ``os.environ``.  No variables set -> None (BM25-only).
    """
    import os

    source = os.environ if env is None else env
    config: dict[str, Any] = {}
    mapping = {
        ENV_PROVIDER: "embedding_provider",
        ENV_BASE_URL: "embedding_base_url",
        ENV_API_KEY: "embedding_api_key",
        ENV_MODEL: "embedding_model",
        ENV_DIM: "embedding_dim",
        ENV_TIMEOUT: "embedding_timeout",
        ENV_QUERY_PREFIX: "embedding_query_prefix",
    }
    for env_name, key in mapping.items():
        value = source.get(env_name)
        if value not in (None, ""):
            config[key] = value
    return provider_from_config(config)
