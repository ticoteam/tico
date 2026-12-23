-- The Log's doc changes (backend/history_log.py _shared_change_sources), newest first: a page reads and checks its own
-- rows. A doc's version holds its whole body, so ordering them without this read every body there is.
CREATE INDEX IF NOT EXISTS doc_versions_newest ON doc_versions(created_at, doc_id);
