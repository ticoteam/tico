-- What a create_task step with `reuse` filed a task under (backend/automation_actions.py `_create_task`): each break key
-- (`kind` alarm, release, ...) with its value, and each event it already took (`kind` '#event'), so a later call for the
-- same break comments on the open task once instead of filing another.
CREATE TABLE IF NOT EXISTS automation_task_keys(
  automation_id TEXT NOT NULL,
  task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  value TEXT NOT NULL,
  PRIMARY KEY(automation_id, task_id, kind, value)
);
CREATE INDEX IF NOT EXISTS automation_task_keys_task ON automation_task_keys(task_id);
CREATE INDEX IF NOT EXISTS automation_task_keys_value ON automation_task_keys(automation_id, kind, value);
