-- The Library's background pass (backend/file_library.py backfill) looks each time for files whose words are not read
-- yet: only those rows are in this index, so a pass with nothing to read scans none of the others.
CREATE INDEX IF NOT EXISTS file_text_state_pending ON file_text_state(version, file_id) WHERE version <= 0;
-- An agent's last attempt that ended on a usage limit (backend/execution_limits.py LAST_LIMIT_SQL, whose WHERE these
-- terms repeat word for word). A result that is not JSON is left out rather than failing the write that saves it.
CREATE INDEX IF NOT EXISTS attempts_bot_limited_finished ON attempts(bot_id, finished_at DESC)
  WHERE state IN ('failed', 'interrupted')
    AND finished_at IS NOT NULL
    AND CASE WHEN json_valid(result) THEN json_extract(result, '$.limited') END = 1
    AND CASE WHEN json_valid(result) THEN json_extract(result, '$.check') END IS NULL;
