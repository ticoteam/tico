-- A bot's open shared tasks, newest first, by owner and by requester: what an update request reads (backend/updates.py
-- shared_tasks_sql) inside the pump's write transaction. Without them a bot owning thousands of private open tasks has
-- each of them read to find the few it may show.
CREATE INDEX IF NOT EXISTS tasks_open_shared_owner ON tasks(owner_id, updated_at) WHERE status='open' AND private=0;
CREATE INDEX IF NOT EXISTS tasks_open_shared_requester ON tasks(requester_id, updated_at)
  WHERE status='open' AND private=0;
