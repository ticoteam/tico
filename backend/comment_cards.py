# pyright: strict
"""The cards a person's comment on a task gets when it asks a bot for what the comment cannot lend (spec "A person's
comment can close or move their task", v2, criteria 5, 7 and 12 to 15). The server makes each card itself, from the
call the bot made citing that comment (backend/comment_lend.py) and the comment it verified; a bot's own words never
make one. The card goes in the task's own thread, never somewhere else:

- an OK card, when the commenter could not do the change themselves (their Close button would not show), or could not
  close every open sub-task a close would close too: for exactly one person who could (`pick`);
- a Confirm card for the commenter, when they could do it but it is "always a click": a close that would close open
  sub-tasks too ("Close all" or "Keep open"), anything outside the task's own state that a card can carry (a delete on
  the Confirm card list, route_policy.is_proposable), and what only the person does themselves (`OWN`: an OK, which is
  how a bot's send waits for a person too, or a spend): that card's tap is the person's own click, the route's own
  checks and all;
- for an OK bound to exactly what was asked (`BOUND`), which is given only once its person has opened its preview, a
  card under the comment for the person it is asked of that opens that ask, where its preview and Approve are
  (`ok_note`): the OK's own checks all stay, and no card skips the opening.

Each card names the commenter, quotes the comment and says the exact action; tapping it runs that action as the tapper's
own click (backend/assistant.py confirm), with their rights checked at the tap. What the thread and the calling bot read
names only the task and the comment, which they read already; the sub-tasks and the file by name are on the card itself,
which only its owner opens (`listed`). A close's card closes exactly the sub-tasks it listed (TaskMove.closes_too)."""

from collections.abc import Callable
import json
import re
from typing import Any

from .store import H, Problem

Row = dict[str, Any]
# A comment's words on a card: enough to recognise it, never the whole of a long one.
QUOTE = 160
CLOSE_ALL, KEEP_OPEN = "Close all", "Keep open"
# A comment card's origin (assistant.create_proposal): a card, or one whose tap is the person's own click (`OWN`).
KIND, OWN_KIND = "comment_card", "comment_own"


def pick(row: Row, commenter: str, team_owner: str | None, could: Callable[[str], bool]) -> str | None:
    """The one person an OK card goes to: the task's requester, else its person owner, else the team's owner, each only
    if they `could` do the change themselves. Never the commenter, never a bot; None when no one is left."""
    for actor in (row.get("requester_id"), row.get("owner_id"), team_owner):
        if actor and H.is_human(actor) and actor != commenter and could(actor):
            return str(actor)
    return None


def open_under(c: Any, task_id: str) -> list[Row]:
    """The open tasks a close of `task_id` would close too, however deep (task_engine._close_under): one whose work
    already merged stays open, so it is not listed."""
    from . import stage_effects

    found: list[Row] = []
    for child, status in c.execute(
        "SELECT t.id, t.status FROM links l JOIN tasks t ON t.id=l.to_task_id WHERE l.from_task_id=? "
        "ORDER BY l.created_at, l.id",
        (task_id,),
    ).fetchall():
        if status == "open" and stage_effects.merged_work(c, child):  # pyright: ignore[reportUnknownMemberType] - untyped stage_effects
            continue
        if status == "open":
            found.append(H.task(c, child))
        found.extend(open_under(c, child))
    return found


def closes(c: Any, row: Row, path: str, body: Row) -> bool:
    """Whether a task-state call closes the task: `to` closed, or the task's Closed stage by its id or name."""
    if not path.rstrip("/").endswith("/move") or body.get("to_pipeline"):
        return False
    to = str(body.get("to") or "").strip()
    if to.lower() == "closed":
        return True
    from . import task_engine

    return any(
        s["kind"] == "closed" and (s["id"] == to or str(s["name"]).lower() == to.lower())
        for s in task_engine.stages(c, row["pipeline_id"])  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType] - untyped task_engine
    )


def plan(
    c: Any,
    row: Row,
    commenter: str,
    path: str,
    body: Row,
    team_owner: str | None,
    could: Callable[[str, Row], bool],
) -> tuple[str, str, list[Row]] | None:
    """Which card a lent task-state call gets instead of running: ("ok", the person picked, the open sub-tasks) when the
    commenter could not do all of it, ("confirm", the commenter, the open sub-tasks) for a close that would close open
    sub-tasks they could all close, or None: the call runs as the commenter. ("ok", "", ...) when no one could do it."""
    from . import comment_lend

    closing = closes(c, row, path, body)
    below = open_under(c, row["id"]) if closing else []
    every = [row, *below]
    if all(could(commenter, t) for t in every):
        # A comment's own close never reaches past its task (comment_lend.recheck), even to a sub-task whose work merged
        # and so stays open: that close is the commenter's tap too.
        held = closing and bool(comment_lend.open_under(c, row["id"]))
        return ("confirm", commenter, below) if below or held else None
    return "ok", pick(row, commenter, team_owner, lambda actor: all(could(actor, t) for t in every)) or "", below


def quote(text: Any) -> str:
    """The comment's words, on one line, cut at a word."""
    from .assistant import preview

    return str(preview(text, QUOTE))  # pyright: ignore[reportUnknownArgumentType] - untyped assistant.preview


def listed(below: list[Row], file: str = "") -> list[dict[str, str]]:
    """What the card lists for its owner alone (assistant.action_view): each open sub-task a close closes too, or the
    file by name. Never in the thread's line or the calling bot's answer, which may not read them."""
    return [{"field": "Closes too", "new": str(t["title"])} for t in below] + (
        [{"field": "File", "new": file}] if file else []
    )


def task_action(c: Any, row: Row, path: str, body: Row, below: list[Row]) -> tuple[str, str]:
    """What a task-state call does, in words (`close "Launch note" and its 2 open sub-tasks: ...`), and the card's
    button."""
    title = f'"{row["title"]}"'
    verb = path.rstrip("/").rsplit("/", 1)[-1]
    if closes(c, row, path, body):
        if below:
            n = len(below)
            return f"close {title} and its {n} open sub-task{'s' if n > 1 else ''}", CLOSE_ALL
        return f"close {title}", "Close"
    if verb == "move":
        if body.get("to_pipeline"):
            stage = f" ({body['to']})" if body.get("to") else ""
            return f"move {title} to the pipeline {body['to_pipeline']}{stage}", "Move"
        return f"move {title} to {body.get('to')}", "Move"
    if verb == "done":
        return f"mark {title} done", "Mark done"
    if verb == "snooze":
        until = body.get("until")
        return f"snooze {title}" + (f" until {until}" if until else " with no date"), "Snooze"
    if verb == "unsnooze":
        return f"bring {title} back from its snooze", "Bring back"
    owner = str(body.get("owner") or "")  # the last a comment lends (comment_lend.ROUTES): a new owner
    return f"give {title} to {H.actor_name(c, owner) if ':' in owner else owner}", "Reassign"


# An ask's answer: an OK is only ever the person's own click (task_asks.NOT_YOURS), so its card's tap is exactly that.
ANSWER = re.compile(r"/api/v2/tasks/[^/]+/asks/[^/]+/answer")
# What only the person does themselves that a comment may still ask for: an OK (a bot's letter or outside send waits on
# one), a send of a letter or a spend on market research. Its card is the commenter's alone, and its tap is their own
# click: the route sees them as if they had clicked it there (backend/auth.py), so its own checks all apply.
OWN = re.compile(ANSWER.pattern + r"|/api/v2/letters/[^/]+/send|/api/v2/market/spend/research")
# An OK bound to exactly what was asked: given only after the person opens it (task_asks.preview), so never on a Confirm
# card. Its card opens the ask itself (`ok_note`).
BOUND = re.compile(r"/api/v2/tasks/[^/]+/asks/[^/]+/ok")
# The reference a bound OK's card carries in its thread line: written by the server alone (hubdb.check_message_refs).
OK_REF = "comment_ok"
FILE = re.compile(r"/api/v2/files/([^/]+)")
LETTER = re.compile(r"/api/v2/letters/([^/]+)/send")
# One file's row as files.file_visible checks it: every column of bot_files, none of them large text.
FILE_ROW = (
    "SELECT id, bot_id, scope, identity, title, kind, mime, locator, url, provider, current_version, state, task_id, "
    "conversation_id, first_activity_at, last_activity_at, archived, parent_id FROM bot_files WHERE id=?"
)
LISTED = ("Closes too", "File", "To", "Research")  # the diff fields a card lists for its owner alone


def other_action(
    c: Any, auth: Any, owner: Any, method: str, path: str, body: Row, said: str
) -> tuple[str, list[dict[str, str]]]:
    """What a call outside the task's own state does, in words (the server's own line for it, assistant.describe), and
    what it acts on by name, for the card's owner only (`listed`): the file, the letter's recipient, the research. A
    file or a letter is named only when `owner` may read it themselves, through that item's own read check."""
    if method == "POST" and ANSWER.fullmatch(path):
        said = "Answer OK" if str(body.get("value") or "").strip().lower() == "ok" else "Answer the ask"
    detail: list[dict[str, str]] = []
    if found := FILE.fullmatch(path.rstrip("/")):
        from . import files

        rows: Any = files.visible_rows(c, auth, owner, FILE_ROW, (found.group(1),))  # pyright: ignore[reportUnknownMemberType] - untyped files.visible_rows
        named = next(iter(rows), None)
        detail = listed([], str(named["title"])) if named else []
    elif letter := LETTER.fullmatch(path.rstrip("/")):
        from . import channel_hooks

        said = "Send a letter"
        try:
            sent: Row = channel_hooks.mail().letter(c, auth, owner, letter.group(1))
        except Problem:
            sent = {}  # not theirs to read (letters.get): the card says only that it sends a letter
        to: Row = json.loads(sent["recipient"]) if sent.get("recipient") else {}
        named_to = ", ".join(str(to[k]) for k in ("name", "city") if to.get(k))
        detail = [{"field": "To", "new": named_to}] if named_to else []
    elif path.rstrip("/").endswith("/market/spend/research"):
        said = "Spend on market research"
        detail = [{"field": "Research", "new": str(body.get("description") or "")}]
    return said[:1].lower() + said[1:], detail


def words(c: Any, kind: str, to: str, commenter: str, comment: Row, action: str, below: list[Row]) -> tuple[str, str]:
    """The card's question (its description) and the line everyone in the thread reads (its message). Both name the
    commenter, quote the comment and say the exact action."""
    name, said = H.actor_name(c, commenter), quote(comment.get("body"))
    act = action[:1].upper() + action[1:]
    if kind == "ok":
        why = "can't close every open sub-task under it" if below else "can't do this themselves"
        question = f'{name} asked in a comment: "{said}", and {why}. {act}?'
        return question, f"For {H.actor_name(c, to)}: {question} Tapping it does it as you."
    question = f'You asked in a comment: "{said}". {act}?'
    return question, f'For {name}: {name} asked in a comment: "{said}". {act}? Nothing changes until they tap.'


def told(c: Any, to: str, card: Row) -> Row:
    """The answer the bot gets instead of the call's: the card is in the task's thread, nothing changed yet. Only what
    the thread reads too: never the card's own list (`listed`) or its call."""
    action = card["action"]
    return {
        "proposed": True,
        "needs_confirm": True,
        "action": {k: action[k] for k in ("id", "status", "summary", "description")},
        "message_id": card.get("message_id"),
        "detail": f"Nothing changed yet: {H.actor_name(c, to)} has a card in this task's thread to do it with one tap. "
        "Say so in one line; never send anyone elsewhere to do it.",
    }


def asked_of(c: Any, task_id: str, requirement_id: str) -> str | None:
    """The person an OK bound to exactly what was asked on `task_id` waits on now, resolved as giving it resolves them
    (task_asks.give_ok: task_requirements.person_of, which skips anyone who left or cannot sign in), while it still
    waits. None for an OK with no exact content (no grant), one on another task, given, withdrawn or gone, or one that
    waits on nobody who is here."""
    from . import task_asks
    from . import task_requirements as R

    found = task_asks.grant(c, requirement_id)
    if not found or task_asks.task_of(c, requirement_id) != task_id:
        return None
    state, requirement, visit = task_asks._state(c, found)  # pyright: ignore[reportPrivateUsage] - the state give_ok reads
    if state != task_asks.WAITING or not requirement or not visit or visit.get("left_at") or found.get("revoked_at"):
        return None
    person = R.person_of(c, requirement, str(visit["id"])) or ""
    return person if person.startswith("human:") else None


def ok_note(c: Any, row: Row, comment: Row, requirement_id: str) -> Row | None:
    """The card for an OK bound to exactly what was asked that a person's comment asked a bot to give: a line from Tico
    under the comment, in the task's own thread, for the person the OK is asked of, that opens the ask (its preview and
    Approve) for them. Nothing is given: they open it and approve it themselves. One per comment and OK: a retry is the
    same line. None when the OK no longer waits on a person."""
    to = asked_of(c, str(row["id"]), requirement_id)
    if not to or not row.get("conversation_id"):
        return None
    same = c.execute(
        "SELECT id FROM messages WHERE conversation_id=? AND in_reply_to=? "
        f"AND json_extract(refs, '$.{OK_REF}.requirement')=?",
        (row["conversation_id"], comment["id"], requirement_id),
    ).fetchone()
    name, said = H.actor_name(c, comment["sender_id"]), quote(comment.get("body"))
    if same:
        message_id = str(same[0])
    else:
        who = "You" if to == comment["sender_id"] else name
        line = (
            f'For {H.actor_name(c, to)}: {who} asked in a comment: "{said}". That OK is on exactly what was asked, so '
            "it is given from its preview: open it here and approve it. Nothing is approved until then."
        )
        message = H._write_message(  # pyright: ignore[reportPrivateUsage] - the server's own card: no caller's refs
            c,
            H.TICO_ACTOR,
            to,
            line,
            H.conversation(c, row["conversation_id"]),
            "notice",
            {OK_REF: {"task": row["id"], "requirement": requirement_id, "to": to}},
            comment["id"],
            None,
            delivered_at=H.now(),
        )
        message_id = str(message["id"])
    return {
        "proposed": False,
        "needs_confirm": True,
        "message_id": message_id,
        "detail": f"Nothing changed yet: {H.actor_name(c, to)} has the OK in this task's thread, under the comment, to "
        "open and approve. Say so in one line; never send anyone elsewhere to do it.",
    }
