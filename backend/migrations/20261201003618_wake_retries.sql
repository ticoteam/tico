-- A person's Retry of a wake whose run stopped before replying (backend/wake_retry.py): one row per stopped run,
-- keyed by that run, so two clicks (whatever their Idempotency-Keys) claim it once and the second reads the first's
-- outcome. A replacement run that also stops is a new run, with its own row.
CREATE TABLE IF NOT EXISTS wake_retries (
  attempt_id TEXT PRIMARY KEY,
  wake_id TEXT NOT NULL,
  job_id TEXT NOT NULL,
  bot_id TEXT NOT NULL,
  actor TEXT NOT NULL,
  outcome TEXT NOT NULL,
  created_at TEXT NOT NULL
);

-- Each bot's newest wake by a person in a root, whatever became of it (backend/wake_retry.py): a stopped run stays on
-- its chat until a newer wake to that bot there replaces it, read one index step per bot. `revision>=0` holds for every
-- row and is written only by those reads, so no other read of a root's wakes is planned onto this index.
CREATE INDEX IF NOT EXISTS message_deliveries_root_bot_wakes ON message_deliveries(root_id, recipient, created_at)
  WHERE recipient LIKE 'bot:%' AND mode IN ('queue','steer') AND cause='human' AND revision>=0;
