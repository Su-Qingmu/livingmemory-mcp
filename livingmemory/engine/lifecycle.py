"""Lifecycle scheduler (M4 completion): decay sweep + due backfill.

One bounded tick does three things, each capped so a huge store cannot
stall the service:

1. atom decay sweep (active -> expired past TTL / dormant long-idle);
2. archive documents whose validity ended past the grace window;
3. backfill ``lm_due`` annotations for memories written before P1
   due extraction existed (``lm_due_scanned`` marker makes it one-pass).

The scheduler runs on an interval after service start (first tick after
one interval, never blocking startup); ``tick(now)`` is also directly
callable for tests and admin use.  All SQL stays in the storage layer;
this module is orchestration only.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from livingmemory.engine.due import extract_due
from livingmemory.logging import logger

DEFAULT_INTERVAL_SECONDS = 3600.0


class LifecycleScheduler:
    def __init__(
        self,
        store: Any,
        config: dict[str, Any] | None = None,
        *,
        interval_seconds: float | None = None,
    ) -> None:
        self.store = store
        self.config = config or {}
        configured = self.config.get("lifecycle_interval_seconds")
        self.interval = float(
            interval_seconds
            if interval_seconds is not None
            else (configured if configured is not None else DEFAULT_INTERVAL_SECONDS)
        )
        self.last_report: dict[str, Any] | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def enabled(self) -> bool:
        return self.config.get("lifecycle_scheduler", True) is not False

    async def tick(self, now: float | None = None) -> dict[str, Any]:
        moment = time.time() if now is None else float(now)
        report: dict[str, Any] = {"at": moment}
        sweep = getattr(self.store, "sweep_atom_decay", None)
        if sweep is not None:
            report["atoms"] = await sweep(now=moment)
        archive = getattr(self.store, "archive_expired_valid", None)
        if archive is not None:
            grace_days = float(self.config.get("valid_grace_days", 30))
            report["archived"] = await archive(
                now=moment, grace_seconds=grace_days * 86400.0
            )
        report["due_backfilled"] = await self._backfill_due(moment)
        self.last_report = report
        return report

    async def _backfill_due(self, now: float) -> int:
        lister = getattr(self.store, "list_without_due_annotation", None)
        if lister is None or self.config.get("due_extraction", True) is False:
            return 0
        docs = await lister(limit=200)
        done = 0
        for doc in docs:
            if doc.memory_id is None:
                continue
            metadata = dict(doc.metadata or {})
            try:
                entries = extract_due(
                    doc.text,
                    observed_at=doc.observed_at or doc.created_at,
                    now=now,
                    tz_offset_minutes=self.config.get("timezone_offset_minutes"),
                )
            except Exception:
                logger.warning("[Lifecycle] due 回填抽取失败", exc_info=True)
                entries = []
            metadata["lm_due_scanned"] = True
            if entries and not isinstance(metadata.get("lm_due"), list):
                metadata["lm_due"] = entries
            await self.store.update_fields(
                int(doc.memory_id), {"metadata": metadata}
            )
            done += 1
        return done

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("[Lifecycle] 调度 tick 失败", exc_info=True)

    def start(self) -> None:
        if not self.enabled or self._task is not None or self.interval <= 0:
            return
        self._task = asyncio.ensure_future(self._run())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
