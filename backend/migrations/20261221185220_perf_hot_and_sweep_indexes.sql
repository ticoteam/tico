-- Hot read-path and retention-sweep indexes so recurring lookups and maintenance deletes seek instead of scanning.
CREATE INDEX IF NOT EXISTS messages_refs_automation
  ON messages(json_extract(refs, '$.automation'), created_at DESC)
  WHERE json_extract(refs, '$.automation') IS NOT NULL;
CREATE INDEX IF NOT EXISTS notes_message ON notes(message_id) WHERE message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS task_delegations_task ON task_delegations(task_id, delegate, expires_at);
CREATE INDEX IF NOT EXISTS task_delegations_delegate ON task_delegations(delegate, expires_at, task_id);
CREATE INDEX IF NOT EXISTS perf_points_span_created ON perf_points(span, created_at);
CREATE INDEX IF NOT EXISTS perf_usage_span_created ON perf_usage(span, created_at);
CREATE INDEX IF NOT EXISTS runner_load_samples_created ON runner_load_samples(created_at);
CREATE INDEX IF NOT EXISTS tool_calls_created ON tool_calls(created_at);
CREATE INDEX IF NOT EXISTS tool_checks_checked ON tool_checks(checked_at);
CREATE INDEX IF NOT EXISTS automation_runs_finished
  ON automation_runs(finished_at)
  WHERE saved_state IS NOT NULL AND finished_at IS NOT NULL AND wake_at IS NULL;
-- Unconditional so SQLite can use it for bound parameters (`WHERE trigger_ref IN (?, ?)` and `WHERE trigger_ref=?`).
CREATE INDEX IF NOT EXISTS automation_runs_trigger_ref ON automation_runs(trigger_ref);
CREATE INDEX IF NOT EXISTS automation_effects_created ON automation_effects(created_at);
CREATE INDEX IF NOT EXISTS automation_turn_answers_created ON automation_turn_answers(created_at);
CREATE INDEX IF NOT EXISTS screening_verdicts_created ON screening_verdicts(created_at);
CREATE INDEX IF NOT EXISTS refusals_created ON refusals(created_at);
