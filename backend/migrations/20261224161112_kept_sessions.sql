-- The harness processes a computer keeps after their turn because a command, schedule or child agent they left still
-- runs (backend/kept_sessions.py), each by the last turn it ran, and who asked for it to stop.
CREATE TABLE kept_sessions(
 attempt_id TEXT PRIMARY KEY REFERENCES attempts(id) ON DELETE CASCADE,
 runner_id TEXT NOT NULL REFERENCES runners(id) ON DELETE CASCADE,
 since TEXT NOT NULL,
 stop_requested_by TEXT,
 stop_requested_at TEXT);
CREATE INDEX kept_sessions_runner ON kept_sessions(runner_id);
