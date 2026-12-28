# pyright: strict
"""Creating threads: `create` and its plan, direct messages (`dm`, `personal_dm`), a bot's or person's Home (`home`),
membership checks, thread search, sub-threads and their titles (`sub_thread`, `sub_thread_title`) and where a run's
reply goes (`reply_destination`).

Split out of threads.py, which re-exports every name here, so `threads.create` and `from .threads import ...` callers
are unchanged. This module imports nothing from threads at load, so threads can import it; it reaches threads' names
(its own moved ones too) through `_T()` when it runs, typed as the threads module itself, so a test that patches
`threads.SUB_THREAD_TITLE` patches every caller. The contract is docs/dev/threads-contract.md.
"""

import re
from typing import Any, cast

from .thread_narrow import got, has
from .store import H, Problem

# What threads re-exports: the private ones too, which threads itself and its callers use.
__all__ = [
    "_insert_thread",
    "create",
    "NAME_REQUIRED",
    "name_problem",
    "require_name",
    "_create_plan",
    "_create_from",
    "_require_write",
    "dm",
    "_dm_members_for",
    "_open_dm",
    "personal_dm",
    "in_membership",
    "_in_it_together",
    "_may_see",
    "search",
    "home",
    "SUB_THREAD_TITLE",
    "_MARKDOWN",
    "_MENTION",
    "sub_thread_title",
    "_derived_title",
    "_shown_title",
    "sub_thread",
    "reply_destination",
]


def _T():  # typed by inference as the threads module itself, so moved code is checked against it
    from . import threads

    return threads


# ----------------------------------------------------------------------------- creating threads
def _insert_thread(
    c: Any,
    actor: Any,
    *,
    title: Any,
    audience: Any,
    audience_group_id: Any = None,
    owner_id: Any = None,
    parent: Any = None,
    parent_message_id: Any = None,
    task_id: Any = None,
    kind: Any = "chat",
    participants: Any = (),
    thread_id: Any = None,
    entity_id: Any = None,
    connection_id: Any = "",
):
    T = _T()
    tid = thread_id or T._new_id()  # pyright: ignore[reportPrivateUsage]
    now = T._now()  # pyright: ignore[reportPrivateUsage]
    if parent is not None:
        root = has(T.root_of(c, parent), "get")
        audience, audience_group_id, task_id = root.get("audience"), root.get("audience_group_id"), root.get("task_id")
        path = (parent.get("path") or f"/{parent['id']}/") + tid + "/"
        root_id = root["id"]
        personal_tainted = int(bool(root.get("personal_tainted")))
    else:
        path, root_id = f"/{tid}/", tid
        personal_tainted = 0
    people = list(dict.fromkeys([actor] + [p for p in participants if p != actor])) if participants else [actor]
    c.execute(
        "INSERT INTO conversations(id,kind,subject,task_id,participants,created_at,last_message_at,closed_at,"
        "scope,owner_id,room_key,audience,audience_group_id,parent_id,parent_message_id,root_id,path,"
        "last_seq,last_unread_seq,archived_at,updated_at,entity_id,connection_id,personal_tainted) "
        "VALUES(?,?,?,?,?,?,NULL,NULL,?,?,NULL,?,?,?,?,?,?,0,0,NULL,?,?,?,?)",
        # The legacy scope as hubdb writes it (scope is NOT NULL). Who reads a thread is its root's audience.
        (
            tid,
            kind,
            str(title or "")[: T.MAX_TITLE],
            task_id,
            H._dump(people),  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
            now,
            "task" if task_id else "direct",
            owner_id,
            audience,
            audience_group_id,
            parent["id"] if parent is not None else None,
            parent_message_id,
            root_id,
            path,
            now,
            entity_id,
            connection_id,
            personal_tainted,
        ),
    )
    return T.thread_row(c, tid)


def create(
    c: Any,
    principal: Any,
    *,
    title: Any = "",
    audience: Any = "members",
    audience_group_id: Any = None,
    members: Any = (),
    parent_message_id: Any = None,
    task_id: Any = None,
    kind: Any = "chat",
    pin_for_members: Any = False,
):
    """A new root thread (or, with `parent_message_id`, that message's sub-thread). The starter is its owner member.
    A thread made with its first message is `post(..., start={...})`: a held first message makes no thread.
    `pin_for_members` pins the new root for its starter and every person added (`_create_from`)."""
    T = _T()
    if parent_message_id:
        return T.view(c, principal, T.sub_thread(c, principal, parent_message_id))
    row = T._create_from(  # pyright: ignore[reportPrivateUsage]
        c,
        principal,
        T._create_plan(  # pyright: ignore[reportPrivateUsage]
            c,
            principal,
            title=title,
            audience=audience,
            audience_group_id=audience_group_id,
            members=members,
            task_id=task_id,
            kind=kind,
            pin_for_members=pin_for_members,
        ),
    )
    return T.view(c, principal, T.thread_row(c, got(row)["id"]))


NAME_REQUIRED = "Group chats need a name."


def name_problem(actor: Any):
    """The 422 for a new thread with no title that needs one. A bot is told how to pass it."""
    T = _T()
    detail = T.NAME_REQUIRED
    if str(actor or "").startswith("bot:"):
        detail += (
            " Pass a title: `title` in tico_thread_create or tico_thread_dm_group, or --title on tico thread create "
            "and tico thread dm-group. Only a DM with one teammate may be unnamed."
        )
    return Problem("name_required", detail, 422)


def require_name(actor: Any, audience: Any, title: Any, others: Any):
    """Only a DM with one teammate may be unnamed: a group DM (`others` is who else is in it) and every members, team or
    company thread need a title. A task's thread takes its task's."""
    T = _T()
    if str(title or "").strip() or audience == "task" or (audience == "personal" and others < 2):
        return
    raise T.name_problem(actor)


def _create_plan(
    c: Any,
    principal: Any,
    *,
    title: Any = "",
    audience: Any = "members",
    audience_group_id: Any = None,
    members: Any = (),
    task_id: Any = None,
    kind: Any = "chat",
    pin_for_members: Any = False,
):
    """Every check a new root thread needs, writing nothing: what `_create_from` then makes."""
    T = _T()
    actor, v = T._actor_of(principal)  # pyright: ignore[reportPrivateUsage]
    if audience not in ("company", "team", "members", "task", "personal"):
        raise Problem("audience", "A new thread is company, team, members, task or personal", 422)
    if audience == "team":
        if not audience_group_id or audience_group_id not in T._group_ids(c):  # pyright: ignore[reportPrivateUsage]
            raise Problem("audience", "A team thread names its group", 422)
    if audience == "task":
        if not task_id or (v is not None and not T._task_readable(c, v, task_id)):  # pyright: ignore[reportPrivateUsage]
            raise Problem("not_found", "Task not found", 404)
    H._writer(c, actor, task_id=task_id)  # pyright: ignore[reportPrivateUsage]
    if audience in ("company", "team") and v is not None and not v.is_person:
        raise Problem("forbidden", "A bot starts members threads; a person makes them public", 403)
    resolved: list[str] = []
    for m in members or ():
        target = H.resolve_actor(c, m) if not str(m).startswith("group:") else m
        if not target:
            raise Problem("not_found", "Unknown teammate", 404)
        if target != actor:
            T._require_write(c, v, target)  # pyright: ignore[reportPrivateUsage]
            resolved.append(target)
    T.require_name(actor, audience, title, len(set(resolved)))
    return {
        "title": title,
        "audience": audience,
        "audience_group_id": audience_group_id,
        "members": resolved,
        "task_id": task_id,
        "kind": kind,
        "pin_for_members": bool(pin_for_members),
    }


def _create_from(c: Any, principal: Any, plan: Any):
    T = _T()
    actor, _v = T._actor_of(principal)  # pyright: ignore[reportPrivateUsage]
    audience, resolved = plan["audience"], plan["members"]
    owner = actor if audience != "task" else None
    # On a public thread a bot's participation is its grant (`_bot_standing`); a person already reads it.
    bots = [m for m in resolved if T._public_member(c, m)] if audience in T.PUBLIC_AUDIENCES else ()  # pyright: ignore[reportPrivateUsage]
    row = T._insert_thread(  # pyright: ignore[reportPrivateUsage]
        c,
        actor,
        title=plan["title"],
        audience=audience,
        audience_group_id=plan["audience_group_id"],
        owner_id=owner,
        task_id=plan["task_id"],
        kind=plan["kind"],
        participants=bots,
    )
    now = T._now()  # pyright: ignore[reportPrivateUsage]
    if audience in ("members", "personal"):
        for who, role in [(actor, "owner")] + [(m, "member") for m in resolved]:
            c.execute(
                "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (T._new_id(), got(row)["id"], who, role, actor, now, now),  # pyright: ignore[reportPrivateUsage]
            )
    for who in [actor] + resolved:
        T._follow(c, got(row)["id"], who, "starter" if who == actor else "joined", 0)  # pyright: ignore[reportPrivateUsage]
    if plan.get("pin_for_members"):
        for who in dict.fromkeys([actor] + [m for m in resolved if m.startswith("human:")]):
            c.execute(
                "INSERT INTO thread_pins(id,thread_id,actor,pinned,created_at,updated_at) VALUES(?,?,?,1,?,?) "
                "ON CONFLICT(thread_id,actor) DO UPDATE SET pinned=1, updated_at=excluded.updated_at",
                (T._new_id(), got(row)["id"], who, now, now),  # pyright: ignore[reportPrivateUsage]
            )
    T._event(c, actor, "thread.created", got(row)["id"], {"audience": audience, "members": resolved})  # pyright: ignore[reportPrivateUsage]
    T._emit_thread_created(c, row)  # pyright: ignore[reportPrivateUsage]
    T._audit(  # pyright: ignore[reportPrivateUsage]
        c,
        actor,
        "thread:" + got(row)["id"],
        None,
        {
            "audience": audience,
            "title_length": len(got(row)["subject"] or ""),
            "members": resolved,
            **({"pinned_for_members": True} if plan.get("pin_for_members") else {}),
        },
    )
    return row


def _require_write(c: Any, v: Any, target: Any):
    """Adding a teammate to a thread needs Write on them, or the reply-back rule."""
    T = _T()
    if v is None:
        return
    from . import teammate_access

    if str(target).startswith(T.DELIVERY_PREFIXES):
        return  # an outside destination: not a teammate here
    try:
        levels = cast(dict[str, bool], teammate_access.levels_for(c, v.who, target, auth=v.auth))  # pyright: ignore[reportUnknownMemberType]
    except (ValueError, KeyError):
        raise Problem("not_found", "Unknown teammate", 404) from None
    if not levels["see"]:
        raise Problem("not_found", "Unknown teammate", 404)
    if not levels["write"] and not teammate_access.may_reply(c, v.who, target):  # pyright: ignore[reportUnknownMemberType]
        raise Problem("forbidden", f"You can see {target} but not add them. Ask whoever manages them for Write.", 403)


def dm(c: Any, principal: Any, members: Any, *, title: Any = "", make: Any = True, private: Any = False):
    """A personal thread with exactly these teammates: the open one, or a new one. With a first message it is
    `post(..., start={"dm": members})`: a held first message makes no DM. `make=False` only looks: with no DM yet it
    answers as starting one would, then a 404, so opening a teammate's DM tab leaves nothing behind."""
    T = _T()
    actor, v = T._actor_of(principal)  # pyright: ignore[reportPrivateUsage]
    resolved = T._dm_members_for(c, actor, members)  # pyright: ignore[reportPrivateUsage]
    # Write gates starting a DM (`_create_plan`). Opening one you are already in needs nothing more.
    existing = T._open_dm(c, actor, resolved, legacy=not private)  # pyright: ignore[reportPrivateUsage]
    if existing and (v is None or T.denial(c, v, T.thread_row(c, existing)) is None):
        return T.view(c, principal, T.thread_row(c, existing))
    if not make:
        for target in resolved:
            T._require_write(c, v, target)  # pyright: ignore[reportPrivateUsage]
        raise Problem("no_dm", "No DM yet", 404)
    return T.create(c, principal, title=title, audience="personal", members=resolved)


def _dm_members_for(c: Any, actor: Any, members: Any):
    resolved: list[str] = []
    for m in members or ():
        target = H.resolve_actor(c, m)
        if not target:
            raise Problem("not_found", "Unknown teammate", 404)
        if target != actor and target not in resolved:
            resolved.append(target)
    if not resolved:
        raise Problem("members", "Name who the DM is with", 422)
    return resolved


def _open_dm(c: Any, actor: Any, resolved: Any, legacy: Any = True):
    """The open personal thread with exactly `resolved` and the actor, or None. `legacy` False: only a member-private
    one (audience personal, its members exactly these), never an older chat read by its participant list. With the
    Assistant, of a person's many threads with it, their Main (rooms.main_assistant_room)."""
    from . import rooms

    found = _find_dm(c, actor, resolved, legacy)
    room = H.conversation(c, found) if found else None
    if room and room.get("scope") == rooms.PERSONAL and room.get("room_key") == rooms.ASSISTANT_ROOM:
        return rooms.main_assistant_id(c, room.get("owner_id")) or found
    return found


def _find_dm(c: Any, actor: Any, resolved: Any, legacy: Any):
    """`_open_dm`'s match, the most recently active first."""
    T = _T()
    want = set(resolved) | {actor}
    # One statement, since it runs under the write lock: of the actor's 500 most recent, the first whose members are
    # exactly `want`. A thread holds an actor once (UNIQUE(thread_id, actor)), so equal counts mean equal sets.
    found = c.execute(
        "SELECT d.id FROM (SELECT c.id, c.last_seq FROM conversations c JOIN thread_members m ON m.thread_id=c.id "
        "WHERE c.audience='personal' AND c.parent_id IS NULL AND c.closed_at IS NULL "
        "AND c.archived_at IS NULL AND m.actor=? ORDER BY c.last_seq DESC LIMIT 500) d "
        "JOIN thread_members tm ON tm.thread_id=d.id GROUP BY d.id "
        f"HAVING COUNT(*)=? AND SUM(tm.actor IN ({','.join('?' * len(want))}))=? "
        "ORDER BY d.last_seq DESC, d.id LIMIT 1",
        (actor, len(want), *want, len(want)),
    ).fetchone()
    if found:
        return found[0]
    if not legacy:
        return None
    # A legacy direct DM (`audience='participants'`) or keyed personal bot chat (`audience='personal'` with no
    # `thread_members` rows) matches by participants. Modern `audience='personal'` member DMs are matched above.
    for r in c.execute(
        "SELECT c.id, c.participants, c.scope, c.owner_id FROM conversations c "
        "WHERE (c.audience='participants' OR (c.audience='personal' AND NOT EXISTS ("
        "SELECT 1 FROM thread_members tm WHERE tm.thread_id=c.id))) "
        "AND c.kind='chat' AND c.task_id IS NULL AND c.parent_id IS NULL "
        "AND c.closed_at IS NULL AND c.archived_at IS NULL "
        "AND COALESCE(c.scope,'direct') IN ('direct','personal') "
        f"AND EXISTS (SELECT 1 FROM {T._PARTICIPANTS.format(r='c')} WHERE value=?) "  # pyright: ignore[reportPrivateUsage]
        "ORDER BY COALESCE(c.last_message_at,c.created_at) DESC LIMIT 200",
        (actor,),
    ):
        if set(H._json(r[1], []) or []) == want and (r[2] != "personal" or r[3] == actor):  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
            return r[0]
    return None


def personal_dm(c: Any, thread_id: Any, actor: Any, people: Any):
    """Make a row a legacy writer just opened a DM as `threads.dm` makes one: `personal`, read by its members only, so
    no owner inspection applies to it. The scope stays as `_insert_thread` writes it."""
    T = _T()
    now = T._now()  # pyright: ignore[reportPrivateUsage]
    c.execute(
        "UPDATE conversations SET audience='personal', owner_id=?, updated_at=? WHERE id=?", (actor, now, thread_id)
    )
    for who in people:
        c.execute(
            "INSERT OR IGNORE INTO thread_members(id,thread_id,actor,role,added_by,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (T._new_id(), thread_id, who, "owner" if who == actor else "member", actor, now, now),  # pyright: ignore[reportPrivateUsage]
        )
        T._follow(c, thread_id, who, "starter" if who == actor else "joined", 0)  # pyright: ignore[reportPrivateUsage]


def in_membership(c: Any, thread: Any, actor: Any):
    """Whether `actor` is one of the thread's own people: on its root's participant list or among its members, directly
    or through a group. Unlike `audience_has`, a company thread's readers are not all in it."""
    T = _T()
    root = T.root_of(c, thread)
    if root is None:
        return False
    if actor in (root.get("participants") or []):
        return True
    v = T.actor_viewer(c, actor)
    names = v.member_names(c) if v is not None else [actor]  # pyright: ignore[reportUnknownMemberType]
    return (
        c.execute(
            "SELECT 1 FROM thread_members WHERE thread_id=? AND actor IN (%s) LIMIT 1" % ",".join("?" * len(names)),
            (root["id"], *names),
        ).fetchone()
        is not None
    )


def _in_it_together(c: Any, thread: Any, actor: Any, other: Any):
    T = _T()
    return T.in_membership(c, thread, actor) and T.in_membership(c, thread, other)


def _may_see(c: Any, v: Any, target: Any):
    T = _T()
    from . import teammate_access

    if str(target).startswith(T.OUTSIDE_PREFIXES):
        return True  # not a teammate here: the outside destination's own rules apply
    try:
        return cast(dict[str, bool], teammate_access.levels_for(c, v.who, target, auth=v.auth))["see"]  # pyright: ignore[reportUnknownMemberType]
    except (ValueError, KeyError):
        return False


def search(c: Any, v: Any, query: Any, *, limit: Any = 20, before: Any = None):
    """Message search as this viewer: `thread_search` over C1, each hit decided in full and its author named as `Known`
    says. The SQL only narrows; a hit is shown when `message_readable` says so (a private task, a restricted message)."""
    T = _T()
    from . import thread_search

    from . import rooms

    viewer = T.viewer(None, v)
    # A person finds what a timeline shows: Tico's notices to a bot have no seq (H.run_notice).
    shown = "" if viewer.is_bot else " AND m.seq IS NOT NULL"
    # An Assistant thread beside Main, and its sub-threads, are found in the Assistant's own list, not here.
    beside = f" AND NOT {rooms.side_assistant_sql('COALESCE(cv.root_id, cv.id)')}"
    found = cast(
        dict[str, Any],
        thread_search.search(  # pyright: ignore[reportUnknownMemberType]
            c,
            query,
            thread_sql=f"({T.readable_sql(c, viewer, 'cv')}){beside}",
            message_sql=f"({T.message_sql(c, viewer, 'm')}){shown}",
            readable=lambda m: T.message_readable(c, viewer, m),  # pyright: ignore[reportUnknownLambdaType]
            limit=limit,
            before=before,
        ),
    )
    known = viewer.known(c)
    refs_of = (
        {
            r[0]: r[1]
            for r in c.execute(
                "SELECT id, refs FROM messages WHERE id IN (%s)" % ",".join("?" * len(found["hits"])),
                [h["message_id"] for h in found["hits"]],
            )
        }
        if found["hits"]
        else {}
    )
    named = T.shown_names(c, viewer, [h["thread_id"] for h in found["hits"] if not h["title"]])
    hits: list[dict[str, Any]] = []
    for hit in found["hits"]:  # the sender's `source` needs the message's refs (a Tico line's kind)
        shown = known.message(
            {
                "sender_id": hit["sender_id"],
                "conversation_id": hit["thread_id"],
                "refs": H._json(refs_of.get(hit["message_id"]), {}) or {},  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]
            }
        )
        hits.append({**hit, "sender_id": shown["sender_id"], "source": shown["source"]})
    # A hit in a thread with no title is named as the thread is (`shown_names`).
    hits = [{**h, "title": h["title"] or named.get(h["thread_id"], "")} for h in hits]
    return {**found, "hits": hits}


def home(c: Any, owner_id: Any, *, create: Any = True):
    """The open Home of a bot, person or group, made on first use."""
    T = _T()
    owner = str(owner_id or "")
    if not owner.startswith(("bot:", "human:", "group:")):
        raise Problem("not_found", "Unknown teammate", 404)
    if owner.startswith("bot:"):
        owner = H.resolve_actor(c, owner) or owner  # a bot named by its slug: the Home is stored under its id
    row = c.execute(
        "SELECT id FROM conversations WHERE audience IN ('home','shared') AND parent_id IS NULL AND owner_id=? "
        "AND closed_at IS NULL AND archived_at IS NULL ORDER BY CASE audience WHEN 'home' THEN 0 ELSE 1 END, "
        "COALESCE(last_message_at,created_at) DESC LIMIT 1",
        (owner,),
    ).fetchone()
    if row:
        return T.thread_row(c, row[0])
    if not create:
        return None
    kind, ident = owner.split(":", 1)
    if kind == "bot" and not H.bot(c, ident):
        raise Problem("not_found", "Unknown teammate", 404)
    if kind == "human" and not H.human(c, ident):
        raise Problem("not_found", "Unknown teammate", 404)
    if kind == "group" and ident not in T._group_ids(c):  # pyright: ignore[reportPrivateUsage]
        raise Problem("not_found", "Unknown teammate", 404)
    name = ident
    if kind == "bot":
        b: dict[str, Any] = H.bot(c, ident) or {}
        name = b.get("display_name") or b.get("name") or ident
    elif kind == "human":
        human: dict[str, Any] = H.human(c, ident) or {}
        name = human.get("name") or ident
    row = T._insert_thread(  # pyright: ignore[reportPrivateUsage]
        c,
        H.TICO_ACTOR,
        title=name,
        audience="home",
        owner_id=owner,
        kind="chat",
        participants=[owner] if kind != "group" else (),
    )
    T._event(c, H.TICO_ACTOR, "thread.created", got(row)["id"], {"audience": "home", "home": owner})  # pyright: ignore[reportPrivateUsage]
    T._emit_thread_created(c, row)  # pyright: ignore[reportPrivateUsage]
    return row


SUB_THREAD_TITLE = 60
_MARKDOWN = re.compile(r"(!?\[([^\]]*)\]\([^)]*\))|[*_`~>#]+")
_MENTION = re.compile(r"(?<![\w@])@[\w.\-]+")


def sub_thread_title(body: Any):
    """A sub-thread's stored title: its parent message's first line, without markdown or @mentions, clipped to about
    60 characters at a word, with "…" when clipped. Never stored: a sub-thread's title is derived on read (`_shown_title`)
    for a viewer who reads the parent, so the parent's current first line shows, and no copy outlives a narrowed parent."""
    T = _T()
    line = next((part for part in str(body or "").splitlines() if part.strip()), "")
    line = T._MARKDOWN.sub(lambda m: m.group(2) if m.group(1) else "", line)  # pyright: ignore[reportPrivateUsage]
    line = " ".join(T._MENTION.sub("", line).split())  # pyright: ignore[reportPrivateUsage]
    if len(line) <= T.SUB_THREAD_TITLE:
        return line
    head = line[: T.SUB_THREAD_TITLE + 1]
    cut = head.rsplit(" ", 1)[0] if " " in head else line[: T.SUB_THREAD_TITLE]
    return cut.rstrip(" ,.;:-") + "…"


def _derived_title(c: Any, message_id: Any, title: Any):
    """Whether `title` is a sub-thread title its parent message gives: that message's first line, now or in an earlier
    revision of it (a sub-thread keeps the title it was made with after an edit)."""
    T = _T()
    lines = {
        T.sub_thread_title(body)
        for (body,) in c.execute(
            "SELECT substr(body, 1, 2000) FROM messages WHERE id=? UNION ALL SELECT substr(body, 1, 2000) FROM "
            "message_revisions WHERE message_id=? AND body IS NOT NULL",
            (message_id, message_id),
        )
    }
    return title in lines


def _shown_title(c: Any, v: Any, row: Any):
    """A thread's title as the viewer may read it. A title that is its parent message's first line (stored by an
    earlier build, or derived here for a sub-thread with none) shows only to a viewer who reads that parent message; any
    other stored title shows as stored."""
    T = _T()
    title = row.get("subject") or ""
    parent_id = row.get("parent_message_id")
    if not parent_id and row.get("kind") == "task" and row.get("task_id"):
        # A task's own room is named by its task as it is now: one made with no title, or before a rename, would
        # otherwise read as its people or "Thread" (the chat's box said "Message Thread").
        task: dict[str, Any] | None = H.task_untagged(c, row["task_id"])
        return str((task or {}).get("title") or "") or title
    if not parent_id or (title and not T._derived_title(c, parent_id, title)):  # pyright: ignore[reportPrivateUsage]
        return title
    parent = H.message(c, parent_id, include_deleted=True)
    if v is None or not parent or not T.message_readable(c, v, parent):
        return ""
    return title or T.sub_thread_title(parent.get("body"))


def sub_thread(c: Any, principal: Any, parent_message_id: Any):
    """The message's sub-thread, made if it has none. Two starts at once make one: the loser reads the winner's row
    (the parent_message_id index is unique)."""
    T = _T()
    actor, v = T._actor_of(principal)  # pyright: ignore[reportPrivateUsage]
    parent_message = H.message(c, parent_message_id)
    if not parent_message or T._carrier_message(parent_message):  # pyright: ignore[reportPrivateUsage]
        raise Problem("not_found", "Message not found", 404)
    parent = T.thread_row(c, parent_message["conversation_id"])
    if v is not None and (not T.message_readable(c, v, parent_message) or not T.can_post(c, v, parent)):
        raise Problem("not_found", "Message not found", 404)
    found = c.execute("SELECT id FROM conversations WHERE parent_message_id=?", (parent_message_id,)).fetchone()
    if found:
        return T.thread_row(c, found[0])
    H._message_writer(c, actor, parent_message, parent)  # pyright: ignore[reportPrivateUsage]
    import sqlite3

    try:
        c.execute("SAVEPOINT threads_sub_thread")
        # The title is stored empty: the parent's first line is derived on read (`_shown_title`), for a viewer who reads
        # that parent only, so no stored copy reaches SQL, search, events, webhooks or digests.
        row = T._insert_thread(  # pyright: ignore[reportPrivateUsage]
            c,
            actor,
            title="",
            audience=None,
            parent=parent,
            parent_message_id=parent_message_id,
            kind=has(parent, "get").get("kind") or "chat",
            owner_id=None,
        )
        for outside in T._outside(c, got(T.root_of(c, parent))["id"]):  # pyright: ignore[reportPrivateUsage]  # an outside destination follows its root's replies
            T.add_outside_delivery(c, got(row)["id"], outside, added_by=actor)
        c.execute("RELEASE threads_sub_thread")
    except sqlite3.IntegrityError:
        c.execute("ROLLBACK TO threads_sub_thread")
        c.execute("RELEASE threads_sub_thread")
        found = c.execute("SELECT id FROM conversations WHERE parent_message_id=?", (parent_message_id,)).fetchone()
        return T.thread_row(c, found[0])
    T._event(  # pyright: ignore[reportPrivateUsage]
        c, actor, "thread.sub_thread", got(row)["id"], {"parent": got(parent)["id"], "message": parent_message_id}
    )
    T._emit_thread_created(c, row)  # pyright: ignore[reportPrivateUsage]
    return row


def reply_destination(c: Any, principal: Any, thread: Any, parent_message_id: Any):
    """Where a run's reply goes: the sub-thread of `parent_message_id` when that message is in the same thread tree
    as the run's thread (made if it has none), else the run's thread. A parent from another tree never moves a reply
    there: a run answers only inside the tree its attempt was granted."""
    T = _T()
    thread = T.thread_row(c, thread)
    if not parent_message_id or thread is None:
        return thread["id"] if thread else None
    if thread.get("parent_message_id") == parent_message_id:
        return thread["id"]
    parent = H.message(c, parent_message_id)
    home = T.thread_row(c, parent["conversation_id"]) if parent else None
    if home is None or (home.get("root_id") or home["id"]) != (thread.get("root_id") or thread["id"]):
        return thread["id"]
    return got(
        T.sub_thread(
            c,
            principal if isinstance(principal, str) else T._actor_of(principal)[0],  # pyright: ignore[reportPrivateUsage]
            parent_message_id,
        )
    )["id"]
