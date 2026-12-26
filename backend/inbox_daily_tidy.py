"""The daily Inbox tidy: once a company day, each person's Assistant goes through what is left in their Inbox's main list
after the fixed cleanup rules (backend/inbox_tidy.py) and clears what is past, resolved elsewhere or a duplicate.

On for every person by default; each turns it off for themselves (`PREF`, GET/PUT /api/v2/me/assistant `inbox_tidy`).
It is plain server code on a Heartbeat step (backend/heartbeat.py `inbox_tidy`, on the models lane): a few people a
pass, each once a company day (assistant.morning_day). It asks Decide one choice per item (questions/inbox-tidy.json):
keep, past, resolved or duplicate, and acts only at the set's `clear` confidence.

What it may do, as the person's Assistant (`auth.chat_person`, the marks' `by` is `assistant:<person>`), through the
person's own mark writes (inbox_marks.put, each at the version read, so an item that moved is left alone):
- a thread: Done at its version;
- an ask an agent made of the person, or an unread mail: snoozed SNOOZE_DAYS.
Nothing else: it never replies, approves, sends, archives or edits. Every mark is undone by clearing it (PUT
/api/v2/inbox/marks `clear_state`), and a new message, a new ask or new mail brings the item back by itself.

What it never looks at: anything pinned, snoozed, marked or passed to others, any DM (a personal thread, even
one an agent wrote last), a thread with a person's @ of them (only threads agents alone raised, `_bot`, or with no @ of them), an ask a
person made, an access or key card, and mail that needs its owner. At most MAX_ITEMS a day, oldest first, within the
pass's time. An item it kept is not asked again at the same version for RECHECK_DAYS; one the person brought back
(undid) is not asked again until it moves (their undo keeps it at that version, inbox_rank.held). `duplicate` is only of
an item that stays: each item is shown the titles of what it is not asked about and of newer items, never of older ones
it could clear in the same run, and a `duplicate` is kept when any item it was shown is cleared in the same run, so two
copies never both go.

The person sees one line in their Inbox ("Tidied 9 items") that opens the list (GET /api/v2/inbox/tidied): each item
still held by the Assistant's mark, from this run or an earlier one, with a one-line reason and an Undo. The runs are
kept in the person's own `preferences` row (`RUN_PREF`), never in events (the company owner reads those): the
`inbox.tidied` event carries counts alone.
"""

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import Request

from clients import judge as J

from . import api_routing
from . import decide_groups as DG
from . import inbox_marks
from .api_answers import inbox as answers
from .api_contract import api_v2
from .deps import Injected
from .store import H, Problem

LOG = logging.getLogger("tico.inbox_daily_tidy")

PREF = "assistant.inbox_tidy"  # per-person preference: False turns their daily tidy off (on when unset)
RUN_PREF = "assistant.inbox_tidied"  # the person's runs: last day, what is still cleared, what was kept
QUESTION_SET = "inbox-tidy"
CLEAR_AT = 0.85  # inbox-tidy.json's `clear`, for a company's own copy of the set that has none
MAX_ITEMS = 40  # items asked about per person a day at most (oldest first)
MAIL_MOST = 15  # of them mail at most: each mail is a call of its own
SNOOZE_DAYS = 7  # a tidied ask or mail is snoozed this long (it comes back sooner on anything new)
RECHECK_DAYS = 3  # an item kept is not asked again at the same version for this long
PEOPLE_PER_PASS = 3  # people tidied in one Heartbeat pass; the rest wait for the next (the step runs every 10 minutes)
PASS_SECONDS = 120  # no new person, nor Decide call, is started in a pass after this long (the models lane is shared)
OTHERS = 15  # titles of the other tasks and threads sent with each item, for `duplicate`
TITLE_CHARS = 100
LISTED_MOST = 200  # cleared items kept in the list (newest first)
REASONS = {
    "past": "Already past",
    "resolved": "Resolved elsewhere",
    "duplicate": "Duplicate of another item",
}


# ------------------------------------------------------------------------------------------- the person's switch
def on_for(c: Any, actor: str) -> bool:
    """Whether this person's daily Inbox tidy is on (on unless they turned it off)."""
    row = c.execute("SELECT value FROM preferences WHERE actor=? AND key=?", (actor, PREF)).fetchone()
    if not row:
        return True
    try:
        return json.loads(row[0]) is not False
    except ValueError:
        return True


def set_on(c: Any, actor: str, on: bool) -> None:
    _put(c, actor, PREF, bool(on))


def _put(c: Any, actor: str, key: str, value: Any) -> None:
    c.execute(
        "INSERT INTO preferences(actor,key,value,updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(actor,key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (actor, key, json.dumps(value), H.now()),
    )


def last_run(c: Any, actor: str) -> dict[str, Any]:
    row = c.execute("SELECT value FROM preferences WHERE actor=? AND key=?", (actor, RUN_PREF)).fetchone()
    try:
        found = json.loads(row[0]) if row else {}
    except ValueError:
        found = {}
    return found if isinstance(found, dict) else {}


# ------------------------------------------------------------------------------------------- the daily pass
def due(c: Any, day: str) -> list[str]:
    """The people whose tidy is on and has not run this company day, in a steady order."""
    rows = c.execute(
        "SELECT 'human:' || h.id FROM humans h "
        "LEFT JOIN preferences p ON p.actor='human:' || h.id AND p.key=? "
        "LEFT JOIN preferences r ON r.actor='human:' || h.id AND r.key=? "
        "WHERE COALESCE(p.value, 'true') <> 'false' "
        "AND (r.value IS NULL OR NOT json_valid(r.value) OR COALESCE(json_extract(r.value, '$.day'), '') <> ?) "
        "ORDER BY h.id",
        (PREF, RUN_PREF, day),
    ).fetchall()
    return [str(r[0]) for r in rows]


def sweep(store: Any, auth: Any, *, most: int = PEOPLE_PER_PASS) -> int:
    """One pass: the tidy of up to `most` people due today. One person's failure is logged by its exception type alone
    and recorded as their run, so it never stops the others nor repeats all day. How many items were cleared."""
    from . import assistant

    if store.settings.demo or store.settings.rehearsal:
        return 0
    day = assistant.morning_day()[0]
    with store.read() as c:
        people = due(c, day)[:most]
    deadline = time.monotonic() + PASS_SECONDS
    cleared = 0
    for actor in people:
        if time.monotonic() > deadline:
            break
        try:
            cleared += tidy(store, auth, actor, day, deadline=deadline)
        except Exception as exc:  # noqa: BLE001 - one person's tidy that fails must not stop the rest
            LOG.warning("Inbox tidy failed for one person: %s", type(exc).__name__)
            try:
                with store.transaction() as c:
                    run = last_run(c, actor)
                    if run.get("day") != day:  # tidy records what it cleared before it fails; never erase that
                        _put(c, actor, RUN_PREF, {**run, "day": day, "at": H.now(), "status": "failed"})
            except Exception as again:  # noqa: BLE001 - the step goes on to the next pass all the same
                LOG.warning("Inbox tidy could not record a failed run: %s", type(again).__name__)
    return cleared


def _record(
    c: Any,
    actor: str,
    day: str,
    items: list[dict[str, Any]],
    kept: dict[str, Any],
    *,
    status: str = "ok",
) -> None:
    _put(
        c,
        actor,
        RUN_PREF,
        {
            "day": day,
            "at": H.now(),
            "status": status,
            "items": items[:LISTED_MOST],
            "kept": kept,
        },
    )


def _moment(value: object) -> datetime | None:
    at = H.parse_ts(value) if value else None
    return at.replace(tzinfo=timezone.utc) if at is not None and at.tzinfo is None else at


def _clip(value: object, n: int = TITLE_CHARS) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def eligible(cd: dict[str, Any]) -> bool:
    """Whether the tidy may look at this main-list card at all (see the module's docstring)."""
    lane = cd.get("lane")
    if cd.get("_person"):
        return False  # a person waits on the reader in it (inbox_rank.protected)
    if lane == "threads":
        if cd.get("audience") == "personal":
            return False  # a DM (a person's own room), even one an agent wrote last
        return bool(cd.get("_bot")) or not (cd.get("mention") or cd.get("direct"))
    if lane == "tasks":
        return cd.get("kind") == "ask" and bool(cd.get("snoozable")) and str(cd.get("sender") or "").startswith("bot:")
    if lane == "mail":
        return not cd.get("needs_owner")
    return False


def tidy(store: Any, auth: Any, actor: str, day: str, *, deadline: float | None = None) -> int:
    """One person's tidy for `day`: how many items it cleared. Always records the run (so it runs once a day), with
    what it cleared so far when it fails. No Decide call is started after `deadline` (time.monotonic)."""
    from . import channel_hooks, inbox, inbox_cache, inbox_folds

    with store.read() as c:
        who = auth.chat_person(c, actor, store.settings.assistant_bot)
        engine = inbox_cache.engine_for(store, c, actor) if who is not None else None
        previous = last_run(c, actor)
    if who is None or engine is None:
        with store.transaction() as c:
            _record(
                c,
                actor,
                day,
                [it for it in previous.get("items") or [] if isinstance(it, dict)],
                previous.get("kept") or {},
                status="off" if who is not None else "gone",
            )
        return 0
    prefetched = inbox._prefetch_mail(store, who, actor)  # pyright: ignore[reportPrivateUsage]
    with store.read_transaction() as c:
        rules = inbox.rules_of(c, actor)["rules"]
        mail = channel_hooks.mail().inbox_mail_finish(c, *prefetched) if prefetched is not None else None
        built = inbox.build(c, auth, who, store, prefetched_mail=mail)
        if rules.strip():
            versions = {ref: str(cd.get("item_version") or "") for ref, cd in built.by_ref.items()}
            inbox.apply(built, inbox_cache.rank_cached(actor, rules, inbox.rank_versions(built), engine))
            inbox._fold(built, inbox_folds.cached(actor, versions))  # pyright: ignore[reportPrivateUsage]
        held = inbox_marks.marks(c, actor)
        main = [
            cd
            for cd, r in inbox._visible(built)  # pyright: ignore[reportPrivateUsage]
            if r.section == "main" and not built.pins.get(cd["item_ref"])
        ]
        for cd in main:
            if cd["lane"] == "tasks":
                cd["item_version"] = inbox.task_version(c, cd)
        main = [cd for cd in main if not _marked(held.get(cd["item_ref"]), str(cd.get("item_version") or ""))]
        teammates = inbox._teammates(c) if any(cd["lane"] == "mail" for cd in main) else set()  # pyright: ignore[reportPrivateUsage]
        statuses = _task_statuses(c, [cd.get("task_id") for cd in main if cd["lane"] == "threads"])
        now = built.now
        carried = _carry(c, actor, previous)
        candidates, kept = _candidates(main, previous, day)
        shown = [_others(n, candidates, main) for n in range(len(candidates))]
        states = [
            _state(cd, others, teammates, statuses, now, inbox) for cd, others in zip(candidates, shown, strict=True)
        ]
    verdicts = _ask(store, engine, candidates, states, deadline)
    cleared: list[dict[str, Any]] = []
    gone: set[str] = set()
    status = "failed"
    try:
        # Duplicates last, newest first, each only while every item it was shown stays: it is a copy of one of them.
        dup = [verdicts.get(cd["item_ref"]) == "duplicate" for cd in candidates]
        for n in sorted(range(len(candidates)), key=lambda n: (dup[n], -n if dup[n] else n)):
            cd = candidates[n]
            ref, version = cd["item_ref"], str(cd.get("item_version") or "")
            choice = verdicts.get(ref)
            if choice is None or (choice == "duplicate" and any(o["item_ref"] in gone for o in shown[n])):
                continue
            if choice == "keep":
                kept[ref] = [version, day]
                continue
            done = _clear(store, auth, who, actor, cd)
            if done is not None:
                gone.add(ref)
                cleared.append({**done, "reason": REASONS[choice], "title": _clip(cd.get("title"), 200), "day": day})
        status = "ok"
    finally:
        with store.transaction() as c:
            _record(c, actor, day, cleared[::-1] + carried, kept, status=status)
            if status == "ok":
                H.event(c, actor, "inbox.tidied", day, {"cleared": len(cleared), "asked": len(verdicts)})
    if cleared:
        inbox_cache._tell(store, actor)  # pyright: ignore[reportPrivateUsage]  (an open Inbox reads again)
    return len(cleared)


def _task_statuses(c: Any, task_ids: list[Any]) -> dict[str, str]:
    ids = sorted({str(t) for t in task_ids if t})
    out: dict[str, str] = {}
    for part in H.chunks(ids):
        for r in c.execute(
            "SELECT id, status FROM tasks WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(part),)
        ):
            out[str(r["id"])] = str(r["status"] or "")
    return out


def _carry(c: Any, actor: str, previous: dict[str, Any]) -> list[dict[str, Any]]:
    """The earlier runs' items their marks still hold, listed on."""
    items = [it for it in previous.get("items") or [] if isinstance(it, dict) and it.get("item_ref")]
    holding = {str(it["item_ref"]) for it, _mark in _holding(c, actor, items)}
    return [it for it in items if str(it["item_ref"]) in holding]


def _marked(row: dict[str, Any] | None, version: str) -> bool:
    """Whether the person's mark takes the item out of the tidy's hands: any state or pin, or their undo at this
    version (inbox_rank.held)."""
    return bool(row) and bool(row.get("state") or row.get("pinned") or row.get("kept_version") == version)


def _candidates(
    main: list[dict[str, Any]], previous: dict[str, Any], day: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """(the cards to ask about today, oldest first; the kept answers still standing, {ref: [version, day]})."""
    today = datetime.fromisoformat(day).date()
    before = previous.get("kept")
    before = before if isinstance(before, dict) else {}
    kept: dict[str, Any] = {}
    asked: list[dict[str, Any]] = []
    mail = 0
    for cd in sorted(
        main,
        key=lambda cd: (_moment(cd.get("created_at")) or datetime.max.replace(tzinfo=timezone.utc), cd["item_ref"]),
    ):
        if not eligible(cd):
            continue
        ref, version = cd["item_ref"], str(cd.get("item_version") or "")
        mine = before.get(ref)
        if isinstance(mine, list) and len(mine) == 2 and mine[0] == version:
            try:
                fresh = (today - datetime.fromisoformat(str(mine[1])).date()).days < RECHECK_DAYS
            except ValueError:
                fresh = False
            if fresh:
                kept[ref] = mine
                continue
        if len(asked) >= MAX_ITEMS or (cd["lane"] == "mail" and mail >= MAIL_MOST):
            continue
        mail += cd["lane"] == "mail"
        asked.append(cd)
    return asked, kept


def _others(n: int, candidates: list[dict[str, Any]], main: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The tasks and threads candidate `n` is shown for `duplicate`: what is not asked about today, and newer items
    (asked later in the oldest-first order), never an older one this run could clear too."""
    asked = {id(o) for o in candidates}
    stays = [o for o in main if id(o) not in asked] + candidates[n + 1 :]
    return [o for o in stays if o["lane"] in ("tasks", "threads") and o.get("title")][:OTHERS]


def _state(
    cd: dict[str, Any],
    others: list[dict[str, Any]],
    teammates: set[str],
    statuses: dict[str, str],
    now: datetime,
    inbox: Any,
) -> dict[str, Any]:
    item = dict(inbox.score_input(cd, teammates))
    newest = _moment(cd.get("created_at"))
    if newest is not None:
        item["age_days"] = max(0, int((now - newest).total_seconds() // 86400))
    if cd.get("due_at"):
        item["due_at"] = str(cd["due_at"])[:10]
    if cd["lane"] == "threads" and cd.get("task_id") and statuses.get(str(cd["task_id"])):
        item["task_status"] = statuses[str(cd["task_id"])]
    return {"item": item, "others": [_clip(o.get("title")) for o in others]}


def _ask(
    store: Any, engine: Any, cards: list[dict[str, Any]], states: list[dict[str, Any]], deadline: float | None = None
) -> dict[str, str]:
    """{item_ref: the choice} for the cards Decide answered at the `clear` confidence or above, else `keep` for the
    ones it answered below it; a card whose call failed, or was not made by `deadline`, is left out (asked another
    day). Mail is asked one a call (outside text never shares one); tasks and threads up to decide_groups.MOST a call."""
    if not cards:
        return {}
    qset = J.load_set(QUESTION_SET)
    label, at = qset["label"], float(qset["thresholds"].get("clear", CLEAR_AT))
    question = {"verdict": qset["questions"]["verdict"]}
    out: dict[str, str] = {}
    for size, which in ((1, "mail"), (DG.MOST, "internal")):
        places = [n for n, cd in enumerate(cards) if (cd["lane"] == "mail") == (which == "mail")]
        if not places:
            continue
        items = [(states[n], question) for n in places]
        replies: list[Any] = [None] * len(items)
        calls: list[Any] = []
        for run in DG.packs(items, size):
            if deadline is not None and time.monotonic() > deadline:
                break
            for place, reply in zip(run, DG.ask_run(engine, [items[p] for p in run], label, calls, run), strict=True):
                replies[place] = reply
        if not calls:
            continue
        with store.transaction() as c:
            for call in calls:
                H.event(c, H.TICO_ACTOR, "judge.call", label, DG.audit_row(call, label, about="inbox"))
        for n, reply in zip(places, replies, strict=True):
            if not isinstance(reply, dict):
                continue
            try:
                picked, sure = J.choice(reply.get("answers") or {}, "verdict")
            except (KeyError, TypeError, ValueError):
                continue
            picked = str(picked)
            out[cards[n]["item_ref"]] = picked if picked in REASONS and float(sure) >= at else "keep"
    return out


def _clear(store: Any, auth: Any, who: Any, actor: str, cd: dict[str, Any]) -> dict[str, Any] | None:
    """Mark one card as the person's Assistant: a thread Done, an ask or a mail snoozed SNOOZE_DAYS, at the version
    read. None when it moved, was marked since, or may no longer be marked."""
    ref, seen, lane = cd["item_ref"], str(cd.get("item_version") or ""), cd["lane"]
    mail_version = None
    try:
        if lane == "mail":
            mail_version = inbox_marks._live_mail_version(store, who, ref, fresh=False)  # pyright: ignore[reportPrivateUsage]
            if mail_version is None or mail_version != seen:
                return None
        state = "done" if lane == "threads" else "snoozed"
        until = H.shift(H.now(), days=SNOOZE_DAYS) if state == "snoozed" else None
        body = inbox_marks.InboxMark(item_ref=ref, state=state, until=until, expected_version=seen)
        with store.transaction() as c:
            if _marked(inbox_marks.marks(c, actor, [ref]).get(ref), seen):
                return None  # the person marked it since it was read
            if c.execute(
                "SELECT 1 FROM inbox_item_threads WHERE owner_actor=? AND item_ref=? AND passed_at IS NOT NULL",
                (actor, ref),
            ).fetchone():
                return None
            inbox_marks.put(c, auth, who, body, mail_version)
            row = inbox_marks.marks(c, actor, [ref]).get(ref)
    except Problem:
        return None
    if not row:
        return None
    return {"item_ref": ref, "lane": lane, "state": row["state"], "until": row["until"], "version": row["at_version"]}


# ------------------------------------------------------------------------------------------- what it cleared
def _holding(c: Any, person: str, items: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(item, its mark) for each cleared item the Assistant's mark still holds: same state and version, a thread not
    moved since, a snooze not yet woken. An item the person brought back or that came back by itself is left out."""
    from . import inbox_threads

    items = [it for it in items if isinstance(it, dict) and it.get("item_ref")]
    if not items:
        return []
    marks = inbox_marks.marks(c, person, [str(it["item_ref"]) for it in items])
    roots = [str(it["item_ref"]).partition(":")[2] for it in items if str(it["item_ref"]).startswith("thread:")]
    current = inbox_threads.current_versions(c, person, roots) if roots else {}
    now = datetime.now(timezone.utc)
    out = []
    for it in items:
        ref = str(it["item_ref"])
        mark = marks.get(ref)
        if not mark or mark.get("state") != it.get("state") or str(mark.get("at_version")) != str(it.get("version")):
            continue
        if not str(mark.get("by") or "").startswith("assistant:"):
            continue
        if ref.startswith("thread:") and current.get(ref.partition(":")[2]) != mark.get("at_version"):
            continue
        if mark.get("state") == "snoozed" and not ((_moment(mark.get("until")) or now) > now):
            continue
        out.append((it, mark))
    return out


def tidied(c: Any, person: str) -> dict[str, Any]:
    """The person's last run (when) and each item a run cleared that its mark still holds, newest first."""
    run = last_run(c, person)
    out = [
        {
            "item_ref": str(it["item_ref"]),
            "lane": it.get("lane"),
            "title": str(it.get("title") or ""),
            "reason": str(it.get("reason") or ""),
            "state": mark["state"],
            "until": mark.get("until"),
        }
        for it, mark in _holding(c, person, run.get("items") or [])
    ]
    return {"at": run.get("at"), "items": out}


router = api_routing.router()


@router.get(
    "/api/v2/inbox/tidied",
    **api_v2(
        "Inbox",
        "getInboxTidied",
        "What your Assistant's daily Inbox tidy cleared and still holds: each item with its title, a one-line "
        "reason and its mark (Done, or snoozed until). Undo one with PUT /api/v2/inbox/marks `clear_state`. Only you, signed "
        "in yourself",
        answers.InboxTidied,
    ),
)
def get_tidied(request: Request, deps: Injected) -> dict[str, Any]:
    store: Any = deps.store
    who = request.state.identity
    me = inbox_marks.person(who)
    if getattr(who, "via", ""):
        # The list names mail subjects: the person's own screen reads it, never a turn of their Assistant.
        raise Problem("forbidden", "Only you see what your Inbox tidy cleared", 403)
    with store.read() as c:
        return tidied(c, me)


def pass_step(store: Any, auth: Any) -> tuple[str | None, bool]:
    """The Heartbeat step's run: (words, quiet)."""
    cleared = sweep(store, auth)
    if not cleared:
        return None, True
    return f"Inbox tidy cleared {cleared} item{'s' if cleared != 1 else ''}", False
