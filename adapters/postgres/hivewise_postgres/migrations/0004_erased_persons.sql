-- Hivewise Postgres schema, version 4: the erased-persons set (rulings R10-1 and R10-2), as
-- SQLite's version 6 adds it. New table only; every row stays as it is. delete_person adds the
-- id it removes, put_person with recreate takes it out, and every write that would store an id
-- the set holds is refused. It holds ids only, never a name.
--
-- Row security as 0001_init.sql gives persons: ENABLEd and FORCEd, with one _write policy
-- under the '*' setting. No _read policy, since no reader-taking call reads it, and no GRANT:
-- grant_app_role grants every table of the schema on each open.

CREATE TABLE erased_persons (
  person_id TEXT COLLATE "C" PRIMARY KEY
);

ALTER TABLE erased_persons ENABLE ROW LEVEL SECURITY;
ALTER TABLE erased_persons FORCE ROW LEVEL SECURITY;
CREATE POLICY erased_persons_write ON erased_persons FOR ALL
  USING (current_setting('hivewise.scopes', true) = '*')
  WITH CHECK (current_setting('hivewise.scopes', true) = '*');
