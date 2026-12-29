"""Delegate Inbox items to 1+ people or bots and attach an internal Team side chat (`inbox_item_threads`).

Every Inbox item (`item_ref`) per owner can have at most one linked private `members` thread. Passing an item:
- Creates or reuses that private `members` thread with the chosen people/bots (`to`) and `@mentions` them in the
  message so bots wake immediately (and can create tasks themselves if the work is larger) and humans see it in Inbox.
- For Mail items with `share_mail=True` (default), snapshots the Gmail thread as a quoted block in the opening message
  (attachment filenames only, never copied bytes), checked via the caller's mailbox read access outside the write lock.
- With `wait=True` (default), moves the item to the owner's `passed` ("With others") section until a delegate (or owner)
  explicitly hands it back (`POST /api/v2/inbox/pass/return`) OR directly `@mentions` the owner in the Team chat.
  Unrelated chatter between delegates never bounces the item back to Main.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request
from pydantic import Field

from . import api_routing, inbox_marks
from .api_answers import inbox as answers
from .api_contract import api_v2
from .deps import Injected
from .models import Contract
from .store import H, Problem

LINE_MAX = 200
MAX_RECIPIENTS = 20
MAX_TASKS = 10


def _clip(text: object, n: int = LINE_MAX) -> str:
    out = " ".join(str(text or "").split())
    return out if len(out) <= n else out[: n - 1].rstrip() + "…"


def _json_list(raw: object) -> list[str]:
    try:
        parsed = json.loads(str(raw or "[]"))
    except ValueError:
        return []
    return [str(x) for x in parsed if isinstance(x, str) and x] if isinstance(parsed, list) else []


def _mention_token_map(c: Any) -> dict[str, str]:
    """{actor: '@token'} choosing a clean unambiguous mention token recognized by `threads.mentions`."""
    from . import threads

    out: dict[str, str] = {}
    for actor, names in threads.mention_names(c):
        if names:
            out[str(actor)] = f"@{names[0]}"
    return out


def _resolve_targets(c: Any, raw_to: list[str], me: str) -> list[str]:
    targets: list[str] = []
    seen: set[str] = set()
    for raw in raw_to:
        val = str(raw or "").strip()
        if not val:
            continue
        actor = val if val.startswith(("human:", "bot:", "group:")) else H.resolve_actor(c, val)
        if not actor or actor == me or actor in seen:
            continue
        seen.add(actor)
        targets.append(actor)
    if not targets:
        raise Problem("to", "Pick at least one teammate or agent to pass this to", 422)
    return targets


def links_for_owner(c: Any, owner_actor: str) -> dict[str, dict[str, Any]]:
    """{item_ref: row} of all linked Team side chats owned by `owner_actor`."""
    rows = c.execute("SELECT * FROM inbox_item_threads WHERE owner_actor=?", (owner_actor,)).fetchall()
    return {str(r["item_ref"]): dict(r) for r in rows}


def links_signature(c: Any, owner_actor: str) -> tuple[Any, ...]:
    """Compact cache key signature for `owner_actor`'s linked side chats & passed states."""
    rows = c.execute(
        "SELECT item_ref, thread_id, passed_at, handed_back_at, updated_at FROM inbox_item_threads "
        "WHERE owner_actor=? ORDER BY item_ref",
        (owner_actor,),
    ).fetchall()
    return tuple((str(r[0]), str(r[1]), str(r[2] or ""), str(r[3] or ""), str(r[4] or "")) for r in rows)


def _active_passed_and_readable(
    c: Any,
    auth: Any,
    who: Any,
    relevant: dict[str, dict[str, Any]],
) -> tuple[set[str], set[str]]:
    """Resolve open readable side-chat thread IDs and currently-active `passed` item_refs."""
    from . import threads

    if not relevant:
        return set(), set()

    me = str(who.actor)
    v = threads.viewer(auth, who)
    tids = sorted({str(r["thread_id"]) for r in relevant.values() if r.get("thread_id")})
    from . import task_privacy

    task_privacy.prime_rooms(c, tids)
    threads.prime_members(c, v, tids)
    readable_tids: set[str] = set()
    for tid in tids:
        row = threads.thread_row(c, tid)
        if row and not row.get("archived_at") and not row.get("closed_at") and threads.readable(c, v, tid):
            readable_tids.add(tid)
    if not readable_tids:
        return set(), set()

    # Check direct @mentions of `me` after `passed_at` to resurface items to Main without bouncing on delegate chatter.
    passed_by_tid = {
        str(r["thread_id"]): str(r["passed_at"])
        for r in relevant.values()
        if r.get("passed_at") and str(r["thread_id"]) in readable_tids
    }
    mentioned_tids: set[str] = set()
    if passed_by_tid:
        min_passed = min(passed_by_tid.values())
        for r in c.execute(
            "SELECT m.conversation_id, MAX(m.created_at) AS newest_at "
            "FROM message_deliveries d "
            "JOIN messages m ON m.id=d.message_id "
            "WHERE d.recipient=? AND d.reason='mention' AND d.state IN ('pending','delivered','read') "
            "AND m.sender_id<>? AND m.deleted_at IS NULL AND m.superseded_at IS NULL "
            "AND m.created_at>? AND m.conversation_id IN (SELECT value FROM json_each(?)) "
            "GROUP BY m.conversation_id",
            (me, me, min_passed, json.dumps(sorted(passed_by_tid))),
        ):
            tid = str(r["conversation_id"])
            newest_at = str(r["newest_at"] or "")
            if newest_at > passed_by_tid.get(tid, ""):
                mentioned_tids.add(tid)

    active_passed: set[str] = set()
    for ref, row in relevant.items():
        tid = str(row["thread_id"])
        if tid in readable_tids and row.get("passed_at") and tid not in mentioned_tids:
            active_passed.add(ref)
    return readable_tids, active_passed


def active_passed_thread_refs(
    c: Any,
    auth: Any,
    who: Any,
    links: dict[str, dict[str, Any]],
) -> set[str]:
    """Subset of `thread:` refs in `links` currently parked in `passed` (not resurfaced by an `@owner` mention)."""
    thread_links = {ref: row for ref, row in links.items() if ref.startswith("thread:") and row.get("passed_at")}
    if not thread_links:
        return set()
    _readable, active_passed = _active_passed_and_readable(c, auth, who, thread_links)
    return active_passed


def active_passed_task_refs(
    c: Any,
    auth: Any,
    who: Any,
    links: dict[str, dict[str, Any]],
) -> set[str]:
    """Subset of Tasks-lane refs in `links` currently parked in `passed` (open readable side chat, not resurfaced)."""
    task_links = {
        ref: row for ref, row in links.items() if not ref.startswith(("thread:", "mail:")) and row.get("passed_at")
    }
    if not task_links:
        return set()
    _readable, active_passed = _active_passed_and_readable(c, auth, who, task_links)
    return active_passed


def _thread_has_mail_snapshot(c: Any, tid: str) -> bool:
    row = c.execute(
        "SELECT 1 FROM messages WHERE conversation_id=? AND deleted_at IS NULL AND superseded_at IS NULL "
        "AND json_valid(refs) AND json_extract(refs, '$.mail_snapshot') = 1 LIMIT 1",
        (tid,),
    ).fetchone()
    return row is not None


def enrich_owner_links(
    c: Any,
    auth: Any,
    who: Any,
    links: dict[str, dict[str, Any]],
    present_refs: set[str],
    *,
    count_only: bool = False,
) -> tuple[dict[str, dict[str, Any]], set[str], set[str]]:
    """Compute `(side_by_ref, active_passed_refs, folded_thread_ids)` for `who`'s own Inbox items.

    - `side_by_ref`: `{item_ref: InboxSideChat}` for items whose linked thread is open & still readable by `who`.
    - `active_passed_refs`: subset of `present_refs` currently in `passed` ("With others") — cleared when `passed_at`
      is NULL or when someone directly `@mentions` the owner in the linked side chat after `passed_at`.
    - `folded_thread_ids`: linked `thread_id`s whose source `item_ref` is present in `present_refs`, so the standalone
      side-chat thread does not duplicate as a second card in the owner's Inbox.
    """
    if not links:
        return {}, set(), set()

    me = str(who.actor)
    relevant = {ref: row for ref, row in links.items() if ref in present_refs}
    if not relevant:
        return {}, set(), set()

    readable_tids, active_passed = _active_passed_and_readable(c, auth, who, relevant)
    if not readable_tids:
        return {}, set(), set()

    folded_tids = {str(row["thread_id"]) for row in relevant.values() if str(row["thread_id"]) in readable_tids}

    if count_only:
        return {}, active_passed, folded_tids

    # Read marks & unread counts per readable side chat.
    tid_json = json.dumps(sorted(readable_tids))
    read_seqs: dict[str, int] = {
        str(r["thread_id"]): int(r["last_read_seq"] or 0)
        for r in c.execute(
            "SELECT thread_id, last_read_seq FROM thread_followers "
            "WHERE actor=? AND thread_id IN (SELECT value FROM json_each(?))",
            (me, tid_json),
        )
    }
    from . import task_privacy

    unread_counts: dict[str, int] = {}
    last_msgs: dict[str, tuple[str, str]] = {}
    raw_msgs = [
        dict(r)
        for r in c.execute(
            "SELECT id, conversation_id, seq, sender_id, body, restricted, refs, legacy_audience FROM messages "
            "WHERE conversation_id IN (SELECT value FROM json_each(?)) "
            "AND deleted_at IS NULL AND superseded_at IS NULL "
            "ORDER BY seq DESC",
            (tid_json,),
        )
    ]
    for r in task_privacy.readable_messages(c, me, raw_msgs):
        tid = str(r["conversation_id"])
        seq = int(r["seq"] or 0)
        sender = str(r["sender_id"] or "")
        if tid not in last_msgs:
            last_msgs[tid] = (_clip(r["body"]), sender)
        if sender != me and seq > read_seqs.get(tid, 0):
            unread_counts[tid] = unread_counts.get(tid, 0) + 1

    members_by_tid: dict[str, list[str]] = {}
    for r in c.execute(
        "SELECT thread_id, actor FROM thread_members "
        "WHERE thread_id IN (SELECT value FROM json_each(?)) ORDER BY created_at ASC",
        (tid_json,),
    ):
        tid = str(r["thread_id"])
        actor = str(r["actor"])
        if actor != me:
            members_by_tid.setdefault(tid, []).append(actor)

    side_by_ref: dict[str, dict[str, Any]] = {}
    for ref, row in relevant.items():
        tid = str(row["thread_id"])
        if tid not in readable_tids:
            continue
        last_line, last_sender = last_msgs.get(tid, ("", ""))
        tasks = _json_list(row.get("task_ids"))
        info: dict[str, Any] = {
            "thread_id": tid,
            "unread": unread_counts.get(tid, 0),
            "last_line": last_line,
            "members": members_by_tid.get(tid) or _json_list(row.get("passed_to")),
            "passed": ref in active_passed,
        }
        if last_sender:
            info["last_sender"] = last_sender
        if row.get("handed_back_by"):
            info["handed_back_by"] = str(row["handed_back_by"])
        if tasks:
            info["task_ids"] = tasks
        side_by_ref[ref] = info
    return side_by_ref, active_passed, folded_tids


def passed_from_map(c: Any, thread_ids: list[str], viewer_actor: str) -> dict[str, dict[str, Any]]:
    """{thread_id: InboxPassedFrom} for delegates viewing a passed Team side chat in their Inbox."""
    ids = sorted({str(t) for t in thread_ids if t})
    if not ids:
        return {}
    rows = c.execute(
        "SELECT thread_id, owner_actor, passed_at FROM inbox_item_threads "
        "WHERE thread_id IN (SELECT value FROM json_each(?)) AND owner_actor<>?",
        (json.dumps(ids), viewer_actor),
    ).fetchall()
    if not rows:
        return {}
    owners = {str(r["owner_actor"]) for r in rows}
    names = {a: str(H.actor_name(c, a)) for a in owners}
    return {
        str(r["thread_id"]): {
            "owner": str(r["owner_actor"]),
            "owner_name": names.get(str(r["owner_actor"]), str(r["owner_actor"])),
            "waiting": bool(r["passed_at"]),
        }
        for r in rows
    }


class InboxPassBody(Contract):
    item_ref: str = Field(min_length=3, max_length=300)
    to: list[str] = Field(min_length=1, max_length=MAX_RECIPIENTS)
    note: str = Field(default="", max_length=4000)
    wait: bool = True
    share_mail: bool = True
    title: str = Field(default="", max_length=200)
    task_ids: list[str] = Field(default_factory=list, max_length=MAX_TASKS)


class InboxReturnBody(Contract):
    thread_id: str = Field(min_length=1, max_length=200)
    note: str = Field(default="", max_length=2000)


router = api_routing.router()


@router.post(
    "/api/v2/inbox/pass",
    **api_v2(
        "Inbox",
        "passInboxItem",
        "Pass an Inbox item to one or more teammates or agents via a linked private Team side chat. "
        "With `wait=true` (default), moves the item to With others until someone hands it back or @mentions you. "
        "For Mail with `share_mail=true` (default), snapshots the email thread as a quote in the opening message",
        answers.InboxPassResult,
    ),
)
def pass_inbox_item(request: Request, body: InboxPassBody, deps: Injected) -> dict[str, Any]:
    from . import channel_hooks, inbox, threads

    store: Any = deps.store
    auth: Any = deps.auth
    who = request.state.identity
    me = inbox_marks.person(who)
    ref = body.item_ref.strip()

    # Optional mail snapshot is fetched from Gmail outside the write lock (after checking mailbox read access).
    mail_snapshot: tuple[str, str, str, bool, int] | None = None
    mail_tid_for_audit = ""
    if ref.startswith("mail:") and body.share_mail:
        mailbox_id, _, mail_tid = ref[5:].partition(":")
        if mailbox_id and mail_tid:
            with store.read() as c:
                # Skip Gmail fetch if an open linked side chat already has a mail snapshot attached.
                existing_link = c.execute(
                    "SELECT thread_id FROM inbox_item_threads WHERE owner_actor=? AND item_ref=?",
                    (me, ref),
                ).fetchone()
                already_snapped = False
                if existing_link:
                    cand_tid = str(existing_link["thread_id"])
                    v_read = threads.viewer(auth, who)
                    trow = threads.thread_row(c, cand_tid)
                    if (
                        trow
                        and not trow.get("archived_at")
                        and not trow.get("closed_at")
                        and threads.readable(c, v_read, cand_tid)
                        and _thread_has_mail_snapshot(c, cand_tid)
                    ):
                        already_snapped = True
                if not already_snapped:
                    modes = inbox.sources_of(c, me)
                    if channel_hooks.mail().inbox_mail_owns(c, who, mailbox_id, modes=modes):
                        mail_snapshot = channel_hooks.mail().inbox_mail_snapshot(
                            c, who, mailbox_id, mail_tid, modes=modes
                        )
                        mail_tid_for_audit = mail_tid
    if mail_snapshot is not None:
        _sub, _snap, snap_addr, snap_personal, snap_count = mail_snapshot
        with store.transaction() as c:
            H.event(
                c,
                who.actor,
                "mail.read",
                mail_tid_for_audit,
                {"mailbox": snap_addr, "kind": "thread", "messages": snap_count},
            )
            if snap_personal:
                from . import visibility

                visibility.taint_assistant_turn(c, who, source="personal_mail")

    def run(c: Any) -> dict[str, Any]:
        # Verify the caller still owns/can read this Inbox item.
        lane, _version = inbox_marks.lane_of(c, auth, who, ref)
        targets = _resolve_targets(c, body.to, me)
        v = threads.viewer(auth, who)
        now = H.now()

        existing = c.execute(
            "SELECT * FROM inbox_item_threads WHERE owner_actor=? AND item_ref=?",
            (me, ref),
        ).fetchone()
        reuse_tid: str | None = None
        if existing:
            cand_tid = str(existing["thread_id"])
            row = threads.thread_row(c, cand_tid)
            if row and not row.get("archived_at") and not row.get("closed_at") and threads.readable(c, v, cand_tid):
                reuse_tid = cand_tid

        tokens = _mention_token_map(c)
        mentions_line = " ".join(tokens[a] for a in targets if a in tokens)
        note_text = body.note.strip()
        if not note_text:
            note_text = "Can you take a look at this?"
        parts = [p for p in (mentions_line, note_text) if p]
        msg_text = " ".join(parts)
        attach_snapshot = bool(
            mail_snapshot and mail_snapshot[1] and (reuse_tid is None or not _thread_has_mail_snapshot(c, reuse_tid))
        )
        msg_refs = {"mail_snapshot": 1} if attach_snapshot else None
        if attach_snapshot and mail_snapshot is not None:
            msg_text = f"{msg_text}\n\n{mail_snapshot[1]}"

        if reuse_tid is not None:
            current_members = {
                str(r["actor"]) for r in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (reuse_tid,))
            }
            new_members = [actor for actor in targets if actor not in current_members]
            if new_members and not body.share_mail and _thread_has_mail_snapshot(c, reuse_tid):
                raise Problem(
                    "share_mail",
                    "This Team chat already includes the email thread; enable email sharing to add new people",
                    422,
                )
            for actor in new_members:
                threads.add_member(c, v, reuse_tid, actor)
            posted = threads.post(c, v, reuse_tid, msg_text, refs=msg_refs, reach=True)
            if "id" not in posted:
                raise Problem("held", "Message was held by a company rule", 422)
            tid = reuse_tid
        else:
            subject = (mail_snapshot[0] if mail_snapshot else "") or body.title.strip()
            if not subject and lane == "threads":
                src = threads.thread_row(c, ref.partition(":")[2])
                subject = str((src or {}).get("subject") or (src or {}).get("title") or "").strip()
            thread_title = _clip(f"Inbox: {subject}" if subject else "Inbox handoff", 160)
            start = {
                "title": thread_title,
                "audience": "members",
                "members": targets,
                "pin_for_members": True,
            }
            posted = threads.post(c, v, None, msg_text, refs=msg_refs, start=start, reach=True)
            if "id" not in posted:
                raise Problem("held", "Message was held by a company rule", 422)
            tid = str(posted["conversation_id"])

        prev_to = _json_list(existing["passed_to"]) if (existing and reuse_tid is not None) else []
        merged_to = list(dict.fromkeys([*prev_to, *targets]))
        prev_tasks = _json_list(existing["task_ids"]) if existing else []
        merged_tasks = list(dict.fromkeys([*prev_tasks, *[t.strip() for t in body.task_ids if t.strip()]]))
        passed_at = now if body.wait else None

        c.execute(
            "INSERT INTO inbox_item_threads "
            "(id, owner_actor, item_ref, thread_id, passed_at, passed_to, handed_back_at, handed_back_by, task_ids, "
            "created_at, updated_at) "
            "VALUES (lower(hex(randomblob(16))),?,?,?,?,?,NULL,NULL,?,?,?) "
            "ON CONFLICT(owner_actor, item_ref) DO UPDATE SET "
            "thread_id=excluded.thread_id, passed_at=excluded.passed_at, passed_to=excluded.passed_to, "
            "handed_back_at=NULL, handed_back_by=NULL, task_ids=excluded.task_ids, updated_at=excluded.updated_at",
            (me, ref, tid, passed_at, json.dumps(merged_to), json.dumps(merged_tasks), now, now),
        )
        H.event(c, inbox_marks.by_of(who), "inbox.passed", ref, {"thread_id": tid, "to": targets, "wait": body.wait})
        return {
            "item_ref": ref,
            "thread_id": tid,
            "passed": bool(passed_at),
            "members": merged_to,
            "task_ids": merged_tasks,
        }

    return deps.mutate(request, body, run)


@router.post(
    "/api/v2/inbox/pass/return",
    **api_v2(
        "Inbox",
        "returnInboxItem",
        "Hand a delegated Inbox item back to its owner's Main Inbox (callable by any member of its Team side chat "
        "or by the owner to take it back)",
        answers.InboxReturnResult,
    ),
)
def return_inbox_item(request: Request, body: InboxReturnBody, deps: Injected) -> dict[str, Any]:
    from . import threads

    auth: Any = deps.auth
    who = request.state.identity
    caller = str(who.actor)
    tid = body.thread_id.strip()

    def run(c: Any) -> dict[str, Any]:
        v = threads.viewer(auth, who)
        trow = threads.thread_row(c, tid)
        if not trow or not threads.readable(c, v, tid):
            raise Problem("not_found", "Thread not found", 404)
        link = c.execute("SELECT * FROM inbox_item_threads WHERE thread_id=?", (tid,)).fetchone()
        if not link:
            raise Problem("not_found", "No passed Inbox item is linked to this thread", 404)
        owner = str(link["owner_actor"])
        if caller != owner and not threads.can_post(c, v, trow):
            raise Problem("forbidden", "You cannot hand this thread back", 403)
        if not link["passed_at"]:
            return {"thread_id": tid, "returned": False, "owner": owner}
        now = H.now()
        handed_by = caller if caller != owner else None
        c.execute(
            "UPDATE inbox_item_threads SET passed_at=NULL, handed_back_at=?, handed_back_by=?, updated_at=? WHERE id=?",
            (now, handed_by, now, str(link["id"])),
        )
        if caller != owner:
            tokens = _mention_token_map(c)
            owner_tok = tokens.get(owner, "")
            extra = body.note.strip()
            text = f"{owner_tok} Sent back to your Inbox.".strip()
            if extra:
                text = f"{text} {extra}"
            posted = threads.post(c, v, tid, text, reach=True)
            seq = int(posted.get("seq") or 0) if isinstance(posted, dict) else 0
            if not seq:
                row = c.execute("SELECT COALESCE(MAX(seq), 0) FROM messages WHERE conversation_id=?", (tid,)).fetchone()
                seq = int(row[0] or 0) if row else 0
            if seq > 0:
                threads.mark_read(c, v, tid, seq)
        H.event(c, caller, "inbox.returned", str(link["item_ref"]), {"thread_id": tid, "owner": owner})
        return {"thread_id": tid, "returned": True, "owner": owner}

    return deps.mutate(request, body, run)
