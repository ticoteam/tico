# pyright: strict
"""Page own-permissions: container snapshots, labels, and maintainer-only sharing (Wave 1b).

Pre-migration pages (`pages.audience IS NULL`) keep live inherited container checks and show as
`Same as <container>` with a one-click Convert action. New pages own their own explicit permissions
(`Everyone` or `Listed [...]`), snapshotted from their container when created in a private task,
private thread/DM, private meeting, or restricted bot.
"""

from __future__ import annotations

import json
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
    """Parse a stored `pages.audience` JSON text or dict; None means pre-migration inherited access."""
    if raw is None:
        return None
    parsed = H._json(raw, None) if isinstance(raw, str) else raw
    return parsed if isinstance(parsed, dict) else None


def audience_mode(raw: Any) -> AudienceMode:
    """Return 'inherit' (NULL), 'everyone' (everyone=true), or 'listed' (explicit allow-list)."""
    parsed = parse_stored_audience(raw)
    if parsed is None:
        return "inherit"
    return "everyone" if parsed.get("everyone") else "listed"


def is_restricted_audience(raw: Any) -> bool:
    """True only for an explicit Listed audience (not NULL inherit, not explicit Everyone)."""
    return audience_mode(raw) == "listed"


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


def _intersect(c: Any, left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    from . import teammate_access

    return cast(dict[str, Any], teammate_access._narrowest(c, left, right))


def _task_audience(c: Any, task_id: str) -> dict[str, Any]:
    task = H.task(c, task_id)
    if not task:
        return dict(EMPTY_LISTED_AUDIENCE)
    if not H.task_private(c, task):
        return dict(EVERYONE_AUDIENCE)
    actors: set[str] = set()
    for col in ("owner_id", "requester_id", "assignee_id"):
        val = task.get(col)
        if val:
            actors.add(str(val))
    for reader in H.task_readers(task):
        actors.add(str(reader))
    return _actors_to_audience(c, actors)


def _live_meeting_audience(c: Any, meeting_id: str) -> dict[str, Any]:
    meeting = c.execute("SELECT * FROM live_meetings WHERE id=?", (meeting_id,)).fetchone()
    if not meeting:
        return dict(EMPTY_LISTED_AUDIENCE)
    if meeting["thread_id"]:
        return _conversation_audience(c, str(meeting["thread_id"]))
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


def _conversation_audience(c: Any, cid: str) -> dict[str, Any]:
    from . import bot_home_merge, live_privacy, teammate_access

    resolved_id = bot_home_merge.scope_home(c, cid)
    conv = H.conversation(c, resolved_id) or H.conversation(c, cid)
    if not conv:
        return dict(EMPTY_LISTED_AUDIENCE)
    root_id = str(conv.get("root_id") or conv["id"])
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
        # entity or unrecognized audience: fail closed to participants/members
        actors = set()
        if root.get("owner_id"):
            actors.add(str(root["owner_id"]))
        for (actor,) in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root["id"],)):
            if actor:
                actors.add(str(actor))
        result = _actors_to_audience(c, actors)

    # Intersect with any live meeting bound to this conversation.
    meeting_ids = live_privacy.sources(c).conversation(conv["id"])
    for mid in sorted(meeting_ids):
        result = _intersect(c, result, _live_meeting_audience(c, str(mid)))
    if task_id and aud not in ("task", ""):
        result = _intersect(c, result, _task_audience(c, str(task_id)))
    return result


def container_info(c: Any, row: Any) -> dict[str, str]:
    """Identify a page's origin container for the `Same as <container>` badge and Convert audit trail."""
    scope = str(row["scope"] or "")
    kind, _, ident = scope.partition(":")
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
                label = str(H.actor_name(c, conv["owner_id"]) or "")
        if not label:
            label = "Private chat"
        return {"kind": "conversation", "id": ident, "label": label}
    bot_id = str(row["bot_id"] or "")
    bot = H.bot(c, bot_id)
    label = str((bot.get("display_name") or bot.get("slug")) if bot else bot_id) or "Agent"
    return {"kind": "bot", "id": bot_id, "label": label}


def container_audience(c: Any, row: Any, *, attempt_id: str = "") -> dict[str, Any]:
    """Snapshot the current readers of a page's container into explicit `Everyone` or `Listed [...]`.

    When `attempt_id` is supplied (new page creation during a run), also intersects with any private
    task or private live meeting in that attempt's provenance so a run on private material never
    defaults a new page to Everyone.
    """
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
        from . import live_privacy, task_privacy

        for tid in sorted(task_privacy.attempt_tasks(c, attempt_id)):
            task = H.task(c, tid)
            if task and H.task_private(c, task):
                result = _intersect(c, result, _task_audience(c, tid))
        for mid in sorted(live_privacy.sources(c).attempt(attempt_id)):
            result = _intersect(c, result, _live_meeting_audience(c, str(mid)))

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


def is_widening_beyond_container(c: Any, row: Any, value: str | None) -> bool:
    """True when `value` would let in actors outside a private container's current readers."""
    if value is None:
        return False
    after = parse_stored_audience(value)
    if after is None:
        return False
    container = container_audience(c, row)
    if container.get("everyone"):
        return False
    if after.get("everyone"):
        return True
    return not (_expanded_actors(c, after) <= _expanded_actors(c, container))


def target_participants(c: Any, auth: Any, who: Any, target: str) -> tuple[str, dict[str, list[str]]]:
    """Resolve a share target (`task:`, `thread:`, `conversation:`, `meeting:`), check that `who`
    may read it, and return `(canonical_target, {people, teams, bots})` of its current participants.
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
        actors: set[str] = set()
        for col in ("owner_id", "requester_id", "assignee_id"):
            if task.get(col):
                actors.add(str(task[col]))
        for reader in H.task_readers(task):
            actors.add(str(reader))
        conv_id = task.get("conversation_id")
        if conv_id:
            for (sender,) in c.execute(
                "SELECT DISTINCT sender_id FROM messages WHERE conversation_id=? AND deleted_at IS NULL AND sender_id IS NOT NULL",
                (conv_id,),
            ):
                if sender:
                    actors.add(str(sender))
            for (member,) in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (conv_id,)):
                if member:
                    actors.add(str(member))
        aud = _actors_to_audience(c, actors)
        return "task:" + str(tid), {"people": aud["people"], "teams": aud["teams"], "bots": aud["bots"]}

    if kind in ("thread", "conversation"):
        conv = auth.conversation(c, who, ident)
        root_id = str(conv.get("root_id") or conv["id"])
        root = H.conversation(c, root_id) or conv
        actors = set()
        teams: set[str] = set()
        if root.get("audience") == "team" and root.get("audience_group_id"):
            teams.add(str(root["audience_group_id"]))
        for r in (conv, root):
            if r.get("owner_id"):
                actors.add(str(r["owner_id"]))
            for p in H._json(r.get("participants"), []) or []:
                if isinstance(p, str) and p:
                    actors.add(p)
        for (member,) in c.execute("SELECT actor FROM thread_members WHERE thread_id=?", (root["id"],)):
            if member:
                actors.add(str(member))
        for (sender,) in c.execute(
            "SELECT DISTINCT sender_id FROM messages WHERE conversation_id=? AND deleted_at IS NULL AND sender_id IS NOT NULL",
            (conv["id"],),
        ):
            if sender:
                actors.add(str(sender))
        aud = _actors_to_audience(c, actors, teams=teams)
        return "thread:" + str(conv["id"]), {"people": aud["people"], "teams": aud["teams"], "bots": aud["bots"]}

    # meeting:<mid> — recorded meeting in `meetings` or live meeting in `live_meetings`.
    from . import live_privacy, media

    recorded = c.execute("SELECT * FROM meetings WHERE id=?", (ident,)).fetchone()
    if recorded:
        record = media.authorized(c, who, ident)
        meta = record["metadata"]
        emails: set[str] = set()
        if record.get("owner"):
            emails.add(str(record["owner"]))
        for e in meta.get("audience_emails") or []:
            if isinstance(e, str):
                emails.add(e)
        for e in (meta.get("calendar") or {}).get("attendees") or []:
            if isinstance(e, str):
                emails.add(e)
        for p in meta.get("participants") or []:
            if isinstance(p, dict) and p.get("email"):
                emails.add(str(p["email"]))
        aud = _actors_to_audience(c, _emails_to_human_actors(c, emails))
        return "meeting:" + ident, {"people": aud["people"], "teams": aud["teams"], "bots": aud["bots"]}

    live = c.execute("SELECT * FROM live_meetings WHERE id=?", (ident,)).fetchone()
    if live:
        if not live_privacy.member(c, who.actor, live):
            raise Problem("not_found", "Meeting not found", 404)
        aud = _live_meeting_audience(c, ident)
        if aud.get("everyone"):
            # For an open live meeting, collect explicit participants (owner + access + attached bots).
            actors = {str(live["owner_actor"])} if live["owner_actor"] else set()
            for (actor,) in c.execute("SELECT actor FROM live_meeting_access WHERE meeting_id=?", (ident,)):
                actors.add(str(actor))
            for (bot,) in c.execute("SELECT bot FROM live_meeting_bots WHERE meeting_id=?", (ident,)):
                actors.add("bot:" + str(bot))
            aud = _actors_to_audience(c, actors)
        return "meeting:" + ident, {"people": aud["people"], "teams": aud["teams"], "bots": aud["bots"]}

    raise Problem("not_found", "Meeting not found", 404)


def target_references_page(c: Any, auth: Any, who: Any, target: str, fid: str) -> str | None:
    """Verify `who` reads `target` AND `fid` is linked/referenced on `target`.

    Returns canonical target when verified, else None (never reveals existence of unlinked pages).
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
            conv = auth.conversation(c, who, ident)
            cid = str(conv["id"])
            found = c.execute(
                "SELECT 1 FROM bot_files WHERE id=? AND (conversation_id=? OR scope=?) "
                "UNION SELECT 1 FROM messages WHERE conversation_id=? AND deleted_at IS NULL "
                "AND (instr(coalesce(body,''), ?) > 0 OR instr(coalesce(refs,''), ?) > 0)",
                (fid, cid, "conversation:" + cid, cid, fid, fid),
            ).fetchone()
            return "thread:" + cid if found else None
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
