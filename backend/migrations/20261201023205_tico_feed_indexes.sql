-- Tico's chat feed (backend/tico_feed.py) reads a person's day at a time: their live notices, newest first, and the
-- tasks they asked for that finished, in the order they finished. Each read is one range seek on its partial index,
-- with no temporary sort. Indexes only: no table change and no trigger.
CREATE INDEX IF NOT EXISTS messages_live_notices ON messages(recipient_id, created_at, id)
  WHERE kind='notice' AND deleted_at IS NULL AND hidden_at IS NULL AND superseded_at IS NULL;
CREATE INDEX IF NOT EXISTS tasks_requested_done ON tasks(requester_id, done_at, id)
  WHERE status='done' AND routine=0;
