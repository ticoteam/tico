# pyright: strict
"""A person's snooze of one ask in their own Needs you (#3769): Flow's Snooze on an ask, in place of Skip.

The ask (its visit and requirement, `waiting_on.ask_id`) leaves that person's Needs you, its count, Flow and the Tasks
badge until the time they picked, and comes back then with nothing run: the list leaves out a snooze only while its
time is to come (`waiting_on.ask_snoozes`). It also comes back when the ask is asked again or asks something else: a
snooze holds only while the ask was asked at the moment it was snoozed (`asked_at`, the ask's `since`) and asks the
same (`ask_version`: its words and each page it shows at the same version, as Flow's opinion names it). A
bot's ❓ (backend/question_marks.py) snoozes the same way, keyed on its mark (`qmark:<mark id>`): a new ❓ is a new mark.

A row without a task snoozes the same way, in the same table with no task (`task_id` ""), keyed on its Needs-you id
(`<kind>:<id>`: `visit_id` the kind, `requirement_id` the rest): an access request, a key card, a key proposal, a goal's
decision and a Confirm card (TASKLESS). It holds only while the row is the same occurrence (`occurrence`: when it was
asked, and what it asks), so a request asked again, a goal decision filed again or a new card is never hidden; one
settled, expired or now someone else's is not listed, snoozed or not, so Unsnooze brings nothing of it back.

The snoozes are rows of the person's Inbox marks (`inbox_marks`, backend/inbox_marks.py), one store for both: an ask
on a task is the Inbox item `ask:<visit>:<requirement>`, any other row its Needs-you id (`item_ref`), held at the
version `<asked_at>|<ask_version>` (`at_version`). A pin on the same row stays when the snooze ends.

Nobody else's list changes, and the task does not: its bot is not told, not woken and not held, and the whole-task
snooze (`POST /api/v2/tasks/{tid}/snooze`) stays what it is. Only a person the ask waits on snoozes it, for themselves
(or their own Assistant, with their rights); no one reads or changes another person's snoozes, and a bot never does.

    POST /api/v2/needs-you/snooze    {id, until}  the ask leaves the caller's list until `until` (at most a year on)
    POST /api/v2/needs-you/unsnooze  {id}         it is back now
    GET  /api/v2/needs-you/snoozed                the caller's snoozed asks, as Needs you lists them, each with its end
"""

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from fastapi import Request
from pydantic import Field

from . import api_routing
from .deps import Injected
from .models import Contract
from .store import H, Problem
from .api_contract import api_v2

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


router = api_routing.router()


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
