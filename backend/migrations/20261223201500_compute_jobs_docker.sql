-- Whether a job goes only to a computer where Docker works (backend/compute_jobs.py `refusal`).
ALTER TABLE compute_jobs ADD COLUMN docker INTEGER NOT NULL DEFAULT 0;
