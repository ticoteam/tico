# pyright: strict
"""What a sweep Rule may do to a task (`leave_alone`, `wake_owner`, `tell_manager`).

Every action runs as Tico (`H.TICO_ACTOR`) through guarded engine writes and carries
`refs = {"monitor": <rule id>, "monitor_action": <action>}`: a Rule's own note is never read as activity by a sweep
(stage_rule_timers' evidence mark, never_stuck's Quiet floor), and a wake it writes passes through wake rules untouched
(rules._judge), so a Rule never triggers itself or another Rule.

2-step Stuck escalation in code:
- A Rule with `do = "wake_owner"` wakes the owner bot on step 0 (`yes` #1 for `(rule, task, visit, evidence_mark)`).
- On step 1 (`yes` #2 on the same unchanged `evidence_mark`), it escalates once to the pipeline's manager bot (must be
  a bot, != owner, readable by manager, preserving trusted manager-wake classification at claim).
- On step 2+, it stays silent (`leave_alone`) until `evidence_mark` moves or the 72h Quiet floor catches it.

P0-2 wake-production deduplication:
- `turn_budgets.py` keeps `attempt_id` untouched so lease-expiry retries, crash retries, undelivered steers, and
  unused-lease refunds stay intact.
- Rule-produced wakes deduplicate BEFORE enqueuing by `(rule_id, task_id, visit_id, evidence_mark, step)` via both
  `monitor.action` limit key and `wake_key`.

Batched manager wakes (`tell_manager_batch`) for facts-only $0 SLA sweeps:
- Groups due tasks per `(manager, rule)` per pass (up to `LISTED = 30` tasks + overflow count), charging ONE limit hit
  per batch (`manager.tell_urgent` when timer <= 1 h or condition names `urgent` tag, else `manager.tell`).
- Revalidates open status, tag/condition match, and manager read access at send time.
"""

import hashlib
from dataclasses import dataclass
from typing import Any

from . import hubdb as _hubdb
from . import monitor_core

Row = dict[str, Any]
H: Any = _hubdb

LEAVE_ALONE = "leave_alone"
WAKE_OWNER = "wake_owner"
TELL_MANAGER = "tell_manager"
SWEEP = (LEAVE_ALONE, WAKE_OWNER, TELL_MANAGER)
MUTATING = frozenset({WAKE_OWNER, TELL_MANAGER})
OUTCOMES = ("left_alone", "queued", "delivered", "deferred", "refused", "failed")
LISTED = 30  # tasks named in one batched manager wake before "and N more"


def acts(do: object) -> bool:
    """Whether a sweep Rule's configured action (`do`) acts on tasks (`wake_owner` or `tell_manager`)."""
    return str(do or "") in MUTATING


def escalation_action(do: str, step: int) -> str:
    """The action to run on this `step` (0-based) for an unchanged `evidence_mark`:
    - `wake_owner`: step 0 -> `wake_owner`, step 1 -> `tell_manager`, step 2+ -> `leave_alone`.
    - `tell_manager`: step 0 -> `tell_manager`, step 1+ -> `leave_alone`."""
    if do == WAKE_OWNER:
        return WAKE_OWNER if step == 0 else (TELL_MANAGER if step == 1 else LEAVE_ALONE)
    if do == TELL_MANAGER:
        return TELL_MANAGER if step == 0 else LEAVE_ALONE
    return LEAVE_ALONE


def is_urgent(rule: Row) -> bool:
    """Derived urgency (no `urgent: true` knob): timer <= 1 h OR condition names the `urgent` tag."""
    raw_timer = rule.get("timer")
    timer: Row = raw_timer if isinstance(raw_timer, dict) else {}
    hours = timer.get("hours")
    if isinstance(hours, (int, float)) and not isinstance(hours, bool) and float(hours) <= 1.0:
        return True
    raw_cond = rule.get("cond")
    cond: Row = raw_cond if isinstance(raw_cond, dict) else {}
    label = str(cond.get("label") or "").strip().lower()
    if label == "urgent":
        return True
    labels = cond.get("labels")
    if isinstance(labels, list) and any(str(x).strip().lower() == "urgent" for x in labels):
        return True
    return False


@dataclass(frozen=True)
class Outcome:
    outcome: str
    detail: str = ""
    until: str | None = None  # a deferred action's room again
    action: str = LEAVE_ALONE


def refs(rule_id: str, action: str) -> Row:
    return {"monitor": rule_id, "monitor_action": action}


def run(
    conn: Any,
    monitor: Row,
    task_id: str,
    action: str,
    *,
    mark: str = "",
    visit_id: str = "",
    step: int = 0,
    reason: str = "",
) -> Outcome:
    """Carry out `action` on `task_id` for `monitor` in the caller's write transaction, deduplicated by
    `(rule_id, task_id, visit_id, mark, step)` before enqueuing any wake."""
    if action not in SWEEP:
        return Outcome("refused", f"{action} is not a Rule's action", action=action)
    if action == LEAVE_ALONE:
        return Outcome("left_alone", action=LEAVE_ALONE)
    from . import task_engine as E

    row: Row | None = E.task(conn, task_id)
    if not row or row["status"] != "open" or not row.get("visit"):
        return Outcome("refused", "the task is not open", action=action)
    vid = visit_id or str(row["visit"]["id"])
    from . import limits

    # P0-2: one deterministic action_id per (rule, task, visit, evidence_mark, step, action).
    action_id = f"monitor.action:{monitor['id']}:{task_id}:{vid}:{_short(mark)}:{step}:{action}"
    taken = limits.take(conn, action_id, {f"monitor:{monitor['id']}": "monitor.action"})
    if isinstance(taken, limits.Limited):
        return Outcome("deferred", taken.words(), taken.until, action=action)
    if not taken.charged:
        # Already produced for this exact (rule, task, visit, mark, step) — deduplicate before enqueuing.
        return Outcome("refused", "already acted for this snapshot and step", action=action)
    conn.execute("SAVEPOINT monitor_action")
    try:
        done = _ACTIONS[action](conn, monitor, row, vid, mark, step, reason)
    except (H.Refused, ValueError, KeyError) as exc:
        conn.execute("ROLLBACK TO monitor_action")
        conn.execute("RELEASE monitor_action")
        done = Outcome("refused", type(exc).__name__, action=action)
    else:
        conn.execute("RELEASE monitor_action")
    if done.outcome not in ("queued", "delivered"):
        if taken.charged:
            limits.release_action(conn, action_id)  # nothing changed, so nothing is charged
        return done
    H.event(
        conn,
        H.TICO_ACTOR,
        "monitor.acted",
        task_id,
        {"monitor": monitor["id"], "action": action, "step": step, "outcome": done.outcome},
    )
    return done


def _line(monitor: Row, said: str, reason: str = "") -> str:
    """A Rule's words: its name plus a fixed sentence, and Decide's quoted/sanitized reason on its own line if any."""
    head = f"Rule {monitor.get('name') or monitor['id']}: {said}"
    why = monitor_core.quoted_reason(reason)
    return f"{head}\n{why}" if why else head


def _wake_owner(conn: Any, monitor: Row, row: Row, visit_id: str, mark: str, step: int, reason: str) -> Outcome:
    from . import task_wakes

    owner = row.get("owner_id")
    if not H.is_bot(owner) or not H.task_private_readable(conn, owner, row):
        return Outcome("refused", "no owner bot that reads it", action=WAKE_OWNER)
    said = "this task looks stalled. Move it on, or say what it waits on."
    visit = row["visit"]
    key = f"{row['id']}:{visit_id}:{task_wakes.MONITOR}:{monitor['id']}:{step}:{WAKE_OWNER}:{_short(mark)}"
    body = task_wakes.body(conn, row, _line(monitor, said, reason), to=owner)
    added = task_wakes.add(
        conn, row, owner, visit, body, wake_key=key, quiet=False, refs=refs(monitor["id"], WAKE_OWNER)
    )
    if not added:
        return Outcome("refused", "already told for this snapshot", action=WAKE_OWNER)
    return Outcome("queued", action=WAKE_OWNER)


def _tell_manager(conn: Any, monitor: Row, row: Row, visit_id: str, mark: str, step: int, reason: str) -> Outcome:
    from . import limits
    from . import rules as R

    manager = (row.get("pipeline") or {}).get("manager_id")
    if not H.is_bot(manager) or manager == row.get("owner_id") or not H.task_private_readable(conn, manager, row):
        return Outcome("refused", "no manager bot that reads it", action=TELL_MANAGER)
    limit_name = "manager.tell_urgent" if is_urgent(monitor) else "manager.tell"
    tell_id = f"{limit_name}:{monitor['id']}:{row['id']}:{visit_id}:{_short(mark)}:{step}"
    taken = limits.take(conn, tell_id, {str(manager): limit_name})
    if isinstance(taken, limits.Limited):
        return Outcome("deferred", taken.words(), taken.until, action=TELL_MANAGER)
    if not taken.charged:
        return Outcome("refused", "already told manager for this snapshot", action=TELL_MANAGER)
    text = _line(
        monitor,
        f"task #{row.get('number') or row['id']} needs attention. Pick it up, reassign it or ask a person.",
        reason,
    )
    ok, detail = R._tell_bot(
        conn, monitor["id"], H.actor_id(manager), text, refs(monitor["id"], TELL_MANAGER), wake=True, task=row
    )
    if not ok:
        limits.release_action(conn, tell_id)
        return Outcome("unavailable", str(detail), action=TELL_MANAGER)
    return Outcome("queued", action=TELL_MANAGER)


def _named(row: Row) -> str:
    return (
        f"#{row['number']} {row.get('title') or ''}".strip()
        if row.get("number")
        else str(row.get("title") or row["id"])
    )


def tell_manager_batch(
    conn: Any,
    rule: Row,
    manager: str,
    rows: list[Row],
    *,
    batch_key: str,
) -> Outcome:
    """Send ONE batched manager wake for a facts-only ($0) SLA sweep rule, charging ONE limit hit per batch
    (`manager.tell_urgent` when derived-urgent, else `manager.tell`). Revalidates manager bot status, open status,
    and per-task read access at send time."""
    from . import limits
    from . import rules as R
    from . import stage_rules as SR

    if not H.is_bot(manager):
        return Outcome("refused", "manager is not a bot", action=TELL_MANAGER)
    from . import stage_rule_timers as SRT

    listed: list[Row] = []
    seen: set[str] = set()
    for row in rows:
        tid = str(row["id"])
        if tid in seen:
            continue
        live = H.task(conn, tid)
        if not live or live.get("status") != "open" or not H.task_private_readable(conn, manager, live):
            continue
        if rule.get("cond") and not SRT._matches(conn, rule, {**live, "blocked": row.get("blocked")}):
            continue
        seen.add(tid)
        listed.append(live)
    if not listed:
        return Outcome("refused", "no readable open tasks left", action=TELL_MANAGER)
    limit_name = "manager.tell_urgent" if is_urgent(rule) else "manager.tell"
    tell_id = f"{limit_name}:batch:{rule['id']}:{manager}:{_short(batch_key)}"
    taken = limits.take(conn, tell_id, {str(manager): limit_name})
    if isinstance(taken, limits.Limited):
        return Outcome("deferred", taken.words(), taken.until, action=TELL_MANAGER)
    if not taken.charged:
        return Outcome("refused", "already told manager for this batch", action=TELL_MANAGER)
    n = len(listed)
    rule_name = str(rule.get("name") or rule["id"])
    body = [f"Rule {rule_name}: {n} task{'' if n == 1 else 's'}."]
    body += [f"- {_named(row)}" for row in listed[:LISTED]]
    if n > LISTED:
        body.append(f"- and {n - LISTED} more")
    body.append("Look at each: do it, reassign it, ask a person, snooze it or close it.")
    text = "\n".join(body)
    msg_refs: Row = {
        **refs(str(rule["id"]), TELL_MANAGER),
        "wake": "stage_rules",
        "tasks": [row["id"] for row in listed],
    }
    ok, detail = R._tell_bot(conn, str(rule["id"]), H.actor_id(manager), text, msg_refs, wake=True)
    if not ok:
        limits.release_action(conn, tell_id)
        return Outcome("unavailable", str(detail), action=TELL_MANAGER)
    name = str(H.actor_name(conn, manager))
    for row in listed:
        SR.record(conn, row["id"], rule, f"Rule {rule_name}: {name} was told", H.TICO_ACTOR, "told", {"to": manager})
    H.event(
        conn,
        H.TICO_ACTOR,
        "monitor.acted",
        str(rule["id"]),
        {"monitor": rule["id"], "action": TELL_MANAGER, "manager": manager, "tasks": len(listed), "outcome": "queued"},
    )
    return Outcome("queued", action=TELL_MANAGER)


def _short(mark: str) -> str:
    return hashlib.sha256(mark.encode()).hexdigest()[:12]


_ACTIONS: dict[str, Any] = {
    WAKE_OWNER: _wake_owner,
    TELL_MANAGER: _tell_manager,
}
