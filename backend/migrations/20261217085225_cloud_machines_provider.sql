-- `cloud_machines.provider` and `runtime`: the compute provider (boat, agent37, aws) and runtime (vm, gvisor) of a
-- machine. NULL is the company's cluster default (cloud_machines_cluster), and Boat for a machine made before it, so
-- every existing row keeps its machine with no backfill.
ALTER TABLE cloud_machines ADD COLUMN provider TEXT;
ALTER TABLE cloud_machines ADD COLUMN runtime TEXT;
