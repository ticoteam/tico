-- Usage events (backend/usage_events.py): one row each time a person used a feature the team measures, such as an
-- agent's chat opened in its own window. actor_id is the person; name is the event from the allow-list; surface is
-- where it happened: the web app in a browser, or the desktop app.
CREATE TABLE IF NOT EXISTS usage_events (
  id TEXT PRIMARY KEY,
  actor_id TEXT NOT NULL,
  name TEXT NOT NULL,
  surface TEXT NOT NULL CHECK (surface IN ('web', 'desktop')),
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_events_name_created ON usage_events(name, created_at);
