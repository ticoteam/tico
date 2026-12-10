-- Per-person opt-in to receive a task's "Done:" notice in Inbox when a pipeline or routine task finishes.
CREATE TABLE IF NOT EXISTS task_notify_done (
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (task_id, actor)
);
CREATE INDEX IF NOT EXISTS task_notify_done_actor ON task_notify_done(actor, task_id);
