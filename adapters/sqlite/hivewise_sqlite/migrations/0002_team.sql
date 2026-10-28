-- Hivewise SQLite schema, version 2: the team records. New tables only; every version 1 row
-- stays as it is. Each record travels as its model_dump_json() in record_json, and the other
-- columns are indexed copies of its fields. Datetimes are ISO 8601 UTC strings.
CREATE TABLE IF NOT EXISTS persons (
  person_id   TEXT PRIMARY KEY,
  record_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS keys (
  key_id      TEXT PRIMARY KEY,
  person_id   TEXT NOT NULL,
  revoked_at  TEXT,
  record_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS keys_person ON keys(person_id);

CREATE TABLE IF NOT EXISTS disputes (
  id          TEXT PRIMARY KEY,
  scope       TEXT NOT NULL,
  closed_at   TEXT,
  record_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dispute_items (
  dispute_id TEXT NOT NULL,
  item_id    TEXT NOT NULL,
  PRIMARY KEY (dispute_id, item_id)
);
CREATE INDEX IF NOT EXISTS dispute_items_item ON dispute_items(item_id);

CREATE TABLE IF NOT EXISTS votes (
  item_id      TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  record_json  TEXT NOT NULL,
  PRIMARY KEY (item_id, principal_id)
);

CREATE TABLE IF NOT EXISTS notices (
  id           TEXT PRIMARY KEY,
  recipient    TEXT NOT NULL,
  dismissed_at TEXT,
  record_json  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS notices_recipient ON notices(recipient);
