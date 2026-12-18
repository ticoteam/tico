-- What a run did, on a bot's reply in a task's chat (backend/turns.py annotate), is read within each run's own time by
-- its bot: the messages it sent, the tasks it filed and the links it added. Without the time in the key each read
-- went through all of a busy agent's messages (10 s on a task page). Index only: no table change and no trigger.
CREATE INDEX IF NOT EXISTS messages_sender_kind_created ON messages(sender_id, kind, created_at);
CREATE INDEX IF NOT EXISTS tasks_requester_created ON tasks(requester_id, created_at);
CREATE INDEX IF NOT EXISTS task_links_added_by_created ON task_links(added_by, created_at);
