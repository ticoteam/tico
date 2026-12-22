# pyright: strict
"""An archived bot hands over all its work (spec "Archived bot hands over all its work").

Archiving a bot gives each open task it owns, or is "who the task is for" (the assignee), to one heir: the bot the
person picked in "Hand its work to"; else, where the task's pipeline has a "One of several" stage whose pick becomes the
task's owner (Engineering's On deck or Build), that stage's next pick from its active bots; else the person who runs the
archived bot. Owner and assignee change together, so every later stage held by the assignee follows the heir.

The same choice (without a person's pick) is the safety net when a task enters a stage held by its assignee and that
assignee is an archived or removed bot: a task reopened later, or one archived before this shipped. A paused bot keeps
its tasks: they wait for it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from . import stage_pick

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]


def _h() -> Any:
    from . import hubdb

    return hubdb


def gone(conn: "sqlite3.Connection", actor: str | None) -> bool:
    """Whether `actor` is a bot that is archived or no longer exists. A paused bot is not gone."""
    H = _h()
    if not actor or not H.is_bot(actor):
        return False
    found = conn.execute("SELECT state FROM bots WHERE id=?", (H.actor_id(actor),)).fetchone()
    return not found or found[0] == "archived"


def operator(conn: "sqlite3.Connection", actor: str) -> str | None:
    """The person who runs the bot, while they can still act."""
    from . import task_requirements

    H = _h()
    found = conn.execute("SELECT owner_id FROM bot_config WHERE bot=?", (H.actor_id(actor),)).fetchone()
    person = str(H.human_actor(found[0])) if found and found[0] else None
    return person if task_requirements.active_person(conn, person) else None


def owning_pick(conn: "sqlite3.Connection", pipeline_id: str | None) -> Row | None:
    """The pipeline's first "One of several" stage whose pick becomes the task's owner, or None."""
    from . import task_engine

    if not pipeline_id:
        return None
    for stage in task_engine.stages(conn, str(pipeline_id)):
        pick = stage_pick.config(stage)
        if pick and pick.owns_task:
            return stage
    return None


def heir(conn: "sqlite3.Connection", row: Row, pipeline_id: str | None, was: str) -> tuple[str | None, str]:
    """Who takes the task from `was` when no person picked one, and how, in words for the note: the owning pick's next
    bot ("next in On deck"), its manager when every bot it picks from is paused, else the person who runs `was`. A pick
    by turns is taken, as any pick is."""
    H = _h()
    stage = owning_pick(conn, pipeline_id)
    pick = stage_pick.config(stage)
    if stage and pick:
        choice = stage_pick.choose(conn, {**row, "pipeline_id": pipeline_id}, stage, pick)
        if choice.bot:
            how = f"next in {stage['name']}" if not choice.fallback else f"the manager: {choice.why}"
            return choice.bot, how
    person = operator(conn, was)
    if person:
        return person, f"{H.actor_name(conn, person)} runs {H.actor_name(conn, was)}"
    return None, ""


def note(conn: "sqlite3.Connection", was: str, to: str, how: str) -> str:
    """The line on the task: "Builder 3 was archived. This task is now for Builder 2 (next in On deck)." """
    H = _h()
    left = (
        "was archived"
        if conn.execute("SELECT 1 FROM bots WHERE id=?", (H.actor_id(was),)).fetchone()
        else "was removed"
    )
    return f"{H.actor_name(conn, was)} {left}. This task is now for {H.actor_name(conn, to)} ({how})."


def work(conn: "sqlite3.Connection", actor: str, bot: str, successor: str | None = None) -> tuple[str | None, set[str]]:
    """Hand over open work at archive or when repairing an earlier archive."""
    from . import waiting_on

    H = _h()
    fallback = waiting_on.company_person(conn)
    person = operator(conn, H.bot_actor(bot)) or fallback
    heirs = _assigned(conn, actor, bot, successor, fallback)
    requester = successor or person
    if requester:
        _requested(conn, actor, bot, requester, person)
    return requester, heirs


def _assigned(
    conn: "sqlite3.Connection", actor: str, bot: str, successor: str | None, fallback_person: str | None
) -> set[str]:
    """Archive's hand-over: each open task `bot` owns or is for goes to `successor` (a person's pick, `bot:<id>`) or
    else to `heir`, owner and assignee together, as one reassign with one line in the task's history. One Tico cannot
    give to its normal heir goes to the company's fallback person when one exists. Returns everyone who was given one."""
    H = _h()
    was = H.bot_actor(H.actor_id(bot))
    rows = conn.execute(
        "SELECT id FROM tasks WHERE status='open' AND (owner_id=? OR assignee_id=?) ORDER BY created_at, id",
        (was, was),
    ).fetchall()
    heirs: set[str] = set()
    for (task_id,) in rows:
        to = H.attempt(conn, _hand_one, actor, str(task_id), was, successor)
        if not to and not successor and fallback_person:
            to = H.attempt(conn, _hand_one, actor, str(task_id), was, None, fallback_person=fallback_person)
        if to:
            heirs.add(str(to))
    return heirs


def _hand_one(
    conn: "sqlite3.Connection",
    actor: str,
    task_id: str,
    was: str,
    successor: str | None,
    *,
    fallback_person: str | None = None,
) -> str | None:
    from . import task_engine

    H = _h()
    row = task_engine.task(conn, task_id)
    if not row or row["status"] != "open":
        return None
    if successor:
        to, how = successor, f"{H.actor_name(conn, actor)} picked {H.actor_name(conn, successor)}"
    elif fallback_person:
        to, how = fallback_person, "the person the company falls back on"
    else:
        to, how = heir(conn, row, row.get("pipeline_id"), was)
    if not to:
        return None
    why = note(conn, was, to, how)
    if row.get("owner_id") == was:
        H.task_reassign(conn, H.TICO_ACTOR, task_id, to, why, assignee_from=was)
    else:
        task_engine.hand_assignee(conn, task_id, was, to, H.TICO_ACTOR, why)
    return to


def _requested(conn: "sqlite3.Connection", actor: str, bot: str, heir: str, private_heir: str | None) -> None:
    """Give the open tasks the bot asked for to its heir and record the requester change in task history."""
    H = _h()
    gone = H.bot_actor(bot)
    why = f"{H.actor_name(conn, gone)} was removed"
    ts = H.now()
    # The shared Assistant is never a private task's requester. There the operator asks.
    for task in conn.execute(
        "SELECT id, private FROM tasks WHERE requester_id=? AND status='open'", (gone,)
    ).fetchall():
        asker = private_heir if heir == H.assistant_actor(conn) and H.task_private(conn, task) else heir
        if not asker:
            continue
        H._task_event(conn, task["id"], actor, "requester", gone, asker, why)
        conn.execute("UPDATE tasks SET requester_id=?,updated_at=? WHERE id=?", (asker, ts, task["id"]))
