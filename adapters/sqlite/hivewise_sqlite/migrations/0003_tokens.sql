-- Hivewise SQLite schema, version 3: agent and bot tokens. A new table only; every earlier row
-- stays as it is. Each record travels as its model_dump_json() in record_json, and the other
-- columns are indexed copies of its fields. A token's secret is never stored, only its hash.
-- Datetimes are ISO 8601 UTC strings.
CREATE TABLE IF NOT EXISTS tokens (
  token_id    TEXT PRIMARY KEY,
  person_id   TEXT,
  owner       TEXT NOT NULL,
  revoked_at  TEXT,
  record_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tokens_person ON tokens(person_id);
CREATE INDEX IF NOT EXISTS tokens_owner ON tokens(owner);
