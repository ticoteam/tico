# pyright: strict
"""Reactions, membership and a thread's settings: react and unreact, add and remove members, follow and unfollow,
the audience, retention, title and archive (`update`), and deleting a thread.

Split out of threads.py, which re-exports every name here, so `threads.add_member` and `from .threads import ...`
callers are unchanged. This module imports nothing from threads at load, so threads can import it; it reaches threads'
names (its own moved ones too) through `_T()` when it runs, so a test that patches `threads.add_member` patches every
caller. The contract is docs/dev/threads-contract.md.
"""

from collections.abc import Callable
from typing import Any, cast

from .store import H as _hubdb
from .store import Problem

H: Any = _hubdb  # hubdb is partly typed: read it as Any, as the strict hubdb splits read their untyped modules

# What threads re-exports: the private ones too, which threads itself and its callers use.
__all__ = [
    "MAX_EMOJI",
    "MAX_REACTIONS_PER_MESSAGE",
    "_reactable",
    "_carrier_message",
    "react",
    "unreact",
    "reactions",
    "_require_thread",
    "_root_for_membership",
    "_public_member",
    "_with_participants",
    "refuse_while_private_call",
    "add_member",
    "_newly_reading",
    "_joined",
    "remove_member",
    "members",
    "follow",
    "unfollow",
    "set_audience",
    "set_retention",
    "update",
    "delete_problem",
    "delete",
    "_clear_tree_words",
]


def _T() -> Any:
    from . import threads

    return threads


# ----------------------------------------------------------------------------- reactions (spec section 3.4)
MAX_EMOJI = 32
MAX_REACTIONS_PER_MESSAGE = 50  # distinct emoji a message carries; the rest are refused


def _reactable(c: Any, principal: Any, message_id: Any):
    """The message, when the principal reads it (C1 plus the per-message check); else 404.
    Chain-only readers are strictly read-only and refused reaction writes (403 — Blocker 2)."""
    T = _T()
    actor, v = T._actor_of(principal)
    message = H.message(c, message_id)
    if not message or T._carrier_message(message) or (v is not None and not T.message_readable(c, v, message)):
        raise Problem("not_found", "Message not found", 404)
    if v is not None and T.chain_only(c, v, message["conversation_id"]):
        raise Problem("forbidden", "You can read this thread but not react in it", 403)
    return actor, message


def _carrier_message(message: Any):
    refs = message.get("refs") if isinstance(message.get("refs"), dict) else H._json(message.get("refs"), {})
    return bool(cast("dict[str, Any]", refs or {}).get("carries"))


def react(c: Any, principal: Any, message_id: Any, emoji: Any):
    """Add the principal's reaction. Idempotent: the same emoji twice is one reaction. Returns the message's
    reactions."""
    T = _T()
    actor, message = T._reactable(c, principal, message_id)
    H._message_writer(c, actor, message, T.thread_row(c, message["conversation_id"]))
    emoji = str(emoji or "").strip()
    if not emoji or len(emoji) > T.MAX_EMOJI or any(ch.isspace() for ch in emoji):
        raise Problem("emoji", "A reaction is one emoji or a short :name:", 422)
    distinct = c.execute(
        "SELECT COUNT(DISTINCT emoji) FROM message_reactions WHERE message_id=? AND emoji<>?", (message["id"], emoji)
    ).fetchone()[0]
    if distinct >= T.MAX_REACTIONS_PER_MESSAGE:
        raise Problem("too_many", "This message has as many different reactions as it can hold", 422)
    added = c.execute(
        "INSERT OR IGNORE INTO message_reactions(id,message_id,actor,emoji,created_at) VALUES(?,?,?,?,?)",
        (T._new_id(), message["id"], actor, emoji, T._now()),
    ).rowcount
    if added:
        T._event(c, actor, "message.reacted", message["id"], {"emoji": emoji, "thread": message["conversation_id"]})
        T._audit(c, actor, "message:" + message["id"], None, {"reaction": emoji})
    return T.reactions(c, [message["id"]]).get(message["id"], [])


def unreact(c: Any, principal: Any, message_id: Any, emoji: Any):
    """Remove the principal's own reaction (a no-op when there is none). Returns the message's reactions."""
    T = _T()
    actor, message = T._reactable(c, principal, message_id)
    H._message_writer(c, actor, message, T.thread_row(c, message["conversation_id"]))
    emoji = str(emoji or "").strip()
    gone = c.execute(
        "DELETE FROM message_reactions WHERE message_id=? AND actor=? AND emoji=?", (message["id"], actor, emoji)
    ).rowcount
    if gone:
        T._event(c, actor, "message.unreacted", message["id"], {"emoji": emoji, "thread": message["conversation_id"]})
        T._audit(c, actor, "message:" + message["id"], {"reaction": emoji}, None)
    return T.reactions(c, [message["id"]]).get(message["id"], [])


def reactions(c: Any, message_ids: Any):
    """{message id: [{emoji, count, actors}]} for messages the caller already checked, oldest emoji first. `actors`
    keeps the first 20 per emoji."""
    ids = [i for i in dict.fromkeys(message_ids) if i]
    out: dict[Any, dict[Any, Any]] = {}
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        for row in c.execute(
            "SELECT message_id,emoji,actor FROM message_reactions WHERE message_id IN (%s) "
            "ORDER BY created_at, rowid" % ",".join("?" * len(part)),
            part,
        ):
            bucket = out.setdefault(row[0], {})
            entry = bucket.setdefault(row[1], {"emoji": row[1], "count": 0, "actors": []})
            entry["count"] += 1
            if len(entry["actors"]) < 20:
                entry["actors"].append(row[2])
    return {mid: list(found.values()) for mid, found in out.items()}


# ----------------------------------------------------------------------------- membership and attention
def _require_thread(c: Any, principal: Any, thread_id: Any):
    T = _T()
    actor, v = T._actor_of(principal)
    row = T.require(c, v, thread_id) if v is not None else T.thread_row(c, thread_id)
    if row is None:
        raise Problem("not_found", "Thread not found", 404)
    H._writer(c, actor, task_id=row.get("task_id"))
    return actor, v, row


def _root_for_membership(c: Any, principal: Any, thread_id: Any):
    T = _T()
    actor, v, row = T._require_thread(c, principal, thread_id)
    root = T.root_of(c, row)
    if T.audience_of(root) not in ("members", "personal", "participants") + T.PUBLIC_AUDIENCES:
        raise Problem("audience", "Only a members or public thread or a DM has members", 422)
    return actor, v, root


def _public_member(c: Any, target: Any):
    return str(target).startswith("bot:")


def _with_participants(c: Any, root: Any, added: Any):
    people = list(cast("list[Any]", root.get("participants") or []))
    fresh = [a for a in added if a not in people]
    if fresh:
        c.execute("UPDATE conversations SET participants=? WHERE id=?", (H._dump(people + fresh), root["id"]))


def refuse_while_private_call(c: Any, root: Any):
    """A call in a person's own Assistant chat is theirs alone (rooms.call_person): nobody is added to the chat, nor
    the chat linked anywhere outside, while one is on or booked there, so who reads it never widens mid-call."""
    from . import rooms

    if not cast(Any, rooms).assistant_room_owner(root):
        return
    if c.execute(
        "SELECT 1 FROM calls WHERE state IN ('live','scheduled') "
        "AND thread_id IN (SELECT id FROM conversations WHERE id=? OR root_id=?) "
        "LIMIT 1",
        (root["id"], root["id"]),
    ).fetchone():
        raise Problem("call_private", "A call is on or booked in this Assistant chat: add people once it ends", 409)


def add_member(c: Any, principal: Any, thread_id: Any, actor: Any, *, role: Any = "member"):
    T = _T()
    me, v, root = T._root_for_membership(c, principal, thread_id)
    T.refuse_while_private_call(c, root)
    if str(actor).startswith("ext:"):
        raise Problem("not_found", "Unknown teammate", 404)
    target = actor if str(actor).startswith(("group:",) + T.DELIVERY_PREFIXES) else H.resolve_actor(c, actor)
    if not target:
        raise Problem("not_found", "Unknown teammate", 404)
    if role not in ("owner", "member"):
        raise Problem("role", "A member is owner or member", 422)
    public = T.audience_of(root) in T.PUBLIC_AUDIENCES
    if public and (role != "member" or not T._public_member(c, target)):
        raise Problem("audience", "A public thread adds only bots: everyone else already reads it", 422)
    if role == "owner" and str(target).startswith(T.OUTSIDE_PREFIXES):
        raise Problem("role", "An outside member is never an owner", 422)
    if role == "owner" and v is not None and not T.can_manage(c, v, root):
        raise Problem("forbidden", "Only the thread's owner adds an owner", 403)
    if v is not None and not T.can_post(c, v, root):
        raise Problem("forbidden", "You can read this thread but not add to it", 403)
    T._require_write(c, v, target)
    joining = T._newly_reading(c, root, target)
    now = T._now()
    if not public:  # a public thread's bots are its participants: thread_members grants nothing there
        c.execute(
            "INSERT INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(thread_id,actor) DO UPDATE SET role=excluded.role, "
            "updated_at=excluded.updated_at",
            (T._new_id(), root["id"], target, role, me, now, now),
        )
    if public or T.audience_of(root) == "participants":
        T._with_participants(c, root, [target])
    for actor_ in joining:
        T._joined(c, root["id"], actor_)
    c.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, root["id"]))
    T._event(c, me, "thread.member_added", root["id"], {"actor": target, "role": role})
    T._audit(c, me, "thread:" + root["id"], None, {"member": target, "role": role})
    return {"thread_id": root["id"], "actor": target, "role": role}


def _newly_reading(c: Any, root: Any, target: Any):
    """The people and bots this member brings to the thread, a group's by its people and bots: only those who could not
    read it before. Someone who already reads it keeps what they have not read yet."""
    T = _T()
    if str(target).startswith("group:"):
        from . import teammate_access

        actors: list[Any] = sorted(cast(Any, teammate_access).group_member_actors(c, target[6:]))
    else:
        actors = [target]
    return [a for a in actors if str(a).startswith(("human:", "bot:")) and not T.audience_has(c, root, a)]


def _joined(c: Any, root_id: Any, actor: Any):
    """A join reads up to now across the whole tree: the root (followed, unless it is a task's thread: joining a task
    follows nobody) and each sub-thread (a read mark, not a follow), so nothing written before it counts as unread. One
    statement, however many sub-threads there are. The root's row takes `_new_id()`, so a seeded demo builds the same."""
    T = _T()
    now = T._now()
    c.execute(
        "INSERT INTO thread_followers(id,thread_id,actor,following,notify,reason,last_read_seq,created_at,"
        "updated_at) SELECT CASE WHEN id=? THEN ? ELSE lower(hex(randomblob(16))) END, id, ?, "
        "CASE WHEN id=? AND task_id IS NULL AND COALESCE(audience,'')<>'task' THEN 1 ELSE 0 END, ?, 'joined', "
        "last_seq, ?, ? FROM conversations WHERE root_id=? ON CONFLICT(thread_id,actor) DO UPDATE SET "
        "last_read_seq=MAX(last_read_seq,excluded.last_read_seq), following=MAX(following,excluded.following), "
        "updated_at=excluded.updated_at",
        # A bot follows a chat at `mentions` (D14): it is reached by what addresses it.
        (
            root_id,
            T._new_id(),
            actor,
            root_id,
            "mentions" if str(actor).startswith("bot:") else "live",
            now,
            now,
            root_id,
        ),
    )


def remove_member(c: Any, principal: Any, thread_id: Any, actor: Any):
    T = _T()
    me, v, root = T._root_for_membership(c, principal, thread_id)
    if v is not None and actor != me and not T.can_manage(c, v, root):
        raise Problem("forbidden", "Only the thread's owner removes a member", 403)
    if T.audience_of(root) in T.PUBLIC_AUDIENCES and not T._public_member(c, actor):
        raise Problem("audience", "A public thread removes only bots: everyone else reads it anyway", 422)
    gone = c.execute("DELETE FROM thread_members WHERE thread_id=? AND actor=?", (root["id"], actor)).rowcount
    # Whatever the audience: a participant's grant reads as membership does, so leaving takes both.
    people = list(cast("list[Any]", root.get("participants") or []))
    if actor in people:
        gone = 1
        c.execute(
            "UPDATE conversations SET participants=? WHERE id=?",
            (H._dump([p for p in people if p != actor]), root["id"]),
        )
    # Losing access: the follower rows of the subtree go, and undelivered deliveries become moot.
    c.execute(
        "DELETE FROM thread_followers WHERE actor=? AND thread_id IN (SELECT id FROM conversations WHERE root_id=?)",
        (actor, root["id"]),
    )
    c.execute(
        "UPDATE message_deliveries SET state='moot', updated_at=? WHERE recipient=? AND root_id=? "
        "AND state IN ('pending','capped')",
        (T._now(), actor, root["id"]),
    )
    c.execute("UPDATE conversations SET updated_at=? WHERE id=?", (T._now(), root["id"]))
    T._event(c, me, "thread.member_removed", root["id"], {"actor": actor})
    T._audit(c, me, "thread:" + root["id"], {"member": actor}, None)
    return {"thread_id": root["id"], "actor": actor, "removed": bool(gone)}


def members(c: Any, v: Any, thread_id: Any, *, cursor: Any = None, limit: Any = 100):
    T = _T()
    v = T.viewer(None, v)
    row = T.require(c, v, thread_id)
    root = T.root_of(c, row)
    limit = max(1, min(int(limit or 100), T.MAX_PAGE))
    rows = [
        dict(r)
        for r in c.execute(
            "SELECT actor, role, added_by, created_at FROM thread_members WHERE thread_id=? "
            "AND actor>? ORDER BY actor LIMIT ?",
            (root["id"], cursor or "", limit + 1),
        )
    ]
    participant: Callable[[Any], dict[str, Any]] = lambda a: {
        "actor": a,
        "role": "member",
        "added_by": None,
        "created_at": root.get("created_at"),
    }
    if T.audience_of(root) in T.PUBLIC_AUDIENCES:
        have = {r["actor"] for r in rows}
        rows += [
            participant(a)
            for a in cast("list[Any]", root.get("participants") or [])
            if T._public_member(c, a) and a > (cursor or "") and a not in have
        ]
        rows = sorted(rows, key=lambda r: r["actor"])[: limit + 1]
    page = rows[:limit]
    if T.audience_of(root) == "participants" and not page and not cursor:
        page = [participant(a) for a in cast("list[Any]", root.get("participants") or [])][:limit]
    # The cursor keeps to the stored rows, so what this viewer may not be told does not move it.
    next_cursor = page[-1]["actor"] if len(rows) > limit else None
    return {"members": _name_channels(c, v.known(c).members(page, root["id"]), root["id"]), "next_cursor": next_cursor}


def _name_channels(c: Any, rows: list[dict[str, Any]], root_id: Any) -> list[dict[str, Any]]:
    """`rows` with a linked Slack channel's `name` ("#marketing"): it is in no roster, so its id names nobody."""
    if not any(r["actor"].startswith("slack:") for r in rows):
        return rows
    names = {
        "slack:" + r["channel_id"]: "#" + r["channel_name"]
        for r in c.execute(
            "SELECT channel_id, channel_name FROM slack_thread_links WHERE thread_id=? AND channel_id<>'' "
            "AND channel_name<>'' ORDER BY created_at",
            (root_id,),
        )
    }
    return [{**r, "name": names[r["actor"]]} if r["actor"] in names else r for r in rows]


def follow(c: Any, v: Any, thread_id: Any, *, notify: Any = "live"):
    T = _T()
    v = T.viewer(None, v)
    _, _, row = T._require_thread(c, v, thread_id)
    if notify not in T.NOTIFY:
        raise Problem("notify", "notify is live, mentions, digest or muted", 422)
    now = T._now()
    c.execute(
        "INSERT INTO thread_followers(id,thread_id,actor,following,notify,reason,last_read_seq,created_at,"
        "updated_at) VALUES(?,?,?,1,?,'manual',?,?,?) ON CONFLICT(thread_id,actor) DO UPDATE SET following=1, "
        "notify=excluded.notify, reason='manual', updated_at=excluded.updated_at",
        (T._new_id(), row["id"], v.actor, notify, row.get("last_seq") or 0, now, now),
    )
    T._event(c, v.actor, "thread.followed", row["id"], {"notify": notify})
    T._audit(c, v.actor, "thread:" + row["id"], None, {"following": True, "notify": notify})
    return {"thread_id": row["id"], "following": True, "notify": notify}


def unfollow(c: Any, v: Any, thread_id: Any):
    T = _T()
    v = T.viewer(None, v)
    _, _, row = T._require_thread(c, v, thread_id)
    c.execute(
        "UPDATE thread_followers SET following=0, updated_at=? WHERE thread_id=? AND actor=?",
        (T._now(), row["id"], v.actor),
    )
    T._event(c, v.actor, "thread.unfollowed", row["id"], {})
    T._audit(c, v.actor, "thread:" + row["id"], {"following": True}, {"following": False})
    return {"thread_id": row["id"], "following": False}


def set_audience(c: Any, principal: Any, thread_id: Any, audience: Any, *, audience_group_id: Any = None):
    """A root's audience, by its starter or an admin; its sub-threads follow."""
    T = _T()
    actor, v, row = T._require_thread(c, principal, thread_id)
    root = T.root_of(c, row)
    if root["id"] != row["id"]:
        raise Problem("audience", "A sub-thread has its root's audience", 422)
    if v is not None and not T.can_manage(c, v, root):
        raise Problem("forbidden", "Only the thread's starter or an admin changes who reads it", 403)
    current = T.audience_of(root)
    if current not in ("members", "team", "company") or audience not in ("members", "team", "company"):
        raise Problem("audience", "Only a members, team or company thread changes audience", 422)
    if audience == "team" and (not audience_group_id or audience_group_id not in T._group_ids(c)):
        raise Problem("audience", "A team thread names its group", 422)
    group = audience_group_id if audience == "team" else None
    c.execute(
        "UPDATE conversations SET audience=?, audience_group_id=?, updated_at=? WHERE root_id=?",
        (audience, group, T._now(), root["id"]),
    )
    if audience == "members":
        now = T._now()
        owner = root.get("owner_id") or actor
        c.execute(
            "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES(?,?,?,'owner',?,?,?)",
            (T._new_id(), root["id"], owner, actor, now, now),
        )
        # The bots a public thread had keep their grant, as members now.
        for bot in [a for a in cast("list[Any]", root.get("participants") or []) if T._public_member(c, a)]:
            c.execute(
                "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
                "VALUES(?,?,?,'member',?,?,?)",
                (T._new_id(), root["id"], bot, actor, now, now),
            )
    else:
        # A member bot keeps its grant on the public thread: an external agent has no standing read there.
        T._with_participants(
            c,
            root,
            [
                r[0]
                for r in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root["id"],))
                if T._public_member(c, r[0])
            ],
        )
    T._event(c, actor, "thread.audience", root["id"], {"from": current, "to": audience, "group": group})
    T._audit(
        c,
        actor,
        "thread:" + root["id"],
        {"audience": current, "audience_group_id": root.get("audience_group_id")},
        {"audience": audience, "audience_group_id": group},
    )
    return T.view(c, principal, T.thread_row(c, root["id"]))


def set_retention(c: Any, principal: Any, thread_id: Any, days: Any):
    """How many days a root keeps its messages and its sub-threads', None to keep them for good. The purge is
    backend/thread_retention.py. A task's or a meeting's messages are kept by their own record."""
    T = _T()
    actor, v, row = T._require_thread(c, principal, thread_id)
    root = T.root_of(c, row)
    if root["id"] != row["id"]:
        raise Problem("retention", "A sub-thread keeps its messages as its root does", 422)
    if v is not None and not T.can_manage(c, v, root):
        raise Problem("forbidden", "Only the thread's owner changes how long it keeps messages", 403)
    if T.audience_of(root) in ("task", "meeting"):
        raise Problem("retention", "A task's or a meeting's messages are kept with it", 422)
    if days is not None and not (
        isinstance(days, int) and not isinstance(days, bool) and 1 <= days <= T.RETENTION_MAX_DAYS
    ):
        raise Problem("retention", f"Keep messages for 1 to {T.RETENTION_MAX_DAYS} days, or for good", 422)
    before = c.execute("SELECT retention_days FROM conversations WHERE id=?", (root["id"],)).fetchone()[0]
    c.execute("UPDATE conversations SET retention_days=?, updated_at=? WHERE id=?", (days, T._now(), root["id"]))
    T._event(c, actor, "thread.retention", root["id"], {"days": days})
    T._audit(c, actor, "thread:" + root["id"], {"retention_days": before}, {"retention_days": days})
    return T.view(c, principal, T.thread_row(c, root["id"]))


def update(c: Any, principal: Any, thread_id: Any, *, title: Any = None, archived: Any = None):
    T = _T()
    actor, v, row = T._require_thread(c, principal, thread_id)
    if v is not None and not T.can_manage(c, v, row):
        raise Problem("forbidden", "Only the thread's owner changes it", 403)
    if archived:
        from . import rooms

        if row.get("scope") == rooms.PERSONAL and rooms.main_assistant_id(c, row.get("owner_id")) == row["id"]:
            raise Problem("main_thread", "Main can't be archived", 409)
    before = {"title_length": len(row.get("subject") or ""), "archived_at": row.get("archived_at")}
    now = T._now()
    if title is not None:
        c.execute(
            "UPDATE conversations SET subject=?, updated_at=? WHERE id=?", (str(title)[: T.MAX_TITLE], now, row["id"])
        )
    if archived is not None:
        c.execute(
            "UPDATE conversations SET archived_at=?, updated_at=? WHERE id=?",
            (now if archived else None, now, row["id"]),
        )
    after = T.thread_row(c, row["id"])
    T._event(c, actor, "thread.updated", row["id"], {"renamed": title is not None, "archived": archived})
    T._audit(
        c,
        actor,
        "thread:" + row["id"],
        before,
        {"title_length": len(after.get("subject") or ""), "archived_at": after.get("archived_at")},
    )
    return T.view(c, principal, after)


def delete_problem(c: Any, actor: Any, row: Any):
    """Why this thread cannot be deleted, or None. A reply is never deleted on its own; every message in the thread (its
    whole tree) must already be deleted; and nobody but `actor` may be in it, as a member or a follower."""
    T = _T()
    if row.get("parent_id"):
        return "Delete the whole thread, not one of its replies"
    if T.audience_of(T.root_of(c, row)) in T.HOME_AUDIENCES:
        return "A Home can't be deleted"
    live = c.execute(
        "SELECT 1 FROM messages m JOIN conversations s ON s.id=m.conversation_id "
        "WHERE (s.id=? OR s.root_id=?) AND m.deleted_at IS NULL LIMIT 1",
        (row["id"], row["id"]),
    ).fetchone()
    if live:
        return "A thread can be deleted only after every message in it is deleted"
    others = c.execute(
        "SELECT 1 FROM (SELECT actor FROM thread_members WHERE thread_id=? UNION "
        "SELECT actor FROM thread_followers WHERE thread_id=? AND following=1) WHERE actor<>? LIMIT 1",
        (row["id"], row["id"], actor),
    ).fetchone()
    if others:
        return "A thread can be deleted only when no one else is in it"
    return None


def delete(c: Any, principal: Any, thread_id: Any):
    """Delete a thread the viewer manages, when delete_problem allows it. It leaves every list at once and reads as not
    found; its title is cleared, and what its messages still hold goes with it (`_clear_tree_words`). Refused with a plain
    reason (409) otherwise, and nothing is removed."""
    T = _T()
    actor, v, row = T._require_thread(c, principal, thread_id)
    if v is None or not T.can_manage(c, v, row):
        raise Problem("forbidden", "Only the thread's owner deletes it", 403)
    problem = T.delete_problem(c, actor, row)
    if problem:
        raise Problem("not_deletable", problem, 409)
    now = T._now()
    c.execute(
        "UPDATE conversations SET deleted_at=?, archived_at=COALESCE(archived_at,?), subject='', updated_at=? "
        "WHERE id=? OR root_id=?",
        (now, now, now, row["id"], row["id"]),
    )
    T._clear_tree_words(c, row, actor)
    T._event(c, actor, "thread.deleted", row["id"], {})
    T._audit(c, actor, "thread:" + row["id"], {"deleted": False}, {"deleted": True})
    return {"deleted": row["id"]}


def _clear_tree_words(c: Any, row: Any, actor: Any):
    """A deleted thread keeps no words, attachment references or files. For every message in its tree (the root and its
    sub-threads), every revision body of that message and of its origin's copies (each row that shares the origin, in any
    thread) is blanked, as the contract's "every copy of the words follows" and "its origin's copies" say. Its attachment
    references go and only its origin stays, and its files go by the file delete path (file_library.release_message_files).
    The tombstones and sequence numbers stay, as retention keeps them."""
    from . import file_library  # lazy: the file library reads thread rows too

    ids = [
        r[0]
        for r in c.execute(
            "SELECT m.id FROM messages m JOIN conversations s ON s.id=m.conversation_id WHERE s.id=? OR s.root_id=?",
            (row["id"], row["id"]),
        )
    ]
    for message_id in ids:
        message: dict[str, Any] = H.message(c, message_id, include_deleted=True) or {}
        origin = cast("dict[str, Any]", message.get("refs") or {}).get("origin")
        c.execute(
            "UPDATE message_revisions SET body=NULL WHERE (message_id=? OR origin_id=?) AND body IS NOT NULL",
            (message_id, message.get("origin_id") or message_id),
        )
        c.execute("UPDATE messages SET refs=? WHERE id=?", (H._dump({"origin": origin} if origin else {}), message_id))
        cast(Any, file_library).release_message_files(c, actor, message_id)
    return len(ids)
