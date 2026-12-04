-- How often a bot writes its update, in hours (0 is off). Each stored cadence in days carries over as that many days of
-- hours; every_days and the retired daily and weekly switches stay for a rollback and are no longer read.
ALTER TABLE update_settings ADD COLUMN every_hours INTEGER
  CHECK (every_hours IS NULL OR (typeof(every_hours) = 'integer' AND every_hours BETWEEN 0 AND 720));
UPDATE update_settings SET every_hours = every_days * 24 WHERE every_hours IS NULL;
