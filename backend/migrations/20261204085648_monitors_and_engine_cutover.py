"""Monitors (backend/monitor_core.py) on the three policy stores, and the task engine without its stuck ladder.

- `org_rules.questions`, `rules.questions`: a gate's or a wake rule's typed Decide questions ('[]': none, the rule acts
  as before). A gate's fail-closed behavior is read from `if_broken`; neither store gets a limits column.
- `org_rule_holds.expires_at`: when an undecided hold is kept unsent (HELD_HOURS after it was written, as before, now on
  the row). Open holds get theirs from `created_at`.
- `stage_rules`: what a sweep Monitor needs: `on_kind` (what it watches; existing rows from their scope),
  `target_id` (a task-scoped Monitor's task), `questions`, `then_map` (answer to action), `every_minutes`,
  `recheck_minutes` and `limits`. A legacy row with a decision model question (`jev`) is left as it is: listed as not
  acting, never run.
- `monitor_pending`: a message a wake rule with questions kept quiet, one row per delivery (message, recipient), until
  the Monitor pass settles it. `monitor_checks`: one row per (sweep Monitor, target), its mark, lease and last verdict.
  Facts-only timers keep `stage_rule_marks`.
- The stuck ladder is gone: an open visit the ladder had raised (level `manager` or `person`) goes back to its owner
  with no tries and no due try, and the ❓ the ladder asked a person with ("... stuck on ...", or a requirement headed
  `Stuck`) is taken back. A person's own OKs and share waits stay. The visits columns stay (nothing reads them now).

Running it again changes nothing.
"""

NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
# The words the ladder's question to a person always carried (never_stuck.STUCK_WHY before this release).
LADDER_WHY = "%The ladder tried it and no manager can take it.%"

COLUMNS = (
    ("org_rules", "questions", "TEXT NOT NULL DEFAULT '[]'"),
    ("org_rule_holds", "expires_at", "TEXT"),
    ("rules", "questions", "TEXT NOT NULL DEFAULT '[]'"),
    (
        "stage_rules",
        "on_kind",
        "TEXT NOT NULL DEFAULT 'stage' CHECK (on_kind IN ('company','pipeline','stage','task','system'))",
    ),
    ("stage_rules", "target_id", "TEXT NOT NULL DEFAULT ''"),
    ("stage_rules", "questions", "TEXT NOT NULL DEFAULT '[]'"),
    ("stage_rules", "then_map", "TEXT NOT NULL DEFAULT '{}'"),
    ("stage_rules", "every_minutes", "INTEGER"),
    ("stage_rules", "recheck_minutes", "INTEGER"),
    ("stage_rules", "limits", "TEXT NOT NULL DEFAULT '{}'"),
)

STATEMENTS = (
    "CREATE TABLE IF NOT EXISTS monitor_pending (message_id TEXT NOT NULL, recipient_id TEXT NOT NULL, "
    "source_kind TEXT NOT NULL, rule_id TEXT NOT NULL, rule_revision INTEGER NOT NULL DEFAULT 1, lease_token TEXT, "
    "lease_until TEXT, state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','enqueued','kept_note',"
    "'superseded','failed_floor')), created_at TEXT NOT NULL, settled_at TEXT, PRIMARY KEY (message_id, recipient_id))",
    "CREATE INDEX IF NOT EXISTS monitor_pending_due ON monitor_pending(state, lease_until)",
    "CREATE TABLE IF NOT EXISTS monitor_checks (rule_id TEXT NOT NULL, target_id TEXT NOT NULL, "
    "rule_revision INTEGER NOT NULL DEFAULT 1, visit_id TEXT, snooze_id TEXT, seen_mark TEXT NOT NULL DEFAULT '', "
    "next_due_at TEXT, retry_after TEXT, lease_token TEXT, lease_until TEXT, last_verdict TEXT, last_action TEXT, "
    "last_outcome TEXT, last_acted_at TEXT, acted_mark TEXT NOT NULL DEFAULT '', checked_at TEXT, "
    "PRIMARY KEY (rule_id, target_id))",
    "CREATE INDEX IF NOT EXISTS monitor_checks_due ON monitor_checks(next_due_at, retry_after)",
    # The Quiet floor and the one-action-a-snapshot rule read a target's Monitors by target.
    "CREATE INDEX IF NOT EXISTS monitor_checks_target ON monitor_checks(target_id, last_acted_at)",
)


def _columns(conn, table):
    return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _has(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def up(conn):
    for table, column, kind in COLUMNS:
        if _has(conn, table) and column not in _columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    for statement in STATEMENTS:
        conn.execute(statement)
    if _has(conn, "org_rule_holds"):
        conn.execute(
            "UPDATE org_rule_holds SET expires_at = strftime('%Y-%m-%dT%H:%M:%fZ', created_at, '+24 hours') "
            "WHERE state='held' AND expires_at IS NULL"
        )
    if _has(conn, "stage_rules"):
        # What each existing row watches, from its scope: no pipeline is the company's, no stages the pipeline's.
        conn.execute(
            "UPDATE stage_rules SET on_kind = CASE WHEN COALESCE(pipeline_id, '') = '' THEN 'company' "
            "WHEN stages = '[]' THEN 'pipeline' ELSE 'stage' END WHERE target_id = '' AND questions = '[]'"
        )
    if _has(conn, "visits"):
        conn.execute(
            "UPDATE visits SET level='owner', tries=0, person_id=NULL, next_try_at=NULL "
            "WHERE left_at IS NULL AND level IN ('manager', 'person')"
        )
        conn.execute("UPDATE visits SET next_try_at=NULL WHERE left_at IS NULL AND next_try_at IS NOT NULL")
    if _has(conn, "question_marks") and _has(conn, "messages"):
        conn.execute(
            f"UPDATE question_marks SET cleared_at={NOW}, cleared_reason='taken_back', cleared_by_id='keeper' "
            "WHERE cleared_at IS NULL AND message_id IN (SELECT id FROM messages WHERE body LIKE ?)",
            (LADDER_WHY,),
        )
    if _has(conn, "requirements"):
        conn.execute(
            f"UPDATE requirements SET withdrawn_at={NOW} WHERE withdrawn_at IS NULL AND visit_id IS NOT NULL "
            "AND json_valid(settings) AND json_extract(settings, '$.title') = 'Stuck'"
        )
