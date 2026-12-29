"""Tables and columns nothing reads or writes.

- `factory_manager_runs`, `factory_manager_actions`: the Factory Manager's log; its pass and its route are gone.
- `stage_keep_warm`, `pipelines.keep_warm_hours`: keep-warm's settings. Migration 20261113235427_keep_warm_hours, which
  made them, is retired below the v0.6.0 floor, so nothing pending makes them again.
- `call_voice_options`: a call's voice effort, never read. Migration 20261118201928_voice_call_sessions makes it, so it
  runs first (CUTOVER_PREREQUISITES): run newest first, this file would otherwise run before it and leave the table.
- `memory_tidy_passes`, `memory_tidy_packets`: the retired nightly memory tidy pilot's ledger.
- `thread_followups`, `thread_earlier_notices`, `email_legacy_automations`, `entity_views`: ledgers and views of
  features that are gone.
- `ask_ingest_settings.chores_budget`: the request model still accepts the field and drops it; ask_ingest.save writes
  it while it is there.

The Collect maintenance step is gone from the code, but its `maintenance_steps` row and its `maintenance_run_steps`
rows stay: past runs show what they ran, and the code lists and runs only the steps it knows.

A table or column something else depends on stays: a view, a trigger or another table's foreign key naming a table, or
an index, view or trigger naming a column. Such an object comes from outside Tico (the baseline has none), and dropping
under it would delete rows through its foreign key or fail the start. Children are dropped before parents, so a parent
whose child went is free. Each step checks first, so a second run changes nothing.
"""

import re

TABLES = (
    "factory_manager_actions",
    "factory_manager_runs",
    "stage_keep_warm",
    "call_voice_options",
    "memory_tidy_packets",
    "memory_tidy_passes",
    "thread_followups",
    "thread_earlier_notices",
    "email_legacy_automations",
    "entity_views",
)
COLUMNS = (
    ("pipelines", "keep_warm_hours"),
    ("ask_ingest_settings", "chores_budget"),
)


def _table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _names(sql, word):
    return re.search(rf"(?<![\w$]){re.escape(word)}(?![\w$])", sql or "", re.IGNORECASE) is not None


def _table_used(conn, name):
    """A view, a trigger on another table, or another table's foreign key that names this table."""
    for kind, owner, other, sql in conn.execute("SELECT type, tbl_name, name, sql FROM sqlite_master"):
        if owner == name:  # the table itself, and its own indexes and triggers, go with it
            continue
        if kind in ("view", "trigger") and _names(sql, name):
            return True
        if kind == "table" and any(
            str(row[2]).lower() == name.lower() for row in conn.execute(f'PRAGMA foreign_key_list("{other}")')
        ):
            return True
    return False


def _column_used(conn, table, column):
    """An index on the table, or a view or trigger anywhere, that names the column (or a view selecting from the table)."""
    for kind, owner, sql in conn.execute("SELECT type, tbl_name, sql FROM sqlite_master WHERE type<>'table'"):
        if kind == "index" and owner != table:
            continue
        if _names(sql, column) or (kind == "view" and _names(sql, table)):
            return True
    indexes = [row[1] for row in conn.execute(f"PRAGMA index_list({table})")]
    return any(
        str(row[2]).lower() == column.lower()
        for index in indexes
        for row in conn.execute(f'PRAGMA index_info("{index}")')
    )


def up(conn):
    for table in TABLES:
        if _table(conn, table) and not _table_used(conn, table):
            conn.execute(f"DROP TABLE {table}")
    for table, column in COLUMNS:
        if column in _columns(conn, table) and not _column_used(conn, table, column):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
