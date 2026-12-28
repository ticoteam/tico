# pyright: strict
"""Something Tico or a bot needs a person to do, filed as a question to them (docs/tasks.md, "Needs you").

    ask(conn, by, person, title, body, question, why, bot=..., asker=..., **create) -> the task

A plain task given to a person lands in their Tasks and nowhere they are told. So a feature that needs a person to act files a task owned by the bot that
owns the feature (`bot`), and that bot asks the person `question` on it, with `why` it matters: its comment on the
task's chat that @mentions them (`mention`). The person finds it in their Inbox, and their reply reaches the bot. With no
such bot here (none named, removed or archived) the task is the person's own. Only bots write questions, never Tico
(`author`): the bot that holds the task or filed it asks when it can run, else Agent Ops, the built-in bot that owns
Tico's own notices.

The question is the message's first line, short and plain: it says what is asked, with no paths or hashes
(hubdb_text.plain_ask_refusal); the why follows it, and the task's body keeps the detail. It is worded so that
whichever bot asks can say it. A line or why that would fail that check (a name with a path in it) is replaced by a
plain one (`shaped`).
"""

import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from . import hubdb_core, hubdb_text

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]

_core: Any = hubdb_core
is_bot: Callable[[object], bool] = _core.is_bot
is_human: Callable[[object], bool] = _core.is_human

LINE_MAX = 140  # the question line, as the person's Inbox shows it whole
WHY_MAX = 200  # the why line under the question
# What a feature's question says when its own words would fail the ask checks (`shaped`).
PLAIN_ASK = "Can you take a look at this?"
PLAIN_WHY = "Only a person can act on it."
# Why a bot's task for a person asks them, in the words of the bot that asks (app.py, POST /api/v2/tasks).
HANDED_WHY = "I need a person to do this before I can carry on."
ASKS = "asks"  # the refs key of a comment that asks a person (`mention`): who it asks
# Set while `mention` writes its comment: `refs.asks`, and a `refs.shows` naming a browser, are the server's alone
# (hubdb.check_message_refs), since an open ask lets its person into that browser (browser_commands.asks_person).
ASKING: ContextVar[bool] = ContextVar("person_asks_asking", default=False)
BROWSER_SHOWS = "browser:"

log = logging.getLogger(__name__)


def _h() -> Any:
    from . import hubdb

    return hubdb


def gated(who: Any, assistant_bot: str = "") -> bool:
    """Whether `who` is a bot acting as itself (or through Agent Ops on a bot's request): people, their Assistant
    acting for them (`via`), Agent Ops acting for a person, and Tico are not gated."""
    H = _h()
    return bool(
        getattr(who, "role", None) == "bot"
        and getattr(who, "via", None) in (None, "", "botops")
        and str(getattr(who, "actor", "")).startswith("bot:")
        and H.actor_id(who.actor) != assistant_bot
    )


def manager_of(conn: "sqlite3.Connection", bot_actor: str) -> tuple[str | None, str]:
    """The bot's manager from the org chart (`bot_config.reports_to`): (actor, name), or (None, '') when it has none
    or names a bot this company no longer has."""
    H = _h()
    row: Any = conn.execute("SELECT reports_to FROM bot_config WHERE bot=?", (H.actor_id(bot_actor),)).fetchone()
    target = str((row["reports_to"] if row else "") or "")
    if not target:
        return None, ""
    actor = str(target if H.actor_kind(target) else H.bot_actor(target))
    if is_bot(actor):
        found: Any = H.bot(conn, H.actor_id(actor))
        return (actor, str(found.get("display_name") or H.actor_id(actor))) if found else (None, "")
    return actor, str(H.person_name(conn, H.actor_id(actor)) or H.actor_id(actor))


def owner_bot(conn: "sqlite3.Connection", bot: str | None) -> str | None:
    """`bot` as an actor when it is a bot this company has, set up and not archived, else None."""
    if not bot or not is_bot(bot):
        return None
    H = _h()
    found: Any = H.bot(conn, H.actor_id(bot))
    if not found or found.get("state") in (None, "planned", "archived"):
        return None
    return str(H.bot_actor(H.actor_id(bot)))


def agent_ops() -> str:
    """Agent Ops, the built-in bot that owns Tico's own notices to a person, as an actor."""
    return "bot:" + str(_h().FLEET_MAINTAINER)


def author(conn: "sqlite3.Connection", *bots: str | None) -> str | None:
    """Who writes a feature's question to a person: only bots write questions, never Tico. The first of `bots` that can
    run now, else Agent Ops when it can; else the first of them, Agent Ops last, that is here at all (paused, or not set up
    yet: its question waits like any other). None when the company has no such bot."""
    from . import task_wakes

    named = [str(b) for b in bots if b and is_bot(b)]
    here = [b for b in (*named, agent_ops()) if _here(conn, b)]
    ready = next((b for b in here if task_wakes.cannot_run(conn, b) is None), None)
    return ready or next(iter(here), None)


def _here(conn: "sqlite3.Connection", bot: str | None) -> bool:
    """Whether `bot` is a bot of this company that is not archived."""
    H = _h()
    found: Any = H.bot(conn, H.actor_id(bot)) if bot and is_bot(bot) else None
    return bool(found) and found.get("state") != "archived"


def ask(
    conn: "sqlite3.Connection",
    by: str,
    person: str,
    title: str,
    body: str,
    question: str,
    why: str,
    *,
    bot: str | None = None,
    asker: str | None = None,
    refs: Row | None = None,
    **create: Any,
) -> Row:
    """File `title` as a task owned by `bot` (when it is here, else by `person`) and ask `person` `question` on it, with
    `why` it matters. The bot that asks: `asker` when it is here (the bot acting now, whose words the question is, or
    Agent Ops for a notice no other bot should write), else `author` of the task's bot and `by`; with no bot here at all,
    the task is left without a question, in the person's Tasks. `create` goes to hubdb.task_create as it is (due, private, labels, ...). Returns
    the task as hubdb.task_create gives it, read again after the ask."""
    H = _h()
    target = str(H.resolve_actor(conn, person) or person)
    owner = owner_bot(conn, bot) or target
    create.setdefault("lint", False)
    made: Row = H.task_create(conn, by, title, body, owner, **create)
    if made.get("reused"):
        return made
    writer = asker if _here(conn, asker) else author(conn, owner if is_bot(owner) else None, by)
    if not writer:
        log.warning("No bot here to ask %s about task %s; it stays in their Tasks", target, made["id"])
        return made
    ask_on(conn, writer, made, target, question, why, refs=refs)  # `refs`: more marks on the question's comment
    return H.task(conn, made["id"]) or made


def ask_on(
    conn: "sqlite3.Connection",
    asker: str,
    task: Row,
    person: str,
    question: str,
    why: str,
    *,
    refs: Row | None = None,
) -> str:
    """`asker`, a bot, asks `person` `question` on `task`, with `why` it matters: its comment on the task's chat that
    @mentions them (`mention`). A person who may not read a private task is let in first, as an OK filed for a person is
    (task_asks.ask_ok). Returns the comment's id."""
    if not is_bot(asker):
        raise ValueError("only bots write questions")  # Tico never does (`author`)
    line, said = shaped(question, why)
    asked = mention(conn, asker, str(task["id"]), person, f"{line}\n\n{said}", let_in=True, refs=refs)
    return str(asked["id"])


def mention(
    conn: "sqlite3.Connection",
    asker: str,
    task_id: str,
    person: str,
    text: str,
    *,
    let_in: bool = False,
    refs: Row | None = None,
) -> Row:
    """`asker` writes `text` to `person` on the task's chat, @mentioning them: an open @ in their Inbox's Threads until
    they reply. It wakes no bot. `let_in`: a person who may not read a private task is made a reader first, as an OK
    filed for a person is (task_asks.ask_ok); otherwise they are refused (task_calls.bring_in), and the task stays
    closed to them. `refs`: more marks on the comment, beside `refs.asks` (ASKS), the person it asks. Returns the
    comment."""
    from . import task_calls

    H = _h()
    row: Row | None = H.task(conn, task_id)
    if row is None:
        H.refuse(conn, asker, "not-found", f"no task {task_id}")
    assert row is not None
    if let_in and H.task_private(conn, row) and not H.task_private_readable(conn, person, row):
        H.task_reach(conn, asker, row, person)
        row = H.task(conn, task_id) or row  # its readers now name them
    calls: Any = task_calls
    calls.bring_in(conn, asker, row, person)
    marks: Row = {**(refs or {}), ASKS: person}
    # The @ in its words is for the reader: the comment mentions `person` alone, by `refs.asks`
    # (thread_record.asked_of), never whoever else those words would name.
    with asking():
        said: Row = H.task_comment(
            conn, asker, task_id, f"@{H.actor_id(person)} {text}", wake=False, checked=False, extra_refs=marks
        )
    return said


@contextmanager
def asking() -> Generator[None]:
    """The server writing an ask (`mention`): the only writer hubdb.check_message_refs lets set `refs.asks`."""
    token = ASKING.set(True)
    try:
        yield
    finally:
        ASKING.reset(token)


def forged(refs: Any) -> bool:
    """Whether a message's `refs` would mark an ask that no `mention` is writing: `asks`, or a `shows` that names a
    browser."""
    if not isinstance(refs, dict) or ASKING.get():
        return False
    shows: Any = refs.get("shows")
    browser = isinstance(shows, list) and any(str(s).startswith(BROWSER_SHOWS) for s in shows)  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    return ASKS in refs or browser


def _waits_on(conn: "sqlite3.Connection", person: str, task_id: str | None) -> bool:
    """Whether an ask can still wait on `person`: they are a person still here who can act, and the task it is on
    (when it is on one) is open and theirs to read."""
    from . import task_requirements

    if not task_requirements.active_person(conn, person):
        return False
    if not task_id:
        return True
    H = _h()
    row: Any = H.task(conn, task_id)
    if not row or row.get("status") != "open":
        return False
    return not H.task_private(conn, row) or bool(H.task_private_readable(conn, person, row))


def open_mention(conn: "sqlite3.Connection", message_id: str) -> bool:
    """Whether a comment `mention` wrote still waits on the person it asks: not deleted or withdrawn, they have posted
    nothing in its chat since, and it can still wait on them (`_waits_on`: still here, its task open and theirs to
    read)."""
    found: Any = conn.execute(
        "SELECT m.conversation_id, m.created_at, json_extract(m.refs, '$.' || ?), "
        "COALESCE(c.task_id, json_extract(m.refs, '$.task')) FROM messages m "
        "LEFT JOIN conversations c ON c.id = m.conversation_id "
        "WHERE m.id=? AND m.deleted_at IS NULL AND m.withdrawn_at IS NULL AND json_valid(m.refs)",
        (ASKS, message_id),
    ).fetchone()
    if not found or not found[2]:
        return False
    answered = conn.execute(
        "SELECT 1 FROM messages WHERE conversation_id=? AND sender_id=? AND created_at>? AND deleted_at IS NULL LIMIT 1",
        (found[0], found[2], found[1]),
    ).fetchone()
    return answered is None and _waits_on(conn, str(found[2]), str(found[3]) if found[3] else None)


def open_on_task(conn: "sqlite3.Connection", task_id: str) -> bool:
    """Whether a comment on the task's chat that asks a person (`mention`) still waits on them (`open_mention`)."""
    return bool(open_asked(conn, task_id))


def open_asked(conn: "sqlite3.Connection", task_id: str) -> set[str]:
    """The people a comment on the task's chat asks (`mention`) that still waits on them: none of theirs since, and
    they can still act on it (`_waits_on`)."""
    people: Any = conn.execute(
        "SELECT DISTINCT json_extract(m.refs, '$.' || ?) FROM tasks t JOIN messages m "
        "ON m.conversation_id = t.conversation_id WHERE t.id=? AND t.status='open' "
        "AND m.deleted_at IS NULL AND m.withdrawn_at IS NULL AND json_valid(m.refs) "
        "AND json_extract(m.refs, '$.' || ?) IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM messages r WHERE r.conversation_id = m.conversation_id "
        "AND r.sender_id = json_extract(m.refs, '$.' || ?) AND r.created_at > m.created_at AND r.deleted_at IS NULL)",
        (ASKS, task_id, ASKS, ASKS),
    ).fetchall()
    return {str(p[0]) for p in people if _waits_on(conn, str(p[0]), task_id)}


def asking_bots(conn: "sqlite3.Connection", conversation_id: str, person: str, exclude: str | None = None) -> list[str]:
    """The bots whose comments in this chat ask `person` (`mention`) and still wait on them (`open_mention`): what a
    post of theirs there answers, so it reaches those bots as a Reply to them would (thread_record.plan). `exclude`:
    the post being delivered, which is not an answer to itself."""
    rows: Any = conn.execute(
        "SELECT m.id, m.sender_id FROM messages m WHERE m.conversation_id=? AND m.id<>? AND m.sender_id LIKE 'bot:%' "
        "AND m.deleted_at IS NULL AND m.withdrawn_at IS NULL AND json_valid(m.refs) "
        "AND json_extract(m.refs, '$.' || ?)=? AND NOT EXISTS "
        "(SELECT 1 FROM messages r WHERE r.conversation_id = m.conversation_id AND r.sender_id=? AND r.id<>? "
        "AND r.created_at > m.created_at AND r.deleted_at IS NULL) ORDER BY m.created_at, m.id",
        (conversation_id, exclude or "", ASKS, person, person, exclude or ""),
    ).fetchall()
    task: Any = conn.execute("SELECT task_id FROM conversations WHERE id=?", (conversation_id,)).fetchone()
    if not rows or not _waits_on(conn, person, str(task[0]) if task and task[0] else None):
        return []
    return list(dict.fromkeys(str(r[1]) for r in rows))


def replied(conn: "sqlite3.Connection", message: Row, room: Row, person: str) -> None:
    """A person's `message` in `room` answers each comment `mention` wrote to them there since they last posted: on a
    task's chat that is progress, so the never-stuck ladder starts again, and a bot's snooze of the task, which waited
    for it, ends."""
    task_id = room.get("task_id")
    if not task_id:
        return
    asked: Any = conn.execute(
        "SELECT 1 FROM messages m WHERE m.conversation_id=? AND m.id<>? AND m.deleted_at IS NULL "
        "AND m.withdrawn_at IS NULL AND json_valid(m.refs) AND json_extract(m.refs, '$.' || ?)=? AND NOT EXISTS (SELECT 1 FROM messages r WHERE "
        "r.conversation_id = m.conversation_id AND r.sender_id=? AND r.id<>? AND r.created_at > m.created_at "
        "AND r.deleted_at IS NULL) LIMIT 1",
        (room["id"], message["id"], ASKS, person, person, message["id"]),
    ).fetchone()
    if asked is None:
        return
    from . import task_engine

    engine: Any = task_engine
    row: Row = engine.task(conn, str(task_id)) or {}
    snoozed: Any = row.get("snooze")
    if snoozed and _h().is_bot(snoozed["by_id"]):
        engine.unsnooze(conn, str(task_id), person, "Replied", consequence="reply")
    engine.changed(conn, str(task_id), person)


def shaped(question: str, why: str) -> tuple[str, str]:
    """`question` and `why` as one line each that the ask check passes (hubdb_text.plain_ask_refusal): a line past
    LINE_MAX is cut at a word; one that still fails (a path or an id in a name) is PLAIN_ASK, and a failing why is
    PLAIN_WHY."""
    line = " ".join(str(question or "").split())
    if len(line) > LINE_MAX:
        line = line[: LINE_MAX - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "\u2026"
    said = " ".join(str(why or "").split())
    if len(said) > WHY_MAX:
        said = said[: WHY_MAX - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "\u2026"
    if hubdb_text.plain_ask_refusal(line):
        log.warning("A feature's question failed the ask checks; asked in plain words instead")
        line = PLAIN_ASK
    if not said or hubdb_text.plain_ask_refusal(f"{PLAIN_ASK}\n{said}"):
        said = PLAIN_WHY
    return line, said


def task_for(
    conn: "sqlite3.Connection",
    by: str,
    title: str,
    body: str,
    owner: str,
    *,
    question: str,
    why: str,
    bot: str | None = None,
    asker: str | None = None,
    **create: Any,
) -> Row:
    """hubdb.task_create for a feature that files work for `owner`: for a person, `ask` (the task, with its question to
    them, in their Inbox); for a bot, the plain task, as before."""
    if is_human(owner):
        return ask(conn, by, owner, title, body, question, why, bot=bot, asker=asker, **create)
    return _h().task_create(conn, by, title, body, owner, **create)


def first_sentence(text: str) -> str:
    """The first sentence of `text`, for a why (WHY_MAX)."""
    said = " ".join(str(text or "").split())
    end = said.find(". ")
    return (said[: end + 1] if end > 0 else said)[:WHY_MAX]
