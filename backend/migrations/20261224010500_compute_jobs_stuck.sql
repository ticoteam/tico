-- When the agent was told its job still waits for a computer (backend/compute_jobs.py `stuck`), and the computer whose
-- disk filled up under the job, which does not get it straight back (`place`).
ALTER TABLE compute_jobs ADD COLUMN stuck_at TEXT;
ALTER TABLE compute_jobs ADD COLUMN filled TEXT;
