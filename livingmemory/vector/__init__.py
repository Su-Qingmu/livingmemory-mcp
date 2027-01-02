"""FAISS vector adapter for LivingMemory standalone (M1, W1-vector).

Owns the frozen VectorIndex port implementation plus its embedding providers,
generation management (ADR-017, freeze amendment A1) and crash-resume /
reconcile logic.

Gate rules honoured here:
* only this package imports faiss;
* this package never imports sqlite3/aiosqlite/astrbot - generation metadata
  is written exclusively through the injected DocumentStore port;
* no provider is active by default; without faiss or a provider the adapter
  reports enabled=False and the service runs BM25-only (ADR-016).
"""

from __future__ import annotations

from .embedding import (
    CachingEmbeddingProvider,
    EmbeddingProvider,
    HashingEmbedder,
    OpenAICompatEmbedder,
    provider_from_config,
    provider_from_env,
)
from .faiss_index import FaissVectorIndex
from .generations import FileGenerationStore

__all__ = [
    "CachingEmbeddingProvider",
    "EmbeddingProvider",
    "FaissVectorIndex",
    "FileGenerationStore",
    "HashingEmbedder",
    "OpenAICompatEmbedder",
    "provider_from_config",
    "provider_from_env",
]
