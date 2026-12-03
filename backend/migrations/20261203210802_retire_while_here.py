"""A stage's "While here" timers retire, and a pipeline holds its own snooze limits.

- Every live per-stage Late rule (`sr_late_<stage id>`, builtin `late`), Quiet bot tasks (`sr_quiet_bot_tasks`) and
  Snooze only for a real wait (`sr_real_wait`, the decision model's question on a bot's snooze) is retired, and so is a
  suggested change to one. Their matches still waiting for a manager's wake are dropped, so none is told after this.
  Support's reply-time timers (`sr_support_waits`, 24 h; `sr_urgent_support`, 1 h) stay as they are.
- `pipelines.max_snoozes`: how many times a bot may snooze a task in one stage (NULL reads as 3,
  task_engine.MAX_SNOOZES). `pipelines.max_snooze_hours`: the furthest end a bot's snooze may have, in hours (NULL: no
  limit). A snooze past either is refused, never shortened (task_engine.snooze_limit).

- A task already resting at level `person` (the never-stuck ladder stopped) with no open ❓ and no tell of Quiet bot
  tasks in its visit had only that rule to reach someone. It is marked due (`visits.next_try_at`), so the next
  never-stuck pass asks a person about it once, as a task that rests from now on is asked (never_stuck `_rested_due`).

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


def _mark_resting(conn, tables, ts):
    """Mark due each open task's resting visit that nothing reaches someone about any more (the module's docstring)."""
    if not {"visits", "tasks"} <= tables or not {"level", "next_try_at", "left_at"} <= _columns(conn, "visits"):
        return
    asked = (
        "AND NOT EXISTS (SELECT 1 FROM question_marks q WHERE q.task_id = v.task_id AND q.cleared_at IS NULL) "
        if "question_marks" in tables
        else ""
    )
    told = (
        "AND NOT EXISTS (SELECT 1 FROM stage_rule_marks k WHERE k.rule_id = 'sr_quiet_bot_tasks' "
        "AND k.task_id = v.task_id AND k.outcome = 'told' AND substr(k.mark, 1, length(v.id)) = v.id) "
        if "stage_rule_marks" in tables
        else ""
    )
    conn.execute(
        "UPDATE visits SET next_try_at=? WHERE id IN (SELECT v.id FROM visits v JOIN tasks t ON t.id = v.task_id "
        f"WHERE v.level = 'person' AND v.left_at IS NULL AND v.next_try_at IS NULL AND t.status = 'open' {asked}{told})",
        (ts,),
    )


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
    ts = _now()
    _mark_resting(conn, tables, ts)
    if "stage_rules" not in tables:
        return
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
