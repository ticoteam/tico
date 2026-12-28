-- The Usage page (backend/usage.py runs_in) and a few agents' spend (usage_limits.bots_spent) read a window's runs from
-- this index alone. An attempts row holds the run's answer, so a week's runs were tens of MB read for a few short
-- columns. The leading columns stay, so every read that used them still does.
DROP INDEX IF EXISTS attempts_bot_created;
CREATE INDEX attempts_bot_created ON attempts(
  bot_id, created_at, id, settled_at, job_id, trigger, billing, est_cost_usd, did_nothing, session_kind, idle_s,
  runner_id);
