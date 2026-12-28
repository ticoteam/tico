"""Improve's weekly briefs (backend/improve.py, docs/improve.md).

- `improve_briefs`: one row per brief the Loop Agent wrote from the pool, the pool items it carries, the task and the
  OK it was asked with, and how it ended (approved, declined or expired).
- `improve_items.object` takes `task`, an item that files a task when it is accepted: the table is rebuilt with that
  CHECK, its rows and indexes as they were, or made so when the Improve cutover has not run yet (its CREATE IF NOT
  EXISTS then finds it). Either way it ends as the same CREATE text, whichever runs first. A second run changes
  nothing.
"""

FOREIGN_KEYS_OFF = True

ITEMS = """CREATE TABLE improve_items(
 id TEXT PRIMARY KEY,
 scope_kind TEXT NOT NULL CHECK (scope_kind IN ('company','pipeline')),
 scope_id TEXT NOT NULL DEFAULT '',
 node_kind TEXT NOT NULL CHECK (node_kind IN ('company','pipeline','stage','bot')),
 node_id TEXT NOT NULL DEFAULT '',
 object TEXT NOT NULL CHECK (object IN ('org_rule','stage_rule','doc','setting','consider','task')),
 op TEXT NOT NULL CHECK (op IN ('add','update','retire')),
 native_id TEXT,
 title TEXT NOT NULL,
 why TEXT NOT NULL DEFAULT '',
 source_refs TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(source_refs)),
 change TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(change)),
 undo TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(undo)),
 before_version INTEGER,
 after_version INTEGER,
 fingerprint TEXT NOT NULL UNIQUE,
 status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','applied','dismissed','undone')),
 task_id TEXT,
 created_by TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL,
 decided_by TEXT,
 decided_at TEXT)"""
COLUMNS = (
    "id, scope_kind, scope_id, node_kind, node_id, object, op, native_id, title, why, source_refs, change, undo, "
    "before_version, after_version, fingerprint, status, task_id, created_by, created_at, decided_by, decided_at"
)


def up(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS improve_briefs(
 id TEXT PRIMARY KEY,
 title TEXT NOT NULL,
 problem TEXT NOT NULL DEFAULT '',
 proposal TEXT NOT NULL DEFAULT '',
 seen INTEGER NOT NULL DEFAULT 0,
 item_ids TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(item_ids)),
 task_id TEXT,
 requirement_id TEXT,
 asked_to TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL DEFAULT 'asked' CHECK (status IN ('asked','approved','declined','expired')),
 notes TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL,
 decided_at TEXT,
 decided_by TEXT,
 expires_at TEXT NOT NULL)"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS improve_briefs_status ON improve_briefs(status, expires_at)")
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='improve_items'").fetchone()
    if sql is None:
        conn.execute(ITEMS)
    elif "'task'" not in sql[0]:
        # The old table moves aside and the new one is made under its own name, so its CREATE text is ITEMS as written
        # (a rename would quote the name). SQLite rechecks every trigger and view during a rename: they are set aside.
        aside = conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE type IN ('trigger', 'view') AND sql IS NOT NULL"
        ).fetchall()
        for kind, name, _ in aside:
            conn.execute(f'DROP {kind.upper()} IF EXISTS "{name}"')
        conn.execute("ALTER TABLE improve_items RENAME TO improve_items_old")
        conn.execute(ITEMS)
        conn.execute(f"INSERT INTO improve_items({COLUMNS}) SELECT {COLUMNS} FROM improve_items_old")
        conn.execute("DROP TABLE improve_items_old")
        for _, _, statement in aside:
            conn.execute(statement)
    conn.execute("CREATE INDEX IF NOT EXISTS improve_items_scope ON improve_items(status, scope_kind, scope_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS improve_items_node ON improve_items(node_kind, node_id)")
