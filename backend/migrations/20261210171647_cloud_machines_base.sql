-- `cloud_machines.base`: the numbered shared Base (`_shared:<n>`) a bot set to run on a shared machine is homed on.
-- NULL is Base 1 (`_shared`), so every existing row keeps its home with no backfill. Read only when placement is
-- 'shared' (cloud_machines.home).
ALTER TABLE cloud_machines ADD COLUMN base TEXT;
