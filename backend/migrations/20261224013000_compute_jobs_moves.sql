-- Whether this is an agent asking to move to a computer with room, not a command (backend/compute_jobs.py `shift`).
ALTER TABLE compute_jobs ADD COLUMN moves INTEGER NOT NULL DEFAULT 0;
