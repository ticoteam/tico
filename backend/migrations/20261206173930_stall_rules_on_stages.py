"""A rule watches a stage: each rule on a whole pipeline or the whole company becomes a rule on each stage it covered.

A stage rule with no stage list applied to every work stage of its pipeline (`pipeline_id`), or of every pipeline (no
`pipeline_id`, the company's). Each such active rule (Support's "Support waits" and "Urgent support waits" among them)
is copied onto every live work stage it covered, `<rule id>_on_<stage id>`: the same When, timer, conditions, question,
action and name, its `builtin` kept so the code that knows a default still knows its copies (stage_rule_timers
`_support_rule`). A timer rule is copied only onto the stages its timer read (stage_rule_timers reads no stage tasks
leave by hand); a rule acting on an event, onto every work stage. The rule is then retired, with any suggested change
to it.

Left as they are, and logged: a suggested rule (a bot's, waiting on a person; nothing to copy until it is accepted), a
rule on a retired pipeline, and one that covers no live stage. A system rule (the Health Monitor), a task's own rule
and a rule that already names its stages are not touched.

A copy starts its own checks, so a task the pipeline's rule had already acted on may be acted on once more. Running it
again changes nothing: every rule it copied is retired.
"""

import json
import logging
from datetime import datetime, timezone

log = logging.getLogger(__name__)


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _stages(conn, pipeline_id, timer_only):
    """The live work stages a rule on `pipeline_id` ('' for every live pipeline) covered, in board order."""
    where = ["s.kind = 'work'", "s.retired_at IS NULL", "p.retired_at IS NULL"]
    args = []
    if pipeline_id:
        where.append("s.pipeline_id = ?")
        args.append(pipeline_id)
    if timer_only:
        where.append("s.by_hand = 0")
    return conn.execute(
        "SELECT s.id, s.pipeline_id FROM stages s JOIN pipelines p ON p.id = s.pipeline_id "
        f"WHERE {' AND '.join(where)} ORDER BY s.pipeline_id, s.position, s.id",
        args,
    ).fetchall()


def up(conn):
    if not {"stage_rules", "stages", "pipelines"} <= _tables(conn):
        return
    cols = _columns(conn, "stage_rules")
    rows = [
        dict(zip(cols, row, strict=True))
        for row in conn.execute(
            f"SELECT {', '.join(cols)} FROM stage_rules WHERE retired_at IS NULL ORDER BY created_at, id"
        ).fetchall()
    ]
    ts = _now()
    left = []
    for rule in rows:
        try:
            listed = json.loads(rule.get("stages") or "[]")
        except ValueError:
            listed = None
        if listed or rule.get("on_kind") == "system" or rule.get("target_id") or rule.get("then_do") == "skip":
            continue
        if rule.get("status") != "active":
            if not rule.get("suggests"):  # a change to another rule goes with that rule
                left.append(f"{rule['id']} (suggested)")
            continue
        pipeline_id = str(rule.get("pipeline_id") or "")
        if (
            pipeline_id
            and not conn.execute("SELECT 1 FROM pipelines WHERE id=? AND retired_at IS NULL", (pipeline_id,)).fetchone()
        ):
            left.append(f"{rule['id']} (retired pipeline)")
            continue
        events = [e for e in str(rule.get("event") or "").split(",") if e]
        stages = _stages(conn, pipeline_id, timer_only=events == ["timer"])
        if not stages:
            left.append(f"{rule['id']} (no live stage)")
            continue
        for stage_id, stage_pipeline in stages:
            copy = dict(rule)
            copy.update(
                id=f"{rule['id']}_on_{stage_id}",
                pipeline_id=stage_pipeline,
                stages=json.dumps([stage_id]),
                created_at=ts,
                updated_at=ts,
                retired_at=None,
                revision=1,
            )
            if "on_kind" in copy:
                copy["on_kind"] = "stage"
            if "suggests" in copy:
                copy["suggests"] = ""
            conn.execute(
                f"INSERT OR IGNORE INTO stage_rules ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                [copy[c] for c in cols],
            )
        conn.execute("UPDATE stage_rules SET retired_at=?, updated_at=? WHERE id=?", (ts, ts, rule["id"]))
        # A suggested change to the rule has nothing left to change.
        conn.execute(
            "UPDATE stage_rules SET retired_at=?, updated_at=? WHERE retired_at IS NULL AND status='suggested' "
            "AND suggests=?",
            (ts, ts, rule["id"]),
        )
    if left:
        log.warning("Rules left on a whole pipeline or the company: %s", ", ".join(left))
