-- Hivewise SQLite schema, version 1. Datetimes are ISO 8601 UTC strings.
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
  id                  TEXT PRIMARY KEY,
  core_json           TEXT NOT NULL,
  canonical           BLOB NOT NULL,
  content_hash        TEXT NOT NULL,
  signature           TEXT,
  signer_key_id       TEXT,
  status              TEXT NOT NULL,
  kind                TEXT NOT NULL,
  scope               TEXT NOT NULL,
  project             TEXT,
  claim               TEXT NOT NULL,
  topics_json         TEXT NOT NULL,
  author_person_id    TEXT,
  valid_from          TEXT NOT NULL,
  valid_to            TEXT,
  trust               REAL NOT NULL,
  flags_json          TEXT NOT NULL,
  ingested_at         TEXT,
  question_state_json TEXT
);
CREATE INDEX IF NOT EXISTS items_scope_status ON items(scope, status);
CREATE INDEX IF NOT EXISTS items_content_hash ON items(content_hash);
CREATE INDEX IF NOT EXISTS items_ingested_at ON items(ingested_at);

CREATE TABLE IF NOT EXISTS links (
  from_id TEXT NOT NULL,
  type    TEXT NOT NULL,
  to_id   TEXT NOT NULL,
  PRIMARY KEY (from_id, type, to_id)
);
CREATE INDEX IF NOT EXISTS links_to ON links(to_id);

CREATE TABLE IF NOT EXISTS merged_sources (
  entry_id      TEXT PRIMARY KEY,
  target_id     TEXT NOT NULL,
  item_id       TEXT NOT NULL,
  author_json   TEXT NOT NULL,
  content_hash  TEXT NOT NULL,
  signer_key_id TEXT,
  ingested_at   TEXT NOT NULL,
  source_json   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS merged_sources_target ON merged_sources(target_id);
CREATE INDEX IF NOT EXISTS merged_sources_item ON merged_sources(item_id);

CREATE TABLE IF NOT EXISTS corroborations (
  entry_id      TEXT PRIMARY KEY,
  target_id     TEXT NOT NULL,
  person_id     TEXT NOT NULL,
  signer_key_id TEXT,
  ingested_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS corroborations_target ON corroborations(target_id);

CREATE TABLE IF NOT EXISTS audit (
  seq          INTEGER PRIMARY KEY AUTOINCREMENT,
  time         TEXT NOT NULL,
  actor        TEXT NOT NULL,
  on_behalf_of TEXT,
  action       TEXT NOT NULL,
  item_id      TEXT,
  related_id   TEXT
);
CREATE INDEX IF NOT EXISTS audit_item ON audit(item_id);

CREATE TABLE IF NOT EXISTS tombstones (
  keyed_hash TEXT PRIMARY KEY,
  item_id    TEXT NOT NULL,
  kind       TEXT NOT NULL,
  time       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cursors (
  connector  TEXT NOT NULL,
  scope      TEXT NOT NULL,
  cursor     TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (connector, scope)
);

CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
  id UNINDEXED,
  claim,
  topics,
  tokenize = 'unicode61'
);
-- Persistent FTS5 option: a delete removes the row's terms from the index segments instead of
-- appending a delete marker, so erased words do not stay in items_fts_data.
INSERT INTO items_fts(items_fts, rank) VALUES('secure-delete', 1);
