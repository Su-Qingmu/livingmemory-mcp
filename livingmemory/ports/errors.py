"""Port error taxonomy (FROZEN, M1).

Contract
--------
* Every *expected* failure raised by a port is a :class:`PortError` subclass.
  Any other exception escaping a port is a defect and the caller maps it to
  HTTP 500 / MCP internal error.
* `code` is a stable machine readable identifier; `http_status` is the status
  the HTTP adapter MUST use.  The status set mirrors the upstream external API
  contract: 400 / 401 / 403 / 404 / 409 / 429 / 503.
* Error messages MUST NOT contain credentials, tokens, raw memory text or
  personal data.
"""

from __future__ import annotations

from typing import Any


class PortError(Exception):
    """Base class for contractually defined port failures."""

    code: str = "port_error"
    http_status: int = 500

    def __init__(
        self,
        message: str = "",
        *,
        code: str | None = None,
        http_status: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message or self.code)
        if code is not None:
            self.code = code
        if http_status is not None:
            self.http_status = http_status
        self.details: dict[str, Any] = dict(details or {})

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"{type(self).__name__}(code={self.code!r}, message={str(self)!r})"


class InvalidRequestError(PortError, ValueError):
    """Malformed or out-of-range caller input -> HTTP 400."""

    code = "invalid_request"
    http_status = 400


class AuthenticationError(PortError):
    """Missing, unknown, revoked or malformed credential -> HTTP 401."""

    code = "unauthenticated"
    http_status = 401


class PermissionDeniedError(PortError):
    """Authenticated caller is not granted the requested space/action -> HTTP 403."""

    code = "permission_denied"
    http_status = 403


class NotFoundError(PortError):
    """Target entity does not exist (or is not visible to the caller) -> HTTP 404."""

    code = "not_found"
    http_status = 404


class ConflictError(PortError):
    """State conflict: version clash, duplicate key with different payload -> HTTP 409."""

    code = "conflict"
    http_status = 409


class IdempotencyConflictError(ConflictError):
    """Same idempotency key re-used with a different request payload."""

    code = "idempotency_conflict"
    http_status = 409


class RateLimitedError(PortError):
    """Token bucket exhausted -> HTTP 429 + Retry-After."""

    code = "rate_limited"
    http_status = 429

    def __init__(
        self,
        message: str = "rate limit exceeded",
        *,
        retry_after: float = 1.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(message, **kwargs)
        self.retry_after = float(retry_after)


class CapabilityUnavailableError(PortError):
    """Optional capability is disabled or its provider is missing -> HTTP 503.

    Examples: vector search while VectorIndex.enabled is False (no embedding
    provider configured or faiss missing), LLM provider missing for reflection.
    """

    code = "capability_unavailable"
    http_status = 503


class TransientError(PortError):
    """Retryable infrastructure failure (lock contention, provider timeout) -> HTTP 503."""

    code = "transient_failure"
    http_status = 503
    retryable = True

    def __init__(
        self, message: str = "", *, retry_after: float | None = None, **kwargs: Any
    ) -> None:
        super().__init__(message, **kwargs)
        self.retry_after = retry_after


class ClosedError(PortError):
    """Port used before initialize() or after close() -> lifecycle violation."""

    code = "port_closed"
    http_status = 503


class TransactionBoundaryError(PortError):
    """Transaction handle misused (nested begin, foreign handle, committed handle)."""

    code = "transaction_boundary"
    http_status = 500


class DataIntegrityError(PortError):
    """Persisted state violates an invariant (schema mismatch, broken chain, checksum)."""

    code = "data_integrity"
    http_status = 500
