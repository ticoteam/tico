"""Listening: sources, rules and rate limits on an automation.

A listening is an automation whose trigger is `listening` (backend/automation_flow.py checks its shape). Its sources
say where posts come from, its Keep and Drop rules which ones matter, and its limits how many are sent on and when.
Three tables:

    listening_sources   one row per source in the trigger, in step with the flow on every save (`sync_sources`)
    listening_items     what the sources saved, and what became of each
    listening_releases  the GitHub releases seen, by id: kept for the listening's life, after `prune` deletes the item

An item is `new` when saved, then `duplicate` (a copy of one already here), `kept` or `dropped` (the rules, asked of
the decision model), `sending` (taken by a send whose run has not ended), `sent` (a step of that run delivered it),
`failed` (the model could not score it in three tries) or `expired` (not sent within a week, or its source was removed).
An item a run's steps did not deliver (the spend cap stopped them, or they failed) is `kept` again when the run ends
(`settle`), with its score, copies and arrival unchanged, and `delivered` names the steps that did deliver it, so the
next send hands it only to the others (backend/automation_engine.py `_fresh`).

Posts arrive four ways, all through `save`: a bot that read a Search source, the server reading a Page source
(`read_pages`, the page reader below) or a GitHub source (`read_github`, backend/listening_github.py: one item per
merged PR or release), and a Push address anyone holding its token may post to.

`run_pass` is the scheduler's pass, once per `automations.tick`, outside that tick's transaction: the model calls and
the copy comparison run between short transactions, never inside one.
"""

import base64
import binascii
import hashlib
import json
import logging
import re
import secrets
import threading
import time
import difflib
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from typing import cast
import sqlite3
from contextlib import AbstractContextManager

from fastapi import Request
from pydantic import Field

from clients import doc_fetch as DF
from clients import judge as J

from . import api_routing
from . import automation_engine as E
from . import automation_flow as F
from . import decide_groups as DG
from . import hubdb as H
from . import listening_github as LG
from . import listening_text as LT
from .models import Contract
from .store import Problem
from .deps import Injected

log = logging.getLogger(__name__)

READ_STATUSES = ("ok", "blocked", "rate_limited", "error")
ITEM_STATUSES = ("new", "duplicate", "kept", "dropped", "sending", "sent", "failed", "expired")
ENDED = ("ok", "partial", "failed", "empty", "skipped")  # a run in one of these has settled what it took
MAX_ITEMS = 200  # items in one save
TEXT_MAX = 20_000  # of a post's text kept
SENT_TEXT = 4_000  # of a post's text carried in a run
TITLE_MAX = 140
MAX_SCORE = 50  # items scored in one pass
CLAIM_MINUTES = 10  # a claim older than this is free again: its pass was cut off
MAX_TRIES = 3
MAX_ERRORS = 3  # failed posts in one pass before the rest wait for the next
# Posts asked about in one call (backend/decide_groups.py). One until the replay through real Jev shows grouped
# verdicts match the ones given alone (no more than 2 in 100 changed); then DG.MOST.
GROUP = 1
YES = 0.75  # a rule holds at this score
COPY_DAYS = 30  # the copy check's window
COPY_COMPARISONS = 2_000
COPY_ALIKE = 0.95
COPY_TOKENS = 8  # shorter texts are compared by key only: a few shared words are not a copy
COPY_KEY = 20  # a text key shorter than this says too little to call two posts the same
COPY_TEXT = 2_000  # of a post's text compared
EXPIRE_DAYS = 7
KEEP_SENT_DAYS = 90
KEEP_DAYS = 30
SEARCH_DUE_HOURS = 24
PAGE_DUE_HOURS = 24
PAGES_PER_PASS = 10
GITHUB_DUE_MINUTES = 60
GITHUBS_PER_PASS = 10
PASS_SECONDS = 20  # of page reads and model calls in one pass, across every listening: the tick waits on the pass
OVERDUE_DAYS = 2  # a source not read for this long shows hollow
STALLED_MINUTES = 30  # a post waiting unscored this long shows the listening hollow
PUSH_PER_MINUTE = 60
PUSH_PATH = "/api/v2/listening/in/"
RECENT_MAX = 25
RECENT_TEXT = 240
LIST_MAX = 500  # items in one answer; a longer list goes on with its next_cursor
DEFAULT_AT = "08:00"

# The Page source's reader: `read_page` below, or a test's own.
READER = None
PAGE_TEXT_MAX = 50_000  # of a page's normalized text kept for the next comparison
PAGE_MIN_CHANGE = 40  # characters added or removed before a change counts
PAGE_EXCERPT_MAX = 1_200  # of the diff kept as the item's text
PAGE_LINES_MAX = 3_000  # lines compared; a longer page is cut before the diff
# Test seams: the name resolver and socket the page fetch uses.
RESOLVER = None
OPENER = None


def CLOCK():
    """Monotonic seconds: the pass's clock. A test replaces this, not time.monotonic for the whole process."""
    return time.monotonic()


_PUSHES = {}  # source id -> the times of its last calls, for PUSH_PER_MINUTE
_PUSH_LOCK = threading.Lock()


# ----------------------------------------------------------------------------- small helpers
LINK = re.compile(r"(?:https?://|www\.)\S+", re.I)  # the copy check ignores links: a tracking code is not a difference


def normalize(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def text_key(content):
    """The words of a post, without the community tag, links or punctuation: equal for a cross-post. A long post's key ends
    in a digest of all of it, so two that only start alike are not the same."""
    text = LINK.sub(" ", re.sub(r"^\[[^\]]{1,80}\]\s*", "", str(content or "")))
    key = re.sub(r"[^a-z0-9]+", "", text.lower())
    return key if len(key) <= 400 else key[:336] + hashlib.sha256(key.encode()).hexdigest()


def tokens(text):
    return Counter(re.findall(r"[a-z0-9]+", LINK.sub(" ", str(text or "")).lower()))


def alike(a, b):
    """How much of two posts' words are shared, 0 to 1, counting a repeated word each time."""
    union = sum((a | b).values())
    return sum((a & b).values()) / union if union else 0.0


def _iso(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _ended(row, now):
    """A listening row (its `flow`) whose end date has passed while it is on: it reads, scores and sends nothing. Read
    against the later of `now` (a pass's start) and the clock, since the end may come while a pass runs."""
    return F.ended(json.loads(row["flow"]), max(now, H.now()))


def _taking(c, aid, now, ending=True):
    """The listening is on and not deleted and, with `ending`, not past its end: what a new read, call or send needs.
    A call already made keeps its answer past the end, so its save leaves `ending` out."""
    found = c.execute(
        "SELECT flow FROM automations WHERE id=? AND deleted_at IS NULL AND enabled=1 AND trigger_type='listening'",
        (aid,),
    ).fetchone()
    return bool(found) and not (ending and _ended(found, now))


def _has_tables(c):
    return H._has_table(c, "listening_sources") and H._has_table(c, "automations")


def title_of(item):
    """The post's own title, or the start of its text. No model writes one."""
    own = normalize(item["title"])
    if own:
        return own[:TITLE_MAX]
    text = normalize(item["text"])
    return text if len(text) <= TITLE_MAX else text[: TITLE_MAX - 1] + "…"


def site_label(source):
    if not source:
        return ""
    if source["kind"] == "page":
        return "Page"
    if source["kind"] == "github":
        return str(source["target"] or "GitHub")
    site = str(source["site"] or "")
    return site[:1].upper() + site[1:]


# ----------------------------------------------------------------------------- the trigger
def zone_of(trigger):
    from . import automation_due as D

    return D.zone_of(trigger)


def smallest_per(trigger):
    pers = {limit["per"] for limit in trigger.get("limits") or []}
    return next((per for per in F.PERS if per in pers), "day")


def send_cron(trigger):
    """The send times as a schedule: the shortest period in the limits sets them."""
    hour, minute = (trigger.get("at") or DEFAULT_AT).split(":")
    clock = f"{int(minute)} {int(hour)}"
    return {"hour": "0 * * * *", "day": f"{clock} * * *", "week": f"{clock} * * 1", "month": f"{clock} 1 * *"}[
        smallest_per(trigger)
    ]


def next_send(trigger, at):
    from .scheduler import next_due

    return next_due(send_cron(trigger), at, zone_of(trigger))


def window_start(per, at, zone):
    """Where the calendar window holding `at` starts, in the listening's zone: the clock hour, the day, Monday, the
    1st."""
    local = at.astimezone(ZoneInfo(zone))
    if per == "hour":
        return local.replace(minute=0, second=0, microsecond=0)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if per == "week":
        start -= timedelta(days=start.weekday())
    elif per == "month":
        start = start.replace(day=1)
    return start


def allowance(c, aid, trigger, at):
    """How many items may go now: the least left over all the limits, each counted in its own calendar window. An item
    a run still holds (`sending`) counts until that run ends; one it did not deliver then stops counting."""
    zone = zone_of(trigger)
    left = []
    for limit in trigger.get("limits") or []:
        since = _iso(window_start(limit["per"], at, zone))
        sent = c.execute(
            "SELECT count(*) FROM listening_items WHERE automation_id=? AND status IN ('sent','sending') "
            "AND sent_at>=?",
            (aid, since),
        ).fetchone()[0]
        left.append(limit["count"] - sent)
    return max(0, min(left)) if left else 0


# ----------------------------------------------------------------------------- sources
def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def sync_sources(c, aid, flow, now=None):
    """The source rows follow the flow (called on every save, and with no flow when the automation is deleted). A
    source taken out keeps its row and what it sent; its other items expire. One put back under the same id is the
    same source again."""
    if not H._has_table(c, "listening_sources"):
        return
    now = now or H.now()
    trigger = (flow or {}).get("trigger") or {}
    wanted = {s["id"]: s for s in trigger.get("sources") or []} if trigger.get("type") == "listening" else {}
    have = {r["key"]: dict(r) for r in c.execute("SELECT * FROM listening_sources WHERE automation_id=?", (aid,))}
    for key, source in wanted.items():
        kind, site, target = source["kind"], source.get("site") or "", source.get("target") or ""
        row = have.get(key)
        if not row:
            c.execute(
                "INSERT INTO listening_sources(id,automation_id,key,kind,site,target,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,'never',?,?)",
                ("lsrc_" + H.new_id(), aid, key, kind, site, target, now, now),
            )
        elif (row["kind"], row["target"]) != (kind, target):
            # It reads something else now: what the old read said no longer holds, and an address is a push source's.
            c.execute(
                "UPDATE listening_sources SET kind=?,site=?,target=?,status='never',last_read_at=NULL,last_ok_at=NULL,"
                "last_error=NULL,snapshot=NULL,token_hash=CASE WHEN ?='push' THEN token_hash ELSE NULL END,"
                "deleted_at=NULL,updated_at=? WHERE id=?",
                (kind, site, target, kind, now, row["id"]),
            )
        elif row["site"] != site or row["deleted_at"]:
            c.execute(
                "UPDATE listening_sources SET site=?,deleted_at=NULL,updated_at=? WHERE id=?", (site, now, row["id"])
            )
    for key, row in have.items():
        if key in wanted or row["deleted_at"]:
            continue
        c.execute(
            "UPDATE listening_sources SET deleted_at=?,token_hash=NULL,updated_at=? WHERE id=?", (now, now, row["id"])
        )
        c.execute(
            "UPDATE listening_items SET status='expired',claimed_at=NULL,updated_at=? "
            "WHERE source_id=? AND status IN ('new','kept','failed')",
            (now, row["id"]),
        )


def _base(settings):
    return (getattr(settings, "runner_url", "") or getattr(settings, "public_url", "") or "").rstrip("/")


def _new_address(c, settings, source_id, now=None):
    token = secrets.token_urlsafe(24)
    c.execute(
        "UPDATE listening_sources SET token_hash=?,updated_at=? WHERE id=?", (_digest(token), now or H.now(), source_id)
    )
    return _base(settings) + PUSH_PATH + token


def issue_addresses(c, settings, aid):
    """An address for each push source that has none yet, shown this once: only its token's hash is kept."""
    if not H._has_table(c, "listening_sources"):
        return []
    rows = c.execute(
        "SELECT id, key FROM listening_sources WHERE automation_id=? AND kind='push' AND token_hash IS NULL "
        "AND deleted_at IS NULL ORDER BY created_at, key",
        (aid,),
    ).fetchall()
    return [{"source": r["key"], "source_id": r["id"], "address": _new_address(c, settings, r["id"])} for r in rows]


def source_dot(row, now):
    """Filled: its last read went well and is recent. A push source is never overdue: filled once something came."""
    if row["kind"] == "push":
        return "filled" if row["last_ok_at"] else "hollow"
    fresh = row["last_read_at"] and row["last_read_at"] >= H.shift(now, days=-OVERDUE_DAYS)
    return "filled" if row["status"] == "ok" and fresh else "hollow"


def source_view(row, now):
    return {
        "id": row["id"],
        "automation_id": row["automation_id"],
        "key": row["key"],
        "kind": row["kind"],
        "site": row["site"],
        "target": row["target"],
        "status": row["status"],
        "dot": source_dot(row, now),
        "last_read_at": row["last_read_at"],
        "last_ok_at": row["last_ok_at"],
        "last_error": row["last_error"],
        **({"has_address": bool(row["token_hash"])} if row["kind"] == "push" else {}),
    }


def summary(c, row, flow, now=None):
    """What the list and the editor show of one listening beside its flow (`summaries`), or None before its tables."""
    return summaries(c, [(row, flow)], now).get(row["id"])


def summaries(c, pairs, now=None):
    """{automation id: summary} for these (row, flow) pairs, two reads for all of them: when each last sent and sends
    next, how many kept items wait, each source's state, and one dot. Hollow: no source yet, a source that is not being
    read, or posts waiting unscored (decisions are off, or the spend cap is reached)."""
    if not pairs or not H._has_table(c, "listening_sources"):
        return {}
    now = now or H.now()
    stalled = H.shift(now, minutes=-STALLED_MINUTES)
    sources, items = {}, {}
    for ids in H.chunks(row["id"] for row, _ in pairs):
        marks = ",".join("?" * len(ids))
        for r in c.execute(
            f"SELECT * FROM listening_sources WHERE automation_id IN ({marks}) AND deleted_at IS NULL "
            "ORDER BY created_at, key",
            ids,
        ):
            sources.setdefault(r["automation_id"], []).append(source_view(r, now))
        for r in c.execute(
            "SELECT automation_id, status, count(*) AS n, min(created_at) AS oldest, max(sent_at) AS sent_at "
            f"FROM listening_items WHERE automation_id IN ({marks}) AND status IN ('new','kept','sent') "
            "GROUP BY automation_id, status",
            ids,
        ):
            items.setdefault(r["automation_id"], {})[r["status"]] = r
    out = {}
    for row, flow in pairs:
        mine, found = sources.get(row["id"], []), items.get(row["id"], {})
        new, kept, sent = (found.get(status) for status in ("new", "kept", "sent"))
        filled = mine and all(s["dot"] == "filled" for s in mine) and not (new and new["oldest"] < stalled)
        out[row["id"]] = {
            "dot": "filled" if filled else "hollow",
            "last_sent_at": sent["sent_at"] if sent else None,
            "next_send_at": row["next_due_at"] if flow.get("enabled") and not F.ended(flow, now) else None,
            "waiting": kept["n"] if kept else 0,
            "unscored": new["n"] if new else 0,
            "sources": mine,
        }
    return out


def worst(c):
    """The worst source state across the listenings that are on, for the Tools line: `blocked`, `error`,
    `rate_limited`, `overdue`, `ok`, or None when nothing listens."""
    if not _has_tables(c):
        return None
    now = H.now()
    rows = [
        row
        for row in c.execute(
            "SELECT s.*, a.flow FROM listening_sources s JOIN automations a ON a.id=s.automation_id "
            "WHERE s.deleted_at IS NULL AND a.deleted_at IS NULL AND a.enabled=1 AND a.trigger_type='listening'"
        ).fetchall()
        if not _ended(row, now)
    ]
    if not rows:
        return None
    states = set()
    for row in rows:
        if row["status"] in ("blocked", "error", "rate_limited"):
            states.add(row["status"])
        elif source_dot(row, now) == "hollow" and row["kind"] != "push":
            states.add("overdue")
    return next((s for s in ("blocked", "error", "rate_limited", "overdue") if s in states), "ok")


def trouble(c):
    """Each source of a listening that is on whose last read did not go well, for the health check."""
    if not _has_tables(c):
        return []
    now = H.now()
    rows = c.execute(
        "SELECT s.*, a.name, a.flow FROM listening_sources s JOIN automations a ON a.id=s.automation_id "
        "WHERE s.deleted_at IS NULL AND a.deleted_at IS NULL AND a.enabled=1 AND a.trigger_type='listening' "
        "AND s.status IN ('blocked','error','rate_limited') ORDER BY a.name, s.created_at"
    ).fetchall()
    return [{k: r[k] for k in r.keys() if k != "flow"} for r in rows if not _ended(r, now)]


def stalled(c):
    """The names of the listenings that are on with posts waiting unscored: decisions are off, or a cap is reached."""
    if not _has_tables(c):
        return []
    now = H.now()
    rows = c.execute(
        "SELECT DISTINCT a.name, a.flow FROM listening_items i JOIN automations a ON a.id=i.automation_id "
        "WHERE i.status='new' AND i.created_at<? AND a.deleted_at IS NULL AND a.enabled=1 ORDER BY a.name",
        (H.shift(now, minutes=-STALLED_MINUTES),),
    ).fetchall()
    return list(dict.fromkeys(r["name"] for r in rows if not _ended(r, now)))


# ----------------------------------------------------------------------------- save
def _source(c, source_id):
    row = c.execute(
        "SELECT s.*, a.enabled, a.deleted_at AS automation_deleted_at, a.flow FROM listening_sources s "
        "JOIN automations a ON a.id=s.automation_id WHERE s.id=?",
        (source_id,),
    ).fetchone()
    if not row or row["deleted_at"] or row["automation_deleted_at"]:
        raise Problem("not_found", "No such source", 404)
    return dict(row)


def save(c, source, status, items, now=None, error="", from_github=False):
    """One read of one source: its state and times, and each post not seen before as a `new` item. A post already
    here (the same `native_id` in this listening) is left alone, so saying it twice adds nothing. A GitHub read lists
    every release since the source started, so with `from_github` a release is known by `listening_releases`, which
    outlives its item. An id another source posted is not a release seen: the release is saved once that item is gone.
    Refused while the listening is off."""
    if status not in READ_STATUSES:
        raise Problem("validation", f"status is one of {', '.join(READ_STATUSES)}", 422)
    now = now or H.now()
    if not source["enabled"] or _ended(source, now):
        raise Problem("listening_off", "This listening is off", 409)
    c.execute(
        "UPDATE listening_sources SET status=?,last_read_at=?,last_ok_at=CASE WHEN ?='ok' THEN ? ELSE last_ok_at END,"
        "last_error=?,updated_at=? WHERE id=?",
        (status, now, status, now, None if status == "ok" else (normalize(error)[:300] or None), now, source["id"]),
    )
    saved = 0
    for item in items:
        release = from_github and LG.is_release(str(item["native_id"]))
        known = (source["automation_id"], str(item["native_id"]))
        if (
            release
            and c.execute("SELECT 1 FROM listening_releases WHERE automation_id=? AND native_id=?", known).fetchone()
        ):
            continue
        text = str(item.get("text") or "")[:TEXT_MAX]
        title = normalize(item.get("title"))[:300]
        added = c.execute(
            "INSERT OR IGNORE INTO listening_items(id,automation_id,source_id,native_id,url,author,title,text,"
            "posted_at,text_key,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,'new',?,?)",
            (
                "lsn_" + H.new_id(),
                source["automation_id"],
                source["id"],
                str(item["native_id"]),
                str(item.get("url") or ""),
                str(item.get("author") or ""),
                title,
                text,
                item.get("posted_at") or None,
                text_key(text or title),
                now,
                now,
            ),
        ).rowcount
        saved += added
        if release and added:
            c.execute("INSERT INTO listening_releases(automation_id,native_id,seen_at) VALUES(?,?,?)", (*known, now))
    fresh = c.execute("SELECT * FROM listening_sources WHERE id=?", (source["id"],)).fetchone()
    return {"source": source_view(fresh, now), "seen": len(items), "saved": saved}


def _push_allowed(source_id):
    """At most PUSH_PER_MINUTE calls a minute for one address, counted on this server."""
    at = time.monotonic()
    with _PUSH_LOCK:
        calls = _PUSHES.setdefault(source_id, deque())
        while calls and calls[0] <= at - 60:
            calls.popleft()
        if len(calls) >= PUSH_PER_MINUTE:
            return False
        calls.append(at)
        return True


# ----------------------------------------------------------------------------- the pass
_MONTHS = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
# A line that is only digits and the marks between them, a date, or a copyright line: they change on every visit.
_PAGE_NOISE = re.compile(
    r"^(?:[\d\s.,:;/\\|+*#%$€£–—-]+"
    rf"|(?:{_MONTHS}\.?\s+)?\d{{1,2}}(?:st|nd|rd|th)?,?\s+(?:{_MONTHS}\.?\s+)?\d{{4}}"
    rf"|{_MONTHS}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?"
    r"|(?:©|\(c\)|copyright\b).*)$",
    re.I,
)


def page_text(text):
    """A page's visible text as kept to compare with the next read: whitespace collapsed, one line per line, the lines
    that are only digits, dates or a copyright notice dropped, cut at PAGE_TEXT_MAX."""
    lines = []
    for raw in str(text or "").splitlines():
        line = " ".join(raw.split())
        if line and not _PAGE_NOISE.match(line):
            lines.append(line)
    return "\n".join(lines)[:PAGE_TEXT_MAX]


def _page_lines(old, new):
    """(removed lines, added lines) between two kept page texts, as the diff sees them."""
    before, after = old.splitlines()[:PAGE_LINES_MAX], new.splitlines()[:PAGE_LINES_MAX]
    removed, added = [], []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if tag != "equal":
            removed.extend(before[i1:i2])
            added.extend(after[j1:j2])
    return removed, added


def _page_excerpt(removed, added):
    """What changed, for a person: added lines first, then removed, as short as PAGE_EXCERPT_MAX allows."""
    out, left = [], PAGE_EXCERPT_MAX
    for sign, lines in (("+", added), ("-", removed)):
        for line in lines:
            piece = f"{sign} {line}"
            if len(piece) + 1 > left:
                piece = piece[: max(0, left - 2)].rstrip() + "…"
            if left < 4:
                return "\n".join(out)
            out.append(piece)
            left -= len(piece) + 1
    return "\n".join(out)


def page_change(old, new):
    """What changed between two kept page texts when it is enough to count (PAGE_MIN_CHANGE characters added or
    removed), as (the first changed line, an excerpt of what was added and removed); else None."""
    removed, added = _page_lines(old, new)
    if sum(len(line) for line in removed) + sum(len(line) for line in added) < PAGE_MIN_CHANGE:
        return None
    return (added or removed)[0], _page_excerpt(removed, added)


def read_page(url):
    """{status, text?, error?} for one public page, never raising, through `clients/doc_fetch.py`, the guard `tico doc
    fetch` uses (public addresses only, every redirect checked): a refusal by the guard is `blocked`, the rest `error`."""
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    try:
        page = DF.fetch(url, PAGE_TEXT_MAX * 2, env={}, resolver=RESOLVER or DF.resolve, opener=OPENER or DF.connect)
        return {"status": "ok", "text": page_text(page["text"])}
    except DF.FetchError as exc:
        blocked = exc.code in ("scheme", "userinfo", "url", "port", "private_address")
        log.warning("Could not read the watched page on %s (%s: %s)", host, exc.code, exc.message)
        return {"status": "blocked" if blocked else "error", "error": f"{exc.code}: {exc.message}"[:300]}
    except Exception as exc:  # noqa: BLE001 - a page can be anything: the source says so and the rest still run
        log.warning("Could not read the watched page on %s (%s)", host, DF.failure_words(exc))
        return {"status": "error", "error": DF.failure_words(exc)[:300]}


def _reader(settings):
    if READER is not None:
        return READER
    # A rehearsal or a test server reads no page.
    if getattr(settings, "rehearsal", False) or getattr(settings, "test_identities", False):
        return None
    return read_page


def _budget(seconds=PASS_SECONDS):
    """A pass's time for page reads and model calls: a call that answers whether any is left."""
    end = CLOCK() + seconds
    return lambda: CLOCK() < end


def read_pages(store, aid, now, left=None):
    """The server reads each Page source once a day. The first read is what later ones are compared with; after it, a
    page that changed enough (`page_change`) saves one item: its title the first changed line, its text
    what was added and removed."""
    reader = _reader(store.settings)
    if reader is None:
        return
    with store.read() as c:
        due = [
            dict(r)
            for r in c.execute(
                "SELECT * FROM listening_sources WHERE automation_id=? AND kind='page' AND deleted_at IS NULL "
                "AND (last_read_at IS NULL OR last_read_at<?) ORDER BY last_read_at LIMIT ?",
                (aid, H.shift(now, hours=-PAGE_DUE_HOURS), PAGES_PER_PASS),
            )
        ]
    for row in due:
        if left and not left():  # the pass's time is used up: the page is still due at the next
            return
        with store.read() as c:
            if not _taking(c, aid, now):  # turned off or ended while the last page was read
                return
        result = reader(row["target"])
        items, text = [], None
        if result.get("status") == "ok":
            text = page_text(result.get("text") or "")
            change = page_change(row["snapshot"], text) if row["snapshot"] is not None else None
            if change is not None:
                first, excerpt = change
                items.append(
                    {
                        "native_id": "page:" + hashlib.sha256(text.encode()).hexdigest()[:24],
                        "url": row["target"],
                        "title": normalize(first)[:TITLE_MAX],
                        "text": excerpt,
                        "posted_at": now,
                    }
                )
        with store.transaction() as c:
            try:
                source = _source(c, row["id"])
                save(c, source, result.get("status") or "error", items, now, result.get("error") or "")
            except Problem:  # removed or turned off while the page was read
                continue
            if text is not None:
                c.execute("UPDATE listening_sources SET snapshot=? WHERE id=?", (text, row["id"]))


def _follows(flow):
    """Each GitHub source's `follow` in the flow, by its key: the source rows keep no more than kind and target."""
    sources = ((flow or {}).get("trigger") or {}).get("sources") or []
    return {src.get("id"): src.get("follow") or "prs" for src in sources if src.get("kind") == "github"}


def read_github(store, aid, flow, now, left=None, github=None):
    """The server reads each GitHub source once an hour: one item per PR merged into the default branch, or per
    release, since the last read (backend/listening_github.py). The first read only sets where later ones start."""
    if getattr(store.settings, "rehearsal", False) or (
        LG.FETCH is None and getattr(store.settings, "test_identities", False)
    ):
        return
    with store.read() as c:
        due = [
            dict(r)
            for r in c.execute(
                "SELECT * FROM listening_sources WHERE automation_id=? AND kind='github' AND deleted_at IS NULL "
                "AND (last_read_at IS NULL OR last_read_at<?) ORDER BY last_read_at LIMIT ?",
                (aid, H.shift(now, minutes=-GITHUB_DUE_MINUTES), GITHUBS_PER_PASS),
            )
        ]
    follows = _follows(flow)
    for row in due:
        if left and not left():  # the pass's time is used up: the source is still due at the next
            return
        with store.read() as c:
            if not _taking(c, aid, now):  # turned off or ended while the last source was read
                return
            seen = {r[0] for r in c.execute("SELECT native_id FROM listening_releases WHERE automation_id=?", (aid,))}
        repo = LG.repo_of(row["target"]) or ""
        result = LG.read(
            row["target"], follows.get(row["key"], "prs"), row["snapshot"], now, LG.token_for(github, repo), seen
        )
        items = result["items"]
        with store.transaction() as c:
            try:
                source = _source(c, row["id"])
                for start in range(0, max(len(items), 1), MAX_ITEMS):
                    batch = items[start : start + MAX_ITEMS]
                    save(c, source, result["status"], batch, now, result["error"], from_github=True)
            except Problem:  # removed or turned off while GitHub was read
                continue
            if result["snapshot"] is not None:
                c.execute("UPDATE listening_sources SET snapshot=? WHERE id=?", (result["snapshot"], row["id"]))


def _duplicate(c, item_id, original_id, now, claimed=None):
    """Mark one `new` item a copy of `original_id`; False when another pass got to it first. Copies never chain: a
    copy of a copy points at that one's original, and what already pointed at this item moves, with its count, to
    the original too."""
    known = c.execute("SELECT status, duplicate_of_id FROM listening_items WHERE id=?", (original_id,)).fetchone()
    if known and known["status"] == "duplicate" and known["duplicate_of_id"]:
        original_id = known["duplicate_of_id"]
    if original_id == item_id:
        return False
    done = c.execute(
        "UPDATE listening_items SET status='duplicate',duplicate_of_id=?,claimed_at=NULL,updated_at=? "
        "WHERE id=? AND status='new'" + (" AND claimed_at=?" if claimed else ""),
        (original_id, now, item_id, *((claimed,) if claimed else ())),
    ).rowcount
    if done:
        own = c.execute("SELECT copies FROM listening_items WHERE id=?", (item_id,)).fetchone()[0]
        c.execute("UPDATE listening_items SET duplicate_of_id=? WHERE duplicate_of_id=?", (original_id, item_id))
        c.execute("UPDATE listening_items SET copies=0 WHERE id=?", (item_id,))
        c.execute("UPDATE listening_items SET copies=copies+1+?,updated_at=? WHERE id=?", (own, now, original_id))
    return bool(done)


def exact_copies(store, aid, now):
    """Every `new` item whose text is, word for word, that of an earlier item of this listening is its copy. The
    earliest stays the original, so copies never chain."""
    with store.read() as c:
        rows = c.execute(
            "SELECT id, text_key, status FROM listening_items WHERE automation_id=? AND status<>'duplicate' "
            "AND created_at>=? AND native_id NOT LIKE 'gh:%' ORDER BY rowid",
            (aid, H.shift(now, days=-COPY_DAYS)),
        ).fetchall()
    first, copies = {}, []
    for row in rows:
        key = row["text_key"]
        if len(key) < COPY_KEY:
            continue
        if key not in first:
            first[key] = row["id"]
        elif row["status"] == "new":
            copies.append((row["id"], first[key]))
    if copies:
        with store.transaction() as c:
            for item_id, original in copies:
                _duplicate(c, item_id, original, now)
    return len(copies)


def _capped(c, aid, flow, now):
    """Whether the automation's own spend cap is reached, counting what scoring cost since its last send."""
    cap = (flow.get("spend_cap") or {}).get("per_30m")
    if cap is None:
        return False
    from . import automations as A

    unsent = c.execute(
        "SELECT coalesce(sum(cost),0) FROM listening_items WHERE automation_id=? AND run_id IS NULL AND scored_at>=?",
        (aid, H.shift(now, minutes=-30)),
    ).fetchone()[0]
    return A._spent(c, aid, "") + float(unsent or 0) >= float(cap)


def questions_of(rules):
    """Each rule as a yes-or-no question for the decision model, `r<n>` in the trigger's order."""
    return {f"r{n}": {"type": "noul", "instructions": rule["text"]} for n, rule in enumerate(rules)}


def verdict(rules, answers):
    """(status, tag, score) from the model's answers. Kept: a Keep rule holds and no Drop rule does; the tag is the
    Keep rule that scored highest. With no Keep rules, everything a Drop rule does not take is kept, untagged."""

    def score_of(n):
        try:
            return float((answers.get(f"r{n}") or {}).get("noul") or 0)
        except (TypeError, ValueError):
            return 0.0

    keeps = [(score_of(n), rule["tag"]) for n, rule in enumerate(rules) if rule["do"] == "keep"]
    drops = [score_of(n) for n, rule in enumerate(rules) if rule["do"] == "drop"]
    best = max(keeps, key=lambda k: k[0], default=None)
    worst_drop = max(drops, default=0.0)
    if worst_drop >= YES:
        return "dropped", "", round(best[0] if best else 1 - worst_drop, 4)
    if best is None:
        return "kept", "", round(1 - worst_drop, 4)
    if best[0] >= YES:
        return "kept", best[1], round(best[0], 4)
    return "dropped", "", round(best[0], 4)


def _state(item, source):
    """What the decision model reads of a post."""
    return {
        "site": site_label(source),
        "url": item["url"],
        "author": item["author"],
        "posted_at": item["posted_at"] or "",
        "title": item["title"],
        "text": item["text"],
    }


def _decided(c, item_id, now, status, tag, value, cost, claimed=None):
    c.execute(
        "UPDATE listening_items SET status=?,tag=?,score=?,cost=cost+?,scored_at=?,claimed_at=NULL,updated_at=? "
        "WHERE id=? AND status='new'" + (" AND claimed_at=?" if claimed else ""),
        (status, tag, value, cost, now, now, item_id, *((claimed,) if claimed else ())),
    )


def score(store, row, flow, now, primary=None, left=None):
    """Claim up to MAX_SCORE `new` items, newest first, then for each, outside any transaction: a near copy of an
    earlier item is marked so; the rest are asked of the decision model, every rule in one call. With decisions off
    or a spend cap reached nothing is claimed and the items stay `new`. When the pass's time is used up (`left`) the
    claims still held are released, for the next pass."""
    from .judge import server_engine

    aid, rules = row["id"], flow["trigger"].get("rules") or []
    engine, stale = None, H.shift(now, minutes=-CLAIM_MINUTES)
    claimable = (
        "FROM listening_items WHERE automation_id=? AND status='new' AND (claimed_at IS NULL OR claimed_at<?) "
        "ORDER BY created_at DESC, rowid DESC LIMIT ?"
    )
    # What may be claimed, and whether Decide may be asked, are read before the claim's write, not in it: the spend
    # reads (the month's decision spend, summed from the audit on a process's first ask) held the write lock 5-11 s
    # after each start of a large company, with every runner's write waiting behind them. A pass with nothing to claim
    # stops here. `ask` checks the cap again before each paid call.
    with store.read() as c:
        if not c.execute(f"SELECT 1 {claimable}", (aid, stale, 1)).fetchone():
            return {"scored": 0}
        if rules:
            engine = None if _capped(c, aid, flow, now) else server_engine(store, c, primary)
            if engine is None:
                return {"off": True}
    with store.transaction() as c:
        claimed = [dict(r) for r in c.execute(f"SELECT rowid AS n, * {claimable}", (aid, stale, MAX_SCORE))]
        if not claimed:
            return {"scored": 0}
        c.execute(
            f"UPDATE listening_items SET claimed_at=? WHERE id IN ({','.join('?' * len(claimed))})",
            (now, *(r["id"] for r in claimed)),
        )
    with store.read() as c:  # the texts the copy check compares, read after the claim and outside its write
        others = [
            dict(r)
            for r in c.execute(
                "SELECT rowid AS n, id, substr(text,1,?) AS text, substr(text,-?) AS tail, length(text) AS size, title "
                "FROM listening_items WHERE automation_id=? AND status<>'duplicate' AND created_at>=? "
                "ORDER BY rowid DESC LIMIT ?",
                (COPY_TEXT, COPY_TEXT, aid, H.shift(now, days=-COPY_DAYS), COPY_COMPARISONS + MAX_SCORE),
            )
        ]
        ids = sorted({r["source_id"] for r in claimed})
        # Only what `site_label` reads: a page source keeps the page's whole text (snapshot).
        sources = {
            r["id"]: dict(r)
            for r in c.execute(
                f"SELECT id, kind, site, target FROM listening_sources WHERE id IN ({','.join('?' * len(ids))})", ids
            )
        }
    questions = questions_of(rules)
    label = "listening." + aid
    words, gone = {}, set()

    def words_of(other):
        if other["id"] not in words:
            words[other["id"]] = tokens(other["text"] or other["title"])
        return words[other["id"]]

    def copy_of(item):
        """The earlier item this one is a near copy of. Two texts are alike when their first COPY_TEXT characters
        are; a longer text also needs the whole lengths within the bar and its last COPY_TEXT characters alike, so
        two long posts that only open the same are not copies. A GitHub item is never a copy: its number names it, and
        two PRs called "Bump deps" are two changes."""
        if str(item["native_id"]).startswith("gh:"):
            return None
        mine = tokens(item["text"][:COPY_TEXT] or item["title"])
        size, length = sum(mine.values()), len(item["text"])
        tail = None
        if size < COPY_TOKENS:
            return None
        compared = 0
        for other in others:  # newest first
            if other["n"] >= item["n"] or other["id"] in gone:
                continue
            compared += 1
            if compared > COPY_COMPARISONS:
                break
            theirs = words_of(other)
            total = sum(theirs.values())
            # Two texts whose lengths differ by more than the bar allows cannot clear it.
            if min(size, total) < COPY_ALIKE * max(size, total):
                continue
            if alike(mine, theirs) < COPY_ALIKE:
                continue
            if max(length, other["size"]) > COPY_TEXT:
                if min(length, other["size"]) < COPY_ALIKE * max(length, other["size"]):
                    continue
                tail = tail or tokens(item["text"][-COPY_TEXT:])
                if alike(tail, tokens(other["tail"])) < COPY_ALIKE:
                    continue
            return other["id"]
        return None

    def release(items):
        with store.transaction() as c:
            for item in items:
                c.execute(
                    "UPDATE listening_items SET claimed_at=NULL WHERE id=? AND status='new' AND claimed_at=?",
                    (item["id"], now),
                )

    out = {"scored": 0, "duplicates": 0, "errors": 0}
    ordered = sorted(claimed, key=lambda r: -r["n"])  # newest first: when time runs out the old ones wait

    def ask(waiting, rest):
        """Ask about the posts `waiting` (each with its place), several to a call (backend/decide_groups.py), and write
        what came back. False when the pass stops; the claims still held, from `rest` on included, are released."""
        pairs = [(_state(item, sources.get(item["source_id"])), questions) for _, item in waiting]
        for run in DG.packs(pairs, GROUP):
            # Before each paid call: time left, the listening still on, the cap not reached by what this pass spent.
            with store.read() as c:
                go = _taking(c, aid, now) and not _capped(c, aid, flow, now)
            if not go or (left and not left()):
                release([waiting[n][1] for n in range(run[0], len(waiting))] + ordered[rest:])
                out["cut"] = True
                return False
            assert engine is not None  # rules without an engine returned above
            calls = []
            replies = DG.ask_run(engine, [pairs[n] for n in run], label, calls, run)
            stop = False
            with store.transaction() as c:
                for call in calls:
                    H.event(c, H.TICO_ACTOR, "judge.call", label, DG.audit_row(call, label, automation=aid))
                # Turned off or deleted while the call ran: no result is written, the posts stay `new`. One that ended
                # meanwhile keeps the answer: the call started before the end.
                still = _taking(c, aid, now, ending=False)
                for n, reply in zip(run, replies, strict=True):
                    item = waiting[n][1]
                    if isinstance(reply, BaseException):  # one post's failure is that post's; the pass goes on
                        code = J.error_code(reply) if isinstance(reply, J.JudgeError) else type(reply).__name__
                        if code != "spend_cap":  # the month's decision cap is not the post's fault, so not a try
                            c.execute(
                                "UPDATE listening_items SET tries=tries+1,claimed_at=NULL,updated_at=?,"
                                "status=CASE WHEN tries+1>=? THEN 'failed' ELSE status END "
                                "WHERE id=? AND status='new' AND claimed_at=?",
                                (now, MAX_TRIES, item["id"], now),
                            )
                        out["errors"] += 1
                        stop = stop or code == "spend_cap" or out["errors"] >= MAX_ERRORS
                        continue
                    if still:
                        status, tag, value = verdict(rules, reply.get("answers") or {})
                        _decided(c, item["id"], now, status, tag, value, float(reply.get("cost_usd") or 0), claimed=now)
                        out["scored"] += 1
            if stop or not still:
                # This call's own posts too: one stopped by the spend cap (no try counted) or not written is free at
                # once, not after CLAIM_MINUTES. A post already decided is no longer `new`, so it is left as it is.
                release([waiting[n][1] for n in range(run[0], len(waiting))] + ordered[rest:])
                return False
        return True

    waiting = []
    for place, item in enumerate(ordered):
        original = copy_of(item)
        if original:
            with store.transaction() as c:
                if _duplicate(c, item["id"], original, now, claimed=now):
                    gone.add(item["id"])
                    out["duplicates"] += 1
            continue
        if not rules:
            with store.transaction() as c:
                if still := _taking(c, aid, now):
                    _decided(c, item["id"], now, "kept", "", 1.0, 0.0, claimed=now)
            if not still:
                release(ordered[place:])
                break
            out["scored"] += 1
            continue
        waiting.append((place, item))
        if len(waiting) == GROUP:
            if not ask(waiting, place + 1):
                waiting = []
                break
            waiting = []
    if waiting:
        ask(waiting, len(ordered))
    return out


def expire(c, aid, now):
    """A post not sent within a week of arriving is too old to send."""
    return c.execute(
        "UPDATE listening_items SET status='expired',claimed_at=NULL,updated_at=? "
        "WHERE automation_id=? AND status IN ('new','kept') AND created_at<?",
        (now, aid, H.shift(now, days=-EXPIRE_DAYS)),
    ).rowcount


def payload_of(c, row, flow, items, at, now, waiting):
    """What a send's run carries (the trigger's payload): the text, each item, the items grouped by tag in the order
    their first item ranks, and the counts since the send before."""
    aid, zone = row["id"], zone_of(flow["trigger"])
    sources = {r["id"]: dict(r) for r in c.execute("SELECT * FROM listening_sources WHERE automation_id=?", (aid,))}
    entries = []
    for item in items:
        source = sources.get(item["source_id"])
        entries.append(
            {
                "id": item["id"],
                "tag": item["tag"],
                "title": title_of(item),
                "url": item["url"],
                "site": site_label(source),
                "source": source["key"] if source else "",
                "author": item["author"],
                "copies": item["copies"],
                "score": item["score"],
                "text": item["text"][:SENT_TEXT],
            }
        )
    groups = {}
    for entry in entries:
        groups.setdefault(entry["tag"], []).append(entry)
    last = c.execute(
        "SELECT max(sent_at) FROM listening_items WHERE automation_id=? AND status IN ('sent','sending')", (aid,)
    ).fetchone()[0]
    since = last or ""
    delivered = {}  # item id -> the steps that delivered it in an earlier run, for those back from one
    for item in items:
        steps = json.loads(item.get("delivered") or "[]")
        if steps:
            delivered[item["id"]] = steps

    def count(where):
        return c.execute(
            f"SELECT count(*) FROM listening_items WHERE automation_id=? AND {where}", (aid, since)
        ).fetchone()[0]

    local = at.astimezone(ZoneInfo(zone))
    head = f"{flow['name']} · {local.strftime('%a %b')} {local.day}, {local.strftime('%H:%M')}"
    return {
        "listening": {
            "name": flow["name"],
            "sent_at": now,
            "count": len(entries),
            "waiting": waiting,
            "text": f"{head} · {len(entries)} of {len(entries) + waiting}\n\n{LT.lines(entries)}",
            "items": entries,
            "groups": [
                {"tag": tag, "count": len(members), "text": LT.lines(members), "items": members}
                for tag, members in groups.items()
            ],
            "counts": {
                "read": count("created_at>?"),
                "duplicates": count("status='duplicate' AND updated_at>?"),
                "dropped": count("status='dropped' AND scored_at>?"),
                "kept": count("status IN ('kept','sending','sent') AND scored_at>?"),
                "sent": len(entries),
                "waiting": waiting,
                "failed": count("status='failed' AND updated_at>?"),
            },
            **({"delivered": delivered} if delivered else {}),
        }
    }


def send(store, aid, at, now):
    """When the send time has come: the allowance's worth of kept items, best first, go out as one run and are marked
    `sending` with it, in one transaction, so no other send takes them while it runs; `settle` marks them when it ends.
    Nothing to send queues no run. The next time is the first one after now, so the times missed while the server was
    down send once."""
    from . import automations as A
    from . import cloud_access

    with store.transaction() as c:
        row = c.execute(
            "SELECT * FROM automations WHERE id=? AND deleted_at IS NULL AND enabled=1 AND trigger_type='listening'",
            (aid,),
        ).fetchone()
        if not row:
            return None
        row = dict(row)
        flow = A.flow_of(row)
        # One decision on the clock for the cursor and the run: ended, its send time is kept for a later end date.
        clock = max(now, H.now())
        if F.ended(flow, clock):
            return None
        trigger = flow["trigger"]
        after = _iso(next_send(trigger, at))
        if not row["next_due_at"]:
            c.execute("UPDATE automations SET next_due_at=? WHERE id=?", (after, aid))
            return None
        if row["next_due_at"] > now:
            return None
        c.execute("UPDATE automations SET next_due_at=? WHERE id=?", (after, aid))
        if cloud_access.routines_paused(c):  # out of credit or locked: what is kept waits, as a schedule is passed over
            return None
        room = allowance(c, aid, trigger, at)
        items = [
            dict(r)
            for r in c.execute(
                "SELECT * FROM listening_items WHERE automation_id=? AND status='kept' "
                "ORDER BY coalesce(score,0)+0.05*min(copies,4) DESC, posted_at DESC, rowid DESC LIMIT ?",
                (aid, room),
            )
        ]
        if not items:
            return None
        kept = c.execute(
            "SELECT count(*) FROM listening_items WHERE automation_id=? AND status='kept'", (aid,)
        ).fetchone()[0]
        payload = payload_of(c, row, flow, items, at, now, kept - len(items))
        queued = A.fire(c, "listening", payload, f"listening:{aid}:{row['next_due_at']}", only=aid, now=clock)
        if not queued:
            return None
        rid = queued[0]
        # What scoring cost since the last send is this run's, so it counts toward the automation's spend cap. Each
        # scored item is charged once, to the first run after it: `run_id` on one not sent yet says it was.
        cost = c.execute(
            "SELECT coalesce(sum(cost),0) FROM listening_items WHERE automation_id=? AND run_id IS NULL AND cost>0",
            (aid,),
        ).fetchone()[0]
        c.execute("UPDATE listening_items SET run_id=? WHERE automation_id=? AND run_id IS NULL AND cost>0", (rid, aid))
        c.execute(
            f"UPDATE listening_items SET status='sending',run_id=?,sent_at=?,updated_at=? "
            f"WHERE id IN ({','.join('?' * len(items))})",
            (rid, now, now, *(i["id"] for i in items)),
        )
        if cost:
            run = c.execute("SELECT saved_state FROM automation_runs WHERE id=?", (rid,)).fetchone()
            state = json.loads(run["saved_state"] or "{}")
            state["cost"] = round(float(state.get("cost") or 0) + float(cost), 6)
            c.execute(
                "UPDATE automation_runs SET cost=?,saved_state=? WHERE id=?",
                (state["cost"], json.dumps(state, default=str), rid),
            )
        return rid


def settle(c, run_id, now=None):
    """A listening run that ended: each item it took (`sending`) is `sent` when a step delivered it, else `kept` again
    (expired if its source was removed meanwhile) with its score, copies and arrival unchanged, and `delivered` adds the
    steps of this run that did deliver it. Only a run the executor saw to its end says what was delivered (its state's
    `delivery`, backend/automation_engine.py `conclude`); one dropped or given up on before that sends none of its
    items, and remembers only the steps that delivered them. Settling twice changes nothing: a settled item is no
    longer `sending`. Returns how many items it settled."""
    if not H._has_table(c, "listening_items"):
        return 0
    run = c.execute("SELECT status, saved_state FROM automation_runs WHERE id=?", (run_id,)).fetchone()
    if not run or run["status"] not in ENDED:
        return 0
    items = c.execute(
        "SELECT i.id, i.delivered, s.deleted_at FROM listening_items i "
        "LEFT JOIN listening_sources s ON s.id=i.source_id WHERE i.run_id=? AND i.status='sending'",
        (run_id,),
    ).fetchall()
    if not items:
        return 0
    now = now or H.now()
    state = json.loads(run["saved_state"] or "{}") if run["saved_state"] else {}
    found = state.get("delivery") if isinstance(state.get("delivery"), dict) else None
    sent = set(found.get("sent") or []) if found else set()
    got = (found or (E.delivery(state) if state.get("payload") and "steps" in state else None) or {}).get("got") or {}
    for item in items:
        if item["id"] in sent:
            c.execute("UPDATE listening_items SET status='sent',updated_at=? WHERE id=?", (now, item["id"]))
            continue
        before = json.loads(item["delivered"] or "[]")
        steps = before + [s for s in got.get(item["id"]) or [] if s not in before]
        c.execute(
            "UPDATE listening_items SET status=?,sent_at=NULL,delivered=?,updated_at=? WHERE id=?",
            ("expired" if item["deleted_at"] else "kept", json.dumps(steps) if steps else None, now, item["id"]),
        )
    return len(items)


def settle_ended(c, aid, now=None):
    """Settle every ended run that still holds items of this listening: a run dropped, or given up on, ends outside
    the save that settles it (backend/automations.py)."""
    runs = [
        r[0]
        for r in c.execute(
            "SELECT DISTINCT run_id FROM listening_items WHERE automation_id=? AND status='sending'", (aid,)
        ).fetchall()
    ]
    return sum(settle(c, rid, now) for rid in runs if rid)


def run_pass(store, at=None, primary=None, github=None):
    """One pass over every listening that is on: read its pages, mark copies, score, expire, send. Each listening's
    failure is its own; the others still run. Reading and scoring share PASS_SECONDS, so the tick is never held long;
    the listening whose unscored post has waited longest goes first, so a busy one cannot keep the others waiting.
    Expire and send run for every listening whatever time is left: they make no outside call and must be on time."""
    at = at or datetime.now(timezone.utc)
    now = _iso(at)
    with store.read() as c:
        if not _has_tables(c):
            return
        rows = [
            dict(r)
            for r in c.execute(
                "SELECT a.*, (SELECT min(i.created_at) FROM listening_items i WHERE i.automation_id=a.id "
                "AND i.status='new') AS waiting_since FROM automations a WHERE a.deleted_at IS NULL "
                "AND a.trigger_type='listening' ORDER BY waiting_since IS NULL, waiting_since, a.created_at"
            )
        ]
    left = _budget()
    for row in rows:
        if not left():
            break
        if not row["enabled"] or _ended(row, now):  # off or ended: nothing is read or scored
            continue
        try:
            flow = json.loads(row["flow"])
            read_pages(store, row["id"], now, left)
            read_github(store, row["id"], flow, now, left, github)
            exact_copies(store, row["id"], now)
            score(store, row, flow, now, primary, left)
        except Exception:
            log.exception("listening pass failed for %s", row["id"])
    for row in rows:
        try:
            with store.transaction() as c:
                settle_ended(c, row["id"], now)
                expire(c, row["id"], now)  # on or off: what waits still grows too old
            send(store, row["id"], at, now)
        except Exception:
            log.exception("listening send failed for %s", row["id"])


def prune(c, now=None):
    """Maintenance: sent items go after KEEP_SENT_DAYS, the rest after KEEP_DAYS (the copy check's window), and a
    removed source once nothing of its is left. An item a run still holds (`sending`) stays until the run settles it.
    The releases a listening has seen go only with the listening."""
    if not H._has_table(c, "listening_items"):
        return 0
    now = now or H.now()
    gone = c.execute(
        "DELETE FROM listening_items WHERE (status='sent' AND coalesce(sent_at,created_at)<?) "
        "OR (status NOT IN ('sent','sending') AND created_at<?)",
        (H.shift(now, days=-KEEP_SENT_DAYS), H.shift(now, days=-KEEP_DAYS)),
    ).rowcount
    c.execute(
        "DELETE FROM listening_sources WHERE deleted_at IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM listening_items i WHERE i.source_id=listening_sources.id)"
    )
    c.execute(
        "DELETE FROM listening_releases WHERE automation_id IN (SELECT id FROM automations WHERE deleted_at IS NOT NULL)"
    )
    return gone


# ----------------------------------------------------------------------------- reads
def item_view(row, sources):
    source = sources.get(row["source_id"])
    return {
        "id": row["id"],
        "automation_id": row["automation_id"],
        "source_id": row["source_id"],
        "source": source["key"] if source else "",
        "site": site_label(source),
        "native_id": row["native_id"],
        "url": row["url"],
        "author": row["author"],
        "title": title_of(row),
        "text": row["text"][:SENT_TEXT],
        "posted_at": row["posted_at"],
        "status": row["status"],
        "tag": row["tag"],
        "score": row["score"],
        "copies": row["copies"],
        "duplicate_of_id": row["duplicate_of_id"],
        "tries": row["tries"],
        "scored_at": row["scored_at"],
        "run_id": row["run_id"] if row["status"] in ("sending", "sent") else None,
        "sent_at": row["sent_at"],
        "created_at": row["created_at"],
    }


def _gathered(value, param):
    """A `since` or `until` the caller sent, in the stored timestamps' format (UTC; a date is its midnight)."""
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise Problem(
            "validation", f"{param} is an ISO 8601 time, such as 2026-11-20T00:00:00Z", 422, extra={"param": param}
        ) from None
    return at.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def item_cursor(row):
    """Where the next page starts: just after this item in the list's order (newest gathered first, then rowid)."""
    raw = json.dumps([row["created_at"], row["rowid"]], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


ROWID_RANGE = range(-(2**63), 2**63)  # what SQLite can bind; a number outside it is no rowid


def _after(cursor):
    """The position a next_cursor names: a gathered time and a rowid, each checked, so a made-up one is a 422."""
    try:
        at, rowid = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if isinstance(at, str) and type(rowid) is int and rowid in ROWID_RANGE:
            datetime.fromisoformat(at.replace("Z", "+00:00"))
            return at, rowid
    except (binascii.Error, ValueError, TypeError, UnicodeDecodeError, OverflowError):
        pass
    raise Problem(
        "validation", "cursor is not one this list gave; pass next_cursor as it came", 422, extra={"param": "cursor"}
    )


def list_items(c, automation, sources, status="", run="", source="", since="", until="", cursor="", limit=100):
    """One page of a listening's items, newest gathered first, and how many match: `total` for these filters, `counts`
    by status for the same filters but status. The cursor is a position, not an offset, so an item that changes status
    or arrives while someone pages is neither repeated nor skipped."""
    if source and source not in sources:
        raise Problem("validation", "source is not one of this listening's sources", 422, extra={"param": "source"})
    since, until = since and _gathered(since, "since"), until and _gathered(until, "until")
    if since and until and since > until:
        raise Problem("validation", "since is after until", 422, extra={"param": "since"})
    after = _after(cursor) if cursor else None
    where, args = ["automation_id=?"], [automation]
    for clause, value in (
        ("source_id=?", source),
        ("created_at>=?", since),
        ("created_at<?", until),
        ("run_id=?", run),
    ):
        if value:
            where.append(clause)
            args.append(value)
    if run:
        where.append("status IN ('sending','sent')")
    counts: dict[str, int] = dict.fromkeys(ITEM_STATUSES, 0)
    for r in c.execute(
        f"SELECT status, count(*) FROM listening_items WHERE {' AND '.join(where)} GROUP BY status", args
    ):
        counts[r[0]] = r[1]
    if status:
        where.append("status=?")
        args.append(status)
    if after:
        where.append("(created_at<? OR (created_at=? AND rowid<?))")
        args += [after[0], after[0], after[1]]
    size = max(1, min(int(limit), LIST_MAX))
    rows = c.execute(
        f"SELECT rowid, * FROM listening_items WHERE {' AND '.join(where)} ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (*args, size + 1),
    ).fetchall()
    return {
        "items": [item_view(r, sources) for r in rows[:size]],
        "total": counts.get(status, 0) if status else sum(counts.values()),
        "counts": counts,
        "next_cursor": item_cursor(rows[size - 1]) if len(rows) > size else None,
    }


def _visible(c, who):
    """The listenings `who` may see, by id: the automations' own rule."""
    from . import automations as A

    out = {}
    for row in c.execute("SELECT * FROM automations WHERE deleted_at IS NULL AND trigger_type='listening'").fetchall():
        flow = A.flow_of(row)
        if A.may_see(c, who, flow):
            out[row["id"]] = flow
    return out


def stats(c, who, since=None):
    """The Listening page's What are buyers saying? chart and list: items sent each UTC day by site, and the newest sent
    items, each one's text clipped. Only from the listenings the caller may see."""
    since = since or H.shift(H.now(), days=-7)
    seen = _visible(c, who) if _has_tables(c) else {}
    days, recent = {}, []
    if seen:
        marks = ",".join("?" * len(seen))
        sources = {
            r["id"]: dict(r)
            for r in c.execute(f"SELECT * FROM listening_sources WHERE automation_id IN ({marks})", tuple(seen))
        }
        for r in c.execute(
            f"SELECT substr(sent_at,1,10) AS day, source_id, count(*) AS n FROM listening_items "
            f"WHERE automation_id IN ({marks}) AND status='sent' AND sent_at>=? GROUP BY day, source_id",
            (*seen, since),
        ):
            site = site_label(sources.get(r["source_id"])) or "Other"
            days.setdefault(r["day"], {})
            days[r["day"]][site] = days[r["day"]].get(site, 0) + r["n"]
        for r in c.execute(
            f"SELECT * FROM listening_items WHERE automation_id IN ({marks}) AND status='sent' AND sent_at>=? "
            f"ORDER BY sent_at DESC, rowid DESC LIMIT ?",
            (*seen, since, RECENT_MAX),
        ):
            text = normalize(r["text"] or r["title"])
            recent.append(
                {
                    "item_id": r["id"],
                    "source": site_label(sources.get(r["source_id"])) or "Other",
                    "url": r["url"],
                    "author": r["author"],
                    "published_at": r["posted_at"],
                    "text": text if len(text) <= RECENT_TEXT else text[: RECENT_TEXT - 1] + "…",
                    "destinations": [r["tag"]] if r["tag"] else [],
                    "at": r["sent_at"],
                }
            )
    return {"since": since, "daily": [{"day": d, "sources": days[d]} for d in sorted(days)], "recent": recent}


# ----------------------------------------------------------------------------- HTTP
class ListeningItem(Contract):
    native_id: str = Field(min_length=1, max_length=300)
    url: str = Field(default="", max_length=2000)
    author: str | None = Field(default=None, max_length=300)
    title: str | None = Field(default=None, max_length=1000)
    text: str | None = Field(default=None, max_length=200_000)
    posted_at: str | None = Field(default=None, max_length=40)


class ListeningSave(Contract):
    status: str = Field(default="ok", max_length=20)
    error: str = Field(default="", max_length=2000)
    items: list[ListeningItem] = Field(default_factory=list, max_length=MAX_ITEMS)


def _may_feed(c, who, source):
    """Who saves what a source read: any bot (the one that reads sites signed in), the top of the org, and whoever
    may change the listening."""
    from . import automations as A

    return who.role in ("owner", "bot") or A.may_change(c, who, json.loads(source["flow"]))


router = api_routing.router()


@router.get("/api/v2/listening/sources")
def sources_list(request: Request, deps: Injected, due: int = 0, automation: str = "", limit: int = LIST_MAX):
    """The sources the caller may read. With `due=1`: the Search sources of the listenings that are on that were
    not read in the last day, the longest unread first."""
    store = deps.store
    auth = deps.auth
    from . import automations as A

    who = request.state.identity
    auth.domain(who)
    now = H.now()
    with store.read() as c:
        rows = c.execute(
            "SELECT s.*, a.name, a.enabled, a.flow FROM listening_sources s JOIN automations a "
            "ON a.id=s.automation_id WHERE s.deleted_at IS NULL AND a.deleted_at IS NULL "
            "AND a.trigger_type='listening'"
            + (" AND a.id=?" if automation else "")
            + (" AND a.enabled=1 AND s.kind='search' AND (s.last_read_at IS NULL OR s.last_read_at<?)" if due else "")
            + " ORDER BY s.last_read_at IS NOT NULL, s.last_read_at, s.created_at, s.key",
            (*((automation,) if automation else ()), *((H.shift(now, hours=-SEARCH_DUE_HOURS),) if due else ())),
        ).fetchall()
        out = [
            {**source_view(r, now), "automation": r["name"]}
            for r in rows
            if (who.role in ("owner", "bot") or A.may_see(c, who, json.loads(r["flow"])))
            and not (due and _ended(r, now))
        ]
    return {"sources": out[: max(1, min(int(limit), LIST_MAX))]}


@router.post("/api/v2/listening/sources/{source_id}/items")
def source_save(request: Request, source_id: str, body: ListeningSave, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        auth.domain(who)
        source = _source(c, source_id)
        if not _may_feed(c, who, source):
            raise Problem("forbidden", "Only a bot or whoever may change this listening saves what it read", 403)
        return save(c, source, body.status, [i.model_dump() for i in body.items], error=body.error)

    return mutate(request, body, work)


@router.post("/api/v2/listening/sources/{source_id}/address")
def source_address(request: Request, source_id: str, body: Contract, deps: Injected):
    """A new address for a push source. The old one stops working; the new one is shown this once."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    from . import automations as A

    who = request.state.identity

    def work(c):
        auth.domain(who)
        source = _source(c, source_id)
        if not A.may_change(c, who, json.loads(source["flow"])):
            raise Problem("forbidden", "Only whoever may change this listening gives it a new address", 403)
        if source["kind"] != "push":
            raise Problem("validation", "Only a push source has an address", 422)
        address = _new_address(c, store.settings, source["id"])
        return {"source": source["key"], "source_id": source["id"], "push_address": address}

    # The address is shown once: the idempotency record keeps the answer without it (store.SHOWN_ONCE).
    out = dict(mutate(request, body, work))
    if "push_address" in out:
        out["address"] = out.pop("push_address")
    return out


@router.post(PUSH_PATH + "{token}")
def push(token: str, body: ListeningSave, deps: Injected):
    """A push source's address: no sign-in, the token is the right. The body is Save's."""
    store = deps.store
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        found = c.execute("SELECT id FROM listening_sources WHERE token_hash=?", (_digest(token),)).fetchone()
        if not found:
            raise Problem("not_found", "No such address", 404)
        source = _source(c, found["id"])
        if not _push_allowed(source["id"]):
            raise Problem("rate_limited", f"At most {PUSH_PER_MINUTE} calls a minute", 429)
        out = save(c, source, body.status, [i.model_dump() for i in body.items], error=body.error)
        return {"seen": out["seen"], "saved": out["saved"]}


@router.get("/api/v2/listening/items")
def items_list(
    request: Request,
    automation: str,
    deps: Injected,
    status: str = "",
    run: str = "",
    source: str = "",
    since: str = "",
    until: str = "",
    cursor: str = "",
    limit: int = 100,
):
    """A listening's items, newest gathered first, for its run page and for looking into what it did: at most
    LIST_MAX a page, with the total, the counts by status and the cursor of the next page (null on the last)."""
    store = deps.store
    auth = deps.auth
    from . import automations as A

    who = request.state.identity
    auth.domain(who)
    if status and status not in ITEM_STATUSES:
        raise Problem("validation", f"status is one of {', '.join(ITEM_STATUSES)}", 422, extra={"param": "status"})
    with store.read() as c:
        row = A._row(c, automation)
        if not row or not A.may_see(c, who, A.flow_of(row)):
            raise Problem("not_found", "No such listening", 404)
        sources = {
            r["id"]: dict(r) for r in c.execute("SELECT * FROM listening_sources WHERE automation_id=?", (automation,))
        }
        return list_items(c, automation, sources, status, run, source, since, until, cursor, limit)


@router.get("/api/v2/listening/stats")
def stats_route(request: Request, deps: Injected, since: str | None = None):
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        return stats(c, who, since)
