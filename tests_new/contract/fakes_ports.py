# Fake high-level ports (search/recall/write/dialogue) for contract tests.
from __future__ import annotations

import time
from dataclasses import replace

from livingmemory.ports import (
    AgentIdentity,
    ConflictError,
    DocumentQuery,
    IdempotencyConflictError,
    IngestResult,
    InvalidRequestError,
    MemoryDetail,
    MemoryDoc,
    MemoryHit,
    MemoryPage,
    MemoryPatch,
    MemoryWrite,
    NotFoundError,
    ReflectionResult,
    ReflectionTask,
    ReflectionTaskDraft,
    RequestContext,
    SearchResult,
    SearchSpec,
    SessionInfo,
    SessionRef,
    SpaceGrant,
    StoredMessage,
    WriteResult,
)

from .fakes_store import FakeDocumentStore
from .fakes_vector import FakeIdentityResolver, FakeVectorIndex


def _now() -> float:
    return time.time()


# ---------------------------------------------------------------------------
# Fake search / write / dialogue / queue (high-level ports on top of the store)
# ---------------------------------------------------------------------------
class FakeSearchPort:
    def __init__(self, store: FakeDocumentStore, vector: FakeVectorIndex) -> None:
        self._store = store
        self._vector = vector

    async def search(self, ctx: RequestContext, spec):

        if not isinstance(spec, SearchSpec):
            raise InvalidRequestError("spec must be SearchSpec")
        if not (1 <= spec.k <= 100):
            raise InvalidRequestError("k out of range 1..100")
        if not spec.query.strip():
            raise InvalidRequestError("empty query")
        readable = ctx.resolve_read_spaces(spec.space_ids)
        hits: list[MemoryHit] = []
        route_stats = {"bm25": 0, "vector": 0, "graph": 0, "hybrid": 0}
        from livingmemory.ports import DocumentQuery

        rows = await self._store.list(
            DocumentQuery(space_ids=readable, statuses=("active",))
        )
        for row in rows:
            if spec.query.lower() in row.text.lower():
                hits.append(
                    MemoryHit(
                        memory_id=row.memory_id,
                        text=row.text,
                        score=1.0,
                        space_id=row.space_id,
                        created_at=row.created_at,
                        importance=row.importance,
                        route="bm25",
                        doc_id=row.doc_id,
                        metadata=dict(row.metadata),
                    )
                )
                route_stats["bm25"] += 1
        hits = [h for h in hits if h.memory_id not in spec.exclude_ids]
        if self._vector.enabled:
            vector_status = "enabled"
        else:
            vector_status = "disabled"
        return SearchResult(
            hits=tuple(hits[: spec.k]),
            route_stats=route_stats,
            degraded=not self._vector.enabled,
            vector_status=vector_status,
        )

    async def get(
        self,
        ctx: RequestContext,
        memory_id: int,
        *,
        include_source=False,
        include_atoms=False,
    ):

        readable = ctx.identity.readable_space_ids
        row = await self._store.get(memory_id)
        if row is None or row.space_id not in readable or row.status != "active":
            raise NotFoundError("memory not found")
        return MemoryDetail(
            memory_id=row.memory_id,
            text=row.text,
            space_id=row.space_id,
            status=row.status,
            importance=row.importance,
            created_at=row.created_at,
            updated_at=row.updated_at,
            doc_id=row.doc_id,
            metadata=dict(row.metadata),
        )

    async def list(
        self,
        ctx: RequestContext,
        *,
        space_ids=None,
        limit: int = 20,
        cursor=None,
        statuses=("active",),
    ):

        if not (1 <= limit <= 100):
            raise InvalidRequestError("limit out of range 1..100")
        readable = ctx.resolve_read_spaces(space_ids)
        rows = await self._store.list(
            DocumentQuery(space_ids=readable, statuses=tuple(statuses))
        )
        rows.sort(key=lambda r: r.memory_id, reverse=True)
        start = int(cursor) if cursor else 0
        page = rows[start : start + limit]
        hits = tuple(
            MemoryHit(
                memory_id=r.memory_id,
                text=r.text,
                space_id=r.space_id,
                created_at=r.created_at,
                importance=r.importance,
            )
            for r in page
        )
        next_cursor = str(start + limit) if start + limit < len(rows) else None
        return MemoryPage(items=hits, next_cursor=next_cursor, total=len(rows))

    async def stats(self, ctx=None, *, space_ids=None):
        from livingmemory.ports import MemoryStats

        if ctx is None:
            spaces = tuple(space_ids) if space_ids is not None else None
        else:
            spaces = ctx.resolve_read_spaces(space_ids)
        if spaces is not None and len(spaces) == 0:
            return MemoryStats(vector_enabled=self._vector.enabled)
        total = await self._store.count(
            DocumentQuery(
                space_ids=spaces,
                statuses=("active", "archived", "superseded", "deleted"),
            )
        )
        active = await self._store.count(
            DocumentQuery(space_ids=spaces, statuses=("active",))
        )
        superseded = await self._store.count(
            DocumentQuery(space_ids=spaces, statuses=("superseded",))
        )
        archived = await self._store.count(
            DocumentQuery(space_ids=spaces, statuses=("archived",))
        )
        if spaces is None:
            vector_count = len(self._vector._vectors)
        else:
            allowed = set(
                await self._store.list_document_ids(
                    space_ids=spaces,
                    statuses=("active", "archived", "superseded", "deleted"),
                )
            )
            vector_count = len(set(self._vector._vectors) & allowed)
        return MemoryStats(
            documents_total=total,
            documents_active=active,
            documents_archived=archived,
            documents_superseded=superseded,
            atoms_total=await self._store.count_atoms(space_ids=spaces),
            vector_enabled=self._vector.enabled,
            vector_generation=self._generation_id(),
            vector_count=vector_count,
        )

    def _generation_id(self):
        return None


class FakeRecallPort:
    def __init__(self, search: FakeSearchPort) -> None:
        self._search = search

    async def recall(
        self,
        ctx: RequestContext,
        query: str,
        *,
        k: int = 5,
        space_ids=None,
        cursor=None,
        budget_tokens=None,
        track_access: bool = True,
    ):
        if not query or not query.strip():
            raise InvalidRequestError("empty query")
        if not (1 <= k <= 20):
            raise InvalidRequestError("k out of range 1..20")
        if budget_tokens is not None and budget_tokens <= 0:
            raise InvalidRequestError("budget_tokens must be positive")
        spec = _make_spec(query, k=k, space_ids=space_ids)
        result = await self._search.search(ctx, spec)
        if budget_tokens is not None:
            kept, used = [], 0
            for hit in result.hits:
                cost = max(1, len(hit.text) // 4)
                if used + cost > budget_tokens:
                    break
                kept.append(hit)
                used += cost
            result = replace(result, hits=tuple(kept))
        return result

    async def recent(
        self,
        ctx: RequestContext,
        *,
        limit: int = 10,
        space_ids=None,
        track_access=False,
    ):
        from livingmemory.ports import MemoryHit

        if not (1 <= limit <= 20):
            raise InvalidRequestError("limit out of range 1..20")
        readable = ctx.resolve_read_spaces(space_ids)
        rows = await self._search._store.list(
            DocumentQuery(space_ids=readable, statuses=("active",))
        )
        rows.sort(key=lambda r: (r.created_at or 0, r.memory_id), reverse=True)
        hits = tuple(
            MemoryHit(
                memory_id=r.memory_id,
                text=r.text,
                score=None,
                space_id=r.space_id,
                created_at=r.created_at,
                importance=r.importance,
            )
            for r in rows[:limit]
        )
        disabled = not self._search._vector.enabled
        return SearchResult(
            hits=hits,
            degraded=disabled,
            vector_status="disabled" if disabled else "enabled",
        )


def _make_spec(query, *, k, space_ids):

    return SearchSpec(query=query, k=k, space_ids=space_ids, routes=("hybrid",))


class FakeWritePort:
    def __init__(self, store: FakeDocumentStore, vector: FakeVectorIndex) -> None:
        self._store = store
        self._vector = vector
        self._idempotency: dict[str, tuple[tuple, WriteResult]] = {}
        self._doc_seq = 0

    async def write(
        self, ctx: RequestContext, atom: MemoryWrite, *, idempotency_key=None, tx=None
    ):
        if not atom.text or not atom.text.strip():
            raise InvalidRequestError("empty text")
        if atom.importance is not None and not (0 <= atom.importance <= 1):
            raise InvalidRequestError("importance outside [0, 1]")
        if (
            atom.valid_from is not None
            and atom.valid_to is not None
            and atom.valid_to < atom.valid_from
        ):
            raise InvalidRequestError("valid_to < valid_from")
        key = idempotency_key or ctx.idempotency_key
        space_id = ctx.resolve_write_space(atom.space_id)
        fingerprint = (space_id, atom.text, atom.importance)
        if key is not None and key in self._idempotency:
            old_fp, old_result = self._idempotency[key]
            if old_fp != fingerprint:
                raise IdempotencyConflictError("same key, different payload")
            return replace(old_result, idempotent_replay=True)
        now = _now()
        self._doc_seq += 1
        doc_id = f"fake-{self._doc_seq:08d}"
        dedup_hit = None
        if atom.dedup:
            from livingmemory.ports import DocumentQuery

            existing = await self._store.list(
                DocumentQuery(space_ids=(space_id,), statuses=("active",))
            )
            for row in existing:
                if row.text.strip() == atom.text.strip():
                    dedup_hit = row
                    break
        if dedup_hit is not None:
            result = WriteResult(
                memory_id=dedup_hit.memory_id,
                doc_id=dedup_hit.doc_id,
                action="duplicate",
            )
        else:
            doc = MemoryDoc(
                doc_id=doc_id,
                text=atom.text,
                created_at=now,
                updated_at=now,
                space_id=space_id,
                persona_id=atom.persona_id,
                session_id=atom.session_id,
                importance=atom.importance if atom.importance is not None else 0.5,
                valid_from=atom.valid_from
                if atom.valid_from is not None
                else (atom.observed_at or now),
                tx_from=now,
                origin=ctx.identity.agent_id and "agent",
                source_agent=ctx.identity.agent_id,
                metadata=dict(atom.metadata),
            )
            memory_id = await self._store.upsert(doc, tx=tx)
            vector_indexed = False
            if self._vector.enabled and atom.index_vector:
                vec = [min(1.0, len(atom.text) / 100.0)] * self._vector.dimension
                await self._vector.add([memory_id], [vec])
                vector_indexed = True
            result = WriteResult(
                memory_id=memory_id,
                doc_id=doc_id,
                action="created",
                vector_indexed=vector_indexed,
                atoms_written=len(atom.atoms),
            )
        if key is not None:
            self._idempotency[key] = (fingerprint, result)
        return result

    async def update(
        self, ctx: RequestContext, memory_id: int, patch: MemoryPatch, *, tx=None
    ):
        from livingmemory.ports import WriteResult as WR

        row = await self._store.get(memory_id)
        if row is None or row.space_id not in ctx.identity.writable_space_ids:
            raise NotFoundError("memory not found")
        if row.status in ("superseded", "deleted") and patch.reindex:
            raise ConflictError("cannot update a retired row")
        if patch.importance is not None and not (0 <= patch.importance <= 1):
            raise InvalidRequestError("importance outside [0, 1]")
        fields = {}
        if patch.text is not None:
            fields["text"] = patch.text
        if patch.importance is not None:
            fields["importance"] = patch.importance
        if patch.status is not None:
            fields["status"] = patch.status
        await self._store.update_fields(memory_id, fields, tx=tx)
        return WR(memory_id=memory_id, doc_id=row.doc_id, action="updated")

    async def supersede(
        self,
        ctx: RequestContext,
        old_memory_id: int,
        *,
        by_memory_id: int,
        reason=None,
        tx=None,
    ) -> None:
        old = await self._store.get(old_memory_id)
        new = await self._store.get(by_memory_id)
        writable = ctx.identity.writable_space_ids
        if (
            old is None
            or new is None
            or old.space_id not in writable
            or new.space_id not in writable
        ):
            raise NotFoundError("memory not found")
        now = _now()
        await self._store.update_fields(old_memory_id, {"status": "superseded"}, tx=tx)
        row = await self._store.get(old_memory_id)
        self._store._rows[old_memory_id] = replace(
            row,
            superseded_by=by_memory_id,
            superseded_at=now,
            tx_to=now,
            valid_to=row.valid_to if row.valid_to is not None else now,
        )

    async def archive(
        self, ctx: RequestContext, memory_ids, *, reason=None, tx=None
    ) -> int:
        writable = ctx.identity.writable_space_ids
        n = 0
        for mid in memory_ids:
            row = await self._store.get(mid)
            if row is not None and row.space_id in writable:
                await self._store.update_fields(mid, {"status": "archived"}, tx=tx)
                n += 1
        return n

    async def forget(
        self, ctx: RequestContext, memory_ids, *, reason=None, tx=None
    ) -> int:
        writable = ctx.identity.writable_space_ids
        n = 0
        for mid in memory_ids:
            row = await self._store.get(mid)
            if row is not None and row.space_id in writable:
                await self._store.update_fields(mid, {"status": "deleted"}, tx=tx)
                self._store._rows[mid] = replace(self._store._rows[mid], tx_to=_now())
                if self._vector.enabled:
                    await self._vector.remove([mid])
                n += 1
        return n


class FakeDialoguePort:
    def __init__(self, store: FakeDocumentStore, queue=None) -> None:
        self._store = store
        self._queue = queue
        self._sessions: dict[str, SessionInfo] = {}
        self._messages: dict[str, list[StoredMessage]] = {}
        self._seen_ids: set[tuple[str, str]] = set()

    async def append(
        self,
        ctx: RequestContext,
        session: SessionRef,
        messages,
        *,
        idempotency_key=None,
        enqueue_reflection=True,
    ):

        if not messages:
            raise InvalidRequestError("empty message list")
        space_id = ctx.resolve_write_space(session.space_id or None)
        info = self._sessions.get(session.session_id)
        if info is None:
            info = SessionInfo(
                session_id=session.session_id,
                platform=session.platform,
                space_id=space_id,
                message_count=0,
                created_at=_now(),
            )
            self._sessions[session.session_id] = info
        appended, skipped = 0, 0
        ids: list[int] = []
        for msg in messages:
            if msg.role not in ("user", "assistant", "system"):
                raise InvalidRequestError(f"unknown role {msg.role!r}")
            if (
                msg.message_id
                and (session.session_id, msg.message_id) in self._seen_ids
            ):
                skipped += 1
                continue
            if msg.message_id:
                self._seen_ids.add((session.session_id, msg.message_id))
            stored = self._messages.setdefault(session.session_id, [])
            record = StoredMessage(
                id=len(stored) + 1,
                session_id=session.session_id,
                role=msg.role,
                content=msg.content,
                sender_id=msg.sender_id,
                sender_name=msg.sender_name,
                timestamp=msg.timestamp,
                message_index=len(stored),
                message_id=msg.message_id,
                metadata=dict(msg.metadata),
            )
            stored.append(record)
            ids.append(record.id)
            appended += 1
        self._sessions[session.session_id] = replace(
            info, message_count=info.message_count + appended, last_activity_at=_now()
        )
        reflection_task_id = None
        reflection_enqueued = False
        if (
            enqueue_reflection
            and appended
            and self._queue is not None
            and len(self._messages[session.session_id]) >= 10
        ):
            enq = await self._queue.enqueue(
                ReflectionTaskDraft(
                    session_id=session.session_id,
                    space_id=space_id,
                    window_start_index=0,
                    window_end_index=len(self._messages[session.session_id]) - 1,
                    window_end_message_id=len(self._messages[session.session_id]),
                )
            )
            reflection_task_id = enq.task_id
            reflection_enqueued = enq.created
        return IngestResult(
            session_id=session.session_id,
            space_id=space_id,
            appended=appended,
            skipped_duplicates=skipped,
            message_ids=tuple(ids),
            total_messages=len(self._messages.get(session.session_id, [])),
            reflection_task_id=reflection_task_id,
            reflection_enqueued=reflection_enqueued,
        )

    async def ensure_session(self, ctx: RequestContext, session: SessionRef):
        ctx.check_write(session.space_id or ctx.identity.default_space_id)
        info = self._sessions.get(session.session_id)
        if info is None:
            info = SessionInfo(
                session_id=session.session_id,
                platform=session.platform,
                space_id=session.space_id,
                message_count=0,
                created_at=_now(),
            )
            self._sessions[session.session_id] = info
        return info

    async def get_session(self, ctx: RequestContext, session_id: str):
        info = self._sessions.get(session_id)
        if info is None or info.space_id not in ctx.identity.readable_space_ids:
            raise NotFoundError("session not found")
        return info

    async def get_messages(
        self, ctx: RequestContext, session_id: str, *, after_index=None, limit: int = 50
    ):
        if not (1 <= limit <= 500):
            raise InvalidRequestError("limit out of range 1..500")
        info = self._sessions.get(session_id)
        if info is None or info.space_id not in ctx.identity.readable_space_ids:
            raise NotFoundError("session not found")
        stored = self._messages.get(session_id, [])
        if after_index is not None:
            stored = [m for m in stored if (m.message_index or 0) > after_index]
        return tuple(stored[:limit])


class FakeReflectionQueue:
    def __init__(self, *, clock=None) -> None:
        self._clock = clock or _now
        self._tasks: dict[str, ReflectionTask] = {}
        self._seq = 0

    async def enqueue(self, draft: ReflectionTaskDraft):
        from livingmemory.ports import EnqueueResult

        key = f"{draft.session_id}:{draft.window_end_message_id}"
        for task in self._tasks.values():
            if task.idempotency_key == key:
                return EnqueueResult(
                    task_id=task.task_id, created=False, state=task.state
                )
        self._seq += 1
        task = ReflectionTask(
            task_id=f"t-{self._seq}",
            session_id=draft.session_id,
            space_id=draft.space_id,
            window_start_index=draft.window_start_index,
            window_end_index=draft.window_end_index,
            window_end_message_id=draft.window_end_message_id,
            state="pending",
            idempotency_key=key,
            max_attempts=draft.max_attempts,
            created_at=self._clock(),
            updated_at=self._clock(),
            payload=dict(draft.payload),
        )
        self._tasks[task.task_id] = task
        return EnqueueResult(task_id=task.task_id, created=True, state=task.state)

    async def claim(self, worker_id: str, *, lease_seconds: int = 60, limit: int = 1):
        if lease_seconds <= 0:
            raise InvalidRequestError("lease_seconds must be positive")
        now = self._clock()
        due = sorted(
            (
                t
                for t in self._tasks.values()
                if t.state == "pending"
                and (t.not_before is None or t.not_before <= now)
            ),
            key=lambda t: t.created_at,
        )
        claimed = []
        for task in due[:limit]:
            self._tasks[task.task_id] = replace(
                task,
                state="claimed",
                lease_owner=worker_id,
                lease_expires_at=now + lease_seconds,
                attempts=task.attempts + 1,
                updated_at=now,
            )
            claimed.append(self._tasks[task.task_id])
        return tuple(claimed)

    async def heartbeat(
        self, task_id: str, worker_id: str, *, lease_seconds: int = 60
    ) -> bool:
        task = self._tasks.get(task_id)
        now = self._clock()
        if (
            task is None
            or task.lease_owner != worker_id
            or (task.lease_expires_at or 0) < now
        ):
            return False
        self._tasks[task_id] = replace(
            task, lease_expires_at=now + lease_seconds, updated_at=now
        )
        return True

    async def complete(
        self, task_id: str, worker_id: str, result: ReflectionResult
    ) -> None:
        task = self._tasks.get(task_id)
        if task is None:
            raise NotFoundError("task not found")
        current = self._tasks[task_id]
        if current.state == "done":
            return
        if current.lease_owner != worker_id:
            raise ConflictError("lease lost")
        self._tasks[task_id] = replace(current, state="done", updated_at=self._clock())

    async def fail(
        self,
        task_id: str,
        worker_id: str,
        error: str,
        *,
        retry_after: float = 0.0,
        permanent: bool = False,
    ) -> None:
        task = self._tasks.get(task_id)
        if task is None:
            raise NotFoundError("task not found")
        current = task
        if current.lease_owner != worker_id:
            raise ConflictError("lease lost")
        now = self._clock()
        attempts = current.attempts
        if permanent or attempts >= current.max_attempts:
            state = "dead"
        else:
            state = "pending"
        self._tasks[task_id] = replace(
            current,
            state=state,
            lease_owner=None,
            lease_expires_at=None,
            not_before=now + retry_after if state == "pending" else None,
            last_error=error,
            updated_at=now,
        )

    async def requeue_expired(self, *, now=None) -> int:
        now = now if now is not None else self._clock()
        n = 0
        for tid, task in self._tasks.items():
            if (
                task.state in ("claimed", "running")
                and (task.lease_expires_at or 0) < now
            ):
                self._tasks[tid] = replace(
                    task,
                    state="pending",
                    lease_owner=None,
                    lease_expires_at=None,
                    updated_at=now,
                )
                n += 1
        return n

    async def get(self, task_id: str):
        return self._tasks.get(task_id)

    async def stats(self):
        from livingmemory.ports import QueueStats

        counts = {
            "pending": 0,
            "claimed": 0,
            "running": 0,
            "done": 0,
            "failed": 0,
            "dead": 0,
        }
        for task in self._tasks.values():
            counts[task.state] = counts.get(task.state, 0) + 1
        return QueueStats(**counts)


class FakeStack:
    """Bundle one of each fake port, pre-wired, with a ready-to-use agent context."""

    def __init__(self, *, vector_enabled: bool = True) -> None:
        self.store = FakeDocumentStore()
        self.vector = FakeVectorIndex(enabled=vector_enabled)
        self.identity = FakeIdentityResolver()
        self.queue = FakeReflectionQueue()
        self.search = FakeSearchPort(self.store, self.vector)
        self.recall = FakeRecallPort(self.search)
        self.write = FakeWritePort(self.store, self.vector)
        self.dialogue = FakeDialoguePort(self.store, self.queue)

    async def __aenter__(self):
        await self.store.initialize()
        await self.vector.initialize()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.vector.close()
        await self.store.close()


def make_identity(
    agent_id: str = "agent-1", *, spaces=(("shared:main", True, True),)
) -> AgentIdentity:
    grants = tuple(
        SpaceGrant(space_id=s, can_read=r, can_write=w) for s, r, w in spaces
    )
    return AgentIdentity(
        agent_id=agent_id,
        token_id=f"token-{agent_id}",
        grants=grants,
        default_space_id=spaces[0][0],
    )


def make_ctx(identity=None, request_id: str = "req-1") -> RequestContext:
    return RequestContext(identity=identity or make_identity(), request_id=request_id)
