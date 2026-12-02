-- The company-wide file library (backend/file_library.py `scan`) pages active files newest first with no bot or task to
-- lead an index, so it sorted the whole table for each chunk. This index reads them in order and seeks a page's cursor.
CREATE INDEX IF NOT EXISTS bot_files_active_recent ON bot_files(last_activity_at DESC, id DESC)
  WHERE archived=0 AND state<>'deleted';
