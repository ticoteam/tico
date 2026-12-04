# pyright: strict
"""Sweep Rules whose When is a timer (backend/stage_rules.py, `then = 'monitor'`), run on the Heartbeat
(`monitor_sweep`).

Both facts-only ($0 free, blank `ask`/`jev`) and Decide-evaluated (plain-English `ask`/`jev`) timer Rules share one
set of timer helpers and one `monitor_checks` state table:

- `in_stage`: N hours in the stage, not counting time snoozed (`_spent`), from when it entered or a person last
  answered on it, whichever is later (`last_answers`);
- `quiet`: N hours since the task's last activity (entered, `visits.last_change_at`, non-Tico/non-Rule message, or
  snooze ended);
- `waiting_person`: N hours that the first thing it waits on has been a person (`waiting_on.PERSON`).

Facts-only ($0) sweeps (e.g., Support waits 24 h, Urgent support waits 1 h):
- Never acquire a Decide engine.
- Include human-owned routed tasks (parity with Support SLAs).
- Batch manager wakes per `(rule, manager)` per pass (up to `LISTED = 30` tasks + overflow count), charging ONE limit
  hit per batch (`manager.tell_urgent` when timer <= 1 h or condition names `urgent` tag, else `manager.tell`).
- Urgent rules run before routine rules and suppress the routine twin within the same quiet period.

Decide-evaluated sweeps (e.g., Stuck check 2 h quiet):
- Lease due checks in a short write, build blobs in a read, ask Decide outside any transaction (`monitor_core.ask`),
  and settle each check in a short write fenced on lease, rule revision, and `evidence_mark`.
- 2-step Stuck escalation in code: for `do = "wake_owner"`, 1st `yes` wakes owner (`step = 0`), 2nd `yes` on the same
  unchanged `evidence_mark` escalates to pipeline manager (`step = 1`), then silent until evidence moves or the 72 h
  Quiet floor catches it. Decide's short reason is passed only quoted/stripped (max 160 chars).
"""

import json
import logging
from collections.abc import Sequence
from typing import Any

from . import hubdb as _hubdb
from . import task_calls, task_depends

log = logging.getLogger(__name__)
Row = dict[str, Any]
H: Any = _hubdb


def _mod(name: str) -> Any:
    """A module read lazily, named literally so the PR test map can follow it."""
    if name == "stage_rules":
        from . import stage_rules as found
    elif name == "task_engine":
        from . import task_engine as found
    elif name == "task_wakes":
        from . import task_wakes as found
    elif name == "waiting_on":
        from . import waiting_on as found
    else:
        raise ValueError(name)
    return found


KINDS = ("in_stage", "quiet", "waiting_person")
LEASE = 50  # Decide-evaluated checks one pass leases, at most
LEASE_S = 300  # how long a pass holds its lease before another may take it
RETRY = (5, 60)  # minutes a Decide check waits after Decide could not answer (exponential backoff)
EVIDENCE = 12  # messages a Decide blob quotes, newest kept
EVERY_MINUTES = 30  # default recheck interval while escalating on an unchanged snapshot
RECHECK_MINUTES = 360  # default recheck interval after Decide says no / unsure (6 hours)
# Precedence when two Rules act on one task in a pass: narrower scope first.
ORDER = {"task": 0, "stage": 1, "pipeline": 2, "company": 3, "system": 4}

# A task's last activity: entered its stage, engine saw it change, someone other than Tico wrote in its room (not a
# Rule's own note), or a snooze on this visit ended.
_ACTIVE = (
    "MAX(v.entered_at, COALESCE(v.last_change_at, ''), COALESCE((SELECT MAX(m.created_at) FROM messages m "
    "WHERE m.conversation_id = t.conversation_id AND m.sender_id <> 'keeper' "
    "AND json_extract(m.refs, '$.monitor') IS NULL), ''), "
    "COALESCE((SELECT MAX(z.ended_at) FROM snoozes z WHERE z.task_id = t.id AND z.visit_id = v.id), ''))"
)
_SNOOZED = "EXISTS (SELECT 1 FROM snoozes z WHERE z.task_id = t.id AND z.ended_at IS NULL)"
_OPEN_WORK = (
    "SELECT t.id, t.title, t.number, t.owner_id, t.pipeline_id, t.stage_id, t.conversation_id, "
    f"v.id AS visit_id, v.entered_at, s.name AS stage_name, {_ACTIVE} AS active_at, "
    f"{task_depends.BLOCKED % 't'} AS blocked, {_SNOOZED} AS snoozed "
    "FROM tasks t JOIN visits v ON v.task_id = t.id AND v.left_at IS NULL JOIN stages s ON s.id = t.stage_id "
    "WHERE t.pipeline_id IS NOT NULL AND t.status = 'open' AND s.kind = 'work' AND s.by_hand = 0"
)
_TASKS = _OPEN_WORK + f" AND NOT {_SNOOZED}"
_BLOCKER_ACTIVE = (
    "SELECT t.id, t.number, COALESCE(t.prefix, p.prefix), "
    f"COALESCE((SELECT {_ACTIVE} FROM visits v WHERE v.task_id = t.id AND v.left_at IS NULL), t.updated_at) "
    "FROM tasks t LEFT JOIN pipelines p ON p.id = t.pipeline_id WHERE t.id IN (SELECT value FROM json_each(?))"
)
_MARK = (
    "SELECT v.id, COALESCE(v.last_change_at, ''), "
    "COALESCE((SELECT MAX(COALESCE(m.edited_at, m.created_at)) || '/' || COUNT(*) FROM messages m "
    "WHERE m.conversation_id = t.conversation_id AND m.deleted_at IS NULL AND m.hidden_at IS NULL "
    "AND json_extract(m.refs, '$.monitor') IS NULL), ''), "
    "COALESCE((SELECT z.id FROM snoozes z WHERE z.task_id = t.id AND z.ended_at IS NULL), ''), t.version "
    "FROM tasks t JOIN visits v ON v.task_id = t.id AND v.left_at IS NULL WHERE t.id = ?"
)
_EVIDENCE = (
    "SELECT m.sender_id, m.created_at, m.body FROM messages m WHERE m.conversation_id = ? AND m.deleted_at IS NULL "
    "AND m.hidden_at IS NULL AND m.restricted = 0 AND json_extract(m.refs, '$.monitor') IS NULL "
    "ORDER BY m.created_at DESC, m.id DESC LIMIT ?"
)


# ----------------------------------------------------------------------------- shared timer helpers
def _support_rule(rule: Row) -> bool:
    SR = _mod("stage_rules")
    return bool({SR.SUPPORT_WAITS, SR.URGENT_SUPPORT} & {rule.get("id"), rule.get("builtin")})


def _in_scope(rule: Row, task: Row) -> bool:
    if rule.get("pipeline_id") and rule["pipeline_id"] != task["pipeline_id"]:
        return False
    return not rule["stages"] or task["stage_id"] in rule["stages"]


def _started(conn: Any, rule: Row, task: Row) -> str | None:
    """When this task's timer started, or None when it has none now (e.g., waiting_person with no person wait)."""
    kind = rule["timer_kind"]
    if kind == "quiet":
        return str(task["active_at"])
    if kind == "in_stage":
        entered, answered = str(task["entered_at"]), task.get("answered_at")
        return str(answered) if answered and str(answered) > entered else entered
    E, W = _mod("task_engine"), _mod("waiting_on")
    row = E.task(conn, task["id"])
    waits: list[Any] = W.of(conn, row) if row else []
    if not waits or waits[0].state != W.PERSON:
        return None
    return max(str(waits[0].since or ""), task["entered_at"])


def _due(conn: Any, rule: Row, task: Row, started: str, at: str) -> bool:
    seconds = rule["hours"] * 3600
    start = H.parse_ts(started)
    now = H.parse_ts(at)
    if not start or not now or float((now - start).total_seconds()) < seconds:
        return False
    return rule["timer_kind"] != "in_stage" or _spent(conn, task, started, at) >= seconds


def _matches(conn: Any, rule: Row, task: Row) -> bool:
    """The rule's fixed If (`cond`): `turn` checks whose turn it is (bot/person); other keys delegate to stage_rules."""
    SR, E, W = _mod("stage_rules"), _mod("task_engine"), _mod("waiting_on")
    row = E.task(conn, task["id"])
    if not row or not _in_scope(rule, row):
        return False
    turn = (rule.get("cond") or {}).get("turn")
    if turn and task.get("blocked"):
        asked = [w.who for w in W.of(conn, row) if w.state == W.PERSON]
        if _kind(asked[0] if asked else row.get("owner_id")) != turn:
            return False
    elif turn:
        waits: list[Any] = W.of(conn, row)
        who: str | None = W.turn(conn, row, waits) or (waits[0].who if waits and waits[0].state == W.PERSON else None)
        if _kind(who) != turn:
            return False
    return bool(SR.matches(conn, rule, row)[0])


def _kind(actor: str | None) -> str | None:
    return "bot" if H.is_bot(actor) else "person" if H.is_human(actor) else None


def _quiet_blockers(conn: Any, task: Row, hours: float, at: str) -> list[tuple[str, float]]:
    """(name, hours quiet) of each task this blocked one waits on, when every one of them has had no change for
    `hours`; [] when one moved or it waits on none."""
    blockers = task_depends.blockers(conn, str(task["id"]))
    if not blockers:
        return []
    since = dict(blockers)
    now = H.parse_ts(at)
    out: list[tuple[str, float]] = []
    for blocker_id, number, prefix, active in conn.execute(_BLOCKER_ACTIVE, (json.dumps(list(since)),)).fetchall():
        last = H.parse_ts(max(str(active or ""), str(since.get(blocker_id) or "")))
        if not now or not last:
            return []
        quiet = float((now - last).total_seconds()) / 3600
        if quiet < hours:
            return []
        ref = task_depends.ref({"id": blocker_id, "number": number, "prefix": prefix})
        out.append((task_calls.named(conn, blocker_id, ref), quiet))
    return sorted(out, key=lambda one: -one[1])


def _manager(conn: Any, task: Row, own: bool = False) -> str | None:
    """The pipeline's manager bot, when it may read the task and is not its owner (`own=True` for Support SLAs)."""
    found = conn.execute("SELECT manager_id FROM pipelines WHERE id=?", (task["pipeline_id"],)).fetchone()
    manager: str | None = found[0] if found else None
    if not H.is_bot(manager) or (manager == task.get("owner_id") and not own):
        return None
    row = H.task(conn, task["id"])
    return manager if row and H.task_private_readable(conn, manager, row) else None


def last_answers(conn: Any, visits: Sequence[tuple[str, str, str]]) -> dict[str, str]:
    """{visit id: when a person last answered on it} for (visit id, task id, entered at) rows."""
    if not visits:
        return {}
    out: dict[str, str] = {}
    rows = json.dumps([list(v) for v in visits])
    for visit_id, at in conn.execute(
        "SELECT a.visit_id, MAX(a.created_at) FROM answers a WHERE a.by_id LIKE 'human:%' AND a.visit_id IN "
        "(SELECT json_extract(value, '$[0]') FROM json_each(?)) GROUP BY a.visit_id",
        (rows,),
    ).fetchall():
        out[str(visit_id)] = str(at)
    for visit_id, at in conn.execute(
        "SELECT json_extract(v.value, '$[0]'), MAX(q.cleared_at) FROM json_each(?) v "
        "JOIN question_marks q ON q.task_id = json_extract(v.value, '$[1]') "
        "WHERE q.cleared_at IS NOT NULL AND q.cleared_at >= json_extract(v.value, '$[2]') "
        "AND q.cleared_reason IN ('replied', 'no_longer_reachable') GROUP BY json_extract(v.value, '$[0]')",
        (rows,),
    ).fetchall():
        vid = str(visit_id)
        if at and str(at) > out.get(vid, ""):
            out[vid] = str(at)
    return out


def _spent(conn: Any, task: Row, started: str, at: str) -> float:
    """Seconds between `started` and `at` the task was not snoozed."""
    start, end = H.parse_ts(started), H.parse_ts(at)
    if not start or not end or end <= start:
        return 0.0
    spans = conn.execute(
        "SELECT created_at, ended_at FROM snoozes WHERE task_id = ? AND created_at < ? "
        "AND (ended_at IS NULL OR ended_at > ?)",
        (task["id"], at, started),
    ).fetchall()
    return float((end - start).total_seconds()) - _covered(spans, started, at)


def _covered(spans: Sequence[tuple[Any, Any]], start: str, end: str) -> float:
    """Seconds in [start, end] covered by the union of (begun, ended) spans."""
    lo, hi = H.parse_ts(start), H.parse_ts(end)
    if not lo or not hi or hi <= lo:
        return 0.0
    cut: list[tuple[Any, Any]] = []
    for begun, ended in spans:
        a, b = H.parse_ts(begun), H.parse_ts(ended or end)
        if a and b:
            a, b = max(a, lo), min(b, hi)
            if b > a:
                cut.append((a, b))
    total, reach = 0.0, None
    for a, b in sorted(cut):
        if reach is not None and a < reach:
            a = reach
        if b > a:
            total += float((b - a).total_seconds())
            reach = b if reach is None else max(reach, b)
    return total


# ----------------------------------------------------------------------------- sweep Rules (facts-only & Decide)
def monitor_rules(conn: Any) -> list[Row]:
    """Every active sweep Rule in force: `then = 'monitor'` (excluding system:health), both blank-ask ($0 facts-only)
    and plain-English Decide rules. Sorted urgent first, then narrowest scope first."""
    SR = _mod("stage_rules")
    actions = _mod_actions()
    if not SR.has_table(conn):
        return []
    out: list[Row] = []
    for row in conn.execute(
        "SELECT * FROM stage_rules WHERE then_do IN ('monitor', 'tell_manager') AND on_kind <> 'system' "
        "AND status='active' AND retired_at IS NULL ORDER BY created_at, id"
    ).fetchall():
        rule: Row = SR.view(row)
        timer: Row = rule["timer"]
        try:
            hours = float(timer["hours"])
        except (KeyError, TypeError, ValueError):
            continue
        if timer.get("kind") not in KINDS or hours <= 0 or SR.not_acting(rule):
            continue
        out.append({**rule, "timer_kind": timer["kind"], "hours": hours})
    return sorted(
        out,
        key=lambda r: (
            0 if actions.is_urgent(r) else 1,
            ORDER.get(str(r.get("on_kind") or "stage"), 9),
            str(r.get("created_at") or ""),
            str(r.get("id") or ""),
        ),
    )


def evidence_mark(conn: Any, task_id: str) -> tuple[str, str, str, int] | None:
    """(mark, visit id, snooze id, task version) of the task now, or None when it has no open visit. The mark moves
    with any change, answer or message, never with a Rule's own note."""
    found = conn.execute(_MARK, (task_id,)).fetchone()
    if not found:
        return None
    return f"{found[0]}|{found[1]}|{found[2]}", str(found[0]), str(found[3] or ""), int(found[4] or 0)


def _candidates(conn: Any, found: list[Row], at: str) -> list[tuple[Row, Row]]:
    """(rule, task) for every task each sweep Rule's facts catch now: in scope, timer due, quiet blockers if blocked,
    fixed If true, and (for bot-owned tasks) no live run or queued wake on the way."""
    if not found:
        return []
    task_wakes = _mod("task_wakes")
    tasks: list[Row] = [dict(r) for r in conn.execute(_TASKS).fetchall()]
    if not tasks:
        return []
    if any(rule["timer_kind"] == "waiting_person" or (rule.get("cond") or {}).get("turn") for rule in found):
        _mod("waiting_on").prime(conn, [t["id"] for t in tasks])
    if any(rule["timer_kind"] == "in_stage" for rule in found):
        answered = last_answers(conn, [(str(t["visit_id"]), str(t["id"]), str(t["entered_at"])) for t in tasks])
        for task in tasks:
            task["answered_at"] = answered.get(str(task["visit_id"]))
    live = task_wakes.live_bots(conn, at)
    out: list[tuple[Row, Row]] = []
    for rule in found:
        target = str(rule.get("target_id") or "")
        for task in tasks:
            if target and task["id"] != target:
                continue
            if not _in_scope(rule, task):
                continue
            started = _started(conn, rule, task)
            if not started or not _due(conn, rule, task, started, at):
                continue
            if task.get("blocked") and not _quiet_blockers(conn, task, rule["hours"], at):
                continue
            if not _matches(conn, rule, task):
                continue
            owner = task.get("owner_id")
            if H.is_bot(owner) and str(rule.get("do") or "") != _mod_actions().TELL_MANAGER:
                row = _mod("task_engine").task(conn, task["id"])
                if row and (
                    task_wakes.live_run(conn, row, owner, at, live) or task_wakes.queued(conn, task["id"], owner)
                ):
                    continue
            out.append((rule, task))
    return out


def _suppressed_by_urgent(conn: Any, rule: Row, task: Row) -> bool:
    """Suppress a routine manager-tell rule when an urgent rule already alerted for this task in the same quiet
    period (since `task['active_at']`)."""
    actions = _mod_actions()
    if actions.is_urgent(rule):
        return False
    rows = conn.execute(
        "SELECT mc.rule_id, sr.timer, sr.cond FROM monitor_checks mc "
        "JOIN stage_rules sr ON sr.id = mc.rule_id "
        "WHERE mc.target_id = ? AND mc.rule_id <> ? AND mc.visit_id = ? "
        "AND mc.last_acted_at IS NOT NULL AND mc.last_acted_at >= ?",
        (task["id"], rule["id"], task["visit_id"], task["active_at"]),
    ).fetchall()
    for _rid, raw_timer, raw_cond in rows:
        other = {"timer": _mod_core().parse(raw_timer, {}), "cond": _mod_core().parse(raw_cond, {})}
        if actions.is_urgent(other):
            return True
    return False


def _facts_mark(rule: Row, task: Row, visit_id: str, raw_mark: str) -> str:
    """Dedup mark for a facts-only sweep rule. Quiet-period timers key on `(visit_id, active_at)` so editing an
    existing comment never re-alerts during the same quiet period."""
    if rule.get("timer_kind") == "quiet":
        return f"{visit_id}|quiet|{task['active_at']}"
    return raw_mark


def _sweep_facts_only(store: Any, at: str) -> dict[str, int]:
    """Run all facts-only ($0, blank `ask`) sweep Rules without ever acquiring Decide. Reads candidates outside any
    write lock, then opens short per-rule write transactions that re-check active revision and evidence mark."""
    actions = _mod_actions()
    done = {"checked": 0, "acted": 0, "left_alone": 0, "waiting": 0, "stale": 0}
    with store.read() as conn:
        facts_rules = [r for r in monitor_rules(conn) if not r.get("ask")]
        if not facts_rules:
            return done
        raw_candidates = _candidates(conn, facts_rules, at)
        if not raw_candidates:
            return done
        candidates: list[tuple[Row, Row, str]] = []
        for rule, task in raw_candidates:
            snap = evidence_mark(conn, task["id"])
            if snap and not snap[2]:
                candidates.append((rule, task, snap[0]))
        if not candidates:
            return done
    # Group by rule in priority order (urgent rules first so quiet-period twin suppression sees urgent writes).
    by_rule: dict[str, list[tuple[Row, Row, str]]] = {}
    rule_order: list[str] = []
    for rule, task, read_mark in candidates:
        rid = str(rule["id"])
        if rid not in by_rule:
            by_rule[rid] = []
            rule_order.append(rid)
        by_rule[rid].append((rule, task, read_mark))
    for rid in rule_order:
        pairs = by_rule[rid]
        rule = pairs[0][0]
        do = str(rule.get("do") or actions.WAKE_OWNER)
        revision = int(rule.get("revision") or 1)
        with store.transaction() as conn:
            live_rule = conn.execute(
                "SELECT revision FROM stage_rules WHERE id=? AND status='active' AND retired_at IS NULL", (rid,)
            ).fetchone()
            if not live_rule or int(live_rule[0] or 1) != revision:
                continue
            if do == actions.TELL_MANAGER:
                batches: dict[str, list[tuple[Row, str, str, str]]] = {}
                for _, task, read_mark in pairs:
                    now = evidence_mark(conn, task["id"])
                    if not now or now[2] or now[0] != read_mark:  # gone, snoozed, or moved since read
                        continue
                    raw_mark, visit_id, snooze_id, _version = now
                    mark = _facts_mark(rule, task, visit_id, raw_mark)
                    if _already_settled(conn, rid, task["id"], mark, revision, at):
                        continue
                    if _suppressed_by_urgent(conn, rule, task):
                        _record_check(
                            conn,
                            rid,
                            task["id"],
                            revision,
                            visit_id,
                            snooze_id,
                            mark,
                            None,
                            actions.LEAVE_ALONE,
                            "suppressed_urgent",
                            False,
                            at,
                            step=0,
                        )
                        done["checked"] += 1
                        done["left_alone"] += 1
                        continue
                    manager = _manager(conn, task, own=_support_rule(rule))
                    if not manager:
                        continue
                    batches.setdefault(manager, []).append((task, mark, visit_id, snooze_id))
                for manager, items in batches.items():
                    batch_key = "|".join(f"{t['id']}:{m}" for t, m, _, _ in items)
                    result = actions.tell_manager_batch(
                        conn, rule, manager, [t for t, _, _, _ in items], batch_key=batch_key
                    )
                    acted = result.outcome in ("queued", "delivered")
                    retry_at = (
                        result.until
                        if result.outcome == "deferred"
                        else (H.shift(at, minutes=1) if result.outcome == "unavailable" else None)
                    )
                    for task, mark, visit_id, snooze_id in items:
                        _record_check(
                            conn,
                            rid,
                            task["id"],
                            revision,
                            visit_id,
                            snooze_id,
                            mark,
                            retry_at,
                            actions.TELL_MANAGER if acted else None,
                            result.outcome,
                            acted,
                            at,
                            step=1 if acted else 0,
                        )
                        done["checked"] += 1
                        done["acted" if acted else "left_alone"] += 1
                continue
            # Non-batch facts-only rule (e.g., wake_owner): run per task with 2-step escalation.
            for _, task, read_mark in pairs:
                now = evidence_mark(conn, task["id"])
                if not now or now[2] or now[0] != read_mark:
                    continue
                raw_mark, visit_id, snooze_id, _version = now
                mark = _facts_mark(rule, task, visit_id, raw_mark)
                if _already_settled(conn, rid, task["id"], mark, revision, at):
                    continue
                prior = conn.execute(
                    "SELECT seen_mark, step FROM monitor_checks WHERE rule_id=? AND target_id=?", (rid, task["id"])
                ).fetchone()
                step = int(prior[1] or 0) if prior and str(prior[0] or "") == mark else 0
                action = actions.escalation_action(do, step)
                if action in actions.MUTATING and _already_acted(conn, rid, task["id"], mark):
                    action = actions.LEAVE_ALONE
                result = actions.run(conn, rule, task["id"], action, mark=mark, visit_id=visit_id, step=step)
                acted = action in actions.MUTATING and result.outcome in ("queued", "delivered")
                next_step = step + 1 if acted else step
                next_due = (
                    result.until
                    if result.outcome == "deferred"
                    else (
                        H.shift(at, minutes=1)
                        if result.outcome == "unavailable"
                        else (
                            H.shift(at, minutes=EVERY_MINUTES)
                            if acted and actions.escalation_action(do, next_step) != actions.LEAVE_ALONE
                            else None
                        )
                    )
                )
                _record_check(
                    conn,
                    rid,
                    task["id"],
                    revision,
                    visit_id,
                    snooze_id,
                    mark,
                    next_due,
                    action if acted else None,
                    result.outcome,
                    acted,
                    at,
                    step=next_step,
                )
                done["checked"] += 1
                done["acted" if acted else "left_alone"] += 1
    return done


def _already_settled(conn: Any, rule_id: str, task_id: str, mark: str, revision: int, at: str) -> bool:
    """Whether a facts-only check for (rule, task) does not need to run now (same mark & revision, and either
    already finished with no next_due_at or next_due_at is still in the future)."""
    row = conn.execute(
        "SELECT seen_mark, rule_revision, next_due_at, last_outcome FROM monitor_checks WHERE rule_id=? AND target_id=?",
        (rule_id, task_id),
    ).fetchone()
    if not row:
        return False
    seen_mark, seen_rev, next_due, last_outcome = row
    if str(seen_mark or "") != mark or int(seen_rev or 0) != revision:
        return False
    if last_outcome == "deferred" and next_due and str(next_due) <= at:
        return False
    if next_due and str(next_due) <= at:
        return False
    return True


def _record_check(
    conn: Any,
    rule_id: str,
    task_id: str,
    revision: int,
    visit_id: str,
    snooze_id: str,
    mark: str,
    next_due: str | None,
    action: str | None,
    outcome: str,
    acted: bool,
    at: str,
    *,
    step: int,
) -> None:
    conn.execute(
        "INSERT INTO monitor_checks (rule_id, target_id, rule_revision, visit_id, snooze_id, seen_mark, next_due_at, "
        "last_action, last_outcome, last_acted_at, acted_mark, checked_at, step) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(rule_id, target_id) DO UPDATE SET "
        "rule_revision=excluded.rule_revision, visit_id=excluded.visit_id, snooze_id=excluded.snooze_id, "
        "seen_mark=excluded.seen_mark, next_due_at=excluded.next_due_at, retry_after=NULL, lease_token=NULL, "
        "lease_until=NULL, last_action=COALESCE(excluded.last_action, monitor_checks.last_action), "
        "last_outcome=excluded.last_outcome, "
        "last_acted_at=CASE WHEN ? THEN excluded.last_acted_at ELSE monitor_checks.last_acted_at END, "
        "acted_mark=CASE WHEN ? THEN excluded.acted_mark ELSE monitor_checks.acted_mark END, "
        "checked_at=excluded.checked_at, step=excluded.step",
        (
            rule_id,
            task_id,
            revision,
            visit_id,
            snooze_id or None,
            mark,
            next_due,
            action,
            outcome,
            at if acted else None,
            mark if acted else "",
            at,
            step,
            1 if acted else 0,
            1 if acted else 0,
        ),
    )


def _lease(store: Any, at: str) -> tuple[str, list[Row]]:
    """Lease up to LEASE due Decide-evaluated (`ask != ''`) checks."""
    token = H.new_id()
    until = H.shift(at, seconds=LEASE_S)
    taken: list[Row] = []
    with store.read() as conn:
        found = [r for r in monitor_rules(conn) if r.get("ask")]
        if not found:
            return token, []
        raw_candidates = _candidates(conn, found, at)
        if not raw_candidates:
            return token, []
        candidates: list[tuple[Row, Row, str]] = []
        for rule, task in raw_candidates:
            snap = evidence_mark(conn, task["id"])
            if snap and not snap[2]:
                candidates.append((rule, task, snap[0]))
        if not candidates:
            return token, []
    with store.transaction() as conn:
        for rule, task, read_mark in candidates:
            if len(taken) >= LEASE:
                break
            now = evidence_mark(conn, task["id"])
            if not now or now[2] or now[0] != read_mark:
                continue
            mark, visit_id, snooze_id, version = now
            revision = int(rule.get("revision") or 1)
            conn.execute(
                "INSERT OR IGNORE INTO monitor_checks (rule_id, target_id, rule_revision, visit_id, seen_mark) "
                "VALUES (?,?,?,?, '')",
                (rule["id"], task["id"], revision, visit_id),
            )
            claimed = conn.execute(
                "UPDATE monitor_checks SET lease_token=?, lease_until=? WHERE rule_id=? AND target_id=? "
                "AND (lease_until IS NULL OR lease_until <= ?) AND (retry_after IS NULL OR retry_after <= ?) "
                "AND ((next_due_at IS NOT NULL AND next_due_at <= ?) OR seen_mark <> ? OR rule_revision <> ?)",
                (token, until, rule["id"], task["id"], at, at, at, mark, revision),
            ).rowcount
            if claimed:
                taken.append(
                    {
                        "rule": rule,
                        "task": task,
                        "mark": mark,
                        "visit_id": visit_id,
                        "snooze_id": snooze_id,
                        "version": version,
                    }
                )
    return token, taken


def _item(conn: Any, check: Row) -> Any:
    """The blob one Decide check asks about: trusted task facts plus quoted messages."""
    core = _mod_core()
    task: Row = check["task"]
    row = _mod("task_engine").task(conn, task["id"])
    private = bool(row and H.task_private(conn, row))
    quiet_h = None
    start, now = H.parse_ts(str(task["active_at"])), H.parse_ts(H.now())
    if start and now:
        quiet_h = round(float((now - start).total_seconds()) / 3600, 1)
    last = (
        _mod("task_wakes").last_run(conn, row, task.get("owner_id")) if row and H.is_bot(task.get("owner_id")) else None
    )
    facts: Row = {
        "stage": task["stage_name"],
        "quiet_hours": quiet_h,
        "owner": _kind(task.get("owner_id")),
        "blocked": bool(task.get("blocked")),
        "snoozed": bool(task.get("snoozed")),
        "last_run": (last or {}).get("state"),
        "waits_on": [w.state for w in _mod("waiting_on").of(conn, row)][:5] if row else [],
    }
    evidence = [
        {"by": _kind(str(m[0])) or "tico", "at": str(m[1] or ""), "text": str(m[2] or "")}
        for m in reversed(conn.execute(_EVIDENCE, (task["conversation_id"], EVIDENCE)).fetchall())
    ]
    return core.Item(
        id=str(task["id"]),
        target={"kind": "task", "title": str(task.get("title") or "")},
        facts=facts,
        evidence=evidence,
        private=private,
        reader_key=f"task:{task['id']}" if private else "company",
        mark=str(check["mark"]),
    )


def _mod_core() -> Any:
    from . import monitor_core

    return monitor_core


def _engine(store: Any) -> Any:
    from . import judge

    decide: Any = judge
    with store.read() as c:
        return decide.server_engine(store, c, decide.primary_engine(store.settings, store))


def monitor_sweep(store: Any, at: str | None = None, *, engine: Any = ...) -> dict[str, int]:
    """One sweep pass on the Heartbeat:
    1. Run all facts-only ($0, blank `ask`) rules directly without ever acquiring Decide.
    2. Lease due Decide-evaluated (`ask != ''`) checks, ask Decide outside any transaction, and settle each fenced
       on its lease, rule revision, and `evidence_mark`."""
    core = _mod_core()
    at = str(at or H.now())
    done = _sweep_facts_only(store, at)
    token, taken = _lease(store, at)
    if not taken:
        return done
    asks: Any = _engine(store) if engine is ... else engine
    by_rule: dict[str, list[Row]] = {}
    for check in taken:
        by_rule.setdefault(str(check["rule"]["id"]), []).append(check)
    for checks in by_rule.values():
        rule = checks[0]["rule"]
        with store.read() as c:
            items = [_item(c, check) for check in checks]
        asked = core.ask(store, asks, rule, items)
        for check, answer in zip(checks, asked.answers, strict=True):
            outcome = _settle_check(store, token, check, answer, at)
            done["checked"] += 1
            done[outcome] = done.get(outcome, 0) + 1
    return done


def _settle_check(store: Any, token: str, check: Row, answer: Any, at: str) -> str:
    """Settle one Decide-evaluated sweep check with 2-step Stuck escalation in code and quoted Decide reason."""
    core, actions = _mod_core(), _mod_actions()
    rule: Row = check["rule"]
    task_id = str(check["task"]["id"])
    with store.transaction() as conn:
        held = conn.execute(
            "SELECT * FROM monitor_checks WHERE rule_id=? AND target_id=? AND lease_token=?",
            (rule["id"], task_id, token),
        ).fetchone()
        if not held:
            return "stale"
        held = dict(held)
        live = conn.execute(
            "SELECT revision FROM stage_rules WHERE id=? AND status='active' AND retired_at IS NULL", (rule["id"],)
        ).fetchone()
        if not live or int(live[0] or 1) != int(rule.get("revision") or 1):
            _release(conn, rule["id"], task_id)
            return "stale"
        if isinstance(answer, BaseException):
            prev = core.parse(held.get("last_verdict"), {})
            fails = int(prev.get("fails") or 0) + 1 if isinstance(prev, dict) else 1
            wait = min(RETRY[1], RETRY[0] * 2 ** (fails - 1))
            conn.execute(
                "UPDATE monitor_checks SET retry_after=?, lease_token=NULL, lease_until=NULL, last_outcome=?, "
                "last_verdict=?, checked_at=? WHERE rule_id=? AND target_id=?",
                (
                    H.shift(at, minutes=wait),
                    "failed",
                    json.dumps({"fails": fails, "error": str(getattr(answer, "code", "") or type(answer).__name__)}),
                    at,
                    rule["id"],
                    task_id,
                ),
            )
            return "waiting"
        now = evidence_mark(conn, task_id)
        if not now or (now[0], now[2], now[3]) != (check["mark"], check["snooze_id"], check["version"]):
            _release(conn, rule["id"], task_id)
            return "stale"
        do = str(rule.get("do") or actions.WAKE_OWNER)
        if do != actions.TELL_MANAGER and _on_the_way(conn, check["task"], at):
            _release(conn, rule["id"], task_id)
            return "stale"
        verdict = core.verdict(answer)
        same_mark = str(held.get("seen_mark") or "") == str(check["mark"])
        step = int(held.get("step") or 0) if same_mark else 0
        if verdict["word"] == "yes":
            action = actions.escalation_action(do, step)
            if action in actions.MUTATING and _already_acted(conn, rule["id"], task_id, check["mark"]):
                action = actions.LEAVE_ALONE
                verdict = {**verdict, "superseded": True}
        else:
            action = actions.LEAVE_ALONE
        result = actions.run(
            conn,
            rule,
            task_id,
            action,
            mark=check["mark"],
            visit_id=check["visit_id"],
            step=step,
            reason=str(verdict.get("reason") or ""),
        )
        acted = action in actions.MUTATING and result.outcome in ("queued", "delivered")
        next_step = step + 1 if acted else step
        if result.outcome == "deferred" and result.until:
            next_due: str | None = result.until
        elif acted:
            # If further escalation exists for this snapshot (e.g. step 0 -> step 1 manager), recheck after EVERY_MINUTES;
            # once escalation steps are exhausted, stop paying Decide until evidence_mark changes (Quiet floor handles 72h).
            next_due = (
                H.shift(at, minutes=EVERY_MINUTES)
                if actions.escalation_action(do, next_step) != actions.LEAVE_ALONE
                else None
            )
        else:
            next_due = H.shift(at, minutes=RECHECK_MINUTES)
        conn.execute(
            "UPDATE monitor_checks SET rule_revision=?, visit_id=?, snooze_id=?, seen_mark=?, next_due_at=?, "
            "retry_after=NULL, lease_token=NULL, lease_until=NULL, last_verdict=?, last_action=?, last_outcome=?, "
            "last_acted_at=CASE WHEN ? THEN ? ELSE last_acted_at END, "
            "acted_mark=CASE WHEN ? THEN ? ELSE acted_mark END, checked_at=?, step=? "
            "WHERE rule_id=? AND target_id=?",
            (
                int(rule.get("revision") or 1),
                check["visit_id"],
                check["snooze_id"] or None,
                check["mark"],
                next_due,
                json.dumps({"word": verdict["word"], "noul": verdict["noul"], "reason": verdict["reason"]}),
                action if result.outcome != "deferred" else held.get("last_action"),
                result.outcome,
                1 if acted else 0,
                at,
                1 if acted else 0,
                check["mark"],
                at,
                next_step,
                rule["id"],
                task_id,
            ),
        )
        return "acted" if acted else "left_alone"


def _already_acted(conn: Any, rule_id: str, task_id: str, mark: str) -> bool:
    """Another Rule already acted on this task for this exact snapshot."""
    return (
        conn.execute(
            "SELECT 1 FROM monitor_checks WHERE target_id=? AND rule_id<>? AND acted_mark=? LIMIT 1",
            (task_id, rule_id, mark),
        ).fetchone()
        is not None
    )


def _on_the_way(conn: Any, task: Row, at: str) -> bool:
    """Whether the task's owner bot has a live run on it or a wake queued for it."""
    owner = task.get("owner_id")
    if not H.is_bot(owner):
        return False
    task_wakes = _mod("task_wakes")
    row = _mod("task_engine").task(conn, task["id"])
    return bool(row and (task_wakes.live_run(conn, row, owner, at) or task_wakes.queued(conn, task["id"], owner)))


def _release(conn: Any, rule_id: str, task_id: str) -> None:
    conn.execute(
        "UPDATE monitor_checks SET lease_token=NULL, lease_until=NULL WHERE rule_id=? AND target_id=?",
        (rule_id, task_id),
    )


def _mod_actions() -> Any:
    from . import monitor_actions

    return monitor_actions
