"""Org routes: the bot list and bot pages, and the org view."""

import json
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from . import (
    agents,
    api_routing,
    lifecycle,
    profiles,
    read_cache,
    report_managers,
    report_order,
    rooms,
    routines,
    start_places,
    task_models,
    task_privacy as privacy,
    teammate_access,
    update_feeds,
    views,
    wake_presets,
)
from . import runner_online
from .bot_rows import BotRows
from .harnesses import normalize_fallback, output_style, resolve_harness, verbosity
from .settings_admin import SettingsAdmin, compact_at as compact_at_of
from .store import H, P, Problem, repo_url
from .api_contract import api_v2
from .api_answers.team import MentionCandidates
from .deps import Injected


@dataclass(frozen=True)
class Services:
    settings_admin: SettingsAdmin


def wire(app: Any, *, settings_admin: SettingsAdmin) -> None:
    app.state.org_routes_services = Services(settings_admin=settings_admin)


router = api_routing.router()

# What a caller who may only see a bot is told about it: its name, role, who runs it and who it
# reports to. Its status, machine, queue and configuration are its activity, which is Read.
SEE_ONLY = (
    "slug",
    "display_name",
    "state",
    "description",
    "team",
    "owner_id",
    "reports_to",
    "owners",
    "thread_mode",
    "temp",
    "access",
    "bot_owners",
    "onboarding_state",
    "private_tasks_default",
    "stage",
    "can_complete_onboarding",
)

# What a bot's row says about its activity, read per request (BotRows); the rest of the row is its profile.
ACTIVITY = (
    "task_flow",
    "draining",
    "claim_scoped",
    "claim_task",
    "status",
    "assignment",
    "online",
    "queued",
    "notes",
    "agent",
    "goal_active",
)


# What a bot's row reads from its declared config: GET /api/v2/bots?fields= naming none of these skips that work.
PROFILE = (
    "model",
    "runtime",
    "host",
    "effort",
    "session",
    "fallback",
    "description",
    "harness",
    "reports_to",
    "repo",
    "repo_url",
    "folder",
    "private_tasks_default",
    "template",
    "template_version",
    "update_subscriptions",
    "shared",
    "shared_from",
    "temp",
    "compact_at",
    "output_style",
    "verbosity",
    "task_model",
    "turns_at_once",
    "task_model_warning",
    "manages_reports",
    "wake",
    "profile",
    "thread_mode",
)


def _manager_id(c, reports):
    """The id of the bot a stored reports_to names: its id, or on old rows its slug (`general-manager`). Access is
    keyed by id, and a slug it does not know reads as Open, so look a manager up by this before deciding who sees it."""
    # By id first, which every bot's row answers without a read (H.bots primes it): no slug names another bot's id.
    boss = H.bot(c, reports) or H.resolve_bot(c, reports)
    return boss["id"] if boss else reports


def _bot_view(
    auth,
    settings,
    settings_admin,
    c,
    bot,
    level,
    access,
    registry_roster,
    registry_entries,
    who,
    rows,
    activity=True,
    wanted=None,
):
    """One bot as the bot list and the bot detail show it: everything for a caller who may read
    it, only its profile for one who may only see it. `rows` (backend/bot_rows.py) holds what
    was read for every bot in the answer. Without `activity`, the row stops before its ACTIVITY.
    `wanted`: the only fields the answer keeps (None for all), so the rest is never worked out."""

    def needs(*names):
        return wanted is None or any(name in wanted for name in names)

    row = dict(bot)
    # runtime, model and host are the bot's declaration (bot_settings); a bot with no declaration has none of them.
    # Tico is the only host there is, so a bot that declares none is a Tico bot.
    row.update({"model": "", "runtime": "", "host": "keeper"})
    config = rows.config(bot["id"])
    assignment = rows.assignments.get(bot["id"]) if level["read"] else None
    row["access"] = level
    row["team"] = config["team"] if config else None
    row["owner_id"] = config["owner_id"] if config else None
    row["revision"] = config["revision"] if config else None
    # `needs_setup` for a starter bot until it says its setup is done, then
    # `onboarded`; empty for every other bot (backend/onboarding.py).
    row["onboarding_state"] = (config["onboarding_state"] or "") if config else ""
    # Onboarding or Active (backend/lifecycle.py); a seat being recruited is not a bot and is never in this list.
    row["stage"] = lifecycle.stage(row["onboarding_state"])
    if row["stage"] == lifecycle.ONBOARDING:
        row["can_complete_onboarding"] = lifecycle.may_complete(auth, c, who, bot["id"])
        row["onboarding_ready"] = lifecycle.ready_of(config["config"]) if config else None
    if config and needs(*PROFILE):
        repo = config["repo"] or ("emp-" + bot["slug"])
        from .shared_bots import follow

        own = rows.declared(bot["id"])
        declared = follow(c, bot["id"], own, rows.config)
        row.update(
            {
                "model": declared.get("model") or "",
                "runtime": declared.get("runtime") or "",
                "host": declared.get("host") or "keeper",
            }
        )
        if declared.get("shared_from"):
            repo = declared.get("repo") or repo
            row.update(
                {
                    "model": declared.get("model") or "",
                    "runtime": declared.get("runtime") or "",
                    "effort": declared.get("reasoning_effort") or "",
                    "session": declared.get("session"),
                    "fallback": declared.get("fallback"),
                }
            )
        row.update(
            {
                "description": config["description"] or "",
                "harness": resolve_harness(declared, None),
                "reports_to": config["reports_to"],
                "repo": repo,
                "repo_url": repo_url(repo, settings.github_owner),
                # Its checkout's folder on a computer: clients find its files by this, never by its slug.
                "folder": H.bot_folder(bot["id"], declared),
                "private_tasks_default": H.private_tasks_default(c, "bot:" + bot["id"], rows.declared),
                "template": declared.get("template") or "",
                "template_version": declared.get("template_version") or "",
                "update_subscriptions": update_feeds.chosen(declared),
                "shared": bool(declared.get("shared")),
                "shared_from": str(declared.get("shared_from") or ""),
                "temp": bool(declared.get("temp")),
                "compact_at": compact_at_of(declared, rows.model(c, settings, declared)),
                # Claude Code's output style and Codex's verbosity; null is the harness's own.
                "output_style": output_style(declared),
                "verbosity": verbosity(declared),
                # What its tasks run on: a model (empty: its own), effort and context length; null is all the same.
                "task_model": task_models.stored(declared),
                "turns_at_once": start_places.bot_limit(own),
                # Plain words for a cheaper task model on a high-stakes bot, against its model now ("" else).
                "task_model_warning": task_models.warning(
                    c,
                    settings,
                    bot["id"],
                    declared,
                    task_models.of(declared),
                    rows.providers(c, settings),
                    lambda: rows.ok_askers(c),
                    repo=config["repo"] or "",
                    reads=lambda: rows.tool_reads(c, settings),
                )
                if needs("task_model_warning")
                else "",
                # Whether it changes its direct reports (backend/report_managers.py): on unless turned off.
                "manages_reports": report_managers.switch_on(declared),
                "wake": wake_presets.waits(declared),
                "profile": profiles.effective(declared),
                "thread_mode": config["thread_mode"] or rooms.thread_mode(c, bot["id"], config, own),
            }
        )
    if needs("owners"):
        configured = json.loads(config["owner_ids"]) if config and config["owner_ids"] else None
        owner_rows = (
            [rows.human(owner) for owner in configured]
            if configured is not None
            else P.primary_users(bot["id"], registry_roster, registry_entries())
        )
        row["owners"] = [P.brief(owner) for owner in owner_rows if owner]
    if needs("bot_owners"):
        row["bot_owners"] = settings_admin.owner_rows(c, bot["id"], config, registry_roster) if config else []
    if (
        row.get("reports_to")
        and not str(row["reports_to"]).startswith("human:")
        and not access.get(_manager_id(c, row["reports_to"]), auth.FULL)["see"]
    ):
        row["reports_to"] = ""  # defense-in-depth: a bot this caller may not see is never named to them
    if not level["read"]:
        return {k: v for k, v in row.items() if k in SEE_ONLY}
    if not activity:
        return row
    slug = bot["id"]
    row["task_flow"] = rows.task_flow.get(slug, {"going": 0, "waiting": 0})
    row["draining"] = slug in rows.draining
    # The one task its claims are limited to (POST /api/v2/bots/{bot}/control scope): its id when this reader
    # may read the task, or only that a limit is on.
    scope = rows.scopes.get(slug)
    scoped_task = H.task_untagged(c, scope) if scope and rows.wants("claim_task") else None
    row["claim_scoped"] = bool(scope)
    row["claim_task"] = scope if scoped_task and privacy.task_readable(c, who, scoped_task) else None
    status = rows.statuses.get(slug)
    row["status"] = privacy.status(c, who, dict(status), **rows.status_inputs[slug]) if status else status
    row["assignment"] = dict(assignment) if assignment else None
    if row["assignment"] and row["assignment"].pop("pinned", False):
        row["assignment"]["pinned"] = True
    row["online"] = bool(
        assignment and not assignment["revoked_at"] and runner_online.is_online(assignment["last_seen_at"])
    )
    row["queued"] = rows.queued.get(slug, 0)
    row["notes"] = rows.notes.get(slug, 0)
    harness = rows.external_harness(slug) if rows.wants("agent", "online") else None
    external = agents.presence(c, slug, harness, config=rows.declared(slug)) if harness else None
    row["agent"] = external["agent"] if external else None
    if external:
        row["online"] = external["online"]
    return row


@router.get(
    "/api/v2/bots",
    **api_v2(
        "Bots",
        "listBots",
        "Bots the caller can see, each with the caller's own access; ?can=read|write keeps the ones they can read or write to; ?fields= keeps only the named fields",
        "BotList",
        parameters={
            "fields": "Comma-separated field names (slug,revision): each row has only these, the ones it has. "
            "Naming none of a bot's activity (status, assignment, online, queued, notes, task_flow, draining, "
            "claim_scoped, claim_task, agent, goal_active) skips reading it, so the answer is much cheaper"
        },
    ),
)
def bots(
    request: Request,
    deps: Injected,
    include_archived: str | None = None,
    can: str | None = None,
    fields: str | None = None,
):
    """The bots the caller may see, each with `access` (their own see, read and write on it).
    `?can=read` or `?can=write` keeps only the bots they hold that level on; `?fields=` only the named fields."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    services: Services = request.app.state.org_routes_services
    who = request.state.identity
    auth.domain(who)
    if can not in (None, "", "read", "write"):
        raise Problem("can", "can is read or write", 422)
    wanted = [name for name in dict.fromkeys(f.strip() for f in (fields or "").split(",")) if name]
    activity = not wanted or any(name in ACTIVITY for name in wanted)
    # Of the activity, only what the named fields need is read (BotRows `fields`).
    shown_activity = [name for name in wanted if name in ACTIVITY] if wanted else None
    # Archived bots are gone from every picker; an admin view that needs them asks with ?include_archived=1.
    with_archived = (include_archived or "").lower() in ("1", "true", "yes")
    from .chat_goals import readable_active_many

    with store.read_transaction() as c:
        privacy.snapshot(c)
        registry_roster = views.roster(c, shared=True)  # only read below, as the entries are
        # Every bot's config, read only for a row whose owners come from it (a bot with no owner_ids of its own).
        entries_read = []

        def registry_entries():
            if not entries_read:
                entries_read.append(views.entries(c, settings.github_owner, shared=True))
            return entries_read[0]

        access = auth.bot_accesses(c, who)
        shown = []
        for bot in H.bots(c):
            level = access.get(bot["id"], auth.FULL)
            if not level["see"] or (can and not level[can]):
                continue
            if bot.get("state") == "archived" and not with_archived:
                continue
            shown.append((bot, level))
        readable_bots = {bot["id"] for bot, level in shown if level["read"]}
        rows = BotRows(
            c,
            who,
            [bot["id"] for bot, _ in shown],
            readable_bots,
            activity=activity,
            fields=shown_activity,
            visible_sql=auth.task_sql(c, who) if not wanted or "task_flow" in wanted else None,
        )
        active_goals = (
            readable_active_many(c, auth, who, rows.goals, readable_bots)
            if activity and rows.wants("goal_active")
            else {}
        )
        redact = teammate_access.bot_redactor(c, who, auth)  # people and groups the caller may not see
        out = []
        for bot, level in shown:
            row = _bot_view(
                auth,
                settings,
                services.settings_admin,
                c,
                bot,
                level,
                access,
                registry_roster,
                registry_entries,
                who,
                rows,
                activity,
                set(wanted) if wanted else None,
            )
            if activity and rows.wants("goal_active"):
                row["goal_active"] = bool(active_goals.get(bot["id"], False))
            row = redact(row)
            out.append({k: v for k, v in row.items() if k in wanted} if wanted else row)
        return out


def _cant_run(c, bot, who):
    """The bot page's top line (docs/dev/pipelines-v3.md S14): why the bot can't run, as the never-stuck check reads it
    (task_wakes.cannot_run), and the one fix a person makes, or None while it can run. A bot being made on a task
    says what that task waits on instead (`_making`)."""
    from . import task_wakes as W

    cause = W.cannot_run(c, "bot:" + bot)
    if not cause:
        return None
    if cause == W.BEING_SET_UP:
        made = _making(c, bot, who)
        if made:
            return made
    if cause == W.STATE_CAUSES["planned"]:
        # Nothing is making it: the Info tab has no step that finishes it, so say what does, with no button.
        line = W.cause_line(c, "bot:" + bot, cause)
        taker = "ask Agent Ops to take it live" if H.bot(c, H.FLEET_MAINTAINER) else "nobody is taking it live"
        return {"cause": f"{line}: {taker}", "fix": None}
    fixes = {
        W.STATE_CAUSES["paused"]: "resume",
        W.STATE_CAUSES["quarantined"]: "release_quarantine",
        W.ONBOARDING: "finish_setup",
        W.NO_COMPUTER: "assign_computer",
        W.CLOUD_STARTING: "open_computers",
        W.CLOUD_FAILED: "open_computers",
        W.RUNS_FAILING: "release_hold",
        W.RUNAWAY: "release_hold",
        W.LOGIN: "reconnect",
        W.COMPANY_PAUSED: "resume_company",
        W.CLOUD_LOCKED: "unlock_cloud",
        W.OUT_OF_CREDIT: "add_credit",
    }
    return {"cause": W.cause_line(c, "bot:" + bot, cause), "fix": fixes.get(cause)}


def _making(c, bot, who):
    """A planned bot being made on an open task (setup_live.making_task), as its page's top line says it: the ask
    on that task the bot waits on, the viewer's own first ("Builder 3 is waiting for your OK", with `open_ask`, the
    one button, opening it), else whose it is, else who is still making it. The task is named and linked only to
    a viewer who may open it. None when no task is making it (its go-live waits on the repository)."""
    from . import setup_live, task_engine as E, waiting_on as WO

    task_id = setup_live.making_task(c, bot)
    row = E.task(c, task_id) if task_id else None
    if not row:
        return None
    name = H.actor_name(c, "bot:" + bot)
    asks = [w for w in WO.of(c, row) if w.state == WO.PERSON and w.ask and w.who]
    ask = next((w for w in asks if w.who == who.actor), None) or (asks[0] if asks else None)
    task = {"id": row["id"], "title": row.get("title") or ""} if privacy.task_readable(c, who, row) else None
    if ask:
        mine = ask.who == who.actor
        whose = "your" if mine else H.actor_name(c, ask.who) + "'s"
        out = {
            "cause": f"{name} is waiting for {whose} OK",
            "fix": "open_ask" if mine and task else None,
            # Its words only to a viewer who may open the task they are on.
            "ask": {
                "kind": "ok",
                "mine": mine,
                **({"line": ask.line} if task else {}),
            },
        }
    else:
        out = {"cause": f"{H.actor_name(c, row['owner_id'])} is still setting up {name}", "fix": None}
    return {**out, **({"task": task} if task else {})}


@router.get(
    "/api/v2/bots/{bot}",
    **api_v2(
        "Bots",
        "getBot",
        "One bot: its profile for anyone who can see it; status, computer, queue and goals too for anyone who can read it",
        "BotDetail",
    ),
)
def bot_detail(request: Request, deps: Injected, bot: str):
    """One bot: the profile a caller who can see it gets (name, role, who runs it, who it reports
    to, who it works for), and for one who can read it also its status, machine, queue, goals and
    which of its routines are on."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    services: Services = request.app.state.org_routes_services
    who = request.state.identity
    auth.domain(who)
    with store.read_transaction() as c:
        row = H.resolve_bot(c, bot)
        if not row:
            raise Problem("not_found", "Bot not found", 404)
        bot = row["id"]
        auth.require_see(c, who, bot)
        config = next(iter(read_cache.configs(c, [bot])), None)
        watched = [bot] + ([_manager_id(c, config["reports_to"])] if config and config["reports_to"] else [])
        access = auth.bot_accesses(c, who, watched)
        level = access[bot]
        rows = BotRows(c, who, [bot], {bot} if level["read"] else set())
        value = _bot_view(
            auth,
            settings,
            services.settings_admin,
            c,
            row,
            level,
            access,
            views.roster(c, shared=True),
            lambda: views.entries(c, settings.github_owner, shared=True),
            who,
            rows,
        )
        if config and level["read"]:
            value["goals"] = config["goals"] or ""
            fallback = value.get("fallback") if value["shared_from"] else rows.declared(bot).get("fallback")
            value["fallback"] = normalize_fallback(fallback)
        if level["read"]:
            value["cant_run"] = _cant_run(c, bot, who)
            # What stops its queued work, in the chat's words with the claim's code and fix (#3967 AC-9).
            from .thread_bot_status import _manages, own_wait
            from . import threads as wait_threads

            value["wait"] = own_wait(
                c,
                bot,
                detailed=bool(level.get("write")),
                manages=_manages(c, wait_threads.viewer(None, who), bot),
            )
            value["routines"] = routines.of_bot(c, bot)
            watcher_rows = (
                c.execute(
                    "SELECT name, runner_id, finished_at, every, exit_code, timed_out "
                    "FROM watcher_runs WHERE bot IN (?, ?) ORDER BY name",
                    (bot, value.get("slug") or bot),
                ).fetchall()
                if H._has_table(c, "watcher_runs")
                else []
            )
            runners = (
                {str(r[0]): str(r[1] or r[0]) for r in c.execute("SELECT id, label FROM runners")}
                if watcher_rows
                else {}
            )
            value["watchers"] = [
                {
                    "name": str(w["name"]),
                    "where": runners.get(str(w["runner_id"]), str(w["runner_id"])),
                    "last": w["finished_at"],
                    "every": w["every"],
                    "exit_code": w["exit_code"],
                    "timed_out": bool(w["timed_out"]),
                }
                for w in watcher_rows
            ]
        reports = value.get("reports_to") or ""
        if reports.startswith("human:"):
            person = rows.human(reports[6:])
            value["reports_to_name"] = (person or {}).get("name") or reports[6:]
        elif reports:
            reports_bot = H.resolve_bot(c, reports) or {}  # its id, or its slug on old rows (`general-manager`)
            value["reports_to_name"] = reports_bot.get("display_name") or reports_bot.get("slug") or reports
        if value.get("owner_id"):
            value["owner_name"] = (rows.human(value["owner_id"]) or {}).get("name") or value["owner_id"]
        return teammate_access.bot_redactor(c, who, auth)(value)


@router.get(
    "/api/v2/org",
    **api_v2(
        "Team chart",
        "getOrg",
        "Humans, the bots the caller can see and reports_to; ?can=read|write keeps the bots they can read or write to",
        "Org",
    ),
)
def org(request: Request, deps: Injected, person: str | None = None, team: str | None = None, can: str | None = None):
    """The mixed people-and-bots org chart. Bots use this (and `tico team show` / `tico_team_show`) to
    find who handles a kind of work and how to reach them. Only the bots the caller may see,
    each with `access`, its `reports_to`, its `report_position` there, its `team` (its group's id), its `department` (its group's name)
    and its `template`; the groups come with their `parent`, `order` and `lead`; `?can=read` or `?can=write`
    keeps those they hold that level on."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    if can not in (None, "", "read", "write"):
        raise Problem("can", "can is read or write", 422)
    with store.read_transaction() as c:
        access = auth.bot_accesses(c, who)
        roster, configs = views.roster(c, shared=True), views.entries(c, shared=True)
        archived = H.archived_bots(c)
        # A bot's bare person id in reports_to is that person (backend/people.py).
        view = P.org_view(roster, configs, archived, person_id=person or "", team=team or "", bare_people=True)
        for row in view["bots"]:
            row["reports_to"] = P._clean((configs.get(row["id"]) or {}).get("reports_to"))
        live = {row["id"]: row for row in H.bots(c)}
        # A stored reports_to names a bot by its id or its slug; no slug names another bot's id (resolve_bot).
        by_ref = {**{row["slug"]: row for row in live.values() if row.get("slug")}, **live}
        bots = []
        by_id = {row["id"]: row for row in view["bots"]}
        departments = P.bot_departments(configs, roster, archived)

        # On the chart: what the caller may see.
        def drawn(slug):
            return access.get(slug, auth.FULL)["see"]

        for row in view["bots"]:
            level = access.get(row["id"], auth.FULL)
            if not drawn(row["id"]) or (can and not level[can]):
                continue
            bot = live.get(row["id"]) or {}
            shown: dict[str, Any] = {
                **row,
                "slug": bot.get("slug") or row["id"],
                "name": bot.get("slug") or row["id"],
                "display_name": bot.get("display_name") or row["display_name"],
                "department": departments.get(row["id"], ""),
                "template": configs.get(row["id"], {}).get("template") or "",
                "status": bot.get("state") or "",
                "access": level,
                "onboarding_state": configs.get(row["id"], {}).get("onboarding_state") or "",
            }
            # A bot the caller may not see is not in the chart, so those under it hang
            # from the nearest thing above it that is: another bot, else its person or department.
            parent, seen = row["org_parent"], set()
            while parent.startswith("b:") and parent[2:] in by_id and parent not in seen and not drawn(parent[2:]):
                seen.add(parent)
                parent = by_id[parent[2:]]["org_parent"]
            shown["org_parent"] = parent
            reports = row["reports_to"]
            boss = None if not reports or reports.startswith("human:") else by_ref.get(reports)
            if (
                reports
                and not reports.startswith("human:")
                and not access.get(boss["id"] if boss else reports, auth.FULL)["see"]
            ):
                shown["reports_to"] = (
                    parent[2:]
                    if parent.startswith("b:")
                    else ("human:" + parent[2:] if parent.startswith("p:") else "")
                )
                # Its manager is not theirs to see, so not theirs to name either (not even the teammate it now hangs
                # from: backend/names.py would name a `human:` one).
                shown["reports_to_name"] = None
            elif boss:
                # A bot manager is stored as its id or, on old rows, its slug (`general-manager`); names.py only names
                # `human:`/`bot:` actors, so name it here as GET /api/v2/bots/{bot} does. Seen is what counts, not
                # being on this list: `?can=`, `?person=` and `?team=` leave out managers the caller may still see.
                shown["reports_to_name"] = boss.get("display_name") or boss.get("slug") or reports
            bots.append(shown)
        # Recruiting seats hang where a bot in that place would; one under a bot the caller may not see hangs from
        # the nearest thing above it that they may, like that bot's own reports.
        placed = (
            {"b:" + r["id"] for r in bots}
            | {"p:" + r["id"] for r in view["people"]}
            | {"g:" + r["id"] for r in view["org_groups"]}
        )
        seats, every = [], lifecycle.all_seats(c)
        open_seats = sorted(
            (seat for seat in every.values() if seat["closed_at"] is None),
            key=lambda seat: (seat["created_at"], seat["id"]),
        )
        parents = {}
        for seat in open_seats:
            parent, seen = lifecycle.org_parent(seat, roster, configs, archived, every, True), set()
            while parent.startswith("b:") and parent[2:] in by_id and parent not in seen and not drawn(parent[2:]):
                seen.add(parent)
                parent = by_id[parent[2:]]["org_parent"]
            parents[seat["id"]] = parent

        def shown_here(parent, seen=()):
            """A seat under a seat is on this view while the top seat of its branch is."""
            if parent.startswith("s:") and parent[2:] in parents and parent not in seen:
                return shown_here(parents[parent[2:]], (*seen, parent))
            return parent in placed

        for seat in open_seats:
            parent = parents[seat["id"]]
            if (person or team) and not shown_here(parent):
                continue
            shown = {
                k: v
                for k, v in dict(seat).items()
                if k in ("id", "title", "description", "team", "created_at", "agent", "agent_name", "request_state")
            }
            reports = seat["reports_to"]
            if reports and not reports.startswith("human:") and not access.get(reports, auth.FULL)["see"]:
                reports = (
                    parent[2:]
                    if parent.startswith("b:")
                    else ("human:" + parent[2:] if parent.startswith("p:") else "")
                )
            seats.append(
                {
                    **shown,
                    "kind": "seat",
                    "stage": lifecycle.RECRUITING,
                    "reports_to": reports,
                    "org_parent": parent,
                }
            )
        for row in bots:
            row["stage"] = lifecycle.stage(row["onboarding_state"])
        # Each group's lead (`bot:<id>` or `person:<id>`) while it is a teammate of the group (CONTRACT §3); a bot
        # lead the caller may not see on the chart leads nothing on theirs.
        from . import groups as G

        on_chart = {row["id"] for row in bots}
        for group in view["org_groups"]:
            lead = G.lead_of(group["id"], roster, configs)
            group["lead"] = "" if lead.startswith("bot:") and lead[4:] not in on_chart else lead
        # People and groups the caller may not see are left out, and what hung under them moves up.
        people_hidden, groups_hidden = teammate_access.unseen(c, who, auth)
        # A place counts among the reports of the manager it was given under, so it goes with that manager.
        places = report_order.placed(c)

        def place_of(key):
            manager, at = places.get(key, ("", None))
            kind, _, ident = manager.partition(":")
            seen = ident not in people_hidden if kind == "human" else drawn(ident)
            return at if seen else None

        for row in bots:
            row["report_position"] = place_of("bot:" + row["id"])
        for row in view["people"]:
            row["report_position"] = place_of("human:" + row["id"])
        return teammate_access.redact_chart(
            {**view, "bots": bots, "seats": seats}, roster, people_hidden, groups_hidden
        )


@router.get(
    "/api/v2/mentions",
    **api_v2(
        "Team chart",
        "searchMentions",
        "Whom an @ picker offers: the people and agents /api/v2/org shows the caller, best match for `q` first, "
        "each with the handle to insert",
        MentionCandidates,
        parameters={
            "q": "What follows the @ so far; empty: everyone, in the same order",
            "task": "A task id, short id or #number: its people come first",
            "thread": "A thread id: a direct chat (or a thread under one) offers only its members",
            "limit": "At most this many, 1 to 50 (default 8)",
        },
    ),
)
def mentions(
    request: Request,
    deps: Injected,
    q: str = "",
    task: str | None = None,
    thread: str | None = None,
    limit: int = 8,
):
    """The @ picker's candidates (backend/mention_search.py): never the caller, never an archived agent."""
    store = deps.store
    auth = deps.auth
    from . import mention_search

    with store.read_transaction() as c:
        return mention_search.search(c, auth, request.state.identity, q=q, task=task, thread=thread, limit=limit)
