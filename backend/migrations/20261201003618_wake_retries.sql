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

-- Each bot's newest wake by a person in a root that was not dropped (a moot one never reached it), whatever else
-- became of it (backend/wake_retry.py): a stopped run stays on its chat until a newer wake to that bot there replaces
-- it, read one index step per bot. `revision>=0` holds for every row and is written only by those reads, so no other
-- read of a root's wakes is planned onto this index.
CREATE INDEX IF NOT EXISTS message_deliveries_root_bot_wakes ON message_deliveries(root_id, recipient, created_at)
  WHERE recipient LIKE 'bot:%' AND mode IN ('queue','steer') AND cause='human' AND state<>'moot' AND revision>=0;

-- A bot's posts by the run they answer for (`refs.by_run`, else `refs.turn_id`), in seq order: whether a run replied
-- after a wake is read from its own few posts, never from the chat's history since (backend/wake_retry.REPLIES_SQL).
CREATE INDEX IF NOT EXISTS messages_reply_run ON messages(
  COALESCE(json_extract(refs,'$.by_run'), json_extract(refs,'$.turn_id')), seq
) WHERE sender_id LIKE 'bot:%' AND deleted_at IS NULL
  AND COALESCE(json_extract(refs,'$.by_run'), json_extract(refs,'$.turn_id')) IS NOT NULL;
