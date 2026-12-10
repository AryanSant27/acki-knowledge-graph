-- acki_kg schema, version 7 (v7: entity merges; v6: provenance.said_at; v4: labels.source; v3: review_log; v2: INSERT OR REPLACE guards, provenance delete guard). Applied by Store when schema_version is absent or older; idempotent.

CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

-- seq is an explicit rowid alias so FTS external-content rowids survive VACUUM.
CREATE TABLE IF NOT EXISTS nodes (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('Session','Decision','Observation','Alternative','Evidence','Artifact','Entity','Task')),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'unverified' CHECK (status IN ('unverified','supported','validated','rejected','superseded')),
    confidence REAL CHECK (confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
    needs_human INTEGER NOT NULL DEFAULT 0 CHECK (needs_human IN (0, 1)),
    confirmed_in_session INTEGER NOT NULL DEFAULT 0 CHECK (confirmed_in_session IN (0, 1)),
    corroborating_turns INTEGER NOT NULL DEFAULT 0 CHECK (corroborating_turns >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    merged_into TEXT  -- an Entity merged into another one points at it; nothing else moves
);
CREATE INDEX IF NOT EXISTS idx_nodes_project_status ON nodes(project_id, status);

CREATE TABLE IF NOT EXISTS edges (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    src_id TEXT NOT NULL REFERENCES nodes(id),
    type TEXT NOT NULL CHECK (type IN ('MADE_IN','CONSIDERED','SUPPORTED_BY','AFFECTS','IMPLEMENTED_IN','SUPERSEDES','REFERENCES')),
    dst_id TEXT NOT NULL REFERENCES nodes(id),
    status TEXT NOT NULL DEFAULT 'unverified' CHECK (status IN ('unverified','supported','validated','rejected','superseded')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src_id);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst_id);

-- record_id is a node id (n_...) or an edge id (e_...).
CREATE TABLE IF NOT EXISTS provenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_uuid TEXT NOT NULL,
    quote TEXT NOT NULL,
    extractor_run_id TEXT,
    said_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_provenance_record ON provenance(record_id);

CREATE TABLE IF NOT EXISTS status_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_status_history_record ON status_history(record_id);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    record_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    at TEXT NOT NULL,
    detail TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingest_cursor (
    session_id TEXT PRIMARY KEY,
    line_no INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS session_queue (
    session_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    transcript_path TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','done')),
    enqueued_at TEXT NOT NULL,
    done_at TEXT
);

CREATE TABLE IF NOT EXISTS labels (
    record_id TEXT PRIMARY KEY,
    label TEXT NOT NULL CHECK (label IN ('correct','wrong','noise')),
    at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'sample' CHECK (source IN ('sample','audit'))
);

-- One row per reviewed node: fingerprint of the evidence the AI reviewer saw (bounds re-review).
CREATE TABLE IF NOT EXISTS review_log (
    record_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings_override (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Append-only logs.
CREATE TRIGGER IF NOT EXISTS status_history_no_update BEFORE UPDATE ON status_history
BEGIN SELECT RAISE(ABORT, 'status_history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS status_history_no_delete BEFORE DELETE ON status_history
BEGIN SELECT RAISE(ABORT, 'status_history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;

-- BEFORE INSERT guards close the INSERT OR REPLACE bypass: REPLACE deletes the
-- conflicting row without firing DELETE triggers (recursive_triggers is off).
CREATE TRIGGER IF NOT EXISTS status_history_no_replace BEFORE INSERT ON status_history
WHEN NEW.id IS NOT NULL AND EXISTS (SELECT 1 FROM status_history WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'status_history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_replace BEFORE INSERT ON events
WHEN NEW.id IS NOT NULL AND EXISTS (SELECT 1 FROM events WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;

-- Provenance is never deleted (nothing in the store is deleted).
CREATE TRIGGER IF NOT EXISTS provenance_no_delete BEFORE DELETE ON provenance
BEGIN SELECT RAISE(ABORT, 'provenance rows are never deleted'); END;
CREATE TRIGGER IF NOT EXISTS provenance_no_replace BEFORE INSERT ON provenance
WHEN NEW.id IS NOT NULL AND EXISTS (SELECT 1 FROM provenance WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'provenance rows are never replaced'); END;

-- Full-text index over node title + body (external content, kept in sync by triggers).
CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(
    title, body, content='nodes', content_rowid='seq', tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS nodes_fts_ai AFTER INSERT ON nodes BEGIN
    INSERT INTO nodes_fts(rowid, title, body) VALUES (new.seq, new.title, new.body);
END;
CREATE TRIGGER IF NOT EXISTS nodes_fts_ad AFTER DELETE ON nodes BEGIN
    INSERT INTO nodes_fts(nodes_fts, rowid, title, body) VALUES ('delete', old.seq, old.title, old.body);
END;
CREATE TRIGGER IF NOT EXISTS nodes_fts_au AFTER UPDATE OF title, body ON nodes BEGIN
    INSERT INTO nodes_fts(nodes_fts, rowid, title, body) VALUES ('delete', old.seq, old.title, old.body);
    INSERT INTO nodes_fts(rowid, title, body) VALUES (new.seq, new.title, new.body);
END;

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL,
    root TEXT,
    last_seen TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_record ON events(record_id, id);

CREATE TABLE IF NOT EXISTS entity_matches (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    node_id TEXT NOT NULL REFERENCES nodes(id),
    target_id TEXT NOT NULL REFERENCES nodes(id),
    status TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','confirmed','rejected')),
    session_id TEXT NOT NULL,
    quote TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    UNIQUE (node_id, target_id)
);

-- every node id with the id it resolves to after merges
CREATE VIEW IF NOT EXISTS canonical_nodes AS
WITH RECURSIVE c(id, root) AS (
    SELECT id, id FROM nodes WHERE merged_into IS NULL
    UNION ALL
    SELECT n.id, c.root FROM nodes n JOIN c ON n.merged_into = c.id
)
SELECT id, root FROM c;

-- edges as readers see them; a relationship a merge turned into a self-loop is hidden
CREATE VIEW IF NOT EXISTS graph_edges AS
SELECT e.id, e.project_id, a.root AS src_id, e.type, b.root AS dst_id, e.status, e.created_at, e.updated_at
FROM edges e JOIN canonical_nodes a ON a.id = e.src_id JOIN canonical_nodes b ON b.id = e.dst_id
WHERE a.root != b.root OR e.src_id = e.dst_id;
