"""A person's marks on their own Inbox items (`inbox_marks`): the exceptions to the derived Inbox (backend/inbox.py).

One row per person and item (`item_ref`): a snooze until a time, a Done, and a pin. A snooze and a Done hold only while
the item is the version they were made on (`at_version`): a new message, a new ask or new mail brings it back. A pin
puts the item in the Inbox's main list whatever a rule or a model would hide. Nothing else of an item is kept: the
items are read from the tasks, the threads and the mail each time.

    PUT /api/v2/inbox/marks  {item_ref, state?, until?, expected_version?, pinned?}

Only the person, for themselves, or their own Assistant acting for them (ask_snoozes.person); who made the mark (`by`)
comes from the signed-in principal alone. The item's lane is the server's (`resolve`: the item is looked up where it
lives, never read off its ref), and it must be one the person may read now, checked inside the write. A state is set
only on the version the caller saw (`expected_version`, 409 when it moved). Done is for a thread alone (an open @ there
stays open until the person replies, so Done is how it leaves); a task's ask is answered, never Done, and mail is read
or archived in Gmail, so both refuse it (422). A Needs-you ask's snooze is backend/ask_snoozes.py's, the same row.

`collect` removes the rows that hold nothing any more: an unpinned row whose snooze has ended, whose version moved on, or
whose thread closed over GONE_DAYS ago. A current Done on a thread that still mentions the person always stays.
"""

from typing import Any, Literal

from fastapi import Request
from pydantic import Field

from . import api_routing
from . import ask_snoozes
from .api_answers import inbox as answers
from .api_contract import api_v2
from .deps import Injected
from .models import Contract
from .store import H, Problem

GONE_DAYS = 30
LANES = ("tasks", "threads", "mail")
NO_DONE = "Done is for a thread: answer a task's ask, and read or archive mail"


def lane_of(c, auth, who, item_ref):
    """(lane, the item's current version) of an item the person may read now, looked up where it lives; 404 when it is
    not one of theirs. A thread is a root they may read; mail a thread of their own mailbox; anything else an item of
    their Tasks lane (backend/inbox.py `tasks_lane`)."""
    from . import channel_hooks, inbox, inbox_threads

    kind, _, rest = item_ref.partition(":")
    if kind == "thread":
        version = inbox_threads.readable_version(c, auth, who, rest)
        if version is None:
            raise Problem("not_found", "No such thread in your Inbox", 404)
        return "threads", version
    if kind == "mail":
        mailbox_id, _, thread_id = rest.partition(":")
        if not thread_id or not channel_hooks.mail().inbox_mail_owns(c, who, mailbox_id):
            raise Problem("not_found", "No such mail in your Inbox", 404)
        return "mail", None  # its version is Gmail's, read before the write (`put`)
    found = inbox.task_item(c, auth, who, item_ref)
    if found is None:
        raise Problem("not_found", "No such item in your Inbox", 404)
    return "tasks", inbox.task_version(c, found)


def marks(c, person, refs=None):
    """{item_ref: row} of the person's marks (all of them, or these refs)."""
    if refs is None:
        rows = c.execute("SELECT * FROM inbox_marks WHERE person_id=?", (person,)).fetchall()
    else:
        rows = c.execute(
            "SELECT * FROM inbox_marks WHERE person_id=? AND item_ref IN (SELECT value FROM json_each(?))",
            (person, H._dump(sorted(set(refs)))),
        ).fetchall()
    return {str(r["item_ref"]): dict(r) for r in rows}


def _write(c, person, item_ref, by, *, state=..., until=None, version=None, pinned=...):
    """Set the row's state (`state` given: None clears it) and pin (`pinned` given); a row left holding nothing goes."""
    now = H.now()
    row = c.execute("SELECT * FROM inbox_marks WHERE person_id=? AND item_ref=?", (person, item_ref)).fetchone()
    current = dict(row) if row else {"state": None, "until": None, "at_version": None, "pinned": 0}
    if state is not ...:
        current["state"], current["until"], current["at_version"] = (
            state,
            until if state == "snoozed" else None,
            (version if state else None),
        )
    if pinned is not ...:
        current["pinned"] = 1 if pinned else 0
    if not current["state"] and not current["pinned"]:
        c.execute("DELETE FROM inbox_marks WHERE person_id=? AND item_ref=?", (person, item_ref))
        return None
    c.execute(
        "INSERT INTO inbox_marks (id, person_id, item_ref, state, until, at_version, pinned, by, created_at, updated_at) "
        "VALUES (lower(hex(randomblob(16))),?,?,?,?,?,?,?,?,?) ON CONFLICT(person_id, item_ref) DO UPDATE SET "
        "state=excluded.state, until=excluded.until, at_version=excluded.at_version, pinned=excluded.pinned, "
        "by=excluded.by, updated_at=excluded.updated_at",
        (person, item_ref, current["state"], current["until"], current["at_version"], current["pinned"], by, now, now),
    )
    return current


class InboxMark(Contract):
    item_ref: str = Field(min_length=3, max_length=300)
    # snoozed | done | null (clear the state); left out: the state stays as it is
    state: Literal["snoozed", "done"] | None = None
    clear_state: bool = False
    until: str | None = Field(default=None, max_length=40)
    expected_version: str | None = Field(default=None, max_length=300)
    pinned: bool | None = None


def put(c, auth, who, body, mail_version=None):
    """Make the person's mark on one item (see the module's docstring). `mail_version` is a mail item's version as Gmail
    has it now, read before the write; None when its thread is no longer unread in their inbox."""
    me = ask_snoozes.person(who)
    ref = body.item_ref.strip()
    lane, version = lane_of(c, auth, who, ref)
    if lane == "mail":
        version = mail_version
    setting = body.state is not None
    if setting and body.state == "done" and lane != "threads":
        raise Problem("done", NO_DONE, 422)
    if setting:
        if version is None:
            raise Problem("not_found", "No such item in your Inbox", 404)
        if body.expected_version is None or body.expected_version != version:
            raise Problem("version", "This item changed since you saw it; look again", 409, extra={"version": version})
    until = ask_snoozes.until_of(body.until) if body.state == "snoozed" else None
    by = ask_snoozes.by_of(who)
    if lane == "tasks" and body.state == "snoozed":
        # A Needs-you ask's snooze, with Needs you's own checks (only an ask that waits on them, the kinds they snooze).
        found = ask_snoozes._ask(c, auth, who, ask_snoozes.ask_id_of(ref))
        if found["kind"] not in ask_snoozes.SNOOZABLE:
            raise Problem("snooze", "This item clears only when its cause does", 422)
        ask_snoozes.snooze(c, auth, who, ask_snoozes.ask_id_of(ref), until)
        row = _write(c, me, ref, by, pinned=body.pinned) if body.pinned is not None else marks(c, me, [ref]).get(ref)
    else:
        state = body.state if setting else (None if body.clear_state else ...)
        row = _write(
            c,
            me,
            ref,
            by,
            state=state,
            until=until,
            version=version,
            pinned=... if body.pinned is None else body.pinned,
        )
    collect(c, me)
    return {
        "item_ref": ref,
        "lane": lane,
        "state": (row or {}).get("state"),
        "until": (row or {}).get("until"),
        "pinned": bool((row or {}).get("pinned")),
        "item_version": version,
    }


def collect(c, person=None):
    """Remove the unpinned rows that hold nothing now (see the module's docstring), the person's or everyone's. How
    many went."""
    from . import inbox_threads

    now = H.now()
    who = "AND person_id=?" if person else ""
    args = (person,) if person else ()
    gone = c.execute(
        f"DELETE FROM inbox_marks WHERE pinned=0 {who} AND (state IS NULL OR (state='snoozed' AND until<=?))",
        (*args, now),
    ).rowcount
    rows = c.execute(
        f"SELECT person_id, item_ref, state, at_version FROM inbox_marks WHERE pinned=0 {who} AND item_ref LIKE 'thread:%'",
        args,
    ).fetchall()
    if not rows:
        return gone
    current = inbox_threads.versions(c, {str(r["item_ref"]).partition(":")[2] for r in rows})
    old = H.shift(now, days=-GONE_DAYS)
    for r in rows:
        root = str(r["item_ref"]).partition(":")[2]
        closed = inbox_threads.gone_since(c, r["item_ref"])
        moved = current.get(root) is not None and current[root] != r["at_version"]
        if moved or (closed and closed <= old):
            gone += c.execute(
                "DELETE FROM inbox_marks WHERE person_id=? AND item_ref=? AND pinned=0", (r["person_id"], r["item_ref"])
            ).rowcount
    return gone


router = api_routing.router()


@router.put(
    "/api/v2/inbox/marks",
    **api_v2(
        "Inbox",
        "markInboxItem",
        "Mark one item of your own Inbox (`item_ref`): `state` snoozed (until `until`) or done (a thread only), held at "
        "the version you saw (`expected_version`, 409 when it moved), `clear_state` to bring it back, `pinned` to keep "
        "it in your main list. Only you, or your own Assistant",
        answers.InboxMarkResult,
    ),
)
def inbox_mark(request: Request, body: InboxMark, deps: Injected) -> dict[str, Any]:
    from . import channel_hooks

    store: Any = deps.store
    auth: Any = deps.auth
    who = request.state.identity
    ask_snoozes.person(who)
    if body.state == "snoozed":
        ask_snoozes.until_of(body.until)  # a bad date is refused before anything is read
    mail_version = None
    ref = body.item_ref.strip()
    if ref.startswith("mail:") and body.state is not None:
        # Gmail is read before the write, never inside it: the mail's version as it is now.
        with store.read() as c:
            found = channel_hooks.mail().inbox_mail(c, who, demo=bool(store.settings.demo))
        mail_version = next((t["item_version"] for t in found.get("threads", []) if t["item_ref"] == ref), None)

    def run(c: Any) -> dict[str, Any]:
        return put(c, auth, who, body, mail_version)

    return deps.mutate(request, body, run)
