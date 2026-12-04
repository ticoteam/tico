-- The Strategy Owner no longer suggests recoveries (its levels are gone), so a recovery still waiting is turned down
-- by Tico with nothing changed. Its ask, and any old `kpi_red` ask, closes at the next goal asks pass
-- (backend/goal_asks.py sync), which closes every ask nothing wants any more, with its history.
UPDATE goal_proposals
SET status = 'rejected',
    decided_by = 'keeper',
    decided_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
    decision_note = 'Withdrawn: the Strategy Owner no longer suggests recoveries; nothing changed'
WHERE kind = 'recovery' AND status = 'pending';
