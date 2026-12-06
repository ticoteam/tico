"""A person's marks on their own Inbox items (`inbox_marks`): the exceptions to the derived Inbox (backend/inbox.py).

One row per person and item (`item_ref`): a snooze until a time, a Done, and a pin. A snooze and a Done hold only while
the item is the version they were made on (`at_version`): a new message, a new ask or new mail brings it back. A pin
puts the item in the Inbox's main list whatever a rule or a model would hide. Nothing else of an item is kept: the
items are read from the tasks, the threads and the mail each time.

    PUT /api/v2/inbox/marks  {item_ref, state?, until?, expected_version?, pinned?, read_marks?}

Only the person, for themselves, or their own Assistant acting for them (ask_snoozes.person); who made the mark (`by`)
comes from the signed-in principal alone. The item's lane is the server's (`resolve`: the item is looked up where it
lives, never read off its ref), and it must be one the person may read now, checked inside the write. A state is set
only on the version the caller saw (`expected_version`, 409 when it moved). Done is for a thread alone (an open @ there
stays open until the person replies, so Done is how it leaves); a task's ask is answered, never Done, and mail is read
or archived in Gmail, so both refuse it (422). A Needs-you ask's snooze is backend/ask_snoozes.py's, the same row.
A thread's Mark read is one write: `read_marks` reads each of its threads up to the message the person was shown, with
its Done in the same transaction, so a 409 leaves both undone and a reply that came after stays unread.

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
    current = dict(row) if row else {"state": None, "until": None, "at_version": None, "state_at": None, "pinned": 0}
    if state is not ...:
        # When the state was set; a pin alone keeps it (Needs you's early wake reads it, backend/waiting_on.py).
        current.update(
            state=state,
            until=until if state == "snoozed" else None,
            at_version=version if state else None,
            state_at=now if state else None,
        )
    if pinned is not ...:
        current["pinned"] = 1 if pinned else 0
    if not current["state"] and not current["pinned"]:
        c.execute("DELETE FROM inbox_marks WHERE person_id=? AND item_ref=?", (person, item_ref))
        return None
    c.execute(
        "INSERT INTO inbox_marks (id, person_id, item_ref, state, until, at_version, state_at, pinned, by, created_at, "
        "updated_at) VALUES (lower(hex(randomblob(16))),?,?,?,?,?,?,?,?,?,?) ON CONFLICT(person_id, item_ref) DO UPDATE "
        "SET state=excluded.state, until=excluded.until, at_version=excluded.at_version, state_at=excluded.state_at, "
        "pinned=excluded.pinned, by=excluded.by, updated_at=excluded.updated_at",
        (
            person,
            item_ref,
            *(current[k] for k in ("state", "until", "at_version", "state_at", "pinned")),
            by,
            now,
            now,
        ),
    )
    return current


class ReadTo(Contract):
    thread_id: str = Field(min_length=1, max_length=200)
    seq: int = Field(ge=0)


READ_MARKS_MAX = 20


class InboxMark(Contract):
    item_ref: str = Field(min_length=3, max_length=300)
    # snoozed | done | null (clear the state); left out: the state stays as it is
    state: Literal["snoozed", "done"] | None = None
    clear_state: bool = False
    until: str | None = Field(default=None, max_length=40)
    expected_version: str | None = Field(default=None, max_length=300)
    pinned: bool | None = None
    # A thread's Mark read: each of its threads read up to the message shown (never to now: a reply that came after the
    # person looked stays unread), in the same write as its Done.
    read_marks: list[ReadTo] | None = Field(default=None, max_length=READ_MARKS_MAX)


def put(c, auth, who, body, mail_version=None):
    """Make the person's mark on one item (see the module's docstring). `mail_version` is a mail item's version as Gmail
    has it now, read before the write; None when its thread is no longer unread in their inbox."""
    me = ask_snoozes.person(who)
    ref = body.item_ref.strip()
    lane, version = lane_of(c, auth, who, ref)
    setting = body.state is not None
    if setting and body.state == "done" and lane != "threads":
        raise Problem("done", NO_DONE, 422)
    if lane == "mail":
        # Any mark on mail, a pin or a clear too, is on a thread still unread in the person's inbox, read live (`inbox_mark`).
        if mail_version is None:
            raise Problem("not_found", "No such mail in your Inbox: it was read or archived", 404)
        version = mail_version
    if setting:
        if version is None:
            raise Problem("not_found", "No such item in your Inbox", 404)
        if body.expected_version is None or body.expected_version != version:
            raise Problem("version", "This item changed since you saw it; look again", 409, extra={"version": version})
    until = ask_snoozes.until_of(body.until) if body.state == "snoozed" else None
    by = ask_snoozes.by_of(who)
    if body.read_marks:
        _read_to(c, auth, who, lane, ref, body.read_marks)
    if lane == "tasks" and body.state == "snoozed":
        # A Needs-you ask's snooze, with Needs you's own checks (only an ask that waits on them, the kinds they snooze).
        found = ask_snoozes._ask(c, auth, who, ask_snoozes.ask_id_of(ref))
        if found["kind"] not in ask_snoozes.SNOOZABLE:
            raise Problem("snooze", "This item clears only when its cause does", 422)
        assert until is not None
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


def _read_to(c, auth, who, lane, ref, read_marks):
    """Read each of a thread item's threads up to the seq the person was shown: only its root and the threads under it,
    each one they may read (threads.mark_read: 404 otherwise, and the mark never moves back)."""
    from . import threads

    if lane != "threads":
        raise Problem("read_marks", "read_marks are for a thread's own messages", 422)
    root = ref.partition(":")[2]
    v = threads.viewer(auth, who)
    for mark in read_marks:
        row = threads.thread_row(c, mark.thread_id)
        if row is None or (row["id"] != root and row.get("root_id") != root):
            raise Problem("read_marks", "A read mark names a thread outside this item", 422)
        threads.mark_read(c, v, mark.thread_id, mark.seq)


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


def _live_mail_version(store, who, ref, *, fresh):
    """A mail thread's version (its newest unread message id) as Gmail has it now, or None when it is no longer unread in
    the person's inbox. Gmail is read before the write, never inside it: from the kept read when the thread is in it and
    `fresh` is not asked (a snooze, whose version check catches a change), else live (a pin or a clear holds no version,
    so only a live read proves the thread is still there)."""
    from . import channel_hooks

    demo = bool(store.settings.demo)
    for refresh in (True,) if fresh else (False, True):
        with store.read() as c:
            found = channel_hooks.mail().inbox_mail(c, who, demo=demo, refresh=refresh)
        if found.get("status") not in ("ok", "unconfigured"):
            raise Problem("mail_unavailable", "Gmail did not answer: try again", 503, retryable=True)
        version = next((t["item_version"] for t in found.get("threads", []) if t["item_ref"] == ref), None)
        if version is not None:
            return version
    return None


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
    store: Any = deps.store
    auth: Any = deps.auth
    who = request.state.identity
    ask_snoozes.person(who)
    if body.state == "snoozed":
        ask_snoozes.until_of(body.until)  # a bad date is refused before anything is read
    mail_version = None
    ref = body.item_ref.strip()
    if ref.startswith("mail:"):
        mail_version = _live_mail_version(store, who, ref, fresh=body.state is None)

    def run(c: Any) -> dict[str, Any]:
        return put(c, auth, who, body, mail_version)

    return deps.mutate(request, body, run)
