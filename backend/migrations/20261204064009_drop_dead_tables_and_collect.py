"""Tables and columns nothing reads or writes, and the Collect maintenance step, which nothing read.

- `factory_manager_runs`, `factory_manager_actions`: the Factory Manager's log; its pass and its route are gone.
- `stage_keep_warm`, `pipelines.keep_warm_hours`: keep-warm's settings. Migration 20261113235427_keep_warm_hours, which
  made them, is retired below the v0.6.0 floor, so nothing pending makes them again.
- `call_voice_options`: a call's voice effort, never read.
- `memory_tidy_passes`, `memory_tidy_packets`: the retired nightly memory tidy pilot's ledger.
- `thread_followups`, `thread_earlier_notices`, `email_legacy_automations`, `entity_views`: ledgers and views of
  features that are gone.
- `ask_ingest_settings.chores_budget`: the request model still accepts the field and drops it.
- The `collect` step: its step log rows go first, since they reference the step.

No index, trigger, view or foreign key outside these tables names a dropped column, so each column goes with a plain
DROP COLUMN. Children are dropped before parents. Each step checks first, so a second run changes nothing.
"""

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


def up(conn):
    for table in TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    for table, column in COLUMNS:
        if column in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    if _table(conn, "maintenance_steps"):
        if _table(conn, "maintenance_run_steps"):
            conn.execute("DELETE FROM maintenance_run_steps WHERE step='collect'")
        conn.execute("DELETE FROM maintenance_steps WHERE key='collect'")
