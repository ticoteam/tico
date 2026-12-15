"""Availability endpoints: named pools of hosts whose open slots a listed caller may read and book, and the bookings
made through them. `availability_live` lets one host hold one live booking per start, whatever two claims race."""


def up(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS availability_endpoints(
  id TEXT PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  owner TEXT NOT NULL,
  hosts TEXT NOT NULL,
  public INTEGER NOT NULL DEFAULT 0,
  callers TEXT NOT NULL DEFAULT '[]',
  rules TEXT NOT NULL DEFAULT '',
  policy TEXT NOT NULL,
  created_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, archived_at TEXT
)"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS availability_bookings(
  id TEXT PRIMARY KEY,
  endpoint_id TEXT NOT NULL REFERENCES availability_endpoints(id),
  status TEXT NOT NULL CHECK (status IN (
    'evaluating','held','writing','confirmed',
    'declined','slot_taken','calendar_failed','cancelled','rescheduled'
  )),
  host TEXT NOT NULL,
  start_at TEXT NOT NULL, end_at TEXT NOT NULL,
  booker_email TEXT NOT NULL, booker_name TEXT NOT NULL, booker_tz TEXT NOT NULL DEFAULT '',
  answers TEXT NOT NULL DEFAULT '{}',
  caller TEXT NOT NULL,
  request_id TEXT NOT NULL,
  manage_hash TEXT NOT NULL,
  context TEXT NOT NULL DEFAULT '{}',
  verdict TEXT NOT NULL DEFAULT '{}',
  google_event_id TEXT NOT NULL DEFAULT '', meet_url TEXT NOT NULL DEFAULT '',
  replaces TEXT, reason TEXT NOT NULL DEFAULT '', task_id TEXT,
  hold_until TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, decided_by TEXT NOT NULL DEFAULT '',
  UNIQUE(endpoint_id, caller, request_id)
)"""
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS availability_live ON availability_bookings(host, start_at) "
        "WHERE status IN ('evaluating','held','writing','confirmed')"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS availability_sweep ON availability_bookings(status, updated_at)")
