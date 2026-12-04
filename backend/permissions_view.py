"""Unified read/explain API for the Permissions pillar, CLI, and MCP.

Exposes who can see, read, write, and manage subjects and resources by reusing Tico's live
visibility helpers and canonical org-chart chain (`backend/org_chain.py`) under strict S13
anti-leak scoping:

- Callers may inspect themselves (`me`), anyone strictly below them on the org chart
  (`org_chain.is_above`), or anyone when Owner/Admin.
- Unseen Private bots and out-of-scope actors both return 404 with identical error shape
  ("Actor not found"), never 403.
- Resource inspection gates caller readability first (404 if the caller cannot see/read the
  resource) and filters listed actors to those visible to the caller.
- Reads that succeed only through org-chart hierarchy are marked `"Org chart (browser only)"`
  (`chain_browser_only=True`).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import Request

from . import access as Access
from . import api_routing
from . import api_tools
from . import bot_access as BA
from . import credentials as Creds
from . import files
from . import groups as G
from . import live_privacy
from . import media
from . import org_chain
from . import pages
from . import people as P
from . import repositories as Repos
from . import team_rules
from . import teammate_access as TA
from . import threads
from . import tool_access
from . import views
from .api_answers.permissions import (
    PermissionsExplainView,
    PermissionsRequestsView,
    PermissionsResourceView,
    PermissionsRulesView,
    PermissionsSubjectView,
)
from .api_contract import api_v2, error
from .auth import Auth, Identity, actor_reads_task, credential_admins
from .deps import Injected
from .modules.channels.mail import mailbox_access
from .store import H, Problem

CHAIN_BROWSER_ONLY = "Org chart (browser only)"
RESOURCE_KINDS = ("bot", "task", "thread", "page", "credential", "repo", "tool", "group", "meeting")
ACTIONS = ("see", "read", "write", "manage")

router = api_routing.router()


def is_direct_human(who: Identity) -> bool:
    """Whether `who` is a live signed-in browser human (never a token, bot, delegation, or support)."""
    return bool(Creds.signed_in_person(who, allow_personal_token=False) and not getattr(who, "view", ""))


def _is_owner_or_admin(auth: Auth, who: Identity) -> bool:
    return (
        not getattr(who, "support", None)
        and who.role in ("owner", "human")
        and auth.company_role(who) in ("owner", "admin")
    )


def _subject_identity(c: Any, auth: Auth, actor: str) -> Identity:
    who = TA._viewer_for(c, actor)
    if who is not None:
        return who
    try:
        return auth.identity_for_actor(c, actor)
    except Problem:
        raise Problem("not_found", "Actor not found", 404) from None


def _bot_row(c: Any, ident: str) -> dict[str, Any] | None:
    resolved = H.resolve_bot(c, ident)
    if not resolved:
        return None
    slug = resolved["id"]
    row = c.execute(
        "SELECT b.id, b.slug, b.display_name, b.state, bc.team, bc.owner_id, bc.bot_owners, bc.reports_to, bc.access "
        "FROM bots b LEFT JOIN bot_config bc ON bc.bot=b.id WHERE b.id=?",
        (slug,),
    ).fetchone()
    return dict(row) if row else None


def _resolve_actor(c: Any, who: Identity, raw_actor: str) -> tuple[str, str, dict[str, Any]]:
    """Resolve `raw_actor` into `(canonical_actor, kind, meta)` or raise 404."""
    text = str(raw_actor or "").strip()
    if not text:
        raise Problem("not_found", "Actor not found", 404)
    if text == "me":
        text = who.actor

    roster = views.roster(c, shared=True)
    people_by_id = {p["id"]: p for p in roster.get("people") or [] if p.get("id")}

    prefix, sep, rest = text.partition(":")
    if sep:
        if prefix in ("human", "person"):
            person = people_by_id.get(rest)
            if not person:
                raise Problem("not_found", "Actor not found", 404)
            return H.human_actor(rest), "person", person
        if prefix == "bot":
            bot = _bot_row(c, rest)
            if not bot:
                raise Problem("not_found", "Actor not found", 404)
            return H.bot_actor(bot["id"]), "bot", bot
        raise Problem("not_found", "Actor not found", 404)

    if text in people_by_id:
        return H.human_actor(text), "person", people_by_id[text]
    bot = _bot_row(c, text)
    if bot:
        return H.bot_actor(bot["id"]), "bot", bot
    raise Problem("not_found", "Actor not found", 404)


def _authorize_subject(c: Any, auth: Auth, who: Identity, raw_actor: str) -> tuple[str, str, dict[str, Any], str, bool]:
    """Enforce S13 anti-leak subject scoping. Always raises 404 for unseen or out-of-scope actors."""
    auth.domain(who)
    if who.role not in ("owner", "human", "bot"):
        raise Problem("not_found", "Actor not found", 404)

    actor, kind, meta = _resolve_actor(c, who, raw_actor)

    if kind == "person":
        if meta.get("hidden") and not _is_owner_or_admin(auth, who):
            raise Problem("not_found", "Actor not found", 404)
        if actor != who.actor and not TA.can(c, who, "see", actor, auth=auth):
            raise Problem("not_found", "Actor not found", 404)
    else:
        if actor != who.actor and not auth.visible_bot(c, who, meta["id"]):
            raise Problem("not_found", "Actor not found", 404)

    if actor == who.actor:
        return actor, kind, meta, "self", False
    if _is_owner_or_admin(auth, who):
        return actor, kind, meta, "owner_or_admin", False
    if not getattr(who, "support", None) and org_chain.is_above(c, who.actor, actor, bare_people=True):
        return actor, kind, meta, CHAIN_BROWSER_ONLY, True
    raise Problem("not_found", "Actor not found", 404)


def _actor_summary(c: Any, auth: Auth, actor: str, kind: str, meta: dict[str, Any]) -> dict[str, Any]:
    if kind == "person":
        ident = _subject_identity(c, auth, actor)
        return {
            "actor": actor,
            "kind": "person",
            "id": meta["id"],
            "name": meta.get("name") or meta.get("email") or meta["id"],
            "role": auth.company_role(ident),
            "group": meta.get("team") or None,
            "reports_to": H.human_actor(meta["reports_to"]) if meta.get("reports_to") else None,
        }
    reports = str(meta.get("reports_to") or "").strip() or None
    return {
        "actor": actor,
        "kind": "bot",
        "id": meta["id"],
        "name": meta.get("display_name") or meta.get("slug") or meta["id"],
        "role": "bot",
        "group": meta.get("team") or None,
        "reports_to": reports,
    }


def _bot_mode(doc: dict[str, Any]) -> str:
    if BA.is_open(doc):
        return "open"
    if not doc["see"]["everyone"]:
        return "private"
    if doc["write"]["everyone"] and not doc["read"]["everyone"]:
        return "requests_only"
    return "restricted"


def _actor_groups(c: Any, actor: str) -> list[str]:
    roster = views.roster(c, shared=True)
    entries = G._configs(c)
    if actor.startswith("human:"):
        pid = H.actor_id(actor)
        person = P.person(pid, roster) or {}
        team = str(person.get("team") or "")
    else:
        slug = H.actor_id(actor)
        team = str(P.team_of(slug, entries, roster) or "")
    if not team:
        return []
    groups = roster.get("org_groups") or {}
    out: list[str] = []
    cur = team
    while cur and cur not in out:
        out.append(cur)
        cur = str((groups.get(cur) or {}).get("parent") or "")
    return out


def _bot_access_source(
    c: Any,
    auth: Auth,
    subj: Identity,
    bot_row: dict[str, Any],
    doc: dict[str, Any],
    levels: dict[str, bool],
    action: str = "read",
) -> tuple[str, bool]:
    slug = bot_row["id"]
    if subj.actor == H.bot_actor(slug):
        return "Self", False
    level_key = "read" if action == "manage" else action
    if level_key in doc and doc[level_key]["everyone"]:
        return "Everyone", False

    pid = H.actor_id(subj.actor) if subj.actor.startswith("human:") else ""
    bid = H.actor_id(subj.actor) if subj.actor.startswith("bot:") else ""
    groups = _actor_groups(c, subj.actor)
    if level_key in doc and BA.names(doc[level_key], person=pid, team=groups, bot=bid):
        return "Explicit audience", False

    owners = set(BA.owner_ids(bot_row.get("bot_owners")))
    if bot_row.get("owner_id"):
        owners.add(str(bot_row["owner_id"]))
    if pid and pid in owners:
        return "Bot owner", False

    if org_chain.is_above(c, subj.actor, H.bot_actor(slug), bare_people=True):
        return CHAIN_BROWSER_ONLY, True
    if _is_owner_or_admin(auth, subj):
        if not doc["read"]["everyone"] and not doc["see"]["everyone"]:
            return CHAIN_BROWSER_ONLY, True
        return "Owner/Admin", False
    if levels.get(action):
        return "Implicit access", False
    return "Not granted", False


def _subject_view(c: Any, auth: Auth, settings: Any, who: Identity, raw_actor: str) -> dict[str, Any]:
    actor, kind, meta, inspected_via, chain_only = _authorize_subject(c, auth, who, raw_actor)
    subj = _subject_identity(c, auth, actor)
    admins = credential_admins(c, settings)
    roster = views.roster(c, shared=True)
    people_by_id = {p["id"]: p for p in roster.get("people") or [] if p.get("id")}
    unseen_people, unseen_groups = TA.unseen(c, who, auth)

    # Subordinates on the org chart visible to caller
    sub_actors = sorted(org_chain.subtree(c, actor, bare_people=True))
    manages: list[dict[str, Any]] = []
    for sub in sub_actors:
        if sub.startswith("human:"):
            pid = H.actor_id(sub)
            if pid in unseen_people or pid not in people_by_id:
                continue
            manages.append(_actor_summary(c, auth, sub, "person", people_by_id[pid]))
        elif sub.startswith("bot:"):
            slug = H.actor_id(sub)
            if not auth.visible_bot(c, who, slug):
                continue
            brow = _bot_row(c, slug)
            if brow:
                manages.append(_actor_summary(c, auth, sub, "bot", brow))

    # Groups visible to caller
    org_groups = roster.get("org_groups") or {}
    groups_out: list[dict[str, Any]] = []
    visible_gids = [gid for gid in sorted(org_groups) if gid not in unseen_groups]
    if visible_gids:
        g_levels = TA.levels_many(c, subj, [f"group:{gid}" for gid in visible_gids], auth=auth)
        for gid in visible_gids:
            lv = g_levels.get(f"group:{gid}", TA.NONE)
            members = TA.group_member_actors(c, gid, roster)
            is_member = actor in members
            if is_member or lv["read"] or lv["write"] or lv["manage"]:
                groups_out.append(
                    {
                        "id": gid,
                        "name": org_groups[gid].get("name") or gid,
                        "member": is_member,
                        "see": bool(lv["see"]),
                        "read": bool(lv["read"]),
                        "write": bool(lv["write"]),
                        "manage": bool(lv["manage"]),
                    }
                )

    # Bots visible to caller
    bot_rows = [
        dict(r)
        for r in c.execute(
            "SELECT b.id, b.slug, b.display_name, b.state, bc.team, bc.owner_id, bc.bot_owners, bc.reports_to, bc.access "
            "FROM bots b LEFT JOIN bot_config bc ON bc.bot=b.id WHERE b.state!='archived' ORDER BY b.id"
        )
    ]
    caller_bot_access = auth.bot_accesses(c, who, [b["id"] for b in bot_rows]) if bot_rows else {}
    visible_bots = [b for b in bot_rows if caller_bot_access.get(b["id"], {}).get("see")]
    subj_bot_levels = (
        TA.levels_many(c, subj, [H.bot_actor(b["id"]) for b in visible_bots], auth=auth) if visible_bots else {}
    )
    bots_out: list[dict[str, Any]] = []
    for brow in visible_bots:
        lv = subj_bot_levels.get(H.bot_actor(brow["id"]), TA.NONE)
        if not any(lv.values()):
            continue
        doc = BA.document(brow.get("access"))
        source, is_chain = _bot_access_source(c, auth, subj, brow, doc, lv, "read" if lv["read"] else "see")
        bots_out.append(
            {
                "bot": brow["id"],
                "name": brow.get("display_name") or brow.get("slug") or brow["id"],
                "mode": _bot_mode(doc),
                "see": bool(lv["see"]),
                "read": bool(lv["read"]),
                "write": bool(lv["write"]),
                "manage": bool(lv["manage"]),
                "source": source,
                "chain_browser_only": is_chain,
            }
        )

    # Credentials held by subject (filtered to caller-visible credentials)
    explicit_cids = Creds.explicitly_granted(c, actor)
    all_cids = Creds.granted(c, actor)
    creds_out: list[dict[str, Any]] = []
    for cid in sorted(all_cids):
        if Creds.key_hidden(c, who, cid, admins):
            continue
        crow = c.execute("SELECT id, name, kind, tool_id, access_level FROM credentials WHERE id=?", (cid,)).fetchone()
        if not crow:
            continue
        grant = Creds.effective_grant(c, cid, actor)
        if grant is not None:
            level = str(grant["access_level"] or crow["access_level"] or "read_write")
            source = "Inherited grant" if grant["parent_id"] else "Direct grant"
        elif cid not in explicit_cids:
            level = "read"
            source = "Everyone can read"
        else:
            level = str(crow["access_level"] or "read")
            source = "Direct grant"
        creds_out.append(
            {
                "id": crow["id"],
                "name": crow["name"],
                "kind": crow["kind"],
                "tool_id": crow["tool_id"],
                "level": level,
                "source": source,
            }
        )

    # Tools visible to both caller and subject
    tools_out: list[dict[str, Any]] = []
    try:
        tool_rows = [dict(r) for r in c.execute("SELECT * FROM tools ORDER BY name, id")]
    except sqlite3.OperationalError:
        tool_rows = []
    for trow in tool_rows:
        if not api_tools.visible(c, who, trow, admins, auth):
            continue
        if not api_tools.visible(c, subj, trow, admins, auth):
            continue
        level = api_tools.subject_level(c, trow["id"], actor)
        source = "Direct grant" if level != "none" else "Visible"
        if level == "none" and kind == "bot":
            # Check if bot has default read on any of the tool's credentials
            tool_cids = {
                r[0] for r in c.execute("SELECT id FROM credentials WHERE tool_id=?", (trow["id"],)).fetchall()
            }
            if tool_cids & all_cids:
                level = "read"
                source = "Everyone can read"
        can_manage = tool_access.may_change_access(
            c, subj, tool_access.tool(row=trow), "", tool_access.EDIT, admins=admins, auth=auth
        )
        if level != "none" or can_manage:
            tools_out.append(
                {
                    "id": trow["id"],
                    "name": trow["name"],
                    "kind": trow.get("kind") or "api",
                    "level": level,
                    "source": source if level != "none" else "Tool admin",
                    "can_manage": can_manage,
                }
            )

    # Repositories
    repos_out: list[dict[str, Any]] = []
    org = Repos._owner(c, getattr(settings, "github_owner", ""))
    if kind == "bot":
        try:
            rinfo = Repos.access(c, meta["id"], org)
            for item in rinfo.get("effective") or []:
                repos_out.append(
                    {
                        "full_name": item["full_name"],
                        "access": item.get("access") or "read",
                        "source": f"Repo mode ({rinfo.get('mode', 'own')})",
                    }
                )
        except Problem:
            pass
    else:
        is_admin = _is_owner_or_admin(auth, subj)
        for rrow in c.execute(
            "SELECT full_name, enabled, bot_repo FROM repositories WHERE enabled=1 ORDER BY full_name"
        ).fetchall():
            repos_out.append(
                {
                    "full_name": rrow["full_name"],
                    "access": "manage" if is_admin else "read",
                    "source": "Owner/Admin" if is_admin else "Team repository",
                }
            )

    # Pages (published bot_files visible to caller and subject)
    pages_out: list[dict[str, Any]] = []
    try:
        page_rows = [
            dict(r)
            for r in c.execute(
                "SELECT * FROM bot_files WHERE state='ready' AND archived=0 AND kind='page' "
                "ORDER BY last_activity_at DESC LIMIT 100"
            )
        ]
    except sqlite3.OperationalError:
        page_rows = []
    if page_rows:
        files.prime_visible(c, page_rows)
        caller_cache: dict[str, Any] = {}
        subj_cache: dict[str, Any] = {}
        for prow in page_rows:
            if not files.file_visible(c, auth, who, prow, caller_cache):
                continue
            can_read = bool(files.file_visible(c, auth, subj, prow, subj_cache))
            if not can_read:
                continue
            can_manage = bool(pages.may_manage(c, auth, subj, prow))
            can_write = can_manage or (actor == H.bot_actor(prow["bot_id"]))
            pages_out.append(
                {
                    "id": prow["id"],
                    "title": prow.get("title") or prow["id"],
                    "bot": prow["bot_id"],
                    "can_read": True,
                    "can_write": can_write,
                    "can_manage": can_manage,
                    "source": "Page maintainer" if can_manage else "Readable page",
                }
            )

    # Mailboxes (never leak another human's private personal mailbox!)
    mailboxes_out: list[dict[str, Any]] = []
    try:
        m_levels = mailbox_access.levels_for(c, subj, min_level="read")
        for addr, lv in sorted(m_levels.items()):
            mrow = mailbox_access.row_by_address(c, addr)
            if not mrow:
                continue
            if mrow["kind"] == "personal" and actor != who.actor and mrow.get("person_id") == H.actor_id(actor):
                # Do not expose another human's personal mailbox to org-chart inspectors
                continue
            src = (
                "Own mailbox"
                if mrow.get("person_id") == H.actor_id(actor)
                else (
                    "Shared inbox (Admin)"
                    if mrow["kind"] == "shared" and _is_owner_or_admin(auth, subj)
                    else "Explicit grant"
                )
            )
            mailboxes_out.append(
                {
                    "id": mrow["id"],
                    "address": mrow["address"],
                    "kind": mrow["kind"],
                    "level": lv,
                    "source": src,
                }
            )
    except (sqlite3.OperationalError, Problem):
        pass

    # Calendars
    calendars_out: list[dict[str, Any]] = []
    try:
        if kind == "person":
            pid = H.actor_id(actor)
            crows = c.execute(
                "SELECT c.id, c.name, c.owner_type, 'read_write' AS level, 'Own calendar' AS src "
                "FROM calendars c WHERE c.owner_type='human' AND c.owner_id=? "
                "UNION "
                "SELECT c.id, c.name, c.owner_type, ca.level, 'Shared calendar grant' AS src "
                "FROM calendars c JOIN calendar_accesses ca ON ca.calendar_id=c.id "
                "WHERE ca.grantee_type='human' AND ca.grantee_id=?",
                (pid, pid),
            ).fetchall()
        else:
            bid = H.actor_id(actor)
            crows = c.execute(
                "SELECT c.id, c.name, c.owner_type, 'read_write' AS level, 'Own calendar' AS src "
                "FROM calendars c WHERE c.owner_type='bot' AND c.owner_id=? "
                "UNION "
                "SELECT c.id, c.name, c.owner_type, ca.level, 'Shared calendar grant' AS src "
                "FROM calendars c JOIN calendar_accesses ca ON ca.calendar_id=c.id "
                "WHERE ca.grantee_type='bot' AND ca.grantee_id=?",
                (bid, bid),
            ).fetchall()
        seen_cals: set[str] = set()
        for crow in crows:
            if crow["owner_type"] == "human" and actor != who.actor:
                continue
            if crow["id"] in seen_cals:
                continue
            seen_cals.add(crow["id"])
            calendars_out.append(
                {
                    "id": crow["id"],
                    "name": crow["name"],
                    "owner_type": crow["owner_type"],
                    "level": crow["level"],
                    "source": crow["src"],
                }
            )
    except sqlite3.OperationalError:
        pass

    return {
        "subject": _actor_summary(c, auth, actor, kind, meta),
        "inspected_via": inspected_via,
        "chain_browser_only": chain_only,
        "caller_direct_human": is_direct_human(who),
        "manages": manages,
        "groups": groups_out,
        "bots": bots_out,
        "credentials": creds_out,
        "tools": tools_out,
        "repos": repos_out,
        "pages": pages_out,
        "mailboxes": mailboxes_out,
        "calendars": calendars_out,
    }


def _visible_candidate_actors(c: Any, auth: Auth, who: Identity) -> list[tuple[str, str, str]]:
    """Every active human and bot visible to `who`, as `(actor, kind, display_name)`."""
    roster = views.roster(c, shared=True)
    unseen_people, _ = TA.unseen(c, who, auth)
    out: list[tuple[str, str, str]] = []
    for p in roster.get("people") or []:
        pid = p.get("id")
        if not pid or p.get("hidden") or pid in unseen_people:
            continue
        out.append((H.human_actor(pid), "person", p.get("name") or p.get("email") or pid))
    bot_rows = [
        dict(r) for r in c.execute("SELECT id, slug, display_name FROM bots WHERE state!='archived' ORDER BY id")
    ]
    caller_bots = auth.bot_accesses(c, who, [b["id"] for b in bot_rows]) if bot_rows else {}
    for b in bot_rows:
        if not caller_bots.get(b["id"], {}).get("see"):
            continue
        out.append((H.bot_actor(b["id"]), "bot", b.get("display_name") or b.get("slug") or b["id"]))
    return out


def _load_resource_for_caller(
    c: Any, auth: Auth, settings: Any, who: Identity, kind: str, ident: str
) -> dict[str, Any]:
    """Load and authorize a resource for `who`. Always raises 404 if missing or unreadable."""
    auth.domain(who)
    if kind not in RESOURCE_KINDS:
        raise Problem("validation", f"Unknown resource kind: {kind}. Expected one of {', '.join(RESOURCE_KINDS)}", 422)
    ident = str(ident or "").strip()
    if not ident:
        raise Problem("not_found", "Resource not found", 404)
    admins = credential_admins(c, settings)

    if kind == "bot":
        raw_slug = ident.removeprefix("bot:")
        brow = _bot_row(c, raw_slug)
        if not brow or not auth.visible_bot(c, who, brow["id"]):
            raise Problem("not_found", "Resource not found", 404)
        doc = BA.document(brow.get("access"))
        return {
            "kind": "bot",
            "id": brow["id"],
            "title": brow.get("display_name") or brow.get("slug") or brow["id"],
            "mode": _bot_mode(doc),
            "summary": f"Bot ({_bot_mode(doc)})",
            "row": brow,
            "doc": doc,
            "deep_link": f"/team/{brow['id']}",
        }

    if kind == "task":
        try:
            trow = auth.task(c, who, ident)
        except Problem:
            raise Problem("not_found", "Resource not found", 404) from None
        private = bool(H.task_private(c, trow))
        return {
            "kind": "task",
            "id": trow["id"],
            "title": trow.get("title") or trow["id"],
            "mode": "private" if private else "everyone",
            "summary": "Private task" if private else "Company task",
            "row": trow,
            "private": private,
            "deep_link": f"/task/{trow['id']}",
        }

    if kind == "thread":
        trow = threads.thread_row(c, ident)
        if not trow or not threads.readable(c, threads.viewer(auth, who), trow):
            raise Problem("not_found", "Resource not found", 404)
        aud = str(trow.get("audience") or "private")
        return {
            "kind": "thread",
            "id": trow["id"],
            "title": trow.get("subject") or trow.get("title") or trow["id"],
            "mode": aud,
            "summary": f"Thread ({aud})",
            "row": trow,
            "deep_link": f"/threads/{trow['id']}",
        }

    if kind == "page":
        prow_raw = c.execute("SELECT * FROM bot_files WHERE id=?", (ident,)).fetchone()
        if not prow_raw:
            raise Problem("not_found", "Resource not found", 404)
        prow = dict(prow_raw)
        if not files.file_visible(c, auth, who, prow, {}):
            raise Problem("not_found", "Resource not found", 404)
        restricted = ident in files.restricted_pages(c)
        return {
            "kind": "page",
            "id": prow["id"],
            "title": prow.get("title") or prow["id"],
            "mode": "listed" if restricted else "everyone",
            "summary": "Restricted page" if restricted else "Company page",
            "row": prow,
            "restricted": restricted,
            "deep_link": f"/library/pages?open={prow['id']}",
        }

    if kind == "credential":
        crow_raw = c.execute("SELECT * FROM credentials WHERE id=?", (ident,)).fetchone()
        if not crow_raw or Creds.key_hidden(c, who, ident, admins):
            raise Problem("not_found", "Resource not found", 404)
        crow = dict(crow_raw)
        can_see = (
            Creds.administrator(c, who, admins)
            or Creds.creator(c, who, ident)
            or Creds.effective_grant(c, ident, who.actor) is not None
            or (who.role == "bot" and ident in Creds.granted(c, who.actor))
        )
        if not can_see:
            raise Problem("not_found", "Resource not found", 404)
        return {
            "kind": "credential",
            "id": crow["id"],
            "title": crow["name"],
            "mode": "personal" if crow.get("holder") else "listed",
            "summary": f"Credential ({crow['kind']})",
            "row": crow,
            "deep_link": "/library/tools",
        }

    if kind == "repo":
        org = Repos._owner(c, getattr(settings, "github_owner", ""))
        rrow_raw = c.execute(
            "SELECT * FROM repositories WHERE lower(full_name)=lower(?) OR lower(full_name)=lower(?)",
            (ident, f"{org}/{ident}" if org and "/" not in ident else ident),
        ).fetchone()
        if not rrow_raw:
            raise Problem("not_found", "Resource not found", 404)
        rrow = dict(rrow_raw)
        # If this is a bot's home repo, gate on caller seeing that bot
        if rrow.get("bot_repo"):
            home_bot = c.execute(
                "SELECT bot FROM bot_config WHERE lower(repo)=lower(?)", (rrow["full_name"],)
            ).fetchone()
            if home_bot and not auth.visible_bot(c, who, home_bot["bot"]):
                raise Problem("not_found", "Resource not found", 404)
        return {
            "kind": "repo",
            "id": rrow["full_name"],
            "title": rrow["full_name"],
            "mode": "team" if rrow.get("enabled") else "restricted",
            "summary": "Enabled team repository" if rrow.get("enabled") else "Repository (disabled)",
            "row": rrow,
            "org": org,
            "deep_link": "/library/tools",
        }

    if kind == "tool":
        trow_raw = api_tools.tool_row(c, ident)
        if not trow_raw or not api_tools.visible(c, who, trow_raw, admins, auth):
            raise Problem("not_found", "Resource not found", 404)
        trow = dict(trow_raw)
        aud = api_tools.audience_of(trow)
        mode = "everyone" if (aud is None or aud.get("everyone")) else "listed"
        return {
            "kind": "tool",
            "id": trow["id"],
            "title": trow["name"],
            "mode": mode,
            "summary": f"Tool ({trow.get('kind') or 'api'}, {mode})",
            "row": trow,
            "deep_link": f"/library/tools?tool={trow['id']}",
        }

    if kind == "group":
        gid = ident.removeprefix("group:")
        roster = views.roster(c, shared=True)
        group = (roster.get("org_groups") or {}).get(gid)
        if not group or not TA.can(c, who, "see", f"group:{gid}", auth=auth):
            raise Problem("not_found", "Resource not found", 404)
        stored = TA.stored_rows(c, "group").get(("group", gid))
        doc = TA._complete(stored["access"] if stored else None, "group", gid)
        mode = "everyone" if doc["read"]["everyone"] else "members_only"
        return {
            "kind": "group",
            "id": gid,
            "title": group.get("name") or gid,
            "mode": mode,
            "summary": f"Group ({mode})",
            "row": group,
            "doc": doc,
            "deep_link": f"/company/strategy/org?team={gid}",
        }

    # meeting
    try:
        rec = media.authorized(c, who, ident)
    except Problem:
        rec = None
    if rec is not None:
        aud = media.effective_audience(rec.get("metadata"))
        return {
            "kind": "meeting",
            "id": rec["id"],
            "title": rec.get("title") or rec["id"],
            "mode": aud,
            "summary": f"Recorded meeting ({aud})",
            "record": rec,
            "live": None,
            "deep_link": "/calendar",
        }
    live_raw = c.execute("SELECT * FROM live_meetings WHERE id=? AND discarded_at IS NULL", (ident,)).fetchone()
    if live_raw and live_privacy.member(c, who.actor, live_raw):
        live = dict(live_raw)
        return {
            "kind": "meeting",
            "id": live["id"],
            "title": live.get("title") or live["id"],
            "mode": live.get("visibility") or "private",
            "summary": f"Live meeting ({live.get('visibility') or 'private'})",
            "record": None,
            "live": live,
            "deep_link": "/calendar",
        }
    raise Problem("not_found", "Resource not found", 404)


def _evaluate_actor_on_resource(
    c: Any,
    auth: Auth,
    settings: Any,
    subj: Identity,
    res: dict[str, Any],
    *,
    repos_reads: Any = None,
) -> dict[str, Any]:
    """Compute `{see, read, write, manage, source, chain_browser_only, reason_map}` for `subj` on `res`."""
    kind = res["kind"]
    actor = subj.actor
    admins = credential_admins(c, settings)

    if kind == "bot":
        brow = res["row"]
        doc = res["doc"]
        lv = TA.levels_for(c, subj, H.bot_actor(brow["id"]), auth=auth)
        src, chain_only = _bot_access_source(c, auth, subj, brow, doc, lv, "read" if lv["read"] else "see")
        return {
            "see": bool(lv["see"]),
            "read": bool(lv["read"]),
            "write": bool(lv["write"]),
            "manage": bool(lv["manage"]),
            "source": src,
            "chain_browser_only": chain_only,
        }

    if kind == "task":
        trow = res["row"]
        can_read = bool(actor_reads_task(c, actor, trow))
        party = actor in (
            trow.get("owner_id"),
            trow.get("requester_id"),
            trow.get("assignee_id"),
        ) or H.task_participant(c, actor, trow)
        can_manage = can_read and (
            party
            or _is_owner_or_admin(auth, subj)
            or (bool(trow.get("owner_id")) and org_chain.is_above(c, actor, str(trow["owner_id"]), bare_people=True))
        )
        can_write = can_read
        chain_only = False
        if not can_read:
            source = "Not granted"
        elif party:
            source = "Task participant"
        elif res["private"]:
            if actor in set(H.reader_actors(c, trow)):
                source = "Explicit reader"
            else:
                source = CHAIN_BROWSER_ONLY
                chain_only = True
        else:
            source = "Company task"
        return {
            "see": can_read,
            "read": can_read,
            "write": can_write,
            "manage": can_manage,
            "source": source,
            "chain_browser_only": chain_only,
        }

    if kind == "thread":
        trow = res["row"]
        v = threads.viewer(auth, subj)
        can_read = bool(threads.readable(c, v, trow))
        can_write = bool(can_read and threads.can_post(c, v, trow))
        can_manage = bool(can_read and threads.can_manage(c, v, trow))
        chain_only = False
        if not can_read:
            source = "Not granted"
        else:
            participants = set(H._json(trow.get("participants"), []) or [])
            is_member = actor in participants or bool(threads._is_member(c, v, trow["id"]))
            aud = str(trow.get("audience") or "")
            if is_member:
                source = "Thread member"
            elif aud == "company":
                source = "Company thread"
            elif aud == "team":
                source = "Group thread"
            elif trow.get("task_id"):
                source = "Task participant"
            else:
                owner = threads.personal_owner(trow) or threads.home_owner(trow) or ""
                if (
                    owner
                    and owner != actor
                    and (org_chain.is_above(c, actor, owner, bare_people=True) or _is_owner_or_admin(auth, subj))
                ):
                    source = CHAIN_BROWSER_ONLY
                    chain_only = True
                else:
                    source = "Thread access"
        return {
            "see": can_read,
            "read": can_read,
            "write": can_write,
            "manage": can_manage,
            "source": source,
            "chain_browser_only": chain_only,
        }

    if kind == "page":
        prow = res["row"]
        can_read = bool(files.file_visible(c, auth, subj, prow, {}))
        can_manage = bool(can_read and pages.may_manage(c, auth, subj, prow))
        can_write = bool(can_manage or (can_read and actor == H.bot_actor(prow["bot_id"])))
        chain_only = False
        if not can_read:
            source = "Not granted"
        elif can_manage:
            if (
                actor != H.bot_actor(prow["bot_id"])
                and org_chain.is_above(c, actor, H.bot_actor(prow["bot_id"]), bare_people=True)
                and res["restricted"]
            ):
                source = CHAIN_BROWSER_ONLY
                chain_only = True
            else:
                source = "Page maintainer"
        elif res["restricted"]:
            source = "Listed page audience"
        else:
            source = "Everyone"
        return {
            "see": can_read,
            "read": can_read,
            "write": can_write,
            "manage": can_manage,
            "source": source,
            "chain_browser_only": chain_only,
        }

    if kind == "credential":
        crow = res["row"]
        cid = crow["id"]
        if Creds.key_hidden(c, subj, cid, admins):
            return {
                "see": False,
                "read": False,
                "write": False,
                "manage": False,
                "source": "Tool hidden",
                "chain_browser_only": False,
            }
        grant = Creds.effective_grant(c, cid, actor)
        default_read = actor.startswith("bot:") and grant is None and cid in Creds.granted(c, actor)
        is_admin = bool(Creds.administrator(c, subj, admins))
        is_creator = bool(Creds.creator(c, subj, cid))
        can_manage = is_admin or is_creator
        can_read = bool(grant is not None or default_read or can_manage)
        can_write = bool(
            (grant is not None and str(grant["access_level"] or "read_write") == "read_write") or can_manage
        )
        if grant is not None:
            source = "Inherited grant" if grant["parent_id"] else "Direct grant"
        elif default_read:
            source = "Everyone can read"
        elif is_creator:
            source = "Credential creator"
        elif is_admin:
            source = "Credential admin"
        else:
            source = "Not granted"
        return {
            "see": can_read,
            "read": can_read,
            "write": can_write,
            "manage": can_manage,
            "source": source,
            "chain_browser_only": False,
        }

    if kind == "repo":
        rrow = res["row"]
        full_name = rrow["full_name"]
        if actor.startswith("bot:"):
            slug = H.actor_id(actor)
            info: dict[str, Any]
            try:
                info = Repos.access(c, slug, res["org"], reads=repos_reads)
            except Problem:
                info = {"effective": [], "mode": "own"}
            effective: list[dict[str, Any]] = info.get("effective") or []
            hit = next((e for e in effective if str(e.get("full_name") or "").lower() == full_name.lower()), None)
            if not hit:
                return {
                    "see": False,
                    "read": False,
                    "write": False,
                    "manage": False,
                    "source": "Not granted",
                    "chain_browser_only": False,
                }
            lvl = str(hit.get("access") or "read")
            return {
                "see": True,
                "read": True,
                "write": lvl == "write",
                "manage": False,
                "source": f"Repo mode ({info.get('mode', 'own')})",
                "chain_browser_only": False,
            }
        is_admin = _is_owner_or_admin(auth, subj)
        enabled = bool(rrow.get("enabled"))
        can_read = is_admin or enabled
        return {
            "see": can_read,
            "read": can_read,
            "write": is_admin,
            "manage": is_admin,
            "source": "Owner/Admin" if is_admin else ("Team repository" if enabled else "Not granted"),
            "chain_browser_only": False,
        }

    if kind == "tool":
        trow = res["row"]
        tid = trow["id"]
        if not api_tools.visible(c, subj, trow, admins, auth):
            return {
                "see": False,
                "read": False,
                "write": False,
                "manage": False,
                "source": "Tool hidden",
                "chain_browser_only": False,
            }
        level = api_tools.subject_level(c, tid, actor)
        source = "Direct grant" if level != "none" else "Visible"
        if level == "none" and actor.startswith("bot:"):
            tool_cids = {r[0] for r in c.execute("SELECT id FROM credentials WHERE tool_id=?", (tid,)).fetchall()}
            if tool_cids & Creds.granted(c, actor):
                level = "read"
                source = "Everyone can read"
        can_manage = tool_access.may_change_access(
            c, subj, tool_access.tool(row=trow), "", tool_access.EDIT, admins=admins, auth=auth
        )
        can_read = level in ("read", "read_write") or can_manage
        can_write = level == "read_write" or can_manage
        if level == "none" and can_manage:
            source = "Tool admin"
        return {
            "see": True,
            "read": can_read,
            "write": can_write,
            "manage": can_manage,
            "source": source,
            "chain_browser_only": False,
        }

    if kind == "group":
        gid = res["id"]
        lv = TA.levels_for(c, subj, f"group:{gid}", auth=auth)
        members = TA.group_member_actors(c, gid)
        if actor in members:
            source = "Group member"
        elif lv["manage"]:
            source = "Group lead / Admin"
        elif res["doc"]["read"]["everyone"] and lv["read"]:
            source = "Everyone"
        elif lv["read"]:
            source = "Explicit audience"
        else:
            source = "Not granted"
        return {
            "see": bool(lv["see"]),
            "read": bool(lv["read"]),
            "write": bool(lv["write"]),
            "manage": bool(lv["manage"]),
            "source": source,
            "chain_browser_only": False,
        }

    # meeting
    rec = res["record"]
    live = res["live"]
    if rec is not None:
        if actor.startswith("human:"):
            try:
                media.authorized(c, subj, rec["id"])
                can_read = True
            except Problem:
                can_read = False
            can_manage = bool(can_read and media.may_write(subj, rec))
        else:
            bot_allowed = bool(
                c.execute(
                    "SELECT 1 FROM live_meeting_bots b JOIN live_meetings m ON m.id=b.meeting_id "
                    "WHERE m.imported_meeting_id=? AND m.discarded_at IS NULL AND b.bot=?",
                    (rec["id"], H.actor_id(actor)),
                ).fetchone()
            )
            can_read = bot_allowed
            can_manage = False
        source = (
            "Meeting owner/editor"
            if can_manage
            else (
                "Team meeting"
                if can_read and res["mode"] == "team"
                else ("Meeting participant" if can_read else "Not granted")
            )
        )
        return {
            "see": can_read,
            "read": can_read,
            "write": can_manage,
            "manage": can_manage,
            "source": source,
            "chain_browser_only": False,
        }
    can_read = bool(live_privacy.member(c, actor, live))
    can_manage = bool(can_read and (live.get("owner_actor") == actor or _is_owner_or_admin(auth, subj)))
    return {
        "see": can_read,
        "read": can_read,
        "write": can_manage,
        "manage": can_manage,
        "source": "Meeting host"
        if live.get("owner_actor") == actor
        else ("Meeting participant" if can_read else "Not granted"),
        "chain_browser_only": False,
    }


def _resource_view(c: Any, auth: Auth, settings: Any, who: Identity, kind: str, ident: str) -> dict[str, Any]:
    res = _load_resource_for_caller(c, auth, settings, who, kind, ident)
    candidates = _visible_candidate_actors(c, auth, who)
    bot_slugs = [H.actor_id(a) for a, k, _ in candidates if k == "bot"]
    repos_reads = Repos.Reads(c, bot_slugs) if kind == "repo" and bot_slugs else None

    entries: list[dict[str, Any]] = []
    for actor, akind, name in candidates:
        try:
            subj = _subject_identity(c, auth, actor)
        except Problem:
            continue
        ev = _evaluate_actor_on_resource(c, auth, settings, subj, res, repos_reads=repos_reads)
        if any((ev["see"], ev["read"], ev["write"], ev["manage"])):
            entries.append(
                {
                    "actor": actor,
                    "kind": akind,
                    "name": name,
                    "see": ev["see"],
                    "read": ev["read"],
                    "write": ev["write"],
                    "manage": ev["manage"],
                    "source": ev["source"],
                    "chain_browser_only": ev["chain_browser_only"],
                }
            )

    out: dict[str, Any] = {
        "kind": res["kind"],
        "id": res["id"],
        "title": res["title"],
        "summary": res["summary"],
        "audience_mode": res["mode"],
        "entries": entries,
    }
    if res.get("deep_link"):
        out["deep_link"] = res["deep_link"]
    return out


def _explain_view(
    c: Any, auth: Auth, settings: Any, who: Identity, raw_actor: str, kind: str, ident: str, action: str
) -> dict[str, Any]:
    action_norm = str(action or "read").strip().lower()
    if action_norm not in ACTIONS:
        raise Problem("validation", f"Unknown action: {action}. Expected one of {', '.join(ACTIONS)}", 422)

    actor, _akind, _meta, _inspected_via, _subj_chain = _authorize_subject(c, auth, who, raw_actor)
    res = _load_resource_for_caller(c, auth, settings, who, kind, ident)
    subj = _subject_identity(c, auth, actor)
    ev = _evaluate_actor_on_resource(c, auth, settings, subj, res)
    allowed = bool(ev[action_norm])
    source = ev["source"]
    chain_only = bool(ev["chain_browser_only"] and allowed)
    if allowed:
        if chain_only:
            reason = f"{actor} may {action_norm} {kind}:{res['id']} via {CHAIN_BROWSER_ONLY}"
        else:
            reason = f"{actor} may {action_norm} {kind}:{res['id']} ({source})"
    else:
        reason = f"{actor} may not {action_norm} {kind}:{res['id']} ({source})"
    return {
        "actor": actor,
        "kind": res["kind"],
        "id": res["id"],
        "action": action_norm,
        "allowed": allowed,
        "reason": reason,
        "source": CHAIN_BROWSER_ONLY if chain_only else source,
        "chain_browser_only": chain_only,
    }


def _requests_view(c: Any, auth: Auth, settings: Any, who: Identity, limit: int = 50) -> dict[str, Any]:
    auth.domain(who)
    if not H._has_table(c, "access_requests"):
        return {"requests": [], "open_count": 0}
    admins = credential_admins(c, settings)
    is_admin = _is_owner_or_admin(auth, who)
    limit = max(1, min(int(limit or 50), 200))
    rows = c.execute(
        "SELECT * FROM access_requests ORDER BY CASE WHEN state='open' THEN 0 ELSE 1 END, created_at DESC LIMIT ?",
        (limit,),
    ).fetchall()

    items: list[dict[str, Any]] = []
    open_count = 0
    for r in rows:
        subj = str(r["subject"] or "")
        if subj.startswith("bot:"):
            slug = H.actor_id(subj)
            if not auth.visible_bot(c, who, slug):
                continue
        approvers = []
        try:
            approvers = json.loads(r["approvers"] or "[]")
        except ValueError:
            approvers = []
        # Scope visibility: admin sees visible bots' requests; non-admin sees own/requested/approver/subordinate requests
        if not is_admin:
            in_scope = (
                who.actor in approvers
                or r["requested_by"] == who.actor
                or subj == who.actor
                or org_chain.is_above(c, who.actor, subj, bare_people=True)
            )
            if not in_scope:
                continue
        if r["resource_type"] == "tool":
            trow = api_tools.tool_row(c, r["resource_id"])
            if trow is not None and not api_tools.visible(c, who, trow, admins, auth):
                continue
        can_decide = r["state"] == "open" and (who.actor in approvers or is_admin) and not getattr(who, "support", None)
        bot_info = H.bot(c, H.actor_id(subj)) if subj.startswith("bot:") else None
        subj_name = (bot_info.get("display_name") or bot_info.get("slug")) if bot_info else subj
        if r["state"] == "open":
            open_count += 1
        items.append(
            {
                "id": r["id"],
                "subject": subj,
                "subject_name": subj_name or subj,
                "resource_type": r["resource_type"],
                "resource_id": r["resource_id"],
                "resource_name": r["resource_name"] or r["resource_id"],
                "level": r["level"],
                "reason": r["reason"] or "",
                "requested_by": r["requested_by"],
                "state": r["state"],
                "auto_approved": bool(r["auto_approved"]),
                "created_at": r["created_at"],
                "resolved_at": r["resolved_at"],
                "resolved_by": r["resolved_by"],
                "can_decide": can_decide,
            }
        )
    return {"requests": items, "open_count": open_count}


def _rules_view(c: Any, auth: Auth, settings: Any, who: Identity) -> dict[str, Any]:
    auth.domain(who)
    role = auth.company_role(who) if who.role in ("owner", "human") else "bot"
    access_cfg = Access.load_access(c, settings)
    return {
        "you": role,
        "can_edit_all": role == "owner" and not getattr(who, "support", None),
        "can_edit_admin_rules": role in ("owner", "admin") and not getattr(who, "support", None),
        "admin_rules": list(team_rules.ADMIN_RULES),
        "rules": team_rules.load(c),
        "member_bot_limit": int(access_cfg.get("member_bot_limit", Access.MEMBER_BOT_LIMIT)),
    }


# ---------------------------------------------------------------------------------------------------- routes
@router.get(
    "/api/v2/permissions/me",
    **api_v2(
        "Permissions",
        "getMyPermissions",
        "What the signed-in actor can see, access, manage, and which credentials, tools, repos, pages, mailboxes, and calendars they hold.",
        PermissionsSubjectView,
    ),
)
def permissions_me(request: Request, deps: Injected):
    who = request.state.identity
    with deps.store.read() as c:
        return _subject_view(c, deps.auth, deps.settings, who, "me")


@router.get(
    "/api/v2/permissions/subject/{actor}",
    **api_v2(
        "Permissions",
        "getSubjectPermissions",
        "Inspect what an actor can see, access, and manage (self, org-chart subordinates, or Owner/Admin; 404 for unseen or out-of-scope actors).",
        PermissionsSubjectView,
        responses={"404": error("Actor not found or outside the caller's inspection scope")},
    ),
)
def permissions_subject(request: Request, actor: str, deps: Injected):
    who = request.state.identity
    with deps.store.read() as c:
        return _subject_view(c, deps.auth, deps.settings, who, actor)


@router.get(
    "/api/v2/permissions/resource/{kind}/{resource_id:path}",
    **api_v2(
        "Permissions",
        "getResourcePermissions",
        "Who can see, read, write, or manage a resource (`bot`, `task`, `thread`, `page`, `credential`, `repo`, `tool`, `group`, `meeting`); 404 if unreadable by the caller.",
        PermissionsResourceView,
        responses={"404": error("Resource not found or not readable by the caller")},
    ),
)
def permissions_resource(request: Request, kind: str, resource_id: str, deps: Injected):
    who = request.state.identity
    with deps.store.read() as c:
        return _resource_view(c, deps.auth, deps.settings, who, kind, resource_id)


@router.get(
    "/api/v2/permissions/explain",
    **api_v2(
        "Permissions",
        "explainPermission",
        "Explain whether an actor may perform an action (`see`, `read`, `write`, `manage`) on a resource, naming the source and whether it is browser-only org-chart oversight.",
        PermissionsExplainView,
        parameters={
            "actor": "Actor id (`me`, `human:<id>`, `bot:<slug>`)",
            "kind": "Resource kind (`bot`, `task`, `thread`, `page`, `credential`, `repo`, `tool`, `group`, `meeting`)",
            "id": "Resource identifier",
            "action": "Action to check (`see`, `read`, `write`, `manage`; default `read`)",
        },
        responses={"404": error("Actor or resource not found or outside the caller's visibility scope")},
    ),
)
def permissions_explain(
    request: Request,
    deps: Injected,
    actor: str,
    kind: str,
    id: str,
    action: str = "read",
):
    who = request.state.identity
    with deps.store.read() as c:
        return _explain_view(c, deps.auth, deps.settings, who, actor, kind, id, action)


@router.get(
    "/api/v2/permissions/requests",
    **api_v2(
        "Permissions",
        "listPermissionRequests",
        "Open and recent access requests visible to the caller.",
        PermissionsRequestsView,
    ),
)
def permissions_requests(request: Request, deps: Injected, limit: int = 50):
    who = request.state.identity
    with deps.store.read() as c:
        return _requests_view(c, deps.auth, deps.settings, who, limit=limit)


@router.get(
    "/api/v2/permissions/rules",
    **api_v2(
        "Permissions",
        "getPermissionRules",
        "Company permission rules and defaults visible to every teammate, with edit capabilities for the caller.",
        PermissionsRulesView,
    ),
)
def permissions_rules(request: Request, deps: Injected):
    who = request.state.identity
    with deps.store.read() as c:
        return _rules_view(c, deps.auth, deps.settings, who)
