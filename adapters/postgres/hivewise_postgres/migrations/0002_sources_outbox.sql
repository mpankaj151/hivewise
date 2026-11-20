-- Hivewise Postgres schema, version 2: team sources' states, the notifier's outbox and a team
-- source's needs-review bucket, as SQLite's version 4 adds them. New tables only; every
-- earlier row stays as it is. Each record travels as its model_dump_json() in a JSONB
-- record_json, and the other columns are indexed copies of its fields. An outbox row holds ids
-- and times only, never text. The listings sort in Python, so no column needs COLLATE "C".
--
-- Row security as 0001_init.sql gives notices: ENABLEd and FORCEd, with one _write policy
-- under the '*' setting. needs_review also has a _read policy keyed on its scope, as
-- disputes_read is, so a restricted setting reads only the chunks of its scopes. No GRANT:
-- grant_app_role grants every table of the schema on each open.

CREATE TABLE source_states (
  name        TEXT PRIMARY KEY,
  record_json JSONB NOT NULL
);

CREATE TABLE outbox (
  id          TEXT PRIMARY KEY,
  state       TEXT NOT NULL,
  created_at  TIMESTAMPTZ NOT NULL,
  sent_at     TIMESTAMPTZ,
  record_json JSONB NOT NULL
);
CREATE INDEX outbox_state ON outbox(state);

CREATE TABLE needs_review (
  id          TEXT PRIMARY KEY,
  source      TEXT NOT NULL,
  scope       TEXT NOT NULL,
  created_at  TIMESTAMPTZ NOT NULL,
  record_json JSONB NOT NULL
);
CREATE INDEX needs_review_source ON needs_review(source);

ALTER TABLE source_states ENABLE ROW LEVEL SECURITY;
ALTER TABLE source_states FORCE ROW LEVEL SECURITY;
CREATE POLICY source_states_write ON source_states FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');

ALTER TABLE outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE outbox FORCE ROW LEVEL SECURITY;
CREATE POLICY outbox_write ON outbox FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');

ALTER TABLE needs_review ENABLE ROW LEVEL SECURITY;
ALTER TABLE needs_review FORCE ROW LEVEL SECURITY;
CREATE POLICY needs_review_write ON needs_review FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');
CREATE POLICY needs_review_read ON needs_review FOR SELECT
  USING (scope = ANY (string_to_array(current_setting('hivewise.scopes', true), chr(31))));
