# pyright: strict
"""Page own-permissions: container snapshots, labels, provenance checks, and maintainer-only sharing (Wave 1b).

Pre-migration pages (`pages.own_permissions = 0`, whether `audience IS NULL` or legacy container-bounded
Listed) keep live inherited container checks and show as `Same as <container>` with a one-click Convert
action. New, converted, and explicitly saved/shared pages set `own_permissions = 1` and own their own
explicit permissions (`Everyone` or `Listed [...]`), snapshotted from their container and run provenance.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from typing import Any, Literal, cast

from .store import H as _H
from .store import Problem as _Problem

H: Any = _H
Problem: Any = _Problem

AudienceMode = Literal["inherit", "everyone", "listed"]

EVERYONE_AUDIENCE: dict[str, Any] = {"everyone": True, "people": [], "teams": [], "bots": []}
EVERYONE_AUDIENCE_JSON: str = json.dumps(EVERYONE_AUDIENCE, sort_keys=True, separators=(",", ":"))
EMPTY_LISTED_AUDIENCE: dict[str, Any] = {"everyone": False, "people": [], "teams": [], "bots": []}


def parse_stored_audience(raw: Any) -> dict[str, Any] | None:
    """Parse a stored `pages.audience` JSON text or dict; None means no explicit audience stored."""
    if raw is None:
        return None
    parsed = H._json(raw, None) if isinstance(raw, str) else raw
    return parsed if isinstance(parsed, dict) else None


def audience_mode(raw: Any, own_permissions: Any = True) -> AudienceMode:
    """Return 'inherit' (pre-migration / own_permissions=0 / NULL), 'everyone', or 'listed'."""
    if not own_permissions:
        return "inherit"
    parsed = parse_stored_audience(raw)
    if parsed is None:
        return "inherit"
    return "everyone" if parsed.get("everyone") else "listed"


def is_restricted_audience(raw: Any) -> bool:
    """True for any explicit Listed audience (`everyone` is false), whether own_permissions is 0 or 1."""
    parsed = parse_stored_audience(raw)
    return parsed is not None and not bool(parsed.get("everyone"))


def can_human_share(c: Any, auth: Any, who: Any, row: Any) -> bool:
    """True when `who` is a human page maintainer acting in person or via a tapped Confirm card.

    Bots and unconfirmed delegated turns (Assistant / Agent Ops before Confirm) never auto-widen.
    """
    from . import auth as auth_mod
    from . import pages

    if getattr(who, "role", "") not in ("owner", "human"):
        return False
    if auth_mod.not_in_person(who, tap=True):
        return False
    return bool(pages.may_manage(c, auth, who, row))


def _known_roster(c: Any) -> tuple[set[str], set[str], set[str]]:
    from . import views

    roster: dict[str, Any] = cast(dict[str, Any], views.roster(c, shared=True))
    people = {str(p["id"]) for p in roster.get("people") or [] if p.get("id")} | {
        str(h["id"]) for h in H.humans(c) if h.get("id")
    }
    groups = {str(g) for g in (roster.get("org_groups") or {}).keys()}
    archived = set(H.archived_bots(c))
    bots = {str(r["id"]) for r in H.bot_roster(c) if r.get("id") and str(r["id"]) not in archived}
    return people, groups, bots


def _actors_to_audience(c: Any, actors: set[str], *, teams: set[str] | None = None) -> dict[str, Any]:
    """Normalize actor strings (`human:<id>`, `bot:<slug>`, `group:<id>`) into an explicit Listed audience."""
    known_people, known_groups, known_bots = _known_roster(c)
    people: set[str] = set()
    groups: set[str] = set(teams or ())
    bots: set[str] = set()
    for raw in actors:
        actor = str(raw or "").strip()
        if not actor:
            continue
        if actor.startswith("human:"):
            pid = actor[6:]
            if pid in known_people:
                people.add(pid)
        elif actor.startswith("person:"):
            pid = actor[7:]
            if pid in known_people:
                people.add(pid)
        elif actor.startswith("group:"):
            gid = actor[6:]
            if gid in known_groups:
                groups.add(gid)
        elif actor.startswith("bot:"):
            bid = actor[4:]
            if bid in known_bots:
                bots.add(bid)
    return {
        "everyone": False,
        "people": sorted(people),
        "teams": sorted(g for g in groups if g in known_groups),
        "bots": sorted(bots),
    }


def _emails_to_human_actors(c: Any, emails: set[str]) -> set[str]:
    lowered = {str(e or "").strip().lower() for e in emails if str(e or "").strip()}
    if not lowered:
        return set()
    out: set[str] = set()
    for h in H.humans(c):
        email = str(h.get("email") or "").strip().lower()
        if email and email in lowered:
            out.add("human:" + str(h["id"]))
    return out


def intersect_audiences(c: Any, left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """Return the narrowest audience permitted by both `left` and `right`."""
    from . import teammate_access

    return cast(dict[str, Any], teammate_access._narrowest(c, left, right))


def _task_parties(task: Any) -> set[str]:
    """Task parties who always see the task (`auth.py:1650-1655`, `hubdb_task_access.py:190-195`):
    owner, requester, and a human assignee (never a bot assignee)."""
    actors: set[str] = set()
    for col in ("owner_id", "requester_id"):
        val = task.get(col)
        if val:
            actors.add(str(val))
    assignee = task.get("assignee_id")
    if assignee and H.is_human(str(assignee)):
        actors.add(str(assignee))
    return actors


def _task_audience(c: Any, task_id: str) -> dict[str, Any]:
    """Effective readers of a task matching `Auth.task_row` and `H.task_private_readable`."""
    task = H.task(c, task_id)
    if not task:
        return dict(EMPTY_LISTED_AUDIENCE)
    parties = _task_parties(task)
    if H.task_private(c, task):
        actors = set(parties)
        for reader in H.task_readers(task):
            actors.add(str(reader))
        return _actors_to_audience(c, actors)
    # Open task: anyone who is not a party or human assignee needs Read on every bot involved (auth.py:1661-1668).
    result: dict[str, Any] = dict(EVERYONE_AUDIENCE)
    involved_bots = [
        H.actor_id(str(a)) for a in (task.get("owner_id"), task.get("requester_id")) if a and str(a).startswith("bot:")
    ]
    for slug in dict.fromkeys(involved_bots):
        result = intersect_audiences(c, result, bot_audience(c, slug))
    if result.get("everyone"):
        return result
    party_aud = _actors_to_audience(c, parties)
    merged, _ = merge_audience(
        result, {"people": party_aud["people"], "teams": party_aud["teams"], "bots": party_aud["bots"]}
    )
    return merged


def _live_meeting_audience(c: Any, meeting_id: str, *, _seen_conversations: set[str] | None = None) -> dict[str, Any]:
    meeting = c.execute("SELECT * FROM live_meetings WHERE id=?", (meeting_id,)).fetchone()
    if not meeting:
        return dict(EMPTY_LISTED_AUDIENCE)
    if meeting["thread_id"]:
        tid = str(meeting["thread_id"])
        if _seen_conversations is not None and tid in _seen_conversations:
            return dict(EVERYONE_AUDIENCE)
        return _conversation_audience(c, tid, _seen_conversations=_seen_conversations)
    if meeting["visibility"] == "team":
        return dict(EVERYONE_AUDIENCE)
    actors: set[str] = set()
    if meeting["owner_actor"]:
        actors.add(str(meeting["owner_actor"]))
    for (actor,) in c.execute("SELECT actor FROM live_meeting_access WHERE meeting_id=?", (meeting_id,)):
        if actor:
            actors.add(str(actor))
    for (bot,) in c.execute("SELECT bot FROM live_meeting_bots WHERE meeting_id=?", (meeting_id,)):
        if bot:
            actors.add("bot:" + str(bot))
    return _actors_to_audience(c, actors)


def bot_audience(c: Any, bot_id: str) -> dict[str, Any]:
    """A bot's current Read audience as an explicit page audience (`Everyone` or `Listed`)."""
    from . import teammate_access

    doc = cast(dict[str, Any], teammate_access.document(c, "bot:" + bot_id)["read"])
    if doc.get("everyone"):
        return dict(EVERYONE_AUDIENCE)
    known_people, known_groups, known_bots = _known_roster(c)
    return {
        "everyone": False,
        "people": sorted(p for p in (doc.get("people") or []) if p in known_people),
        "teams": sorted(g for g in (doc.get("teams") or []) if g in known_groups),
        "bots": sorted(b for b in (doc.get("bots") or []) if b in known_bots),
    }


def _conversation_audience(c: Any, cid: str, *, _seen_conversations: set[str] | None = None) -> dict[str, Any]:
    from . import bot_home_merge, live_privacy, teammate_access

    seen = set() if _seen_conversations is None else _seen_conversations
    resolved_id = bot_home_merge.scope_home(c, cid)
    conv = H.conversation(c, resolved_id) or H.conversation(c, cid)
    if not conv:
        return dict(EMPTY_LISTED_AUDIENCE)
    conv_id = str(conv["id"])
    root_id = str(conv.get("root_id") or conv_id)
    if cid in seen or resolved_id in seen or conv_id in seen or root_id in seen:
        return dict(EVERYONE_AUDIENCE)
    next_seen = seen | {cid, str(resolved_id), conv_id, root_id}
    root = H.conversation(c, root_id) or conv

    task_id = conv.get("task_id") or root.get("task_id")
    aud = str(root.get("audience") or "")

    if aud == "company":
        result = dict(EVERYONE_AUDIENCE)
    elif aud == "task" and task_id:
        result = _task_audience(c, str(task_id))
    elif aud == "team":
        gid = str(root.get("audience_group_id") or "")
        members = {str(r[0]) for r in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root["id"],))}
        result = _actors_to_audience(c, members, teams={gid} if gid else set())
    elif aud == "home":
        owner = str(root.get("owner_id") or "")
        if owner.startswith("bot:"):
            result = bot_audience(c, owner[4:])
        elif owner.startswith("human:"):
            doc = cast(dict[str, Any], teammate_access.document(c, owner)["read"])
            result = (
                dict(EVERYONE_AUDIENCE)
                if doc.get("everyone")
                else _actors_to_audience(
                    c,
                    {*(f"human:{p}" for p in doc.get("people") or []), *(f"bot:{b}" for b in doc.get("bots") or [])},
                    teams=set(doc.get("teams") or []),
                )
            )
        else:
            result = dict(EMPTY_LISTED_AUDIENCE)
    elif aud == "meeting":
        result = dict(EVERYONE_AUDIENCE)
    elif aud == "members" or not aud:
        if task_id and not aud:
            result = _task_audience(c, str(task_id))
        else:
            actors: set[str] = set()
            for r in (conv, root):
                if r.get("owner_id"):
                    actors.add(str(r["owner_id"]))
                for p in H._json(r.get("participants"), []) or []:
                    if isinstance(p, str) and p:
                        actors.add(p)
            for (actor,) in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root["id"],)):
                if actor:
                    actors.add(str(actor))
            result = _actors_to_audience(c, actors)
    else:
        actors = set()
        for r in (conv, root):
            if r.get("owner_id"):
                actors.add(str(r["owner_id"]))
            for p in H._json(r.get("participants"), []) or []:
                if isinstance(p, str) and p:
                    actors.add(p)
        if aud != "participants":
            for (actor,) in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root["id"],)):
                if actor:
                    actors.add(str(actor))
        result = _actors_to_audience(c, actors)

    # Intersect with any live meeting bound to this conversation.
    meeting_ids = live_privacy.sources(c).conversation(conv["id"])
    for mid in sorted(meeting_ids):
        result = intersect_audiences(c, result, _live_meeting_audience(c, str(mid), _seen_conversations=next_seen))
    if task_id and aud not in ("task", ""):
        result = intersect_audiences(c, result, _task_audience(c, str(task_id)))
    return result


def prime_containers(c: Any, rows: Iterable[Any]) -> None:
    """Batch-load task, conversation, and home-owner labels for inherited pages so listing N pages is O(1)."""
    from . import bot_home_merge, names, read_cache

    if read_cache.cache(c) is None:
        return
    task_ids: set[str] = set()
    conv_ids: set[str] = set()
    for row in rows:
        scope = str(row["scope"] or "")
        kind, _, ident = scope.partition(":")
        if kind == "task" and ident:
            task_ids.add(ident)
        elif row["task_id"] and scope != "bot":
            task_ids.add(str(row["task_id"]))
        elif kind == "conversation" and ident:
            conv_ids.add(ident)
            resolved = bot_home_merge.scope_home(c, ident)
            if resolved:
                conv_ids.add(str(resolved))
    if task_ids:
        H.prime_tasks(c, task_ids)
    if conv_ids:
        H.prime_conversations(c, conv_ids)
        home_owners: set[str] = set()
        for cid in conv_ids:
            conv = H.conversation(c, cid)
            if (
                conv
                and not str(conv.get("subject") or "").strip()
                and conv.get("audience") == "home"
                and conv.get("owner_id")
            ):
                home_owners.add(str(conv["owner_id"]))
        if home_owners:
            known: dict[str, str] = cast(dict[str, str], names.lookup(c, home_owners))
            read_cache.value(c, ("page_container_names",), dict, shared=True).update(known)


def container_info(c: Any, row: Any, *, bot_name: str = "") -> dict[str, str]:
    """Identify a page's origin container for the `Same as <container>` badge and Convert audit trail."""
    from . import read_cache

    scope = str(row["scope"] or "")
    kind, _, ident = scope.partition(":")
    if scope == "bot":
        bot_id = str(row["bot_id"] or "")
        label = bot_name
        if not label:
            bot = H.bot(c, bot_id)
            label = str((bot.get("display_name") or bot.get("slug")) if bot else bot_id) or "Agent"
        return {"kind": "bot", "id": bot_id, "label": label}
    if kind == "task" and ident:
        task = H.task(c, ident)
        label = str(task["title"]) if task and task.get("title") else "Task"
        return {"kind": "task", "id": ident, "label": label}
    if row["task_id"]:
        tid = str(row["task_id"])
        task = H.task(c, tid)
        label = str(task["title"]) if task and task.get("title") else "Task"
        return {"kind": "task", "id": tid, "label": label}
    if kind == "conversation" and ident:
        from . import bot_home_merge

        resolved = bot_home_merge.scope_home(c, ident)
        conv = H.conversation(c, resolved) or H.conversation(c, ident)
        label = ""
        if conv:
            label = str(conv.get("subject") or "").strip()
            if not label and conv.get("audience") == "home" and conv.get("owner_id"):
                owner_id = str(conv["owner_id"])
                cached_names = (read_cache.cache(c) or {}).get(("page_container_names",)) or {}
                label = str(cached_names.get(owner_id) or H.actor_name(c, owner_id) or "")
        if not label:
            label = "Private chat"
        return {"kind": "conversation", "id": ident, "label": label}
    bot_id = str(row["bot_id"] or "")
    label = bot_name
    if not label:
        bot = H.bot(c, bot_id)
        label = str((bot.get("display_name") or bot.get("slug")) if bot else bot_id) or "Agent"
    return {"kind": "bot", "id": bot_id, "label": label}


def version_attempt_ids(c: Any, file_id: str) -> list[str]:
    """Every distinct run attempt id that wrote a stored version of `file_id`."""
    return [
        str(r[0])
        for r in c.execute(
            "SELECT DISTINCT attempt_id FROM bot_file_versions "
            "WHERE file_id=? AND attempt_id IS NOT NULL AND attempt_id<>''",
            (file_id,),
        )
    ]


def _attempt_input_page_ids(c: Any, aid: str) -> set[str]:
    """Every page file id named by `aid`'s job message, inputs, and reply chains (matching `attempt_pages_readable`)."""
    from . import files, read_cache, task_privacy

    values = read_cache.cache(c)
    messages = values.get(("attempt_messages", aid)) if values is not None else None
    if messages is None:
        messages = [dict(row) for row in c.execute(task_privacy.ATTEMPT_MESSAGES_SQL, (aid, aid)).fetchall()]
    if not messages:
        return set()
    parents = task_privacy.reply_chain_rows(c, messages)
    payloads: list[Any] = []
    seen_msgs: set[str] = set()
    for message in messages:
        refs = H._json(message.get("refs"), {}) or {}
        if isinstance(refs, dict):
            payloads.extend(refs.get(key) for key in task_privacy.PAGE_MESSAGE_KEYS)
        mid = message.get("in_reply_to")
        depth = 0
        while mid and mid not in seen_msgs and depth < task_privacy.REPLY_CHAIN_LIMIT:
            seen_msgs.add(str(mid))
            depth += 1
            parent = parents[mid] if mid in parents else H.message(c, mid, include_deleted=True)
            if not parent:
                break
            prefs = H._json(parent.get("refs"), {}) or {}
            if isinstance(prefs, dict):
                payloads.extend(prefs.get(key) for key in task_privacy.PAGE_MESSAGE_KEYS)
            mid = parent.get("in_reply_to")
    return set(files.page_references(payloads, c))


def _input_page_audience(c: Any, file_id: str, *, seen_pages: set[str], seen_attempts: set[str]) -> dict[str, Any]:
    """Effective read audience of a page referenced as input by a run."""
    if file_id in seen_pages:
        return dict(EVERYONE_AUDIENCE)
    seen_pages.add(file_id)
    try:
        row = c.execute(
            "SELECT f.id,f.bot_id,f.scope,f.task_id,f.conversation_id,p.audience,p.own_permissions "
            "FROM pages p JOIN bot_files f ON f.id=p.file_id WHERE p.file_id=?",
            (file_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        return dict(EVERYONE_AUDIENCE)
    if not row:
        return dict(EVERYONE_AUDIENCE)
    if row["own_permissions"] and row["audience"] is not None:
        parsed = parse_stored_audience(row["audience"])
        return parsed if parsed is not None else dict(EMPTY_LISTED_AUDIENCE)
    aud = container_audience(c, row)
    if row["audience"] is not None:
        legacy = parse_stored_audience(row["audience"])
        if legacy is not None:
            aud = intersect_audiences(c, aud, legacy)
    ver_aids = [a for a in version_attempt_ids(c, file_id) if a not in seen_attempts]
    if ver_aids:
        aud = intersect_audiences(
            c, aud, _provenance_audience(c, attempt_ids=ver_aids, seen_attempts=seen_attempts, seen_pages=seen_pages)
        )
    return aud


def _provenance_audience(
    c: Any,
    *,
    attempt_ids: Iterable[str] = (),
    seen_attempts: set[str] | None = None,
    seen_pages: set[str] | None = None,
) -> dict[str, Any]:
    seen_a = set() if seen_attempts is None else seen_attempts
    seen_p = set() if seen_pages is None else seen_pages
    ids = sorted({str(a) for a in attempt_ids if a} - seen_a)
    if not ids:
        return dict(EVERYONE_AUDIENCE)
    seen_a.update(ids)
    from . import live_privacy, task_privacy

    result: dict[str, Any] = dict(EVERYONE_AUDIENCE)
    live_sources = live_privacy.sources(c)
    for aid in ids:
        for tid in sorted(task_privacy.attempt_tasks(c, aid)):
            result = intersect_audiences(c, result, _task_audience(c, tid))
        for mid in sorted(live_sources.attempt(aid)):
            result = intersect_audiences(c, result, _live_meeting_audience(c, str(mid)))
        for pid in sorted(_attempt_input_page_ids(c, aid)):
            result = intersect_audiences(
                c, result, _input_page_audience(c, pid, seen_pages=seen_p, seen_attempts=seen_a)
            )
    return result


def provenance_audience(c: Any, *, attempt_ids: Iterable[str] = ()) -> dict[str, Any]:
    """Intersection of readers across every task (private or restricted-bot open), private live meeting,
    and input page referenced by `attempt_ids`.

    Returns `EVERYONE_AUDIENCE` when no attempt touched any restricted task, meeting, or page.
    """
    return _provenance_audience(c, attempt_ids=attempt_ids)


def container_audience(c: Any, row: Any, *, attempt_id: str = "") -> dict[str, Any]:
    """Snapshot the current readers of a page's container (and optional `attempt_id` provenance)."""
    scope = str(row["scope"] or "")
    kind, _, ident = scope.partition(":")
    if scope == "bot":
        result = bot_audience(c, str(row["bot_id"]))
    elif kind == "task" and ident:
        result = _task_audience(c, ident)
    elif kind == "conversation" and ident:
        result = _conversation_audience(c, ident)
    elif row["task_id"]:
        result = _task_audience(c, str(row["task_id"]))
    elif row["conversation_id"]:
        result = _conversation_audience(c, str(row["conversation_id"]))
    else:
        result = bot_audience(c, str(row["bot_id"]))

    if attempt_id:
        result = intersect_audiences(c, result, provenance_audience(c, attempt_ids=(attempt_id,)))
    return result


def effective_container_audience(
    c: Any, row: Any, *, attempt_ids: Iterable[str] = (), include_versions: bool = True
) -> dict[str, Any]:
    """Snapshot of `row`'s container readers intersected with all private-task and private-live-meeting
    provenance from `attempt_ids` and (by default) `row`'s stored versions."""
    result = container_audience(c, row)
    all_attempts: set[str] = {str(a) for a in attempt_ids if a}
    fid = row["id"] if "id" in row.keys() else None
    if include_versions and fid:
        all_attempts.update(version_attempt_ids(c, str(fid)))
    if all_attempts:
        result = intersect_audiences(c, result, provenance_audience(c, attempt_ids=sorted(all_attempts)))
    return result


def _expanded_actors(c: Any, level: dict[str, Any]) -> set[str]:
    """Concrete actor ids named by a Listed audience (expanding groups live)."""
    from . import teammate_access, views

    roster = views.roster(c, shared=True)
    entries = views.entries(c, shared=True)
    out = {"human:" + str(p) for p in level.get("people") or []} | {"bot:" + str(b) for b in level.get("bots") or []}
    for gid in level.get("teams") or []:
        out |= set(teammate_access.group_member_actors(c, gid, roster, entries))
    return out


def is_widening_beyond_audience(c: Any, baseline: dict[str, Any], value: Any) -> bool:
    """True when `value` (JSON text or dict) lets in any actor outside `baseline`."""
    if value is None or baseline.get("everyone"):
        return False
    after = parse_stored_audience(value)
    if after is None:
        return False
    if after.get("everyone"):
        return True
    return not (_expanded_actors(c, after) <= _expanded_actors(c, baseline))


def is_widening_beyond_container(
    c: Any, row: Any, value: str | None, *, attempt_ids: Iterable[str] = (), include_versions: bool = True
) -> bool:
    """True when `value` would let in actors outside `row`'s container or private-run provenance."""
    if value is None:
        return False
    baseline = effective_container_audience(c, row, attempt_ids=attempt_ids, include_versions=include_versions)
    return is_widening_beyond_audience(c, baseline, value)


def _current_readers_only(c: Any, candidates: set[str], can_read: Any) -> set[str]:
    """Filter candidate actor strings to those whose current viewer actually passes `can_read(viewer)`."""
    from . import teammate_access

    allowed: set[str] = set()
    for actor in candidates:
        if actor.startswith("group:"):
            allowed.add(actor)
            continue
        viewer = teammate_access._viewer_for(c, actor)
        if not viewer:
            continue
        try:
            if can_read(viewer):
                allowed.add(actor)
        except Problem as exc:
            if exc.status not in (403, 404):
                raise
    return allowed


def target_participants(c: Any, auth: Any, who: Any, target: str) -> tuple[str, dict[str, list[str]]]:
    """Resolve a share target (`task:`, `thread:`, `conversation:`, `meeting:`), check that `who`
    may read it, and return `(canonical_target, {people, teams, bots})` of its CURRENT participants
    with standing (never historical senders who have lost access).
    """
    kind, sep, ident = str(target or "").strip().partition(":")
    ident = ident.strip()
    if not sep or not ident or kind not in ("task", "thread", "conversation", "meeting"):
        raise Problem(
            "validation", "Share target must be task:<id>, thread:<id>, conversation:<id> or meeting:<id>", 422
        )

    if kind == "task":
        tid = auth.resolve_task(c, who, ident)
        task = auth.task(c, who, tid)
        candidates: set[str] = set(_task_parties(task))
        for reader in H.task_readers(task):
            candidates.add(str(reader))
        conv_id = task.get("conversation_id")
        if conv_id:
            for (member,) in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (conv_id,)):
                if member:
                    candidates.add(str(member))
        current = _current_readers_only(c, candidates, lambda viewer: bool(auth.task(c, viewer, tid, tags=False)))
        aud = _actors_to_audience(c, current)
        return "task:" + str(tid), {"people": aud["people"], "teams": aud["teams"], "bots": aud["bots"]}

    if kind in ("thread", "conversation"):
        conv = auth.conversation(c, who, ident)
        cid = str(conv["id"])
        root_id = str(conv.get("root_id") or cid)
        root = H.conversation(c, root_id) or conv
        candidates = set()
        teams: set[str] = set()
        if root.get("audience") == "team" and root.get("audience_group_id"):
            teams.add(str(root["audience_group_id"]))
        for r in (conv, root):
            if r.get("owner_id"):
                candidates.add(str(r["owner_id"]))
            for p in H._json(r.get("participants"), []) or []:
                if isinstance(p, str) and p:
                    candidates.add(p)
        for (member,) in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root["id"],)):
            if member:
                candidates.add(str(member))
        current = _current_readers_only(c, candidates, lambda viewer: bool(auth.conversation(c, viewer, cid)))
        aud = _actors_to_audience(c, current, teams=teams)
        return "thread:" + cid, {"people": aud["people"], "teams": aud["teams"], "bots": aud["bots"]}

    # meeting:<mid> — recorded meeting in `meetings` or live meeting in `live_meetings`.
    from . import live_privacy, media

    recorded = c.execute("SELECT * FROM meetings WHERE id=?", (ident,)).fetchone()
    if recorded:
        record = media.authorized(c, who, ident)
        meta = record["metadata"]
        eff = media.effective_audience(meta)
        emails: set[str] = set()
        if record.get("owner"):
            emails.add(str(record["owner"]))
        if eff == "participants":
            for e in meta.get("audience_emails") or []:
                if isinstance(e, str):
                    emails.add(e)
        else:
            for e in (meta.get("calendar") or {}).get("attendees") or []:
                if isinstance(e, str):
                    emails.add(e)
            for p in meta.get("participants") or []:
                if isinstance(p, dict) and p.get("email"):
                    emails.add(str(p["email"]))
        candidates = _emails_to_human_actors(c, emails)
        current = _current_readers_only(c, candidates, lambda viewer: bool(media.authorized(c, viewer, ident)))
        aud = _actors_to_audience(c, current)
        return "meeting:" + ident, {"people": aud["people"], "teams": aud["teams"], "bots": aud["bots"]}

    live = c.execute("SELECT * FROM live_meetings WHERE id=?", (ident,)).fetchone()
    if live:
        if not live_privacy.member(c, who.actor, live):
            raise Problem("not_found", "Meeting not found", 404)
        if live["thread_id"]:
            _, parts = target_participants(c, auth, who, "thread:" + str(live["thread_id"]))
            return "meeting:" + ident, parts
        candidates = {str(live["owner_actor"])} if live["owner_actor"] else set()
        for (actor,) in c.execute("SELECT actor FROM live_meeting_access WHERE meeting_id=?", (ident,)):
            if actor:
                candidates.add(str(actor))
        for (bot,) in c.execute("SELECT bot FROM live_meeting_bots WHERE meeting_id=?", (ident,)):
            if bot:
                candidates.add("bot:" + str(bot))
        current = {a for a in candidates if live_privacy.member(c, a, live)}
        aud = _actors_to_audience(c, current)
        return "meeting:" + ident, {"people": aud["people"], "teams": aud["teams"], "bots": aud["bots"]}

    raise Problem("not_found", "Meeting not found", 404)


def target_references_page(c: Any, auth: Any, who: Any, target: str, fid: str) -> str | None:
    """Verify `who` reads `target` AND `fid` is linked or parsed-referenced in a message `who` can read.

    Returns canonical target when verified, else None (never acts as an existence oracle on hidden messages).
    """
    kind, sep, ident = str(target or "").strip().partition(":")
    ident = ident.strip()
    if not sep or not ident:
        return None
    try:
        if kind == "task":
            tid = auth.resolve_task(c, who, ident)
            auth.task(c, who, tid)
            found = c.execute(
                "SELECT 1 FROM bot_files WHERE id=? AND task_id=? "
                "UNION SELECT 1 FROM page_links WHERE page_id=? AND target=? "
                "UNION SELECT 1 FROM pins WHERE place=? AND item=?",
                (fid, tid, fid, "task:" + tid, "task:" + tid, "page:" + fid),
            ).fetchone()
            return "task:" + str(tid) if found else None
        if kind in ("thread", "conversation"):
            from . import files, task_privacy

            conv = auth.conversation(c, who, ident)
            cid = str(conv["id"])
            if c.execute(
                "SELECT 1 FROM bot_files WHERE id=? AND (conversation_id=? OR scope=?)",
                (fid, cid, "conversation:" + cid),
            ).fetchone():
                return "thread:" + cid
            principals = task_privacy.actor(who)
            messages = [
                dict(m)
                for m in c.execute(
                    "SELECT id,conversation_id,sender_id,recipient_id,kind,body,refs,in_reply_to,created_at,"
                    "answered_by_id,restricted,legacy_audience,deleted_at,hidden_at "
                    "FROM messages WHERE conversation_id=? AND deleted_at IS NULL "
                    "AND (instr(COALESCE(body,''), ?) > 0 OR instr(COALESCE(refs,''), ?) > 0)",
                    (cid, fid, fid),
                )
            ]
            if messages:
                task_privacy.prime_messages(c, messages)
            for msg in messages:
                if not task_privacy.message_readable(c, principals, msg, current=True):
                    continue
                refs = H._json(msg.get("refs"), {}) or {}
                candidates = [refs]
                body = str(msg.get("body") or "")
                if fid in body:
                    candidates.extend(token.strip("()[]<>.,;:\"'") for token in body.split())
                if fid in files.page_references(candidates, c):
                    return "thread:" + cid
            return None
        if kind == "meeting":
            from . import live_privacy, media

            if c.execute("SELECT 1 FROM meetings WHERE id=?", (ident,)).fetchone():
                record = media.authorized(c, who, ident)
                delivery = record.get("delivery") or {}
                if (
                    delivery.get("task_id")
                    and c.execute(
                        "SELECT 1 FROM bot_files WHERE id=? AND task_id=? "
                        "UNION SELECT 1 FROM page_links WHERE page_id=? AND target=?",
                        (fid, delivery["task_id"], fid, "task:" + str(delivery["task_id"])),
                    ).fetchone()
                ):
                    return "meeting:" + ident
                return None
            live = c.execute("SELECT * FROM live_meetings WHERE id=?", (ident,)).fetchone()
            if live and live_privacy.member(c, who.actor, live) and live["thread_id"]:
                return target_references_page(c, auth, who, "thread:" + str(live["thread_id"]), fid)
    except Problem as exc:
        if exc.status not in (403, 404):
            raise
    return None


def merge_audience(
    base: dict[str, Any], participants: dict[str, list[str]]
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """Add `participants` to a Listed audience; returns `(updated_audience, added_by_kind)`."""
    if base.get("everyone"):
        return dict(EVERYONE_AUDIENCE), {"people": [], "teams": [], "bots": []}
    updated: dict[str, Any] = {"everyone": False}
    added: dict[str, list[str]] = {}
    for key in ("people", "teams", "bots"):
        before = set(base.get(key) or [])
        extra = [v for v in participants.get(key) or [] if v not in before]
        added[key] = sorted(set(extra))
        updated[key] = sorted(before | set(extra))
    return updated, added


def missing_participants(
    c: Any, auth: Any, row: Any, audience: dict[str, Any], participants: dict[str, list[str]]
) -> dict[str, list[str]]:
    """Participants of a container who cannot currently read a Listed page (excluding page managers)."""
    from . import pages, teammate_access

    if audience.get("everyone"):
        return {"people": [], "teams": [], "bots": []}
    missing: dict[str, list[str]] = {"people": [], "teams": [], "bots": []}
    for pid in participants.get("people") or []:
        viewer = teammate_access._viewer_for(c, "human:" + pid)
        if not viewer:
            continue
        if not (pages.may_manage(c, auth, viewer, row) or teammate_access.in_audience(c, viewer, audience, auth)):
            missing["people"].append(pid)
    for gid in participants.get("teams") or []:
        if gid not in set(audience.get("teams") or []):
            missing["teams"].append(gid)
    for bid in participants.get("bots") or []:
        viewer = teammate_access._viewer_for(c, "bot:" + bid)
        if not viewer:
            continue
        if not (pages.may_manage(c, auth, viewer, row) or teammate_access.in_audience(c, viewer, audience, auth)):
            missing["bots"].append(bid)
    return missing
