-- The company owner's computer ran every bot placed on it, whether or not it takes members' bots. A closed one now runs
-- a member's bot only when an admin placed it there (execution_machines.can_run), so the ones already there keep running. A bot
-- out on an overflow computer is recorded for the computer it comes home to.
INSERT OR IGNORE INTO registry_metadata(key,value)
SELECT 'closed-computer-placement:' || a.bot, r.id
FROM assignments a
LEFT JOIN burst_guests g ON g.bot=a.bot AND g.runner_id=a.runner_id
JOIN runners r ON r.id=coalesce(g.base_runner, a.runner_id) AND r.revoked_at IS NULL AND r.accepts_member_bots=0
JOIN bot_config b ON b.bot=a.bot AND b.created_by LIKE 'human:%' AND b.owner_id IS NOT r.owner_id
JOIN humans h ON h.id=r.owner_id
WHERE lower(h.email)=(SELECT lower(trim(json_extract(value,'$.email'))) FROM registry_metadata
                      WHERE key='owner' AND json_valid(value));
