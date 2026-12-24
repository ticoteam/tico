# pyright: strict
"""Access requests: a bot asks for a level on something that already exists, a Tools tool or a GitHub repository, and
the request reaches a person only when a person must decide.

A bot asks for itself (`tico access request <resource> --level read|read_write --why ...`); Agent Ops, the Tools page's
owner and any person or their agent ask for a bot (`--for <bot>`). The answer, in order:
- The bot already has that level (a grant, Everyone can read, a repository it reaches): answered at once, nothing kept.
- An open request for the same bot, resource and level: the repeat counts on it and notifies nobody again. A task that
  asks again waits on the same request; when nobody asked can read that task, those who can grant it and read it (and
  the task that first asked) get a card too (`_reach_reader`).
- Read on a resource whose Read is enforceable is granted at once (`auto_approved`), with an audit event and a notice
  card to the resource's connector, who can take it back in one tap: a Tools tool that every bot could read by default
  (`default_read.enforceable`, Everyone can read on, not Only listed), and a repository the team ticked that is not a
  bot's own. With the team rule `repository_write_when_asked` on, Write on such a repository too, never its workflows
  (`_auto_repository`). Other writes, a tool whose switch is off, Only listed tools, a tool whose Read cannot be held
  to reads (database URLs, SSH keys, files on computers) and bot repositories always ask.
- Otherwise one card per person who can unblock it (`tool_access.may_change_access` for a tool; the Owner and the
  admins for a repository, the Owner alone for a built-in bot; with the team rule `bot_owners_give_access` on, whoever
  manages the bot too, for a repository in use or a tool they can see: `Auth.gives_access`), the resource's connector
  first, each in their chat with the Tools page's owner (Agent Ops when there is none). The bot's own owners come first,
  and with that rule on the people above it on the org chart with them (`_first_asked`): when any of them can finish it
  (`_finishes`), only they are asked. The first to Grant or Decline resolves it; every other copy of the card shows it
  resolved and asks nothing.

A request closes itself the moment the access exists, however it was given: its card, the Tools page, the Tools Owner,
the API, Everyone can read turning on, a repository change (`settled`, called from those writes, and the hourly
`sweep`). The task the request was made on waits on it (backend/reconnects.py, key `access:...`) and is woken once
when it closes; a decline wakes it with that. `kind` tags each request (`tool_read`, `tool_write`, `repository_read`,
`repository_write`) for the counts the Tools Owner's weekly review reads (`stats`).

The sweep also closes old free-text access tasks ("Give Sentry Triage read access to gotidy") once it can tie one to
one bot, one level and resources that each exist, and that access exists now (`reconcile_tasks`); anything it cannot
tie with certainty stays as it is.

Cards live in their message's refs (`card: access_request`), minted only here (key_grants.MINTING): a client's message
that carries one is refused (hubdb.check_message_refs).
"""

import contextvars
import json
import re
import statistics
import sqlite3
from contextlib import AbstractContextManager

from fastapi import Request
from pydantic import Field

from . import api_routing, key_grants, read_cache, row_clock, team_rules
from typing import TYPE_CHECKING, Any, cast

from .deps import Deps, Injected
from .models import ID, Contract
from .store import H as _H
from .store import Problem as _Problem

if TYPE_CHECKING:
    from .credentials import Vault

# The store and the modules used below are not strictly typed: they are used through Any here (as key_grants.py does).
H: Any = _H
Problem: Any = _Problem
Row = dict[str, Any]


def _mod(name: str) -> Any:
    """A neighbour module, imported when used (most import much of the backend) and typed as Any at the door."""
    # Every name is a literal import: a computed import would make this module, and every module that imports it, depend
    # on the whole backend in the PR test selection (scripts/pr_checks.py DependencyMap).
    if name == "api_tools":
        from . import api_tools as found
    elif name == "auth":
        from . import auth as found
    elif name == "bot_access":
        from . import bot_access as found
    elif name == "credentials":
        from . import credentials as found
    elif name == "default_read":
        from . import default_read as found
    elif name == "events":
        from . import events as found
    elif name == "files":
        from . import files as found
    elif name == "groups":
        from . import groups as found
    elif name == "page_links":
        from . import page_links as found
    elif name == "page_owners":
        from . import page_owners as found
    elif name == "pages":
        from . import pages as found
    elif name == "people":
        from . import people as found
    elif name == "reconnects":
        from . import reconnects as found
    elif name == "repositories":
        from . import repositories as found
    elif name == "threads":
        from . import threads as found
    elif name == "tool_access":
        from . import tool_access as found
    elif name == "views":
        from . import views as found
    else:
        raise ValueError(name)
    return found


CARD = "access_request"
TOOL, REPOSITORY, PAGE = "tool", "repository", "page"
LEVELS = key_grants.LEVELS  # read: Read, read_write: Read and write
RANK = {"read": 1, "read_write": 2}
MAX_APPROVERS = 10
MAX_REASON = 300
WAIT = "access"  # the reconnect service a task waits on
# Set while a write closes requests by a known path (the card's own Grant): `resolved_via` says so.
VIA: contextvars.ContextVar[str] = contextvars.ContextVar("access_request_via", default="")
# Set while a level change is half made (api_tools.set_level grants, then sets the grant's level): nothing is settled
# until it is whole.
DEFERRED: contextvars.ContextVar[bool] = contextvars.ContextVar("access_request_deferred", default=False)


class AccessGrantBody(Contract):
    # Read only: Grant on a request for Read and write gives Read alone.
    level: str | None = Field(default=None, pattern=r"^read$")


class AccessRequestBody(Contract):
    resource: str = Field(min_length=1, max_length=300)
    level: str = Field(default="read", pattern=r"^(read|read_write|write)$")
    for_bot: ID | None = None
    why: str = Field(default="", max_length=MAX_REASON)
    task: ID | None = None


def _present(c: Any) -> Any:
    return H._has_table(c, "access_requests")


def _kind(resource_type: Any, level: Any) -> Any:
    return f"{resource_type}_{'read' if level == 'read' else 'write'}"


def _key(row: Any) -> Any:
    """The task wait's key: one per bot, resource and level."""
    return f"access:{H.actor_id(row['subject'])}:{row['resource_type']}:{row['resource_id']}:{row['level']}"


def _bot_name(c: Any, subject: Any) -> Any:
    bot: Row = H.bot(c, H.actor_id(subject)) or {}
    return bot.get("display_name") or bot.get("slug") or H.actor_id(subject)


def _label(row: Any) -> Any:
    return f"{row['resource_name']} · {LEVELS[row['level']]}"


def _org(c: Any) -> Any:
    row = c.execute("SELECT org FROM github_app WHERE id='app'").fetchone()
    return (row["org"] if row else "") or getattr(getattr(c, "settings", None), "github_owner", "") or ""


# ---------------------------------------------------------------------------------------------------- resources
def _tools(c: Any, ref: Any, by_id: Any, requestable: Any) -> Any:
    """The tools `ref` names among those `requestable` keeps (every Everyone tool, and an Only listed one only where
    the asker may see it), so a hidden tool never hides another of the same name and an answer never tells a hidden
    tool from no tool. `by_id` (`tool:<id>`): the tool with that id, else those with that name. A bare name: every
    tool with that name or id, so two called Sentry, or a tool whose id is `sentry` and another named Sentry, are
    choices rather than a guess."""
    wanted = str(ref or "").strip().removeprefix("api:")
    found = [
        row
        for row in c.execute("SELECT * FROM tools WHERE id=? OR lower(name)=lower(?) ORDER BY id", (wanted, wanted))
        if requestable(row)
    ]
    exact = [row for row in found if row["id"] == wanted] if by_id else []
    return exact or found


def _repository(c: Any, ref: Any) -> Any:
    """The team's repository by its full name, or by its short name when exactly one has it."""
    ref = str(ref or "").strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
    if not ref:
        return None
    if "/" in ref:
        return c.execute("SELECT * FROM repositories WHERE full_name=?", (ref,)).fetchone()
    rows = c.execute(
        "SELECT * FROM repositories WHERE lower(substr(full_name, instr(full_name, '/') + 1))=lower(?)", (ref,)
    ).fetchall()
    return rows[0] if len(rows) == 1 else None


# One request's page and repository, by name so `_prime_open` can answer them for every open request at once.
PAGE_ROWS_SQL = (
    "SELECT f.id, f.bot_id, f.scope, f.task_id, f.conversation_id, f.title, f.state, f.archived, p.audience, "
    "p.own_permissions, p.archived AS page_archived "
    "FROM pages p JOIN bot_files f ON f.id=p.file_id "
    "WHERE p.file_id %s AND f.state<>'deleted' AND p.archived=0 AND f.archived=0"
)
PAGE_ROW_SQL = PAGE_ROWS_SQL % "=?"
REPOSITORY_SQL = "SELECT * FROM repositories WHERE full_name=?"


def _page_row(c: Any, fid: Any) -> Any:
    """Active (non-deleted, non-archived) page joined with bot_files (columns required by files.file_visible), or None."""
    return read_cache.one(c, PAGE_ROW_SQL, (str(fid or ""),))


def _pages(c: Any, who: Any, ref: Any, by_id: bool, auth: Any) -> list[Any]:
    """Pages matching `ref` (by id or title) that `who` may see under canonical `files.file_visible`."""
    wanted = str(ref or "").strip()
    if not wanted or auth is None:
        return []
    files_mod = _mod("files")
    rows = c.execute(
        "SELECT f.id, f.bot_id, f.scope, f.task_id, f.conversation_id, f.title, f.state, f.archived, p.audience, "
        "p.own_permissions, p.archived AS page_archived "
        "FROM pages p JOIN bot_files f ON f.id=p.file_id "
        "WHERE f.state<>'deleted' AND p.archived=0 AND f.archived=0 AND (f.id=? OR lower(f.title)=lower(?)) "
        "ORDER BY f.id",
        (wanted, wanted),
    ).fetchall()
    cache: dict[Any, Any] = {}
    visible = [r for r in rows if files_mod.file_visible(c, auth, who, r, cache)]
    if by_id:
        exact = [r for r in visible if str(r["id"]) == wanted]
        if exact:
            return exact
    return visible


def _page_subject_can_open(c: Any, page: Any, subject: str, auth: Any = None) -> bool:
    """Whether `subject` can effectively open `page` under canonical `files.file_visible` rules (audience, scope,
    private task, blob/attempt privacy). Uses `Auth.read_policy(c)` when called without a request `auth`."""
    auth_mod = _mod("auth")
    if auth is None:
        auth = auth_mod.Auth.read_policy(c)
    kind, _, _ident = str(subject or "").partition(":")
    if kind == "bot":
        subj = auth_mod.Identity(subject, "bot")
    elif kind == "human":
        try:
            subj = auth.identity_for_actor(c, subject)
        except (Problem, AttributeError):
            from . import teammate_access

            subj = teammate_access._viewer_for(c, subject)
            if subj is None:
                return False
    else:
        return False
    return bool(_mod("files").file_visible(c, auth, subj, page, {}))


def _page_subject_reads(c: Any, page: Any, subject: str) -> bool:
    """Whether `subject` (bot:<id> or human:<id>) is in `page`'s audience (or its maintainer bot)."""
    kind, _, ident = str(subject or "").partition(":")
    if kind == "bot" and ident == str(page["bot_id"]):
        return True
    if page["audience"] is None:
        return True
    aud: Row = H._json(page["audience"], {}) or {}
    if aud.get("everyone"):
        return True
    if kind == "bot" and ident in (aud.get("bots") or ()):
        return True
    if kind == "human" and ident in (aud.get("people") or ()):
        return True
    teams = set(aud.get("teams") or ())
    if not teams:
        return False
    V = _mod("views")
    P = _mod("people")
    roster = V.roster(c, shared=True)
    if kind == "bot":
        cfg = c.execute("SELECT team FROM bot_config WHERE bot=?", (ident,)).fetchone()
        team = (cfg["team"] if cfg else None) or P.team_of(ident, V.entries(c, ""), roster) or ""
    elif kind == "human":
        team = (P.person(ident, roster) or {}).get("team") or ""
    else:
        return False
    chain = P.group_chain(team, roster) or ([team] if team else [])
    return bool(set(chain) & teams)


def resource(c: Any, who: Any, ref: Any, admins: Any = (), auth: Any = None) -> Any:
    """(resource_type, id, name, row) for `tool:<id or name>`, `repo:<owner/name>`, `page:<id or title>`,
    or a bare name (a tool first, then a repository, then a page). An Only listed tool the asker may not see is
    answered as if it did not exist."""
    api_tools = _mod("api_tools")

    text = str(ref or "").strip()
    prefix, colon, rest = text.partition(":")
    kind = (
        prefix.lower()
        if colon and prefix.lower() in ("tool", "api", "repo", "repository", "github", "page", "pages")
        else ""
    )
    name = rest.strip() if kind else text
    if kind in ("", "tool", "api"):

        def requestable(row: Any) -> bool:
            # Asking is for access one lacks, so an Everyone tool counts though its Tools list shows it only to holders.
            if kind == "api" and api_tools.kind_of(row) != "api":
                return False  # `api:<name>` names an API tool
            return row["audience"] is None or bool(api_tools.visible(c, who, row, admins, auth))

        named = _tools(c, name, kind != "", requestable)
        if len(named) > 1:
            choices = [{"resource": "tool:" + str(row["id"]), "name": str(row["name"])} for row in named]
            raise Problem(
                "ambiguous",
                f"Several tools are named {name}: ask again for one of "
                + ", ".join(choice["resource"] for choice in choices),
                409,
                extra={"choices": choices},
            )
        if named:
            row = named[0]
            if api_tools.kind_of(row) != "api":
                raise Problem("resource", f"{row['name']} is a website tool: ask for its account in Tools", 422)
            return TOOL, str(row["id"]), str(row["name"]), row
    if kind in ("", "repo", "repository", "github"):
        row = _repository(c, name)
        if row is not None:
            return REPOSITORY, str(row["full_name"]), str(row["full_name"]), row
    if kind in ("", "page", "pages"):
        found_pages = _pages(c, who, name, kind != "", auth)
        if len(found_pages) > 1:
            choices = [{"resource": "page:" + str(r["id"]), "name": str(r["title"] or r["id"])} for r in found_pages]
            raise Problem(
                "ambiguous",
                f"Several pages are named {name}: ask again for one of "
                + ", ".join(choice["resource"] for choice in choices),
                409,
                extra={"choices": choices},
            )
        if found_pages:
            row = found_pages[0]
            return PAGE, str(row["id"]), str(row["title"] or row["id"]), row
    raise Problem(
        "not_found", f"No tool, repository or page named {name or '(none)'}: `tico tool index` lists the tools", 404
    )


def _level_of(c: Any, row: Any, auth: Any = None) -> Any:
    """The level the subject holds on the request's resource now: read, read_write or None."""
    subject = row["subject"]
    if row["resource_type"] == TOOL:
        api_tools = _mod("api_tools")

        if not c.execute("SELECT 1 FROM tools WHERE id=?", (row["resource_id"],)).fetchone():
            return None
        if not api_tools._templated(c, row["resource_id"]):
            return api_tools.subject_level(c, row["resource_id"], subject)
        # A tool with a template works only with every variable: its level is the lowest one held across them.
        envs = {
            str(k["env"])
            for k in c.execute(
                "SELECT env FROM credentials WHERE tool_id=? AND ciphertext IS NOT NULL", (row["resource_id"],)
            )
        }
        by_env: dict[str, str] = {}
        for key, level in api_tools._held(c, row["resource_id"], api_tools.subject_of(c, subject)):
            env = str(key["env"])
            if RANK[level] > RANK.get(by_env.get(env, ""), 0):
                by_env[env] = level
        if not envs or envs - set(by_env):
            return None
        return min(by_env.values(), key=lambda lv: RANK[lv])
    if row["resource_type"] == PAGE:
        page = _page_row(c, row["resource_id"])
        if page is None or not _page_subject_can_open(c, page, subject, auth=auth):
            return None
        bot_id = H.actor_id(subject)
        can_write = str(page["bot_id"]) == str(bot_id) or bool(
            c.execute(
                "SELECT 1 FROM page_links WHERE page_id=? AND target=? AND role='writer'",
                (page["id"], subject),
            ).fetchone()
        )
        return "read_write" if can_write else "read"
    R = _mod("repositories")

    try:
        effective = R.access(c, H.actor_id(subject), _org(c))["effective"]
    except Problem:
        return None
    for r in effective:
        if r["full_name"].lower() == row["resource_id"].lower():
            return "read_write" if r["access"] == "write" else "read"
    return None


def has(c: Any, row: Any, auth: Any = None) -> Any:
    held = _level_of(c, row, auth=auth)
    return held is not None and RANK[held] >= RANK[row["level"]]


# ---------------------------------------------------------------------------------------------------- who decides
def _people(c: Any, auth: Any) -> Any:
    out: list[Any] = []
    for r in c.execute("SELECT id FROM humans ORDER BY name, id").fetchall():
        try:
            out.append(auth.identity_for_actor(c, "human:" + r["id"]))
        except Problem:
            continue
    return out


def _connector(c: Any, row: Any) -> Any:
    """Whoever connected the resource: the person who added the tool/repository, or the page maintainer's owner."""
    if row["resource_type"] == TOOL:
        found = c.execute("SELECT created_by FROM tools WHERE id=?", (row["resource_id"],)).fetchone()
    elif row["resource_type"] == PAGE:
        found = c.execute(
            "SELECT bc.owner_id FROM bot_files f JOIN bot_config bc ON bc.bot=f.bot_id WHERE f.id=?",
            (row["resource_id"],),
        ).fetchone()
    else:
        found = c.execute("SELECT added_by FROM repositories WHERE full_name=?", (row["resource_id"],)).fetchone()
    actor = str((found[0] if found else "") or "")
    if actor and not actor.startswith(("human:", "bot:")):
        actor = "human:" + actor
    return actor if actor.startswith("human:") else ""


def _bot_live(c: Any, subject: Any) -> bool:
    if not str(subject or "").startswith("bot:"):
        return True
    bot = H.bot(c, H.actor_id(subject))
    return bool(bot and bot.get("state") != "archived")


def _resource_exists(c: Any, row: Any) -> bool:
    if row["resource_type"] == TOOL:
        return _mod("api_tools")._tool(c, row["resource_id"]) is not None
    if row["resource_type"] == PAGE:
        return _page_row(c, row["resource_id"]) is not None
    return read_cache.one(c, REPOSITORY_SQL, (row["resource_id"],)) is not None


def _tool_grantable_by(c: Any, who: Any, tool_id: Any, subject: Any, level: Any, vault: Any, auth: Any) -> bool:
    """Whether `tool_id` currently has stored key(s) supporting `level` AND `who` may grant each target key."""
    api_tools = _mod("api_tools")
    TA = _mod("tool_access")
    keys = sorted(
        (k for k in api_tools._keys(c, tool_id) if k["ciphertext"] is not None),
        key=lambda k: (k["created_at"], k["id"]),
    )
    if not keys:
        return False
    if api_tools._templated(c, tool_id):
        envs = {str(k["env"]) for k in keys}
        targets: dict[str, Any] = {}
        for k in keys:
            fits = k["access_level"] == "read_write" or level == "read"
            better = str(k["env"]) not in targets or (level == "read" and k["access_level"] == "read")
            if fits and better:
                targets[str(k["env"])] = k
        if not envs or envs - set(targets):
            return False
        chosen = list(targets.values())
    else:
        if level == "read":
            target = next((k for k in keys if k["access_level"] == "read"), None) or next(
                (k for k in keys if k["access_level"] == "read_write"), None
            )
        else:
            target = next((k for k in keys if k["access_level"] == "read_write"), None)
        if target is None:
            return False
        chosen = [target]
    return all(
        TA.may_change_access(c, who, TA.key(k["id"]), subject, TA.GRANT, admins=vault.admins, auth=auth) for k in chosen
    )


def may_unblock(c: Any, who: Any, row: Any, vault: Any, auth: Any, *, for_grant: bool = True, level: Any = None) -> Any:
    """Whether `who` can give this access: the one Tools rule + matching key capability for a tool; the page's
    managers for a page; the Owner, an admin or whoever `repositories.owner_gives` lets for a repository (the Owner
    alone for a built-in bot)."""
    if getattr(who, "support", None) or getattr(who, "role", "") not in ("owner", "human"):
        return False
    if row["resource_type"] == TOOL:
        TA = _mod("tool_access")

        tool = _mod("api_tools")._tool(c, row["resource_id"])
        if tool is None or not TA.may_change_access(
            c, who, TA.tool(tool), row["subject"], TA.GRANT, admins=vault.admins, auth=auth
        ):
            return False
        if not for_grant:
            return True
        return _tool_grantable_by(c, who, row["resource_id"], row["subject"], level or row["level"], vault, auth)
    if row["resource_type"] == PAGE:
        pages_mod = _mod("pages")
        page = _page_row(c, row["resource_id"])
        return page is not None and bool(pages_mod.may_manage(c, auth, who, page))
    if auth.system_bot(H.actor_id(row["subject"])):
        return who.role == "owner"
    R = _mod("repositories")
    return bool(
        auth.bot_admin(who) or R.owner_gives(c, auth, who, H.actor_id(row["subject"]), row["resource_id"], _org(c))
    )


def tool_keys_changed(c: Any, tool_id: Any) -> None:
    """Refresh Needs-you when keys on `tool_id` are added, updated, or removed while requests are open."""
    if not _present(c):
        return
    rows = c.execute(
        "SELECT id, cards FROM access_requests WHERE state='open' AND resource_type='tool' AND resource_id=?",
        (tool_id,),
    ).fetchall()
    if not rows:
        return
    actors = {"human:" + r["id"] for r in c.execute("SELECT id FROM humans").fetchall()}
    for r in rows:
        actors.update(json.loads(r["cards"] or "{}").keys())
    if actors:
        _mod("events").needs_moved(c, actors, "access")


def _bot_owners(c: Any, subject: Any) -> list[str]:
    """The bot's owners as actors: its operator, its creator and its co-owners."""
    owner_ids = _mod("bot_access").owner_ids

    found = cast(Any, row_clock).bot_owners(c).get(H.actor_id(subject))
    if not found:
        return []
    ids = [found["owner_id"], *owner_ids(found["bot_owners"])]
    return list(dict.fromkeys("human:" + str(pid).removeprefix("human:") for pid in ids if pid))


def _first_asked(c: Any, auth: Any, subject: Any) -> list[str]:
    """Who is asked before anyone else: the bot's owners, and with the team rule `bot_owners_give_access` on the people
    above it on the org chart too."""
    owners = _bot_owners(c, subject)
    if not team_rules.load(c)["bot_owners_give_access"]:
        return owners
    return list(dict.fromkeys([*owners, *auth.people_above(c, H.actor_id(subject))]))


def _finishes(c: Any, who: Any, row: Any, vault: Any, auth: Any) -> bool:
    """Whether `who` can see the request through: grant it, and read the task that waits on it (it pauses on them and
    their Decline wakes it)."""
    if not may_unblock(c, who, row, vault, auth):
        return False
    task = H.task_untagged(c, row["task_id"]) if row.get("task_id") else None
    return not task or bool(H.task_private_readable(c, who.actor, task))


def approvers(c: Any, row: Any, vault: Any, auth: Any) -> Any:
    """Who is asked: those of `_first_asked` who can see it through (`_finishes`), read before anyone else; when none
    can, everyone who can unblock it, the connector first, then the Owner, then the rest by name."""
    people: list[Any] = []
    for actor in _first_asked(c, auth, row["subject"]):
        try:
            person = auth.identity_for_actor(c, actor)
        except Problem:
            continue
        if _finishes(c, person, row, vault, auth):
            people.append(person)
    return _ranked(c, row, people or [p for p in _people(c, auth) if may_unblock(c, p, row, vault, auth)])


def _ranked(c: Any, row: Any, people: list[Any]) -> list[Any]:
    """The connector first, then the Owner, then the rest by name; at most `MAX_APPROVERS`."""
    first = _connector(c, row)
    people.sort(key=lambda p: (p.actor != first, p.role != "owner"))
    return people[:MAX_APPROVERS]


def _reads_and_unblocks(c: Any, auth: Any, actor: Any, row: Any, task: Any, vault: Any) -> bool:
    """Whether someone already asked still carries the request for this task: they can unblock it and read the task."""
    try:
        person = auth.identity_for_actor(c, actor)
    except Problem:
        return False
    return bool(may_unblock(c, person, row, vault, auth)) and bool(H.task_private_readable(c, actor, task))


def _reach_reader(c: Any, auth: Any, row: Any, task: Any, vault: Any) -> Any:
    """A task asks again where nobody asked can still unblock it and read it (the first ask had no task and went to the owner alone): a card
    too for each person who can unblock it and read the task, and the task that first asked if any (the card carries its
    why), so the task waits on one of them and their Decline wakes it. The row as it stands after."""
    asked = json.loads(row["approvers"] or "[]")
    if not task or any(_reads_and_unblocks(c, auth, actor, row, task, vault) for actor in asked):
        return row
    first = H.task_untagged(c, row["task_id"]) if row.get("task_id") else None  # the card carries that task's why
    readers = [
        p
        for p in _people(c, auth)
        if p.actor not in asked
        and may_unblock(c, p, row, vault, auth)
        and H.task_private_readable(c, p.actor, task)
        and (not first or H.task_private_readable(c, p.actor, first))
    ]
    cards = json.loads(row["cards"] or "{}")
    added = {}
    for person in _ranked(c, row, readers):
        message_id = _post_card(c, person, row)
        if message_id:
            added[person.actor] = message_id
    if not added:
        return row
    c.execute(
        "UPDATE access_requests SET approvers=?,cards=? WHERE id=?",
        (json.dumps([*asked, *added]), json.dumps(cards | added), row["id"]),
    )
    _mod("events").needs_moved(c, added, "access")
    return _row(c, row["id"])


# ---------------------------------------------------------------------------------------------------- cards
def _poster(c: Any) -> Any:
    """The bot whose chat carries the cards: the Tools page's own owner, else Agent Ops."""
    page_owners = _mod("page_owners")

    owner = page_owners.owner(c, "tools", fallback=False)
    if owner and H.bot(c, H.actor_id(owner)):
        return H.actor_id(owner)
    return H.FLEET_MAINTAINER if H.bot(c, H.FLEET_MAINTAINER) else None


def card_of(c: Any, row: Any) -> Any:
    return {
        "id": row["id"],
        "state": row["state"],
        "subject": row["subject"],
        "subject_name": _bot_name(c, row["subject"]),
        "resource_type": row["resource_type"],
        "resource_id": row["resource_id"],
        "resource_name": row["resource_name"],
        "level": row["level"],
        "why": row["reason"],
        "auto": bool(row["auto_approved"]),
        "by": H.actor_name(c, row["resolved_by"]) if row["resolved_by"] and row["resolved_by"] != H.TICO_ACTOR else "",
    }


def _post_card(c: Any, person: Any, row: Any) -> Any:
    """One card in `person`'s chat with the poster bot; its message id, or None when there is nowhere to put it. The chat
    is their member-private DM with it, the one their Agent bar opens (`threads.dm`, private), read by them alone: never
    the bot's shared room or Home, whose other readers would see the tool and the reason (#5078)."""
    threads = _mod("threads")

    poster = _poster(c)
    if not poster:
        return None
    room = threads.dm(c, person.actor, ["bot:" + poster], private=True)
    text = f"{_bot_name(c, row['subject'])} → {_label(row)}" + (f"\n{row['reason']}" if row["reason"] else "")
    token = key_grants.MINTING.set(True)
    try:
        sent = threads.post(
            c, "bot:" + poster, room["id"], text, kind="notice", refs={"card": CARD, CARD: card_of(c, row)}
        )
    finally:
        key_grants.MINTING.reset(token)
    shown: Row = sent or {}
    return shown.get("id")


def _refresh_cards(c: Any, row: Any) -> Any:
    """Every copy of the request's card shows where it stands now: resolved copies ask nothing, and leave each person's
    Needs you."""
    events = _mod("events")

    card = json.dumps(card_of(c, row))
    copies = json.loads(row["cards"] or "{}")
    for message_id in copies.values():
        c.execute(
            "UPDATE messages SET refs=json_set(coalesce(refs,'{}'),'$.access_request',json(?)) WHERE id=?",
            (card, message_id),
        )
    events.needs_moved(c, copies, "access")


def _row(c: Any, rid: Any) -> Any:
    found = c.execute("SELECT * FROM access_requests WHERE id=?", (rid,)).fetchone()
    return dict(found) if found else None


# ---------------------------------------------------------------------------------------------------- auto-approve
def _auto_tool(c: Any, row: Any) -> Any:
    """The keys a bot may be given at once for Read on this tool, or None: a tool every bot could read by default, its
    switch on, not Only listed, and no other key of the bot's under any of its variables (one value per variable). A
    tool with a multi-secret template reads with one key per variable, so each of them is given."""
    credentials = _mod("credentials")
    default_read = _mod("default_read")

    tool = c.execute("SELECT * FROM tools WHERE id=?", (row["resource_id"],)).fetchone()
    if row["level"] != "read" or tool is None or tool["audience"] is not None or not tool["everyone_reads"]:
        return None
    keys: list[Any] = default_read.enforceable_keys(c).get(str(tool["id"])) or []
    if not keys:
        return None
    mine = {str(k["id"]) for k in keys}
    for key in keys:
        if not key["env"]:
            continue
        for other in c.execute(
            "SELECT id FROM credentials WHERE env=? AND ciphertext IS NOT NULL", (key["env"],)
        ).fetchall():
            if str(other["id"]) not in mine and credentials.effective_grant(c, other["id"], row["subject"]):
                return None
    return keys


def _give_tool_read(c: Any, row: Any, keys: Any) -> Any:
    """The grants at Read on the tool's enforceable keys, made by Tico itself (`granted_by` Tico), with their events."""
    reconnects = _mod("reconnects")

    for key in keys:
        gid = H.new_id()
        c.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at,access_level) "
            "VALUES(?,?,?,?,?,'read')",
            (gid, key["id"], row["subject"], H.TICO_ACTOR, H.now()),
        )
        H.event(
            c,
            H.TICO_ACTOR,
            "credential.granted",
            key["id"],
            {"grant": gid, "subject": row["subject"], "level": "read", "via": "access-request", "request": row["id"]},
        )
        if key["env"]:
            reconnects.secret_stored(c, H.actor_id(row["subject"]), key["env"])


def _auto_repository(c: Any, auth: Any, row: Any) -> Any:
    """Read on a repository the team ticked that is no bot's own, for a bot whose access is its own repository or
    chosen ones (All ticked repos already reaches every ticked one). With the team rule `repository_write_when_asked`
    on, Write too, also for a bot that reads All ticked repos."""
    R = _mod("repositories")

    repo = c.execute("SELECT * FROM repositories WHERE full_name=?", (row["resource_id"],)).fetchone()
    bot = H.actor_id(row["subject"])
    write = row["level"] != "read"
    if (write and not team_rules.load(c)["repository_write_when_asked"]) or repo is None or auth.system_bot(bot):
        return False
    if not repo["enabled"] or repo["reachable"] == 0 or R.is_bot_repository(c, repo["full_name"], _org(c)):
        return False
    try:
        return R.access(c, bot, _org(c))["mode"] in ("own", "chosen", *(("all",) if write else ()))
    except Problem:
        return False


def _give_page(c: Any, auth: Any, who: Any, row: Any, level: Any) -> dict[str, Any]:
    """Grant a bot read or write access on a page via the canonical audience path. Returns what this grant added."""
    pages_mod = _mod("pages")
    page_links = _mod("page_links")

    page = _page_row(c, row["resource_id"])
    if page is None:
        raise Problem("not_found", "Page not found", 404)
    bot_id = str(H.actor_id(row["subject"]))
    added_bot = False
    added_writer = False
    audience_event_rowid: int | None = None
    writer_link_id: str | None = None
    # Preserve existing indirect read access (e.g. via team membership) instead of pinning a direct bot entry.
    if page["audience"] is not None and not _page_subject_reads(c, page, row["subject"]):
        aud: Row = H._json(page["audience"], {"everyone": False, "people": [], "teams": [], "bots": []}) or {}
        if not aud.get("everyone") and bot_id not in (aud.get("bots") or ()):
            after = {
                "everyone": False,
                "people": list(aud.get("people") or []),
                "teams": list(aud.get("teams") or []),
                "bots": [*list(aud.get("bots") or []), bot_id],
            }
            pages_mod.apply_audience(
                c,
                auth,
                who,
                page,
                json.dumps(after, sort_keys=True, separators=(",", ":")),
                settle=False,
                preserve_own=True,
            )
            added_bot = True
            ev = c.execute(
                "SELECT rowid FROM events WHERE action='page.access_changed' AND target=? ORDER BY rowid DESC LIMIT 1",
                (page["id"],),
            ).fetchone()
            if ev is not None:
                audience_event_rowid = int(ev[0])
    if level == "read_write" and str(page["bot_id"]) != bot_id:
        already_writer = bool(
            c.execute(
                "SELECT 1 FROM page_links WHERE page_id=? AND target=? AND role='writer'",
                (page["id"], row["subject"]),
            ).fetchone()
        )
        if not already_writer:
            page_links.link(c, page["id"], row["subject"], "writer", who.actor)
            H.event(c, who.actor, "page.link", page["id"], {"target": row["subject"], "role": "writer"})
            added_writer = True
            link_row = c.execute(
                "SELECT id FROM page_links WHERE page_id=? AND target=? AND role='writer'",
                (page["id"], row["subject"]),
            ).fetchone()
            if link_row is not None:
                writer_link_id = str(link_row["id"])
    detail: dict[str, Any] = {"added_bot": added_bot, "added_writer": added_writer}
    if audience_event_rowid is not None:
        detail["audience_event_rowid"] = audience_event_rowid
    if writer_link_id is not None:
        detail["writer_link_id"] = writer_link_id
    return detail


def _give_repository(c: Any, row: Any, actor: Any, person: Any = False, only: Any = False) -> Any:
    """The bot reaches the repository at the request's level: ticked for the team if an Owner or admin grants it
    (`person`), then chosen for the bot (its other chosen repositories kept). A bot on All ticked repos already reaches
    every ticked one at its level; past that level it is a choice in Settings. `only` (Read only): this repository at
    exactly that level, even for a bot on All ticked repos at Write, whose other repositories keep theirs."""
    R = _mod("repositories")

    bot, name, org = H.actor_id(row["subject"]), row["resource_id"], _org(c)
    want = "write" if row["level"] == "read_write" else "read"
    repo = c.execute("SELECT * FROM repositories WHERE full_name=?", (name,)).fetchone()
    if repo is None:
        raise Problem("not_found", f"No repository {name} in the team list; refresh it in Settings", 404)
    if person and not repo["enabled"]:
        c.execute("UPDATE repositories SET enabled=1,updated_at=? WHERE full_name=?", (H.now(), name))
        H.event(c, actor, "repositories.changed", name, {"before": {"enabled": 0}, "after": {"enabled": 1}})
    current = R.access(c, bot, org)
    # All ticked repos covers it by configuration (all_ticked), whether GitHub reaches it this minute or not.
    ticked = {n.lower() for n in current["all_ticked"]}
    covered = name.lower() in ticked and (current["all_access"] == "write" or want == "read")
    if current["mode"] == "all" and (covered or has(c, row)) and not only:
        return
    if only and current["mode"] == "all" and name.lower() in ticked and current["all_access"] == "read":
        return  # All ticked repos gives it exactly Read already: the bot stays there
    # As a product repository its bot makes (github_app): from All ticked repos it moves to Chosen repos, each
    # repository All ticked repos covers kept at its level, and this one at the asked level or the one it has, if higher.
    keep, _ = R.chosen_keeping(c, current, name, org)
    held = next(
        (
            r["access"]
            for r in current["chosen" if current["mode"] == "chosen" else "effective"]
            if r["full_name"].lower() == name.lower()
        ),
        None,
    )
    grant = R.Grant(full_name=name, access=want if only else "write" if "write" in (held, want) else "read")
    body = R.RepoAccessUpdate(mode="chosen", chosen=[*keep, grant])
    R.set_access(c, bot, body, org, actor, team_list=True, own_click=person, default=False)


# ---------------------------------------------------------------------------------------------------- the request
def _subject(c: Any, who: Any, for_bot: Any, auth: Any) -> Any:
    page_owners = _mod("page_owners")

    asker_bot = who.actor if who.role == "bot" and not getattr(who, "via", "") else ""
    ref = str(for_bot or "").strip()
    if not ref and not asker_bot:
        raise Problem("subject", "Name the bot that needs it (`--for <bot>`)", 422)
    bot = (
        (H.resolve_bot(c, ref if ref.startswith("bot:") else "bot:" + ref) or H.resolve_bot(c, ref))
        if ref
        else H.bot(c, H.actor_id(asker_bot))
    )
    if not bot or bot.get("state") in ("planned", "archived"):
        raise Problem("not_found", f"No active bot {ref or asker_bot}", 404)
    subject = "bot:" + str(bot["id"])
    tools_owner = page_owners.owner(c, "tools", fallback=False)
    if asker_bot and subject != asker_bot and asker_bot not in ("bot:" + H.FLEET_MAINTAINER, tools_owner):
        raise Problem(
            "forbidden",
            "A bot asks for its own access; Agent Ops and the Tools Owner ask for any bot's. Ask the Tools Owner",
            403,
        )
    if who.role in ("owner", "human") and not auth.bot_access(c, who, str(bot["id"]))["see"]:
        raise Problem("not_found", f"No active bot {ref}", 404)
    return subject, tools_owner


def _turn_task(c: Any, who: Any) -> Any:
    """The live task the asking bot's turn is on, or None."""
    if not getattr(who, "attempt_id", None):
        return None
    row = c.execute(
        "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (who.attempt_id,)
    ).fetchone()
    msg = H.message(c, row["message_id"]) if row and row["message_id"] else None
    if not msg:
        return None
    conversation: Row = H.conversation(c, msg["conversation_id"]) or {}
    refs: Row = msg.get("refs") or {}
    task_id = conversation.get("task_id") or H._task_ref(refs.get("task"))
    task = H.task_untagged(c, task_id) if task_id else None
    owner = getattr(who, "task_actor", "") or who.actor
    return task if task and task["owner_id"] == owner and task["status"] in H.ACTIVE_STATUSES else None


def _task(c: Any, who: Any, ref: Any) -> Any:
    if not ref:
        return _turn_task(c, who)
    task = H.task_untagged(c, str(ref))
    if not task or not H.task_private_readable(c, who.actor, task):
        raise Problem("not_found", "No such task", 404)
    if task["status"] not in H.ACTIVE_STATUSES or not H.is_bot(task["owner_id"]):
        raise Problem("task", "Name a live task a bot owns: it is woken when the access is there", 422)
    return task


def _wait(c: Any, row: Any, task: Any, card_ids: Any) -> Any:
    """The task waits on the request (a Paused cause), carried by the card of the first person who can read it."""
    reconnects = _mod("reconnects")

    if not task:
        return
    for person in json.loads(row["approvers"] or "[]"):
        if H.task_private_readable(c, person, task):
            reconnects.open(
                c,
                task["id"],
                H.actor_id(row["subject"]),
                _key(row),
                WAIT,
                _label(row),
                person,
                {"kind": "access", "request": row["id"]},
                message_id=card_ids.get(person),
                owner=task["owner_id"],
            )
            return


def ask(c: Any, who: Any, body: Any, vault: Any, auth: Any) -> Any:
    """`POST /api/v2/access-requests`: the answer, as `view` gives it, with `detail` in a bot's words."""
    level = "read_write" if body.level in ("write", "read_write") else "read"
    subject, tools_owner = _subject(c, who, body.for_bot, auth)
    kind, rid_, name, _found = resource(c, who, body.resource, vault.admins, auth)
    if kind == TOOL and subject == tools_owner:
        raise Problem(
            "forbidden", "The Tools Owner holds none of the keys it connects: name the bot that needs it", 403
        )
    task = _task(c, who, body.task)
    asked = {
        "subject": subject,
        "resource_type": kind,
        "resource_id": rid_,
        "resource_name": name,
        "level": level,
        "auto_approved": 0,
    }
    if has(c, asked, auth=auth):
        return {"state": "granted", "already": True, "detail": f"{_bot_name(c, subject)} already has {name}."}
    open_ = c.execute(
        "SELECT * FROM access_requests WHERE state='open' AND subject=? AND resource_type=? AND resource_id=? AND level=?",
        (subject, kind, rid_, level),
    ).fetchone()
    if open_:
        row = dict(open_)
        c.execute("UPDATE access_requests SET repeats=repeats+1 WHERE id=?", (row["id"],))
        row = _reach_reader(c, auth, row, task, vault)
        _wait(c, row, task, json.loads(row["cards"] or "{}"))
        shown = view(c, _row(c, row["id"]), vault=vault, auth=auth)
        if row["requested_by"] != who.actor:
            # Never disclose another caller's request reason (`why`) or `task_id` on repeat lookup.
            shown["why"] = ""
            shown["task_id"] = None
        return shown | {
            "repeat": True,
            "detail": "Already asked: the card is still open. You are woken when it is granted.",
        }
    row = asked | {
        "id": H.new_id(),
        "kind": _kind(kind, level),
        "reason": " ".join(str(body.why or "").split())[:MAX_REASON],
        "requested_by": who.actor,
        "task_id": task["id"] if task else None,
        "state": "open",
        "approvers": "[]",
        "cards": "{}",
        "repeats": 0,
        "resolved_by": None,
        "resolved_via": None,
        "created_at": H.now(),
        "resolved_at": None,
    }
    c.execute(
        "INSERT INTO access_requests(id,subject,resource_type,resource_id,resource_name,level,kind,reason,requested_by,"
        "task_id,state,auto_approved,approvers,cards,repeats,created_at) VALUES(:id,:subject,:resource_type,"
        ":resource_id,:resource_name,:level,:kind,:reason,:requested_by,:task_id,'open',0,'[]','{}',0,:created_at)",
        row,
    )
    H.event(
        c,
        who.actor,
        "access.requested",
        row["id"],
        {"subject": subject, "kind": row["kind"], "resource": rid_, "level": level},
    )
    if _approve_at_once(c, auth, row, vault):
        return view(c, _row(c, row["id"]), vault=vault, auth=auth) | {
            "detail": f"Granted: {_bot_name(c, subject)} has {_label(row)} now."
        }
    people = approvers(c, row, vault, auth)
    cards = {}
    for person in people:
        message_id = _post_card(c, person, row)
        if message_id:
            cards[person.actor] = message_id
    c.execute(
        "UPDATE access_requests SET approvers=?,cards=? WHERE id=?",
        (json.dumps([p.actor for p in people]), json.dumps(cards), row["id"]),
    )
    _mod("events").needs_moved(c, cards, "access")  # each copy is in its person's Needs you now
    row = _row(c, row["id"])
    _wait(c, row, task, cards)
    names = ", ".join(H.actor_name(c, p.actor) for p in people[:3])
    return view(c, row, vault=vault, auth=auth) | {
        "detail": (f"Asked {names}" if names else "Nobody can grant it yet: a credential admin adds it in Tools")
        + ". You are woken when it is granted: work on something else or end your turn."
    }


def _approve_at_once(c: Any, auth: Any, row: Any, vault: Any) -> Any:
    """Read on an enforceable resource, or Write on a repository where the team says so (`_auto_repository`): granted now
    by Tico itself, with a notice card to its connector (else the first person who could have granted it), who can take
    it back. Pages always ask a manager."""
    if row["resource_type"] == PAGE:
        return False
    if row["resource_type"] == TOOL:
        keys = _auto_tool(c, row)
        if not keys:
            return False
        _give_tool_read(c, row, keys)
    else:
        R = _mod("repositories")
        if not _auto_repository(c, auth, row):
            return False
        reached = R.access(c, H.actor_id(row["subject"]), _org(c))["effective"]
        c.execute("SAVEPOINT access_request_auto")
        try:
            _give_repository(c, row, H.TICO_ACTOR)
        except Problem:
            c.execute("ROLLBACK TO access_request_auto")
            c.execute("RELEASE access_request_auto")
            return False
        c.execute("RELEASE access_request_auto")
        if any(r["full_name"].lower() == row["resource_id"].lower() for r in reached):  # Take back leaves it at Read
            c.execute("UPDATE access_requests SET grant_detail=? WHERE id=?", (json.dumps({"had": "read"}), row["id"]))
    if not has(c, row):
        return False
    c.execute("UPDATE access_requests SET auto_approved=1 WHERE id=?", (row["id"],))
    _close(c, _row(c, row["id"]), "granted", H.TICO_ACTOR, "auto")
    try:
        person = auth.identity_for_actor(c, _connector(c, row)) if _connector(c, row) else None
    except Problem:
        person = None
    person = person or next(iter(approvers(c, _row(c, row["id"]), vault, auth)), None)
    if person:
        connector = person.actor
        message_id = _post_card(c, person, _row(c, row["id"]))
        if message_id:
            c.execute(
                "UPDATE access_requests SET approvers=?,cards=? WHERE id=?",
                (json.dumps([connector]), json.dumps({connector: message_id}), row["id"]),
            )
    return True


def view(c: Any, row: Any, *, vault: Any = None, auth: Any = None) -> Any:
    if row["state"] == "open" and vault is not None and auth is not None:
        live = [p.actor for p in approvers(c, row, vault, auth)]
    else:
        live = json.loads(row["approvers"] or "[]")
    return card_of(c, row) | {
        "kind": row["kind"],
        "repeats": row["repeats"],
        "task_id": row["task_id"],
        "created_at": row["created_at"],
        "resolved_at": row["resolved_at"],
        "resolved_via": row["resolved_via"],
        "asked": [H.actor_name(c, a) for a in live],
    }


# ---------------------------------------------------------------------------------------------------- closing
def _close(c: Any, row: Any, state: Any, actor: Any, via: Any, level: Any = None) -> Any:
    """Resolve an open request: every copy of its card says so; the waiting task is woken (granted, declined). `level`:
    granted at less than was asked (Read only), recorded so and said to the waiting task."""
    reconnects = _mod("reconnects")

    at = H.now()
    given = level or row["level"]
    if (
        c.execute(
            "UPDATE access_requests SET state=?,resolved_by=?,resolved_via=?,resolved_at=?,level=?,kind=? "
            "WHERE id=? AND state='open'",
            (state, actor, via, at, given, _kind(row["resource_type"], given), row["id"]),
        ).rowcount
        != 1
    ):
        return False
    if given != row["level"]:
        c.execute(
            "UPDATE task_reconnects SET label=? WHERE json_extract(fix,'$.request')=? AND fixed_at IS NULL",
            (f"{row['resource_name']} · Read only", row["id"]),
        )
    row = _row(c, row["id"])
    _refresh_cards(c, row)
    H.event(c, actor or H.TICO_ACTOR, "access." + state, row["id"], {"kind": row["kind"], "via": via})
    if state == "declined":
        reconnects.dropped(c, row["id"])
    elif state == "withdrawn":  # its tool was deleted
        reconnects.dropped(c, row["id"], ended="removed")
    elif state == "granted" and via != "auto":  # an approval at once is the asking turn's own answer
        _wake(c, row)
    return True


def _wake(c: Any, row: Any) -> Any:
    reconnects = _mod("reconnects")

    # The open waits tied to this request, by its id: never another request's on the same key (Read only records Read,
    # the key of a separate open request for Read). A repeat from a task can wait on a request first made in chat. With
    # none open (an older wait was fixed already), its task is woken below.
    keys = [
        r[0]
        for r in c.execute(
            "SELECT DISTINCT key FROM task_reconnects WHERE json_extract(fix,'$.request')=? AND fixed_at IS NULL "
            "ORDER BY key",
            (row["id"],),
        )
    ]
    if keys:
        for key in keys:
            reconnects.fixed(c, key, H.actor_id(row["subject"]), why="access")
        return
    if not row["task_id"]:
        return
    task = H.task_untagged(c, row["task_id"])
    if task and task["status"] in H.ACTIVE_STATUSES and H.is_bot(task["owner_id"]):
        H._wake(
            c,
            task,
            task["owner_id"],
            f"Granted: {_bot_name(c, row['subject'])} has {_label(row)} now. Continue.",
            refs={CARD: row["id"]},
            source=row["id"],
        )


def _via(who: Any = None, actor: Any = "") -> Any:
    """How a write that closed requests was made, for `resolved_via`."""
    if VIA.get():
        return VIA.get()
    actor = str(getattr(who, "actor", "") or actor or "")
    if not actor or actor == H.TICO_ACTOR:
        return "auto" if actor else "sweep"
    if getattr(who, "via", ""):
        return str(who.via)
    if getattr(who, "via_token", None):
        return "api"
    return "bot" if actor.startswith("bot:") else "tools"


def withdraw_for_bot(c: Any, bot_id: Any, *, actor: Any = None, via: str = "bot-archived") -> list[str]:
    """Withdraw every open access request for `bot_id` (called when the bot is archived)."""
    if not _present(c):
        return []
    subject = str(bot_id) if str(bot_id).startswith("bot:") else "bot:" + str(bot_id)
    by = str(actor or H.TICO_ACTOR)
    closed: list[str] = []
    for found in c.execute("SELECT * FROM access_requests WHERE state='open' AND subject=?", (subject,)).fetchall():
        row = dict(found)
        if _close(c, row, "withdrawn", by, via):
            closed.append(row["id"])
    return closed


def settled(
    c: Any,
    who: Any = None,
    *,
    subject: Any = None,
    resource_type: Any = None,
    resource_id: Any = None,
    via: Any = "",
    actor: Any = "",
    auth: Any = None,
) -> Any:
    """Close every open request (narrowed to a subject or resource) whose access now exists, or withdraw any whose
    target bot was archived or whose resource was deleted. The writes that can give access call this; the hourly sweep
    calls it with nothing narrowed. Returns the closed ids."""
    if DEFERRED.get() or not _present(c):
        return []
    where: list[str] = ["state='open'"]
    args: list[Any] = []
    for column, value in (("subject", subject), ("resource_type", resource_type), ("resource_id", resource_id)):
        if value:
            where.append(f"{column}=?")
            args.append(value)
    closed: list[str] = []
    by = str(getattr(who, "actor", "") or actor or "") or None
    for found in c.execute(f"SELECT * FROM access_requests WHERE {' AND '.join(where)}", args).fetchall():
        row = dict(found)
        if not _bot_live(c, row["subject"]):
            if _close(c, row, "withdrawn", by or H.TICO_ACTOR, "bot-archived"):
                closed.append(row["id"])
            continue
        if not _resource_exists(c, row):
            if _close(c, row, "withdrawn", by, f"{row['resource_type']}-deleted"):
                closed.append(row["id"])
            continue
        if has(c, row, auth=auth) and _close(c, row, "granted", by, via or _via(who, actor)):
            closed.append(row["id"])
    return closed


# ---------------------------------------------------------------------------------------------------- the card's taps
def _open_row(c: Any, who: Any, rid: Any, vault: Any, auth: Any, *, for_grant: bool = True, level: Any = None) -> Any:
    row = _row(c, rid)
    if not row:
        raise Problem("not_found", "No such request", 404)
    if not may_unblock(c, who, row, vault, auth, for_grant=for_grant, level=level):
        raise Problem("forbidden", "You can't grant this", 403)  # nothing of who can: that is the request's own
    return row


def grant(c: Any, who: Any, rid: Any, vault: Any, auth: Any, level: Any = None) -> Any:
    """The card's Grant: the access given as this person's own tap, and every copy of the card resolved. `level` "read"
    is Read only on a request for Read and write: Read is given, and the request is granted as one for Read."""
    api_tools = _mod("api_tools")

    row = _open_row(c, who, rid, vault, auth, for_grant=True, level=level)
    if row["state"] != "open":
        return view(c, row, vault=vault, auth=auth)
    if not _bot_live(c, row["subject"]):
        _close(c, row, "withdrawn", who.actor, "bot-archived")
        return view(c, _row(c, rid), vault=vault, auth=auth)
    only = bool(level) and level != row["level"]
    given = row | {"level": level} if only else row
    narrow = {"subject": row["subject"], "resource_type": row["resource_type"], "resource_id": row["resource_id"]}
    token = VIA.set("card")
    page_detail: dict[str, bool] | None = None
    try:
        if row["resource_type"] == REPOSITORY and only:
            # Exactly Read there, even over Write.
            _give_repository(c, given, who.actor, person=auth.bot_admin(who), only=True)
        elif not has(c, given, auth=auth):
            if row["resource_type"] == TOOL:
                api_tools.set_level(c, who, vault, row["resource_id"], row["subject"], given["level"])
            elif row["resource_type"] == PAGE:
                c.execute("SAVEPOINT access_request_page_grant")
                try:
                    page_detail = _give_page(c, auth, who, given, given["level"])
                    if not has(c, given, auth=auth):
                        raise Problem(
                            "conflict",
                            "This bot still cannot open the page because of its scope or private task restrictions",
                            409,
                        )
                except Problem:
                    c.execute("ROLLBACK TO access_request_page_grant")
                    c.execute("RELEASE access_request_page_grant")
                    raise
                c.execute("RELEASE access_request_page_grant")
            else:
                _give_repository(c, given, who.actor, person=auth.bot_admin(who))
        if page_detail is not None:
            c.execute(
                "UPDATE access_requests SET grant_detail=? WHERE id=?",
                (json.dumps(page_detail, sort_keys=True, separators=(",", ":")), rid),
            )
        if only:
            # Read only is configured now, whether GitHub reaches the repository this minute or not: for non-repo
            # resources (e.g. Page), require effective access (`has`) before closing as granted.
            if row["resource_type"] == REPOSITORY or has(c, given, auth=auth):
                _close(c, row, "granted", who.actor, "card", level=given["level"])
        settled(c, who, auth=auth, **narrow)
    finally:
        VIA.reset(token)
    return view(c, _row(c, rid), vault=vault, auth=auth)


def decline(c: Any, who: Any, rid: Any, vault: Any, auth: Any) -> Any:
    row = _open_row(c, who, rid, vault, auth, for_grant=False)
    if row["state"] == "open":
        _close(c, row, "declined", who.actor, "card")
    return view(c, _row(c, rid), vault=vault, auth=auth)


def _prime_open(c: Any, rows: list[Row]) -> None:
    """Read what the checks on these requests ask one row at a time (each bot, tool with its keys and grants, page,
    repository and task) together into the snapshot. Outside a snapshot nothing is kept, so it reads nothing."""
    if read_cache.cache(c) is None:
        return
    api_tools = _mod("api_tools")
    H.archived_bots(c)  # reads every bot's shared row, which answers each H.bot lookup that follows
    H.prime_tasks(c, [row["task_id"] for row in rows], with_tags=False)
    for kind, one, many, key in (
        (TOOL, api_tools.TOOL_SQL, "SELECT * FROM tools WHERE id IN (%s)", "id"),
        (PAGE, PAGE_ROW_SQL, PAGE_ROWS_SQL % "IN (%s)", "id"),
        (REPOSITORY, REPOSITORY_SQL, "SELECT * FROM repositories WHERE full_name IN (%s)", "full_name"),
    ):
        fold = str.lower if kind == REPOSITORY else str  # full_name is COLLATE NOCASE, the ids are not
        for part in H.chunks(sorted({str(row["resource_id"]) for row in rows if row["resource_type"] == kind})):
            found = {fold(r[key]): r for r in c.execute(many % ",".join("?" * len(part)), part)}
            read_cache.prime(c, one, {(rid,): found.get(fold(rid)) for rid in part})
            if kind == TOOL:
                api_tools.prime_tools(c, found.values())


def open_for(c: Any, who: Any, vault: Any, auth: Any) -> Any:
    """The open requests `who` may currently approve (computed live in O(R) without walking the full company roster):
    anyone who received a card and still holds `may_unblock`, or a live approver (one of `_first_asked` who `_finishes`,
    else anyone with `may_unblock` when none of them finishes). Excludes archived bots and deleted resources."""
    if not _present(c):
        return []
    rows: list[Row] = [
        dict(r) for r in c.execute("SELECT * FROM access_requests WHERE state='open' ORDER BY created_at, id")
    ]
    if not rows:
        return []
    _prime_open(c, rows)
    people: dict[str, Any] = {}  # each owner the rows name, resolved once; None: no longer on the roster
    out: list[Row] = []
    for row in rows:
        if not _bot_live(c, row["subject"]) or not _resource_exists(c, row):
            continue
        if not may_unblock(c, who, row, vault, auth, for_grant=True):
            continue
        if who.actor in json.loads(row["cards"] or "{}"):
            out.append(card_of(c, row) | {"created_at": row["created_at"]})
            continue
        owners = _first_asked(c, auth, row["subject"])
        if who.actor in owners:
            if _finishes(c, who, row, vault, auth):
                out.append(card_of(c, row) | {"created_at": row["created_at"]})
            continue
        # Only fall back to non-owner approvers when no bot owner can finish the request (O(owners), never O(P)).
        owner_handles = False
        for actor in owners:
            if actor not in people:
                try:
                    people[actor] = auth.identity_for_actor(c, actor)
                except Problem:
                    people[actor] = None
            if people[actor] and _finishes(c, people[actor], row, vault, auth):
                owner_handles = True
                break
        if not owner_handles:
            task = H.task_untagged(c, row["task_id"]) if row.get("task_id") else None
            if task and not H.task_private_readable(c, who.actor, task):
                continue
            out.append(card_of(c, row) | {"created_at": row["created_at"]})
    return out


def take_back(c: Any, who: Any, rid: Any, vault: Any, auth: Any) -> Any:
    """Take back what a request gave (its connector's notice card after an auto-approval, or a card-granted Page
    change): reverses only what this request actually granted."""
    api_tools = _mod("api_tools")
    R = _mod("repositories")

    row = _open_row(c, who, rid, vault, auth, for_grant=False)
    if row["state"] != "granted":
        return view(c, row, vault=vault, auth=auth)
    if row["resource_type"] == TOOL:
        api_tools.set_level(c, who, vault, row["resource_id"], row["subject"], "none")
    elif row["resource_type"] == PAGE:
        if row.get("resolved_via") != "card" or not row.get("grant_detail"):
            raise Problem("conflict", "This page access was not granted by this request", 409)
        detail: Row = H._json(row["grant_detail"], {}) or {}
        pages_mod = _mod("pages")
        page_links = _mod("page_links")
        page = _page_row(c, row["resource_id"])
        if page is not None:
            if detail.get("added_writer"):
                link_id = detail.get("writer_link_id")
                same_writer_link = (
                    c.execute(
                        "SELECT 1 FROM page_links WHERE id=? AND page_id=? AND target=? AND role='writer'",
                        (link_id, page["id"], row["subject"]),
                    ).fetchone()
                    is not None
                    if link_id
                    else True
                )
                if same_writer_link:
                    # Preserve last-writer refusal (409) rather than silently swallowing it.
                    page_links.unlink(c, page["id"], row["subject"], "writer", who.actor)
            if detail.get("added_bot") and page["audience"] is not None:
                aud: Row = H._json(page["audience"], {}) or {}
                bot_id = str(H.actor_id(row["subject"]))
                if bot_id in (aud.get("bots") or ()):
                    ev_rowid = detail.get("audience_event_rowid")
                    replaced = False
                    if ev_rowid is not None:
                        for ev_row in c.execute(
                            "SELECT detail FROM events WHERE action='page.access_changed' AND target=? AND rowid>? "
                            "ORDER BY rowid",
                            (page["id"], int(ev_rowid)),
                        ).fetchall():
                            ev_detail = H._json(ev_row["detail"], {}) or {}
                            after_ev = ev_detail.get("after")
                            if (
                                not isinstance(after_ev, dict)
                                or after_ev.get("everyone")
                                or bot_id not in (after_ev.get("bots") or ())
                            ):
                                replaced = True
                                break
                    if not replaced:
                        after = {**aud, "bots": [b for b in aud.get("bots") or [] if b != bot_id]}
                        pages_mod.apply_audience(
                            c,
                            auth,
                            who,
                            page,
                            json.dumps(after, sort_keys=True, separators=(",", ":")),
                            settle=False,
                            preserve_own=True,
                        )
    else:
        bot, org = H.actor_id(row["subject"]), _org(c)
        current = R.access(c, bot, org)
        if current["mode"] == "chosen":
            kept = [r for r in current["chosen"] if r["full_name"].lower() != row["resource_id"].lower()]
            had = (H._json(row.get("grant_detail"), {}) or {}).get("had")
            if had and len(kept) < len(current["chosen"]):
                kept.append({"full_name": row["resource_id"], "access": had})  # it read the repository before
            body = R.RepoAccessUpdate(
                mode="chosen", chosen=[R.Grant(full_name=r["full_name"], access=r["access"]) for r in kept]
            )
            R.set_access(c, bot, body, org, who.actor, team_list=True, owner=who.role == "owner")
    c.execute(
        "UPDATE access_requests SET state='revoked',resolved_by=?,resolved_via='card',resolved_at=? WHERE id=?",
        (who.actor, H.now(), rid),
    )
    row = _row(c, rid)
    _refresh_cards(c, row)
    H.event(c, who.actor, "access.revoked", rid, {"kind": row["kind"]})
    return view(c, row, vault=vault, auth=auth)


# ---------------------------------------------------------------------------------------------------- counts
def stats(c: Any, days: int = 7) -> Any:
    """The week's numbers for the Tools Owner's review: how many requests, how many reached people, the share granted
    at once, and the median minutes from asking to a person's grant."""
    since = H.shift(H.now(), days=-int(days))
    totals = c.execute(
        "SELECT count(*) AS n, coalesce(sum(auto_approved),0) AS auto, "
        "coalesce(sum(state='granted'),0) AS granted, coalesce(sum(state='declined'),0) AS declined, "
        "coalesce(sum(state='open'),0) AS open FROM access_requests WHERE created_at>=?",
        (since,),
    ).fetchone()
    kinds = {
        r["kind"]: r["n"]
        for r in c.execute(
            "SELECT kind, count(*) AS n FROM access_requests WHERE created_at>=? GROUP BY kind ORDER BY kind", (since,)
        )
    }
    minutes = [
        r[0]
        for r in c.execute(
            "SELECT (julianday(resolved_at)-julianday(created_at))*1440 FROM access_requests "
            "WHERE created_at>=? AND state='granted' AND auto_approved=0 AND resolved_at IS NOT NULL LIMIT 5000",
            (since,),
        )
        if r[0] is not None
    ]
    n = totals["n"]
    return {
        "days": int(days),
        "requested": n,
        "to_people": n - totals["auto"],
        "auto_approved": totals["auto"],
        "auto_share": round(totals["auto"] / n, 2) if n else None,
        "granted": totals["granted"],
        "declined": totals["declined"],
        "open": totals["open"],
        "median_minutes_to_grant": round(statistics.median(minutes)) if minutes else None,
        "by_kind": kinds,
    }


# ---------------------------------------------------------------------------------------------------- old tasks
_LEVEL_WORDS = r"(?P<level>read-only|read only|read|write)"
TITLES = (
    # Grant: Acme/app and Acme/web no-token GitHub App read for QA Owner (...)
    re.compile(
        r"^Grant: (?P<items>[\w.-]+/[\w.-]+(?:(?:, | and )[\w.-]+/[\w.-]+)*) no-token GitHub App (?P<level>read)"
        r" for (?P<bot>[^()]+?)(?: \(.*\))?$"
    ),
    # Give Sentry Triage read access to gotidy, web and docs
    re.compile(rf"^Give (?P<bot>.+?) (?:GitHub )?{_LEVEL_WORDS} access to (?P<items>.+?)\??$"),
    # Grant general-manager the google-search-console tool, read only
    re.compile(r"^Grant (?P<bot>[\w-]+) the (?P<items>.+?) tool(?:, (?P<level>read only|read and write))?$"),
    # Add Raygun (error monitoring) to General Manager's tools, read only / Add Raygun access to qa-e2e
    re.compile(r"^Add (?P<items>.+?) to (?P<bot>.+?)'s tools(?:, (?P<level>read only|read and write))?$"),
    re.compile(r"^Add (?P<items>.+?) access to (?P<bot>[\w-]+)$"),
)


def parse_title(title: Any) -> Any:
    """(bot, [resource names], level, kind) a free-text access task's title names, or None. `kind` is `repository` when
    the title says GitHub or names an owner/name, else unknown (`""`: a tool or a repository, whichever exists)."""
    text = str(title or "").strip()
    if not text.startswith("Grant: "):
        text = re.sub(r"\s*\([^)]*\)", "", text)  # an aside in brackets says nothing about what is asked
    for pattern in TITLES:
        found = pattern.match(text.strip())
        if not found:
            continue
        items = [i.strip() for i in re.split(r", and |, | and ", found["items"]) if i.strip()]
        word = (found.groupdict().get("level") or "").lower()
        level = "read_write" if word in ("write", "read and write") else "read" if word else ""
        github = "GitHub" in text or any("/" in i for i in items)
        if not level and github:
            return None  # "GitHub access" names no level: never guessed for a repository
        return found["bot"].strip(), items, level or "read", REPOSITORY if github else ""
    return None


def _named_bot(c: Any, name: Any) -> Any:
    name = re.sub(r"^the ", "", str(name or "").strip(), flags=re.I)
    rows = c.execute(
        "SELECT id FROM bots WHERE state<>'archived' AND (lower(slug)=lower(?) OR lower(display_name)=lower(?))",
        (name, name),
    ).fetchall()
    return "bot:" + rows[0]["id"] if len(rows) == 1 else None


def _everyone(row: Any) -> bool:
    return row["audience"] is None


def tie(c: Any, title: Any) -> Any:
    """[(subject, resource_type, id, level)] a title names with certainty, or None: one bot, a level, and each resource
    one that exists."""
    parsed = parse_title(title)
    if not parsed:
        return None
    bot, items, level, kind = parsed
    subject = _named_bot(c, bot)
    if not subject:
        return None
    out: list[tuple[str, str, str, str]] = []
    api_tools = _mod("api_tools")
    for item in items:
        # Only Everyone tools, with no asker to see the rest; several by the name, or a website tool, is not certain.
        tools: list[Row] = _tools(c, item, False, _everyone) if kind != REPOSITORY else []
        repo = _repository(c, item) if not tools else None
        if len(tools) == 1 and api_tools.kind_of(tools[0]) == "api":
            out.append((subject, TOOL, str(tools[0]["id"]), level))
        elif repo is not None:
            out.append((subject, REPOSITORY, str(repo["full_name"]), level))
        else:
            return None
    return out or None


def reconcile_tasks(c: Any, close: bool = True, limit: int = 500) -> Any:
    """Close each open free-text access task whose access now exists, when its title ties to one bot, one level and
    resources that each exist; leave every other. Returns [{task_id, title, close}]."""
    found: list[Row] = []
    for task in c.execute(
        "SELECT id, title FROM tasks WHERE status='open' AND (title LIKE 'Grant%' OR title LIKE 'Give %' "
        "OR title LIKE 'Add %') ORDER BY created_at LIMIT ?",
        (limit,),
    ).fetchall():
        tied = tie(c, task["title"])
        if not tied:
            continue
        rows = [
            {"subject": s, "resource_type": k, "resource_id": r, "level": lv, "resource_name": r}
            for s, k, r, lv in tied
        ]
        done = all(has(c, r) for r in rows)
        found.append({"task_id": task["id"], "title": task["title"], "close": done})
        if done and close:
            note = "Closed: the access it asks for exists now (" + "; ".join(_label(r) for r in rows) + ")."
            if H.attempt(c, H.task_close, H.TICO_ACTOR, task["id"], note) is not None:
                H.event(
                    c, H.TICO_ACTOR, "access.task_closed", task["id"], {"resources": [r["resource_id"] for r in rows]}
                )
    return found


def sweep(store: Any) -> Any:
    """The hourly backstop: open requests whose access exists by a path no write announced, and old access tasks."""
    with store.transaction() as c:
        if not _present(c):
            return "No access requests"
        closed = settled(c, via="sweep")
        # A request withdrawn before its withdrawal ended the wait (its tool deleted) still pauses its task: free it.
        for (rid,) in c.execute(
            "SELECT DISTINCT a.id FROM access_requests a JOIN task_reconnects r ON json_extract(r.fix,'$.request')=a.id "
            "WHERE a.state='withdrawn' AND r.fixed_at IS NULL"
        ).fetchall():
            _mod("reconnects").dropped(c, rid, ended="removed")
        tasks = [t for t in reconcile_tasks(c) if t["close"]]
    return f"Closed {len(closed)} requests and {len(tasks)} access tasks"


# ---------------------------------------------------------------------------------------------------- routes
router = api_routing.router()


def _vault(request: Request) -> "Vault":
    return request.app.state.vault


@router.post("/api/v2/access-requests")
def access_request_create(request: Request, body: AccessRequestBody, deps: Injected):
    """A bot asks for a level on a tool or a repository (a person or Agent Ops for a bot, `for_bot`): granted at once
    when it can be, else one card to each person who can grant it. Repeats count on the open request."""
    mutate = deps.mutate
    who = request.state.identity
    return mutate(request, body, lambda c: _create(request, deps, c, who, body))  # pyright: ignore[reportUnknownLambdaType]


def _create(request: Request, deps: Deps, c: Any, who: Any, body: Any) -> Any:
    validate_identity = _mod("auth").validate_identity
    auth = deps.auth
    validate_identity(c, who)
    who = auth.fresh_identity(c, who)
    if getattr(who, "support", None) or who.role not in ("owner", "human", "bot"):
        raise Problem("forbidden", "A bot, or a person for a bot, asks for access", 403)
    return ask(c, who, body, _vault(request), auth)


def _tap(request: Request, deps: Deps, rid: Any, fn: Any) -> Any:
    validate_identity = _mod("auth").validate_identity
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    with store.transaction() as c:
        validate_identity(c, who)
        who = auth.fresh_identity(c, who)
        return fn(c, who, rid, _vault(request), auth)


@router.post("/api/v2/access-requests/{rid}/grant")
def access_request_grant(request: Request, rid: str, deps: Injected, body: AccessGrantBody | None = None):
    """Grant on the card: the access given as this person, every other copy of the card resolved. `level` "read" is
    Read only on a request for Read and write."""
    level = body.level if body else None
    return _tap(request, deps, rid, lambda c, who, rid, vault, auth: grant(c, who, rid, vault, auth, level))  # pyright: ignore[reportUnknownLambdaType]


@router.post("/api/v2/access-requests/{rid}/decline")
def access_request_decline(request: Request, rid: str, deps: Injected):
    """Decline on the card: the request closes, and a task waiting on it is told."""
    return _tap(request, deps, rid, decline)


@router.post("/api/v2/access-requests/{rid}/take-back")
def access_request_take_back(request: Request, rid: str, deps: Injected):
    """Take back on a granted request's card (the connector's notice after an auto-approval)."""
    return _tap(request, deps, rid, take_back)


@router.get("/api/v2/access-requests/stats")
def access_request_stats(request: Request, deps: Injected, days: int = 7):
    """The last `days` of access requests in numbers: asked, reached people, approved at once, time to grant."""
    store = deps.store
    who = request.state.identity
    if getattr(who, "support", None) or who.role not in ("owner", "human", "bot"):
        raise Problem("forbidden", "A teammate reads these numbers", 403)
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
        return stats(c, max(1, min(int(days), 90)))
