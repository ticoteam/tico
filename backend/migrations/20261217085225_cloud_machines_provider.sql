-- The compute provider (boat, agent37, aws) and runtime (vm, gvisor) of a cloud machine (cloud_machines_cluster). No row
-- is the company's cluster default, and Boat for a machine made before it, so nothing is backfilled. A table of its own:
-- another pending migration also adds a column to cloud_machines, and the order of two would show in its schema.
CREATE TABLE IF NOT EXISTS cloud_machine_providers (
    bot TEXT PRIMARY KEY REFERENCES cloud_machines(bot) ON DELETE CASCADE,
    provider TEXT,
    runtime TEXT
);
