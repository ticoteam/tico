"""A person's marks on their own Inbox items (`inbox_marks`): the exceptions to the derived Inbox (backend/inbox.py).

One row per person and item (`item_ref`): a snooze until a time, a Done, and a pin. A snooze and a Done hold only while
the item is the version they were made on (`at_version`): a new message, a new ask or new mail brings it back. A pin
puts the item in the Inbox's main list whatever a rule or a model would hide. Nothing else of an item is kept: the
items are read from the tasks, the threads and the mail each time.

    PUT  /api/v2/inbox/marks          {item_ref, state?, until?, expected_version?, pinned?, read_marks?}
    POST /api/v2/needs-you/snooze     {id, until}  the ask leaves the caller's list until `until` (at most a year on)
    POST /api/v2/needs-you/unsnooze   {id}         it is back now
    GET  /api/v2/needs-you/snoozed                 the caller's snoozed asks, as Needs you lists them, each with its end

Only the person, for themselves, or their own Assistant acting for them (`person`); who made the mark (`by`) comes from
the signed-in principal alone. The item's lane is the server's (`lane_of`: the item is looked up where it lives, never
read off its ref), and it must be one the person may read now, checked inside the write. A state is set only on the
version the caller saw (`expected_version`, 409 when it moved). Done is for a thread alone (an open @ there stays open
until the person replies, so Done is how it leaves); a task's ask is answered, never Done, and mail is read or archived
in Gmail, so both refuse it (422). A thread's Mark read is one write: `read_marks` reads each of its threads up to the
message the person was shown, with its Done in the same transaction, so a 409 leaves both undone and a reply that came
after stays unread.

A snooze of one ask in the person's Needs you (#3769: Flow's Snooze on an ask, in place of Skip) is the same row, made
from the Inbox or from Needs you. The ask (its visit and requirement, `waiting_on.ask_id`) is the item
`ask:<visit>:<requirement>`; it leaves that person's Needs you, its count, Flow and the Tasks badge until the time they
picked, and comes back then with nothing run (`waiting_on.ask_snoozes` reads only a snooze whose time is to come). It
also comes back when the ask is asked again or asks something else: the snooze holds at `<asked_at>|<ask_version>`, the
ask's `since` and its words and each page it shows at the same version, as Flow's opinion names it. A bot's ❓
(backend/question_marks.py) snoozes the same way, keyed on its mark (`qmark:<mark id>`): a new ❓ is a new mark. An ask
on a task also ends early once its bot writes on the task's thread after the snooze (`state_at`, backend/waiting_on.py).

A row without a task snoozes the same way, keyed on its Needs-you id (`<kind>:<id>`): an access request, a key card, a
key proposal, a goal's decision and a Confirm card (TASKLESS). It holds only while the row is the same occurrence
(`occurrence`: when it was asked, and what it asks), so a request asked again, a goal decision filed again or a new
card is never hidden; one settled, expired or now someone else's is not listed, snoozed or not, so Unsnooze brings
nothing of it back. A pin on the same row stays when the snooze ends.

A person's Assistant thread beside Main snoozes the same way from their thread list
(`POST /api/v2/assistant/threads/{thread_id}/snooze`): the item `thread:<root>`, held at the thread's version, so it is
back at its time or at the next message in it, the Assistant's, a teammate's or their own (thread_rail.SNOOZED).

Nobody else's list changes, and the task does not: its bot is not told, not woken and not held, and the whole-task
snooze (`POST /api/v2/tasks/{tid}/snooze`) stays what it is. No one reads or changes another person's marks, and a bot
never does.

`collect` removes the rows that hold nothing any more: an unpinned row whose snooze has ended, whose version moved on, or
whose thread closed over GONE_DAYS ago. A current Done on a thread that still mentions the person always stays.
"""

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, cast

from fastapi import Request
from pydantic import Field

from . import api_routing
from .api_answers import inbox as answers
from .api_contract import api_v2
from .deps import Injected
from .models import Contract
from .store import H, Problem

Item = dict[str, Any]
_is_human = cast(Callable[[object], bool], H.is_human)
_parse_ts = cast(Callable[[object], datetime | None], H.parse_ts)


def _needs(c: Any, auth: Any, who: Any, **how: Any) -> list[Item]:
    """The caller's Needs you, as it is served (views.needs_shown)."""
    from . import views

    return cast(Callable[..., list[Item]], views.needs_shown)(c, auth, who, **how)


MAX_DAYS = 366  # the latest a snooze may end: a year on (a leap year's day included)
NOT_YOURS = "Only a person this ask waits on snoozes it, for themselves"
# The Needs-you rows without a task a person snoozes for themselves, and every kind they may snooze. A task they must
# share, a Paused cause and a notice are not snoozed here: each clears only when its cause does.
TASKLESS = ("access", "key", "key_drop", "goal", "tico_ok")
SNOOZABLE = ("ask", "question", *TASKLESS)


# The kinds of Needs-you id that are an Inbox item's ref as they are (`ref_of`): the rows without a task and a ❓.
OWN_REFS = (*TASKLESS, "qmark")
ASK_REF = "ask:"  # an ask on a task: `ask:<visit>:<requirement>`


def ref_of(ask_id: str) -> str:
    """The Inbox item a Needs-you id names (`item_ref`): an ask on a task under ASK_REF, any other row as it is."""
    return ask_id if ask_id.partition(":")[0] in OWN_REFS else ASK_REF + ask_id


def ask_id_of(item_ref: str) -> str:
    """The Needs-you id of an Inbox item (`ref_of` undone)."""
    return item_ref[len(ASK_REF) :] if item_ref.startswith(ASK_REF) else item_ref


def by_of(who: Any) -> str:
    """Who made a mark, from the signed-in principal alone: the person (`human:<id>`), or their own Assistant acting for
    them (`assistant:<person id>`)."""
    return f"assistant:{who.actor}" if getattr(who, "via", "") == "assistant" else str(who.actor)


def person(who: Any) -> str:
    """The person a snooze is for: the caller, signed in as themselves (a browser, their own API token) or their own
    Assistant acting with their rights. A bot, Agent Ops or a page chat acting for them, support and a bot's read-only view
    are refused."""
    via = getattr(who, "via", "") or ""
    if (
        who.role not in ("owner", "human")
        or not _is_human(who.actor)
        or getattr(who, "support", "")
        or getattr(who, "view", "")
        or via not in ("", "assistant")
        or (getattr(who, "task_actor", "") and via != "assistant")
    ):
        raise Problem("forbidden", NOT_YOURS, 403)
    return str(who.actor)


def earliest(ends: Iterable[object]) -> str | None:
    """The earliest of these moments (as the server writes them), as given, or None: one that is empty or does not
    read as a moment is left out."""
    best: tuple[datetime, str] | None = None
    for end in ends:
        at = _parse_ts(end) if end else None
        if at is not None and (best is None or at < best[0]):
            best = (at, str(end))
    return best[1] if best else None


def may_snooze(who: Any) -> bool:
    """Whether the caller may snooze rows of their own list (`person`): each row's `snoozable` says so."""
    try:
        person(who)
    except Problem:
        return False
    return True


def occurrence(item: Item) -> tuple[str, str]:
    """(asked_at, version) of a row without a task, as its snooze holds it: when it was asked and what it asks. A goal's
    decision is the one filed at its ask's `created_at` (the row's `since`); a Confirm card is its own card id; a
    request is its words (`line`), which name the level, key or rows it asks for."""
    since = str(item.get("since") or "")
    if item["kind"] == "goal":
        return since, since
    if item["kind"] == "tico_ok":
        return since, str(cast(Item, item.get("tico_ok") or {}).get("id") or item["id"])
    from hashlib import sha1

    return since, sha1(str(item.get("line") or "").encode()).hexdigest()[:16]


def held(snoozes: dict[tuple[str, str], tuple[str, str, str]], person: str, item: Item) -> str | None:
    """When `person`'s snooze of this row without a task ends, or None: only while the row is the occurrence they
    snoozed (`occurrence`). `snoozes` is waiting_on.ask_snoozes's."""
    found = snoozes.get((person, str(item["id"])))
    return found[2] if found and (found[0], found[1]) == occurrence(item) else None


def until_of(value: object) -> str:
    """`value` as the stored end: a moment to come, at most MAX_DAYS on."""
    from .task_moves_routes import parse_until

    stamp = parse_until(value)
    if not stamp:
        raise Problem("date", "until is a date-time to come", 422)
    latest = (datetime.now(timezone.utc) + timedelta(days=MAX_DAYS)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    if stamp > latest:
        raise Problem("date", "until is at most a year on", 422)
    return stamp


def _task_ask(c: Any, auth: Any, who: Any, ask_id: str) -> Item | None:
    """The ask `ask_id` on its own task, as the caller's whole Needs you lists it, or None when it is not one there.
    Needs you's asks come from waiting_on.needs on the caller's candidate tasks, kept to the tasks they may read
    (views' _needs_items); nothing after that leaves an ask out or changes the fields a snooze keeps (`kind`,
    `task_id`, `since`, `requirement_id`). So only the ask's own task is worked out, not every task that waits on them:
    the snooze runs under the write lock."""
    from . import waiting_on

    visit_id, _, requirement_id = ask_id.partition(":")
    found = c.execute("SELECT task_id FROM visits WHERE id=?", (visit_id,)).fetchone() if requirement_id else None
    if found is None:
        return None
    task_id = str(found[0])
    for entry in waiting_on.needs(
        c, str(who.actor), "keep", among=lambda tasks: [t for t in tasks if t == task_id], shots=True
    ):
        if entry["kind"] == "ask" and waiting_on.ask_id(entry) == ask_id:
            visible = auth.task_sql(c, who)
            if not c.execute(f"SELECT 1 FROM tasks WHERE id=? AND ({visible})", (task_id,)).fetchone():
                return None
            return {
                "kind": "ask",
                "id": ask_id,
                "task_id": entry["task_id"],
                "requirement_id": entry["requirement_id"],
                "since": entry["since"],
            }
    return None


def _ask(c: Any, auth: Any, who: Any, ask_id: str) -> dict[str, Any]:
    """The ask `ask_id` in the caller's Needs you, snoozed or not: refused when it is not an ask that waits on them
    (another person's, one they may not read, one answered or gone). A task's ask is found on its own task
    (`_task_ask`); a ❓, a row without a task and anything not found there are looked for in the whole list."""
    found = _task_ask(c, auth, who, ask_id)
    if found is not None:
        return found
    from . import views

    for row in _needs(c, auth, who, count_only=True, snoozed="keep"):
        # a ❓ too (backend/question_marks.py), and a row without a task (TASKLESS); a task's row, each of its waits
        for item in cast(Callable[[Item], list[Item]], views.needs_waits)(row):
            if item["kind"] in SNOOZABLE and str(item["id"]) == ask_id:
                return item
    raise Problem("not_found", "No such ask waits on you", 404)


def _version(c: Any, item: Item) -> str:
    """What the ask asks as the snooze is made (waiting_on.ask_version): once it asks something else, it is back."""
    from . import task_engine, waiting_on

    if item["kind"] == "question":
        return ""  # a ❓ asks what its message says: a new one is a new mark, so it is back
    if item["kind"] in TASKLESS:
        return occurrence(item)[1]
    row = cast(Callable[..., Item | None], task_engine.task)(c, item["task_id"])
    waits: list[waiting_on.Wait] = waiting_on.of(c, row) if row else []
    wait = next((w for w in waits if w.ask and str(w.requirement_id) == str(item["requirement_id"])), None)
    return waiting_on.ask_version(c, row, wait) if row and wait else ""


def snooze(c: Any, auth: Any, who: Any, ask_id: str, until: str) -> dict[str, Any]:
    """The ask leaves the caller's Needs you until `until`. Snoozing it again moves the end."""
    me = person(who)
    item = _ask(c, auth, who, ask_id)
    taskless = item["kind"] in TASKLESS
    asked_at = occurrence(item)[0] if taskless else str(item.get("since") or "")
    mark(c, me, ref_of(ask_id), by_of(who), until, f"{asked_at}|{_version(c, item)}")
    return {"id": ask_id, "snoozed_until": until}


def mark(c: Any, me: str, item_ref: str, by: str, until: str, version: str) -> None:
    """Snooze `item_ref` for `me` until `until`, held at `version`: a row of their Inbox marks, its pin kept."""
    now = H.now()
    c.execute(
        "INSERT INTO inbox_marks (id, person_id, item_ref, state, until, at_version, state_at, pinned, by, created_at, "
        "updated_at) VALUES (lower(hex(randomblob(16))),?,?,'snoozed',?,?,?,0,?,?,?) ON CONFLICT(person_id, item_ref) "
        "DO UPDATE SET state='snoozed', until=excluded.until, at_version=excluded.at_version, "
        "state_at=excluded.state_at, by=excluded.by, updated_at=excluded.updated_at",
        (me, item_ref, until, version, now, by, now, now),
    )


def unmark(c: Any, me: str, item_ref: str) -> None:
    """End `me`'s snooze of `item_ref`: a pinned row stays with its pin, any other goes."""
    c.execute(
        "DELETE FROM inbox_marks WHERE person_id=? AND item_ref=? AND pinned=0 AND state='snoozed'", (me, item_ref)
    )
    c.execute(
        "UPDATE inbox_marks SET state=NULL, until=NULL, at_version=NULL, state_at=NULL, updated_at=? "
        "WHERE person_id=? AND item_ref=? AND state='snoozed'",
        (H.now(), me, item_ref),
    )


def unsnooze(c: Any, who: Any, ask_id: str) -> dict[str, Any]:
    """The ask is back in the caller's Needs you now. Only their own snooze is touched; none is no change."""
    me = person(who)
    unmark(c, me, ref_of(ask_id))
    return {"id": ask_id}


def next_end(c: Any, who: Any) -> str | None:
    """When the caller's next snoozed ask comes back, or None: the page reads Needs you again then."""
    from . import waiting_on

    if not _is_human(getattr(who, "actor", "")):
        return None
    ends = [end for _asked, _version, end in waiting_on.ask_snoozes(c, str(who.actor)).values()]
    return min(ends) if ends else None


class AskSnooze(Contract):
    id: str = Field(min_length=3, max_length=200)
    # An ISO-8601 date-time (or a date: the start of that day in the team's zone), to come, at most a year on.
    until: str = Field(min_length=10, max_length=40)


class AskUnsnooze(Contract):
    id: str = Field(min_length=3, max_length=200)


GONE_DAYS = 30
LANES = ("tasks", "threads", "mail")
NO_DONE = "Done is for a thread: answer a task's ask, and read or archive mail"
CONFLICT = "state sets a state and clear_state clears it: give one of them"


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
    me = person(who)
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
    until = until_of(body.until) if body.state == "snoozed" else None
    by = by_of(who)
    if body.read_marks:
        _read_to(c, auth, who, lane, ref, body.read_marks)
    if lane == "tasks" and body.state == "snoozed":
        # A Needs-you ask's snooze, with Needs you's own checks (only an ask that waits on them, the kinds they snooze).
        found = _ask(c, auth, who, ask_id_of(ref))
        if found["kind"] not in SNOOZABLE:
            raise Problem("snooze", "This item clears only when its cause does", 422)
        assert until is not None
        snooze(c, auth, who, ask_id_of(ref), until)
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
    for to in read_marks:
        row = threads.thread_row(c, to.thread_id)
        if row is None or (row["id"] != root and row.get("root_id") != root):
            raise Problem("read_marks", "A read mark names a thread outside this item", 422)
        threads.mark_read(c, v, to.thread_id, to.seq)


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
    person(who)
    if body.state is not None and body.clear_state:
        raise Problem("clear_state", CONFLICT, 422)  # refused before Gmail is read
    if body.state == "snoozed":
        until_of(body.until)  # a bad date is refused before anything is read
    mail_version = None
    ref = body.item_ref.strip()
    if ref.startswith("mail:"):
        mail_version = _live_mail_version(store, who, ref, fresh=body.state is None)

    def run(c: Any) -> dict[str, Any]:
        return put(c, auth, who, body, mail_version)

    return deps.mutate(request, body, run)


@router.post(
    "/api/v2/needs-you/snooze",
    **api_v2(
        "Needs you",
        "snoozeNeedsYouAsk",
        "Snooze one ask for yourself (`id`: its Needs-you id, `until`: a date-time to come, at most a year on): it leaves your Needs you, its count and Flow until then, or until it is asked again, and stays in everyone else's. The task and its bot are not changed or told. Only a person the ask waits on, or their own Assistant",
        "AskSnoozed",
    ),
)
def needs_snooze(request: Request, body: AskSnooze, deps: Injected) -> dict[str, Any]:
    """Snooze one ask for yourself: it leaves your Needs you until `until`, and stays in everyone else's."""
    auth: Any = deps.auth
    who = request.state.identity
    person(who)
    until = until_of(body.until)  # a bad date is refused before anything is read

    def run(c: Any) -> dict[str, Any]:
        return snooze(c, auth, who, body.id, until)

    return deps.mutate(request, body, run)


@router.post(
    "/api/v2/needs-you/unsnooze",
    **api_v2("Needs you", "unsnoozeNeedsYouAsk", "Bring an ask you snoozed (`id`) back into your Needs you now"),
)
def needs_unsnooze(request: Request, body: AskUnsnooze, deps: Injected) -> dict[str, Any]:
    """Bring an ask you snoozed back into your Needs you now."""
    who = request.state.identity
    person(who)

    def run(c: Any) -> dict[str, Any]:
        return unsnooze(c, who, body.id)

    return deps.mutate(request, body, run)


@router.get(
    "/api/v2/needs-you/snoozed",
    **api_v2(
        "Needs you",
        "getNeedsYouSnoozed",
        "The asks you snoozed for yourself that are still snoozed, as Needs you lists them, each with `snoozed_until`, and `next`, when the first comes back",
        "NeedsYouSnoozed",
    ),
)
def needs_snoozed(request: Request, deps: Injected) -> dict[str, Any]:
    """The asks you snoozed for yourself that are still snoozed, as Needs you lists them, each with `snoozed_until`,
    and when the first one comes back (`next`)."""
    store: Any = deps.store
    auth: Any = deps.auth
    who = request.state.identity
    me = person(who)
    with store.read_transaction() as c:
        # Every row this lists is one of the caller's snoozes still to end (asks, ❓ and rows without a task alike), so
        # with none stored the answer is empty without building their whole Needs you.
        if not c.execute(
            "SELECT 1 FROM inbox_marks WHERE person_id=? AND state='snoozed' AND until > ? LIMIT 1", (me, H.now())
        ).fetchone():
            return {"items": [], "count": 0, "next": None}
        items = _needs(c, auth, who, snoozed="only")
        # From the asks listed: a snooze whose ask moved on (a new page version, new words) is still stored, but
        # nothing it held comes back. A Confirm card leaves this list at its end, if that comes before its snooze's.
        from . import views

        waits = [w for i in items for w in cast(Callable[[Item], list[Item]], views.needs_waits)(i)]
        first = earliest(end for w in waits for end in (w.get("snoozed_until"), w.get("expires_at")))
        return {"items": items, "count": len(items), "next": first}
