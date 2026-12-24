-- Since when no computer of the Pool has had the room this job needs, the paused machine last woken for it, and whether
-- one was added for it (backend/compute_jobs.py `place`).
ALTER TABLE compute_jobs ADD COLUMN short_at TEXT;
ALTER TABLE compute_jobs ADD COLUMN woke TEXT;
ALTER TABLE compute_jobs ADD COLUMN added INTEGER NOT NULL DEFAULT 0;
