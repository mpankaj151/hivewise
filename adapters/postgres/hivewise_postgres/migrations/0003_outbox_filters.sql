-- Hivewise Postgres schema, version 3: indexes for the outbox's filters, as SQLite's version 5
-- adds them. Indexes only; every row stays as it is. Outbox rows are never pruned, so
-- list_messages runs each filter in its query, and each expression here is the one that query
-- compares: btree for a key's text, GIN for an array's `?`. state is indexed since version 2.
--
-- No GRANT and no policy: the table's row security is 0002_sources_outbox.sql's, and
-- grant_app_role grants every table of the schema on each open.

CREATE INDEX outbox_notice ON outbox ((record_json->>'notice_id'));
CREATE INDEX outbox_dispute ON outbox ((record_json->>'dispute_id'));
CREATE INDEX outbox_source ON outbox ((record_json->>'source'));
CREATE INDEX outbox_item ON outbox ((record_json->>'item_id'));
CREATE INDEX outbox_recipients ON outbox USING gin ((record_json->'recipients'));
CREATE INDEX outbox_included ON outbox USING gin ((record_json->'included'));
CREATE INDEX outbox_sent_at ON outbox (sent_at);
