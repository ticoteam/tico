# pyright: strict
"""Views: what a reader is shown of a thread. A DM's other members (`dm_with`), names (`shown_names`, `brief`), the
thread view (`view`, `get`, `breadcrumb`), replies and quotes, the timeline and its branches, the sidebar and its
unread counts, outside destinations (`add_outside_delivery`), a migrated Home's earlier messages and the session
audience class the runner keys a turn on (`audience_class`).

Split out of threads.py, which re-exports every name here, so `threads.view` and `from .threads import ...`
callers are unchanged. This module imports nothing from threads at load, so threads can import it; it reaches threads'
names (its own moved ones too) through `_T()` when it runs, so a test that patches `threads.MAX_PAGE_BYTES` patches every
caller. The contract is docs/dev/threads-contract.md.
"""

import json
from typing import Any, cast

from . import read_cache
from .store import H
from .store import Problem

# What threads re-exports: the private ones too, which threads itself and its callers use.
__all__ = [
    "dm_with",
    "NAME_SHOWN",
    "_group_names",
    "_name_of_actors",
    "_prime_names",
    "_thread_name",
    "_name",
    "shown_names",
    "shown_name",
    "brief",
    "live_calls",
    "view",
    "_follows",
    "pin_rows",
    "pinned",
    "breadcrumb",
    "get",
    "_message_out",
    "REPLY_EXCERPT",
    "reply_target",
    "reply_excerpt",
    "PERSONAL_AUDIENCES",
    "reply_quotes",
    "routed",
    "_rows_by_id",
    "_depth",
    "_timeline_rows",
    "_branch_tails",
    "_branch_stats",
    "_more_row",
    "_own_titles",
    "_branches",
    "_open_subtree",
    "session_sql",
    "timeline",
    "read_marks",
    "_attention_roots",
    "_history_only_roots",
    "bot_dm_unread",
    "person_dm_unread",
    "one_dm_unread",
    "_one_dm_pairs",
    "_dm_counts",
    "_SIDEBAR_DONE",
    "_sidebar_positions",
    "SIDEBAR_SORTS",
    "_prefetch_members",
    "prime_members",
    "_member_rows",
    "read_threads",
    "_followers_of",
    "sidebar",
    "unread_terms",
    "_to_viewer_roots",
    "maybe_unread_roots",
    "_sidebar_page",
    "add_outside_delivery",
    "remove_outside_member",
    "outside_due",
    "settle_delivery",
    "_earlier",
    "open_earlier_messages",
    "audience_class",
    "_NO_STANDING",
    "_narrower_than_thread",
    "message_narrower",
    "mark_narrower",
    "private_task_thread",
]


def _T() -> Any:
    from . import threads

    return threads


# ----------------------------------------------------------------------------- views
def dm_with(c: Any, v: Any, rows: Any) -> dict[Any, Any]:
    """{root id: {"dm_with": [{"actor", "name"}], "dm_with_count"}} for the DMs among `rows`: who else is in each, for its
    title. One read of each table however many DMs a page lists. A reader who is not in a DM is told only of the
    teammates they may see (teammate_access.Known.members); a person in it may name everyone in it, so the name comes
    from here, for someone their people list leaves out."""
    T = _T()
    roots = [T.thread_row(c, r) for r in rows]
    roots = [r for r in roots if T.audience_of(r) in ("personal", "participants") and not r.get("parent_id")]
    stored = T._member_rows(c, v, [r["id"] for r in roots])
    known, mine, others = v.known(c), set(v.member_names(c)), cast("dict[Any, Any]", {})
    for root in roots:
        people = T._dm_members(c, root, stored[root["id"]])
        if not mine.intersection(stored[root["id"]]) and not mine.intersection(people):
            people = known.seen(people)
        others[root["id"]] = [a for a in people if a != v.actor]
    shown: set[Any] = {a for people in others.values() for a in people[: T.DM_WITH_SHOWN]}
    names: dict[str, Any] = {}
    for part in H.chunks(sorted(a[6:] for a in shown if a.startswith("human:"))):
        names.update(
            ("human:" + r[0], r[1])
            for r in c.execute("SELECT id, name FROM humans WHERE id IN (%s)" % ",".join("?" * len(part)), part)
        )
    for part in H.chunks(sorted(a[4:] for a in shown if a.startswith("bot:"))):
        names.update(
            ("bot:" + r[0], r[1])
            for r in c.execute("SELECT id, display_name FROM bots WHERE id IN (%s)" % ",".join("?" * len(part)), part)
        )
    return {
        root: {
            "dm_with": [{"actor": a, "name": names.get(a) or ""} for a in people[: T.DM_WITH_SHOWN]],
            "dm_with_count": len(people),
        }
        for root, people in others.items()
    }


# ----------------------------------------------------------------------------- names
# A thread's name is its title. A thread with none (a group chat, a members thread, a sub-thread, a DM with one other
# person) is named by the people in it: their display names, the viewer left out, at most NAME_SHOWN of them and "+N"
# for the rest; "You" when nobody else is in it. Nothing is stored, so a rename wins and a change of members changes the
# name. Every name a person reads comes from here (the thread view's `name`, a breadcrumb, a search hit, Needs you).
NAME_SHOWN = 3


def _group_names(c: Any) -> dict[Any, Any]:
    from . import views

    groups: dict[Any, Any] = cast(Any, views).roster(c, shared=True).get("org_groups") or {}
    return {gid: cast("dict[str, Any]", g or {}).get("name") or gid for gid, g in groups.items()}


def _name_of_actors(c: Any, actors: Any) -> dict[Any, Any]:
    """{actor: display name} for people, bots and groups; one the store does not know is named by its id."""
    T = _T()
    from . import names as display

    found: dict[str, Any] = cast(Any, display).lookup(c, [a for a in actors if a.startswith(("human:", "bot:"))])
    groups: dict[Any, Any] = T._group_names(c) if any(a.startswith("group:") for a in actors) else {}
    return {a: found.get(a) or groups.get(a[6:]) or a for a in actors}


def _prime_names(c: Any, v: Any, rows: Any):
    """Reads together the names `_name` may give these threads (a home's owner; the people and bots in a root), for a
    list that names many of them: names.lookup keeps each for the snapshot, so naming each row reads none. Outside a
    snapshot nothing would be kept, so nothing is read. A titled thread needs no names and is left out."""
    T = _T()
    from . import names as display

    if v is None or read_cache.cache(c) is None:
        return
    # A stored subject is the name, unless it is a parent message's line (_shown_title may hide it from this reader).
    untitled = [r for r in rows if not r.get("subject") or r.get("parent_message_id")]
    roots = list({root["id"]: root for root in (T.root_of(c, r) for r in untitled) if root}.values())
    actors = {T.home_owner(root) for root in roots if T.audience_of(root) in T.HOME_AUDIENCES}
    others = [root for root in roots if T.audience_of(root) not in T.HOME_AUDIENCES]
    members = T._member_rows(c, v, [root["id"] for root in others])
    for root in others:
        # The viewer is never in a name of people they read (_thread_name leaves them out); a Home of theirs is.
        actors.update(a for a in T._dm_members(c, root, members[root["id"]]) if a != v.actor)
    cast(Any, display).lookup(c, [a for a in actors if a and str(a).startswith(("human:", "bot:"))])


def _thread_name(c: Any, v: Any, root: Any, stored: Any):
    """The name of a root with no title, from its member rows `stored`: the people and bots in it and its groups, the
    viewer left out. A reader who is not in the thread is told only of the people they may see (`dm_with`'s rule)."""
    T = _T()
    member = v is not None and bool(set(v.member_names(c)) & set(stored))
    actors = list(dict.fromkeys(T._dm_members(c, root, stored) + [a for a in stored if str(a).startswith("group:")]))
    if v is not None:
        actors = [a for a in actors if a != v.actor]
        if not member and actors:
            actors = v.known(c).seen(actors)
    if not actors:
        return "You" if member else "Thread"
    label = T._name_of_actors(c, actors)
    listed = sorted(actors, key=lambda a: label[a].casefold())
    text = ", ".join(label[a] for a in listed[: T.NAME_SHOWN])
    more = len(listed) - T.NAME_SHOWN
    return text + (f" +{more}" if more > 0 else "")


def _name(c: Any, v: Any, root: Any, title: Any):
    """A thread's name as `v` (a Viewer, or None for the system) reads it: its `title`, else a home's owner's name, else
    the people in its root (`_thread_name`)."""
    T = _T()
    if title:
        return title
    if T.audience_of(root) in T.HOME_AUDIENCES:
        owner = T.home_owner(root)
        return (T._name_of_actors(c, [owner]).get(owner) if owner else "") or "Home"
    return T._thread_name(c, v, root, T._member_rows(c, v, [root["id"]])[root["id"]])


def shown_names(c: Any, v: Any, threads_: Any):
    """{thread id: its name as `v` reads it} for these threads (rows or ids), with one member read for all of them."""
    T = _T()
    rows = [r for r in (T.thread_row(c, t) for t in threads_) if r]
    roots = {r["id"]: T.root_of(c, r) for r in rows}
    T._member_rows(
        c, v, [root["id"] for root in roots.values() if root and T.audience_of(root) not in T.HOME_AUDIENCES]
    )
    return {r["id"]: T._name(c, v, roots[r["id"]], T._shown_title(c, v, r)) for r in rows}


def shown_name(c: Any, v: Any, thread: Any):
    """One thread's name as `v` reads it (`shown_names`); "" for a thread that is not there."""
    T = _T()
    return T.shown_names(c, v, [thread]).get(thread["id"] if isinstance(thread, dict) else thread, "")


def brief(c: Any, principal: Any, row: Any):
    """What a list needs to add a thread's row it does not hold yet, as `view` gives it: id, title, name, audience,
    root, kind, last message time and, for a DM root, who else is in it (`dm_with`). For a live `activity` event;
    the caller has checked the reader may read the thread. None for a thread that is gone."""
    T = _T()
    v = T._as_viewer(principal)
    row = T.thread_row(c, row)
    root = T.root_of(c, row) if row is not None else None
    if row is None or root is None:
        return None
    out = {
        "id": row["id"],
        "title": T._shown_title(c, v, row),
        "audience": T.audience_of(root),
        "root_id": row.get("root_id") or row["id"],
        "parent_id": row.get("parent_id"),
        "kind": row.get("kind"),
        "last_message_at": row.get("last_message_at"),
    }
    out["name"] = T._name(c, v, root, out["title"])
    if out["audience"] in T.HOME_AUDIENCES:
        out["home"] = {"actor": T.home_owner(root)}
    if v is not None and out["audience"] in ("personal", "participants") and not row.get("parent_id"):
        out.update(T.dm_with(c, v, [root]).get(root["id"]) or {})
    return out


def live_calls(c: Any, ids: Any) -> dict[Any, Any]:
    """{thread id: {"id", "live_count"}} for the threads among `ids` with a live call (backend/modules/channels/calls/calls.py), one query a
    chunk. A call whose End was pressed (ending) is not live here: nobody can join it. A Tico Meet call counts the people in it; a Google Meet call, what its status source last said."""
    out: dict[Any, Any] = {}
    for part in H.chunks(list(dict.fromkeys(ids))):
        out.update(
            (r[0], {"id": r[1], "live_count": int(r[2] or 0)})
            for r in c.execute(
                "SELECT k.thread_id, k.id, CASE WHEN k.provider='tico' THEN (SELECT COUNT(*) FROM call_participants p "
                "WHERE p.call_id=k.id AND p.left_at IS NULL AND p.removed_at IS NULL) ELSE k.live_count END "
                "FROM calls k WHERE k.state='live' AND k.ending_at IS NULL AND k.thread_id IN (%s)"
                % ",".join("?" * len(part)),
                part,
            )
        )
    return out


def view(
    c: Any,
    principal: Any,
    row: Any,
    *,
    follower: Any = None,
    summary: Any = None,
    dm: Any = None,
    pins: Any = None,
    calls: Any = None,
    firsts: Any = None,
):
    """A thread as `principal` reads it. `summary` (subtree_summaries) makes `me.unread` and `me.activity` the whole
    subtree's, as a root row in a list shows them, in place of this thread's own, and adds `new_at`. `dm` is this row's
    entry from `dm_with`, for a list that read them together; `pins` the viewer's pin rows by root (`pin_rows`);
    `calls` the live calls by thread (`live_calls`), so a list reads them once a page; `firsts` the first message bodies
    of its untitled Assistant threads (`first_bodies`).
    `pinned_for_everyone` and `me.pinned` are the root's: a sub-thread shows its root's pin."""
    T = _T()
    v = T._as_viewer(principal)
    row = T.thread_row(c, row)
    root = T.root_of(c, row)
    path = [p for p in str(row.get("path") or f"/{row['id']}/").split("/") if p]
    from . import visibility

    out = {
        "id": row["id"],
        "title": T._shown_title(c, v, row),
        "audience": T.audience_of(root),
        "audience_group_id": root.get("audience_group_id"),
        "owner_id": root.get("owner_id"),
        "parent_id": row.get("parent_id"),
        "parent_message_id": row.get("parent_message_id"),
        "root_id": row.get("root_id") or row["id"],
        "path": path,
        "kind": row.get("kind"),
        "task_id": row.get("task_id"),
        "created_at": row.get("created_at"),
        "last_message_at": row.get("last_message_at"),
        "archived_at": row.get("archived_at"),
        "last_seq": int(row.get("last_seq") or 0),
        "last_unread_seq": int(row.get("last_unread_seq") or 0),
        "retention_days": root.get("retention_days"),
        "pinned_for_everyone": bool(root.get("pinned_for_everyone_at")),
        "personal_tainted": bool(root.get("personal_tainted")),
        "visibility_label": visibility.thread_visibility_label(root),
    }
    from . import rooms

    if root.get("scope") == rooms.PERSONAL and root.get("room_key") == rooms.ASSISTANT_ROOM:
        # One of a person's Assistant threads, and whether it is their Main (rooms.main_assistant_room).
        out["assistant"] = True
        out["main"] = rooms.main_assistant_id(c, root.get("owner_id")) == root["id"]
    # The thread's live call, for its row's mark; the row is only built for a reader of the thread.
    out["live_call"] = (calls if calls is not None else T.live_calls(c, [out["id"]])).get(out["id"])
    # What the thread is called: its title, or the name its people give it (`_name`). Never stored.
    out["name"] = T._name(c, v, root, out["title"])
    if out.get("assistant") and not out["main"] and not out["title"] and not row.get("parent_id"):
        # An untitled Assistant thread beside Main reads as what it was opened with, not as the Assistant's name again.
        first = (firsts if firsts is not None else T.first_bodies(c, [row["id"]])).get(row["id"])
        out["name"] = (T.sub_thread_title(first) if first else "") or out["name"]
    if out["audience"] in T.HOME_AUDIENCES:
        out["home"] = {"actor": T.home_owner(root)}
    elif v is not None:
        out["owner_id"] = v.known(c).name(out["owner_id"], root["id"])
    only_old = v is not None and T.legacy_reader_only(c, v, row)
    if only_old:
        last = c.execute(
            "SELECT MAX(seq), MAX(created_at) FROM messages WHERE conversation_id=? AND legacy_audience IS NOT NULL",
            (row["id"],),
        ).fetchone()
        out.update(last_seq=int(last[0] or 0), last_unread_seq=int(last[0] or 0), last_message_at=last[1])
    if v is not None:
        f = (
            follower
            if follower is not None
            else c.execute(
                "SELECT following, notify, last_read_seq, reason FROM thread_followers WHERE thread_id=? AND actor=?",
                (row["id"], v.actor),
            ).fetchone()
        )
        u = (
            {"unread": 0, "activity": False}
            if only_old
            else summary
            if summary is not None
            else T.unread(c, v, row["id"], follower=(f["last_read_seq"],) if f else None)
        )
        out["me"] = {
            "member": T._is_member(c, v, root["id"]) or v.actor in (root.get("participants") or []),
            "following": bool(f and f["following"]),
            "follows": T._follows(v.actor, out["audience"], f),
            "notify": f["notify"] if f else "live",
            "last_read_seq": f["last_read_seq"] if f else 0,
            "unread": u["unread"],
            "activity": u["activity"],
            "can_post": T.can_post(c, v, row),
            "can_manage": T.can_manage(c, v, row),
            "pinned": T.pinned(
                out["pinned_for_everyone"],
                (pins if pins is not None else T.pin_rows(c, v.actor, [root["id"]])).get(root["id"]),
            ),
        }
        if summary and not only_old and summary.get("new_at"):
            out["new_at"] = summary["new_at"]
        if out["audience"] in ("personal", "participants") and not row.get("parent_id"):
            out.update(dm or T.dm_with(c, v, [root]).get(root["id"]) or {})
        # Catch up hides a root its finished task hides; a single view says so, for the live stream to match it. A
        # list's rows (summary is set) are not asked.
        if summary is None and root is not None and root.get("task_id") and T.task_hidden(c, v, root["id"]):
            out["task_hidden"] = True
    return out


def first_bodies(c: Any, ids: Any) -> dict[Any, Any]:
    """{thread id: its first undeleted message's body} for these threads, in one query a chunk."""
    out: dict[Any, Any] = {}
    for part in H.chunks(list(dict.fromkeys(ids))):
        out.update(
            (r[0], r[1])
            for r in c.execute(
                "SELECT conversation_id, body FROM messages WHERE rowid IN (SELECT MIN(rowid) FROM messages "
                "WHERE conversation_id IN (%s) AND deleted_at IS NULL GROUP BY conversation_id)"
                % ",".join("?" * len(part)),
                part,
            )
        )
    return out


def _follows(actor: Any, audience: Any, f: Any):
    """Whether the thread's messages reach `actor` as a follower (`plan`): a following row that, for a person on a chat,
    a follow, a mention, a reply or starting it made, not joining or reading. The composer offers Follow until then."""
    if not f or not f["following"]:
        return False
    reason = f["reason"] if "reason" in f.keys() else None
    return audience == "task" or not str(actor).startswith("human:") or reason not in ("joined", "read")


def pin_rows(c: Any, actor: Any, root_ids: Any) -> dict[Any, Any]:
    """{root id: the actor's own `thread_pins.pinned`} for the roots it has a row on, one query a chunk."""
    out: dict[Any, Any] = {}
    for part in H.chunks(list(dict.fromkeys(root_ids))):
        out.update(
            (r[0], int(r[1]))
            for r in c.execute(
                "SELECT thread_id, pinned FROM thread_pins WHERE actor=? AND thread_id IN (%s)"
                % ",".join("?" * len(part)),
                (actor, *part),
            )
        )
    return out


def pinned(for_everyone: Any, own: Any):
    """Whether a root is pinned for a reader: their own row wins (1 pins, 0 unpins it for them), else the pin for
    everyone."""
    return bool(own) if own is not None else bool(for_everyone)


def breadcrumb(c: Any, v: Any, row: Any):
    """The thread's path from its root, each title as `v` may read it (`_shown_title`), or its name (`shown_names`) when
    it has no title."""
    T = _T()
    v = T._as_viewer(v)
    ids = [p for p in str(row.get("path") or f"/{row['id']}/").split("/") if p]
    titles = (
        {
            r["id"]: T._shown_title(c, v, dict(r))
            for r in c.execute(
                "SELECT id, subject, parent_message_id FROM conversations WHERE id IN (%s)" % ",".join("?" * len(ids)),
                ids,
            )
        }
        if ids
        else {}
    )
    named = T.shown_names(c, v, [i for i in ids if not titles.get(i)])
    return [{"id": i, "title": titles.get(i) or named.get(i, "")} for i in ids]


def get(c: Any, v: Any, thread_id: Any):
    T = _T()
    v = T.viewer(None, v)
    row = T.require(c, v, thread_id)
    deletable = T.can_manage(c, v, row) and T.delete_problem(c, v.actor, row) is None
    return {**T.view(c, v, row), "breadcrumb": T.breadcrumb(c, v, row), "deletable": deletable}


def _message_out(m: Any):
    refs: Any = cast(Any, H)._json(m.get("refs"), {}) or m.get("refs") or {}
    out = {
        k: m.get(k)
        for k in (
            "id",
            "conversation_id",
            "sender_id",
            "recipient_id",
            "kind",
            "body",
            "in_reply_to",
            "created_at",
            "edited_at",
            "withdrawn_at",
            "seq",
            "revision",
            "origin_id",
            "session_agent_id",
        )
    }
    out.update(thread_id=m.get("conversation_id"), refs=refs, deleted=bool(m.get("deleted_at")))
    if out["deleted"]:
        out.update(body=None, refs={}, recipient_id=None, in_reply_to=None)
    return out


REPLY_EXCERPT = 120  # characters of the quoted message a reply shows


def reply_target(c: Any, v: Any, thread_id: Any, message_id: Any):
    """The message a post's `in_reply_to` names, or 422 reply_target_invalid: it must be a message of the same root's
    open subtree (the root or an open sub-thread under it) that the poster reads. The reply itself goes in the thread
    posted to, never into the target's sub-thread."""
    T = _T()
    v = T.viewer(None, v)
    thread = T.require(c, v, thread_id)
    row = c.execute(
        "SELECT m.*, COALESCE(t.root_id, t.id) AS root, t.archived_at AS thread_archived, "
        "t.closed_at AS thread_closed FROM messages m JOIN conversations t ON t.id=m.conversation_id "
        "WHERE m.id=?",
        (str(message_id or ""),),
    ).fetchone()
    message = dict(row) if row else None
    if (
        message is None
        or message.get("seq") is None
        or message.get("deleted_at")
        or message["root"] != (thread.get("root_id") or thread["id"])
        or message.get("thread_archived")
        or message.get("thread_closed")
        or not T.message_readable(c, v, message)
    ):
        raise Problem("reply_target_invalid", "Reply to a message in this thread that you can read", 422)
    return message


def reply_excerpt(body: Any):
    """A quoted message as plain text: markdown and line breaks out, clipped at a word to REPLY_EXCERPT characters
    with "…"."""
    T = _T()
    text = " ".join(T._MARKDOWN.sub(lambda m: m.group(2) if m.group(1) else "", str(body or "")).split())  # pyright: ignore[reportUnknownLambdaType, reportUnknownMemberType]
    if len(text) <= T.REPLY_EXCERPT:
        return text
    head = text[: T.REPLY_EXCERPT - 1]
    cut = head.rsplit(" ", 1)[0] if " " in head[T.REPLY_EXCERPT // 2 :] else head
    return cut.rstrip(" ,.;:-") + "…"


PERSONAL_AUDIENCES = ("personal", "participants", "home", "shared")


def reply_quotes(c: Any, v: Any, items: Any) -> dict[Any, Any]:
    """{message id: its `reply_to`} for these shown timeline messages: the message each answers (`in_reply_to`, a
    carrier read as what it carries), else a sub-thread message's parent. `{"id", "author", "author_name", "excerpt"}`
    when the viewer reads it, `{"id", "hidden": true}` when not, None for no quote. A run's reply in a DM or Home quotes
    nothing: it answers the message right above it; nor does a reply to Tico's notice to a bot (H.run_notice). Two
    queries for the targets, one for the threads and one readable check of the targets' threads, whatever the page."""
    T = _T()
    v = T.viewer(None, v)
    items = [i for i in items if i.get("id") and not i.get("hidden") and not i.get("deleted")]
    if not items:
        return {}
    places = {i.get("thread_id") or i.get("conversation_id") for i in items} - {None}
    threads_of = T._rows_by_id(
        c,
        "SELECT x.id, x.parent_message_id, COALESCE(r.audience,'participants') AS audience FROM conversations x "
        "JOIN conversations r ON r.id=COALESCE(x.root_id, x.id) WHERE x.id IN (%s)",
        places,
    )
    wanted: dict[Any, Any] = {}
    for item in items:
        place: Any = threads_of.get(item.get("thread_id") or item.get("conversation_id")) or {}
        refs: Any = item.get("refs") if isinstance(item.get("refs"), dict) else {}
        target = item.get("in_reply_to")
        if target and refs.get("turn_id") and place.get("audience") in T.PERSONAL_AUDIENCES:
            target = None
        wanted[item["id"]] = target or place.get("parent_message_id")
    from . import read_cache, task_privacy

    # Read into the snapshot when backed by read_cache, so the restricted ones' checks below read none of them again.
    if any(wanted.values()) and getattr(c, "read_cache", None) is not None:
        cast(Any, task_privacy).snapshot(c)

    def _read_messages(ids: Any) -> dict[Any, Any]:
        if cast(Any, read_cache).cache(c) is not None:
            return {mid: dict(m) for mid, m in H.prime_messages(c, ids).items()}
        return T._rows_by_id(c, H.MESSAGE_SQL.replace("id=?", "id IN (%s)"), set(ids) - {None})

    found = _read_messages(wanted.values())
    carried: dict[Any, Any] = {}
    for mid, m in found.items():
        refs = cast(Any, H)._json(m.get("refs"), {}) or {}
        if m.get("sender_id") == H.TICO_ACTOR and isinstance(refs, dict) and cast(Any, refs).get("carries"):
            carried[mid] = refs["carries"]
    sources = _read_messages(carried.values())
    for mid, source in carried.items():
        if mid in found:
            found[mid] = sources.get(source) or {}
    known = v.known(c)
    # The targets' threads in one check (an old branch each quoted message may sit in), then each message's own.
    open_to = T.readable_ids(c, v, [m.get("conversation_id") for m in found.values() if m.get("id")])
    candidates = {
        mid: m
        for mid, m in found.items()
        if m.get("id") and m.get("seq") is not None and m.get("conversation_id") in open_to
    }
    _prime_restricted(c, candidates.values())
    shown = {mid: m for mid, m in candidates.items() if T.message_readable(c, v, m, thread_checked=True)}
    from .names import lookup, slack_sender  # pyright: ignore[reportUnknownVariableType]

    names = lookup(c, {known.name(m.get("sender_id") or "", m["conversation_id"]) for m in shown.values()} - {""})
    out: dict[Any, Any] = {}
    for item_id, target in wanted.items():
        told: Any = found.get(target) or {}
        if not target or cast(Any, H).run_notice(told.get("sender_id"), told.get("recipient_id")):
            # Tico's notice to a bot is its run's input, in no timeline: a reply to it answers nothing anyone reads.
            out[item_id] = None
            continue
        m = shown.get(target)
        if m is None:
            out[item_id] = {"id": cast(Any, found.get(target) or {}).get("id") or target, "hidden": True}
            continue
        author = known.name(m.get("sender_id") or "", m["conversation_id"])
        out[item_id] = {
            "id": m["id"],
            "author": author,
            "author_name": slack_sender(m.get("sender_id"), m.get("refs")) or names.get(author, ""),
            "excerpt": T.reply_excerpt(m.get("body")),
        }
    return out


def routed(c: Any, message_ids: Any) -> dict[Any, Any]:
    """{message id: its `routed`} for those of these messages routing looked at (message_routes): `{"to": [{"actor",
    "name"}]}`, the bots it asked (none: it asked nobody). A message routing never looked at is left out (null)."""
    ids = sorted({i for i in message_ids if i})
    if not ids:
        return {}
    found: dict[Any, Any] = {}
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        found.update(
            (r[0], [a for a in cast(Any, cast(Any, H)._json(r[1], []) or []) if isinstance(a, str)])
            for r in c.execute(
                f"SELECT message_id, bot_ids FROM message_routes WHERE message_id IN ({','.join('?' * len(part))})",
                part,
            )
        )
    if not found:
        return {}
    from .names import lookup  # pyright: ignore[reportUnknownVariableType]

    names = lookup(c, {a for actors in found.values() for a in actors})
    return {
        mid: {"to": [{"actor": a, "name": names.get(a) or H.actor_name(c, a)} for a in actors]}
        for mid, actors in found.items()
    }


def _rows_by_id(c: Any, sql: Any, ids: Any) -> dict[Any, Any]:
    """{id: row} for one `IN (%s)` query over these ids, 500 at a time."""
    ids, out = sorted(i for i in ids if i), cast("dict[Any, Any]", {})
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        out.update((r["id"], dict(r)) for r in c.execute(sql % ",".join("?" * len(part)), part))
    return out


def _depth(row: Any):
    """A thread's place in its tree: 0 for a root, 1 for a sub-thread, and so on (`path`)."""
    return max(0, len([p for p in str(row.get("path") or f"/{row['id']}/").split("/") if p]) - 1)


def _prime_restricted(c: Any, rows: Any) -> None:
    """Before stored messages are checked one by one: what the restricted ones' checks read, together. Unrestricted
    ones need no more than their thread, and those this snapshot primed already are skipped."""
    restricted = [m for m in rows if m.get("restricted") != 0]
    if restricted:
        from . import task_privacy

        cast(Any, task_privacy).prime_messages(c, restricted)


def _timeline_rows(
    c: Any, v: Any, rows: Any, thread_id: Any, depth: Any, *, page_refs_primed: Any = False
) -> list[Any]:
    """Messages of one thread (`thread_id` None: of each row's own thread), as given, each through the per-message
    check: the message, its tombstone for a viewer who read it before it went, or the quiet hidden row. Consecutive
    hidden rows of one kind collapse into one; a row that stands for shared-room history the viewer's Home Read doesn't
    reach says so (`earlier`), the "Earlier messages" row. `page_refs_primed`: the caller looked up the rows' pages."""
    T = _T()
    known = v.known(c)
    if not page_refs_primed:
        from .files import prime_page_references  # pyright: ignore[reportUnknownVariableType]

        prime_page_references(c, [T._message_out(m) for m in rows])  # the pages every row names, in one lookup
    _prime_restricted(c, rows)
    out, hidden_open = cast("list[Any]", []), None
    for m in rows:
        shown = (
            T.readable_before_deletion(c, v, m)
            if m.get("deleted_at")
            else T.message_readable(c, v, m, thread_checked=True)
        )
        if not shown:
            kind = "earlier" if m.get("legacy_audience") and T.legacy_hidden(c, v, m) else "plain"
            if hidden_open != kind:
                out.append(
                    {
                        "id": m["id"],
                        "seq": m["seq"],
                        "thread_id": thread_id or m["conversation_id"],
                        "depth": depth,
                        "hidden": True,
                        **({"earlier": True} if kind == "earlier" else {}),
                    }
                )
            hidden_open = kind
            continue
        out.append({**known.message(T._message_out(m)), "depth": depth})
        hidden_open = None
    return out


def _branch_tails(c: Any, ids: Any, view: Any = (None, False)) -> dict[Any, list[Any]]:
    """The latest BRANCH_TAIL messages of each of these threads, newest first in each: one query, whatever the count.
    `view` (session, comments): only the messages that view of a task's thread keeps (`session_sql`)."""
    T = _T()
    marks = ",".join("?" * len(ids))
    tails: dict[Any, list[Any]] = {i: [] for i in ids}
    outer, outer_args = T.session_sql(ids, *view, m="m")
    inner, inner_args = T.session_sql(ids, *view, m="x")
    for m in c.execute(
        f"SELECT m.* FROM conversations t JOIN messages m ON m.conversation_id=t.id AND m.seq IS NOT NULL{outer} "
        "AND m.seq>=COALESCE((SELECT x.seq FROM messages x WHERE x.conversation_id=t.id AND x.seq IS NOT NULL"
        f"{inner} ORDER BY x.seq DESC LIMIT 1 OFFSET ?),0) WHERE t.id IN ({marks}) ORDER BY m.conversation_id, m.seq DESC",
        (*outer_args, *inner_args, T.BRANCH_TAIL - 1, *ids),
    ):
        tails[m["conversation_id"]].append(dict(m))
    return tails


def _branch_stats(c: Any, v: Any, branches: Any, below: Any, view: Any = (None, False)):
    """{thread id: {"count", "older", "unseen", "unread"}} of the messages the viewer reads: how many there are, how many
    sit below the rendered tail (`below`, a seq per thread), how many of those are past the viewer's mark, and the unread
    count (`unread`'s rule). The counts come from one query. Only the rows it can't decide, restricted or from an old
    room, are checked one by one, up to BRANCH_CHECKS, so a count never gives away a message the viewer can't read.
    `view` (session, comments): only the messages that view of a task's thread keeps (`session_sql`)."""
    T = _T()
    me = v.actor
    ids = [b["id"] for b in branches]
    kept, kept_args = T.session_sql(ids, *view, m="m")
    checked, checked_args = T.session_sql(ids, *view)
    cuts = ",".join(["(?,?,?)"] * len(branches))
    args = [x for b in branches for x in (b["id"], below[b["id"]], b["mark"])]
    stats = {b["id"]: {"count": 0, "older": 0, "unseen": 0, "unread": 0} for b in branches}
    for r in c.execute(
        f"WITH cut(tid,below,mark) AS (VALUES {cuts}) SELECT cut.tid, COUNT(*), SUM(m.seq<cut.below), "
        "SUM(m.seq<cut.below AND m.seq>cut.mark AND m.sender_id<>?), "
        "SUM(m.seq>cut.mark AND m.sender_id<>? AND (m.sender_id LIKE 'human:%' OR EXISTS (SELECT 1 FROM "
        "message_deliveries d WHERE d.message_id=m.id AND d.recipient=? "
        f"AND {H.delivery_counts_sql('m', 'd.recipient', 'd.reason')}))) "
        "FROM cut JOIN messages m ON m.conversation_id=cut.tid WHERE m.seq IS NOT NULL AND m.deleted_at IS NULL "
        f"AND m.restricted=0 AND m.legacy_audience IS NULL{kept} GROUP BY cut.tid",
        (*args, me, me, me, *kept_args),
    ):
        stats[r[0]].update(count=r[1], older=r[2] or 0, unseen=r[3] or 0, unread=r[4] or 0)
    marks = {b["id"]: b["mark"] for b in branches}
    checked_rows = [
        dict(m)
        for m in c.execute(
            f"SELECT * FROM messages WHERE conversation_id IN ({','.join('?' * len(ids))}) AND seq IS NOT NULL "
            f"AND deleted_at IS NULL AND (restricted<>0 OR legacy_audience IS NOT NULL){checked} ORDER BY seq DESC LIMIT ?",
            (*ids, *checked_args, T.BRANCH_CHECKS),
        )
    ]
    _prime_restricted(c, checked_rows)
    for m in checked_rows:
        if not T.message_readable(c, v, m, thread_checked=True):
            continue
        tid, at, past = m["conversation_id"], stats[m["conversation_id"]], m["seq"] > marks[m["conversation_id"]]
        at["count"] += 1
        if m["seq"] < below[tid]:
            at["older"] += 1
            at["unseen"] += int(past and m["sender_id"] != me)
        if past and m["sender_id"] != me and (str(m["sender_id"]).startswith("human:") or m.get("recipient_id") == me):
            at["unread"] += 1
    return stats


def _more_row(thread_id: Any, depth: Any, count: Any, cursor: Any, unseen: Any):
    """The older part of a long branch: `GET /threads/{thread_id}/timeline?cursor=` reads it, to put in this row's place."""
    return {
        "id": f"more:{thread_id}",
        "thread_id": thread_id,
        "depth": depth,
        "collapsed": True,
        "count": count,
        "cursor": cursor,
        "unread": bool(unseen),
    }


def _own_titles(c: Any, found: Any):
    """{branch id: the title someone gave it}, "" while its stored title is only its parent's first line, as the parent
    reads now or read before an edit: a header that repeated the line right above it would say nothing."""
    T = _T()
    parents = list({b["parent_message_id"] for b in found})
    marks = ",".join("?" * len(parents))
    lines: dict[Any, set[Any]] = {}
    for mid, body in c.execute(
        f"SELECT id, substr(body, 1, 2000) FROM messages WHERE id IN ({marks}) UNION ALL "
        f"SELECT message_id, substr(body, 1, 2000) FROM message_revisions WHERE message_id IN ({marks}) "
        "AND body IS NOT NULL",
        (*parents, *parents),
    ):
        lines.setdefault(mid, set()).add(T.sub_thread_title(body))
    return {
        b["id"]: "" if (b["subject"] or "") in lines.get(b["parent_message_id"], ()) else b["subject"] or ""
        for b in found
    }


def _branches(c: Any, v: Any, tops: Any, view: Any = (None, False)) -> dict[Any, Any]:
    """{parent message id: {"sub_thread", "more", "rows"}} for these timeline rows and the rows under them. It walks one
    level of the tree at a time, so the queries follow the tree's depth, not its number of branches. Past MAX_INLINE_ROWS
    or MAX_BRANCH_LEVELS a branch comes as its summary and one "N more" row. `view` (session, comments): a view of a
    task's thread keeps the same messages in its branches as at the top (`session_sql`), in their rows and counts."""
    T = _T()
    out: dict[Any, Any] = {}
    frontier, total, level = [t["id"] for t in tops if not t.get("hidden")], 0, 0
    while frontier:
        found = [
            dict(r)
            for r in c.execute(
                "SELECT id, parent_message_id, path, subject, last_seq FROM conversations WHERE parent_message_id IN "
                f"({','.join('?' * len(frontier))})",
                frontier,
            )
        ]
        allowed = T.readable_ids(c, v, [b["id"] for b in found])
        found = [b for b in found if b["id"] in allowed]
        if not found:
            break
        ids = [b["id"] for b in found]
        read = {
            r[0]: r[1]
            for r in c.execute(
                f"SELECT thread_id, last_read_seq FROM thread_followers WHERE actor=? AND thread_id IN ({','.join('?' * len(ids))})",
                (v.actor, *ids),
            )
        }
        for b in found:
            b["mark"] = int(read.get(b["id"]) or 0)
        tails: dict[Any, Any] = (
            T._branch_tails(c, ids, view) if total < T.MAX_INLINE_ROWS and level < T.MAX_BRANCH_LEVELS else {}
        )
        from .files import prime_page_references  # pyright: ignore[reportUnknownVariableType]

        level_rows = [m for tail in tails.values() for m in tail]
        prime_page_references(c, [T._message_out(m) for m in level_rows])  # one per level
        _prime_restricted(c, level_rows)
        below = {
            b["id"]: (tails[b["id"]][-1]["seq"] if tails.get(b["id"]) else int(b["last_seq"] or 0) + 1) for b in found
        }
        stats = T._branch_stats(c, v, found, below, view)
        titles = T._own_titles(c, found)
        frontier: list[Any] = []
        for b in found:
            at = stats[b["id"]]
            depth = T._depth(b)
            rows = T._timeline_rows(c, v, tails.get(b["id"], []), b["id"], depth, page_refs_primed=True)
            rows.reverse()
            total += len(rows)
            frontier += [r["id"] for r in rows if not r.get("hidden")]
            out[b["parent_message_id"]] = {
                "sub_thread": {
                    "id": b["id"],
                    "title": titles[b["id"]],
                    "count": at["count"],
                    "last_seq": b["last_seq"],
                    "last_read_seq": b["mark"],
                    "unread": at["unread"],
                    "more": at["older"],
                },
                "more": T._more_row(b["id"], depth, at["older"], below[b["id"]], at["unseen"]) if at["older"] else None,
                "rows": rows,
            }
        level += 1
    return out


def _open_subtree(c: Any, v: Any, row: Any):
    """The ids of `row` and the open threads under it (not archived, not closed) the viewer reads."""
    T = _T()
    path = str(row.get("path") or f"/{row['id']}/")
    ids = [row["id"]] + [
        r[0]
        for r in c.execute(
            "SELECT id FROM conversations WHERE root_id=? AND id<>? AND substr(path, 1, ?)=? AND archived_at IS NULL "
            "AND closed_at IS NULL",
            (row.get("root_id") or row["id"], row["id"], len(path), path),
        )
    ]
    allowed = T.readable_ids(c, v, ids[1:])
    return [i for i in ids if i == row["id"] or i in allowed]


def session_sql(places: Any, session: Any = None, comments: Any = False, m: Any = "messages"):
    """(SQL, args) that keep one view of a task's thread among messages `m` in `places`: `session`, one agent's
    session (its stamped messages and those that @mention it, by the mention's delivery); `comments`, the comments
    (unstamped, with each stamped answer to one). ("", ()) for neither."""
    if session:
        marks = ",".join("?" * len(places))
        return (
            f" AND ({m}.session_agent_id=? OR {m}.id IN (SELECT message_id FROM message_deliveries WHERE "
            f"thread_id IN ({marks}) AND recipient=? AND reason='mention'))",
            (session, *places, session),
        )
    if comments:
        return (
            f" AND ({m}.session_agent_id IS NULL OR EXISTS (SELECT 1 FROM messages p WHERE p.id={m}.in_reply_to "
            "AND p.session_agent_id IS NULL))",
            (),
        )
    return "", ()


def timeline(
    c: Any,
    v: Any,
    thread_id: Any,
    *,
    cursor: Any = None,
    limit: Any = 50,
    max_bytes: Any = None,
    flat: Any = False,
    session: Any = None,
    comments: Any = False,
) -> dict[str, Any]:
    """A thread in tree order, newest page first: `cursor` and `limit` page its own messages, and each is followed by its
    sub-thread's messages, recursively, each with its `depth`. A long branch shows its latest messages under a
    `collapsed` row ("N more", with the cursor that reads the rest). Every row passes the per-message check: hidden
    messages are one quiet row, and carriers never show. A page always ends on a whole message and its branch; a first
    message whose branch alone is over the byte cap keeps its summary and an "N more" row in the branch's place.

    `flat`: the thread and its whole readable open subtree in time order, every message at depth 0, paged by the same
    cursor (a seq) and caps, with `read_marks` for the root and each thread a message on the page is in. Each shown
    message has `reply_to` (reply_quotes) in both modes; the first page also has `bot_status` (thread_bot_status).

    On a task's thread, `session` (an agent) pages only that agent's session and `comments` only the comments
    (`session_sql`)."""
    T = _T()
    v = T.viewer(None, v)
    row = T.require(c, v, thread_id)
    limit = max(1, min(int(limit or 50), T.MAX_PAGE))
    max_bytes = min(int(max_bytes or T.MAX_PAGE_BYTES), T.MAX_PAGE_BYTES)
    if cursor in (None, ""):
        below = 1 << 62
    else:
        try:
            below = int(str(cursor).strip())
        except ValueError:
            raise Problem("cursor", "Invalid cursor", 422) from None
        if below < 0 or below > (1 << 63) - 1:
            raise Problem("cursor", "Invalid cursor", 422)
    # An old reader of a migrated Home opens only its root, for the history they read: there is no branch for them.
    old_only = T.legacy_reader_only(c, v, row)
    only_old = " AND legacy_audience IS NOT NULL" if old_only else ""
    places = T._open_subtree(c, v, row) if flat and not old_only else [row["id"]]
    if session:
        session = H.resolve_actor(c, session)
        if not str(session or "").startswith("bot:") or v.known(c).unseen_of([session]):
            raise Problem("validation", "No agent by that name", 422)  # the same answer whether or not it exists
    view_sql, view_args = T.session_sql(places, session, comments)
    rows = [
        dict(r)
        for r in c.execute(
            f"SELECT * FROM messages WHERE conversation_id IN ({','.join('?' * len(places))}) "
            f"AND seq IS NOT NULL AND seq<?{only_old}{view_sql} ORDER BY seq DESC LIMIT ?",
            (*places, below, *view_args, limit + 1),
        )
    ]
    more = len(rows) > limit
    if flat:
        tops = T._timeline_rows(c, v, rows[:limit], None, 0)
        branches: dict[Any, Any] = {}
    else:
        tops = T._timeline_rows(c, v, rows[:limit], row["id"], T._depth(row))
        branches = {} if old_only else T._branches(c, v, tops, (session, comments))
    every = tops + [r for b in branches.values() for r in b["rows"]]
    shown = [r["id"] for r in every if not r.get("hidden")]
    marks = T.reactions(c, shown)
    quotes = T.reply_quotes(c, v, every)
    routes = T.routed(c, shown)
    known = v.known(c)
    from . import rule_breaks

    ruled = rule_breaks.for_messages(c, v.auth, v.who, shown)
    from . import approval_asks

    approvals = approval_asks.views(c, shown, getattr(v.who, "actor", None))

    def block(item: Any) -> list[Any]:
        if item["id"] in marks and not item.get("deleted"):
            item["reactions"] = known.reactions(marks[item["id"]], item["thread_id"])
        if not item.get("hidden") and "seq" in item:
            item["reply_to"] = quotes.get(item["id"])
            item["routed"] = routes.get(item["id"])
            if item["id"] in ruled and not item.get("deleted"):
                item["rule_breaks"] = ruled[item["id"]]  # a Warn rule's question on it (backend/rule_breaks.py)
            if item["id"] in approvals and not item.get("deleted"):
                item["approval"] = approvals[item["id"]]  # what a reply to a Human approval counted as
        found = branches.get(item["id"])
        if not found:
            return [item]
        item["sub_thread"] = found["sub_thread"]
        return [
            item,
            *([found["more"]] if found["more"] else []),
            *(r for child in found["rows"] for r in block(child)),
        ]

    pages, size = cast("list[Any]", []), 0
    for item in tops:
        rows_of = block(item)
        bytes_of = sum(len(json.dumps(r, default=str)) for r in rows_of)
        if pages and size + bytes_of > max_bytes:
            more = True
            break
        if bytes_of > max_bytes and len(rows_of) > 1:
            st = item["sub_thread"]
            rows_of = [
                item,
                T._more_row(
                    st["id"],
                    rows_of[1]["depth"],
                    st["count"],
                    int(st["last_seq"] or 0) + 1,
                    st["unread"] > 0,  # its unread count, of what this view keeps (`_branch_stats`)
                ),
            ]
            bytes_of = sum(len(json.dumps(r, default=str)) for r in rows_of)
        size += bytes_of
        pages.append(rows_of)
    next_cursor = pages[-1][0]["seq"] if more and pages else None
    out: dict[str, Any] = {
        "thread": {**T.view(c, v, row), **T._earlier(c, v, row)},
        "breadcrumb": T.breadcrumb(c, v, row),
        "messages": [r for rows_of in reversed(pages) for r in rows_of],
        "next_cursor": next_cursor,
    }
    if flat:
        out["read_marks"] = T.read_marks(c, v, [row["id"], *(r.get("thread_id") for r in out["messages"])])
    if cursor in (None, ""):
        from . import thread_bot_status

        out["bot_status_version"] = cast(Any, thread_bot_status).version(c, row)
        out["bot_status"] = cast(Any, thread_bot_status).status(c, v, row)
        out["left_running"] = cast(Any, thread_bot_status).left_running(c, v, row)
    return out


def read_marks(c: Any, v: Any, thread_ids: Any) -> dict[Any, int]:
    """{thread id: the viewer's last_read_seq} for each of these threads, 0 where they have read nothing: a flat page
    has no sub_thread summaries, so each message is read against its own thread's mark from here."""
    ids = list(dict.fromkeys(t for t in thread_ids if t))
    if not ids:
        return {}
    got = {
        r[0]: int(r[1] or 0)
        for r in c.execute(
            f"SELECT thread_id, last_read_seq FROM thread_followers WHERE actor=? AND thread_id IN ({','.join('?' * len(ids))})",
            (v.actor, *ids),
        )
    }
    return {t: got.get(t, 0) for t in ids}


def _attention_roots(c: Any, v: Any) -> dict[Any, Any]:
    """{root id: extra row fields}: the roots of what waits on the viewer by the Inbox's rule (inbox_threads.attention:
    open @s and asks, by a person or a bot, writes held for their review, unread DMs), and every root they are in whose
    bots' wakes the loop guard holds (`capped`): a person's post there lets them go. `new_at` says where the oldest @ is,
    when a sub-thread holds it. `mentioned` marks a root with an open @ of the viewer: Needs you lists no @, so a task's
    thread with one is listed in Threads (#4762)."""
    T = _T()
    from . import inbox_threads

    roots: dict[Any, Any] = cast(Any, inbox_threads).attention(c, v)
    capped_rows = list(T.capped(c, v))
    found, _ = T.read_threads(c, v, [row["root_id"] for row in capped_rows])
    for row in capped_rows:
        root = found.get(row["root_id"])
        if root is not None and T._involved(c, v, root):
            roots.setdefault(root["id"], {}).update(capped=row["count"], capped_since=row["oldest"])
    return roots


def _history_only_roots(c: Any, v: Any) -> list[Any]:
    """The migrated Homes this viewer reads only as an old reader (legacy_reader_only): nothing new in them may rank or
    date a row of theirs."""
    T = _T()
    if not v.is_person:
        return []
    return sorted({root for root, _ in T._legacy_homes(c).values() if T.legacy_reader_only(c, v, {"id": root})})


def bot_dm_unread(c: Any, v: Any):
    """{bot actor: unread count}: the viewer's DMs with one bot and no one else that have unread for them. These DMs are
    not in the sidebar's first group (inbox_threads.attention): the Team chart shows each count on its bot, whose page
    holds the DM."""
    T = _T()
    return {a: n for a, n in T.one_dm_unread(c, v).items() if a.startswith("bot:")}


def person_dm_unread(c: Any, v: Any):
    """{human actor: unread count}: the viewer's open DMs with one person and no one else that have unread for them."""
    T = _T()
    return {a: n for a, n in T.one_dm_unread(c, v).items() if a.startswith("human:")}


def one_dm_unread(c: Any, v: Any, *, pairs: Any = None, summaries: Any = None) -> dict[Any, Any]:
    """{actor: unread count} over the viewer's open, followed, unmuted DMs with exactly one other teammate (a person or a
    bot), each summed over its subtree. A person's only: a bot has no DM list."""
    T = _T()
    v = T.viewer(None, v)
    if not v.is_person:
        return {}
    pairs = T._one_dm_pairs(c, v) if pairs is None else pairs
    summaries = T.subtree_summaries(c, v, list(pairs)) if summaries is None else summaries
    out: dict[Any, Any] = {}
    for thread_id, actor in pairs.items():
        summary: Any = summaries.get(thread_id) or {}
        if summary.get("unread"):
            out[actor] = out.get(actor, 0) + summary["unread"]
    return out


def _one_dm_pairs(c: Any, v: Any) -> dict[Any, Any]:
    """{root id: other actor} for the one-teammate DMs: lists batch their summaries with the roots they show."""
    T = _T()
    if not v.is_person:
        return {}
    # The audience `audience_of` gives each row, in SQL: a task's room has none stored, and a person who follows
    # thousands of tasks read every one of their rooms here only to drop it below (6,401 of 6,453 on TIDY, Nov 19).
    ids = [
        r[0]
        for r in c.execute(
            "SELECT cv.id FROM thread_followers f JOIN conversations cv ON cv.id=f.thread_id WHERE f.actor=? "
            "AND f.following=1 AND f.notify<>'muted' AND cv.parent_id IS NULL AND cv.closed_at IS NULL "
            "AND cv.archived_at IS NULL AND COALESCE(cv.audience,'participants') IN ('personal','participants')",
            (v.actor,),
        )
    ]
    # Every such DM, read or not: what is unread may be in a sub-thread, which the subtree's summary counts.
    pairs: dict[Any, Any] = {}
    rows, members = T.read_threads(c, v, ids)
    from . import rooms

    main: list[Any] = []  # the viewer's Main, read only when an Assistant thread is among their DMs
    for thread_id in ids:
        root = rows.get(thread_id)
        if root is None or T.audience_of(root) not in ("personal", "participants") or not T.thread_readable(c, v, root):
            continue
        if root.get("room_key") == rooms.ASSISTANT_ROOM and root.get("scope") == rooms.PERSONAL:
            main = main or [rooms.main_assistant_id(c, v.actor)]
            if thread_id != main[0]:
                continue  # the viewer's Assistant counts in Team as its Main alone; its other threads are its own list's
        others = [a for a in T._dm_members(c, root, rows=members[thread_id]) if a != v.actor]
        if len(others) == 1:
            pairs[thread_id] = others[0]
    return pairs


def _dm_counts(c: Any, v: Any, cursor: Any, *, pairs: Any = None, summaries: Any = None) -> dict[str, Any]:
    """The sidebar's first page counts unread in each one-teammate DM: `bot_dms` by bot, `person_dms` by person."""
    T = _T()
    if cursor:
        return {"bot_dms": {}, "person_dms": {}}
    found = T.one_dm_unread(c, v, pairs=pairs, summaries=summaries)
    return {
        "bot_dms": {a: n for a, n in found.items() if a.startswith("bot:")},
        "person_dms": {a: n for a, n in found.items() if a.startswith("human:")},
    }


# A list the cursor has finished; `next_cursor` is the threads' position, "|", the DMs' position.
_SIDEBAR_DONE = "-"


def _sidebar_positions(cursor: Any) -> tuple[Any, ...]:
    """(threads, DMs), each None to start, _SIDEBAR_DONE when finished or (rank, seq, id). A cursor from before the lists
    were paged apart holds one position, and both lists rank by the same order, so it stands for each."""
    T = _T()
    if not cursor:
        return None, None
    parts = str(cursor).split("|")
    if len(parts) == 1:
        parts *= 2
    if len(parts) != 2:
        raise Problem("cursor", "Unknown cursor", 422)
    out: list[Any] = []
    for part in parts:
        if part == T._SIDEBAR_DONE:
            out.append(part)
            continue
        try:
            at_place, at_seq, at_id = part.split(":", 2)
            out.append((int(at_place), int(at_seq), at_id))
        except ValueError:
            raise Problem("cursor", "Unknown cursor", 422) from None
    return tuple(out)


SIDEBAR_SORTS = ("recent",)


def _prefetch_members(c: Any, v: Any, ids: Any) -> dict[Any, Any]:
    """{thread id: whether the viewer is a member} for `ids`, in one query a chunk. A sidebar page reads it here, so each
    of its rows does not ask again (`_is_member`)."""
    ids = list(ids)
    names = v.member_names(c)
    values = read_cache.cache(c)
    memo: dict[Any, Any] = values.setdefault(("thread_members", tuple(names)), {}) if values is not None else {}
    missing = [i for i in dict.fromkeys(ids) if i not in memo]
    found: set[Any] = set()
    for part in H.chunks(missing):
        found.update(
            r[0]
            for r in c.execute(
                "SELECT DISTINCT thread_id FROM thread_members WHERE thread_id IN (%s) AND actor IN (%s)"
                % (",".join("?" * len(part)), ",".join("?" * len(names))),
                (*part, *names),
            )
        )
    memo.update({thread_id: thread_id in found for thread_id in missing})
    return {thread_id: memo[thread_id] for thread_id in ids}


def prime_members(c: Any, who: Any, conversation_ids: Any, *, roots: Any = None):
    """Seed `_is_member` for the rooms these conversations sit in (each one's root), in one query a chunk, for the
    checks that follow in this snapshot. A check builds its own Viewer (`conversation`), so the page's rows cannot
    share `_prefetch_members`' dict; the seeded rows are the same rows `_is_member` reads."""
    T = _T()
    if read_cache.cache(c) is None:
        return
    v = T.viewer(None, who)
    ids = list(dict.fromkeys(i for i in conversation_ids if i))
    # A batch that already holds the conversation rows also knows their roots; do not read their ids again.
    if roots is None:
        roots = cast("set[Any]", set())
        for part in H.chunks(ids):
            for r in c.execute(
                "SELECT id,root_id FROM conversations WHERE id IN (%s)" % ",".join("?" * len(part)), part
            ):
                roots.add(r["root_id"] or r["id"])
    prime_viewer_members(c, v, roots)


def prime_viewer_members(c: Any, v: Any, roots: Any) -> None:
    """Seed `_is_member` of the viewer `v` (a person's, or a bot's from actor_viewer) for these rooms, in one query a
    chunk, for the checks that follow in this snapshot."""
    T = _T()
    if read_cache.cache(c) is None:
        return
    names = v.member_names(c)
    member = T._prefetch_members(c, v, sorted(set(roots)))
    read_cache.prime(c, T._member_sql(names), {(tid, *names): (1,) if yes else None for tid, yes in member.items()})


def _member_rows(c: Any, v: Any, ids: Any) -> dict[Any, list[Any]]:
    """{thread id: its member actors} for `ids`, one query a chunk for those this request has not read yet: the sidebar's
    DM checks (read_threads) and its DM titles (dm_with) share one read. Kept on the Viewer, which lives one request."""
    T = _T()
    memo: dict[Any, Any] = v._member_rows if isinstance(v, T.Viewer) else {}
    missing = [i for i in dict.fromkeys(ids) if i not in memo]
    for i in missing:
        memo[i] = []
    for part in H.chunks(missing):
        for r in c.execute(
            "SELECT thread_id, actor FROM thread_members WHERE thread_id IN (%s)" % ",".join("?" * len(part)), part
        ):
            memo[r["thread_id"]].append(r["actor"])
    return {i: list(memo[i]) for i in ids}


def read_threads(c: Any, who: Any, ids: Any) -> tuple[dict[Any, Any], dict[Any, list[Any]]]:
    """({conversation id: row}, {conversation id: its member actors}) for these conversations, each read in one query a
    chunk: the rows as `thread_row` reads them, and the member rows `_dm_members` takes. A caller that checks each of
    them (readable, _dm_members with `rows=`) reads none of them again in this snapshot; the viewer's membership is
    seeded by prime_members, so the readable checks take no statement either. Only reads: each check still decides."""
    T = _T()
    ids = list(dict.fromkeys(i for i in ids if i))
    rows, members = cast("dict[Any, Any]", {}), cast("dict[Any, list[Any]]", {i: [] for i in ids})
    # The snapshot's conversation rows (H.conversation_rows): Home's Needs you, its unread card and the rail ask for
    # the same rooms, so each is read once a request, not once a caller.
    for cid, r in H.conversation_rows(c, ids).items():
        rows[cid] = T.thread_row(c, dict(r))
    members.update(T._member_rows(c, who, list(rows)))
    T.prime_members(c, who, list(rows), roots={r.get("root_id") or r["id"] for r in rows.values()})
    return rows, members


def _followers_of(c: Any, v: Any, ids: Any) -> dict[Any, Any]:
    """{thread id: the viewer's follower row} for `ids`, in one query a chunk; a thread the viewer does not follow has
    none. `view` reads a page's rows from here."""
    out: dict[Any, Any] = {}
    for part in H.chunks(list(ids)):
        for r in c.execute(
            "SELECT thread_id, following, notify, last_read_seq, reason FROM thread_followers WHERE actor=? "
            "AND thread_id IN (%s)" % ",".join("?" * len(part)),
            (v.actor, *part),
        ):
            out[r["thread_id"]] = dict(r)
    return out


def sidebar(c: Any, v: Any, *, cursor: Any = None, limit: Any = 50, sort: Any = None):
    """The roots the viewer follows or belongs to, and the public ones, ranked before they are paged (spec §1): what
    needs their attention first, then what is unread for them, then the rest, each newest activity first. Following a
    sub-thread lists its root. A root row speaks for its whole subtree, for this viewer (`subtree_summaries`), and a
    sub-thread is never a row of its own. `threads` and `dms` are ranked and paged apart, up to `limit` rows each, so
    someone with many threads still gets their DMs: one query each, whatever the page holds. A task's thread is listed
    only while it has unread for the viewer (its parties and posters are no reason), so task threads never crowd out
    the rest. `attention` is the page's rows with an open Needs attention item. `cursor` is the `next_cursor` of the
    page before, read with the same `sort`.

    `sort` picks the order after Needs attention: "recent" is newest activity first; without it, unread first, then the
    rest. The page's per-row reads (membership, the viewer's follower row) are read once for all its rows. The first
    page also has `bot_dms`, the unread in each one-bot DM (bot_dm_unread), which is not Needs attention."""
    T = _T()
    if sort is not None and sort not in T.SIDEBAR_SORTS:
        raise Problem("sort", "sort is recent", 422)
    v = T.viewer(None, v)
    v._members = {}
    try:
        return T._sidebar_page(c, v, cursor, limit, sort)
    finally:
        v._members = None


def unread_terms(c: Any, v: Any):
    """(by a person, to the viewer): SQL over a root `r`, with the viewer's actor as `:me` and their to_viewer_ids as
    the JSON list `:to_viewer`, true when its open subtree may hold something unread for them. unread_message_sql's two
    halves, each by its own index: a person's message past the mark, or a delivery still open for the viewer. A list
    leaves out every thread with neither; subtree_summaries then counts."""
    T = _T()
    subtree, mark = T._SUBTREE.format(me=":me"), T._subtree_mark(c, v)
    by_person = (
        f"EXISTS (SELECT 1 FROM {subtree}JOIN messages m INDEXED BY messages_thread_human ON "
        f"m.conversation_id=s.id AND m.seq>{mark} WHERE s.root_id=r.id AND {T._SUBTREE_OPEN} "
        f"AND s.last_unread_seq>{mark} AND m.sender_id LIKE 'human:%' AND m.sender_id<>:me "
        "AND m.deleted_at IS NULL AND m.withdrawn_at IS NULL)"
    )
    return by_person, "r.id IN (SELECT value FROM json_each(:to_viewer))"


def to_viewer_ids(c: Any, v: Any) -> frozenset[Any]:
    """The ids `_to_viewer_roots` finds, read once a snapshot: which roots may hold something new, the walk's own terms
    and the sidebar's rank all ask, and each read takes every delivery still open for the viewer."""
    T = _T()
    return read_cache.value(
        c,
        ("to_viewer_roots", v.actor),
        lambda: frozenset(row[0] for row in c.execute(T._to_viewer_roots(c, v), {"me": v.actor}) if row[0] is not None),
        shared=True,
    )


def _to_viewer_roots(c: Any, v: Any):
    """SQL, with the viewer's actor as `:me`: the roots holding a delivery still open for them past their mark
    (unread_terms' second half)."""
    T = _T()
    mark = T._subtree_mark(c, v)
    # The reader's open deliveries first, whatever the statistics say, by thread and from the index alone. Each thread's
    # row then says whether anything in it is past their mark before a message is read. `last_seq` says it, never
    # `last_unread_seq`: every stamped message moves the first (trigger threads_messages_stamp), while an imported or
    # replayed one leaves the second behind though its delivery still waits.
    return (
        "SELECT DISTINCT s.root_id FROM message_deliveries d INDEXED BY message_deliveries_waiting_thread "
        "CROSS JOIN conversations s ON s.id=d.thread_id LEFT JOIN thread_followers f ON f.thread_id=s.id "
        "AND f.actor=d.recipient CROSS JOIN messages m ON m.id=d.message_id "
        "WHERE d.recipient=:me AND d.state IN ('pending','delivered','capped','held') "
        f"AND {T._SUBTREE_OPEN} AND s.last_seq>{mark} "
        f"AND {H.delivery_counts_sql('m', 'd.recipient', 'd.reason')} AND m.seq>{mark} AND m.sender_id<>:me "
        "AND m.deleted_at IS NULL AND m.withdrawn_at IS NULL"
    )


def maybe_unread_roots(c: Any, v: Any) -> list[Any]:
    """The roots unread_terms can hold true for, and some more: a root with a delivery still open for the viewer
    (its second half, exactly), or with an open thread whose `last_unread_seq` is past the viewer's mark in it (what
    the first half asks of a thread before it seeks a person's message there). A list that names these ids first reads
    a few hundred roots by id, not every root, and loses none unread_terms admits. The threads come from the index of
    those with something unread at all (migration 20261120004800_unread_threads): the mark is never below 0, nor below
    what the threads migration carried over (`_backfill_floor`), so the index is read from there on and every thread
    stamped before the migration is passed over without being read. A finished task's thread is among them: a list that
    hides those (task_open_sql) asks about the few that are the viewer's own, not about every task in the company."""
    T = _T()
    v = T.viewer(None, v)
    floor = max(0, int(T._backfill_floor(c, v)))
    to_viewer = to_viewer_ids(c, v)
    # Two statements, not a UNION: SQLite plans the UNION's deliveries half worse than the same query alone. `>0` is
    # the partial index's own term, which SQLite needs written to use it. The index holds root_id, so a root the
    # deliveries already name is passed over without reading its row.
    unread_sql = (
        "SELECT s.root_id FROM conversations s INDEXED BY conversations_unread_threads_cover "
        "LEFT JOIN thread_followers f INDEXED BY thread_followers_actor_thread_read "
        f"ON f.thread_id=s.id AND f.actor=:me WHERE {T._SUBTREE_OPEN} AND s.last_unread_seq>0 "
        "AND s.last_unread_seq>:floor AND s.root_id IS NOT NULL "
        "AND s.root_id NOT IN (SELECT value FROM json_each(:to_viewer)) "
        f"AND s.last_unread_seq>{T._subtree_mark(c, v)}"
    )
    unread = c.execute(unread_sql, {"me": v.actor, "floor": floor, "to_viewer": json.dumps(sorted(to_viewer))})
    return sorted(to_viewer.union(row[0] for row in unread))


def _sidebar_page(c: Any, v: Any, cursor: Any, limit: Any, sort: Any) -> dict[str, Any]:
    T = _T()
    limit = max(1, min(int(limit or 50), T.MAX_PAGE))
    names = v.member_names(c)
    needing = T._attention_roots(c, v)
    history = T._history_only_roots(c, v)
    args = {
        "me": v.actor,
        "needing": json.dumps(sorted(needing)),
        "mentioned": json.dumps(sorted(root for root, extra in needing.items() if extra.get("mentioned"))),
        "history": json.dumps(history),
        "to_viewer": json.dumps(sorted(to_viewer_ids(c, v))),
        "fetch": limit * 3,
        **{f"name{i}": name for i, name in enumerate(names)},
    }
    marks = ",".join(f":name{i}" for i in range(len(names)))
    is_needing = "r.id IN (SELECT value FROM json_each(:needing))"
    is_history = "r.id IN (SELECT value FROM json_each(:history))"
    activity = (
        f"COALESCE(CASE WHEN {is_history} THEN (SELECT MAX(h.seq) FROM messages h WHERE h.conversation_id=r.id "
        f"AND h.legacy_audience IS NOT NULL) ELSE (SELECT MAX(s.last_seq) FROM conversations s "
        f"WHERE s.root_id=r.id AND {T._SUBTREE_OPEN}) END,0)"
    )
    by_person, to_viewer = T.unread_terms(c, v)
    by_person = f"(r.id IN (SELECT value FROM json_each(:unread)) AND {by_person})"
    place = f"CASE WHEN {is_needing} THEN 0 WHEN NOT {is_history} AND ({by_person} OR {to_viewer}) THEN 1 ELSE 2 END"
    # The order a page is ranked and paged by, ascending: Needs attention (0) first, then by `sort`.
    rank = {
        None: "place",
        "recent": f"CASE WHEN {is_needing} THEN 0 ELSE 1 END",
    }[sort]
    # A task's thread lists only while it has unread for the viewer, or an open @ of them (read or not, until they reply:
    # Needs you lists no @, #4762): its parties (maker, requester, owner) and anyone who posted in it are no reason on
    # their own. The full Threads page, the Tasks page and search still show it.
    is_task = "COALESCE(r.audience,'participants')='task'"
    is_mentioned = "r.id IN (SELECT value FROM json_each(:mentioned))"
    from . import rooms

    open_root = "r.parent_id IS NULL AND r.archived_at IS NULL AND r.closed_at IS NULL"
    theirs = (
        f"(r.audience IN ('company','team') OR r.owner_id=:me OR {is_needing} OR EXISTS (SELECT 1 FROM "
        f"thread_members m WHERE m.thread_id=r.id AND m.actor IN ({marks})) OR r.id IN (SELECT s.root_id FROM "
        f"thread_followers f JOIN conversations s ON s.id=f.thread_id WHERE f.actor=:me AND f.following=1 "
        f"AND {T._SUBTREE_OPEN} AND s.root_id IS NOT NULL) OR EXISTS (SELECT 1 FROM "
        f"{T._PARTICIPANTS.format(r='r')} WHERE value=:me))"
    )
    # The roots either list can show, read once: most open roots are tasks' threads with nothing unread, and looking
    # for a person's message in each one, for both lists, read the whole company's threads from disk. The lists then
    # test only these ids, by the exact rules.
    args["unread"] = json.dumps(T.maybe_unread_roots(c, v))
    is_dm = "COALESCE(r.audience,'participants') IN ('personal','participants')"
    # Owner and legacy JSON participants can list a room without any membership or follower row. Scan only
    # open non-task roots for those, and seek candidate tasks by id. The two sets cannot overlap.
    listable: tuple[list[str], list[str]] = ([], [])
    for rid, dm in c.execute(
        f"SELECT r.id, {is_dm} FROM conversations r INDEXED BY conversations_open_non_task_roots "
        f"WHERE {open_root} AND COALESCE(r.audience,'participants')<>'task' AND {theirs} "
        "UNION ALL SELECT r.id, 0 FROM (SELECT value FROM json_each(:unread) UNION SELECT value FROM json_each(:mentioned)) l "
        f"CROSS JOIN conversations r ON r.id=l.value WHERE {open_root} AND {is_task} AND {theirs}",
        args,
    ):
        listable[dm].append(rid)
    where = [
        open_root,
        f"NOT {rooms.side_assistant_sql('r.id')}",  # the Assistant's own list's, before the page is cut
        f"(NOT {is_task} OR {by_person} OR {to_viewer} OR {is_mentioned})",
        T.readable_sql(c, v, "r", per_row=True),
    ]
    positions = T._sidebar_positions(cursor)

    def section(ids: list[str], position: Any) -> tuple[list[Any], bool]:
        """One list's rows, ranked and paged by its own position, and whether more follow."""
        if position == T._SIDEBAR_DONE or not ids:
            return [], False
        after, at = "", {}
        if position:
            at_place, at_seq, at_id = position
            at = {"at_place": at_place, "at_seq": at_seq, "at_id": at_id}
            after = (
                "WHERE rank>:at_place OR (rank=:at_place AND (activity<:at_seq OR (activity=:at_seq AND id<:at_id))) "
            )
        sql = (
            f"SELECT * FROM (SELECT r.*, {rank} AS rank FROM (SELECT r.*, {activity} AS activity, {place} AS place "
            "FROM json_each(:listable) l CROSS JOIN conversations r ON r.id=l.value WHERE "
            + " AND ".join(where)
            + f") r) {after}ORDER BY rank, activity DESC, id DESC LIMIT :fetch"
        )
        found = [dict(r) for r in c.execute(sql, {**args, **at, "listable": json.dumps(ids)})]
        v._members.update(T._prefetch_members(c, v, [r["id"] for r in found]))
        # A task's thread is read only while it has unread for the viewer, and each readable check reads its task
        # (denial -> _task_readable -> the task): the page's tasks are read together, once. No check reads their tags.
        H.prime_tasks(c, {r["task_id"] for r in found if r.get("task_id")}, with_tags=False)
        rows: list[Any] = []
        for r in found:
            if not T.thread_readable(c, v, r):
                continue
            if len(rows) >= limit:
                return rows, True
            rows.append(r)
        return rows, False

    listed = [section(listable[i], positions[i]) for i in (0, 1)]
    every = [r for rows, _ in listed for r in rows]
    pairs: dict[Any, Any] = T._one_dm_pairs(c, v) if not cursor else {}
    summaries = T.subtree_summaries(c, v, list(dict.fromkeys([r["id"] for r in every] + list(pairs))))
    followers = T._followers_of(c, v, [r["id"] for r in every])
    dms = T.dm_with(c, v, every)
    pins = T.pin_rows(c, v.actor, [r["id"] for r in every])
    calls = T.live_calls(c, [r["id"] for r in every])
    T._prime_names(c, v, every)  # each row's name (view -> _name) then reads none

    def items_of(rows: Any, more: Any) -> tuple[list[Any], Any]:
        """Each row as its list shows it, up to half a page's bytes, so a long list leaves the other room; and its next
        position."""
        found, budget = cast("list[Any]", []), T.MAX_PAGE_BYTES // 2
        for r in rows:
            summary = summaries.get(r["id"]) or {"unread": 0, "activity": False}
            item = T.view(
                c,
                v,
                r,
                summary=summary,
                dm=dms.get(r["id"]),
                follower=followers.get(r["id"], {}),
                pins=pins,
                calls=calls,
            )
            item["activity_seq"] = r["activity"]
            if needing.get(r["id"], {}).get("new_at"):
                item["new_at"] = needing[r["id"]]["new_at"]
            if r["id"] not in history and summary.get("last_message_at"):
                item["last_message_at"] = summary["last_message_at"]
            budget -= len(json.dumps(item, default=str))
            if budget < 0:
                more = True
                break
            found.append((r, item))
        tail = found[-1] if found else None
        return (
            found,
            f"{tail[0]['rank']}:{tail[1]['activity_seq']}:{tail[1]['id']}" if more and tail else T._SIDEBAR_DONE,
        )

    (threads_found, threads_next), (dms_found, dms_next) = items_of(*listed[0]), items_of(*listed[1])
    attention = sorted(
        ((r, item) for r, item in threads_found + dms_found if r["place"] == 0),
        key=lambda pair: (pair[1]["activity_seq"], pair[1]["id"]),
        reverse=True,
    )
    return {
        "attention": [{**needing[r["id"]], **item} for r, item in attention],
        "threads": [item for _, item in threads_found],
        "dms": [item for _, item in dms_found],
        **T._dm_counts(c, v, cursor, pairs=pairs, summaries=summaries),
        "next_cursor": None if threads_next == dms_next == T._SIDEBAR_DONE else f"{threads_next}|{dms_next}",
    }


# ----------------------------------------------------------------------------- outside destinations (other tracks)
def add_outside_delivery(c: Any, thread_id: Any, recipient: Any, *, added_by: Any = H.TICO_ACTOR):
    """Link an outside destination (`slack:<channel>`) to a thread: every later message gets a
    delivery for it."""
    T = _T()
    if not str(recipient).startswith("slack:"):
        raise Problem("recipient", "An outside destination is slack:<channel>", 422)
    row = T.thread_row(c, thread_id)
    if row is None:
        raise Problem("not_found", "Thread not found", 404)
    root = T.root_of(c, row)
    if T.audience_of(root) == "entity":
        raise Problem("audience", "An outside inbox thread cannot be bridged to Slack", 422)
    T.refuse_while_private_call(c, root)
    now = T._now()
    c.execute(
        "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
        "VALUES(?,?,?,'member',?,?,?)",
        (T._new_id(), row["id"], recipient, added_by, now, now),
    )
    T._event(c, added_by, "thread.outside_linked", row["id"], {"recipient": recipient})
    return {"thread_id": row["id"], "recipient": recipient}


def remove_outside_member(c: Any, principal: Any, thread_id: Any, actor: Any):
    """Take an outside destination (`slack:<channel>`) off a thread: its member row goes and its
    unsent deliveries become `moot`. One check: Manage on the thread, or an admin (who runs the bridges); a system
    write (an actor string) is Tico's only. Idempotent: a destination not linked returns removed False."""
    T = _T()
    who, v = T._actor_of(principal)
    recipient = str(actor or "")
    if not recipient.startswith(T.DELIVERY_PREFIXES):
        raise Problem("recipient", "An outside destination is slack:<channel>", 422)
    if v is not None:
        row = T.require(c, v, thread_id)
        if not (T.can_manage(c, v, row) or (v.is_person and v.admin(c))):
            raise Problem("forbidden", "Only someone who manages this thread, or an admin, can do that", 403)
    else:
        if who != H.TICO_ACTOR:
            raise Problem("forbidden", "Only Tico itself changes a thread's outside links without a viewer", 403)
        row = T.thread_row(c, thread_id)
        if row is None:
            raise Problem("not_found", "Thread not found", 404)
    gone = c.execute("DELETE FROM thread_members WHERE thread_id=? AND actor=?", (row["id"], recipient)).rowcount
    if gone:
        c.execute(
            "UPDATE message_deliveries SET state='moot', updated_at=? WHERE thread_id=? AND recipient=? "
            "AND state='pending'",
            (T._now(), row["id"], recipient),
        )
        T._event(c, who, "thread.outside_removed", row["id"], {"recipient": recipient})
        T._audit(c, who, "thread:" + row["id"], {"outside_member": recipient}, None)
    return {"thread_id": row["id"], "recipient": recipient, "removed": bool(gone)}


def outside_due(c: Any, prefix: Any, limit: Any = 50):
    """Outside deliveries due to send for one destination kind, oldest first."""
    T = _T()
    if prefix not in T.DELIVERY_PREFIXES and prefix + ":" not in T.DELIVERY_PREFIXES:
        raise Problem("recipient", "slack:", 422)
    prefix = prefix if prefix.endswith(":") else prefix + ":"
    # Repeat the partial index predicate (message_deliveries_outside) when the prefix is covered by it.
    outside_filter = (
        "AND (d.recipient LIKE 'slack:%' OR d.recipient LIKE 'peer:%') " if prefix in ("slack:", "peer:") else ""
    )
    rows = c.execute(
        "SELECT d.*, m.body, m.sender_id, m.origin_id, m.deleted_at, m.conversation_id "
        f"FROM message_deliveries d JOIN messages m ON m.id=d.message_id WHERE d.recipient LIKE ? {outside_filter}"
        "AND d.state='pending' AND (d.next_attempt_at IS NULL OR d.next_attempt_at<=?) "
        "ORDER BY d.created_at LIMIT ?",
        (prefix + "%", T._now(), max(1, min(int(limit), 500))),
    ).fetchall()
    return [dict(r) for r in rows]


def settle_delivery(c: Any, delivery_id: Any, state: Any, error: Any = None):
    T = _T()
    if state not in T.STATES:
        raise Problem("state", "Unknown delivery state", 422)
    now = T._now()
    c.execute(
        "UPDATE message_deliveries SET state=?, error=?, attempts=attempts+1, updated_at=?, "
        "delivered_at=CASE WHEN ?='delivered' THEN ? ELSE delivered_at END WHERE id=?",
        (state, error, now, state, now, delivery_id),
    )
    return {"id": delivery_id, "state": state}


# ----------------------------------------------------------------------------- a migrated Home's earlier messages
def _earlier(c: Any, v: Any, row: Any) -> dict[str, Any]:
    """`{"earlier": {"count": n}}` for a manager of a bot on its Home's root while shared-room history is still closed:
    what the control to open it needs, whether or not this manager already reads that history. Nobody else gets a count."""
    T = _T()
    found = T.legacy_home(c, row["id"]) if row["id"] == (row.get("root_id") or row["id"]) else None
    owner = str(cast(Any, found or {}).get("owner_id") or "")
    if not owner.startswith("bot:") or not v.is_person:
        return {}
    from . import teammate_access

    if not cast(Any, teammate_access).can(c, v.who, "manage", owner, auth=v.auth):
        return {}
    count = c.execute(
        "SELECT COUNT(*) FROM messages WHERE conversation_id=? AND legacy_audience IS NOT NULL", (row["id"],)
    ).fetchone()[0]
    return {"earlier": {"count": count}} if count else {}


def open_earlier_messages(c: Any, principal: Any, slug: Any):
    """A manager of the bot opens its Home's earlier (shared-room) messages to the Home's Read audience."""
    T = _T()
    actor, v = T._actor_of(principal)
    owner = "bot:" + cast(Any, H).actor_id("bot:" + str(slug))
    if v is not None:
        from . import teammate_access

        if not cast(Any, teammate_access).can(c, v.who, "manage", owner, auth=v.auth):
            raise Problem("forbidden", "Only whoever manages this bot opens its earlier messages", 403)
    n = c.execute("UPDATE messages SET legacy_audience=NULL WHERE legacy_audience=?", ("shared:" + str(slug),)).rowcount
    T._event(c, actor, "thread.earlier_opened", owner, {"messages": n})
    T._audit(c, actor, "home:" + owner, {"legacy_audience": "shared:" + str(slug)}, {"legacy_audience": None})
    return {"home": owner, "messages": n}


# ----------------------------------------------------------------------------- sessions (contract §8)
def audience_class(conv: Any, message: Any = None):
    """`private` for a members, personal, participants or meeting thread, or a legacy-audience input; else
    `public`. The runner keys a turn's session on it (clients/sessions.py)."""
    T = _T()
    if not conv:
        return "public"
    if T.audience_of(conv) in T.PRIVATE_AUDIENCES:
        return "private"
    if message and message.get("legacy_audience"):
        return "private"
    return "public"


# A reader with no standing of its own: what it may read, every reader of the thread may.
_NO_STANDING = "bot:~audience"


def _narrower_than_thread(c: Any, message: Any):
    T = _T()
    if message.get("legacy_audience"):
        return True
    if not message.get("restricted"):
        return False
    from . import task_privacy

    refs: Any = cast(Any, H)._json(message.get("refs"), {}) or {}
    if isinstance(refs, dict) and cast(Any, refs).get("carries"):
        source = c.execute("SELECT * FROM messages WHERE id=?", (refs["carries"],)).fetchone()
        if source and source["legacy_audience"]:
            return True
    return not cast(Any, task_privacy).message_readable(c, T._NO_STANDING, message, current=True)


def message_narrower(c: Any, message: Any):
    """Whether some reader of a message's thread may not read it, by its row as stored. A reply is flagged `restricted`
    for its `turn_id` alone; this asks what it draws on, so an ordinary one is not narrower."""
    T = _T()
    row = c.execute("SELECT * FROM messages WHERE id=?", (cast(Any, message or {}).get("id"),)).fetchone()
    return bool(row) and T._narrower_than_thread(c, dict(row))


def mark_narrower(c: Any, history: Any):
    """Flag the messages of a public turn's page that some reader of the thread may not read (`audience_limited`): history
    kept for its old readers, or a message tied to a private task or a meeting. A public session is read back into a
    thread everyone there reads, so the runner never gives it these (contract section 8). The page itself stays whole:
    the runner's cursor is a message id on it."""
    T = _T()
    if not history:
        return history
    marks = ",".join("?" * len(history))
    rows = {
        r["id"]: dict(r) for r in c.execute(f"SELECT * FROM messages WHERE id IN ({marks})", [m["id"] for m in history])
    }
    for message in history:
        stored = rows.get(message["id"])
        if stored and T._narrower_than_thread(c, stored):
            message["audience_limited"] = True
    return history


def private_task_thread(c: Any, conv: Any):
    return bool(conv and conv.get("task_id") and H.task_private(c, H.task_untagged(c, conv["task_id"]) or {}))
