-- A computer's stream reads its own `runner` rows after its cursor (events.runner_read): changes_topic(topic, seq)
-- would visit every computer's rows in that range and filter subject_id after.
CREATE INDEX IF NOT EXISTS changes_runner ON changes(subject_id, seq) WHERE topic='runner';
-- The minute diagnostics sweep clears failed-tool summaries older than a week (run_diagnostics.sweep): without it the
-- update walks the whole table.
CREATE INDEX IF NOT EXISTS attempt_diagnostics_failed_tools ON attempt_diagnostics(failed_tools_at)
  WHERE failed_tools_at IS NOT NULL;
