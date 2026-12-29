-- Settings > History (backend/history_log.py) reads the newest N rows per source ordered by (created_at DESC, id DESC).
-- Without id in the key, SQLite fell back to temp B-tree sorts or multi-index scans across the whole table.
-- Index only: no table change and no trigger.
CREATE INDEX IF NOT EXISTS attempts_created_id ON attempts(created_at, id);
CREATE INDEX IF NOT EXISTS history_events_kind_created_id ON history_events(subject_type, kind, created_at, id);
CREATE INDEX IF NOT EXISTS events_action_created_id ON events(action, created_at, id);
