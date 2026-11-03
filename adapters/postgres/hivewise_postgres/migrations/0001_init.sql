-- Hivewise Postgres schema, version 1: the tables the SQLite store reached in its three
-- versions, typed for Postgres, under row-level security from the start. A fresh adapter has
-- no earlier store to upgrade, so this one file runs in one transaction. Tables are
-- unqualified: they land in the migrating user's current_schema().
--
-- Datetimes are TIMESTAMPTZ. Each team record travels as its model_dump_json() in a JSONB
-- record_json, and the other columns are indexed copies of its fields. The columns an ORDER BY
-- sorts are COLLATE "C", so they sort by code point as SQLite's BINARY collation does, whatever
-- the database's locale. seq records insertion order where SQLite reads its rowid.
--
-- Row security: every table is ENABLEd and FORCEd, so the owner is under the policies too.
-- Its _write policy grants everything while hivewise.scopes is '*' (the store's own authority
-- after core's checks), and, the policies being permissive, every read with it. The tables a
-- reader-taking call (get, search, history) reads also have a _read policy that shows a
-- restricted setting, scopes joined by chr(31), only the rows of those scopes. With the
-- setting unset both policies are NULL and nothing is visible: fail closed.

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hivewise_app') THEN
    CREATE ROLE hivewise_app NOLOGIN;
  END IF;
END
$$;

CREATE TABLE meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE items (
  id                  TEXT COLLATE "C" PRIMARY KEY,
  core_json           JSONB NOT NULL,
  canonical           BYTEA NOT NULL,
  content_hash        TEXT NOT NULL,
  signature           TEXT,
  signer_key_id       TEXT,
  status              TEXT NOT NULL,
  kind                TEXT NOT NULL,
  scope               TEXT NOT NULL,
  project             TEXT,
  claim               TEXT NOT NULL,
  topics_json         JSONB NOT NULL,
  author_person_id    TEXT,
  valid_from          TIMESTAMPTZ NOT NULL,
  valid_to            TIMESTAMPTZ,
  trust               DOUBLE PRECISION NOT NULL,
  flags_json          JSONB NOT NULL,
  ingested_at         TIMESTAMPTZ,
  question_state_json JSONB,
  -- The claim's and topics' search_tokens joined by spaces: the words SQLite's unicode61
  -- tokenizer puts in items_fts, casefolded, NFKC-normalised, split at every character that is
  -- not a letter or number and with diacritics folded, none of which to_tsvector does on its
  -- own. search_tsv replaces items_fts.
  search_text         TEXT NOT NULL,
  search_tsv          TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple', search_text)) STORED
);
CREATE INDEX items_scope_status ON items(scope, status);
CREATE INDEX items_content_hash ON items(content_hash);
CREATE INDEX items_ingested_at ON items(ingested_at);
CREATE INDEX items_search ON items USING GIN (search_tsv);

CREATE TABLE links (
  seq     BIGSERIAL NOT NULL,
  from_id TEXT COLLATE "C" NOT NULL,
  type    TEXT COLLATE "C" NOT NULL,
  to_id   TEXT NOT NULL,
  PRIMARY KEY (from_id, type, to_id)
);
CREATE INDEX links_to ON links(to_id);

CREATE TABLE merged_sources (
  seq           BIGSERIAL NOT NULL,
  entry_id      TEXT PRIMARY KEY,
  target_id     TEXT NOT NULL,
  item_id       TEXT NOT NULL,
  author_json   JSONB NOT NULL,
  content_hash  TEXT NOT NULL,
  signer_key_id TEXT,
  ingested_at   TIMESTAMPTZ NOT NULL,
  source_json   JSONB NOT NULL
);
CREATE INDEX merged_sources_target ON merged_sources(target_id);
CREATE INDEX merged_sources_item ON merged_sources(item_id);

CREATE TABLE corroborations (
  seq           BIGSERIAL NOT NULL,
  entry_id      TEXT PRIMARY KEY,
  target_id     TEXT NOT NULL,
  person_id     TEXT NOT NULL,
  signer_key_id TEXT,
  ingested_at   TIMESTAMPTZ NOT NULL
);
CREATE INDEX corroborations_target ON corroborations(target_id);

CREATE TABLE audit (
  seq          BIGSERIAL PRIMARY KEY,
  time         TIMESTAMPTZ NOT NULL,
  actor        TEXT NOT NULL,
  on_behalf_of TEXT,
  action       TEXT NOT NULL,
  item_id      TEXT,
  related_id   TEXT
);
CREATE INDEX audit_item ON audit(item_id);

CREATE TABLE tombstones (
  keyed_hash TEXT COLLATE "C" PRIMARY KEY,
  item_id    TEXT NOT NULL,
  kind       TEXT NOT NULL,
  time       TIMESTAMPTZ NOT NULL
);

CREATE TABLE cursors (
  connector  TEXT NOT NULL,
  scope      TEXT NOT NULL,
  cursor     TEXT NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL,
  PRIMARY KEY (connector, scope)
);

CREATE TABLE persons (
  person_id   TEXT COLLATE "C" PRIMARY KEY,
  record_json JSONB NOT NULL
);

CREATE TABLE keys (
  key_id      TEXT PRIMARY KEY,
  person_id   TEXT NOT NULL,
  revoked_at  TIMESTAMPTZ,
  record_json JSONB NOT NULL
);
CREATE INDEX keys_person ON keys(person_id);

CREATE TABLE disputes (
  id          TEXT PRIMARY KEY,
  scope       TEXT NOT NULL,
  closed_at   TIMESTAMPTZ,
  record_json JSONB NOT NULL
);

CREATE TABLE dispute_items (
  dispute_id TEXT NOT NULL,
  item_id    TEXT NOT NULL,
  PRIMARY KEY (dispute_id, item_id)
);
CREATE INDEX dispute_items_item ON dispute_items(item_id);

CREATE TABLE votes (
  item_id      TEXT COLLATE "C" NOT NULL,
  principal_id TEXT COLLATE "C" NOT NULL,
  record_json  JSONB NOT NULL,
  PRIMARY KEY (item_id, principal_id)
);

CREATE TABLE notices (
  id           TEXT PRIMARY KEY,
  recipient    TEXT NOT NULL,
  dismissed_at TIMESTAMPTZ,
  record_json  JSONB NOT NULL
);
CREATE INDEX notices_recipient ON notices(recipient);

-- A token's secret is never stored, only its hash, inside record_json.
CREATE TABLE tokens (
  token_id    TEXT PRIMARY KEY,
  person_id   TEXT,
  owner       TEXT NOT NULL,
  revoked_at  TIMESTAMPTZ,
  record_json JSONB NOT NULL
);
CREATE INDEX tokens_person ON tokens(person_id);
CREATE INDEX tokens_owner ON tokens(owner);

-- Row security. items_vec, created with the embedding dimension in ensure_meta, gets the same.
ALTER TABLE meta ENABLE ROW LEVEL SECURITY;
ALTER TABLE meta FORCE ROW LEVEL SECURITY;
CREATE POLICY meta_write ON meta FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');

ALTER TABLE items ENABLE ROW LEVEL SECURITY;
ALTER TABLE items FORCE ROW LEVEL SECURITY;
CREATE POLICY items_write ON items FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');
CREATE POLICY items_read ON items FOR SELECT
  USING (scope = ANY (string_to_array(current_setting('hivewise.scopes', true), chr(31))));

ALTER TABLE links ENABLE ROW LEVEL SECURITY;
ALTER TABLE links FORCE ROW LEVEL SECURITY;
CREATE POLICY links_write ON links FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');
CREATE POLICY links_read ON links FOR SELECT
  USING (EXISTS (SELECT 1 FROM items i WHERE i.id = links.from_id));

ALTER TABLE merged_sources ENABLE ROW LEVEL SECURITY;
ALTER TABLE merged_sources FORCE ROW LEVEL SECURITY;
CREATE POLICY merged_sources_write ON merged_sources FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');
CREATE POLICY merged_sources_read ON merged_sources FOR SELECT
  USING (EXISTS (SELECT 1 FROM items i WHERE i.id = merged_sources.target_id));

ALTER TABLE corroborations ENABLE ROW LEVEL SECURITY;
ALTER TABLE corroborations FORCE ROW LEVEL SECURITY;
CREATE POLICY corroborations_write ON corroborations FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');
CREATE POLICY corroborations_read ON corroborations FOR SELECT
  USING (EXISTS (SELECT 1 FROM items i WHERE i.id = corroborations.target_id));

ALTER TABLE audit ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit FORCE ROW LEVEL SECURITY;
CREATE POLICY audit_write ON audit FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');
CREATE POLICY audit_read ON audit FOR SELECT
  USING (audit.item_id IS NOT NULL AND EXISTS (SELECT 1 FROM items i WHERE i.id = audit.item_id));

ALTER TABLE tombstones ENABLE ROW LEVEL SECURITY;
ALTER TABLE tombstones FORCE ROW LEVEL SECURITY;
CREATE POLICY tombstones_write ON tombstones FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');

ALTER TABLE cursors ENABLE ROW LEVEL SECURITY;
ALTER TABLE cursors FORCE ROW LEVEL SECURITY;
CREATE POLICY cursors_write ON cursors FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');

ALTER TABLE persons ENABLE ROW LEVEL SECURITY;
ALTER TABLE persons FORCE ROW LEVEL SECURITY;
CREATE POLICY persons_write ON persons FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');

ALTER TABLE keys ENABLE ROW LEVEL SECURITY;
ALTER TABLE keys FORCE ROW LEVEL SECURITY;
CREATE POLICY keys_write ON keys FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');

ALTER TABLE disputes ENABLE ROW LEVEL SECURITY;
ALTER TABLE disputes FORCE ROW LEVEL SECURITY;
CREATE POLICY disputes_write ON disputes FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');
CREATE POLICY disputes_read ON disputes FOR SELECT
  USING (scope = ANY (string_to_array(current_setting('hivewise.scopes', true), chr(31))));

ALTER TABLE dispute_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE dispute_items FORCE ROW LEVEL SECURITY;
CREATE POLICY dispute_items_write ON dispute_items FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');
CREATE POLICY dispute_items_read ON dispute_items FOR SELECT
  USING (EXISTS (SELECT 1 FROM disputes d WHERE d.id = dispute_items.dispute_id));

ALTER TABLE votes ENABLE ROW LEVEL SECURITY;
ALTER TABLE votes FORCE ROW LEVEL SECURITY;
CREATE POLICY votes_write ON votes FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');
CREATE POLICY votes_read ON votes FOR SELECT
  USING (EXISTS (SELECT 1 FROM items i WHERE i.id = votes.item_id));

ALTER TABLE notices ENABLE ROW LEVEL SECURITY;
ALTER TABLE notices FORCE ROW LEVEL SECURITY;
CREATE POLICY notices_write ON notices FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');

ALTER TABLE tokens ENABLE ROW LEVEL SECURITY;
ALTER TABLE tokens FORCE ROW LEVEL SECURITY;
CREATE POLICY tokens_write ON tokens FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');

-- Grants, after the tables. The migrating user owns them and may set the role; FORCE keeps
-- the owner under the policies too. The role grant runs only when the user cannot already
-- SET ROLE hivewise_app: from PostgreSQL 16 only a superuser or a holder of ADMIN OPTION on
-- hivewise_app may grant it (CREATEROLE is not enough), so a member owner, granted the role by
-- whoever created it, must not attempt the grant; a CREATEROLE user that created the role
-- itself holds ADMIN OPTION without the SET option, which is why 16 and later ask for SET; a
-- superuser passes both checks.
DO $$
BEGIN
  EXECUTE format('GRANT USAGE ON SCHEMA %I TO hivewise_app', current_schema());
  EXECUTE format(
    'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO hivewise_app',
    current_schema());
  EXECUTE format(
    'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO hivewise_app', current_schema());
  IF NOT pg_has_role(
    current_user,
    'hivewise_app',
    CASE WHEN current_setting('server_version_num')::int >= 160000 THEN 'SET' ELSE 'MEMBER' END
  ) THEN
    EXECUTE format('GRANT hivewise_app TO %I', current_user);
  END IF;
END
$$;
