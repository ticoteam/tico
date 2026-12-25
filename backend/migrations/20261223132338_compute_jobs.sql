-- One command an agent or an admin asked a Pool to run (backend/compute_jobs.py). `runner_id` is the computer it was
-- given, empty while it waits; `reason` says why it waits or how it ended.
CREATE TABLE compute_jobs(
 id TEXT PRIMARY KEY, pool_id TEXT NOT NULL, actor TEXT NOT NULL, bot TEXT, attempt_id TEXT, task_id TEXT,
 name TEXT NOT NULL, about TEXT NOT NULL DEFAULT '', command TEXT NOT NULL,
 memory_gb REAL NOT NULL, disk_gb REAL NOT NULL, hours REAL NOT NULL,
 state TEXT NOT NULL CHECK (state IN ('queued','running','done','failed','stopped')),
 runner_id TEXT, starts INTEGER NOT NULL DEFAULT 0, stopped_by TEXT,
 exit_code INTEGER, reason TEXT NOT NULL DEFAULT '', log TEXT NOT NULL DEFAULT '',
 input_blob TEXT, output_blob TEXT,
 created_at TEXT NOT NULL, queued_at TEXT NOT NULL, assigned_at TEXT, started_at TEXT, ended_at TEXT);
CREATE INDEX compute_jobs_queued ON compute_jobs(pool_id, created_at) WHERE state='queued';
CREATE INDEX compute_jobs_running ON compute_jobs(runner_id) WHERE state='running';
CREATE INDEX compute_jobs_actor ON compute_jobs(actor, created_at);
CREATE INDEX compute_jobs_ended ON compute_jobs(ended_at);
