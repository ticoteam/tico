"""A stage's "While here" timers retire, and a pipeline holds its own snooze limits.

- Every live per-stage Late rule (`sr_late_<stage id>`, builtin `late`), Quiet bot tasks (`sr_quiet_bot_tasks`) and
  Snooze only for a real wait (`sr_real_wait`, the decision model's question on a bot's snooze) is retired, and so is a
  suggested change to one. Their matches still waiting for a manager's wake are dropped, so none is told after this.
  Support's reply-time timers (`sr_support_waits`, 24 h; `sr_urgent_support`, 1 h) stay as they are.
- `pipelines.max_snoozes`: how many times a bot may snooze a task in one stage (NULL reads as 3,
  task_engine.MAX_SNOOZES). `pipelines.max_snooze_hours`: the furthest end a bot's snooze may have, in hours (NULL: no
  limit). A snooze past either is refused, never shortened (task_engine.snooze_limit).

A rule retired here stays retired: nothing seeds it again (stage_rules.DEFAULTS no longer lists it).
"""

from datetime import datetime, timezone

RETIRED = ("sr_real_wait", "sr_quiet_bot_tasks")
# A Late rule by its builtin or by the id the preset and the release migration gave it.
WHICH = "(builtin = 'late' OR id LIKE 'sr\\_late\\_%' ESCAPE '\\' OR id IN (?, ?))"


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def up(conn):
    tables = _tables(conn)
    if "pipelines" in tables:
        have = _columns(conn, "pipelines")
        if "max_snoozes" not in have:
            conn.execute(
                "ALTER TABLE pipelines ADD COLUMN max_snoozes INTEGER CHECK (max_snoozes IS NULL OR max_snoozes > 0)"
            )
        if "max_snooze_hours" not in have:
            conn.execute(
                "ALTER TABLE pipelines ADD COLUMN max_snooze_hours INTEGER "
                "CHECK (max_snooze_hours IS NULL OR max_snooze_hours > 0)"
            )
    if "stage_rules" not in tables:
        return
    ts = _now()
    ids = [row[0] for row in conn.execute(f"SELECT id FROM stage_rules WHERE {WHICH}", RETIRED)]
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    conn.execute(
        f"UPDATE stage_rules SET retired_at=?, updated_at=? WHERE retired_at IS NULL "
        f"AND (id IN ({marks}) OR (status='suggested' AND suggests IN ({marks})))",
        (ts, ts, *ids, *ids),
    )
    if "stage_rule_marks" in tables:
        conn.execute(
            f"UPDATE stage_rule_marks SET outcome='dropped' WHERE outcome='pending' AND rule_id IN ({marks})", ids
        )
