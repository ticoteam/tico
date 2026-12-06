"""The company-wide Stuck check (`sr_stuck_check`) becomes a rule on each stage a bot works.

Stall detection lives on the stage: when the company's Stuck check is in force, each live work stage in its scope
whose owner is not a person (a bot, the task's assignee, one of several bots, or nobody set yet) gets its own copy,
`sr_stall_<stage id>`: the same timer, condition (`turn: bot`, so it still fires only on a bot's turn), question and
action, editable and removable there like any stage rule. The company rule is then retired, and stage_rules.DEFAULTS no
longer lists it, so nothing seeds it again and a new company or pipeline has none. A Stuck check the company had
retired or edited into a suggestion stays as it is, and no stage gets a copy. Support's reply-time rules and the 72 h
Quiet floor (backend/never_stuck.py) are left alone.

A copy starts its own checks: a task the company rule had already woken its owner about is judged again from the
first step, so its owner may be woken once more before the manager is told.

Running it again changes nothing: the company rule is retired after the first run.
"""

import json
from datetime import datetime, timezone

STUCK = "sr_stuck_check"
BY = "keeper"  # hubdb_core.TICO_ACTOR


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _person(owner):
    return str(owner or "").startswith("human:")


def up(conn):
    if not {"stage_rules", "stages", "pipelines"} <= _tables(conn):
        return
    cols = _columns(conn, "stage_rules")
    row = conn.execute(
        f"SELECT {', '.join(cols)} FROM stage_rules WHERE id=? AND retired_at IS NULL AND status='active'", (STUCK,)
    ).fetchone()
    if not row:
        return
    rule = dict(zip(cols, row, strict=True))
    try:
        only = [str(s) for s in json.loads(rule.get("stages") or "[]")]
    except ValueError:
        only = []
    scope = "AND s.pipeline_id = ? " if rule.get("pipeline_id") else ""
    stages = conn.execute(
        "SELECT s.id, s.pipeline_id, s.owner FROM stages s JOIN pipelines p ON p.id = s.pipeline_id "
        f"WHERE s.kind = 'work' AND s.retired_at IS NULL AND p.retired_at IS NULL {scope}"
        "ORDER BY s.pipeline_id, s.position, s.id",
        (rule["pipeline_id"],) if scope else (),
    ).fetchall()
    ts = _now()
    for stage_id, pipeline_id, owner in stages:
        if _person(owner) or (only and stage_id not in only):
            continue
        copy = dict(rule)
        copy.update(
            # not `sr_stuck_…`: a stage whose id is "check" would take the company rule's own id
            id=f"sr_stall_{stage_id}",
            pipeline_id=pipeline_id,
            stages=json.dumps([stage_id]),
            builtin="",
            created_by=BY,
            created_at=ts,
            updated_at=ts,
            retired_at=None,
            revision=1,
        )
        if "on_kind" in copy:
            copy["on_kind"] = "stage"
        if "suggests" in copy:
            copy["suggests"] = ""
        if "target_id" in copy:
            copy["target_id"] = ""
        conn.execute(
            f"INSERT OR IGNORE INTO stage_rules ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [copy[c] for c in cols],
        )
    conn.execute("UPDATE stage_rules SET retired_at=?, updated_at=? WHERE id=?", (ts, ts, STUCK))
    # A suggested change to the company rule has nothing left to change.
    conn.execute(
        "UPDATE stage_rules SET retired_at=?, updated_at=? WHERE retired_at IS NULL AND status='suggested' "
        "AND suggests=?",
        (ts, ts, STUCK),
    )
