-- Whether this is an agent asking to move to a computer with room, not a command (backend/compute_jobs.py `shift`), and
-- whether only its running turns hold that move up, so that it gets no new one meanwhile (execution.py DRAINING_SQL).
ALTER TABLE compute_jobs ADD COLUMN moves INTEGER NOT NULL DEFAULT 0;
ALTER TABLE compute_jobs ADD COLUMN leaving INTEGER NOT NULL DEFAULT 0;
CREATE INDEX compute_jobs_leaving ON compute_jobs(bot) WHERE leaving=1;
