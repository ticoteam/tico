"""SQL-first readability helpers, Guard S1 sticky taint, Guard S3 chain-read audit & UI chip, and Meetings visibility."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from typing import Any

from .. import read_cache
from ..store import H
from .viewer import Viewer, guest_email, is_direct_human, is_guest_actor, viewer_for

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
    # Voice session pinned to a person in their own Assistant room.
    person = rooms.pinned_person(c, attempt_id)
    if person:
        found = c.execute(
            "SELECT id FROM conversations WHERE scope=? AND room_key=? AND owner_id=? AND closed_at IS NULL LIMIT 1",
            (rooms.PERSONAL, rooms.ASSISTANT_ROOM, person),
        ).fetchone()
        if found:
            return str(found["id"])
    return None


def taint_conversation(
    c: Any,
    root_id: str,
    *,
    actor: str = "",
    source: str = "",
    detail: Mapping[str, Any] | None = None,
) -> bool:
    """Permanently mark an Assistant root conversation (and any sub-threads) as `personal_tainted=1` (Guard S1).

    Sticky: never cleared back to 0. Returns True when this call transitioned 0 -> 1.
    """
    if not root_id:
        return False
    try:
        cur = c.execute(
            "UPDATE conversations SET personal_tainted = 1 WHERE id = ? AND COALESCE(personal_tainted, 0) = 0",
            (root_id,),
        )
    except sqlite3.OperationalError:
        return False
    c.execute(
        "UPDATE conversations SET personal_tainted = 1 WHERE root_id = ? AND COALESCE(personal_tainted, 0) = 0",
        (root_id,),
    )
    changed = cur.rowcount > 0
    if changed:
        payload = {"source": source, **(dict(detail) if detail else {})}
        H.event(c, actor or H.TICO_ACTOR, "conversation.personal_tainted", root_id, payload)
        try:
            from .. import audit_log

            audit_log.write(
                c,
                actor or H.TICO_ACTOR,
                f"thread:{root_id}:personal_tainted",
                {"personal_tainted": False},
                {"personal_tainted": True, "source": source},
                "personal_integration",
            )
        except sqlite3.OperationalError:
            pass
    return changed


def taint_assistant_turn(
    store_or_conn: Any,
    who: Any,
    *,
    source: str,
    detail: Mapping[str, Any] | None = None,
) -> str | None:
    """If `who` is an Assistant turn, permanently taint its Assistant conversation (Guard S1).

    Accepts either a `Store` (opens a short write transaction when needed) or a sqlite connection.
    Returns the tainted root conversation id, or None if `who` is not an Assistant turn.
    """
    attempt_id = str(getattr(who, "attempt_id", "") or "")
    if not attempt_id:
        return None
    if hasattr(store_or_conn, "read") and hasattr(store_or_conn, "transaction"):
        with store_or_conn.read() as rc:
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
        with store_or_conn.transaction() as wc:
            taint_conversation(wc, root_id, actor=str(getattr(who, "actor", "") or ""), source=source, detail=detail)
        return root_id
    c = store_or_conn
    if not is_assistant_turn(c, who):
        return None
    root_id = assistant_root_for_attempt(c, attempt_id)
    if not root_id:
        return None
    taint_conversation(c, root_id, actor=str(getattr(who, "actor", "") or ""), source=source, detail=detail)
    return root_id


def mailbox_is_personal(c: Any, address: str) -> bool:
    """Whether `address` is a `kind='personal'` mailbox (Guard S1 trigger)."""
    addr = str(address or "").strip().lower()
    if not addr:
        return False
    try:
        row = c.execute("SELECT kind FROM mailboxes WHERE lower(address)=? LIMIT 1", (addr,)).fetchone()
    except sqlite3.OperationalError:
        return False
    return bool(row and row["kind"] == "personal")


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


def record_chain_read(
    store: Any,
    c: Any,
    v: Viewer,
    obj: str,
    *,
    target_owner: str | None = None,
) -> bool:
    """Write a durable audit_log row + event when a human reads a private Tico item solely via chain/Owner/Admin (Guard S3).

    Deduplicated per `(actor, obj)` within a read snapshot so opening one thread + timeline records one row per request.
    """
    if not v.direct_human or not obj:
        return False
    cache = read_cache.cache(c)
    seen_key = ("visibility_chain_read_audited", v.actor, obj)
    if cache is not None and seen_key in cache:
        return False

    reason = v.chain_reason()
    after = {"kind": "chain_read", "reason": reason, "target_owner": target_owner or ""}

    def write_on(conn: Any) -> None:
        from .. import audit_log

        try:
            audit_log.write(conn, v.actor, obj, None, after, "org_chain")
        except sqlite3.OperationalError:
            pass
        try:
            H.event(conn, v.actor, "visibility.chain_read", obj, {"reason": reason, "target_owner": target_owner or ""})
        except sqlite3.OperationalError:
            pass

    if getattr(c, "write_transaction", False):
        write_on(c)
    elif store is not None and hasattr(store, "transaction"):
        with store.transaction() as wc:
            write_on(wc)
    else:
        try:
            write_on(c)
        except sqlite3.OperationalError:
            return False

    if cache is not None:
        cache[seen_key] = True
    return True


# ----------------------------------------------------------------------------- Tasks (No Privacy Sanctuary + S4 + S11)
def task_chain_readable(c: Any, viewer_or_principal: Any, row: Mapping[str, Any] | None, *, auth: Any = None) -> bool:
    """Whether `viewer_or_principal` reads private task `row` via No-Privacy-Sanctuary chain/Owner/Admin authority.

    Enforces:
    - Guard S4: requires `direct_human=True` live browser session.
    - Guard S2: Owner & Admins (with `direct_human=True`) read all Tico-native private tasks.
    - Guard S11: non-admin managers only read tasks involving active (`hidden=0`) humans/bots in `org_subtree`;
      departed humans' private tasks stay Owner/Admin-only.
    """
    if not row or not is_direct_human(viewer_or_principal):
        return False
    v = viewer_for(c, auth, viewer_or_principal)
    if not v.direct_human or not v.in_good_standing:
        return False
    if v.chain_all:
        return True
    sub = v.org_subtree
    if not sub:
        return False
    parties = (row.get("owner_id"), row.get("requester_id"), row.get("assignee_id"))
    if any(p in sub for p in parties if p):
        return True
    # Partial rows (e.g. row_clock.PARTIES) omit assignee_id: fall back to DB lookup when needed.
    if "assignee_id" not in row and row.get("id"):
        found = c.execute("SELECT assignee_id FROM tasks WHERE id=?", (row["id"],)).fetchone()
        if found and found[0] in sub:
            return True
    return False


def task_chain_sql(c: Any, v: Viewer, alias: str = "") -> str:
    """SQL boolean over a `tasks` row: readable via No-Privacy-Sanctuary chain/Owner/Admin authority."""
    if not (v.direct_human and v.in_good_standing):
        return "0"
    if v.chain_all:
        return "1"
    sub = v.org_subtree
    if not sub:
        return "0"
    x = (alias + ".") if alias else ""
    qsub = _qlist(sorted(sub))
    return f"({x}owner_id IN {qsub} OR {x}requester_id IN {qsub} OR {x}assignee_id IN {qsub})"


# ----------------------------------------------------------------------------- Threads (No Privacy Sanctuary + S1 + S4 + S11)
def thread_chain_readable(c: Any, v: Viewer, root: Mapping[str, Any] | None) -> bool:
    """Whether `v` reads private Tico-native thread `root` via No-Privacy-Sanctuary chain/Owner/Admin authority.

    Enforces:
    - Guard S1: `personal_tainted=1` permanently blocks ALL chain/Owner/Admin reads.
    - Guard S4: requires `direct_human=True` live browser session.
    - Guard S2: Owner & Admins (`direct_human=True`) read untainted private threads & Assistant chats.
    - Guard S11: managers only match active (`hidden=0`) reports in `org_subtree`; departed humans' private
      threads remain Owner/Admin-only.
    """
    if not root or not (v.direct_human and v.in_good_standing):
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
    sub = v.org_subtree
    if not sub:
        return False
    if root.get("owner_id") in sub:
        return True
    participants = root.get("participants")
    if isinstance(participants, str):
        participants = H._json(participants, []) or []
    if any(p in sub for p in (participants or ())):
        return True
    rows = c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root["id"],)).fetchall()
    return any(r[0] in sub for r in rows)


def thread_chain_sql(
    c: Any,
    v: Viewer,
    root_alias: str = "r",
    inner: Callable[[str], str] | None = None,
) -> str:
    """SQL twin of `thread_chain_readable` over root conversation alias `root_alias`."""
    if not (v.direct_human and v.in_good_standing):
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
    parts = f"json_each(CASE WHEN json_valid({r}.participants) THEN {r}.participants END)"
    return (
        f"({untainted} AND ({r}.owner_id IN {qsub} "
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
        aud = str(meta_or_value.get("audience") or "").strip().lower()
        if aud in ("participants", "private"):
            return "private"
        if aud in MEETING_COMPANY_VALUES:
            return "company"
        return "private" if meta_or_value.get("private") else "company"
    return normalize_meeting_visibility(meta_or_value)


def _strip_guest(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text[len("guest:") :].strip() if text.startswith("guest:") else text


def live_meeting_readable(c: Any, actor: str, meeting: Mapping[str, Any] | None) -> bool:
    """Unified readability for a `live_meetings` row (`company`/`team` vs `private`, `guest:<email>` scoped here only)."""
    if not meeting or not actor:
        return False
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
        *(p.get("email", "") for p in meta.get("participants") or [] if isinstance(p, dict)),
    ]
    return any(_strip_guest(a) == email for a in listed if a)


def meeting_sql(v: Viewer, *, inner: Callable[[str], str] | None = None) -> str:
    """SQL predicate over a `meetings` row (matching `media.authorized` + `saved_meeting_readable`)."""
    t = inner or (lambda name: name)
    audience = "coalesce(json_extract(metadata,'$.audience'),'')='participants'"
    if v.is_guest:
        email_str = guest_email(v.actor)
        if not email_str:
            return "0"
        email = _q(email_str)
        guest_ref = _q("guest:" + email_str)
        match_listed = (
            f"EXISTS (SELECT 1 FROM json_each(json_extract(metadata,'$.audience_emails')) "
            f"WHERE lower(trim(value)) IN ({email},{guest_ref})) "
            f"OR EXISTS (SELECT 1 FROM json_each(json_extract(metadata,'$.calendar.attendees')) "
            f"WHERE lower(trim(value)) IN ({email},{guest_ref})) "
            f"OR EXISTS (SELECT 1 FROM json_each(json_extract(metadata,'$.participants')) "
            f"WHERE lower(trim(json_extract(value,'$.email'))) IN ({email},{guest_ref}))"
        )
        base = f"json_extract(metadata,'$.kind')='meeting' AND ({match_listed})"
    elif v.is_bot or not v.email:
        base = f"NOT ({audience})" if v.is_owner else "0"
    else:
        email = _q(v.email)
        guest_ref = _q("guest:" + v.email)
        named = (
            f"EXISTS (SELECT 1 FROM json_each(json_extract(metadata,'$.audience_emails')) "
            f"WHERE lower(trim(value)) IN ({email},{guest_ref}))"
        )
        if v.is_owner:
            shared = "1"
        else:
            is_company = (
                "(lower(coalesce(json_extract(metadata,'$.audience'),'')) IN ('company','team') "
                "OR (coalesce(json_extract(metadata,'$.audience'),'')='' "
                "AND coalesce(json_extract(metadata,'$.private'),0)=0))"
            )
            shared = (
                f"json_extract(metadata,'$.kind')='meeting' AND ({is_company} "
                f"OR {named} "
                "OR EXISTS (SELECT 1 FROM json_each(json_extract(metadata,'$.calendar.attendees')) "
                f"WHERE lower(trim(value)) IN ({email},{guest_ref})) "
                "OR EXISTS (SELECT 1 FROM json_each(json_extract(metadata,'$.participants')) "
                f"WHERE lower(trim(json_extract(value,'$.email'))) IN ({email},{guest_ref})))"
            )
        base = f"lower(owner)={email} OR (CASE WHEN {audience} THEN {named} ELSE ({shared}) END)"
    return (
        f"({base}) AND review_state='live' "
        f"AND id NOT IN (SELECT meeting_id FROM {t('media_control')} WHERE deleted_at IS NOT NULL)"
    )


# ----------------------------------------------------------------------------- Unified dispatcher
def readable_sql(kind: str, c: Any, v: Any, **kwargs: Any) -> str:
    """Single SQL-first entry point for resource readability (`task`, `thread`, `meeting`, `live_meeting`)."""
    viewer = viewer_for(c, kwargs.pop("auth", None), v)
    if kind == "task":
        if viewer.auth is not None:
            return str(viewer.auth.task_sql(c, viewer.who, **kwargs))
        from ..auth import Auth

        return str(Auth.read_policy(c).task_sql(c, viewer.who, **kwargs))
    if kind == "thread":
        from .. import threads

        return str(threads.readable_sql(c, threads.Viewer(viewer.auth, viewer.who), **kwargs))
    if kind == "meeting":
        return meeting_sql(viewer, inner=kwargs.get("inner"))
    if kind == "live_meeting":
        return live_meeting_sql(_q(viewer.actor), table=kwargs.get("table", "m"))
    raise ValueError(f"Unknown visibility resource kind: {kind!r}")
