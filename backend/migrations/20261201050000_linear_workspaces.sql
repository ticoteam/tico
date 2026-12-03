-- Linear as a sync provider (backend/item_sources/linear.py): the one Linear workspace a record integration's key is
-- bound to, and how. An administrator binds it after Tico has asked Linear who the key acts as: a workspace OAuth app
-- (`application`, Linear's viewer is an app) or a key they designate as a service account (`service_account`). The
-- binding names the exact key and its revision, so a replaced or edited key unbinds the connection. No triggers.
CREATE TABLE IF NOT EXISTS linear_workspaces(
  tool_id TEXT PRIMARY KEY REFERENCES tools(id) ON DELETE CASCADE,
  credential_id TEXT NOT NULL,
  credential_revision INTEGER NOT NULL,
  -- Linear's `viewer.organization.id` and `urlKey` (the workspace in an issue link) when it was bound.
  organization_id TEXT NOT NULL,
  url_key TEXT NOT NULL,
  -- Linear's `viewer.id`: the app or the service account the key acts as.
  viewer_id TEXT NOT NULL,
  actor TEXT NOT NULL CHECK (actor IN ('application', 'service_account')),
  bound_by TEXT NOT NULL,
  bound_at TEXT NOT NULL
);
