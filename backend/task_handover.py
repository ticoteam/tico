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
    """The person who runs the bot, or None when Tico no longer knows one."""
    H = _h()
    found = conn.execute("SELECT owner_id FROM bot_config WHERE bot=?", (H.actor_id(actor),)).fetchone()
    return str(H.human_actor(found[0])) if found and found[0] else None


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


def archived(conn: "sqlite3.Connection", actor: str, bot: str, successor: str | None) -> set[str]:
    """Archive's hand-over: each open task `bot` owns or is for goes to `successor` (a person's pick, `bot:<id>`) or
    else to `heir`, owner and assignee together, as one reassign with one line in the task's history. One Tico cannot
    give stays where it is and says Paused in the list of whoever can fix it. Returns everyone who was given one."""
    H = _h()
    was = H.bot_actor(H.actor_id(bot))
    rows = conn.execute(
        "SELECT id FROM tasks WHERE status='open' AND (owner_id=? OR assignee_id=?) ORDER BY created_at, id",
        (was, was),
    ).fetchall()
    heirs: set[str] = set()
    for (task_id,) in rows:
        to = H.attempt(conn, _hand_one, actor, str(task_id), was, successor)
        if to:
            heirs.add(str(to))
    return heirs


def _hand_one(conn: "sqlite3.Connection", actor: str, task_id: str, was: str, successor: str | None) -> str | None:
    from . import task_engine

    H = _h()
    row = task_engine.task(conn, task_id)
    if not row or row["status"] != "open":
        return None
    if successor:
        to, how = successor, f"{H.actor_name(conn, actor)} picked {H.actor_name(conn, successor)}"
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
