"""Structural invariants of the frozen port package (M1).

Run: python -m livingmemory.ports.selftest

Checks what a reviewer would otherwise have to do by hand: the eight ports
exist and are runtime-checkable, every I/O method is a coroutine, DTOs are
frozen slotted dataclasses, the error taxonomy maps to the upstream HTTP status
set, and the authorization helpers actually enforce grants.
"""

from __future__ import annotations

import inspect
import sys
from dataclasses import fields, is_dataclass

from . import PORTS, AgentIdentity, PermissionDeniedError, RequestContext, SpaceGrant
from . import types as _types
from .identity import AgentIdentityResolver

EXPECTED_PORTS = {
    "RecallPort",
    "SearchPort",
    "WritePort",
    "DocumentStore",
    "VectorIndex",
    "DialogueIngestionPort",
    "ReflectionQueue",
    "AgentIdentityResolver",
}
EXPECTED_STATUS = {400, 401, 403, 404, 409, 429, 500, 503}
SYNC_ALLOWED = {"AgentIdentityResolver.authorize", "DocumentStore.transaction"}
ERRORS = [cls for name, cls in vars(_types).items() if False]  # placeholder, see below

failures: list[str] = []


def check(condition: bool, message: str) -> None:
    if not condition:
        failures.append(message)


def _port_methods(port: type) -> list[tuple[str, object]]:
    out = []
    for name, member in vars(port).items():
        if name.startswith("_") or not callable(member):
            continue
        out.append((f"{port.__name__}.{name}", member))
    return out


def main() -> int:
    from . import errors as _errors

    names = {port.__name__ for port in PORTS}
    check(names == EXPECTED_PORTS, f"port set mismatch: {sorted(names)}")
    check(len(PORTS) == 8, f"expected 8 ports, got {len(PORTS)}")

    for port in PORTS:
        check(inspect.isclass(port), f"{port} is not a class")
        for label, member in _port_methods(port):
            if label in SYNC_ALLOWED:
                check(
                    not inspect.iscoroutinefunction(member),
                    f"{label} must be synchronous",
                )
            else:
                check(
                    inspect.iscoroutinefunction(member) or isinstance(member, property),
                    f"{label} must be a coroutine or property",
                )
    check(
        not inspect.iscoroutinefunction(AgentIdentityResolver.authorize),
        "AgentIdentityResolver.authorize must be a plain method",
    )

    dto_names = [name for name in dir(_types) if not name.startswith("_")]
    for name in dto_names:
        obj = getattr(_types, name)
        if is_dataclass(obj) and isinstance(obj, type):
            params = getattr(obj, "__dataclass_params__", None)
            check(getattr(params, "frozen", False), f"{name} must be frozen")
            check(hasattr(obj, "__slots__"), f"{name} must use slots=True")
            fields(obj)  # must not raise

    root = _errors.PortError
    seen_codes = set()
    for name in dir(_errors):
        obj = getattr(_errors, name)
        if inspect.isclass(obj) and issubclass(obj, root):
            check(
                obj.http_status in EXPECTED_STATUS,
                f"{name}.http_status={obj.http_status}",
            )
            seen_codes.add(obj.code)
    check(
        len(seen_codes)
        == len(
            {
                n
                for n in dir(_errors)
                if isinstance(getattr(_errors, n), type)
                and issubclass(getattr(_errors, n), root)
            }
        ),
        "duplicate error codes",
    )

    identity = AgentIdentity(
        agent_id="a1",
        token_id="t1",
        grants=(
            SpaceGrant("shared:1", can_read=True, can_write=True),
            SpaceGrant("private:2", can_read=True),
        ),
        default_space_id="shared:1",
    )
    ctx = RequestContext(identity=identity, request_id="req-1")
    check(ctx.resolve_write_space(None) == "shared:1", "default space resolution")
    check(
        ctx.resolve_read_spaces(None) == ("private:2", "shared:1"),
        "readable space resolution",
    )
    try:
        ctx.check_write("private:2")
    except PermissionDeniedError:
        pass
    else:
        failures.append("check_write must deny a read-only grant")
    try:
        ctx.resolve_read_spaces(["nope"])
    except PermissionDeniedError:
        pass
    else:
        failures.append("resolve_read_spaces must deny an unknown space")

    for name in (
        "MemoryDoc",
        "MemoryHit",
        "SearchSpec",
        "WriteResult",
        "VectorHit",
        "IngestResult",
        "ReflectionTask",
    ):
        check(hasattr(_types, name), f"missing DTO {name}")

    if failures:
        print("FAIL:")
        for item in failures:
            print(" -", item)
        return 1
    print(
        "OK: 8 ports, DTOs frozen+slotted, error taxonomy consistent, authorization helpers enforced"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
