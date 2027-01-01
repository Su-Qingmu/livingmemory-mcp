"""Contract tests for the eight frozen ports.

Every test runs against in-memory fakes (tests_new/contract/fakes_*.py).  The
fakes implement the port protocols, so the same assertions can later be
re-run against real adapters (storage/vector) once they land - that is the
"replaceable implementation" requirement of the freeze (ADR-022).
Run: python -m pytest -q -c tests_new/pytest.ini tests_new/contract
"""

from __future__ import annotations

import inspect
from dataclasses import replace
from typing import Protocol

import pytest
from livingmemory.ports import (
    PORTS,
    AgentIdentityResolver,
    AuthenticationError,
    ClosedError,
    ConflictError,
    DialogueIngestionPort,
    DocumentStore,
    InvalidRequestError,
    MemoryDoc,
    PermissionDeniedError,
    RecallPort,
    ReflectionQueue,
    SearchPort,
    TransactionBoundaryError,
    VectorIndex,
    WritePort,
)

from .fakes_ports import (
    FakeStack,
    make_ctx,
    make_identity,
)
from .fakes_store import FakeDocumentStore
from .fakes_vector import FakeIdentityResolver

pytestmark = pytest.mark.contract


# ---------------------------------------------------------------------------
# structural contracts (apply to the protocols themselves)
# ---------------------------------------------------------------------------
def test_eight_ports_are_runtime_checkable_protocols():
    expected_names = {
        "RecallPort",
        "SearchPort",
        "WritePort",
        "DocumentStore",
        "VectorIndex",
        "DialogueIngestionPort",
        "ReflectionQueue",
        "AgentIdentityResolver",
    }
    assert {p.__name__ for p in PORTS} == expected_names
    assert len(PORTS) == 8
    for port in PORTS:
        assert inspect.isclass(port), port
        assert issubclass(port, Protocol), port
        # runtime_checkable is what makes fakes usable as stand-ins.
        assert getattr(port, "_is_runtime_protocol", False) is True, port.__name__


def test_fakes_satisfy_their_frozen_protocols():
    """ADR-022 replaceability: every fake satisfies its frozen Protocol."""
    stack = FakeStack()
    mapping = [
        (stack.recall, RecallPort),
        (stack.search, SearchPort),
        (stack.write, WritePort),
        (stack.store, DocumentStore),
        (stack.vector, VectorIndex),
        (stack.dialogue, DialogueIngestionPort),
        (stack.queue, ReflectionQueue),
        (stack.identity, AgentIdentityResolver),
    ]
    for fake, port in mapping:
        assert isinstance(fake, port), (
            f"{type(fake).__name__} does not satisfy {port.__name__}"
        )


# The two frozen synchronous exceptions to the "all I/O methods are coroutines"
# rule (ports-contract.md §3.4).
_SYNC_ALLOWED = {"AgentIdentityResolver.authorize", "DocumentStore.transaction"}


def test_all_port_methods_are_coroutines_except_the_two_sync_methods():
    found_sync = set()
    for port in PORTS:
        for name, member in vars(port).items():
            if name.startswith("_") or not callable(member):
                continue
            if not inspect.iscoroutinefunction(member):
                found_sync.add(f"{port.__name__}.{name}")
    assert found_sync == _SYNC_ALLOWED


def test_vector_index_properties_are_frozen():
    assert isinstance(inspect.getattr_static(VectorIndex, "enabled"), property)
    assert isinstance(inspect.getattr_static(VectorIndex, "dimension"), property)


def _method_names(port) -> set:
    return {n for n, m in vars(port).items() if not n.startswith("_") and callable(m)}


def test_port_method_signatures_match_the_freeze():
    """Signature snapshot of the frozen ports (ports-contract.md §2).

    Per method: (positional parameter names, positional defaults,
    keyword-only parameter defaults, return annotation).  Missing keys in
    the default dicts mean required parameters.  If the architect changes a
    signature without an ADR revision, this test fails.
    """
    empty = inspect.Parameter.empty
    snapshot = {
        RecallPort: {
            "recall": (
                ("ctx", "query"),
                {},
                {
                    "k": 5,
                    "space_ids": None,
                    "cursor": None,
                    "budget_tokens": None,
                    "track_access": True,
                },
                "SearchResult",
            ),
            "recent": (
                ("ctx",),
                {},
                {"limit": 10, "space_ids": None, "track_access": False},
                "SearchResult",
            ),
        },
        SearchPort: {
            "search": (("ctx", "spec"), {}, {}, "SearchResult"),
            "get": (
                ("ctx", "memory_id"),
                {},
                {"include_source": False, "include_atoms": False},
                "MemoryDetail",
            ),
            "list": (
                ("ctx",),
                {},
                {
                    "space_ids": None,
                    "limit": 20,
                    "cursor": None,
                    "statuses": ("active",),
                },
                "MemoryPage",
            ),
            "stats": (("ctx",), {"ctx": None}, {"space_ids": None}, "MemoryStats"),
        },
        WritePort: {
            "write": (
                ("ctx", "atom"),
                {},
                {"idempotency_key": None, "tx": None},
                "WriteResult",
            ),
            "update": (("ctx", "memory_id", "patch"), {}, {"tx": None}, "WriteResult"),
            "supersede": (
                ("ctx", "old_memory_id"),
                {},
                {"by_memory_id": empty, "reason": None, "tx": None},
                "None",
            ),
            "archive": (("ctx", "memory_ids"), {}, {"reason": None, "tx": None}, "int"),
            "forget": (("ctx", "memory_ids"), {}, {"reason": None, "tx": None}, "int"),
        },
        DocumentStore: {
            "initialize": ((), {}, {}, "None"),
            "close": ((), {}, {}, "None"),
            "migrate": ((), {}, {}, "SchemaMigrationReport"),
            "transaction": ((), {}, {}, "AbstractAsyncContextManager[TxHandle]"),
            "upsert": (("doc",), {}, {"tx": None}, "int"),
            "upsert_many": (("docs",), {}, {"tx": None}, "list[int]"),
            "update_fields": (("memory_id", "fields"), {}, {"tx": None}, "bool"),
            "touch_access": (
                ("memory_ids",),
                {},
                {"access_time": None, "increment": 1, "tx": None},
                "int",
            ),
            "delete": (("memory_id",), {}, {"hard": False, "tx": None}, "bool"),
            "get": (("memory_id",), {}, {"tx": None}, "MemoryDoc | None"),
            "get_by_doc_id": (("doc_id",), {}, {"tx": None}, "MemoryDoc | None"),
            "get_many": (("memory_ids",), {}, {"tx": None}, "list[MemoryDoc]"),
            "list": (("query",), {"query": None}, {"tx": None}, "list[MemoryDoc]"),
            "iterate": (
                ("query",),
                {"query": None},
                {"batch_size": 500},
                "AsyncIterator[MemoryDoc]",
            ),
            "count": (("query",), {"query": None}, {"tx": None}, "int"),
            "search_fts": (
                ("match_expr",),
                {},
                {"limit": 10, "query": None, "tx": None},
                "list[FtsHit]",
            ),
            "rebuild_fts": (
                (),
                {},
                {"batch_size": 2000, "resume": True, "on_progress": None},
                "FtsRebuildReport",
            ),
            "health": ((), {}, {}, "StorageHealth"),
            "create_vector_generation": (("meta",), {}, {"tx": None}, "int"),
            "update_vector_generation": (
                ("generation",),
                {},
                {
                    "state": None,
                    "vector_updated_at": None,
                    "built_count": None,
                    "total_count": None,
                    "last_memory_id": None,
                    "error": None,
                    "tx": None,
                },
                "None",
            ),
            "activate_vector_generation": (("generation",), {}, {"tx": None}, "None"),
            "get_vector_generation": (
                ("generation",),
                {"generation": None},
                {"tx": None},
                "IndexMetadata | None",
            ),
            "list_vector_generations": (
                (),
                {},
                {"states": None},
                "list[IndexMetadata]",
            ),
            "delete_vector_generation": (("generation",), {}, {"tx": None}, "bool"),
            "import_legacy_rows": (
                ("table", "columns", "rows"),
                {},
                {"tx": None},
                "int",
            ),
            "rebuild_fts_table": (
                ("fts_table",),
                {},
                {"batch_size": 2000, "tx": None},
                "int",
            ),
            # A6 (W2b1, ADR-026): atoms and source messages
            "insert_atoms": (
                ("parent_memory_id", "atoms"),
                {},
                {"tx": None},
                "list[int]",
            ),
            "list_atoms_by_parent": (
                ("parent_memory_id",),
                {},
                {"tx": None},
                "list[MemoryAtom]",
            ),
            "delete_atoms_by_parent": (("parent_memory_id",), {}, {"tx": None}, "int"),
            "count_atoms": ((), {}, {"space_ids": None, "tx": None}, "int"),
            "upsert_memory_source": (("memory_id", "source"), {}, {"tx": None}, "None"),
            "get_memory_source": (
                ("memory_id",),
                {},
                {"tx": None},
                "list[Mapping[str, Any]] | None",
            ),
            "delete_memory_source": (("memory_id",), {}, {"tx": None}, "int"),
            # A7 (W2b2, ADR-027): graph artifacts
            "store_graph_structure": (
                ("nodes", "edges", "entries"),
                {},
                {"tx": None},
                "list[int]",
            ),
            "delete_graph_for_memory": (("source_memory_id",), {}, {"tx": None}, "int"),
            "search_graph_entries": (
                ("fts_query",),
                {},
                {
                    "limit": 10,
                    "space_ids": None,
                    "persona_id": None,
                    "statuses": ("active",),
                    "tx": None,
                },
                "list[dict[str, Any]]",
            ),
            "search_graph_node_ids": (
                ("tokens",),
                {},
                {
                    "limit": 20,
                    "space_ids": None,
                    "persona_id": None,
                    "statuses": ("active",),
                    "tx": None,
                },
                "list[int]",
            ),
            "list_graph_entries_for_nodes": (
                ("node_ids",),
                {},
                {
                    "limit": 20,
                    "space_ids": None,
                    "persona_id": None,
                    "statuses": ("active",),
                    "tx": None,
                },
                "list[dict[str, Any]]",
            ),
            "list_graph_neighbor_node_ids": (
                ("node_ids",),
                {},
                {
                    "limit": 20,
                    "space_ids": None,
                    "persona_id": None,
                    "statuses": ("active",),
                    "tx": None,
                },
                "list[int]",
            ),
            "graph_stats": ((), {}, {"space_ids": None, "tx": None}, "dict[str, int]"),
            # A8 (W2c, ADR-029): vector scope pre-filter + graph vector half
            "list_document_ids": (
                (),
                {},
                {
                    "space_ids": None,
                    "persona_id": None,
                    "statuses": ("active",),
                    "tx": None,
                },
                "list[int]",
            ),
            "update_graph_entry_vector_doc_ids": (
                ("entry_vector_doc_ids",),
                {},
                {"tx": None},
                "int",
            ),
            "list_graph_vector_entries": (
                (),
                {},
                {
                    "space_ids": None,
                    "persona_id": None,
                    "statuses": ("active",),
                    "tx": None,
                },
                "list[dict[str, Any]]",
            ),
        },
        VectorIndex: {
            "initialize": ((), {}, {}, "None"),
            "close": ((), {}, {}, "None"),
            "metadata": ((), {}, {}, "IndexMetadata | None"),
            "add": (("memory_ids", "vectors"), {}, {"tx": None}, "None"),
            "remove": (("memory_ids",), {}, {"tx": None}, "None"),
            "add_texts": (
                ("memory_ids", "texts"),
                {},
                {"embed": None, "tx": None},
                "int",
            ),
            "search_by_vector": (
                ("query_vector",),
                {},
                {"k": 5, "allowed_ids": None},
                "list[VectorHit]",
            ),
            "search_by_text": (
                ("text",),
                {},
                {"k": 5, "allowed_ids": None},
                "list[VectorHit]",
            ),
            "rebuild": (
                ("source",),
                {},
                {"embed": None, "batch_size": 64, "resume": True, "on_progress": None},
                "RebuildReport",
            ),
            "checkpoint": ((), {}, {}, "RebuildCheckpoint | None"),
            "activate_generation": (("generation",), {}, {}, "None"),
            "cleanup_generations": (("keep",), {"keep": 1}, {}, "int"),
            "stats": ((), {}, {"allowed_ids": None}, "VectorIndexStats"),
            "reconcile": (
                ("expected_ids",),
                {},
                {"remove_orphans": True},
                "dict[str, int]",
            ),
        },
        DialogueIngestionPort: {
            "append": (
                ("ctx", "session", "messages"),
                {},
                {"idempotency_key": None, "enqueue_reflection": True},
                "IngestResult",
            ),
            "ensure_session": (("ctx", "session"), {}, {}, "SessionInfo"),
            "get_session": (("ctx", "session_id"), {}, {}, "SessionInfo"),
            "get_messages": (
                ("ctx", "session_id"),
                {},
                {"after_index": None, "limit": 50},
                "tuple[StoredMessage, ...]",
            ),
        },
        ReflectionQueue: {
            "enqueue": (("draft",), {}, {}, "EnqueueResult"),
            "claim": (
                ("worker_id",),
                {},
                {"lease_seconds": 60, "limit": 1},
                "tuple[ReflectionTask, ...]",
            ),
            "heartbeat": (("task_id", "worker_id"), {}, {"lease_seconds": 60}, "bool"),
            "complete": (("task_id", "worker_id", "result"), {}, {}, "None"),
            "fail": (
                ("task_id", "worker_id", "error"),
                {},
                {"retry_after": 0.0, "permanent": False},
                "None",
            ),
            "requeue_expired": ((), {}, {"now": None}, "int"),
            "get": (("task_id",), {}, {}, "ReflectionTask | None"),
            "stats": ((), {}, {}, "QueueStats"),
        },
        AgentIdentityResolver: {
            "resolve": (("credential",), {}, {}, "AgentIdentity"),
            "authorize": (
                ("identity",),
                {},
                {"space_id": empty, "need": empty},
                "SpaceGrant",
            ),
            "revoke": (("token_id",), {}, {}, "None"),
        },
    }
    for port, methods in snapshot.items():
        actual = _method_names(port)
        assert actual == set(methods), (port.__name__, sorted(actual))
        for method, (pos, pos_defaults, kw, ret) in methods.items():
            label = f"{port.__name__}.{method}"
            sig = inspect.signature(getattr(port, method))
            params = [p for p in sig.parameters.values() if p.name != "self"]
            positional = tuple(p.name for p in params if p.kind is not p.KEYWORD_ONLY)
            pos_def = {
                p.name: p.default
                for p in params
                if p.kind is not p.KEYWORD_ONLY and p.default is not empty
            }
            kw_only = {p.name: p.default for p in params if p.kind is p.KEYWORD_ONLY}
            assert positional == pos, (label, positional)
            assert pos_def == pos_defaults, (label, pos_def)
            assert kw_only == kw, (label, kw_only)
            assert str(sig.return_annotation) == ret, (label, sig.return_annotation)


def test_error_codes_and_http_status_are_frozen():
    from livingmemory.ports import errors as err

    expected = {
        "invalid_request": 400,
        "unauthenticated": 401,
        "permission_denied": 403,
        "not_found": 404,
        "conflict": 409,
        "idempotency_conflict": 409,
        "rate_limited": 429,
        "capability_unavailable": 503,
        "transient_failure": 503,
        "port_closed": 503,
        "transaction_boundary": 500,
        "data_integrity": 500,
    }
    for cls in (
        err.InvalidRequestError,
        err.AuthenticationError,
        err.PermissionDeniedError,
        err.NotFoundError,
        err.ConflictError,
        err.IdempotencyConflictError,
        err.RateLimitedError,
        err.CapabilityUnavailableError,
        err.TransientError,
        err.ClosedError,
        err.TransactionBoundaryError,
        err.DataIntegrityError,
    ):
        assert expected[cls.code] == cls.http_status, cls.__name__


# ---------------------------------------------------------------------------
# identity resolver contract
# ---------------------------------------------------------------------------
async def test_resolver_rejects_unknown_blank_and_revoked_tokens_identically():
    resolver = FakeIdentityResolver()
    resolver.register("tok-1", make_identity("a1"))
    for bad in ("tok-unknown", "", "   "):
        with pytest.raises(AuthenticationError):
            await resolver.resolve(bad)
    await resolver.revoke("token-a1")
    with pytest.raises(AuthenticationError):
        await resolver.resolve("tok-1")
    # revoke is idempotent
    await resolver.revoke("token-a1")


def test_authorize_is_synchronous_pure_403():
    resolver = FakeIdentityResolver()
    identity = make_identity("a1", spaces=(("s1", True, False), ("s2", False, True)))
    grant = resolver.authorize(identity, space_id="s1", need="read")
    assert grant.space_id == "s1"
    with pytest.raises(PermissionDeniedError):
        resolver.authorize(identity, space_id="s1", need="write")
    with pytest.raises(PermissionDeniedError):
        resolver.authorize(identity, space_id="s2", need="read")
    with pytest.raises(PermissionDeniedError):
        resolver.authorize(identity, space_id="missing", need="read")


def test_context_helpers_enforce_grants():
    identity = make_identity("a1", spaces=(("s1", True, True), ("s2", True, False)))
    ctx = make_ctx(identity)
    assert ctx.resolve_read_spaces(None) == ("s1", "s2")
    assert ctx.resolve_read_spaces(["s2"]) == ("s2",)
    assert ctx.resolve_write_space(None) == "s1"  # default space
    with pytest.raises(PermissionDeniedError):
        ctx.check_write("s2")
    with pytest.raises(PermissionDeniedError):
        ctx.resolve_read_spaces(["nope"])
    with pytest.raises(PermissionDeniedError):
        ctx.resolve_write_space("missing")


# ---------------------------------------------------------------------------
# document store contract
# ---------------------------------------------------------------------------
async def test_store_lifecycle_violation_raises_closed():
    store = FakeDocumentStore()
    with pytest.raises(ClosedError):
        await store.get(1)
    await store.initialize()
    assert (await store.get(1)) is None
    await store.close()
    with pytest.raises(ClosedError):
        await store.get(1)
    # initialize() after close() is legal (idempotent lifecycle)
    await store.initialize()
    await store.close()


async def test_store_upsert_get_and_fts_roundtrip():
    async with FakeStack() as stack:
        doc = MemoryDoc(
            doc_id="d-1",
            text="hello world",
            created_at=1000.0,
            updated_at=1000.0,
            space_id="shared:main",
        )
        mid = await stack.store.upsert(doc)
        row = await stack.store.get(mid)
        assert row is not None and row.text == "hello world"
        assert (await stack.store.get_by_doc_id("d-1")).memory_id == mid
        hits = await stack.store.search_fts("world", limit=5)
        assert [h.memory_id for h in hits] == [mid]
        ids = await stack.store.upsert_many([replace(doc, doc_id="d-2")])
        assert len(ids) == 1


async def test_store_update_fields_whitelist():
    async with FakeStack() as stack:
        doc = MemoryDoc(
            doc_id="d-1",
            text="t",
            created_at=1.0,
            updated_at=1.0,
            space_id="shared:main",
        )
        mid = await stack.store.upsert(doc)
        assert await stack.store.update_fields(mid, {"importance": 0.9}) is True
        assert (await stack.store.get(mid)).importance == 0.9
        with pytest.raises(InvalidRequestError):
            await stack.store.update_fields(mid, {"name": "nobody"})


async def test_store_delete_soft_and_hard():
    async with FakeStack() as stack:
        mid = await stack.store.upsert(
            MemoryDoc(
                doc_id="d-1",
                text="t",
                created_at=1.0,
                updated_at=1.0,
                space_id="shared:main",
            )
        )
        assert await stack.store.delete(mid) is True
        assert (await stack.store.get(mid)).status == "deleted"
        assert await stack.store.delete(mid, hard=True) is True
        assert await stack.store.get(mid) is None
        assert await stack.store.delete(999) is False


async def test_store_transaction_is_exclusive():
    store = FakeDocumentStore()
    await store.initialize()
    async with store.transaction() as handle:
        assert handle.active is True
        with pytest.raises(TransactionBoundaryError):
            async with store.transaction():
                pass
    assert handle.active is False
    # reusable after commit
    async with store.transaction():
        pass


async def test_vector_generation_metadata_amendment_a1():
    from livingmemory.ports import IndexMetadata

    async with FakeStack() as stack:
        meta = IndexMetadata(
            embedding_model="m",
            dimension=4,
            version="flat-idmap-v1",
            fingerprint="abc",
            generation=0,
            created_at=1.0,
        )
        g = await stack.store.create_vector_generation(meta)
        assert g >= 1
        await stack.store.update_vector_generation(
            g, state="building", built_count=3, total_count=10, last_memory_id=7
        )
        stored = await stack.store.get_vector_generation(g)
        assert stored.count == 3
        await stack.store.activate_vector_generation(g)
        active = await stack.store.get_vector_generation(None)
        assert active.generation == g and active.state == "active"
        listing = await stack.store.list_vector_generations(states=("active",))
        assert [m.generation for m in listing] == [g]
        with pytest.raises(ConflictError):
            await stack.store.delete_vector_generation(g)  # active row is refused
        await stack.store.update_vector_generation(g, state="retired")
        assert await stack.store.delete_vector_generation(g) is True


# ---------------------------------------------------------------------------
# M1.5 batch: migration-only DocumentStore methods (ADR-023, ports-contract
# §11 as clarified by A3)
# ---------------------------------------------------------------------------
async def test_store_import_legacy_rows_whitelist_columns_and_row_width():
    async with FakeStack() as stack:
        store = stack.store
        # a frozen core object is NOT a portable legacy table
        with pytest.raises(InvalidRequestError):
            await store.import_legacy_rows("documents", ("doc_id",), [("x",)])
        # unknown column (validated against the target table DDL)
        with pytest.raises(InvalidRequestError):
            await store.import_legacy_rows("graph_nodes", ("no_such_column",), [(1,)])
        # row width must equal the column count
        with pytest.raises(InvalidRequestError):
            await store.import_legacy_rows("graph_nodes", ("id", "node_key"), [(1,)])
        # happy path: plain INSERT, returns the inserted row count
        assert (
            await store.import_legacy_rows(
                "graph_nodes", ("id", "node_key"), [(1, "k1"), (2, "k2")]
            )
            == 2
        )
        assert [row["node_key"] for row in store.legacy_table("graph_nodes")] == [
            "k1",
            "k2",
        ]


async def test_store_import_legacy_rows_unique_conflict_rolls_back_whole_batch():
    async with FakeStack() as stack:
        store = stack.store
        await store.import_legacy_rows("graph_nodes", ("id", "node_key"), [(1, "k1")])
        with pytest.raises(ConflictError):
            await store.import_legacy_rows(
                "graph_nodes", ("id", "node_key"), [(2, "k2"), (3, "k1")]
            )
        # the whole batch was rolled back: row 2 never landed
        assert [row["id"] for row in store.legacy_table("graph_nodes")] == [1]


async def test_store_import_legacy_rows_accepts_dangling_references():
    """A3 #3: the migration import path must accept dangling references."""
    async with FakeStack() as stack:
        store = stack.store
        assert (
            await store.import_legacy_rows(
                "memory_atoms",
                ("id", "parent_memory_id", "content"),
                [(1, 9001, "orphan atom"), (2, 9002, "another orphan atom")],
            )
            == 2
        )
        rows = store.legacy_table("memory_atoms")
        assert [row["parent_memory_id"] for row in rows] == [9001, 9002]


async def test_store_rebuild_fts_table_row_count_and_idempotency():
    """A3 #1: every base-table row is indexable; re-running must not grow it."""
    async with FakeStack() as stack:
        store = stack.store
        await store.import_legacy_rows(
            "memory_atoms",
            ("id", "parent_memory_id", "content", "status"),
            [
                (1, 1, "alpha", "active"),
                (2, 2, "beta", "deleted"),
                (3, 3, "gamma", "active"),
            ],
        )
        # a frozen core FTS index is not a portable FTS table
        with pytest.raises(InvalidRequestError):
            await store.rebuild_fts_table("livingmemory_memories_fts")
        # no status / expires_at filter: every base row is indexed
        assert await store.rebuild_fts_table("memory_atoms_fts") == 3
        # repeatable: same total, no growth
        assert await store.rebuild_fts_table("memory_atoms_fts") == 3
        assert len(store.fts_index("memory_atoms_fts")) == 3
        assert [row_id for row_id, _content in store.fts_index("memory_atoms_fts")] == [
            1,
            2,
            3,
        ]


async def test_store_rebuild_fts_table_rebuilds_from_its_own_base_table():
    async with FakeStack() as stack:
        store = stack.store
        await store.import_legacy_rows(
            "graph_entries",
            ("id", "entry_key", "content", "edge_id"),
            [
                (1, "e1", "苏清沐 在 项目 LM-MCP 上工作", 1),
                (2, "e2", "悬空边引用条目：被引用的边不存在", 777),
            ],
        )
        # a dangling edge_id is imported (A3 #3) and does not block the rebuild
        assert await store.rebuild_fts_table("livingmemory_graph_entries_fts") == 2
        assert await store.rebuild_fts_table("livingmemory_graph_entries_fts") == 2
        assert len(store.fts_index("livingmemory_graph_entries_fts")) == 2
