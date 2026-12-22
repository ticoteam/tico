-- Every bot's spend in a window (usage_records.RUN_COSTS) from the indexes alone: without them each run's wide usage and
-- attempt row was read, and most attempts only to be dropped for having usage facts. job_id and trigger are columns too,
-- as SQLite reads the row for the OR in the WHERE when the index does not hold them.
CREATE INDEX IF NOT EXISTS usage_facts_estimate_started_cost
  ON usage_facts(started_at, bot_id, billing, cost_nano)
  WHERE source = 'estimate';

CREATE INDEX IF NOT EXISTS attempts_run_created_cost
  ON attempts(created_at, id, bot_id, billing, est_cost_usd, job_id, trigger)
  WHERE job_id IS NULL OR trigger IS NOT NULL;

-- The live checks alone, few or none on most installs: task_verdicts.waiting asks every few seconds whether there is one.
CREATE INDEX IF NOT EXISTS requirements_live_check
  ON requirements(stage_id, visit_id)
  WHERE kind = 'check' AND withdrawn_at IS NULL;
