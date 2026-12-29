"""SQL-first readability helpers, Guard S1 sticky taint, Guard S3 chain-read audit & UI chip, and Meetings visibility."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from .. import read_cache, row_clock
from ..store import H
from .viewer import Viewer, guest_email, is_direct_human, is_guest_actor, viewer_for

_log = logging.getLogger(__name__)

CHAIN_READ_VISIBLE_LABEL = "Visible to: participants, their managers, Admins & Owner"
TAINTED_VISIBLE_LABEL = "Private (personal integration data)"
OWNER_ONLY_VISIBLE_LABEL = "Private (Owner only)"

MEETING_COMPANY_VALUES = ("company", "team")
_PRIVATE_THREAD_AUDIENCES = ("personal", "members", "participants")
_STRATEGY_ROOM = "ceo"


def _q(value: Any) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _qlist(values: Any) -> str:
    items = list(values)
    return "(" + ",".join(_q(v) for v in items) + ")" if items else "(NULL)"


# ----------------------------------------------------------------------------- Guard S1: sticky personal-integration taint
def is_assistant_turn(c: Any, who: Any) -> bool:
    """Whether `who` is an active turn of the shared Assistant (in either person-acting or bot form)."""
    attempt_id = str(getattr(who, "attempt_id", "") or "")
    if not attempt_id:
        return False
    if getattr(who, "via", "") == "assistant":
        return True
    assistant = H.assistant_actor(c)
    return assistant in (str(getattr(who, "actor", "") or ""), str(getattr(who, "task_actor", "") or ""))


def assistant_root_for_attempt(c: Any, attempt_id: str) -> str | None:
    """The root Assistant conversation id for `attempt_id`, or None if this attempt is not in an Assistant room."""
    if not attempt_id:
        return None
    from .. import rooms

    row = c.execute(
        "SELECT m.conversation_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
        "JOIN messages m ON m.id=j.message_id WHERE a.id=?",
        (attempt_id,),
    ).fetchone()
    if row and row["conversation_id"]:
        root = rooms.assistant_root(c, row["conversation_id"])
        if root:
            return str(root["id"])
    # Voice session pinned to a person in their own Assistant room: their Main.
    person = rooms.pinned_person(c, attempt_id)
    if person:
        found = rooms.main_assistant_id(c, person)
        if found:
            return str(found)
    return None


def _taint_revoked_actors(c: Any, root_id: str) -> list[str]:
    """Active human actors who held org-chain / Owner / Admin access to `root_id` AT TAINT TIME (Should-fix 2).

    Snapshotting this set at taint time prevents anyone promoted to manager AFTER the taint from receiving the
    thread ID on SSE replay.
    """
    from .. import access, groups as G, org_chain

    root = c.execute("SELECT owner_id FROM conversations WHERE id=?", (root_id,)).fetchone()
    owner_actor = str(root["owner_id"] or "") if root else ""
    roster = G._roster(c)
    people = roster.get("people") or ()
    active_by_email = {
        str(p.get("email") or "").strip().lower(): "human:" + str(p["id"])
        for p in people
        if p.get("id") and not p.get("hidden") and p.get("email")
    }
    revoked: set[str] = set()
    for em in access.owner_and_admin_emails(c):
        actor = active_by_email.get(str(em or "").strip().lower())
        if actor:
            revoked.add(actor)
    if owner_actor.startswith("human:") and owner_actor not in _departed_humans(c):
        entries = G._configs(c)
        archived = G._archived(c)
        for anc in org_chain.ancestors(owner_actor, roster, entries, archived, bare_people=True):
            if anc.startswith("human:") and anc not in _departed_humans(c):
                revoked.add(anc)
    revoked.discard(owner_actor)
    return sorted(revoked)


def taint_conversation(
    c: Any,
    root_id: str,
    *,
    actor: str = "",
    source: str = "",
    detail: Mapping[str, Any] | None = None,
) -> bool:
    """Permanently mark an Assistant root conversation (and any sub-threads) as `personal_tainted=1` (Guard S1).

    Sticky: never cleared back to 0. Fails CLOSED on database write errors (never returns personal data untainted).
    Redacts personal source metadata (records only generic `source` kind) and emits a `threads` change row so open
    clients refresh their visibility chip immediately.
    """
    if not root_id:
        return False
    cur = c.execute(
        "UPDATE conversations SET personal_tainted = 1 WHERE id = ? AND COALESCE(personal_tainted, 0) = 0",
        (root_id,),
    )
    c.execute(
        "UPDATE conversations SET personal_tainted = 1 WHERE root_id = ? AND COALESCE(personal_tainted, 0) = 0",
        (root_id,),
    )
    changed = cur.rowcount > 0
    if changed:
        # Guard S1/Blocker 5: never store personal mailbox addresses, calendar refs, or meeting ids in events/audit.
        source_kind = str(source or "personal")
        payload = {"source": source_kind}
        H.event(c, actor or H.TICO_ACTOR, "conversation.personal_tainted", root_id, payload)
        if H._has_table(c, "audit_log"):
            from .. import audit_log

            audit_log.write(
                c,
                actor or H.TICO_ACTOR,
                f"thread:{root_id}:personal_tainted",
                {"personal_tainted": False},
                {"personal_tainted": True, "source": source_kind},
                "personal_integration",
            )
        # Should-fix 2: emit `threads` `tainted` change rows for root AND all descendants so open browser tabs
        # immediately refresh headers (owner, ref=None) or evict revoked threads ONLY for actors who held chain/Owner/
        # Admin authority AT TAINT TIME (ref=revoked_actor), preventing leaks to future managers on SSE replay.
        if H._has_table(c, "changes"):
            now = H.now()
            affected = [root_id] + [
                str(r[0])
                for r in c.execute("SELECT id FROM conversations WHERE root_id=? AND id<>?", (root_id, root_id))
                if r[0]
            ]
            revoked_actors = _taint_revoked_actors(c, root_id)
            for tid in affected:
                c.execute(
                    "INSERT INTO changes(topic,kind,subject_id,conversation_id,created_at) VALUES('threads','tainted',?,?,?)",
                    (tid, tid, now),
                )
                for rev_actor in revoked_actors:
                    c.execute(
                        "INSERT INTO changes(topic,kind,subject_id,conversation_id,ref,created_at) "
                        "VALUES('threads','tainted',?,?,?,?)",
                        (tid, tid, rev_actor, now),
                    )
    return changed


def taint_assistant_turn(
    store_or_conn: Any,
    who: Any,
    *,
    source: str,
    detail: Mapping[str, Any] | None = None,
    conn: Any = None,
) -> str | None:
    """If `who` is an Assistant turn, permanently taint its Assistant conversation (Guard S1).

    Deadlock-safe (Blocker 10): if `conn` (or `store_or_conn`) is already inside a write transaction
    (`write_transaction=True`), writes directly on that connection without re-entering `store.transaction()`.
    Fail-closed (Blocker 4): propagates DB errors so personal data is never returned untainted.
    """
    attempt_id = str(getattr(who, "attempt_id", "") or "")
    if not attempt_id:
        return None
    actor = str(getattr(who, "actor", "") or "")

    # 1. Active write transaction passed as `conn` or `store_or_conn`: write directly (never re-enter writer lock).
    active_conn = conn if conn is not None else (None if hasattr(store_or_conn, "transaction") else store_or_conn)
    if active_conn is not None and getattr(active_conn, "write_transaction", False):
        if not is_assistant_turn(active_conn, who):
            return None
        root_id = assistant_root_for_attempt(active_conn, attempt_id)
        if not root_id:
            return None
        taint_conversation(active_conn, root_id, actor=actor, source=source)
        return root_id

    # 2. Resolve Store (explicitly passed or attached to pooled connection via weak `_store_ref`).
    raw_ref = getattr(active_conn, "_store_ref", None)
    store = (
        store_or_conn
        if (hasattr(store_or_conn, "read") and hasattr(store_or_conn, "transaction"))
        else (raw_ref() if callable(raw_ref) else raw_ref)
    )
    if store is not None:
        if active_conn is not None:
            if not is_assistant_turn(active_conn, who):
                return None
            root_id = assistant_root_for_attempt(active_conn, attempt_id)
            if not root_id:
                return None
            row = active_conn.execute(
                "SELECT COALESCE(personal_tainted, 0) FROM conversations WHERE id=?", (root_id,)
            ).fetchone()
            if row and row[0]:
                return root_id
        else:
            with store.read() as rc:
                if not is_assistant_turn(rc, who):
                    return None
                root_id = assistant_root_for_attempt(rc, attempt_id)
                if not root_id:
                    return None
                row = rc.execute(
                    "SELECT COALESCE(personal_tainted, 0) FROM conversations WHERE id=?", (root_id,)
                ).fetchone()
                if row and row[0]:
                    return root_id
        with store.transaction() as wc:
            taint_conversation(wc, root_id, actor=actor, source=source)
        return root_id

    # 3. Direct standalone sqlite connection (e.g., unit test connection without Store).
    c = active_conn
    if c is None or not is_assistant_turn(c, who):
        return None
    root_id = assistant_root_for_attempt(c, attempt_id)
    if not root_id:
        return None
    taint_conversation(c, root_id, actor=actor, source=source)
    return root_id


def mailbox_is_personal(c: Any, address: str) -> bool:
    """Whether `address` is a personal mailbox (Guard S1 + Blocker 4 fail-closed).

    Returns True for `kind='personal'` rows AND for a roster human's own email address even before a `mailboxes`
    row has been created (never failing open when no row exists yet).
    """
    addr = str(address or "").strip().lower()
    if not addr:
        return False
    if H._has_table(c, "mailboxes"):
        row = c.execute("SELECT kind FROM mailboxes WHERE lower(address)=? LIMIT 1", (addr,)).fetchone()
        if row is not None:
            return bool(row["kind"] == "personal")
    if H._has_table(c, "humans"):
        return bool(c.execute("SELECT 1 FROM humans WHERE lower(email)=? LIMIT 1", (addr,)).fetchone())
    return False


# ----------------------------------------------------------------------------- Guard S3: UI chip & chain-read audit
def thread_visibility_label(root: Mapping[str, Any] | None) -> str | None:
    """Header visibility chip text for DM / private / Assistant threads (Guard S3)."""
    if not root:
        return None
    audience = str(root.get("audience") or "participants")
    if audience not in _PRIVATE_THREAD_AUDIENCES:
        return None
    if root.get("personal_tainted"):
        return TAINTED_VISIBLE_LABEL
    if root.get("room_key") == _STRATEGY_ROOM:
        return OWNER_ONLY_VISIBLE_LABEL
    return CHAIN_READ_VISIBLE_LABEL


# A chain read is audited once per (reader, object, reason, owner) per CHAIN_READ_WINDOW seconds in each store: a
# manager's lists and streams read the same private items every few seconds, which on a large company wrote 6,200 audit
# rows an hour for 400 distinct reads. One row an hour still says who read what, why and when, as a credential's use
# does (credentials.USE_WINDOW); a new reason or owner is audited at once. A mark is kept only once its row committed.
CHAIN_READ_WINDOW = 3600.0
# Marks remembered per store: past it the expired ones go, then all (audited again, never lost).
_CHAIN_MARKS_MAX = 100_000
ChainMark = tuple[str, str, str, str]  # actor, object, reason, target owner
_chain_marks: weakref.WeakKeyDictionary[Any, dict[ChainMark, float]] = weakref.WeakKeyDictionary()
_chain_lock = threading.Lock()


def _audited_lately(store: Any, mark: ChainMark) -> bool:
    if store is None:
        return False
    with _chain_lock:
        try:
            at = _chain_marks.get(store, {}).get(mark)
        except TypeError:  # a store that takes no weak reference keeps no marks
            return False
    return at is not None and time.monotonic() - at < CHAIN_READ_WINDOW


def _mark_audited(store: Any, marks_in: Iterable[ChainMark]) -> None:
    if store is None:
        return
    now = time.monotonic()
    with _chain_lock:
        try:
            marks = _chain_marks.setdefault(store, {})
        except TypeError:
            return
        if len(marks) >= _CHAIN_MARKS_MAX:
            for key in [key for key, at in marks.items() if now - at >= CHAIN_READ_WINDOW]:
                del marks[key]
            if len(marks) >= _CHAIN_MARKS_MAX:
                marks.clear()
        for mark in marks_in:
            marks[mark] = now


def _chain_marks_for(v: Viewer, entries: Iterable[tuple[str, str]]) -> list[ChainMark]:
    reason = str(v.chain_reason())
    return [(v.actor, obj, reason, owner) for obj, owner in entries]


def _write_chain_entries(conn: Any, v: Viewer, entries: list[tuple[str, str]]) -> None:
    """Atomically write the durable audit_log rows on `conn` (fail closed, no swallowing). The audit_log row is the whole
    record: no event repeats it."""
    from .. import audit_log

    if not H._has_table(conn, "audit_log"):
        return
    reason = v.chain_reason()
    for obj, target_owner in entries:
        after = {"kind": "chain_read", "reason": reason, "target_owner": target_owner}
        audit_log.write(conn, v.actor, obj, None, after, "org_chain")


def record_chain_reads(
    store: Any,
    c: Any,
    v: Viewer,
    entries: Iterable[tuple[str, str | None]],
) -> int:
    """Write durable audit_log rows atomically for one or more chain-only reads (Guard S3 + Blocker 7).

    Deduplicates per `(actor, obj)` within the active read snapshot and per `(actor, obj, reason, owner)` within
    CHAIN_READ_WINDOW in the store (marked once the row commits), and commits all new entries in a single write
    transaction. Inside a read snapshot that collects them (`c._deferred_chain_audits` set) they are written once it
    ends: before the answer by `Store.read_transaction`, off the stream by an SSE round, so write-lock waits
    never stall or drop live streams; outside SSE snapshots, write failures propagate (fail closed). Returns the number
    of newly audited objects.
    """
    if not v.direct_human:
        return 0
    raw_ref = getattr(c, "_store_ref", None)
    resolved_store = store or (raw_ref() if callable(raw_ref) else raw_ref)
    cache = read_cache.cache(c)
    reason = str(v.chain_reason())
    pending: list[tuple[str, str]] = []
    seen_local: set[str] = set()
    for obj, target_owner in entries:
        if not obj or obj in seen_local:
            continue
        seen_key = ("visibility_chain_read_audited", v.actor, obj)
        if cache is not None and seen_key in cache:
            continue
        if _audited_lately(resolved_store, (v.actor, obj, reason, str(target_owner or ""))):
            continue
        seen_local.add(obj)
        pending.append((obj, str(target_owner or "")))
    if not pending:
        return 0

    deferred = getattr(c, "_deferred_chain_audits", None)
    if not getattr(c, "write_transaction", False) and deferred is not None:
        deferred.append((v, pending))
        if cache is not None:
            for obj, _ in pending:
                cache[("visibility_chain_read_audited", v.actor, obj)] = True
        return len(pending)

    marks = _chain_marks_for(v, pending)
    if getattr(c, "write_transaction", False):
        _write_chain_entries(c, v, pending)
        # The caller's transaction may still roll back: the mark waits for its commit, or a retry would skip the row.
        hooks = getattr(c, "after_commit", None)
        if hooks is not None:
            hooks.append(lambda: _mark_audited(resolved_store, marks))
    elif resolved_store is not None and hasattr(resolved_store, "transaction"):
        with resolved_store.transaction() as wc:
            _write_chain_entries(wc, v, pending)
        _mark_audited(resolved_store, marks)
    else:
        _write_chain_entries(c, v, pending)

    if cache is not None:
        for obj, _ in pending:
            cache[("visibility_chain_read_audited", v.actor, obj)] = True
    return len(pending)


def commit_chain_reads(store: Any, batches: Iterable[tuple[Viewer, list[tuple[str, str]]]]) -> int:
    """Write the chain-read audits a read snapshot collected, in one transaction, once per `(actor, obj)`. Leaves out
    what another read's committed row has covered since. A failed write raises."""
    by_actor: dict[str, tuple[Viewer, list[tuple[str, str]]]] = {}
    seen: set[tuple[str, str]] = set()
    for v, entries in batches:
        for entry, mark in zip(entries, _chain_marks_for(v, entries), strict=True):
            key = (v.actor, entry[0])
            if key in seen or _audited_lately(store, mark):
                continue
            seen.add(key)
            by_actor.setdefault(v.actor, (v, []))[1].append(entry)
    if not by_actor:
        return 0
    with store.transaction() as wc:
        for v, pending in by_actor.values():  # checked again: another reader may have audited one while this one waited
            marks = _chain_marks_for(v, pending)
            _write_chain_entries(
                wc, v, [e for e, mark in zip(pending, marks, strict=True) if not _audited_lately(store, mark)]
            )
    for v, pending in by_actor.values():
        _mark_audited(store, _chain_marks_for(v, pending))
    return len(seen)


def flush_deferred_chain_reads(store: Any, batches: Iterable[tuple[Viewer, list[tuple[str, str]]]]) -> int:
    """`commit_chain_reads` for a live stream, after its snapshot: a failure is logged, never dropping the stream."""
    if store is None or not hasattr(store, "transaction"):
        return 0
    finalizer = getattr(store, "_pool_finalizer", None)
    if finalizer is not None and not finalizer.alive:
        return 0
    try:
        return commit_chain_reads(store, batches)
    except Exception:  # noqa: BLE001 - deferred SSE chain-read audit must never drop live streams
        _log.exception("deferred chain-read audit flush failed")
        return 0


def record_chain_read(
    store: Any,
    c: Any,
    v: Viewer,
    obj: str,
    *,
    target_owner: str | None = None,
) -> bool:
    """Write a durable audit_log row when a human reads a private Tico item solely via chain/Owner/Admin (Guard S3)."""
    return record_chain_reads(store, c, v, [(obj, target_owner)]) > 0


# ----------------------------------------------------------------------------- Tasks (No Privacy Sanctuary + S4 + S11 + Blocker 8/9)
def _departed_humans(c: Any) -> frozenset[str]:
    """`human:<id>` set for offboarded (`hidden=1` in roster) humans, cached per read snapshot (Guard S11 + Blocker 8)."""

    def build() -> frozenset[str]:
        from .. import views

        try:
            roster = views.roster(c, shared=True) or {}
        except sqlite3.OperationalError:
            return frozenset()
        return frozenset("human:" + str(p["id"]) for p in roster.get("people") or () if p.get("hidden") and p.get("id"))

    return read_cache.value(c, ("visibility_departed_humans",), build, shared=True)


def _strip_direct_human(who: Any) -> Any:
    """Return a copy of `who` with `direct_human=False`, supporting both `Identity` dataclasses and `DirectHumanPrincipal`."""
    from dataclasses import is_dataclass, replace as _replace

    if is_dataclass(who) and not isinstance(who, type):
        return _replace(who, direct_human=False)
    from ..auth import Identity

    actor = str(getattr(who, "actor", "") or who or "")
    role = str(getattr(who, "role", "") or ("bot" if H.is_bot(actor) else "human"))
    email = str(getattr(who, "email", "") or "")
    return Identity(actor, role, email=email, direct_human=False)


def _meeting_record_is_private(meta: Any) -> bool:
    if isinstance(meta, str):
        meta = json.loads(meta) if meta else {}
    return meeting_visibility(meta if isinstance(meta, Mapping) else {}) != "company"


def _meeting_task_index(c: Any) -> tuple[dict[str, set[str]], dict[str, list[tuple[Any, Any]]]]:
    """Snapshot-cached maps of task_id -> saved meeting_ids and task_id -> call (thread_id, live_meeting_id) rows.

    Read once per read snapshot so checking private-task inventories never issues per-task N+1 queries.
    """
    from .. import read_cache

    def _build() -> tuple[dict[str, set[str]], dict[str, list[tuple[Any, Any]]]]:
        saved_by_task: dict[str, set[str]] = {}
        if H._has_table(c, "meeting_items"):
            for r in c.execute(
                "SELECT result_ref, meeting_id FROM meeting_items WHERE status='pushed' AND result_ref IS NOT NULL AND meeting_id IS NOT NULL"
            ):
                saved_by_task.setdefault(str(r[0]), set()).add(str(r[1]))
        if H._has_table(c, "meeting_task_links"):
            for r in c.execute(
                "SELECT task_id, meeting_id FROM meeting_task_links WHERE kind='sent' AND task_id IS NOT NULL AND meeting_id IS NOT NULL"
            ):
                saved_by_task.setdefault(str(r[0]), set()).add(str(r[1]))
        if H._has_table(c, "meeting_deliveries"):
            for r in c.execute(
                "SELECT task_id, meeting_id FROM meeting_deliveries WHERE task_id IS NOT NULL AND meeting_id IS NOT NULL"
            ):
                saved_by_task.setdefault(str(r[0]), set()).add(str(r[1]))
        calls_by_task: dict[str, list[tuple[Any, Any]]] = {}
        if H._has_table(c, "call_follow_ups") and H._has_table(c, "calls"):
            for r in c.execute(
                "SELECT f.task_id, s.thread_id, s.live_meeting_id FROM call_follow_ups f JOIN calls s ON s.id=f.call_id"
            ):
                if r[0]:
                    calls_by_task.setdefault(str(r[0]), []).append((r[1], r[2]))
        return saved_by_task, calls_by_task

    return read_cache.value(c, ("visibility_meeting_task_index",), _build, shared=True)


def _private_task_meta(c: Any) -> dict[str, dict[str, Any]]:
    """Private tasks' chain columns by id, so partial task rows avoid N+1 lookups: row_clock's rows, shared between
    requests until one changes, which the caller must not mutate."""
    return read_cache.value(
        c, ("visibility_private_task_meta",), lambda: {str(r["id"]): r for r in row_clock.parties(c)}, shared=True
    )


def live_meeting_row(c: Any, mid: str) -> Any:
    return read_cache.one(
        c, "SELECT id, visibility, owner_actor, thread_id, imported_meeting_id FROM live_meetings WHERE id=?", (mid,)
    )


def _saved_meeting_rows(c: Any, ids: set[str]) -> Iterable[Any]:
    """Imported and linked meetings share a snapshot lookup, including missing rows."""
    rows = read_cache.value(c, ("visibility_saved_meetings",), dict, shared=True)
    wanted = sorted(ids - rows.keys())
    for part in H.chunks(wanted):
        found = {
            row["id"]: row
            for row in c.execute(
                f"SELECT id, review_state, owner, metadata FROM meetings WHERE id IN ({','.join('?' * len(part))})",
                part,
            )
        }
        rows.update((mid, found.get(mid)) for mid in part)
    return (rows[mid] for mid in ids if rows[mid] is not None)


def _task_meeting_contained(c: Any, v: Viewer, task_id: str, live_meeting_id: Any = None) -> bool:
    """Blocker 9: private meeting provenance stays strictly within the source meeting's audience even for chain reads."""
    if not task_id:
        return True
    imported = None
    if live_meeting_id and H._has_table(c, "live_meetings"):
        lm = live_meeting_row(c, live_meeting_id)
        if lm:
            if normalize_meeting_visibility(lm["visibility"]) != "company" and not live_meeting_readable(
                c, v.actor, lm
            ):
                return False
            imported = lm["imported_meeting_id"]

    saved_by_task, calls_by_task = _meeting_task_index(c)
    saved_ids = saved_by_task.get(task_id, set())
    if imported:
        saved_ids = saved_ids | {imported}
    if saved_ids and H._has_table(c, "meetings"):
        for rec in _saved_meeting_rows(c, saved_ids):
            if _meeting_record_is_private(rec["metadata"]):
                is_filer = bool(v.email and str(rec["owner"] or "").strip().lower() == v.email)
                if not (is_filer or saved_meeting_readable(dict(rec), v.who)):
                    return False

    call_links = calls_by_task.get(task_id)
    if call_links:
        from .. import threads

        for call_tid, call_lmid in call_links:
            if call_tid:
                crow = threads.thread_row(c, call_tid)
                croot = threads.root_of(c, crow) if crow else None
                if croot:
                    no_chain_who = _strip_direct_human(v.who)
                    if threads.denial(c, Viewer(v.auth, no_chain_who), croot) is not None:
                        return False
            elif call_lmid and H._has_table(c, "live_meetings"):
                lm = live_meeting_row(c, call_lmid)
                if lm and normalize_meeting_visibility(lm["visibility"]) != "company":
                    if not live_meeting_readable(c, v.actor, lm):
                        return False
    return True


# More ids than this cost more as statement text than reading them once in the statement.
_ID_LIST_MAX = 500


def _blocked_live_meetings_sql(c: Any, v: Viewer) -> str:
    """The live meetings whose tasks stay out of `v`'s chain reads, as a SELECT of their ids ("" with no such table)."""
    if not H._has_table(c, "live_meetings"):
        return ""
    imported = ""
    if H._has_table(c, "meetings"):
        imported = (
            " OR (lm_c.imported_meeting_id IS NOT NULL AND EXISTS ("
            f"SELECT 1 FROM meetings m WHERE m.id=lm_c.imported_meeting_id AND {_saved_meeting_blocked_sql(v)}))"
        )
    return (
        "SELECT lm_c.id FROM live_meetings lm_c WHERE "
        "(lower(coalesce(lm_c.visibility,'private')) NOT IN ('company','team') "
        f"AND NOT ({live_meeting_sql(_q(v.actor), table='lm_c')})){imported}"
    )


# Over `meetings m`: a private saved meeting.
_SAVED_PRIVATE_SQL = (
    "(coalesce(json_extract(m.metadata,'$.private'),0)<>0 "
    "OR lower(coalesce(json_extract(m.metadata,'$.audience'),'')) IN ('participants','private'))"
)


def _saved_meeting_blocked_sql(v: Viewer) -> str:
    """Over `meetings m`: a private saved meeting `v` is not in the audience of."""
    return f"{_SAVED_PRIVATE_SQL} AND NOT ({_saved_meeting_match_sql(v, table='m', allow_owner_bypass=False)})"


def _linked_private_meetings(c: Any) -> tuple[tuple[str, str, dict[str, Any], tuple[str, ...]], ...]:
    """The private saved meetings that made tasks, read once a snapshot for every viewer, as (id, lowercased owner,
    what `_saved_meeting_match_sql` reads of the metadata, task ids). SQLite reads the metadata, so its rules for
    letter case, spaces and odd JSON are the same as the predicate's. Metadata that is not JSON names no one."""

    def emails(path: str, value: str = "value") -> str:
        field = f"json_extract(m.metadata,'{path}')"
        return f"SELECT lower(trim({value})) AS email FROM json_each(CASE WHEN json_valid({field}) THEN {field} END)"

    named = emails("$.audience_emails")
    person = "CASE WHEN type='object' THEN json_extract(value,'$.email') ELSE value END"
    listed = f"{named} UNION ALL {emails('$.calendar.attendees')} UNION ALL {emails('$.participants', person)}"
    only = "lower(coalesce(json_extract(m.metadata,'$.audience'),''))='participants'"

    def _build() -> tuple[tuple[str, str, dict[str, Any], tuple[str, ...]], ...]:
        tasks: dict[str, list[str]] = {}
        for task, meetings in _meeting_task_index(c)[0].items():
            for meeting in meetings:
                tasks.setdefault(meeting, []).append(task)
        if not tasks or not H._has_table(c, "meetings"):
            return ()
        # No kind at all is NULL in the predicate, which then blocks no one listed: it counts as a meeting. The emails
        # come as bytes: half an emoji in a name is no valid text to sqlite3.
        rows = c.execute(
            f"SELECT m.id, m.owner, coalesce(json_extract(m.metadata,'$.kind')='meeting',1), {only}, "
            f"CAST(CASE WHEN {only} THEN (SELECT json_group_array(email) FROM ({named})) "
            f"ELSE (SELECT json_group_array(email) FROM ({listed})) END AS BLOB) "
            "FROM (SELECT id, lower(owner) AS owner, CASE WHEN json_valid(metadata) THEN metadata END AS metadata "
            "FROM meetings WHERE id IN (SELECT value FROM json_each(?))) m "
            f"WHERE m.metadata IS NULL OR {_SAVED_PRIVATE_SQL}",
            (json.dumps(sorted(tasks)),),
        )
        return tuple(
            (r[0], r[1], {"meeting": r[2], "participants": r[3], "emails": set(json.loads(r[4]))}, tuple(tasks[r[0]]))
            for r in rows
        )

    return read_cache.value(c, ("visibility_linked_private_meetings",), _build, shared=True)


def _saved_meeting_matches_viewer(owner: str, meta: Mapping[str, Any], v: Viewer) -> bool:
    """`_saved_meeting_match_sql(v, allow_owner_bypass=False)` for one of `_linked_private_meetings`, none of which is
    a company meeting."""
    email = guest_email(v.actor) if v.is_guest else "" if v.is_bot else v.email
    if not email:
        return False
    listed = email in meta["emails"] or f"guest:{email}" in meta["emails"]
    if v.is_guest:
        return bool(listed and meta["meeting"])
    return owner == email or bool(listed and (meta["meeting"] or meta["participants"]))


def _blocked_linked_tasks_sql(c: Any, v: Viewer) -> str:
    """The tasks a saved meeting or a call made that stay out of `v`'s chain reads, as a SELECT of their ids ("" when
    nothing links one). It reads the link tables alone: a deleted task's remaining links still name it."""
    selects: list[str] = []
    links = [
        f"SELECT {task} AS task_id, meeting_id FROM {table} WHERE {task} IS NOT NULL{only}"
        for table, task, only in (
            ("meeting_items", "result_ref", " AND status='pushed'"),
            ("meeting_task_links", "task_id", " AND kind='sent'"),
            ("meeting_deliveries", "task_id", ""),
        )
        if H._has_table(c, table)
    ]
    if links and H._has_table(c, "meetings"):
        linked = " UNION ".join(links)
        # A meeting makes several tasks: its audience is worked out once, and never for a meeting that made none.
        selects.append(
            f"SELECT task_id FROM ({linked}) WHERE meeting_id IN (SELECT m.id FROM meetings m "
            f"WHERE m.id IN (SELECT meeting_id FROM ({linked})) AND {_saved_meeting_blocked_sql(v)})"
        )
    if calls := _blocked_call_tasks_sql(c, v):
        selects.append(calls)
    return " UNION ".join(selects)


def _blocked_call_tasks_sql(c: Any, v: Viewer) -> str:
    """The part of `_blocked_linked_tasks_sql` a call's follow-ups make ("" when no call has one)."""
    if (
        H._has_table(c, "call_follow_ups")
        and H._has_table(c, "calls")
        and read_cache.one(c, "SELECT 1 FROM call_follow_ups LIMIT 1")
    ):
        from .. import threads

        # What this person may read of every teammate goes into it, so it is built only once a call has a follow-up.
        direct_thread_sql = threads.readable_sql(c, Viewer(v.auth, _strip_direct_human(v.who)), alias="cf_r")
        return (
            "SELECT cf_c.task_id FROM call_follow_ups cf_c JOIN calls cl_c ON cl_c.id=cf_c.call_id "
            "LEFT JOIN conversations cf_r ON cf_r.id=cl_c.thread_id "
            "LEFT JOIN live_meetings lm_cf ON lm_cf.id=cl_c.live_meeting_id "
            f"WHERE cf_c.task_id IS NOT NULL AND ((cf_r.id IS NOT NULL AND NOT ({direct_thread_sql})) "
            "OR (cf_r.id IS NULL AND lm_cf.id IS NOT NULL "
            "AND lower(coalesce(lm_cf.visibility,'private')) NOT IN ('company','team') "
            f"AND NOT ({live_meeting_sql(_q(v.actor), table='lm_cf')})))"
        )
    return ""


def _task_meeting_contained_sql(c: Any, v: Viewer, alias: str = "") -> str:
    """SQL twin of `_task_meeting_contained` (Blocker 9). What it blocks is a handful of ids that do not depend on the
    task read, so they are worked out once a snapshot instead of for every task: "1" when there are none.

    It reads only the row's `id`: `live_meeting_id` is in no covering index, and one mention of it made each task list
    read every row whole."""

    def build() -> tuple[str, str]:
        def ids(select: str) -> set[str]:
            return {str(r[0]) for r in c.execute(select)} if select else set()

        def listed(found: set[str], select: Callable[[Any, Viewer], str]) -> str:
            return (_qlist(sorted(found)) if len(found) <= _ID_LIST_MAX else f"({select(c, v)})") if found else ""

        tasks = ids(_blocked_call_tasks_sql(c, v))
        for _, owner, meta, made in _linked_private_meetings(c):
            if not _saved_meeting_matches_viewer(owner, meta, v):
                tasks.update(made)
        live = ids(_blocked_live_meetings_sql(c, v))
        return listed(live, _blocked_live_meetings_sql), listed(tasks, _blocked_linked_tasks_sql)

    meetings, linked = read_cache.value(
        c,
        # The owner and Admins too: another request's access change replaces them on this same Auth (sync_access).
        # A principal compares as its actor alone, so its role and email are named beside it.
        (
            "task_meeting_blocked",
            v.auth,
            getattr(v.auth, "owner_email", ""),
            frozenset(getattr(v.auth, "bot_admins", ())),
            v.who,
            v.role,
            v.email,
        ),
        build,
        shared=True,
    )
    # Qualified: the subqueries below have an `id` of their own.
    task = f"{alias or 'tasks'}.id"
    clauses: list[str] = []
    if linked:
        clauses.append(f"{task} NOT IN {linked}")
    if meetings:
        # From the stored task, else its copy in the trash: a deleted task is judged too (task_reads._could_read,
        # task_delete.READABLE), and its meeting must still keep it out.
        trashed = (
            "(SELECT coalesce(json_extract(tt_c.rows,'$.rows.tasks[0].live_meeting_id'),"
            "json_extract(tt_c.rows,'$.tasks[0].live_meeting_id')) "
            f"FROM task_trash tt_c WHERE tt_c.task_id={task}),"
            if H._has_table(c, "task_trash")
            else ""
        )
        clauses.append(
            f"coalesce((SELECT t_c.live_meeting_id FROM tasks t_c WHERE t_c.id={task}),{trashed}'') NOT IN {meetings}"
        )
    return "(" + " AND ".join(clauses) + ")" if clauses else "1"


def task_chain_readable(c: Any, viewer_or_principal: Any, row: Mapping[str, Any] | None, *, auth: Any = None) -> bool:
    """Whether `viewer_or_principal` reads private task `row` via No-Privacy-Sanctuary chain/Owner/Admin authority.

    Enforces:
    - Guard S4: requires a direct human credential (`direct_human=True`).
    - Guard S2: Owner & Admins (`direct_human=True`) read untainted Tico-native private tasks (subject to meeting containment).
    - Guard S11 + Blocker 8: departed-owner (`hidden=1`) tasks are Owner/Admin-only — a former manager NEVER reads
      them via an active co-party/requester/assignee.
    - Blocker 9: private meeting provenance stays strictly within the source meeting's audience.
    """
    if not row or not is_direct_human(viewer_or_principal):
        return False
    v = viewer_for(c, auth, viewer_or_principal)
    if not v.direct_human or not v.in_good_standing():
        return False
    tid = row.get("id")
    # Should-fix 5: partial task projections may omit owner_id/requester_id/assignee_id/live_meeting_id;
    # resolve via snapshot-cached private task projection to avoid per-row N+1 queries.
    if tid and any(k not in row for k in ("owner_id", "requester_id", "assignee_id", "live_meeting_id")):
        full = _private_task_meta(c).get(str(tid))
        if full:
            row = {**row, **full}
    if not v.chain_all:
        # Guard S11 + Blocker 8: if the task's owner is a departed human (`hidden=1`), former managers CANNOT read it
        # even when an active subordinate is a co-party (requester/assignee).
        owner = row.get("owner_id")
        if owner and owner in _departed_humans(c):
            return False
        sub = v.org_subtree
        if not sub:
            return False
        assignee = row.get("assignee_id")
        # Only human assignees (never bot assignees) confer org-chain access to a private task.
        parties = (owner, row.get("requester_id"), assignee if H.is_human(assignee) else None)
        if not any(p in sub for p in parties if p):
            return False
    return _task_meeting_contained(c, v, str(row.get("id") or ""), row.get("live_meeting_id"))


def task_chain_only(c: Any, auth: Any, who: Any, row: Mapping[str, Any] | None) -> bool:
    """Whether `who` reads private task `row` SOLELY via org-chain / Owner / Admin authority (Guard S3)."""
    if not row or not is_direct_human(who) or not H.task_private(c, row):
        return False
    from .. import task_privacy

    no_chain = _strip_direct_human(who)
    if task_privacy.task_readable(c, no_chain, row):
        return False
    return task_chain_readable(c, who, row, auth=auth)


def task_chain_sql(c: Any, v: Viewer, alias: str = "") -> str:
    """SQL boolean over a `tasks` row: readable via No-Privacy-Sanctuary chain/Owner/Admin authority."""
    if not (v.direct_human and v.in_good_standing()):
        return "0"
    if v.chain_all:
        return _task_meeting_contained_sql(c, v, alias=alias)
    sub = v.org_subtree
    if not sub:
        return "0"
    contained = _task_meeting_contained_sql(c, v, alias=alias)
    x = (alias + ".") if alias else ""
    qsub = _qlist(sorted(sub))
    departed = _departed_humans(c)
    not_departed_owner = f"COALESCE({x}owner_id,'') NOT IN {_qlist(sorted(departed))}" if departed else "1"
    human_sub = sorted(a for a in sub if H.is_human(a))
    assignee_cond = f"({x}assignee_id IN {_qlist(human_sub)})" if human_sub else "0"
    return f"({contained} AND {not_departed_owner} AND ({x}owner_id IN {qsub} OR {x}requester_id IN {qsub} OR {assignee_cond}))"


# ----------------------------------------------------------------------------- Threads (No Privacy Sanctuary + S1 + S4 + S11)
def thread_chain_readable(c: Any, v: Viewer, root: Mapping[str, Any] | None) -> bool:
    """Whether `v` reads private Tico-native thread `root` via No-Privacy-Sanctuary chain/Owner/Admin authority.

    Enforces:
    - Guard S1: `personal_tainted=1` permanently blocks ALL chain/Owner/Admin reads.
    - Guard S4: requires `direct_human=True` live browser session.
    - Guard S2: Owner & Admins (`direct_human=True`) read untainted private threads & Assistant chats.
    - Guard S11 + Blocker 8: departed-owner (`hidden=1`) threads are Owner/Admin-only — former managers NEVER
      read them via active co-participants/co-members.
    """
    if not root or not (v.direct_human and v.in_good_standing()):
        return False
    audience = str(root.get("audience") or "participants")
    if audience not in _PRIVATE_THREAD_AUDIENCES:
        return False
    if root.get("personal_tainted"):
        return False
    if root.get("room_key") == _STRATEGY_ROOM:
        return False
    if v.chain_all:
        return True
    owner = root.get("owner_id")
    if owner and owner in _departed_humans(c):
        return False
    sub = v.org_subtree
    if not sub:
        return False
    if owner in sub:
        return True
    participants = root.get("participants")
    if isinstance(participants, str):
        participants = H._json(participants, []) or []
    if any(p in sub for p in (participants or ())):
        return True
    members = read_cache.value(
        c,
        ("visibility_thread_members", root["id"]),
        lambda: frozenset(r[0] for r in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root["id"],))),
        shared=True,
    )
    return not sub.isdisjoint(members)


def thread_chain_sql(
    c: Any,
    v: Viewer,
    root_alias: str = "r",
    inner: Callable[[str], str] | None = None,
) -> str:
    """SQL twin of `thread_chain_readable` over root conversation alias `root_alias`."""
    if not (v.direct_human and v.in_good_standing()):
        return "0"
    t = inner or (lambda name: name)
    r = root_alias
    untainted = f"COALESCE({r}.personal_tainted,0)=0 AND COALESCE({r}.room_key,'')<>'{_STRATEGY_ROOM}'"
    if v.chain_all:
        return f"({untainted})"
    sub = v.org_subtree
    if not sub:
        return "0"
    qsub = _qlist(sorted(sub))
    departed = _departed_humans(c)
    not_departed_owner = f"COALESCE({r}.owner_id,'') NOT IN {_qlist(sorted(departed))}" if departed else "1"
    parts = f"json_each(CASE WHEN json_valid({r}.participants) THEN {r}.participants END)"
    return (
        f"({untainted} AND {not_departed_owner} AND ({r}.owner_id IN {qsub} "
        f"OR EXISTS (SELECT 1 FROM {parts} WHERE value IN {qsub}) "
        f"OR EXISTS (SELECT 1 FROM {t('thread_members')} tm_c WHERE tm_c.thread_id={r}.id AND tm_c.actor IN {qsub})))"
    )


# ----------------------------------------------------------------------------- Meetings (`company` vs `private` + `guest:<email>`)
def normalize_meeting_visibility(value: Any) -> str:
    """Normalize meeting visibility onto the unified 2-value model: `'company'` or `'private'`."""
    return "company" if str(value or "").strip().lower() in MEETING_COMPANY_VALUES else "private"


def meeting_visibility(meta_or_value: Any) -> str:
    """Unified `'company'` or `'private'` for a live meeting visibility string or saved meeting metadata dict."""
    if isinstance(meta_or_value, Mapping):
        if meta_or_value.get("private"):
            return "private"
        aud = str(meta_or_value.get("audience") or "").strip().lower()
        if aud in ("participants", "private"):
            return "private"
        return "company"
    return normalize_meeting_visibility(meta_or_value)


def _strip_guest(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text[len("guest:") :].strip() if text.startswith("guest:") else text


def live_meeting_readable(c: Any, actor: str, meeting: Mapping[str, Any] | None) -> bool:
    """Unified readability for a `live_meetings` row (`company`/`team` vs `private`, `guest:<email>` scoped here only)."""
    if not meeting or not actor:
        return False
    thread = meeting["thread_id"]
    # Call notes supply just the meeting and thread ids. Other rows carry their own visibility and owner.
    policy = (thread,) if thread or not H.is_human(actor) else (thread, meeting["visibility"], meeting["owner_actor"])
    return read_cache.value(
        c,
        ("live_meeting_readable", actor, meeting["id"], policy),
        lambda: _live_meeting_readable(c, actor, meeting),
        shared=True,
    )


def _live_meeting_readable(c: Any, actor: str, meeting: Mapping[str, Any]) -> bool:
    thread = meeting["thread_id"]
    if thread:
        # Thread-backed calls follow their thread; external `guest:<email>` principals never cross into threads.
        if is_guest_actor(actor):
            return False
        from ..channel_hooks import calls

        if H.is_human(actor):
            return bool(calls().call_readable(c, actor, thread))
        if H.is_bot(actor):
            attached = c.execute(
                "SELECT joined_by FROM live_meeting_bots WHERE meeting_id=? AND bot=?",
                (meeting["id"], H.actor_id(actor)),
            ).fetchone()
            return bool(attached) and bool(calls().attachment_standing(c, attached[0], thread, H.actor_id(actor)))
        return False
    if is_guest_actor(actor):
        # External guests only read meetings they were explicitly granted in `live_meeting_access`, never company-wide.
        addr = guest_email(actor)
        return bool(
            addr
            and c.execute(
                "SELECT 1 FROM live_meeting_access WHERE meeting_id=? AND lower(actor)=?",
                (meeting["id"], "guest:" + addr),
            ).fetchone()
        )
    if H.is_human(actor):
        if normalize_meeting_visibility(meeting["visibility"]) == "company" or actor == meeting["owner_actor"]:
            return True
        if c.execute(
            "SELECT 1 FROM live_meeting_access WHERE meeting_id=? AND actor=?",
            (meeting["id"], actor),
        ).fetchone():
            return True
        human = H.human(c, H.actor_id(actor)) or {}
        email = str(human.get("email") or "").strip().lower()
        return bool(
            email
            and c.execute(
                "SELECT 1 FROM live_meeting_access WHERE meeting_id=? AND lower(actor)=?",
                (meeting["id"], "guest:" + email),
            ).fetchone()
        )
    if H.is_bot(actor):
        return bool(
            c.execute(
                "SELECT 1 FROM live_meeting_bots WHERE meeting_id=? AND bot=?",
                (meeting["id"], H.actor_id(actor)),
            ).fetchone()
        )
    return False


def live_meeting_sql(actor_sql: str, table: str = "m") -> str:
    """SQL predicate for non-thread live meeting readability (`company`/`team` vs `private`, `guest:<email>`)."""
    return (
        f"{table}.discarded_at IS NULL AND {table}.thread_id IS NULL AND ("
        f"({actor_sql} LIKE 'human:%' AND ("
        f"{table}.visibility IN ('company','team') OR {table}.owner_actor={actor_sql} "
        f"OR EXISTS (SELECT 1 FROM live_meeting_access a WHERE a.meeting_id={table}.id AND a.actor={actor_sql})"
        f")) OR "
        f"({actor_sql} LIKE 'guest:%' AND "
        f"EXISTS (SELECT 1 FROM live_meeting_access a WHERE a.meeting_id={table}.id AND lower(a.actor)=lower({actor_sql}))"
        f"))"
    )


def saved_meeting_readable(record: Mapping[str, Any], who: Any) -> bool:
    """Unified readability for a saved `meetings` record (`company` vs `private`, `guest:<email>` scoped here only)."""
    meta = record.get("metadata") or {}
    if isinstance(meta, str):
        meta = json.loads(meta)
    if record.get("review_state", "live") != "live":
        return False
    if meta.get("kind") != "meeting":
        return False
    actor = str(getattr(who, "actor", "") or "")
    guest = is_guest_actor(actor) or getattr(who, "role", "") == "guest"
    email = (guest_email(actor) if guest else str(getattr(who, "email", "") or "")).strip().lower()
    if not email:
        return False
    aud = str(meta.get("audience") or "").strip().lower()
    if aud == "participants":
        return email in {_strip_guest(a) for a in meta.get("audience_emails") or []}
    if not guest and meeting_visibility(meta) == "company":
        return True
    # Private meeting (or external guest): explicit email match in audience_emails, calendar attendees, or participants.
    listed = [
        *(meta.get("audience_emails") or []),
        *((meta.get("calendar") or {}).get("attendees") or []),
        *(
            (p.get("email", "") if isinstance(p, dict) else p)
            for p in meta.get("participants") or []
            if isinstance(p, (dict, str))
        ),
    ]
    return any(_strip_guest(a) == email for a in listed if a)


def _saved_meeting_match_sql(v: Viewer, *, table: str = "", allow_owner_bypass: bool = True) -> str:
    """SQL predicate matching `saved_meeting_readable` (+ filer/owner rule) over `meetings` alias `table` (Blocker 11)."""
    x = (table + ".") if table else ""
    meta = f"{x}metadata"
    audience = f"lower(coalesce(json_extract({meta},'$.audience'),''))='participants'"

    def _listed_sql(email_q: str, guest_q: str) -> tuple[str, str]:
        named = (
            f"EXISTS (SELECT 1 FROM json_each(json_extract({meta},'$.audience_emails')) "
            f"WHERE lower(trim(value)) IN ({email_q},{guest_q}))"
        )
        listed = (
            f"({named} "
            f"OR EXISTS (SELECT 1 FROM json_each(json_extract({meta},'$.calendar.attendees')) "
            f"WHERE lower(trim(value)) IN ({email_q},{guest_q})) "
            f"OR EXISTS (SELECT 1 FROM json_each(json_extract({meta},'$.participants')) "
            f"WHERE lower(trim(CASE WHEN type='object' THEN json_extract(value,'$.email') ELSE value END)) "
            f"IN ({email_q},{guest_q})))"
        )
        return named, listed

    if v.is_guest:
        email_str = guest_email(v.actor)
        if not email_str:
            return "0"
        named, listed = _listed_sql(_q(email_str), _q("guest:" + email_str))
        return f"(json_extract({meta},'$.kind')='meeting' AND CASE WHEN {audience} THEN {named} ELSE {listed} END)"
    if v.is_bot or not v.email:
        return f"(NOT ({audience}))" if (v.is_owner and allow_owner_bypass) else "0"
    email_q = _q(v.email)
    named, listed = _listed_sql(email_q, _q("guest:" + v.email))
    if v.is_owner and allow_owner_bypass:
        shared = "1"
    else:
        is_company = (
            f"(coalesce(json_extract({meta},'$.private'),0)=0 "
            f"AND lower(coalesce(json_extract({meta},'$.audience'),'')) IN ('company','team',''))"
        )
        shared = f"(json_extract({meta},'$.kind')='meeting' AND ({is_company} OR {listed}))"
    return f"(lower({x}owner)={email_q} OR CASE WHEN {audience} THEN {named} ELSE {shared} END)"


def meeting_sql(v: Viewer, *, inner: Callable[[str], str] | None = None) -> str:
    """SQL predicate over a `meetings` row (matching `media.authorized` + `saved_meeting_readable`)."""
    t = inner or (lambda name: name)
    base = _saved_meeting_match_sql(v, table="", allow_owner_bypass=True)
    return (
        f"({base}) AND review_state='live' "
        f"AND id NOT IN (SELECT meeting_id FROM {t('media_control')} WHERE deleted_at IS NOT NULL)"
    )
