"""AgentIdentityResolver - credential -> AgentIdentity + authorization
(FROZEN, M1).

Token rules (ADR-006, identity-and-permission.md)
-------------------------------------------------
* `credential` is the raw bearer token (the HTTP layer strips the "Bearer "
  prefix).  Only the SHA-256 hash is stored server-side; the plaintext is
  returned once at creation and never recoverable.
* Unknown, malformed, revoked or disabled-agent credentials ALL raise
  AuthenticationError (401) - never disclose which condition failed.
* Resolution is a single indexed lookup; no caching inside the resolver (the
  HTTP layer may cache with a short TTL, revoked tokens must take effect within
  that TTL).
* `resolve` may asynchronously touch last_used_at; that side effect must not
  fail the call.
* `authorize` is synchronous, pure and total: it answers the 403 decision from
  the already-resolved identity (no I/O).
* `revoke` is the admin path; idempotent (revoking a revoked/unknown token is
  a no-op).

Error semantics
---------------
* AuthenticationError  - credential missing/blank/unknown/revoked/disabled.
* PermissionDeniedError- authorize() with a space or action not granted.
* TransientError / ClosedError as usual for the async methods.
"""

from __future__ import annotations

from typing import Literal, Protocol, runtime_checkable

from .context import AgentIdentity, SpaceGrant


@runtime_checkable
class AgentIdentityResolver(Protocol):
    async def resolve(self, credential: str) -> AgentIdentity:
        """Resolve a bearer token into an identity with its grants and limits."""
        ...

    def authorize(
        self,
        identity: AgentIdentity,
        *,
        space_id: str,
        need: Literal["read", "write"],
    ) -> SpaceGrant:
        """Return the matching grant or raise PermissionDeniedError."""
        ...

    async def revoke(self, token_id: str) -> None:
        """Revoke a token (idempotent)."""
        ...
