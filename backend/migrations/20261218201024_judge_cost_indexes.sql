-- The month's Decide spend (judge.spent_this_month) and the people's rule-check cost (org_rule_check.stats) sum a JSON
-- field over a month of rows: on the rows themselves that read every one, 22 s and 18 s on a cold 8 GB file. Each partial
-- index holds its sum's cost, so the sum reads the index alone; each holds only its own action's rows. Each build reads
-- the whole events table once; the second finds it in the page cache.
CREATE INDEX IF NOT EXISTS events_spend_cost ON events(action, created_at, json_extract(detail, '$.cost_usd'))
  WHERE action = 'judge.spend';
CREATE INDEX IF NOT EXISTS events_judge_call_cost
  ON events(actor, action, created_at, target, json_extract(detail, '$.people'), json_extract(detail, '$.cost_usd'))
  WHERE action = 'judge.call';
