"""Copy a bot, and copy a skill between bots (docs/creating-bots.md, "Copy a bot").

A copy is an ordinary bot that belongs to whoever asked. Nothing ties it to the original but `copied_from: {bot, sha}` on its
record, which says where it came from.

The server holds no bot repository (backend/bot_tools.py), so these routes decide and record, and Agent Ops's computer moves the
files in the workspace (clients/botcopy.py): the route checks the requester's rights, registers the new bot within their
limit, copies the model settings, grants the credentials the requester may grant and answers with what is left to do. Every
route is one Agent Ops may call as the requester (backend/agent_ops_act.py): the server's own checks are the gate.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import Request

from . import api_routing
from . import models as M
from . import built_on, providers
from .credentials import administrator, ask_admin_detail, effective_grant
from .github_app import repo_of
from .harnesses import EXTERNAL_HARNESSES, resolve_harness
from .store import H, Problem
from . import bot_settings as BS
from .deps import Injected, of

if TYPE_CHECKING:
    from .credentials import Vault
    from .github_app import GitHubApp
    from .settings_admin import SettingsAdmin

READ_PERMISSIONS = {"contents": "read", "metadata": "read"}


def _json(value):
    try:
        value = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        value = None
    return value if isinstance(value, dict) else {}


def folder(c, bot):
    """The folder the bot's checkout has on a computer, as recorded (H.bot_folder): the client finds its files by this,
    never by its slug, which a rename changes while the folder stays."""
    row = BS.one(c, bot)
    return H.bot_folder(bot, _json(row["config"] if row else None))


_NUMBER = re.compile(r"-\d+$")
_NUMBERED_NAME = re.compile(r"\s+\d+$")


def free_slug(c, original):
    """The copy's slug: the original's name with the first free number from 2, so `builder` gives `builder-2`, and a copy
    of `builder-2` gives `builder-3`."""
    base = _NUMBER.sub("", original)[:70]
    for n in range(2, 100):
        slug = f"{base}-{n}"
        if not H.resolve_bot(c, slug):
            return slug
    raise Problem("duplicate", "Give the copy a name of its own (slug)", 409)


def free_display_name(c, original):
    """The copy's display name: the original's with the first number from 2 that no bot has, so "Builder" gives "Builder 2"."""
    base = (_NUMBERED_NAME.sub("", original.strip()) or original.strip())[:90]
    taken = {(row["display_name"] or "").strip().lower() for row in c.execute("SELECT display_name FROM bots")}
    names = [f"{base} {n}".strip() for n in range(2, 100)]
    return next((name for name in names if name.lower() not in taken), names[-1])


def model_settings(c, settings_admin, settings, bot, config):
    """(choice, effort, harness) for the copy: the original's where it is a model the company still offers and runs, else the company's
    default. A bot run by an external agent (a Hermes profile) has no model of its own to copy."""
    company = providers.load(c, settings)
    choice = settings_admin.models.get(config.get("model"))
    harness = resolve_harness(config, None)
    effort = bot.get("effort") or config.get("reasoning_effort")
    if (
        not choice
        or choice.get("deprecated")
        or harness in EXTERNAL_HARNESSES
        or (company["enabled"] and not providers.runtime_enabled(choice["runtime"], company["enabled"], choice))
    ):
        choice = settings_admin.models.get(company.get("model")) or next(
            (m for m in settings_admin.models.values() if not m.get("deprecated")), None
        )
        effort = harness = None
        if not choice:
            raise Problem("model", "Choose the company's AI provider first (Settings > Providers)", 422)
    return choice, settings_admin._effort(choice, None, effort), settings_admin._harness(choice, None, harness)


def credentials_for(c, vault, who, original, slug, tools, needed):
    """What the original's tools need, as `{granted, needs}`: a credential the original holds from the vault is granted to the copy when
    the requester is a credential administrator; anything else is reported as "needs credential X" for Agent Ops to ask for."""
    wanted = {}
    for entry in [*tools, *needed]:
        if entry.get("env"):
            wanted.setdefault(entry["env"], entry.get("service") or "")
    granted, needs = [], []
    admin = administrator(c, who, vault.admins)
    # A key of a tool the requester may not see (backend/api_tools.py `visible`) is as if the original did not hold it.
    from .api_tools import hidden_keys

    hidden = hidden_keys(c, who, vault.admins)
    for env, service in sorted(wanted.items()):
        held = [
            row
            for row in c.execute("SELECT * FROM credentials WHERE env=? AND ciphertext IS NOT NULL ORDER BY id", (env,))
            if row["id"] not in hidden and effective_grant(c, row["id"], "bot:" + original)
        ]
        item = {"env": env, "service": service}
        if not held:
            needs.append(
                {**item, "needs": f"needs credential {env}", "detail": "The original has no stored credential for it."}
            )
        elif not admin:
            needs.append(
                {
                    **item,
                    "needs": f"needs credential {env}",
                    "detail": ask_admin_detail(c, vault.admins, "give a bot a credential"),
                }
            )
        else:
            c.execute("SAVEPOINT copy_grant")
            try:
                vault.grant(c, who, held[0]["id"], "bot:" + slug)
            except Problem as exc:
                c.execute("ROLLBACK TO copy_grant")
                needs.append({**item, "needs": f"needs credential {env}", "detail": exc.detail})
            else:
                granted.append({**item, "credential": held[0]["name"]})
            c.execute("RELEASE copy_grant")
    return {"granted": granted, "needs": needs}


@dataclass(frozen=True)
class Services:
    settings_admin: "SettingsAdmin"
    place_now: Callable[..., Any]


def wire(app: Any, *, settings_admin: "SettingsAdmin", place_now: Callable[..., Any]) -> None:
    """The settings admin and the placement the copy routes use, kept on the app where the old install call stood."""
    app.state.bot_copy_services = Services(settings_admin=settings_admin, place_now=place_now)


def _services(request: Request) -> Services:
    return request.app.state.bot_copy_services


def _person(request):
    auth = of(request).auth
    who = request.state.identity
    auth.domain(who)
    if who.role not in ("owner", "human"):
        raise Problem("forbidden", "Only people copy bots; Agent Ops does it as the person who asked", 403)
    return who


def _declared(c, bot, settings):
    """The original's tools as its computer last reported them: the variable each needs."""
    from .bot_tools import _state

    return [
        {"service": e.get("service") or "", "env": e.get("env") or ""}
        for e in _state(c, settings, bot)["raw"]
        if str(e.get("env") or "").isupper()
    ]


router = api_routing.router()


@router.post("/api/v2/bots/{bot}/copy")
def copy_bot(request: Request, bot: str, body: M.BotCopy, deps: Injected):
    """A new bot, planned, owned by the requester and reporting to them, from the original's model settings. Needs read on
    the original and counts toward the requester's bot limit like any bot they add."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.store.settings
    settings_admin = _services(request).settings_admin
    place_now = _services(request).place_now
    who = _person(request)
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)

    def work(c):
        original = H.bot(c, bot)
        if not original:
            raise Problem("not_found", "Bot not found", 404)
        auth.require_read(c, who, bot)
        if auth.system_bot(bot):
            raise Problem("system_bot", "Built-in bots cannot be copied; add one from the catalog instead", 409)
        row = settings_admin._config(c, bot)
        config = _json(row["config"])
        slug = body.slug or free_slug(c, original["slug"])
        display = body.display_name.strip() or free_display_name(c, original["display_name"])
        choice, effort, harness = model_settings(c, settings_admin, settings, original, config)
        created = settings_admin.create_bot(
            c,
            who,
            M.BotDefinitionCreate(
                slug=slug,
                display_name=display,
                description=row["description"] or "",
                reports_to="human:" + H.actor_id(who.actor),
                status="planned",
                repo="",
                model=choice["id"],
                effort=effort,
                harness=harness,
                owners=[],
            ),
        )
        copy_id = H.resolve_bot(c, slug)["id"]
        made = settings_admin._config(c, copy_id)
        declared = _json(made["config"])
        declared["copied_from"] = {"bot": bot, "sha": body.sha}
        BS.write(c, copy_id, declared)
        credentials = credentials_for(
            c,
            _vault(request),
            who,
            bot,
            copy_id,
            [t.model_dump() for t in body.tools],
            _declared(c, bot, settings),
        )
        # The copy's history is made after this, in Agent Ops's workspace, so only the computer Agent Ops's turn runs on (its
        # assignment, for a card the person clicked) holds it until GitHub does: recorded, its first placement goes there
        # and another computer is refused, with GitHub or without (backend/built_on.py).
        if who.via == "botops":
            agent_ops = c.execute("SELECT runner_id FROM assignments WHERE bot='botops'").fetchone()
            built_on.remember(c, copy_id, who.runner_id or (agent_ops["runner_id"] if agent_ops else ""))
        placed = None
        if body.computer:  # an older Agent Ops; today's `tico bot copy` places after the build
            c.execute("SAVEPOINT copy_place")
            try:
                placed = place_now(c, who, copy_id, body.computer, False)
            except Problem as exc:
                c.execute("ROLLBACK TO copy_place")
                placed = {"placed": False, "problem": exc.detail}
            c.execute("RELEASE copy_place")
        H.event(
            c,
            who.actor,
            "bot.copied",
            copy_id,
            {
                "from": bot,
                "sha": body.sha,
                "with_memory": body.with_memory,
                "granted": [g["env"] for g in credentials["granted"]],
            },
        )
        return {
            **created,
            "copied_from": {"bot": bot, "sha": body.sha},
            "with_memory": body.with_memory,
            "original_repo": row["repo"] or "emp-" + original["slug"],
            "original_folder": folder(c, bot),
            "folder": folder(c, copy_id),
            "credentials": credentials,
            **({"placement": placed} if placed else {}),
        }

    return mutate(request, body, work)


def _vault(request: Request) -> "Vault":
    vault: Vault = request.app.state.vault
    return vault


def _github(request: Request) -> "GitHubApp":
    github: GitHubApp = request.app.state.github_app
    return github


@router.post("/api/v2/bots/{bot}/repository-read-token")
def repository_read_token(request: Request, bot: str, body: M.Empty, deps: Injected):
    """A short-lived, read-only GitHub token for one bot's repository, for Agent Ops to clone it when that bot runs on another
    computer (a copy or a skill is made from its files). Only Agent Ops acting for a person who may read the bot gets one."""
    store = deps.store
    auth = deps.auth
    settings_admin = _services(request).settings_admin
    who = _person(request)
    if who.via != "botops":
        raise Problem(
            "forbidden",
            "Only Agent Ops, acting for the person who asked, is given a token to read a bot's repository",
            403,
        )
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        if not H.bot(c, bot):
            raise Problem("not_found", "Bot not found", 404)
        auth.require_read(c, who, bot)
        app_row = _github(request).row(c)
        repo = (
            repo_of(settings_admin._config(c, bot)["repo"] or "emp-" + H.bot(c, bot)["slug"], app_row["org"])
            if app_row
            else None
        )
    if not repo or repo.split("/")[0].lower() != app_row["org"].lower():
        return {"configured": False}
    token, expires = _github(request).mint([repo], READ_PERMISSIONS)[:2]
    with store.transaction() as c:
        H.event(c, who.actor, "bot.repository_read", bot, {"repository": repo})
    return {"configured": True, "token": token, "expires_at": expires, "repository": repo}


@router.post("/api/v2/bots/{bot}/skills/copy")
def copy_skill(request: Request, bot: str, body: M.SkillCopy, deps: Injected):
    """Copy `skills/<skill>/` from this bot into others. Needs read on this one and the right to change each target: a skill
    is part of a bot's instructions, so only someone who manages the target may add one. The computer that holds the
    repositories commits it."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    settings_admin = _services(request).settings_admin
    who = _person(request)
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)

    def work(c):
        if not H.bot(c, bot):
            raise Problem("not_found", "Bot not found", 404)
        auth.require_read(c, who, bot)
        targets, ids = [], []
        for slug in dict.fromkeys(body.to):
            slug = (H.resolve_bot(c, slug) or {}).get("id", slug)
            row = H.bot(c, slug)
            if slug == bot:
                raise Problem("same_bot", "Name a different bot to copy the skill to", 422)
            if not row or row["state"] == "archived":
                raise Problem("not_found", f"No bot {slug} to copy to", 404)
            auth.require_write(c, who, slug)
            settings_admin._manager(c, who, slug)
            # The answer names each target by slug and by the folder its checkout has (a rename keeps the folder):
            # the client finds its files there. The audit names ids.
            targets.append(
                {
                    "bot": row["slug"],
                    "folder": folder(c, slug),
                    "repo": settings_admin._config(c, slug)["repo"] or "emp-" + row["slug"],
                }
            )
            ids.append(slug)
        H.event(c, who.actor, "bot.skill_copy_requested", bot, {"skill": body.skill, "to": ids})
        return {"skill": body.skill, "from": bot, "from_folder": folder(c, bot), "to": targets}

    return mutate(request, body, work)
