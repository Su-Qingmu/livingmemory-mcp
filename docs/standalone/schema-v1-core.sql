-- LivingMemory standalone - frozen core schema v1 (M1)
-- Owner: lead architect.  W1 implements DDL + versioned migrations FROM this
-- file; changes require an ADR revision.  All time columns are UTC epoch
-- seconds (REAL); NULL means unknown / unbounded.
--
-- Frozen objects (4): lm_schema_version, documents, livingmemory_memories_fts,
-- vector_index_generations.  Every other table (memory_atoms, graph_*,
-- sessions, messages, memory_sources, profiles, identity, reflection_tasks...)
-- is ported from the upstream plugin schema by W1 without semantic change.

-- 1) versioned migration ledger -------------------------------------------
CREATE TABLE IF NOT EXISTS lm_schema_version (
    version     INTEGER PRIMARY KEY,
    applied_at  REAL    NOT NULL,
    checksum    TEXT    NOT NULL,   -- sha256 hex of the migration source
    note        TEXT
);

-- 2) documents: the authoritative memory row ------------------------------
-- Replaces the host AstrBot FAISS DocumentStorage / SQLAlchemy table.
-- High-frequency filters are physical columns (ADR-008); metadata keeps the
-- remaining JSON for upstream compatibility (json_extract still works).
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
    valid_from       REAL,          -- valid time: fact holds in the world
    valid_to         REAL,          -- NULL = still valid
    tx_from          REAL    NOT NULL,   -- transaction time: system recorded it
    tx_to            REAL,          -- NULL = current version
    observed_at      REAL,
    origin           TEXT CHECK (origin IS NULL OR origin IN ('owner','agent','untrusted','system')),
    source_agent     TEXT,
    confidence       REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    metadata         TEXT    NOT NULL DEFAULT '{}' CHECK (json_valid(metadata))
);

CREATE INDEX IF NOT EXISTS idx_documents_space_status ON documents(space_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_documents_status_created ON documents(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_documents_importance ON documents(importance);
CREATE INDEX IF NOT EXISTS idx_documents_last_access ON documents(last_access_time);
CREATE INDEX IF NOT EXISTS idx_documents_session ON documents(session_id) WHERE session_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_documents_persona ON documents(persona_id) WHERE persona_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_documents_superseded_by ON documents(superseded_by) WHERE superseded_by IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_documents_valid_to ON documents(valid_to) WHERE valid_to IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_documents_tx_to ON documents(tx_to) WHERE tx_to IS NOT NULL;

-- 3) memories full-text index ---------------------------------------------
-- Name/columns kept identical to upstream bm25_retriever.py so the
-- copy-on-extract retriever works unchanged.  rowid = documents.id.
-- content = preprocessed text (jieba tokens + CJK bigrams), written by the
-- storage layer inside the same transaction as the document; no triggers.
CREATE VIRTUAL TABLE IF NOT EXISTS livingmemory_memories_fts USING fts5(
    content,
    doc_id UNINDEXED,
    tokenize='unicode61'
);

-- 4) vector index generations (ADR-017) -----------------------------------
-- One row per FAISS generation.  At most one 'active' row, at most one
-- 'building' row per fingerprint.  Checkpoint columns make rebuild resumable.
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
    last_memory_id    INTEGER,          -- rebuild checkpoint cursor
    error             TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_vector_generations_active
    ON vector_index_generations(state) WHERE state = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS ux_vector_generations_building_fp
    ON vector_index_generations(fingerprint) WHERE state = 'building';
