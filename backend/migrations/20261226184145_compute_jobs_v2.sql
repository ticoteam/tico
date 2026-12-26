-- Whether a job may run again once it may have begun, and the one repository revision its computer fetches for it
-- (backend/compute_jobs.py). Jobs open now were asked for while every job ran again after a restart, so they keep that.
ALTER TABLE compute_jobs ADD COLUMN restartable INTEGER NOT NULL DEFAULT 0;
ALTER TABLE compute_jobs ADD COLUMN repo TEXT;
ALTER TABLE compute_jobs ADD COLUMN ref TEXT;
UPDATE compute_jobs SET restartable=1 WHERE ended_at IS NULL;
-- `started_at` says a job may have begun where it is assigned now; a job waiting for a computer has not.
UPDATE compute_jobs SET started_at=NULL WHERE state='queued';
