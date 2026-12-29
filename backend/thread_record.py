# pyright: strict
"""C2 and C3, writing: `stamp` marks a message before hubdb._write_message inserts it (restricted or not), and `record`
runs after it: mentions and their names, who the message reaches and at what mode (`plan`, `deliver`), each person's and
bot's delivery row, the solicited check, a bot's wake (a carrier notice and its notes, `wake_mode`, `notes_for_run`) and
the widening an @mention on a private task causes (`widen`).

Split out of threads.py, which re-exports every name here, so `threads.record` and `from .threads import ...` callers
are unchanged. This module imports nothing from threads at load, so threads can import it; it reaches threads' names
(its own moved ones too) through `_T()` when it runs, typed as the threads module itself, so a test that patches
`threads._insert_delivery` patches every caller. The contract is docs/dev/threads-contract.md.
"""

import json
import re
from collections.abc import Iterable
from typing import Any, cast

from . import read_cache
from .thread_narrow import got, has
from .store import H, Problem

# What threads re-exports: the private ones too, which threads itself and its callers use.
__all__ = [
    "NESTED_REF_KEYS",
    "_REFERENCE",
    "_ref_strings",
    "restricted_for",
    "_plain_parent",
    "stamp",
    "_refs_of",
    "record",
    "_record",
    "widen",
    "_widens",
    "reply_mention",
    "with_reply_mention",
    "reaches",
    "FOLLOWS",
    "_follow",
    "mentions",
    "mention_names",
    "_writable",
    "_named_recipient",
    "_require_agent_write",
    "agent_handle",
    "mentioned_people",
    "names",
    "_bot_names",
    "_spot",
    "_cause",
    "_is_backfill",
    "never_wakes",
    "system_line",
    "message_way",
    "plan",
    "plan_defer_for",
    "_follower_rows",
    "deliver",
    "_defer",
    "_replied_author",
    "deliver_to_people",
    "_deliver_person",
    "WAY_KEYS",
    "PRIMARY_MARKS",
    "named_way",
    "_judged",
    "_deliver_bot",
    "_reachable",
    "solicited",
    "_answers",
    "unsolicited_today",
    "_dm_members",
    "legacy_participants",
    "_sub_thread_posters",
    "_outside",
    "_insert_delivery",
    "wake_mode",
    "NO_WAKE_REF_KEYS",
    "quiet_notice",
    "carrier_current",
    "source_readable",
    "still_addressed",
    "note_wake",
    "replace_note_wake",
    "_notes_wait_in",
    "moot_delivery",
    "note_readable",
    "revalidate_notes",
    "_bots_only_room",
    "_note_source",
    "_source_private",
    "note_fits_run",
    "notes_for_run",
    "wake_note_threads",
    "note_source_shown",
    "_run_session",
    "_carrier",
    "_defer_note",
]


def _T():  # typed by inference as the threads module itself, so moved code is checked against it
    from . import threads

    return threads


# ----------------------------------------------------------------------------- writing: stamp and record
# Safe keys whose value may be one level of structure (the rest are plain values): what threads itself writes.
NESTED_REF_KEYS = ("origin", "mentions", "warnings")
_REFERENCE = re.compile(r"^task:|#/task/|/tasks/")


def _ref_strings(refs: Any) -> list[str] | None:
    """Every string under `refs`, or None when its shape is not one threads knows to be harmless: a key outside
    SAFE_REF_KEYS, or structure anywhere but one level under NESTED_REF_KEYS (warnings: a list of flat objects)."""
    T = _T()
    if refs in (None, "", {}):
        return []
    if not isinstance(refs, dict):
        return None
    out: list[str] = []

    def flat(value: Any, depth: int) -> bool:
        if isinstance(value, str):
            out.append(value)
            return True
        if value is None or isinstance(value, (bool, int, float)):
            return True
        if depth <= 0:
            return False
        items = cast(
            Iterable[Any] | None,
            value.values() if isinstance(value, dict) else value if isinstance(value, list) else None,
        )
        return items is not None and all(flat(v, depth - 1) for v in items)

    for key, value in cast(dict[str, Any], refs).items():
        if key == "from_page":
            # the page it was written on (backend/page_owners.py check_from): a page key, its name and at most a pointer
            # {kind, id} with no words, which the runner reads under its own rights: nothing here to hide per message
            continue
        if key not in T.SAFE_REF_KEYS:
            return None
        depth = 2 if key == "warnings" else 1 if key in T.NESTED_REF_KEYS else 0
        if not flat(value, depth):
            return None
    return out


def restricted_for(conv: Any, refs: Any, in_reply_to: Any, attachments: bool | None = False, c: Any = None) -> int:
    """1 when the message needs the per-message check: a reply to anything but a plain message (`_plain_parent`), files,
    a task or meeting thread, or refs that are not plainly harmless (an unknown key or shape, a string that names a
    task, or with `c`, any task's id), the same nested walk the per-message check makes (task_privacy.message_tasks)."""
    T = _T()
    if attachments or (in_reply_to and not T._plain_parent(c, in_reply_to)):  # pyright: ignore[reportPrivateUsage]
        return 1
    if conv and (T.audience_of(conv) in ("task", "meeting") or conv.get("task_id")):
        return 1
    strings = T._ref_strings(refs)  # pyright: ignore[reportPrivateUsage]
    if strings is None or any(T._REFERENCE.search(x) for x in strings):  # pyright: ignore[reportPrivateUsage]
        return 1
    if c is not None and strings:
        from . import task_privacy

        if task_privacy.references(c, list(strings)):  # pyright: ignore[reportUnknownMemberType]
            return 1
    return 0


def _plain_parent(c: Any, message_id: Any) -> bool:
    """Whether a reply's parent is a plain message (restricted 0, no shared-room history): the reply's provenance walk
    (task_privacy.message_tasks) finds nothing there, so a reply in its thread is read as any message is."""
    if c is None:
        return False
    row = c.execute("SELECT restricted, legacy_audience, deleted_at FROM messages WHERE id=?", (message_id,)).fetchone()
    return bool(row) and row[0] == 0 and row[1] is None and row[2] is None


def stamp(c: Any, row: Any, conv: Any, refs: Any):
    """Before hubdb._write_message inserts `row`: origin, revision 0 and the restricted flag. The seq and the
    thread's counters come from the insert trigger."""
    T = _T()
    posting = T.POSTING.get()  # read once: nothing below sets it (only `_post` does, around the whole write)
    origin = (posting.get("origin") if posting else None) or {}
    row["origin_id"] = str(origin.get("origin_id") or "") or T.mint_origin(c)
    row["revision"] = int(origin.get("revision") or 0)
    row["restricted"] = T.restricted_for(
        conv, refs, row.get("in_reply_to"), posting.get("attachments") if posting else None, c
    )
    if row["restricted"] and row.get("in_reply_to"):
        from .live_privacy import sources  # pyright: ignore[reportUnknownVariableType]

        # A reply can outlive the source's refs after the thread's retention sweep.
        meetings = sources(c)
        inherited: set[Any]
        try:
            inherited = cast(set[Any], meetings.message(H.message(c, row["in_reply_to"], include_deleted=True)))  # pyright: ignore[reportUnknownMemberType]
        except Problem:
            # The read gate refuses ancestry that exceeds its depth limit or cannot be resolved.
            inherited = set()
        if inherited:
            stored = T._refs_of(row)  # pyright: ignore[reportPrivateUsage]
            stored["live_meetings"] = sorted(inherited | cast(set[Any], meetings.references(stored)))  # pyright: ignore[reportUnknownMemberType]
            row["refs"] = H._dump(stored)  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
    row["legacy_audience"] = None
    return row


def _refs_of(message: dict[str, Any] | None) -> dict[str, Any]:
    """A message's refs as a dict. A row read straight from the table (apply_revision) carries them as JSON text."""
    raw = (message or {}).get("refs")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except (TypeError, ValueError):
            raw = {}
    return cast(dict[str, Any], raw) if isinstance(raw, dict) else {}


def record(c: Any, message: Any, conv: Any):
    """After the insert: revision history, mentions, the deliveries beyond the primary one, wakes, follows and the loop
    guard. A carrier records nothing (it is how a delivery starts a run)."""
    T = _T()
    return T._atomic(c, "threads_record", lambda: T._record(c, message, conv))  # pyright: ignore[reportPrivateUsage]


def _record(c: Any, message: Any, conv: Any) -> dict[str, Any]:
    T = _T()
    refs = T._refs_of(message)  # pyright: ignore[reportPrivateUsage]
    if refs.get("carries"):
        return {}
    posting = T.POSTING.get()
    c.execute(
        "INSERT OR IGNORE INTO message_revisions(id,message_id,origin_id,revision,body,deleted,actor,created_at) "
        "VALUES(?,?,?,?,?,0,?,?)",
        (
            T._new_id(),  # pyright: ignore[reportPrivateUsage]
            message["id"],
            message.get("origin_id") or message["id"],
            int(message.get("revision") or 0),
            message.get("body") or "",
            message.get("sender_id") or "",
            message.get("created_at") or T._now(),  # pyright: ignore[reportPrivateUsage]
        ),
    )
    if message.get("direction") in ("inbound", "outbound"):
        return {}  # outside mail is history, without mentions, deliveries or outgoing webhooks
    thread = T.thread_row(c, conv["id"]) if conv else None
    if thread is None:
        return {}
    author = message.get("sender_id") or ""
    # A generated notice (refs.no_mentions, a task roundup) names people in its text as data: it makes no mention.
    named = "@" in str(message.get("body") or "") and not refs.get("no_mentions")
    warnings: list[dict[str, Any]]
    in_audience: list[tuple[str, str]]
    warnings, in_audience = [], []
    asked = T.asked_of(refs, author)
    if asked is not None:
        found = asked
    else:
        found = T.mentions(c, thread, message.get("body") or "", author=author, refused=warnings) if named else []
    if not refs.get("no_mentions"):
        found = T.with_reply_mention(c, thread, author, message.get("in_reply_to"), found)
    now = T._now()  # pyright: ignore[reportPrivateUsage]
    root = T.root_of(c, thread) if found else None
    for actor, kind in found:
        inside = T.audience_has(c, thread, actor) or (not T._is_backfill(refs) and T.widen(c, root, author, actor))  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType]
        c.execute(
            "INSERT OR IGNORE INTO message_mentions(id,message_id,actor,kind,in_audience,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (T._new_id(), message["id"], actor, kind, int(inside), now),  # pyright: ignore[reportPrivateUsage, reportUnknownArgumentType]
        )
        if inside:
            in_audience.append((actor, kind))
        else:
            warnings.append({"rule": "mention_outside", "actor": actor})
    if in_audience and not message.get("recipient_id") and not T._is_backfill(refs):  # pyright: ignore[reportPrivateUsage]
        c.execute(
            "UPDATE conversations SET last_unread_seq=MAX(last_unread_seq,?) WHERE id=?",
            (message.get("seq") or 0, thread["id"]),
        )
    # Every write fans out the same way (contract §4.3), legacy writers (runner replies, old routes) included: its
    # addressed and its followers (`plan`), under the same loop guard. Posting follows nobody (D4).
    woken = T.deliver(c, thread, message, in_audience, posting, warnings)
    # An agent the post reached all the same (it is written to, or a Reply answers it: the reply-back) was no refused
    # @mention: only one left unreached is told.
    reached = {message.get("recipient_id")} | {d.get("recipient") for d in woken or [] if d.get("state") != "moot"}
    warnings[:] = [w for w in warnings if not (w["rule"] == "mention_no_write" and w["actor"] in reached)]
    if woken and not message.get("recipient_id") and not T._is_backfill(refs):  # pyright: ignore[reportPrivateUsage]
        # Addressed to someone (a group DM's members): the counter says so.
        c.execute(
            "UPDATE conversations SET last_unread_seq=MAX(last_unread_seq,?) WHERE id=?",
            (message.get("seq") or 0, thread["id"]),
        )
    T._emit_message_created(c, thread, message)  # pyright: ignore[reportPrivateUsage]
    return {"warnings": warnings, "deliveries": woken}


def widen(c: Any, root: Any, author: Any, actor: Any) -> bool:
    """D6, D6a: `author`'s @mention of `actor` on a private task's thread adds `actor` to the task's Who can see, as a
    task event anyone on the task can undo (hubdb.set_task_readers). A bot widens it only to a teammate in its reach
    (backend/reach.py), and never to a group; Tico and outside writers never do. True when `actor` reads the
    task now."""
    T = _T()
    row = T._widens(c, root, author, actor)  # pyright: ignore[reportPrivateUsage]
    if row:
        H.task_reach(c, author, row, actor)
    return bool(row)


def _widens(c: Any, root: Any, author: Any, actor: Any):
    """The private task `author`'s @mention of `actor` would add `actor` to (`widen`), or None. Writes nothing."""
    T = _T()
    if root is None or T.audience_of(root) != "task" or not str(author).startswith(("human:", "bot:")):
        return None
    if str(actor).startswith("group:"):
        return None
    row = H.task(c, root.get("task_id") or "")
    if (
        not row
        or not H.task_private(c, row)
        or not H.task_private_readable(c, author, row)
        or len(H.task_readers(row)) >= H.MAX_TASK_READERS
    ):
        return None
    if str(author).startswith("bot:"):
        from . import reach, teammate_access

        try:
            reach.check(c, teammate_access._viewer_for(c, author), actor, "task", task_id=row["id"])  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
        except reach.Refused:
            return None
    return row


def reply_mention(c: Any, thread: Any, author: Any, in_reply_to: Any):
    """The author a person's Reply on a task's thread @mentions (decision 3): on a task's thread a person's reply is
    an explicit @mention of whom it answers, so it reaches them as a mention does (notified, or woken in their session),
    with nothing added to its text. None anywhere else, for a bot's reply, or when its author is no person or bot."""
    T = _T()
    if not in_reply_to or not str(author or "").startswith("human:"):
        return None
    root = T.root_of(c, thread)
    if root is None or T.audience_of(root) != "task":
        return None
    replied = T._replied_author(c, root, in_reply_to)  # pyright: ignore[reportPrivateUsage]
    return replied if replied and replied != author else None


def asked_of(refs: Any, author: Any) -> list[tuple[str, str]] | None:
    """The one person a server-written ask mentions (`refs.asks`, person_asks.mention), exactly: whoever else its words
    would name by alias is no reader of it. None when the message asks no one, so its words are read as any are."""
    asked = refs.get("asks") if isinstance(refs, dict) else None
    if not isinstance(asked, str) or not asked:
        return None
    return [] if asked == author else [(asked, "mention")]


def with_reply_mention(c: Any, thread: Any, author: Any, in_reply_to: Any, found: Any):
    """`found` (mentions) with the author a person's Reply answers (`reply_mention`) as one more @mention."""
    T = _T()
    replied = T.reply_mention(c, thread, author, in_reply_to)
    if replied and replied not in [a for a, _ in found]:
        return [*found, (replied, "mention")]
    return found


def reaches(
    c: Any, v: Any, thread_id: Any, text: Any = "", *, way: Any = None, defer_for: Any = None, in_reply_to: Any = None
):
    """The "Who it reaches" preview: whom the viewer's message `text` in this thread would reach, each with its mode
    (`plan`), and the @mentions it would not reach (`outside`) or would add to a private task's Who can see
    (`adds_reader`). Writes nothing. Someone not in the thread is told only of the teammates they may see."""
    T = _T()
    thread = T.require(c, v, thread_id)
    root = T.root_of(c, thread)
    refused: list[dict[str, Any]] = []
    adds: list[str]
    found, outside, adds = (
        T.mentions(c, thread, text, author=v.actor, refused=refused),
        [r["actor"] for r in refused],
        [],
    )
    found = T.with_reply_mention(c, thread, v.actor, in_reply_to, found)
    inside: list[tuple[str, str]] = []
    for actor, kind in found:
        if T.audience_has(c, thread, actor):
            inside.append((actor, kind))
        elif T._widens(c, root, v.actor, actor):  # pyright: ignore[reportPrivateUsage]
            inside.append((actor, kind))
            adds.append(actor)
        else:
            outside.append(actor)
    rows = T.plan(c, thread, v.actor, found=inside, in_reply_to=in_reply_to, way=way, defer_for=defer_for, root=root)
    # A bot that cannot take a turn (archived, removed) is reached by nothing, so it is not listed (`_deliver_bot`).
    rows = [
        {**r, "adds_reader": r["actor"] in adds}
        for r in rows
        if not r["actor"].startswith("bot:") or T._reachable(c, r["actor"])  # pyright: ignore[reportPrivateUsage]
    ]
    known = v.known(c)
    if not known.member(thread["id"]):
        unseen = known.unseen_of([r["actor"] for r in rows] + outside)
        rows = [r for r in rows if r["actor"] not in unseen]
        outside = [a for a in outside if a not in unseen]
    # A Reply reaches the author it answers (the reply-back, `with_reply_mention`): never listed as outside too.
    reached = {r["actor"] for r in rows}
    outside = [a for a in outside if a not in reached]
    return {"thread_id": thread["id"], "way": way or "steer", "reaches": rows, "outside": outside}


# The reasons whose follow an @mention or a reply makes (D6, D4): kept when the owner changes (task_followers.KEPT).
FOLLOWS = {"mention": "mentioned", "reply": "replied"}


def _follow(c: Any, thread_id: Any, actor: Any, reason: Any, seq: Any = None, root: Any = None) -> None:
    """The actor's follower row. An @mention or a reply follows (`FOLLOWS`): it sets following whatever a read, a join
    or an earlier unfollow left, and keeps the read mark and a follower's level. Starting or joining a chat only makes
    the row, so it never undoes an unfollow; on a task's thread neither does anything (backend/task_followers.py).
    Posting follows nobody (D4). A bot follows a chat at `mentions` (D14), anyone else follows at `live`."""
    T = _T()
    if not actor or not str(actor).startswith(("human:", "bot:")):
        return
    root = root or T.root_of(c, thread_id)
    on_task = root is not None and T.audience_of(root) == "task"
    if on_task and reason in ("starter", "joined"):
        return
    notify = "mentions" if str(actor).startswith("bot:") and not on_task else "live"
    now = T._now()  # pyright: ignore[reportPrivateUsage]
    on_conflict = (
        "ON CONFLICT(thread_id,actor) DO UPDATE SET following=1, reason=excluded.reason, "
        "updated_at=excluded.updated_at WHERE following=0 OR reason IN ('joined','read')"
        if reason in T.FOLLOWS.values()
        else "ON CONFLICT(thread_id,actor) DO NOTHING"
    )
    c.execute(
        "INSERT INTO thread_followers(id,thread_id,actor,following,notify,reason,last_read_seq,"
        f"created_at,updated_at) VALUES(?,?,?,1,?,?,?,?,?) {on_conflict}",
        (T._new_id(), thread_id, actor, notify, reason, max(int(seq or 0), 0), now, now),  # pyright: ignore[reportPrivateUsage]
    )


def mentions(c: Any, thread: Any, body: Any, *, author: Any = None, refused: Any = None) -> list[tuple[str, str]]:
    """[(actor, kind)] the text @mentions, in order, never the author: bots by slug or name, people by id, the part of
    their email before the @, their full name, or a first name no one else shares. A person's @mention of an agent
    counts only with Write on it (`_writable`): one left out is added to `refused` as a warning when given."""
    T = _T()
    text = str(body or "")
    if "@" not in text:
        return []
    found: list[tuple[int, str]] = []
    for actor, names in T.mention_names(c):
        spots = [s for s in (T._spot(text, n) for n in names) if s is not None]  # pyright: ignore[reportPrivateUsage]
        if spots:
            found.append((min(spots), actor))
    out: list[tuple[str, str]] = []
    for _, actor in sorted(found):
        if actor != author and actor not in [a for a, _ in out]:
            out.append((actor, "mention"))
    return T._writable(c, author, out, refused) if str(author or "").startswith("human:") else out  # pyright: ignore[reportPrivateUsage]


def mention_names(c: Any, bots: Any = None, people: Any = None) -> list[tuple[str, list[str]]]:
    """[(actor, [name, ...])]: every name `mentions` reads as each one, agents first. An agent that is not archived by
    slug, name or display name; a person by id, the part of their email before the @, their full name, or a first name
    no one else shares. `bots` and `people` are H.bots and H.humans when the caller has read them already; read here,
    they are only the columns a name comes from, and the agents are shared until one changes, which a finished turn
    does not (H.bot_roster)."""
    out: list[tuple[str, list[str]]] = []
    b: dict[str, Any]
    for b in H.bot_roster(c) if bots is None else bots:
        if b.get("state") != "archived":
            names = [b.get("slug"), b.get("name"), b.get("display_name")]
            out.append(("bot:" + b["id"], list(dict.fromkeys(n for n in names if n))))
    if people is None:
        people = [dict(r) for r in cast(Any, read_cache).rows(c, "SELECT id,name,email FROM humans ORDER BY id")]
    p: dict[str, Any]
    firsts: dict[str, int] = {}
    for p in people:
        first = str(p.get("name") or "").split(" ")[0].lower()
        if first:
            firsts[first] = firsts.get(first, 0) + 1
    for p in people:
        name = str(p.get("name") or "").strip()
        names = [p["id"], str(p.get("email") or "").split("@")[0], name]
        if name and firsts.get(name.split(" ")[0].lower()) == 1:
            names.append(name.split(" ")[0])
        out.append(("human:" + p["id"], list(dict.fromkeys(x for x in names if x))))
    return out


def _writable(c: Any, author: Any, found: Any, refused: Any = None) -> list[tuple[str, str]]:
    """A person's @mentions that may reach the agents they name: an agent only with Write on it, as any message to it
    needs (recipients.require_recipient, task_comments_routes.session_target), so an @mention never wakes an agent its
    writer may not send requests to. One they may see is named in `refused` (rule `mention_no_write`, the 403's words);
    one they may not see is left out unnamed. An agent's @mentions keep their own rules (bot_to_bot)."""
    T = _T()
    bots = [a for a, _ in found if a.startswith("bot:")]
    if not bots:
        return found
    from . import teammate_access
    from .auth import no_write  # pyright: ignore[reportUnknownVariableType]

    viewer = teammate_access._viewer_for(c, author)  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
    if viewer is None:  # no person to check: no agent is woken by their name (fails closed)
        return [(a, k) for a, k in found if not a.startswith("bot:")]
    levels = cast(dict[str, Any], teammate_access.levels_many(c, viewer, bots))  # pyright: ignore[reportUnknownMemberType]
    kept: list[tuple[str, str]] = []
    for actor, kind in found:
        level = levels.get(actor)
        if level is not None and level["write"]:
            kept.append((actor, kind))
        elif level is None and not actor.startswith("bot:"):
            kept.append((actor, kind))
        elif level is not None and level["see"] and refused is not None:
            refused.append({"rule": "mention_no_write", "actor": actor, "detail": no_write(T.agent_handle(c, actor))})
    return kept


def _named_recipient(c: Any, v: Any, thread: Any, actor: Any, to_actor: Any):
    """Whom a post names in `to`: 404 `Unknown recipient` for one that does not exist or, unless they are in `thread`
    together, one the poster may not see (addressing is an answer about who exists, so both answer the same)."""
    T = _T()
    target = H.resolve_actor(c, to_actor) or (to_actor if str(to_actor).startswith(T.DELIVERY_PREFIXES) else None)
    if not target:
        raise Problem("not_found", "Unknown recipient", 404)
    together = thread is not None and T._in_it_together(c, thread, actor, target)  # pyright: ignore[reportPrivateUsage]
    if v is not None and not together and not T._may_see(c, v, target):  # pyright: ignore[reportPrivateUsage]
        raise Problem("not_found", "Unknown recipient", 404)
    return target


def _require_agent_write(c: Any, v: Any, actor: Any, target: Any, in_reply_to: Any = None) -> None:
    """A person's post `to` an agent is a request to it: Write on it, as any message to an agent needs
    (recipients.require_recipient), with the same 403. A solicited one goes: a Reply to that agent's own message (the
    reply-back). A DM's own agent, inferred rather than named, is not checked here."""
    T = _T()
    if v is None or not str(actor).startswith("human:") or not str(target).startswith("bot:"):
        return
    if in_reply_to and cast(dict[str, Any], H.message(c, in_reply_to) or {}).get("sender_id") == target:
        return
    from . import teammate_access
    from .auth import no_write  # pyright: ignore[reportUnknownVariableType]

    if not teammate_access.levels_for(c, v.who, target, auth=v.auth)["write"]:  # pyright: ignore[reportUnknownMemberType]
        raise Problem("forbidden", no_write(T.agent_handle(c, target)), 403)


def agent_handle(c: Any, actor: Any):
    """An agent as people name it in words: its slug, else its name, else its id."""
    found: dict[str, Any] = H.bot(c, H.actor_id(actor)) or {}  # pyright: ignore[reportUnknownMemberType]
    return found.get("slug") or found.get("name") or H.actor_id(actor)  # pyright: ignore[reportUnknownMemberType]


def mentioned_people(c: Any, body: Any, author: Any = None) -> list[str]:
    """The people `body` @mentions (`mentions`), as actors: whom a comment reaches beyond the followers, for the
    org-rule audience."""
    T = _T()
    return [a for a, _ in T.mentions(c, None, body, author=author) if a.startswith("human:")]


def names(c: Any, actor: Any, body: Any) -> bool:
    """Whether `body` @mentions this one bot or person (as `mentions` reads names)."""
    T = _T()
    text = str(body or "")
    if "@" not in text or not str(actor or "").startswith(("bot:", "human:")):
        return False
    return (
        any(a == actor for a, _ in T.mentions(c, None, text))
        if actor.startswith("human:")
        else any(T._spot(text, n) is not None for n in T._bot_names(c, actor))  # pyright: ignore[reportPrivateUsage]
    )


def _bot_names(c: Any, actor: Any) -> list[str]:
    b: dict[str, Any] = H.bot(c, H.actor_id(actor)) or {}  # pyright: ignore[reportUnknownMemberType]
    return [n for n in dict.fromkeys([b.get("slug") or H.actor_id(actor), b.get("name"), b.get("display_name")]) if n]  # pyright: ignore[reportUnknownMemberType]


def _spot(text: str, name: str) -> int | None:
    import re

    # "@ana." ends a sentence; "@ana.lee" is someone else
    m = re.search(r"(?<![\w@])@" + re.escape(name) + r"(?![\w-]|\.\w)", text, re.IGNORECASE)
    return m.start() if m else None


def _cause(author: Any) -> str:
    T = _T()
    a = str(author or "")
    if a.startswith("bot:"):
        return "bot"
    if a.startswith("human:"):
        return "human"
    if a.startswith(T.OUTSIDE_PREFIXES):
        return "outside"
    return "keeper"


def _is_backfill(refs: dict[str, Any] | str | None) -> bool:
    """History written as such (a Slack import): it reaches nobody and is never unread (contract §4.3, C4)."""
    return isinstance(refs, dict) and bool(refs.get("import") or refs.get("replay"))


def never_wakes(refs: dict[str, Any] | str | None, bot: Any) -> bool:
    """The message may not start this bot's run, whoever it is addressed to (contract §4.3): an import or a replay, or
    one whose origin names this same bot, which would be its own message coming back. An origin holds no time, so this
    is not limited to the loop window: a bot's own message never wakes it, however late it returns."""
    T = _T()
    if not str(bot or "").startswith("bot:") or not isinstance(refs, dict):
        return False
    origin = refs.get("origin")
    return T._is_backfill(refs) or (isinstance(origin, dict) and cast(dict[str, Any], origin).get("actor") == bot)  # pyright: ignore[reportPrivateUsage]


def system_line(message: Any, posting: Any = None) -> bool:
    """Whether a message is a system line (D10): Tico's (task news, notices), a roundup (refs.no_mentions), a
    follow-up nudge or card (quiet_notice), or a legacy writer's notice. It reaches whom it addresses, never the
    followers. Not a system line: another Slack app's post Tico carries in (refs.slack.app), which reads as a
    plain line from that app."""
    T = _T()
    refs = T._refs_of(message)  # pyright: ignore[reportPrivateUsage]
    carried = isinstance(refs.get("slack"), dict) and bool(refs["slack"].get("app"))
    if (T._cause(message.get("sender_id")) == "keeper" and not carried) or refs.get("no_mentions"):  # pyright: ignore[reportPrivateUsage]
        return True
    if T.quiet_notice({"refs": refs}):
        return True
    return posting is None and message.get("kind") == "notice"


def message_way(refs: dict[str, Any] | None) -> tuple[str | None, Any]:
    """(way, defer_for) a message goes by: the way it named (refs.send_way: 'queue', or 'defer' with
    refs.send_defer_for), else (None, None), which is Steer (D13)."""
    T = _T()
    way = T.named_way(refs)
    return way, ((refs or {}).get("send_defer_for") or None if way == "defer" else None)


def plan(
    c: Any,
    thread: Any,
    author: Any,
    *,
    found: Any = (),
    in_reply_to: Any = None,
    way: Any = None,
    defer_for: Any = None,
    kind: Any = "say",
    primary: Any = None,
    system: Any = False,
    root: Any = None,
    exclude: Any = None,
    people_notified: Any = False,
) -> list[dict[str, Any]]:
    """Who a message `author` writes in `thread` reaches, and how (docs/dev/threads-contract.md §4.3): a list of
    {actor, reason, mode, defer_for}, the addressed first, then the followers in the order they followed, never the
    author. The same list makes the deliveries (`deliver`) and the "Who it reaches" preview (`reaches`).

    Addressed (reached at any level, on any way): the @mentions in `found`, the author of the message it replies to,
    a DM's members, a Home's owner (a bot or a person), a sub-thread's posters. A task's thread reaches only the
    addressed (its comments are a log): no follower and no sub-thread poster. Followers (reason `follower`): `live` rows of the thread; on
    a chat a person follows by a follow, a mention, a reply or starting it, not by joining (that row is a read mark and a
    sidebar place). `mentions` and `muted` get only what addresses them; a bot on `digest` gets its digest. A system
    line (D10) reaches only the addressed.

    Modes by way (None is Steer): a bot gets `steer`, `queue` or `defer` (until `defer_for`; a task's thread defaults
    to 24h, a chat to never), a person `queue` (notified). Defer never notifies no follower and defers every follower
    bot, but still reaches the addressed, queued (the bot it is written to defers: `deliver`). `people_notified`
    (refs.send_people): the Defer never was the default for a reader who may not wake the task's bots, so it binds the
    bots only and people are notified as their level says. Asks and answers on a task reach no follower (they keep their own routing until question tasks).
    Every recipient but the @mentioned (already checked) must still read the thread, and a private task."""
    T = _T()
    root = root or T.root_of(c, thread)
    audience = T.audience_of(root)
    on_task = audience == "task"
    if way == "defer" and not defer_for:
        defer_for = "24h" if on_task else "never"
    never = way == "defer" and defer_for == "never"
    wanted: dict[str, str] = {}  # actor -> reason, first reason wins
    for actor, reason in found:
        wanted.setdefault(actor, reason)
    if audience in ("personal", "participants") and not thread.get("parent_id"):
        for actor in T._dm_members(c, root):  # pyright: ignore[reportPrivateUsage]
            wanted.setdefault(actor, "dm")
    if audience in T.HOME_AUDIENCES:
        owner = T.home_owner(root)
        if owner and owner.startswith(("bot:", "human:")):
            wanted.setdefault(owner, "home")
    if thread.get("parent_id") and not on_task:
        for actor in T._sub_thread_posters(c, thread["id"], exclude or ""):  # pyright: ignore[reportPrivateUsage]
            wanted.setdefault(actor, "sub_thread")
    replied = T._replied_author(c, root, in_reply_to)  # pyright: ignore[reportPrivateUsage]
    if replied:
        wanted.setdefault(replied, "reply")
    if not system and str(author).startswith("human:") and not any(a != author for a in wanted):
        from . import person_asks

        # A person's plain post (no Reply, @mention or `to` session) where one bot asked them
        # (person_asks.mention) answers it, as a Reply to it would: a plain "Done" from the Inbox reaches that bot.
        # When several bots asked, a plain comment stays addressed to none of them (Reply or @mention picks one).
        askers = person_asks.asking_bots(c, thread["id"], author, exclude)
        if len(askers) == 1:
            wanted.setdefault(askers[0], "reply")
    # A task's comments are a log (decision 1): its followers are reached by nothing, only whom a comment addresses.
    if not system and not on_task:
        for actor, notify, reason in T._follower_rows(c, thread["id"]):  # pyright: ignore[reportPrivateUsage]
            if not on_task and actor.startswith("human:") and reason in ("joined", "read"):
                continue
            if notify == "live":
                wanted.setdefault(actor, "follower")
            elif notify == "digest" and actor.startswith("bot:"):
                wanted.setdefault(actor, "digest")
    wanted.pop(author, None)
    named = {a for a, _ in found}
    task_row = H.task(c, root.get("task_id") or "") if on_task and any(a not in named for a in wanted) else None
    private = bool(task_row) and H.task_private(c, task_row)
    out: list[dict[str, Any]] = []
    for actor, reason in wanted.items():
        if (
            actor not in named
            and reason not in ("dm", "home")
            and (not T.audience_has(c, thread, actor) or private and not H.task_private_readable(c, actor, task_row))
        ):
            continue  # a past reader keeps a row (a follow, a post), but reads it no more
        if reason == "digest":
            mode = "digest"
        elif not actor.startswith("bot:"):
            mode = None if never and reason == "follower" and not people_notified else "queue"
        elif never and reason not in ("follower", "dm", "home"):
            mode = "queue"  # a DM's or a Home's own bot takes the Defer never as a Defer
        else:
            mode = way or "steer"
        if mode:
            out.append(
                {"actor": actor, "reason": reason, "mode": mode, "defer_for": defer_for if mode == "defer" else None}
            )
    return out


def plan_defer_for(root: Any, defer_for: Any):
    """A Defer's deadline: the one it named, else a task's thread 24h and a chat never (`plan`)."""
    T = _T()
    return defer_for or ("24h" if T.audience_of(root) == "task" else "never")


def _follower_rows(c: Any, thread_id: Any):
    return [
        (r[0], r[1], r[2])
        for r in c.execute(
            "SELECT actor, notify, reason FROM thread_followers WHERE thread_id=? AND following=1 AND "
            "(actor LIKE 'human:%' OR actor LIKE 'bot:%') ORDER BY created_at, actor",
            (thread_id,),
        )
    ]


def deliver(
    c: Any, thread: Any, message: Any, in_audience: Any, posting: Any, warnings: Any = None
) -> list[dict[str, Any]]:
    """The deliveries for a written message beyond its primary one (`plan`): the addressed and the followers, each at
    its mode, woken bots each through a carrier under the wake rule (rules.thread_wake) and the loop guard. A bot's
    plain post reaches a following bot at its next turn (the bot_to_bot hold); an @mention or needs_action wakes it."""
    T = _T()
    root = T.root_of(c, thread)
    author = message.get("sender_id") or ""
    primary = message.get("recipient_id") or None
    refs = T._refs_of(message)  # pyright: ignore[reportPrivateUsage]
    # An import or replay wakes no bot; nor does a legacy writer's notice (Tico telling a bot something already
    # starts what it should, hubdb.notice).
    replay = T._is_backfill(refs) or (posting is None and (message.get("kind") == "notice" or author == H.TICO_ACTOR))  # pyright: ignore[reportPrivateUsage]
    way, defer_for = T.message_way(refs)
    system = T._is_backfill(refs) or T.system_line(message, posting)  # pyright: ignore[reportPrivateUsage]
    reached = T.plan(
        c,
        thread,
        author,
        found=in_audience,
        in_reply_to=message.get("in_reply_to"),
        way=way,
        defer_for=defer_for,
        kind=message.get("kind"),
        primary=primary,
        system=system,
        root=root,
        exclude=message["id"],
        people_notified=bool(refs.get("send_people")),
    )
    seq = (message.get("seq") or 1) - 1
    out: list[dict[str, Any]] = []
    entry = next((r for r in reached if r["actor"] == primary), None) if primary else None
    if entry is None and way == "defer" and primary and primary.startswith("bot:"):
        # Written to a bot that `plan` does not list (a task's owner bot, on a task filed into a shared chat): it still
        # takes the way, and a Defer keeps its deadline (a task's comment defaults to 24h, as on its own thread).
        entry = {
            "actor": primary,
            "reason": "addressed",
            "mode": "defer",
            "defer_for": defer_for or ("24h" if refs.get("task") else "never"),
        }
    elif entry and way == "defer" and has(primary, "startswith").startswith("bot:") and entry["mode"] == "queue":
        # The bot it is written to (a DM's, a Home's) takes the Defer, Defer never too: only the others it addresses
        # are queued past a Defer never.
        entry = {**entry, "mode": "defer", "defer_for": entry["defer_for"] or T.plan_defer_for(root, defer_for)}
    if entry:
        reason = entry["reason"]
        if has(primary, "startswith").startswith("human:") and reason in ("follower", "digest"):
            # Written to a person who also follows: it addresses them (Needs you lists it), unless only following
            # lets it reach them (a bot's post in a task's thread, hubdb.delivery_counts_sql).
            if H.counts_for_person(c, message, "addressed", thread["id"]):  # pyright: ignore[reportUnknownMemberType]
                reason = "addressed"
        delivered = c.execute(
            "UPDATE message_deliveries SET reason=? WHERE message_id=? AND recipient=?",
            (reason if reason in T.REASONS else "addressed", message["id"], primary),
        ).rowcount
        # The trigger wrote no row for a bot's post in a task's thread to a person (hubdb.delivery_counts_sql): one that
        # reaches them for a reason that counts gets it here.
        if has(primary, "startswith").startswith("human:") and delivered == 0:
            sent = T._deliver_person(c, thread, root, message, primary, reason, replay, warnings)  # pyright: ignore[reportPrivateUsage]
            if sent:
                out.append(sent)
        elif has(primary, "startswith").startswith("human:") and not system:
            # A person written to keeps the thread (a bot's DM with them: its read mark and unread); a system line
            # makes no row.
            T._follow(c, thread["id"], primary, T.FOLLOWS.get(reason, "joined"), seq, root)  # pyright: ignore[reportPrivateUsage]
        elif reason in T.FOLLOWS:
            T._follow(c, thread["id"], primary, T.FOLLOWS[reason], seq, root)  # pyright: ignore[reportPrivateUsage]
    if primary and primary.startswith("bot:"):
        if T.never_wakes(refs, primary):
            c.execute(
                "UPDATE message_deliveries SET mode='none', updated_at=? WHERE message_id=? AND recipient=?",
                (T._now(), message["id"], primary),  # pyright: ignore[reportPrivateUsage]
            )
        else:
            T._guard_primary(c, root, message, primary)  # pyright: ignore[reportPrivateUsage]
            if entry and entry["mode"] == "defer":
                # Quiet (no job): the session's next turn takes it, or its deadline starts one (backend/delivery.py).
                T._defer(c, root, primary, message["id"], thread["id"], entry["defer_for"])  # pyright: ignore[reportPrivateUsage]
                c.execute(
                    "UPDATE message_deliveries SET mode='defer', updated_at=? WHERE message_id=? AND recipient=?",
                    (T._now(), message["id"], primary),  # pyright: ignore[reportPrivateUsage]
                )
    for r in reached:
        actor = r["actor"]
        if actor == primary:
            continue
        if actor.startswith("human:"):
            sent = T._deliver_person(c, thread, root, message, actor, r["reason"], replay, warnings)  # pyright: ignore[reportPrivateUsage]
        elif actor.startswith("bot:"):
            sent = T._deliver_bot(c, thread, root, message, actor, r["reason"], replay, entry=r)  # pyright: ignore[reportPrivateUsage]
        else:
            sent = None
        if sent:
            out.append(sent)
    for actor in T._outside(c, thread["id"]):  # pyright: ignore[reportPrivateUsage]
        T._insert_delivery(c, message, actor, thread, root, "none", "outside")  # pyright: ignore[reportPrivateUsage]
    if T._cause(author) == "human" and (  # pyright: ignore[reportPrivateUsage]
        T.audience_of(root) != "task"
        or str(primary or "").startswith("bot:")
        or any(r["actor"].startswith("bot:") for r in reached)
    ):
        T.resume_capped(
            c, got(root)["id"]
        )  # a person's post lifts the loop guard; on a task, only one that reaches a bot
    return out


def _defer(c: Any, root: Any, bot: Any, item: Any, thread_id: Any, defer_for: Any) -> None:
    """A deferred delivery (backend/delivery.py): a comment on a task's thread, a message in a chat."""
    T = _T()
    from . import delivery

    on_task = T.audience_of(root) == "task"
    delivery.defer(  # pyright: ignore[reportUnknownMemberType]
        c,
        bot,
        "comment" if on_task else "message",
        item,
        conversation_id=thread_id,
        task_id=root.get("task_id") if on_task else None,
        defer_for=defer_for,
    )


def _replied_author(c: Any, root: Any, target: Any):
    """The person or bot whose message `target` is (`in_reply_to`, a carrier read as what it carries), when that
    message is in the same root: a reply reaches its author as an @mention does (D4). The author's reply to itself is
    dropped with the author's other deliveries."""
    if not target:
        return None
    row = c.execute(
        "SELECT m.sender_id, m.refs, COALESCE(t.root_id, t.id) FROM messages m JOIN conversations t "
        "ON t.id=m.conversation_id WHERE m.id=?",
        (target,),
    ).fetchone()
    if row and row[0] == H.TICO_ACTOR:
        carried = cast(dict[str, Any], H._json(row[1], {}) or {}).get("carries") if row[1] else None  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
        row = (
            c.execute(
                "SELECT m.sender_id, m.refs, COALESCE(t.root_id, t.id) FROM messages m JOIN conversations t "
                "ON t.id=m.conversation_id WHERE m.id=?",
                (carried,),
            ).fetchone()
            if carried
            else None
        )
    if not row or row[2] != root["id"] or not str(row[0] or "").startswith(("bot:", "human:")):
        return None
    return row[0]


def deliver_to_people(c: Any, thread_id: Any, message: Any, people: Any) -> None:
    """One message delivered to each of these people (a Tico line several people are told by, task_effects), each
    checked on its own as any delivery to a person is."""
    T = _T()
    thread = T.thread_row(c, thread_id)
    if thread is None:
        return
    root = T.root_of(c, thread)
    for person in people:
        T._deliver_person(c, thread, root, message, person, "addressed", True, None)  # pyright: ignore[reportPrivateUsage]


def _deliver_person(
    c: Any, thread: Any, root: Any, message: Any, person: Any, reason: Any, replay: Any, warnings: Any
) -> dict[str, Any] | None:
    """One person's delivery. Each is checked on its own: they must still be on the roster (rule 2), and a bot's say or
    notice that does not answer them counts against the unsolicited cap (contract §4.7). Past the cap the message stays
    in the thread but does not reach them, and its author is told. A mention or a reply makes them follow (D6)."""
    T = _T()
    if T._is_backfill(message.get("refs")) or not T._reachable(c, person):  # pyright: ignore[reportPrivateUsage]
        return None
    author = message.get("sender_id") or ""
    unsolicited = False
    if (
        T._cause(author) == "bot"  # pyright: ignore[reportPrivateUsage]
        and not replay
        and message.get("kind") in ("say", "notice")
        and not T.solicited(
            c,
            thread,
            author,
            person,
            message.get("refs"),
            message.get("in_reply_to"),
            addressed=False,
            before=message.get("seq"),
        )
    ):
        if T.unsolicited_today(c, author, person) >= H.UNSOLICITED_PER_DAY:
            if warnings is not None:
                warnings.append({"rule": "unsolicited_cap", "actor": person})
            return None
        unsolicited = True
    did = T._insert_delivery(c, message, person, thread, root, "queue", reason if reason in T.REASONS else "member")  # pyright: ignore[reportPrivateUsage]
    if unsolicited and did:
        c.execute("UPDATE message_deliveries SET unsolicited=1 WHERE id=?", (did,))
    # A mention or a reply follows; anything else that reaches a person (their DM, a message written to them) gives
    # them the thread's row, a sidebar place and a read mark, as a join does, which follows nothing on a chat.
    T._follow(c, thread["id"], person, T.FOLLOWS.get(reason, "joined"), (message.get("seq") or 1) - 1, root)  # pyright: ignore[reportPrivateUsage]
    if did is None:
        return None
    return {"recipient": person, "mode": "queue", "reason": reason}


# The marks the thread routes and task_comment write for a post's named way (backend/thread_api.py): route-only,
# refused from a client, so a client's own refs.delivery goes as it always did.
WAY_KEYS = ("send_way", "send_defer_for", "send_people")
# What the primary recipient's own delivery left on the message (its way, a hold): another recipient is judged
# without them.
PRIMARY_MARKS = ("quiet", "delivery", "can_wait", "held_by", *WAY_KEYS)


def named_way(refs: dict[str, Any] | str | None) -> str | None:
    """The way a post named for whom it reaches (refs.send_way): 'queue' or 'defer', else None, Steer: into a running
    turn, as always."""
    way = refs.get("send_way") if isinstance(refs, dict) else None
    return way if way in ("queue", "defer") else None


def _judged(message: Any) -> dict[str, Any]:
    """The message as a recipient other than its primary one is judged: without the marks the primary's way or hold
    left (a bot_to_bot hold, a rule's hold, a named way's quiet), and without a reply's own stamp, which no rule judges.
    A message quiet by its writer stays quiet."""
    from .hubdb_messages import without_reply_stamp

    T = _T()
    given: dict[str, Any] = message.get("refs") or {}
    refs: dict[str, Any] = without_reply_stamp(given)
    if not any(refs.get(k) for k in ("send_way", "can_wait", "held_by")):
        return message if refs is given else {**message, "refs": refs}
    return {**message, "refs": {k: v for k, v in refs.items() if k not in T.PRIMARY_MARKS}}


def _deliver_bot(
    c: Any, thread: Any, root: Any, message: Any, bot: Any, reason: Any, replay: Any = False, entry: Any = None
) -> dict[str, Any] | None:
    """One bot's delivery and wake, under the wake rule and the loop guard. None when it gets no delivery. `entry`: its
    line of `plan` (mode `queue`: its run waits for its running turn; `defer`: it starts at the deadline)."""
    T = _T()
    entry = entry or {"mode": "steer", "defer_for": None}
    if reason in T.FOLLOWS:
        T._follow(c, thread["id"], bot, T.FOLLOWS[reason], (message.get("seq") or 1) - 1, root)  # pyright: ignore[reportPrivateUsage]
    if replay or not T._reachable(c, bot):  # pyright: ignore[reportPrivateUsage]
        return None
    judged = T._judged(message)  # pyright: ignore[reportPrivateUsage]
    author = message.get("sender_id") or ""
    if T._cause(author) == "bot" and (reason == "follower" or reason == "reply" and T.audience_of(root) == "task"):  # pyright: ignore[reportPrivateUsage]
        # A bot's plain post reaches a following bot at its next turn (bot_to_bot): an @mention or needs_action wakes.
        # On a task's thread a bot's reply to a bot waits the same way unless what it answers asked for an answer
        # (needs-action, wait_s), so two agents' answers never ping-pong; the loop guard stays the backstop.
        from . import rules

        if rules.bot_to_bot_decision(  # pyright: ignore[reportUnknownMemberType]
            c,
            author,
            bot,
            message.get("kind") or "say",
            dict(judged.get("refs") or {}),
            message.get("body") or "",
            thread,
            message.get("in_reply_to"),
        ):
            T._insert_delivery(c, message, bot, thread, root, "defer", reason)  # pyright: ignore[reportPrivateUsage]
            T._defer_note(c, message, bot)  # pyright: ignore[reportPrivateUsage]
            return {"recipient": bot, "mode": "defer", "reason": reason, "state": "pending"}
    mode, rule = T.wake_mode(c, thread, judged, bot, reason)
    if mode is None:
        return None
    way = entry["mode"] if entry["mode"] in ("queue", "defer") else None
    state = "pending"
    if mode in ("queue", "steer") and T._cause(author) == "bot" and T._over_guard(c, root["id"]):  # pyright: ignore[reportPrivateUsage]
        state = "capped"
    did = T._insert_delivery(c, message, bot, thread, root, mode, reason, state=state)  # pyright: ignore[reportPrivateUsage]
    if state == "capped":
        T._capped_notice(c, root)  # pyright: ignore[reportPrivateUsage]
    elif mode in ("queue", "steer"):
        carrier = T._carrier(c, thread, message, bot, reason, rule, way=way)  # pyright: ignore[reportPrivateUsage]
        if carrier is None:
            c.execute("UPDATE message_deliveries SET state='moot', updated_at=? WHERE id=?", (T._now(), did))  # pyright: ignore[reportPrivateUsage]
            return {"recipient": bot, "mode": mode, "reason": reason, "state": "moot"}
        c.execute("UPDATE message_deliveries SET carrier_id=? WHERE id=?", (carrier, did))
        if way == "defer":
            # The carrier waits, quiet: the bot's next turn here takes it, or its deadline starts its run.
            T._defer(c, root, bot, carrier, thread["id"], entry.get("defer_for"))  # pyright: ignore[reportPrivateUsage]
            c.execute("UPDATE message_deliveries SET mode='defer', updated_at=? WHERE id=?", (T._now(), did))  # pyright: ignore[reportPrivateUsage]
            mode = "defer"
    elif mode == "defer":
        T._defer_note(c, message, bot)  # pyright: ignore[reportPrivateUsage]
    return {"recipient": bot, "mode": mode, "reason": reason, "state": state}


def _reachable(c: Any, actor: Any) -> bool:
    """Rule 2 for one further delivery (hubdb._reach, without refusing the post): a person on the roster, or a bot that
    runs or is held, whose work waits for it."""
    resolved = H.resolve_actor(c, actor)
    if not resolved:
        return False
    if H.is_bot(resolved):  # pyright: ignore[reportUnknownMemberType]
        return cast(dict[str, Any], H.bot(c, H.actor_id(resolved)) or {}).get("state") in ("active",) + H.HELD_STATES  # pyright: ignore[reportUnknownMemberType]
    return True


def solicited(
    c: Any,
    thread: Any,
    bot: Any,
    person: Any,
    refs: Any = None,
    in_reply_to: Any = None,
    *,
    addressed: Any = True,
    before: Any = None,
) -> bool:
    """Whether `bot`'s post reaches `person` solicited (contract §4.7), for one delivery: a task or approval ref, an access
    request card the server built for them to decide (hubdb.check_message_refs refuses that ref from anyone else; a key
    grant is proposed with the bot's own note, so it stays under the cap), a reply to them, a DM they opened, or a post that answers them. `addressed`: the post is
    addressed to them, so a thread they opened that is not a Home counts too, as it always did. `before`: the post's own
    seq, once it is written. Having opened a Home never counts: it is the owner's lasting place, so opening it asks for
    nothing."""
    T = _T()
    refs = refs or {}
    if refs.get("task") or refs.get("approval") or refs.get("card") == "access_request":
        return True
    row = T.thread_row(c, thread)
    if row is None:
        return False
    if in_reply_to:
        parent = c.execute("SELECT sender_id, conversation_id FROM messages WHERE id=?", (in_reply_to,)).fetchone()
        if parent and parent["sender_id"] == person and parent["conversation_id"] == row["id"]:
            return True
    root = T.root_of(c, row)
    audience = T.audience_of(root)
    direct = audience in ("personal", "participants")
    if direct or (addressed and audience not in T.HOME_AUDIENCES):
        top = got(root)
        if "owner_id" in top:
            owner = top["owner_id"]
        else:  # a caller's partial row
            stored = c.execute("SELECT owner_id FROM conversations WHERE id=?", (top["id"],)).fetchone()
            owner = stored[0] if stored else None
        if owner == person or H._opener(c, top["id"]) == person:  # pyright: ignore[reportPrivateUsage]
            return True
    return T._answers(c, row["id"], bot, person, before, direct or T.home_owner(root) == bot)  # pyright: ignore[reportPrivateUsage]


def _answers(c: Any, thread_id: Any, bot: Any, person: Any, before: Any, own_place: Any) -> bool:
    """Whether the person's latest message here spoke to the bot (addressed to it, an @mention, a reply to it, or any
    message in its own DM or Home) and the bot has not posted since. Reads back ANSWER_WINDOW messages at most."""
    T = _T()
    below = " AND seq<?" if before else ""
    args = (thread_id, *((int(before),) if before else ()), T.ANSWER_WINDOW)
    for row in c.execute(
        "SELECT id, sender_id, recipient_id, in_reply_to FROM messages WHERE conversation_id=? "
        f"AND seq IS NOT NULL AND deleted_at IS NULL{below} ORDER BY seq DESC LIMIT ?",
        args,
    ).fetchall():
        if row["sender_id"] == bot:
            return False
        if row["sender_id"] != person:
            continue
        if own_place or row["recipient_id"] == bot:
            return True
        if c.execute(
            "SELECT 1 FROM message_mentions WHERE message_id=? AND actor=? AND in_audience=1", (row["id"], bot)
        ).fetchone():
            return True
        replied = (
            c.execute("SELECT sender_id FROM messages WHERE id=?", (row["in_reply_to"],)).fetchone()
            if row["in_reply_to"]
            else None
        )
        return bool(replied and replied["sender_id"] == bot)
    return False


def unsolicited_today(c: Any, author: Any, person: Any):
    """The unsolicited posts by `author` that reached `person` today, counted per delivery. CROSS JOIN: the person's few
    deliveries first, or it reads every message `author` ever wrote, inside the write."""
    return c.execute(
        "SELECT COUNT(*) FROM message_deliveries d CROSS JOIN messages m ON m.id=d.message_id "
        "WHERE d.recipient=? AND d.created_at>=? AND d.unsolicited=1 AND m.sender_id=?",
        (person, H.now()[:10], author),
    ).fetchone()[0]


def _dm_members(c: Any, root: Any, rows: Any = None) -> list[Any]:
    T = _T()
    members = (
        rows
        if rows is not None
        else [r[0] for r in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root["id"],))]
    )
    members = list(members)
    audience = T.audience_of(root)
    # A DM's member rows are all of it. A special room has none: its owner and its bot are its people.
    if audience == "personal" and root.get("room_key"):
        members += [root.get("owner_id")] + list(root.get("participants") or [])
    if audience == "participants":
        members += list(root.get("participants") or [])
    return [a for a in dict.fromkeys(members) if str(a).startswith(("human:", "bot:"))]


def legacy_participants(c: Any, conv: dict[str, Any] | None) -> list[Any]:
    """Who a legacy caller (an old client or runner) may address in this conversation. A thread with a stored audience
    also counts its native members (as _dm_members reads them): a native DM lists only its starter in
    participants_json, and the other people are its thread members. A legacy row keeps its participant list."""
    T = _T()
    people = list((conv or {}).get("participants") or [])
    root = T.root_of(c, conv) if conv else None
    if not root or not root.get("audience"):
        return people
    return list(dict.fromkeys(people + T._dm_members(c, root)))  # pyright: ignore[reportPrivateUsage]


def _sub_thread_posters(c: Any, thread_id: Any, exclude: Any) -> list[Any]:
    """The bots that posted in this sub-thread: a reply in it wakes them (rule 3)."""
    return [
        r[0]
        for r in c.execute(
            "SELECT DISTINCT sender_id FROM messages WHERE conversation_id=? AND id<>? "
            "AND sender_id LIKE 'bot:%' AND deleted_at IS NULL",
            (thread_id, exclude),
        )
    ]


def _outside(c: Any, thread_id: Any) -> list[Any]:
    try:
        return [
            r[0]
            for r in c.execute(
                "SELECT actor FROM thread_members WHERE thread_id=? AND actor LIKE 'slack:%' AND role='member'",
                (thread_id,),
            )
        ]
    except Exception:  # noqa: BLE001
        return []


def _insert_delivery(
    c: Any, message: Any, recipient: Any, thread: Any, root: Any, mode: Any, reason: Any, *, state: Any = "pending"
):
    """One delivery row, or None when a person gets no delivery for it (hubdb.counts_for_person: task news, and a bot's
    post in a task's thread that did not @mention them). It stays in the conversation. Every person's delivery in Python
    passes here (_deliver_person, task_opened)."""
    T = _T()
    if recipient.startswith("human:") and not H.counts_for_person(c, message, reason, thread["id"]):  # pyright: ignore[reportUnknownMemberType]
        return None
    did = T._new_id()  # pyright: ignore[reportPrivateUsage]
    now = T._now()  # pyright: ignore[reportPrivateUsage]
    made = c.execute(
        "INSERT OR IGNORE INTO message_deliveries(id,message_id,recipient,thread_id,root_id,mode,reason,cause,"
        "state,revision,next_attempt_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            did,
            message["id"],
            recipient,
            thread["id"],
            root["id"],
            mode,
            reason,
            T._cause(message.get("sender_id")),  # pyright: ignore[reportPrivateUsage]
            state,
            int(message.get("revision") or 0),
            now if recipient.startswith(T.DELIVERY_PREFIXES) else None,
            message.get("created_at") or now,
            now,
        ),
    )
    if made.rowcount == 1:
        return did
    row = c.execute(
        "SELECT id FROM message_deliveries WHERE message_id=? AND recipient=?", (message["id"], recipient)
    ).fetchone()
    return row[0] if row else did


def wake_mode(c: Any, thread: Any, message: Any, bot: Any, reason: Any) -> tuple[str | None, str | None]:
    """The thread wake rule for one bot: (mode, rule id), or (None, None) for no delivery. Whatever addresses it (a DM,
    mention, ask or assign, its Home, a sub-thread it posted in, a reply to its message) and a live follow queue a run;
    a digest follower gets a digest. The existing wake engine still judges each queued delivery and may make it wait."""
    T = _T()
    from . import rules

    if T.quiet_notice(message) or T.never_wakes(message.get("refs"), bot):
        return None, None
    if reason in (*T.ADDRESSED, "follower"):
        mode = "queue"
    elif reason == "digest":
        return "digest", rules.THREAD_WAKE
    else:
        return None, None
    return cast(tuple[str | None, str | None], rules.thread_wake(c, message, bot, thread, mode))  # pyright: ignore[reportUnknownMemberType]


NO_WAKE_REF_KEYS = ("follow_up", "card", "earlier_messages")


def quiet_notice(message: dict[str, Any] | None) -> bool:
    """A legacy follow-up nudge (refs.follow_up), an update card or a closed-history notice (refs.card, refs.earlier_messages)
    is read,
    never a reason to start a run."""
    T = _T()
    refs: dict[str, Any] | str | None = (message or {}).get("refs") or {}
    if not isinstance(refs, dict):
        return False
    call = refs.get("call")
    # A call's card and its record after it (transcript, action items: backend/modules/channels/calls/calls.py) are the call's place in the
    # thread, not something said to its bots.
    return any(refs.get(k) for k in T.NO_WAKE_REF_KEYS) or (
        isinstance(call, dict)
        and bool(cast(dict[str, Any], call).get("card") or cast(dict[str, Any], call).get("record"))
    )


def carrier_current(c: Any, carrier: Any, bot: Any) -> bool:
    """Whether a carrier may still start `bot`'s run: the message it carries is still there, undeleted and not withdrawn
    by its author (thread_edits.withdraw_mentions), in the same thread, the bot is still in that thread's audience, and
    the per-message check passes for it. Checked when the carrier is written and again when its job is claimed
    (execution.start_claimed) or its deferral comes due (delivery._fire)."""
    T = _T()
    carrier = dict(carrier or {})
    refs: dict[str, Any] | str | None = carrier.get("refs") or H._json(carrier.get("refs"), {}) or {}  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
    source = H.message(c, refs.get("carries")) if isinstance(refs, dict) and refs.get("carries") else None
    if not source or source.get("conversation_id") != carrier.get("conversation_id") or source.get("withdrawn_at"):
        return False
    return T.source_readable(c, T.thread_row(c, source["conversation_id"]), source, bot)


def source_readable(c: Any, thread: Any, message: Any, bot: Any) -> bool:
    """Whether `bot` may receive `message` written in `thread`: it is in the thread's audience and reads the message (the
    check a carrier needs, `_carrier`)."""
    T = _T()
    if thread is None or not T.audience_has(c, thread, bot):
        return False
    from . import task_privacy

    return task_privacy.message_readable(c, bot, message)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]


def still_addressed(c: Any, message: Any, bot: Any) -> bool:
    """Whether a queued message may still start `bot`'s run or join one, checked before the run gets any grant: a carrier
    while it passes `carrier_current`, and a message addressed to the bot while the bot is still in its thread's audience,
    so removal from a thread stops what was already queued. A conversation that predates threads and a task's own room
    are left to the per-message check, as they were read before; so is a task's turn outside a members thread, where the
    bot works for the task and may never have been in the chat it started in."""
    T = _T()
    message = dict(message or {})
    refs: dict[str, Any] | str | None = message.get("refs") or H._json(message.get("refs"), {}) or {}  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
    if isinstance(refs, dict) and refs.get("carries"):
        return T.carrier_current(c, message, bot) and (
            refs.get("wake") != T.NOTE_WAKE or T._notes_wait_in(c, message, bot)  # pyright: ignore[reportPrivateUsage]
        )
    thread = T.thread_row(c, message.get("conversation_id"))
    root = T.root_of(c, thread) if thread is not None else None
    if root is None or root.get("audience") not in T.AUDIENCES:
        return True
    audience = T.audience_of(root)
    if audience in ("task", "shared") or (
        audience != "members" and H.message_task_id(message, H.conversation(c, got(thread)["id"]))
    ):
        return True
    return T.audience_has(c, thread, bot)  # pyright: ignore[reportUnknownVariableType]


def note_wake(message: Any) -> bool:
    """Whether a message is Tico's notice that starts a run for a thread's waiting private notes."""
    T = _T()
    message = message or {}
    refs: dict[str, Any] | str | None = message.get("refs") or H._json(message.get("refs"), {}) or {}  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
    return bool(isinstance(refs, dict) and refs.get("wake") == T.NOTE_WAKE and message.get("sender_id") == H.TICO_ACTOR)


def replace_note_wake(c: Any, message: Any, bot: Any) -> list[Any] | None:
    """A wake refused at its claim was one run for all its thread's notes, anchored to one of them. The anchor gone or
    unreadable leaves the others with no run, so this writes another, anchored to one the bot still reads: the claim asks
    what `_carrier` just asked, so it cannot be refused the same way, and each refusal takes back the note it was for.
    A batch with nothing readable is cancelled whole, so the next read moves past it and this ends with the notes."""
    T = _T()
    if not T.note_wake(message):
        return None
    thread = T.thread_row(c, message.get("conversation_id"))
    root = T.root_of(c, thread) if thread is not None else None
    if not root:
        return None
    while True:
        rows = c.execute(
            f"SELECT n.* FROM notes n JOIN messages m ON m.id=n.message_id JOIN conversations t ON t.id=m.conversation_id "
            f"WHERE n.to_actor=? AND coalesce(t.root_id,t.id)=? AND {H.NOTE_WAITING_SQL} ORDER BY n.created_at,n.rowid LIMIT ?",
            (bot, root["id"], T.NOTES_READ),
        ).fetchall()
        if not rows:
            return []
        kept = T.revalidate_notes(c, bot, [dict(r) for r in rows])
        if kept:
            return T.wake_note_threads(c, bot, kept)


def _notes_wait_in(c: Any, message: Any, bot: Any) -> bool:
    """Whether any note still waits in a notice's thread tree: another run there may have carried them first, and a run
    with nothing to carry costs a turn for nothing."""
    T = _T()
    thread = T.thread_row(c, message.get("conversation_id"))
    root = T.root_of(c, thread) if thread is not None else None
    return (
        bool(root)
        and c.execute(
            "SELECT 1 FROM notes n JOIN messages m ON m.id=n.message_id JOIN conversations t ON t.id=m.conversation_id "
            f"WHERE n.to_actor=? AND coalesce(t.root_id,t.id)=? AND {H.NOTE_WAITING_SQL} LIMIT 1",
            (bot, root["id"]),
        ).fetchone()
        is not None
    )


def moot_delivery(c: Any, message: dict[str, Any] | None, bot: Any) -> None:
    """The delivery of a message whose job was cancelled at its claim: nothing will come of it."""
    T = _T()
    refs: dict[str, Any] | str | None = (message or {}).get("refs") or {}
    source = (refs.get("carries") if isinstance(refs, dict) else None) or (message or {}).get("id")
    c.execute(
        "UPDATE message_deliveries SET state='moot', updated_at=? WHERE message_id=? AND recipient=? "
        "AND state IN ('pending','capped')",
        (T._now(), source, bot),  # pyright: ignore[reportPrivateUsage]
    )


def note_readable(c: Any, note: dict[str, Any] | None, bot: Any) -> bool:
    """Whether a waiting note may still reach `bot`'s run. A deferred thread message (`message_id`) goes only while the
    bot may read its source now: a bot removed from the thread, or one whose access to the message has gone, loses it.
    A note with no source message has nothing to lose."""
    T = _T()
    mid = (note or {}).get("message_id")
    if not mid:
        return True
    message = H.message(c, mid)
    if not message:
        return False
    return T.source_readable(c, T.thread_row(c, message["conversation_id"]), message, bot)


def revalidate_notes(c: Any, bot: Any, notes: Any) -> list[Any]:
    """The notes out of `notes` that `bot` may still be told: each one whose source it can no longer read is cancelled
    and its copied words cleared, so no run carries them. Called where a run claims its notes (execution.claim)."""
    T = _T()
    kept: list[Any] = []
    for item in notes:
        if T.note_readable(c, item, bot):
            kept.append(item)
            continue
        c.execute(
            "UPDATE notes SET body='', canceled_at=COALESCE(canceled_at,?), canceled_by=? WHERE id=?",
            (T._now(), H.TICO_ACTOR, item["id"]),  # pyright: ignore[reportPrivateUsage]
        )
        H.event(c, H.TICO_ACTOR, "note.cancel", item["id"], {"reason": "source_unreadable"})
    return kept


def _bots_only_room(root: Any) -> bool:
    """A direct room with no person in it. A bot's plain message there is told to the other bot's next run whatever
    starts it (backend/bot_to_bot.py): only those two bots and whoever reads both read it."""
    T = _T()
    people: list[Any] = root.get("participants") or []
    return (
        T.audience_of(root) in ("participants", "personal")
        and bool(people)
        and all(str(p).startswith("bot:") or p == H.TICO_ACTOR for p in people)
    )


def _note_source(c: Any, note: dict[str, Any] | None):
    """(the source message's stored row, its thread, its root) of a note copied from a message, else Nones."""
    T = _T()
    mid = (note or {}).get("message_id")
    row = read_cache.one_dict(c, H.MESSAGE_SQL, (mid,)) if mid else None  # a list's page primed (H.prime_messages)
    thread = T.thread_row(c, row["conversation_id"]) if row else None
    return (row, thread, T.root_of(c, thread)) if thread is not None else (None, None, None)


def _source_private(c: Any, source: Any, thread: Any, root: Any) -> bool:
    """Whether a message must stay in its own thread's session: its thread is private, it ties to something narrower than
    its thread (a private task, a meeting, a legacy audience), or its private task's room. A message in a bots' direct
    room with nothing narrower goes as bot_to_bot says."""
    T = _T()
    if T._narrower_than_thread(c, source):  # pyright: ignore[reportPrivateUsage]
        return True
    if T._bots_only_room(root):  # pyright: ignore[reportPrivateUsage]
        return False
    return any(T.private_task_thread(c, row) or T.audience_class(row) == "private" for row in (thread, root))


def note_fits_run(c: Any, note: Any, conv: Any, run_class: Any) -> bool:
    """Whether a waiting note may enter this run's prompt. A run's session outlives the run and answers whoever reads its
    thread, so a note copied from a private message goes only into a private session of the same thread tree, whatever
    started the run. A note with no source, or a public source, goes with any run: what a company thread says takes
    nothing from a session that reads less or more."""
    T = _T()
    source, thread, root = T._note_source(c, note)  # pyright: ignore[reportPrivateUsage]
    if source is None or not T._source_private(c, source, thread, root):  # pyright: ignore[reportPrivateUsage]
        return True
    return run_class == "private" and got(root)["id"] == (conv.get("root_id") or conv["id"])


def notes_for_run(c: Any, bot: Any, conv: Any, run_class: Any) -> tuple[list[Any], list[Any]]:
    """(the notes this run carries, the notes it leaves for their own threads) of `bot`, oldest first, each one checked
    against its source first (revalidate_notes). Reads past a run's own batch, so private notes that wait for their own
    thread's turn never hide the ones this run may carry."""
    T = _T()
    fits: list[Any]
    left: list[Any]
    fits, left = [], []
    for item in T.revalidate_notes(c, bot, H.notes_waiting(c, H.actor_id(bot), limit=T.NOTES_READ, unheld=True)):  # pyright: ignore[reportUnknownMemberType]
        if not T.note_fits_run(c, item, conv, run_class):
            left.append(item)
        elif len(fits) < T.NOTES_PER_RUN:
            fits.append(item)
    return fits, left


def wake_note_threads(c: Any, bot: Any, notes: Any) -> list[Any]:
    """One run in each thread whose notes a run of `bot` had to leave, in that thread's own session, where they fit. A bot's
    plain mention still waits for the bot's next run: this is called only at one, per thread and not per message, and a
    thread with such a run waiting gets no other. The run it starts carries them, so it writes no further one for them.
    A thread whose task lets no such run start (it ended, or it is not the bot's turn: task_wakes.may_carry) gets none:
    its claim would cancel it, and the bot's next run would only write it again. Its notes wait for a run there.
    Returns the notices written."""
    from . import task_wakes

    T = _T()
    written: list[Any]
    seen: set[Any]
    written, seen = [], set()
    for item in notes:
        source, thread, root = T._note_source(c, item)  # pyright: ignore[reportPrivateUsage]
        if source is None or got(root)["id"] in seen or not task_wakes.may_carry(c, got(thread), source, str(bot)):
            continue
        seen.add(got(root)["id"])
        if len(seen) > T.NOTE_WAKE_THREADS:
            break
        if c.execute(
            "SELECT 1 FROM jobs j JOIN message_refs m ON m.id=j.message_id JOIN conversations t ON t.id=m.conversation_id "
            "WHERE j.bot_id=? AND j.state IN ('queued','leased') AND m.ref_wake=? "
            "AND coalesce(t.root_id,t.id)=? LIMIT 1",
            (H.actor_id(bot), T.NOTE_WAKE, got(root)["id"]),  # pyright: ignore[reportUnknownMemberType]
        ).fetchone():
            continue
        made = T._carrier(  # pyright: ignore[reportPrivateUsage]
            c,
            thread,
            H.message(c, source["id"]),
            bot,
            "mention",
            None,
            wake=T.NOTE_WAKE,
            body="Messages in this thread waited for your next run; they are in this run's notes.",
        )
        if made:
            written.append(made)
    return written


def note_source_shown(c: Any, auth: Any, who: Any, note: dict[str, Any]) -> bool:
    """Whether whoever asks may read a note's copied words: the note is the message, so the asker reads the message. A
    person and an external agent by their own rights. A bot's run by what its session holds: the note it carries, a public
    one, or one in the thread tree the run was granted. A bots' direct room stays with reading both bots, as it was."""
    T = _T()
    source, thread, root = T._note_source(c, note)  # pyright: ignore[reportPrivateUsage]
    if not (note or {}).get("message_id"):
        return True
    if source is None:
        return False
    private = T._source_private(c, source, thread, root)  # pyright: ignore[reportPrivateUsage]
    if not private and T._bots_only_room(root):  # pyright: ignore[reportPrivateUsage]
        return True
    v = T.viewer(auth, who)
    run = v.runner_turn and who.attempt_id
    if run and note.get("carried_by") == who.attempt_id:
        return True
    if run and not private:
        return True
    if run:
        return T._run_session(c, who.attempt_id) == (got(root)["id"], "private")  # pyright: ignore[reportPrivateUsage]
    return T.message_readable(c, v, source)  # pyright: ignore[reportUnknownVariableType]


def _run_session(c: Any, attempt_id: Any):
    """(the root, private or public) a run's session belongs to, as its claim keyed it."""
    from .execution import thread_payload  # pyright: ignore[reportUnknownVariableType]

    row = c.execute(
        "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (attempt_id,)
    ).fetchone()
    message = H.message(c, row["message_id"]) if row else None
    conv = (
        cast(dict[str, Any], thread_payload(c, H.conversation(c, message["conversation_id"]), message))
        if message
        else None
    )
    return (conv["root_id"], conv["audience_class"]) if conv else (None, None)


def _carrier(
    c: Any,
    thread: Any,
    message: Any,
    bot: Any,
    reason: Any,
    rule: Any,
    wake: Any = "thread",
    body: Any = None,
    way: Any = None,
):
    """A Tico notice to `bot` in the same thread whose job starts its run for `message`, or None when the bot may not
    read that message. No seq: no timeline, counter or SSE thread view shows it. It carries the source's provenance
    by reference: the per-message check reads a carrier as the message it carries (task_privacy.message_readable),
    and its legacy audience is copied. In a task's own thread it is stamped as `bot`'s session message. `way` (named_way): a queued carrier stays out of a running turn
    (execution.inputs); a deferred one is quiet, and starts no run until its deadline."""
    T = _T()
    if not T.source_readable(c, thread, message, bot):
        return None
    cid = T._new_id()  # pyright: ignore[reportPrivateUsage]
    refs = {"carries": message["id"], "wake": wake, "reason": reason, "from": message.get("sender_id")}
    source: dict[str, Any] = H._json(message.get("refs"), {}) or {}  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
    if H.delegated(source):  # pyright: ignore[reportUnknownMemberType]
        refs["via"] = source["via"]  # written in the person's name, not by their hand: neither is its carrier
    if rule:
        refs["rule"] = rule
    if way == "queue":
        refs["delivery"] = "queue"
    elif way == "defer":
        refs["quiet"] = True
    author = message.get("sender_id") or ""
    from .files import page_references  # pyright: ignore[reportUnknownVariableType]

    sources = source.get("body_sources", [])
    body, refs = H.sourced_text(  # pyright: ignore[reportUnknownMemberType]
        body or f"{author} in this thread: {message.get('body') or ''}",
        [*sources, *({"file": fid} for fid in sorted(cast(Iterable[str], page_references(message, c))))],
        refs,
    )
    legacy = c.execute("SELECT legacy_audience FROM messages WHERE id=?", (message["id"],)).fetchone()
    dumped, created = H._dump(refs), T._now()  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
    # In a task's own thread a carrier is a message in the session of the agent it was written for: it copies words
    # from another session (or a comment), and no other agent's replay shows it (task_privacy.page `session`).
    own = thread.get("kind") == "task" and thread.get("task_id") and not thread.get("parent_id")
    c.execute(
        "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,in_reply_to,created_at,"
        "origin_id,revision,restricted,legacy_audience,session_agent_id) VALUES(?,?,?,?,'notice',?,?,NULL,?,?,0,1,?,?)",
        (
            cid,
            thread["id"],
            H.TICO_ACTOR,
            bot,
            body,
            dumped,
            created,
            T.mint_origin(c),
            legacy[0] if legacy else None,
            bot if own else None,
        ),
    )
    from .enqueue import enqueue  # pyright: ignore[reportUnknownVariableType]

    enqueue(c, {"id": cid, "sender_id": H.TICO_ACTOR, "recipient_id": bot, "refs": dumped, "created_at": created})
    return cid


def _defer_note(c: Any, message: Any, bot: Any) -> None:
    """A deferred delivery rides to the bot's next run as a quiet note, as bot_to_bot.hold leaves one."""
    T = _T()
    try:
        body, refs = H.sourced_text(str(message.get("body") or "")[:2000], refs={"message_id": message["id"]})  # pyright: ignore[reportUnknownMemberType]
        c.execute(
            "INSERT INTO notes(id,from_actor,to_actor,body,created_at,message_id) VALUES(?,?,?,?,?,?)",
            (T._new_id(), message.get("sender_id") or H.TICO_ACTOR, bot, body, T._now(), refs["message_id"]),  # pyright: ignore[reportPrivateUsage]
        )
    except Exception:  # noqa: BLE001, S110 - a bare hub database has no notes table
        pass
