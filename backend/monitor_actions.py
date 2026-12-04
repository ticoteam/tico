# pyright: strict
"""What a Monitor may do to a task, and nothing more (backend/monitor_core.py decides which).

Every action is Tico's (`H.TICO_ACTOR`), through the engine's own guarded writes, and carries
`refs = {"monitor": <rule id>, "monitor_action": <action>}`: a Monitor's note is never read as activity by a Monitor
(stage_rule_timers' evidence mark, never_stuck's Quiet floor), and a wake it writes is one wake rules let through
untouched (rules._judge), so a Monitor never sets itself or another Monitor off.

Sweep actions on a task (`SWEEP`): `leave_alone` (look again after `recheck_minutes`), `note_owner` (a quiet note to the
owner bot), `wake_owner`, `tell_manager` (the pipeline's manager bot, under `manager.tell`), `ask_person` (a ❓ to the
person the task falls to, `waiting_on.person_for`), `snooze` (`days`, 1 to 30, 7 by default), `unsnooze`, `add_tag` and
`remove_tag` (`tag`, one the company already has). No Monitor closes a task or moves it: stage moves stay with gates,
owners and people.

Each returns an `Outcome`: `left_alone`, `queued` (a wake or tell written), `delivered` (a note or ❓ shown), `deferred`
(a limit has no room: `until` says when), `refused` (the engine or a reader check said no) or `failed`. Every action but
`leave_alone` is charged to the Monitor's `monitor.action` limit first. A recipient is read again at the moment of
sending: a bot that may not read the task, or a person who cannot, is never told. With nobody who reads it to ask, the
task is held for Health (never_stuck.rules_hold rule 3, `UNREACHABLE`).
"""

import json
import uuid
from dataclasses import dataclass
from typing import Any

from . import hubdb as _hubdb

Row = dict[str, Any]
H: Any = _hubdb

LEAVE_ALONE = "leave_alone"
SWEEP = (
    LEAVE_ALONE,
    "note_owner",
    "wake_owner",
    "tell_manager",
    "ask_person",
    "snooze",
    "unsnooze",
    "add_tag",
    "remove_tag",
)
MUTATING = frozenset(SWEEP) - {LEAVE_ALONE}


def named(then_map: Any) -> list[str]:
    """Every action a sweep Monitor's `then_map` (a dict, or its saved JSON) may take."""
    if isinstance(then_map, str):
        try:
            then_map = json.loads(then_map)
        except ValueError:
            return []
    then: dict[str, Any] = then_map if isinstance(then_map, dict) else {}
    out: list[str] = [str(then.get("else") or "")]
    for rule in then.get("rules") or []:
        do = rule.get("do") if isinstance(rule, dict) else None
        out += [str(a) for a in do] if isinstance(do, list) else [str(do)]
    return out


def acts(then_map: Any) -> bool:
    """Whether a sweep Monitor's `then_map` names any action that changes a task (MUTATING)."""
    return any(a in MUTATING for a in named(then_map))


OUTCOMES = ("left_alone", "queued", "delivered", "deferred", "refused", "failed")
UNREACHABLE = "monitor.unreachable"  # the event: a Monitor's ask found nobody who reads the task (rules_hold rule 3)
SNOOZE_DAYS = (1, 30, 7)  # a Monitor's snooze: at least, at most, by default


@dataclass(frozen=True)
class Outcome:
    outcome: str
    detail: str = ""
    until: str | None = None  # a deferred action's room again


def refs(rule_id: str, action: str) -> Row:
    return {"monitor": rule_id, "monitor_action": action}


def run(conn: Any, monitor: Row, task_id: str, action: str, params: Row | None = None, *, mark: str = "") -> Outcome:
    """Carry out `action` on the task for `monitor`, in the caller's write transaction. `mark` is the snapshot the
    action is for: a wake for the same snapshot is written once."""
    params = params or {}
    if action not in SWEEP:
        return Outcome("refused", f"{action} is not a Monitor's action")
    if action == LEAVE_ALONE:
        return Outcome("left_alone")
    from . import task_engine as E

    row: Row | None = E.task(conn, task_id)
    if not row or row["status"] != "open" or not row.get("visit"):
        return Outcome("refused", "the task is not open")
    from . import limits

    # One id per (Monitor, task, snapshot, action): a retry of the same check is not charged twice.
    action_id = f"monitor.action:{monitor['id']}:{task_id}:{_short(mark)}:{action}"
    taken = limits.take(conn, action_id, {f"monitor:{monitor['id']}": "monitor.action"})
    if isinstance(taken, limits.Limited):
        return Outcome("deferred", taken.words(), taken.until)
    conn.execute("SAVEPOINT monitor_action")
    try:
        done = _ACTIONS[action](conn, monitor, row, params, mark)
    except (H.Refused, ValueError, KeyError) as exc:
        conn.execute("ROLLBACK TO monitor_action")
        conn.execute("RELEASE monitor_action")
        done = Outcome("refused", type(exc).__name__)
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
        {"monitor": monitor["id"], "action": action, "outcome": done.outcome},
    )
    return done


def _line(monitor: Row, said: str) -> str:
    """A Monitor's words: its name (a person wrote it) and a fixed sentence. Never the model's text."""
    return f"Monitor {monitor.get('name') or monitor['id']}: {said}"


def _note_owner(conn: Any, monitor: Row, row: Row, params: Row, mark: str) -> Outcome:
    return _owner(conn, monitor, row, "note_owner", mark, quiet=True)


def _wake_owner(conn: Any, monitor: Row, row: Row, params: Row, mark: str) -> Outcome:
    return _owner(conn, monitor, row, "wake_owner", mark, quiet=False)


def _owner(conn: Any, monitor: Row, row: Row, action: str, mark: str, *, quiet: bool) -> Outcome:
    from . import task_wakes

    owner = row.get("owner_id")
    if not H.is_bot(owner) or not H.task_private_readable(conn, owner, row):
        return Outcome("refused", "no owner bot that reads it")
    said = "this task looks stalled. Move it on, or say what it waits on." if not quiet else "this task looks stalled."
    visit = row["visit"]
    key = f"{row['id']}:{visit['id']}:{task_wakes.MONITOR}:{monitor['id']}:{action}:{_short(mark)}"
    body = task_wakes.body(conn, row, _line(monitor, said), to=owner)
    added = task_wakes.add(conn, row, owner, visit, body, wake_key=key, quiet=quiet, refs=refs(monitor["id"], action))
    if not added:
        return Outcome("refused", "already told for this snapshot")
    return Outcome("delivered" if quiet else "queued")


def _short(mark: str) -> str:
    import hashlib

    return hashlib.sha256(mark.encode()).hexdigest()[:12]


def _tell_manager(conn: Any, monitor: Row, row: Row, params: Row, mark: str) -> Outcome:
    from . import limits
    from . import rules as R

    manager = (row.get("pipeline") or {}).get("manager_id")
    if not H.is_bot(manager) or manager == row.get("owner_id") or not H.task_private_readable(conn, manager, row):
        return Outcome("refused", "no manager bot that reads it")
    tell_id = f"manager.tell:{uuid.uuid4().hex}"
    taken = limits.take(conn, tell_id, {str(manager): "manager.tell"})
    if isinstance(taken, limits.Limited):
        return Outcome("deferred", taken.words(), taken.until)
    text = _line(
        monitor, f"task #{row.get('number') or row['id']} looks stalled. Pick it up, reassign it or ask a person."
    )
    ok, detail = R._tell_bot(
        conn, monitor["id"], H.actor_id(manager), text, refs(monitor["id"], "tell_manager"), wake=True, task=row
    )
    if not ok:
        limits.release_action(conn, tell_id)
        return Outcome("refused", str(detail))
    return Outcome("queued")


def _ask_person(conn: Any, monitor: Row, row: Row, params: Row, mark: str) -> Outcome:
    from . import question_marks
    from . import waiting_on as W

    person = W.person_for(conn, row)
    if not person:
        if not conn.execute(
            "SELECT 1 FROM events WHERE action=? AND target=? AND json_extract(detail, '$.visit')=? LIMIT 1",
            (UNREACHABLE, row["id"], row["visit"]["id"]),
        ).fetchone():
            H.event(conn, H.TICO_ACTOR, UNREACHABLE, row["id"], {"visit": row["visit"]["id"], "monitor": monitor["id"]})
        return Outcome("refused", "nobody who reads it")
    if question_marks.on_task(conn, row["id"]):
        return Outcome("refused", "a person is already asked")
    author = _author(conn, row)
    if not author:
        return Outcome("refused", "no bot to ask for it")
    text = _line(monitor, "this task looks stalled and its bot has not moved it. Can you look at it or say what to do?")
    # Never let a person into a private task here: `person_for` picked one who reads it already.
    question_marks.ask(
        conn, author, str(row["id"]), person, text, checked=False, let_in=False, refs=refs(monitor["id"], "ask_person")
    )
    return Outcome("delivered")


def _author(conn: Any, row: Row) -> str | None:
    """Who asks a person: the task's owner bot when it may still run, else Agent Ops."""
    from . import task_wakes

    owner = row.get("owner_id")
    if H.is_bot(owner) and task_wakes.cannot_run(conn, owner, {}) is None:
        return str(owner)
    ops = "bot:" + str(H.FLEET_MAINTAINER)
    return ops if task_wakes.cannot_run(conn, ops, {}) is None else (str(owner) if H.is_bot(owner) else None)


def _snooze(conn: Any, monitor: Row, row: Row, params: Row, mark: str) -> Outcome:
    from . import task_engine as E

    least, most, default = SNOOZE_DAYS
    days = params.get("days", default)
    if not isinstance(days, int) or not least <= days <= most:
        return Outcome("refused", f"a Monitor snoozes for {least} to {most} days")
    if row.get("snooze"):
        return Outcome("left_alone", "already snoozed")
    until = H.shift(H.now(), days=days)
    E.snooze(conn, str(row["id"]), H.TICO_ACTOR, _line(monitor, "set aside"), until)
    return Outcome("queued")


def _unsnooze(conn: Any, monitor: Row, row: Row, params: Row, mark: str) -> Outcome:
    from . import task_engine as E

    if not row.get("snooze"):
        return Outcome("left_alone", "not snoozed")
    after = E.unsnooze(conn, str(row["id"]), H.TICO_ACTOR, _line(monitor, "taken off snooze"))
    return Outcome("queued" if not after.get("snooze") else "refused", "" if not after.get("snooze") else "kept")


def _add_tag(conn: Any, monitor: Row, row: Row, params: Row, mark: str) -> Outcome:
    return _tag(conn, monitor, row, str(params.get("tag") or ""), add=True)


def _remove_tag(conn: Any, monitor: Row, row: Row, params: Row, mark: str) -> Outcome:
    return _tag(conn, monitor, row, str(params.get("tag") or ""), add=False)


def _tag(conn: Any, monitor: Row, row: Row, key: str, *, add: bool) -> Outcome:
    found = H.tag_by_key(conn, key) if key else None
    if not found or found["is_template"]:
        return Outcome("refused", "no such tag")
    labels = list(H.task_labels(H.task(conn, row["id"])))
    have = key.lower() in {str(label).lower() for label in labels}
    if have == add:
        return Outcome("left_alone", "already so")
    wanted = [*labels, key] if add else [label for label in labels if str(label).lower() != key.lower()]
    H._set_task_tags(conn, H.TICO_ACTOR, row["id"], wanted, _line(monitor, "tagged" if add else "untagged"))
    return Outcome("delivered")


_ACTIONS: dict[str, Any] = {
    "note_owner": _note_owner,
    "wake_owner": _wake_owner,
    "tell_manager": _tell_manager,
    "ask_person": _ask_person,
    "snooze": _snooze,
    "unsnooze": _unsnooze,
    "add_tag": _add_tag,
    "remove_tag": _remove_tag,
}
