-- GET /api/v2/notes?waiting=true for every bot (backend/task_list_routes.py), newest first: it reads the waiting notes,
-- not every note ever settled or cancelled. notes_waiting starts with to_actor, so it serves one bot's.
CREATE INDEX IF NOT EXISTS notes_waiting_created
  ON notes(created_at DESC, id DESC)
  WHERE canceled_at IS NULL AND settled_at IS NULL;
