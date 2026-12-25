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
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from livingmemory.logging import logger
from livingmemory.models.memory_atom import AtomType, MemoryAtom
from livingmemory.ports.context import RequestContext, TxHandle
from livingmemory.ports.errors import (
    ConflictError,
    IdempotencyConflictError,
    InvalidRequestError,
    NotFoundError,
)
from livingmemory.ports.types import MemoryDoc, MemoryPatch, MemoryWrite, WriteResult

_IDEMPOTENCY_META_KEY = "_idempotency_fingerprint"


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
        space_id = ctx.resolve_write_space(atom.space_id)
        importance = 0.5 if atom.importance is None else float(atom.importance)
        if not 0.0 <= importance <= 1.0:
            raise InvalidRequestError("importance must be within [0, 1]")
        if (
            atom.valid_from is not None
            and atom.valid_to is not None
            and atom.valid_to < atom.valid_from
        ):
            raise InvalidRequestError("valid_to must not be earlier than valid_from")

        key = idempotency_key or ctx.idempotency_key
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
        if key:
            metadata[_IDEMPOTENCY_META_KEY] = fingerprint
            metadata["_idempotency_key"] = str(key)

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
                    ctx, atom, doc, handle
                )
            vector_indexed = await self._index_vector(
                result.memory_id, doc.text, enabled=bool(atom.index_vector)
            )
            await self._index_graph_vector(graph_entries, entry_ids)
            return replace(result, vector_indexed=vector_indexed)
        # The caller owns the transaction: the vector step is skipped and the
        # caller must re-index afterwards (ports-contract section 5).
        result, _entries, _entry_ids = await self._write_set(ctx, atom, doc, tx)
        return result

    async def _index_graph_vector(
        self, graph_entries: list[Any], entry_ids: list[int]
    ) -> int | None:
        """Index the aggregated graph vector after commit (W2c, ADR-028).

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

    async def _write_set(
        self,
        ctx: RequestContext,
        atom: MemoryWrite,
        doc: MemoryDoc,
        tx: TxHandle,
    ) -> tuple[WriteResult, list[Any], list[int]]:
        """Write the document row, its FTS row, the atoms and the source record.

        Returns the result plus the extracted graph entries and their row ids
        so the caller can index the graph vector after commit (W2c).
        """
        memory_id = await self.store.upsert(doc, tx=tx)
        atoms_written = 0
        prepared = self._prepare_atoms(atom, doc)
        if prepared:
            for item in prepared:
                item.parent_memory_id = memory_id
            written = await self.store.insert_atoms(memory_id, prepared, tx=tx)
            atoms_written = len(written)
        graph_entries: list[Any] = []
        entry_ids: list[int] = []
        if self.graph_extractor is not None:
            graph = self.graph_extractor.extract(
                memory_id, doc.text, doc.metadata, atoms=prepared
            )
            # The graph entry scope column carries the space_id (ADR-027).
            for entry in graph.entries:
                entry.session_id = doc.space_id
                entry.metadata.setdefault("source_memory_id", memory_id)
            graph_entries = list(graph.entries)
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
        )
        return result, graph_entries, entry_ids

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
        """Partial update; the storage layer rebuilds the FTS row when text changes."""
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
            fields["text"] = patch.text
        if patch.importance is not None:
            if not 0.0 <= float(patch.importance) <= 1.0:
                raise InvalidRequestError("importance must be within [0, 1]")
            fields["importance"] = float(patch.importance)
        if patch.status is not None:
            fields["status"] = patch.status
        if patch.valid_from is not None:
            fields["valid_from"] = patch.valid_from
        if patch.valid_to is not None:
            fields["valid_to"] = patch.valid_to
        if patch.confidence is not None:
            if not 0.0 <= float(patch.confidence) <= 1.0:
                raise InvalidRequestError("confidence must be within [0, 1]")
            fields["confidence"] = float(patch.confidence)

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

        await self.store.update_fields(memory_id, fields, tx=tx)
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
        changed = 0
        for memory_id in memory_ids:
            doc = await self.store.get(memory_id, tx=tx)
            if doc is None or doc.status == "archived":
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
        """Soft delete; the storage layer drops the FTS row."""
        changed = 0
        forgotten: list[int] = []
        for memory_id in memory_ids:
            doc = await self.store.get(memory_id, tx=tx)
            if doc is None or doc.status == "deleted":
                continue
            ctx.check_write(doc.space_id or "")
            await self.store.delete(memory_id, hard=False, tx=tx)
            # upstream deletes the owned atoms together with the memory
            await self.store.delete_atoms_by_parent(memory_id, tx=tx)
            # the graph artifacts of that memory go with it (W2b2)
            await self.store.delete_graph_for_memory(memory_id, tx=tx)
            await self.store.delete_memory_source(memory_id, tx=tx)
            forgotten.append(int(memory_id))
            changed += 1
        if tx is None and forgotten and self.graph_vector_retriever is not None:
            # Graph vector ids equal source memory ids (ADR-028); removal is
            # best-effort after commit, stale vectors are unreachable anyway
            # because the scope pre-filter only admits live entries.
            try:
                await self.graph_vector_retriever.delete_entries_batch(
                    {memory_id: [memory_id] for memory_id in forgotten}
                )
            except Exception:
                logger.warning("[Write] 图向量删除失败", exc_info=True)
        return changed
