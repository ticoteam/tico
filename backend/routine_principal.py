# pyright: strict
"""The person a turn of their own message routine acts as on their own mail, and on nothing else.

A routine a person owns runs its turns on the shared Assistant (backend/automation_actions.py `start_turn`, `who`
`assistant:<person>`). Such a turn is not the person's chat (backend/auth.py `assistant_principal`): it keeps the
bot's identity everywhere, except on the mail routes below, where it acts as its person with `via`
"assistant_routine" so it reads, organizes and drafts in their own mailbox. That principal holds strictly less than
the person's Assistant chat:
- only the person's own personal mailbox, never a shared inbox or a mailbox shared with them
  (backend/modules/channels/mail/mailbox_access.py `Principal.own_only`);
- read, search, organize (labels, archive, read, star, unsubscribe) and drafts; never a send (the routine's own Reply
  step sends, through the send gate), never a Tico file attached to a draft, never a change to who uses a mailbox;
- any other route of the mail family is refused with 403;
- two reads outside it (`reads`): the person's own learned lines (their mail voice and preferences, never the company
  layer: backend/learned.py) and the one routine that started the turn, never another of theirs and never a write;
- every other route stays the bot's own.

The turn's task is tied to its routine when Tico files it (`bind`, an event only the server writes), and each request
checks all of it again (`binding`): the binding, the task still the Assistant's private turn for that person, the
routine still theirs and not deleted. backend/auth.py adds the live lease and the person's standing.
"""

import re
import sqlite3
from typing import Any

from .store import H as _H
from .store import Problem

H: Any = _H  # untyped module

VIA = "assistant_routine"
# event: actor Tico, target the turn's task, detail {automation, run, person}; written once per turn, at `start_turn`.
BINDING = "assistant.routine_turn"

# The mail family: a bound routine turn is its person here, inside ROUTES, or refused.
SCOPE = ("/api/v2/mail/", "/api/v2/email/", "/api/v2/mailboxes")
_ROUTES = (
    ("GET", r"/api/v2/mail/(?:access|mailboxes|messages|labels|drafts)"),
    ("GET", r"/api/v2/mail/(?:messages|threads|drafts)/[^/]+"),
    ("GET", r"/api/v2/mail/messages/[^/]+/attachments(?:/[^/]+)?"),
    ("POST", r"/api/v2/mail/messages/organize"),
    ("POST", r"/api/v2/mail/messages/[^/]+/unsubscribe"),
    ("POST", r"/api/v2/mail/drafts"),
    ("PATCH", r"/api/v2/mail/drafts/[^/]+"),
    ("POST", r"/api/v2/mail/lint"),  # a check of a draft's words: it writes nothing
)
ROUTES = tuple((method, re.compile(pattern)) for method, pattern in _ROUTES)
# Outside the mail family, the reads a bound routine turn makes as its person; any other method or path stays the bot's.
LEARNED = "/api/v2/assistant/learned"
AUTOMATION = "/api/v2/automations/"
REFUSED = (
    "A routine turn of the Assistant reads, organizes and drafts in its person's own mailbox and does nothing else "
    "with mail; sending is the routine's Reply step"
)


def bind(c: sqlite3.Connection, task_id: str, automation_id: str, run_id: str, person_id: str) -> None:
    """Tie a turn's task to the person-owned routine that filed it. Only `start_turn` calls this, after checking that
    the routine is that person's own."""
    H.event(
        c,
        H.TICO_ACTOR,
        BINDING,
        task_id,
        {"automation": str(automation_id), "run": str(run_id), "person": str(person_id)},
    )


def in_scope(path: str) -> bool:
    return str(path or "").startswith(SCOPE)


def allowed(method: str, path: str) -> bool:
    return any(method == m and pattern.fullmatch(path) for m, pattern in ROUTES)


def may_read(method: str, path: str) -> bool:
    """Whether a request outside the mail family could be one of a routine turn's own reads (`reads`), before any lookup."""
    return method == "GET" and (path == LEARNED or path.startswith(AUTOMATION))


def reads(method: str, path: str, automation: str) -> bool:
    """A routine turn's own reads as its person: their learned lines, and the routine (`automation`) that started it."""
    return method == "GET" and bool(automation) and path in (LEARNED, AUTOMATION + automation)


def gate(method: str, path: str) -> None:
    if not allowed(method, path):
        raise Problem("forbidden", REFUSED, 403)


def binding(c: sqlite3.Connection, task_id: str | None) -> tuple[str, str]:
    """(person id, automation id) a routine turn's task acts for now, or ("", "") when anything does not hold: exactly
    one binding Tico wrote, the task still the Assistant's private turn with that person as its requester, and the
    routine still theirs and not deleted."""
    none = ("", "")
    if not task_id:
        return none
    found = c.execute(
        "SELECT DISTINCT json_extract(detail,'$.automation') AS automation, json_extract(detail,'$.person') AS person "
        "FROM events WHERE actor=? AND action=? AND target=? LIMIT 2",
        (H.TICO_ACTOR, BINDING, task_id),
    ).fetchall()
    if len(found) != 1:
        return none
    automation, pid = str(found[0]["automation"] or ""), str(found[0]["person"] or "")
    if not automation or not pid:
        return none
    task: dict[str, Any] | None = H.task(c, task_id)
    if (
        not task
        or task["owner_id"] != H.assistant_actor(c)
        or not H.task_private(c, task)
        or task["requester_id"] != H.human_actor(pid)
    ):
        return none
    row = c.execute("SELECT owner_id, deleted_at FROM automations WHERE id=?", (automation,)).fetchone()
    if not row or row["deleted_at"] or row["owner_id"] != "person:" + pid:
        return none
    return pid, automation
