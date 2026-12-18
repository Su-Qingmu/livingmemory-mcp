"""Single source of SQLite DDL for the standalone LivingMemory store.

The four frozen objects (lm_schema_version, documents,
livingmemory_memories_fts, vector_index_generations) are copied verbatim from
docs/standalone/schema-v1-core.sql (M1 freeze; changes need an ADR revision).
Every other statement is ported unchanged, structurally, from the upstream
AstrBot plugin storage schema (schema.py / atom_store.py /
conversation_store.py / external_api_store.py).  All statements are idempotent
(IF NOT EXISTS).
"""
from __future__ import annotations

# ---------------------------------------------------------------------------
# Frozen core schema v1 (copied from docs/standalone/schema-v1-core.sql)
# ---------------------------------------------------------------------------
CORE_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS lm_schema_version (
        version     INTEGER PRIMARY KEY,
        applied_at  REAL    NOT NULL,
        checksum    TEXT    NOT NULL,
        note        TEXT
    )
    """
    ,
    """
    CREATE TABLE IF NOT EXISTS documents (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        doc_id           TEXT    NOT NULL UNIQUE,
        text             TEXT    NOT NULL,
        created_at       REAL    NOT NULL,
        updated_at       REAL    NOT NULL,
        space_id         TEXT,
        persona_id       TEXT,
        session_id       TEXT,
        importance       REAL    NOT NULL DEFAULT 0.5 CHECK (importance >= 0 AND importance <= 1),
        status           TEXT    NOT NULL DEFAULT 'active'
                                 CHECK (status IN ('active','archived','superseded','deleted')),
        access_count     INTEGER NOT NULL DEFAULT 0 CHECK (access_count >= 0),
        last_access_time REAL,
        superseded_by    INTEGER REFERENCES documents(id),
        superseded_at    REAL,
        valid_from       REAL,
        valid_to         REAL,
        tx_from          REAL    NOT NULL,
        tx_to            REAL,
        observed_at      REAL,
        origin           TEXT CHECK (origin IS NULL OR origin IN ('owner','agent','untrusted','system')),
        source_agent     TEXT,
        confidence       REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
        metadata         TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(metadata))
    )
    """
    ,
    """
    CREATE INDEX IF NOT EXISTS idx_documents_space_status ON documents(space_id, status, created_at DESC)
    """
    ,
    """
    CREATE INDEX IF NOT EXISTS idx_documents_status_created ON documents(status, created_at DESC)
    """
    ,
    """
    CREATE INDEX IF NOT EXISTS idx_documents_importance ON documents(importance)
    """
    ,
    """
    CREATE INDEX IF NOT EXISTS idx_documents_last_access ON documents(last_access_time)
    """
    ,
    """
    CREATE INDEX IF NOT EXISTS idx_documents_session ON documents(session_id) WHERE session_id IS NOT NULL
    """
    ,
    """
    CREATE INDEX IF NOT EXISTS idx_documents_persona ON documents(persona_id) WHERE persona_id IS NOT NULL
    """
    ,
    """
    CREATE INDEX IF NOT EXISTS idx_documents_superseded_by ON documents(superseded_by) WHERE superseded_by IS NOT NULL
    """
    ,
    """
    CREATE INDEX IF NOT EXISTS idx_documents_valid_to ON documents(valid_to) WHERE valid_to IS NOT NULL
    """
    ,
    """
    CREATE INDEX IF NOT EXISTS idx_documents_tx_to ON documents(tx_to) WHERE tx_to IS NOT NULL
    """
    ,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS livingmemory_memories_fts USING fts5(
        content,
        doc_id UNINDEXED,
        tokenize='unicode61'
    )
    """
    ,
    """
    CREATE TABLE IF NOT EXISTS vector_index_generations (
        generation        INTEGER PRIMARY KEY AUTOINCREMENT,
        embedding_model   TEXT    NOT NULL,
        dimension         INTEGER NOT NULL CHECK (dimension > 0),
        index_version     TEXT    NOT NULL,
        fingerprint       TEXT    NOT NULL,
        state             TEXT    NOT NULL CHECK (state IN ('building','active','retired','failed')),
        created_at        REAL    NOT NULL,
        activated_at      REAL,
        vector_updated_at REAL,
        built_count       INTEGER NOT NULL DEFAULT 0,
        total_count       INTEGER,
        last_memory_id    INTEGER,
        error             TEXT
    )
    """
    ,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_vector_generations_active
        ON vector_index_generations(state) WHERE state = 'active'
    """
    ,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_vector_generations_building_fp
        ON vector_index_generations(fingerprint) WHERE state = 'building'
    """
    ,
)

# ---------------------------------------------------------------------------
# Upstream tables ported without structural change
# ---------------------------------------------------------------------------

# Graph-memory schema: 4 tables, the entries FTS index and lookup indexes
# (upstream storage/schema.py GRAPH_SCHEMA_STATEMENTS, minus the runtime-only
# trigram nodes-FTS table which GraphStore creates after a capability check).
GRAPH_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS graph_nodes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        node_key TEXT NOT NULL UNIQUE,
        node_type TEXT NOT NULL,
        node_value TEXT NOT NULL,
        canonical_value TEXT NOT NULL,
        metadata TEXT DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """
    ,
    """
    CREATE TABLE IF NOT EXISTS graph_edges (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        edge_key TEXT NOT NULL UNIQUE,
        source_node_id INTEGER NOT NULL,
        target_node_id INTEGER NOT NULL,
        relation_type TEXT NOT NULL,
        source_memory_id INTEGER NOT NULL,
        weight REAL NOT NULL DEFAULT 1.0,
        confidence REAL NOT NULL DEFAULT 0.8,
        status TEXT NOT NULL DEFAULT 'active',
        metadata TEXT DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY(source_node_id) REFERENCES graph_nodes(id) ON DELETE CASCADE,
        FOREIGN KEY(target_node_id) REFERENCES graph_nodes(id) ON DELETE CASCADE
    )
    """
    ,
    """
    CREATE TABLE IF NOT EXISTS graph_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_key TEXT NOT NULL UNIQUE,
        source_memory_id INTEGER NOT NULL,
        session_id TEXT,
        persona_id TEXT,
        entry_type TEXT NOT NULL,
        relation_type TEXT,
        content TEXT NOT NULL,
        metadata TEXT DEFAULT '{}',
        edge_id INTEGER,
        vector_doc_id INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY(edge_id) REFERENCES graph_edges(id) ON DELETE CASCADE
    )
    """
    ,
    """
    CREATE TABLE IF NOT EXISTS graph_entry_nodes (
        entry_id INTEGER NOT NULL,
        node_id INTEGER NOT NULL,
        PRIMARY KEY(entry_id, node_id),
        FOREIGN KEY(entry_id) REFERENCES graph_entries(id) ON DELETE CASCADE,
        FOREIGN KEY(node_id) REFERENCES graph_nodes(id) ON DELETE CASCADE
    )
    """
    ,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS livingmemory_graph_entries_fts
    USING fts5(content, entry_id UNINDEXED, tokenize='unicode61')
    """
    ,
    "CREATE INDEX IF NOT EXISTS idx_graph_nodes_canonical ON graph_nodes(canonical_value)",
    "CREATE INDEX IF NOT EXISTS idx_graph_edges_memory_id ON graph_edges(source_memory_id)",
    "CREATE INDEX IF NOT EXISTS idx_graph_entries_memory_id ON graph_entries(source_memory_id)",
    "CREATE INDEX IF NOT EXISTS idx_graph_edges_source ON graph_edges(source_node_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_graph_edges_target ON graph_edges(target_node_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_graph_edges_status_weight ON graph_edges(status, weight DESC)",
    "CREATE INDEX IF NOT EXISTS idx_graph_entries_edge_id ON graph_entries(edge_id)",
)

# Atom store schema (upstream storage/atom_store.py initialize()).
ATOM_SCHEMA_STATEMENTS: tuple[str, ...] = (
    "PRAGMA foreign_keys = ON",
    """
    CREATE TABLE IF NOT EXISTS memory_atoms (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        parent_memory_id INTEGER NOT NULL,
        atom_type TEXT NOT NULL DEFAULT 'unknown',
        content TEXT NOT NULL,
        entities TEXT DEFAULT '[]',
        importance REAL NOT NULL DEFAULT 0.5,
        confidence REAL NOT NULL DEFAULT 0.7,
        created_at REAL NOT NULL,
        last_accessed_at REAL NOT NULL,
        last_reinforced_at REAL,
        event_time REAL,
        ttl_days REAL NOT NULL DEFAULT 30.0,
        expires_at REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        reinforcement_count INTEGER NOT NULL DEFAULT 0,
        decay_type TEXT NOT NULL DEFAULT 'exponential',
        session_id TEXT,
        persona_id TEXT,
        metadata TEXT DEFAULT '{}'
    )
    """
    ,
    "CREATE INDEX IF NOT EXISTS idx_atoms_parent ON memory_atoms(parent_memory_id)",
    "CREATE INDEX IF NOT EXISTS idx_atoms_status ON memory_atoms(status)",
    "CREATE INDEX IF NOT EXISTS idx_atoms_expires ON memory_atoms(expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_atoms_session ON memory_atoms(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_atoms_persona ON memory_atoms(persona_id)",
    """
    CREATE INDEX IF NOT EXISTS idx_atoms_scope_status
    ON memory_atoms(status, session_id, persona_id)
    """
    ,
    """
    CREATE INDEX IF NOT EXISTS idx_atoms_status_expires
    ON memory_atoms(status, expires_at)
    """
    ,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS memory_atoms_fts
    USING fts5(content, atom_id UNINDEXED, tokenize='unicode61')
    """
    ,
    """
    CREATE TABLE IF NOT EXISTS atom_store_fts_state (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """
    ,
)

# Conversation store schema (upstream storage/conversation_store.py).
CONVERSATION_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT UNIQUE NOT NULL,
        platform TEXT NOT NULL,
        created_at REAL NOT NULL,
        last_active_at REAL NOT NULL,
        message_count INTEGER DEFAULT 0,
        participants TEXT DEFAULT '[]',
        metadata TEXT DEFAULT '{}'
    )
    """
    ,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        sender_id TEXT NOT NULL,
        sender_name TEXT,
        group_id TEXT,
        platform TEXT,
        timestamp REAL NOT NULL,
        metadata TEXT DEFAULT '{}',
        FOREIGN KEY (session_id) REFERENCES sessions(session_id)
    )
    """
    ,
    "CREATE INDEX IF NOT EXISTS idx_session_id ON sessions(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_last_active ON sessions(last_active_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_msg_session ON messages(session_id, timestamp DESC)",
    "CREATE INDEX IF NOT EXISTS idx_msg_sender ON messages(session_id, sender_id, timestamp DESC)",
    "CREATE INDEX IF NOT EXISTS idx_msg_timestamp ON messages(timestamp DESC)",
)

# Memory source provenance (upstream core/managers/memory_engine.py).
MEMORY_SOURCE_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS memory_sources (
        memory_id INTEGER PRIMARY KEY,
        source_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """
    ,
)

# User profile tables (upstream storage/schema.py PROFILE_SCHEMA_STATEMENTS).
PROFILE_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS memory_profiles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scope TEXT NOT NULL,
        persona_id TEXT,
        profile_json TEXT NOT NULL DEFAULT '{}',
        pending_json TEXT NOT NULL DEFAULT '[]',
        version INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        UNIQUE(scope, persona_id)
    )
    """
    ,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_profiles_scope_persona
    ON memory_profiles(scope, COALESCE(persona_id, ''))
    """
    ,
    """
    CREATE TABLE IF NOT EXISTS memory_profile_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        profile_id INTEGER NOT NULL,
        version INTEGER NOT NULL,
        profile_json TEXT NOT NULL,
        changed_fields TEXT NOT NULL DEFAULT '[]',
        evidence_memory_ids TEXT NOT NULL DEFAULT '[]',
        source TEXT NOT NULL DEFAULT 'reflection',
        created_at REAL NOT NULL,
        FOREIGN KEY(profile_id) REFERENCES memory_profiles(id) ON DELETE CASCADE
    )
    """
    ,
    """
    CREATE INDEX IF NOT EXISTS idx_profile_history_profile
    ON memory_profile_history(profile_id, created_at DESC)
    """
    ,
)

# External memory API schema (upstream storage/schema.py
# EXTERNAL_API_SCHEMA_STATEMENTS).
EXTERNAL_API_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS external_api_keys (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        key_prefix TEXT NOT NULL,
        key_hash TEXT NOT NULL UNIQUE,
        scopes TEXT NOT NULL DEFAULT '["read"]',
        allowed_personas TEXT,
        allowed_scopes TEXT,
        rate_limit_per_min INTEGER NOT NULL DEFAULT 60,
        write_limit_per_min INTEGER NOT NULL DEFAULT 20,
        created_at REAL NOT NULL,
        last_used_at REAL,
        revoked_at REAL
    )
    """
    ,
    """
    CREATE TABLE IF NOT EXISTS external_api_idempotency (
        idempotency_key TEXT PRIMARY KEY,
        memory_id INTEGER NOT NULL,
        created_at REAL NOT NULL
    )
    """
    ,
    "CREATE INDEX IF NOT EXISTS idx_external_api_keys_prefix ON external_api_keys(key_prefix)",
    "CREATE INDEX IF NOT EXISTS idx_external_api_idempotency_created ON external_api_idempotency(created_at)",
)

# Version bookkeeping tables used by upstream tooling
# (upstream storage/schema.py DB_VERSION_SCHEMA_STATEMENTS /
# MIGRATION_STATUS_SCHEMA_STATEMENTS).
DB_VERSION_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS db_version (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        version INTEGER NOT NULL,
        description TEXT,
        migrated_at TEXT NOT NULL,
        migration_duration_seconds REAL
    )
    """
    ,
)

MIGRATION_STATUS_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS migration_status (
        key TEXT PRIMARY KEY,
        value TEXT,
        updated_at TEXT
    )
    """
    ,
)

# Statement groups applied by runtime initialize() (all idempotent).
RUNTIME_SCHEMA_STATEMENT_GROUPS: tuple[tuple[str, ...], ...] = (
    CORE_SCHEMA_STATEMENTS,
    GRAPH_SCHEMA_STATEMENTS,
    ATOM_SCHEMA_STATEMENTS,
    CONVERSATION_SCHEMA_STATEMENTS,
    MEMORY_SOURCE_SCHEMA_STATEMENTS,
    PROFILE_SCHEMA_STATEMENTS,
    EXTERNAL_API_SCHEMA_STATEMENTS,
    DB_VERSION_SCHEMA_STATEMENTS,
    MIGRATION_STATUS_SCHEMA_STATEMENTS,
)

RUNTIME_SCHEMA_STATEMENTS: tuple[str, ...] = tuple(
    statement
    for group in RUNTIME_SCHEMA_STATEMENT_GROUPS
    for statement in group
)

__all__ = [
    "CORE_SCHEMA_STATEMENTS",
    "GRAPH_SCHEMA_STATEMENTS",
    "ATOM_SCHEMA_STATEMENTS",
    "CONVERSATION_SCHEMA_STATEMENTS",
    "MEMORY_SOURCE_SCHEMA_STATEMENTS",
    "PROFILE_SCHEMA_STATEMENTS",
    "EXTERNAL_API_SCHEMA_STATEMENTS",
    "DB_VERSION_SCHEMA_STATEMENTS",
    "MIGRATION_STATUS_SCHEMA_STATEMENTS",
    "RUNTIME_SCHEMA_STATEMENTS",
]
