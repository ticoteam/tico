# pyright: strict
"""The one writer of a task's stage, owner and status (docs/dev/pipelines-v3.md, "The five rules").

Every change to `tasks.status`, `stage_id`, `owner_id` and `pipeline_id` is made here, by `_write`, which opens the
guard the trigger `tasks_move_only` reads, writes, and closes it again inside the caller's transaction. Reassign, Done,
Close and Reopen are all moves. This module is also the only writer of visits, snoozes, links, and requirements added to
one task.

Every function takes the caller's open write transaction and never commits. Each returns the task as `task()` gives it
after the write, and refuses through `hubdb.refuse` with a rule that starts with `task_`. No such refusal counts toward
quarantining a bot.

Names and signatures are in docs/dev/pipelines-v3-build.md.
"""

import hashlib
import json
import logging
import re
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, NoReturn, cast

from . import approval_asks, hubdb_core, stage_effects, stage_pick, task_effects
from . import task_requirements as R
from . import task_depends, task_wakes
from .hubdb_core import TICO_ACTOR as SYSTEM
from .hubdb_task_access import add_assignment_reader, may_add_assignment_reader
from .models_base import is_probe_text

# The only tasks a close may close with it, when the close says so (TaskMove.closes_too: what a Confirm card listed);
# None, any.
CLOSES_TOO: ContextVar[frozenset[str] | None] = ContextVar("closes_too", default=None)

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]

# hubdb_core is untyped: its actor helpers get their types here.
_core: Any = hubdb_core
is_bot: Callable[[object], bool] = _core.is_bot
is_human: Callable[[object], bool] = _core.is_human

NEXT, DONE, CLOSED, REOPEN = "next", "done", "closed", "reopen"
LOG = logging.getLogger("tico.task_engine")
MAX_DEPTH = 5  # sub-tasks nest at most this deep (C20)
# A bot's snooze ends within BOT_SNOOZE_DAYS, and one it gives no end ends after BOT_SNOOZE_DEFAULT_DAYS: no bot sets a
# task aside for good. How often it may snooze one is the `task.snooze` limit (backend/limits.py). A person's snooze may
# have no end.
BOT_SNOOZE_DAYS = 30
BOT_SNOOZE_DEFAULT_DAYS = 7
# What a bot whose snooze is refused is told: a wait that another task ends is a dependency, and a wait on a person is
# a sub-task (the spec "A blocked task shows as Blocked, never Snoozed"). A snooze is only "look again on a date".
BLOCKED = (
    "Blocked? tico task relate <id> depends_on #N, or file a sub-task. Waiting on a person or a decision? @mention "
    "them in the task's chat. Assign a sub-task if you need them to act before you can continue."
)
CUSTOMER_WAIT_DAYS = 30
# Seconds after a run was cut off (a crash, a limit) before the never-stuck check starts it again (never_stuck._cut_off).
FIRST_TRY_S = 120
# How long after a close or a Done its Undo gives back the visit it ended (the toast's five seconds, its hover and a
# slow line included). Later, or by anyone else, the Undo of a close is an ordinary reopen (`_undoes_close`) and the
# Undo of a Done is refused (`_undoes_done`).
UNDO_CLOSE_S = 120
# The reason an Undo of a close gives a task it closed with it that comes back as a plain reopen (`_undo_cascade`).
UNDID_CLOSE = "Undid the close"
GUARDED = ("status", "stage_id", "owner_id", "pipeline_id")


def _h() -> Any:
    from . import hubdb

    return hubdb


def _refuse(
    conn: "sqlite3.Connection",
    by: str,
    rule: str,
    detail: str,
    task_id: str | None = None,
    *,
    row: Row | None = None,
    missing: Sequence[str] = (),
    then: Sequence[str] = (),
    version: object = None,
    kept: tuple[str, Sequence[str]] | None = None,
    to: str | None = None,
    said: Row | None = None,
) -> NoReturn:
    """Refuse, with what the caller needs to act on it: what is `missing`, the commands allowed next (`then`, by name,
    for `row`: `_then`) and the task's `version`. They go out with the refusal (store.refused), so a bot is never left
    to guess. `kept` is the detail and what is missing as kept on record (`_said` for ON_RECORD), when they name less
    than the caller is told. `to` is the stage a held forward move was going to. `said` is a `shut_out`: its `cause`
    and `fix` go out with the refusal.

    The refusal carries `again`: what `refusal_extra` needs to say `missing` and `next` again from the task as it is
    then, for a replay whose receipt could not keep them (store.replayed_refusal). Ids and names only."""
    H = _h()
    extra: Row = {}
    if missing:
        extra["missing"] = list(missing)
    if then and row is not None and _runs_commands(by):
        extra["next"] = _then(row, *then)
    if version is not None:
        extra["version"] = int(str(version) or 0)
    if said:
        extra["cause"], extra["fix"] = said["cause"], said["fix"]
    stored: Row | None = None
    if kept is not None and (kept[0] != detail or list(kept[1]) != list(missing)):
        stored = {"detail": kept[0], "extra": {**extra, **({"missing": list(kept[1])} if kept[1] else {})}}
    again: Row | None = None
    if row is not None and (then or missing):
        again = {"task": row["id"], "then": list(then), "missing": bool(missing), "to": to}
    try:
        H.refuse(conn, by, rule, detail, task=task_id, extra=extra, stored=stored)
    except H.Refused as refused:
        refused.again = again
        raise
    raise AssertionError("refuse() always raises")  # pragma: no cover


def _runs_commands(by: str) -> bool:
    """Whether the caller acts through `hub` commands: a bot, or a bot acting for a person (the Assistant, Agent Ops).
    A person in the app is told what is missing, never a `tico task ...` line."""
    H = _h()
    return bool(is_bot(by) or H.VIA.get())


# The commands a refusal may offer, by name (`_then`).
THEN = ("done", "push", "back", "ask", "file", "snooze", "close", "show", "depends")


def _then(row: Row, *which: str) -> list[str]:
    """The commands a refusal offers, for this task at its version: `done` (say stage work is done), `push` (go on
    anyway), `back`, `ask`, `file`, `snooze`, `close`, `show`, `depends` (blocked by another task, no date) (THEN)."""
    ident, version = row["id"], row.get("version")
    said = {
        "done": f"tico task done {ident} --version {version}",
        "push": f'tico task move {ident} next -m "why" --version {version}',
        "back": f'tico task move {ident} <earlier stage> -m "why" --version {version}',
        "ask": f'tico task comment {ident} "@<person> <question>"',
        "file": f'tico task file --parent {ident} "title"',
        "snooze": f'tico task snooze {ident} -m "why" --version {version}',
        "close": f'tico task close {ident} -m "why" --version {version}',
        "show": f"tico task show {ident}",
        "depends": f"tico task relate {ident} depends_on <task>",
    }
    return [said[name] for name in which]


def refusal_extra(conn: "sqlite3.Connection", viewer: str, again: Row) -> Row | None:
    """What a refusal's caller needs to act on it, said again from the task as it is now: its `version`, the commands
    allowed `next` and what is `missing`, by the code that first said them (`_refuse`, `_said`). For a replay of the
    write it refused, whose receipt kept no private words (store.replayed_refusal). `again` is what the refusal
    carried. None when `viewer` may not read the task now: the replay gives what its receipt has."""
    H = _h()
    row = task(conn, str(again.get("task") or ""))
    if not row or not H.task_private_readable(conn, viewer, row):
        return None
    out: Row = {"version": int(row.get("version") or 0)}
    names = [str(name) for name in again.get("then") or () if name in THEN]
    missing: list[R.Standing] = []
    working = row["status"] == "open" and bool(row.get("visit")) and row["stage"]["kind"] == "work"
    if working:
        target = stage(conn, str(again["to"])) if again.get("to") else None
        missing = R.unmet(conn, row)
        if target and target["pipeline_id"] == row["pipeline_id"]:
            if row["stage"].get("side"):
                missing = _fixed_gates(_detour_standings(conn, row, target))
            else:
                missing += _skipped(conn, row, target)
    if "push" in names and not _may_push(conn, viewer, row, missing):
        names.remove("push")  # as `_may_push_past` offers it, from what is missing now
    if _runs_commands(viewer):
        out["next"] = _then(row, *names) if names else []
    if again.get("missing") and working:
        out["missing"] = _lines(missing, _said(conn, viewer, row, missing))
    return out


def _collaborator_only(conn: "sqlite3.Connection", by: str, row: Row) -> bool:
    from . import task_calls

    H = _h()
    return bool(H.company_task_stage_mover(conn, by, row) and not task_calls.can_work(conn, by, row))


def _needs_person_signoff(conn: "sqlite3.Connection", by: str, row: Row) -> bool:
    return not is_human(by) or _collaborator_only(conn, by, row)


def _push_restrictions(
    conn: "sqlite3.Connection", by: str, row: Row, missing: Sequence[R.Standing]
) -> tuple[R.Standing | None, R.Standing | None]:
    """The first fixed gate and the first people-only gate the caller cannot push past."""
    H = _h()
    direct = bool(H.direct_task_human(by))
    owner_or_admin = direct and bool(H.can_move(conn, by))
    fixed = next((s for s in missing if not R.can_push_past(s.requirement, owner_or_admin=owner_or_admin)), None)
    person = next((s for s in missing if R.people_only(s.requirement)), None)
    if person is not None and not _needs_person_signoff(conn, by, row):
        person = None
    return fixed, person


def _may_push(conn: "sqlite3.Connection", by: str, row: Row, missing: Sequence[R.Standing]) -> bool:
    """Whether `by` may push a forward move past everything `missing`, with a reason (`_may_push_past`)."""
    return bool(missing) and _push_restrictions(conn, by, row, missing) == (None, None)


def _part(row: Row, key: str) -> Row:
    """The dict a task carries under `key` (its open visit, its pipeline), or an empty one."""
    return row.get(key) or {}


# ----------------------------------------------------------------------------- reads
PIPELINE_SQL = "SELECT * FROM pipelines WHERE id=?"
STAGE_SQL = "SELECT * FROM stages WHERE id=?"


def pipeline(conn: "sqlite3.Connection", pipeline_id: str) -> Row | None:
    return _h()._one(conn, PIPELINE_SQL, (pipeline_id,))


def prime_parts(conn: "sqlite3.Connection", stage_ids: Iterable[object], pipeline_ids: Iterable[object]) -> None:
    """Read many stages and pipelines by id, one statement a table, for the `stage` and `pipeline` reads that follow
    in this snapshot (`task` reads both for each task of a list). Nothing outside a snapshot."""
    from . import read_cache

    values = read_cache.cache(conn)
    if values is None:
        return
    for one_sql, table, ids in ((STAGE_SQL, "stages", stage_ids), (PIPELINE_SQL, "pipelines", pipeline_ids)):
        unread = sorted({str(i) for i in ids if i and ("one", one_sql, (str(i),)) not in values})
        if not unread:
            continue
        found = {
            str(row["id"]): row
            for row in conn.execute(
                f"SELECT * FROM {table} WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(unread),)
            )
        }
        read_cache.prime(conn, one_sql, {(i,): found.get(i) for i in unread})


_STAGES_SQL = (
    "SELECT * FROM stages WHERE pipeline_id IN (%s) AND retired_at IS NULL "
    "ORDER BY CASE kind WHEN 'work' THEN 0 WHEN 'done' THEN 1 ELSE 2 END, position, id"
)


def _stages_of(conn: "sqlite3.Connection", pipeline_ids: list[str]) -> dict[str, list[Row]]:
    out: dict[str, list[Row]] = {pipeline_id: [] for pipeline_id in pipeline_ids}
    if pipeline_ids:  # one statement however many (the ids go in as one JSON list)
        listed = (json.dumps(pipeline_ids),)
        for found in _h()._rows(conn.execute(_STAGES_SQL % "SELECT value FROM json_each(?)", listed)):
            out[str(found["pipeline_id"])].append(found)
    return out


def stages(conn: "sqlite3.Connection", pipeline_id: str) -> list[Row]:
    """A pipeline's stages in order: its work stages, then Done, then Closed. Read once in a snapshot (or for many
    pipelines together by `prime_stages`); a write reads them again (read_cache)."""
    from . import read_cache

    # Stored rows hold only plain values, so a shallow copy of each is a full one; the snapshot keeps its own.
    found = read_cache.value(conn, ("stages", pipeline_id), lambda: _stages_of(conn, [pipeline_id])[pipeline_id], True)
    return [dict(row) for row in found]


def prime_stages(conn: "sqlite3.Connection", pipeline_ids: Iterable[str]) -> None:
    """Read the stages of many pipelines together, for the `stages` reads that follow in this snapshot."""
    from . import read_cache

    values = read_cache.cache(conn)
    if values is None:
        return
    unread = sorted({str(p) for p in pipeline_ids if p and ("stages", str(p)) not in values})
    for pipeline_id, found in _stages_of(conn, unread).items():
        values.setdefault(("stages", pipeline_id), found)


_PLACES = (
    (
        "stage_id",
        "SELECT * FROM stages WHERE id=?",
        "SELECT * FROM stages WHERE id IN (SELECT value FROM json_each(?))",
    ),
    (
        "pipeline_id",
        "SELECT * FROM pipelines WHERE id=?",
        "SELECT * FROM pipelines WHERE id IN (SELECT value FROM json_each(?))",
    ),
)


def prime_places(conn: "sqlite3.Connection", rows: Iterable[Row]) -> None:
    """Read the stages and pipelines of many tasks together, for the `stage` and `pipeline` reads that follow in this
    snapshot: a list of tasks reads them in two statements, not one for each stage and pipeline it shows."""
    import sqlite3

    from . import read_cache

    values = read_cache.cache(conn)
    if values is None or conn.row_factory is not sqlite3.Row:
        return
    rows = list(rows)
    for column, one_sql, many_sql in _PLACES:
        ids = sorted({str(r[column]) for r in rows if r.get(column)})
        unread = [i for i in ids if ("one", one_sql, (i,)) not in values]
        if unread:
            found = {str(r["id"]): r for r in conn.execute(many_sql, (json.dumps(unread),)).fetchall()}
            read_cache.prime(conn, one_sql, {(i,): found.get(i) for i in unread})


def stage(conn: "sqlite3.Connection", stage_id: str) -> Row | None:
    return _h()._one(conn, STAGE_SQL, (stage_id,))


def is_main_work(stage_row: Row) -> bool:
    return stage_row["kind"] == "work" and not stage_row.get("side")


def main_work(order: Iterable[Row]) -> list[Row]:
    """The work stages on a pipeline's main path, in their original order."""
    return [s for s in order if is_main_work(s)]


def task(conn: "sqlite3.Connection", task_id: str) -> Row | None:
    """A task as the engine sees it: its row, with `visit` (the open one), `stage`, `pipeline` and `snooze` (the open
    one, or None). None for a task that is not on the engine."""
    H = _h()
    H.prime_tasks(conn, (task_id,), with_tags=False)  # one read of the row in a snapshot for this and for H.task
    row = H._one(conn, "SELECT * FROM tasks WHERE id=?", (task_id,))
    if not row or not row.get("pipeline_id"):
        return None
    row["visit"] = H._one(conn, "SELECT * FROM visits WHERE task_id=? AND left_at IS NULL", (task_id,))
    row["stage"] = stage(conn, row["stage_id"])
    row["pipeline"] = pipeline(conn, row["pipeline_id"])
    row["snooze"] = H._one(conn, "SELECT * FROM snoozes WHERE task_id=? AND ended_at IS NULL", (task_id,))
    return row


def _task(conn: "sqlite3.Connection", task_id: str) -> Row:
    """`task()` for a task the engine just wrote, which is on the engine."""
    row = task(conn, task_id)
    if row is None:
        raise LookupError(f"task {task_id} is not on the engine")
    return row


def depth(conn: "sqlite3.Connection", task_id: str) -> int:
    """How many tasks sit above this one: 0 for a task nobody filed."""
    seen, current, levels = {task_id}, task_id, 0
    while True:
        row = conn.execute("SELECT from_task_id FROM links WHERE to_task_id=?", (current,)).fetchone()
        if not row or row[0] in seen:
            return levels
        current = row[0]
        seen.add(current)
        levels += 1


def has_room(conn: "sqlite3.Connection", stage_row: Row, extra: int = 0, task_row: Row | None = None) -> bool:
    """Stages have no per-stage WIP limit; pacing lives in backend/limits.py."""
    return True


def next_stage(conn: "sqlite3.Connection", task_row: Row) -> Row | None:
    """Where the task goes next (stage_skips.resolve_next): the next main work stage, or the one after it when the
    task may skip it (Skip this stage when). Read only: the move, the engine's advance, the never-stuck pass and every
    "Moving to …" read it, so they agree."""
    from . import stage_skips

    return stage_skips.resolve_next(conn, task_row)[0]


def plain_next(conn: "sqlite3.Connection", task_row: Row) -> Row | None:
    """The next main work stage, or Done after the last one, skipping nothing. Side stages and ended tasks have no
    automatic next."""
    if not is_main_work(task_row["stage"]):
        return None
    order = stages(conn, task_row["pipeline_id"])
    work = main_work(order)
    at = next((i for i, s in enumerate(work) if s["id"] == task_row["stage_id"]), None)
    if at is not None and at + 1 < len(work):
        return work[at + 1]
    return next((s for s in order if s["kind"] == "done"), None)


def owner_for(stage_row: Row, assignee: str | None, current: str | None = None) -> str | None:
    """Who owns a task in a stage: the stage's owner, or the task's assignee where the stage says so. A task that
    ends keeps the owner it had."""
    if stage_row["kind"] != "work":
        return current
    if stage_row.get("owner") == "assignee":
        return assignee
    if stage_row.get("owner") == stage_pick.PICK:
        # One of several: a pick that becomes the task's owner keeps the assignee; otherwise the stage has nobody
        # until the pick (`_pick`) gives it one.
        pick = stage_pick.config(stage_row)
        return assignee if pick and pick.owns_task else None
    return stage_row.get("owner") or None


def _feature_owner(row: Row) -> str | None:
    """The task's assignee, who holds every stage "the task's assignee" holds (Product's feature owner). A task that
    leaves such a stage with an owner and no assignee (the manager picked one, or the owner pitched it) keeps that owner
    as its assignee, so the later stages are theirs and never fall to the manager (Tico Team, Nov 14: Build fell to the
    Engineering Manager)."""
    assignee = row.get("assignee_id")
    stage: Row = row.get("stage") or {}
    if not assignee and stage.get("kind") == "work" and stage.get("owner") == "assignee" and row.get("owner_id"):
        return str(row["owner_id"])
    return str(assignee) if assignee else None


def _assignee_owns(stage: Row) -> bool:
    pick = stage_pick.config(stage)
    return stage.get("owner") == "assignee" or bool(pick and pick.owns_task)


def _for_whom(conn: "sqlite3.Connection", row: Row, target: Row) -> tuple[str | None, str]:
    """Who the task is for as it enters `target` (`_feature_owner`), and the note when that changes: a stage held by the
    assignee never starts with an archived or removed bot. Its work goes to the pipeline's next builder, else the person
    who ran it (backend/task_handover.py: a task reopened later, or one archived before the hand-over shipped)."""
    from . import task_handover

    assignee = _feature_owner(row)
    if target["kind"] != "work" or not task_handover.gone(conn, assignee):
        return assignee, ""
    if not _assignee_owns(target):
        return assignee, ""
    was = str(assignee)
    to, how = task_handover.heir(conn, row, target.get("pipeline_id"), was)
    if not to:
        return assignee, ""
    return to, task_handover.note(conn, was, to, how)


def owner_ruled(
    conn: "sqlite3.Connection", row: Row, stage_row: Row, owner: str | None, event: str = "enters"
) -> tuple[str | None, str, Row | None]:
    """`owner` (owner_for) for the task in `stage_row`, or None with the history line and the rule when a stage rule
    blocks that owner (backend/stage_rules.py, e.g. Owner on the team): the stage then has nobody, as with no
    assignee, and the pipeline's manager is woken to pick one (C25). The task still enters."""
    from . import stage_rules as _stage_rules

    stage_rules: Any = _stage_rules  # untyped module

    found = stage_rules.owner_check(conn, row, stage_row, owner, event)
    if not found:
        return owner, "", None
    return None, found[1], found[0]


def _intake_team_block(conn: "sqlite3.Connection", row: Row, assignee: str | None) -> tuple[Row, str] | None:
    """The first stage's team rule for the person or bot who would own the task across stages."""
    from . import stage_rules as _stage_rules

    stage_rules: Any = _stage_rules
    if not assignee:
        return None
    first = next((s for s in stages(conn, str(row["pipeline_id"])) if is_main_work(s)), None)
    if not first or not _assignee_owns(first):
        return None
    return cast(
        "tuple[Row, str] | None",
        stage_rules.owner_check(conn, row, first, assignee, "enters", condition="owner_not_on_team"),
    )


def _owner_rule(conn: "sqlite3.Connection", row: Row, owner: str | None, by: str, set_anyway: bool) -> Row | None:
    """A stage rule on `owner_changes` that blocks `owner` (Owner on the team): a bot is refused, naming the rule; a
    person is refused unless they Set anyway, which returns the rule they overturned. Tico's own changes (a rule's
    action included) are not judged."""
    from . import stage_rules as _stage_rules

    stage_rules: Any = _stage_rules  # untyped module

    if not owner or by == SYSTEM:
        return None
    found = stage_rules.owner_check(conn, row, row["stage"], owner, "owner_changes")
    if not found:
        return None
    rule, line = found
    if is_human(by) and set_anyway:
        return rule
    told = f"{line} (rule {rule['id']})"
    if is_human(by):
        told += ". Set anyway to give it all the same."
    _refuse(conn, by, "task_stage_rule", told, row["id"], version=row.get("version"))


def not_shared(conn: "sqlite3.Connection", row: Row, who: str) -> Row | None:
    """Why `who` may not be asked about private task `row`, as a plain `{"who", "cause", "fix"}`, or None when they
    may read it already. An ask never makes anyone a reader: a person who can see the task shares it first."""
    H = _h()
    if not H.task_private(conn, row) or H.task_private_readable(conn, who, row):
        return None
    name = H.actor_name(conn, who)
    return {
        "who": who,
        "cause": f"{name} can't see this private task",
        "fix": f"Add {name} under Who can see, then ask again",
    }


def fix_for(conn: "sqlite3.Connection", by: str | None, row: Row, said: Row) -> str:
    """The fix of a `shut_out` or `not_shared` as `by` reads it. A person reads the fix on the task's own page. A bot is
    never told how to share a private task, only whom to ask (task #392): the person the task falls to
    (`waiting_on.person_for`), who may read it already."""
    if not by or not is_bot(by):
        return str(said["fix"])
    from . import waiting_on as W

    sharer = W.person_for(conn, row)
    asks = f"Ask {_h().actor_name(conn, sharer)}" if sharer else "Ask someone who can see this task"
    return f"{asks} to let them see it"


def told(conn: "sqlite3.Connection", by: str, row: Row, said: Row) -> str:
    """A `shut_out` or `not_shared` refusal as `by` reads it: the cause, then `fix_for` them."""
    return f"{said['cause']}. {fix_for(conn, by, row, said)}."


def names(stage_row: Row, bot: str | None) -> bool:
    """Whether the pipeline names `bot` to hold `stage_row`: the stage's fixed owner bot, or a bot on its "One of
    several" list. Such a bot reads a private task while it holds the stage, as its owner (spec: a private task's stage
    bot can read it while it holds the stage). Never a person, a group, the task's assignee on an "assignee" stage, or
    the General Manager."""
    if not bot or stage_row.get("kind", "work") != "work" or not is_bot(bot) or bot == _h().GENERAL_MANAGER:
        return False
    pick = stage_pick.config(stage_row)
    if pick:
        return bot in pick.bots
    return stage_row.get("owner") == bot


def stage_read(conn: "sqlite3.Connection", task_id: str, stage_row: Row) -> None:
    """The history line of a private task that enters a stage whose named bot reads it only while it holds the stage:
    "Reviewer 1 can read this while it holds Review 1". Who can see does not change."""
    H = _h()
    row = H.task_untagged(conn, task_id)
    bot = row.get("owner_id") if row else None
    if not row or not H.task_private(conn, row) or not names(stage_row, bot) or not H.stage_read_only(conn, bot, row):
        return
    line = f"{H.actor_name(conn, bot)} can read this while it holds {stage_row['name']}"
    _event(conn, task_id, SYSTEM, "stage_read", None, bot, line, {"stage": stage_row["id"], "bot": bot})


def _assigner(row: Row, by: str) -> str | None:
    """An automatic handoff uses the current holder's sharing rights when nobody initiated the move."""
    actor = task_effects.cause(by)
    return row.get("owner_id") if actor == SYSTEM else actor


def _stage_assignment(target: Row, owner: str | None, fields: Row) -> bool:
    """A bot named by the pipeline reads while it holds a stage. A task assignment can follow it to later stages."""
    return is_bot(owner) and (target.get("owner") == "assignee" or fields.get("assignee_id") == owner)


def shut_out(
    conn: "sqlite3.Connection",
    row: Row,
    target: Row,
    owner: str | None = None,
    *,
    new: bool = False,
    by: str | None = SYSTEM,
) -> Row | None:
    """Why private task `row` may not go into work stage `target`, or None when everyone there can read it.
    A bot the pipeline names for the stage reads while it holds it. An assignee bot can be added as a reader
    when the assigner can share the task. This check also runs in previews, so the move saves that reader
    when it writes the new owner. Restoring a task checks its readers as they are."""
    H = _h()
    if target["kind"] != "work":
        return None
    if owner is None:
        owner = owner_for(target, row.get("assignee_id"), row.get("owner_id"))
    private = H.task_private(conn, row)
    new_owner = owner if owner and owner != row.get("owner_id") else None
    goes_private = not private and bool(new_owner) and bool(H.private_tasks_default(conn, new_owner))
    if not private and not goes_private:
        return None
    full: Row = H.task_untagged(conn, row["id"]) or row  # who may read it: no tag says
    after: Row = {**full, "owner_id": owner, "private": 1}
    blocked: list[tuple[str, str]] = []
    if (
        private
        and new_owner
        and not names(target, new_owner)
        and not H.task_private_readable(conn, new_owner, full)
        and not (
            by is not None
            and not new
            and target.get("owner") == "assignee"
            and may_add_assignment_reader(conn, _assigner(full, by), full, new_owner)
        )
    ):
        blocked.append((new_owner, "owns"))
    for requirement in R.on_stage(conn, target["id"]):
        who = R.person_of(conn, requirement, "") if requirement["kind"] == "ok" else None
        if who and who != owner and not H.task_private_readable(conn, who, after):
            blocked.append((who, "is asked in"))
    if not blocked:
        return None
    who, how = blocked[0]
    name = H.actor_name(conn, who)
    # Everyone the stage shuts out, once each: a person lets them all in with one press (task #392), never one at a
    # time, which the move would refuse again for the next one.
    whom = list(dict.fromkeys(actor for actor, _ in blocked))
    if goes_private:
        cause = (
            f"{name} {how} {target['name']} and could not read this task there: "
            f"{H.actor_name(conn, new_owner)} keeps its tasks private"
        )
        fix = f"Make it private and add {name} under Who can see"
    else:
        # Plain words (task #392): who does the next step and that they can't see it, never the stage's internals.
        # A move to another stage (back, or a restore) names that stage: it is not the next step.
        ahead = next_stage(conn, row) if not new and how == "owns" and row.get("stage") else None
        cause = (
            f"{name} {how} {target['name']} and cannot read this private task"
            if new
            else f"{name} does the next step but can't see this private task"
            if how == "owns" and ahead and ahead["id"] == target["id"]
            else f"{name} owns {target['name']} but can't see this private task"
            if how == "owns"
            else f"{name} is asked in {target['name']} but can't see this private task"
        )
        fix = f"Add {name} under Who can see" if new else f"Add {name} under Who can see, then move it again"
    return {"who": who, "whom": whom, "cause": cause, "fix": fix}


# ----------------------------------------------------------------------------- the writer
WRITES = frozenset(
    {
        "status",
        "stage_id",
        "owner_id",
        "pipeline_id",
        "assignee_id",
        "version",
        "updated_at",
        "done_at",
        "closed_at",
        "closed_by_id",
        "prefix",
        "routine",
    }
)


def _write(conn: "sqlite3.Connection", task_id: str, **fields: Any) -> None:
    """The only statement that changes a task's status, stage, owner or pipeline. The guard is open for this one
    statement on this one task, and closed again before anything else runs, inside the caller's transaction. A task a
    person comes to own is not routine (`tasks.routine`)."""
    if _h().is_human(fields.get("owner_id")):
        fields = {**fields, "routine": 0}  # a person holds it now: their work, no longer a bot's housekeeping
    names = list(fields)
    if set(names) - WRITES:
        raise ValueError(f"not a column the engine writes: {sorted(set(names) - WRITES)}")
    me = _h().assistant_actor(conn)
    if me in (fields.get("owner_id"), fields.get("assignee_id")):
        # One Assistant serves everyone: no stage, move, refile or pick gives it a private task (refuse_shared_assistant).
        # Only a new holder counts: the owner it already has, kept or named its assignee too, gains nothing.
        current: Row = _h().task(conn, task_id) or {}
        if me not in (current.get("owner_id"), current.get("assignee_id")) and _h().task_private(conn, current):
            _h().refuse_shared_assistant(conn, _h().TICO_ACTOR, me, task=task_id)
    sets = ", ".join(f"{name}=?" for name in names)
    from . import paid_renders

    # Who its paid shots to reconcile wait on, if any, read only for a write that may move it.
    before = paid_renders.holder(conn, task_id) if paid_renders.MOVES.intersection(names) else None
    conn.execute("INSERT OR REPLACE INTO task_move_guards (id, open, task_id) VALUES (1, 1, ?)", (task_id,))
    try:
        conn.execute(f"UPDATE tasks SET {sets} WHERE id=?", (*[fields[n] for n in names], task_id))
    finally:
        conn.execute("UPDATE task_move_guards SET open=0, task_id=NULL WHERE id=1")
    paid_renders.holder_moved(conn, task_id, before)
    if "assignee_id" in fields or "status" in fields:
        from . import inbox_marks

        inbox_marks.assignment_moved(conn, task_id, fields)


def _open_visit(conn: "sqlite3.Connection", task_id: str, stage_id: str, how: str, ts: str) -> str:
    H = _h()
    visit_id = H.new_id()
    conn.execute(
        "INSERT INTO visits (id, task_id, stage_id, entered_at, entered_how, last_change_at) VALUES (?,?,?,?,?,?)",
        (visit_id, task_id, stage_id, ts, how, ts),
    )
    from . import waiting_on

    waiting_on.tell_asked(conn, {"id": visit_id, "stage_id": stage_id})  # a shared page's approvers: a new ask
    return visit_id


def _undoes_close(conn: "sqlite3.Connection", row: Row, target: Row, by: str) -> Row | None:
    """The visit an Undo of a close gives back (task #3678): the task was closed less than UNDO_CLOSE_S ago by `by`, from
    `target`, and that close is still its newest move. Its attachments, its verdicts and the OK it waited on are the
    visit's own rows: they come back with it, and nobody has to submit anything again. The tasks the close closed with
    it come back too (`_undo_cascade`). A stage that acts on a source when entered (a PR queue's `github.queue`) is the
    one exception, a plain reopen: the close owed that source its undo (the PR leaves the queue), and a restored visit
    in Merge with nothing queued would wait for nothing; it is entered again, short of the queue (`short_of_queue`)."""
    H = _h()
    here = row.get("visit")
    if not here or row["stage"]["kind"] != "closed" or here.get("entered_how") != "closed":
        return None
    from . import source_actions

    if source_actions.act_of(target):
        return None
    if H.shift(here["entered_at"], seconds=UNDO_CLOSE_S) < H.shift(H.now()):
        return None
    left = H._one(
        conn,
        "SELECT * FROM visits WHERE task_id=? AND stage_id=? AND how='closed' AND left_at=? AND by_id=? "
        "ORDER BY rowid DESC LIMIT 1",
        (row["id"], target["id"], here["entered_at"], str(by)),
    )
    if not left:
        return None
    closing = _last_move(conn, row["id"])
    return left if closing.get("move") == CLOSED else None


def _undoes_done(
    conn: "sqlite3.Connection", row: Row, target: Row, by: str, seen_version: int | str | None
) -> tuple[Row, Row]:
    """The visit an Undo of a Done gives back, and that Done's history data: `by` made the task Done less than
    UNDO_CLOSE_S ago, the Undo names the version that Done's move answered (its `receipt`, still the task's version:
    any later edit makes it stale), and that Done is still its newest move. What the visit had comes back with it, its
    holder and snooze included (`before`), and nobody is woken; the "Done:" line its requesters were told stays where
    it is. Unlike a close's, anything else is refused, never a plain reopen: a Done that reached past its own task, then
    or since (`reached`, `_consumed_since`), a stage that acts on a source when entered, or a Jira close-out its release
    owed are not taken back by putting the task back in its stage."""
    H = _h()
    here: Row = row.get("visit") or {}

    def no(detail: str) -> NoReturn:
        _refuse(conn, by, "task_no_undo", detail, row["id"], row=row, then=("show",), version=row.get("version"))

    if seen_version is None:
        no("Say which version of the task the Undo is for")
    if not here.get("entered_at") or H.shift(here["entered_at"], seconds=UNDO_CLOSE_S) < H.shift(H.now()):
        no("Too late to undo. Reopen it with a reason.")
    left = H._one(
        conn,
        "SELECT * FROM visits WHERE task_id=? AND left_at=? AND by_id=? AND how IN ('met','pushed_past','side') "
        "ORDER BY rowid DESC LIMIT 1",
        (row["id"], here["entered_at"], str(by)),
    )
    done = _last_move(conn, row["id"])
    if not left or done.get("move") not in ("done", "pushed_past", "side"):
        no("Only whoever made it Done undoes it, while that is its newest move. Reopen it with a reason.")
    receipt = done.get("receipt")
    if not isinstance(receipt, int) or receipt != int(row.get("version") or 0) or int(seen_version) != receipt:
        no("The task changed since it was made Done. Reopen it with a reason.")
    from . import release_closeout, source_actions
    from .item_sources import github_release

    if left["stage_id"] != target["id"] or source_actions.act_of(target):
        no(f"It can't go back into {target['name']} as it was. Reopen it with a reason.")
    if (
        done.get("reached")
        or _consumed_since(conn, row["id"], str(done["event"]), str(left["left_at"]))
        or (
            release_closeout.primaries(conn, row["id"])
            and github_release.released_in(conn, row["id"], visit_id=left["id"])
        )
    ):
        no("Its Done already reached past this task. Reopen it with a reason.")
    decided = conn.execute(
        "SELECT 1 FROM answers WHERE visit_id=? AND by_id=? AND answer NOT IN ('pushed_past','done') "
        "AND created_at>=? AND undone_at IS NULL",
        (left["id"], str(by), left["left_at"]),
    ).fetchone()
    if decided:
        no("Its Done was also your OK. Take the OK back instead.")
    before: Row = done.get("before") or {}
    holder = before.get("owner")
    if holder and shut_out(conn, row, target, str(holder), by=None):
        no("Who held it can't read it now. Reopen it with a reason.")
    return left, done


# What a Done reached since it was made (`at`): an outgoing webhook or an automation run about it, an outside write
# queued for it, the task that filed it woken or moved on since (another filed task's end included), and a task that
# depended on it until its release going on. Any of them, or a retired task trigger rule's receipt for its move
# (`_legacy_trigger_fired`), refuses its Undo (`_undoes_done`).
_CONSUMED_SQL = (
    "SELECT 1 FROM webhook_sends WHERE subject=:task AND created_at>=:at",
    "SELECT 1 FROM automation_runs WHERE trigger_ref LIKE '%:' || :task AND started_at>=:at",
    "SELECT 1 FROM outbound_actions WHERE task_id=:task AND created_at>=:at",
    # A filing task's `<id>:<visit>:filed:<task>` wake keys, as a range on messages_wake_key (a LIKE seeks no index).
    "SELECT 1 FROM links l JOIN messages m ON m.wake_key>=l.from_task_id || ':' AND m.wake_key<l.from_task_id || ';' "
    "AND instr(substr(m.wake_key, length(l.from_task_id) + 2), ':filed:')>0 "
    "WHERE l.to_task_id=:task AND m.created_at>=:at",
    "SELECT 1 FROM links l JOIN history_events h ON h.subject_type='task' AND h.subject_id=l.from_task_id "
    "AND h.kind='move' WHERE l.to_task_id=:task AND h.created_at>=:at",
    "SELECT 1 FROM history_events WHERE subject_type='task' AND subject_id=:task AND kind='blocks' "
    "AND new IS NULL AND old IS NOT NULL AND created_at>=:at",
)


def _consumed_since(conn: "sqlite3.Connection", task_id: str, revision: str, at: str) -> bool:
    facts = {"task": task_id, "at": at}
    return _legacy_trigger_fired(conn, task_id, revision) or any(
        conn.execute(sql + " LIMIT 1", facts).fetchone() for sql in _CONSUMED_SQL
    )


def _legacy_trigger_fired(conn: "sqlite3.Connection", task_id: str, revision: str) -> bool:
    """Whether a task trigger rule acted on this Done (by its move's history row) before the engine was retired: its
    receipts stay in `rule_task_runs`, read only, so an Undo just after an upgrade still refuses what one reached."""
    if not _h()._has_table(conn, "rule_task_runs"):
        return False
    return (
        conn.execute(
            "SELECT 1 FROM rule_task_runs WHERE task_id=? AND revision=? AND fired=1 LIMIT 1", (task_id, revision)
        ).fetchone()
        is not None
    )


def _holder(row: Row) -> Row:
    """Who holds the task and its snooze, as a Done's history row keeps them for its Undo."""
    snoozed: Row = row.get("snooze") or {}
    return {"owner": row.get("owner_id"), "assignee": row.get("assignee_id"), "snooze": snoozed.get("id")}


@contextmanager
def _untriggered(quiet: bool) -> Generator[None]:
    """With `quiet`, no webhook or automation hears what is written inside (H.NO_TRIGGERS)."""
    token = _h().NO_TRIGGERS.set(True) if quiet else None
    try:
        yield
    finally:
        if token is not None:
            _h().NO_TRIGGERS.reset(token)


def _reached(conn: "sqlite3.Connection", task_id: str, mark: int, outbound: int) -> bool:
    """Whether a move reached past its own task since the marks: another task's history (a parent moved on, a
    dependent released) or an outside write queued (a Jira close-out, a Help ticket's reply). Kept on a Done's history
    row as `reached`, so its Undo is refused (`_undoes_done`)."""
    other = conn.execute(
        "SELECT 1 FROM history_events WHERE rowid>? AND NOT (subject_type='task' AND subject_id=?) LIMIT 1",
        (mark, task_id),
    ).fetchone()
    queued = conn.execute("SELECT 1 FROM outbound_actions WHERE rowid>? LIMIT 1", (outbound,)).fetchone()
    return bool(other or queued)


def _last_move(conn: "sqlite3.Connection", task_id: str) -> Row:
    """The data of the task's newest move in its history, with its row's `id` as `event`; {} when it has none."""
    found = conn.execute(
        "SELECT id, data FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='move' "
        "ORDER BY rowid DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    data: Any = _h()._json(found[1], {}) if found and found[1] else {}
    return {**cast("Row", data), "event": str(found[0])} if found and isinstance(data, dict) else {}


def _cascades_since(conn: "sqlite3.Connection", mark: int) -> list[list[str]]:
    """The tasks a close closed with it, at any depth, in the order they closed, each as [task id, the id of its own
    `cascade` close in its history] (its sub-tasks, and the hand-offs its stage filed on entering). Kept on the close's
    history row as `closed_with`."""
    # Unary `+` keeps SQLite on the primary-key `rowid > ?` seek (0–5 rows written since `mark`) instead of scanning
    # every `move` row in `history_events_kind_created_id` and running `json_extract` over all of them.
    rows = conn.execute(
        "SELECT subject_id, id FROM history_events WHERE rowid>? AND +subject_type='task' AND +kind='move' "
        "AND json_extract(data, '$.consequence')='cascade' AND json_extract(data, '$.move')='closed' ORDER BY rowid",
        (mark,),
    ).fetchall()
    return [[str(r[0]), str(r[1])] for r in rows]


def _undo_cascade(conn: "sqlite3.Connection", closed_with: list[Any], by: str, why: str | None) -> None:
    """An Undo gave a task its visit back: each task its close closed with it comes back too, the same way (its own
    visit, nobody woken; or a plain reopen where that can't be, `_undoes_close`), while that very close is still its
    newest move. One that moved since, closed again by anything later included, stays as it is."""
    for pair in reversed(closed_with):  # a task before what closed under it: its own Undo brings those back
        both: list[Any] = cast("list[Any]", pair) if isinstance(pair, list) else []
        other, event = (str(both[0]), str(both[1])) if len(both) == 2 else ("", "")
        row = task(conn, other) if other else None
        if row and row["status"] == "closed" and _last_move(conn, other).get("event") == event:
            move(conn, other, REOPEN, by, why, cascade=True, undo_close=True)


def _restore_visit(conn: "sqlite3.Connection", visit: Row) -> str:
    """Open again the visit a close ended (`_undoes_close`), with the requirements the close withdrew."""
    conn.execute(
        "UPDATE requirements SET withdrawn_at=NULL WHERE visit_id=? AND withdrawn_at=?", (visit["id"], visit["left_at"])
    )
    conn.execute("UPDATE visits SET left_at=NULL, how=NULL, by_id=NULL, why=NULL WHERE id=?", (visit["id"],))
    from . import waiting_on

    waiting_on.tell_asked(conn, visit)  # a shared page's approvers: the ask is back on their Needs you
    return str(visit["id"])


def _close_visit(conn: "sqlite3.Connection", visit: Row, how: str, by: str, why: str | None, ts: str) -> None:
    """Leave a visit. The requirements added to it end with it: a visit that ends met keeps them as they were (they did
    their work, and a bound OK among them may still be used, task_asks), any other end withdraws them."""
    conn.execute(
        "UPDATE visits SET left_at=?, how=?, by_id=?, why=? WHERE id=? AND left_at IS NULL",
        (ts, how, str(by), why, visit["id"]),
    )
    from . import waiting_on

    waiting_on.tell_asked(conn, visit)  # a shared page's approvers: the ask leaves their Needs you
    if how != "met":
        conn.execute(
            "UPDATE requirements SET withdrawn_at=? WHERE visit_id=? AND withdrawn_at IS NULL",
            (ts, visit["id"]),
        )


def check_version(
    conn: "sqlite3.Connection", by: str, row: Row, seen_version: int | str | None, cascade: bool = False
) -> None:
    """Refuse a write made against an old version of the task. A bot always says which version it saw; a person may
    leave it out. `cascade` is the engine closing a task with the one that filed it."""
    if cascade:
        return
    if seen_version is None:
        if is_bot(by):
            _refuse(
                conn,
                by,
                "task_changed",
                "Say which version of the task you saw",
                row["id"],
                row=row,
                then=("show",),
                version=row.get("version"),
            )
        return
    if int(seen_version) != int(row.get("version") or 0):
        _refuse(
            conn,
            by,
            "task_changed",
            "The task changed since you looked. Read it again.",
            row["id"],
            row=row,
            then=("show",),
            version=row.get("version"),
        )


def _need_why(
    conn: "sqlite3.Connection", by: str, why: str | None, what: str, task_id: str, everyone: bool = False
) -> None:
    if (everyone or is_bot(by)) and not (why or "").strip():
        _refuse(conn, by, "task_why", f"Say why you {what}", task_id)


def _event(
    conn: "sqlite3.Connection",
    task_id: str,
    by: str,
    kind: str,
    old: str | None = None,
    new: str | None = None,
    note: str | None = None,
    data: Row | None = None,
) -> str:
    """One row of the task's history; returns its id. Through hubdb's writer, so a change made by an Assistant for a person
    is marked as such."""
    return str(_h()._task_event(conn, task_id, by, kind, old, new, note or "", data=data))


def _turn_of(conn: "sqlite3.Connection", row: Row, waits: "list[Any] | None" = None) -> tuple[str | None, str]:
    """The one bot to wake about an open task now (`waiting_on.turn`), and the
    lead its wake starts with when it is not the owner: a stage with nobody set wakes the manager bot to pick someone
    (C25); a bot named on an OK is told what it is asked. None when it is nobody's turn, or a person's. `waits` saves
    reading them again when the caller has them."""
    from . import waiting_on as W

    if row["status"] != "open" or row.get("snooze") or row["stage"].get("by_hand"):
        return None, ""
    visit = _part(row, "visit")
    if not row.get("owner_id") and visit.get("pick_state") == stage_pick.FULL:
        return None, ""  # it waits for a free bot of the stage's list: nobody is woken
    waits = W.of(conn, row) if waits is None else waits
    target = W.turn(conn, row, waits, paused=True)
    if target and not row.get("owner_id") and target == _part(row, "pipeline").get("manager_id"):
        if visit.get("pick_state") == stage_pick.NOBODY:
            why = visit.get("pick_why") or "nobody it picks from could take it"
            return (
                target,
                f"Nobody could be picked for this task in {row['stage']['name']}: {why}. Pick one and reassign it.",
            )
        return target, "This task has no owner. Pick one and reassign it."
    asked = next((w for w in waits if w.who == target and w.ask), None) if target != row.get("owner_id") else None
    return target, f"You are asked: {asked.line}" if asked else ""


def _wake_turn(
    conn: "sqlite3.Connection",
    row: Row,
    lead: str = "",
    *,
    refs: Row | None = None,
    trigger: str | None = None,
    source: str | None = None,
    wake_key: str | None = None,
) -> str | None:
    """Tell whoever has the turn in a stage the task just entered, once per visit: the bot whose turn it is, and
    each other bot an OK or an answer names while it has a turn too (its ask's one wake: task_wakes.ask). A person is
    not told: their list is a read. `lead` opens the wake when the turn's
    own lead says nothing; `refs`, `trigger` and `source` are a new task's own (`enter`). The task's wait span follows
    the waits read here (wait_spans.sync)."""
    from . import wait_spans
    from . import waiting_on as W

    # A snoozed or ended task wakes nobody, and its span needs no waits worked out (wait_spans._settled).
    turns = row["status"] == "open" and not row.get("snooze")
    standings: list[R.Standing] | None = None
    # Read once for the waits and for the wake's own words. A task whose pick found everyone full needs none (W.of).
    if turns and row["stage"]["kind"] == "work" and (row.get("owner_id") or row["visit"].get("pick_state") != "full"):
        standings = R.standings(conn, row)
    waits = W.of(conn, row, standings=standings) if turns else None
    wait_spans.sync(conn, str(row["id"]), row, waits)
    if waits and approval_asks.sync(conn, row, waits):  # a Human approval ready on entry is asked in a comment
        standings = None  # the ask it just posted is part of where the approval stands
    refs, instructions = task_wakes.split_instructions(refs)
    if row["stage"]["kind"] != "work":
        task_wakes.keep_instructions(conn, row, instructions)
        return None
    target, turn_lead = _turn_of(conn, row, waits)
    if not target:
        task_wakes.keep_instructions(conn, row, instructions)
        return None
    out = task_wakes.add(
        conn,
        row,
        target,
        row["visit"],
        task_wakes.with_instructions(
            task_wakes.body(conn, row, turn_lead or lead, to=target, standings=standings), instructions
        ),
        refs={**refs, task_wakes.INSTRUCTIONS: True} if instructions else refs,
        trigger=trigger,
        source=source,
        wake_key=wake_key,
    )
    if instructions and not out:
        task_wakes.keep_instructions(conn, row, instructions)
    for wait in waits or ():
        if wait.state in (W.BOT, W.PAUSED) and wait.ask and wait.requirement_id and wait.who != target:
            task_wakes.ask(conn, row, R.get(conn, wait.requirement_id), wait.who)
    return out


def wake_turn(conn: "sqlite3.Connection", row: Row) -> str | None:
    """`_wake_turn` for the never-stuck check: the wake a turn starts with, written once per visit (its key), so a
    sweep may call it on every pass. Returns the message id, or None when it was written already or nobody has a turn."""
    return _wake_turn(conn, row)


def _sync_wait(conn: "sqlite3.Connection", task_id: str) -> None:
    """After a move that ended the task, a snooze or its end, a pick that found everyone full: its wait span follows
    its headline (wait_spans.sync)."""
    from . import wait_spans

    wait_spans.sync(conn, task_id)


def _drop_stale(conn: "sqlite3.Connection", task_id: str) -> int:
    """The turn may have gone to someone else: cancel the wakes still queued for a bot that has no turn on the task
    now, and keep those of a bot that still has one, a bot named on an OK or an answer included (R2). A snoozed or
    ended task keeps none. Its wait span follows the waits read here (wait_spans.sync)."""
    from . import wait_spans
    from . import waiting_on as W

    row = task(conn, task_id)
    if not row or row["status"] != "open" or row.get("snooze"):
        wait_spans.sync(conn, task_id, row)
        return task_wakes.drop(conn, task_id)
    waits = W.of(conn, row)
    wait_spans.sync(conn, task_id, row, waits)
    approval_asks.sync(conn, row, waits)  # a Human approval the change made ready is asked in a comment
    return task_wakes.drop(conn, task_id, keep=W.turns(conn, row, waits))


# ----------------------------------------------------------------------------- one of several
def _pick(
    conn: "sqlite3.Connection", row: Row, target: Row, owner: str | None, unable: str
) -> "tuple[stage_pick.Choice, stage_pick.Pick] | None":
    """The pick for a task entering `target` when its owner is "One of several" and the task has nobody there yet (a
    task with an owner where the pick becomes the owner keeps it: naming one always wins). None otherwise. A stage
    rule that refused the owner leaves it to the manager, as before."""
    pick = stage_pick.config(target) if target["kind"] == "work" else None
    if not pick or owner or unable:
        return None
    return stage_pick.choose(conn, row, target, pick), pick


def _picked(
    conn: "sqlite3.Connection", task_id: str, visit_id: str, stage_row: Row, choice: "stage_pick.Choice"
) -> None:
    """Write a pick on the visit it was made for and on the task's history."""
    conn.execute(
        "UPDATE visits SET holder_id=?, pick_state=?, pick_why=? WHERE id=?",
        (choice.bot, choice.state, None if choice.bot else choice.why, visit_id),
    )
    _event(
        conn,
        task_id,
        SYSTEM,
        "pick",
        None,
        choice.bot,
        stage_pick.line(conn, stage_row, choice),
        {"stage": stage_row["id"], "bot": choice.bot, "state": choice.state, "why": choice.why, "back": choice.back},
    )


def _pick_assigner(conn: "sqlite3.Connection", row: Row) -> str | None:
    """A delayed pick uses the authority of the move that first tried to assign the task."""
    entered = conn.execute(
        "SELECT actor_id, via, old, json_extract(data, '$.was_owner') FROM history_events "
        "WHERE subject_type='task' AND subject_id=? AND kind='move' AND new=? AND created_at>=? "
        "ORDER BY rowid DESC LIMIT 1",
        (row["id"], row["stage_id"], row["visit"]["entered_at"]),
    ).fetchone()
    if not entered:
        return None
    actor, via, from_stage, former_owner = entered
    if actor == SYSTEM and from_stage:
        actor = former_owner
    # A delegated human's confirmation is scoped to the original request, which has ended.
    return None if via and is_human(actor) else cast("str | None", actor)


def pick_again(conn: "sqlite3.Connection", task_id: str) -> bool:
    """Pick again for a task that waits for one ("Waiting for a free Reviewer", or nobody could take it): the
    never-stuck pass calls it on every open task, oldest first, so the first bot with room gets the oldest. Returns
    True when a bot was given the task, which is then woken."""
    row = task(conn, task_id)
    if not row or row["status"] != "open" or row.get("snooze") or row.get("owner_id"):
        return False
    visit = _part(row, "visit")
    pick = stage_pick.config(row["stage"])
    if not pick or not visit.get("pick_state"):
        return False
    choice = stage_pick.choose(conn, row, row["stage"], pick)
    if not choice.bot:
        if choice.state != visit.get("pick_state"):
            conn.execute(
                "UPDATE visits SET pick_state=?, pick_why=? WHERE id=?", (choice.state, choice.why, visit["id"])
            )
            if choice.state == stage_pick.NOBODY:
                _wake_turn(conn, _task(conn, task_id))  # the manager is told why, once for the visit
            else:
                _sync_wait(conn, task_id)  # it waits for a free bot now
        return False
    ts = _h().now()
    fields: Row = {"owner_id": choice.bot, "version": int(row.get("version") or 0) + 1, "updated_at": ts}
    if pick.owns_task:
        fields["assignee_id"] = choice.bot
        if _h().task_private(conn, row):
            add_assignment_reader(conn, _pick_assigner(conn, row), row, choice.bot)
    _write(conn, task_id, **fields)
    _picked(conn, task_id, str(visit["id"]), row["stage"], choice)
    stage_read(conn, task_id, row["stage"])
    _mark_change(conn, visit, ts, SYSTEM)
    _owned(conn, row, _task(conn, task_id), SYSTEM)
    moved = _task(conn, task_id)
    if _turn_of(conn, moved)[0] == choice.bot:
        task_wakes.add(
            conn,
            moved,
            choice.bot,
            moved["visit"],
            task_wakes.body(
                conn, moved, f"This task is yours now: {stage_pick.line(conn, row['stage'], choice)}.", to=choice.bot
            ),
            wake_key=f"{task_id}:{visit['id']}:pick:v{moved['version']}",
        )
    return True


# ----------------------------------------------------------------------------- new
def enter(
    conn: "sqlite3.Connection",
    task_id: str,
    pipeline_id: str,
    by: str,
    *,
    assignee: str | None = None,
    parent: str | None = None,
    link: str = "sub_task",
    wake: Row | None = None,
    trigger: str | None = None,
    source: str | None = None,
    start: str | None = None,
    apply_readers: Callable[[], None] | None = None,
) -> Row:
    """New. Put a task that is not on the engine yet into its pipeline's first stage, open its visit and wake the
    owner. `parent` links it to the task that filed it, on that task's open visit. `wake` (what the owner bot's run
    should know: the other work to reconcile with, an automation's run and step), `trigger` and `source` go on the
    owner's wake. `start`, a work stage of the pipeline, enters it there instead: the Finance Owner's own checks, which
    it files already taken in and done, wait only on Finance's last stage (bookkeeper.filing)."""
    H = _h()
    row = H._one(conn, "SELECT * FROM tasks WHERE id=?", (task_id,))
    if not row:
        _refuse(conn, by, "not-found", "No such task")
    if row.get("pipeline_id"):
        _refuse(conn, by, "task_changed", "The task is already in a pipeline", task_id)
    pipe = pipeline(conn, pipeline_id)
    work = main_work(stages(conn, pipeline_id)) if pipe else []
    first = next((s for s in work if s["id"] == start), None) if start else (work[0] if work else None)
    if not pipe or pipe.get("retired_at") or not first:
        _refuse(conn, by, "task_no_such_stage", "No such pipeline", task_id)
    if not is_human(by):
        # Entering further in skips the stages before it, so a bot never starts a task past a person's OK.
        for skipped in work[: work.index(first)]:
            if any(R.people_only(r) for r in R.on_stage(conn, skipped["id"])):
                _refuse(conn, by, "task_needs_person", f"{skipped['name']} needs a person's OK first", task_id)
    above: Row | None = None
    if parent:
        above = task(conn, parent)
        if not above:
            _refuse(conn, by, "not-found", "No such task to file under", task_id)
        if depth(conn, parent) >= MAX_DEPTH:
            _refuse(conn, by, "task_too_deep", f"Sub-tasks nest at most {MAX_DEPTH} deep", task_id)
    owner, unable, ruled = owner_ruled(conn, {**row, "pipeline_id": pipeline_id}, first, owner_for(first, assignee))
    if unable:
        assignee = None
    picked = _pick(conn, {**row, "pipeline_id": pipeline_id, "assignee_id": assignee}, first, owner, unable)
    if picked and picked[0].bot:
        owner = picked[0].bot
        if picked[1].owns_task:
            assignee = owner

    def require_stage_access() -> None:
        held = shut_out(conn, row, first, owner, new=True)
        if held:
            _refuse(
                conn, by, "task_not_shared", f"{held['cause']}. {held['fix']} as you create it.", task_id, said=held
            )

    # A new owner can make a company task private. Apply readers in that case before checking who can take the stage.
    # The caller rolls back the entire filing if a reader or the stage is refused.
    readers_on_entry = (
        apply_readers
        if apply_readers and owner != row.get("owner_id") and H.private_tasks_default(conn, owner)
        else None
    )
    if not readers_on_entry:
        require_stage_access()
    if assignee:
        add_assignment_reader(conn, by, row, assignee)
    ts = H.now()
    _write(
        conn,
        task_id,
        pipeline_id=pipeline_id,
        stage_id=first["id"],
        owner_id=owner,
        assignee_id=assignee,
        status="open",
        updated_at=ts,
        # Its label's letters are the pipeline's it is made in, and stay the task's wherever it moves (`refile`).
        **({} if row.get("prefix") else {"prefix": pipe.get("prefix") or None}),
    )
    entered_visit = _open_visit(conn, task_id, first["id"], "new", ts)
    if picked:
        _picked(conn, task_id, entered_visit, first, picked[0])
    if above:
        conn.execute(
            "INSERT INTO links (id, from_task_id, to_task_id, visit_id, kind, created_at) VALUES (?,?,?,?,?,?)",
            (H.new_id(), parent, task_id, _part(above, "visit").get("id"), link, ts),
        )
    _event(
        conn,
        task_id,
        by,
        "move",
        None,
        first["id"],
        unable or None,
        {"move": "new", "owner": owner, "parent": parent, **({"stage_rule": ruled["id"]} if ruled else {})},
    )
    if ruled:
        from . import stage_rules as _stage_rules

        stage_rules: Any = _stage_rules  # untyped module

        stage_rules.record(conn, task_id, ruled, unable, SYSTEM, data={"owner": owner_for(first, assignee) or ""})
    if above:
        _drop_stale(conn, str(parent))  # the parent waits on it now: its owner's queued wake for the parent goes
    _owned(conn, row, _task(conn, task_id), by)
    if readers_on_entry:
        with H.private_write(True):
            readers_on_entry()
            require_stage_access()
            if assignee:
                add_assignment_reader(conn, by, _task(conn, task_id), assignee)
    stage_read(conn, task_id, first)
    entered = _task(conn, task_id)
    lead = stage_effects.enter(conn, entered, by)
    _wake_turn(conn, entered, lead, refs=wake, trigger=trigger, source=source)
    return entered


# ----------------------------------------------------------------------------- move
def short_of_queue(work: Sequence[Row], stage: Row | None) -> Row | None:
    """Where a reopened or restored task lands instead of `stage`: the stage itself, or, when its on-enter action
    queues the PRs to merge, the work stage before it, so what that stage needs (the person's OK) is asked again on a
    new visit. Nothing that skips the stages before it lands in a stage that queues PRs."""
    from .item_sources import github as GS

    if not stage or not is_main_work(stage) or not GS.queues_prs(stage):
        return stage
    main = main_work(work)
    at = next((i for i, s in enumerate(main) if s["id"] == stage["id"]), 0)
    return main[at - 1] if at > 0 else stage


def _name_key(text: str) -> str:
    """Case- and separator-insensitive key so `development-review` or `in_progress` matches `Development Review`."""
    return re.sub(r"[\s_-]+", " ", str(text or "").lower()).strip()


def _unique_by_key(items: Sequence[Row], key: str, fields: tuple[str, ...] = ("id", "name")) -> Row | None:
    if not key:
        return None
    matches = [item for item in items if any(_name_key(str(item.get(f) or "")) == key for f in fields)]
    return matches[0] if len(matches) == 1 else None


def unique_stage_by_key(items: Sequence[Row], name: str) -> Row | None:
    """Unique case/separator-insensitive stage lookup for callers outside `task_engine` (e.g. bulk moves)."""
    return _unique_by_key(items, _name_key(name))


def move_target(conn: "sqlite3.Connection", by: str, row: Row, to: str) -> tuple[Row, str] | tuple[None, None]:
    """The stage `to` names for this task, and the kind of move it is: forward, side, back, done, closed or reopen. None
    when the task is already there."""
    order = stages(conn, row["pipeline_id"])
    work = main_work(order)
    here = row["stage"]
    ended = here["kind"] != "work"
    if to == NEXT and ended:
        to = REOPEN
    if to == NEXT:
        if here.get("side"):
            position = (here["position"], here["id"])
            target = next((s for s in work if (s["position"], s["id"]) > position), None)
            target = target or next((s for s in order if s["kind"] == "done"), None)
        else:
            target = next_stage(conn, row)
    elif to in (DONE, CLOSED):
        target = next((s for s in order if s["kind"] == to), None)
    elif to == REOPEN:
        if not ended:
            return None, None
        before = conn.execute(
            "SELECT v.stage_id FROM visits v JOIN stages s ON s.id = v.stage_id "
            "WHERE v.task_id=? AND v.left_at IS NOT NULL AND s.kind='work' AND s.retired_at IS NULL "
            "AND s.pipeline_id=? ORDER BY v.left_at DESC, v.entered_at DESC, v.rowid DESC LIMIT 1",
            (row["id"], row["pipeline_id"]),
        ).fetchone()
        target = next((s for s in order if before and s["id"] == before[0]), None) or (work[0] if work else None)
        target = short_of_queue(work, target)
    else:
        target = next((s for s in order if s["id"] == to), None)
        target = target or next((s for s in order if s["name"].lower() == str(to).strip().lower()), None)
        target = target or _unique_by_key(order, _name_key(to))
    if not target:
        named = ", ".join(str(s["name"]) for s in order)
        _refuse(conn, by, "task_no_such_stage", f"No such stage in this pipeline. It has: {named}", row["id"])
    if target["id"] == here["id"]:
        return None, None
    if ended and target["kind"] == "work":
        return target, "reopen"
    if target["kind"] == "closed":
        return target, "closed"
    if target["kind"] == "done":
        return target, "done"
    if here.get("side") or target.get("side"):
        return target, "side"
    positions = {s["id"]: i for i, s in enumerate(work)}
    return target, "forward" if positions[target["id"]] > positions[here["id"]] else "back"


def _skipped(conn: "sqlite3.Connection", row: Row, target: Row, passed: Iterable[str] = ()) -> list[R.Standing]:
    """The requirements of every work stage a forward move jumps over, each as not met; but the stages `passed`: the
    skips its Skip this stage when rules allowed this move (stage_skips.verified), only on NEXT or the engine's own."""
    work = main_work(stages(conn, row["pipeline_id"]))
    at = next(i for i, s in enumerate(work) if s["id"] == row["stage_id"])
    end = next((i for i, s in enumerate(work) if s["id"] == target["id"]), len(work))
    allowed = set(passed)
    out: list[R.Standing] = []
    for between in work[at + 1 : end]:
        if between["id"] in allowed:
            continue
        out.extend(_unvisited_requirements(conn, between))
    return out


def _unvisited_requirements(conn: "sqlite3.Connection", stage: Row) -> Iterable[R.Standing]:
    for requirement in R.on_stage(conn, stage["id"]):
        yield R.Standing(requirement, R.NOT_MET, None, f"{stage['name']} was skipped: {R.name_of(requirement)}")


def _detour_standings(conn: "sqlite3.Connection", row: Row, target: Row) -> Iterable[R.Standing]:
    """Unmet requirements from the last main visit through any work the detour would skip."""
    origin = conn.execute(
        "SELECT v.*, s.position AS _stage_pos, s.id AS _stage_id FROM visits v JOIN stages s ON s.id=v.stage_id "
        "WHERE v.task_id=? AND s.pipeline_id=? AND s.kind='work' AND s.side=0 "
        "ORDER BY v.rowid DESC LIMIT 1",
        (row["id"], row["pipeline_id"]),
    ).fetchone()
    origin_at = (origin["_stage_pos"], origin["_stage_id"]) if origin else (-1, "")
    target_at = (target["position"], target["id"]) if target["kind"] == "work" else None
    for st in main_work(stages(conn, row["pipeline_id"])):
        st_at = (st["position"], st["id"])
        if target_at is not None and st_at >= target_at:
            break
        if st_at < origin_at:
            continue
        if origin and st_at == origin_at:
            if origin["how"] != "met":
                yield from R.unmet(conn, {**row, "stage_id": st["id"], "stage": st, "visit": dict(origin)})
        else:
            yield from _unvisited_requirements(conn, st)


def _fixed_gates(standings: Iterable[R.Standing]) -> list[R.Standing]:
    return [s for s in standings if not R.can_push_past(s.requirement)]


def _said(conn: "sqlite3.Connection", viewer: str | None, row: Row, missing: Sequence[R.Standing]) -> list[str]:
    """How each missing requirement stands, said to `viewer`: a sub-task, or a task it merges after, they may not read
    is not named, as task_view does not name it (task_calls.standing_line). None is the engine (nothing hidden);
    task_calls.ON_RECORD is what is kept on record."""
    from . import task_calls

    hidden = task_calls.hidden_named(conn, row, viewer, [each.about for each in missing])
    return [task_calls.standing_line(each, hidden) for each in missing]


def _lines(missing: Sequence[R.Standing], said: Sequence[str]) -> list[str]:
    """What is missing, one line each: the requirement's name and how it stands."""
    return [
        f"{each.name}: {line}" if line and line != each.name else each.name
        for each, line in zip(missing, said, strict=True)
    ]


def _may_push_past(
    conn: "sqlite3.Connection", by: str, row: Row, why: str | None, missing: list[R.Standing], to: str | None = None
) -> None:
    """Hold a forward move to what is missing. A direct Owner or Admin can push past any gate with a reason.
    The same restrictions decide which other callers are offered a push. Refusals name no private sub-task on record.
    """
    from . import task_calls

    said = _said(conn, None if by == SYSTEM else by, row, missing)
    on_record = _said(conn, task_calls.ON_RECORD, row, missing)
    lines, kept_lines = _lines(missing, said), _lines(missing, on_record)
    version = row.get("version")
    if not missing:
        return
    fixed, person = _push_restrictions(conn, by, row, missing)
    if fixed is not None:
        _refuse(
            conn,
            by,
            "task_no_push_past",
            f"{fixed.name} can't be pushed past. Move back or close.",
            row["id"],
            missing=lines,
            row=row,
            then=("back", "ask", "snooze", "close"),
            version=version,
            kept=(f"{fixed.name} can't be pushed past. Move back or close.", kept_lines),
            to=to,
        )
    if not (why or "").strip():
        first = missing[0]
        owner_unmet = (
            row.get("owner_id")
            and by == row.get("owner_id")
            and any(
                s.requirement.get("kind") == "owner_done" and s.requirement.get("stage_id") == row["stage_id"]
                for s in missing
            )
        )
        other_missing = [
            s
            for s in missing
            if not (s.requirement.get("kind") == "owner_done" and s.requirement.get("stage_id") == row["stage_id"])
        ]
        if owner_unmet and other_missing:
            from . import task_asks

            viewer = None if by == SYSTEM else by

            def _label_for(standing: R.Standing, *, on_record: bool) -> str:
                req = standing.requirement
                if req.get("kind") == "ok":
                    rid = str(req.get("id") or "")
                    if (on_record and task_asks.bound(conn, rid)) or (
                        not on_record and task_asks.hidden_from(conn, viewer, rid)
                    ):
                        return task_asks.PRIVATE_LINE
                return standing.name

            other_names = ", ".join(_label_for(s, on_record=False) for s in other_missing)
            kept_other_names = ", ".join(_label_for(s, on_record=True) for s in other_missing)
            detail = f"Say done first (this stage also needs {other_names})"
            kept_detail = f"Say done first (this stage also needs {kept_other_names})"
        else:
            # An OK's line is its name: said twice, it told nobody that a person has it now.
            line = "It waits for a person's OK" if said[0] == first.name and first.state == R.WAITING else said[0]
            detail = f"Not met: {first.name}. {line}".strip()
            kept_detail = f"Not met: {first.name}. {on_record[0]}".strip()
        base_then = ("ask", "file", "snooze", "close") if person else ("push", "ask", "file", "snooze", "close")
        then = ("done", *base_then) if owner_unmet else base_then
        _refuse(
            conn,
            by,
            "task_not_met",
            detail,
            row["id"],
            missing=lines,
            row=row,
            then=then,
            version=version,
            kept=(kept_detail, kept_lines),
            to=to,
        )
    if person is not None:
        _refuse(
            conn,
            by,
            "task_needs_person",
            f"{person.name} needs a person",
            row["id"],
            missing=lines,
            row=row,
            then=("ask", "snooze", "close"),
            version=version,
            kept=(f"{person.name} needs a person", kept_lines),
            to=to,
        )


def _push_past(
    conn: "sqlite3.Connection", by: str, row: Row, why: str | None, missing: list[R.Standing], ts: str
) -> list[Row]:
    """Record what a forward move pushed past: one answer per requirement of this visit. Returns what was pushed past."""
    H = _h()
    pushed: list[Row] = []
    for standing in missing:
        requirement = standing.requirement
        if requirement.get("stage_id") == row["stage_id"] or requirement.get("visit_id") == row["visit"]["id"]:
            conn.execute(
                "INSERT INTO answers (id, visit_id, requirement_id, by_id, answer, notes, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (H.new_id(), row["visit"]["id"], requirement["id"], str(by), "pushed_past", why, ts),
            )
        pushed.append({"id": requirement["id"], "name": standing.name})
    return pushed


def _decide(conn: "sqlite3.Connection", by: str, row: Row, why: str | None, decided: list[R.Standing]) -> None:
    """Record a move by the bot asked to decide a page (task_requirements.asked_to_decide) as its OK of the version
    attached now, with the move's reason, as `answers.answer` keeps one."""
    if not decided:
        return
    from . import answers
    from . import task_pages as P

    for standing in decided:
        page = P.current(conn, row["visit"]["id"], standing.requirement["id"])
        version = int(page["version"]) if page else None
        answers._write(conn, row, standing.requirement["id"], by, "ok", why, version)  # pyright: ignore[reportPrivateUsage]


def _owner_done_by_move(
    conn: "sqlite3.Connection", by: str, row: Row, why: str | None, done: list[R.Standing], ts: str
) -> None:
    """Record a forward move by the task's own owner as answering the current stage's `owner_done` requirement."""
    if not done:
        return
    from . import answers

    for standing in done:
        answers._write(conn, row, standing.requirement["id"], by, answers.DONE, why or None, None, at=ts)  # pyright: ignore[reportPrivateUsage]


def _may_go_back_to(conn: "sqlite3.Connection", by: str, row: Row, target: Row) -> None:
    """Only a person moves a task back into a stage that queues its PRs (from a later stage, where a new PR may have
    been linked). Anyone else moves it back to the stage before that one, where what it needs is asked again."""
    if is_human(by):
        return
    from .item_sources import github as GS

    if not GS.queues_prs(target):
        return
    work = main_work(stages(conn, row["pipeline_id"]))
    short = short_of_queue(work, target)
    earlier = short is not None and short["id"] != target["id"]
    if earlier or row["stage"].get("side"):
        alternative = f" Move it back to {short['name']} instead." if short and earlier else ""
        _refuse(
            conn,
            by,
            "task_stage",
            f"Only a person moves a task back into {target['name']}.{alternative}",
            row["id"],
            row=row,
            then=("back", "ask"),
            version=row.get("version"),
        )


def _human_protected(row: Row, by: str | None = None) -> bool:
    """A task that waits on a person: in a person-owned stage (including Human QA), or held by a person when a bot
    that did not file it tries to close it. A bot still withdraws a General task it filed itself."""
    stage = row.get("stage") or {}
    if is_human(stage.get("owner")):
        return True
    return bool(is_human(row.get("owner_id")) and (by is None or by != row.get("requester_id")))


def kept_for_person(conn: "sqlite3.Connection", by: str, task_id: str) -> bool:
    """Whether a close cascading from what filed `task_id` leaves it open: the close is a bot's and the task waits on a
    person (`_human_protected`). A person's close takes everything under it."""
    if not is_bot(by):
        return False
    row = task(conn, task_id)
    return row is not None and _human_protected(row)


# What a bot does when the person already said so in a comment on the task (backend/comment_lend.py): never "click Close".
COMMENTED = "If they asked you to in their own comment on this task, close it as them: on_behalf_of turn."


def _may_close(conn: "sqlite3.Connection", by: str, row: Row) -> None:
    """A bot can't close a person's request it does not own (C8): a task a person asked for that no task filed. It asks
    the person why it can't be done, and they close it or reassign it. A person closes anything; a bot closes its own
    tasks (the person can reopen them), what a bot asked for and what a task filed. No bot closes a task while it waits
    on a person: in a person-owned stage or assigned to a person (unless the bot itself filed it in General)."""
    if not is_bot(by):
        return
    if _human_protected(row, by):
        _refuse(
            conn,
            by,
            "task_needs_person",
            f"This task waits on a person in {(row.get('stage') or {}).get('name')}; ask them, or snooze it. {COMMENTED}",
            row["id"],
            row=row,
            then=("ask", "snooze"),
            version=row.get("version"),
        )
    requester = row.get("requester_id")
    if not is_human(requester) or by == row.get("owner_id"):
        return
    if conn.execute("SELECT 1 FROM links WHERE to_task_id=?", (row["id"],)).fetchone():
        return
    name = _h().actor_name(conn, requester)
    _refuse(
        conn,
        by,
        "task_needs_person",
        f"{name} asked for this task, so only a person or its owner can close it. Ask {name}, in one sentence, why it can't be "
        f"done: they will close it or reassign it. {COMMENTED}",
        row["id"],
        row=row,
        then=("ask", "snooze"),
        version=row.get("version"),
    )


def _met_reason(standing: R.Standing) -> str:
    """One short line saying which requirement was met and how, avoiding redundant `Name: Name` or `... done: Done`."""
    name = standing.name.strip()
    line = standing.line.strip()
    text = name if not line or line.lower() in name.lower() else f"{name}: {line}"
    return text[:200]


def move(
    conn: "sqlite3.Connection",
    task_id: str,
    to: str,
    by: str,
    why: str | None = None,
    seen_version: int | str | None = None,
    *,
    cascade: bool = False,
    undone: str | None = None,
    undo_close: bool = False,
    engine: bool = False,
    reason_is_probe: bool = False,
) -> Row:
    """Move a task: forward, push past, back, done, close or reopen. `to` is a stage id or name, or NEXT, DONE, CLOSED
    or REOPEN. A forward move is held to what the stage needs and to room; with `why` it pushes past. Back, close and
    reopen are never held. A forward move by NEXT, or the engine's own (`engine`: advance, the never-stuck pass), passes
    over the stages its Skip this stage when rules allow, checked again here (stage_skips.verified); any other jump is
    held to the stages it jumps. Before a stage that queues PRs, a skip that no longer holds sends the task back to the
    stage it skipped (stage_skips.revalidate); a move back takes away the right to skip the stages it goes back over
    (stage_skips.revoke). `cascade` is the engine closing a task with the one that filed it. `undone` is the answer
    whose taking back makes this move (answers.undo): its history row says so, so the move is not a second decision.
    `undo_close` on a reopen is the Undo of the caller's own close a moment ago: the visit it ended comes back with what
    was attached and the OK it waited on, and nobody is woken (`_undoes_close`). A reopen without it is a new decision:
    a new visit, and its owner is told."""
    H = _h()
    row = task(conn, task_id)
    if not row:
        _refuse(conn, by, "not-found", "No such task")
    if cascade and not undo_close and (only := CLOSES_TOO.get()) is not None and task_id not in only:
        _refuse(
            conn,
            by,
            "task_changed",
            "This close would now also close a task its card did not list (one filed or reopened since): nothing "
            "changed. Ask again for a card that lists it.",
            task_id,
        )
    if cascade and H.VIA.get() == "comment":
        # A person's comment lends their rights on its own task only (backend/comment_lend.py): a change that would
        # carry them to another task (a close or a move back closing what its stage filed or what is under it, however
        # deep and however the close was named, or an Undo reopening those) is refused as a whole.
        _refuse(
            conn,
            by,
            "on_behalf_of",
            "This would change other tasks with this one (what it filed, or what is under it), and a comment lends "
            "rights on its own task only: ask the person to do it themselves.",
            task_id,
        )
    check_version(conn, by, row, seen_version, cascade)
    target, kind = move_target(conn, by, row, to)
    if row["status"] != "open" and kind in ("done", "closed"):
        row = reopen_for_write(conn, row, by)
    if not target or kind is None:
        return row
    if kind == "done" and is_bot(by) and (reason_is_probe or is_probe_text(why)):
        _refuse(conn, by, "probe_text", "Give the actual completion note. Use --dry-run to check a CLI write.", task_id)
    side = kind == "side" or (kind == "done" and bool(row["stage"].get("side")))
    undo_stage = kind in ("back", "closed") or (kind == "side" and is_main_work(row["stage"]))
    if (
        undo_stage
        and _collaborator_only(conn, by, row)
        and any(stage_effects.tasks_to_close(conn, row["visit"]["id"], by))
    ):
        _refuse(
            conn,
            by,
            "task_needs_person",
            "This move would close other tasks. Ask someone who can manage this task to move it.",
            task_id,
            row=row,
            version=row.get("version"),
        )
    from . import stage_skips
    from .item_sources import github as GS

    if kind in ("forward", "back", "side", "reopen") and not cascade and GS.queues_prs(target):
        pulled = stage_skips.revalidate(conn, row)
        if pulled is not None:
            # A skip of this cycle no longer holds (a new commit, a protected path): the stage it skipped runs first,
            # and its skip is over whichever way the task goes to it, so the next move here is not pulled again.
            stage_skips.revoke(conn, row, pulled[0], SYSTEM, pulled[1])
            return move(conn, task_id, pulled[0]["id"], SYSTEM, pulled[1])
    skips: list[Row] = (
        stage_skips.verified(conn, row, target)
        if kind in ("forward", "done") and not side and (to == NEXT or engine)
        else []
    )
    undoes_done = kind == "reopen" and undo_close and row["status"] == "done"
    restored: Row | None = None
    done_was: Row = {}
    if undoes_done:
        restored, done_was = _undoes_done(conn, row, target, by, seen_version)
    elif kind == "reopen" and undo_close:
        restored = _undoes_close(conn, row, target, by)
    # Who held it, and its snooze, before the Done its Undo takes back: they come back with the visit.
    before: Row = done_was.get("before") or {}
    held = shut_out(
        conn, row, target, str(before["owner"]) if before.get("owner") else None, by=None if restored else by
    )
    if held:
        _refuse(
            conn,
            by,
            "task_not_shared",
            told(conn, by, row, held),
            task_id,
            row=row,
            then=("ask", "snooze", "close") if is_bot(by) else ("snooze", "close"),
            version=row.get("version"),
            said={**held, "fix": fix_for(conn, by, row, held)},
        )
    ts = H.now()
    visit = row["visit"]
    from . import task_asks

    pushed: list[Row] = []
    decided: list[R.Standing] = []
    owner_done: list[R.Standing] = []
    missing: list[R.Standing] = []
    met_reasons: list[str] = []
    forward = kind in ("forward", "done") and not side
    if forward:
        missing = R.unmet(conn, row) + _skipped(conn, row, target, [s["stage"]["id"] for s in skips])
        met_reasons = [
            _met_reason(s)
            for s in R.standings(conn, row)
            if s.met
            and not s.about
            and s.line != "Pushed past"
            and not task_asks.bound(conn, str(s.requirement.get("id") or ""))
        ]
        if (
            not (why or "").strip()
            and row.get("owner_id")
            and by == row.get("owner_id")
            and missing
            and all(
                s.requirement.get("kind") == "owner_done" and s.requirement.get("stage_id") == row["stage_id"]
                for s in missing
            )
        ):
            # When the current stage's `owner_done` is the only unmet requirement and the owner moves their own task
            # forward without a push-past reason, count the move as saying this stage's work is done.
            owner_done = list(missing)
            missing = []
            met_reasons.extend(_met_reason(R.Standing(s.requirement, R.MET, line="Done")) for s in owner_done)
        if is_bot(by) and (why or "").strip():
            # The bot asked to decide a page Jev was unsure of moved it on with a reason: that is its decision, an OK
            # with its why on the requirement, not a check skipped.
            decided = [s for s in missing if R.asked_to_decide(s, by)]
            missing = [s for s in missing if not R.asked_to_decide(s, by)]
        _may_push_past(conn, by, row, why, missing, target["id"])
    leaves_detour = side and not target.get("side")
    if leaves_detour or (kind == "reopen" and not target.get("side")):
        needs_person = _needs_person_signoff(conn, by, row)
        if leaves_detour or needs_person:
            standings = list(_detour_standings(conn, row, target))
            if leaves_detour:
                missing = _fixed_gates(standings)
                _may_push_past(conn, by, row, why, missing, target["id"])
            person = next((s for s in standings if R.people_only(s.requirement)), None)
            if needs_person and person is not None:
                _refuse(
                    conn,
                    by,
                    "task_needs_person",
                    f"{person.name} needs a person's OK first",
                    task_id,
                    row=row,
                    version=row.get("version"),
                )
    if forward:
        _decide(conn, by, row, why, decided)
        _owner_done_by_move(conn, by, row, why, owner_done, ts)
    if forward or leaves_detour:
        pushed = _push_past(conn, by, row, why, missing, ts)
    elif kind == "reopen" and not restored:
        # Issue sync sends a stage without a reason. Keep its reopen pending until the sync owner confirms it.
        if to == REOPEN or H.actor_kind(by) == "integration":
            _need_why(conn, by, why, "reopen it", task_id, everyone=True)
        else:
            why = why or "Work resumed"
    elif kind in ("back", "closed"):
        _need_why(conn, by, why, "close it" if kind == "closed" else "move it back", task_id)
    give_back = list(_last_move(conn, task_id).get("closed_with") or ()) if restored else []
    if kind == "back" or (kind == "side" and row["stage"].get("side") and is_main_work(target)):
        _may_go_back_to(conn, by, row, target)
    if kind == "closed" and not cascade:
        _may_close(conn, by, row)
    # Why its sub-tasks close, kept on each: their readers may not read a private task that filed them, so it is not named.
    named = not H.task_private(conn, row) and row.get("title")
    closed_with = f"Closed with {named or 'the task that filed it'}"
    how = (
        "side"
        if side
        else {"forward": "met", "done": "met", "back": "back", "closed": "closed", "reopen": "reopened"}[kind]
    )
    if pushed:
        how = "pushed_past"
    # The visit ends before what it filed closes: a closed sub-task it depends on releases it (task_depends.release),
    # and a task with an open visit would be moved on from inside this move, opening a second visit.
    _close_visit(conn, visit, how, by, why, ts)
    mark = int(conn.execute("SELECT coalesce(max(rowid), 0) FROM history_events").fetchone()[0])
    ends_done = target["kind"] == "done" and not cascade
    outbound = (
        int(conn.execute("SELECT coalesce(max(rowid), 0) FROM outbound_actions").fetchone()[0]) if ends_done else 0
    )
    if undo_stage:
        stage_effects.undo(conn, row, by, closed_with)
    if kind == "back" or (kind == "side" and is_main_work(target)):
        stage_skips.revoke(conn, row, target, by, why or "Moved back")
    if skips:
        stage_skips.record_skips(conn, row, skips, by)
    if target["kind"] in ("done", "closed"):
        stage_skips.clear(conn, task_id, ts)  # after any skip into Done: a reopened task starts its cycle clean
    if kind == "closed":
        _close_under(conn, task_id, by, closed_with)
    cascaded = _cascades_since(conn, mark) if kind == "closed" else []  # what its Undo gives back with it
    if row.get("snooze"):
        _end_snooze(conn, row["snooze"], by, ts)  # a snooze sets a task aside in one stage: it ends with the visit
    handed = ""
    if undoes_done:
        assignee, wanted = before.get("assignee"), before.get("owner")
        owner, unable, ruled = wanted, "", None
    else:
        assignee, handed = _for_whom(conn, row, target)
        wanted = owner_for(target, assignee, row.get("owner_id"))
        owner, unable, ruled = owner_ruled(conn, row, target, wanted)
    task_wakes.drop(conn, task_id)  # what was queued was about the visit that just closed
    status = {"work": "open", "done": "done", "closed": "closed"}[target["kind"]]
    extra: Row = {}
    if "done_at" in row:
        extra["done_at"] = ts if status == "done" else None
    if "closed_at" in row:
        extra["closed_at"] = ts if status == "closed" else None
    if "closed_by_id" in row:
        extra["closed_by_id"] = str(by) if status == "closed" else None
    if assignee != row.get("assignee_id"):
        extra["assignee_id"] = assignee
    # A rule that refuses the assignee here leaves this stage with nobody: the manager picks who holds it (reassign).
    # The assignee stays the task's, for the stages after it.
    picked = None if undoes_done else _pick(conn, row, target, owner, unable)
    if picked and picked[0].bot:
        owner = picked[0].bot
        if picked[1].owns_task:
            extra["assignee_id"] = owner  # the pick becomes the task's owner, for life
    if not restored and _stage_assignment(target, owner, extra):
        add_assignment_reader(conn, _assigner(row, by), row, owner)
    _write(
        conn,
        task_id,
        stage_id=target["id"],
        owner_id=owner,
        status=status,
        version=int(row.get("version") or 0) + 1,
        updated_at=ts,
        **extra,
    )
    if handed:
        _event(conn, task_id, SYSTEM, "assignee_id", row.get("assignee_id"), assignee, handed)
    if (status == "closed") != (row.get("status") == "closed"):
        # A Health task a person closes acknowledges the signal it showed; a reopen takes that back. In this
        # transaction, so no Health scan sees the close without its acknowledgment.
        from . import health_monitor

        if status == "closed":
            health_monitor.on_task_closed(conn, task_id, by, ts)
        else:
            health_monitor.on_task_reopened(conn, task_id)
    entered_visit = _restore_visit(conn, restored) if restored else _open_visit(conn, task_id, target["id"], how, ts)
    if restored:
        stage_skips.unclear(conn, task_id, str(restored["left_at"]))  # the same visit, the same cycle
    if restored and undoes_done:
        # What the Done pushed past (or auto-answered as owner_done on that move) is asked again on Undo.
        conn.execute(
            "UPDATE answers SET undone_at=? WHERE visit_id=? AND answer IN ('pushed_past','done') AND created_at=? "
            "AND undone_at IS NULL",
            (ts, restored["id"], restored["left_at"]),
        )
        if before.get("snooze"):
            # The Done ended its snooze with the visit; one whose time has not come yet sets it aside again.
            conn.execute(
                "UPDATE snoozes SET ended_at=NULL, ended_by_id=NULL WHERE id=? AND task_id=? AND ended_at=? "
                "AND (until_at IS NULL OR until_at>?) "
                "AND NOT EXISTS (SELECT 1 FROM snoozes o WHERE o.task_id=? AND o.ended_at IS NULL)",
                (before["snooze"], task_id, restored["left_at"], ts, task_id),
            )
    if picked:
        _picked(conn, task_id, entered_visit, target, picked[0])
    if target["kind"] == "work" and not restored:
        stage_read(conn, task_id, target)
    reasons: list[str] = [stage_skips.skip_line(s)[:200] for s in skips]
    if pushed:
        push_names = [str(p["name"]) for p in pushed if not task_asks.bound(conn, str(p.get("id") or ""))]
        if push_names:
            reasons.append(("Pushed past " + ", ".join(push_names))[:200])
    reasons.extend(met_reasons)
    if not reasons and engine and row["stage"].get("by_hand") and row["stage"].get("requests_move_on"):
        reasons.append(f"{row['stage']['name']} moves a person's request on"[:200])
    reasons = reasons[:6]
    revision = _event(
        conn,
        task_id,
        by,
        "move",
        row["stage_id"],
        target["id"],
        ". ".join(part for part in (why, unable) if part) or None,
        {
            "move": how if pushed or side else kind,
            "owner": owner,
            "was_owner": row.get("owner_id"),
            **({"reasons": reasons} if reasons else {}),
            **({"pushed_past": pushed} if pushed else {}),
            **({"skipped": [s["stage"]["id"] for s in skips]} if skips else {}),
            **({"stage_rule": ruled["id"]} if ruled else {}),
            **({"undone_answer": undone} if undone else {}),
            **({("undone_done" if undoes_done else "undone_close"): entered_visit} if restored else {}),
            **({"closed_with": cascaded} if cascaded else {}),  # the Undo of a close: the same visit, nobody told
            **({"consequence": "cascade"} if cascade else {}),  # closed with what filed it: no decision of its own
            **({"before": _holder(row)} if ends_done else {}),  # what its Undo gives back (`_undoes_done`)
        },
    )
    if ruled:
        from . import stage_rules as _stage_rules

        stage_rules: Any = _stage_rules  # untyped module

        stage_rules.record(conn, task_id, ruled, unable, SYSTEM, data={"owner": wanted or ""})
    with _untriggered(bool(restored)):
        _owned(conn, row, _task(conn, task_id), by)
    moved = _task(conn, task_id)
    reached = False
    if restored:
        _sync_wait(conn, task_id)  # the visit did what it does on entering once, and its turn was told then
    elif target["kind"] == "work":
        _wake_turn(conn, moved, stage_effects.enter(conn, moved, by))
    else:
        _sync_wait(conn, task_id)  # it ended: its span closes
        if not cascade:
            reached = _ended(conn, moved, by)
    if pushed:
        _tell_manager(conn, moved, f"Pushed past {', '.join(p['name'] for p in pushed)}: {why}", "pushed_past")
    if moved["status"] != "open" or kind == "forward":
        # A task that goes after this one may be held on it in Merge: queued now, or its owner told (merge_order).
        from . import merge_order

        reached = bool(merge_order.release(conn, task_id, SYSTEM)) or reached
    if moved["status"] != "open":
        # A task that depends on this one goes on, or its owner is woken once, when it was the last open one.
        reached = bool(task_depends.release(conn, task_id, SYSTEM)) or reached
    elif row.get("stage_id") != target["id"]:
        # A task that depends on this one in a stage with `unblock_when_blocker_at` may now unblock or re-block.
        reached = bool(task_depends.on_stage(conn, task_id, row.get("stage"), target)) or reached
    # What a move causes beyond the task's own row: the events, a routine's day, stopping work on a closed task
    # (backend/task_effects.py). Last, and for every move, so nothing that moves a task can leave them out. An Undo
    # puts the task back as it was: it is recorded and counted, and no webhook or automation hears it.
    with _untriggered(bool(restored)):
        task_effects.moved(conn, row, moved, "side" if side else kind, by, why, revision)
    if ends_done:
        # The Done's receipt: the version its move answered, which its Undo must name, and whether it reached past
        # the task here (what reaches it later is read when the Undo comes: `_consumed_since`).
        reached = reached or _reached(conn, task_id, mark, outbound)
        now = H._one(conn, "SELECT version FROM tasks WHERE id=?", (task_id,)) or {}
        receipt = {"receipt": int(now.get("version") or 0), "reached": reached}
        conn.execute(
            "UPDATE history_events SET data=json_patch(coalesce(data,'{}'),?) WHERE id=?",
            (json.dumps(receipt), revision),
        )
    if give_back:
        _undo_cascade(conn, give_back, by, why or UNDID_CLOSE)
    return _task(conn, task_id)


# ----------------------------------------------------------------------------- move to another pipeline
MOVED = "moved"


def pipeline_named(conn: "sqlite3.Connection", by: str, name: str, task_id: str | None = None) -> Row:
    """The pipeline in use that `name` names: its id, its name in any case, or a unique slug/separator match
    (e.g. `development-review` for `Development Review`). Refuses `task_no_such_stage` otherwise."""
    wanted = str(name or "").strip()
    found = pipeline(conn, wanted) if wanted else None
    if not found and wanted:
        found = _h()._one(conn, "SELECT * FROM pipelines WHERE name=? COLLATE NOCASE AND retired_at IS NULL", (wanted,))
    if not found and wanted:
        active = [dict(r) for r in conn.execute("SELECT * FROM pipelines WHERE retired_at IS NULL").fetchall()]
        found = _unique_by_key(active, _name_key(wanted))
    if not found or found.get("retired_at"):
        _refuse(conn, by, "task_no_such_stage", f"No pipeline called {wanted or 'that'}", task_id)
    return found


def reopen_for_write(conn: "sqlite3.Connection", row: Row, by: str) -> Row:
    """Start a new work visit after the caller has checked its permission and the version it saw."""
    if row["status"] == "open":
        return row
    return move(conn, row["id"], REOPEN, by, "Work resumed", row["version"])


def _refile_target(conn: "sqlite3.Connection", by: str, row: Row, pipe: Row, to: str | None) -> Row:
    """Find the named stage, defaulting to the same terminal kind or the first work stage."""
    order = stages(conn, str(pipe["id"]))
    here = row["stage"]["kind"]
    wanted = str(to or "").strip().lower()
    if wanted:
        candidates = [s for s in order if s["kind"] in ("work", here)]
        found = next((s for s in candidates if s["id"].lower() == wanted), None)
        found = found or next((s for s in candidates if s["name"].lower() == wanted), None)
        found = found or _unique_by_key(candidates, _name_key(wanted))
    elif here != "work":
        found = next((s for s in order if s["kind"] == here), None)
    else:
        found = next((s for s in order if is_main_work(s)), None)
    if not found:
        _refuse(conn, by, "task_no_such_stage", f"No stage {to} in {pipe['name']}", row["id"])
    return found


def turn_running(conn: "sqlite3.Connection", task_id: str, by: str | None = None) -> str | None:
    """The bot whose turn on this task is running now (a leased or running attempt), or None. A bot's own turn is not
    in the way of its own move: `by` is left out."""
    found = conn.execute(
        "SELECT bot_id FROM attempts WHERE task_id=? AND state IN ('leased','running') "
        "AND (lease_until IS NULL OR lease_until>?) ORDER BY created_at DESC",
        (task_id, _h().now()),
    ).fetchall()
    mine = _h().actor_id(by) if by and is_bot(by) else None
    return next((str(bot) for (bot,) in found if bot != mine), None)


def where_line(conn: "sqlite3.Connection", stage_row: Row) -> str:
    """ "Backlog › On ice": a stage with its pipeline's name, as a move to another pipeline says it."""
    pipe = pipeline(conn, str(stage_row["pipeline_id"])) or {}
    return f"{pipe.get('name') or stage_row['pipeline_id']} › {stage_row['name']}"


def refile(
    conn: "sqlite3.Connection",
    task_id: str,
    to_pipeline: str,
    to: str | None,
    by: str,
    why: str | None = None,
    seen_version: int | str | None = None,
    *,
    batch: str | None = None,
    turn_check: bool = True,
    mover: bool | None = None,
) -> Row:
    """Move a task to a stage of another pipeline (docs/pipelines-v3.md, "Move to another pipeline"): the same task,
    with its number, label, history, comments, files and links. It is a re-file, not a forward move: the old stage's
    unmet requirements do not hold it, and it pushes past nothing. Entering the new stage is a normal entry: its owner
    rule, stage rules, room and wake apply. The old visit ends `moved` (its asks withdrawn), a snooze ends, and what the
    old stage did on entering is undone as a back move undoes it, except that sub-tasks stay open where they are. An
    ended task keeps its status unless the caller names a work stage and can reopen it. A bot says why.
    Another bot's running turn holds a bot's move
    (`task_turn_running`). `batch` is the bulk move it is part of, on its event."""
    from . import private_pipelines, task_calls

    H = _h()
    row = task(conn, task_id)
    if not row:
        _refuse(conn, by, "not-found", "No such task")
    check_version(conn, by, row, seen_version)
    pipe = pipeline_named(conn, by, to_pipeline, task_id)
    target = _refile_target(conn, by, row, pipe, to)
    reopening = row["status"] != "open" and target["kind"] == "work"
    if reopening:
        task_calls._may_work(conn, by, row, mover)
        target = short_of_queue(stages(conn, str(pipe["id"])), target) or target
    _need_why(conn, by, why, "move it to another pipeline", task_id)
    running = turn_running(conn, task_id, by) if turn_check and is_bot(by) else None
    if running:
        _refuse(
            conn,
            by,
            "task_turn_running",
            f"{H.actor_name(conn, 'bot:' + running)} is working on this task now. Move it after the turn, or stop it.",
            task_id,
            version=row.get("version"),
        )
    if not is_human(by) and target["kind"] == "work":
        # Landing further in skips the stages before it, so a bot never moves a task past a person's OK.
        work = main_work(stages(conn, str(pipe["id"])))
        target_at = (target["position"], target["id"])
        for skipped in work:
            if (skipped["position"], skipped["id"]) >= target_at:
                break
            if any(R.people_only(r) for r in R.on_stage(conn, skipped["id"])):
                _refuse(conn, by, "task_needs_person", f"{skipped['name']} needs a person's OK first", task_id)
    if private_pipelines.is_private(pipe) and pipe["id"] != row["pipeline_id"]:
        # Every task in a private pipeline is private and its manager reads it: entering one adds readers, which only a
        # person does (a bot never widens who reads a task).
        if not is_human(by) and by != SYSTEM:
            _refuse(
                conn, by, "task_needs_person", f"Only a person moves a task into {pipe['name']}: it is private", task_id
            )
        private_pipelines.admit(conn, task_id, pipe)  # undone with the move if the move is refused
        row = task(conn, task_id) or row
    held = shut_out(conn, row, target, by=by)
    if held:
        _refuse(
            conn,
            by,
            "task_not_shared",
            told(conn, by, row, held),
            task_id,
            row=row,
            version=row.get("version"),
            said={**held, "fix": fix_for(conn, by, row, held)},
        )
    ts = H.now()
    # The visit ends before what it filed closes, as in `move`: a closed hand-off it depends on releases it
    # (task_depends.release), and a task with an open visit would be moved on from inside this refile.
    if row.get("visit"):
        _close_visit(conn, row["visit"], MOVED, by, why, ts)
    if row["status"] == "open":
        # Why a hand-off it filed closes, kept on that task: a private task that filed it is not named (as in `move`).
        named = not H.task_private(conn, row) and row.get("title")
        stage_effects.undo(conn, row, by, f"{named or 'The task that filed it'} moved", sub_tasks=False)
    if row.get("snooze"):
        _end_snooze(conn, row["snooze"], by, ts)  # a snooze sets a task aside in one stage: it ends with the visit
    incoming = {**row, "pipeline_id": pipe["id"]}
    assignee, handed = _for_whom(conn, incoming, target)
    wanted = owner_for(target, assignee, row.get("owner_id"))
    owner, unable, ruled = owner_ruled(conn, incoming, target, wanted)
    if refused := _intake_team_block(conn, incoming, assignee):
        # A reviewer or a finished visit has its own holder, but later work still uses the saved assignee.
        assignee, handed = None, refused[1]
        incoming["assignee_id"] = None
        if target["kind"] == "work" and _assignee_owns(target):
            owner, handed = None, ""
            if not ruled:
                ruled, unable = refused
    task_wakes.drop(conn, task_id)  # what was queued was about the visit that just closed
    extra: Row = {}
    if assignee != row.get("assignee_id"):
        extra["assignee_id"] = assignee
    picked = _pick(conn, incoming, target, owner, unable)
    if picked and picked[0].bot:
        owner = picked[0].bot
        if picked[1].owns_task:
            extra["assignee_id"] = owner
    if row.get("prefix") is None:
        # The label keeps the letters of the pipeline the task was made in ('' when that one had none).
        extra["prefix"] = _part(row, "pipeline").get("prefix") or ""
    if _stage_assignment(target, owner, extra):
        add_assignment_reader(conn, _assigner(row, by), row, owner)
    if reopening:
        extra.update(status="open", done_at=None, closed_at=None, closed_by_id=None)
        if row["status"] == "closed":
            from . import health_monitor

            health_monitor.on_task_reopened(conn, task_id)
    _write(
        conn,
        task_id,
        pipeline_id=pipe["id"],
        stage_id=target["id"],
        owner_id=owner,
        version=int(row.get("version") or 0) + 1,
        updated_at=ts,
        **extra,
    )
    if handed:
        _event(conn, task_id, SYSTEM, "assignee_id", row.get("assignee_id"), assignee, handed)
    entered_visit = _open_visit(conn, task_id, target["id"], MOVED, ts)
    if picked:
        _picked(conn, task_id, entered_visit, target, picked[0])
    if target["kind"] == "work":
        stage_read(conn, task_id, target)
    # The history line reads "Steven moved it from Dev › Ideas to Backlog › On ice — why" (both stages are named).
    revision = _event(
        conn,
        task_id,
        by,
        "move",
        row["stage_id"],
        target["id"],
        ". ".join(part for part in (why, unable) if part) or None,
        {
            "move": MOVED,
            "owner": owner,
            "was_owner": row.get("owner_id"),
            "from_pipeline": row["pipeline_id"],
            "to_pipeline": pipe["id"],
            "why": why or "",
            **({"batch": batch} if batch else {}),
            **({"stage_rule": ruled["id"]} if ruled else {}),
        },
    )
    if ruled:
        from . import stage_rules as _stage_rules

        stage_rules: Any = _stage_rules  # untyped module
        stage_rules.record(conn, task_id, ruled, unable, SYSTEM, data={"owner": wanted or ""})
    _owned(conn, row, _task(conn, task_id), by)
    moved = _task(conn, task_id)
    if target["kind"] == "work":
        _wake_turn(conn, moved, stage_effects.enter(conn, moved, by))
    else:
        _sync_wait(conn, task_id)
    if moved["status"] == "open" and row.get("stage_id") != target["id"]:
        task_depends.on_stage(conn, task_id, row.get("stage"), target)
    task_effects.moved(conn, row, moved, MOVED, by, why, revision, batch=batch)
    return _task(conn, task_id)


def _owned(conn: "sqlite3.Connection", before: Row, after: Row, by: str) -> None:
    """Who has the task now comes first, before anyone is woken or anything hears of the move: what follows a new
    owner, its private default among it (task_effects.owner_moved). The move checks reader access before changing
    owners. The caller reads the task again after."""
    task_effects.owner_moved(conn, before, after, by)


def _close_under(conn: "sqlite3.Connection", task_id: str, by: str, note: str) -> None:
    """Close every open task under `task_id`, however deep: a closed task leaves no open work behind it. An ended task
    in between stays as it ended, and what is open under it closes too. One whose PR already merged stays open, with
    what is under it (stage_effects.merged_work): its work is in the code."""
    children = conn.execute(
        "SELECT t.id, t.status FROM links l JOIN tasks t ON t.id = l.to_task_id "
        "WHERE l.from_task_id=? ORDER BY l.created_at, l.id",
        (task_id,),
    ).fetchall()
    for child, status in children:
        if status == "open" and (stage_effects.merged_work(conn, child) or kept_for_person(conn, by, child)):
            continue  # its work is in the code, or it waits on a person a bot's close does not override
        if status == "open":
            move(conn, child, CLOSED, by, note, cascade=True)
        else:
            _close_under(conn, child, by, note)


def _ended(conn: "sqlite3.Connection", row: Row, by: str) -> bool:
    """A task ended. If a task filed it and that was the last one open from that visit, the filing task's owner is woken
    once with how each ended, and the filing task moves on if that was all it needed. When the turn is a person's (the
    stage's OK, held while the review ran: waiting_on.of), its owner bot is still woken: it has the review's findings
    to fold in before the person is asked (task_wakes.FILED). A filed task the woken bot may not be told of (task_wakes.told) is
    "A sub-task": that it ended, never its title. A parent nobody is woken on is logged with why. Returns whether the
    filing task moved on or was woken (what an Undo of a Done can't take back: `_undoes_done`)."""
    link = _h()._one(conn, "SELECT * FROM links WHERE to_task_id=?", (row["id"],))
    if not link:
        return False
    if not link.get("visit_id"):
        _no_parent_wake("filed_in_no_visit", link["from_task_id"], row["id"])
        return False
    above = task(conn, link["from_task_id"])
    if not above or above["status"] != "open":
        _no_parent_wake("parent_ended", link["from_task_id"], row["id"])
        return False
    if _part(above, "visit").get("id") != link["visit_id"]:
        _no_parent_wake("parent_left_stage", above["id"], row["id"])
        return False
    if stage_effects.filed_open(conn, link["visit_id"]):
        _no_parent_wake("filed_still_open", above["id"], row["id"])
        return False
    # A bot that snoozed while it waited on what it filed is woken now, not on the snooze's date (Initech, Nov 11).
    above = task_effects.filed_ended(conn, above, by)
    if advance(conn, above["id"]):
        return True
    filed = conn.execute(
        "SELECT t.id, t.title, t.status FROM links l JOIN tasks t ON t.id = l.to_task_id WHERE l.visit_id=? "
        "ORDER BY l.created_at, l.id",
        (link["visit_id"],),
    ).fetchall()
    _mark_change(conn, above["visit"], _h().now(), by)
    above = _task(conn, above["id"])
    target, _ = _turn_of(conn, above)
    if not target and _may_wake_owner(above):
        target = str(above["owner_id"])
    if not target:
        why = "snoozed" if above.get("snooze") else "no_bot_owner"
        _no_parent_wake(why, above["id"], row["id"])
    if target:
        from . import waiting_on as W

        shown = task_wakes.told(conn, above, target)
        lead = "The tasks this one filed have ended: " + "; ".join(
            f"{(title or 'A task') if shown(filed_id) else W.SUB_TASK}: {'Done' if status == 'done' else 'Closed'}"
            for filed_id, title, status in filed
        )
        task_wakes.add(
            conn,
            above,
            target,
            above["visit"],
            task_wakes.body(conn, above, lead, to=target),
            wake_key=f"{above['id']}:{above['visit']['id']}:{task_wakes.FILED}:{row['id']}",
        )
        return True
    return False


def _may_wake_owner(row: Row) -> bool:
    """Whether a filing task's owner bot may hear that what it filed ended, though nobody has a turn (a person's OK
    waits): the task is open and not snoozed (task_wakes.may_start holds those too)."""
    return row["status"] == "open" and not row.get("snooze") and is_bot(row.get("owner_id"))


def _no_parent_wake(why: str, parent_id: str, filed_id: str) -> None:
    """A filed task ended and nobody is woken on the task that filed it: the category and both ids, for the logs. A
    person-owned parent (`no_bot_owner`) is the normal case there, so it logs at DEBUG."""
    level = logging.DEBUG if why == "no_bot_owner" else logging.INFO
    LOG.log(level, "parent wake skipped: %s parent=%s filed=%s", why, parent_id, filed_id)


def tell_owner(
    conn: "sqlite3.Connection",
    task_id: str,
    text: str,
    what: str,
    *,
    wake: bool = True,
    refs: Row | None = None,
    trigger: str | None = None,
) -> str | None:
    """News from outside a task for its bot owner (a pull request's checks or reviews), once per visit and `what`: a
    wake when it is the owner's turn (`_turn_of`), the task waits on no person first, and `wake`; else a quiet note
    it reads on its next run. Its run is
    held to the turn and the run cap like every engine wake (task_wakes.may_start). A person owner is told nothing:
    the task is in their Needs you. A head's checks that passed start no run when the run would have nothing to do
    (`_checks_need_no_run`). Returns the message id, or None."""
    row = task(conn, task_id)
    if not row or row["status"] != "open" or not is_bot(row.get("owner_id")):
        return None
    owner = str(row["owner_id"])
    run = wake and _owners_turn(conn, row)
    skipped = _checks_need_no_run(conn, row, owner, refs or {}, run) if wake else None
    if skipped:
        run = False
        LOG.info(
            "skipped: %s (task %s, bot %s, head %s)",
            skipped,
            row["id"],
            _h().actor_id(owner),
            str((refs or {}).get("pr_head") or "")[:12],
        )
    return task_wakes.add(
        conn,
        row,
        owner,
        row["visit"],
        task_wakes.body(conn, row, text, to=owner) if run else text,
        wake_key=f"{row['id']}:{row['visit']['id']}:{what}",
        quiet=not run,
        refs=refs,
        trigger=trigger,
    )


def _owners_turn(conn: "sqlite3.Connection", row: Row) -> bool:
    """Whether it is the owner's turn and the task waits on no person first: a task that waits on a person is theirs
    to move, and the bot hears of it on its next run."""
    from . import waiting_on as W

    waits = W.of(conn, row)
    return not (waits and waits[0].state == W.PERSON) and _turn_of(conn, row)[0] == row["owner_id"]


def owner_wakes_now(conn: "sqlite3.Connection", row: Row) -> bool:
    """Whether news for the open task's bot owner wakes it now, as `tell_owner` would start its run."""
    if row.get("status") != "open" or not is_bot(row.get("owner_id")):
        return False
    return _owners_turn(conn, row)


# Why a head's passed checks start no run (`_checks_need_no_run`), as the log line says it.
PASSED_MOVES_ON = "checks passed and the stage moves on by itself"
CHECKS_SEEN = "head and checks unchanged since the bot's last run"


def _checks_need_no_run(conn: "sqlite3.Connection", row: Row, owner: str, refs: Row, turn: bool) -> str | None:
    """Why a head's finished checks (`refs.pr_result`, from github.flush_wakes) start no run for the owner, or None.
    Only a pass, never a failure or a cancelled run:

    - PASSED_MOVES_ON: with the checks passed the stage asks for nothing more, so it is nobody's turn and the
      never-stuck check moves the task on when the next stage has room. `turn` is already False then: this only names it.
    - CHECKS_SEEN: it is the owner's turn, but its last run on the task began after Tico had this
      result (`refs.pr_done_at`), and the pull request's head is still this one: that run already had the head and its
      checks. The result stays a note for its next run.

    Anything it cannot read starts the run."""
    if refs.get("pr_result") != "pass":
        return None
    if not turn:
        stage = _part(row, "stage")
        return PASSED_MOVES_ON if not stage.get("by_hand") and not R.unmet(conn, row) else None
    head, at = str(refs.get("pr_head") or ""), refs.get("pr_done_at")
    if not head or not isinstance(at, str):
        return None
    last = conn.execute(
        "SELECT started_at FROM attempts WHERE bot_id=? AND task_id=? AND started_at IS NOT NULL "
        "ORDER BY rowid DESC LIMIT 1",
        (_h().actor_id(owner), row["id"]),
    ).fetchone()
    if not last or str(last[0]) <= at:
        return None
    same_head = conn.execute(
        "SELECT 1 FROM task_links WHERE task_id=? AND kind='pr' AND coalesce(state,'')<>'closed' "
        "AND lower(json_extract(detail,'$.head_sha'))=lower(?) LIMIT 1",
        (row["id"], head),
    ).fetchone()
    return CHECKS_SEEN if same_head else None


def _tell_manager(conn: "sqlite3.Connection", row: Row, text: str, what: str) -> str | None:
    """One quiet note to the pipeline's manager bot, once per visit and kind of news. Nothing runs for it."""
    manager = _part(row, "pipeline").get("manager_id")
    if not is_bot(manager) or manager == row.get("owner_id"):
        return None
    return task_wakes.add(
        conn,
        row,
        manager,
        row["visit"],
        f"{row.get('title') or 'A task'}: {text}",
        wake_key=f"{row['id']}:{row['visit']['id']}:{what}",
        quiet=True,
    )


TICOS_DONE = "Nothing else holds the task now"


def stuck_ask(requirement: Row) -> bool:
    """A question on this visit taken back once nothing else holds the task: a feature's about the task's own work
    (`ends_with_task`, backend/person_asks.py)."""
    if not requirement.get("visit_id"):
        return False
    settings: object = requirement.get("settings")
    found: object = json.loads(settings) if isinstance(settings, str) and settings else settings
    if not isinstance(found, dict):
        return False
    said = cast("dict[str, object]", found)
    return bool(said.get("ends_with_task"))


def advance(conn: "sqlite3.Connection", task_id: str) -> Row | None:
    """Forward, by the engine: move the task to its next stage if everything is met, there is room, and nobody there
    is shut out of a private task (`shut_out`: it waits until it is shared). Returns the moved task, or None when it
    stays."""
    row = task(conn, task_id)
    if not row or row["status"] != "open" or row.get("snooze") or row["stage"].get("by_hand"):
        return None
    if task_depends.blocked(conn, task_id):
        return None  # a task it depends on is still open: it goes on when that ends (task_depends.release)
    target = next_stage(conn, row)
    unmet = R.unmet(conn, row)
    if target and unmet and all(stuck_ask(s.requirement) for s in unmet):
        # Only a question about the task's own work is left: what it asked about is over (the bot finished, the
        # release came), so it is taken back and the task moves on.
        hub = _h()
        for standing in unmet:
            conn.execute("UPDATE requirements SET withdrawn_at=? WHERE id=?", (hub.now(), standing.requirement["id"]))
            _event(conn, task_id, hub.TICO_ACTOR, "requirement_withdrawn", standing.requirement["id"], None, TICOS_DONE)
        unmet = []
    if not target or unmet or not has_room(conn, target, task_row=row) or shut_out(conn, row, target):
        return None
    from . import stage_skips

    if stage_skips.holds(conn, row):
        return None  # the decision model's answer on skipping the next stage comes first, for WAIT_S at most
    H = _h()
    try:
        return move(conn, task_id, target["id"], SYSTEM, seen_version=row.get("version"), engine=True)
    except H.Refused as refused:
        # Everything read as met and there was room, yet the move was refused: say why in the server log, or a task
        # that never moves on leaves no trace (Nov 12: tasks sat in Build for hours with "Moving to Review 1").
        log_refused_move(task_id, str(target["id"]), refused)
        raise


def log_refused_move(task_id: str, to: str, refused: Exception) -> None:
    """The server log line for an automatic move the engine refused: its category (the refusal's rule), the task and
    the stage it was going to, and the refusal's words with anything like a secret taken out, cut to 300 characters."""
    from . import run_diagnostics

    diagnostics: Any = run_diagnostics  # untyped module
    rule = str(getattr(refused, "rule", type(refused).__name__))
    detail = str(diagnostics.scrub(getattr(refused, "detail", "") or str(refused)))[:300]
    LOG.warning("automatic move refused: category=%s task=%s to=%s detail=%s", rule, task_id, to, detail)


def own_snooze(row: Row) -> bool:
    """The task's snooze is one its owner bot set on its own task: how it waits for something (its PR's checks). A
    snooze marked filed (an idea a bot parked for a person's go-ahead, from before ideas were checked by hand) is not:
    it waits for a person, so nothing automatic ends it."""
    snooze: Row = row.get("snooze") or {}
    owner = row.get("owner_id")
    if snooze.get("wait_thread_id") or snooze.get("filed"):
        return False
    return bool(snooze) and snooze.get("by_id") == owner and is_bot(owner)


def ready_but_snoozed(conn: "sqlite3.Connection", row: Row) -> bool:
    """Whether the task, its snooze aside, has everything met and is ready for the next stage
    (`waiting_on.all_met`): "Moving to Review 1"."""
    from . import waiting_on as W

    if row.get("status") != "open" or row["stage"].get("by_hand"):
        return False
    return W.all_met(W.of(conn, {**row, "snooze": None}))


def move_on_past_own_snooze(conn: "sqlite3.Connection", task_id: str, why: str, hops: int = 20) -> bool:
    """A snooze the owner bot set on its own task, now that everything the stage asks is met and the next stage has
    room: the snooze was how the bot waited for that (its checks), so it ends, as SYSTEM, and the task moves on (and
    through stages that need nothing, up to `hops`). Nothing changes when the move is refused or there is no room: the
    snooze stays and the refusal is in the server log. True when it moved. *Nov 12: Tico Team's Build tasks sat for
    hours, snoozed "until checks pass", with their checks passed and Review 1 unlimited.*"""
    row = task(conn, task_id)
    if not row or not own_snooze(row) or not ready_but_snoozed(conn, row):
        return False
    target = next_stage(conn, row)
    if not target or not has_room(conn, target, task_row=row) or shut_out(conn, row, target):
        return False
    H = _h()
    from . import stage_skips

    # Owed outside the savepoint: a task held for its skip verdict rolls back the unsnooze, never the verdict it waits on.
    stage_skips.owe(conn, row)
    conn.execute("SAVEPOINT move_on_past_own_snooze")
    try:
        unsnooze(conn, task_id, SYSTEM, why, consequence="moved_on")  # the move wakes the next stage's owner
        moved = advance(conn, task_id) is not None
    except H.Refused:  # logged by `advance`
        moved = False
    if not moved:
        conn.execute("ROLLBACK TO move_on_past_own_snooze")  # the snooze stays as it was
    conn.execute("RELEASE move_on_past_own_snooze")
    if not moved:
        return False
    for _ in range(hops):  # stages that need nothing are passed in the same step, as the never-stuck check does
        conn.execute("SAVEPOINT move_on_hop")
        try:
            hopped = advance(conn, task_id) is not None
        except H.Refused:
            conn.execute("ROLLBACK TO move_on_hop")
            hopped = False
        conn.execute("RELEASE move_on_hop")
        if not hopped:
            break
    return True


# Whether a task filed this one.
FILED_SQL = "SELECT 1 FROM links WHERE to_task_id=?"


def not_held_by_hand(conn: "sqlite3.Connection", row: Row) -> bool:
    """A person's request (one a person asked for that no task filed, as C8 reads it) on its first visit, in a by-hand
    stage whose "a person's request moves on" setting is on (`requests_move_on`: Product's Ideas): the person already
    picked it, so it is not held there. It moves on by itself when the next stage has room, oldest first
    (never_stuck). With the setting off (Growth's Ideas, Monitoring's Watching) every task there waits until someone
    moves it. One moved back into the stage, or snoozed there, is held like any other."""
    stage_row: Row = row.get("stage") or {}
    visit: Row = row.get("visit") or {}
    if not stage_row.get("by_hand") or not stage_row.get("requests_move_on"):
        return False
    if visit.get("entered_how") != "new" or row.get("snooze"):
        return False
    if not is_human(row.get("requester_id")):
        return False
    from . import read_cache

    return not read_cache.one(conn, FILED_SQL, (row["id"],))  # primed for many tasks by waiting_on.prime


def fill_open_slots(conn: "sqlite3.Connection", stage_ids: Sequence[str] | None = None) -> list[str]:
    """Move every task that is ready and has room, oldest first. Run when a pipeline's settings change a limit. The
    never-stuck check does the same for every task on each pass, so a freed slot is filled within a minute. Returns
    the ids of the tasks it moved."""
    sql = (
        "SELECT t.id FROM tasks t JOIN visits v ON v.task_id = t.id AND v.left_at IS NULL "
        "JOIN stages s ON s.id = t.stage_id "
        "WHERE t.pipeline_id IS NOT NULL AND t.status='open' AND s.kind='work' AND s.by_hand=0 "
        "AND NOT EXISTS (SELECT 1 FROM snoozes z WHERE z.task_id = t.id AND z.ended_at IS NULL) "
        f"AND NOT {task_depends.BLOCKED % 't'}"
    )
    args: tuple[str, ...] = ()
    if stage_ids:
        sql += " AND t.stage_id IN (" + ",".join("?" * len(stage_ids)) + ")"
        args = tuple(stage_ids)
    moved: list[str] = []
    for (task_id,) in conn.execute(sql + " ORDER BY v.entered_at, v.id", args).fetchall():
        if advance(conn, task_id):
            moved.append(task_id)
    return moved


# ----------------------------------------------------------------------------- reassign
def _may_name(conn: "sqlite3.Connection", by: str, actor: str | None, task_id: str) -> None:
    """Refuse naming someone who cannot act: a person who left, was removed or cannot sign in, a bot that does not
    exist, or anything that is not a person or a bot. Nobody (None) is not refused here."""
    if actor is None:
        return
    if is_human(actor):
        if not R.active_person(conn, actor):
            _refuse(conn, by, "task_requirement", "That person has left or is not here. Ask someone who is.", task_id)
        return
    if is_bot(actor):
        if not _h().bot(conn, actor):
            _refuse(conn, by, "task_requirement", "There is no such bot here", task_id)
        return
    _refuse(conn, by, "task_requirement", "Name a person or a bot", task_id)


def _sets_assignee(conn: "sqlite3.Connection", row: Row) -> bool:
    """Whether a reassign in an assignee-held stage names the task's assignee: in its pipeline's first work stage
    (Product's Spec: who the feature owner is), or while it has none."""
    if not row.get("assignee_id"):
        return True
    first = next((s for s in stages(conn, str(row.get("pipeline_id") or "")) if is_main_work(s)), None)
    here: Row = row.get("stage") or {}
    return first is not None and first["id"] == here.get("id")


def replaces_rejected_assignee(conn: "sqlite3.Connection", row: Row, owner: str | None) -> bool:
    """An eligible bot can take the saved assignment in an assignee-held stage, even when it already holds the stage."""
    assignee = row.get("assignee_id")
    if row.get("status") != "open" or not assignee or owner == assignee or not is_bot(owner):
        return False
    here: Row = row.get("stage") or stage(conn, str(row["stage_id"])) or {}
    return (
        here.get("owner") == "assignee"
        and bool(_intake_team_block(conn, row, assignee))
        and not _intake_team_block(conn, row, owner)
    )


def reassign(
    conn: "sqlite3.Connection",
    task_id: str,
    owner: str | None,
    by: str,
    why: str | None = None,
    seen_version: int | str | None = None,
    *,
    set_anyway: bool = False,
    assignee_from: str | None = None,
    mover: bool | None = None,
) -> Row:
    """Change who owns the task for this visit. Same writer, so it is logged and raises the version. It resets the
    tries, drops the old owner's queued wakes for the task (a bot that still has a turn, named on an OK, keeps its
    own) and wakes the new owner when the turn is theirs. In a stage owned by "the task's assignee", a reassignment
    changes the assignee in the first work stage, fills a missing assignee, or replaces an assignee rejected at intake
    with an eligible bot. Other handoffs there last for the visit. `assignee_from`: an assignee that is this one changes
    with the owner in any stage (an archived bot hands over all its work, backend/task_handover.py)."""
    H = _h()
    row = task(conn, task_id)
    if not row:
        _refuse(conn, by, "not-found", "No such task")
    check_version(conn, by, row, seen_version)
    row = reopen_for_write(conn, row, by)
    from . import paid_renders

    held_by = paid_renders.holder(conn, task_id)  # who its paid shots wait on, compared once the change is marked
    owner = owner or None
    repairs_assignee = replaces_rejected_assignee(conn, row, owner)
    if owner == row.get("owner_id") and not repairs_assignee:
        return row
    _may_name(conn, by, owner, task_id)
    overturned = _owner_rule(conn, row, owner, by, set_anyway)
    ts = H.now()
    fields: Row = {"owner_id": owner, "version": int(row.get("version") or 0) + 1, "updated_at": ts}
    pick = stage_pick.config(row["stage"])
    if (
        repairs_assignee
        or (pick and pick.owns_task)
        or (row["stage"].get("owner") == "assignee" and _sets_assignee(conn, row))
    ):
        fields["assignee_id"] = owner
    elif assignee_from and row.get("assignee_id") == assignee_from:
        fields["assignee_id"] = owner
    if owner and is_bot(owner) and H.task_private(conn, row):
        H.refuse_shared_assistant(conn, by, owner, task=task_id)
        shared = add_assignment_reader(conn, by, row, owner, mover)
        if not shared and not names(row["stage"], owner) and (held := not_shared(conn, row, owner)):
            _refuse(conn, by, "task_not_shared", told(conn, by, row, held), task_id)
    _write(conn, task_id, **fields)
    if pick:
        # Whoever has it now holds this stage: a task back here goes to them, and it no longer waits for a pick.
        conn.execute(
            "UPDATE visits SET holder_id=?, pick_state=NULL, pick_why=NULL WHERE id=?", (owner, row["visit"]["id"])
        )
    _mark_change(conn, row["visit"], ts, by)  # the old owner's wakes go with its turn
    paid_renders.holder_moved(conn, task_id, held_by)  # the whole reassignment, its change marked too
    said = ". ".join(p for p in (why, f"Overturned rule {overturned['name']}" if overturned else "") if p) or why
    data: Row = {"stage": row["stage_id"], **({"overturned_rule": overturned["id"]} if overturned else {})}
    revision = _event(conn, task_id, by, "reassign", row.get("owner_id"), owner, said, data)
    if "assignee_id" in fields and fields["assignee_id"] != row.get("assignee_id"):
        _event(conn, task_id, by, "assignee_id", row.get("assignee_id"), fields["assignee_id"])
    if overturned:
        H.event(conn, by, "stage_rule.overturned", task_id, {"rule": overturned["id"], "owner": owner})
    moved = _task(conn, task_id)
    # What follows the owner: its private default, sessions, worktree, followers, place in the new owner's queue
    # (backend/task_effects.py). Before the wake, so a task that just became private wakes only who may read it.
    task_effects.reassigned(conn, row, moved, by, why, revision)
    moved = _task(conn, task_id)
    if is_bot(owner) and _turn_of(conn, moved)[0] == owner:
        task_wakes.add(
            conn,
            moved,
            owner,
            moved["visit"],
            task_wakes.body(conn, moved, "This task is yours now." + (f" {why}" if why else ""), to=owner),
            wake_key=f"{task_id}:{moved['visit']['id']}:owner:v{moved['version']}",
        )
    return moved


def hand_assignee(conn: "sqlite3.Connection", task_id: str, was: str, to: str, by: str, why: str) -> Row | None:
    """Make `to` who the task is for in place of `was`, leaving this stage's owner as it is (an archived bot's task in
    a stage someone else holds, backend/task_handover.py). Logged with `why` and raises the version; nobody is woken: the
    stages it holds come later. None when the task is not open or not for `was`."""
    row = task(conn, task_id)
    if not row or row["status"] != "open" or row.get("assignee_id") != was:
        return None
    add_assignment_reader(conn, by, row, to)
    _write(conn, task_id, assignee_id=to, version=int(row.get("version") or 0) + 1, updated_at=_h().now())
    _event(conn, task_id, by, "assignee_id", was, to, why)
    return _task(conn, task_id)


PROGRESS_SQL = (
    "SELECT v.task_id, "
    "(SELECT COUNT(*) FROM answers a WHERE a.visit_id = v.id), "
    "(SELECT COUNT(*) FROM answers a WHERE a.visit_id = v.id AND a.undone_at IS NOT NULL), "
    "(SELECT COUNT(*) FROM requirements r WHERE r.visit_id = v.id), "
    "(SELECT COUNT(*) FROM requirements r WHERE r.visit_id = v.id AND r.withdrawn_at IS NOT NULL), "
    "(SELECT COUNT(*) FROM links l WHERE l.visit_id = v.id), "
    "(SELECT COUNT(*) FROM links l LEFT JOIN tasks c ON c.id = l.to_task_id "
    " WHERE l.visit_id = v.id AND COALESCE(c.status, 'closed') <> 'open') "
    "FROM visits v WHERE v.id=?"
)


def progress_mark(conn: "sqlite3.Connection", visit_id: str, standings: Sequence[R.Standing] | None = None) -> str:
    """What the never-stuck check compares to tell a task that changed from one that did not: the answers, added
    requirements and filed tasks of this visit, and where each requirement stands (so a PR that opened or a check that
    finished is a change). A comment is not a change (a person's that wakes the owner bot marks one itself:
    `person_spoke`). Nor is a snooze or its end. Nor is the task's version: it says the row changed since someone
    looked, and a field edit (a new title, a label) raises it. A move and a reassign mark a change themselves. `standings` saves reading them again when the caller has them."""
    from . import read_cache

    found = cast("Any", read_cache).one(conn, PROGRESS_SQL, (visit_id,))  # a pass reads them for many (never_stuck)
    if not found:
        return ""
    if standings is None:
        row = task(conn, found[0])
        standings = R.standings(conn, row) if row and _part(row, "visit").get("id") == visit_id else ()
    stand = ",".join(f"{s.requirement['id']}={s.state}:{s.on or ''}" for s in standings)
    return ".".join(str(part or 0) for part in found[1:]) + "." + hashlib.sha256(stand.encode()).hexdigest()[:12]


def _mark_change(conn: "sqlite3.Connection", visit: Row, ts: str, by: str) -> None:
    """The task changed: the visit keeps when (a lost wake is written again once per change, never_stuck._recover) and
    the progress mark that includes it. Call it after the change is written. Wakes still queued for a bot that has no
    turn now are canceled (`_drop_stale`)."""
    mark = progress_mark(conn, visit["id"])
    conn.execute("UPDATE visits SET last_change_at=?, progress_mark=? WHERE id=?", (ts, mark, visit["id"]))
    _drop_stale(conn, visit["task_id"])


def changed(conn: "sqlite3.Connection", task_id: str, by: str) -> None:
    """Something a task waits on changed outside a move: an answer came, or was taken back. The change is marked.
    Whoever calls this also wakes the bot it hands the turn to."""
    row = task(conn, task_id)
    if row and row["status"] == "open":
        _mark_change(conn, row["visit"], _h().now(), by)
        from . import waiting_on

        waiting_on.tell_asked(conn, row["visit"])


def person_spoke(conn: "sqlite3.Connection", task_id: str, by: str) -> None:
    """A person wrote to the task's owner bot while the owner has it (a comment that wakes the bot): a change is marked,
    as when an answer comes, so a wake of it that is lost is written again once (never_stuck._recover). A person's own
    words or their token count; the Assistant or Agent Ops acting for them do not (`hubdb.VIA`)."""
    H = _h()
    if not is_human(by) or H.VIA.get():
        return
    row = task(conn, task_id)
    if not row or row["status"] != "open" or row.get("snooze") or not row.get("visit"):
        return
    _mark_change(conn, row["visit"], H.now(), by)


def try_again(conn: "sqlite3.Connection", task_id: str, by: str, why: str | None = None) -> Row:
    """Wake whoever has the turn once more, as a change. A person or Agent Ops acting for them can try again."""
    H = _h()
    row = task(conn, task_id)
    if not row:
        _refuse(conn, by, "not-found", "No such task")
    if not is_human(by):
        _refuse(
            conn,
            by,
            "task_needs_person",
            "Try again needs a person. You can reassign it, ask a person, snooze it or close it.",
            task_id,
        )
    if H.VIA.get() not in (None, "", "botops"):
        _refuse(
            conn,
            by,
            "task_needs_person",
            "Try again needs a person or Agent Ops acting for them.",
            task_id,
        )
    if row["status"] != "open":
        _refuse(conn, by, "task_ended", f"The task is {row['stage']['name']}. Reopen it first.", task_id)
    ts = H.now()
    visit = row["visit"]
    _mark_change(conn, visit, ts, by)
    _event(conn, task_id, by, "try_again", None, "owner", why)
    out = _task(conn, task_id)
    target, _ = _turn_of(conn, out)
    if target:
        lead = "Try this task again." + (f" {why}" if why else "")
        task_wakes.add(
            conn,
            out,
            target,
            out["visit"],
            task_wakes.body(conn, out, lead, to=target),
            wake_key=f"{task_id}:{visit['id']}:again:{ts}",
        )
    return out


# ----------------------------------------------------------------------------- snooze
def _end_snooze(conn: "sqlite3.Connection", snoozed: Row, by: str, ts: str) -> None:
    conn.execute(
        "UPDATE snoozes SET ended_at=?, ended_by_id=? WHERE id=? AND ended_at IS NULL", (ts, str(by), snoozed["id"])
    )


def on_delete(conn: "sqlite3.Connection", task_ids: Sequence[str], by: str) -> int:
    """The delete path (`task_delete.delete_tasks`), before the rows go: a deleted task keeps no place in a pipeline.
    Its snooze, its visits with their answers and the asks added to them are removed (a visit with source actions
    stays, ended: below), its queued wakes are canceled and its open wait span is closed. The links to and from it stay: the task that filed it
    reads a deleted task as closed, and a restore (`restore`) starts it on a new visit. Returns how many visits went.

    What an open task's stage did on a source is taken back first, as a close takes it back (`source_actions.undo_stage`:
    a queued PR leaves the merge queue). A visit that owed a source anything stays, ended, with its actions: the `undo`
    outlives the task (`source_actions.due` reads the task through its visit), and so does one owed later by a call that
    was out during the delete (`source_actions._record`)."""
    from . import source_actions

    ids = [str(task_id) for task_id in task_ids if task_id]
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    ts = _h().now()
    for task_id in ids:
        found = task(conn, task_id)
        if found and found["status"] == "open" and found.get("visit"):
            source_actions.undo_stage(conn, found)
    every = f"SELECT id FROM visits WHERE task_id IN ({marks})"
    acted = "EXISTS (SELECT 1 FROM effects e WHERE e.visit_id = visits.id)"
    for task_id in ids:
        task_wakes.drop(conn, task_id)
    conn.execute(
        f"UPDATE visits SET left_at=?, how='closed', by_id=?, why='Deleted' "
        f"WHERE left_at IS NULL AND task_id IN ({marks}) AND {acted}",
        (ts, str(by), *ids),
    )
    # each person's snooze or pin of an ask on its visits (backend/inbox_marks.py: `ask:<visit>:<requirement>`)
    conn.execute(
        "DELETE FROM inbox_marks WHERE item_ref LIKE 'ask:%' AND "
        f"substr(item_ref, 5, instr(substr(item_ref, 5), ':') - 1) IN ({every})",
        ids,
    )
    conn.execute(f"DELETE FROM answers WHERE visit_id IN ({every})", ids)
    conn.execute(f"DELETE FROM requirement_pages WHERE visit_id IN ({every})", ids)  # the pages pinned on its visits
    conn.execute(f"DELETE FROM requirements WHERE visit_id IN ({every})", ids)
    conn.execute(f"DELETE FROM snoozes WHERE task_id IN ({marks})", ids)
    conn.execute(f"UPDATE task_wait_spans SET closed_at=? WHERE closed_at IS NULL AND task_id IN ({marks})", (ts, *ids))
    conn.execute(f"DELETE FROM related_inputs WHERE task_id IN ({marks})", ids)  # Jev's related bots are for this visit
    conn.execute(f"DELETE FROM task_verdicts WHERE task_id IN ({marks})", ids)  # and the decision model's verdicts
    conn.execute(f"DELETE FROM task_verdict_wakes WHERE task_id IN ({marks})", ids)
    conn.execute(f"DELETE FROM stage_skips WHERE task_id IN ({marks})", ids)  # and its skips: a restore starts clean
    conn.execute(f"DELETE FROM approval_asks WHERE task_id IN ({marks})", ids)  # and its Human approval comments' rows
    conn.execute(f"DELETE FROM approval_replies WHERE task_id IN ({marks})", ids)
    return conn.execute(f"DELETE FROM visits WHERE task_id IN ({marks}) AND NOT {acted}", ids).rowcount


def restore(conn: "sqlite3.Connection", task_id: str, by: str, was: Row) -> Row:
    """Place a task that came back from the trash (`task_delete.restore_tasks`): its row is open and in no stage.
    `was` is what the trash kept of where it stood: `status`, `pipeline_id`, `stage_id`, `owner_id`, `assignee_id`,
    `done_at`, `closed_at`, `closed_by_id`.

    An open task starts a new visit in the stage it was in while that stage is still in the pipeline, has room and
    may take it (`shut_out`: its owner, and whoever it asks, can read a private task), else in the first stage, as a
    new task would; owned as the stage says. What follows the owner comes first, then the stage's on-enter, then the
    owner's wake. When neither stage may take a private task the restore is refused (`task_not_shared`, its cause and
    fix): nobody is made a reader or an owner of it. A done or closed one goes back as it ended: same owner, same
    times, nobody woken. A pipeline that is gone or retired gives General. What it was asked before is not asked
    again."""
    H = _h()
    row = H._one(conn, "SELECT * FROM tasks WHERE id=?", (task_id,))
    if not row:
        _refuse(conn, by, "not-found", "No such task")
    if row.get("pipeline_id"):
        _refuse(conn, by, "task_changed", "The task is already in a pipeline", task_id)
    pipe = pipeline(conn, str(was.get("pipeline_id") or "")) if was.get("pipeline_id") else None
    if not pipe or pipe.get("retired_at"):
        pipe = pipeline(conn, H.GENERAL_PIPELINE)
    if pipe and pipe.get("private"):
        # Back into a private pipeline: private, with its readers, before a stage is judged (backend/private_pipelines.py).
        from . import private_pipelines

        private_pipelines.admit(conn, task_id, pipe)
        row = H._one(conn, "SELECT * FROM tasks WHERE id=?", (task_id,))
    order = stages(conn, pipe["id"]) if pipe else []
    work = [s for s in order if s["kind"] == "work"]
    status = str(was.get("status") or "open")
    assignee = was.get("assignee_id") or was.get("owner_id")
    if status == "open":
        # Judged with the owner it had: the restored row holds none yet, and its own owner coming back is no new reader.
        placed = {**row, "owner_id": was.get("owner_id"), "assignee_id": assignee}
        target = _restore_stage(conn, by, placed, work, was.get("stage_id"))
    else:
        target = next((s for s in order if s["kind"] == status), None)
    if not pipe or not target:
        _refuse(conn, by, "task_no_such_stage", "No pipeline to restore the task into", task_id)
    ts = H.now()
    fields: Row = {
        "pipeline_id": pipe["id"],
        "stage_id": target["id"],
        "status": status,
        "assignee_id": assignee,
        "updated_at": ts,
    }
    picked = None
    if status == "open":
        fields["owner_id"] = owner_for(target, assignee)
        # A stage that picks from several picks for a restored task as for any task that enters it.
        picked = _pick(
            conn, {**row, "pipeline_id": pipe["id"], "assignee_id": assignee}, target, fields["owner_id"], ""
        )
        if picked and picked[0].bot:
            fields["owner_id"] = picked[0].bot
            if picked[1].owns_task:
                fields["assignee_id"] = picked[0].bot
    else:
        fields["owner_id"] = was.get("owner_id")
        fields["done_at"] = was.get("done_at") if status == "done" else None
        fields["closed_at"] = was.get("closed_at") if status == "closed" else None
        fields["closed_by_id"] = was.get("closed_by_id") if status == "closed" else None
    _write(conn, task_id, **fields)
    how = {"open": "new", "done": "met", "closed": "closed"}[status]
    restored_visit = _open_visit(conn, task_id, target["id"], how, ts)
    if picked:
        _picked(conn, task_id, restored_visit, target, picked[0])
    if status == "open":
        stage_read(conn, task_id, target)
    _event(conn, task_id, by, "move", None, target["id"], "Restored", {"move": "restored", "owner": fields["owner_id"]})
    if status == "open":
        _owned(conn, {**row, "owner_id": was.get("owner_id")}, _task(conn, task_id), by)
        stage_effects.enter(conn, _task(conn, task_id), by)
        _wake_turn(conn, _task(conn, task_id), "This task was restored.")
    return _task(conn, task_id)


def _restore_stage(conn: "sqlite3.Connection", by: str, row: Row, work: Sequence[Row], was: object) -> Row | None:
    """Where an open task comes back (`restore`): the work stage it was in, while it is still in the pipeline, has
    room and may take it, else the first one if that may. Refused when a private task may go into neither."""
    first = next((s for s in work if is_main_work(s)), None)
    saved = short_of_queue(work, next((s for s in work if s["id"] == was), None))
    held: Row | None = None
    for stage in (saved, first):
        if not stage or (stage is saved and stage is not first and not has_room(conn, stage)):
            continue
        out = shut_out(conn, row, stage, owner_for(stage, row.get("assignee_id")), by=None)
        if not out:
            return stage
        held = held or out
    if held and first:
        said = {**held, "fix": f"Restore it once {first['name']} is owned by someone who can read it"}
        _refuse(conn, by, "task_not_shared", f"{said['cause']}. {said['fix']}.", row["id"], said=said)
    return first


def customer_wait_anchor(
    conn: "sqlite3.Connection", thread: Row, sender: str, seq: int | None, provider_reply_id: str | None
) -> Row | None:
    """Find the id and global sequence of the saved outbound receipt that can anchor this wait."""
    from .store import Problem

    H = _h()
    connection = thread.get("connection_id")
    if not connection or thread.get("parent_id") or thread.get("deleted_at"):
        raise Problem("task_customer_wait_thread", "Choose a root outside thread on a customer connection", 422)
    if not sender.startswith("ext:") or sender not in (thread.get("participants") or []):
        raise Problem("task_customer_wait_sender", "Choose an outside participant of that thread", 422)
    key = "source_message_id" if provider_reply_id else "seq"
    return H._one(
        conn,
        f"SELECT id, seq FROM messages WHERE {key}=? AND connection_id=? AND conversation_id=? "
        "AND direction='outbound' AND deleted_at IS NULL AND seq>0",
        (provider_reply_id or seq, connection, thread["id"]),
    )


# Gmail time accounts for delayed intake. Use local sequence when the timestamps match or one is missing.
_CUSTOMER_REPLY_IS_LATER = (
    "coalesce(nullif(json_extract(reply.refs,'$.provider_timestamp_ms'), "
    "json_extract(anchor.refs,'$.provider_timestamp_ms')) > "
    "json_extract(anchor.refs,'$.provider_timestamp_ms'), reply.seq > {anchor_seq})"
)


def _customer_already_replied(conn: "sqlite3.Connection", thread_id: str, sender: str, after: int) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM conversations c JOIN messages reply ON reply.conversation_id=c.id "
            "LEFT JOIN messages anchor ON anchor.seq=? "
            "WHERE c.id=? AND c.parent_id IS NULL AND c.deleted_at IS NULL AND c.connection_id<>'' "
            "AND reply.sender_id=? AND reply.direction='inbound' "
            "AND reply.connection_id=c.connection_id AND reply.deleted_at IS NULL AND "
            + _CUSTOMER_REPLY_IS_LATER.format(anchor_seq="?")
            + " LIMIT 1",
            (after, thread_id, sender, after),
        ).fetchone()
        is not None
    )


def customer_replied(conn: "sqlite3.Connection", reply: Row, thread: Row) -> None:
    """Authenticated intake passes its saved message and thread before committing."""
    connection = reply.get("connection_id")
    sender = str(reply.get("sender_id") or "")
    if (
        reply.get("direction") != "inbound"
        or not connection
        or not sender.startswith("ext:")
        or not reply.get("seq")
        or reply.get("deleted_at")
        or thread.get("parent_id")
        or thread.get("deleted_at")
        or connection != thread.get("connection_id")
        or reply.get("conversation_id") != thread["id"]
    ):
        return
    waiting = conn.execute(
        "SELECT s.task_id, s.id FROM snoozes s LEFT JOIN messages anchor ON anchor.seq=s.wait_after_seq "
        "LEFT JOIN messages reply ON reply.seq=? WHERE s.wait_thread_id=? AND s.ended_at IS NULL "
        "AND s.wait_sender=? AND " + _CUSTOMER_REPLY_IS_LATER.format(anchor_seq="s.wait_after_seq"),
        (reply["seq"], thread["id"], sender),
    ).fetchall()
    for task_id, snooze_id in waiting:
        _resume_customer_wait(conn, task_id, snooze_id)


def customer_receipt_timestamped(conn: "sqlite3.Connection", thread_id: str, seq: int) -> None:
    """A newly saved provider timestamp can put an already saved reply after this receipt."""
    waiting = conn.execute(
        "SELECT task_id, id, wait_sender FROM snoozes WHERE wait_thread_id=? AND ended_at IS NULL AND wait_after_seq=?",
        (thread_id, seq),
    ).fetchall()
    for task_id, snooze_id, sender in waiting:
        if _customer_already_replied(conn, thread_id, sender, seq):
            _resume_customer_wait(conn, task_id, snooze_id)


def _resume_customer_wait(conn: "sqlite3.Connection", task_id: str, snooze_id: str) -> None:
    row = task(conn, task_id)
    if row and row["status"] == "open" and _part(row, "snooze").get("id") == snooze_id:
        _resume_snooze(conn, row, SYSTEM, "A customer replied", "customer_reply")


def snooze(
    conn: "sqlite3.Connection",
    task_id: str,
    by: str,
    why: str | None = None,
    until: str | None = None,
    seen_version: int | str | None = None,
    *,
    customer_wait: tuple[str, str, int] | None = None,
) -> Row:
    """Set a task aside until a date, or (a person's) with no end. A bot gives a reason. While snoozed nothing wakes for
    it, it is not Late, it holds no slot and it leaves Needs you. A snooze is not a change. A bot's snooze ends within
    BOT_SNOOZE_DAYS (one with no end gets BOT_SNOOZE_DEFAULT_DAYS), and one past that or past the `task.snooze` limit is
    refused, never shortened (`snooze_limit`), here in the write as well as before it (`refuse_snooze_over`); a customer
    wait has its own (CUSTOMER_WAIT_DAYS)."""
    H = _h()
    row = task(conn, task_id)
    if not row:
        _refuse(conn, by, "not-found", "No such task")
    if row["status"] != "open":
        check_version(conn, by, row, seen_version)
    row = reopen_for_write(conn, row, by)
    if customer_wait:
        why = why or "Waiting for a customer reply"
    _need_why(conn, by, why, "snooze it", task_id)
    ts = H.now()
    visit = row["visit"]
    if _part(row, "snooze").get("wait_thread_id"):
        _keep_customer_wait(conn, row, by)
    if customer_wait:
        if not until or until <= ts:
            _refuse(conn, by, "task_customer_wait_date", "Give a fallback date in the future", task_id)
        if is_bot(by) and until > H.shift(ts, days=CUSTOMER_WAIT_DAYS):
            from .store import Problem

            raise Problem("task_customer_wait_date", f"Choose a fallback within {CUSTOMER_WAIT_DAYS} days", 422)
        if _customer_already_replied(conn, *customer_wait):
            _refuse(conn, by, "task_customer_replied", "The customer has already replied", task_id)
    # A stage rule on a bot's snooze blocks it here, on fixed conditions only: no model call inside a write.
    blocked = "" if customer_wait else stage_rules_snooze(conn, row, by, why, until)
    if blocked:
        _refuse(
            conn, by, "task_stage_rule", blocked, task_id, row=row, then=("ask", "file"), version=row.get("version")
        )
    bot_snooze = is_bot(by) and not customer_wait
    if bot_snooze and not until:
        until = H.shift(ts, days=BOT_SNOOZE_DEFAULT_DAYS)
    _refuse_over(conn, by, row, snooze_limit(row, until, ts) if bot_snooze else "")
    snooze_id = H.new_id()
    if not customer_wait:
        _take_snooze(conn, by, row, snooze_id)
    if row.get("snooze"):
        _end_snooze(conn, row["snooze"], by, ts)
    conn.execute(
        "INSERT INTO snoozes (id, task_id, visit_id, by_id, why, until_at, created_at, "
        "wait_thread_id, wait_sender, wait_after_seq) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (snooze_id, task_id, visit["id"], str(by), why, until, ts, *(customer_wait or (None, None, None))),
    )
    task_wakes.drop(conn, task_id)  # nothing wakes for a snoozed task
    _event(conn, task_id, by, "snooze", None, until, why)
    H.event(conn, by, "task.snoozed", task_id, {"until": until, "why": why or "", "stage": row["stage_id"]})
    _sync_wait(conn, task_id)
    return _task(conn, task_id)


def _keep_customer_wait(conn: "sqlite3.Connection", row: Row, by: str) -> NoReturn:
    _refuse(conn, by, "task_customer_wait", "This task is waiting for a customer reply or its fallback date", row["id"])


def _take_snooze(conn: "sqlite3.Connection", by: str, row: Row, snooze_id: str) -> None:
    """Charge the snooze to the task's `task.snooze` limit, or refuse it. A person's own snooze always passes and is
    counted (limits.take `person`)."""
    from . import limits

    person = bool(_h().by_own_hand(by))
    taken = limits.take(conn, f"snooze:{snooze_id}", {f"task:{row['id']}": SNOOZE_LIMIT}, person=person)
    if isinstance(taken, limits.Limited):
        _refuse_over(conn, by, row, f"This task was snoozed too often: {taken.words()}. {BLOCKED}")


SNOOZE_LIMIT = "task.snooze"  # the limited action (backend/limits.py)


def _snooze_limited(conn: "sqlite3.Connection", row: Row) -> str:
    """Why the task's `task.snooze` limit has no room now ("" when it has), read without charging anything."""
    from . import limits

    full = limits.over(conn, f"task:{row['id']}", SNOOZE_LIMIT, at=limits.clock_ms())
    if not full:
        return ""
    limited = limits.Limited("", max(o.readmit_at for o in full), tuple(full))
    return f"This task was snoozed too often: {limited.words()}. {BLOCKED}"


def _refuse_over(conn: "sqlite3.Connection", by: str, row: Row, over: str) -> None:
    """Refuse a bot's snooze of `row` that `snooze_limit` or the `task.snooze` limit found too far or too often
    (`over`); nothing when `over` is empty."""
    if over:
        _refuse(
            conn, by, "task_snooze_limit", over, row["id"], row=row, then=("depends", "ask"), version=row.get("version")
        )


def refuse_snooze_over(
    conn: "sqlite3.Connection", task_id: str, by: str, until: str | None, *, customer_wait: bool = False
) -> None:
    """Refuse `by`'s snooze of the task past a bot's limits, as `snooze` would, before anything else about the write is
    weighed: the snooze route runs it in the write ahead of any org rule hold, after `snooze_over` kept it from the
    rule check's model call. Nothing when the snooze is within them or not held to them (a person's, a customer wait, a
    task that is not open)."""
    if customer_wait or not is_bot(by):
        return
    row = task(conn, task_id)
    if row and row["status"] == "open" and row.get("visit"):
        _refuse_over(conn, by, row, snooze_limit(row, until, _h().now()) or _snooze_limited(conn, row))


def snooze_over(conn: "sqlite3.Connection", task_id: str, by: str, until: str | None) -> bool:
    """Whether `by`'s snooze of the task goes past a bot's limits, read without writing anything."""
    if not is_bot(by):
        return False
    row = task(conn, task_id)
    if not (row and row["status"] == "open" and row.get("visit")):
        return False
    return bool(snooze_limit(row, until, _h().now()) or _snooze_limited(conn, row))


def snooze_limit(row: Row, until: str | None, ts: str) -> str:
    """Why a bot's snooze of `row` ends too far off ("" when it does not): past BOT_SNOOZE_DAYS. A snooze with no end
    gets BOT_SNOOZE_DEFAULT_DAYS (`snooze`), so it is within. The bot is told how to say what it waits on instead
    (BLOCKED). The days are compared as a span, so no limit makes a date out of range."""
    if not until:
        return ""
    start, end = _h().parse_ts(ts), _h().parse_ts(until)
    if start and end and (end - start).total_seconds() > BOT_SNOOZE_DAYS * 86_400:
        return (
            f"A bot snoozes a task for {BOT_SNOOZE_DAYS} days at most. "
            f"For a reminder further out, add it to the calendar instead. {BLOCKED}"
        )
    return ""


def stage_rules_snooze(conn: "sqlite3.Connection", row: Row, by: str, why: str | None, until: str | None) -> str:
    """The refusal a fixed-condition stage rule gives a bot's snooze of `row` ("" when none): "Rule <name>: <reason>
    (rule <id>)"."""
    from . import stage_rules as _stage_rules

    stage_rules: Any = _stage_rules  # untyped module

    found = stage_rules.snooze_block(conn, row, by, why or "", until)
    return refusal_line(found[0], found[1]) if found else ""


def refusal_line(rule: Row, line: str) -> str:
    """What a bot a stage rule blocked is told: the rule's line, its reason, and the rule's id."""
    reason = str(rule.get("reason") or "")
    said = line if reason and reason in line else f"{line}. {reason}".rstrip(". ")
    return f"{said} (rule {rule['id']})"


def unsnooze(
    conn: "sqlite3.Connection",
    task_id: str,
    by: str,
    why: str | None = None,
    *,
    consequence: str | None = None,
    manual: bool = False,
    expired_at: str | None = None,
) -> Row:
    """End a task's snooze. Its end is not a change either, but whoever has the turn is woken once for it, with a key
    made from the snooze, so an end the never-stuck check and a person both reach is one wake. A wake a Monitor's
    unsnooze writes runs behind the task's `task.auto_run` limit like any other. It can leave the stage one over its
    limit. `consequence` names the act that ends it by itself (an answer, a done, a reply): its history
    row says so, so it is not a second decision of whoever acted. A person can end a customer wait explicitly.
    Other automatic unsnoozes leave it until its fallback."""
    row = task(conn, task_id)
    if not row:
        _refuse(conn, by, "not-found", "No such task")
    if not row.get("snooze"):
        return row
    if row["snooze"].get("wait_thread_id") and not (
        expired_at and row["snooze"].get("until_at") and row["snooze"]["until_at"] <= expired_at
    ):
        if not manual:
            return row
        if not is_human(by):
            _keep_customer_wait(conn, row, by)
    return _resume_snooze(conn, row, by, why, consequence)


def _resume_snooze(conn: "sqlite3.Connection", row: Row, by: str, why: str | None, consequence: str | None) -> Row:
    H = _h()
    ts = H.now()
    task_id = str(row["id"])
    _end_snooze(conn, row["snooze"], by, ts)
    if consequence == "customer_reply":
        _mark_change(conn, row["visit"], ts, by)
    _event(
        conn,
        task_id,
        by,
        "unsnooze",
        row["snooze"].get("until_at"),
        None,
        why,
        {"consequence": consequence} if consequence else None,
    )
    if consequence == "customer_reply":
        _wake_turn(
            conn,
            _task(conn, task_id),
            why or "",
            wake_key=f"{task_id}:{row['visit']['id']}:reply:{row['snooze']['id']}",
        )
    elif consequence is None:
        # Its end, by its date or by hand, wakes whoever has the turn once. An act that ends it by itself (an answer,
        # a done) wakes whom it wakes.
        _wake_turn(
            conn,
            _task(conn, task_id),
            "Your snooze on this task ended." if why is None else why,
            wake_key=f"{task_id}:{row['visit']['id']}:unsnoozed:{row['snooze']['id']}",
        )
    else:
        _sync_wait(conn, task_id)
    return _task(conn, task_id)


# The release production runs, as end_release_snoozes last saw it.
RELEASE_SEEN = "release-snoozes-seen"
# Open tasks a bot snoozed in a stage whose page names the release production runs (`with_release`: Product's
# Validate), whose work (its own PRs, or those of the tasks it filed) has a PR in the repository this server runs (?1,
# `owner/name`): its production is this server. Such a snooze waits for this server to run a release, so a new one ends
# it.
_RELEASE_WAITS = (
    "SELECT z.task_id FROM snoozes z JOIN tasks t ON t.id = z.task_id "
    "WHERE z.ended_at IS NULL AND z.wait_thread_id IS NULL AND z.by_id LIKE 'bot:%' "
    "AND t.status = 'open' AND t.pipeline_id IS NOT NULL "
    "AND EXISTS (SELECT 1 FROM requirements r WHERE r.stage_id = t.stage_id AND r.withdrawn_at IS NULL "
    "AND json_extract(r.settings, '$.with_release')) "
    "AND EXISTS (SELECT 1 FROM task_links tl WHERE tl.source = 'github' AND tl.item_type = 'pr' "
    "AND (tl.task_id = t.id OR tl.task_id IN (SELECT l.to_task_id FROM links l WHERE l.from_task_id = t.id)) "
    "AND lower(substr(tl.item_key, 1, length(?1) + 1)) = lower(?1) || '#') "
    "ORDER BY z.created_at, z.id"
)


def end_release_snoozes(conn: "sqlite3.Connection", running: str, repo: str) -> list[str]:
    """This server runs another release (`running`, of `repo`, read at start-up): a bot's snooze ends in a stage that
    checks the release production runs, on a task whose work is in `repo`, when this release brings it something new
    (`_release_news`: the first release production runs that holds a merge of its work), and whoever has the turn is
    woken once with the release and those PRs, instead of sleeping to the clock time it guessed. When Tico cannot tell
    yet which release holds a merge, it ends too, as it always did. A release with nothing new for the task leaves the
    snooze to its date: no row, no wake (Dec 8: six releases in a day woke a task that waited for a sign-up). A
    person's snooze stays. The first start that sees no earlier release only records it. Returns the tasks whose snooze
    ended."""
    found = conn.execute("SELECT value FROM registry_metadata WHERE key=?", (RELEASE_SEEN,)).fetchone()
    conn.execute("INSERT OR REPLACE INTO registry_metadata VALUES(?,?)", (RELEASE_SEEN, running))
    if not found or found[0] == running or not repo:
        return []
    ended: list[str] = []
    for (task_id,) in conn.execute(_RELEASE_WAITS, (repo,)).fetchall():
        news, skipped, unknown = _release_news(conn, str(task_id), running, str(found[0]), repo)
        if not (news or unknown):
            continue  # nothing of its work is new in this release: the snooze keeps its date
        snoozed: Row = (task(conn, task_id) or {}).get("snooze") or {}
        why = str(snoozed.get("why") or "")
        # The release's own wake below says why: the end itself wakes nobody.
        out = unsnooze(conn, task_id, SYSTEM, f"Production runs {running} now", consequence="release")
        target, _ = _turn_of(conn, out)
        if target:
            if news:
                prs = f"PRs {', '.join(news[:-1])} and {news[-1]}" if len(news) > 1 else f"PR {news[0]}"
                if skipped:  # a release production never ran held it first
                    said = f"Production runs {running} now (it ran {found[0]}), the first it runs with {prs}."
                else:
                    said = f"Production runs {running} now, the first release with {prs}."
            else:
                said = f"Production runs {running} now (it ran {found[0]})."
            lead = f"{said} Your snooze ended: {why}".rstrip(": ")
            task_wakes.add(
                conn,
                out,
                target,
                out["visit"],
                task_wakes.body(conn, out, lead, to=target),
                wake_key=f"{task_id}:{out['visit']['id']}:release:{running}",
            )
        ended.append(str(task_id))
    return ended


def _release_news(
    conn: "sqlite3.Connection", task_id: str, running: str, before: str, repo: str
) -> tuple[list[str], bool, bool]:
    """What release `running` of `repo` brings a task that production did not run in `before`: (news, skipped,
    unknown). `news`: the numbers of the merged PRs of its work (its own, and those of the tasks it filed) whose first
    holding release (release_of, pre-releases counted, as task_depends.in_production reads it) is newer than `before`
    and no newer than `running`. `skipped`: one of them was first held by a release between the two, which production
    never ran, so `running` is the first release production runs with it, not the first release with it. `unknown`:
    Tico cannot tell for some merge (in no saved release, and `running`'s saved history not read for it), or a version
    is not a semantic one. Work still open, already in `before`, or read as in no release up to `running` is in none."""
    from . import releases
    from .item_sources import github as G

    GS: Any = G
    RL: Any = releases  # untyped module
    have, had = RL.parse(running), RL.parse(before)
    if not (have and had):
        return [], False, True
    listed = GS.releases(conn, repo, prereleases=True)  # github_releases.repo is COLLATE NOCASE
    current = [r for r in listed if RL.parse(r["tag"]) == have]
    filed = [str(r[0]) for r in conn.execute("SELECT to_task_id FROM links WHERE from_task_id=?", (task_id,))]
    news: list[str] = []
    skipped = unknown = False
    for one in [task_id, *filed]:
        for wait in GS.release_reads(conn, one):
            if str(wait["repo"]).lower() != repo.lower():
                continue  # another product's code: this server's release never holds it
            held = GS.holds(conn, str(wait["sha"]))
            release = GS.holding(listed, held)
            tag = RL.parse(release["tag"]) if release else None
            if tag and tag <= have:
                if tag > had and str(wait["number"]) not in news:
                    news.append(str(wait["number"]))
                    skipped = skipped or tag < have
            elif not current or held.get(str(current[0]["id"])) is None:
                unknown = True  # the release production runs is not read for this merge: it may hold it
    return news, skipped, unknown


# ----------------------------------------------------------------------------- a requirement on one task
def add_requirement(
    conn: "sqlite3.Connection",
    task_id: str,
    by: str,
    kind: str,
    person: str | None,
    line: str,
    *,
    shows: object = None,
    seen_version: int | str | None = None,
    for_action: bool = False,
    ends_with_task: bool = False,
) -> Row:
    """Add an OK from a named person to this task, for this visit (C30). A question is refused: it is a comment that
    @mentions the person. An OK may include a page, a file or a web address.
    `ends_with_task`: an OK a feature asks
    about the task's own work (backend/person_asks.py), taken back once nothing else holds the task (`advance`), so it
    never holds it alone. The task does not leave the stage until it is answered, withdrawn or pushed past. A bot has
    one open per task: asking again replaces it (C15, `_replace_open`), except an OK bound to an action, which stands
    beside it."""
    row = task(conn, task_id)
    if not row:
        _refuse(conn, by, "not-found", "No such task")
    if row["status"] != "open":
        check_version(conn, by, row, seen_version)
    row = reopen_for_write(conn, row, by)
    if kind == "answer":
        # A question is a comment that @mentions the person, not an ask the task waits on.
        _refuse(conn, by, "task_requirement", QUESTION_INSTEAD, task_id)
    if kind != "ok":
        _refuse(conn, by, "task_requirement", "Only an OK can be added to one task", task_id)
    if not (is_human(person) or is_bot(person)):
        _refuse(conn, by, "task_requirement", "Name who it is for", task_id)
    if person == by and not is_human(by):
        # A bot never satisfies its own request. A person may ask themself: their own click is what answers it (an OK
        # of their own ask is refused unless it is that click, answers._may_answer).
        _refuse(conn, by, "task_requirement", "Nobody answers their own ask: ask someone else", task_id)
    if not is_human(person):
        _refuse(conn, by, "task_requirement", "An OK is asked of a person", task_id)
    if is_bot(by) and not for_action:
        page = people_page(conn, row, shows)
        if page:
            page_name, is_document = page
            if is_document:
                # A stage's approval is asked by Tico when the bot writes the document, never by the bot.
                hint = R.DOCUMENT_OK_HINT.format(document=page_name)
                _refuse(
                    conn,
                    by,
                    "task_requirement",
                    f"This stage asks a person to approve the {page_name}. {hint}",
                    task_id,
                )
            _refuse(conn, by, "task_requirement", f"{page_name} is a person's OK already. {R.PAGE_OK_HINT}", task_id)
    _may_name(conn, by, person, task_id)
    unshared = not_shared(conn, row, str(person))
    if unshared:
        said = {**unshared, "fix": fix_for(conn, by, row, unshared)}
        _refuse(conn, by, "private", told(conn, by, row, unshared), task_id, said=said)
    if not (line or "").strip():
        _refuse(conn, by, "task_requirement", "Say what you are asking, in one sentence", task_id)
    return _write_ask(conn, row, by, kind, person, line, shows=shows, ends=ends_with_task, bound=for_action)


def _write_ask(
    conn: "sqlite3.Connection",
    row: Row,
    by: str,
    kind: str,
    person: str | None,
    line: str,
    *,
    shows: object = None,
    ends: bool = False,
    bound: bool = False,
) -> Row:
    """The ask `add_requirement` checked, written on the task's visit: it replaces the bot's open one, marks a
    change and wakes whom it names. Returns the task with `requirement_id`. A `bound` ask (an OK bound to an
    action, task_asks.ask_ok) replaces nothing and is never replaced (`_replace_open`): it is marked so in `settings`."""
    H = _h()
    task_id = str(row["id"])
    ts = H.now()
    visit = row["visit"]
    if is_bot(by) and not bound:
        _replace_open(conn, task_id, visit["id"], by, ts)
    settings = {**({"ends_with_task": True} if ends else {}), **({"bound": True} if bound else {})}
    requirement_id = H.new_id()
    conn.execute(
        "INSERT INTO requirements (id, visit_id, kind, who_oks, person_id, added_by_id, by_bot, line, shows, settings, "
        "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            requirement_id,
            visit["id"],
            kind,
            "people_with_exceptions",
            person,
            str(by),
            1 if is_bot(by) else 0,
            line.strip(),
            None if shows is None else json.dumps(shows),
            json.dumps(settings),
            ts,
        ),
    )
    _mark_change(conn, visit, ts, by)
    _event(conn, task_id, by, "requirement", None, requirement_id, line.strip(), {"kind": kind, "person": person})
    out = _task(conn, task_id)
    out["requirement_id"] = requirement_id
    # A person finds it in Needs you. A bot that is named is woken, once, when it has a turn now: not while a person
    # has the task (Late brought it there) or it is snoozed. Then the never-stuck check wakes it once it
    # has one.
    task_wakes.ask(conn, out, R.get(conn, requirement_id))
    return out


def people_page(conn: "sqlite3.Connection", row: Row, shows: object) -> tuple[str, bool] | None:
    """The (name, is_document) of the stage's people-only page requirement a bot's OK would duplicate, or None: an OK
    that shows that page or shows nothing, while the stage has one; any OK at all while the stage names a document for
    a person to approve. A person OKs that page already, every version, so the bot's OK adds a second one and nothing
    passes on it."""
    from . import task_pages as P

    refs = [str(ref) for ref in cast("list[object]", shows)] if isinstance(shows, list) else []
    for requirement in R.for_visit(conn, row["visit"]):
        signoff = R.people_only(requirement) or bool(requirement.get("person_id"))
        if requirement["kind"] != "page" or not requirement.get("stage_id") or not signoff:
            continue
        document = R.document_of(requirement)
        if document:
            return (document, True)
        if not R.people_only(requirement):
            continue
        attached = P.current(conn, row["visit"]["id"], requirement["id"])
        named = bool(attached) and any(str(attached["file_id"]) in ref for ref in refs)
        if named or not refs:
            return (R.name_of(requirement), False)
    return None


QUESTION_INSTEAD = (
    'A question is a comment: tico task comment <id> "@<person> <question>" reaches them in their Inbox, and their '
    "reply reaches you. File a sub-task for work that blocks you: tico task file --parent <id> \"<title>\"."
)


def _replace_open(conn: "sqlite3.Connection", task_id: str, visit_id: str, by: str, ts: str) -> None:
    """C15: a bot has one ask of its own on a visit (the index requirements_one_per_bot): asking again replaces it.
    What was answered stays on record (its answer, and the task's `decided`, task_calls). An OK bound to an action (a
    send, a letter, a spend: `settings.bound`, task_asks.ask_ok) is keyed by its subject and content instead and is left
    out: a later ask never stops the email it waits on, and two sends on one task each keep their own OK."""
    rows = conn.execute(
        "SELECT id FROM requirements WHERE visit_id=? AND added_by_id=? AND by_bot=1 AND withdrawn_at IS NULL "
        "AND json_extract(settings, '$.bound') IS NULL",
        (visit_id, str(by)),
    ).fetchall()
    for (old,) in rows:
        conn.execute("UPDATE requirements SET withdrawn_at=? WHERE id=?", (ts, old))
        _event(conn, task_id, by, "requirement_withdrawn", old, None, "Asked again")


def withdraw_requirement(
    conn: "sqlite3.Connection", requirement_id: str, by: str, why: str | None = None, *, advance_task: bool = True
) -> Row | None:
    """Take back a requirement that was added to one task. The task moves on if that was all it waited for, unless
    `advance_task` is False (an ask replaced by another that is about to be asked). A bot takes back only what a bot asked: an
    ask a person added stays in the Needs you of whom it names until a person takes it back or it is answered."""
    H = _h()
    requirement = R.get(conn, requirement_id)
    if not requirement or not requirement.get("visit_id"):
        _refuse(conn, by, "not-found", "No such requirement on a task")
    visit = H._one(conn, "SELECT * FROM visits WHERE id=?", (requirement["visit_id"],))
    if requirement.get("withdrawn_at") or not visit or visit.get("left_at"):
        return task(conn, visit["task_id"]) if visit else None
    if is_bot(by) and not requirement.get("by_bot"):
        _refuse(conn, by, "task_needs_person", "A person asked this: only a person takes it back", visit["task_id"])
    ts = H.now()
    conn.execute("UPDATE requirements SET withdrawn_at=? WHERE id=?", (ts, requirement_id))
    _mark_change(conn, visit, ts, by)
    _event(conn, visit["task_id"], by, "requirement_withdrawn", requirement_id, None, why)
    if not advance_task:
        return task(conn, visit["task_id"])
    return advance(conn, visit["task_id"]) or task(conn, visit["task_id"])
