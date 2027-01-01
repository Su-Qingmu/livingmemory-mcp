"""Graph-memory storage - upstream storage/graph_store*.py re-homed (W2b2).

Port of the upstream graph persistence surface (ADR-027).  The upstream
GraphStore was a class with three mixins (write / read / snapshot) opening its
own aiosqlite connection per call.  The standalone service keeps the same
method semantics but follows the repository storage convention established in
W2b1 (ADR-026): module level functions that take the DocumentStore
implementation, use its single writer connection / reader connection and
join the caller's transaction when a tx handle is supplied.

Host seams replaced
-------------------
* ``aiosqlite`` / ``open_connection`` -> the frozen DocumentStore port.  The
  engine layer must not touch SQLite (ADR-022 gate 2); all graph SQL stays
  in ``livingmemory/storage/**``.
* ``from astrbot.api import logger`` -> ``livingmemory.logging.logger``.
* ``core.memory_scope.memory_scope_sql`` -> :func:`_scope_clause` below.  The
  upstream helper had the same three shapes (no filter / equality / IN) and
  is reproduced verbatim in behaviour.
* ``core.memory_scope.adapter_sql`` -> dropped.  The standalone service has
  no adapter dimension, and upstream returns the constant predicate "1" when
  no adapter context is set (ADR-025 scope mapping).
* the upstream ``DOCUMENT_STATUS_EXPRESSION`` (a JSON expression over
  ``documents.metadata``) -> the frozen ``documents.status`` column.  Both
  select the same rows for rows written by this service.
* the upstream node FTS accelerators (the trigram ``graph_nodes`` FTS and the
  CJK bigram FTS) -> dropped.  Both upstream branches boil down to the same
  predicate (``canonical_value LIKE '%token%'``); the indexes are accelerators
  only, and the trigram one is capability-gated upstream (it already falls
  back to LIKE when the tokenizer is missing).  See ADR-027 section 4.
* the upstream ``RETURNING id`` upserts -> SELECT-then-INSERT/UPDATE, so the
  module does not depend on SQLite >= 3.35 RETURNING support.

Scope mapping (ADR-027 section 3): ``graph_entries.session_id`` carries the
standalone ``space_id``.  The upstream column held the unified message
origin, which was the upstream scope; ADR-025 maps that concept onto space.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from livingmemory.models.graph_models import GraphEdge, GraphEntry, GraphNode
from livingmemory.models.json_utils import safe_json_dict

# Upstream batch sizes (storage/graph_store.py).
_SQLITE_BATCH_SIZE = 500
_NODE_TOKEN_QUERY_BATCH_SIZE = 200

# Upstream expansion over-fetch (storage/graph_store_read.py): candidates are
# taken 3x over the limit and then re-ranked by the hub penalty, so low
# degree neighbours still reach the final cut.
_EXPANSION_OVERFETCH = 3


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_json(payload: dict[str, Any] | None) -> str:
    return json.dumps(payload or {}, ensure_ascii=False)


def _chunked(items: list[int], size: int) -> list[list[int]]:
    return [items[index : index + size] for index in range(0, len(items), size)]


@contextlib.asynccontextmanager
async def _write_scope(store: Any, tx: Any):
    """Writer connection for one write: own transaction (tx=None) or the
    caller's transaction (tx=<handle>), which is never committed here."""
    if tx is None:
        async with store._atomic_write() as conn:
            yield conn
    else:
        store._validate_tx(tx)
        yield store._writer


def _read_conn(store: Any, tx: Any) -> Any:
    """Reader connection, or the writer when the caller owns a transaction."""
    if tx is None:
        store._ensure_open()
        return store._reader
    store._validate_tx(tx)
    return store._writer


async def _insert(store: Any, conn: Any, sql: str, params: Sequence[Any]) -> int:
    """INSERT one row and return its rowid."""
    cursor = await store._execute(conn, sql, params)
    try:
        rowid = cursor.lastrowid
    finally:
        with contextlib.suppress(Exception):
            await cursor.close()
    return int(rowid or 0)


def _normalize_scopes(
    space_ids: Sequence[str] | str | None,
) -> list[str] | None:
    """Upstream ``normalize_memory_scopes``: strip, drop blanks, dedupe.

    A bare string is one scope (never iterated per character); an empty
    result means "no scope filter" (None), exactly like upstream.
    """
    if space_ids is None:
        return None
    if isinstance(space_ids, str):
        values = [space_ids.strip()] if space_ids.strip() else []
    else:
        values = [str(value).strip() for value in space_ids if value]
    unique = list(dict.fromkeys(value for value in values if value))
    return unique or None


def _scope_clause(
    column: str, space_ids: Sequence[str] | str | None
) -> tuple[str, list[Any]]:
    """Scope predicate for the graph entry scope column.

    Mirrors the upstream ``memory_scope_sql`` semantics exactly (including
    its normalize step): no scope filter produces no predicate, one scope
    produces equality, several scopes produce an IN list.
    """
    values = _normalize_scopes(space_ids)
    if not values:
        return "", []
    if column.endswith("session_id"):
        # ADR-030 (Issue #4): legacy graph entries migrated from AstrBot
        # carry the upstream UMO in session_id.  The alias space
        # "legacy:<umo>" addresses them without rewriting history; it
        # never matches a real space_id, so legacy data stays isolated
        # from new spaces unless explicitly requested by alias.
        values = [
            value[len("legacy:") :] if value.startswith("legacy:") else value
            for value in values
        ]
    if len(values) == 1:
        return f"{column} = ?", values
    placeholders = ",".join("?" for _ in values)
    return f"{column} IN ({placeholders})", values


def _normalize_statuses(statuses: Sequence[str] | None) -> tuple[str, ...]:
    """Visible document statuses; the archive口径 shared by every route.

    Default is ``("active",)`` (archived/superseded/deleted excluded);
    ``include_superseded`` widens it to ``("active", "superseded")`` in the
    engine and that same tuple reaches the BM25, vector and graph routes.
    """
    if not statuses:
        return ("active",)
    values = tuple(dict.fromkeys(str(value) for value in statuses if str(value)))
    return values or ("active",)


def _status_exclusion(
    column: str, statuses: Sequence[str] | None
) -> tuple[str, list[Any]]:
    """Exclude rows whose source document status is not visible.

    Rows without a source document are retained (the NOT IN sub-select only
    matches existing documents), exactly like upstream.
    """
    visible = _normalize_statuses(statuses)
    placeholders = ",".join("?" for _ in visible)
    clause = (
        f"{column} NOT IN (SELECT id FROM documents "
        f"WHERE status NOT IN ({placeholders}))"
    )
    return clause, list(visible)


async def _documents_table_exists(store: Any, conn: Any) -> bool:
    """Whether the shared database carries the documents table."""
    row = await store._fetchone(
        conn,
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'documents' LIMIT 1",
        (),
    )
    return row is not None


async def _archived_memory_exclusion(
    store: Any,
    conn: Any,
    column: str,
    statuses: Sequence[str] | None = ("active",),
) -> tuple[str, list[Any]] | None:
    """Exclude entries whose source memory status is not visible."""
    if not await _documents_table_exists(store, conn):
        return None
    return _status_exclusion(column, statuses)


def _node_visibility_filter(
    *,
    space_ids: Sequence[str] | str | None,
    persona_id: str | None,
    statuses: Sequence[str] | None,
    has_documents: bool,
) -> tuple[str, list[Any]]:
    """Structural visibility for node matching (cross-space fix).

    A node is visible when at least one linked entry is in scope (space /
    persona) and points at a visible-status memory -- so a node shared by
    an archived and an active memory stays reachable through the active
    one.  A node with no linked entries at all (legacy orphan) is kept
    only when no scope/persona filter is set, since its scope is unknown.
    """
    scope_clause, params = _scope_clause("ge.session_id", space_ids)
    conditions: list[str] = []
    if scope_clause:
        conditions.append(scope_clause)
    if persona_id is not None:
        conditions.append("ge.persona_id = ?")
        params.append(persona_id)
    if has_documents:
        status_clause, status_params = _status_exclusion(
            "ge.source_memory_id", statuses
        )
        conditions.append(status_clause)
        params.extend(status_params)
    where = f" AND {' AND '.join(conditions)}" if conditions else ""
    orphan = ""
    if not scope_clause and persona_id is None:
        orphan = """
        OR NOT EXISTS (
            SELECT 1 FROM graph_entry_nodes gen2
            WHERE gen2.node_id = graph_nodes.id
        )"""
    sql = f"""
    AND (EXISTS (
        SELECT 1 FROM graph_entry_nodes gen
        JOIN graph_entries ge ON ge.id = gen.entry_id
        WHERE gen.node_id = graph_nodes.id{where}
    ){orphan})
    """
    return sql, params


def _edge_visibility_filter(
    alias: str,
    *,
    space_ids: Sequence[str] | str | None,
    persona_id: str | None,
    statuses: Sequence[str] | None,
    has_documents: bool,
) -> tuple[str, list[Any]]:
    """Structural visibility for one graph_edges row (neighbour traversal).

    An edge is visible when its source document has a visible status
    (missing document rows are retained, like entries) and -- when a
    scope/persona filter is set -- some linked entry proves the edge
    belongs to that scope/persona, or the source document itself is in
    one of the spaces.  Edges with no scope evidence are excluded under
    a scope filter, so another space's edge cannot act as a bridge.
    """
    conditions: list[str] = []
    params: list[Any] = []
    if has_documents:
        status_clause, status_params = _status_exclusion(
            f"{alias}.source_memory_id", statuses
        )
        conditions.append(status_clause)
        params.extend(status_params)
    scope_clause, scope_params = _scope_clause("ge.session_id", space_ids)
    if scope_clause or persona_id is not None:
        entry_conditions: list[str] = []
        if scope_clause:
            entry_conditions.append(scope_clause)
            params.extend(scope_params)
        if persona_id is not None:
            entry_conditions.append("ge.persona_id = ?")
            params.append(persona_id)
        proof = (
            "EXISTS (SELECT 1 FROM graph_entries ge "
            f"WHERE ge.edge_id = {alias}.id "
            f"AND {' AND '.join(entry_conditions)})"
        )
        if scope_clause and has_documents and persona_id is None:
            doc_scope, doc_params = _scope_clause("d.space_id", space_ids)
            proof = (
                f"({proof} OR EXISTS (SELECT 1 FROM documents d "
                f"WHERE d.id = {alias}.source_memory_id AND {doc_scope}))"
            )
            params.extend(doc_params)
        conditions.append(proof)
    if not conditions:
        return "", []
    return " AND " + " AND ".join(conditions), params


# ---------------------------------------------------------------------------
# write side (upstream storage/graph_store_write.py)
# ---------------------------------------------------------------------------
async def _upsert_node(store: Any, conn: Any, node: GraphNode, now: str) -> int:
    """Insert or update one graph node and return its identifier."""
    row = await store._fetchone(
        conn, "SELECT id FROM graph_nodes WHERE node_key = ?", (node.node_key,)
    )
    if row is not None:
        node_id = int(row[0])
        await store._execute(
            conn,
            """
            UPDATE graph_nodes
            SET node_value = ?, metadata = ?, updated_at = ?
            WHERE id = ?
            """,
            (node.value, _to_json(node.metadata), now, node_id),
        )
        return node_id
    return await _insert(
        store,
        conn,
        """
        INSERT INTO graph_nodes(
            node_key, node_type, node_value, canonical_value,
            metadata, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            node.node_key,
            node.node_type,
            node.value,
            node.canonical_value,
            _to_json(node.metadata),
            now,
            now,
        ),
    )


async def _add_edge(
    store: Any,
    conn: Any,
    edge: GraphEdge,
    source_node_id: int,
    target_node_id: int,
    now: str,
) -> int:
    """Insert or update an edge owned by one source memory."""
    row = await store._fetchone(
        conn, "SELECT id FROM graph_edges WHERE edge_key = ?", (edge.edge_key,)
    )
    if row is not None:
        edge_id = int(row[0])
        await store._execute(
            conn,
            """
            UPDATE graph_edges
            SET weight = ?, confidence = ?, status = ?, metadata = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                edge.weight,
                edge.confidence,
                edge.status,
                _to_json(edge.metadata),
                now,
                edge_id,
            ),
        )
        return edge_id
    return await _insert(
        store,
        conn,
        """
        INSERT INTO graph_edges(
            edge_key, source_node_id, target_node_id, relation_type,
            source_memory_id, weight, confidence, status,
            metadata, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            edge.edge_key,
            source_node_id,
            target_node_id,
            edge.relation_type,
            edge.source_memory_id,
            edge.weight,
            edge.confidence,
            edge.status,
            _to_json(edge.metadata),
            now,
            now,
        ),
    )


async def _add_entry(
    store: Any,
    conn: Any,
    entry: GraphEntry,
    node_key_to_id: dict[str, int],
    edge_id: int | None,
    now: str,
    fts_content: str,
) -> int:
    """Insert or update one searchable graph entry and its FTS row."""
    row = await store._fetchone(
        conn, "SELECT id FROM graph_entries WHERE entry_key = ?", (entry.entry_key,)
    )
    if row is not None:
        entry_id = int(row[0])
        await store._execute(
            conn,
            """
            UPDATE graph_entries
            SET session_id = ?, persona_id = ?, entry_type = ?, relation_type = ?,
                content = ?, metadata = ?, edge_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                entry.session_id,
                entry.persona_id,
                entry.entry_type,
                entry.relation_type,
                entry.content,
                _to_json(entry.metadata),
                edge_id,
                now,
                entry_id,
            ),
        )
        await store._execute(
            conn,
            "DELETE FROM livingmemory_graph_entries_fts WHERE entry_id = ?",
            (entry_id,),
        )
        await store._execute(
            conn, "DELETE FROM graph_entry_nodes WHERE entry_id = ?", (entry_id,)
        )
    else:
        entry_id = await _insert(
            store,
            conn,
            """
            INSERT INTO graph_entries(
                entry_key, source_memory_id, session_id, persona_id,
                entry_type, relation_type, content, metadata,
                edge_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry.entry_key,
                entry.source_memory_id,
                entry.session_id,
                entry.persona_id,
                entry.entry_type,
                entry.relation_type,
                entry.content,
                _to_json(entry.metadata),
                edge_id,
                now,
                now,
            ),
        )

    await store._execute(
        conn,
        "INSERT INTO livingmemory_graph_entries_fts(entry_id, content) VALUES (?, ?)",
        (entry_id, fts_content),
    )
    for node_key in entry.node_keys:
        node_id = node_key_to_id.get(node_key)
        if node_id is None:
            continue
        await store._execute(
            conn,
            "INSERT OR IGNORE INTO graph_entry_nodes(entry_id, node_id) VALUES (?, ?)",
            (entry_id, node_id),
        )
    return entry_id


async def store_graph_structure(
    store: Any,
    nodes: Sequence[GraphNode],
    edges: Sequence[GraphEdge],
    entries: Sequence[GraphEntry],
    *,
    tx: Any = None,
) -> list[int]:
    """Write one memory's nodes, edges and entries in a single transaction.

    The FTS payload uses the kernel preprocessing (jieba tokens + CJK
    bigrams), the same index/query convention the documents and atoms FTS
    indexes use (ADR-026 section 3).  Returns the new entry ids.
    """
    if not nodes and not edges and not entries:
        return []
    contents = [entry.content for entry in entries]
    processed: list[str] = []
    if contents:
        processed = await asyncio.to_thread(
            lambda: [store._preprocess(text) for text in contents]
        )

    async with _write_scope(store, tx) as conn:
        now = _now_iso()
        node_key_to_id: dict[str, int] = {}
        edge_key_to_id: dict[str, int] = {}
        entry_ids: list[int] = []

        for node in nodes:
            node_key_to_id[node.node_key] = await _upsert_node(store, conn, node, now)

        for edge in edges:
            source_node_id = node_key_to_id.get(edge.source_key)
            target_node_id = node_key_to_id.get(edge.target_key)
            if source_node_id is None or target_node_id is None:
                continue
            edge_key_to_id[edge.edge_key] = await _add_edge(
                store, conn, edge, source_node_id, target_node_id, now
            )

        for entry, fts_content in zip(entries, processed):
            edge_id = None
            if entry.relation_type and len(entry.node_keys) >= 2:
                edge_key = (
                    f"{entry.node_keys[0]}|{entry.relation_type}|"
                    f"{entry.node_keys[1]}|{entry.source_memory_id}"
                )
                edge_id = edge_key_to_id.get(edge_key)
            entry_ids.append(
                await _add_entry(
                    store, conn, entry, node_key_to_id, edge_id, now, fts_content
                )
            )
    return entry_ids


async def _preserve_shared_edges(
    store: Any, conn: Any, source_memory_ids: Sequence[int]
) -> None:
    """Give legacy entries their own edge before the old edge can cascade."""
    if not source_memory_ids:
        return
    placeholders = ",".join("?" for _ in source_memory_ids)
    rows = await store._fetchall(
        conn,
        f"""
        SELECT edge.id, entry.source_memory_id, source.node_key, target.node_key,
               edge.relation_type, edge.source_node_id, edge.target_node_id,
               entry.metadata
        FROM graph_edges AS edge
        JOIN graph_entries AS entry ON entry.edge_id = edge.id
        JOIN graph_nodes AS source ON source.id = edge.source_node_id
        JOIN graph_nodes AS target ON target.id = edge.target_node_id
        WHERE edge.source_memory_id IN ({placeholders})
        ORDER BY entry.id
        """,
        source_memory_ids,
    )

    moved: set[tuple[int, int]] = set()
    for (
        old_edge_id,
        owner_id,
        source_key,
        target_key,
        relation_type,
        source_node_id,
        target_node_id,
        raw_metadata,
    ) in rows:
        if (old_edge_id, owner_id) in moved:
            continue
        moved.add((old_edge_id, owner_id))

        # Older edges contain aggregated weights and the original owner's
        # payload. Reconstruct evidence only from the surviving entry.
        metadata = safe_json_dict(raw_metadata)
        confidence = metadata.get("graph_confidence")
        summary = metadata.get("canonical_summary")
        edge = GraphEdge(
            source_key=source_key,
            target_key=target_key,
            relation_type=relation_type,
            source_memory_id=owner_id,
            confidence=(
                confidence
                if isinstance(confidence, (int, float)) and 0 <= confidence <= 1
                else 0.8
            ),
            metadata={"summary": summary} if isinstance(summary, str) else {},
        )
        existing = await store._fetchone(
            conn, "SELECT id FROM graph_edges WHERE edge_key = ?", (edge.edge_key,)
        )
        new_edge_id = (
            int(existing[0])
            if existing is not None
            else await _add_edge(
                store, conn, edge, source_node_id, target_node_id, _now_iso()
            )
        )
        await store._execute(
            conn,
            """
            UPDATE graph_entries SET edge_id = ?
            WHERE edge_id = ? AND source_memory_id = ?
            """,
            (new_edge_id, old_edge_id, owner_id),
        )


async def _memory_node_ids(
    store: Any, conn: Any, source_memory_id: int, entry_ids: Sequence[int]
) -> set[int]:
    """Collect nodes referenced by one memory's entries and edges."""
    node_ids = await _entry_node_ids(store, conn, entry_ids)
    rows = await store._fetchall(
        conn,
        "SELECT source_node_id, target_node_id FROM graph_edges WHERE source_memory_id = ?",
        (source_memory_id,),
    )
    for source_node_id, target_node_id in rows:
        node_ids.add(int(source_node_id))
        node_ids.add(int(target_node_id))
    return node_ids


async def _entry_node_ids(store: Any, conn: Any, entry_ids: Sequence[int]) -> set[int]:
    """Collect node ids linked to the given entries."""
    node_ids: set[int] = set()
    for entry_batch in _chunked(list(entry_ids), _SQLITE_BATCH_SIZE):
        placeholders = ",".join("?" for _ in entry_batch)
        rows = await store._fetchall(
            conn,
            f"SELECT DISTINCT node_id FROM graph_entry_nodes "
            f"WHERE entry_id IN ({placeholders})",
            entry_batch,
        )
        node_ids.update(int(row[0]) for row in rows)
    return node_ids


async def _delete_orphan_nodes(store: Any, conn: Any, node_ids: set[int]) -> None:
    """Delete the given nodes only when no edge or entry references them."""
    for batch in _chunked(sorted(node_ids), _SQLITE_BATCH_SIZE):
        placeholders = ",".join("?" for _ in batch)
        cursor = await store._execute(
            conn,
            f"""
            SELECT id FROM graph_nodes
            WHERE id IN ({placeholders})
              AND NOT EXISTS (
                  SELECT 1 FROM graph_edges WHERE source_node_id = graph_nodes.id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM graph_edges WHERE target_node_id = graph_nodes.id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM graph_entry_nodes WHERE node_id = graph_nodes.id
              )
            """,
            batch,
        )
        try:
            orphan_rows = await cursor.fetchall()
        finally:
            with contextlib.suppress(Exception):
                await cursor.close()
        orphan_ids = [int(row[0]) for row in orphan_rows]
        if not orphan_ids:
            continue
        orphan_placeholders = ",".join("?" for _ in orphan_ids)
        await store._execute(
            conn,
            f"DELETE FROM graph_nodes WHERE id IN ({orphan_placeholders})",
            orphan_ids,
        )


async def _delete_memory_rows(
    store: Any, conn: Any, source_memory_id: int
) -> tuple[list[int], set[int]]:
    """Delete one memory's entries/edges without committing or pruning nodes."""
    rows = await store._fetchall(
        conn,
        "SELECT id FROM graph_entries WHERE source_memory_id = ?",
        (source_memory_id,),
    )
    entry_ids = [int(row[0]) for row in rows]
    candidate_node_ids = await _memory_node_ids(
        store, conn, source_memory_id, entry_ids
    )

    for entry_batch in _chunked(entry_ids, _SQLITE_BATCH_SIZE):
        placeholders = ",".join("?" for _ in entry_batch)
        await store._execute(
            conn,
            f"DELETE FROM livingmemory_graph_entries_fts WHERE entry_id IN ({placeholders})",
            entry_batch,
        )
        await store._execute(
            conn,
            f"DELETE FROM graph_entry_nodes WHERE entry_id IN ({placeholders})",
            entry_batch,
        )
        await store._execute(
            conn,
            f"DELETE FROM graph_entries WHERE id IN ({placeholders})",
            entry_batch,
        )

    await _preserve_shared_edges(store, conn, [source_memory_id])
    await store._execute(
        conn,
        "DELETE FROM graph_edges WHERE source_memory_id = ?",
        (source_memory_id,),
    )
    return entry_ids, candidate_node_ids


async def delete_graph_for_memory(
    store: Any, source_memory_id: int, *, tx: Any = None
) -> int:
    """Delete the graph artifacts owned by one memory.

    Returns the number of deleted entries.  Orphaned nodes are pruned in the
    same transaction.
    """
    async with _write_scope(store, tx) as conn:
        entry_ids, candidate_node_ids = await _delete_memory_rows(
            store, conn, int(source_memory_id)
        )
        await _delete_orphan_nodes(store, conn, candidate_node_ids)
    return len(entry_ids)


# ---------------------------------------------------------------------------
# read side (upstream storage/graph_store_read.py)
# ---------------------------------------------------------------------------
def _hub_penalty(degree: int) -> float:
    """Weight multiplier for a node with the given active-edge degree."""
    return 1.0 / (1.0 + math.log1p(max(0, int(degree))))


async def _node_hub_factors(
    store: Any,
    conn: Any,
    node_ids: Sequence[int],
    *,
    space_ids: Sequence[str] | str | None = None,
    persona_id: str | None = None,
    statuses: Sequence[str] | None = ("active",),
) -> dict[int, float]:
    """Normalized 1/(1+log1p(degree)) factors for expansion nodes.

    Degree counts only edges visible under the same scope/persona/status
    filter as the traversal itself, so another space's edges cannot
    inflate (or deflate) a node's hub penalty.
    """
    unique_ids = sorted({int(node_id) for node_id in node_ids})
    # A single factor always normalizes to one.
    if len(unique_ids) <= 1:
        return dict.fromkeys(unique_ids, 1.0)
    placeholders = ",".join("?" * len(unique_ids))
    has_documents = await _documents_table_exists(store, conn)
    edge_filter, edge_params = _edge_visibility_filter(
        "graph_edges",
        space_ids=space_ids,
        persona_id=persona_id,
        statuses=statuses,
        has_documents=has_documents,
    )
    rows = await store._fetchall(
        conn,
        f"""
        SELECT node_id, COUNT(*) AS degree
        FROM (
            SELECT source_node_id AS node_id FROM graph_edges
            WHERE status = 'active' AND source_node_id IN ({placeholders})
            {edge_filter}
            UNION ALL
            SELECT target_node_id AS node_id FROM graph_edges
            WHERE status = 'active' AND target_node_id IN ({placeholders})
            {edge_filter}
        )
        GROUP BY node_id
        """,
        (*unique_ids, *edge_params, *unique_ids, *edge_params),
    )
    degrees = {int(row[0]): int(row[1]) for row in rows}
    raw = {node_id: _hub_penalty(degrees.get(node_id, 0)) for node_id in unique_ids}
    peak = max(raw.values())
    return {node_id: value / peak for node_id, value in raw.items()}


async def search_entries_by_fts(
    store: Any,
    fts_query: str,
    *,
    limit: int,
    space_ids: Sequence[str] | str | None = None,
    persona_id: str | None = None,
    statuses: Sequence[str] | None = ("active",),
    tx: Any = None,
) -> list[dict[str, Any]]:
    """Search graph entries through the FTS table."""
    filters: list[str] = []
    params: list[Any] = [fts_query]
    scope_clause, scope_params = _scope_clause("ge.session_id", space_ids)
    if scope_clause:
        filters.append(scope_clause)
        params.extend(scope_params)
    if persona_id is not None:
        filters.append("ge.persona_id = ?")
        params.append(persona_id)

    conn = _read_conn(store, tx)
    archived_exclusion = await _archived_memory_exclusion(
        store, conn, "ge.source_memory_id", statuses
    )
    if archived_exclusion is not None:
        clause, clause_params = archived_exclusion
        filters.append(clause)
        params.extend(clause_params)
    where_clause = f"AND {' AND '.join(filters)}" if filters else ""

    rows = await store._fetchall(
        conn,
        f"""
        SELECT ge.id, ge.source_memory_id, ge.content, ge.metadata,
               ge.entry_type, ge.relation_type,
               bm25(livingmemory_graph_entries_fts) AS score
        FROM livingmemory_graph_entries_fts
        JOIN graph_entries ge ON ge.id = livingmemory_graph_entries_fts.entry_id
        WHERE livingmemory_graph_entries_fts MATCH ? {where_clause}
        ORDER BY score ASC, ge.source_memory_id DESC, ge.content DESC
        LIMIT ?
        """,
        (*params, int(limit)),
    )
    if not rows:
        return []

    scores = [float(row[6]) for row in rows]
    max_score = max(scores)
    min_score = min(scores)
    score_range = max_score - min_score
    hits: list[dict[str, Any]] = []
    for row in rows:
        normalized = (
            1.0 if score_range == 0 else (max_score - float(row[6])) / score_range
        )
        hits.append(
            {
                "entry_id": int(row[0]),
                "source_memory_id": int(row[1]),
                "content": row[2],
                "metadata": safe_json_dict(row[3]),
                "entry_type": row[4],
                "relation_type": row[5],
                "score": normalized,
            }
        )
    return hits


async def search_node_ids_by_tokens(
    store: Any,
    tokens: Sequence[str],
    *,
    limit: int,
    space_ids: Sequence[str] | str | None = None,
    persona_id: str | None = None,
    statuses: Sequence[str] | None = ("active",),
    tx: Any = None,
) -> list[int]:
    """Retrieve ordered node IDs for expansion without loading display metadata.

    Node matching is scope/persona/status filtered at the structural
    layer: a node only linked from another space (or only from
    archived/superseded memories) does not match.
    """
    normalized_tokens = list(
        dict.fromkeys(token.strip() for token in tokens if token and token.strip())
    )
    if not normalized_tokens:
        return []

    conn = _read_conn(store, tx)
    visibility, visibility_params = _node_visibility_filter(
        space_ids=space_ids,
        persona_id=persona_id,
        statuses=statuses,
        has_documents=await _documents_table_exists(store, conn),
    )
    single_batch = len(normalized_tokens) <= _NODE_TOKEN_QUERY_BATCH_SIZE
    rows_by_id: dict[int, tuple] = {}
    for start in range(0, len(normalized_tokens), _NODE_TOKEN_QUERY_BATCH_SIZE):
        batch = normalized_tokens[start : start + _NODE_TOKEN_QUERY_BATCH_SIZE]
        clauses: list[str] = []
        params: list[Any] = []
        for token in batch:
            clauses.append("canonical_value LIKE ?")
            params.append(f"%{token}%")
        rows = await store._fetchall(
            conn,
            f"""
            SELECT id, node_key, canonical_value FROM graph_nodes
            WHERE ({" OR ".join(clauses)}) {visibility}
            ORDER BY LENGTH(canonical_value) ASC, node_key ASC
            LIMIT ?
            """,
            (*params, *visibility_params, int(limit)),
        )
        if single_batch:
            return [int(row[0]) for row in rows]
        for row in rows:
            rows_by_id.setdefault(int(row[0]), row)

    ordered = sorted(
        rows_by_id.values(),
        key=lambda row: (len(str(row[2])), str(row[1])),
    )[: int(limit)]
    return [int(row[0]) for row in ordered]


async def entries_for_node_ids(
    store: Any,
    node_ids: Sequence[int],
    *,
    limit: int,
    space_ids: Sequence[str] | str | None = None,
    persona_id: str | None = None,
    statuses: Sequence[str] | None = ("active",),
    tx: Any = None,
) -> list[dict[str, Any]]:
    """Expand one hop from matched nodes to their linked entries."""
    if not node_ids:
        return []

    placeholders = ",".join("?" for _ in node_ids)
    filters: list[str] = []
    params: list[Any] = list(node_ids)

    scope_clause, scope_params = _scope_clause("ge.session_id", space_ids)
    if scope_clause:
        filters.append(scope_clause)
        params.extend(scope_params)
    if persona_id is not None:
        filters.append("ge.persona_id = ?")
        params.append(persona_id)

    conn = _read_conn(store, tx)
    archived_exclusion = await _archived_memory_exclusion(
        store, conn, "ge.source_memory_id", statuses
    )
    if archived_exclusion is not None:
        clause, clause_params = archived_exclusion
        filters.append(clause)
        params.extend(clause_params)
    where_clause = f"AND {' AND '.join(filters)}" if filters else ""

    factors = await _node_hub_factors(
        store,
        conn,
        node_ids,
        space_ids=space_ids,
        persona_id=persona_id,
        statuses=statuses,
    )
    # Keep the node index first even when many entries share a persona.
    rows = await store._fetchall(
        conn,
        f"""
        SELECT ge.id, ge.source_memory_id, ge.content, ge.metadata,
               ge.entry_type, ge.relation_type,
               COUNT(DISTINCT gen.node_id) AS hit_count,
               GROUP_CONCAT(DISTINCT gen.node_id) AS linked_node_ids
        FROM graph_entry_nodes gen
        CROSS JOIN graph_entries ge ON ge.id = gen.entry_id
        WHERE gen.node_id IN ({placeholders}) {where_clause}
        GROUP BY ge.id
        ORDER BY hit_count DESC, ge.source_memory_id DESC, ge.content DESC
        LIMIT ?
        """,
        (*params, max(1, int(limit)) * _EXPANSION_OVERFETCH),
    )

    hits: list[dict[str, Any]] = []
    for row in rows:
        linked_node_ids = [
            int(value) for value in str(row[7] or "").split(",") if value
        ]
        # 从低 degree 节点扩展出来的入口权重更高；hub 节点命中多但信息泛，
        # 用最大因子（最具体的那条路径）避免多路径命中被过度惩罚。
        penalty = max(
            (factors.get(node_id, 1.0) for node_id in linked_node_ids),
            default=1.0,
        )
        base_score = min(1.0, 0.35 + 0.15 * int(row[6]))
        hits.append(
            {
                "entry_id": int(row[0]),
                "source_memory_id": int(row[1]),
                "content": row[2],
                "metadata": safe_json_dict(row[3]),
                "entry_type": row[4],
                "relation_type": row[5],
                "score": min(1.0, base_score * penalty),
                "hit_count": int(row[6]),
                "hub_penalty": round(penalty, 4),
            }
        )
    # Tie-break on source_memory_id and content instead of physical entry_id so
    # retrieval does not depend on insertion order.
    hits.sort(
        key=lambda hit: (hit["score"], hit["source_memory_id"], hit["content"]),
        reverse=True,
    )
    del hits[max(1, int(limit)) :]
    return hits


async def neighbor_node_ids(
    store: Any,
    node_ids: Sequence[int],
    *,
    limit: int,
    space_ids: Sequence[str] | str | None = None,
    persona_id: str | None = None,
    statuses: Sequence[str] | None = ("active",),
    tx: Any = None,
) -> list[int]:
    """Return graph nodes adjacent to the given nodes through active edges.

    Traversal is scope/persona/status filtered: an edge owned by another
    space, another persona, or an archived/superseded memory (unless
    ``statuses`` includes it) is not traversed, so it cannot act as a
    bridge into this scope.
    """
    if not node_ids:
        return []

    normalized_ids = sorted({int(item) for item in node_ids})
    placeholders = ",".join("?" for _ in normalized_ids)
    limit = max(1, min(int(limit), 500))

    conn = _read_conn(store, tx)
    edge_filter, edge_params = _edge_visibility_filter(
        "graph_edges",
        space_ids=space_ids,
        persona_id=persona_id,
        statuses=statuses,
        has_documents=await _documents_table_exists(store, conn),
    )
    rows = await store._fetchall(
        conn,
        f"""
        SELECT agg.neighbor_id, agg.total_weight, COALESCE(gn.node_key, '') AS node_key
        FROM (
            SELECT neighbor_id, SUM(edge_weight) AS total_weight
            FROM (
                SELECT target_node_id AS neighbor_id, weight AS edge_weight
                FROM graph_edges
                WHERE source_node_id IN ({placeholders})
                  AND status = 'active'{edge_filter}
                UNION ALL
                SELECT source_node_id AS neighbor_id, weight AS edge_weight
                FROM graph_edges
                WHERE target_node_id IN ({placeholders})
                  AND status = 'active'{edge_filter}
            )
            WHERE neighbor_id NOT IN ({placeholders})
            GROUP BY neighbor_id
        ) agg
        LEFT JOIN graph_nodes gn ON gn.id = agg.neighbor_id
        ORDER BY agg.total_weight DESC, node_key ASC, agg.neighbor_id ASC
        LIMIT ?
        """,
        (
            *normalized_ids,
            *edge_params,
            *normalized_ids,
            *edge_params,
            *normalized_ids,
            max(1, limit) * _EXPANSION_OVERFETCH,
        ),
    )
    factors = await _node_hub_factors(
        store,
        conn,
        [int(row[0]) for row in rows],
        space_ids=space_ids,
        persona_id=persona_id,
        statuses=statuses,
    )

    # Rank by edge weight * hub penalty, tie-breaking on stable node_key
    # rather than physical node id so neighbor selection is order-independent.
    ranked = sorted(
        (
            (
                float(row[1] or 0.0) * factors.get(int(row[0]), 1.0),
                str(row[2] or ""),
                int(row[0]),
            )
            for row in rows
        ),
        key=lambda item: (-item[0], item[1], item[2]),
    )
    return [neighbor_id for _, _, neighbor_id in ranked[: max(1, limit)]]


async def graph_stats(
    store: Any, *, space_ids: Any = None, tx: Any = None
) -> dict[str, int]:
    """Return the graph storage counts for status reporting.

    ``space_ids=None`` counts the whole graph (trusted admin path).  A
    tuple restricts entries/edges to those whose source document is in
    one of those spaces, and nodes to those linked from the scoped
    entries or endpoints of the scoped edges; an empty tuple is zeroes
    (A9, grant-scoped stats).
    """
    conn = _read_conn(store, tx)
    if space_ids is None:
        nodes = await store._fetchone(conn, "SELECT COUNT(*) FROM graph_nodes", ())
        edges = await store._fetchone(conn, "SELECT COUNT(*) FROM graph_edges", ())
        entries = await store._fetchone(conn, "SELECT COUNT(*) FROM graph_entries", ())
    elif len(space_ids) == 0:
        return {"graph_nodes": 0, "graph_edges": 0, "graph_entries": 0}
    else:
        placeholders = ",".join("?" * len(space_ids))
        params = tuple(space_ids)
        entries = await store._fetchone(
            conn,
            "SELECT COUNT(*) FROM graph_entries e "
            "JOIN documents d ON d.id = e.source_memory_id "
            f"WHERE d.space_id IN ({placeholders})",
            params,
        )
        edges = await store._fetchone(
            conn,
            "SELECT COUNT(*) FROM graph_edges g "
            "JOIN documents d ON d.id = g.source_memory_id "
            f"WHERE d.space_id IN ({placeholders})",
            params,
        )
        nodes = await store._fetchone(
            conn,
            "SELECT COUNT(*) FROM ("
            " SELECT en.node_id AS nid FROM graph_entry_nodes en"
            " JOIN graph_entries e ON e.id = en.entry_id"
            " JOIN documents d ON d.id = e.source_memory_id"
            f" WHERE d.space_id IN ({placeholders})"
            " UNION"
            " SELECT g.source_node_id FROM graph_edges g"
            " JOIN documents d ON d.id = g.source_memory_id"
            f" WHERE d.space_id IN ({placeholders})"
            " UNION"
            " SELECT g.target_node_id FROM graph_edges g"
            " JOIN documents d ON d.id = g.source_memory_id"
            f" WHERE d.space_id IN ({placeholders})"
            ")",
            params * 3,
        )
    return {
        "graph_nodes": int(nodes[0]) if nodes else 0,
        "graph_edges": int(edges[0]) if edges else 0,
        "graph_entries": int(entries[0]) if entries else 0,
    }


async def update_entry_vector_doc_ids(
    store: Any,
    entry_vector_doc_ids: Any,
    *,
    tx: Any = None,
) -> int:
    """Persist vector-store identifiers for graph entries in one transaction.

    Upstream ``storage/graph_store_write.py::update_entry_vector_doc_ids``
    (W2c, ADR-029): one UPDATE per entry, same SQL, plus the row count the
    port contract returns.  An empty mapping is a no-op.
    """
    if not entry_vector_doc_ids:
        return 0
    now = _now_iso()
    updated = 0
    async with _write_scope(store, tx) as conn:
        for entry_id, vector_doc_id in entry_vector_doc_ids.items():
            cursor = await store._execute(
                conn,
                "UPDATE graph_entries SET vector_doc_id = ?, updated_at = ? "
                "WHERE id = ?",
                (int(vector_doc_id), now, int(entry_id)),
            )
            try:
                updated += max(0, int(cursor.rowcount or 0))
            finally:
                with contextlib.suppress(Exception):
                    await cursor.close()
    return updated


async def list_vector_entries(
    store: Any,
    *,
    space_ids: Sequence[str] | None = None,
    persona_id: str | None = None,
    statuses: Sequence[str] = ("active",),
    tx: Any = None,
) -> list[dict[str, Any]]:
    """Graph entries carrying a vector_doc_id, scope-filtered before LIMIT.

    The graph vector route narrows its FAISS candidate set with these rows
    (allowed_ids = their vector_doc_ids), so the scope predicate must run in
    SQL first - same rule as the keyword half (ADR-027 section 3).  Source
    documents whose status is not in ``statuses`` are excluded, mirroring
    the keyword half (ADR-028 unified archive-status rule).
    """
    conn = _read_conn(store, tx)
    clauses = ["e.vector_doc_id IS NOT NULL"]
    params: list[Any] = []
    scope_sql, scope_params = _scope_clause("e.session_id", space_ids)
    if scope_sql:
        clauses.append(scope_sql)
        params.extend(scope_params)
    if persona_id is not None:
        clauses.append("e.persona_id = ?")
        params.append(persona_id)
    archived = await _archived_memory_exclusion(
        store, conn, "e.source_memory_id", statuses
    )
    if archived is not None:
        clause, clause_params = archived
        clauses.append(clause)
        params.extend(clause_params)
    rows = await store._fetchall(
        conn,
        "SELECT e.id, e.source_memory_id, e.vector_doc_id, e.content, "
        "e.metadata FROM graph_entries e WHERE "
        + " AND ".join(clauses)
        + " ORDER BY e.id ASC",
        params,
    )
    return [
        {
            "entry_id": int(row[0]),
            "source_memory_id": int(row[1]),
            "vector_doc_id": int(row[2]),
            "content": str(row[3] or ""),
            "metadata": safe_json_dict(row[4]),
        }
        for row in rows
    ]


__all__ = [
    "graph_snapshot",
    "store_graph_structure",
    "delete_graph_for_memory",
    "search_entries_by_fts",
    "search_node_ids_by_tokens",
    "entries_for_node_ids",
    "neighbor_node_ids",
    "graph_stats",
    "update_entry_vector_doc_ids",
    "list_vector_entries",
    "list_vector_entry_ids",
    "get_vector_entries",
]


async def graph_snapshot(
    store: Any,
    *,
    space_ids: Sequence[str] | None = None,
    limit: int = 100,
    statuses: Sequence[str] = ("active",),
    tx: Any = None,
) -> dict[str, Any]:
    """Scoped node/edge snapshot for the dashboard graph view (P2).

    Scope is decided by the source document's ``space_id`` (the
    authoritative column), never by client input alone: callers pass the
    grant-checked spaces.  ``space_ids=()`` is an empty snapshot, not an
    unscoped one.  Only edges whose source document status is in
    ``statuses`` are returned; nodes are the endpoints of those edges
    plus nodes linked from in-scope graph entries.
    """
    limit = max(1, min(int(limit), 500))
    if space_ids is not None and len(space_ids) == 0:
        return {"nodes": [], "edges": []}
    conn = _read_conn(store, tx)
    clauses = ["g.status = 'active'"]
    params: list[Any] = []
    if space_ids is not None:
        placeholders = ",".join("?" * len(space_ids))
        clauses.append(f"d.space_id IN ({placeholders})")
        params.extend(space_ids)
    status_list = list(statuses) or ["active"]
    placeholders = ",".join("?" * len(status_list))
    clauses.append(f"d.status IN ({placeholders})")
    params.extend(status_list)
    edge_rows = await store._fetchall(
        conn,
        "SELECT g.id, g.source_node_id, g.target_node_id, g.relation_type,"
        " g.weight, g.confidence, g.source_memory_id FROM graph_edges g"
        " JOIN documents d ON d.id = g.source_memory_id WHERE "
        + " AND ".join(clauses)
        + " ORDER BY g.weight DESC, g.id ASC LIMIT ?",
        [*params, limit],
    )
    edges = [
        {
            "id": int(row[0]),
            "source": int(row[1]),
            "target": int(row[2]),
            "relation": str(row[3] or ""),
            "weight": float(row[4] or 0.0),
            "confidence": float(row[5] or 0.0),
            "source_memory_id": int(row[6]),
        }
        for row in edge_rows
    ]
    node_ids = sorted({e["source"] for e in edges} | {e["target"] for e in edges})
    # Entry-linked nodes (entities without an edge yet) fill the rest.
    entry_clauses: list[str] = []
    entry_params: list[Any] = []
    if space_ids is not None:
        placeholders = ",".join("?" * len(space_ids))
        entry_clauses.append(f"d.space_id IN ({placeholders})")
        entry_params.extend(space_ids)
    placeholders = ",".join("?" * len(status_list))
    entry_clauses.append(f"d.status IN ({placeholders})")
    entry_params.extend(status_list)
    entry_rows = await store._fetchall(
        conn,
        "SELECT DISTINCT en.node_id FROM graph_entry_nodes en"
        " JOIN graph_entries e ON e.id = en.entry_id"
        " JOIN documents d ON d.id = e.source_memory_id WHERE "
        + " AND ".join(entry_clauses)
        + " ORDER BY en.node_id ASC LIMIT ?",
        [*entry_params, limit],
    )
    for row in entry_rows:
        if int(row[0]) not in node_ids:
            node_ids.append(int(row[0]))
    node_ids = node_ids[:limit]
    if not node_ids:
        return {"nodes": [], "edges": edges}
    placeholders = ",".join("?" * len(node_ids))
    node_rows = await store._fetchall(
        conn,
        "SELECT id, node_type, node_value, canonical_value FROM graph_nodes"
        f" WHERE id IN ({placeholders}) ORDER BY id ASC",
        node_ids,
    )
    degree: dict[int, int] = {}
    for edge in edges:
        degree[edge["source"]] = degree.get(edge["source"], 0) + 1
        degree[edge["target"]] = degree.get(edge["target"], 0) + 1
    nodes = [
        {
            "id": int(row[0]),
            "type": str(row[1] or ""),
            "label": str(row[2] or row[3] or ""),
            "degree": degree.get(int(row[0]), 0),
        }
        for row in node_rows
    ]
    visible = {node["id"] for node in nodes}
    edges = [e for e in edges if e["source"] in visible and e["target"] in visible]
    return {"nodes": nodes, "edges": edges}


async def _vector_entry_clauses(store, conn, space_ids, persona_id, statuses):
    clauses = ["e.vector_doc_id IS NOT NULL"]
    params: list[Any] = []
    scope_sql, scope_params = _scope_clause("e.session_id", space_ids)
    if scope_sql:
        clauses.append(scope_sql)
        params.extend(scope_params)
    if persona_id is not None:
        clauses.append("e.persona_id = ?")
        params.append(persona_id)
    archived = await _archived_memory_exclusion(
        store, conn, "e.source_memory_id", statuses
    )
    if archived is not None:
        clause, clause_params = archived
        clauses.append(clause)
        params.extend(clause_params)
    return clauses, params


async def list_vector_entry_ids(
    store: Any,
    *,
    space_ids: Sequence[str] | None = None,
    persona_id: str | None = None,
    statuses: Sequence[str] = ("active",),
    tx: Any = None,
) -> list[int]:
    """In-scope graph vector_doc_ids only (P2 latency).

    The graph vector route needs the allowed-id set before FAISS
    top-k, but not every entry's content/metadata: fetching those for
    the whole scope on every query dominated the route's local cost.
    Details for the few hits are fetched afterwards via
    :func:`get_vector_entries`.
    """
    conn = _read_conn(store, tx)
    clauses, params = await _vector_entry_clauses(
        store, conn, space_ids, persona_id, statuses
    )
    rows = await store._fetchall(
        conn,
        "SELECT e.vector_doc_id FROM graph_entries e WHERE "
        + " AND ".join(clauses)
        + " ORDER BY e.id ASC",
        params,
    )
    return [int(row[0]) for row in rows]


async def get_vector_entries(
    store: Any,
    vector_doc_ids: Sequence[int],
    *,
    space_ids: Sequence[str] | None = None,
    persona_id: str | None = None,
    statuses: Sequence[str] = ("active",),
    tx: Any = None,
) -> list[dict[str, Any]]:
    """Graph vector entry details for specific vector_doc_ids, scoped."""
    ids = [int(value) for value in vector_doc_ids]
    if not ids:
        return []
    conn = _read_conn(store, tx)
    clauses, params = await _vector_entry_clauses(
        store, conn, space_ids, persona_id, statuses
    )
    placeholders = ",".join("?" * len(ids))
    clauses.append(f"e.vector_doc_id IN ({placeholders})")
    params.extend(ids)
    rows = await store._fetchall(
        conn,
        "SELECT e.id, e.source_memory_id, e.vector_doc_id, e.content,"
        " e.metadata FROM graph_entries e WHERE " + " AND ".join(clauses),
        params,
    )
    return [
        {
            "entry_id": int(row[0]),
            "source_memory_id": int(row[1]),
            "vector_doc_id": int(row[2]),
            "content": str(row[3] or ""),
            "metadata": safe_json_dict(row[4]),
        }
        for row in rows
    ]
