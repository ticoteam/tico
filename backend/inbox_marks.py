"""A person's marks on their own Inbox items (`inbox_marks`): the exceptions to the derived Inbox (backend/inbox.py).

One row per person and item (`item_ref`): a snooze until a time, a Done, and a pin. A snooze and a Done hold only while
the item is the version they were made on (`at_version`): a new message, a new ask or new mail brings it back. A pin
puts the item in the Inbox's main list whatever a rule or a model would hide. Nothing else of an item is kept: the
items are read from the tasks, the threads and the mail each time.

    PUT  /api/v2/inbox/marks          {item_ref, state?, until?, expected_version?, pinned?, read_marks?}

Only the person, for themselves, or their own Assistant acting for them (`person`); who made the mark (`by`) comes from
the signed-in principal alone. The item's lane is the server's (`lane_of`: the item is looked up where it lives, never
read off its ref), and it must be one the person may read now, checked inside the write. A state is set only on the
version the caller saw (`expected_version`, 409 when it moved). Done is for a thread alone (an open @ there stays open
until the person replies, so Done is how it leaves) and for a task assigned to them (below); a task's ask is answered,
never Done, and mail is read or archived in Gmail, so both refuse it (422). A thread's Mark read is one write: `read_marks` reads each of its threads up to the
message the person was shown, with its Done in the same transaction, so a 409 leaves both undone and a reply that came
after stays unread.

A snooze of one ask in the person's Needs you is the same row, made from the Inbox. The ask (its visit and requirement, `waiting_on.ask_id`) is the item
`ask:<visit>:<requirement>`; it leaves that person's Needs you, its count, Flow and the Tasks badge until the time they
picked, and comes back then with nothing run (`waiting_on.inbox_snoozes` reads only a snooze whose time is to come).
It also comes back when the ask is asked again or asks something else: the snooze holds at `<asked_at>|<ask_version>`,
the ask's `since` and its words and each page it shows at the same version (`waiting_on.ask_version`). An ask on a task also ends early once its bot writes on the task's thread after the snooze (`state_at`, backend/waiting_on.py).

A row without a task snoozes the same way, keyed on its Needs-you id (`<kind>:<id>`): an access request, a key card, a
key proposal and a Confirm card (TASKLESS). It holds only while the row is the same occurrence (`occurrence`: when it
was asked, and what it asks), so a request asked again or a new card is never hidden; one settled, expired or now someone else's is not listed, snoozed or not, so clearing the snooze
brings nothing of it back. A pin on the same row stays when the snooze ends.

A task assigned to the person (`assignment:<task>`) snoozes and archives (`done`) too. The task stays open and theirs;
only their Inbox leaves it out, until the snooze ends or, archived, until the task is given to them again or reopened
(`assignment_moved`). What its thread says after the mark still reaches them.

Nobody else's list changes, and the task does not: its bot is not told, not woken and not held, and the whole-task
snooze (`POST /api/v2/tasks/{tid}/snooze`) stays what it is. No one reads or changes another person's marks, and a bot
never does.

Clearing a state (`clear_state`: Undo, or bringing a snooze or a Done back) keeps the item at the version it is now
(`kept_version`): while it is that version, no rule hides it and no cleaner clears it again (inbox_rank.held), so an
undo sticks until something new happens.

`collect` removes the rows that hold nothing any more: an unpinned row whose snooze has ended (a thread's or mail's
WOKEN_DAYS after, so the woken item stays listed and held), whose version moved on, or whose thread closed over
GONE_DAYS ago; an undo on anything but a thread GONE_DAYS after it was made. A current Done on a thread that still
mentions the person always stays.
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
from .inbox_rank import WOKEN_DAYS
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
TASKLESS = ("access", "key", "key_drop", "tico_ok")
SNOOZABLE = ("ask", *TASKLESS)


# The kinds of Needs-you id that are an Inbox item's ref as they are (`ref_of`): the rows without a task.
OWN_REFS = TASKLESS
ASK_REF = "ask:"  # an ask on a task: `ask:<visit>:<requirement>`
ASSIGNMENT_REF = "assignment:"  # a task assigned to the person: `assignment:<task>`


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
    """(asked_at, version) of a row without a task, as its snooze holds it: when it was asked and what it asks. A
    Confirm card is its own card id; a request is its words (`line`), which name the level, key or rows it asks for."""
    since = str(item.get("since") or "")
    if item["kind"] == "tico_ok":
        return since, str(cast(Item, item.get("tico_ok") or {}).get("id") or item["id"])
    from hashlib import sha1

    return since, sha1(str(item.get("line") or "").encode()).hexdigest()[:16]


def held(snoozes: dict[tuple[str, str], tuple[str, str, str]], person: str, item: Item) -> str | None:
    """When `person`'s snooze of this row without a task ends, or None: only while the row is the occurrence they
    snoozed (`occurrence`). `snoozes` is waiting_on.inbox_snoozes's."""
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
    (`_task_ask`); a row without a task and anything not found there are looked for in the whole list."""
    found = _task_ask(c, auth, who, ask_id)
    if found is not None:
        return found
    from . import views

    for row in _needs(c, auth, who, count_only=True, snoozed="keep"):
        # a row without a task (TASKLESS); a task's row, each of its waits
        for item in cast(Callable[[Item], list[Item]], views.needs_waits)(row):
            if item["kind"] in SNOOZABLE and str(item["id"]) == ask_id:
                return item
    raise Problem("not_found", "No such ask waits on you", 404)


def _version(c: Any, item: Item) -> str:
    """What the ask asks as the snooze is made (waiting_on.ask_version): once it asks something else, it is back."""
    from . import task_engine, waiting_on

    if item["kind"] in TASKLESS:
        return occurrence(item)[1]
    row = cast(Callable[..., Item | None], task_engine.task)(c, item["task_id"])
    waits: list[waiting_on.Wait] = waiting_on.of(c, row) if row else []
    wait = next((w for w in waits if w.ask and str(w.requirement_id) == str(item["requirement_id"])), None)
    return waiting_on.ask_version(c, row, wait) if row and wait else ""


def next_end(c: Any, who: Any) -> str | None:
    """When the caller's next snoozed ask comes back, or None: the page reads Needs you again then."""
    from . import waiting_on

    if not _is_human(getattr(who, "actor", "")):
        return None
    ends = [end for _asked, _version, end in waiting_on.inbox_snoozes(c, str(who.actor)).values()]
    return min(ends) if ends else None


GONE_DAYS = 30
LANES = ("tasks", "threads", "mail")
NO_DONE = "Done is for a thread or a task assigned to you: answer a task's ask, and read or archive mail"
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
        if not thread_id or not channel_hooks.mail().inbox_mail_owns(
            c, who, mailbox_id, modes=inbox.sources_of(c, str(who.actor))
        ):
            raise Problem("not_found", "No such mail in your Inbox", 404)
        return "mail", None  # its version is Gmail's, read before the write (`put`)
    if item_ref.startswith(ASK_REF):
        # A task's ask is found on its own task, not in the whole lane: a mark is made under the write lock.
        asked = _task_ask(c, auth, who, ask_id_of(item_ref))
        if asked is not None:
            return "tasks", inbox.task_version(c, {"_wait": asked})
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
    """Set the row's state (`state` given: None clears it, keeping the item at `version`, `kept_version`) and pin
    (`pinned` given); a row left holding nothing goes."""
    now = H.now()
    row = c.execute("SELECT * FROM inbox_marks WHERE person_id=? AND item_ref=?", (person, item_ref)).fetchone()
    current = (
        dict(row)
        if row
        else {"state": None, "until": None, "at_version": None, "state_at": None, "pinned": 0, "kept_version": None}
    )
    if state is not ...:
        # When the state was set; a pin alone keeps it (Needs you's early wake reads it, backend/waiting_on.py).
        current.update(
            state=state,
            until=until if state == "snoozed" else None,
            at_version=version if state else None,
            state_at=now if state else None,
            kept_version=None if state else version,
        )
    if pinned is not ...:
        current["pinned"] = 1 if pinned else 0
    if not current["state"] and not current["pinned"] and current["kept_version"] is None:
        c.execute("DELETE FROM inbox_marks WHERE person_id=? AND item_ref=?", (person, item_ref))
        return None
    c.execute(
        "INSERT INTO inbox_marks (id, person_id, item_ref, state, until, at_version, state_at, pinned, kept_version, by, "
        "created_at, updated_at) VALUES (lower(hex(randomblob(16))),?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(person_id, "
        "item_ref) DO UPDATE SET state=excluded.state, until=excluded.until, at_version=excluded.at_version, "
        "state_at=excluded.state_at, pinned=excluded.pinned, kept_version=excluded.kept_version, by=excluded.by, "
        "updated_at=excluded.updated_at",
        (
            person,
            item_ref,
            *(current[k] for k in ("state", "until", "at_version", "state_at", "pinned", "kept_version")),
            by,
            now,
            now,
        ),
    )
    return current


def assignment_moved(c: Any, task_id: str, fields: dict[str, Any]) -> None:
    """The task's assignee or status is written (task_engine._write): marks on an assignment that ended go, so one given
    to the person again, or reopened, is back in their Inbox."""
    if fields.get("status", "open") != "open":
        c.execute("DELETE FROM inbox_marks WHERE item_ref=?", (ASSIGNMENT_REF + task_id,))
    elif "assignee_id" in fields:
        c.execute(
            "DELETE FROM inbox_marks WHERE item_ref=? AND person_id IS NOT ?",
            (ASSIGNMENT_REF + task_id, fields["assignee_id"]),
        )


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
    assignment = ref.startswith(ASSIGNMENT_REF)
    if setting and body.state == "done" and lane != "threads" and not assignment:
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
    if lane == "tasks" and body.state == "snoozed" and not assignment:
        # A Needs-you ask's snooze, with Needs you's own checks (only an ask that waits on them, the kinds they snooze).
        found = _ask(c, auth, who, ask_id_of(ref))
        if found["kind"] not in SNOOZABLE:
            raise Problem("snooze", "This item clears only when its cause does", 422)
        asked_at = occurrence(found)[0] if found["kind"] in TASKLESS else str(found.get("since") or "")
        row = _write(
            c,
            me,
            ref,
            by,
            state="snoozed",
            until=until,
            version=f"{asked_at}|{_version(c, found)}",
            pinned=... if body.pinned is None else body.pinned,
        )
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
    from . import inbox, inbox_threads

    now = H.now()
    who = "AND person_id=?" if person else ""
    args = (person,) if person else ()
    old = H.shift(now, days=-GONE_DAYS)
    # A thread's or mail's snooze stays WOKEN_DAYS after it ends: the woken item stays listed and held (inbox_rank.held).
    # A thread's undo goes when the thread moves (below); any other item's GONE_DAYS after it was made.
    gone = c.execute(
        f"DELETE FROM inbox_marks WHERE pinned=0 {who} AND ((state IS NULL AND (kept_version IS NULL OR "
        "(item_ref NOT LIKE 'thread:%' AND updated_at<=?))) OR (state='snoozed' AND until<=? AND "
        "(until<=? OR (item_ref NOT LIKE 'thread:%' AND item_ref NOT LIKE 'mail:%'))))",
        (*args, old, now, H.shift(now, days=-WOKEN_DAYS)),
    ).rowcount
    rows = c.execute(
        "SELECT person_id, item_ref, state, coalesce(at_version, kept_version) AS at_version FROM inbox_marks "
        f"WHERE pinned=0 {who} AND item_ref LIKE 'thread:%'",
        args,
    ).fetchall()
    if not rows:
        return gone
    root_ids = {str(r["item_ref"]).partition(":")[2] for r in rows}
    current = inbox_threads.versions(c, root_ids)
    sourced = inbox_threads._source_roots(c, root_ids)
    closed_by_root: dict[str, str] = {}
    for part in H.chunks(sorted(root_ids)):
        marks = ",".join("?" * len(part))
        for row in c.execute(f"SELECT id, closed_at, archived_at FROM conversations WHERE id IN ({marks})", part):
            closed_by_root[str(row["id"])] = str(row["closed_at"] or row["archived_at"] or "")
    modes_by_person: dict[str, dict[str, str]] = {}
    to_delete: dict[str, list[str]] = {}
    for r in rows:
        root = str(r["item_ref"]).partition(":")[2]
        closed = closed_by_root.get(root, "1970-01-01T00:00:00.000000Z")
        moved = current.get(root) is not None and current[root] != r["at_version"]
        # Keep Done and snooze marks on mentions-mode external sources (e.g. mirrored Slack channels) even when unrelated
        # messages advance channel activity: their card's version is its newest @ (inbox_threads.mention_versions), and
        # a Done mark's at_version is the handled-mentions watermark.
        if moved and root in sourced:
            pid = str(r["person_id"])
            if pid not in modes_by_person:
                modes_by_person[pid] = inbox.sources_of(c, pid)
            sid, default_mode = sourced[root]
            if modes_by_person[pid].get(sid, default_mode) == "mentions":
                moved = False
        if moved or (closed and closed <= old):
            to_delete.setdefault(str(r["person_id"]), []).append(str(r["item_ref"]))
    for pid, refs in to_delete.items():
        for part in H.chunks(refs):
            marks = ",".join("?" * len(part))
            gone += c.execute(
                f"DELETE FROM inbox_marks WHERE person_id=? AND pinned=0 AND item_ref IN ({marks})",
                (pid, *part),
            ).rowcount
    return gone


def _live_mail_version(store, who, ref, *, fresh):
    """A mail thread's version (its newest unread message id) as Gmail has it now, or None when it is no longer unread in
    the person's inbox. Gmail is read before the write, never inside it: from the kept read when the thread is in it and
    `fresh` is not asked (a snooze, whose version check catches a change), else live (a pin or a clear holds no version,
    so only a live read proves the thread is still there)."""
    from . import channel_hooks, inbox

    demo = bool(store.settings.demo)
    for refresh in (True,) if fresh else (False, True):
        with store.read() as c:
            modes = inbox.sources_of(c, str(who.actor))
            found = channel_hooks.mail().inbox_mail(c, who, demo=demo, refresh=refresh, modes=modes)
        version = next((t["item_version"] for t in found.get("threads", []) if t["item_ref"] == ref), None)
        if version is not None:
            return version
        if found.get("status") not in ("ok", "unconfigured"):
            raise Problem("mail_unavailable", "Gmail did not answer: try again", 503, retryable=True)
    return None


router = api_routing.router()


@router.put(
    "/api/v2/inbox/marks",
    **api_v2(
        "Inbox",
        "markInboxItem",
        "Mark one item of your own Inbox (`item_ref`): `state` snoozed (until `until`) or done (a thread, or a task assigned to you), held at "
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
