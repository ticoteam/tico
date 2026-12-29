"""The Health System Monitor (backend/health_monitor.py): its built-in row, and Check health's state carried over.

- `stage_rules`: the built-in `Health` Monitor, id `builtin:health`, on_kind `system`, target `health`: its typed
  question and what the answers do, looked at every Maintenance run (60 minutes). Made once; an install whose
  `stage_rules` has no Monitor columns yet gets none, and the code's own shape stands in for it.
- `registry_metadata`: each `health-task:<signature>` row stays as it is, so every open Health task keeps its signature
  and no second task opens beside it. A row that is not a JSON object is removed: the open Agent Ops task it named is
  taken back by its signature the next time the problem shows. `health-wake:pending` becomes a list of distinct task
  ids, so every wake that waited still goes out on the next allowed run; a marker that is not a list waits for nothing.
  `health-snapshots`, a history of signals an earlier build of the Monitor kept for a preview it no longer has, is
  removed.

Running it again changes nothing.
"""

import json

NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
NEEDS = {"on_kind", "target_id", "questions", "then_map", "every_minutes"}
QUESTIONS = [
    {
        "id": "file_now",
        "type": "yes_no",
        "ask": "Does this health signal need an Agent Ops task now, rather than waiting for the next hourly check "
        "to see whether it clears on its own?",
    }
]
THEN_MAP = {
    "rules": [{"if": {"file_now": "yes"}, "do": "file"}, {"if": {"file_now": "no"}, "do": "leave_alone"}],
    "else": "file",
    "at": 0.7,
}
REASON = "Check health's signals each Maintenance run: is a plain warning worth an Agent Ops task now?"
WAKE_KEY = "health-wake:pending"


def _has(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _columns(conn, table):
    return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}


def up(conn):
    if _has(conn, "stage_rules") and NEEDS <= _columns(conn, "stage_rules"):
        conn.execute(
            "INSERT OR IGNORE INTO stage_rules (id, name, pipeline_id, stages, event, timer, cond, jev, then_do, "
            "then_params, reason, status, builtin, created_by, created_at, updated_at, on_kind, target_id, questions, "
            f"then_map, every_minutes) VALUES ('builtin:health', 'Health', '', '[]', 'timer', '{{}}', '{{}}', '', "
            f"'monitor', '{{}}', ?, 'active', 'health', 'keeper', {NOW}, {NOW}, 'system', 'health', ?, ?, 60)",
            (REASON, json.dumps(QUESTIONS), json.dumps(THEN_MAP)),
        )
    if not _has(conn, "registry_metadata"):
        return
    conn.execute("DELETE FROM registry_metadata WHERE key='health-snapshots'")
    for key, value in conn.execute(
        "SELECT key, value FROM registry_metadata WHERE key LIKE 'health-task:%'"
    ).fetchall():
        try:
            found = json.loads(value) if value else None
        except ValueError:
            found = None
        if not isinstance(found, dict):
            conn.execute("DELETE FROM registry_metadata WHERE key=?", (key,))
    row = conn.execute("SELECT value FROM registry_metadata WHERE key=?", (WAKE_KEY,)).fetchone()
    if row is None:
        return
    try:
        waiting = json.loads(row[0]) if row[0] else []
    except ValueError:
        waiting = []
    ids = list(dict.fromkeys(t for t in waiting if isinstance(t, str) and t)) if isinstance(waiting, list) else []
    if ids:
        conn.execute("UPDATE registry_metadata SET value=? WHERE key=?", (json.dumps(ids), WAKE_KEY))
    else:
        conn.execute("DELETE FROM registry_metadata WHERE key=?", (WAKE_KEY,))
