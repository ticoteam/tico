"""Plain-English stage rules: a requirement the decision model checks, and a stage a task may skip.

- `requirements.kind` also takes `check`: a requirement whose plain-English rubric (`settings.rubric`) the decision
  model checks against the task (backend/task_requirements.py `_check`). The table is rebuilt with `check` added to its
  kind list; every other column, row, index and trigger is kept. `page_verdicts` is not touched.
- `task_verdicts`: the decision model's verdict on one task, for a `check` requirement or a stage's Skip this stage
  when rule (`subject_kind`), keyed by the visit, the digest of what it was shown (backend/task_snapshots.py) and the
  hash of the question it was asked. `pending` while owed (`due_at`), then `pass`, `fail`, `unsure` or `error`.
- `task_verdict_wakes`: the wakes a failed check sent, once per (visit, requirement, failed parts), apart from the
  quiet notes, so a note never stands in for a wake.
- `stage_skips`: a stage a task skipped on its way forward (`skipped`, with the PR heads it was skipped at), and a
  stage a move back took that right away from (`revoked`), until the task is done or closed (`cleared_at`). A skip
  never writes a visit.

Running it again changes nothing.
"""

import re

FOREIGN_KEYS_OFF = True

KIND_LIST = re.compile(r"(kind\s+IN\s*\()([^)]*'owner_done'[^)]*)(\))", re.IGNORECASE)

TABLES = (
    "CREATE TABLE IF NOT EXISTS task_verdicts (id TEXT PRIMARY KEY, "
    "subject_kind TEXT NOT NULL CHECK (subject_kind IN ('requirement', 'stage_rule')), subject_id TEXT NOT NULL, "
    "task_id TEXT NOT NULL, visit_id TEXT NOT NULL, snapshot_digest TEXT NOT NULL, rule_hash TEXT NOT NULL, "
    "verdict TEXT NOT NULL DEFAULT 'pending' CHECK (verdict IN ('pending', 'pass', 'fail', 'unsure', 'error')), "
    "parts_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(parts_json)), reason TEXT NOT NULL DEFAULT '', "
    "snapshot_json TEXT CHECK (snapshot_json IS NULL OR json_valid(snapshot_json)), model TEXT, "
    "cost_usd REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, due_at TEXT, created_at TEXT NOT NULL, "
    "updated_at TEXT NOT NULL, "
    "UNIQUE (subject_kind, subject_id, task_id, visit_id, snapshot_digest, rule_hash))",
    "CREATE INDEX IF NOT EXISTS task_verdicts_owed ON task_verdicts(due_at) WHERE verdict = 'pending'",
    "CREATE INDEX IF NOT EXISTS task_verdicts_task ON task_verdicts(task_id, visit_id)",
    "CREATE TABLE IF NOT EXISTS task_verdict_wakes (visit_id TEXT NOT NULL, requirement_id TEXT NOT NULL, "
    "failed_key TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('wake', 'note')), task_id TEXT NOT NULL, "
    "verdict_id TEXT, created_at TEXT NOT NULL, PRIMARY KEY (visit_id, requirement_id, failed_key, kind))",
    "CREATE INDEX IF NOT EXISTS task_verdict_wakes_task ON task_verdict_wakes(task_id)",
    "CREATE TABLE IF NOT EXISTS stage_skips (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, stage_id TEXT NOT NULL, "
    "kind TEXT NOT NULL CHECK (kind IN ('skipped', 'revoked')), rule_id TEXT, visit_id TEXT, verdict_id TEXT, "
    "heads_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(heads_json)), reason TEXT NOT NULL DEFAULT '', "
    "by_actor TEXT NOT NULL, created_at TEXT NOT NULL, cleared_at TEXT, "
    "CHECK (kind = 'revoked' OR rule_id IS NOT NULL))",
    "CREATE INDEX IF NOT EXISTS stage_skips_live ON stage_skips(task_id, stage_id, kind) WHERE cleared_at IS NULL",
)


def _columns(conn, table):
    return [str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')]


def _with_check(match):
    kinds = [kind.strip() for kind in match.group(2).split(",")]
    if "'check'" not in kinds:
        kinds.append("'check'")
    return match.group(1) + ", ".join(kinds) + match.group(3)


def _rebuild(conn):
    """`requirements` with `check` in its kind list. A rebuild re-checks every trigger and view, so they step aside
    and go back as they were."""
    found = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='requirements'").fetchone()
    if not found:
        return
    sql = str(found[0])
    new_sql = KIND_LIST.sub(_with_check, sql, count=1)
    if new_sql == sql:
        return
    new_sql = re.sub(
        r"^\s*CREATE\s+TABLE\s+(IF\s+NOT\s+EXISTS\s+)?\"?requirements\"?", "CREATE TABLE requirements_new", new_sql
    )
    columns = ", ".join(f'"{column}"' for column in _columns(conn, "requirements"))
    indexes = [
        row[0]
        for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='requirements' AND sql IS NOT NULL"
        )
    ]
    aside = conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE type IN ('trigger', 'view') AND sql IS NOT NULL"
    ).fetchall()
    for kind, name, _sql in aside:
        conn.execute(f'DROP {kind.upper()} IF EXISTS "{name}"')
    conn.execute(new_sql)
    conn.execute(f"INSERT INTO requirements_new ({columns}) SELECT {columns} FROM requirements")
    conn.execute("DROP TABLE requirements")
    conn.execute("ALTER TABLE requirements_new RENAME TO requirements")
    for statement in indexes:
        conn.execute(statement)
    for _kind, _name, statement in aside:
        conn.execute(statement)


def up(conn):
    _rebuild(conn)
    for statement in TABLES:
        conn.execute(statement)
