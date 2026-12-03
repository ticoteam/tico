-- A runner's cloud machine is looked up by its runner id on each claim and check-in (cloud_machines.claim_status, held,
-- checked_in), which scanned the whole table without it. Most bots have no machine: only those with a runner are kept.
CREATE INDEX IF NOT EXISTS cloud_machines_runner ON cloud_machines(runner_id) WHERE runner_id IS NOT NULL;
