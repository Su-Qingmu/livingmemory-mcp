"""Automatic dialogue ingestion + reflection worker (M4 skeleton).

Standalone by design: this module does not touch ``mcp_server.py``.  The MCP
layer integrates it by constructing one :class:`IngestionWorker` next to the
``MemoryService`` (same SQLite file) and exposing ``ingest_conversation`` /
``process_pending`` / ``health`` as tools.

Pipeline::

    ingest_conversation(namespace, messages, idempotency_key)
        -> row in lm_ingestion_tasks (pending), deduplicated on
           UNIQUE(namespace, idempotency_key)
    process_pending(limit)
        -> claim pending -> running
        -> summarizer extracts memory entries (OpenAI-compatible, env
           configured; injectable for tests)
        -> extracted entries are persisted on the task row *before* any
           memory is written
        -> writer.write(...) per entry with a deterministic idempotency key
           ``ingestion:<namespace>:<key>:<index>`` plus a metadata marker
        -> done / failed

Crash safety: a task left ``running`` (kill -9, power loss) is reset to
``pending`` on :meth:`IngestionWorker.initialize` (restart) or once it is
older than ``running_timeout_seconds``.  On re-run the persisted extraction
is reused, so the summarizer is not called again and already-written
entries replay through the writer's idempotency key instead of duplicating.

Cost gate: ``LM_SUMMARY_DAILY_LIMIT`` caps summarizer calls per UTC day.
The counter is persisted in ``lm_summary_usage`` and incremented atomically
*before* the call (a crash mid-call still counts, conservatively).  Tasks
over the limit stay ``pending`` with ``deferred_reason="daily_limit"``;
tasks whose extraction is already persisted need no call and are never
blocked by the gate.

No summary configuration (``LM_SUMMARY_BASE_URL`` / ``LM_SUMMARY_MODEL``
unset) disables the worker: ingestion still queues durably, ``health()``
reports ``summary="disabled"`` and ``process_pending`` defers everything,
so enabling a model later drains the backlog instead of losing dialogue.

Storage single-point rule (handoff hard constraint 3): all queue SQL
lives in ``livingmemory/storage/ingestion_store.py`` (P0 move); this
module keeps validation, extraction and memory writing only.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from livingmemory.ports.context import AgentIdentity, RequestContext, SpaceGrant
from livingmemory.ports.types import MemoryWrite
from livingmemory.storage.ingestion_store import TASK_STATES, IngestionStore

ENV_BASE_URL = "LM_SUMMARY_BASE_URL"
ENV_API_KEY = "LM_SUMMARY_API_KEY"
ENV_MODEL = "LM_SUMMARY_MODEL"
ENV_DAILY_LIMIT = "LM_SUMMARY_DAILY_LIMIT"
ENV_TIMEOUT = "LM_SUMMARY_TIMEOUT"


_SYSTEM_PROMPT = (
    "You extract durable long-term memories from a conversation. "
    "Return JSON only, shaped as "
    '{"memories": [{"text": "...", "importance": 0.0-1.0, '
    '"topics": ["..."], "key_facts": ["..."]}]}. '
    "Each memory is one self-contained fact worth recalling later; "
    "skip greetings, small talk and anything already obvious. "
    "Return an empty memories list when nothing is worth keeping."
)


class IngestionError(Exception):
    """Base error for ingestion input / state problems."""


class IngestionConflictError(IngestionError):
    """Same (namespace, idempotency_key) re-fed with a different payload."""


class SummaryError(IngestionError):
    """The summarizer call or its response was unusable."""


@dataclass(frozen=True, slots=True)
class ExtractedMemory:
    """One memory entry produced by a summarizer."""

    text: str
    importance: float | None = None
    topics: tuple[str, ...] = ()
    key_facts: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class IngestReceipt:
    task_id: str
    namespace: str
    status: str
    duplicate: bool = False


@dataclass(frozen=True, slots=True)
class ProcessReport:
    claimed: int = 0
    done: int = 0
    failed: int = 0
    deferred: int = 0
    memories_written: int = 0
    memory_ids: tuple[int, ...] = ()
    summary: str = "enabled"  # enabled | disabled


class Summarizer(Protocol):
    """Injectable extraction backend (mock this in tests)."""

    async def summarize(
        self, messages: Sequence[dict[str, Any]]
    ) -> Sequence[ExtractedMemory | Mapping[str, Any] | str]: ...


@dataclass(frozen=True, slots=True)
class SummaryConfig:
    base_url: str
    model: str
    api_key: str = ""
    timeout: float = 60.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SummaryConfig | None:
        """None when unconfigured (worker disabled); no vendor defaults."""
        source = os.environ if env is None else env
        base_url = (source.get(ENV_BASE_URL) or "").strip()
        model = (source.get(ENV_MODEL) or "").strip()
        if not base_url or not model:
            return None
        timeout_raw = (source.get(ENV_TIMEOUT) or "").strip()
        try:
            timeout = float(timeout_raw) if timeout_raw else 60.0
        except ValueError as exc:
            raise IngestionError(f"{ENV_TIMEOUT} must be a number") from exc
        if timeout <= 0:
            raise IngestionError(f"{ENV_TIMEOUT} must be positive")
        return cls(
            base_url=base_url,
            model=model,
            # Optional: local OpenAI-compatible servers often need no key.
            api_key=(source.get(ENV_API_KEY) or "").strip(),
            timeout=timeout,
        )


def daily_limit_from_env(env: Mapping[str, str] | None = None) -> int | None:
    """``LM_SUMMARY_DAILY_LIMIT``; None = unset (no gate), 0 = block all."""
    source = os.environ if env is None else env
    raw = (source.get(ENV_DAILY_LIMIT) or "").strip()
    if not raw:
        return None
    try:
        limit = int(raw)
    except ValueError as exc:
        raise IngestionError(f"{ENV_DAILY_LIMIT} must be an integer") from exc
    if limit < 0:
        raise IngestionError(f"{ENV_DAILY_LIMIT} must be >= 0")
    return limit


def summary_health(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Health marker for the summary backend, without constructing a worker."""
    config = SummaryConfig.from_env(env)
    if config is None:
        return {"summary": "disabled", "summary_model": None}
    return {"summary": "enabled", "summary_model": config.model}


class OpenAICompatSummarizer:
    """OpenAI-compatible /chat/completions extractor (config driven only)."""

    def __init__(
        self,
        config: SummaryConfig,
        *,
        transport: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self._config = config
        self.model = config.model
        base = config.base_url.rstrip("/")
        self._url = (
            base if base.endswith("/chat/completions") else base + "/chat/completions"
        )
        self._transport = transport

    @classmethod
    def from_env(
        cls, env: Mapping[str, str] | None = None
    ) -> OpenAICompatSummarizer | None:
        config = SummaryConfig.from_env(env)
        return cls(config) if config is not None else None

    def _post(self, payload: dict[str, Any]) -> Any:
        headers = {"Content-Type": "application/json"}
        if self._config.api_key:
            headers["Authorization"] = "Bearer " + self._config.api_key
        request = urllib.request.Request(
            self._url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self._config.timeout
            ) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise SummaryError(
                f"summary provider rejected the call (HTTP {exc.code:d})"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SummaryError(f"summary provider unreachable: {exc}") from exc
        except (ValueError, UnicodeDecodeError) as exc:
            raise SummaryError("summary provider returned non-JSON") from exc

    @staticmethod
    def parse_content(content: str) -> list[Any]:
        """Parse the model reply: {"memories": [...]} or a bare list."""
        text = content.strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.startswith("json"):
                text = text[4:]
            text = text.strip()
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise SummaryError("summary reply is not valid JSON") from exc
        if isinstance(parsed, dict):
            parsed = parsed.get("memories", [])
        if not isinstance(parsed, list):
            raise SummaryError("summary reply has no memories list")
        return parsed

    async def summarize(
        self, messages: Sequence[dict[str, Any]]
    ) -> list[ExtractedMemory]:
        transcript = "\n".join(
            f"{m.get('role', 'user')}: {m.get('content', '')}" for m in messages
        )
        payload = {
            "model": self._config.model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": transcript},
            ],
            "temperature": 0,
        }
        if self._transport is not None:
            raw = self._transport(payload)
            if inspect.isawaitable(raw):
                raw = await raw
        else:
            raw = await asyncio.to_thread(self._post, payload)
        try:
            content = raw["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise SummaryError("summary reply missing choices[0].message") from exc
        if not isinstance(content, str):
            raise SummaryError("summary reply content is not text")
        return [_normalize_entry(item) for item in self.parse_content(content)]


def _normalize_entry(item: Any) -> ExtractedMemory:
    if isinstance(item, ExtractedMemory):
        return item
    if isinstance(item, str):
        return ExtractedMemory(text=item.strip())
    if isinstance(item, Mapping):
        importance = item.get("importance")
        try:
            importance = (
                None if importance is None else min(1.0, max(0.0, float(importance)))
            )
        except (TypeError, ValueError):
            importance = None
        metadata = item.get("metadata")
        return ExtractedMemory(
            text=str(item.get("text") or item.get("content") or "").strip(),
            importance=importance,
            topics=tuple(str(t) for t in item.get("topics") or ()),
            key_facts=tuple(
                str(t) for t in item.get("key_facts") or item.get("keyFacts") or ()
            ),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
        )
    raise SummaryError(f"unsupported extracted entry type: {type(item).__name__}")


def _normalize_messages(
    messages: Sequence[Any],
) -> list[dict[str, Any]]:
    if isinstance(messages, (str, bytes)) or not messages:
        raise IngestionError("messages must be a non-empty sequence")
    normalized: list[dict[str, Any]] = []
    for message in messages:
        if isinstance(message, Mapping):
            role = str(message.get("role") or "user")
            content = message.get("content")
            entry: dict[str, Any] = {"role": role, "content": content}
            for key in ("sender_id", "sender_name", "timestamp", "message_id"):
                if message.get(key) is not None:
                    entry[key] = message[key]
        else:  # DialogueMessage-like object
            role = str(getattr(message, "role", "user") or "user")
            content = getattr(message, "content", None)
            entry = {"role": role, "content": content}
            for key in ("sender_id", "sender_name", "timestamp", "message_id"):
                value = getattr(message, key, None)
                if value is not None:
                    entry[key] = value
        if not isinstance(content, str) or not content.strip():
            raise IngestionError("each message needs non-empty text content")
        normalized.append(entry)
    return normalized


def _default_ctx(namespace: str) -> RequestContext:
    """Trusted-local context, mirroring mcp_server's per-namespace grant.

    Integrators with real identities pass ``ctx_factory`` instead.
    """
    identity = AgentIdentity(
        agent_id="ingestion-worker",
        token_id="ingestion-worker",
        grants=(SpaceGrant(namespace, can_read=True, can_write=True),),
        default_space_id=namespace,
    )
    return RequestContext(identity=identity, request_id=uuid.uuid4().hex)


class IngestionWorker:
    """Durable conversation-ingestion queue + reflection extraction worker.

    ``writer`` is anything with ``async write(ctx, MemoryWrite, *,
    idempotency_key=...)`` — i.e. ``MemoryService.writer``.  ``db_path``
    should normally be the MemoryService SQLite file so tasks and memories
    share one durable store (the worker only adds its two tables).
    """

    def __init__(
        self,
        db_path: str,
        writer: Any,
        *,
        summarizer: Any = None,
        env: Mapping[str, str] | None = None,
        daily_limit: int | None = None,
        running_timeout_seconds: float = 900.0,
        max_attempts: int = 3,
        max_entries_per_task: int = 50,
        ctx_factory: Callable[[str], RequestContext] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if max_attempts < 1:
            raise IngestionError("max_attempts must be >= 1")
        if running_timeout_seconds <= 0:
            raise IngestionError("running_timeout_seconds must be positive")
        self._db_path = db_path
        self._store = IngestionStore(db_path)
        self._writer = writer
        # Explicit summarizer wins; otherwise env config; otherwise disabled.
        self._summarizer = (
            summarizer
            if summarizer is not None
            else OpenAICompatSummarizer.from_env(env)
        )
        self._daily_limit = (
            daily_limit if daily_limit is not None else daily_limit_from_env(env)
        )
        if self._daily_limit is not None and self._daily_limit < 0:
            raise IngestionError("daily_limit must be >= 0")
        self._running_timeout = float(running_timeout_seconds)
        self._max_attempts = int(max_attempts)
        self._max_entries = int(max_entries_per_task)
        self._ctx_factory = ctx_factory or _default_ctx
        self._clock = clock
        self._initialized = False

    @property
    def enabled(self) -> bool:
        return self._summarizer is not None

    async def initialize(self) -> int:
        """Create tables and recover tasks a previous process left running.

        Returns how many ``running`` tasks were reset to ``pending``.
        Call once at startup; safe to call again.
        """
        recovered = self._store.initialize(self._clock())
        self._initialized = True
        return recovered

    # -- ingestion -----------------------------------------------------------
    async def ingest_conversation(
        self,
        namespace: str,
        messages: Sequence[Any],
        idempotency_key: str,
        *,
        session_id: str | None = None,
    ) -> IngestReceipt:
        """Queue one conversation for extraction; idempotent per namespace.

        Re-feeding the same ``(namespace, idempotency_key)`` with the same
        payload returns the existing task (``duplicate=True``) and never
        produces a second set of memories; the same key with a different
        payload raises :class:`IngestionConflictError`.
        """
        namespace = (namespace or "").strip()
        idempotency_key = (idempotency_key or "").strip()
        if not namespace:
            raise IngestionError("namespace must be non-empty")
        if not idempotency_key:
            raise IngestionError("idempotency_key must be non-empty")
        normalized = _normalize_messages(messages)
        messages_json = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
        payload_hash = hashlib.sha256(messages_json.encode("utf-8")).hexdigest()
        now = self._clock()
        task_id = uuid.uuid4().hex
        existing = self._store.queue_task(
            task_id=task_id,
            namespace=namespace,
            idempotency_key=idempotency_key,
            payload_hash=payload_hash,
            messages_json=messages_json,
            session_id=session_id,
            now=now,
        )
        if existing is not None:
            if existing["payload_hash"] != payload_hash:
                raise IngestionConflictError(
                    "idempotency_key was reused with a different conversation"
                )
            return IngestReceipt(
                task_id=existing["task_id"],
                namespace=namespace,
                status=existing["status"],
                duplicate=True,
            )
        return IngestReceipt(task_id=task_id, namespace=namespace, status="pending")

    async def get_task(self, task_id: str) -> dict[str, Any] | None:
        row = self._store.get_task(task_id)
        return self._task_dict(row) if row is not None else None

    @staticmethod
    def _task_dict(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "task_id": row["task_id"],
            "namespace": row["namespace"],
            "idempotency_key": row["idempotency_key"],
            "session_id": row["session_id"],
            "status": row["status"],
            "attempts": row["attempts"],
            "last_error": row["last_error"],
            "deferred_reason": row["deferred_reason"],
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    # -- worker ---------------------------------------------------------------
    def _today(self, now: float) -> str:
        return datetime.fromtimestamp(now, tz=UTC).strftime("%Y-%m-%d")

    def _claim_next(self, exclude: set[str], now: float) -> dict[str, Any] | None:
        return self._store.claim_next(exclude, now, self._running_timeout)

    def _reserve_summary_call(self, now: float) -> bool:
        """Atomically count one summarizer call against today's limit."""
        return self._store.reserve_summary_call(self._today(now), self._daily_limit)

    def _update_task(self, task_id: str, now: float, **fields: Any) -> None:
        self._store.update_task(task_id, now, **fields)

    async def _extract(self, row: Mapping[str, Any]) -> list[ExtractedMemory]:
        if row["extracted_json"]:
            # Crash recovery: reuse the persisted extraction, no new call.
            return [
                _normalize_entry(item) for item in json.loads(row["extracted_json"])
            ]
        if not self._reserve_summary_call(self._clock()):
            raise _DailyLimitReached
        messages = json.loads(row["messages_json"])
        summarize = getattr(self._summarizer, "summarize", None)
        raw = (
            summarize(messages) if summarize is not None else self._summarizer(messages)
        )
        if inspect.isawaitable(raw):
            raw = await raw
        entries = [
            entry
            for entry in (_normalize_entry(item) for item in raw or ())
            if entry.text
        ][: self._max_entries]
        # Persist BEFORE writing any memory: a crash from here on replays
        # exactly these entries through deterministic writer keys.
        self._update_task(
            row["task_id"],
            self._clock(),
            extracted_json=json.dumps(
                [
                    {
                        "text": e.text,
                        "importance": e.importance,
                        "topics": list(e.topics),
                        "key_facts": list(e.key_facts),
                        "metadata": e.metadata,
                    }
                    for e in entries
                ],
                ensure_ascii=False,
            ),
        )
        return entries

    async def _process_one(self, row: Mapping[str, Any]) -> tuple[int, ...]:
        entries = await self._extract(row)
        namespace = row["namespace"]
        ctx = self._ctx_factory(namespace)
        memory_ids: list[int] = []
        for index, entry in enumerate(entries):
            marker = f"ingestion:{namespace}:{row['idempotency_key']}:{index}"
            metadata = dict(entry.metadata)
            metadata.update(
                {
                    "ingestion_task_id": row["task_id"],
                    "ingestion_idempotency_key": row["idempotency_key"],
                    "ingestion_entry_index": index,
                    "ingestion_marker": marker,
                }
            )
            result = await self._writer.write(
                ctx,
                MemoryWrite(
                    text=entry.text,
                    space_id=namespace,
                    topics=entry.topics,
                    key_facts=entry.key_facts,
                    importance=entry.importance,
                    session_id=row["session_id"],
                    metadata=metadata,
                ),
                idempotency_key=marker,
            )
            memory_ids.append(int(result.memory_id))
        self._update_task(
            row["task_id"],
            self._clock(),
            status="done",
            last_error=None,
            deferred_reason=None,
            completed_at=self._clock(),
            result_json=json.dumps({"memory_ids": memory_ids}),
        )
        return tuple(memory_ids)

    async def process_pending(self, limit: int = 10) -> ProcessReport:
        """Process up to ``limit`` pending tasks, oldest first.

        Disabled (no summarizer): nothing is claimed, pending tasks are
        marked ``deferred_reason="summary_disabled"`` and the report says
        ``summary="disabled"``.  Over the daily limit: the task goes back
        to ``pending`` marked ``daily_limit`` and later tasks that still
        need a call are likewise deferred (already-extracted tasks still
        run).  A failing task returns to ``pending`` until ``max_attempts``
        is exhausted, then lands in ``failed`` with ``last_error`` kept;
        it is not retried again within the same call.
        """
        if limit < 1:
            raise IngestionError("limit must be >= 1")
        if not self.enabled:
            deferred = self._store.mark_pending_deferred(
                "summary_disabled", self._clock()
            )
            return ProcessReport(deferred=deferred, summary="disabled")

        claimed = done = failed = deferred = 0
        memory_ids: list[int] = []
        tried: set[str] = set()
        while claimed < limit:
            row = self._claim_next(tried, self._clock())
            if row is None:
                break
            claimed += 1
            tried.add(row["task_id"])
            try:
                memory_ids.extend(await self._process_one(row))
                done += 1
            except _DailyLimitReached:
                deferred += 1
                self._update_task(
                    row["task_id"],
                    self._clock(),
                    status="pending",
                    attempts=max(0, row["attempts"] - 1),
                    deferred_reason="daily_limit",
                )
            except Exception as exc:  # noqa: BLE001 - task failure, keep going
                exhausted = row["attempts"] >= self._max_attempts
                failed += 1 if exhausted else 0
                deferred += 0 if exhausted else 1
                self._update_task(
                    row["task_id"],
                    self._clock(),
                    status="failed" if exhausted else "pending",
                    last_error=f"{type(exc).__name__}: {exc}"[:500],
                    deferred_reason=None if exhausted else "retry",
                )
        return ProcessReport(
            claimed=claimed,
            done=done,
            failed=failed,
            deferred=deferred,
            memories_written=len(memory_ids),
            memory_ids=tuple(memory_ids),
            summary="enabled",
        )

    async def health(self) -> dict[str, Any]:
        """Queue + summary-backend snapshot for the MCP health tool."""
        counts, calls_today = self._store.health(self._today(self._clock()))
        return {
            "summary": "enabled" if self.enabled else "disabled",
            "summary_model": getattr(self._summarizer, "model", None),
            "daily_limit": self._daily_limit,
            "summary_calls_today": calls_today,
            "ingestion_tasks": counts,
        }

class _DailyLimitReached(Exception):
    """Internal control flow: today's summary budget is exhausted."""
