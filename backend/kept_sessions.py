# pyright: strict
"""What a finished turn left running: a harness process its computer keeps between a thread's turns
(runner-rs/src/keeper.rs) stays past its idle time while a command, schedule or child agent it started still runs, for
up to 4 hours. The computer names each such process in its heartbeat by the last turn it ran (`kept_sessions`), and the
answer names those to end (`end_kept`), whose whole process group goes:

- a person who manages the bot pressed Stop on that turn after it ended (`stop`, from execution.Execution.stop), or
- the task whose own session it is was closed (`tell_closed`, from execution.end_task_work). A process on a session a
  bot's other work shares (`session: bot`, the main lane) is left alone, as that work may still need it, and so is one
  whose turn began after the close (a message on the closed task).

Either change tells the computer at once (the `kept_sessions` runner row: events_runner_triggers.py); a lost word is made
good by its next heartbeat, as the answer is worked out from what is stored and not from the word. A turn that takes the
process back runs under its own id, so an end asked of the earlier turn never reaches it.
"""

import json
import sqlite3
from typing import Any, cast

from .store import H, Problem

_CLOSED = (
    "(a.lane LIKE 'task:%' AND EXISTS (SELECT 1 FROM tasks t WHERE t.id=substr(a.lane,6) AND t.status='closed' "
    "AND a.created_at<=t.closed_at))"
)
# Driven from the few rows of kept_sessions, each looked up by its key.
_IN_ROOT_SQL = (
    "SELECT k.attempt_id, k.since, k.stop_requested_at, a.bot_id, m.conversation_id FROM kept_sessions k "
    "CROSS JOIN attempts a ON a.id=k.attempt_id CROSS JOIN jobs j ON j.id=a.job_id "
    "CROSS JOIN messages m ON m.id=j.message_id CROSS JOIN conversations t ON t.id=m.conversation_id "
    "WHERE COALESCE(t.root_id,t.id)=? ORDER BY k.since, k.attempt_id"
)


def report(c: sqlite3.Connection, runner_id: str, attempts: list[str] | None) -> list[str]:
    """Take a computer's report (None from a runner that sends none: it keeps nothing we can end) and answer the ones it
    must end now. A turn that never ran on this computer is left out."""
    held = {str(r[0]) for r in c.execute("SELECT attempt_id FROM kept_sessions WHERE runner_id=?", (runner_id,))}
    if not attempts and not held:
        return []
    now = {
        str(r[0])
        for r in c.execute(
            "SELECT id FROM attempts WHERE runner_id=? AND id IN (SELECT value FROM json_each(?))",
            (runner_id, json.dumps(attempts or [])),
        )
    }
    for gone in sorted(held - now):
        c.execute("DELETE FROM kept_sessions WHERE attempt_id=?", (gone,))
    for new in sorted(now - held):
        c.execute(
            "INSERT INTO kept_sessions(attempt_id,runner_id,since) VALUES(?,?,?)", (new, runner_id, cast(Any, H).now())
        )
    return [
        str(r[0])
        for r in c.execute(
            "SELECT k.attempt_id FROM kept_sessions k JOIN attempts a ON a.id=k.attempt_id "
            f"WHERE k.runner_id=? AND (k.stop_requested_at IS NOT NULL OR {_CLOSED}) ORDER BY k.attempt_id",
            (runner_id,),
        )
    ]


def stop(c: sqlite3.Connection, actor: str, bot: str, attempt_id: str | None) -> str | None:
    """Ask what `bot`'s finished turn left running to end: turn `attempt_id`, or its only one. The turn it was asked of,
    or None when it left nothing. The caller checked that `actor` may stop the bot."""
    rows = c.execute(
        "SELECT k.attempt_id, k.stop_requested_at FROM kept_sessions k JOIN attempts a ON a.id=k.attempt_id "
        "WHERE a.bot_id=?1 AND (?2 IS NULL OR a.id=?2) ORDER BY k.since, k.attempt_id",
        (bot, attempt_id),
    ).fetchall()
    if not rows:
        return None
    if len(rows) > 1:
        raise Problem(
            "ambiguous",
            "This bot left work running after more than one turn; say which to stop",
            409,
            extra={"runs": [str(r[0]) for r in rows]},
        )
    found, asked = str(rows[0][0]), rows[0][1]
    if not asked:
        c.execute(
            "UPDATE kept_sessions SET stop_requested_by=?,stop_requested_at=? WHERE attempt_id=?",
            (actor, cast(Any, H).now(), found),
        )
        cast(Any, H).event(c, actor, "attempt.stop", found, {"bot": bot, "left_running": True})
    return found


def tell_closed(c: sqlite3.Connection, task_id: str) -> None:
    """The task closed: each computer that keeps a process on its session hears it now, and `report` says to end it."""
    from . import events

    cast(Any, events).tell_runners(
        c,
        "kept_sessions",
        "SELECT k.runner_id AS rid FROM kept_sessions k JOIN attempts a ON a.id=k.attempt_id WHERE a.lane=?",
        ("task:" + task_id,),
    )


def in_root(c: sqlite3.Connection, root_id: str) -> list[dict[str, Any]]:
    """What the finished turns that started in this thread tree left running, oldest first."""
    return [
        {
            "run": str(r[0]),
            "since": str(r[1]),
            "stopping": bool(r[2]),
            "recipient": f"bot:{r[3]}",
            "run_thread": r[4],
        }
        for r in c.execute(_IN_ROOT_SQL, (root_id,))
    ]
