-- The decision-check walk (backend/task_verdicts.py CHECK_TASKS_SQL) pages through open visits in (entered_at, id)
-- order under the scheduler's write lock. This index lets it read open visits only, from its cursor, and stop at a
-- full page: without it the walk read ended visits too, or built every candidate on each page. Index only.
CREATE INDEX IF NOT EXISTS visits_open_entered ON visits(entered_at, id) WHERE left_at IS NULL;
