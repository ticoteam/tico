-- Since when no computer of the Pool has had the room this job needs, and the paused machine woken for it, or 'new' once
-- one was added for it (backend/compute_jobs.py `place`).
ALTER TABLE compute_jobs ADD COLUMN short_at TEXT;
ALTER TABLE compute_jobs ADD COLUMN woke TEXT;
