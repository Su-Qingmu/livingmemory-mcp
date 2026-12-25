"""Identity-bound request context + transaction handle (FROZEN, M1).

Every port method that reads or writes space-scoped data receives a
:class:`RequestContext`.  The context is produced by the HTTP/MCP entry layer
after :class:`~livingmemory.ports.identity.AgentIdentityResolver.resolve` and is
the *only* source of authorization truth: client supplied agent/space values
are treated as intent and MUST be checked against the grants carried here.

Implementations MUST enforce via `ctx.check_read(space_id)` /
`ctx.check_write(space_id)`; that keeps the 403 rule in one place.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

from .errors import PermissionDeniedError, PortError


@dataclass(frozen=True, slots=True)
class SpaceGrant:
    """One row of the agent x space permission matrix."""

    space_id: str
    can_read: bool = False
    can_write: bool = False
    space_type: str = "shared"  # shared | private | session


@dataclass(frozen=True, slots=True)
class AgentIdentity:
    """Result of resolving a credential.  Never constructed from client input."""

    agent_id: str
    token_id: str
    grants: tuple[SpaceGrant, ...] = ()
    default_space_id: str | None = None
    request_limit_per_min: int | None = None
    write_limit_per_min: int | None = None
    status: str = "active"

    def grant_for(self, space_id: str) -> SpaceGrant | None:
        for grant in self.grants:
            if grant.space_id == space_id:
                return grant
        return None

    @property
    def readable_space_ids(self) -> frozenset[str]:
        return frozenset(g.space_id for g in self.grants if g.can_read)

    @property
    def writable_space_ids(self) -> frozenset[str]:
        return frozenset(g.space_id for g in self.grants if g.can_write)


@dataclass(frozen=True, slots=True)
class RequestContext:
    """Per-request authorization context."""

    identity: AgentIdentity
    request_id: str
    idempotency_key: str | None = None
    attributes: dict[str, str] = field(default_factory=dict)

    # -- enforcement helpers (use these inside implementations) -------------
    def check_read(self, space_id: str) -> str:
        grant = self.identity.grant_for(space_id)
        if grant is None or not grant.can_read:
            raise PermissionDeniedError(f"no read grant for space {space_id!r}")
        return space_id

    def check_write(self, space_id: str) -> str:
        grant = self.identity.grant_for(space_id)
        if grant is None or not grant.can_write:
            raise PermissionDeniedError(f"no write grant for space {space_id!r}")
        return space_id

    def resolve_read_spaces(self, space_ids: Sequence[str] | None) -> tuple[str, ...]:
        """None means "every readable space"; otherwise each id must be readable."""
        if space_ids is None:
            return tuple(sorted(self.identity.readable_space_ids))
        resolved: list[str] = []
        for space_id in space_ids:
            self.check_read(space_id)
            if space_id not in resolved:
                resolved.append(space_id)
        return tuple(resolved)

    def resolve_write_space(self, space_id: str | None) -> str:
        target = space_id or self.identity.default_space_id
        if not target:
            raise PermissionDeniedError("write requires an explicit writable space")
        return self.check_write(target)


@runtime_checkable
class TxHandle(Protocol):
    """Opaque handle to an open write transaction on the single writer connection.

    Created only by `DocumentStore.transaction()`.  A handle may be passed as
    the keyword argument `tx` to any write method of the storage-backed ports
    (DocumentStore, WritePort, VectorIndex metadata writes).  Passing a handle
    that is already committed/rolled back, or belongs to another store
    instance, raises `TransactionBoundaryError`.
    """

    @property
    def active(self) -> bool: ...


SpaceNeed = Literal["read", "write"]


def ensure_space_grants(grants: Iterable[SpaceGrant]) -> tuple[SpaceGrant, ...]:
    """Normalize grants: drop duplicates (last write wins) and keep stable order."""
    merged: dict[str, SpaceGrant] = {}
    for grant in grants:
        if not isinstance(grant, SpaceGrant):
            raise PortError("grants must be SpaceGrant instances")
        merged[grant.space_id] = grant
    return tuple(merged.values())
