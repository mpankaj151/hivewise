-- Hivewise SQLite schema, version 4: team sources' states, the notifier's outbox and a team
-- source's needs-review bucket. New tables only; every earlier row stays as it is. Each record
-- travels as its model_dump_json() in record_json, and the other columns are indexed copies of
-- its fields. An outbox row holds ids and times only, never text. Datetimes are ISO 8601 UTC
-- strings.
CREATE TABLE IF NOT EXISTS source_states (
  name        TEXT PRIMARY KEY,
  record_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox (
  id          TEXT PRIMARY KEY,
  state       TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  sent_at     TEXT,
  record_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_state ON outbox(state);

CREATE TABLE IF NOT EXISTS needs_review (
  id          TEXT PRIMARY KEY,
  source      TEXT NOT NULL,
  scope       TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  record_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS needs_review_source ON needs_review(source);
