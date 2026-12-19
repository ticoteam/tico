# pyright: strict
"""The Inbox's order: which section each item is in and its place there, from the item and the person's mark alone.

A pure function of its inputs (no database, no clock but `now`), so one read of the items gives one order, and the
same items give the same order on every page.

This is Stage 3, which every read applies; Stage 2 is the model's answers about each item against the person's Inbox
Rules (backend/inbox_cache.py), handed in on the item (`p_needs_me`, `priority`, `p_hide`). The model reads only what
does not change with the clock; age, due dates and what an item holds up are counted here alone.

The score is `base + boost`. `base` is 0.50 for an item no model has scored; a scored one (`p_needs_me`, `priority`
0 to 3, possibly fractional) is `0.50 * p_needs_me + 0.50 * priority / 3`. The boost adds 0.30 for an overdue item or 0.15 for one due
within DUE_SOON_HOURS, 0.10 for each open task it holds up (at most 0.20), 0.10 for a DM, a mention or a reply to the
person, and 0.10 for mail an automation left for its owner (NEEDS_OWNER_LABEL); it takes off 0.05 * log2(1 + age in
days), at most 0.20, so an old item sinks but never below a new one by more than that.

Sections, first match wins:
- `snoozed`: the person snoozed it, its time is to come and it is still the version they snoozed;
- `done`: they marked a thread Done, and it is still that version (left out of every list): its next message is a new
  version, so it comes back;
- `main`: they pinned it;
- `hidden`: it is a thread whose newest message the person wrote (`mine_last`): the ball is in someone else's court,
  as sent mail is; the next message from anyone else is a new version, and it is back;
- `hidden`: it is mail from the person's own address or from a mailbox the company runs and connected, a shared or
  agent inbox (`own_sender`, backend/modules/channels/mail/inbox_mail.py `own_senders`); never a teammate's own address;
- `hidden`: it is mail with no new message for MAIL_QUIET_DAYS (`quiet_mail`);
- `hidden`: it is about the same matter as a card in the main list (`folded_into`, backend/inbox_folds.py);
- `hidden`: a model scored it and its `p_hide` is HIDE_AT or more;
- `main`: anything else.
Neither of the last two hides a `protected` item: a person's open @ of the reader or a DM from a person they have not
read (`person_waits`), or one the reader's mark holds (`held`). Every cleaner skips a protected item too
(backend/inbox.py `auto_clear`, backend/inbox_tidy.py, backend/inbox_daily_tidy.py).
Within a section: score, highest first, then oldest first, then by `item_ref`.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

DUE_SOON_HOURS = 48
# Tuned on Jev 1.16 (clients/judge.py MODEL), Dec 18: on 89 hand-labeled live items (not committed) 0.80 hides 93% of the noise with 3 of 48
# keepers hidden (1.14 at 0.70: 83%, 4).
HIDE_AT = 0.80
UNSCORED = 0.50
MAIL_QUIET_DAYS = 30  # unpinned, unsnoozed mail whose newest message is this old goes to Hidden (back on new mail)
# When rules have settled, an unscored tail item (past TOP or failed) sits below scored normal items rather than
# jumping ahead of them at 0.50, while due/blocking/direct boosts still lift genuinely urgent unscored items.
UNSCORED_SETTLED = 0.20
SECTIONS = ("main", "hidden", "snoozed", "passed")  # the lists the Inbox shows; `done` is never listed
WOKEN_DAYS = 30  # a woken snooze still holds its item this long (its mark is kept as long: inbox_marks.collect)


@dataclass(frozen=True)
class Item:
    """What the order reads of one Inbox item."""

    item_ref: str
    lane: str  # tasks | threads | mail
    created_at: str
    item_version: str
    due_at: str = ""
    blocking: int = 0  # open tasks the person may read that it holds up
    direct: bool = False  # a DM, a mention or a reply to the person
    needs_owner: bool = False  # mail an automation left for its owner
    open_mention: bool = False  # a thread with an open @ of the person: only such a thread can be Done
    person_waits: bool = False  # a person's open @ of the reader, or a DM a person wrote that the reader has not read
    mine_last: bool = False  # a thread whose newest message the person wrote (backend/inbox_threads.py `_mine_last`)
    own_sender: bool = False  # mail whose newest message is from the person or a company inbox (inbox_mail.own_senders)
    p_needs_me: float | None = None
    priority: float | None = None
    p_hide: float | None = None
    folded_into: str = ""  # the main-list card it is a duplicate of


@dataclass(frozen=True)
class Mark:
    """The person's mark on the item (a row of `inbox_marks`), or the snooze Needs you already found."""

    state: str | None = None  # snoozed | done
    until: str | None = None
    at_version: str | None = None
    pinned: bool = False
    passed: bool = False
    kept: str | None = None  # the version at which the person brought the item back (undid a clear)


def mark_of(row: dict[str, Any] | None, *, passed: bool = False) -> Mark | None:
    """A row of `inbox_marks` (or None) as a Mark."""
    if not row:
        return Mark(passed=True) if passed else None
    return Mark(
        row.get("state"),
        row.get("until"),
        row.get("at_version"),
        bool(row.get("pinned")),
        passed=passed,
        kept=row.get("kept_version"),
    )


@dataclass(frozen=True)
class Ranked:
    item: Item
    section: str
    score: float


def _moment(value: str) -> datetime | None:
    """A stored time as an aware datetime, or None when it does not read as one."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        found = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=timezone.utc)


def scored(item: Item) -> bool:
    return item.p_needs_me is not None and item.priority is not None


def score(item: Item, now: datetime, *, unscored_base: float = UNSCORED) -> float:
    """`base + boost` (see the module's docstring), rounded to four places so equal scores compare equal."""
    if scored(item):
        base = 0.50 * float(item.p_needs_me or 0.0) + 0.50 * (max(0.0, min(3.0, float(item.priority or 0.0))) / 3.0)
    else:
        base = unscored_base
    boost = 0.0
    due = _moment(item.due_at)
    if due is not None:
        if due < now:
            boost += 0.30
        elif due <= now + timedelta(hours=DUE_SOON_HOURS):
            boost += 0.15
    boost += min(0.20, 0.10 * max(0, item.blocking))
    if item.direct:
        boost += 0.10
    if item.needs_owner:
        boost += 0.10
    created = _moment(item.created_at)
    if created is not None and created < now:
        age_days = (now - created).total_seconds() / 86400.0
        boost -= min(0.20, 0.05 * math.log2(1.0 + age_days))
    return round(base + boost, 4)


def quiet_mail(item: Item, now: datetime, mark: Mark | None = None) -> bool:
    """Mail whose newest message is MAIL_QUIET_DAYS old or more (a mail card's `created_at` is its newest message's),
    and whose snooze, if it had one, woke as long ago: a snooze's wake counts as activity."""
    if item.lane != "mail":
        return False
    cutoff = now - timedelta(days=MAIL_QUIET_DAYS)
    newest = _moment(item.created_at)
    woke = _moment(mark.until or "") if mark is not None and mark.state == "snoozed" else None
    return newest is not None and newest <= cutoff and (woke is None or woke <= cutoff)


def held(mark: Mark | None, version: str, now: datetime, woken_days: int = WOKEN_DAYS) -> bool:
    """Whether the person's mark keeps the item as it is: a pin, a snooze of this version not yet woken or woken within
    `woken_days`, or their undo of a clear at this version (`kept`)."""
    if mark is None:
        return False
    if mark.pinned or (mark.kept is not None and mark.kept == version):
        return True
    until = _moment(mark.until or "") if mark.state == "snoozed" and mark.at_version == version else None
    return until is not None and until > now - timedelta(days=woken_days)


def protected(item: Item, mark: Mark | None, now: datetime) -> bool:
    """Never hidden by a rule nor cleared by a cleaner: a person waits on the reader (`person_waits`), or the reader's
    mark holds it (`held`)."""
    return item.person_waits or held(mark, item.item_version, now)


def section(item: Item, mark: Mark | None, now: datetime) -> str:
    """The item's section, by the precedence in the module's docstring."""
    if mark is not None:
        current = mark.at_version == item.item_version
        until = _moment(mark.until or "")
        if mark.state == "snoozed" and current and until is not None and until > now:
            return "snoozed"
        if mark.state == "done" and current and item.lane == "threads":
            return "done"
        if mark.passed:
            return "passed"
        if mark.pinned:
            return "main"
    if item.mine_last:
        return "hidden"
    if item.own_sender and item.lane == "mail":
        return "hidden"
    if quiet_mail(item, now, mark):
        return "hidden"
    if (item.folded_into or (item.p_hide is not None and item.p_hide >= HIDE_AT)) and not protected(item, mark, now):
        return "hidden"
    return "main"


def order_key(score_: float, created_at: str, item_ref: str) -> tuple[float, datetime, str]:
    """An item's place in the order: score high to low, then oldest first (no time: last), then by ref. A page's
    cursor is this key of its last item (backend/inbox.py)."""
    return (-score_, _moment(created_at) or datetime.max.replace(tzinfo=timezone.utc), item_ref)


def rank(items: list[tuple[Item, Mark | None]], now: datetime, *, unscored_base: float = UNSCORED) -> list[Ranked]:
    """Every item with its section and score, each section in its order (sections interleave: filter by `section`)."""
    out = [
        Ranked(item, section(item, mark, now), score(item, now, unscored_base=unscored_base)) for item, mark in items
    ]
    out.sort(key=lambda r: order_key(r.score, r.item.created_at, r.item.item_ref))
    return out
