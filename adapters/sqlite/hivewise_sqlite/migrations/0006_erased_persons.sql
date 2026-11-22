-- Hivewise SQLite schema, version 6: the erased-persons set (rulings R10-1 and R10-2). New
-- table only; every row stays as it is. delete_person adds the id it removes, put_person with
-- recreate takes it out, and every write that would store an id the set holds is refused. It
-- holds ids only, never a name.
CREATE TABLE IF NOT EXISTS erased_persons (person_id TEXT PRIMARY KEY);
