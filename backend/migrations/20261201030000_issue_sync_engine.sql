-- Two-way issue sync's engine (backend/issue_sync.py "The engine"): where it has read the change log to, what a pair's
-- task looked like to its readers when it was consented to, and what a field waits on its owner for. Child tables
-- only: the pair tables of 20261130230036_issue_sync are not altered. No triggers.
CREATE TABLE IF NOT EXISTS issue_sync_cursor(
  -- 'changes': the last `changes.seq` the engine read; 'sweep': the last pair id a sweep page reached.
  name TEXT PRIMARY KEY,
  seq INTEGER NOT NULL DEFAULT 0,
  after_id TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issue_sync_audience(
  pair_id TEXT PRIMARY KEY REFERENCES issue_sync_pairs(id) ON DELETE CASCADE,
  -- The task's private flag, readers and pipeline as consented, as JSON: any change pauses the pair.
  audience TEXT NOT NULL,
  -- Why the pair is paused, in words, or NULL.
  paused_line TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issue_sync_holds(
  pair_id TEXT NOT NULL REFERENCES issue_sync_pairs(id) ON DELETE CASCADE,
  field TEXT NOT NULL CHECK (field IN ('title', 'status')),
  -- What the field waits on its owner for: conflict, too_long, unmapped_status, remap, held, unknown, failed,
  -- start_differs.
  code TEXT NOT NULL,
  line TEXT NOT NULL,
  -- JSON: the values each side holds, the stage a held move was going to and what it missed, a re-map link.
  detail TEXT NOT NULL DEFAULT '{}',
  owner TEXT NOT NULL,
  generation INTEGER NOT NULL,
  waited_at TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY(pair_id, field)
);
