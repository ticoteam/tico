-- Covering partial index for system_routines.spent_this_month: reads judge.spend labels and costs from the index
-- without touching the events table heap, holding only judge.spend rows.
CREATE INDEX IF NOT EXISTS events_spend_label_cost
  ON events(action, created_at, json_extract(detail, '$.label'), json_extract(detail, '$.cost_usd'))
  WHERE action = 'judge.spend';

-- Covering partial index for execution_claims.source_idle: finds max(finished_at) for expired unsettled attempts
-- per (bot_id, runner_id) in one B-tree seek instead of scanning every attempt on the runner.
CREATE INDEX IF NOT EXISTS attempts_expired_unsettled_bot_runner
  ON attempts(bot_id, runner_id, finished_at)
  WHERE state = 'expired'
    AND (started_at IS NOT NULL OR writes > 0)
    AND json_extract(result, '$.outcome') IS NULL;
