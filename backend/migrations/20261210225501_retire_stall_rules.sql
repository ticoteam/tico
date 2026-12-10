-- Retire per-stage LLM stall-check rules (`sr_stall_*` and any lingering `sr_stuck_check`) and pending
-- suggestions on them. `never_stuck` (lost wakes, cut-off runs, auto-advance, Quiet floor) and `fleet_check`
-- cover stuck work at $0 without running the decision model every 10 minutes.
UPDATE stage_rules
SET retired_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE retired_at IS NULL
  AND (
    id LIKE 'sr\_stall\_%' ESCAPE '\'
    OR id = 'sr_stuck_check'
    OR (status = 'suggested' AND (suggests LIKE 'sr\_stall\_%' ESCAPE '\' OR suggests = 'sr_stuck_check'))
  );
