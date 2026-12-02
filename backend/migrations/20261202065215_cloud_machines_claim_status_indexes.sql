-- Each claim asks whether a manual deletion waits on the runner's machine (cloud_machines.claim_status): by the
-- deletion's own runner id, then by the machine the runner's row names. Without this the first half scanned every
-- deletion. Most deletions name no runner: only those that do are kept.
CREATE INDEX IF NOT EXISTS cloud_machine_deletions_runner ON cloud_machine_deletions(runner_id) WHERE runner_id IS NOT NULL;
