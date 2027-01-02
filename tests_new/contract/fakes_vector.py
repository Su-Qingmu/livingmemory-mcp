# Fake identity resolver and vector index for contract tests.
from __future__ import annotations

import time

from livingmemory.ports import (
    AgentIdentity,
    AuthenticationError,
    CapabilityUnavailableError,
    IndexMetadata,
    InvalidRequestError,
    PermissionDeniedError,
    VectorHit,
    VectorIndexStats,
)


def _now() -> float:
    return time.time()


# ---------------------------------------------------------------------------
# Fake identity / auth
# ---------------------------------------------------------------------------
class FakeIdentityResolver:
    """Token table in memory; resolve/authorize/revoke per frozen rules."""

    def __init__(self) -> None:
        self._tokens: dict[str, AgentIdentity] = {}
        self._revoked: set[str] = set()

    def register(self, token: str, identity: AgentIdentity) -> None:
        self._tokens[token] = identity

    async def resolve(self, credential: str) -> AgentIdentity:
        if (
            not credential
            or credential not in self._tokens
            or credential in self._revoked
        ):
            raise AuthenticationError("invalid credential")
        identity = self._tokens[credential]
        if identity.status != "active":
            raise AuthenticationError("invalid credential")
        return identity

    def authorize(self, identity: AgentIdentity, *, space_id: str, need):
        grant = identity.grant_for(space_id)
        allowed = grant is not None and (
            grant.can_write if need == "write" else grant.can_read
        )
        if not allowed:
            raise PermissionDeniedError(f"no {need} grant for space {space_id!r}")
        return grant

    async def revoke(self, token_id: str) -> None:
        self._revoked.add(token_id)
        # The port receives the stable token id, while resolve receives the
        # raw credential. Mark every matching credential as revoked.
        for credential, identity in self._tokens.items():
            if identity.token_id == token_id:
                self._revoked.add(credential)


# ---------------------------------------------------------------------------
# FakeVectorIndex (supports the disabled/BM25-only degradation branch)
# ---------------------------------------------------------------------------
class FakeVectorIndex:
    def __init__(self, *, enabled: bool = True, dimension: int = 4) -> None:
        self._enabled = enabled
        self._dimension = dimension if enabled else 0
        self._vectors: dict[int, list[float]] = {}
        self._generation: IndexMetadata | None = None

    async def initialize(self) -> None:
        pass

    async def close(self) -> None:
        pass

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def dimension(self) -> int:
        return self._dimension

    async def metadata(self):
        return self._generation

    def _guard(self) -> None:
        if not self._enabled:
            raise CapabilityUnavailableError("vector index disabled")

    async def add(self, memory_ids, vectors, *, tx=None) -> None:
        self._guard()
        for mid, vec in zip(memory_ids, vectors):
            if len(vec) != self._dimension:
                raise InvalidRequestError("vector length mismatch")
            self._vectors[mid] = list(vec)

    async def remove(self, memory_ids, *, tx=None) -> None:
        self._guard()
        for mid in memory_ids:
            self._vectors.pop(mid, None)

    async def add_texts(self, memory_ids, texts, *, embed=None, tx=None) -> int:
        self._guard()
        if embed is None:
            return 0
        vecs = await embed(texts)
        await self.add(memory_ids, vecs)
        return len(vecs)

    async def search_by_vector(
        self, query_vector, *, k: int = 5, allowed_ids=None
    ) -> list:
        self._guard()
        if not (1 <= k <= 100):
            raise InvalidRequestError("k out of range")

        def score(vec):
            num = sum(a * b for a, b in zip(query_vector, vec))
            return num

        candidates = self._vectors.items()
        if allowed_ids is not None:
            candidates = [(mid, v) for mid, v in candidates if mid in allowed_ids]
        ranked = sorted(
            (score(v) if len(v) == len(query_vector) else -1.0, mid)
            for mid, v in candidates
        )
        return [VectorHit(memory_id=mid, score=sc) for sc, mid in reversed(ranked[-k:])]

    async def search_by_text(self, text, *, k: int = 5, allowed_ids=None) -> list:
        raise CapabilityUnavailableError(
            "no provider bound in fake; use search_by_vector"
        )

    async def rebuild(
        self,
        source,
        *,
        embed=None,
        batch_size: int = 64,
        resume: bool = True,
        on_progress=None,
    ):
        """Rebuild per the frozen contract (vector_index.py docstring, ADR-017).

        * No embed callback (and no bound provider) -> CapabilityUnavailableError
          BEFORE any generation metadata is created: a failed rebuild must not
          produce a new generation.
        * Embeds in batches of ``batch_size`` and reports (processed, total)
          through ``on_progress``; the new generation is created and becomes
          active only after every batch succeeded.
        """
        self._guard()
        from livingmemory.ports import RebuildReport

        if embed is None:
            raise CapabilityUnavailableError(
                "embedding provider is unavailable: pass an embed callback or configure a provider"
            )
        items = (
            [pair async for pair in source]
            if hasattr(source, "__aiter__")
            else list(source)
        )
        step = max(1, batch_size)
        processed = 0
        for start in range(0, len(items), step):
            batch = items[start : start + step]
            vecs = await embed([text for _, text in batch])
            if len(vecs) != len(batch):
                raise CapabilityUnavailableError(
                    "embedding provider returned no vectors for the batch"
                )
            await self.add([mid for mid, _ in batch], vecs)
            processed += len(batch)
            if on_progress is not None:
                on_progress(processed, len(items))
        meta = IndexMetadata(
            embedding_model="fake",
            dimension=self._dimension,
            version="flat-idmap-v1",
            fingerprint="f" * 16,
            generation=self._generation.generation + 1 if self._generation else 1,
            created_at=_now(),
            state="active",
            count=len(self._vectors),
        )
        self._generation = meta
        return RebuildReport(
            generation=meta.generation,
            index_version="flat-idmap-v1",
            dimension=self._dimension,
            embedding_model="fake",
            processed=processed,
        )

    async def checkpoint(self):
        return None

    async def activate_generation(self, generation: int) -> None:
        pass

    async def cleanup_generations(self, keep: int = 1) -> int:
        return 0

    async def stats(self, *, allowed_ids=None):
        count = (
            len(self._vectors)
            if allowed_ids is None
            else len(set(self._vectors) & set(allowed_ids))
        )
        return VectorIndexStats(
            enabled=self._enabled,
            dimension=self._dimension,
            count=count,
            metadata=self._generation,
        )

    async def reconcile(self, expected_ids, *, remove_orphans: bool = True) -> dict:
        self._guard()
        orphans = set(self._vectors) - set(expected_ids)
        missing = set(expected_ids) - set(self._vectors)
        repaired = 0
        if remove_orphans and orphans:
            for mid in orphans:
                self._vectors.pop(mid, None)
            repaired = len(orphans)
        return {"missing": len(missing), "orphan": len(orphans), "repaired": repaired}
