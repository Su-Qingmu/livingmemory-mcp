"""WritePort implementation - upstream ``core/managers/memory_engine_crud.py``.

Port (W2a, ADR-025 §5).  Upstream seams replaced:

* the host index writer (documents + BM25 + FAISS in one object) -> the frozen
  ``DocumentStore`` port, which keeps the document row and its FTS row in
  one transaction;
* the host FAISS store -> the frozen ``VectorIndex`` port (optional);
* ``from astrbot.api import logger`` -> ``livingmemory.logging.logger``.

Algorithm fidelity notes:

* the metadata JSON keeps the upstream key set produced by
  ``_build_memory_metadata`` (session_id / persona_id / importance /
  create_time / last_access_time / status), so the upstream hybrid weighting
  reads exactly the same values;
* upstream duplicate detection is vector based (``find_similar_memory``).
  Without an embedding provider there is no candidate and upstream writes the
  memory as new - this port does the same and never fabricates a similarity
  score;
* upstream writes atoms / graph entries / source records only when the
  matching store is enabled.  W2a has no atom or graph store yet, so those
  parts are skipped exactly like upstream skips them when the store is None.

Failure semantics (independent-review fix, ADR-027 revision):
* input type errors (metadata shape, lone surrogates, non-JSON values)
  raise InvalidRequestError before any transaction opens;
* graph extraction runs OUTSIDE the write transaction (placeholder id,
  rebound on insert), so a long text does not hold the write lock while
  extracting; an extraction failure degrades to a document-only write
  with ``graph_degraded`` marked in metadata + WriteResult, matching
  upstream's "document still lands" availability;
* forget is one transaction and re-calling it on a deleted row still
  cleans residual atoms/graph/source, so a failed cleanup is retryable
  instead of leaving the full-text summary behind forever.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from livingmemory.engine.conflict import find_superseded, has_change_marker
from livingmemory.engine.due import extract_due
from livingmemory.logging import logger
from livingmemory.models.memory_atom import AtomType, MemoryAtom
from livingmemory.ports.context import RequestContext, TxHandle
from livingmemory.ports.errors import (
    ConflictError,
    IdempotencyConflictError,
    InvalidRequestError,
    NotFoundError,
)
from livingmemory.ports.types import (
    DocumentQuery,
    MemoryDoc,
    MemoryPatch,
    MemoryWrite,
    WriteResult,
)

_IDEMPOTENCY_META_KEY = "_idempotency_fingerprint"

_GRAPH_METADATA_STR_LISTS = ("topics", "key_facts", "participants")


def _invalid(message: str) -> InvalidRequestError:
    return InvalidRequestError(message)


def _check_encodable(value: Any, label: str) -> None:
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise _invalid(f"{label} contains unencodable characters") from exc
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_encodable(key, label)
            _check_encodable(item, label)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_encodable(item, label)


def _check_json_value(value: Any, label: str) -> None:
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise _invalid(f"{label} must be JSON-serialisable") from exc
    _check_encodable(value, label)


def _check_str_list(value: Any, label: str) -> None:
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise _invalid(f"{label} must be a list of strings")
    for item in value:
        if not isinstance(item, str):
            raise _invalid(f"{label} must be a list of strings")


def _check_graph_metadata(metadata: dict[str, Any]) -> None:
    """Type-check the metadata keys graph extraction consumes.

    Without this, a wrong-typed value (e.g. ``topics: 123``) exploded
    inside extraction as TypeError/AttributeError and surfaced as a 500
    instead of the 400 it is.
    """
    for key in _GRAPH_METADATA_STR_LISTS:
        if key in metadata and metadata[key] is not None:
            _check_str_list(metadata[key], f"metadata.{key}")
    if "canonical_summary" in metadata and metadata["canonical_summary"] is not None:
        if not isinstance(metadata["canonical_summary"], str):
            raise _invalid("metadata.canonical_summary must be a string")
    identities = metadata.get("participant_identities")
    if identities is not None:
        if not isinstance(identities, (list, tuple)):
            raise _invalid("metadata.participant_identities must be a list")
        for item in identities:
            if not isinstance(item, dict):
                raise _invalid("metadata.participant_identities items must be dicts")
            if item.get("aliases") is not None:
                _check_str_list(
                    item["aliases"], "metadata.participant_identities.aliases"
                )
    for key in ("session_id", "persona_id"):
        if metadata.get(key) is not None and not isinstance(metadata[key], str):
            raise _invalid(f"metadata.{key} must be a string or None")
    if metadata.get("importance") is not None:
        _as_float(metadata["importance"], "metadata.importance")


def _as_float(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise _invalid(f"{label} must be a number")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise _invalid(f"{label} must be a number") from exc
    if result != result or result in (float("inf"), float("-inf")):
        raise _invalid(f"{label} must be a finite number")
    return result


def _validate_metadata(metadata: Any, label: str = "metadata") -> dict[str, Any]:
    if metadata is None:
        return {}
    if not isinstance(metadata, dict):
        raise _invalid(f"{label} must be a dict")
    for key in metadata:
        if not isinstance(key, str):
            raise _invalid(f"{label} keys must be strings")
    _check_json_value(metadata, label)
    _check_graph_metadata(metadata)
    return metadata


class MemoryWriter:
    """WritePort implementation over the frozen DocumentStore / VectorIndex ports."""

    def __init__(
        self,
        store: Any,
        vector_index: Any = None,
        config: dict[str, Any] | None = None,
        graph_extractor: Any = None,
        graph_vector_retriever: Any = None,
    ) -> None:
        self.store = store
        self.vector_index = vector_index
        self.config = config or {}
        # W2b2: the graph extractor turns one memory into graph artifacts.
        # None disables the graph write, exactly like upstream skips the
        # graph store when it is not configured.
        self.graph_extractor = graph_extractor
        # W2c: the graph vector half.  None (or a disabled retriever) leaves
        # graph_entries.vector_doc_id NULL - the BM25-only degradation.
        self.graph_vector_retriever = graph_vector_retriever

    # -- helpers ------------------------------------------------------------
    @staticmethod
    def _fingerprint(atom: MemoryWrite, space_id: str) -> str:
        payload = {
            "text": atom.text,
            "space_id": space_id,
            "session_id": atom.session_id,
            "persona_id": atom.persona_id,
            "importance": atom.importance,
            "visibility": atom.visibility,
            "metadata": atom.metadata,
        }
        blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def _metadata(self, atom: MemoryWrite, *, now: float) -> dict[str, Any]:
        """Upstream-compatible metadata JSON (see _build_memory_metadata)."""
        metadata: dict[str, Any] = {
            "session_id": atom.session_id,
            "persona_id": atom.persona_id,
            "importance": 0.5 if atom.importance is None else float(atom.importance),
            "create_time": now,
            "last_access_time": now,
            "status": "active",
            "visibility": atom.visibility,
            "disclosed": True,
        }
        # 先合并外部 metadata，再确保时间字段不被覆盖
        if atom.metadata:
            metadata.update(atom.metadata)
        metadata["importance"] = (
            0.5 if atom.importance is None else float(atom.importance)
        )
        metadata["create_time"] = now
        metadata["last_access_time"] = now
        metadata["status"] = "active"
        if atom.topics:
            metadata["topics"] = list(atom.topics)
        if atom.key_facts:
            metadata["key_facts"] = list(atom.key_facts)
        if atom.sentiment:
            metadata["sentiment"] = atom.sentiment
        if atom.source:
            metadata["source"] = atom.source
            metadata["has_source"] = True
            metadata["source_message_count"] = len(atom.source)
        if atom.atoms:
            metadata["atom_types"] = sorted(
                {
                    str(item.get("atom_type", "unknown"))
                    for item in atom.atoms
                    if isinstance(item, dict)
                }
            )
        return metadata

    def _annotate_due(
        self,
        metadata: dict[str, Any],
        text: str,
        observed_at: float | None,
        *,
        now: float,
        extra: tuple[str, ...] = (),
    ) -> None:
        """P1: deterministic commitment extraction into metadata.

        Caller-supplied ``lm_due`` wins.  Extraction failure never blocks
        the write (annotation is best-effort orchestration metadata).
        """
        if self.config.get("due_extraction", True) is False:
            return
        if isinstance(metadata.get("lm_due"), list):
            metadata["lm_due_scanned"] = True
            return
        try:
            entries = extract_due(
                text,
                observed_at=observed_at,
                now=now,
                extra_texts=extra,
                tz_offset_minutes=self.config.get("timezone_offset_minutes"),
            )
        except Exception:
            logger.warning("[Write] 到期约定抽取失败，已跳过", exc_info=True)
            return
        metadata["lm_due_scanned"] = True
        if entries:
            metadata["lm_due"] = entries

    async def _index_vector(self, memory_id: int, text: str, *, enabled: bool) -> bool:
        """Index one memory in the vector index after the document commit."""
        if not enabled or self.vector_index is None:
            return False
        try:
            if not getattr(self.vector_index, "enabled", False):
                return False
            await self.vector_index.add_texts([memory_id], [text])
            return True
        except Exception:
            # 向量写入失败不回滚已提交文档，交由 reconcile 修复
            logger.warning(f"[Write] 向量写入失败 memory_id={memory_id}", exc_info=True)
            return False

    # -- WritePort ----------------------------------------------------------
    async def write(
        self,
        ctx: RequestContext,
        atom: MemoryWrite,
        *,
        idempotency_key: str | None = None,
        tx: TxHandle | None = None,
    ) -> WriteResult:
        """Create one memory.

        The write set is documents row + FTS row + atoms + graph artifacts
        + source record; all of it lands in ONE transaction (W2b1/ADR-026,
        W2b2/ADR-027 - the frozen contract section 5 lists graph in the
        atomic set).
        """
        if not isinstance(atom.text, str) or not atom.text.strip():
            raise InvalidRequestError("memory text must be a non-empty string")
        _check_encodable(atom.text, "memory text")
        _validate_metadata(atom.metadata)
        _check_str_list(atom.topics, "topics")
        _check_str_list(atom.key_facts, "key_facts")
        for label, value in (
            ("session_id", atom.session_id),
            ("persona_id", atom.persona_id),
            ("sentiment", atom.sentiment),
        ):
            if value is not None and not isinstance(value, str):
                raise InvalidRequestError(f"{label} must be a string or None")
        if atom.source is not None:
            if not isinstance(atom.source, dict):
                raise InvalidRequestError("source must be a dict or None")
            _check_json_value(atom.source, "source")
        self._validate_atoms(atom)
        space_id = ctx.resolve_write_space(atom.space_id)
        importance = (
            0.5 if atom.importance is None else _as_float(atom.importance, "importance")
        )
        if not 0.0 <= importance <= 1.0:
            raise InvalidRequestError("importance must be within [0, 1]")
        if atom.confidence is not None and not (
            0.0 <= _as_float(atom.confidence, "confidence") <= 1.0
        ):
            raise InvalidRequestError("confidence must be within [0, 1]")
        if (
            atom.valid_from is not None
            and atom.valid_to is not None
            and atom.valid_to < atom.valid_from
        ):
            raise InvalidRequestError("valid_to must not be earlier than valid_from")

        key = idempotency_key or ctx.idempotency_key
        if key is not None:
            _check_encodable(str(key), "idempotency key")
        fingerprint = self._fingerprint(atom, space_id)
        now = time.time()

        if key:
            # 幂等键映射到确定性的 doc_id：重放命中同一行，同键异载荷可判定冲突。
            doc_id = "idem-" + hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:32]
            existing = await self.store.get_by_doc_id(doc_id, tx=tx)
            if existing is not None:
                stored = (existing.metadata or {}).get(_IDEMPOTENCY_META_KEY)
                if stored != fingerprint:
                    raise IdempotencyConflictError(
                        "idempotency key was reused with a different payload"
                    )
                return WriteResult(
                    memory_id=int(existing.memory_id),
                    doc_id=existing.doc_id,
                    action="created",
                    vector_indexed=False,
                    idempotent_replay=True,
                )
        else:
            doc_id = uuid.uuid4().hex

        metadata = self._metadata(atom, now=now)
        self._annotate_due(metadata, atom.text, atom.observed_at, now=now,
                           extra=atom.key_facts)
        if key:
            metadata[_IDEMPOTENCY_META_KEY] = fingerprint
            metadata["_idempotency_key"] = str(key)
        # Extraction pre-check OUTSIDE the transaction: a failure here must
        # not reject the document (upstream availability) and a long text
        # must not hold the write lock while extracting.
        prepared = self._prepare_atoms_for(atom, metadata, space_id, importance)
        graph, graph_degraded = self._extract_graph(atom.text, metadata, atoms=prepared)
        if graph_degraded:
            metadata["graph_degraded"] = True

        doc = MemoryDoc(
            doc_id=doc_id,
            text=atom.text,
            created_at=now,
            updated_at=now,
            space_id=space_id,
            persona_id=atom.persona_id,
            session_id=atom.session_id,
            importance=importance,
            status="active",
            valid_from=atom.valid_from
            if atom.valid_from is not None
            else (atom.observed_at or now),
            valid_to=atom.valid_to,
            tx_from=now,
            tx_to=None,
            observed_at=atom.observed_at,
            # origin / source_agent 来自 ctx.identity，不接受客户端自报值
            origin="agent",
            source_agent=ctx.identity.agent_id,
            confidence=atom.confidence,
            metadata=metadata,
        )
        if tx is None:
            # One transaction for the whole write set: documents row + FTS row
            # + atoms + source record either all commit or all roll back
            # (ports-contract section 5).
            async with self.store.transaction() as handle:
                result, graph_entries, entry_ids = await self._write_set(
                    ctx, atom, doc, handle, prepared, graph, graph_degraded
                )
            vector_indexed = await self._index_vector(
                result.memory_id, doc.text, enabled=bool(atom.index_vector)
            )
            await self._index_graph_vector(graph_entries, entry_ids)
            superseded = await self._supersede_conflicts(
                ctx, atom, result.memory_id, space_id
            )
            return replace(
                result,
                vector_indexed=vector_indexed,
                superseded_ids=tuple(superseded),
            )
        # The caller owns the transaction: the vector step is skipped and the
        # caller must re-index afterwards (ports-contract section 5).
        result, _entries, _entry_ids = await self._write_set(
            ctx, atom, doc, tx, prepared, graph, graph_degraded
        )
        return result

    async def _supersede_conflicts(
        self,
        ctx: RequestContext,
        atom: MemoryWrite,
        new_memory_id: int,
        space_id: str,
    ) -> list[int]:
        """M4: explicit-change writes supersede conflicting older memories.

        Runs after the write commit (own transactions via supersede());
        failure never rolls back the new memory.  Candidate scan is
        bounded to the newest ``conflict_scan_limit`` active memories
        in the space - older conflicts stay for premise annotation.
        """
        if self.config.get("conflict_supersession", True) is False:
            return []
        if not has_change_marker(atom.text):
            return []
        try:
            limit = int(self.config.get("conflict_scan_limit", 200))
            candidates = await self.store.list(
                DocumentQuery(
                    space_ids=(space_id,), statuses=("active",), limit=limit
                )
            )
            targets = find_superseded(
                atom.text,
                dict(atom.metadata or {}),
                candidates,
                new_memory_id=new_memory_id,
                persona_id=atom.persona_id,
            )
            done: list[int] = []
            for old_id, reason in targets:
                await self.supersede(
                    ctx, old_id, by_memory_id=new_memory_id, reason=reason
                )
                done.append(old_id)
            if done:
                doc = await self.store.get(new_memory_id)
                if doc is not None:
                    metadata = dict(doc.metadata or {})
                    metadata["lm_supersedes"] = done
                    await self.store.update_fields(
                        new_memory_id, {"metadata": metadata}
                    )
            return done
        except Exception:
            logger.warning("[Write] 冲突取代失败，已跳过", exc_info=True)
            return []

    def _validate_atoms(self, atom: MemoryWrite) -> None:
        if isinstance(atom.atoms, (str, dict)) or not isinstance(
            atom.atoms, (list, tuple)
        ):
            raise InvalidRequestError("atoms must be a list of dicts")
        for item in atom.atoms:
            if not isinstance(item, dict):
                raise InvalidRequestError("atoms must be a list of dicts")
            _check_json_value(item, "atoms")
            if item.get("content") is not None and not isinstance(item["content"], str):
                raise InvalidRequestError("atom content must be a string")
            if item.get("entities") is not None:
                _check_str_list(item["entities"], "atom entities")
            for key in ("importance", "confidence"):
                if item.get(key) is not None:
                    _as_float(item[key], f"atom {key}")
            if item.get("metadata") is not None and not isinstance(
                item["metadata"], dict
            ):
                raise InvalidRequestError("atom metadata must be a dict")

    def _prepare_atoms_for(
        self,
        atom: MemoryWrite,
        metadata: dict[str, Any],
        space_id: str,
        importance: float,
    ) -> list[MemoryAtom]:
        doc = MemoryDoc(
            doc_id="",
            text=atom.text,
            created_at=0.0,
            updated_at=0.0,
            space_id=space_id,
            persona_id=atom.persona_id,
            session_id=atom.session_id,
            importance=importance,
            metadata=metadata,
        )
        return self._prepare_atoms(atom, doc)

    def _extract_graph(
        self,
        text: str,
        metadata: dict[str, Any],
        *,
        atoms: list[MemoryAtom] | None = None,
    ) -> tuple[Any, bool]:
        """Extract graph artifacts outside any transaction.

        Returns ``(graph, degraded)``.  Extraction failure degrades to a
        document-only write (graph=None, degraded=True) instead of
        rejecting the document; input type errors were already mapped to
        InvalidRequestError by validation before this point.
        """
        if self.graph_extractor is None:
            return None, False
        try:
            graph = self.graph_extractor.extract(0, text, metadata, atoms=atoms or None)
        except Exception as exc:
            logger.warning(
                f"[Write] 图谱抽取失败，降级为仅文档写入: {type(exc).__name__}: {exc}"
            )
            metadata["graph_error"] = type(exc).__name__
            return None, True
        return graph, False

    @staticmethod
    def _rebind_graph(graph: Any, memory_id: int, space_id: str | None) -> None:
        """Bind a placeholder-id extraction to the real memory id.

        Entry keys were hashed with the placeholder id; re-keying with
        ``sha1(old_key|memory_id)`` keeps them deterministic and unique
        per memory (the same derivation on update re-extraction yields
        the same keys).  The entry scope column carries the space_id
        (ADR-027).
        """
        for edge in graph.edges:
            edge.source_memory_id = memory_id
        for entry in graph.entries:
            entry.source_memory_id = memory_id
            entry.session_id = space_id
            if isinstance(entry.metadata, dict):
                entry.metadata["source_memory_id"] = memory_id
            entry.entry_key = hashlib.sha1(
                f"{entry.entry_key}|{memory_id}".encode()
            ).hexdigest()

    async def _index_graph_vector(
        self, graph_entries: list[Any], entry_ids: list[int]
    ) -> int | None:
        """Index the aggregated graph vector after commit (W2c, ADR-029).

        Mirrors the upstream manager: one aggregated vector per memory, its
        id persisted on the first graph entry only.  Failure never rolls
        back the committed document; the entry keeps a NULL vector_doc_id
        and the graph route runs its keyword leg for that memory.
        """
        retriever = self.graph_vector_retriever
        if retriever is None or not graph_entries or not entry_ids:
            return None
        if not getattr(retriever, "enabled", False):
            return None
        try:
            vector_doc_id = await retriever.add_memory_entries(
                [(entry.content, dict(entry.metadata)) for entry in graph_entries]
            )
            if vector_doc_id is None:
                return None
            await self.store.update_graph_entry_vector_doc_ids(
                {int(entry_ids[0]): int(vector_doc_id)}
            )
            return int(vector_doc_id)
        except Exception:
            logger.warning("[Write] 图向量写入失败", exc_info=True)
            return None

    async def _delete_graph_vectors(self, memory_ids: list[int]) -> None:
        """Best-effort graph-vector removal after commit (W2c, ADR-029).

        Graph vector ids equal source memory ids; stale vectors would be
        unreachable anyway (the scope pre-filter only admits live entries),
        so failure here never fails the committed write/forget.
        """
        if not memory_ids or self.graph_vector_retriever is None:
            return
        try:
            await self.graph_vector_retriever.delete_entries_batch(
                {memory_id: [memory_id] for memory_id in memory_ids}
            )
        except Exception:
            logger.warning("[Write] 图向量删除失败", exc_info=True)

    async def _write_set(
        self,
        ctx: RequestContext,
        atom: MemoryWrite,
        doc: MemoryDoc,
        tx: TxHandle,
        prepared: list[MemoryAtom],
        graph: Any,
        graph_degraded: bool,
    ) -> tuple[WriteResult, list[Any], list[int]]:
        """Write the document row, its FTS row, the atoms and the source record.

        ``graph`` was extracted outside the transaction (None when the
        extractor is disabled or extraction degraded).  Returns the result
        plus the graph entries and their row ids so the caller can index
        the graph vector after commit (W2c, ADR-029).
        """
        memory_id = await self.store.upsert(doc, tx=tx)
        atoms_written = 0
        if prepared:
            for item in prepared:
                item.parent_memory_id = memory_id
            written = await self.store.insert_atoms(memory_id, prepared, tx=tx)
            atoms_written = len(written)
        graph_entry_list: list[Any] = []
        entry_ids: list[int] = []
        if graph is not None:
            self._rebind_graph(graph, memory_id, doc.space_id)
            graph_entry_list = list(graph.entries)
            entry_ids = await self.store.store_graph_structure(
                graph.nodes, graph.edges, graph.entries, tx=tx
            )
        if atom.source:
            await self.store.upsert_memory_source(memory_id, [atom.source], tx=tx)
        result = WriteResult(
            memory_id=memory_id,
            doc_id=doc.doc_id,
            action="created",
            vector_indexed=False,
            atoms_written=atoms_written,
            graph_entries=len(entry_ids),
            graph_degraded=graph_degraded,
        )
        return result, graph_entry_list, entry_ids

    @staticmethod
    def _prepare_atoms(atom: MemoryWrite, doc: MemoryDoc) -> list[MemoryAtom]:
        """Build the atom objects of one write (upstream MemoryAtom shape).

        Upstream also derives atoms from the reflection payload
        (`summary_schema_version == "v2"`) via `classify_atoms`; the
        standalone service only writes the atoms the caller hands over
        (the frozen `MemoryWrite.atoms` DTO), so no extraction runs here.
        """
        prepared: list[MemoryAtom] = []
        for item in atom.atoms:
            data = dict(item)
            raw_type = str(data.get("atom_type", AtomType.UNKNOWN.value))
            try:
                atom_type = AtomType(raw_type)
            except ValueError:
                atom_type = AtomType.UNKNOWN
            prepared.append(
                MemoryAtom(
                    parent_memory_id=0,
                    atom_type=atom_type,
                    content=str(data.get("content", "")),
                    entities=list(data.get("entities", []) or []),
                    importance=float(data.get("importance", doc.importance)),
                    confidence=float(data.get("confidence", 0.7)),
                    event_time=data.get("event_time"),
                    session_id=data.get("session_id") or doc.session_id,
                    persona_id=data.get("persona_id") or doc.persona_id,
                    metadata=dict(data.get("metadata", {}) or {}),
                )
            )
        return prepared

    async def update(
        self,
        ctx: RequestContext,
        memory_id: int,
        patch: MemoryPatch,
        *,
        tx: TxHandle | None = None,
    ) -> WriteResult:
        """Partial update; text/metadata changes re-extract the graph.

        The storage layer rebuilds the FTS row when text changes.  Graph
        artifacts are deleted and re-extracted from the new text/metadata
        in the same transaction, so the graph never silently serves the
        old summary.  Extraction failure degrades like write(): the
        document update lands, the stale graph is dropped, and the
        degradation is marked in metadata + WriteResult.
        """
        doc = await self.store.get(memory_id, tx=tx)
        if doc is None:
            raise NotFoundError(f"memory {memory_id} not found")
        ctx.check_write(doc.space_id or "")
        if doc.status in ("superseded", "deleted") and not patch.reindex:
            raise ConflictError(
                f"memory {memory_id} is {doc.status}; pass reindex=True to modify it"
            )

        fields: dict[str, object] = {}
        if patch.text is not None:
            if not isinstance(patch.text, str) or not patch.text.strip():
                raise InvalidRequestError("text must be a non-empty string")
            _check_encodable(patch.text, "text")
            fields["text"] = patch.text
        if patch.importance is not None:
            if not 0.0 <= _as_float(patch.importance, "importance") <= 1.0:
                raise InvalidRequestError("importance must be within [0, 1]")
            fields["importance"] = _as_float(patch.importance, "importance")
        if patch.status is not None:
            fields["status"] = patch.status
        if patch.valid_from is not None:
            fields["valid_from"] = patch.valid_from
        if patch.valid_to is not None:
            fields["valid_to"] = patch.valid_to
        if patch.confidence is not None:
            if not 0.0 <= _as_float(patch.confidence, "confidence") <= 1.0:
                raise InvalidRequestError("confidence must be within [0, 1]")
            fields["confidence"] = _as_float(patch.confidence, "confidence")
        if patch.topics is not None:
            _check_str_list(patch.topics, "topics")
        if patch.key_facts is not None:
            _check_str_list(patch.key_facts, "key_facts")
        if patch.metadata is not None:
            _validate_metadata(patch.metadata, "patch metadata")

        metadata = dict(doc.metadata or {})
        metadata_changed = False
        if patch.metadata is not None:
            metadata.update(patch.metadata)
            metadata_changed = True
        if patch.topics is not None:
            metadata["topics"] = list(patch.topics)
            metadata_changed = True
        if patch.key_facts is not None:
            metadata["key_facts"] = list(patch.key_facts)
            metadata_changed = True
        if patch.status is not None:
            # metadata.status mirrors the physical column (C4 consistency).
            metadata["status"] = patch.status
            metadata_changed = True

        graph_relevant = (
            patch.text is not None
            or patch.topics is not None
            or patch.key_facts is not None
            or patch.metadata is not None
        )
        graph = None
        graph_degraded = False
        if graph_relevant and self.graph_extractor is not None:
            new_text = patch.text if patch.text is not None else doc.text
            # Validate the merged metadata extraction will consume.
            _validate_metadata(metadata)
            graph, graph_degraded = self._extract_graph(new_text, metadata)
            if graph_degraded:
                metadata["graph_degraded"] = True
            else:
                metadata.pop("graph_degraded", None)
                metadata.pop("graph_error", None)
            metadata_changed = True

        if patch.text is not None:
            metadata.pop("lm_due", None)
            metadata.pop("lm_due_scanned", None)
            self._annotate_due(
                metadata, patch.text, doc.observed_at, now=time.time()
            )
            metadata_changed = True
        if metadata_changed:
            metadata["importance"] = fields.get(
                "importance", metadata.get("importance", doc.importance)
            )
            metadata["create_time"] = metadata.get("create_time", doc.created_at)
            metadata["last_access_time"] = time.time()
            fields["metadata"] = metadata

        if not fields:
            return WriteResult(
                memory_id=memory_id,
                doc_id=doc.doc_id,
                action="updated",
            )

        async def _apply(
            handle: TxHandle,
        ) -> tuple[int, list[Any], list[int]]:
            await self.store.update_fields(memory_id, fields, tx=handle)
            if not graph_relevant or self.graph_extractor is None:
                return 0, [], []
            await self.store.delete_graph_for_memory(memory_id, tx=handle)
            if graph is None:
                return 0, [], []
            self._rebind_graph(graph, memory_id, doc.space_id)
            entry_ids = await self.store.store_graph_structure(
                graph.nodes, graph.edges, graph.entries, tx=handle
            )
            return len(entry_ids), list(graph.entries), entry_ids

        if tx is None:
            async with self.store.transaction() as handle:
                graph_entries, graph_entry_list, entry_ids = await _apply(handle)
            if graph_relevant and self.graph_extractor is not None:
                # Old entries (and their vector_doc_id) were replaced above:
                # re-index the aggregated graph vector, or drop the stale
                # one when extraction degraded / produced no entries.
                if graph_entry_list and entry_ids:
                    await self._index_graph_vector(graph_entry_list, entry_ids)
                else:
                    await self._delete_graph_vectors([memory_id])
        else:
            graph_entries, _entries, _entry_ids = await _apply(tx)
        vector_indexed = False
        if patch.text is not None and tx is None:
            vector_indexed = await self._index_vector(
                memory_id, patch.text, enabled=True
            )
        return WriteResult(
            memory_id=memory_id,
            doc_id=doc.doc_id,
            action="updated",
            vector_indexed=vector_indexed,
            graph_entries=graph_entries,
            graph_degraded=graph_degraded,
        )

    async def supersede(
        self,
        ctx: RequestContext,
        old_memory_id: int,
        *,
        by_memory_id: int,
        reason: str | None = None,
        tx: TxHandle | None = None,
    ) -> None:
        """Mark `old` replaced by `by`; the old row is kept."""
        old = await self.store.get(old_memory_id, tx=tx)
        new = await self.store.get(by_memory_id, tx=tx)
        if old is None or new is None:
            raise NotFoundError("memory not found")
        ctx.check_write(old.space_id or "")
        ctx.check_write(new.space_id or "")
        now = time.time()
        fields: dict[str, object] = {
            "status": "superseded",
            "superseded_by": by_memory_id,
            "superseded_at": now,
            "tx_to": now,
        }
        if old.valid_to is None:
            fields["valid_to"] = now
        await self.store.update_fields(old_memory_id, fields, tx=tx)
        logger.info(
            f"[Write] 记忆被取代 old={old_memory_id} new={by_memory_id} reason={reason}"
        )

    async def archive(
        self,
        ctx: RequestContext,
        memory_ids: Sequence[int],
        *,
        reason: str | None = None,
        tx: TxHandle | None = None,
    ) -> int:
        """Soft archive; returns the number of rows changed."""
        if tx is not None:
            return await self._archive(ctx, memory_ids, tx)
        async with self.store.transaction() as handle:
            return await self._archive(ctx, memory_ids, handle)

    async def _archive(
        self, ctx: RequestContext, memory_ids: Sequence[int], tx: TxHandle
    ) -> int:
        changed = 0
        for memory_id in memory_ids:
            doc = await self.store.get(memory_id, tx=tx)
            if doc is None or doc.status in ("archived", "deleted"):
                continue
            ctx.check_write(doc.space_id or "")
            await self.store.update_fields(memory_id, {"status": "archived"}, tx=tx)
            changed += 1
        return changed

    async def forget(
        self,
        ctx: RequestContext,
        memory_ids: Sequence[int],
        *,
        reason: str | None = None,
        tx: TxHandle | None = None,
    ) -> int:
        """Soft delete plus atoms/graph/source cleanup, in ONE transaction.

        Re-calling forget on an already-deleted row still cleans residual
        atoms/graph/source: if an earlier cleanup failed partway (or a
        legacy half-deleted row exists), the retry removes the residue
        instead of skipping it forever.  Returns the number of memories
        newly deleted or residually cleaned.
        """
        if tx is not None:
            # Caller owns the transaction: graph-vector removal is skipped,
            # matching write()'s caller-tx contract (caller re-indexes).
            changed, _forgotten = await self._forget(ctx, memory_ids, tx)
            return changed
        async with self.store.transaction() as handle:
            changed, forgotten = await self._forget(ctx, memory_ids, handle)
        await self._delete_graph_vectors(forgotten)
        return changed

    async def _forget(
        self, ctx: RequestContext, memory_ids: Sequence[int], tx: TxHandle
    ) -> tuple[int, list[int]]:
        changed = 0
        forgotten: list[int] = []
        for memory_id in memory_ids:
            doc = await self.store.get(memory_id, tx=tx)
            if doc is None:
                continue
            ctx.check_write(doc.space_id or "")
            newly_deleted = doc.status != "deleted"
            if newly_deleted:
                await self.store.delete(memory_id, hard=False, tx=tx)
            # upstream deletes the owned atoms together with the memory;
            # the graph artifacts and source record go with it too.  These
            # run even for an already-deleted row (retry cleanup).
            cleaned = await self.store.delete_atoms_by_parent(memory_id, tx=tx)
            cleaned += await self.store.delete_graph_for_memory(memory_id, tx=tx)
            cleaned += await self.store.delete_memory_source(memory_id, tx=tx)
            if newly_deleted or cleaned:
                changed += 1
                forgotten.append(int(memory_id))
        return changed, forgotten
