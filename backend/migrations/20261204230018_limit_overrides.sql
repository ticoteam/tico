-- Per-scope ceiling overrides for backend/limits.py and runaway guards (backend/turn_budgets.py).
-- No row or ceiling IS NULL = inherit default (company override -> code default); revision stays monotonic on clear.
-- ceiling = 0 means no limit. Blocks are NEVER stored here: synchronous allow/deny belongs in Permissions.
CREATE TABLE IF NOT EXISTS limit_overrides (
  scope TEXT NOT NULL,
  action TEXT NOT NULL,
  window TEXT NOT NULL,
  ceiling INTEGER CHECK (ceiling IS NULL OR ceiling >= 0),
  revision INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL,
  updated_by TEXT NOT NULL,
  PRIMARY KEY (scope, action, window)
);

CREATE INDEX IF NOT EXISTS limit_overrides_action ON limit_overrides(action, scope);

-- Backfill company runaway defaults from registry_metadata['turn-budget-defaults'].
INSERT OR IGNORE INTO limit_overrides (scope, action, window, ceiling, revision, updated_at, updated_by)
SELECT
  'company',
  'runaway',
  'hr',
  CAST(json_extract(value, '$.turns_per_hour') AS INTEGER),
  1,
  strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
  'migration:limit_overrides'
FROM registry_metadata
WHERE key = 'turn-budget-defaults'
  AND json_valid(value)
  AND typeof(json_extract(value, '$.turns_per_hour')) = 'integer'
  AND CAST(json_extract(value, '$.turns_per_hour') AS INTEGER) >= 0;

INSERT OR IGNORE INTO limit_overrides (scope, action, window, ceiling, revision, updated_at, updated_by)
SELECT
  'company',
  'runaway',
  'day',
  CAST(json_extract(value, '$.turns_per_day') AS INTEGER),
  1,
  strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
  'migration:limit_overrides'
FROM registry_metadata
WHERE key = 'turn-budget-defaults'
  AND json_valid(value)
  AND typeof(json_extract(value, '$.turns_per_day')) = 'integer'
  AND CAST(json_extract(value, '$.turns_per_day') AS INTEGER) >= 0;

-- Backfill per-bot runaway overrides from bot_settings.turns_per_hour / turns_per_day.
INSERT OR IGNORE INTO limit_overrides (scope, action, window, ceiling, revision, updated_at, updated_by)
SELECT
  'bot:' || bot_id,
  'runaway',
  'hr',
  turns_per_hour,
  1,
  strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
  'migration:limit_overrides'
FROM bot_settings
WHERE turns_per_hour IS NOT NULL AND turns_per_hour >= 0;

INSERT OR IGNORE INTO limit_overrides (scope, action, window, ceiling, revision, updated_at, updated_by)
SELECT
  'bot:' || bot_id,
  'runaway',
  'day',
  turns_per_day,
  1,
  strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
  'migration:limit_overrides'
FROM bot_settings
WHERE turns_per_day IS NOT NULL AND turns_per_day >= 0;
