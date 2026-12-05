"""Unified read/explain API for the Permissions pillar, CLI, and MCP.

Exposes who can see, read, write, and manage subjects and resources by reusing Tico's live
visibility helpers and canonical org-chart chain (`backend/org_chain.py`) under strict S13
anti-leak scoping:

- Callers may inspect themselves (`me`), anyone strictly below them on the org chart when
  acting directly in a browser session (`is_direct_human` + `org_chain.is_above`), or anyone
  when acting as an undelegeted non-Support Owner/Admin.
- Missing, unseen, and out-of-scope actors or resources return identical 404 responses
  (`code="not_found"`, `detail="Not found"`), never 403 and never revealing existence.
- Resource inspection enforces caller-side visibility and grant-list rules first, redacts
  unseen people/bots/groups, and caps large actor matrices.
- Reads that succeed only through org-chart hierarchy are marked `"Org chart (browser only)"`
  (`chain_browser_only=True`).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any
from urllib.parse import quote

from fastapi import Request

from . import access as Access
from . import access_requests as AR
from . import api_routing
from . import api_tools
from . import bot_access as BA
from . import channel_hooks
from . import credentials as Creds
from . import default_read
from . import files
from . import github_app
from . import groups as G
from . import live_privacy
from . import media
from . import org_chain
from . import page_links
from . import pages
from . import people as P
from . import repositories as Repos
from . import task_privacy
from . import task_rights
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
from .auth import Auth, Identity, actor_reads_task, credential_admins, not_in_person
from .deps import Injected
from .store import H, Problem

CHAIN_BROWSER_ONLY = "Org chart (browser only)"
RESOURCE_KINDS = ("bot", "task", "thread", "page", "credential", "repo", "tool", "group", "meeting")
ACTIONS = ("see", "read", "write", "manage")
RESOURCE_ENTRY_CAP = 200
PAGE_LIST_LIMIT = 100

_BOT_FILE_COLS = (
    "f.id, f.bot_id, f.scope, f.identity, f.title, f.kind, f.mime, f.locator, f.url, "
    "f.provider, f.current_version, f.state, f.task_id, f.conversation_id, "
    "f.first_activity_at, f.last_activity_at, f.archived"
)
_PAGE_JOIN_SELECT = (
    f"SELECT {_BOT_FILE_COLS}, p.cadence, p.as_of, p.replaced_by_id, p.audience, p.archived AS page_archived "
    "FROM pages p JOIN bot_files f ON f.id=p.file_id"
)
_TOOL_COLS = (
    "id, name, service, base_url, auth_scheme, check_path, delivery, created_by, created_at, updated_at, "
    "audience, kind, sites, central_only, mcp_url, mcp_transport, everyone_reads, auth_template"
)
_CRED_COLS = (
    "id, name, username, kind, env, preview, source, revision, created_at, updated_at, updated_by, "
    "created_by, member_stored, tool_id, access_level, expires_on, has_totp, holder, has_password"
)
_LIVE_MEETING_COLS = "id, owner_actor, title, state, imported_meeting_id, visibility, thread_id, discarded_at"

router = api_routing.router()


def _not_found() -> Problem:
    """Single canonical 404 for every missing, unseen, or out-of-scope actor or resource (S13 parity)."""
    return Problem("not_found", "Not found", 404)


def _is_support(who: Identity) -> bool:
    return bool(getattr(who, "support", None))


def _is_delegated(who: Identity) -> bool:
    return bool(
        not_in_person(who) or getattr(who, "task_actor", "") or getattr(who, "agent", "") or getattr(who, "view", "")
    )


def is_direct_human(who: Identity) -> bool:
    """Whether `who` is a live signed-in browser human (never a token, bot, delegation, view, or support)."""
    return bool(Creds.signed_in_person(who, allow_personal_token=False) and not getattr(who, "view", ""))


def _is_owner_or_admin(auth: Auth, who: Identity) -> bool:
    return (
        not _is_support(who)
        and not _is_delegated(who)
        and who.role in ("owner", "human")
        and auth.company_role(who) in ("owner", "admin")
    )


def _subject_identity(c: Any, auth: Auth, actor: str, *, caller: Identity | None = None) -> Identity:
    if caller is not None and actor == caller.actor:
        return caller
    who = TA._viewer_for(c, actor)
    if who is not None:
        return who
    try:
        return auth.identity_for_actor(c, actor)
    except Problem:
        raise _not_found() from None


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


def _tool_row_or_none(c: Any, tool_id: str) -> dict[str, Any] | None:
    row = c.execute(f"SELECT {_TOOL_COLS} FROM tools WHERE id=?", (str(tool_id or ""),)).fetchone()
    return dict(row) if row else None


def _resolve_actor(c: Any, who: Identity, raw_actor: str) -> tuple[str, str, dict[str, Any]]:
    """Resolve `raw_actor` into `(canonical_actor, kind, meta)` or raise canonical 404."""
    text = str(raw_actor or "").strip()
    if not text:
        raise _not_found()
    if text == "me":
        text = who.actor

    roster = views.roster(c, shared=True)
    people_by_id = {p["id"]: p for p in roster.get("people") or [] if p.get("id")}

    prefix, sep, rest = text.partition(":")
    if sep:
        if prefix in ("human", "person"):
            person = people_by_id.get(rest)
            if not person:
                raise _not_found()
            return H.human_actor(rest), "person", person
        if prefix == "bot":
            bot = _bot_row(c, rest)
            if not bot:
                raise _not_found()
            return H.bot_actor(bot["id"]), "bot", bot
        raise _not_found()

    if text in people_by_id:
        return H.human_actor(text), "person", people_by_id[text]
    bot = _bot_row(c, text)
    if bot:
        return H.bot_actor(bot["id"]), "bot", bot
    raise _not_found()


def _authorize_subject(c: Any, auth: Auth, who: Identity, raw_actor: str) -> tuple[str, str, dict[str, Any], str, bool]:
    """Enforce S13 anti-leak subject scoping. Always raises canonical 404 for unseen or out-of-scope actors."""
    auth.domain(who)
    if who.role not in ("owner", "human", "bot"):
        raise _not_found()

    # Check if caller can ever inspect someone other than self before touching other targets.
    is_me_literal = str(raw_actor or "").strip() in ("me", who.actor)
    if not is_me_literal and (_is_support(who) or _is_delegated(who)):
        raise _not_found()

    actor, kind, meta = _resolve_actor(c, who, raw_actor)

    if actor == who.actor:
        return actor, kind, meta, "self", False

    if _is_support(who) or _is_delegated(who):
        raise _not_found()

    if kind == "person":
        if meta.get("hidden") and not _is_owner_or_admin(auth, who):
            raise _not_found()
        if not TA.can(c, who, "see", actor, auth=auth):
            raise _not_found()
    else:
        if not auth.visible_bot(c, who, meta["id"]):
            raise _not_found()

    if _is_owner_or_admin(auth, who):
        return actor, kind, meta, "owner_or_admin", False
    if is_direct_human(who) and org_chain.is_above(c, who.actor, actor, bare_people=True):
        return actor, kind, meta, CHAIN_BROWSER_ONLY, True
    raise _not_found()


def _nearest_visible_manager(
    c: Any,
    actor: str,
    roster: dict[str, Any],
    entries: dict[str, Any],
    archived: set[str],
    unseen_people: set[str],
    visible_bots: set[str],
) -> str | None:
    """Nearest ancestor on the org chart visible to the caller, or None (never leaks hidden managers)."""
    for anc in org_chain.ancestors(actor, roster, entries, archived, bare_people=True):
        if anc.startswith("human:"):
            if H.actor_id(anc) not in unseen_people:
                return anc
        elif anc.startswith("bot:"):
            if H.actor_id(anc) in visible_bots:
                return anc
    return None


def _actor_summary(
    c: Any,
    auth: Auth,
    actor: str,
    kind: str,
    meta: dict[str, Any],
    *,
    roster: dict[str, Any],
    entries: dict[str, Any],
    archived: set[str],
    unseen_people: set[str],
    unseen_groups: set[str],
    visible_bots: set[str],
    caller: Identity | None = None,
) -> dict[str, Any]:
    raw_group = str(meta.get("team") or "")
    vis_group = (TA.visible_group(raw_group, roster, unseen_groups) or None) if raw_group else None
    vis_reports = _nearest_visible_manager(c, actor, roster, entries, archived, unseen_people, visible_bots)
    if kind == "person":
        ident = _subject_identity(c, auth, actor, caller=caller)
        return {
            "actor": actor,
            "kind": "person",
            "id": meta["id"],
            "name": meta.get("name") or meta.get("email") or meta["id"],
            "role": auth.company_role(ident),
            "group": vis_group,
            "reports_to": vis_reports,
        }
    return {
        "actor": actor,
        "kind": "bot",
        "id": meta["id"],
        "name": meta.get("display_name") or meta.get("slug") or meta["id"],
        "role": "bot",
        "group": vis_group,
        "reports_to": vis_reports,
    }


def _bot_mode(doc: dict[str, Any]) -> str:
    if BA.is_open(doc):
        return "open"
    effective_see_everyone = bool(doc["see"]["everyone"] or doc["read"]["everyone"] or doc["write"]["everyone"])
    if not effective_see_everyone:
        return "private"
    if doc["write"]["everyone"] and not doc["read"]["everyone"]:
        return "requests_only"
    return "restricted"


def _group_mode(gid: str, doc: dict[str, Any]) -> str:
    if doc["read"]["everyone"]:
        return "everyone"
    r = doc["read"]
    if not r["people"] and not r["bots"] and r["teams"] == [gid]:
        return "members_only"
    return "restricted"


def _actor_groups(
    c: Any, actor: str, roster: dict[str, Any] | None = None, entries: dict[str, Any] | None = None
) -> list[str]:
    roster = roster if roster is not None else views.roster(c, shared=True)
    entries = entries if entries is not None else G._configs(c)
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


def _bot_action_source(
    c: Any,
    auth: Auth,
    subj: Identity,
    bot_row: dict[str, Any],
    doc: dict[str, Any],
    levels: dict[str, bool],
    action: str,
    *,
    roster: dict[str, Any] | None = None,
    entries: dict[str, Any] | None = None,
    archived: set[str] | None = None,
) -> tuple[str, bool]:
    """Compute `(source, chain_browser_only)` strictly for `action` on a bot."""
    if not levels.get(action):
        return "Not granted", False
    slug = bot_row["id"]
    if subj.actor == H.bot_actor(slug):
        return "Self", False

    pid = H.actor_id(subj.actor) if subj.actor.startswith("human:") else ""
    bid = H.actor_id(subj.actor) if subj.actor.startswith("bot:") else ""
    owners = set(BA.owner_ids(bot_row.get("bot_owners")))
    if bot_row.get("owner_id"):
        owners.add(str(bot_row["owner_id"]))

    if action == "manage":
        if pid and pid in owners:
            return "Bot owner", False
        if _is_owner_or_admin(auth, subj):
            return "Owner/Admin", False
        if org_chain.is_above(
            c, subj.actor, H.bot_actor(slug), roster=roster, entries=entries, archived=archived, bare_people=True
        ):
            return CHAIN_BROWSER_ONLY, True
        return "Bot manager", False

    # For see/read/write check stored audience first (Read/Write imply See)
    if action == "see":
        if doc["see"]["everyone"] or doc["read"]["everyone"] or doc["write"]["everyone"]:
            return "Everyone", False
    elif doc[action]["everyone"]:
        return "Everyone", False

    groups = _actor_groups(c, subj.actor, roster, entries)
    if action == "see":
        if any(BA.names(doc[lvl], person=pid, team=groups, bot=bid) for lvl in ("see", "read", "write")):
            return "Explicit audience", False
    elif BA.names(doc[action], person=pid, team=groups, bot=bid):
        return "Explicit audience", False

    if pid and pid in owners:
        return "Bot owner", False
    if _is_owner_or_admin(auth, subj):
        return "Owner/Admin", False
    if org_chain.is_above(
        c, subj.actor, H.bot_actor(slug), roster=roster, entries=entries, archived=archived, bare_people=True
    ):
        return CHAIN_BROWSER_ONLY, True
    if action == "write" and TA.may_reply(c, subj, H.bot_actor(slug)):
        return "Reply-back rule", False
    return "Implicit access", False


def _caller_can_see_credential(c: Any, who: Identity, cid: str, admins: Any) -> bool:
    if _is_support(who):
        return False
    if Creds.key_hidden(c, who, cid, admins):
        return False
    if not _is_delegated(who) and Creds.administrator(c, who, admins):
        return True
    if Creds.creator(c, who, cid):
        return True
    if Creds.effective_grant(c, cid, who.actor) is not None:
        return True
    return who.role == "bot" and cid in Creds.granted(c, who.actor)


def _caller_can_see_repo(c: Any, auth: Auth, who: Identity, rrow: dict[str, Any], org: str) -> bool:
    if _is_support(who):
        return False
    full_name = str(rrow["full_name"] or "")
    # If this is a bot's home repo, gate on caller seeing that bot
    if rrow.get("bot_repo"):
        home_bot = c.execute("SELECT bot FROM bot_config WHERE lower(repo)=lower(?)", (full_name,)).fetchone()
        if home_bot and not auth.visible_bot(c, who, home_bot["bot"]):
            return False
    if _is_owner_or_admin(auth, who):
        return True
    if who.role == "bot":
        try:
            info = Repos.access(c, H.actor_id(who.actor), org)
        except Problem:
            return False
        return any(str(e.get("full_name") or "").lower() == full_name.lower() for e in info.get("effective") or [])
    if not rrow.get("enabled"):
        return False
    return True


def _sees_live_meeting(c: Any, who: Identity, row: dict[str, Any]) -> bool:
    """Live multi-principal visibility check matching `live_meetings._sees`."""
    principals = task_privacy.actor(who) if row.get("visibility") == "private" else who.actor
    return all(
        live_privacy.member(c, principal, row)
        for principal in (principals if isinstance(principals, tuple) else (principals,))
    )


def _tool_level_and_source(
    c: Any,
    actor: str,
    kind: str,
    trow: dict[str, Any],
    *,
    actor_groups: list[str],
    can_manage: bool,
) -> tuple[str, str]:
    """Compute `(level, source)` (`none` | `read` | `read_write`) for `actor` on tool `trow`."""
    tid = trow["id"]
    if trow.get("kind") == "website":
        # Check website login accounts: holder, explicit grant, or group grant
        accts = c.execute("SELECT id, holder FROM credentials WHERE tool_id=? AND kind='login'", (tid,)).fetchall()
        for acct in accts:
            if acct["holder"] == actor:
                return "read_write", "Account holder"
            if Creds.effective_grant(c, acct["id"], actor) is not None:
                return "read_write", "Direct grant"
            for gid in actor_groups:
                if Creds.effective_grant(c, acct["id"], f"group:{gid}") is not None:
                    return "read_write", "Group grant"
        return ("none", "Tool admin") if can_manage else ("none", "Visible")

    raw_level = api_tools.subject_level(c, tid, actor)
    if raw_level:
        return str(raw_level), "Direct grant"
    if kind == "bot" and default_read.keys_of(c, tid, actor):
        return "read", "Everyone can read"
    return ("none", "Tool admin") if can_manage else ("none", "Visible")


def _subject_view(c: Any, auth: Auth, settings: Any, who: Identity, raw_actor: str) -> dict[str, Any]:
    actor, kind, meta, inspected_via, chain_only = _authorize_subject(c, auth, who, raw_actor)
    subj = _subject_identity(c, auth, actor, caller=who)
    admins = credential_admins(c, settings)
    roster = views.roster(c, shared=True)
    entries = G._configs(c)
    archived = set(G._archived(c))
    people_by_id = {p["id"]: p for p in roster.get("people") or [] if p.get("id")}
    unseen_people, unseen_groups = TA.unseen(c, who, auth)

    # Batch bot rows + caller bot visibility once
    bot_rows = [
        dict(r)
        for r in c.execute(
            "SELECT b.id, b.slug, b.display_name, b.state, bc.team, bc.owner_id, bc.bot_owners, bc.reports_to, bc.access "
            "FROM bots b LEFT JOIN bot_config bc ON bc.bot=b.id WHERE b.state!='archived' ORDER BY b.id"
        )
    ]
    caller_bot_access = auth.bot_accesses(c, who, [b["id"] for b in bot_rows]) if bot_rows else {}
    visible_bot_ids = {bid for bid, lv in caller_bot_access.items() if lv.get("see")}
    bot_by_id = {b["id"]: b for b in bot_rows}

    summary_kw: dict[str, Any] = {
        "roster": roster,
        "entries": entries,
        "archived": archived,
        "unseen_people": unseen_people,
        "unseen_groups": unseen_groups,
        "visible_bots": visible_bot_ids,
    }

    # Subordinates on the org chart visible to caller
    sub_actors = sorted(
        org_chain.subtree(c, actor, roster=roster, entries=entries, archived=archived, bare_people=True)
    )
    manages: list[dict[str, Any]] = []
    for sub in sub_actors:
        if sub.startswith("human:"):
            pid = H.actor_id(sub)
            if pid in unseen_people or pid not in people_by_id:
                continue
            manages.append(_actor_summary(c, auth, sub, "person", people_by_id[pid], **summary_kw))
        elif sub.startswith("bot:"):
            slug = H.actor_id(sub)
            if slug not in visible_bot_ids or slug not in bot_by_id:
                continue
            manages.append(_actor_summary(c, auth, sub, "bot", bot_by_id[slug], **summary_kw))

    # Groups visible to caller
    org_groups = roster.get("org_groups") or {}
    groups_out: list[dict[str, Any]] = []
    visible_gids = [gid for gid in sorted(org_groups) if gid not in unseen_groups]
    if visible_gids:
        g_levels = TA.levels_many(c, subj, [f"group:{gid}" for gid in visible_gids], auth=auth)
        for gid in visible_gids:
            lv = g_levels.get(f"group:{gid}", TA.NONE)
            members = TA.group_member_actors(c, gid, roster, entries)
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
    visible_bots = [b for b in bot_rows if b["id"] in visible_bot_ids]
    subj_bot_levels = (
        TA.levels_many(c, subj, [H.bot_actor(b["id"]) for b in visible_bots], auth=auth) if visible_bots else {}
    )
    bots_out: list[dict[str, Any]] = []
    for brow in visible_bots:
        lv = subj_bot_levels.get(H.bot_actor(brow["id"]), TA.NONE)
        if not any(lv.values()):
            continue
        doc = BA.document(brow.get("access"))
        top_action = "read" if lv["read"] else ("write" if lv["write"] else "see")
        source, is_chain = _bot_action_source(
            c, auth, subj, brow, doc, lv, top_action, roster=roster, entries=entries, archived=archived
        )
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

    # Credentials held by subject (strictly gated by caller-side credential visibility!)
    Creds.prime_granted(c, [actor, who.actor])
    explicit_cids = Creds.explicitly_granted(c, actor)
    all_cids = Creds.granted(c, actor)
    creds_out: list[dict[str, Any]] = []
    for cid in sorted(all_cids):
        if not _caller_can_see_credential(c, who, cid, admins):
            continue
        crow = c.execute(f"SELECT {_CRED_COLS} FROM credentials WHERE id=?", (cid,)).fetchone()
        if not crow:
            continue
        grant = Creds.effective_grant(c, cid, actor)
        if grant is not None:
            level = str(grant["access_level"] or crow["access_level"] or "read_write")
            source = "Direct grant"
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
    subj_groups = _actor_groups(c, actor, roster, entries)
    tools_out: list[dict[str, Any]] = []
    try:
        tool_rows = [dict(r) for r in c.execute(f"SELECT {_TOOL_COLS} FROM tools ORDER BY name, id")]
    except sqlite3.OperationalError:
        tool_rows = []
    for trow in tool_rows:
        if not api_tools.visible(c, who, trow, admins, auth):
            continue
        if not api_tools.visible(c, subj, trow, admins, auth):
            continue
        can_manage = tool_access.may_change_access(
            c, subj, tool_access.tool(row=trow), "", tool_access.EDIT, admins=admins, auth=auth
        )
        level, source = _tool_level_and_source(c, actor, kind, trow, actor_groups=subj_groups, can_manage=can_manage)
        if level != "none" or can_manage:
            tools_out.append(
                {
                    "id": trow["id"],
                    "name": trow["name"],
                    "kind": trow.get("kind") or "api",
                    "level": level,
                    "source": source,
                    "can_manage": can_manage,
                }
            )

    # Repositories (gated by caller-side repo visibility)
    repos_out: list[dict[str, Any]] = []
    org = Repos._owner(c, getattr(settings, "github_owner", ""))
    repo_rows_by_name = {
        str(r["full_name"]).lower(): dict(r)
        for r in c.execute("SELECT id, full_name, enabled, bot_repo FROM repositories").fetchall()
    }
    if kind == "bot":
        try:
            rinfo = Repos.access(c, meta["id"], org)
            for item in rinfo.get("effective") or []:
                fname = str(item["full_name"])
                rrow = repo_rows_by_name.get(fname.lower()) or {"full_name": fname, "enabled": 1, "bot_repo": 1}
                if not _caller_can_see_repo(c, auth, who, rrow, org):
                    continue
                repos_out.append(
                    {
                        "full_name": fname,
                        "access": str(item.get("access") or "read"),
                        "source": f"Repo mode ({rinfo.get('mode', 'own')})",
                    }
                )
        except Problem:
            pass
    else:
        is_admin = _is_owner_or_admin(auth, subj)
        for rrow in sorted(repo_rows_by_name.values(), key=lambda x: str(x["full_name"])):
            if not rrow.get("enabled") and not is_admin:
                continue
            if not _caller_can_see_repo(c, auth, who, rrow, org):
                continue
            repos_out.append(
                {
                    "full_name": rrow["full_name"],
                    "access": "manage" if is_admin else "read",
                    "source": "Owner/Admin" if is_admin else "Team repository",
                }
            )

    # Pages (joined through `pages`, excluding deleted, applying limit AFTER visibility filtering!)
    pages_out: list[dict[str, Any]] = []
    try:
        page_rows = [
            dict(r)
            for r in c.execute(
                f"{_PAGE_JOIN_SELECT} WHERE f.state<>'deleted' AND f.archived=0 AND p.archived=0 "
                "ORDER BY f.last_activity_at DESC"
            )
        ]
    except sqlite3.OperationalError:
        page_rows = []
    if page_rows:
        files.prime_visible(c, page_rows)
        page_links.prime(c, page_rows)
        caller_cache: dict[str, Any] = {}
        subj_cache: dict[str, Any] = {}
        for prow in page_rows:
            if len(pages_out) >= PAGE_LIST_LIMIT:
                break
            if not files.file_visible(c, auth, who, prow, caller_cache):
                continue
            if not files.file_visible(c, auth, subj, prow, subj_cache):
                continue
            can_manage = bool(pages.may_manage(c, auth, subj, prow))
            can_write = bool(page_links.may_write(c, auth, subj, prow))
            pages_out.append(
                {
                    "id": prow["id"],
                    "title": prow.get("title") or prow["id"],
                    "bot": prow["bot_id"],
                    "can_read": True,
                    "can_write": can_write,
                    "can_manage": can_manage,
                    "source": "Page maintainer" if can_manage else ("Page writer" if can_write else "Readable page"),
                }
            )

    # Mailboxes via Core channel_hooks (no core-imports-module!) + caller-side visibility gate
    mailboxes_out: list[dict[str, Any]] = []
    try:
        mail_hook = channel_hooks.mail()
        caller_mail = set(mail_hook.levels_for(c, who, min_level="read").keys())
        m_levels = mail_hook.levels_for(c, subj, min_level="read")
        for addr, lv in sorted(m_levels.items()):
            if addr not in caller_mail:
                continue
            mrow = mail_hook.row(c, addr)
            if not mrow:
                continue
            if mrow["kind"] == "personal" and actor != who.actor:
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
    except (sqlite3.OperationalError, LookupError, Problem):
        pass

    # Calendars (including group grants, never exposing another human's personal calendar)
    calendars_out: list[dict[str, Any]] = []
    try:
        crows: list[tuple[str, str, str, str, str]] = []
        if kind == "person":
            pid = H.actor_id(actor)
            for row in c.execute(
                "SELECT id, name, owner_type FROM calendars WHERE owner_type='human' AND owner_id=?", (pid,)
            ):
                crows.append((row["id"], row["name"], row["owner_type"], "read_write", "Own calendar"))
            for row in c.execute(
                "SELECT c.id, c.name, c.owner_type, ca.level FROM calendars c "
                "JOIN calendar_accesses ca ON ca.calendar_id=c.id "
                "WHERE ca.grantee_type='human' AND ca.grantee_id=?",
                (pid,),
            ):
                crows.append((row["id"], row["name"], row["owner_type"], row["level"], "Shared calendar grant"))
        else:
            bid = H.actor_id(actor)
            for row in c.execute(
                "SELECT id, name, owner_type FROM calendars WHERE owner_type='bot' AND owner_id=?", (bid,)
            ):
                crows.append((row["id"], row["name"], row["owner_type"], "read_write", "Own calendar"))
            for row in c.execute(
                "SELECT c.id, c.name, c.owner_type, ca.level FROM calendars c "
                "JOIN calendar_accesses ca ON ca.calendar_id=c.id "
                "WHERE ca.grantee_type='bot' AND ca.grantee_id=?",
                (bid,),
            ):
                crows.append((row["id"], row["name"], row["owner_type"], row["level"], "Shared calendar grant"))
        if subj_groups:
            marks = ",".join("?" * len(subj_groups))
            for row in c.execute(
                "SELECT c.id, c.name, c.owner_type, ca.level FROM calendars c "
                "JOIN calendar_accesses ca ON ca.calendar_id=c.id "
                f"WHERE ca.grantee_type='group' AND ca.grantee_id IN ({marks})",
                subj_groups,
            ):
                crows.append((row["id"], row["name"], row["owner_type"], row["level"], "Group calendar grant"))
        seen_cals: set[str] = set()
        for cid_cal, cname, ctype, clevel, csrc in crows:
            if ctype == "human" and actor != who.actor:
                continue
            if cid_cal in seen_cals:
                continue
            seen_cals.add(cid_cal)
            calendars_out.append(
                {
                    "id": cid_cal,
                    "name": cname,
                    "owner_type": ctype,
                    "level": clevel,
                    "source": csrc,
                }
            )
    except sqlite3.OperationalError:
        pass

    return {
        "subject": _actor_summary(c, auth, actor, kind, meta, caller=who, **summary_kw),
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
    """Load and authorize a resource for `who`. Always raises canonical 404 if missing or unreadable."""
    auth.domain(who)
    if kind not in RESOURCE_KINDS:
        raise Problem("validation", f"Unknown resource kind: {kind}. Expected one of {', '.join(RESOURCE_KINDS)}", 422)
    ident = str(ident or "").strip()
    if not ident:
        raise _not_found()
    admins = credential_admins(c, settings)

    if kind == "bot":
        raw_slug = ident.removeprefix("bot:")
        brow = _bot_row(c, raw_slug)
        if not brow:
            raise _not_found()
        caller_lv = TA.levels_for(c, who, H.bot_actor(brow["id"]), auth=auth)
        if not caller_lv["see"]:
            raise _not_found()
        doc = BA.document(brow.get("access"))
        return {
            "kind": "bot",
            "id": brow["id"],
            "title": brow.get("display_name") or brow.get("slug") or brow["id"],
            "mode": _bot_mode(doc),
            "summary": f"Bot ({_bot_mode(doc)})",
            "row": brow,
            "doc": doc,
            "caller_can_list_others": bool(caller_lv["read"] and not _is_support(who)),
            "deep_link": f"/team/{brow['id']}",
        }

    if kind == "task":
        try:
            trow = auth.task(c, who, ident)
        except Problem:
            raise _not_found() from None
        private = bool(H.task_private(c, trow))
        return {
            "kind": "task",
            "id": trow["id"],
            "title": trow.get("title") or trow["id"],
            "mode": "private" if private else "everyone",
            "summary": "Private task" if private else "Company task",
            "row": trow,
            "private": private,
            "caller_can_list_others": not _is_support(who),
            "deep_link": f"/task/{trow['id']}",
        }

    if kind == "thread":
        trow = threads.thread_row(c, ident)
        if not trow or not threads.readable(c, threads.viewer(auth, who), trow):
            raise _not_found()
        aud = str(trow.get("audience") or "private")
        return {
            "kind": "thread",
            "id": trow["id"],
            "title": trow.get("subject") or trow.get("title") or trow["id"],
            "mode": aud,
            "summary": f"Thread ({aud})",
            "row": trow,
            "caller_can_list_others": not _is_support(who),
            "deep_link": f"/threads/{trow['id']}",
        }

    if kind == "page":
        prow_raw = c.execute(f"{_PAGE_JOIN_SELECT} WHERE p.file_id=? AND f.state<>'deleted'", (ident,)).fetchone()
        if not prow_raw:
            raise _not_found()
        prow = dict(prow_raw)
        if not files.file_visible(c, auth, who, prow, {}):
            raise _not_found()
        restricted = prow.get("audience") is not None or ident in files.restricted_pages(c)
        caller_manages = bool(not _is_support(who) and pages.may_manage(c, auth, who, prow))
        return {
            "kind": "page",
            "id": prow["id"],
            "title": prow.get("title") or prow["id"],
            "mode": "listed" if restricted else "everyone",
            "summary": "Restricted page" if restricted else "Company page",
            "row": prow,
            "restricted": restricted,
            "caller_can_list_others": caller_manages,
            "deep_link": f"/library/pages?file={prow['id']}",
        }

    if kind == "credential":
        crow_raw = c.execute(f"SELECT {_CRED_COLS} FROM credentials WHERE id=?", (ident,)).fetchone()
        if not crow_raw or not _caller_can_see_credential(c, who, ident, admins):
            raise _not_found()
        crow = dict(crow_raw)
        caller_full = bool(
            (not _is_support(who) and not _is_delegated(who) and Creds.administrator(c, who, admins))
            or Creds.creator(c, who, ident)
        )
        caller_granted_subjects = (
            set()
            if caller_full
            else {
                r[0]
                for r in c.execute(
                    "SELECT subject FROM credential_grants WHERE credential_id=? AND revoked_at IS NULL AND granted_by=?",
                    (ident, who.actor),
                )
            }
        )
        return {
            "kind": "credential",
            "id": crow["id"],
            "title": crow["name"],
            "mode": "personal" if crow.get("holder") else "listed",
            "summary": f"Credential ({crow['kind']})",
            "row": crow,
            "caller_can_list_others": caller_full,
            "caller_granted_subjects": caller_granted_subjects,
            "deep_link": "/library/tools",
        }

    if kind == "repo":
        org = Repos._owner(c, getattr(settings, "github_owner", ""))
        normalized = github_app.repo_of(ident, org) or ident
        rrow_raw = c.execute(
            "SELECT id, full_name, enabled, bot_repo FROM repositories "
            "WHERE lower(full_name)=lower(?) OR lower(full_name)=lower(?)",
            (normalized, ident),
        ).fetchone()
        if not rrow_raw:
            raise _not_found()
        rrow = dict(rrow_raw)
        if not _caller_can_see_repo(c, auth, who, rrow, org):
            raise _not_found()
        return {
            "kind": "repo",
            "id": rrow["full_name"],
            "title": rrow["full_name"],
            "mode": "team" if rrow.get("enabled") else "restricted",
            "summary": "Enabled team repository" if rrow.get("enabled") else "Repository (disabled)",
            "row": rrow,
            "org": org,
            "caller_can_list_others": bool(who.role != "bot" and not _is_support(who)),
            "deep_link": "/library/tools",
        }

    if kind == "tool":
        trow = _tool_row_or_none(c, ident)
        if not trow or not api_tools.visible(c, who, trow, admins, auth):
            raise _not_found()
        aud = api_tools.audience_of(trow)
        mode = "everyone" if (aud is None or aud.get("everyone")) else "listed"
        caller_full = bool(
            not _is_support(who)
            and not _is_delegated(who)
            and (Creds.administrator(c, who, admins) or api_tools.tools_reader(c, who))
        )
        caller_granted_subjects = (
            set()
            if caller_full
            else {
                r[0]
                for r in c.execute(
                    "SELECT g.subject FROM credential_grants g JOIN credentials k ON k.id=g.credential_id "
                    "WHERE k.tool_id=? AND g.revoked_at IS NULL AND g.granted_by=?",
                    (trow["id"], who.actor),
                )
            }
        )
        tool_prefix = "website:" if trow.get("kind") == "website" else "api:"
        return {
            "kind": "tool",
            "id": trow["id"],
            "title": trow["name"],
            "mode": mode,
            "summary": f"Tool ({trow.get('kind') or 'api'}, {mode})",
            "row": trow,
            "caller_can_list_others": caller_full,
            "caller_granted_subjects": caller_granted_subjects,
            "deep_link": f"/library/tools?tool={tool_prefix}{trow['id']}",
        }

    if kind == "group":
        gid = ident.removeprefix("group:")
        roster = views.roster(c, shared=True)
        group = (roster.get("org_groups") or {}).get(gid)
        if not group:
            raise _not_found()
        caller_lv = TA.levels_for(c, who, f"group:{gid}", auth=auth)
        if not caller_lv["see"]:
            raise _not_found()
        stored = TA.stored_rows(c, "group").get(("group", gid))
        doc = TA._complete(stored["access"] if stored else None, "group", gid)
        mode = _group_mode(gid, doc)
        return {
            "kind": "group",
            "id": gid,
            "title": group.get("name") or gid,
            "mode": mode,
            "summary": f"Group ({mode})",
            "row": group,
            "doc": doc,
            "caller_can_list_others": bool(caller_lv["read"] and not _is_support(who)),
            "deep_link": f"/alignment?team={quote(gid, safe='')}",
        }

    # meeting (recorded or live)
    if _is_support(who):
        raise _not_found()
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
            "caller_can_list_others": True,
            "deep_link": "/calendar",
        }
    live_raw = c.execute(
        f"SELECT {_LIVE_MEETING_COLS} FROM live_meetings WHERE id=? AND discarded_at IS NULL", (ident,)
    ).fetchone()
    if live_raw:
        live = dict(live_raw)
        if _sees_live_meeting(c, who, live):
            return {
                "kind": "meeting",
                "id": live["id"],
                "title": live.get("title") or live["id"],
                "mode": live.get("visibility") or "private",
                "summary": f"Live meeting ({live.get('visibility') or 'private'})",
                "record": None,
                "live": live,
                "caller_can_list_others": True,
                "deep_link": "/calendar",
            }
    raise _not_found()


def _evaluate_actor_on_resource(
    c: Any,
    auth: Auth,
    settings: Any,
    subj: Identity,
    res: dict[str, Any],
    *,
    action: str | None = None,
    admins: Any = None,
    repos_reads: Any = None,
    roster: dict[str, Any] | None = None,
    entries: dict[str, Any] | None = None,
    archived: set[str] | None = None,
    precomputed_levels: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Compute `{see, read, write, manage, source, chain_browser_only}` for `subj` on `res` (and specific `action`)."""
    kind = res["kind"]
    actor = subj.actor
    if admins is None:
        admins = credential_admins(c, settings)

    if kind == "bot":
        brow = res["row"]
        doc = res["doc"]
        lv = precomputed_levels or TA.levels_for(c, subj, H.bot_actor(brow["id"]), auth=auth)
        target_action = action or ("read" if lv["read"] else ("write" if lv["write"] else "see"))
        src, chain_only = _bot_action_source(
            c, auth, subj, brow, doc, lv, target_action, roster=roster, entries=entries, archived=archived
        )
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
        can_manage = bool(
            can_read
            and (
                party
                or _is_owner_or_admin(auth, subj)
                or task_rights.participant(c, actor, trow)
                or task_rights.pipeline_head(c, actor, trow)
                or task_rights.mover(c, actor, trow)
            )
        )
        can_write = bool(can_read and not getattr(subj, "view", ""))
        if can_write and actor.startswith("bot:") and not party:
            owner_actor = str(trow.get("owner_id") or "")
            if owner_actor.startswith("bot:") and owner_actor != actor:
                can_write = bool(auth.bot_access(c, subj, H.actor_id(owner_actor))["write"])
        check_action = action or "read"
        allowed_here = {"see": can_read, "read": can_read, "write": can_write, "manage": can_manage}[check_action]
        chain_only = False
        if not allowed_here:
            source = "Not granted"
        elif check_action == "manage":
            if party:
                source = "Task participant"
            elif _is_owner_or_admin(auth, subj):
                source = "Owner/Admin"
            elif task_rights.pipeline_head(c, actor, trow):
                source = "Pipeline manager"
            elif task_rights.mover(c, actor, trow):
                source = "Task mover"
            else:
                source = CHAIN_BROWSER_ONLY
                chain_only = True
        elif party:
            source = "Task participant"
        elif res["private"]:
            if actor in set(H.reader_actors(c, trow)):
                source = "Explicit reader"
            elif _is_owner_or_admin(auth, subj):
                source = "Owner/Admin"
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
        check_action = action or "read"
        allowed_here = {"see": can_read, "read": can_read, "write": can_write, "manage": can_manage}[check_action]
        chain_only = False
        if not allowed_here:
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
                if _is_owner_or_admin(auth, subj):
                    source = "Owner/Admin"
                elif (
                    owner
                    and owner != actor
                    and org_chain.is_above(
                        c, actor, owner, roster=roster, entries=entries, archived=archived, bare_people=True
                    )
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
        can_write = bool(can_read and page_links.may_write(c, auth, subj, prow))
        check_action = action or "read"
        allowed_here = {"see": can_read, "read": can_read, "write": can_write, "manage": can_manage}[check_action]
        chain_only = False
        if not allowed_here:
            source = "Not granted"
        elif check_action == "manage":
            source = "Owner/Admin" if _is_owner_or_admin(auth, subj) else "Page maintainer"
        elif check_action == "write":
            source = "Page maintainer" if can_manage else "Page writer"
        elif res["restricted"]:
            if can_manage:
                if (
                    not _is_owner_or_admin(auth, subj)
                    and actor != H.bot_actor(prow["bot_id"])
                    and org_chain.is_above(
                        c,
                        actor,
                        H.bot_actor(prow["bot_id"]),
                        roster=roster,
                        entries=entries,
                        archived=archived,
                        bare_people=True,
                    )
                ):
                    source = CHAIN_BROWSER_ONLY
                    chain_only = True
                else:
                    source = "Page maintainer"
            else:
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
        group_grant = None
        if grant is None and crow.get("kind") == "login":
            for gid in _actor_groups(c, actor, roster, entries):
                g_hit = Creds.effective_grant(c, cid, f"group:{gid}")
                if g_hit is not None:
                    group_grant = g_hit
                    break
        is_holder = bool(crow.get("holder") and crow["holder"] == actor)
        default_read_hit = actor.startswith("bot:") and grant is None and cid in Creds.granted(c, actor)
        is_admin = bool(not _is_support(subj) and not _is_delegated(subj) and Creds.administrator(c, subj, admins))
        is_creator = bool(Creds.creator(c, subj, cid))
        can_manage = is_admin or is_creator or is_holder
        can_read = bool(grant is not None or group_grant is not None or default_read_hit or can_manage)
        can_write = bool(
            (grant is not None and str(grant["access_level"] or "read_write") == "read_write")
            or group_grant is not None
            or can_manage
        )
        check_action = action or "read"
        allowed_here = {"see": can_read, "read": can_read, "write": can_write, "manage": can_manage}[check_action]
        if not allowed_here:
            source = "Not granted"
        elif is_holder:
            source = "Account holder"
        elif check_action == "manage":
            source = "Credential creator" if is_creator else "Credential admin"
        elif grant is not None:
            source = "Direct grant"
        elif group_grant is not None:
            source = "Group grant"
        elif default_read_hit:
            source = "Everyone can read"
        elif is_creator:
            source = "Credential creator"
        else:
            source = "Credential admin"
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
            can_write = lvl == "write"
            check_action = action or "read"
            allowed_here = {"see": True, "read": True, "write": can_write, "manage": False}[check_action]
            return {
                "see": True,
                "read": True,
                "write": can_write,
                "manage": False,
                "source": f"Repo mode ({info.get('mode', 'own')})" if allowed_here else "Not granted",
                "chain_browser_only": False,
            }
        is_admin = _is_owner_or_admin(auth, subj)
        enabled = bool(rrow.get("enabled"))
        can_read = is_admin or enabled
        check_action = action or "read"
        allowed_here = {"see": can_read, "read": can_read, "write": is_admin, "manage": is_admin}[check_action]
        return {
            "see": can_read,
            "read": can_read,
            "write": is_admin,
            "manage": is_admin,
            "source": ("Owner/Admin" if is_admin else "Team repository") if allowed_here else "Not granted",
            "chain_browser_only": False,
        }

    if kind == "tool":
        trow = res["row"]
        if not api_tools.visible(c, subj, trow, admins, auth):
            return {
                "see": False,
                "read": False,
                "write": False,
                "manage": False,
                "source": "Tool hidden",
                "chain_browser_only": False,
            }
        can_manage = tool_access.may_change_access(
            c, subj, tool_access.tool(row=trow), "", tool_access.EDIT, admins=admins, auth=auth
        )
        subj_kind = "bot" if actor.startswith("bot:") else "person"
        level, source = _tool_level_and_source(
            c, actor, subj_kind, trow, actor_groups=_actor_groups(c, actor, roster, entries), can_manage=can_manage
        )
        can_read = level in ("read", "read_write") or can_manage
        can_write = level == "read_write" or can_manage
        check_action = action or ("read" if can_read else "see")
        allowed_here = {"see": True, "read": can_read, "write": can_write, "manage": can_manage}[check_action]
        return {
            "see": True,
            "read": can_read,
            "write": can_write,
            "manage": can_manage,
            "source": source if allowed_here else "Not granted",
            "chain_browser_only": False,
        }

    if kind == "group":
        gid = res["id"]
        lv = precomputed_levels or TA.levels_for(c, subj, f"group:{gid}", auth=auth)
        members = TA.group_member_actors(c, gid, roster, entries)
        check_action = action or ("read" if lv["read"] else "see")
        allowed_here = bool(lv[check_action])
        if not allowed_here:
            source = "Not granted"
        elif check_action == "manage":
            source = "Owner/Admin" if _is_owner_or_admin(auth, subj) else "Group lead"
        elif actor in members:
            source = "Group member"
        elif lv["manage"]:
            source = "Owner/Admin" if _is_owner_or_admin(auth, subj) else "Group lead"
        elif check_action in res["doc"] and res["doc"][check_action]["everyone"]:
            source = "Everyone"
        else:
            source = "Explicit audience"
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
        # `media.authorized` routes bots through `context_search.readable` (enforcing `metadata.private is False`
        # and attached-bot checks) and humans through live attendee/team/owner rules.
        try:
            media.authorized(c, subj, rec["id"])
            can_read = True
        except Problem:
            can_read = False
        can_manage = bool(can_read and actor.startswith("human:") and media.may_write(subj, rec))
        check_action = action or "read"
        allowed_here = {"see": can_read, "read": can_read, "write": can_manage, "manage": can_manage}[check_action]
        team_for_subject = res["mode"] == "team" and (
            actor.startswith("human:") or (rec.get("metadata") or {}).get("private") is False
        )
        source = (
            ("Meeting owner/editor" if can_manage else ("Team meeting" if team_for_subject else "Meeting participant"))
            if allowed_here
            else "Not granted"
        )
        return {
            "see": can_read,
            "read": can_read,
            "write": can_manage,
            "manage": can_manage,
            "source": source,
            "chain_browser_only": False,
        }
    # Live meeting: connector-only manage (never Admin bypass)
    can_read = _sees_live_meeting(c, subj, live)
    is_connector = bool(can_read and live.get("owner_actor") == actor)
    check_action = action or "read"
    allowed_here = {"see": can_read, "read": can_read, "write": is_connector, "manage": is_connector}[check_action]
    source = ("Meeting host" if is_connector else "Meeting participant") if allowed_here else "Not granted"
    return {
        "see": can_read,
        "read": can_read,
        "write": is_connector,
        "manage": is_connector,
        "source": source,
        "chain_browser_only": False,
    }


def _resource_view(c: Any, auth: Auth, settings: Any, who: Identity, kind: str, ident: str) -> dict[str, Any]:
    res = _load_resource_for_caller(c, auth, settings, who, kind, ident)
    candidates = _visible_candidate_actors(c, auth, who)

    # Apply resource-specific grant-list visibility rules (Blocker 7 & Blocker 8) and restrict
    # non-direct-human callers (delegated, bot, MCP/token, Support) to their own row so they
    # cannot enumerate other actors' access via `/resource`.
    can_list_others = bool(res.get("caller_can_list_others", True))
    granted_by_caller: set[str] = res.get("caller_granted_subjects") or set()
    if not is_direct_human(who):
        candidates = [(a, k, n) for a, k, n in candidates if a == who.actor]
    elif not can_list_others:
        candidates = [(a, k, n) for a, k, n in candidates if a == who.actor or a in granted_by_caller]

    admins = credential_admins(c, settings)
    roster = views.roster(c, shared=True)
    org_entries = G._configs(c)
    archived = set(G._archived(c))
    bot_slugs = [H.actor_id(a) for a, k, _ in candidates if k == "bot"]
    repos_reads = Repos.Reads(c, bot_slugs) if kind == "repo" and bot_slugs else None
    if kind in ("credential", "tool"):
        Creds.prime_granted(c, [a for a, _, _ in candidates])

    entries: list[dict[str, Any]] = []
    truncated = False
    for actor, akind, name in candidates:
        try:
            subj = _subject_identity(c, auth, actor, caller=who)
        except Problem:
            continue
        ev = _evaluate_actor_on_resource(
            c,
            auth,
            settings,
            subj,
            res,
            admins=admins,
            repos_reads=repos_reads,
            roster=roster,
            entries=org_entries,
            archived=archived,
        )
        if any((ev["see"], ev["read"], ev["write"], ev["manage"])):
            if len(entries) >= RESOURCE_ENTRY_CAP:
                truncated = True
                break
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
    if truncated:
        out["truncated"] = True
    if res.get("deep_link"):
        out["deep_link"] = res["deep_link"]
    return out


def _explain_view(
    c: Any, auth: Auth, settings: Any, who: Identity, raw_actor: str, kind: str, ident: str, action: str
) -> dict[str, Any]:
    action_norm = str(action or "read").strip().lower()
    if action_norm not in ACTIONS:
        raise Problem("validation", f"Unknown action: {action}. Expected one of {', '.join(ACTIONS)}", 422)
    if kind not in RESOURCE_KINDS:
        raise Problem("validation", f"Unknown resource kind: {kind}. Expected one of {', '.join(RESOURCE_KINDS)}", 422)

    actor, _akind, _meta, _inspected_via, _subj_chain = _authorize_subject(c, auth, who, raw_actor)
    res = _load_resource_for_caller(c, auth, settings, who, kind, ident)
    # If caller cannot inspect other actors' grants on this resource, refuse explaining another actor with 404
    if actor != who.actor and not res.get("caller_can_list_others", True):
        granted_by_caller: set[str] = res.get("caller_granted_subjects") or set()
        if actor not in granted_by_caller:
            raise _not_found()

    subj = _subject_identity(c, auth, actor, caller=who)
    admins = credential_admins(c, settings)
    roster = views.roster(c, shared=True)
    org_entries = G._configs(c)
    archived = set(G._archived(c))
    ev = _evaluate_actor_on_resource(
        c,
        auth,
        settings,
        subj,
        res,
        action=action_norm,
        admins=admins,
        roster=roster,
        entries=org_entries,
        archived=archived,
    )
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


def _requests_view(c: Any, auth: Auth, settings: Any, vault: Any, who: Identity, limit: int = 50) -> dict[str, Any]:
    auth.domain(who)
    if _is_support(who) or not H._has_table(c, "access_requests"):
        return {"requests": [], "open_count": 0}
    admins = credential_admins(c, settings)
    org = Repos._owner(c, getattr(settings, "github_owner", ""))
    limit = max(1, min(int(limit or 50), 200))
    delegated = _is_delegated(who)
    principals = task_privacy.actor(who)
    chunk_size = max(limit * 2, 100)

    req_cols = (
        "id, subject, resource_type, resource_id, resource_name, level, kind, reason, "
        "requested_by, task_id, state, auto_approved, approvers, cards, repeats, resolved_by, "
        "resolved_via, created_at, resolved_at"
    )

    bot_read_cache: dict[str, bool] = {}
    tool_vis_cache: dict[str, bool] = {}
    repo_vis_cache: dict[str, bool] = {}
    task_read_cache: dict[str, bool] = {}

    def _bot_readable(slug: str) -> bool:
        if slug not in bot_read_cache:
            bot_read_cache[slug] = bool(auth.bot_access(c, who, slug)["read"])
        return bot_read_cache[slug]

    def _resource_visible(rtype: str, rid: str) -> bool:
        if rtype == AR.TOOL:
            if rid not in tool_vis_cache:
                trow = _tool_row_or_none(c, rid)
                tool_vis_cache[rid] = trow is None or bool(api_tools.visible(c, who, trow, admins, auth))
            return tool_vis_cache[rid]
        if rtype == AR.REPOSITORY:
            key = rid.lower()
            if key not in repo_vis_cache:
                rrow_raw = c.execute(
                    "SELECT id, full_name, enabled, bot_repo FROM repositories WHERE lower(full_name)=lower(?)",
                    (rid,),
                ).fetchone()
                repo_vis_cache[key] = rrow_raw is None or _caller_can_see_repo(c, auth, who, dict(rrow_raw), org)
            return repo_vis_cache[key]
        return True

    def _can_read_request_task(tid: str) -> bool:
        if tid not in task_read_cache:
            task_row = H.task(c, tid)
            task_read_cache[tid] = task_row is None or bool(H.task_private_readable(c, principals, task_row))
        return task_read_cache[tid]

    items: list[dict[str, Any]] = []
    open_count = 0

    def _process_row(found: Any) -> bool:
        nonlocal open_count
        r = dict(found)
        subj = str(r["subject"] or "")
        approvers: list[str] = []
        cards_map: dict[str, Any] = {}
        try:
            approvers = json.loads(r["approvers"] or "[]")
        except ValueError:
            approvers = []
        try:
            cards_map = json.loads(r["cards"] or "{}")
        except ValueError:
            cards_map = {}

        # Cheap recipient/party checks BEFORE `may_unblock` / `bot_access` / resource queries
        is_recipient = who.actor in approvers or who.actor in cards_map
        is_party = r["requested_by"] == who.actor or subj == who.actor
        if delegated:
            if not is_party:
                return False
            live_unblock = False
        else:
            needs_unblock_flag = r["state"] == "open" or (r["state"] == "granted" and bool(r["auto_approved"]))
            if is_recipient or is_party:
                live_unblock = bool(
                    needs_unblock_flag and vault is not None and AR.may_unblock(c, who, r, vault, auth, for_grant=False)
                )
            else:
                live_unblock = bool(vault is not None and AR.may_unblock(c, who, r, vault, auth, for_grant=False))
                if not live_unblock:
                    return False

        if subj.startswith("bot:") and not _bot_readable(H.actor_id(subj)):
            return False
        if not _resource_visible(str(r["resource_type"] or ""), str(r["resource_id"] or "")):
            return False

        if r["state"] == "open":
            open_count += 1
        if len(items) >= limit:
            return True

        # Redact private-task reason unless caller is direct recipient/party or may read the task
        reason_out = r["reason"] or ""
        if reason_out and r.get("task_id") and not (is_recipient or is_party):
            if not _can_read_request_task(str(r["task_id"])):
                reason_out = ""

        if r["resource_type"] == AR.TOOL:
            can_grant_full = bool(
                r["state"] == "open" and vault is not None and AR.may_unblock(c, who, r, vault, auth, for_grant=True)
            )
            can_decide = can_grant_full
            can_grant_read_only = bool(
                r["state"] == "open"
                and r["level"] == "read_write"
                and vault is not None
                and AR.may_unblock(c, who, r, vault, auth, for_grant=True, level="read")
            )
        else:
            can_decide = r["state"] == "open" and live_unblock
            can_grant_read_only = bool(can_decide and r["level"] == "read_write")
        can_take_back = bool(r["state"] == "granted" and r["auto_approved"] and live_unblock)
        bot_info = H.bot(c, H.actor_id(subj)) if subj.startswith("bot:") else None
        subj_name = (bot_info.get("display_name") or bot_info.get("slug")) if bot_info else subj
        items.append(
            {
                "id": r["id"],
                "subject": subj,
                "subject_name": subj_name or subj,
                "resource_type": r["resource_type"],
                "resource_id": r["resource_id"],
                "resource_name": r["resource_name"] or r["resource_id"],
                "level": r["level"],
                "reason": reason_out,
                "requested_by": r["requested_by"],
                "state": r["state"],
                "auto_approved": bool(r["auto_approved"]),
                "created_at": r["created_at"],
                "resolved_at": r["resolved_at"],
                "resolved_by": r["resolved_by"],
                "can_decide": can_decide,
                "can_grant_read_only": can_grant_read_only,
                "can_take_back": can_take_back,
            }
        )
        return True

    # Phase 1: chunked scan of open requests (keeps `open_count` exact without unbounded memory)
    offset = 0
    while True:
        chunk = c.execute(
            f"SELECT {req_cols} FROM access_requests WHERE state='open' ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (chunk_size, offset),
        ).fetchall()
        if not chunk:
            break
        for found in chunk:
            _process_row(found)
        if len(chunk) < chunk_size:
            break
        offset += chunk_size

    # Phase 2: chunked scan of resolved requests — stop early as soon as `limit` visible rows are collected
    offset = 0
    while len(items) < limit:
        chunk = c.execute(
            f"SELECT {req_cols} FROM access_requests WHERE state!='open' ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (chunk_size, offset),
        ).fetchall()
        if not chunk:
            break
        for found in chunk:
            _process_row(found)
            if len(items) >= limit:
                break
        if len(chunk) < chunk_size:
            break
        offset += chunk_size

    return {"requests": items, "open_count": open_count}


def _rules_view(c: Any, auth: Auth, settings: Any, who: Identity) -> dict[str, Any]:
    auth.domain(who)
    if who.role not in ("owner", "human") or _is_support(who) or _is_delegated(who):
        raise Problem("forbidden", "Only signed-in teammates can view company permission rules", 403)
    role = auth.company_role(who)
    access_cfg = Access.load_access(c, settings)
    return {
        "you": role,
        "can_edit_all": role == "owner",
        "can_edit_admin_rules": role in ("owner", "admin"),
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
        responses={"404": error("Actor not found or outside the caller's inspection scope")},
    ),
)
def permissions_me(request: Request, deps: Injected):
    who = request.state.identity
    with deps.store.read_transaction() as c:
        return _subject_view(c, deps.auth, deps.settings, who, "me")


@router.get(
    "/api/v2/permissions/subject/{actor}",
    **api_v2(
        "Permissions",
        "getSubjectPermissions",
        "Inspect what an actor can see, access, and manage (self, org-chart subordinates for direct human browser sessions, or Owner/Admin; 404 for unseen or out-of-scope actors).",
        PermissionsSubjectView,
        responses={"404": error("Actor not found or outside the caller's inspection scope")},
    ),
)
def permissions_subject(request: Request, actor: str, deps: Injected):
    who = request.state.identity
    with deps.store.read_transaction() as c:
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
    with deps.store.read_transaction() as c:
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
    with deps.store.read_transaction() as c:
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
    vault = getattr(request.app.state, "vault", None)
    with deps.store.read_transaction() as c:
        return _requests_view(c, deps.auth, deps.settings, vault, who, limit=limit)


@router.get(
    "/api/v2/permissions/rules",
    **api_v2(
        "Permissions",
        "getPermissionRules",
        "Company permission rules and defaults visible to signed-in teammates, with edit capabilities for the caller.",
        PermissionsRulesView,
        responses={"403": error("Only signed-in teammates can view company permission rules")},
    ),
)
def permissions_rules(request: Request, deps: Injected):
    who = request.state.identity
    with deps.store.read_transaction() as c:
        return _rules_view(c, deps.auth, deps.settings, who)
