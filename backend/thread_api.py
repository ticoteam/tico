"""Thread routes (docs/dev/threads-contract.md §10, spec §3.4): the sidebar, a thread and its timeline, read marks, search,
create, post, title and audience, members, follow, and edit or delete of one's own message.

Each route is the HTTP face of one service function in backend/threads.py, which decides what the viewer reads (C1).
A thread the viewer may not read answers 404, never 403, so its existence does not show. A post by a person or a bot
passes the org-rule check (backend/org_rule_check.py) outside the write, as a message does: a post or a first message is
checked as operation `threads` (a held one writes nothing but its hold, and Send anyway replays it under the same
operation), an edit as `threads_edit`. Every list is paged and byte-capped by the service function that makes it.
"""

from . import views
from . import bot_home_merge
from . import recipients as recipient_gate
from . import channel_hooks, connect_cards, holds
from . import topic_change, usage_limits, bot_to_bot, visuals
from . import task_privacy as privacy
from . import models as M
from . import rooms
from .store import encode
from . import live_routes, updates_routes
from .api_contract import ASK_REFUSED
from .api_answers.conversations import ChatResult, Message, ThreadMessagePreview
import asyncio
import json
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import Query, Request
from pydantic import BaseModel, Field

from . import (
    audit_log,
    delivery,
    flight,
    org_rule_check,
    rule_breaks,
    page_owners,
    reach,
    secret_drop,
    teammate_access,
    thread_rail,
    thread_search,
    threads,
)
from .store import H, Problem, reject_probe
from .api_contract import api_v2, error, ref
from . import api_routing
from .deps import Injected, of as deps_of
from .media import THREAD_MESSAGE_UPLOAD, upload_contract
from .models_base import is_probe_text


def _timed_json(out):
    """`out` as JSON, its encoding timed as the request's `encode` part for the flight recorder."""
    from fastapi.responses import Response

    from . import fast_json

    with flight.part("encode"):
        body = fast_json.dumps(out)
    return Response(body, media_type="application/json")


def require_message_read(c, auth, who, row):
    """The read check of one stored message, as GET /api/v2/messages/{id} makes it: refused (a Problem) unless `who`
    reads it. Task privacy first; then a native thread's readers decide (a bot removed from it loses its addressed
    messages too), while a legacy conversation keeps the sender/addressee shortcut for a bot."""
    privacy.require_message(c, who, row)
    if _room_decides(c, who, row):
        auth.conversation(c, who, row["conversation_id"])


def _room_decides(c, who, row):
    """Whether the message's room decides whether `who` reads it: always, except a bot reading a message it sent or was
    directly addressed in a non-native room (a bot's keyed personal/shared chat or a legacy participants chat, never an
    Assistant room or a native thread where removing the bot revokes access)."""
    conv = H.conversation(c, row["conversation_id"]) or {}
    aud = conv.get("audience")
    rkey = conv.get("room_key") or ""
    legacy_room = (
        not aud
        or aud in ("shared", "participants")
        or (aud == "personal" and bool(rkey) and rkey not in ("assistant", "strategy"))
    )
    party = row.get("recipient_id") == who.actor or row.get("sender_id") == who.actor
    return not (who.role == "bot" and party and legacy_room and who.actor != H.assistant_actor(c))


def readable_messages(c, auth, who, rows):
    """The ids among these stored messages that `who` reads, each as require_message_read decides: the tasks, pages
    and rooms they name read together first, and each room checked once."""
    privacy.prime_messages(c, rows)
    rooms = {}
    out = set()
    for stored in rows:
        row = H.message(c, stored["id"])
        if row is None:
            continue
        try:
            privacy.require_message(c, who, row)
        except Problem:
            continue
        room = row["conversation_id"]
        if _room_decides(c, who, row):
            if room not in rooms:
                try:
                    auth.conversation(c, who, room)
                    rooms[room] = True
                except Problem:
                    rooms[room] = False
            if not rooms[room]:
                continue
        out.add(row["id"])
    return out


# How a person's message reaches the bot across a bot's Home or a DM with it (backend/delivery.py). Optional: with none
# a post goes as it always has, into the bot's running turn.
Way = Literal["steer", "queue", "defer"]


class Nothing(BaseModel):
    """The body of a route that takes none (mutate keys its idempotency on the body)."""


class ThreadCreate(BaseModel):
    title: str = ""
    audience: str = "members"
    audience_group_id: str | None = None
    members: list[str] = Field(default_factory=list)
    parent_message_id: str | None = None
    kind: str = "chat"
    task_id: str | None = None
    body: str | None = None  # a first message, posted with the thread
    pin_for_members: bool = False  # pin it for its starter and every person added


class ThreadPatch(BaseModel):
    title: str | None = None
    archived: bool | None = None
    audience: str | None = None
    audience_group_id: str | None = None
    retention_days: int | None = None  # sent as null: keep its messages for good
    pinned_for_everyone: bool | None = None  # a manager pins the root for everyone who reads it, or unpins it


class ThreadPost(BaseModel):
    text: str
    kind: str = "say"
    to: str | None = None
    refs: dict = Field(default_factory=dict)
    parent_message_id: str | None = None
    in_reply_to: str | None = None  # the message this one replies to, in the same root (flat replies)
    delivery: Way | None = None  # only in a bot's Home or a DM with one bot
    defer_for: str | None = None  # with delivery defer: <n>m, <n>h, <n>d or never (the default)
    # Accepted from older Tools chat clients.
    unmarked: list[str] = Field(default_factory=list, max_length=50)
    # Files already in Tico shared with the message, as `<file id>@<version>` or {ref, title} (shared_files).
    attachments: list[M.Attachment] = Field(default_factory=list, max_length=10)
    # Posted to /threads/dm/messages: the poster's DM with exactly this one (the Agent bar's), found or made at write time.
    to_dm: str | None = Field(None, max_length=200)


class MessagePatch(BaseModel):
    text: str


class ReadMark(BaseModel):
    seq: int


class ReadAll(BaseModel):
    # Read what was there this long ago, not what came since: Catch up sends it once its Undo is gone, so a message
    # that arrived while Undo showed stays unread. Milliseconds, measured by the client, so its clock never matters.
    ago_ms: int | None = Field(None, ge=0, le=600_000)


class MemberAdd(BaseModel):
    actor: str
    role: str = "member"


class Follow(BaseModel):
    notify: str = "live"


class DmCreate(BaseModel):
    """A DM with these teammates, with an optional first message (POST /api/v2/threads/dm)."""

    members: list[str] = Field(..., min_length=1, max_length=50)
    body: str | None = None
    title: str = ""
    delivery: Way | None = None  # with `body`, in a DM with one bot
    defer_for: str | None = None


class ThreadUpload(BaseModel):
    """A message with files in a thread (POST /api/v2/uploads/threads/{thread_id}/messages). The text may be empty when
    files come with it; each file's caption is in `titles`, in upload order."""

    text: str = Field("", max_length=200_000)
    kind: str = "say"
    to: str | None = None
    parent_message_id: str | None = None
    in_reply_to: str | None = None
    titles: list[str] = Field(default_factory=list, max_length=M.UPLOAD_MAX_FILES)
    delivery: Way | None = None
    defer_for: str | None = None
    attachments: list[M.Attachment] = Field(default_factory=list, max_length=10)  # as ThreadPost's
    from_page: dict | None = None  # the page it was written on, as a post's refs.from_page (sent as JSON)
    to_dm: str | None = Field(None, max_length=200)  # as ThreadPost's


SHARE_REFUSED = (
    "File {ref} is not one you can open. Share a file of yours as <file id>@<version> (tico file list prints both), "
    "or post a file from your checkout with tico thread upload."
)


def shared_files(c, files, who, attachments):
    """The items an upload's files would be for files already in Tico that a post shares, in order: each version's bytes
    as a new blob of the poster's, which threads._post links to the message as it links an upload, so whoever reads the
    message opens it and the file keeps its own access. Only a version of a file the poster may open is shared.

    A page is never copied: its item names the page's version (visuals.linked), as a task comment's does, so each
    reader is checked against the page's audience as it is now, wherever the thread is read or the page opened. Page
    permissions are independent of the thread's: narrowing a page takes it from the thread's readers outside it."""
    from .blobs import register
    from .files import ANY_OF, page_rows, prime_visible, version_refusal as files_version_refusal

    if not attachments:
        return []
    parsed = [visuals.parse(a) for a in attachments]
    fids = list(dict.fromkeys(fid for fid, _, _ in parsed))
    rows = {r["id"]: r for r in c.execute(f"SELECT * FROM bot_files WHERE id IN {ANY_OF}", (json.dumps(fids),))}
    # Joined to its blob, as files.stored_version reads it: a version with no blob is none.
    versions = {
        (v["file_id"], v["version"]): v
        for v in c.execute(
            "SELECT v.* FROM json_each(?) w JOIN bot_file_versions v ON v.file_id=json_extract(w.value,'$[0]') "
            "AND v.version=json_extract(w.value,'$[1]') JOIN blobs b ON b.id=v.blob_id",
            (json.dumps(parsed),),
        )
    }
    pages = page_rows(c, fids)
    prime_visible(c, list(rows.values()))
    # Every check before the first new blob: a write empties the snapshot's cache the checks share.
    for fid, number, _ in parsed:
        row, version = rows.get(fid), versions.get((fid, number))
        # The exact version, as its download checks it (version_refusal): a file one may open can hold a version one
        # may not (a page's audience, a scan, a fenced blob).
        if (
            not row
            or row["archived"]
            or not files.visible(c, who, row, {})
            or version is None
            or files_version_refusal(c, files.auth, who, row, number, version)
        ):
            raise Problem("not_found", SHARE_REFUSED.format(ref=f"{fid}@{number}"), 404)
    items = []
    for fid, number, title in parsed:
        version = versions[fid, number]
        title = title or rows[fid]["title"] or version["name"]
        if fid in pages:
            items.append(visuals.linked(fid, dict(version), title))
            continue
        item = register(c, who, version["digest"], version["size"], version["name"], version["mime"])
        item["title"] = title
        items.append(item)
    return items


# `/threads/dm/messages` (and its upload): the poster's DM with `to_dm`, the open one with exactly those two (every kind
# of member counted, as threads.dm looks one up) or a new one, found again inside the write, so a chat that has since
# become a group is never the one written to.
DM_ADDRESS = "dm"


def _delivery_words(body):
    """The `delivery` and `defer_for` a post named, checked before anything is read: 422 when they do not hold together."""
    if wrong := delivery.check(body.delivery, body.defer_for):
        raise Problem("delivery", wrong, 422)
    if body.delivery and getattr(body, "kind", "say") != "say":
        raise Problem("delivery", "delivery goes with a plain message (kind say)", 422)
    refs = getattr(body, "refs", None) or {}
    page_owners.check_from(refs)  # a message written on a page names it and what was open there
    # The way's marks are the route's own (threads.WAY_KEYS): a client never writes them. A refs.delivery a client
    # sends with no `delivery` goes as it always did; beside a named way it would contradict it.
    if any(k in refs for k in threads.WAY_KEYS):
        raise Problem("delivery", "Name the way with delivery and defer_for", 422)
    if body.delivery and any(k in refs for k in ("delivery", "defer_for", "quiet")):
        raise Problem("delivery", "Name the way with delivery and defer_for, not in refs", 422)
    if body.delivery and getattr(body, "parent_message_id", None):
        raise Problem("delivery", "delivery goes with a message in a bot's Home or DM, not in a sub-thread", 422)


def _no_task_to(c, thread_id, body):
    """A thread post's `to` on a task's thread is refused: there `to` writes to an agent's session, which only the task's
    own route does, with its checks (`may_direct`, the agent may read the task) and its delivery. 422, after the
    caller's write right is checked."""
    if not getattr(body, "to", None) or not thread_id:
        return
    if threads.audience_of(threads.root_of(c, thread_id) or {}) == "task":
        raise Problem("task_to", "On a task, write to an agent with POST /api/v2/tasks/{task}/comments and its to", 422)


def _task_session(c, who, conversation_id, to):
    """The agent whose session a message `to` it is, when written in a task's own thread (not a sub-thread); None
    anywhere else. A person who may not direct the task's agents gets the task route's 403."""
    if not conversation_id or not str(to or "").startswith("bot:"):
        return None
    room = threads.thread_row(c, conversation_id)
    if not room or room.get("parent_id") or threads.audience_of(room) != "task" or not room.get("task_id"):
        return None
    task = H.task_untagged(c, room["task_id"])
    if task and who.role != "bot":
        from .chat_goals import may_direct

        if not may_direct(c, who, task):
            raise Problem("delivery", "Only someone on this task can message its agents", 403)
    return to


def typed(c, auth, who, body, write):
    """`write()`, the message `who` posts with this request in their own words (hubdb_messages.typed_by). Every route a
    person writes a message through calls this, and nothing else does: a replay of a held message is not typed again."""
    with H.typed_by(auth, who, body.text, body.attachments):
        out = write()
    reply = getattr(body, "in_reply_to", None)
    if reply and out.get("held"):
        channel_hooks.mail().mandate_yes_lost(c, who, reply, body.text, True)
    return out


@contextmanager
def _answering(deps, who, body, preview=False):
    """A reply this route refuses is not written, so nothing else tells its sender: a yes to a mandate is answered on its
    own, then the refusal goes out as it always did."""
    try:
        yield
    except Problem as problem:
        if body.in_reply_to and not preview and not problem.retryable:
            with deps.store.transaction() as c:
                channel_hooks.mail().mandate_yes_lost(c, who, body.in_reply_to, body.text, False)
        raise


def _reply_check(c, auth, who, thread_id, body):
    """A post's `in_reply_to`, checked before anything is written: a message of the same root's open subtree the poster
    reads (threads.reply_target), never beside `parent_message_id`. 422 reply_target_invalid otherwise."""
    target = getattr(body, "in_reply_to", None)
    if not target:
        return None
    if getattr(body, "parent_message_id", None):
        raise Problem(
            "reply_target_invalid", "A reply goes in the thread: send in_reply_to without parent_message_id", 422
        )
    return threads.reply_target(c, threads.viewer(auth, who), thread_id, target)["id"]


def _bot_across(c, v, thread_id, members=None):
    """The bot on the other side of a post: a bot's Home (its owner), or a DM whose one other member is a bot (`members`
    for a DM its first message makes). None anywhere else."""
    if members is not None:
        others = [a for a in dict.fromkeys(H.resolve_actor(c, m) or m for m in members) if a != v.actor]
        return others[0] if len(others) == 1 and str(others[0]).startswith("bot:") else None
    row = threads.thread_row(c, thread_id)
    if row is None or row.get("parent_id"):
        return None
    audience = threads.audience_of(row)
    if audience in threads.HOME_AUDIENCES:
        owner = str(threads.home_owner(row) or "")
        return owner if owner.startswith("bot:") else None
    if audience in ("personal", "participants"):
        others = [a for a in threads._dm_members(c, row) if a != v.actor]
        return others[0] if len(others) == 1 and others[0].startswith("bot:") else None
    return None


def _delivery_refs(c, auth, who, body, thread_id=None, members=None):
    """(the way, the refs that send it) for a post that named `delivery`, or (None, {}) for one that did not, which goes
    exactly as before. The rules are a task comment's (backend/app.py): steer and queue wake the bot, so they take the
    right to message it (Write, or being in a DM with it); a deadline wakes it too, so anyone without that right defers
    with none. A defer while
    the bot has a turn going in this thread rides along as a queue. Only a person names a way; a bot's message goes as
    bot-to-bot messages do."""
    way, defer_for = body.delivery, body.defer_for
    if not way:
        return None, {}
    if who.role == "bot":
        raise Problem("delivery", "A bot's message goes as bot-to-bot messages do: send it without a delivery", 422)
    v = threads.viewer(auth, who)
    bot = _bot_across(c, v, thread_id, members)
    if not bot:
        raise Problem("delivery", "delivery is for a message to a bot: in its Home or a DM with it", 422)
    try:
        directs = teammate_access.can(c, who, "write", bot, auth=auth)
    except (ValueError, KeyError):
        directs = False
    # A DM is a conversation with the bot (contract §4.3: a DM queues a run), and a post there without a way already
    # wakes it: the members of a DM with it may name any way, Write or not. Without this a member's message sent from
    # the composer (which names its remembered way) went as a quiet defer with no deadline.
    if not directs and members is not None:
        directs = True  # a DM's first message: making the DM is checked as it is made (threads.dm)
    elif not directs and thread_id and _dm_with(c, v, thread_id, bot):
        directs = threads.can_post(c, v, thread_id)
    if way in ("steer", "queue") and not directs:
        raise Problem("delivery", "Only someone who may message this bot can wake it: send it with defer", 403)
    if way == "defer" and not directs:
        if defer_for not in (None, delivery.NEVER):
            raise Problem(
                "delivery",
                "Only someone who may message this bot can give it a deadline: send it with defer and no defer_for",
                403,
            )
        defer_for = None
    # Riding along wakes nothing new, but it is a queue's place in the turn: only for someone who may queue.
    if way == "defer" and directs and thread_id and delivery.running_in_session(c, H.actor_id(bot), [thread_id]):
        way = "queue"
    if way == "queue":
        return way, {"send_way": "queue", "delivery": "queue"}  # refs.delivery: execution.inputs keeps it out
    if way == "defer":
        return way, {"send_way": "defer", "quiet": True, **({"send_defer_for": defer_for} if defer_for else {})}
    return way, {}


def _dm_with(c, v, thread_id, bot):
    """Whether `thread_id` is a DM root between the viewer and `bot` alone."""
    row = threads.thread_row(c, thread_id)
    if row is None or row.get("parent_id") or threads.audience_of(row) not in ("personal", "participants"):
        return False
    return sorted(a for a in threads._dm_members(c, row)) == sorted({v.actor, bot})


def _sent_as(c, way, message):
    """What a post that named a way did (delivery.sent_as): the way and, for a defer, its deadline (null: none)."""
    due = None
    if way == "defer":
        row = c.execute(
            "SELECT due_at FROM deferrals WHERE item=? OR item IN (SELECT carrier_id FROM message_deliveries "
            "WHERE message_id=? AND carrier_id IS NOT NULL) LIMIT 1",
            (message["id"], message["id"]),
        ).fetchone()
        due = row[0] if row else None
    return delivery.sent_as(way, due)


def _thread_message(message):
    """A message as the thread routes answer it: with thread_id beside conversation_id, as the timeline and events have it."""
    return (
        {**message, "thread_id": message.get("conversation_id")}
        if message and message.get("conversation_id")
        else message
    )


def _pages_as_read(c, auth, who, message):
    """`message` with each page it names as `who` may read it now (files.readable_page_refs): a write's answer is a
    read too, and its writer may have lost the page since it was posted."""
    from .files import readable_page_refs

    if not isinstance(message, dict) or not message.get("refs"):
        return message
    return {**message, "refs": readable_page_refs(c, auth, who, message["refs"])}


def _read_or_404(c, v, target):
    """Read on a teammate, or the same 404 whether they are missing or the viewer may not read them. A missing teammate
    passes this check and fails in threads.home with the same 404, so the two never differ."""
    from . import teammate_access

    try:
        levels = teammate_access.levels_for(c, v.who, target, auth=v.auth)
    except (ValueError, KeyError):
        raise Problem("not_found", "Unknown teammate", 404) from None
    if not levels["read"]:
        raise Problem("not_found", "Unknown teammate", 404)


def _home_owner(target):
    """The owner actor a Home is keyed by (`person:` reads as `human:`), as threads.home takes it."""
    from . import teammate_access

    kind, ident = teammate_access.parse_target(target)
    return f"{kind}:{ident}"


def _shared(c, v, actor, *, cursor=None, limit=None):
    """The threads the viewer may read that `actor` is in, newest activity first, in the sidebar's shape: as a member
    (directly or through a group), a participant (a migrated DM, a bot on a public thread), or a party to the task. The
    viewer's read rule is the sidebar's own SQL, so a thread the viewer cannot read never shows, whoever `actor` is, and
    a teammate the viewer may not see has no threads to show."""
    limit = max(1, min(int(limit or 50), threads.MAX_PAGE))
    actor = str(actor)
    if actor.startswith("bot:"):
        actor = H.resolve_actor(c, actor) or actor  # a bot named by its slug: rows hold its id
    try:
        seen = teammate_access.levels_for(c, v.who, actor, auth=v.auth)["see"]
    except (ValueError, KeyError):
        seen = False
    if not seen:
        return {"attention": [], "threads": [], "dms": [], "next_cursor": None}
    activity = "(SELECT MAX(s.last_seq) FROM conversations s WHERE s.root_id=r.id)"
    them = threads.actor_viewer(c, actor)
    names = them.member_names(c) if them is not None else [actor]
    where = [
        "r.parent_id IS NULL",
        "r.archived_at IS NULL",
        "r.closed_at IS NULL",
        f"(EXISTS (SELECT 1 FROM thread_members m WHERE m.thread_id=r.id AND m.actor IN ({','.join('?' * len(names))})) "
        f"OR EXISTS (SELECT 1 FROM {threads._PARTICIPANTS.format(r='r')} WHERE value=?) "
        "OR EXISTS (SELECT 1 FROM tasks t WHERE t.id=r.task_id AND (t.owner_id=? OR t.requester_id=?)))",
    ]
    args = [*names, actor, actor, actor]
    if cursor:
        try:
            at, cid = str(cursor).split(":", 1)
            where.append(f"({activity}<? OR ({activity}=? AND r.id<?))")
            args += [int(at), int(at), cid]
        except ValueError:
            raise Problem("cursor", "Unknown cursor", 422) from None
    sql = (
        f"SELECT r.*, {activity} AS activity FROM conversations r WHERE "
        + " AND ".join(where)
        + " AND "
        + threads.readable_sql(c, v, "r")
        + " ORDER BY activity DESC, r.id DESC LIMIT ?"
    )
    rows = [dict(r) for r in c.execute(sql, (*args, limit * 3))]
    rows = [r for r in rows if threads.thread_readable(c, v, r["id"])]
    summaries = threads.subtree_summaries(c, v, [r["id"] for r in rows[: limit + 1]])
    dms_with = threads.dm_with(c, v, rows[: limit + 1])
    calls = threads.live_calls(c, [r["id"] for r in rows[: limit + 1]])
    found, budget = [], threads.MAX_PAGE_BYTES
    for r in rows:
        item = threads.view(c, v, r, summary=summaries.get(r["id"]), dm=dms_with.get(r["id"]), calls=calls)
        item["activity_seq"] = r["activity"] or 0
        budget -= len(json.dumps(item, default=str))
        if budget < 0 or len(found) >= limit:
            break
        found.append(item)
    dms = [t for t in found if t["audience"] in ("personal", "participants")]
    listed = [t for t in found if t["audience"] not in ("personal", "participants")]
    tail = found[-1] if found else None
    more = len(found) >= limit
    return {
        "attention": [],
        "threads": listed,
        "dms": dms,
        "next_cursor": f"{tail['activity_seq']}:{tail['id']}" if more and tail else None,
    }


MATCH_LIMIT = 5  # threads New message offers for one set of teammates
MATCH_ACTORS = 50  # teammates one match names, at most (a DM takes as many)


def _match_target(c, actor):
    """The `thread_members.actor` value a teammate named by the app stands for (a bot by its slug or id), or None."""
    actor = str(actor or "").strip()
    if actor.startswith("group:"):
        return actor if actor[6:] in threads._group_ids(c) else None
    return H.resolve_actor(c, actor) if actor.startswith(("human:", "bot:")) else None


def _match(c, v, actors):
    """New message's matches for these teammates: {"threads", "dm"}. `threads` holds the open roots the viewer may read
    whose members, the viewer left out, are exactly `actors`, newest activity first, at most MATCH_LIMIT; `dm` is the id
    of the viewer's open DM with the one person or bot named, when there is one (it is never in `threads`). A teammate
    the server does not know matches nothing. The candidates are one query driven by the first teammate's membership
    rows (`thread_members_actor`), then each passes the same read check as Browse."""
    if not actors:
        raise Problem("actor", "Name at least one teammate", 422)
    if len(actors) > MATCH_ACTORS:
        raise Problem("actor", f"At most {MATCH_ACTORS} teammates", 422)
    wanted = []
    for actor in actors:
        target = _match_target(c, actor)
        if target is None:
            return {"threads": [], "dm": None}
        if target != v.actor and target not in wanted:
            wanted.append(target)
    if not wanted:
        return {"threads": [], "dm": None}
    dm = None
    if len(wanted) == 1 and not wanted[0].startswith("group:"):
        found = threads._open_dm(c, v.actor, wanted)
        if found and threads.denial(c, v, threads.thread_row(c, found)) is None:
            dm = found
    names = {f"a{i}": a for i, a in enumerate(wanted)}
    others = "m.thread_id=r.id AND m.actor<>:me"
    sql = (
        f"SELECT r.*, {thread_rail.ACTIVITY} AS activity FROM conversations r "
        "WHERE r.id IN (SELECT m.thread_id FROM thread_members m WHERE m.actor=:a0) "
        # The open roots of these audiences are the open-thread index's rows: only its finished-task roots are checked.
        f"AND {thread_rail.OPEN_ROOT} AND "
        f"{thread_rail.task_open(c, v, thread_rail.OPEN_THREADS, source=thread_rail.OPEN_THREADS_FROM)} "
        "AND r.deleted_at IS NULL "
        f"AND {thread_rail.DM_MATCH_AUDIENCES} "
        f"AND (SELECT COUNT(*) FROM thread_members m WHERE {others})=:n "
        f"AND NOT EXISTS (SELECT 1 FROM thread_members m WHERE {others} AND m.actor NOT IN "
        f"({','.join(':' + k for k in names)})) "
        f"AND {threads.readable_sql(c, v, 'r')} ORDER BY activity DESC, r.id DESC LIMIT :fetch"
    )
    found = c.execute(sql, {**names, "me": v.actor, "n": len(wanted), "fetch": MATCH_LIMIT + 20})
    rows = []
    for r in (threads.thread_row(c, dict(r)) for r in found):
        if r and r["id"] != dm and threads.thread_readable(c, v, r):
            rows.append(r)
        if len(rows) >= MATCH_LIMIT:
            break
    v._members = {}
    try:
        shown = thread_rail._views(c, v, rows)
    finally:
        v._members = None
    return {"threads": [shown[r["id"]] for r in rows], "dm": dm}


def recipients(c, auth, who, thread_id, to):
    """Who a thread write is for, as the org-rule check reads it (`org_rule_check.thread_people`). The recipient and
    the thread are authorized first (`auth`: 404 for a caller who may not read them), so no check reads members the
    caller cannot see and no hold names them. An outside destination is no teammate: its address is the recipient,
    as `threads.post` writes it, and the check still reads it."""
    auth.conversation(c, who, thread_id)
    if str(to or "").startswith(threads.OUTSIDE_PREFIXES):
        return org_rule_check.thread_people(c, {"thread_id": thread_id, "recipient_id": to})
    target = H.resolve_actor(c, to) if to else None
    # Two people already in a thread need no See or Write on each other; anyone else takes the teammate gate.
    if to and not (target and threads._in_it_together(c, thread_id, who.actor, target)):
        target = auth.target(c, who, to)
    return org_rule_check.thread_people(c, {"thread_id": thread_id, "recipient_id": target})


def thread_place(auth, who, thread_id):
    """A thread write's place, as `where:` reads it (its thread, root, audience and teams). The thread is authorized
    first, as `recipients` does."""

    def place(c, author, people):
        auth.conversation(c, who, thread_id)
        return org_rule_check.place_for(c, author, people, thread_id)

    return place


def start_place(auth, who, start, parent_message_id=None):
    """A first message's place: its sub-thread's (its parent's thread), or the new thread's own (`place_for_start`).
    Nothing is made before the check, so the place reads what the create would make."""

    def place(c, author, people):
        if parent_message_id:
            message = H.message(c, parent_message_id) or {}
            if not message.get("conversation_id"):
                raise Problem("not_found", "Message not found", 404)
            auth.conversation(c, who, message["conversation_id"])
            return org_rule_check.place_for(c, author, people, message["conversation_id"])
        return org_rule_check.place_for_start(
            c,
            author,
            people,
            audience=start["audience"],
            audience_group_id=start["audience_group_id"],
            members=start["members"],
        )

    return place


def dm_target(c, auth, who, body):
    """Where `/threads/dm/messages` (DM_ADDRESS) writes, read only: the poster's member-private DM with exactly `to_dm`
    (the one the Agent bar reads, `GET /threads/dm?private=true`), or None when there is none yet. Then the message
    starts it (`dm_start`), made only when the send goes through."""
    if not body.to_dm:
        raise Problem("to_dm", "Name who the DM is with in to_dm", 422)
    resolved = threads._dm_members_for(c, who.actor, [body.to_dm])
    found = threads._open_dm(c, who.actor, resolved, legacy=False)
    if not found:
        # starting one needs what starting any DM needs: an unseen teammate is the same 404 as an unknown one, and
        # nothing is checked, judged or stored for it (threads.dm)
        v = threads.viewer(auth, who)
        for target in resolved:
            threads._require_write(c, v, target)
    return found


def dm_still(c, who, body, found):
    """Inside the write of `/threads/dm/messages`: the DM looked up before the check is still the poster's member-private
    DM with exactly `to_dm` (its members did not change in between), and when there was none, there is still none
    (one unarchived or whose membership came back in between has rules of its own, which the check did not read);
    else a retryable 409 `dm_changed`, and the client sends again, which looks it up and checks it again."""
    now = threads._open_dm(c, who.actor, threads._dm_members_for(c, who.actor, [body.to_dm]), legacy=False)
    if now != found:
        raise Problem(
            "dm_changed", "Your chat with " + str(body.to_dm) + " changed; send it again", 409, retryable=True
        )


def dm_start(store, rule_check, who, body, *, judged=None):
    """The first message of the poster's DM with `to_dm`: its start (as `POST /threads/dm` makes one) and its rule
    check, outside the write, as a first message is checked."""
    start = {"dm": [body.to_dm], "private": True}
    with store.read() as c:
        secret_drop.refuse_start(c, who.actor, start["dm"], body.text)
    rc = rule_check(
        who,
        "threads",
        judged or body.text,
        lambda c: org_rule_check.thread_people(c, {"start": start}),
        "",
        {},
        place=lambda c, author, people: org_rule_check.place_for_start(
            c, author, people, audience="personal", members=start["dm"]
        ),
    )
    return start, rc


def _snapshot_rule_route(c, who, audience, place, assistant_bot):
    """Pass the judge the destination's facts after the rehearsal rolls back, outside the writer lock."""
    people = audience(c)
    author = org_rule_check.author_of(who, assistant_bot) or who.actor
    where = place(c, author, people)
    return lambda _c: people, where


def check(store, auth, rule_check, who, thread_id, body, *, preview=False, judged=None):
    """The org-rule check of one message, for a person or a bot alike (operation `threads`), outside the write. A
    bot's post to someone out of its reach is refused first (reach.check_thread), so it spends no judgment; so is a
    reply to a message the poster can't reply to. A key in a message to the Tools owner is refused before anything
    reads the text (backend/secret_drop.py)."""
    with store.rehearsal() if preview else store.read() as c:
        if preview:
            thread_id = bot_home_merge.home_for(c, thread_id) or thread_id
            if body.to:
                threads.require(c, threads.viewer(auth, who), thread_id, write=True)
                _no_task_to(c, thread_id, body)
        secret_drop.refuse(c, threads.thread_row(c, thread_id), who.actor, body.text)
        if getattr(body, "in_reply_to", None):
            _reply_check(c, auth, who, thread_id, body)

        def reached(c):
            return reach.check_thread(c, who, thread_id, body.text, body.to, body.parent_message_id)

        def audience(c):
            return recipients(c, auth, who, thread_id, body.to)

        place = org_rule_check.bot_asks(
            who,
            thread_place(auth, who, thread_id),
            lambda c: org_rule_check.addresses_person(c, who.actor, thread_id, body.text),
        )
        if preview:
            reach.precheck_in(c, who, reached)
            audience, place = _snapshot_rule_route(c, who, audience, place, store.settings.assistant_bot)
    if not preview:
        reach.precheck(store, who, reached)
    return rule_check(who, "threads", judged or body.text, audience, "", {"thread_id": thread_id}, place=place)


@dataclass(frozen=True)
class Services:
    """What the thread routes take beyond Deps, one set per app (`wire`)."""

    rule_check: Callable[..., Any]
    search_index: Callable[[], None]


def wire(app: Any, *, rule_check: Callable[..., Any]) -> None:
    """The thread routes' services on `app`, where their routes are added in create_app: the org-rule check, Send
    anyway's replay of a held edit, and the search index, which is marked ready here when it is there."""
    store, auth = app.state.deps.store, app.state.deps.auth

    @org_rule_check.replayer("threads_edit", audience=lambda c, bot, replay: org_rule_check.edit_people(c, replay))
    def replay_edit(c, bot, hold, replay, ingest, gate=None):
        """Send anyway's replay of a held edit: the edit as the person who made it, the check skipped (the hold's nonce
        and the reviewer's send are the check)."""
        return _thread_message(threads.edit_message(c, threads.viewer(auth, bot), replay["message_id"], replay["text"]))

    # The search index (migration 0047) follows every write through its triggers. Wiring can run before the schema,
    # so the first call that finds the index marks search ready (at boot if it is there, else on the first search).
    ready = []

    def search_index():
        if not ready:
            with store.transaction() as c:
                if thread_search.ensure(c):
                    ready.append(True)

    app.state.thread_api_services = Services(rule_check=rule_check, search_index=search_index)
    search_index()
    app.state.thread_index = search_index  # context search asks for the index before it reads


def services(request: Request) -> Services:
    return request.app.state.thread_api_services


router = api_routing.router()


@router.get(
    "/api/v2/threads",
    **api_v2(
        "Threads",
        "listThreads",
        "The viewer's sidebar, threads and DMs they may read: needs attention, then unread, then recent, one page (`cursor`); a task's thread is listed only while it has unread for the viewer; a root's row sums its sub-threads for the viewer; with `with=<actor>`, only the threads that teammate is a member of",
        "ThreadSidebar",
    ),
)
def sidebar(
    request: Request,
    deps: Injected,
    cursor: str | None = None,
    limit: int | None = None,
    with_actor: str | None = Query(None, alias="with"),
    sort: str | None = None,
):
    """Needs attention, the threads and the DMs the viewer may read, one page. `sort=recent` lists newest first;
    without it, unread first. With
    `with=<actor>`, only the threads that teammate is a member of, in the same shape."""
    v = threads.viewer(deps.auth, request.state.identity)
    # One snapshot for the whole page: its reads are read_cache's (neutral rows, membership) only inside a
    # transaction, so a plain read would take each of them again.
    with deps.store.read_transaction() as c:
        if with_actor:
            return _shared(c, v, with_actor, cursor=cursor, limit=limit)
        return threads.sidebar(c, v, cursor=cursor, limit=limit or 50, sort=sort)


@router.get(
    "/api/v2/threads/search",
    **api_v2(
        "Threads",
        "searchThreads",
        "Messages whose text matches every word of `q`, newest first, only in threads and messages the viewer may read",
        "ThreadSearch",
    ),
)
def search(request: Request, deps: Injected, q: str = "", before: str | None = None, limit: int | None = None):
    """Messages whose text matches every word of `q`, newest first: only in threads and messages the viewer may
    read (C1, decided for each hit), so a hidden thread's hits and its existence never show."""
    services(request).search_index()
    with deps.store.read() as c:
        v = threads.viewer(deps.auth, request.state.identity)
        return threads.search(c, v, q, limit=limit or 20, before=before)


@router.get(
    "/api/v2/threads/browse",
    **api_v2(
        "Threads",
        "browseThreads",
        "Company and team threads the viewer may read and is not in, newest activity first; `q` matches the title. Following one takes it off this list",
        "ThreadBrowse",
    ),
)
def browse(request: Request, deps: Injected, q: str | None = None, cursor: str | None = None, limit: int | None = None):
    """Company and team threads the viewer may read and is not in, newest activity first, `q` matching the title.
    Following one (PUT .../follow) takes it off this list."""
    v = threads.viewer(deps.auth, request.state.identity)
    with deps.store.read_transaction() as c:
        return thread_rail.browse(c, v, q=q, cursor=cursor, limit=limit or thread_rail.BROWSE_LIMIT)


@router.get(
    "/api/v2/threads/match",
    **api_v2(
        "Threads",
        "matchThreads",
        "New message: the open threads the viewer may read whose members, the viewer left out, are exactly the `actor` teammates (human:<id>, bot:<slug>, group:<id>), newest activity first, at most 5; `dm` is the viewer's open DM with the one person or bot named, or null",
        "ThreadMatch",
    ),
)
def match(request: Request, deps: Injected, actor: Annotated[list[str], Query()] = []):  # noqa: B006 (FastAPI reads the default)
    """New message: the open threads the viewer may read whose members, the viewer left out, are exactly these
    teammates (`actor` once each: human:<id>, bot:<slug>, group:<id>), newest activity first, at most 5; and `dm`,
    the viewer's open DM with the one person or bot named, or null."""
    v = threads.viewer(deps.auth, request.state.identity)
    with deps.store.read_transaction() as c:
        return _match(c, v, actor)


@router.get(
    "/api/v2/threads/archived",
    **api_v2(
        "Threads",
        "listArchivedThreads",
        "The threads the viewer archived and may still manage, newest first: Browse threads' Archived view. Unarchive is PATCH with `archived` false. A deleted thread is not listed",
        "ThreadBrowse",
    ),
)
def archived(request: Request, deps: Injected, cursor: str | None = None, limit: int | None = None):
    """The threads the viewer archived and may still manage, newest first: Browse threads' Archived view. Unarchive is
    PATCH with `archived` false."""
    v = threads.viewer(deps.auth, request.state.identity)
    with deps.store.read_transaction() as c:
        return thread_rail.archived(c, v, cursor=cursor, limit=limit)


@router.get(
    "/api/v2/threads/catch-up",
    **api_v2(
        "Threads",
        "listThreadCatchUp",
        "Each thread with something new for the viewer and each open Needs attention item, mentions and asks first, then newest activity, with its new messages in tree order (20 at most, within the page's byte budget, each text cut at 4,000 characters with `clipped`; `more` counts the rest); `count` is the badge",
        "ThreadCatchUp",
    ),
)
def catch_up(request: Request, deps: Injected, cursor: str | None = None, limit: int | None = None):
    """Each thread with something new for the viewer, and each open Needs attention item, mentions first, with its
    new messages in tree order. `count` (at most 99) is the badge. POST .../read-all reads one."""
    flight.handler_started()
    with flight.part("viewer"):
        v = threads.viewer(deps.auth, request.state.identity)
    with deps.store.read_transaction() as c:
        out = thread_rail.catch_up(c, v, cursor=cursor, limit=limit or thread_rail.CATCH_UP_LIMIT)
    return _timed_json(out)


@router.get(
    "/api/v2/threads/catch-up/count",
    **api_v2(
        "Threads",
        "countThreadCatchUp",
        "Catch up's badge alone: `count`, how many items GET /api/v2/threads/catch-up lists (at most 99), `ids`, their roots, in its order, `mentions`, the ones that mention the viewer, in the same order, each with its `audience`, `kind`, `task_id` and, for a 1:1 DM, `with` (the other member's actor), and `dms`, the viewer's followed DMs whose first other member is a person and that have something unread for them (muted too), each with that member as `with`; no thread views, cards or shown messages",
        "ThreadCatchUpCount",
    ),
)
def catch_up_count(request: Request, deps: Injected):
    """Catch up's `count`, the roots it counts (`ids`) and those that mention the viewer (`mentions`): the menu's
    badge and asks, and the DMs from a person with something unread (`dms`), the menu's other asks. It makes the same
    checks Catch up does to decide which roots count, and builds no thread view or card and reads no message to show."""
    flight.handler_started()
    with flight.part("viewer"):
        v = threads.viewer(deps.auth, request.state.identity)
    with deps.store.read_transaction() as c:
        count, ids, mentions = thread_rail.catch_up_count(c, v)
        with flight.part("dms"):
            dms = thread_rail.human_dm_asks(c, v)
    return _timed_json({"count": count, "ids": ids, "mentions": mentions, "dms": dms})


@router.get(
    "/api/v2/threads/home/{actor}",
    **api_v2(
        "Threads",
        "getThreadHome",
        "A teammate's Home (`actor` in the path: bot:<slug>, human:<id> or group:<id>), made on first use; needs Read on that teammate, else the same 404 whether or not they exist",
        "ThreadView",
    ),
)
def home_thread(request: Request, deps: Injected, actor: str):
    """A teammate's Home (`actor` = bot:<slug>, human:<id> or group:<id>, in the path), made on first use. The viewer
    needs Read on that teammate; without it, or when the teammate does not exist, the answer is the same 404."""
    v = threads.viewer(deps.auth, request.state.identity)
    # An existing Home is read under a snapshot: the writer is taken only to make a missing one, and access and
    # existence are checked again under it (another request may have made it meanwhile).
    with deps.store.read_transaction() as c:
        _read_or_404(c, v, actor)
        row = threads.home(c, _home_owner(actor), create=False)
        if row is not None:
            return threads.get(c, v, row["id"])
    if getattr(
        request.state.identity, "view", ""
    ):  # a bot's read-only view of the app makes nothing (backend/app_view.py)
        raise Problem("no_home", "This teammate has no Home yet", 404)
    with deps.store.transaction() as c:
        _read_or_404(c, v, actor)
        row = threads.home(c, _home_owner(actor))
        assert row is not None  # home() makes the Home when create is on
        return threads.get(c, v, row["id"])


@router.get(
    "/api/v2/threads/dm",
    **api_v2(
        "Threads",
        "openThreadDm",
        "My DM with `with`: the open one with exactly those two, or a new one; needs Write on them (the reply-back rule applies). `create=false` makes nothing and answers 404 `no_dm` when there is none yet",
        "ThreadView",
    ),
)
def dm_thread(
    request: Request, deps: Injected, peer: str = Query(..., alias="with"), create: bool = True, private: bool = False
):
    """My DM with `with`: the open one with exactly us two, or a new one. Only starting one needs Write on them (the
    reply-back rule applies): 404 when I cannot see them, 403 naming Write when I can see them but may not message
    them. `create=false` makes nothing: 404 `no_dm` when there is none yet. `private`: only a member-private one (the
    Agent bar's, as `/threads/dm/messages` writes to it), never an older chat read by its participant list."""
    v = threads.viewer(deps.auth, request.state.identity)
    if not create or getattr(
        request.state.identity, "view", ""
    ):  # a read-only view never starts a DM (backend/app_view.py)
        with deps.store.read() as c:
            return threads.dm(c, v, [peer], make=False, private=private)
    # An existing DM is read under a snapshot; only creating a missing one takes the write lock.
    with deps.store.read_transaction() as c:
        try:
            return threads.dm(c, v, [peer], make=False, private=private)
        except Problem as exc:
            if exc.code != "no_dm":
                raise
    with deps.store.transaction() as c:
        return threads.dm(c, v, [peer], private=private)


@router.get(
    "/api/v2/threads/{thread_id}",
    **api_v2(
        "Threads",
        "getThread",
        "A thread as the viewer sees it: its unread count, read mark, what they may do and its first page of members",
        "ThreadView",
    ),
)
def get_thread(request: Request, deps: Injected, thread_id: str):
    """The thread view, with its first page of members under `members` (the members route's shape, capped)."""
    v = threads.viewer(deps.auth, request.state.identity)
    # One snapshot from the start, so the view and its members share read_cache's rows (a plain read only began
    # caching once the first read check opened a transaction).
    with deps.store.read_transaction() as c:
        return {**threads.get(c, v, thread_id), "members": threads.members(c, v, thread_id, limit=50)}


@router.get(
    "/api/v2/threads/{thread_id}/timeline",
    **api_v2(
        "Threads",
        "getThreadTimeline",
        "The thread in tree order, a page of its own messages at a time (`cursor` is the seq from next_cursor), each followed by its sub-thread's messages; a long branch has a `collapsed` row with the cursor that reads the rest. With `flat=1`: the thread and every open sub-thread under it the viewer reads, in time order, all at depth 0, paged the same way, with `read_marks`. Each message has `reply_to` and `routed`; the first page has `bot_status`. On a task's thread, `session=<agent>` pages only that agent's session (its stamped messages and those that @mention it) and `comments=true` only the comments (unstamped messages and the stamped answers to them)",
        "ThreadTimeline",
    ),
)
def timeline(
    request: Request,
    deps: Injected,
    thread_id: str,
    cursor: str | None = None,
    limit: int | None = None,
    max_bytes: int | None = None,
    flat: int = 0,
    session: str | None = None,
    comments: bool = False,
):
    """The thread in tree order: a page of its own messages, each followed by its sub-thread's messages, and the
    breadcrumb; with `flat=1`, the thread and its open sub-threads in time order, every message at depth 0. On a
    task's thread, `session=<agent>` reads only that agent's session and `comments=true` only the comments.
    `next_cursor` is the seq to pass as `cursor` for the page above. Each message has `reply_to` and `routed`; the
    first page has `bot_status`."""
    from . import visuals

    later = []
    # one snapshot: the page's messages, its `bot_status` and that status's version agree
    with deps.store.read_transaction() as c:
        out = threads.timeline(
            c,
            threads.viewer(deps.auth, request.state.identity),
            thread_id,
            cursor=cursor,
            limit=limit or 50,
            max_bytes=max_bytes,
            flat=bool(flat),
            session=session,
            comments=comments,
        )
        # Each visual as this reader sees it now, as the live stream and a send's answer give it: history agrees.
        visuals.for_reader(request.app, deps.store.settings, c, request.state.identity, out["messages"], later)
    for settle in later:  # Tico file hosting's checks ask its bucket: never while holding a connection
        settle()
    return out


@router.get(
    "/api/v2/threads/{thread_id}/bot-status",
    **api_v2(
        "Threads",
        "getThreadBotStatus",
        "The bots the thread's root waits on, at most 5, oldest wait first: one row per person's message that woke a bot, `up_next` (finishing other work first), `cant_reply` (what stops it, and `fix`), `working` (its current step), or how it ended (`replied`, `no_reply`, `stopped`), with the read's `version`",
        "ThreadBotStatus",
    ),
)
def bot_status(request: Request, deps: Injected, thread_id: str):
    """The bots the thread's root waits on, and why (threads-contract §4.10): `{"bots": [...], "version"}`, five
    at most, oldest wait first. 404 for a thread the viewer cannot read."""
    from . import thread_bot_status

    with deps.store.read_transaction() as c:
        v = threads.viewer(deps.auth, request.state.identity)
        row = threads.require(c, v, thread_id)
        root = threads.root_of(c, row)
        assert root is not None  # a thread's root is always one of its rows
        if root["id"] != row["id"]:
            root = threads.require(c, v, root["id"])
        version = thread_bot_status.version(c, root)
        return {
            "bots": thread_bot_status.status(c, v, root),
            "left_running": thread_bot_status.left_running(c, v, root),
            "version": version,
        }


@router.get(
    "/api/v2/threads/{thread_id}/reach",
    **api_v2(
        "Threads",
        "getThreadReach",
        "Who a message would reach, each with its mode, given `text` (its @mentions), `delivery` (steer when none), `defer_for` and `in_reply_to`; `outside` lists @mentions it would not reach, `adds_reader` a private task's new reader. Writes nothing",
        "ThreadReach",
    ),
)
def reach_preview(
    request: Request,
    deps: Injected,
    thread_id: str,
    text: str = "",
    delivery_: Annotated[Way | None, Query(alias="delivery")] = None,
    defer_for: str | None = None,
    in_reply_to: str | None = None,
):
    """Who a message with `text` (its @mentions) sent this way would reach, each with its mode: steer when no
    `delivery` is named. Writes nothing; 404 for a thread the viewer cannot read."""
    if wrong := delivery.check(delivery_, defer_for):
        raise Problem("delivery", wrong, 422)
    with deps.store.read() as c:
        v = threads.viewer(deps.auth, request.state.identity)
        target = threads.reply_target(c, v, thread_id, in_reply_to)["id"] if in_reply_to else None
        return threads.reaches(c, v, thread_id, text[:20000], way=delivery_, defer_for=defer_for, in_reply_to=target)


@router.get(
    "/api/v2/threads/{thread_id}/members",
    **api_v2("Threads", "listThreadMembers", "Who a thread is for, a page at a time", "ThreadMembers"),
)
def members(request: Request, deps: Injected, thread_id: str, cursor: str | None = None, limit: int | None = None):
    with deps.store.read() as c:
        return threads.members(
            c, threads.viewer(deps.auth, request.state.identity), thread_id, cursor=cursor, limit=limit or 100
        )


@router.post(
    "/api/v2/threads",
    **api_v2(
        "Threads",
        "createThread",
        "Start a thread (audience members unless asked otherwise); with `parent_message_id` it is a sub-thread; with `body` its first message is posted too; `pin_for_members` pins it for its starter and every person added. Only a DM with one teammate may have no title (422 `name_required` otherwise)",
        "ThreadView",
    ),
)
def create_thread(request: Request, deps: Injected, body: ThreadCreate):
    """A root thread (audience `members` unless asked otherwise) or, with `parent_message_id`, a sub-thread. With
    `body`, its first message is posted with it, and a held first message makes neither (core's post checks before
    it creates, and answers with the hold)."""
    who = request.state.identity
    start = {
        "title": body.title,
        "audience": body.audience,
        "audience_group_id": body.audience_group_id,
        "members": body.members,
        "task_id": body.task_id,
        "kind": body.kind,
        **({"pin_for_members": True} if body.pin_for_members else {}),
    }
    if body.body and not body.parent_message_id and body.audience in ("members", "team", "company"):
        threads.require_name(who.actor, body.audience, body.title, 0)  # before the rule check spends a call

    def audience(c):
        if body.parent_message_id:
            thread_id = (H.message(c, body.parent_message_id) or {}).get("conversation_id")
            if not thread_id:
                raise Problem("not_found", "Message not found", 404)
            deps.auth.conversation(c, who, thread_id)
            return org_rule_check.thread_people(c, {"thread_id": thread_id})
        return org_rule_check.thread_people(c, {"start": start})

    rc = (
        services(request).rule_check(
            who,
            "threads",
            body.body,
            audience,
            "",
            {},
            place=start_place(deps.auth, who, start, body.parent_message_id),
        )
        if body.body
        else None
    )

    def work(c):
        v = threads.viewer(deps.auth, who)
        if not body.body:
            return threads.create(
                c,
                v,
                title=body.title,
                audience=body.audience,
                audience_group_id=body.audience_group_id,
                members=body.members,
                parent_message_id=body.parent_message_id,
                task_id=body.task_id,
                kind=body.kind,
                pin_for_members=body.pin_for_members,
            )
        if body.parent_message_id:
            # A sub-thread's first message: post makes the sub-thread only once the message goes through.
            parent = H.message(c, body.parent_message_id)
            if not parent:
                raise Problem("not_found", "Message not found", 404)
            posted = threads.post(
                c,
                v,
                parent["conversation_id"],
                body.body,
                parent_message_id=body.parent_message_id,
                checked=rc,
                reach=True,
            )
        else:
            # A new thread's first message: post makes the thread only once the message goes through, so a held
            # first message leaves no thread behind.
            posted = threads.post(c, v, None, body.body, checked=rc, start=start, reach=True)
        if "id" not in posted:  # held: no thread is made, its first message is the hold
            return posted
        return {**threads.get(c, v, posted["conversation_id"]), "message": _thread_message(posted)}

    return deps.mutate(request, body, work)


# Before PATCH: the API document lists a path's methods in the order they are registered.
@router.delete(
    "/api/v2/threads/{thread_id}",
    **api_v2(
        "Threads",
        "deleteThread",
        "Delete a thread the viewer manages, when every message in it is deleted and no one else is in it; it leaves every list and reads as not found. Otherwise 409 `not_deletable` with the reason, and nothing is removed",
        "ThreadDeleted",
    ),
)
def delete_thread(request: Request, deps: Injected, thread_id: str):
    """Delete a thread whose messages are all deleted and that no one else is in. Refused with a plain reason (409)
    otherwise. It leaves every list and reads as not found."""
    who = request.state.identity
    return deps.mutate(request, Nothing(), lambda c: threads.delete(c, threads.viewer(deps.auth, who), thread_id))


@router.patch(
    "/api/v2/threads/{thread_id}",
    **api_v2(
        "Threads",
        "updateThread",
        "Rename, archive or unarchive a thread, change who it is for, set how many days a root keeps its messages (`retention_days`, null for good), or pin a root for everyone (`pinned_for_everyone`; never a 1:1 DM, a Home, a task's or a meeting's thread); its managers only",
        "ThreadView",
    ),
)
def patch_thread(request: Request, deps: Injected, thread_id: str, body: ThreadPatch):
    who = request.state.identity

    def work(c):
        v = threads.viewer(deps.auth, who)
        if body.title is not None or body.archived is not None:
            threads.update(c, v, thread_id, title=body.title, archived=body.archived)
        if body.audience is not None:
            threads.set_audience(c, v, thread_id, body.audience, audience_group_id=body.audience_group_id)
        if "retention_days" in body.model_fields_set:
            threads.set_retention(c, v, thread_id, body.retention_days)
        if body.pinned_for_everyone is not None:
            thread_rail.set_pinned_for_everyone(c, v, thread_id, body.pinned_for_everyone)
        return threads.get(c, v, thread_id)

    return deps.mutate(request, body, work)


@router.post(
    "/api/v2/threads/{thread_id}/messages",
    **api_v2(
        "Threads",
        "postThreadMessage",
        "Post a message in a thread, or in a sub-thread with `parent_message_id`; it passes the org rules first. `in_reply_to` answers a message of the same root's open subtree the poster reads (422 `reply_target_invalid` otherwise): the post stays in this thread, quoting it, and a bot replied to is woken. A message a company rule holds is not posted, and answers `held`",
        {
            "description": "OK",
            "content": {"application/json": {"schema": {"anyOf": [ref("ThreadMessage"), ref("HeldWrite")]}}},
        },
    ),
)
def post_message(request: Request, deps: Injected, thread_id: str, body: ThreadPost):
    """A message in the thread (in its sub-thread with `parent_message_id`). A person's or a bot's message passes the
    org-rule check first, outside the write; a held one writes nothing but its hold."""
    who = request.state.identity
    reject_probe(who, body.text)
    preview = getattr(request.state, "write_preview", False)
    start = None
    # the DM a `/threads/dm/messages` post means is looked up read only, outside the write (`dm_target`)
    target: str | None = thread_id
    found = None
    to_dm = thread_id == DM_ADDRESS
    if to_dm:
        with deps.store.read() as c:
            target = found = dm_target(c, deps.auth, who, body)
    # A room that moved is checked and written as its Home (bot_home_merge.named_home), named before the check.
    if target and not preview:
        target = bot_home_merge.named_home(deps.store, target)
    _delivery_words(body)
    if target and body.to and not preview:
        with deps.store.read() as c:
            threads.require(c, threads.viewer(deps.auth, who), target, write=True)
            _no_task_to(c, target, body)
    if target:
        with _answering(deps, who, body, preview):
            rc = check(deps.store, deps.auth, services(request).rule_check, who, target, body, preview=preview)
    else:  # the poster's first message to that agent: the DM is made with it, only if it goes
        start, rc = dm_start(deps.store, services(request).rule_check, who, body)

    def work(c):
        v = threads.viewer(deps.auth, who)
        destination = (bot_home_merge.home_for(c, target) or target) if preview and target else target
        if to_dm:
            dm_still(c, who, body, found)
        replying = _reply_check(c, deps.auth, who, destination, body) if destination else None
        way, marks = (
            _delivery_refs(c, deps.auth, who, body, destination) if body.delivery and destination else (None, {})
        )
        shared = shared_files(c, request.app.state.files, who, body.attachments)

        def write():
            return threads.post(
                c,
                v,
                destination,
                body.text,
                kind=body.kind,
                refs={**body.refs, **marks} if marks else body.refs,
                parent_message_id=body.parent_message_id,
                to_actor=body.to,
                checked=rc,
                reach=True,
                in_reply_to=replying,
                attachments=shared or None,
                **({"start": start} if start else {}),
            )

        message = typed(c, deps.auth, who, body, write)
        if "id" not in message:  # held: post wrote nothing and answers with the hold
            return message
        out = _thread_message(message)
        out["reply_to"] = threads.reply_quotes(c, v, [out]).get(out["id"])
        return {**out, "sent_as": _sent_as(c, way, message)} if way else out

    with _answering(deps, who, body, preview):
        sent = deps.mutate(request, body, work)
    if body.attachments:
        request.app.state.file_metadata.wake.set()  # a shared picture, video or PDF is queued for its preview
    return sent


@router.post(
    "/api/v2/threads/{thread_id}/messages/dry-run",
    **api_v2(
        "Threads",
        "previewThreadMessage",
        "Check whether a thread message can be posted without sending it",
        ThreadMessagePreview,
        responses={
            "409": error("A company rule would hold the post (rule_held), or the post conflicts with current state"),
            "422": error("Invalid request or rule, including dry_run_attachments when attachments are supplied"),
        },
        idempotency="Not needed: the preview does not save a message or receipt.",
    ),
)
def preview_thread_message(request: Request, deps: Injected, thread_id: str, body: ThreadPost):
    if body.attachments:
        raise Problem("dry_run_attachments", "Check the post without attachments in a dry run", 422)
    request.state.write_preview = True
    return post_message(request, deps, thread_id, body)


@router.patch(
    "/api/v2/messages/{message_id}",
    **api_v2(
        "Threads",
        "editMessage",
        "Edit one's own message in a thread; the search index and the timeline follow",
        "ThreadMessage",
    ),
)
def edit_message(request: Request, deps: Injected, message_id: str, body: MessagePatch):
    """An edit of one's own message. Its new text is checked as `threads_edit` in the message's thread; a held edit
    changes nothing and Send anyway makes it."""
    who = request.state.identity
    viewer = threads.viewer(deps.auth, who)
    with deps.store.read_transaction() as c:
        # Only one's own message one can read is edited: anything else is the 404/403 before any check, so neither
        # the reach check nor the rule check reads (or names who reads) a message hidden from the caller.
        # Writer refusals belong in the mutation transaction; this lookup only checks ownership.
        thread_id = (
            threads._own_say(c, *threads._actor_of(viewer), message_id, check_writer=False).get("conversation_id") or ""
        )
        if thread_id:  # a key in an edit to the Tools owner is refused before the rule check reads it
            secret_drop.refuse(c, threads.thread_row(c, thread_id), who.actor, body.text)
    # A bot's edit that @mentions someone new out of its reach is refused before the rule check spends judgment.
    reach.precheck(deps.store, who, lambda c: reach.check_edit(c, who, message_id, body.text, viewer))
    rc = (
        services(request).rule_check(
            who,
            "threads_edit",
            body.text,
            lambda c: recipients(c, deps.auth, who, thread_id, None),
            "",
            {"message_id": message_id},
            place=thread_place(deps.auth, who, thread_id),
        )
        if thread_id
        else None
    )

    def work(c):
        own = threads._own_say(c, *threads._actor_of(viewer), message_id)
        if body.text in (own.get("body"), org_rule_check.unwarned(own.get("body") or "")):
            # Unchanged words (a warned message's own, without its warning line) are no edit: nothing is checked,
            # saved or asked again, and the message stays as it is.
            return _pages_as_read(c, deps.auth, who, _thread_message(own))
        gate = org_rule_check.apply(
            c,
            rc,
            body.text,
            {"message_id": message_id, "text": body.text},
            audience_now=recipients(c, deps.auth, who, thread_id, None) if rc else None,
        )
        if gate and gate.get("moved"):
            raise Problem("moved", "The thread changed while the edit was checked; send it again", 409, retryable=True)
        if gate and gate.get("held"):
            return org_rule_check.held_answer(c, who, gate, auth=deps.auth)
        reach.check_edit(c, who, message_id, body.text, viewer)
        edited = threads.edit_message(c, viewer, message_id, body.text)
        assert edited is not None  # the message just edited
        rule_breaks.link(c, gate, message=message_id)  # an edit that breaks a Warn rule is asked too
        return {**_pages_as_read(c, deps.auth, who, _thread_message(edited)), **org_rule_check.answer(gate)}

    return deps.mutate(request, body, work)


@router.delete(
    "/api/v2/messages/{message_id}",
    **api_v2("Threads", "deleteMessage", "Delete one's own message in a thread", "ThreadMessageDeleted"),
)
def delete_message(request: Request, deps: Injected, message_id: str):
    who = request.state.identity
    return deps.mutate(
        request, Nothing(), lambda c: threads.delete_message(c, threads.viewer(deps.auth, who), message_id)
    )


@router.post(
    "/api/v2/messages/{message_id}/withdraw",
    **api_v2(
        "Threads",
        "withdrawMessage",
        "Take back the @s of one's own message, once answered elsewhere: it stays in its thread, marked withdrawn, "
        "and leaves every Inbox it was in",
        "ThreadMessage",
    ),
)
def withdraw_message(request: Request, deps: Injected, message_id: str):
    """The author takes back what their message asked of people; as on a task (task_comment_withdraw), only signed in
    as themselves, never through the Assistant or Agent Ops."""
    who = request.state.identity
    if who.via:
        raise Problem("forbidden", "Only a message's author withdraws it, signed in as themselves", 403)

    def work(c):
        withdrawn = threads.withdraw_mentions(c, threads.viewer(deps.auth, who), message_id)
        return _pages_as_read(c, deps.auth, who, _thread_message(withdrawn))

    return deps.mutate(request, Nothing(), work)


def _audit_assistant_thread_read(c, who, thread_id, action, result):
    if who.via == "assistant" and (delegation := H.DELEGATION.get()):
        audit_log.write(
            c,
            who.actor,
            f"thread:{thread_id}",
            None,
            {"action": action, "result": result, "delegation": delegation},
            via=who.via,
        )
    return result


@router.post(
    "/api/v2/threads/{thread_id}/read",
    **api_v2(
        "Threads",
        "markThreadRead",
        "Read up to `seq` in the thread; the highest mark wins, so a device that is ahead keeps its place",
        "ThreadRead",
    ),
)
def read(request: Request, deps: Injected, thread_id: str, body: ReadMark):
    """The viewer has read up to `seq` here. Max wins, so another device that is ahead keeps its mark."""
    who = request.state.identity

    def work(c):
        result = threads.mark_read(c, threads.viewer(deps.auth, who), thread_id, body.seq)
        return _audit_assistant_thread_read(c, who, result["thread_id"], "read", result)

    return deps.mutate(request, body, work)


@router.post(
    "/api/v2/threads/{thread_id}/read-all",
    **api_v2(
        "Threads",
        "markThreadAndSubthreadsRead",
        "Read up to now in the thread and every sub-thread under it",
        "ThreadReadAll",
    ),
)
def read_all(request: Request, deps: Injected, thread_id: str, body: ReadAll | None = None):
    """Read up to now in the thread and every sub-thread under it (`ago_ms`: up to that long ago)."""
    who = request.state.identity
    body = body or ReadAll(ago_ms=None)

    def work(c):
        result = threads.mark_all_read(c, threads.viewer(deps.auth, who), thread_id, ago_ms=body.ago_ms)
        return _audit_assistant_thread_read(c, who, thread_id, "read-all", result)

    return deps.mutate(request, body, work)


@router.post(
    "/api/v2/threads/{thread_id}/members",
    **api_v2(
        "Threads",
        "addThreadMember",
        "Add a member to a thread (its managers); the new member reads up to now, so the backfill is not unread",
        "ThreadMemberChange",
    ),
)
def add_member(request: Request, deps: Injected, thread_id: str, body: MemberAdd):
    who = request.state.identity

    def work(c):
        threads.add_member(c, threads.viewer(deps.auth, who), thread_id, body.actor, role=body.role)
        return {"thread_id": thread_id, "actor": body.actor, "role": body.role}

    return deps.mutate(request, body, work)


@router.delete(
    "/api/v2/threads/{thread_id}/members/{actor:path}",
    **api_v2("Threads", "removeThreadMember", "Remove a member from a thread (its managers)", "ThreadMemberChange"),
)
def remove_member(request: Request, deps: Injected, thread_id: str, actor: str):
    who = request.state.identity

    def work(c):
        threads.remove_member(c, threads.viewer(deps.auth, who), thread_id, actor)
        return {"thread_id": thread_id, "actor": actor, "removed": True}

    return deps.mutate(request, Nothing(), work)


@router.put(
    "/api/v2/threads/{thread_id}/follow",
    **api_v2(
        "Threads",
        "followThread",
        "Follow a thread so its messages reach the viewer (`notify`: live or digest)",
        "ThreadFollow",
    ),
)
def follow(request: Request, deps: Injected, thread_id: str, body: Follow):
    who = request.state.identity
    return deps.mutate(
        request, body, lambda c: threads.follow(c, threads.viewer(deps.auth, who), thread_id, notify=body.notify)
    )


@router.put(
    "/api/v2/threads/{thread_id}/pin",
    **api_v2(
        "Threads",
        "pinThread",
        "Pin a root thread for me; reading it is enough (404 otherwise, 422 for a sub-thread)",
        "ThreadView",
    ),
)
def pin(request: Request, deps: Injected, thread_id: str):
    """Pin a root thread for me. Reading it is enough. The answer is the thread view."""
    who = request.state.identity
    return deps.mutate(request, Nothing(), lambda c: thread_rail.pin(c, threads.viewer(deps.auth, who), thread_id))


@router.delete(
    "/api/v2/threads/{thread_id}/pin",
    **api_v2(
        "Threads",
        "unpinThread",
        "Unpin a root thread for me, a pin for everyone included (for me alone)",
        "ThreadView",
    ),
)
def unpin(request: Request, deps: Injected, thread_id: str):
    """Unpin a root thread for me, over a pin for everyone too. The answer is the thread view."""
    who = request.state.identity
    return deps.mutate(request, Nothing(), lambda c: thread_rail.unpin(c, threads.viewer(deps.auth, who), thread_id))


@router.delete(
    "/api/v2/threads/{thread_id}/follow",
    **api_v2("Threads", "unfollowThread", "Stop following a thread", "ThreadFollow"),
)
def unfollow(request: Request, deps: Injected, thread_id: str):
    who = request.state.identity
    return deps.mutate(request, Nothing(), lambda c: threads.unfollow(c, threads.viewer(deps.auth, who), thread_id))


@router.post(
    "/api/v2/threads/dm",
    **api_v2(
        "Threads",
        "createThreadDm",
        "A DM with these teammates (`members`), the open one or a new one, with an optional first message (`body`); needs Write on each of them, and a bot's or person's first message passes the org rules. A new one with two or more others needs a `title` (422 `name_required`)",
        "ThreadView",
    ),
)
def dm_group(request: Request, deps: Injected, body: DmCreate):
    """A DM with these teammates: the open one with exactly these people, or a new one, with the first message when
    `body` is given. Starting one needs Write on each of them (the reply-back rule applies), as adding them to a
    thread does."""
    who = request.state.identity
    if body.delivery and not body.body:
        raise Problem("delivery", "delivery goes with a first message (body)", 422)
    _delivery_words(body)
    start = {"dm": body.members, "title": body.title}
    if body.body:  # a first message to the Tools owner holding a key makes no DM and reaches no check
        with deps.store.read() as c:
            secret_drop.refuse_start(c, who.actor, body.members, body.body)
    rc = (
        services(request).rule_check(
            who,
            "threads",
            body.body,
            lambda c: org_rule_check.thread_people(c, {"start": start}),
            "",
            {},
            place=lambda c, author, people: org_rule_check.place_for_start(
                c, author, people, audience="personal", members=body.members
            ),
        )
        if body.body
        else None
    )

    def work(c):
        v = threads.viewer(deps.auth, who)
        if not body.body:
            return threads.dm(c, v, body.members, title=body.title)
        # The open DM with these people gets the message, or a new one is made with it: a held message makes none.
        way, marks = (None, {})
        if body.delivery:
            # The open DM with these people, when there is one: a defer while the bot runs there rides along.
            actor = v.actor
            existing = threads._open_dm(c, actor, threads._dm_members_for(c, actor, body.members))
            way, marks = _delivery_refs(c, deps.auth, who, body, thread_id=existing, members=body.members)
        posted = threads.post(c, v, None, body.body, refs=marks or None, checked=rc, start=start, reach=True)
        if "id" not in posted:  # held: no DM is made, its first message is the hold
            return posted
        message = _thread_message(posted)
        if way:
            message = {**message, "sent_as": _sent_as(c, way, posted)}
        return {**threads.get(c, v, posted["conversation_id"]), "message": message}

    return deps.mutate(request, body, work)


@router.put(
    "/api/v2/messages/{message_id}/reactions/{emoji}",
    **api_v2(
        "Threads",
        "reactToMessage",
        "Add my reaction to a message I read (the same emoji twice is one); answers the message's reactions",
        "ThreadReactions",
    ),
)
def react(request: Request, deps: Injected, message_id: str, emoji: str):
    """My reaction on a message I read (the same emoji twice is one). Answers the message's reactions."""
    who = request.state.identity
    return deps.mutate(
        request, Nothing(), lambda c: threads.react(c, threads.viewer(deps.auth, who), message_id, emoji)
    )


@router.delete(
    "/api/v2/messages/{message_id}/reactions/{emoji}",
    **api_v2(
        "Threads",
        "unreactToMessage",
        "Remove my reaction from a message (a no-op without one); answers the message's reactions",
        "ThreadReactions",
    ),
)
def unreact(request: Request, deps: Injected, message_id: str, emoji: str):
    """Removes my reaction (a no-op without one). Answers the message's reactions."""
    who = request.state.identity
    return deps.mutate(
        request, Nothing(), lambda c: threads.unreact(c, threads.viewer(deps.auth, who), message_id, emoji)
    )


@router.post(
    "/api/v2/threads/{thread_id}/open-earlier",
    **api_v2(
        "Threads",
        "openEarlierMessages",
        "A manager of a bot opens its Home's earlier shared-room messages to the Home's readers; a bot's Home only (422 otherwise), managers only (403)",
        "ThreadEarlier",
    ),
)
def open_earlier(request: Request, deps: Injected, thread_id: str):
    """A manager of a bot opens its Home's earlier shared-room messages to the Home's readers. Only a bot's Home has
    them (422 otherwise); a viewer who may not manage the bot gets 403 from the service."""
    who = request.state.identity

    def work(c):
        v = threads.viewer(deps.auth, who)
        row = threads.get(c, v, thread_id)
        owner = str(row.get("owner_id") or "")
        if row.get("audience") != "home" or not owner.startswith("bot:"):
            raise Problem("home", "Only a bot's Home has earlier messages to open", 422)
        return threads.open_earlier_messages(c, v, owner[4:])

    return deps.mutate(request, Nothing(), work)


@router.post(
    "/api/v2/uploads/threads/{thread_id}/messages",
    **api_v2(
        "Threads",
        "uploadThreadMessage",
        "A person's or a bot's message with files in a thread (multipart: text, titles and the files, `attachments` and `in_reply_to` as a post takes them); each file is linked to the message, under the chat upload limit",
        "ThreadUploaded",
        openapi_extra=upload_contract(ThreadUpload),
    ),
)
@api_routing.guarded(body_limit=THREAD_MESSAGE_UPLOAD)
async def thread_upload(request: Request, deps: Injected, thread_id: str):
    """A person's or a bot's message with files in a thread, stored as a chat's files are: each one linked to the
    message, under the same upload limit. Who may post is checked and the rule check runs before any byte is stored."""
    from .blobs import register
    from .media import message_rule_text, write_upload

    who = request.state.identity
    if who.role not in ("owner", "human", "bot"):
        raise Problem("identity", "A person or a bot posts files to a thread", 403)
    to_dm = thread_id == DM_ADDRESS
    # the Home, before the check; a `/threads/dm/messages` upload's DM is looked up read only in `admit`
    target: str | None = None if to_dm else await asyncio.to_thread(bot_home_merge.named_home, deps.store, thread_id)
    checked = {}

    def admit(body, files):
        nonlocal target
        _delivery_words(body)
        page_owners.check_from({"from_page": body.from_page})
        if to_dm:
            # the DM and the right to write in it, read in one snapshot, before any byte is taken
            with deps.store.read_transaction() as c:
                found = checked["found"] = dm_target(c, deps.auth, who, body)
                if found:
                    threads.require(c, threads.viewer(deps.auth, who), found, write=True)
            target = bot_home_merge.named_home(deps.store, found) if found else None
        else:
            with deps.store.read() as c:
                threads.require(c, threads.viewer(deps.auth, who), target, write=True)
                _no_task_to(c, target, body)
        judged = checked["judged"] = message_rule_text(body.text, files)
        rule_check = services(request).rule_check
        if to_dm and not target:  # the first message makes this DM only if it goes
            checked["start"], checked["rc"] = dm_start(deps.store, rule_check, who, body, judged=judged)
        else:
            checked["rc"] = check(deps.store, deps.auth, rule_check, who, target, body, judged=judged)

    body, uploads = await request.app.state.uploads.form(request, ThreadUpload, admit)
    if not body.text.strip() and not uploads and not body.attachments:
        raise Problem("empty", "A message needs text or a file", 422)

    def work(c):
        v = threads.viewer(deps.auth, who)
        if to_dm:
            dm_still(c, who, body, checked.get("found"))
        start = checked.get("start")
        replying = _reply_check(c, deps.auth, who, target, body) if target else None
        way, marks = _delivery_refs(c, deps.auth, who, body, target) if body.delivery and target else (None, {})
        items = [register(c, who, **upload) for upload in uploads]
        for index, item in enumerate(items):
            caption = body.titles[index] if index < len(body.titles) else ""
            item["title"] = caption or item["name"]
        items += shared_files(c, request.app.state.files, who, body.attachments)
        posted = threads.post(
            c,
            v,
            target,
            body.text,
            kind=body.kind,
            to_actor=body.to,
            refs={**marks, **({"from_page": body.from_page} if body.from_page else {})} or None,
            parent_message_id=body.parent_message_id,
            checked=checked["rc"],
            judged=checked["judged"],
            attachments=items or None,
            in_reply_to=replying,
            **({"start": start} if start else {}),
        )
        if "id" not in posted:  # held: its files are in the hold's replay, linked when it is released
            return posted
        message = _thread_message(H.message(c, posted["id"]))
        assert message is not None  # the message just posted
        if posted.get("warnings"):
            message["warnings"] = posted["warnings"]  # the reload keeps what the post told its writer
        message["reply_to"] = threads.reply_quotes(c, v, [message]).get(message["id"])
        if way:
            message = {**message, "sent_as": _sent_as(c, way, posted)}
        return {"thread": threads.get(c, v, message["conversation_id"]), "message": message}

    sent = await asyncio.to_thread(write_upload, deps.store, request, body, uploads, work)
    request.app.state.file_metadata.wake.set()  # its pictures, videos and PDFs are queued for their previews
    return sent


def message_sender(app, auth, may_reference, routed_message, visual_view):
    def check_refs(c, who, refs):
        # Validate referenced objects rather than trusting an arbitrary ID in a payload.
        H.check_message_refs(refs)
        for kind, values in refs.items():
            if kind in ("task", "task_id"):
                # One task id, or a list of them (bots send `task:<id>` as a list); each must be one the caller can read.
                # Anything else is refused here, before a SQL bind of it could fail.
                items = values if isinstance(values, list) else [values]
                if any(value and not isinstance(value, str) for value in items):
                    raise Problem("reference", "A task reference is a task id or a list of task ids", 422)
                for value in items:
                    if value:
                        auth.task(c, who, value)
            elif kind == "voice":
                # Said aloud in a bot's voice mode: the runner asks for a short spoken answer first.
                if values is not True:
                    raise Problem("reference", "voice is true or absent", 422)
            elif kind == "automation":
                # A chat about one automation (Agent Ops edits the one a person has open): the caller must be able to see it.
                if not may_reference(c, who, values):
                    raise Problem("reference", "Unknown automation", 422)
            elif kind == "automations_filter":
                # What the Automations page shows (range, tab, filters), so Agent Ops answers about that view; only words
                # the asker typed or picked, never another person's data.
                if not isinstance(values, dict) or len(json.dumps(values)) > 2000:
                    raise Problem("reference", "automations_filter is a small object", 422)
            elif kind == "shows":
                # A Connect card the reader acts on in place (backend/connect_cards.py): only the cards it names.
                # A mail setup's card too, for a setup its sender may read (Mail's mail_setup.may_show).
                connect_cards.check(values, lambda sid: channel_hooks.mail().may_show_setup(c, auth, who, sid))
            elif kind != "turn_id":
                raise Problem("reference", f"Unsupported reference kind: {kind}", 422)

    def named_destination(c, who, body, create=True):
        return recipient_gate.named_destination(c, who, body, auth, create=create)

    def send(c, who, body, prepared=None, resolved_destination=False):
        """`resolved_destination`: `body` is the caller's own copy, its room named in this transaction (message_write)."""
        if not resolved_destination:
            body = routed_message(c, who, body)
        check_refs(c, who, body.refs)
        body = recipient_gate.require_recipient(
            c, who, body.to, body=body, auth=auth, resolved_destination=resolved_destination
        )
        to, refs, conversation_id, way = body.to, body.refs, body.conversation_id, body.delivery
        # A mail setup's card Tico already posted to them is not shown to them twice.
        refs = connect_cards.without_posted(refs, lambda sid: channel_hooks.mail().has_setup_card(c, sid, to))
        # A message to an agent in a task's own thread is that agent's session message, as the task's route writes one
        # (task_comments_routes.session_target): a person must be one who may direct the task, and it is stamped.
        # Send anyway's replay writes through here too.
        session = _task_session(c, who, conversation_id, to)
        # Ride-along: a defer while the bot has a turn going in this chat goes in right after that turn.
        if (
            way == "defer"
            and to.startswith("bot:")
            and who.role != "bot"
            and conversation_id
            and delivery.running_in_session(c, H.actor_id(to), [conversation_id])
        ):
            way = "queue"
        if to.startswith("bot:") and way == "queue":
            refs["delivery"] = "queue"  # after the bot's running turn, not into it (execution.inputs)
        if to.startswith("bot:") and way == "defer":
            refs["quiet"] = True  # no job: the session's next turn, or its deadline, takes it
        with H.session_of(session, who.actor):
            message = H.say(
                c,
                who.actor,
                to,
                body.text,
                conversation_id=conversation_id,
                kind=body.kind,
                refs=refs,
                in_reply_to=body.in_reply_to,
                wait_s=body.wait_s,
                turn_post=True,
            )
        recipient_gate.require_recipient(c, who, to, body=body, auth=auth, delivered=message)
        from . import task_effects

        message = task_effects.remember_assistant_reply(c, who, message, watch=body.watch, delegate=True)
        due = None
        if to.startswith("bot:") and way == "defer":
            if who.role == "bot":
                # A bot's deferred message rides with the recipient's next run of any kind, as a waiting
                # bot-to-bot message does: its own DM may not see another turn.
                task_ref = H._task_ref(refs.get("task"))
                held_note = bot_to_bot.hold(c, message, H.task_untagged(c, task_ref) if task_ref else None)
                due = delivery.defer(c, to, "note", held_note["id"], defer_for=body.defer_for)
            else:
                due = delivery.defer(
                    c,
                    to,
                    "message",
                    message["id"],
                    conversation_id=message["conversation_id"],
                    defer_for=body.defer_for,
                )
        from .chat_goals import current as current_chat_goal

        said = message.get("warnings")  # what the send told its writer, kept across the reloads below
        goal = current_chat_goal(c, message["conversation_id"])
        added, report = {}, None
        if goal and goal["status"] == "active":
            added["goal_context"] = {"id": goal["id"], "updated_at": goal["updated_at"]}
        if body.attachments:
            # The visuals go on the message it was sent as: versions of files in this conversation (backend/visuals.py).
            added["attachments"], report = visuals.attach(
                c,
                who,
                app.state.files,
                app.state.blobs,
                body.attachments,
                conversation_id=message["conversation_id"],
                prepared=prepared,
            )
        if added:
            # Added to the stored references, so the marks H.say set (a bot_to_bot hold, quiet) stay (Dev 328).
            stored = {**(message.get("refs") or {}), **added}
            c.execute("UPDATE messages SET refs=? WHERE id=?", (encode(stored), message["id"]))
            message = H.message(c, message["id"])
            assert message is not None  # the message just stored
            if body.attachments:
                message = {**visual_view(c, who, [message])[0], "visuals": report}
            H.held_queue_recheck(c, message["id"])
            if said:
                message = {**message, "warnings": said}
        # An onboarding bot starts only a person's message or its manager's; anyone else's waits for it to be Active.
        if note := (
            H.held_note(c, to, message)
            or usage_limits.warning(c, to)
            or holds.warning(c, to)
            or (None if H.is_human(who.actor) else H.setup_hold(c, to, who.actor))
        ):
            message = {**message, "warning": note}
        if held := bot_to_bot.held_reason(message):
            message = {**message, "woke": False, "held": held}
            way = "defer"
        if to.startswith("bot:"):
            message = {**message, "sent_as": delivery.sent_as(way or "steer", due)}
        return message

    return named_destination, send


@dataclass(frozen=True)
class MessageServices:
    """What the message routes take beyond Deps, one set per app: the closures `messages` builds and the services
    create_app passed it."""

    chat_place: Callable[..., Any]
    message_checks: Callable[..., Any]
    message_write: Callable[..., Any]
    named_destination: Callable[..., Any]
    rule_message_place: Callable[..., Any]
    saved_retry: Callable[..., Any]
    visual_view: Callable[..., Any]


def message_services(request: Request) -> MessageServices:
    return request.app.state.thread_api_messages


messages_router = api_routing.router()


def _destination_room(c, auth, who, body, named_destination):
    """Read-only lookup of the conversation `body` will land in (for `visuals.prepare`), or "" when none exists yet."""
    cid = named_destination(c, who, body, create=False)
    if cid:
        return cid
    from .shared_bots import route as shared_route

    target = auth.target(c, who, body.to)
    if target.startswith("bot:"):
        target = shared_route(c, who.actor, target)
    kind = "notice" if body.kind == "notice" else "chat"
    if H.is_human(who.actor) and H.is_human(target):
        return threads._open_dm(c, who.actor, [target]) or ""
    if home := H.chat_home(c, who.actor, target, kind, create=False):
        return home
    want = {who.actor, target}
    for row in c.execute(
        "SELECT id, participants FROM conversations WHERE kind=? AND closed_at IS NULL AND task_id IS NULL "
        "ORDER BY COALESCE(last_message_at, created_at) DESC LIMIT 200",
        (kind,),
    ):
        if set(H._json(row["participants"], []) or []) == want:
            return row["id"]
    return ""


@messages_router.post(
    "/api/v2/messages",
    **api_v2(
        "Conversations",
        "sendMessage",
        "Send a message to a person or bot",
        Message,
        responses={"422": ASK_REFUSED},
    ),
)
def say(request: Request, deps: Injected, body: M.MessageCreate):
    s = message_services(request)
    who = request.state.identity
    request.state.write_preview = body.dry_run
    if body.dry_run and body.attachments:
        raise Problem("dry_run_attachments", "Check the message without attachments in a dry run", 422)
    with _answering(deps, who, body, body.dry_run):
        rc = s.message_checks(who, body, retry=None if body.dry_run else s.saved_retry(request, who))

    with (
        _answering(deps, who, body, body.dry_run),
        visuals.preparing(
            deps.store,
            who,
            request.app.state.files,
            request.app.state.blobs,
            body.attachments,
            resolve_conversation=lambda c: _destination_room(c, deps.auth, who, body, s.named_destination),
            request=request,
            skip=bool(rc and org_rule_check.holds(rc)),
        ) as prepared,
    ):
        return deps.mutate(
            request,
            body,
            lambda c: typed(c, deps.auth, who, body, lambda: s.message_write(c, who, body, rc, prepared=prepared)),
        )


@messages_router.get("/api/v2/messages/{mid}", **api_v2("Conversations", "getMessage", "One message", Message))
def message(request: Request, deps: Injected, mid: str):
    with deps.store.read() as c:
        row = H.message(c, mid)
        if not row or row.get("deleted_at"):
            raise Problem("not_found", "Message not found", 404)
        who = request.state.identity
        require_message_read(c, deps.auth, who, row)
        from . import channel_hooks

        row["sender_can_approve_send"] = channel_hooks.mail().message_sender_can_approve_send(c, deps.auth, row)
        return message_services(request).visual_view(c, who, [row])[0]


@messages_router.post(
    "/api/v2/chat/{bot}",
    **api_v2("Conversations", "chatWithBot", "Send a message to a bot (opens the chat if needed)", ChatResult),
)
def chat(request: Request, deps: Injected, bot: str, body: M.ChatCreate):
    s = message_services(request)
    who = request.state.identity
    with deps.store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    # A person's message in their direct chat: a new topic clears the session first (backend/topic_change.py).
    topic = topic_check(request, deps, who, bot, body)
    sent = M.MessageCreate(
        to="bot:" + bot,
        watch=body.watch,
        text=body.text,
        refs=body.refs,
        command=body.command,
        attachments=body.attachments,
        delivery=body.delivery,
        defer_for=body.defer_for,
    )
    # A bot's message here is a message like any other: the same checks and write as `/messages`, held or warned
    # the same way, and replayed by Send anyway as one.
    rc = s.message_checks(who, sent, retry=s.saved_retry(request, who), place=s.chat_place(who, bot))

    def work(c, prepared):
        cleared = topic_change.apply(c, deps.settings, who, bot, topic)
        message = typed(c, deps.auth, who, sent, lambda: s.message_write(c, who, sent, rc, prepared=prepared))
        if "id" not in message:
            return message  # held by an org rule: the answer is the hold alone, and nothing was sent
        # What the check tells the sender (a warning) rides beside the message, not in it.
        extra = {k: message.pop(k) for k in ("rule_warning",) if k in message}
        if cleared:
            message = topic_change.record(c, who, message, topic)
            assert message is not None  # the message the topic change recorded
        request.app.state.onboarding.start_setup(c, who, bot)
        return {"conversation": H.conversation(c, message["conversation_id"]), "message": message, **extra}

    with visuals.preparing(
        deps.store,
        who,
        request.app.state.files,
        request.app.state.blobs,
        sent.attachments,
        resolve_conversation=lambda c: _destination_room(c, deps.auth, who, sent, s.named_destination),
        request=request,
        skip=bool(rc and org_rule_check.holds(rc)),
    ) as prepared:
        return deps.mutate(request, body, lambda c: work(c, prepared))


def topic_check(request, deps, who, bot, body):
    """The topic check's outcome for a person's chat message, or None: not a person, a retried request (its first
    try already decided), a bot whose chat is another's (a shared or the Assistant's), or a send the check never
    looks at (`topic_change.considered`: a command, a task chat's, or one carrying files)."""
    if who.role not in ("owner", "human") or who.via:
        return None
    key, path = request.headers.get("idempotency-key"), request.url.path
    if not key:
        return None

    def admit(c):  # read with the gate, inside the check's time budget
        from .shared_bots import route

        if c.execute(
            "SELECT 1 FROM idempotency WHERE binding IS NULL AND actor=? AND operation=? AND key=?",
            (who.actor, path, key),
        ).fetchone():
            return False
        target = H.actor_id(route(c, who.actor, "bot:" + bot))
        return target == bot and bot != deps.settings.assistant_bot and views.may_chat(c, deps.auth, who, bot)

    return topic_change.check(deps.store, request.app.state.judge, who, bot, body, admit, uploads=())


def messages(
    app,
    auth,
    chat_place,
    home_place,
    may_edit_routines,
    mutate,
    named_destination,
    onboarding,
    owner_only,
    rule_check,
    rule_message_audience,
    rule_message_place,
    saved_retry,
    send,
    settings,
    store,
    visual_view,
):
    """The message routes' services and the closures other routes write a message through (returned, and handed to
    updates_routes): built once an app, in create_app. Its routes (`messages_router`) are added here, before
    updates_routes adds its own, where they always were."""

    def routed_message(c, who, body):
        return body.model_copy(deep=True)

    def message_write(c, who, body, rc=None, files=None, prepared=None):
        """One message, as every route that sends one writes it (`/messages`, a conversation's `/messages`) and Send
        anyway replays it: the org rule check's verdict, then the send. A hold names the audience the
        check read, so the audience is read again here, inside the write: a caller who lost access gets 404, and an
        audience that moved since the check is checked again (409)."""
        body = routed_message(c, who, body)
        body.conversation_id = named_destination(c, who, body)
        audience = rule_message_audience(c, who, body) if rc is not None else None
        if (
            who.role == "bot"
            and ("turn_id" in body.refs or body.in_reply_to)
            and rc
            and "outcome" in rc
            and org_rule_check.holds(rc)
        ):
            recipient_gate.require_recipient(c, who, body.to, body=body, auth=auth, resolved_destination=True)
        replay = {"body": body.model_dump(mode="json", by_alias=True), **({"files": files} if files else {})}
        rule = org_rule_check.apply(c, rc, body.text, replay, audience_now=audience)
        if rule and rule.get("moved"):
            raise Problem(
                "moved", "The conversation changed while the message was checked; send it again", 409, retryable=True
            )
        if rule and rule.get("held"):
            return org_rule_check.held_answer(c, who, rule, auth=auth)
        sent = body.model_copy(update={"text": org_rule_check.warned_text(rule, body.text)}) if rule else body
        message = send(c, who, sent, prepared=prepared, resolved_destination=True)
        rule_breaks.link(c, rule, message=str(message.get("id") or ""))
        return {**message, **org_rule_check.answer(rule)}

    def personal_chat_bot(c, who, to):
        from .shared_bots import route as shared_route

        actor = auth.target(c, who, to)
        if not actor.startswith("bot:"):
            return None
        target = H.actor_id(shared_route(c, who.actor, actor))
        if target == settings.assistant_bot or (
            rooms.thread_mode(c, target) == rooms.SHARED and rooms.shared_member(c, auth, who.actor, target)
        ):
            return None
        return target

    def message_rule_place(who, body, place):
        return org_rule_check.bot_asks(
            who,
            place or rule_message_place(who, body),
            lambda c: org_rule_check.addresses_person(c, who.actor, body.conversation_id, body.text),
        )

    def message_reach(c, who, body):
        return reach.check(
            c,
            who,
            auth.target(c, who, body.to),
            "chat",
            conversation_id=body.conversation_id,
            task_id=H.refs_task_id(body.refs),
            in_reply_to=body.in_reply_to,
        )

    def preview_message_checks(who, body, place, operation):
        with store.rehearsal() as c:
            if body.conversation_id or not H.is_human(who.actor):
                body.conversation_id = named_destination(c, who, body)
            elif str(body.to).lower() != "assistant" and (target := personal_chat_bot(c, who, body.to)):
                home = bot_home_merge.home_for_chat(c, who.actor, target)
                if home and place is None:
                    place = home_place(home)
            reach.precheck_in(c, who, lambda c: message_reach(c, who, body))
            audience, where = _snapshot_rule_route(
                c,
                who,
                lambda c: rule_message_audience(c, who, body),
                message_rule_place(who, body, place),
                settings.assistant_bot,
            )
        return rule_check(who, operation, body.text, audience, place=where)

    def message_checks(who, body, retry=False, place=None, operation="message"):
        """The rule check of one message, outside the write (none for a saved retry, `retry`: `mutate` replays its
        answer without the write). `place`: the message's place when the route does not name a conversation
        (`rule_message_place`)."""
        if retry:
            return None
        with store.read() as c:
            body = routed_message(c, who, body)
            if operation == "message" and H.is_bot(who.actor) and is_probe_text(body.text):
                # Preserve the hidden recipient or conversation's usual refusal before validating the text.
                rule_message_audience(c, who, body)
                reject_probe(who, body.text)
        if body.dry_run:
            return preview_message_checks(who, body, place, operation)
        if body.conversation_id:
            # A reply to a room that moved names its Home for every check below (backend/bot_home_merge.py); the sender's
            # attempt, a private run's, still decides what the Home allows. A room whose Home is archived gets the bot's
            # Home made here, before the checks, as the implicit path does, so the checks see where the words would land.
            with store.read() as c:
                make = bot_home_merge.home_missing(c, body.conversation_id)
                if not make:
                    body.conversation_id = named_destination(c, who, body, create=False)
            if make:
                with store.transaction() as c:
                    body.conversation_id = named_destination(c, who, body)
        elif not H.is_human(who.actor):
            # A bot's message to a person that names no room goes to the person's chat Home (hubdb.chat_home). The checks
            # must see that Home: it is made here if the bot has none open (an archived one), so a private run's words
            # cannot reach a Home the checks never named. Only making it takes the write lock.
            to, make = str(body.to), False
            if to.lower() != "assistant" and not to.startswith("bot:"):
                with store.read() as c:
                    to = to if to.startswith("human:") else auth.target(c, who, to)
                    if H.is_human(to) and body.kind != "notice":
                        body.conversation_id = H.chat_home(c, who.actor, to, create=False)
                        make = not body.conversation_id and bot_home_merge.chat_home_missing(c, to, who.actor)
            if make:
                with store.transaction() as c:
                    body.conversation_id = named_destination(c, who, body)
        elif str(body.to).lower() != "assistant":
            # A person's message to a bot that names no room is written to the bot's personal room (rooms.chat_room), which
            # is the chat's Home once the bot's chats have moved (rooms.personal_room). The recipient is resolved as the
            # write resolves it (auth.target: `bot:<slug>`, a bare slug or an id), so every spelling of one bot gets the same
            # Home. The checks name that Home too, so `where: thread:<home>` sees it, and it is made first when archived, as
            # the write would make it. A shared bot's shared room is not a Home: a member's message there is checked where it
            # is written. The Assistant's own room is not a Home either (send routes it apart).
            with store.read() as c:
                target = personal_chat_bot(c, who, body.to)
                make = target and bot_home_merge.chat_home_missing(c, who.actor, target)
                home = None if make or not target else bot_home_merge.home_for_chat(c, who.actor, target, create=False)
            if make:
                with store.transaction() as c:
                    home = bot_home_merge.home_for_chat(c, who.actor, target)
            if home and place is None:
                place = home_place(home)
        reach.precheck(store, who, lambda c: message_reach(c, who, body))
        return rule_check(
            who,
            operation,
            body.text,
            lambda c: rule_message_audience(c, who, body),
            place=message_rule_place(who, body, place),
        )

    def rule_message_replay_prepare(store, bot, replay):
        held_body = M.MessageCreate.model_validate(replay["body"])
        return visuals.prepare(
            store,
            bot,
            app.state.files,
            app.state.blobs,
            held_body.attachments,
            resolve_conversation=lambda c: _destination_room(
                c, auth, bot, routed_message(c, bot, held_body), named_destination
            ),
        )

    @org_rule_check.replayer("message", prepare=rule_message_replay_prepare)
    def rule_replay_message(c, bot, hold, replay, prepared, gate=None):
        # `send` checks the destination as the bot and its run (task_privacy.require_destination).
        return message_write(
            c,
            bot,
            M.MessageCreate.model_validate(replay["body"]),
            org_rule_check.decided(gate),
            prepared=prepared if isinstance(prepared, visuals.PreparedVisuals) else None,
        )

    def chat_upload_checks(request, who, bot, sent):
        """The checks of a person's chat message with files, outside the write: `message_checks` under its own operation,
        so Send anyway replays the files with the message (`chat_upload_write`)."""
        return message_checks(
            who, sent, retry=saved_retry(request, who), place=chat_place(who, bot), operation="chat_upload"
        )

    def chat_upload_write(c, who, bot, sent, rc, uploads, titles):
        """One chat message with files, as the route and Send anyway write it: the message (`message_write`: the verdict,
        then the send), then its files on it. Held, the message and its files wait in the hold; `uploads` are the
        files' digests, sizes and names, whose bytes were kept before the check."""
        message = message_write(c, who, sent, rc, {"uploads": uploads, "titles": list(titles or [])})
        if "id" not in message:
            return message
        extra = {k: message.pop(k) for k in ("rule_warning",) if k in message}
        return {
            "conversation": H.conversation(c, message["conversation_id"]),
            "message": app.state.uploads.attach(c, who, bot, message, uploads, titles),
            **extra,
        }

    def rule_chat_upload_audience(c, who, replay):
        return rule_message_audience(c, who, M.MessageCreate.model_validate(replay["body"]))

    @org_rule_check.replayer("chat_upload", audience=rule_chat_upload_audience)
    def rule_replay_chat_upload(c, who, hold, replay, prepared, gate=None):
        sent = M.MessageCreate.model_validate(replay["body"])
        files = replay.get("files") or {}
        return chat_upload_write(
            c,
            who,
            sent.to.removeprefix("bot:"),
            sent,
            org_rule_check.decided(gate),
            files.get("uploads") or [],
            files.get("titles") or [],
        )

    def checked_write(request, body, who, operation, output, audience, write, replay, obj="", context=None):
        """A bot's write through the org rule check (backend/org_rule_check.py), for routes with no checks of their
        own: the check outside the transaction, its verdict inside. `write(c, gate)` is the normal write (a warned
        one puts `org_rule_check.warned_text(gate, text)` on the recipient's copy); held, nothing is written."""
        rc = rule_check(who, operation, output, audience, obj, context)

        def work(c):
            gate = org_rule_check.apply(c, rc, output, replay)
            if gate and gate.get("held"):
                return org_rule_check.answer(gate)
            out = write(c, gate)
            return {**out, **org_rule_check.answer(gate)} if isinstance(out, dict) else out

        return mutate(request, body, work)

    def say_as_called(request, body):
        """`POST /api/v2/messages` for a route that sends its message as that route does (Slack's `send_message`)."""
        return say(request, deps_of(request), body)

    app.state.thread_api_messages = MessageServices(
        chat_place=chat_place,
        message_checks=message_checks,
        message_write=message_write,
        named_destination=named_destination,
        rule_message_place=rule_message_place,
        saved_retry=saved_retry,
        visual_view=visual_view,
    )
    api_routing.include(app, messages_router)  # before updates_routes' routes, as they always were
    updates_routes.wire(
        app,
        may_edit_routines=may_edit_routines,
        message_checks=message_checks,
        message_write=message_write,
        owner_only=owner_only,
        rule_check=rule_check,
        rule_message_audience=rule_message_audience,
    )
    api_routing.include(app, updates_routes.router)
    api_routing.include(app, live_routes.router)  # between the update routes and a conversation's /messages
    api_routing.include(app, updates_routes.late_router)
    return chat_upload_checks, chat_upload_write, checked_write, routed_message, say_as_called
