-- How often a bot writes its update, in days. A bot with both legacy switches off keeps the slowest cadence; the
-- daily and weekly switches stay until the queue reads only this column.
ALTER TABLE update_settings ADD COLUMN every_days INTEGER NOT NULL DEFAULT 7
  CHECK (typeof(every_days) = 'integer' AND every_days BETWEEN 1 AND 30);
UPDATE update_settings SET every_days = 30 WHERE daily = 0 AND weekly = 0;
