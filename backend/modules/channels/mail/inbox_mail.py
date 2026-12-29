"""The Inbox's Mail lane (backend/inbox.py, through channel_hooks.mail()): a person's own mailbox's unread INBOX mail.

Only the person's own personal mailbox, active and watched by the server (backend/gmail_watch.py `watched`): a shared
mailbox's mail stays in Mail and in its Push rules. The newest LIMIT unread messages are read live from Gmail as
metadata alone (gmail_live.inbox_unread: sender, subject, date, list, labels; never a snippet or any of the body),
grouped by Gmail thread, and kept in this process's memory for TTL seconds. Nothing of a message is written to the
database. A mailbox's entry goes at once when Tico organizes it (mail.organize), when the watcher hears new mail in it
(gmail_watch.check) and when the person asks for a refresh. What was kept last still answers a count (`_STALE`), which
never waits on Gmail for it. A list can use a recent read while the same worker checks Gmail for changes.

The lane never holds up the Inbox: a mailbox Gmail refuses, or that does not answer, is a `status` beside the other
lanes (`ok`, `unconfigured`, `refused`, `unavailable`), with no items. A demo has no Gmail: its mail is the demo's own
rows (DEMO_PREF, backend/modules/demo/demo_sections/inbox.py), shaped as Gmail's are.
"""

import json
import logging
import re
import sqlite3
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone

from backend import gmail_live, gmail_watch
from backend.channel_hooks import NEEDS_OWNER_LABEL
from backend.store import H, Problem

LOG = logging.getLogger("tico.inbox_mail")
TTL = 30 * 60  # seconds a mailbox's read is kept
LIST_STALE_SECONDS = 300
FAILED_WAIT = 180  # seconds after a failed read that counts, which are polled, do not have it tried again
LIMIT = 50  # unread messages read per mailbox
FILTER_GRACE_SECONDS = 90  # wait briefly for a mailbox's enabled message automation before surfacing brand-new mail
DEMO_PREF = "inbox.demo_mail"  # a demo person's mail rows (preferences), in gmail_live.inbox_unread's shape
DEMO_MAILBOX = "demo"
SYSTEM_LABEL = re.compile(r"[A-Z][A-Z_]{1,40}")

_LOCK = threading.Lock()
_CACHE_MAX = 512  # cap cached mailboxes and idle generation counters in memory
_CACHE: dict[str, tuple[float, list[dict]]] = {}  # mailbox address -> (read at, monotonic; its threads)
# Mailbox address -> how many times its kept read was dropped. A read of Gmail keeps its answer only when no drop came
# while it was out: Gmail is read outside the lock, and an organize that lands meanwhile must not be undone by it.
_GEN: dict[str, int] = {}
# For a success the timestamp is the original read time (zero for count-only snapshots). For a failure it is
# the next retry time. Either way a count may reread when the timestamp has passed.
_STALE: dict[str, tuple[str, list[dict], float]] = {}
# (mailbox address, gen) -> Future resolving to grouped threads; coalesces concurrent cold fetches for one generation.
_INFLIGHT: dict[tuple[str, int], Future] = {}


def _prune_cache_locked(now: float) -> None:
    """Move expired `_CACHE` entries to `_STALE`, bound both to `_CACHE_MAX` oldest-first, and drop idle `_GEN` entries
    past `_CACHE_MAX` that have no cached read or in-flight fetch."""
    expired = [k for k, (at, _) in _CACHE.items() if now - at >= TTL]
    for k in expired:
        _STALE[k] = ("ok", _CACHE.pop(k)[1], 0.0)
    for kept in (_CACHE, _STALE):
        while len(kept) > _CACHE_MAX:
            kept.pop(next(iter(kept)))
    if len(_GEN) > _CACHE_MAX:
        inflight = {addr for addr, _ in _INFLIGHT}
        drop = len(_GEN) - _CACHE_MAX
        for k in list(_GEN):
            if drop <= 0:
                break
            if k not in _CACHE and k not in inflight:
                _GEN.pop(k, None)
                drop -= 1


def _key(address):
    return str(address or "").strip().lower()


def invalidate(address, *, gone=(), drop_stale=False):
    """Drop the kept read of this mailbox, and any read of Gmail still out: the next Inbox reads Gmail again. A count
    still answers from it (`_STALE`) without the messages `gone` from the unread INBOX. With `drop_stale` it does not,
    nor when a thread lost only some of its messages: only Gmail tells who sent the newest one left."""
    key, gone = _key(address), set(gone)
    with _LOCK:
        kept = _CACHE.pop(key, None)
        status, threads, stamp = ("ok", kept[1], kept[0]) if kept else _STALE.get(key, ("", [], 0.0))
        left = [t for t in threads if not gone.issuperset(t["msg_ids"])]
        if not status or drop_stale or any(gone.intersection(t["msg_ids"]) for t in left):
            _STALE.pop(key, None)
        else:
            _STALE[key] = (status, left, 0.0 if gone and status == "ok" else stamp)
        _GEN[key] = _GEN.pop(key, 0) + 1
        _prune_cache_locked(time.monotonic())


def clear():
    """Drop every kept read (tests)."""
    with _LOCK:
        _CACHE.clear()
        _STALE.clear()
        _GEN.clear()
        _INFLIGHT.clear()


def own_mailbox(c, who):
    """The person's own personal mailbox, active, or None."""
    if who.role not in ("owner", "human"):
        return None
    row = c.execute(
        "SELECT id, address, checked_at FROM mailboxes WHERE kind='personal' AND person_id=? AND status='active' "
        "ORDER BY address LIMIT 1",
        (H.actor_id(who.actor),),
    ).fetchone()
    return dict(row) if row else None


def _has_message_automation(c, address):
    """Whether an enabled message automation watches `address` (so brand-new mail settles through its pre-filters)."""
    for row in c.execute(
        "SELECT flow FROM automations WHERE trigger_type='message' AND enabled=1 AND deleted_at IS NULL"
    ):
        try:
            flow = json.loads(row["flow"])
        except (TypeError, ValueError):
            continue
        trig = flow.get("trigger") if isinstance(flow, dict) else None
        if isinstance(trig, dict) and _key(trig.get("inbox")) == address:
            return True
    return False


def _pending_filter_ids(c, address):
    """Message ids in `address` with an archive/label/leave automation action queued or in flight."""
    return {
        str(row[0])
        for row in c.execute(
            "SELECT msg_id FROM automation_mail_actions "
            "WHERE lower(mailbox)=? AND state IN ('queued','claimed') AND action IN ('archive','label','leave')",
            (address,),
        )
        if row[0]
    }


def _parse_iso(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _after_filters(c, address, checked_at, threads):
    """Hold back threads whose newest message is still being pre-filtered by `address`'s message automation:
    either it has an archive/label/leave action queued/claimed, or it just arrived (within FILTER_GRACE_SECONDS)
    and has not yet been seen by gmail_watch (`checked_at`)."""
    if not threads:
        return threads
    pending = _pending_filter_ids(c, address)
    watch_grace = _has_message_automation(c, address)
    checked = _parse_iso(checked_at) if watch_grace else None
    now = datetime.now(timezone.utc) if watch_grace else None
    out = []
    for t in threads:
        if t.get("item_version") in pending:
            continue
        if watch_grace and now is not None:
            created = _parse_iso(t.get("created_at"))
            if created is not None:
                age = (now - created).total_seconds()
                if 0 <= age < FILTER_GRACE_SECONDS and (checked is None or created > checked):
                    continue
        out.append(t)
    return out


def _iso(internal_date):
    """Gmail's internalDate (ms since the epoch) as the server writes times; '' when it is not one."""
    text = str(internal_date or "")
    if not text.isdigit():
        return ""
    moment = datetime.fromtimestamp(int(text) / 1000, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _system_labels(m):
    """Gmail's own labels on a message (IMPORTANT, CATEGORY_PROMOTIONS, ...): a person's labels are opaque ids."""
    return {str(x) for x in (m.get("label_ids") or []) if SYSTEM_LABEL.fullmatch(str(x))}


def group(mailbox_id, address, messages, owner_label=""):
    """The messages (newest first) as one item per Gmail thread, newest thread first: its newest message's sender (`sender`),
    subject and time, every unread message id in it (`msg_ids`, what Mark read and Archive change), its version (the
    newest message's id: a new message is a new version) and Gmail's own labels on any of them (`labels`)."""
    threads: dict[str, dict] = {}
    for m in messages:
        tid = str(m.get("thread_id") or "")
        if not tid or not m.get("id"):
            continue
        found = threads.get(tid)
        if found is None:
            threads[tid] = {
                "item_ref": f"mail:{mailbox_id}:{tid}",
                "mailbox": address,
                "mailbox_id": mailbox_id,
                "thread_id": tid,
                "msg_ids": [str(m["id"])],
                "sender": str(m.get("from") or "")[:200],
                "subject": str(m.get("subject") or "")[:200],
                "list_id": str(m.get("list_id") or "")[:200],
                "created_at": _iso(m.get("internal_date")),
                "item_version": str(m["id"]),
                "needs_owner": bool(owner_label) and owner_label in (m.get("label_ids") or []),
                "labels": sorted(_system_labels(m)),
            }
        else:
            found["msg_ids"].append(str(m["id"]))
            found["labels"] = sorted(set(found["labels"]) | _system_labels(m))
            if owner_label and owner_label in (m.get("label_ids") or []):
                found["needs_owner"] = True
    return list(threads.values())


def _owner_label(c, address, token=None):
    """The id of the mailbox's NEEDS_OWNER_LABEL, or '' (none, or Gmail did not list its labels)."""
    try:
        rows = gmail_live.labels(c, address, token=token)
    except Problem:
        return ""
    return next((str(r["id"]) for r in rows if r.get("name") == NEEDS_OWNER_LABEL), "")


def _demo(c, who):
    row = c.execute("SELECT value FROM preferences WHERE actor=? AND key=?", (who.actor, DEMO_PREF)).fetchone()
    try:
        found = json.loads(row[0]) if row else []
    except ValueError:
        found = []
    if not found:
        return {"status": "unconfigured", "mailbox": None, "threads": []}
    messages = sorted(found, key=lambda m: int(str(m.get("internal_date") or "0") or 0), reverse=True)
    address = str(found[0].get("mailbox") or "")
    return {"status": "ok", "mailbox": address, "threads": group(DEMO_MAILBOX, address, messages, "needs-owner")}


def _copy(thread):
    """A kept thread as a caller may change it: its lists its own."""
    return dict(thread, msg_ids=list(thread["msg_ids"]), labels=list(thread.get("labels") or []))


MAX_ENABLED_MAILBOXES = 5  # cap enabled email sources per person to bound Gmail reads
EMAIL_SOURCE_MODES = ("all", "off")


def source_id(mailbox_id):
    return f"email:{mailbox_id}"


def _readable_boxes(c, who):
    """[(mid, addr, real_kind, is_own)] for active mailboxes `who` may read via `mailbox_access.mailboxes_for`
    (preserving each mailbox's true `kind`, so delegated personal boxes stay `personal` for Guard S1 taint)."""
    if who.role not in ("owner", "human"):
        return []
    from backend.modules.channels.mail import mailbox_access

    me = H.actor_id(who.actor)
    out = []
    seen = set()
    for box in mailbox_access.mailboxes_for(c, who, min_level="read"):
        mid = str(box.get("id") or "")
        addr = _key(box.get("address"))
        if not mid or not addr or mid in seen:
            continue
        seen.add(mid)
        real_kind = "shared" if box.get("kind") == "shared" else "personal"
        is_own = real_kind == "personal" and str(box.get("person_id") or "") == me
        out.append((mid, addr, real_kind, is_own))
    return out


def sources(c, who, saved_modes=None):
    """Readable active mailboxes for `who` shaped as generic `InboxSource` rows (own personal 'all' by default; shared
    and delegated mailboxes 'off' until opted in)."""
    from backend.modules.channels.mail import mailboxes

    boxes = _readable_boxes(c, who)
    if not boxes:
        return []
    failing = mailboxes._failing(c)
    modes = saved_modes or {}
    out = []
    for mid, addr, real_kind, is_own in boxes:
        sid = source_id(mid)
        default = "all" if is_own else "off"
        mode = modes.get(sid, default)
        if mode not in EMAIL_SOURCE_MODES:
            mode = default
        watched = bool(gmail_watch.watched(c, addr))
        reason = (failing.get(addr) or {}).get("reason") or ""
        status = "reconnect" if reason == "signin" else ("ok" if watched else "unwatched")
        detail = "" if is_own else ("Shared inbox" if real_kind == "shared" else "Delegated inbox")
        out.append(
            {
                "id": sid,
                "provider": "email",
                "provider_label": "Email",
                "name": addr,
                "detail": detail,
                "mode": mode,
                "modes": list(EMAIL_SOURCE_MODES),
                "status": status,
            }
        )
    return out


OWN_SENDER_YOU = "you"
OWN_SENDER_COMPANY = "company"


def own_senders(c, who):
    """{address: "you" | "company"}: the sender addresses whose mail the Inbox puts in Hidden for `who`.

    - "you": the person's own addresses: their account email (their sign-in's and their `humans` row's), every
      personal mailbox linked to them, the Gmail account they connected (Connect Google), and the mailbox their
      message bot reads for them.
    - "company": an active mailbox the company itself runs and connected to Tico (kind 'shared': a shared or agent
      inbox such as legal@), unless it stands for a person (another's message bot mailbox or Connect Google, or
      another person's account email), so a teammate writing from their own address stays.
    Only the records: no domain match."""
    from backend.modules.channels.mail import mailbox_access

    if who.role not in ("owner", "human"):
        return {}
    me = H.actor_id(who.actor)
    try:
        people = {
            str(row["id"]): _key(row["email"])
            for row in c.execute("SELECT id, email FROM humans WHERE email IS NOT NULL AND email<>''")
        }
        mine = {people.get(me, ""), _key(getattr(who, "email", ""))}
        mine |= {
            _key(row["address"])
            for row in c.execute("SELECT address FROM mailboxes WHERE kind='personal' AND person_id=?", (me,))
        }
        connected = {
            _key(row["mailbox"]): str(row["person_id"])
            for row in c.execute("SELECT person_id, mailbox FROM google_connects")
        }
        shared = [
            _key(row["address"])
            for row in c.execute("SELECT address FROM mailboxes WHERE kind='shared' AND status='active'")
        ]
        # Who each address that stands for a person belongs to: a message bot's mailbox is often a shared row.
        standing = mailbox_access.person_mailboxes(c) if shared else []
    except sqlite3.OperationalError:
        return {}  # a database without the tables yet
    mine |= {address for address, pid in connected.items() if pid == me}
    out = {}
    if shared:
        owners = {email: pid for pid, email in people.items() if email} | connected
        owners |= {_key(box["address"]): str(box["person_id"]) for box in standing}
        for address in shared:
            owner = owners.get(address)
            if owner == me:
                mine.add(address)
            elif owner is None:
                out[address] = OWN_SENDER_COMPANY
    for address in mine:
        if address and "@" in address:
            out[address] = OWN_SENDER_YOU
    return out


def allowed_ids(c, who, modes=None):
    """Set of mailbox ids `who` may read/mark in their Inbox now (own personal mailbox plus opted-in readable
    mailboxes; demo mailbox in demo mode)."""
    out = set()
    if c.execute("SELECT 1 FROM preferences WHERE actor=? AND key=?", (who.actor, DEMO_PREF)).fetchone():
        out.add(DEMO_MAILBOX)
    own = own_mailbox(c, who)
    own_id = str(own["id"]) if own is not None else ""
    saved = modes or {}
    if own_id and saved.get(source_id(own_id), "all") == "all":
        out.add(own_id)
    extra = {k[6:] for k, v in saved.items() if k.startswith("email:") and v == "all" and k[6:] != own_id}
    if not extra:
        return out
    for mid, _addr, _real_kind, _is_own in _readable_boxes(c, who):
        if mid in extra:
            out.add(mid)
    return out


def _error_status(exc):
    if isinstance(exc, Problem):
        LOG.info("Inbox mail read failed for a mailbox: %s", exc.code)
        refused = exc.code in gmail_watch.REFUSED or exc.status in (401, 403)
        return "refused" if refused else "unavailable"
    LOG.warning("Inbox mail read failed: %s", type(exc).__name__)
    return "unavailable"


def _failed(address, exc, gen):
    """The status of a failed read of this mailbox, which counts show for FAILED_WAIT without another try."""
    status = _error_status(exc)
    with _LOCK:
        if _GEN.get(address, 0) == gen:
            _STALE[address] = (status, [], time.monotonic() + FAILED_WAIT)
    return status


def _plan_entry(c, mid, addr, real_kind, is_own, *, refresh=False, warm_only=False):
    """Plan an authorized mailbox. A count can use older snapshots than a list, including failed reads."""
    if refresh:
        invalidate(addr)
    with _LOCK:
        kept = _CACHE.get(addr)
        gen = _GEN.get(addr, 0)
        last = _STALE.get(addr)
    entry = {"id": mid, "address": addr, "real_kind": real_kind, "is_own": is_own}
    now = time.monotonic()
    if kept is not None and now - kept[0] < TTL:
        entry["warm"] = [_copy(t) for t in kept[1]]
        return entry
    if warm_only:
        last = ("ok", kept[1], 0.0) if kept else last
        if last is None:
            return None
        known = {"warm": [_copy(t) for t in last[1]]} if last[0] == "ok" else {"error": last[0]}
        return {**entry, **known, "stale": now >= last[2]}
    ref = getattr(c, "_store_ref", None)
    store = ref() if ref else None
    entry["gen"] = gen
    entry["store"] = store
    if store and not refresh and last and last[0] == "ok" and last[2] and now - last[2] < LIST_STALE_SECONDS:
        entry["recent"] = [_copy(t) for t in last[1]]
    return entry


def _planned(entries, who):
    """A plan's `entries`; in `stale` those only a count may answer from; `cold` when nothing is known of one."""
    return {
        "who": who,
        "entries": [e for e in entries if e is not None and "stale" not in e],
        "stale": [e for e in entries if e is not None and "stale" in e],
        "cold": None in entries,
    }


def prepare(c, who, *, demo=False, refresh=False, modes=None, warm_only=False):
    """Phase 1 (short DB read, no Gmail HTTP): resolve enabled watched mailboxes and their cache generations.
    `warm_only` keeps only the mailboxes read lately (`_plan_entry`)."""
    if demo:
        return {"demo": True, "who": who}
    saved = modes or {}
    own = own_mailbox(c, who)
    own_id = str(own["id"]) if own is not None else ""
    personal_addr = _key(own["address"]) if own is not None else None
    extra_wanted = {k[6:] for k, v in saved.items() if k.startswith("email:") and v == "all" and k[6:] != own_id}

    # Fast path (the common case on polled /inbox/count): no extra mailbox opted in, so read only own_mailbox.
    if not extra_wanted:
        if own is None or not gmail_watch.watched(c, own["address"]):
            return {"demo": False, "fast": True, "status": "unconfigured", "mailbox": None, "entries": []}
        if saved.get(source_id(own_id), "all") != "all":
            return {"demo": False, "fast": True, "status": "ok", "mailbox": personal_addr, "entries": []}
        entry = _plan_entry(c, own_id, personal_addr, "personal", True, refresh=refresh, warm_only=warm_only)
        return {"demo": False, "fast": True, "status": "ok", "mailbox": personal_addr, **_planned([entry], who)}

    enabled = []
    for mid, addr, real_kind, is_own in _readable_boxes(c, who):
        if not gmail_watch.watched(c, addr):
            continue
        default = "all" if is_own else "off"
        if saved.get(source_id(mid), default) == "all":
            enabled.append((mid, addr, real_kind, is_own))
    enabled = enabled[:MAX_ENABLED_MAILBOXES]
    if not enabled:
        return {
            "demo": False,
            "fast": False,
            "status": "ok" if own is not None else "unconfigured",
            "mailbox": personal_addr,
            "entries": [],
        }
    planned = [
        _plan_entry(c, mid, addr, real_kind, is_own, refresh=refresh, warm_only=warm_only)
        for mid, addr, real_kind, is_own in enabled
    ]
    return {"demo": False, "fast": False, "status": "ok", "mailbox": personal_addr, **_planned(planned, who)}


def _fetch_singleflight(box_id, address, gen, token, store=None):
    """Fetch one cold mailbox's threads from Gmail with no SQLite connection held, coalescing concurrent fetches per
    `(address, gen)`. Any exception propagates to all waiters and the in-flight slot is always cleaned up."""
    key = (address, gen)
    with _LOCK:
        kept = _CACHE.get(address)
        if kept is not None and time.monotonic() - kept[0] < TTL and _GEN.get(address, 0) == gen:
            return [_copy(t) for t in kept[1]]
        fut = _INFLIGHT.get(key)
        leader = fut is None
        if leader:
            fut = Future()
            _INFLIGHT[key] = fut
    if not leader:
        assert fut is not None
        return [_copy(t) for t in fut.result()]
    assert fut is not None
    exc_to_set: BaseException | None = None
    threads: list[dict] | None = None
    try:
        if store is not None:
            token = gmail_live._token(gmail_live.TokenReads(store), address)
        messages = gmail_live.inbox_unread(None, address, LIMIT, token=token)
        owner_lbl = _owner_label(None, address, token=token) if messages else ""
        threads = group(box_id, address, messages, owner_lbl)
        with _LOCK:
            if _GEN.get(address, 0) == gen:
                now = time.monotonic()
                _CACHE.pop(address, None)
                _CACHE[address] = (now, threads)
                _STALE.pop(address, None)
                _prune_cache_locked(now)
    except BaseException as exc:
        exc_to_set = exc
        raise
    finally:
        with _LOCK:
            if _INFLIGHT.get(key) is fut:
                _INFLIGHT.pop(key, None)
        if exc_to_set is not None:
            fut.set_exception(exc_to_set)
        elif threads is not None:
            fut.set_result(threads)
    return [_copy(t) for t in threads]


def _fetch_one(entry):
    addr = entry["address"]
    try:
        store = entry.get("store")
        if store is None:
            threads = _fetch_singleflight(entry["id"], addr, entry["gen"], entry.get("token"))
        else:
            threads = _fetch_singleflight(entry["id"], addr, entry["gen"], None, store=store)
    except Exception as exc:  # noqa: BLE001 - Gmail or the network failed: the other lanes still show
        return addr, (_failed(addr, exc, entry["gen"]), [])
    return addr, ("ok", threads)


def _fetch_all(entries, fetched):
    if len(entries) == 1:
        addr, result = _fetch_one(entries[0])
        fetched[addr] = result
    elif entries:
        with ThreadPoolExecutor(max_workers=min(len(entries), MAX_ENABLED_MAILBOXES)) as pool:
            fetched.update(pool.map(_fetch_one, entries))


def _recent(who, entries, fetched):
    """Start the same authorized reread as a count. Its own fetch fills the cache and wakes the Inbox on change."""
    # The Inbox mail worker comes back through fetch. It must read every mailbox, never wait on its own future.
    if threading.current_thread().name.startswith("inbox-mail"):
        return False

    from backend import inbox

    store = entries[0]["store"]
    key = (id(store), who.actor)
    with inbox._MAIL_LOCK:
        reading = inbox._MAIL_REREADS.get(key)
        with _LOCK:
            if any(_GEN.get(e["address"], 0) != e["gen"] for e in entries):
                return False
        if reading is None or reading.done():
            shown = {**fetched, **{e["address"]: ("ok", e["recent"]) for e in entries}}
            reading = inbox._MAIL_POOL.submit(inbox._reread_mail, store, who, who.actor, shown)
            inbox._MAIL_REREADS[key] = reading
    # Prefer a fast answer, but cap the wait for the whole list independently of the number of mailboxes.
    try:
        reading.result(timeout=0.025)
    except TimeoutError:
        pass
    with _LOCK:
        for entry in entries:
            addr = entry["address"]
            if _GEN.get(addr, 0) != entry["gen"]:
                return False
            kept = _CACHE.get(addr)
            if kept is not None:
                fetched[addr] = ("ok", [_copy(t) for t in kept[1]])
            elif (last := _STALE.get(addr)) and last[0] != "ok":
                fetched[addr] = (last[0], [])
            else:
                fetched[addr] = ("ok", entry["recent"])
    return True


def fetch(plan):
    """Phase 2 (no SQLite connection held): fetch cold mailboxes from Gmail with `(address, gen)` single-flight."""
    if plan.get("demo") or not plan.get("entries"):
        return {}
    fetched = {}
    cold = []
    recent = []
    for entry in plan["entries"]:
        addr = entry["address"]
        if "warm" in entry:
            fetched[addr] = ("ok", entry["warm"])
        elif "error" in entry:
            fetched[addr] = (entry["error"], [])
        elif "recent" in entry:
            recent.append(entry)
        else:
            cold.append(entry)
    _fetch_all(cold, fetched)
    if recent and not _recent(plan["who"], recent, fetched):
        _fetch_all(recent, fetched)
    return fetched


def finish(c, plan, fetched):
    """Phase 3 (inside the main read snapshot): apply DB pre-filters and return `{status, mailbox, threads}`."""
    if plan.get("demo"):
        return _demo(c, plan["who"])
    entries = plan.get("entries") or []
    if not entries:
        return {"status": plan["status"], "mailbox": plan["mailbox"], "threads": []}
    need_checked = [e["id"] for e in entries if (fetched.get(e["address"]) or ("unavailable", []))[1]]
    checked = {}
    if need_checked:
        checked = {
            str(r["id"]): r["checked_at"]
            for r in c.execute(
                "SELECT id, checked_at FROM mailboxes WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(need_checked),),
            )
        }
    merged = []
    statuses = []
    own_status = None
    for e in entries:
        addr = e["address"]
        st, raw_threads = fetched.get(addr, ("unavailable", []))
        statuses.append(st)
        if e["is_own"]:
            own_status = st
        if st == "ok":
            threads = _after_filters(c, addr, checked.get(e["id"]), [_copy(t) for t in raw_threads])
            for t in threads:
                t["_mailbox_kind"] = e["real_kind"]
            merged.extend(threads)
    if plan.get("fast"):
        return {"status": statuses[0], "mailbox": plan["mailbox"], "threads": merged}
    merged.sort(key=lambda t: (str(t.get("created_at") or ""), str(t.get("thread_id") or "")), reverse=True)
    # Never mask a failing own personal mailbox behind a healthy shared mailbox.
    if own_status in ("refused", "unavailable"):
        status = own_status
    elif "ok" in statuses:
        status = "ok"
    elif "refused" in statuses:
        status = "refused"
    else:
        status = "unavailable"
    return {"status": status, "mailbox": plan["mailbox"], "threads": merged}


def lane(c, who, *, demo=False, refresh=False, modes=None):
    """{status, mailbox, threads}: unread INBOX threads from the person's enabled mailboxes (default: own personal on,
    shared/delegated off), from the kept read when it is under TTL old. Fast-paths to one `own_mailbox` SELECT when no
    extra mailbox is opted in. `refresh` reads Gmail again."""
    plan = prepare(c, who, demo=demo, refresh=refresh, modes=modes)
    # A direct lane() call can be validating a mark or reading uncommitted state. Never use a stale list there.
    for entry in plan.get("entries", ()):
        entry.pop("recent", None)
        if "gen" in entry and (c.in_transaction or not entry["store"]):
            entry["store"] = None
            try:
                entry["token"] = gmail_live._token(c, entry["address"])
            except Exception as exc:  # noqa: BLE001 - the other lanes still show
                entry["error"] = _failed(entry["address"], exc, entry["gen"])
    fetched = fetch(plan)
    return finish(c, plan, fetched)


def owns(c, who, mailbox_id, modes=None):
    """Whether `mailbox_id` is in `who`'s Inbox mail sources (own personal mailbox, or an opted-in readable mailbox;
    a demo's own mail counts in a demo)."""
    if mailbox_id == DEMO_MAILBOX:
        return bool(c.execute("SELECT 1 FROM preferences WHERE actor=? AND key=?", (who.actor, DEMO_PREF)).fetchone())
    saved = modes or {}
    box = own_mailbox(c, who)
    if box is not None and box["id"] == mailbox_id:
        return saved.get(source_id(mailbox_id), "all") == "all"
    if saved.get(source_id(mailbox_id)) != "all":
        return False
    return any(mid == mailbox_id for mid, _addr, _real_kind, _is_own in _readable_boxes(c, who))


def archive_thread(c, who, mailbox_id, thread_id):
    """Reversibly archive `thread_id` in `who`'s own personal mailbox (remove INBOX) when `who` has organize access,
    Gmail is covered, and the cached thread is not marked `needs_owner`. Returns archived message ids, else []."""
    from backend import google_tokens
    from backend.modules.channels.mail import mailbox_access

    box = own_mailbox(c, who)
    if box is None or box["id"] != mailbox_id:
        return []
    address = _key(box["address"])
    if not mailbox_access.may(c, who, address).get("organize") or not google_tokens.covered(c, address):
        return []
    with _LOCK:
        kept = _CACHE.get(address)
    if kept is None:
        return []
    thread = next((t for t in kept[1] if t.get("thread_id") == thread_id), None)
    if thread is None or thread.get("needs_owner"):
        return []
    msg_ids = [str(mid) for mid in (thread.get("msg_ids") or []) if mid]
    if not msg_ids:
        return []
    gmail_live.organize(c, address, msg_ids, remove=("INBOX",))
    invalidate(address, gone=msg_ids)
    return msg_ids


_SNAPSHOT_MAX = 3000


def _clip_snapshot(text: str, limit: int) -> str:
    clean = text.strip()
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)].rstrip() + "…"


def address_for(c, who, mailbox_id, *, modes=None) -> str | None:
    """Resolve the email address of `mailbox_id` when `who` may read it in Inbox, else None."""
    if mailbox_id == DEMO_MAILBOX:
        return None
    saved = modes or {}
    box = own_mailbox(c, who)
    if box is not None and box["id"] == mailbox_id:
        return _key(box["address"]) if saved.get(source_id(mailbox_id), "all") == "all" else None
    if saved.get(source_id(mailbox_id)) != "all":
        return None
    for mid, addr, _kind, _is_own in _readable_boxes(c, who):
        if mid == mailbox_id:
            return _key(addr)
    return None


def snapshot_thread(c, who, mailbox_id, thread_id, *, modes=None) -> tuple[str, str, str, bool, int] | None:
    """Read a Gmail thread the caller owns/may read and return `(subject, quoted_snapshot, address, was_personal,
    msg_count)` for sharing in a Team side chat. Attachments are listed by filename only (never copied). Returns None
    when unavailable or demo."""
    from backend.modules.channels.mail import mail as mail_routes

    addr = address_for(c, who, mailbox_id, modes=modes)
    if not addr:
        return None
    checked_addr, was_personal = mail_routes.require_mailbox_read(c, who, addr)
    messages = gmail_live.thread(c, checked_addr, thread_id)
    if not messages:
        return None
    subject = str(messages[-1].get("subject") or messages[0].get("subject") or "").strip()
    blocks: list[str] = []
    budget = _SNAPSHOT_MAX
    for m in messages[-4:]:
        sender = str(m.get("from_header") or m.get("from") or "Unknown sender").strip()
        date = str(m.get("date") or "").strip()
        body = str(m.get("body") or m.get("snippet") or "").strip()
        atts = [
            str(a.get("name") or a.get("filename") or "").strip()
            for a in (m.get("attachments") or [])
            if isinstance(a, dict) and str(a.get("name") or a.get("filename") or "").strip()
        ]
        head = f"> **{sender}**" + (f" ({date})" if date else "")
        parts = [head]
        if body:
            clipped = _clip_snapshot(body, min(900, max(200, budget)))
            parts.extend(f"> {line}" for line in clipped.splitlines())
        if atts:
            parts.append(f"> Attachments: {', '.join(atts[:10])}")
        block = "\n".join(parts)
        if budget - len(block) < 0 and blocks:
            break
        blocks.append(block)
        budget -= len(block)
    return subject, "\n>\n".join(blocks), checked_addr, bool(was_personal), len(messages)
