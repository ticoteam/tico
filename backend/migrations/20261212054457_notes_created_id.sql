-- Ordered scan index for GET /api/v2/notes (`ORDER BY n.created_at DESC, n.id DESC LIMIT ?`).
CREATE INDEX IF NOT EXISTS notes_created_id ON notes(created_at DESC, id DESC);
