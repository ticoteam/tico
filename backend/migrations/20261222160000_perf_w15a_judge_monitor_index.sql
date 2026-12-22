-- One Monitor's calls for its readout (backend/decide_readout.py MONITOR_CALLS), which read every decision call and spend
-- row of the window to keep a few. Only calls a Monitor made are held; a detail that is not JSON is left out, not an error.
CREATE INDEX IF NOT EXISTS events_judge_monitor
  ON events(CASE WHEN json_valid(detail) THEN json_extract(detail, '$.monitor_id') END, created_at)
  WHERE action = 'judge.call' AND CASE WHEN json_valid(detail) THEN json_extract(detail, '$.monitor_id') END IS NOT NULL;
