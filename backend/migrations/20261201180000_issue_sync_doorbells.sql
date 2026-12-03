-- Two-way issue sync's webhook doorbells (backend/issue_sync_doorbell.py): which triggers ring for which sync
-- connection, and which pairs a verified call marked to be read again. Neither table keeps anything a call carried
-- beyond the pair it named. New tables only; nothing existing is altered. No triggers.
CREATE TABLE IF NOT EXISTS issue_sync_doorbells(
  -- The webhook trigger (backend/triggers.py) whose calls ring for this connection, never kept or routed.
  trigger_id TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  connection_id TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issue_sync_dirty(
  pair_id TEXT PRIMARY KEY REFERENCES issue_sync_pairs(id) ON DELETE CASCADE,
  -- Raised on every call that names the pair: the engine clears the mark it read only when no call came since.
  rung INTEGER NOT NULL DEFAULT 1,
  marked_at TEXT NOT NULL
);
