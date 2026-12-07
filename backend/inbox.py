"""The Inbox: everything waiting on a person in one list, read from where it lives each time (nothing of it is stored).

Three lanes:
- Tasks: their Needs you (views.needs_shown: every ask, task to share, Paused cause, request, goal decision,
  Confirm card and notice, each wait its own item) and the writes held for their review (`org_rule_holds`, listed here
  alone). An ask is `ask:<visit>:<requirement>`, a hold `hold:<id>`, any other row its Needs-you id.
- Threads: Catch up's roots, less held writes, and the open @mentions on task threads, a bot's as a person's
  (backend/inbox_threads.py).
- Mail: the unread INBOX threads of their own mailbox, read live as metadata and kept in memory for half an hour
  (channel_hooks.mail().inbox_mail). A Gmail that is not set up, refuses or is down is `mail_status`, never a failure.

Each item gets a section and a score (backend/inbox_rank.py) from the item, the person's mark on it
(backend/inbox_marks.py) and, while they have Inbox Rules, Decide's answers about it against them
(backend/inbox_cache.py): `main`, `hidden` (their rules hid it) or `snoozed`. A read asks about the first
inbox_cache.TOP items of the main list and waits a moment for them (`scoring` while some are still asked; the
person's open Inbox reads again when they land); `ranked_by` says whether the rules were applied: `rules`,
`rules_off` (Decide is off, unavailable or at its cap: nothing hidden) or `default` (no rules, no model asked).

    GET /api/v2/inbox?lane=&section=main|hidden|snoozed&cursor=&refresh=   one page of a section, byte-capped
    GET /api/v2/inbox/count                                                {main, hidden, snoozed, capped}
    PUT /api/v2/inbox/rules {rules} | {prioritize?, deprioritize?, hide?, other?}  the person's Inbox Rules

The rules are one text (what Decide reads, what Revert puts back). Its Prioritize, Deprioritize and Hide sections are
headings in it (`parse_rules`, `compose_rules`), so the Inbox shows a box for each and the Assistant may change one alone;
text under no heading, as rules written before the sections were, is `other` and is kept as written.

Counts stop at COUNT_SHOWN (`capped`: 99+), as the menu's badge always has. Only the person reads their Inbox, or their
own Assistant: personal mail's senders and subjects taint an Assistant turn that reads them, as Mail's routes do.
"""

import base64
import dataclasses
import json
import math
import re
from datetime import datetime, timezone
from email.utils import parseaddr
from typing import Any, cast

from fastapi import Request
from pydantic import Field

from . import api_routing
from . import inbox_marks
from . import inbox_cache
from . import inbox_rank as rank_
from .api_answers import inbox as answers
from .api_contract import api_v2, error
from .deps import Injected
from .models import Contract
from .store import H, Problem

PAGE = 30
PAGE_MAX = 50
PAGE_BYTES = 64 * 1024
COUNT_SHOWN = 99  # thread_rail.CATCH_UP_SHOWN: the badge says 99+ past it
HOLDS_SHOWN = 500  # thread_rail.ATTENTION_SCAN: held writes read for one Inbox
RULES_PREF = "inbox.rules"
RULES_MAX = 4000
# The rules' sections, in the order they are written: `other` (text under no heading) first, then each heading's.
RULE_SECTIONS = ("prioritize", "deprioritize", "hide")
RULE_PARTS = ("other", *RULE_SECTIONS)
_HEADING = re.compile(r"^(prioritize|deprioritize|hide)\s*:\s*(.*)$", re.IGNORECASE)
LINE_MAX = 240
SECTIONS = ("main", "hidden", "snoozed")
LANE_FILTERS = ("all", "tasks", "threads", "mail")
MAIL_STATUSES = ("ok", "unconfigured", "refused", "unavailable")


def _clip(text: object, n: int = LINE_MAX) -> str:
    out = " ".join(str(text or "").split())
    return out if len(out) <= n else out[: n - 1].rstrip() + "…"


def _ref(it: dict[str, Any]) -> str:
    """A Needs-you wait's Inbox ref: an ask under `ask:`, a task to share `task:<id>`, any other its own id."""
    if it["kind"] == "task":
        return "task:" + str(it["task_id"])
    return inbox_marks.ref_of(str(it["id"]))


def _waits(c: Any, auth: Any, who: Any, count_only: bool) -> list[dict[str, Any]]:
    from . import views

    rows = cast(list[dict[str, Any]], views.needs_shown(c, auth, who, count_only=count_only, snoozed="keep"))
    return [w for row in rows for w in views.needs_waits(row)]


def _holds(c: Any, auth: Any, who: Any) -> list[dict[str, Any]]:
    """The writes held for the person, each with where it is reviewed (`href`): the thread it would land in when they
    read it, else its task, else the company's rules, where holds are listed. A hold has no thread here, so its author,
    a person or a bot, is named only to someone who may see them (`_hold_author`), or not at all."""
    from . import org_rule_check, teammate_access, threads

    v = threads.viewer(auth, who)
    holds = org_rule_check.held_messages(c, v, HOLDS_SHOWN)
    known = teammate_access.Known(c, who, auth) if holds else None
    out = []
    for h in holds:
        row = c.execute("SELECT task_id FROM org_rule_holds WHERE id=?", (h["id"],)).fetchone()
        place = org_rule_check.held_thread(c, v, h["id"])
        task = row["task_id"] if row else None
        href = f"/threads/{place}" if place else f"/task/{task}" if task else "/rules"
        out.append({**dict(h), "href": href, "author": _hold_author(known, h["author"])})
    return out


def _hold_author(known: Any, author: Any) -> str | None:
    """A held write's author as its card may name them: nobody for a bot the person may not see (Known.strangers), a
    person they may not see named only as Known.name allows, else the author."""
    if known is None or not author or author in known.strangers:
        return None
    return known.name(author, None) or None


HOLD_LINES = {
    "reviewer": "A write is held for your review",
    "author": "Your write is held for review",
    "represented": "A write by your bot is held for review",
}


def tasks_lane(c: Any, auth: Any, who: Any, count_only: bool = False) -> list[dict[str, Any]]:
    """The Tasks lane's items, oldest first (each with its Needs-you `snoozed_until` when snoozed)."""
    out: list[dict[str, Any]] = []
    for it in _waits(c, auth, who, count_only):
        task: dict[str, Any] = it.get("task") or {}
        ask: dict[str, Any] = it.get("ask") or {}
        out.append(
            {
                "item_ref": _ref(it),
                "lane": "tasks",
                "kind": it["kind"],
                "needs_id": str(it["id"]),
                "task_id": it.get("task_id") or ((it.get("task_ids") or [None])[0]),
                "requirement_id": it.get("requirement_id"),
                "title": _clip(task.get("title") or it.get("about") or it.get("line"), 200),
                "line": _clip(it.get("line")),
                "sender": ask.get("asked_by") or it.get("from_id") or (it.get("bots") or [None])[0],
                "created_at": str(it.get("since") or ""),
                "due_at": str(task.get("due_at") or ""),
                "task_number": task.get("number"),
                "pipeline_id": task.get("pipeline_id"),
                "snoozable": bool(it.get("snoozable")),
                "snoozed_until": it.get("snoozed_until"),
                "href": it.get("href"),
                "_tasks": [str(t) for t in (it.get("task_ids") or [it.get("task_id")]) if t],
                "_wait": it,
            }
        )
    for h in _holds(c, auth, who):
        out.append(
            {
                "item_ref": "hold:" + str(h["id"]),
                "lane": "tasks",
                "kind": "hold",
                "hold_id": str(h["id"]),
                "title": HOLD_LINES.get(str(h.get("role")), "A write is held for review"),
                "line": "",
                "sender": h.get("author"),
                "created_at": str(h.get("created_at") or ""),
                "due_at": "",
                "snoozable": False,
                "snoozed_until": None,
                "href": h["href"],
                "_tasks": [],
            }
        )
    return out


def task_item(c: Any, auth: Any, who: Any, item_ref: str) -> dict[str, Any] | None:
    """The person's Tasks-lane item `item_ref`, as they may read it now, or None."""
    return next((it for it in tasks_lane(c, auth, who, count_only=True) if it["item_ref"] == item_ref), None)


def task_version(c: Any, item: dict[str, Any]) -> str:
    """A Tasks-lane item's version, as its snooze holds it (backend/inbox_marks.py): `<asked_at>|<what it asks>`."""
    wait: dict[str, Any] | None = item.get("_wait")
    if wait is None or wait["kind"] not in inbox_marks.SNOOZABLE:
        return f"{item['created_at']}|"
    if isinstance(wait.get("item_version"), str):
        return wait["item_version"]
    if wait["kind"] in inbox_marks.TASKLESS:
        asked, version = inbox_marks.occurrence(wait)
        return f"{asked}|{version}"
    return f"{wait.get('since') or ''}|{inbox_marks._version(c, wait)}"


class Built:
    """One read of the person's Inbox: every item in its order, with its section, and the lanes' states."""

    def __init__(self) -> None:
        self.ranked: list[tuple[dict[str, Any], rank_.Ranked]] = []
        self.pairs: list[tuple[rank_.Item, rank_.Mark | None]] = []
        self.by_ref: dict[str, dict[str, Any]] = {}
        self.now = _now()
        self.mail_status = "unconfigured"
        self.mailbox: str | None = None
        self.partial = False
        self.pins: dict[str, bool] = {}  # each item's pin, from the marks its section was found with
        self.ranked_by = "default"
        self.scoring = False
        self.order = (
            ""  # which of Decide's answers the order holds (`apply`): a cursor made before others landed is old
        )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _mark(row: dict[str, Any] | None) -> rank_.Mark | None:
    if not row:
        return None
    return rank_.Mark(row.get("state"), row.get("until"), row.get("at_version"), bool(row.get("pinned")))


def build(
    c: Any, auth: Any, who: Any, store: Any, *, lane: str = "all", refresh: bool = False, count_only: bool = False
) -> Built:
    """The person's Inbox (`lane` one lane or all). `count_only` reads no more than sections need."""
    from . import channel_hooks, inbox_marks, inbox_threads, stage_order

    me = str(who.actor)
    out = Built()
    held = inbox_marks.marks(c, me)
    now = out.now

    def marked(root: str, version: str, mention: bool) -> str | None:
        """The section the person's mark puts a thread root in now, when it takes it out of the main list."""
        mark = _mark(held.get("thread:" + root))
        if mark is None:
            return None
        item = rank_.Item("thread:" + root, "threads", "", version, open_mention=mention)
        found = rank_.section(item, mark, now)
        return found if found in ("done", "snoozed") else None

    cards: list[dict[str, Any]] = []
    if lane in ("all", "tasks"):
        cards += tasks_lane(c, auth, who, count_only=count_only)
    if lane in ("all", "threads"):
        pins = {ref.partition(":")[2] for ref, row in held.items() if ref.startswith("thread:") and row.get("pinned")}
        found, out.partial = inbox_threads.items(c, auth, who, marked, pins)
        cards += found
    if lane in ("all", "mail"):
        mail = channel_hooks.mail().inbox_mail(c, who, demo=bool(store.settings.demo), refresh=refresh)
        out.mail_status = str(mail.get("status") or "unavailable")
        out.mailbox = mail.get("mailbox")
        for t in mail.get("threads") or []:
            t = dict(t)
            labels = t.pop("labels", None) or []
            cards.append(
                {
                    **t,
                    "_labels": labels,
                    "lane": "mail",
                    "kind": "mail",
                    "mail_thread_id": t["thread_id"],
                    "title": _clip(t.get("subject") or "(no subject)", 200),
                    "line": "",
                    "sender": _clip(t.get("sender"), 200),
                    "direct": False,
                }
            )
    holding = (
        {}
        if count_only
        else stage_order.blocking(c, auth, who, {cd["item_ref"]: cd["_tasks"] for cd in cards if cd.get("_tasks")})
    )
    pairs: list[tuple[rank_.Item, rank_.Mark | None]] = []
    by_ref: dict[str, dict[str, Any]] = {}
    for cd in cards:
        ref = cd["item_ref"]
        if ref in by_ref:
            continue
        by_ref[ref] = cd
        mark = _mark(held.get(ref))
        version = str(cd.get("item_version") or "")
        if cd["lane"] == "tasks":
            # Needs you holds a snooze only while its ask is the version snoozed (waiting_on.inbox_snoozes), so its
            # `snoozed_until` is the snooze; the pin is the Inbox's own.
            version = "needs"
            until = cd.get("snoozed_until")
            mark = rank_.Mark(
                "snoozed" if until else None, until, "needs" if until else None, bool(mark and mark.pinned)
            )
        item = rank_.Item(
            item_ref=ref,
            lane=cd["lane"],
            created_at=str(cd.get("created_at") or ""),
            item_version=version,
            due_at=str(cd.get("due_at") or ""),
            blocking=holding.get(ref, 0),
            direct=bool(cd.get("direct")),
            needs_owner=bool(cd.get("needs_owner")),
            open_mention=bool(cd.get("mention")),
        )
        pairs.append((item, mark))
    out.pairs, out.by_ref = pairs, by_ref
    out.pins = {item.item_ref: bool(mark and mark.pinned) for item, mark in pairs}
    out.ranked = _ranked(out, pairs)
    return out


def _ranked(
    built: Built, pairs: list[tuple[rank_.Item, rank_.Mark | None]]
) -> list[tuple[dict[str, Any], rank_.Ranked]]:
    """Every item in its section and order, less the main list's threads past the cap on roots bots alone raised
    (inbox_threads.left_out). The cap reads sections, so a Done, snoozed or hidden root never takes a place of it, and
    a list and a count read the same items."""
    from . import inbox_threads

    ranked = [(built.by_ref[r.item.item_ref], r) for r in rank_.rank(pairs, built.now)]
    main = [cd for cd, r in ranked if r.section == "main" and not built.pins.get(cd["item_ref"])]
    out = inbox_threads.left_out(main)
    return [(cd, r) for cd, r in ranked if cd["item_ref"] not in out] if out else ranked


def apply(built: Built, ranking: inbox_cache.Ranking) -> None:
    """Order the Inbox again with Decide's answers (Stage 2) on the items that have one."""
    built.ranked_by, built.scoring = ranking.ranked_by, ranking.scoring
    if not ranking.verdicts:
        return
    held = sorted((ref, v.priority, v.needs_me, v.hide) for ref, v in ranking.verdicts.items() if ref in built.by_ref)
    built.order = inbox_cache.digest(held)[:ORDER_CHARS]
    pairs = []
    for item, mark in built.pairs:
        found = ranking.verdicts.get(item.item_ref)
        if found is not None:
            item = dataclasses.replace(item, p_needs_me=found.needs_me, priority=found.priority, p_hide=found.hide)
        pairs.append((item, mark))
    built.ranked = _ranked(built, pairs)


TEXT_CHARS = inbox_cache.TEXT_CHARS
ORDER_CHARS = 12


def _teammates(c: Any) -> set[str]:
    return {
        str(r[0]).strip().lower() for r in c.execute("SELECT email FROM humans WHERE email IS NOT NULL AND email<>''")
    }


def score_input(cd: dict[str, Any], teammates: set[str]) -> dict[str, Any]:
    """What Decide reads of one item (inbox_cache): only what does not change with the clock, never a body. Mail: its
    stored metadata alone."""
    lane = cd["lane"]
    if lane == "mail":
        name, address = parseaddr(str(cd.get("sender") or ""))
        address = address.strip().lower()
        labels = list(cd.get("_labels") or []) + (["needs-owner"] if cd.get("needs_owner") else [])
        return {
            "lane": "mail",
            "from_name": _clip(name, 200),
            "from_addr": address[:200],
            "subject": _clip(cd.get("subject") or cd.get("title"), 200),
            "labels": sorted(set(labels)),
            "list_id": _clip(cd.get("list_id"), 200),
            "known_sender": bool(address) and address in teammates,
        }
    labels = [str(cd.get("kind") or "")]
    if lane == "threads":
        labels += [str(cd.get("audience") or "")] + [k for k in ("mention", "direct") if cd.get(k)]
    return {
        "lane": lane,
        "from": str(cd.get("_from") or cd.get("sender") or ""),
        "title": _clip(cd.get("title"), 200),
        "labels": [x for x in labels if x],
        "text": _clip(cd.get("line"), TEXT_CHARS),
    }


def readable(c: Any, auth: Any, who: Any, refs: set[str]) -> set[str]:
    """Which of `refs` the person may still read now: a thread root they may read, their own mailbox's mail, a Tasks
    item still in their Tasks lane."""
    from . import channel_hooks, inbox_threads

    out: set[str] = set()
    tasks = {ref for ref in refs if not ref.startswith(("thread:", "mail:"))}
    if tasks:
        out |= tasks & {it["item_ref"] for it in tasks_lane(c, auth, who, count_only=True)}
    for ref in refs - tasks:
        kind, _, rest = ref.partition(":")
        if kind == "thread" and inbox_threads.readable_version(c, auth, who, rest) is not None:
            out.add(ref)
        elif kind == "mail" and channel_hooks.mail().inbox_mail_owns(c, who, rest.partition(":")[0]):
            out.add(ref)
    return out


def still_asked(store: Any, auth: Any, who: Any, person: str) -> inbox_cache.Check:
    """The last look a queued ask takes before it is sent (inbox_cache._job): its key's rules are still the person's
    (cleared or changed rules ask nothing more), and the person may still read its item."""

    def check(keys: list[inbox_cache.Key]) -> set[inbox_cache.Key]:
        with store.read() as c:
            rules = rules_of(c, person)["rules"]
            if not rules.strip():
                return set()
            current = [k for k in keys if k[1] == inbox_cache.digest(rules)]
            found = readable(c, auth, who, {k[3] for k in current}) if current else set()
        return {k for k in current if k[3] in found}

    return check


def wanted(c: Any, built: Built) -> list[inbox_cache.Wanted]:
    """The main list's first inbox_cache.TOP items in Stage-3 order, each with what Decide reads of it."""
    top = [cd for cd, r in built.ranked if r.section == "main"][: inbox_cache.TOP]
    teammates = _teammates(c) if any(cd["lane"] == "mail" for cd in top) else set()
    return [inbox_cache.Wanted(cd["item_ref"], cd["lane"] == "mail", score_input(cd, teammates)) for cd in top]


def _in(cd: dict[str, Any], lane: str) -> bool:
    return lane == "all" or cd["lane"] == lane


def counts(built: Built, lane: str = "all") -> dict[str, Any]:
    """Each section's count, of `lane` alone when one is asked for."""
    found = {s: 0 for s in SECTIONS}
    for cd, r in built.ranked:
        if r.section in found and _in(cd, lane):
            found[r.section] += 1
    return {
        **{s: min(n, COUNT_SHOWN) for s, n in found.items()},
        "capped": found["main"] > COUNT_SHOWN or built.partial,
        "lanes": {
            one: min(
                sum(1 for cd, r in built.ranked if r.section == "main" and cd["lane"] == one and _in(cd, lane)),
                COUNT_SHOWN,
            )
            for one in ("tasks", "threads", "mail")
        },
    }


CURSOR_VERSION = "v2"
CURSOR_OLD = "v1"  # a cursor from before `order`: read as one made with no answers of Decide's
CURSOR_MAX = 1024


def _cursor(r: rank_.Ranked, order: str) -> str:
    """The cursor after `r`: its place in the order (rank_.order_key), so a page goes on after the last item shown
    whatever came or went before it since; and `order`, which answers of Decide's that order held. Answers that land
    between two pages move items across the cursor (one shown again, one never), so a cursor whose `order` is no longer
    the Inbox's starts the list again (`reset`)."""
    found = [CURSOR_VERSION, order, r.score, r.item.created_at, r.item.item_ref]
    return base64.urlsafe_b64encode(json.dumps(found).encode()).decode().rstrip("=")


def _refuse_constant(name: str) -> Any:
    raise ValueError(name)  # NaN and Infinity are no score


def _after(cursor: str | None) -> tuple[tuple[float, datetime, str], str] | None:
    """(the order key a cursor goes on after, the `order` it was made with), or None for the first page; 400 for
    anything that is not one of ours."""
    if not cursor:
        return None
    bad = Problem("cursor", "Unknown cursor", 400)
    if len(cursor) > CURSOR_MAX:
        raise bad
    try:
        found = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)), parse_constant=_refuse_constant)
    except (ValueError, TypeError, RecursionError):
        raise bad from None
    if isinstance(found, list) and len(found) == 4 and found[0] == CURSOR_OLD:
        found = [CURSOR_VERSION, "", *found[1:]]
    if not isinstance(found, list) or len(found) != 5 or found[0] != CURSOR_VERSION or not isinstance(found[1], str):
        raise bad
    _version, order, score, created_at, item_ref = found
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise bad
    try:
        score = float(score)
    except OverflowError:
        raise bad from None
    if not math.isfinite(score) or not isinstance(created_at, str) or not isinstance(item_ref, str):
        raise bad
    return rank_.order_key(score, created_at, item_ref), order


def _public(c: Any, cd: dict[str, Any], r: rank_.Ranked, pinned: bool) -> dict[str, Any]:
    out = {k: v for k, v in cd.items() if not k.startswith("_") and v is not None}
    out.update(section=r.section, score=r.score, pinned=pinned)
    if cd["lane"] == "tasks":
        out["item_version"] = task_version(c, cd)
    return out


def page(c: Any, built: Built, section: str, cursor: str | None, limit: int, lane: str = "all") -> dict[str, Any]:
    """One page of `section` (of `lane` alone when one is asked for), at most `limit` items and PAGE_BYTES, and the
    cursor on. A cursor made before Decide's answers moved the order starts the list again, saying `reset`. Each
    item's pin is the one its section was found with (Built.pins), never a later read."""
    found = _after(cursor)
    reset = found is not None and found[1] != built.order
    after = None if found is None or reset else found[0]
    rows = [
        (cd, r)
        for cd, r in built.ranked
        if r.section == section
        and _in(cd, lane)
        and (after is None or rank_.order_key(r.score, r.item.created_at, r.item.item_ref) > after)
    ]
    shown = rows[:limit]
    items: list[dict[str, Any]] = []
    budget = PAGE_BYTES
    for cd, r in shown:
        item = _public(c, cd, r, built.pins.get(cd["item_ref"], False))
        budget -= len(json.dumps(item, default=str))
        if budget < 0 and items:
            break
        items.append(item)
    last = shown[len(items) - 1][1] if items else None
    more = last is not None and len(items) < len(rows)
    return {"items": items, "next_cursor": _cursor(last, built.order) if more else None, "reset": reset}


def parse_rules(text: str) -> dict[str, str]:
    """The rules' sections: each line that starts `Prioritize:`, `Deprioritize:` or `Hide:` (any case, words allowed
    after the colon) begins that section; text before the first heading is `other`. Rules with no heading are all
    `other`, word for word."""
    found: dict[str, list[str]] = {part: [] for part in RULE_PARTS}
    current = "other"
    for line in str(text or "").splitlines():
        heading = _HEADING.match(line)
        if heading:
            current = heading.group(1).lower()
            line = heading.group(2)
            if not line.strip():
                continue
        found[current].append(line)
    return {part: "\n".join(lines).strip() for part, lines in found.items()}


def compose_rules(sections: dict[str, str]) -> str:
    """The one text `sections` make: `other` as written, then each non-empty section under its heading, a blank line
    between them. `parse_rules` reads it back."""
    blocks = [str(sections.get("other") or "").strip()]
    blocks += [
        f"{part.capitalize()}:\n{body}" for part in RULE_SECTIONS if (body := str(sections.get(part) or "").strip())
    ]
    return "\n\n".join(block for block in blocks if block)


def rules_of(c: Any, actor: str) -> dict[str, Any]:
    """{rules, previous_rules, rule_sections}: the person's Inbox Rules, the text they replaced (what Revert puts back)
    and the rules' sections."""
    row = c.execute("SELECT value FROM preferences WHERE actor=? AND key=?", (actor, RULES_PREF)).fetchone()
    try:
        found = json.loads(row[0]) if row else {}
    except ValueError:
        found = {}
    found = found if isinstance(found, dict) else {}
    previous = found.get("previous")
    text = str(found.get("text") or "")
    return {
        "rules": text,
        "previous_rules": previous if isinstance(previous, str) else None,
        "rule_sections": parse_rules(text),
    }


def _lane(value: str) -> str:
    if value not in LANE_FILTERS:
        raise Problem("lane", "lane is all, tasks, threads or mail", 422)
    return value


router = api_routing.router()


@router.get(
    "/api/v2/inbox",
    **api_v2(
        "Inbox",
        "getInbox",
        "One page of your Inbox (`section` main, hidden or snoozed; `lane` all, tasks, threads or mail): each item with "
        "its lane, section, score and version, in the Inbox's order, paged by `cursor`, with every section's count, your Inbox "
        "Rules, `mail_status`, `ranked_by` (rules, rules_off when Decide is off or at its cap and nothing is hidden, or "
        "default with no rules) and `scoring` (answers about some items are still coming: the Inbox reads again when they "
        "land). `refresh` reads your mail from Gmail again. Only you, or your own Assistant",
        answers.Inbox,
        responses={"400": error("cursor: not a cursor this list gave")},
    ),
)
def get_inbox(
    request: Request,
    deps: Injected,
    lane: str = "all",
    section: str = "main",
    cursor: str | None = None,
    refresh: bool = False,
    limit: int = PAGE,
) -> dict[str, Any]:
    from . import channel_hooks

    store: Any = deps.store
    auth: Any = deps.auth
    who = request.state.identity
    me = inbox_marks.person(who)
    if section not in SECTIONS:
        raise Problem("section", "section is main, hidden or snoozed", 422)
    lane = _lane(lane)
    size = max(1, min(int(limit or PAGE), PAGE_MAX))
    with store.read_transaction() as c:
        rules = rules_of(c, me)
        engine = inbox_cache.engine_for(store, c, me) if rules["rules"].strip() else None
        # With rules, every lane is built and ranked: which items are asked about and which are hidden is the whole
        # Inbox's, whatever lane this page shows (the count's too).
        built = build(c, auth, who, store, lane="all" if engine is not None else lane, refresh=refresh)
        asked = wanted(c, built) if engine is not None else []
        if not asked:
            apply(built, inbox_cache.rank(store, me, rules["rules"], [], engine))
            shown = page(c, built, section, cursor, size, lane)
    if asked:
        # Outside the read: the wait for Decide's answers holds no connection.
        check = still_asked(store, auth, who, me)
        apply(built, inbox_cache.rank(store, me, rules["rules"], asked, engine, check=check))
        with store.read_transaction() as c:
            shown = page(c, built, section, cursor, size, lane)
    # The Mail lane reads only the person's personal mailbox: any mail shown is personal mail, whatever the mailbox is
    # by now.
    mail_shown = [it for it in shown["items"] if it["lane"] == "mail"]
    if mail_shown and built.mailbox and not store.settings.demo:
        channel_hooks.mail().taint_personal_read(store, who, built.mailbox)
    return {
        **shown,
        "section": section,
        "lane": lane,
        "counts": counts(built, lane),
        "mail_status": built.mail_status,
        "partial_coverage": built.partial,
        "ranked_by": built.ranked_by,
        "scoring": built.scoring,
        **rules,
        "can_revert": rules["previous_rules"] is not None,
    }


@router.get(
    "/api/v2/inbox/count",
    **api_v2(
        "Inbox",
        "getInboxCount",
        "How many items each section of your Inbox holds, at most 99 each (`capped`: more, or a lane read only in part)",
        answers.InboxCount,
    ),
)
def get_inbox_count(request: Request, deps: Injected) -> dict[str, Any]:
    store: Any = deps.store
    auth: Any = deps.auth
    who = request.state.identity
    me = inbox_marks.person(who)
    with store.read_transaction() as c:
        rules = rules_of(c, me)["rules"]
        engine = inbox_cache.engine_for(store, c, me) if rules.strip() else None
        # With rules, the whole build: the items and their order are the list's, so are their kept answers. A count
        # only looks at what is kept and asks nothing.
        built = build(c, auth, who, store, count_only=engine is None)
        if engine is not None:
            apply(built, inbox_cache.rank(store, me, rules, wanted(c, built), engine, ask=False))
    return {**counts(built), "mail_status": built.mail_status}


class InboxRulesBody(Contract):
    rules: str | None = Field(None, max_length=RULES_MAX)
    prioritize: str | None = Field(None, max_length=RULES_MAX)
    deprioritize: str | None = Field(None, max_length=RULES_MAX)
    hide: str | None = Field(None, max_length=RULES_MAX)
    other: str | None = Field(None, max_length=RULES_MAX)


@router.put(
    "/api/v2/inbox/rules",
    **api_v2(
        "Inbox",
        "setInboxRules",
        "Save your Inbox Rules, in plain words: `rules`, the whole text, or any of its sections (`prioritize`, "
        "`deprioritize`, `hide`, `other`), each left out keeping what it says. The text they replace is kept "
        "(`previous_rules`), so Revert is saving it again. Rules hide from your Inbox only; they never silence a push",
        answers.InboxRules,
        responses={"422": error("rules: send the whole text or sections, not both, within 4000 characters")},
    ),
)
def put_inbox_rules(request: Request, body: InboxRulesBody, deps: Injected) -> dict[str, Any]:
    who = request.state.identity
    me = inbox_marks.person(who)
    sections = {part: value for part in RULE_PARTS if (value := getattr(body, part)) is not None}
    if body.rules is not None and sections:
        raise Problem("rules", "Send the whole text (rules) or its sections, not both", 422)
    if body.rules is None and not sections:
        raise Problem("rules", "Send the whole text (rules) or a section", 422)

    def run(c: Any) -> dict[str, Any]:
        before = rules_of(c, me)["rules"]
        text = (
            (body.rules or "").strip() if body.rules is not None else compose_rules({**parse_rules(before), **sections})
        )
        if len(text) > RULES_MAX:
            raise Problem("rules", f"Inbox Rules are at most {RULES_MAX} characters", 422)
        if before == text:
            found = rules_of(c, me)
            return {**found, "can_revert": found["previous_rules"] is not None}
        value = json.dumps({"text": text, "previous": before})
        c.execute(
            "INSERT INTO preferences(actor,key,value,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(actor,key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (me, RULES_PREF, value, H.now()),
        )
        # The rules are the person's own words: the company's audit (events, read by its owner) says only that they
        # changed, never what they say.
        H.event(c, inbox_marks.by_of(who), "inbox.rules", me, {"changed": True, "length": len(text)})
        return {"rules": text, "previous_rules": before, "rule_sections": parse_rules(text), "can_revert": True}

    return deps.mutate(request, body, run)
