# pyright: strict
"""Task wakes: telling a task's people it moved, and what holds a bot's work back.

`_wake` writes the notice that starts a bot's run on its task (or files it quietly). Before that: whether a bot takes
work only as tasks (`tasks_only`), whether it is still onboarding (`parked_bots`, `setup_hold`) and its setup
reminder, and the Agent Ops review tasks filed about one bot (`bot_review_tasks`).

Split out of hubdb.py, which re-exports every name here, so `H._wake` and `from .hubdb import ...` callers are
unchanged. This module imports nothing from hubdb at load, so hubdb can import it; it reaches hubdb's helpers
(`now`, `new_id`, `refuse`, `event`...) through `_H()` when it runs, so a test that patches `H.now` patches them too.
"""

import json
import re
import functools
import sqlite3
from collections.abc import Callable
from typing import Any

from . import hubdb_core
from .hubdb_core import TICO_ACTOR

_core: Any = hubdb_core  # its actor helpers are untyped: bound as Any, as strict modules read them
actor_id = _core.actor_id
bot_actor = _core.bot_actor
human_actor = _core.human_actor
is_bot = _core.is_bot
is_human = _core.is_human


# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "parked_bots",
    "setup_hold",
    "_session_lanes",
    "_setup_person",
    "_open_setup_reminder",
    "setup_finished",
    "HELD_REVIEW_TITLE",
    "HELD_OPERATOR_REVIEW_TITLE",
    "KEEPS_STOPPING_TITLE",
    "CLOUD_MACHINE_TITLE",
    "HELD_OPERATOR_REVIEW_BOT",
    "BOT_REVIEW_ID",
    "_BOT_REVIEW_ID",
    "bot_review_tasks",
    "last_bot_review",
    "task_run_now",
    "_wake",
]


def _H() -> Any:
    from . import hubdb

    return hubdb


def parked_bots(conn: Any) -> set[str]:
    """Bots still waiting for their first setup (backend/statuses.py). The runner gives such a bot only a
    person's messages (execution.py claim), so work from bots and Tico stays queued until setup is done."""
    H = _H()
    if not H._has_table(conn, "bot_config"):
        return set()
    from .statuses import PARKED_SQL

    return {r[0] for r in conn.execute(f"SELECT bot FROM bot_config WHERE onboarding_state IN {PARKED_SQL}")}


def setup_hold(conn: Any, actor: Any, sender: Any = None):
    """Why work sent to `actor` does not start, when it is a bot still onboarding; else None. The sender,
    Sending work to it and Run now give these words. Its manager's message (`sender`) starts it: they talk."""
    H = _H()
    slug = actor_id(actor)
    if not is_bot(actor) or slug not in parked_bots(conn):
        return None
    if sender and is_bot(sender):
        row = H._one(conn, "SELECT reports_to FROM bot_config WHERE bot=?", (slug,))
        if row and row["reports_to"] and sender == bot_actor(row["reports_to"]):
            return None
    found: dict[str, Any] = H.bot(conn, slug) or {}
    name = found.get("display_name") or slug
    return (
        f"{name} is still onboarding, so it starts no work from bots or Tico yet, only chat with people and its "
        "manager: this waits until someone above it on the org chart marks onboarding complete."
    )


def _session_lanes(conn: Any, row: Any):
    """The lanes a bot's turns on `row` may have run in: its own, and its session root's (a runner that
    keys subtasks on their root). Also the root itself."""
    H = _H()
    slug = actor_id(row["owner_id"])
    config: dict[str, Any] = {}
    if H._has_table(conn, "bot_config"):
        found = H._one(conn, H.BS.ONE_SQL, (slug,))
        config = H._json(found["config"], {}) if found else {}
    from . import shared_bots  # the followed config is the one the runner keys sessions on

    shared: Any = shared_bots  # untyped: read through Any, as strict modules read it
    root = H.session_root(conn, slug, row["id"], shared.follow(conn, slug, config))
    return ["task:" + row["id"], "task:" + root], root


def _setup_person(conn: Any, slug: Any):
    """The person who finishes a bot's setup: who made it, else its operator, else the default person."""
    H = _H()
    row: dict[str, Any] | None = (
        H._one(conn, "SELECT created_by, owner_id FROM bot_config WHERE bot=?", (slug,))
        if H._has_table(conn, "bot_config")
        else None
    )
    made = str((row or {}).get("created_by") or "")
    for who in (
        made if is_human(made) else "",
        human_actor((row or {}).get("owner_id") or ""),
        human_actor(H.default_human(conn)),
    ):
        if actor_id(who) and H._actor_exists(conn, who):
            return who
    return None


def _open_setup_reminder(conn: Any, slug: Any):
    H = _H()
    previous = H._one(
        conn,
        "SELECT detail FROM events WHERE action='bot.setup_reminder' AND target=? ORDER BY rowid DESC LIMIT 1",
        (slug,),
    )
    found = H.task(conn, H._json(previous["detail"], {}).get("task")) if previous else None
    return found if found and found["status"] in H.ACTIVE_STATUSES else None


def setup_finished(conn: Any, slug: Any, archived: Any = False):
    """A bot's setup is done (onboarding.onboarded), or the bot is archived: its reminder is done too."""
    H = _H()
    found = _open_setup_reminder(conn, slug)
    if found:
        found_bot: dict[str, Any] = H.bot(conn, slug) or {}
        name = found_bot.get("display_name") or slug
        H.attempt(
            conn,
            H.task_done,
            TICO_ACTOR,
            found["id"],
            f"{name} was archived." if archived else f"{name} finished onboarding; its work starts now.",
        )


# Agent Ops's task to review a bot's stopped runs held for a check (execution._hand_to_maintainer).
HELD_REVIEW_TITLE = "Review {bot}'s stopped runs held for a check"


HELD_OPERATOR_REVIEW_TITLE = "Review {display_name}'s unresolved interrupted runs"


# Agent Ops's task when a bot's request keeps stopping (execution._tell_maintainer).
KEEPS_STOPPING_TITLE = "Find why {bot}'s runs keep stopping"


# Agent Ops's task when a bot's cloud machine does not restart (backend/cloud_machine_health.py).
CLOUD_MACHINE_TITLE = "Check {bot}'s cloud machine"


# The operator review's title carries the bot's display name, which is neither unique nor fixed, so its body names the
# bot's slug too and the stall guard reads that first.
HELD_OPERATOR_REVIEW_BOT = "Bot: {slug}."


# A Tico-filed task about one bot says which in its words (task_words) by the id, the one name a rename leaves as it is: its title is
# for people and carries a slug or a display name (bot_review_tasks).
BOT_REVIEW_ID = "Bot id: {id}."


_BOT_REVIEW_ID = re.compile(r"^Bot id: (\S+)\.$", re.M)


def _titled(kind: str, name: str):
    """A task title of this kind (one of the templates above) for the bot called `name`; "%" gives the LIKE pattern."""
    return re.sub(r"\{\w+\}", lambda _: name, kind)


def _about_bot(conn: Any, bot_id: Any, owner: Any, kind: str, name: str, which: str, *args: Any):
    H = _H()
    rows = conn.execute(
        f"SELECT id,status FROM tasks WHERE owner_id=? AND {which} AND requester_id=? AND title LIKE ? AND "
        f"(title=? OR {H.TASK_SAYS_SQL}) ORDER BY created_at DESC",
        (owner, *args, TICO_ACTOR, _titled(kind, "%"), _titled(kind, name), BOT_REVIEW_ID.format(id=bot_id)),
    ).fetchall()
    found = [{**dict(row), "body": H.task_words(conn, row["id"])} for row in rows]
    named = ((row, _BOT_REVIEW_ID.search(row["body"])) for row in found)
    return [row for row, mark in named if not mark or mark.group(1) == bot_id]


def bot_review_tasks(conn: Any, bot_id: Any, owner: Any, kind: str, name: str):
    """The open tasks of one kind (a title template above) Tico gave `owner` about this bot, newest first: those whose
    words (`task_words`, given as `body`) name its id, and one filed before they did under the title the bot has now
    (`name`), unless its words name another bot. Tico files several kinds about one bot, and each ends for its own
    reason: a machine to check or a run that cannot start is not over when the held runs are decided.
    Every sweep asks this inside its write for each held run, so it never reads the words of finished tasks: Agent Ops
    keeps well over a thousand of those."""
    return _about_bot(conn, bot_id, owner, kind, name, "status='open'")


def last_bot_review(conn: Any, bot_id: Any, owner: Any, kind: str, name: str):
    """The newest open one of `bot_review_tasks`, else the newest finished one of that kind, or None. Finished ones
    are read a page at a time, newest first, and no further back than the first found."""
    if found := bot_review_tasks(conn, bot_id, owner, kind, name):
        return found[0]
    # `+` keeps SQLite on the owner's tasks: by requester it reads every task Tico ever filed.
    ids = [
        row[0]
        for row in conn.execute(
            "SELECT id FROM tasks WHERE owner_id=? AND status<>'open' AND +requester_id=? AND title LIKE ? "
            "ORDER BY created_at DESC",
            (owner, TICO_ACTOR, _titled(kind, "%")),
        )
    ]
    for start in range(0, len(ids), 50):
        page = json.dumps(ids[start : start + 50])
        if found := _about_bot(conn, bot_id, owner, kind, name, "id IN (SELECT value FROM json_each(?))", page):
            return found[0]
    return None


def _private_task_write[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """hubdb's `private_task_write` around `fn`, applied at its first call: hubdb defines the decorator after it
    imports this module, so it can't wrap `fn` when this module loads. Each call runs inside the same guard as before."""
    guarded: list[Callable[P, R]] = []

    @functools.wraps(fn)
    def call(*args: P.args, **kwargs: P.kwargs) -> R:
        if not guarded:
            guarded.append(_H().private_task_write(fn))
        return guarded[0](*args, **kwargs)

    return call


@_private_task_write
def task_run_now(conn: Any, actor: Any, task_id: Any):
    """Start a bot's task now: it gets a run of its own, as the task it is ("Run now" used to send a chat message
    in the person's name, so the run read as a chat and hid the task's own text). Returns (task, queued):
    queued is False when a run for this task was already waiting, so none is added."""
    H = _H()
    H._writer(conn, actor, task_id=task_id)
    row = H.task(conn, task_id)
    if not row:
        H.refuse(conn, actor, "not-found", f"no task {task_id}")
    H._task_private_writer(conn, actor, row)
    if not is_bot(row["owner_id"]):
        H.refuse(conn, actor, "run-now", "only a bot's task runs; a person does it themselves")
    if row["status"] not in H.ACTIVE_STATUSES:
        H.refuse(conn, actor, "run-now", f"the task is {row['status']}; {H.task_reopen_hint(conn, actor, row)}")
    if why := H.setup_hold(conn, row["owner_id"]):
        raise H.Refused("run-now", why)  # not a refused write: nothing to count against the caller
    if (
        row.get("pipeline_id")
        and conn.execute("SELECT 1 FROM snoozes WHERE task_id=? AND ended_at IS NULL", (task_id,)).fetchone()
    ):
        # Run now asks for the work now: like the task's Wake button it ends the snooze, in the presser's name. Left
        # snoozed, the engine holds the run it queues (task_wakes.may_start) and Run now did nothing.
        from . import task_engine

        task_engine.unsnooze(conn, task_id, actor, "Run now", consequence="run_now", manual=True)
    waiting = None
    try:
        waiting = H._one(
            conn,
            "SELECT 1 FROM jobs j JOIN messages m ON m.id=j.message_id JOIN conversations cv ON cv.id=m.conversation_id "
            f"WHERE j.bot_id=? AND j.state='queued' AND {H.unheld_sql()} AND {H.MESSAGE_TASK_SQL}=? LIMIT 1",
            (actor_id(row["owner_id"]), task_id),
        )
    except sqlite3.OperationalError:  # a local hub has no jobs table
        waiting = None
    after = H.task(conn, task_id)
    if not waiting:
        H._wake(
            conn,
            after,
            after["owner_id"],
            f"Run now: {after['title']}",
            {"run_now": True},
            trigger="person_message" if is_human(actor) else "other",
        )
    H.event(conn, actor, "task.run-now", task_id, {"queued": not waiting})
    return after, not waiting


def _wake(
    conn: Any,
    task_row: Any,
    target: Any,
    body: Any,
    refs: dict[str, Any] | None = None,
    quiet_bots: Any = False,
    quiet: Any = False,
    trigger: Any = "status_or_relation",
    source: Any = None,
):
    """Tell someone their task moved. Task traffic never counts against rule 4.

    `trigger` is what this wake is, for the run it starts (backend/run_triggers.py): a task's status or
    relation moved unless the caller says otherwise; `source` names the event behind it where there is one.

    `quiet_bots` is for news rather than work: a task finished or closed. A bot that asked for
    `tasks` gets it quietly — written into its room, no run — and reads it in the conversation
    history the next time something real wakes it. Waking a bot to tell it that something it
    asked for is done costs a whole run to learn a fact it can act on later or not at all.

    Any other bot is told exactly as before: this is opt-in, and a fleet using the handoff flow
    in `policies/handoffs.md` still gets the wake that flow waits on.

    `quiet` is stronger: the caller knows this notice asks nothing of any bot, so no bot is
    woken for it, whatever it opted into.
    """
    H = _H()
    if quiet_bots and quiet:
        refs = {**(refs or {}), "quiet": True}
    if (
        is_bot(target)
        and target == task_row.get("owner_id")
        and not (refs or {}).get("run_now")
        and (refs or {}).get("wake") != "snooze"
        and conn.execute("SELECT 1 FROM snoozes WHERE task_id=? AND ended_at IS NULL", (task_row["id"],)).fetchone()
    ):
        # Nobody plans to get to a snoozed task before its date: news about it waits for its bot's next run.
        # Anyone else (a requester bot handed it for review) hears as usual.
        refs = {**(refs or {}), "quiet": True}
    if not target or not H._actor_exists(conn, target) or not H.task_private_readable(conn, target, task_row):
        return None
    if is_bot(target) and target == task_row.get("owner_id") and not (refs or {}).get("quiet"):
        # A reconnect wake still owed on this task rides on this one (backend/reconnects.py): one wake, not two.
        from . import reconnects

        folds: Any = reconnects  # untyped: read through Any, as strict modules read it
        body, refs = folds.fold_into(conn, task_row, body, refs)
    message_refs = H.RT.stamp({"task": task_row["id"], **(refs or {})}, trigger, source)
    return H._write_message(
        conn,
        TICO_ACTOR,
        target,
        body,
        H.conversation(conn, task_row["conversation_id"]),
        "notice",
        message_refs,
        None,
        None,
    )
