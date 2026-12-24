-- When the agent was told its job still waits for a computer (backend/compute_jobs.py `stuck`).
ALTER TABLE compute_jobs ADD COLUMN stuck_at TEXT;
