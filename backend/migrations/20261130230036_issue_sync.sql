-- Two-way issue sync (backend/issue_sync.py): a task paired with one outside issue through one of its links, each
-- synced field's baseline, and the status maps between a pipeline's stages and a provider's statuses. Every rule that
-- keeps a pair honest (detach on unlink, delete, merge, a Counsel scrub or page copy, a replaced connection) is in app
-- code: no triggers.
CREATE TABLE IF NOT EXISTS issue_sync_pairs(
  id TEXT PRIMARY KEY,
  -- The link the pair was consented on; NULL once that link is removed (the pair is detached first).
  link_id TEXT REFERENCES task_links(id) ON DELETE SET NULL,
  task_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  connection_id TEXT NOT NULL,
  tenant_id TEXT NOT NULL,
  external_id TEXT NOT NULL,
  external_key TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL CHECK (state IN ('active', 'paused', 'detached')),
  -- Raised on every detach and on each new consent for the same task or issue: work begun under an older generation
  -- writes nothing.
  generation INTEGER NOT NULL,
  owner TEXT NOT NULL,
  consented_at TEXT NOT NULL,
  consent_hash TEXT NOT NULL,
  map_id TEXT,
  detached_at TEXT,
  detached_reason TEXT,
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS issue_sync_pairs_task ON issue_sync_pairs(task_id) WHERE state <> 'detached';
CREATE UNIQUE INDEX IF NOT EXISTS issue_sync_pairs_issue ON issue_sync_pairs(provider, tenant_id, external_id)
  WHERE state <> 'detached';
CREATE INDEX IF NOT EXISTS issue_sync_pairs_link ON issue_sync_pairs(link_id);
CREATE INDEX IF NOT EXISTS issue_sync_pairs_connection ON issue_sync_pairs(connection_id) WHERE state <> 'detached';
CREATE INDEX IF NOT EXISTS issue_sync_pairs_owner ON issue_sync_pairs(owner) WHERE state <> 'detached';

CREATE TABLE IF NOT EXISTS issue_sync_fields(
  pair_id TEXT NOT NULL REFERENCES issue_sync_pairs(id) ON DELETE CASCADE,
  field TEXT NOT NULL CHECK (field IN ('title', 'status')),
  base TEXT,
  base_at TEXT,
  local_seen TEXT,
  remote_seen TEXT,
  remote_revision TEXT,
  state TEXT NOT NULL CHECK (state IN ('synced', 'pending', 'conflict', 'off')),
  reason TEXT,
  needs_owner INTEGER NOT NULL DEFAULT 0 CHECK (needs_owner IN (0, 1)),
  action_id TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(pair_id, field)
);

CREATE TABLE IF NOT EXISTS issue_sync_maps(
  id TEXT PRIMARY KEY,
  pipeline_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  connection_id TEXT NOT NULL,
  -- The provider's own scope the map is for (a Jira project key), '' for every scope of the connection.
  scope TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS issue_sync_maps_one ON issue_sync_maps(pipeline_id, provider, connection_id, scope);

CREATE TABLE IF NOT EXISTS issue_sync_map_rows(
  map_id TEXT NOT NULL REFERENCES issue_sync_maps(id) ON DELETE CASCADE,
  stage_id TEXT NOT NULL,
  status_id TEXT NOT NULL,
  status_name TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  inbound INTEGER NOT NULL DEFAULT 0 CHECK (inbound IN (0, 1)),
  outbound INTEGER NOT NULL DEFAULT 0 CHECK (outbound IN (0, 1))
);
CREATE UNIQUE INDEX IF NOT EXISTS issue_sync_map_rows_outbound ON issue_sync_map_rows(map_id, stage_id) WHERE outbound = 1;
CREATE UNIQUE INDEX IF NOT EXISTS issue_sync_map_rows_inbound ON issue_sync_map_rows(map_id, status_id) WHERE inbound = 1;
CREATE INDEX IF NOT EXISTS issue_sync_map_rows_map ON issue_sync_map_rows(map_id);
