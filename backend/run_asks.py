# pyright: strict
"""How much one bot run may ask of people: at most CAP new things in their Tasks or Needs you.

A run that files a task for a person, or marks a ❓ for one, counts it here; the next one past CAP is refused with a 429
that tells the bot to put what is left in one task or one message. A burst of near-identical asks buries the one that
matters, and a person answers one clear ask faster than four.

It counts what the run itself wrote, from the audit rows that carry its attempt (`task.create`, `question.marked`,
backend/hubdb_audit.py `event`): a task and the ❓ on it are one thing. Only a bot acting as itself in its own run is
counted: a person, Tico's own features (an unchecked ❓), and a bot acting with a person's rights (the Assistant,
Agent Ops, the Tools Owner: `VIA`) never are.
"""

import json
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    import sqlite3

CAP = 3
ACTIONS = ("task.create", "question.marked")
TOO_MANY = (
    "This run already asked people for {cap} things. Put the rest in one task or one message to the person "
    "instead of opening more: each one lands in their Needs you."
)


def _h() -> Any:
    from . import hubdb

    return hubdb


def asked(conn: "sqlite3.Connection", bot: str, run: str, since: str) -> set[str]:
    """What `bot`'s run `run` has asked of people so far: the tasks it filed for a person and the ❓ it marked for one,
    a ❓ counted as the task it is on (its room when it is on none)."""
    H = _h()
    found: set[str] = set()
    for row in conn.execute(
        f"SELECT action, target, detail FROM events WHERE actor=? AND action IN ({','.join('?' * len(ACTIONS))}) "
        "AND created_at>=?",
        (bot, *ACTIONS, since),
    ):
        detail = json.loads(row[2] or "{}")
        fields = cast("dict[str, Any]", detail) if isinstance(detail, dict) else {}
        if fields.get("attempt_id") != run:
            continue
        if row[0] == "task.create" and H.is_human(fields.get("owner")):
            found.add(str(row[1]))
        elif row[0] == "question.marked" and H.is_human(fields.get("to")):
            found.add(str(fields.get("task") or fields.get("room") or row[1]))
    return found


def check(conn: "sqlite3.Connection", actor: str, person: object, key: str | None = None) -> None:
    """Refuse (429) a bot's run that would ask a person for a new thing past CAP. `key`: the task a ❓ is on (its room
    when it is on none), which adds nothing when the run filed it or asked there already."""
    H = _h()
    run = H.RUN.get()
    if not run or not H.is_bot(actor) or actor == H.TICO_ACTOR or H.VIA.get() or not H.is_human(person):
        return
    attempt = conn.execute("SELECT bot_id, created_at FROM attempts WHERE id=?", (run,)).fetchone()
    if not attempt or H.bot_actor(attempt[0]) != actor:
        return
    already = asked(conn, actor, run, str(attempt[1]))
    if (key and key in already) or len(already) < CAP:
        return
    from .store import Problem

    raise Problem("too_many_asks", TOO_MANY.format(cap=CAP), 429)
