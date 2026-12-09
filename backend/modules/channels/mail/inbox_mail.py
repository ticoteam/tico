"""The Inbox's Mail lane (backend/inbox.py, through channel_hooks.mail()): a person's own mailbox's unread INBOX mail.

Only the person's own personal mailbox, active and watched by the server (backend/gmail_watch.py `watched`): a shared
mailbox's mail stays in Mail and in its Push rules. The newest LIMIT unread messages are read live from Gmail as
metadata alone (gmail_live.inbox_unread: sender, subject, date, list, labels; never a snippet or any of the body),
grouped by Gmail thread, and kept in this process's memory for TTL seconds. Nothing of a message is written to the
database. A mailbox's entry goes at once when Tico organizes it (mail.organize), when the watcher hears new mail in it
(gmail_watch.check) and when the person asks for a refresh.

The lane never holds up the Inbox: a mailbox Gmail refuses, or that does not answer, is a `status` beside the other
lanes (`ok`, `unconfigured`, `refused`, `unavailable`), with no items. A demo has no Gmail: its mail is the demo's own
rows (DEMO_PREF, backend/modules/demo/demo_sections/inbox.py), shaped as Gmail's are.
"""

import json
import logging
import re
import threading
import time
from datetime import datetime, timezone

from backend import gmail_live, gmail_watch
from backend.channel_hooks import NEEDS_OWNER_LABEL
from backend.store import H, Problem

LOG = logging.getLogger("tico.inbox_mail")
TTL = 30 * 60  # seconds a mailbox's read is kept
LIMIT = 50  # unread messages read per mailbox
FILTER_GRACE_SECONDS = 90  # wait briefly for a mailbox's enabled message automation before surfacing brand-new mail
DEMO_PREF = "inbox.demo_mail"  # a demo person's mail rows (preferences), in gmail_live.inbox_unread's shape
DEMO_MAILBOX = "demo"
SYSTEM_LABEL = re.compile(r"[A-Z][A-Z_]{1,40}")

_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, list[dict]]] = {}  # mailbox address -> (read at, monotonic; its threads)
# Mailbox address -> how many times its kept read was dropped. A read of Gmail keeps its answer only when no drop came
# while it was out: Gmail is read outside the lock, and an organize that lands meanwhile must not be undone by it.
_GEN: dict[str, int] = {}


def _key(address):
    return str(address or "").strip().lower()


def invalidate(address):
    """Drop the kept read of this mailbox, and any read of Gmail still out: the next Inbox reads Gmail again."""
    key = _key(address)
    with _LOCK:
        _CACHE.pop(key, None)
        _GEN[key] = _GEN.get(key, 0) + 1


def clear():
    """Drop every kept read (tests)."""
    with _LOCK:
        _CACHE.clear()
        _GEN.clear()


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


def _owner_label(c, address):
    """The id of the mailbox's NEEDS_OWNER_LABEL, or '' (none, or Gmail did not list its labels)."""
    try:
        rows = gmail_live.labels(c, address)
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


def _read_one(c, box_id, address, checked_at, real_kind, *, refresh=False):
    """Read one watched mailbox's unread INBOX threads from cache or Gmail. Returns `(status, threads)`."""
    if refresh:
        invalidate(address)
    with _LOCK:
        kept = _CACHE.get(address)
        gen = _GEN.get(address, 0)
    if kept is not None and time.monotonic() - kept[0] < TTL:
        threads = _after_filters(c, address, checked_at, [_copy(t) for t in kept[1]])
        for t in threads:
            t["_mailbox_kind"] = real_kind
        return "ok", threads
    try:
        messages = gmail_live.inbox_unread(c, address, LIMIT)
    except Problem as failed:
        LOG.info("Inbox mail read failed for a mailbox: %s", failed.code)
        refused = failed.code in gmail_watch.REFUSED or failed.status in (401, 403)
        return ("refused" if refused else "unavailable"), []
    except Exception as exc:  # noqa: BLE001 - Gmail or the network failed: the other lanes still show
        LOG.warning("Inbox mail read failed: %s", type(exc).__name__)
        return "unavailable", []
    threads = group(box_id, address, messages, _owner_label(c, address) if messages else "")
    with _LOCK:
        if _GEN.get(address, 0) == gen:
            _CACHE[address] = (time.monotonic(), threads)
    filtered = _after_filters(c, address, checked_at, [_copy(t) for t in threads])
    for t in filtered:
        t["_mailbox_kind"] = real_kind
    return "ok", filtered


def lane(c, who, *, demo=False, refresh=False, modes=None):
    """{status, mailbox, threads}: unread INBOX threads from the person's enabled mailboxes (default: own personal on,
    shared/delegated off), from the kept read when it is under TTL old. Fast-paths to one `own_mailbox` SELECT when no
    extra mailbox is opted in. `refresh` reads Gmail again."""
    if demo:
        return _demo(c, who)
    saved = modes or {}
    own = own_mailbox(c, who)
    own_id = str(own["id"]) if own is not None else ""
    personal_addr = _key(own["address"]) if own is not None else None
    extra_wanted = {k[6:] for k, v in saved.items() if k.startswith("email:") and v == "all" and k[6:] != own_id}

    # Fast path (the common case on polled /inbox/count): no extra mailbox opted in, so read only own_mailbox.
    if not extra_wanted:
        if own is None or not gmail_watch.watched(c, own["address"]):
            return {"status": "unconfigured", "mailbox": None, "threads": []}
        if saved.get(source_id(own_id), "all") != "all":
            return {"status": "ok", "mailbox": personal_addr, "threads": []}
        status, threads = _read_one(c, own_id, personal_addr, own.get("checked_at"), "personal", refresh=refresh)
        return {"status": status, "mailbox": personal_addr, "threads": threads}

    enabled = []
    for mid, addr, real_kind, is_own in _readable_boxes(c, who):
        if not gmail_watch.watched(c, addr):
            continue
        default = "all" if is_own else "off"
        if saved.get(source_id(mid), default) == "all":
            enabled.append((mid, addr, real_kind, is_own))
    enabled = enabled[:MAX_ENABLED_MAILBOXES]
    if not enabled:
        return {"status": "ok" if own is not None else "unconfigured", "mailbox": personal_addr, "threads": []}
    checked = {
        str(r["id"]): r["checked_at"]
        for r in c.execute(
            "SELECT id, checked_at FROM mailboxes WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps([mid for mid, _, _, _ in enabled]),),
        )
    }
    merged = []
    statuses = []
    own_status = None
    for mid, addr, real_kind, is_own in enabled:
        st, threads = _read_one(c, mid, addr, checked.get(mid), real_kind, refresh=refresh)
        statuses.append(st)
        if is_own:
            own_status = st
        merged.extend(threads)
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
    return {"status": status, "mailbox": personal_addr, "threads": merged}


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
    invalidate(address)
    return msg_ids
