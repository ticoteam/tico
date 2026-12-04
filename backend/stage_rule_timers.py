# pyright: strict
"""Stage rules whose When is a timer (backend/stage_rules.py, event `timer`), on the never-stuck pass.

A timer is one of:

- `in_stage`: N hours in the stage, not counting time snoozed (`_spent`), from when it entered or a person last answered
  on it, whichever is later: a person's turn is not the bot's time;
- `quiet`: N hours since the task's last activity: it entered the stage, the engine saw it change (`visits.last_change_at`:
  a move, an answer, a run's progress) or someone other than Tico wrote in its room;
- `waiting_person`: N hours that the first thing it waits on has been a person's (waiting_on.PERSON).

The default timers are Support's reply-time alerts (backend/routing.py): Support waits (24 h quiet) and Urgent support
waits (1 h quiet, tagged urgent). The per-stage Late rules and Quiet bot tasks were retired (stage_rules.py); a timer a
company adds itself is judged the same way.

`sweep` reads tables only: no model, no GitHub. A snoozed task, a by-hand stage and an ended task have no timer. Each
rule judges a task once per mark (its visit and the moment its timer started from, `stage_rule_marks`), so a pass done
twice does nothing new, and a task that is active again starts its timer again. At release every timer starts from the
task's last activity, as it would have had the rule always been there.

A task blocked by one it depends on (task_depends) is judged too, as its owner's turn: it counts as stalled only once
every task it waits on has also had no change for the rule's hours (`_quiet_blockers`), and then once per visit (the
mark `<visit>@blocked`). A blocker that moved within the hours leaves it alone. The tell names each blocker and how long
it has been quiet, so the agent chases it, takes the link off, reassigns or re-plans.

Only agents hear: a Tell goes to the owner bot, or to the pipeline's manager bot. A person who owns the task, or a
pipeline with no manager bot, gets nothing: the task keeps its place in that person's own lists.

A task a rule caught on its visit, with no change since, shows Late (`caught`).

Then:

- `tell_manager`: the pipeline's manager is told. All of one manager's matches go in one wake, "Stage rules: N tasks",
  and a manager gets one such wake an hour at most: what matches meanwhile waits for the next. A match of Urgent
  support waits (backend/routing.py) wakes its manager in the same pass, in its one wake of that pass: with
  everything waiting when its hour is open, else only the urgent tasks, which do not use up its hour. A rule with a tag
  condition marks whether the task had the tag, so adding it is noticed.
- `tell_owner`: the task's owner bot is woken, on the task.
- `move_back`: the task goes back to `then_params.stage` with no owner, through the wake rules' task move
  (rules.TASK_RUNNERS), and the manager is told as above. It runs as a rule's Action (task_trigger_rules.from_action),
  so the move sets off no other rule.

Each Tell and Move back is written on the task's history (kind `stage_rule`, "Rule <name>: <reason>") and as the event
`stage_rule.told` or `stage_rule.moved_back`, and each wake carries the rule's id and name (`refs`), so wakes are counted
per rule.
"""

import json
import logging
from collections.abc import Callable, Collection, Iterable, Sequence
from contextlib import AbstractContextManager, nullcontext
from typing import Any

from . import hubdb as _hubdb
from . import task_calls, task_depends

log = logging.getLogger(__name__)
Row = dict[str, Any]
# hubdb and the modules read lazily below are untyped: they get `Any` here, as never_stuck does.
H: Any = _hubdb


def _mod(name: str) -> Any:
    """A module read lazily (each imports this one, or is a hub), named literally so the PR test map can follow it."""
    # Every name is a literal import: a computed import would make this module, and the never-stuck pass that imports
    # it, depend on every file in the PR test selection (scripts/pr_checks.py DependencyMap).
    if name == "rules":
        from . import rules as found
    elif name == "stage_rules":
        from . import stage_rules as found
    elif name == "store":
        from . import store as found
    elif name == "task_engine":
        from . import task_engine as found
    elif name == "task_trigger_rules":
        from . import task_trigger_rules as found
    elif name == "task_wakes":
        from . import task_wakes as found
    elif name == "waiting_on":
        from . import waiting_on as found
    else:
        raise ValueError(name)
    return found


KINDS = ("in_stage", "quiet", "waiting_person")
THENS = ("tell_manager", "tell_owner", "move_back")
URGENT_TELL = "manager.tell_urgent"  # the limit on a manager's urgent wakes (backend/limits.py)
BATCH_HOURS = 1  # a manager's Stage rules wake: one an hour at most
LISTED = 30  # tasks named in one wake; the rest are counted
SYSTEM = "system"

# A task's last activity: it entered its stage, the engine saw it change (a move, an answer, a run's progress), someone
# other than Tico wrote in its room, or a snooze on this visit ended (a task set aside is not quiet the moment its snooze
# ends). `t` and `v` are the task and its open visit.
_ACTIVE = (
    "MAX(v.entered_at, COALESCE(v.last_change_at, ''), COALESCE((SELECT MAX(m.created_at) FROM messages m "
    "WHERE m.conversation_id = t.conversation_id AND m.sender_id <> 'keeper' "
    "AND json_extract(m.refs, '$.monitor') IS NULL), ''), "
    # task_id first: snoozes is indexed on it (snoozes_task), not on visit_id.
    "COALESCE((SELECT MAX(z.ended_at) FROM snoozes z WHERE z.task_id = t.id AND z.visit_id = v.id), ''))"
)
_SNOOZED = "EXISTS (SELECT 1 FROM snoozes z WHERE z.task_id = t.id AND z.ended_at IS NULL)"
# Open work tasks not in a by-hand stage, snoozed ones included (`snoozed`): a Monitor that may unsnooze reads them.
# A blocked one is read too (`blocked`).
_OPEN_WORK = (
    "SELECT t.id, t.title, t.number, t.owner_id, t.pipeline_id, t.stage_id, t.conversation_id, "
    f"v.id AS visit_id, v.entered_at, s.name AS stage_name, {_ACTIVE} AS active_at, "
    f"{task_depends.BLOCKED % 't'} AS blocked, {_SNOOZED} AS snoozed "
    "FROM tasks t JOIN visits v ON v.task_id = t.id AND v.left_at IS NULL JOIN stages s ON s.id = t.stage_id "
    "WHERE t.pipeline_id IS NOT NULL AND t.status = 'open' AND s.kind = 'work' AND s.by_hand = 0"
)
# The ones the pass works on: not snoozed.
_TASKS = _OPEN_WORK + f" AND NOT {_SNOOZED}"
# The same, for the tasks a never-stuck read pass found work on, given as one JSON list.
_TASKS_OF = _TASKS + " AND t.id IN (SELECT value FROM json_each(?))"
# Each blocker's last activity, as `_ACTIVE` reads it: on its open visit, else (a Done task held until its release) when
# it last changed.
_BLOCKER_ACTIVE = (
    "SELECT t.id, t.number, COALESCE(t.prefix, p.prefix), "
    f"COALESCE((SELECT {_ACTIVE} FROM visits v WHERE v.task_id = t.id AND v.left_at IS NULL), t.updated_at) "
    "FROM tasks t LEFT JOIN pipelines p ON p.id = t.pipeline_id WHERE t.id IN (SELECT value FROM json_each(?))"
)
BLOCKED_ASK = "Chase it, take the link off, reassign or re-plan."


def rules(conn: Any) -> list[Row]:
    """The timer rules in force: active, not retired, with a timer this module knows."""
    SR = _mod("stage_rules")
    if not SR.has_table(conn):
        return []
    out: list[Row] = []
    for row in conn.execute(
        "SELECT * FROM stage_rules WHERE event='timer' AND status='active' AND retired_at IS NULL ORDER BY created_at, id"
    ).fetchall():
        rule: Row = SR.view(row)
        timer: Row = rule["timer"]
        try:
            hours = float(timer["hours"])
        except (KeyError, TypeError, ValueError):
            continue
        if timer.get("kind") not in KINDS or hours <= 0 or rule["then"] not in THENS:
            continue
        out.append({**rule, "timer_kind": timer["kind"], "hours": hours})
    return out


def sweep(
    conn: Any,
    at: str | None = None,
    *,
    unit: Callable[[str], AbstractContextManager[None]] | None = None,
    only: Collection[str] | None = None,
    wakes: bool = True,
) -> dict[str, int]:
    """One pass over every timer rule, then the managers' batched wakes. A manager told of a match of Urgent support
    waits is woken now, once, whatever its last wake was; every other manager waits for its hour. Returns counts of
    what it did.

    Each task, under every rule, is one unit (`unit("stage_rules:<task id>")`), and the wakes are another
    (`unit("stage_rules")`): the never-stuck read pass (never_stuck.check_read_first) runs again under the write lock
    only the units that asked to write, with `only` those tasks (no other task is read) and `wakes` when the wakes
    asked or a task is run again (its tell may wake its manager now)."""
    at = str(at or H.now())
    done = {"told": 0, "moved": 0, "wakes": 0}
    each = unit or (lambda _key: nullcontext())
    found = rules(conn)
    now: set[str] = set()  # managers with an urgent match this pass
    if found and (only is None or only):
        tasks: list[Row] = [
            dict(r)
            for r in (
                conn.execute(_TASKS).fetchall()
                if only is None
                else conn.execute(_TASKS_OF, (json.dumps(sorted(only)),)).fetchall()
            )
        ]
        if any(rule["timer_kind"] == "waiting_person" or (rule.get("cond") or {}).get("turn") for rule in found):
            # Whose turn each task is (`_started`, `_matches`): its row and waits, a few reads for all the tasks.
            _mod("waiting_on").prime(conn, [t["id"] for t in tasks])
        if any(rule["timer_kind"] == "in_stage" for rule in found):
            # In-stage clocks start at a person's last answer: one read for every task, not one per task.
            answered = last_answers(conn, [(str(t["visit_id"]), str(t["id"]), str(t["entered_at"])) for t in tasks])
            for task in tasks:
                task["answered_at"] = answered.get(str(task["visit_id"]))
        for task in tasks:
            with each(f"stage_rules:{task['id']}"):
                now |= _judge_task(conn, found, task, at, done)
    if wakes:
        with each("stage_rules"):
            # With the urgent matches an earlier write of this pass judged (a redo's timers span several), or one
            # that ended before its wake: each still wakes its manager now.
            now |= _urgent_pending(conn)
            woken: set[str] = set()
            for manager in sorted(now):
                # One wake per manager per pass: everything waiting when its hour is open, else only the urgent tasks.
                only_urgent = "" if not _had_hour(conn, manager, at) else _mod("stage_rules").URGENT_SUPPORT
                if _wake_manager_urgently(conn, manager, at, only_urgent):
                    done["wakes"] += 1
                    woken.add(manager)
            # A manager whose urgent wake was not sent (its `manager.tell_urgent` room spent) still gets its hourly one.
            done["wakes"] += flush(conn, at, skip=woken)
    return done


def _judge_task(conn: Any, found: list[Row], task: Row, at: str, done: dict[str, int]) -> set[str]:
    """Every rule in scope on one task, in the rules' order: a rule that moved it ends its turn (its new visit's clock
    starts now, not on this pass's read). The managers with an urgent match."""
    now: set[str] = set()
    for rule in found:
        if _in_scope(rule, task):
            before = done["moved"]
            manager = _judge(conn, rule, task, at, done)
            if manager and _urgent_rule(rule):
                now.add(manager)
            if done["moved"] != before:
                break
    return now


def _told_urgently(conn: Any, rule: Row, task: Row, mark: str) -> bool:
    """Whether this is Support waits on a task Urgent support waits told (or is telling) its manager about in this same
    quiet period: both read the same start, so the urgent mark is this one with the tag."""
    SR = _mod("stage_rules")
    if SR.SUPPORT_WAITS not in (rule.get("id"), rule.get("builtin")):
        return False
    base = mark.split("#", 1)[0]
    return (
        conn.execute(
            "SELECT 1 FROM stage_rule_marks WHERE rule_id=? AND task_id=? AND mark IN (?, ?) "
            "AND outcome IN ('pending', 'told')",
            (SR.URGENT_SUPPORT, task["id"], base, base + "#urgent"),
        ).fetchone()
        is not None
    )


def _support_rule(rule: Row) -> bool:
    """Support waits or Urgent support waits (backend/routing.py)."""
    SR = _mod("stage_rules")
    return bool({SR.SUPPORT_WAITS, SR.URGENT_SUPPORT} & {rule.get("id"), rule.get("builtin")})


def _urgent_rule(rule: Row) -> bool:
    return _mod("stage_rules").URGENT_SUPPORT in (rule.get("id"), rule.get("builtin"))


def _in_scope(rule: Row, task: Row) -> bool:
    if rule.get("pipeline_id") and rule["pipeline_id"] != task["pipeline_id"]:
        return False
    return not rule["stages"] or task["stage_id"] in rule["stages"]


def _started(conn: Any, rule: Row, task: Row) -> str | None:
    """When this task's timer started, or None when it has none now (it waits on no person)."""
    kind = rule["timer_kind"]
    if kind == "quiet":
        return str(task["active_at"])
    if kind == "in_stage":
        # When the task entered the stage, or a person's last answer on it since: after the answer the bot has the
        # rule's whole time again.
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
    # In the stage: less the time it was snoozed (read only for a task the plain clock already finds due).
    return rule["timer_kind"] != "in_stage" or _spent(conn, task, started, at) >= seconds


def _judge(conn: Any, rule: Row, task: Row, at: str, done: dict[str, int]) -> str | None:
    """Judge one task under one rule; the manager a tell now waits for, if any."""
    started = _started(conn, rule, task)
    if not started or not _due(conn, rule, task, started, at):
        return None
    mark = f"{task['visit_id']}@{started}"
    if task.get("blocked"):
        quiet = _quiet_blockers(conn, task, rule["hours"], at)
        if not quiet:
            return None  # a task it waits on moved within the rule's hours: it is not stalled
        task = {**task, "quiet_blockers": quiet}
        mark = f"{task['visit_id']}@blocked"  # once per visit, however often its blockers go quiet again
    if rule["timer_kind"] == "in_stage":
        # Once per visit, blocked or not: a person's answer restarts its clock (`_started`), not its one catch.
        mark = f"{task['visit_id']}@visit"
    label = str(rule["cond"].get("label") or "")
    if label and _mod("stage_rules")._tagged(conn, {"id": task["id"]}, label):
        mark += f"#{label.lower()}"  # a tag added to a task judged without it is judged again
    # A rule that did not match is judged again once the task has another owner or anything happens on it (a person's
    # answer ends their turn, a reassign, a message): a person's task handed to a bot in the same visit is still caught.
    # A match, told or not, stays once per visit (or quiet period) whoever owns it next.
    # An edit of the rule (its revision) judges it again too.
    unmatched = f"{mark}~{task['owner_id'] or ''}~{task['active_at']}~r{rule.get('revision') or 1}"
    if conn.execute(
        "SELECT 1 FROM stage_rule_marks WHERE rule_id=? AND task_id=? AND mark IN (?,?)",
        (rule["id"], task["id"], mark, unmatched),
    ).fetchone():
        return None
    if _told_urgently(conn, rule, task, mark):
        # One quiet period, one tell: Urgent support waits already told the manager about this one.
        conn.execute(
            "INSERT OR IGNORE INTO stage_rule_marks(rule_id,task_id,mark,outcome,manager_id,matched_at) "
            "VALUES(?,?,?,'urgent',NULL,?)",
            (rule["id"], task["id"], mark, at),
        )
        return None
    problem: Any = _mod("store").Problem
    outcome = "no"
    conn.execute("SAVEPOINT stage_rule_timer")
    try:
        if _matches(conn, rule, task):
            outcome = _then(conn, rule, task, done)
        conn.execute("RELEASE stage_rule_timer")
    except (H.Refused, problem, ValueError, KeyError):
        # A move Tico refuses, or a rule it cannot carry out: undone, marked failed, and the pass goes on.
        conn.execute("ROLLBACK TO stage_rule_timer")
        conn.execute("RELEASE stage_rule_timer")
        log.warning("Stage rule %s failed on task %s", rule["id"], task["id"], exc_info=True)
        outcome = "failed"
    manager = _manager(conn, task, own=_support_rule(rule)) if outcome == "pending" else None
    conn.execute(
        "INSERT OR IGNORE INTO stage_rule_marks(rule_id,task_id,mark,outcome,manager_id,matched_at) VALUES(?,?,?,?,?,?)",
        (rule["id"], task["id"], unmatched if outcome == "no" else mark, outcome, manager, at),
    )
    return manager


# ----------------------------------------------------------------------------- If
def _matches(conn: Any, rule: Row, task: Row) -> bool:
    """The rule's If: `turn` is read here (whose turn the task is, as the never-stuck check reads it: a bot's, or a
    person's when the first thing it waits on is a person; a blocked task's is its owner's, who chases what it waits
    on); every other key by stage_rules.matches."""
    SR, E, W = _mod("stage_rules"), _mod("task_engine"), _mod("waiting_on")
    row = E.task(conn, task["id"])
    if not row or not _in_scope(rule, row):
        return False  # gone, or moved out of the rule's stages earlier in this pass
    turn = rule["cond"].get("turn")
    if turn and task.get("blocked"):
        # Blocked: its owner's turn, who chases what it waits on, unless a person's OK or answer is still asked.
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


# ----------------------------------------------------------------------------- Then
def _said(rule: Row, task: Row) -> str:
    """What the history says: "Rule <name>: <its timer>", and on a blocked task what it waits on, and for how long that
    has not changed (`_quiet_blockers`)."""
    hours = float(rule["hours"])
    span = f"{hours:g} h"
    what = {"quiet": "quiet", "in_stage": f"in {task['stage_name']}", "waiting_person": "waiting on a person"}
    said = f"Rule {rule['name']}: {span} {what[rule['timer_kind']]}."
    quiet: list[tuple[str, float]] = task.get("quiet_blockers") or []
    if quiet:
        named = ", ".join(f"{ref}, no change on it for {_hours(h)}" for ref, h in quiet)
        said += f" Blocked by {named}. {BLOCKED_ASK}"
    return said


def _hours(hours: float) -> str:
    return f"{hours / 24:.0f} days" if hours >= 72 else f"{hours:.0f} h"


def _quiet_blockers(conn: Any, task: Row, hours: float, at: str) -> list[tuple[str, float]]:
    """(name, hours quiet) of each task this blocked one waits on, when every one of them has had no change for
    `hours` (since the dependency was written, at the earliest); [] when one has, or it waits on none."""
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
        # Kept in the history and the wake: named only if it is not private, as the dependency's own lines are.
        ref = task_depends.ref({"id": blocker_id, "number": number, "prefix": prefix})
        out.append((task_calls.named(conn, blocker_id, ref), quiet))
    return sorted(out, key=lambda one: -one[1])


def _then(conn: Any, rule: Row, task: Row, done: dict[str, int]) -> str:
    then = str(rule["then"])
    said = _said(rule, task)
    if then == "move_back":
        _move_back(conn, rule, task, said)
        done["moved"] += 1
        then = "tell_manager"
    if then == "tell_owner":
        return "told" if _tell_owner(conn, rule, task, said, done) else "no_owner"
    # Only a manager bot hears: with none, nobody is told (a timer never messages a person).
    return "pending" if _manager(conn, task, own=_support_rule(rule)) else "no_manager"


def _move_back(conn: Any, rule: Row, task: Row, said: str) -> None:
    R, SR, E, TTR = _mod("rules"), _mod("stage_rules"), _mod("task_engine"), _mod("task_trigger_rules")
    stage = str(rule["then_params"].get("stage") or "")
    if not stage:
        raise ValueError("Move back names no stage")
    with TTR.from_action(rule["id"]):
        R.TASK_RUNNERS["move"](conn, task["id"], {"stage": stage}, said)
        now: Row = H.task(conn, task["id"]) or {}
        if now.get("owner_id"):
            E.reassign(conn, task["id"], None, H.TICO_ACTOR, said)
    moved: Row = H.task(conn, task["id"]) or {}
    task.update(stage_id=moved.get("stage_id"))
    SR.record(
        conn,
        task["id"],
        rule,
        said,
        H.TICO_ACTOR,
        "moved_back",
        {"from": task["stage_name"], "to": moved.get("stage_id")},
    )


def _tell_owner(conn: Any, rule: Row, task: Row, said: str, done: dict[str, int]) -> bool:
    """Wake the owner bot on the task, the wake naming the rule (`refs`). A person who owns it is not told: whether it
    was."""
    SR, E, task_wakes = _mod("stage_rules"), _mod("task_engine"), _mod("task_wakes")
    owner = task["owner_id"]
    row = E.task(conn, task["id"])
    if not H.is_bot(owner) or not row:
        return False
    key = f"{task['id']}:{task['visit_id']}:{task_wakes.STAGE_RULE}:{rule['id']}:{task['active_at']}"
    body = task_wakes.body(conn, row, said, to=owner)
    if not task_wakes.add(conn, row, owner, row["visit"], body, wake_key=key, refs=_rule_refs([rule])):
        return False
    SR.record(conn, task["id"], rule, said, H.TICO_ACTOR, "told", {"to": owner})
    done["told"] += 1
    return True


def _rule_refs(rules: Iterable[Row]) -> Row:
    """What a wake carries of the stage rules that sent it, so wakes are counted per rule: `stage_rule` and
    `stage_rule_name` for one, and every one's id in `stage_rules`. (A wake's `rule` is a wake rule's id.)"""
    found = list({str(r["id"]): r for r in rules}.values())
    one: Row = {"stage_rule": found[0]["id"], "stage_rule_name": found[0]["name"]} if len(found) == 1 else {}
    return {**one, "stage_rules": [r["id"] for r in found]}


def _manager(conn: Any, task: Row, own: bool = False) -> str | None:
    """The pipeline's manager bot, when it may read the task and is not its owner: a manager is not told about its own
    task, as the engine's own tells to the manager skip it (task_engine._tell_manager). With `own` (the Support timers,
    routed work's one overdue tell), a manager who owns the task is told too. A person who manages is never told."""
    found = conn.execute("SELECT manager_id FROM pipelines WHERE id=?", (task["pipeline_id"],)).fetchone()
    manager: str | None = found[0] if found else None
    if not H.is_bot(manager) or (manager == task.get("owner_id") and not own):
        return None
    row = H.task(conn, task["id"])
    return manager if row and H.task_private_readable(conn, manager, row) else None


# ----------------------------------------------------------------------------- the managers' wakes
def _had_hour(conn: Any, manager: str, at: str) -> bool:
    """Whether the manager had a routine wake in the last hour (an urgent wake does not use up its hour)."""
    since = H.shift(at, hours=-BATCH_HOURS)
    return (
        conn.execute(
            "SELECT 1 FROM stage_rule_marks WHERE manager_id=? AND told_at > ? AND rule_id <> ? LIMIT 1",
            (manager, since, _mod("stage_rules").URGENT_SUPPORT),
        ).fetchone()
        is not None
    )


def _urgent_pending(conn: Any) -> set[str]:
    """The managers with a match of Urgent support waits not told yet (stage_rule_marks_pending)."""
    if not H._has_table(conn, "stage_rule_marks"):
        return set()
    return {
        str(r[0])
        for r in conn.execute(
            "SELECT DISTINCT manager_id FROM stage_rule_marks WHERE outcome='pending' AND manager_id IS NOT NULL "
            "AND rule_id=?",
            (_mod("stage_rules").URGENT_SUPPORT,),
        ).fetchall()
    }


def flush(conn: Any, at: str | None = None, skip: set[str] | None = None) -> int:
    """One wake per manager with tells waiting, unless it had one in the last hour or was woken in this pass (`skip`).
    Returns the wakes sent."""
    at = str(at or H.now())
    if not H._has_table(conn, "stage_rule_marks"):
        return 0
    sent = 0
    managers: list[str] = [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT manager_id FROM stage_rule_marks WHERE outcome='pending' AND manager_id IS NOT NULL "
            "ORDER BY manager_id"
        ).fetchall()
    ]
    for manager in managers:
        if manager in (skip or set()) or _had_hour(conn, manager, at):
            continue
        if _wake_manager(conn, manager, at):
            sent += 1
    return sent


def _named(row: Row) -> str:
    return f"#{row['number']} {row.get('title')}" if row.get("number") else str(row.get("title"))


def _wake_manager_urgently(conn: Any, manager: str, at: str, only_rule: str) -> bool:
    """`_wake_manager` for an urgent match, charged to the manager's `manager.tell_urgent` limit: over it, the matches
    stay pending and a later pass wakes it when there is room. A wake that was not written gives its room back."""
    from . import limits

    action_id = f"manager.tell_urgent:{manager}:{at}"
    taken = limits.take(conn, action_id, {str(manager): URGENT_TELL})
    if isinstance(taken, limits.Limited):
        return False
    if _wake_manager(conn, manager, at, only_rule):
        return True
    limits.release_action(conn, action_id)
    return False


def _wake_manager(conn: Any, manager: str, at: str, only_rule: str = "") -> bool:
    """One wake, "Stage rules: N tasks", naming every task waiting to be told to this manager (only `only_rule`'s,
    when given: an urgent wake leaves routine tells for the hour), each once. A task that ended, or that the manager may
    no longer read, is not named; nor one whose match no longer holds (`_stale`). The wake carries the rules it names
    (`_rule_refs`)."""
    R, SR = _mod("rules"), _mod("stage_rules")
    pending: list[Any] = conn.execute(
        "SELECT k.rule_id, k.task_id, k.mark, k.matched_at FROM stage_rule_marks k LEFT JOIN tasks t ON t.id = k.task_id "
        "WHERE k.outcome='pending' AND k.manager_id=? AND (? = '' OR k.rule_id = ?) "
        "ORDER BY k.matched_at, t.number, k.task_id",
        (manager, only_rule, only_rule),
    ).fetchall()
    listed: list[tuple[Row, Row]] = []
    told: list[Row] = []  # every rule a named mark settles, though a task is listed once
    outcome: dict[tuple[str, str, str], str] = {}  # each pending row's settling: named or dropped
    seen: set[str] = set()  # the tasks listed
    for rule_id, task_id, mark, matched_at in pending:
        key = (str(rule_id), str(task_id), str(mark))
        row: Row | None = H.task(conn, task_id)
        rule: Row | None = SR.get(conn, rule_id)
        stale = _stale(conn, rule, str(task_id), str(mark), str(matched_at or "")) if row and rule else ""
        if stale == AGAIN:
            outcome[key] = AGAIN
        elif (
            not row
            or not rule
            or row.get("status") != "open"
            or not H.task_private_readable(conn, manager, row)
            or stale
        ):
            outcome[key] = "dropped"
        else:
            outcome[key] = "named"
            told.append(rule)
            if task_id not in seen:
                seen.add(task_id)
                listed.append((row, rule))
    _settle(conn, [k for k, o in outcome.items() if o == "dropped"], "dropped", None)
    # A match the task changed or was snoozed since is not told, nor kept as the visit's one catch: the rule judges the
    # task afresh on its next pass, and a timer still due then is caught again.
    conn.executemany(
        "DELETE FROM stage_rule_marks WHERE rule_id=? AND task_id=? AND mark=? AND outcome='pending'",
        [k for k, o in outcome.items() if o == AGAIN],
    )
    named = [k for k, o in outcome.items() if o == "named"]
    if not listed:
        return False
    n = len(listed)
    body = [f"Stage rules: {n} task{'' if n == 1 else 's'}."]
    body += [f"- {_named(row)} (Rule {rule['name']})" for row, rule in listed[:LISTED]]
    if n > LISTED:
        body.append(f"- and {n - LISTED} more")
    body.append("Look at each: do it, reassign it, ask a person, snooze it or close it.")
    text = "\n".join(body)
    refs: Row = {"wake": "stage_rules", "tasks": [row["id"] for row, _ in listed], **_rule_refs(told)}
    # Only a bot is told (`_manager`); a person who became the manager since is not, and nothing says they were.
    ok = H.is_bot(manager) and R._tell_bot(conn, "stage-rules", H.actor_id(manager), text, refs, wake=True)[0]
    if not ok:
        # The manager cannot be told (archived, gone, a person): nothing says it was, and its next match tries again.
        _settle(conn, named, "failed", None)
        return False
    _settle(conn, named, "told", at)
    name = str(H.actor_name(conn, manager))
    for row, rule in listed:
        SR.record(conn, row["id"], rule, f"Rule {rule['name']}: {name} was told", H.TICO_ACTOR, "told", {"to": manager})
    return True


AGAIN = "again"  # `_stale`: the pending match is let go, and the rule judges the task afresh


def _stale(conn: Any, rule: Row, task_id: str, mark: str, matched_at: str) -> str:
    """Whether a match waiting for the manager's wake no longer holds: "dropped" when the rule was retired or is not
    active, or the task left the visit it matched in (the mark's visit); `AGAIN` when the task was snoozed or changed
    since the match (its visit's `last_change_at`), so the rule judges it afresh; "" when it holds. A Move back's tell
    is about the move it made, so only the rule's own state ends it."""
    if rule.get("retired_at") or rule.get("status") != "active":
        return "dropped"
    if str(rule.get("then")) == "move_back":
        return ""
    visit = conn.execute(
        "SELECT id, last_change_at FROM visits WHERE task_id=? AND left_at IS NULL", (task_id,)
    ).fetchone()
    if not visit or str(visit[0]) != mark.partition("@")[0]:
        return "dropped"
    if conn.execute("SELECT 1 FROM snoozes WHERE task_id=? AND ended_at IS NULL", (task_id,)).fetchone():
        return AGAIN
    return AGAIN if matched_at and visit[1] and str(visit[1]) > matched_at else ""


def _settle(conn: Any, keys: list[tuple[str, str, str]], outcome: str, told_at: str | None) -> None:
    conn.executemany(
        "UPDATE stage_rule_marks SET outcome=?, told_at=? WHERE rule_id=? AND task_id=? AND mark=?",
        [(outcome, told_at, rule_id, task_id, mark) for rule_id, task_id, mark in keys],
    )


# ----------------------------------------------------------------------------- the in-stage clock
def last_answers(conn: Any, visits: Sequence[tuple[str, str, str]]) -> dict[str, str]:
    """{visit id: when a person last answered on it} for (visit id, task id, entered at) rows, the visits with an answer
    only: a person's answer to an OK or a question (answers; a bot's own "done" is not one), or the end of a ❓
    (question_marks: the reply, or its person can no longer answer it). Two reads for any number of visits."""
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
        "SELECT json_extract(j.value, '$[0]'), MAX(q.cleared_at) FROM json_each(?) j JOIN question_marks q "
        "ON q.task_id = json_extract(j.value, '$[1]') AND q.cleared_at IS NOT NULL "
        "AND q.cleared_at >= json_extract(j.value, '$[2]') GROUP BY json_extract(j.value, '$[0]')",
        (rows,),
    ).fetchall():
        if at and str(at) > out.get(str(visit_id), ""):
            out[str(visit_id)] = str(at)
    return out


def _spent(conn: Any, task: Row, start: str, at: str) -> float:
    """Seconds from `start` to `at` on the task's open visit, not counting the time it was snoozed, each moment once."""
    now, begun = H.parse_ts(at), H.parse_ts(start)
    if not now or not begun:
        return 0.0
    aside: list[tuple[str, str | None]] = [
        (str(created), ended)
        for created, ended in conn.execute(
            "SELECT created_at, ended_at FROM snoozes WHERE task_id=? AND visit_id=?", (task["id"], task["visit_id"])
        ).fetchall()
    ]
    return float((now - begun).total_seconds()) - _covered(aside, start, at)


def _covered(spans: list[tuple[str, str | None]], start: str, end: str) -> float:
    """Seconds of [start, end] inside at least one of `spans` ((from, to); a None `to` runs to `end`)."""
    lo, hi = H.parse_ts(start), H.parse_ts(end)
    if not lo or not hi:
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


# ----------------------------------------------------------------------------- Late, as a list reads it
# A task a stall rule caught on its open visit, and that has not changed since: an agent was told (or waits to be) on a
# mark of this visit after its last change. `%s` is the task's alias; `CAUGHT_SQL` is the condition the Late filter
# reads, `caught` the rows a list or a task's own read shows. A rule timing a person's wait is not Late: the person
# still owes the answer, though its manager bot is told. Nor is a catch of a rule retired since (the per-stage Late
# rules retired with their catches standing).
_NOT_PERSON_WAIT = "COALESCE(json_extract(r.timer, '$.kind'), '') <> 'waiting_person' AND r.retired_at IS NULL"
CAUGHT_SQL = (
    "EXISTS (SELECT 1 FROM visits cv JOIN stage_rule_marks ck ON ck.task_id = cv.task_id "
    "AND ck.mark >= cv.id || '@' AND ck.mark < cv.id || 'A' LEFT JOIN stage_rules r ON r.id = ck.rule_id "
    "WHERE cv.task_id = %s.id AND cv.left_at IS NULL AND ck.outcome IN ('told', 'pending') "
    f"AND ck.matched_at >= COALESCE(cv.last_change_at, cv.entered_at) AND {_NOT_PERSON_WAIT})"
)


def caught(conn: Any, task_ids: Iterable[str]) -> dict[str, Row]:
    """{task id: {since, rule}}: the Late a task shows, when a stall rule caught it on its open visit and nothing
    changed since (`CAUGHT_SQL`); `since` is the first such catch and `rule` its rule's name."""
    ids = sorted({str(t) for t in task_ids if t})
    if not ids:
        return {}
    out: dict[str, Row] = {}
    for task_id, at, name in conn.execute(
        "SELECT cv.task_id, ck.matched_at, COALESCE(r.name, '') FROM visits cv JOIN stage_rule_marks ck "
        "ON ck.task_id = cv.task_id AND ck.mark >= cv.id || '@' AND ck.mark < cv.id || 'A' "
        "LEFT JOIN stage_rules r ON r.id = ck.rule_id "
        "WHERE cv.task_id IN (SELECT value FROM json_each(?)) AND cv.left_at IS NULL "
        "AND ck.outcome IN ('told', 'pending') AND ck.matched_at >= COALESCE(cv.last_change_at, cv.entered_at) "
        f"AND {_NOT_PERSON_WAIT} ORDER BY ck.matched_at",
        (json.dumps(ids),),
    ).fetchall():
        out.setdefault(str(task_id), {"since": at, "rule": name})
    return out


# ----------------------------------------------------------------------------- Monitors (Then: monitor)
LEASE = 50  # checks one Monitor pass takes, at most
LEASE_S = 300  # how long a pass holds its checks before another may take them
RETRY = (5, 60)  # minutes a check waits after Decide could not answer: the first wait, doubling up to the last
EVIDENCE = 12  # messages a blob quotes, newest kept
# Precedence when two Monitors act on one task in a pass: the narrower scope first (task, stage, pipeline, company).
ORDER = {"task": 0, "stage": 1, "pipeline": 2, "company": 3, "system": 4}
# What a task's evidence mark reads: its open visit, its last change, and the newest message in its room that is not a
# Monitor's own (`refs.monitor`) and not hidden or deleted, edits included.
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


def monitor_rules(conn: Any) -> list[Row]:
    """The sweep Monitors in force: active, not retired, Then `monitor`, with questions and a timer this module knows.
    The narrowest scope first (`ORDER`)."""
    SR = _mod("stage_rules")
    if not SR.has_table(conn):
        return []
    out: list[Row] = []
    for row in conn.execute(
        "SELECT * FROM stage_rules WHERE then_do='monitor' AND questions <> '[]' AND status='active' "
        "AND retired_at IS NULL ORDER BY created_at, id"
    ).fetchall():
        rule: Row = SR.view(row)
        timer: Row = rule["timer"]
        try:
            hours = float(timer["hours"])
        except (KeyError, TypeError, ValueError):
            continue
        if timer.get("kind") not in KINDS or hours < 0 or SR.not_acting(rule):
            continue
        out.append({**rule, "timer_kind": timer["kind"], "hours": hours})
    return sorted(out, key=lambda r: ORDER.get(str(r.get("on_kind") or "stage"), 9))


def evidence_mark(conn: Any, task_id: str) -> tuple[str, str, str, int] | None:
    """(mark, visit id, snooze id, task version) of the task now, or None when it has no open visit. The mark moves
    with any change, answer or message, never with a Monitor's own note."""
    found = conn.execute(_MARK, (task_id,)).fetchone()
    if not found:
        return None
    return f"{found[0]}|{found[1]}|{found[2]}", str(found[0]), str(found[3] or ""), int(found[4] or 0)


def _candidates(conn: Any, found: list[Row], at: str) -> list[tuple[Row, Row]]:
    """(rule, task) for every task each Monitor's facts catch now: in scope, its timer due, its If true, and nothing on
    the way for it (no live run, no wake queued for its owner)."""
    task_wakes = _mod("task_wakes")
    unsnoozes = {str(rule["id"]) for rule in found if "unsnooze" in _mod_actions().named(rule.get("then_map"))}
    tasks: list[Row] = [dict(r) for r in conn.execute(_OPEN_WORK if unsnoozes else _TASKS).fetchall()]
    if any(rule["timer_kind"] == "in_stage" for rule in found):
        # In-stage clocks start at a person's last answer, as `sweep` reads them: one read for every task.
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
            if task.get("snoozed") and str(rule["id"]) not in unsnoozes:
                continue  # a snoozed task is only for a Monitor that may take it off snooze
            if not _in_scope(rule, task):
                continue
            started = _started(conn, rule, task)
            if not started or not _due(conn, rule, task, started, at):
                continue
            if not _matches(conn, rule, task):
                continue
            owner = task.get("owner_id")
            if H.is_bot(owner):
                row = _mod("task_engine").task(conn, task["id"])
                if row and (
                    task_wakes.live_run(conn, row, owner, at, live) or task_wakes.queued(conn, task["id"], owner)
                ):
                    continue
            out.append((rule, task))
    return out


def _lease(store: Any, at: str) -> tuple[str, list[Row]]:
    """Take up to LEASE due checks, writing a row for a (Monitor, task) seen for the first time. Due: not backing off,
    and due by time, or its task's mark or the Monitor's revision changed since it was last checked."""
    token = H.new_id()
    until = H.shift(at, seconds=LEASE_S)
    taken: list[Row] = []
    with store.transaction() as conn:
        found = monitor_rules(conn)
        if not found:
            return token, []
        for rule, task in _candidates(conn, found, at):
            if len(taken) >= LEASE:
                break
            now = evidence_mark(conn, task["id"])
            if not now:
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
                "AND (next_due_at IS NULL OR next_due_at <= ? OR seen_mark <> ? OR rule_revision <> ?)",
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
    """The blob one check asks about, built in a read: the task's facts as code reads them, and the newest messages in
    its room, quoted."""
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
    """One Monitor pass, on the Heartbeat: lease the due checks (a short write), build each blob in a read, ask Decide
    with no transaction held, then settle each check in its own short write, fenced on its lease, the Monitor's
    revision and the task's snapshot. Decide unavailable: nothing is done and the check waits (`RETRY`). `engine` is
    the test's fake; by default judge.server_engine."""
    core = _mod_core()
    at = str(at or H.now())
    done = {"checked": 0, "acted": 0, "left_alone": 0, "waiting": 0, "stale": 0}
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
    """One check's verdict, written if its lease, its Monitor and its task's snapshot still hold: at most one action
    that changes the task per snapshot, whichever Monitor gets there first (`ORDER`). Returns what happened: `acted`,
    `left_alone`, `waiting` (Decide could not answer) or `stale`."""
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
            verdict = core.parse(held.get("last_verdict"), {})
            fails = int(verdict.get("fails") or 0) + 1 if isinstance(verdict, dict) else 1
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
        if _on_the_way(conn, check["task"], at):
            # Its owner started a run, or a wake was queued, while Decide was asked: that run looks at it first.
            _release(conn, rule["id"], task_id)
            return "stale"
        last = held.get("last_action") if held.get("seen_mark") == check["mark"] else None
        verdict = core.decide(rule, answer, last)
        action, params = str(verdict["action"]), cast_row(verdict["params"])
        if action in actions.MUTATING and _already_acted(conn, rule["id"], task_id, check["mark"]):
            action, verdict = actions.LEAVE_ALONE, {**verdict, "superseded": True}
        result = actions.run(conn, rule, task_id, action, params, mark=check["mark"])
        recheck = int(params.get("recheck_minutes") or rule.get("recheck_minutes") or rule.get("every_minutes") or 30)
        every = int(rule.get("every_minutes") or 30)
        next_due = result.until or H.shift(at, minutes=recheck if action == actions.LEAVE_ALONE else every)
        acted = action in actions.MUTATING and result.outcome in ("queued", "delivered")
        conn.execute(
            "UPDATE monitor_checks SET rule_revision=?, visit_id=?, snooze_id=?, seen_mark=?, next_due_at=?, "
            "retry_after=NULL, lease_token=NULL, lease_until=NULL, last_verdict=?, last_action=?, last_outcome=?, "
            "last_acted_at=CASE WHEN ? THEN ? ELSE last_acted_at END, "
            "acted_mark=CASE WHEN ? THEN ? ELSE acted_mark END, checked_at=? WHERE rule_id=? AND target_id=?",
            (
                int(rule.get("revision") or 1),
                check["visit_id"],
                check["snooze_id"] or None,
                check["mark"],
                next_due,
                json.dumps({"words": verdict.get("words"), "rule": verdict.get("rule")}),
                action if result.outcome != "deferred" else last,
                result.outcome,
                1 if acted else 0,
                at,
                1 if acted else 0,
                check["mark"],
                at,
                rule["id"],
                task_id,
            ),
        )
        return "acted" if acted else "left_alone"


def cast_row(value: Any) -> Row:
    return dict(value) if isinstance(value, dict) else {}


def _already_acted(conn: Any, rule_id: str, task_id: str, mark: str) -> bool:
    """Another Monitor already changed something on this task for this same snapshot: `acted_mark` is the snapshot it
    last acted on, so a later look that left it alone on the same snapshot does not hide the action."""
    return (
        conn.execute(
            "SELECT 1 FROM monitor_checks WHERE target_id=? AND rule_id<>? AND acted_mark=? LIMIT 1",
            (task_id, rule_id, mark),
        ).fetchone()
        is not None
    )


def _on_the_way(conn: Any, task: Row, at: str) -> bool:
    """Whether the task's owner bot has a live run on it or a wake queued for it (as `_candidates` reads it)."""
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
