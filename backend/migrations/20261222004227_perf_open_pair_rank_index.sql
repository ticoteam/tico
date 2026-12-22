-- hubdb_tasks.task_create, in the write transaction of everything that files a task: the open tasks between two people
-- or bots in queue order, and the ranks at the ends of an owner's open queue, without reading each open task's row
-- (its whole body with it) again for every task filed.
CREATE INDEX IF NOT EXISTS tasks_open_pair_rank
  ON tasks(owner_id, requester_id, (rank IS NULL), rank, created_at)
  WHERE status = 'open';
