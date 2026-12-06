-- `tasks.origin_thread_id`: the person's Assistant thread (a personal `assistant` room) the task was made from, so its
-- report back goes there and the thread can list its tasks. Only task_create sets it, from the Assistant's own turn, a
-- confirmed card or the parent task; no request body reaches it. Earlier tasks keep NULL, read as the person's Main.
ALTER TABLE tasks ADD COLUMN origin_thread_id TEXT;
CREATE INDEX IF NOT EXISTS tasks_origin_thread ON tasks(origin_thread_id) WHERE origin_thread_id IS NOT NULL;
