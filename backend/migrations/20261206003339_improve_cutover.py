"""Improve replaces the old learning machinery (backend/improve.py, docs/improve.md).

Dropped, since nothing reads or writes them any more:
- `learning_runs`, `learning_items`, `learning_deliveries`, `learning_cursors`: the nightly Learn step's ledger.
- `learnings`: the lessons written on a tool's page; a tool's page is now the rule, edited by a person.
- `bot_memory_updates`, `bot_memory_documents`, `bot_memory_oversized`, `bot_memory_seen`: what computers reported of a
  bot's memory and who saw it. The report route stays and keeps nothing (backend/memory_report.py).
- `skill_suggestions`: the nightly remove/promote suggestions for skills.

A table something else depends on (a view, a trigger, another table's foreign key) stays, as in
20261204064009_drop_dead_tables_and_collect: such an object comes from outside Tico, and dropping under it would fail
the start. Each step checks first, so a second run changes nothing.

Added:
- The `improve` Maintenance step (daily), with `maintenance_steps.key` and `maintenance_runs.step` taking it. The Learn and
  Dream rows stay, like Collect's: past runs show what they ran, and the code lists and runs only the steps it knows.
- `improve_items`: one row per proposed change, its scope and chart node, the native object it touches, what a person
  decided and the versions around the write. `fingerprint` is unique, so a dismissed or applied change never comes back.
"""

import re

FOREIGN_KEYS_OFF = True

TABLES = (
    "learning_deliveries",
    "learning_items",
    "learning_runs",
    "learning_cursors",
    "learnings",
    "bot_memory_updates",
    "bot_memory_documents",
    "bot_memory_oversized",
    "bot_memory_seen",
    "skill_suggestions",
)
# The CHECK lists that name every Maintenance step: (table, column).
STEP_CHECKS = (("maintenance_steps", "key"), ("maintenance_runs", "step"))


def _table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _names(sql, word):
    return re.search(rf"(?<![\w$]){re.escape(word)}(?![\w$])", sql or "", re.IGNORECASE) is not None


def _table_used(conn, name):
    """A view, a trigger on another table, or another table's foreign key that names this table."""
    for kind, owner, other, sql in conn.execute("SELECT type, tbl_name, name, sql FROM sqlite_master"):
        if owner == name:
            continue
        if kind in ("view", "trigger") and _names(sql, name):
            return True
        if kind == "table" and any(
            str(row[2]).lower() == name.lower() for row in conn.execute(f'PRAGMA foreign_key_list("{other}")')
        ):
            return True
    return False


def _with_improve(conn, table, column):
    """The table's CREATE statement with 'improve' added to the column's IN list, or None when it is there already."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if row is None or not isinstance(row[0], str):
        raise RuntimeError(f"The Improve migration could not read the {table} table definition.")
    sql = row[0]
    match = re.search(rf"(\b{column}\s+IN\s*\()([^)]*)(\))", sql, re.IGNORECASE)
    if match is None:
        raise RuntimeError(f"The Improve migration could not find the {table}.{column} CHECK.")
    if "'improve'" in match[2]:
        return None
    return sql[: match.start(2)] + match[2].rstrip() + ", 'improve'" + sql[match.end(2) :]


def _rebuild(conn, table, sql):
    sql = re.sub(rf"^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?\"?{table}\"?", f"CREATE TABLE {table}_new", sql)
    columns = ", ".join(f'"{r[1]}"' for r in conn.execute(f"PRAGMA table_info({table})"))
    indexes = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (table,)
    ).fetchall()
    # SQLite rechecks every trigger and view during the rename, including ones that use tables built after migrations.
    aside = conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE type IN ('trigger', 'view') AND sql IS NOT NULL"
    ).fetchall()
    for kind, name, _ in aside:
        conn.execute(f'DROP {kind.upper()} IF EXISTS "{name}"')
    conn.execute(sql)
    conn.execute(f"INSERT INTO {table}_new ({columns}) SELECT {columns} FROM {table}")
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
    for (statement,) in indexes:
        conn.execute(statement)
    for _, _, statement in aside:
        conn.execute(statement)


def up(conn):
    for table in TABLES:
        if _table(conn, table) and not _table_used(conn, table):
            conn.execute(f"DROP TABLE {table}")
    for table, column in STEP_CHECKS:
        sql = _with_improve(conn, table, column)
        if sql is not None:
            _rebuild(conn, table, sql)
    conn.execute(
        "INSERT OR IGNORE INTO maintenance_steps(key,enabled,frequency,updated_at,updated_by_id) "
        "VALUES('improve',1,'day','2000-01-01T00:00:00.000000Z','migration')"
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS improve_items(
 id TEXT PRIMARY KEY,
 scope_kind TEXT NOT NULL CHECK (scope_kind IN ('company','pipeline')),
 scope_id TEXT NOT NULL DEFAULT '',
 node_kind TEXT NOT NULL CHECK (node_kind IN ('company','pipeline','stage','bot')),
 node_id TEXT NOT NULL DEFAULT '',
 object TEXT NOT NULL CHECK (object IN ('org_rule','stage_rule','doc','setting','consider')),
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
    )
    conn.execute("CREATE INDEX IF NOT EXISTS improve_items_scope ON improve_items(status, scope_kind, scope_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS improve_items_node ON improve_items(node_kind, node_id)")
