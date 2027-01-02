"""Bound retrieval latency while preserving independent successful routes.

Upstream core/retrieval/route_execution.py re-homed (W2b2, ADR-027).

Copy-on-extract port: the timeout handling, the cancellation propagation and
the (results, error, elapsed_ms) shape are copied unchanged.  Only the logger
import is replaced (astrbot.api -> livingmemory.logging).
"""

from __future__ import annotations

import asyncio
import time

from livingmemory.logging import logger


async def search_route(name, awaitable, timeout=10.0):
    """Execute one route without allowing an ordinary failure to escape.

    Args:
        name: Route name used for diagnostics.
        awaitable: Retrieval coroutine.
        timeout: Maximum duration in seconds.

    Returns:
        A pair of results and an optional exception. Cancellation propagates.
    """
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout), None
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "Retrieval route %s failed (timeout=%gs): %r",
            name,
            timeout,
            exc,
        )
        return [], exc


async def timed_route(name: str, awaitable, timeout: float):
    """Run one route through search_route and measure its latency.

    Args:
        name: Route name used in diagnostics.
        awaitable: Coroutine performing the route search.
        timeout: Route timeout in seconds.

    Returns:
        (results, error, elapsed_ms).
    """
    started = time.perf_counter()
    results, error = await search_route(name, awaitable, timeout)
    return results, error, (time.perf_counter() - started) * 1000.0


__all__ = ["search_route", "timed_route"]
