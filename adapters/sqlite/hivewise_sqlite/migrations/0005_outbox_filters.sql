-- Hivewise SQLite schema, version 5: indexes for the outbox's filters. Indexes only; every row
-- stays as it is. Outbox rows are never pruned, so list_messages runs each filter in its query,
-- and each expression here is the one that query compares. recipients and included are JSON
-- arrays, matched through json_each; state is indexed since version 4.
CREATE INDEX IF NOT EXISTS outbox_notice ON outbox(json_extract(record_json, '$.notice_id'));
CREATE INDEX IF NOT EXISTS outbox_dispute ON outbox(json_extract(record_json, '$.dispute_id'));
CREATE INDEX IF NOT EXISTS outbox_source ON outbox(json_extract(record_json, '$.source'));
CREATE INDEX IF NOT EXISTS outbox_item ON outbox(json_extract(record_json, '$.item_id'));
CREATE INDEX IF NOT EXISTS outbox_sent_at ON outbox(sent_at);
