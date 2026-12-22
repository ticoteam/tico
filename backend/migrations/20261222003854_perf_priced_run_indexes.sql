-- Covering partial indexes for store.tico.bot_average_run, which every claim asks inside its write transaction: a
-- bot's newest token-priced runs come straight off the end of the index, and a bot on a flat subscription has no
-- entries to walk, instead of every wide usage and attempt row of its last 30 days.
CREATE INDEX IF NOT EXISTS usage_facts_bot_priced
  ON usage_facts(bot_id, started_at, run_id)
  WHERE source = 'estimate' AND coalesce(billing, 'api') != 'subscription';

CREATE INDEX IF NOT EXISTS attempts_bot_priced
  ON attempts(bot_id, created_at, id)
  WHERE settled_at IS NOT NULL
    AND coalesce(billing, 'api') != 'subscription'
    AND (job_id IS NULL OR trigger IS NOT NULL);
