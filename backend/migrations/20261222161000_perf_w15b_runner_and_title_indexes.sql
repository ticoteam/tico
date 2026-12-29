-- What the runner doorbell's look for other processes' writes (RUNNER_NEWS, backend/events.py) reads: the computers'
-- rows past a change number, answered from the index alone.
CREATE INDEX IF NOT EXISTS changes_runner_seq ON changes(seq, subject_id) WHERE topic='runner';
-- A task search by title (backend/hubdb_reads.py `tasks`) reads every title: here, not in rows that hold each task's text.
-- Partial, so that only a read with a condition on the title can use it: SQLite would pick it for any read by status.
CREATE INDEX IF NOT EXISTS tasks_title_search ON tasks(status, title, id) WHERE title IS NOT NULL;
