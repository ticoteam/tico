"""Computer, placement, runner, agent sync and attempt routes."""

import anyio

from . import area_hooks
from . import built_on, execution_machines, hubdb_pools, pool_scheduler
from . import cloud_machines
from .channel_hooks import CLOSED_COMPLETION, VoicePhase, calls
from . import runner_online
from . import runner_versions
from . import run_header
from . import org_rule_check
from . import placement as placing
from .auth import Identity
from .execution import runner_repository, reset_bot_sessions, verified_revoked_repository
from . import fleet_check as fleet_check_module
from .screen import listing as screen_listing
from .performance import listing as performance_listing

from . import bot_settings as BS
from .execution import CLAIM_PICKS, ClaimFaults
from .store import H
from . import models as M
from .store import P
from pathlib import Path
import json
import time
from fastapi.responses import PlainTextResponse
from .store import Problem
from fastapi import Request
from . import agents
from . import bot_settings_routes
from .store import encode
from . import external_sync
from . import flight
from . import go_live_routes
from . import personal_tokens
from . import task_privacy as privacy
from . import rooms
from .credential_cards import scrub_attempt
from . import provenance_clock
from . import start_places
from . import teammate_access
from .auth import validate_identity
from . import views
from .api_contract import api_v2, error
from . import api_routing
from .deps import Injected
from .fast_json import answering_json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Services:
    """What this module's routes take from create_app besides Deps, set by `placement`."""

    admin_only: Callable[..., Any]
    delegated_identity: Callable[..., Any]
    settings_admin: Any
    risky: Callable[..., Any]
    propose_card: Callable[..., Any]
    task_view: Callable[..., Any]
    closed_computer: Callable[..., Any]
    placement_summary: Callable[..., Any]
    history_on_github: Callable[..., Any]
    place_now: Callable[..., Any]
    computer_rows: Callable[..., Any]


def services(request: Request) -> Services:
    return request.app.state.fleet_runner_routes_services


def placement(
    admin_only,
    app,
    auth,
    delegated_identity,
    execution,
    mutate,
    onboarding,
    propose_card,
    risky,
    send,
    settings,
    settings_admin,
    store,
    task_view,
    telemetry,
):
    """Build the placement closures, keep what the routes need on `Services`, and add this module's routes with
    go_live_routes' and bot_settings_routes' between them, in their order. Returns (computer_rows, place_now)."""

    def closed_computer(c, who, bot, runner_id):
        """An admin placing a member's bot on a computer that is neither the member's own nor open to members'
        bots: allowed, but through Agent Ops only with the admin's own click."""
        runner = c.execute(
            "SELECT owner_id,accepts_member_bots FROM runners WHERE id=? AND revoked_at IS NULL", (runner_id,)
        ).fetchone()
        config = c.execute("SELECT owner_id FROM bot_config WHERE bot=?", (bot,)).fetchone()
        return bool(
            runner
            and config
            and not runner["accepts_member_bots"]
            and runner["owner_id"] != config["owner_id"]
            and auth.member_bot(c, bot)
            and auth.bot_admin(who)
        )

    def placement_summary(c, bot, runner_id):
        runner = c.execute("SELECT label,accepts_member_bots FROM runners WHERE id=?", (runner_id,)).fetchone()
        return (
            "Place "
            + ((H.bot(c, bot) or {}).get("display_name") or bot)
            + " on "
            + (runner["label"] if runner else "a computer")
            + (
                ", a computer that takes members' bots"
                if runner and runner["accepts_member_bots"]
                else ", a computer that does not take members' bots"
            )
        )

    def find_computer(c, name):
        """A computer by id or label (any case), or a refusal that lists the ones there are."""
        rows = c.execute("SELECT id,label FROM runners WHERE revoked_at IS NULL ORDER BY label").fetchall()
        hit = [r for r in rows if r["id"] == name or r["label"].strip().lower() == str(name).strip().lower()]
        if len(hit) != 1:
            raise Problem(
                "not_found",
                ("No computer is called " + name if not hit else "More than one computer is called " + name)
                + ". The computers: "
                + (", ".join(r["label"] for r in rows) or "none yet"),
                404,
            )
        return hit[0]

    def history_on_github(bot):
        """Before the write (GitHub is never called while holding it): for a never-placed bot built on a computer,
        whether GitHub holds its history yet (True, False, or None when it cannot be learned). None for any other bot."""
        with store.read() as c:
            if not built_on.computer(c, bot):
                return None
            repository = runner_repository(c, settings, bot)  # "" when Tico does not use it: history is only there
        service = getattr(app.state, "github_app", None)
        return service.repository_history(repository) if service and repository else None

    def place_now(c, who, bot, computer="", history=None, verified_repository=None, pool_id=None):
        """`tico bot place`: on the computer named, or the one the company's own rule picks (backend/placement.py).
        A new bot whose history is only on the computer that built it goes there first (`history` is not True): that
        computer publishes it to GitHub, and from then on it can move like any other."""
        settings_admin._manager(c, who, bot)
        row = H.bot(c, bot)
        if not row:
            raise Problem("not_found", "Bot not found", 404)
        current = c.execute(
            "SELECT a.*,r.label,r.revoked_at FROM assignments a JOIN runners r ON r.id=a.runner_id WHERE a.bot=?",
            (bot,),
        ).fetchone()
        wanted = find_computer(c, computer) if computer else None
        if (
            current
            and not current["revoked_at"]
            and not pool_id
            and (not wanted or wanted["id"] == current["runner_id"])
        ):
            if wanted and closed_computer(c, who, bot, wanted["id"]):
                # An admin who names the closed computer a member's bot is already on means it to run there.
                runner = c.execute("SELECT * FROM runners WHERE id=?", (wanted["id"],)).fetchone()
                if risky(who) and not execution_machines.can_run(c, bot, runner, placed=True):
                    return propose_card(
                        c,
                        who,
                        "POST",
                        "/api/v2/bots/" + bot + "/place",
                        {"computer": wanted["id"]},
                        placement_summary(c, bot, wanted["id"]),
                    )
                if execution_machines.keep_closed(c, bot, runner):
                    H.event(c, who.actor, "bot.placement_changed", bot, {"runner": wanted["id"], "sessions_reset": 0})
            return {"bot": bot, "computer": current["label"], "placed": False, "already": True}
        from .agents import external_harness

        if external_harness(c, bot):
            raise Problem("harness", "This bot is run by an external agent; it has no computer to place it on", 422)
        built = built_on.computer(c, bot) if history is not True else None
        if built and wanted and wanted["id"] != built["id"]:
            raise Problem(
                "history_elsewhere",
                f"{row['slug']}'s repository was built on {built['label']} and "
                + ("Tico could not check GitHub's copy" if history is None else "is not on GitHub yet")
                + f", so {wanted['label']} could not get it. Put it on {built['label']} first (`tico bot go-live {row['slug']} --computer "
                f"\"{built['label']}\"`): {built['label']} publishes it to GitHub, and then it can move",
                409,
            )
        from . import cloud_machines

        if pool_id:
            options = [m for m in pool_scheduler.options(c, pool_id, bot) if not built or built["id"] == m["id"]]
            if not options:
                return {"bot": bot, "placed": False, "already": False, "waiting": True}
        else:
            options = [wanted] if wanted else [built] if built else placing.candidates(c, bot)
        if not options and (first := cloud_machines.first_home(c, bot)):
            options = [first]  # a cloud-mode bot whose own machine is not made yet: the shared one first
        if not options and cloud_machines.hosted_offered(c, settings) and cloud_machines.adopt(c, bot, who.actor):
            # A Tico Cloud bot whose cloud machine has not enrolled yet: it is assigned there when it does
            # (cloud_machines.enrolled), so nothing is refused while the machine is on its way.
            machine = cloud_machines.coming(c, bot)
            if machine and machine["status"] == "out_of_credit":
                raise Problem("out_of_credit", f"Out of credit: {machine['label']} can't start. Add credit first", 409)
            if machine and machine["status"] == "failed":
                raise Problem(
                    "cloud_computer_failed",
                    f"{machine['label']} didn't start: {machine['words']}. See Settings > Computers",
                    409,
                )
            if machine:
                return {"bot": bot, "computer": machine["label"], "placed": False, "already": False, "waiting": True}
        if not options:
            raise Problem(
                "no_computer",
                "No computer can take this bot yet: add one, choose one by name, or ask an admin to open one to "
                "members' bots",
                409,
            )
        generation = current["generation"] if current else 0
        refusal = None
        for runner in options:
            if not runner["id"]:
                from .execution import stranded

                if current and (blocked := stranded(c, settings, bot, current["runner_id"], None, verified_repository)):
                    raise Problem("repository_unpublished", blocked, 409)
                pool_scheduler.reserve(c, bot, runner["key"], who.actor)
                return {"bot": bot, "placed": False, "already": False, "waiting": True}
            if current and current["runner_id"] == runner["id"]:
                return {"bot": bot, "computer": runner["label"], "placed": False, "already": True}
            if risky(who) and closed_computer(c, who, bot, runner["id"]):
                return propose_card(
                    c,
                    who,
                    "POST",
                    "/api/v2/bots/" + bot + "/assignment",
                    {"runner_id": runner["id"], "expected_generation": generation},
                    placement_summary(c, bot, runner["id"]),
                )
            c.execute("SAVEPOINT place_now")
            try:
                execution.assign(
                    c,
                    who,
                    bot,
                    M.Assignment(runner_id=runner["id"], expected_generation=generation),
                    verified_repository=verified_repository,
                )
            except Problem as exc:
                c.execute("ROLLBACK TO place_now")
                c.execute("RELEASE place_now")
                if wanted:
                    raise
                refusal = exc
                continue
            c.execute("RELEASE place_now")
            return {"bot": bot, "computer": runner["label"], "placed": True, "already": False}
        assert refusal is not None  # options is not empty, so a place that failed left its refusal
        raise refusal

    def computer_rows(c, who):
        from .performance import load_statuses
        from . import usage_limits
        from .start_places import summaries, describe as describe_turns
        from .health import agent_ops

        online = {r["id"] for r in runner_online.online_rows(c)}
        # Agent Ops keeps every computer running, so it reads each one as an admin does (accounts stay hidden).
        everyone = who.role == "owner" or auth.bot_admin(who) or agent_ops(who)
        mine = H.actor_id(who.actor)
        readable = auth.bot_accesses(c, who)
        # One pass for every computer's bots (not one SELECT per runner).
        placed, _ = views.assignments_by_runner(c)
        overflow_ids = cloud_machines.overflow_runner_ids(c)
        rows = []
        # One Default for the whole listing: each computer's summary reuses pools/groups/spend memos.
        limits = usage_limits.company(c)
        runners = list(c.execute("SELECT * FROM runners_with_state WHERE revoked_at IS NULL ORDER BY label"))
        # One pass for every computer's turn counts and load (not one summary and one load per computer).
        turn_counts = summaries(c, [r["id"] for r in runners], settings, limits)
        loads = load_statuses(c, [r["id"] for r in runners])
        entries = runner_versions.entries(c)
        versions = runner_versions.load(c)
        for r in runners:
            counts = turn_counts[r["id"]]
            turns = {"turn_counts": counts, "turn_summary": describe_turns(counts)}
            detailed = everyone or r["owner_id"] == mine or r["accepts_member_bots"]
            if not detailed:
                if who.role == "bot":
                    # Discovery and load do not grant access to repositories, logs or operator identity. Its release
                    # and how it starts do: without them a closed computer reads as one that never reported (#4374).
                    update = runner_versions.bot_view(versions.get(r["id"]))
                    update.update(runner_versions.starts(entries.get(r["id"]), r["id"] in online))
                    update["wanted_release"] = runner_versions.target(versions.get(r["id"]))["version"]
                    rows.append(
                        {
                            "id": r["id"],
                            "label": r["label"],
                            "online": r["id"] in online,
                            "platform": r["platform"] or "",
                            "accepts_member_bots": False,
                            "version": r["version"] or "",
                            "release": update["release"],
                            "update": update,
                            **loads[r["id"]],
                            **turns,
                        }
                    )
                continue
            bots = [bot for bot in placed.get(r["id"]) or [] if (readable.get(bot) or {}).get("see")]
            rows.append(
                {
                    "id": r["id"],
                    "label": r["label"],
                    "online": r["id"] in online,
                    "platform": r["platform"] or "",
                    "owner_id": r["owner_id"],
                    "accepts_member_bots": bool(r["accepts_member_bots"]),
                    "bots": bots,
                    "overflow": r["id"] in overflow_ids,
                    "turns_at_once": r["turns_at_once"],
                    "turn_limit": start_places.turn_limit(r),
                    **screen_listing(r),
                    **performance_listing(r),
                    **views.computer_details(c, r, who, auth),
                    **loads[r["id"]],
                    **turns,
                }
            )
            rows[-1]["update"].update(runner_versions.starts(entries.get(r["id"]), r["id"] in online))
        return rows

    app.state.fleet_runner_routes_services = Services(
        admin_only=admin_only,
        delegated_identity=delegated_identity,
        settings_admin=settings_admin,
        risky=risky,
        propose_card=propose_card,
        task_view=task_view,
        closed_computer=closed_computer,
        placement_summary=placement_summary,
        history_on_github=history_on_github,
        place_now=place_now,
        computer_rows=computer_rows,
    )
    api_routing.include(app, router)
    go_live_routes.wire(
        app,
        auth=auth,
        execution=execution,
        history_on_github=history_on_github,
        onboarding=onboarding,
        place_now=place_now,
        send=send,
        settings_admin=settings_admin,
        telemetry=telemetry,
    )
    api_routing.include(app, go_live_routes.router)
    api_routing.include(app, after_go_live_router)
    bot_settings_routes.wire(
        app,
        closed_computer=closed_computer,
        delegated_identity=delegated_identity,
        execution=execution,
        placement_summary=placement_summary,
        propose_card=propose_card,
        risky=risky,
        settings_admin=settings_admin,
        reset_bot_sessions=reset_bot_sessions,
    )
    api_routing.include(app, bot_settings_routes.router)
    api_routing.include(app, runner_router)
    return computer_rows, place_now


def completion(
    auth,
    rule_message_audience,
    rule_public,
    rule_target,
    rule_task_audience,
    rule_update_audience,
):
    """Register the held reply's replay and return rule_audiences; the completion's routes are `completion_router`."""

    @org_rule_check.replayer("reply")
    def rule_replay_reply(c, bot, hold, replay, ingest, gate=None):
        """A held turn reply, posted as the completion would have posted it."""
        from .execution import reply_target, split_runner_notices, work_task_id

        msg = H.message(c, replay["message"])
        if not msg:
            raise Problem("not_found", "The message this reply answered is gone", 409)
        conv = H.conversation(c, msg["conversation_id"])
        assert conv is not None  # a reply goes to its message's conversation
        tid = work_task_id(msg, conv)
        task = H.task(c, tid) if tid else None
        target = msg["sender_id"] if msg["kind"] == "ask" else reply_target(msg, conv, task)
        refs = {"turn_id": replay["attempt"], **({"task": tid} if task else {})}
        # The completion's own destination check, as the run it came from: a private task or meeting the reply drew
        # on that its reader lost since the hold keeps it from going there.
        privacy.require_destination(
            c, Identity(bot.actor, "bot", attempt_id=replay["attempt"]), target, conv["id"], refs, msg
        )
        text, _ = split_runner_notices(replay["text"])
        with H.session_of(bot.actor, bot.actor):  # the run's reply, in its agent's session on a task's thread
            sent = H.say(
                c,
                bot.actor,
                target,
                org_rule_check.warned_text(gate, text),
                conversation_id=conv["id"],
                in_reply_to=msg["id"],
                refs=refs,
            )
        return {"message": sent}

    def reply_audience(c, bot, replay):
        from .execution import reply_target, work_task_id

        msg = H.message(c, replay["message"])
        if not msg:
            raise Problem("not_found", "The message this reply answered is gone", 409)
        conv = H.conversation(c, msg["conversation_id"])
        tid = work_task_id(msg, conv)
        return [reply_target(msg, conv, H.task(c, tid) if tid else None)]

    def rule_audiences():
        """Who each held write would reach now, from its replay data, counted as its route's check counted them:
        Send anyway refuses a hold whose audience moved (org_rule_check._same_audience)."""

        def task_row(c, bot, replay):
            return auth.task(c, bot, auth.resolve_task(c, bot, replay["task"]))

        def message(c, bot, replay):
            return rule_message_audience(c, bot, M.MessageCreate.model_validate(replay["body"]))

        def note(c, bot, replay):
            return [rule_target(c, bot, M.NoteCreate.model_validate(replay["body"]).to)]

        def task_create(c, bot, replay):
            body = M.TaskFile.model_validate(replay["body"])
            return [rule_target(c, bot, body.owner), *(org_rule_check.company(c) if rule_public(body) else [])]

        def task_update(c, bot, replay):
            return rule_update_audience(c, bot, M.TaskUpdate.model_validate(replay["body"]), task_row(c, bot, replay))

        def comment_edit(c, bot, replay):
            body = M.TaskComment.model_validate(replay["body"])
            return rule_task_audience(c, task_row(c, bot, replay), bot.actor, body.text)

        return {
            "message": message,
            "note": note,
            "task_create": task_create,
            "task_update": task_update,
            # A hand-off (task_owner) and the other v3 task writes count their own: backend/task_moves_routes.py.
            "bulk": task_update,
            # A comment counts its own (task_comments_routes.comment_audience: its to, Reply, askers and @mentions).
            "comment_edit": comment_edit,
            "reply": reply_audience,
        }

    return rule_audiences


router = api_routing.router()


@router.post("/api/v2/bots/{bot}/assignment")
def assign(request: Request, bot: str, body: M.Assignment, deps: Injected):
    caller = request.state.identity
    with deps.store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    verified = verified_revoked_repository(deps.store, request.app.state.github_app, deps.auth, caller, bot)

    def work(c):
        who = services(request).delegated_identity(c, caller, body.on_behalf_of) if body.on_behalf_of else caller
        if services(request).risky(who) and services(request).closed_computer(c, who, bot, body.runner_id):
            return services(request).propose_card(
                c,
                who,
                "POST",
                "/api/v2/bots/" + bot + "/assignment",
                body.model_dump(exclude={"on_behalf_of"}),
                services(request).placement_summary(c, bot, body.runner_id),
            )
        return request.app.state.execution.assign(c, who, bot, body, verified_repository=verified)

    return deps.mutate(request, body, work)


def health_checks(request, deps, who):
    """What is wrong with the bots this person may see, most urgent first, each with its one fix."""
    deps.auth.domain(who)
    with deps.store.read_transaction() as c:  # one snapshot: company-wide reads are shared by every bot's row
        result = fleet_check_module.check(c, who, deps.auth, deps.settings)
        result["computers"] = services(request).computer_rows(c, who)
        result["services"] = views.team_services(c, who, deps.auth)
        from . import health
        from .onboarding import config_view

        checks = health.view(
            c,
            who,
            deps.settings,
            deps.auth,
            getattr(request.app.state, "github_app", None),
            config_view(c, deps.settings, who),
            include_storage=False,
        )["checks"]
        result["checks"] = checks
        for check in checks:
            if check["status"] not in ("warn", "bad", "unknown") and not check.get("items"):
                continue
            items: list[dict[str, Any]] = list(check.get("items") or ())
            counts = check.get("counts") or {}
            # The detailed task rows are permission-filtered and capped; preserve the aggregate warning.
            if not items or (
                check["id"] == "never_stuck"
                and sum(counts.get(key, 0) for key in ("broken", "no_one", "idle_bot")) > len(items)
            ):
                items.append({"bot": "", "name": check["label"], "text": check["summary"], "fixes": check["fixes"]})
            for item in items:
                fixes = item.get("fixes") or []
                result["issues"].append(
                    {
                        **item,
                        "kind": item.get("kind") or check["id"],
                        "severity": "high"
                        if check["status"] == "bad"
                        else "low"
                        if check["status"] == "info"
                        else "medium",
                        "fix": item.get("fix")
                        or "; ".join(f["label"] + (": " + f["href"] if f["href"] else "") for f in fixes),
                    }
                )

        result["issues"].sort(key=lambda i: (fleet_check_module.ORDER[i["severity"]], i["name"].lower(), i["kind"]))
        result["counts"] = {
            level: sum(i["severity"] == level for i in result["issues"]) for level in fleet_check_module.ORDER
        }
        return result


@router.get("/api/v2/health/issues")
def health_issues(request: Request, deps: Injected):
    """What is wrong with the bots this person may see, most urgent first, each with its one fix. The Assistant
    also gets the live team snapshot (views.fleet_snapshot) with it."""
    who = request.state.identity
    checked = health_checks(request, deps, who)
    if getattr(who, "via", None) == "assistant":
        from .views import fleet_snapshot

        with deps.store.read() as c:
            snapshot = fleet_snapshot(c, deps.auth, who, services(request).task_view)
        return {**snapshot, **{key: checked[key] for key in ("checks", "issues", "services", "counts")}}
    return checked


@router.get("/api/v2/computers")
def computers(request: Request, deps: Injected):
    """The computers a person may put a bot on; company bots can discover every computer's load.
    Newly discoverable computers expose no repositories, logs or operator identity."""
    who = request.state.identity
    deps.auth.domain(who)
    # One snapshot, so the per-computer lookups share read_cache across every computer.
    with deps.store.read_transaction() as c:
        return {
            "computers": services(request).computer_rows(c, who),
            "services": views.team_services(c, who, deps.auth),
            "services_scope": "team",
        }


@router.post("/api/v2/bots/{bot}/place", **api_v2("Computers", "placeBot", "Place a bot in a Pool or on a computer"))
def place_bot(request: Request, bot: str, body: M.BotPlace, deps: Injected):
    who = request.state.identity
    with deps.store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    history = services(request).history_on_github(bot)
    verified = verified_revoked_repository(deps.store, request.app.state.github_app, deps.auth, who, bot)

    def run(c):
        if body.pool and body.computer:
            raise Problem("validation", "Choose either a Pool or a computer", 400)
        pid = hubdb_pools.find(c, body.pool)["id"] if body.pool else None
        result = services(request).place_now(c, who, bot, body.computer, history, verified, pool_id=pid)
        if (pid or body.computer) and any(result.get(k) for k in ("placed", "already", "waiting")):
            hubdb_pools.set_bot(c, bot, pid, who.actor)
            if pid:
                result["pool"] = pid
        return result

    return deps.mutate(request, body, run)


# The routes go_live_routes adds come here (placement).
after_go_live_router = api_routing.router()


@after_go_live_router.post(
    "/api/v2/computers/{rid}/turns-at-once",
    **api_v2(
        "Computers",
        "setComputerTurnsAtOnce",
        "Set the most turns a computer runs at once: null is automatic (its own capacity), 0 pauses it",
        "ComputerTurnLimit",
    ),
)
def runner_turns_at_once(request: Request, rid: str, body: M.RunnerTurnsAtOnce, deps: Injected):
    """How many turns a computer runs at once; null is automatic, its own capacity, and 0 pauses it: turns running
    finish and no new one starts, a person's message included. Owners and admins."""
    who = request.state.identity

    def work(c):
        services(request).admin_only(who, "sets how many turns a computer runs at once")
        row = c.execute("SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (rid,)).fetchone()
        if not row:
            raise Problem("not_found", "Computer not found", 404)
        c.execute("UPDATE runners SET turns_at_once=? WHERE id=?", (body.turns_at_once, rid))
        # The computer's next heartbeat reads the new limit (runner-rs events.rs: a "capacity" change).
        c.execute(
            "INSERT INTO changes(topic,kind,subject_id,created_at) VALUES('runner','capacity',?,?)", (rid, H.now())
        )
        H.event(
            c, who.actor, "runner.turns_at_once", rid, {"before": row["turns_at_once"], "after": body.turns_at_once}
        )
        return {
            "turns_at_once": body.turns_at_once,
            "turn_limit": start_places.turn_limit({**dict(row), "turns_at_once": body.turns_at_once}),
        }

    return deps.mutate(request, body, work)


@after_go_live_router.post(
    "/api/v2/computers/{rid}/label",
    **api_v2(
        "Computers",
        "renameComputer",
        "Rename a computer: 1 to 100 characters, trimmed; owners and admins",
        "ComputerRenamed",
        responses={
            "404": error("not_found: no such computer, or it was removed"),
            "403": error("forbidden: only owners and admins rename a computer"),
        },
    ),
)
def runner_label(request: Request, rid: str, body: M.RunnerLabel, deps: Injected):
    """Rename a computer. A cloud machine made again keeps the name. Owners and admins."""
    from . import cloud_machines
    from .execution import rename

    who = request.state.identity

    def work(c):
        services(request).admin_only(who, "renames a computer")
        row = c.execute("SELECT label FROM runners WHERE id=? AND revoked_at IS NULL", (rid,)).fetchone()
        if not row:
            raise Problem("not_found", "Computer not found", 404)
        if row["label"] != body.label:
            rename(c, rid, row["label"], body.label)
            cloud_machines.named(c, rid, body.label)
            # Its bots' assignments carry the computer's name (computer_label): the runner reads them again.
            c.execute(
                "INSERT INTO changes(topic,kind,subject_id,created_at) VALUES('runner','assignments',?,?)",
                (rid, H.now()),
            )
            H.event(c, who.actor, "runner.renamed", rid, {"before": row["label"], "after": body.label})
        return {"label": body.label}

    return deps.mutate(request, body, work)


@after_go_live_router.post("/api/v2/computers/{rid}/member-bots")
def runner_member_bots(request: Request, rid: str, body: M.RunnerMemberBots, deps: Injected):
    """Whether a computer takes the bots members create. Owners and admins."""
    from . import plan_exits

    who = request.state.identity

    def work(c):
        services(request).admin_only(who, "says which computers take members' bots")
        if not c.execute("SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL", (rid,)).fetchone():
            raise Problem("not_found", "Computer not found", 404)
        c.execute("UPDATE runners SET accepts_member_bots=? WHERE id=?", (int(body.accepts), rid))
        if body.accepts:
            # Open to every member's bot now: closing it again later must not bring back who was let in before.
            execution_machines.forget_closed(c, runner_id=rid)
        else:
            plan_exits.replace_closed(c, rid)
        H.event(c, who.actor, "runner.member_bots", rid, {"accepts": body.accepts})
        return {"accepts_member_bots": body.accepts}

    return deps.mutate(request, body, work)


@after_go_live_router.post("/api/v2/computers/{rid}/gateway-fallback")
def runner_gateway_fallback(request: Request, rid: str, body: M.RunnerGatewayFallback, deps: Injected):
    """Whether this computer's turns run on Tico Gateway when its plans run out (backend/models_preset.py
    computer_falls_back). Off by default; owners and admins turn it on."""
    who = request.state.identity

    def work(c):
        services(request).admin_only(who, "says which computers fall back to Tico Gateway")
        if not c.execute("SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL", (rid,)).fetchone():
            raise Problem("not_found", "Computer not found", 404)
        c.execute("UPDATE runners SET gateway_fallback=? WHERE id=?", (int(body.on), rid))
        H.event(c, who.actor, "runner.gateway_fallback", rid, {"on": body.on})
        return {"gateway_fallback": body.on}

    return deps.mutate(request, body, work)


# An external agent (a Hermes profile) is a bot with a standing credential instead of a
# computer: a person mints it here, the agent's box heartbeats with it, and the same token
# is the bearer for the MCP endpoint and the `tico` CLI (docs/hermes-agents.md).
@after_go_live_router.post("/api/v2/bots/{bot}/agent-credential")
def agent_credential(request: Request, bot: str, body: M.Empty, deps: Injected):
    who = request.state.identity

    def work(c):
        nonlocal bot
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        personal_tokens.no_minting(who, "Create an agent credential")
        services(request).settings_admin._manager(c, who, bot)
        if not H.bot(c, bot):
            raise Problem("not_found", "Bot not found", 404)
        issued = agents.issue_credential(c, who, bot)
        request.app.state.onboarding.hand_off(c)  # the Assistant's own agent may be what the first run waits for
        if who.via == "botops":
            # A token never reaches Agent Ops's model. The old one has stopped; the profile pairs again and the
            # person's approval (Agent Ops can give it) hands the new one to the profile.
            return {
                "bot": bot,
                "harness": issued["harness"],
                "created_at": issued["created_at"],
                "rotated": True,
                "detail": "The previous credential has stopped working. The token is not shown here: run "
                "`python3 hermes_agent.py pair` on the profile's computer and approve its code.",
            }
        # Machine credentials bypass the person sign-in at the runner hostname, the same
        # address runners enroll at; the public one would answer with the login page.
        return {
            **issued,
            "setup": agents.setup_snippet(deps.settings.runner_url, bot, issued["token"], issued["harness"]),
        }

    return deps.mutate(request, body, work)


@after_go_live_router.post("/api/v2/bots/{bot}/agent-credential/revoke")
def agent_credential_revoke(request: Request, bot: str, body: M.Empty, deps: Injected):
    who = request.state.identity

    def work(c):
        nonlocal bot
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        services(request).settings_admin._manager(c, who, bot)
        return agents.revoke_credential(c, who, bot)

    return deps.mutate(request, body, work)


# A person's bots on another platform (Grok Bot, Dots), synced in by the agent itself with the
# person's own sign-in: created under them on the chart, transcripts copied, instructions kept.
def external_sync_run(request, body, deps):
    # Images are fetched before the write, never while holding it, and only for a sync that would be accepted.
    with deps.store.read() as c:
        external_sync.precheck(c, services(request).settings_admin, request.state.identity, body)
    images = external_sync.prefetch_images(
        deps.store, request.app.state.blobs, body, person=H.actor_id(request.state.identity.actor)
    )
    return deps.mutate(
        request,
        body,
        lambda c: external_sync.sync(
            c, deps.auth, services(request).settings_admin, request.state.identity, body, images
        ),
    )


@after_go_live_router.post("/api/v2/external/sync")
def external_agent_sync(request: Request, body: external_sync.ExternalSync, deps: Injected):
    return external_sync_run(request, body, deps)


@after_go_live_router.post("/api/v2/grokbot/sync")  # older Grok routines
def grokbot_sync(request: Request, body: external_sync.ExternalSync, deps: Injected):
    return external_sync_run(request, body.model_copy(update={"provider": "grokbot"}), deps)


@after_go_live_router.post("/api/v2/agents/heartbeat")
def agent_heartbeat(request: Request, body: M.AgentHeartbeat, deps: Injected):
    return deps.mutate(request, body, lambda c: agents.heartbeat(c, request.state.identity, body))


@after_go_live_router.get("/api/v2/agents/setup-script", response_class=PlainTextResponse)
@api_routing.guarded(public_auth="sign_in")
def agent_setup_script(request: Request):
    """The one-file connector the agent's box downloads (clients/hermes_agent.py). Open source, holds no
    secret, and needs no sign-in: a profile with no credential yet fetches it to pair."""
    return (Path(__file__).resolve().parents[1] / "clients" / "hermes_agent.py").read_text()


@after_go_live_router.get("/api/v2/agents/sync-skill", response_class=PlainTextResponse)
@api_routing.guarded(public_auth="sign_in")
def agent_sync_skill():
    """The "Tico sync" skill (skills/tico-sync/SKILL.md) the connector installs next to the agent and refreshes on
    `update`. Open source, no secret, no sign-in: the same door as the connector."""
    return (Path(__file__).resolve().parents[1] / "skills" / "tico-sync" / "SKILL.md").read_text()


def client_address(request, settings):
    from .client_ip import client_ip, ip_bucket

    return ip_bucket(client_ip(request, settings))


# Pairing (docs/hermes-agents.md): the first two calls need no sign-in; approving and declining are a person's,
# or Agent Ops's as the person who asked it.
@after_go_live_router.post("/api/v2/agents/pairings", status_code=201)
@api_routing.guarded(public_auth="sign_in")
def agent_pairing_create(request: Request, body: M.AgentPairingCreate, deps: Injected):
    request.app.state.execution.refuse_in_rehearsal("Agent pairings")
    with deps.store.transaction() as c:
        return agents.create_pairing(c, body, client_address(request, deps.settings))


@after_go_live_router.get("/api/v2/agents/pairings/{pairing_id}")
@api_routing.guarded(public_auth="sign_in")
def agent_pairing_poll(request: Request, pairing_id: str, deps: Injected):
    secret = request.headers.get("x-pairing-secret", "")
    # Read first so unauthenticated polls and 404s never take the write lock unless an active pairing expired.
    with deps.store.read() as c:
        result = agents.poll_pairing(c, pairing_id, secret, expire=False)
    if result is None:
        with deps.store.transaction() as c:
            result = agents.poll_pairing(c, pairing_id, secret)
    return {**result, "url": deps.settings.runner_url} if result["state"] == "approved" else result


@after_go_live_router.get("/api/v2/agents/pairing-preview")
def agent_pairing_show(request: Request, code: str, deps: Injected):
    with deps.store.read() as c:
        return agents.show_pairing(c, request.state.identity, code)


@after_go_live_router.post("/api/v2/agents/pairings/approve")
def agent_pairing_approve(request: Request, body: M.AgentPairingApprove, deps: Injected):
    who = request.state.identity
    personal_tokens.no_minting(who, "Approve a pairing")
    request.app.state.execution.refuse_in_rehearsal("Agent pairings")

    def work(c):
        paired = agents.approve_pairing(c, who, services(request).settings_admin._manager, body.code, body.bot)
        request.app.state.onboarding.hand_off(c)  # the Assistant's own agent may be what the first run waits for
        return paired

    return deps.mutate(request, body, work)


@after_go_live_router.post("/api/v2/agents/pairings/decline")
def agent_pairing_decline(request: Request, body: M.AgentPairingDecline, deps: Injected):
    who = request.state.identity
    return deps.mutate(request, body, lambda c: agents.decline_pairing(c, who, body.code))


@after_go_live_router.post("/api/v2/bots/{bot}/owners")
def owners(request: Request, bot: str, body: M.BotOwners, deps: Injected):
    who = request.state.identity

    def work(c):
        nonlocal bot
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        services(request).settings_admin._manager(c, who, bot)
        config = c.execute(BS.ROW_SQL + " WHERE bc.bot=?", (bot,)).fetchone()
        if not config:
            raise Problem("not_found", "Bot not found", 404)
        if config["revision"] != body.expected_revision:
            raise Problem("version_conflict", "Agent configuration changed; refresh before saving owners", 409)
        owner_ids = list(dict.fromkeys(body.owners))
        rows = [H.human(c, owner) for owner in owner_ids]
        missing = [owner for owner, row in zip(owner_ids, rows, strict=False) if not row]
        if missing:
            raise Problem("not_found", "Unknown person: " + ", ".join(missing), 404)
        before = services(request).settings_admin.snapshot(c, bot, "owners")
        c.execute("UPDATE bot_config SET owner_ids=?,revision=revision+1 WHERE bot=?", (encode(owner_ids), bot))
        if rooms.thread_mode(c, bot) == rooms.SHARED:
            rooms.sync_shared_room(c, deps.auth, bot)
        services(request).settings_admin.record(c, who.actor, bot, "owners", before, owner_ids)
        H.event(c, who.actor, "bot.owners_changed", bot, {"owners": owner_ids})
        return {"bot": bot, "owners": [P.brief(row) for row in rows], "revision": config["revision"] + 1}

    return deps.mutate(request, body, work)


@after_go_live_router.get(
    "/api/v2/bots/{bot}/access",
    **api_v2(
        "Bots",
        "getBotAccess",
        "Who may see, read and write to a bot (its managers only; docs/permissions.md)",
        "BotAccessView",
        responses={
            "403": error("forbidden: only the bot's managers read its access"),
            "404": error("not_found: no such bot"),
        },
    ),
)
def bot_access_read(request: Request, bot: str, deps: Injected, on_behalf_of: str = ""):
    """Who may see, read and write to this bot (docs/permissions.md). For the people who manage it."""
    who = request.state.identity
    deps.auth.domain(who)
    with deps.store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        if on_behalf_of:
            who = services(request).delegated_identity(c, who, on_behalf_of)
        if not H.bot(c, bot):
            raise Problem("not_found", "Bot not found", 404)
        deps.auth.require_see(c, who, bot)
        return services(request).settings_admin.access(c, who, bot)


@after_go_live_router.post("/api/v2/bots/{bot}/access")  # the same write for the tools, whose client only posts
@after_go_live_router.put(
    "/api/v2/bots/{bot}/access",
    **api_v2(
        "Bots",
        "setBotAccess",
        "Set who may see, read and write to a bot; send the revision you read (409 version_conflict otherwise)",
        "BotAccessView",
        responses={
            "403": error("forbidden: only the owner, an admin or someone who manages the bot changes its access"),
            "404": error("not_found: no such bot, or one the caller may not see"),
            "409": error(
                "version_conflict: the bot's settings changed since they were read; refresh and send the new "
                "revision. unchanged: that is already who has access"
            ),
        },
    ),
)
def bot_access_write(request: Request, bot: str, body: M.BotAccess, deps: Injected):
    caller = request.state.identity

    def work(c):
        nonlocal bot
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        deps.auth.domain(caller)
        who = services(request).delegated_identity(c, caller, body.on_behalf_of) if body.on_behalf_of else caller
        if not H.bot(c, bot):
            raise Problem("not_found", "Bot not found", 404)
        deps.auth.require_see(c, who, bot)
        return services(request).settings_admin.set_access(c, who, bot, body)

    return deps.mutate(request, body, work)


# A person's and a group's See, Read and Write, the bots' shape (backend/teammate_access.py, docs/permissions.md).
# Whoever manages them reads and changes it: the person themselves and whoever they report up to, a group's leads,
# the admins and the owner. Agent Ops does it as the person who asked.
def teammate_access_read(request, deps, target, on_behalf_of=""):
    who = request.state.identity
    deps.auth.domain(who)
    with deps.store.read() as c:
        if on_behalf_of:
            who = services(request).delegated_identity(c, who, on_behalf_of)
        return teammate_access.view(c, who, target, deps.auth)


def teammate_access_write(request, deps, target, body):
    caller = request.state.identity

    def work(c):
        deps.auth.domain(caller)
        who = services(request).delegated_identity(c, caller, body.on_behalf_of) if body.on_behalf_of else caller
        return teammate_access.save(
            c,
            who,
            target,
            body.model_dump(exclude={"on_behalf_of"}),
            deps.auth,
            via="botops" if who.via == "botops" else None,
        )

    return deps.mutate(request, body, work)


@after_go_live_router.get(
    "/api/v2/humans/{pid}/access",
    **api_v2(
        "Team chart",
        "getPersonAccess",
        "Who may see, read and write to a person (themselves, whoever they report up to, admins; docs/permissions.md)",
        "TeammateAccessView",
    ),
)
def person_access_read(request: Request, pid: str, deps: Injected, on_behalf_of: str = ""):
    """Who may see, read and write to this person (docs/permissions.md). For whoever manages them."""
    return teammate_access_read(request, deps, "human:" + pid, on_behalf_of)


@after_go_live_router.post("/api/v2/humans/{pid}/access")  # the same write for the tools, whose client only posts
@after_go_live_router.put(
    "/api/v2/humans/{pid}/access",
    **api_v2(
        "Team chart",
        "setPersonAccess",
        "Set who may see, read and write to a person; send the revision you read (409 version_conflict otherwise)",
        "TeammateAccessView",
    ),
)
def person_access_write(request: Request, pid: str, body: M.TeammateAccess, deps: Injected):
    return teammate_access_write(request, deps, "human:" + pid, body)


@after_go_live_router.get(
    "/api/v2/groups/{gid}/access",
    **api_v2(
        "Team chart",
        "getGroupAccess",
        "Who may see, read and write to a group (its leads and admins; docs/permissions.md)",
        "TeammateAccessView",
    ),
)
def group_access_read(request: Request, gid: str, deps: Injected, on_behalf_of: str = ""):
    """Who may see, read and write to this group (docs/permissions.md). For its leads and the admins."""
    return teammate_access_read(request, deps, "group:" + gid, on_behalf_of)


@after_go_live_router.post("/api/v2/groups/{gid}/access")
@after_go_live_router.put(
    "/api/v2/groups/{gid}/access",
    **api_v2(
        "Team chart",
        "setGroupAccess",
        "Set who may see, read and write to a group; send the revision you read (409 version_conflict otherwise)",
        "TeammateAccessView",
    ),
)
def group_access_write(request: Request, gid: str, body: M.TeammateAccess, deps: Injected):
    return teammate_access_write(request, deps, "group:" + gid, body)


@after_go_live_router.post("/api/v2/bots/register")
def bot_register(request: Request, body: M.BotRegister, deps: Injected):
    """Register a bot with the server (planned), as the person asking: the record Agent Ops then builds the
    repository for. They become its owner. Needs `create_bots` (or Admin), and stays within the limit of
    active bots each member may have. Registering a slug you already own answers with it (`created: false`)."""
    caller = request.state.identity

    def work(c):
        deps.auth.domain(caller)
        who = services(request).delegated_identity(c, caller, body.on_behalf_of) if body.on_behalf_of else caller
        if who.role not in ("owner", "human"):
            raise Problem("forbidden", "Only people register bots", 403)
        created = services(request).settings_admin.register(c, who, body)
        if body.build and body.template:
            made_bot = H.resolve_bot(c, created["slug"])
            assert made_bot is not None  # services(request).settings_admin.register just made it
            bot_id = made_bot["id"]
            current = request.app.state.onboarding._declared(c, bot_id)
            if not created["created"] and current.get("template") != body.template:
                raise Problem("template", "Change the bot's template in its definition before building it", 409)
            created.update(
                request.app.state.onboarding.attach_template(
                    c,
                    who,
                    bot_id,
                    body.template,
                    body.instructions,
                    queue_build=True,
                    title_prefix=body.title_prefix,
                )
            )
        return created

    return deps.mutate(request, body, work)


@after_go_live_router.post("/api/v2/bots/{bot}/co-owners")
def bot_co_owners(request: Request, bot: str, body: M.BotCoOwners, deps: Injected):
    """Add or remove people who own a bot. Any of its owners may; whoever it reports up to and the Admins
    are owners without being listed."""
    caller = request.state.identity

    def work(c):
        nonlocal bot
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        deps.auth.domain(caller)
        who = services(request).delegated_identity(c, caller, body.on_behalf_of) if body.on_behalf_of else caller
        if not H.bot(c, bot):
            raise Problem("not_found", "Bot not found", 404)
        deps.auth.require_see(c, who, bot)
        return services(request).settings_admin.co_owners(c, who, bot, body.add, body.remove)

    return deps.mutate(request, body, work)


# The routes bot_settings_routes adds come here (placement).
runner_router = api_routing.router()


@runner_router.post("/api/v2/jobs/claim")
async def claim(request: Request, body: M.Claim, deps: Injected):
    return await anyio.to_thread.run_sync(_claim, request, body, deps, limiter=request.app.state.claim_threads)


def _claim(request: Request, body: M.Claim, deps: Injected):
    # A read first: an idle runner asks every fraction of a second and must not take the write lock.
    with deps.store.read() as c:
        if body.bot:
            # The runner names a bot by its id; a slug (an older runner, or a person's command) means the same bot.
            body = body.model_copy(update={"bot": (H.resolve_bot(c, body.bot) or {}).get("id", body.bot)})
        selected, failed = [], ClaimFaults()
        idle = request.app.state.execution.idle_claim(
            c, request.state.identity, body, request.headers.get("idempotency-key"), selected, failed
        )
        if idle is not None:
            return idle
        # Only a registered computer's claim cleans up: anyone else is refused before any write.
        due = request.app.state.execution.runner(
            c, request.state.identity
        ) is not None and request.app.state.execution.maintenance_due(c, request.state.identity)
        if c.in_transaction:
            c.rollback()
    if due:
        # Lapsed leases go back in the queue in a short write of their own, before the read below chooses: the
        # claim's write then rechecks one job instead of choosing again under the lock (TK-INSRN53V).
        deps.store.write(request.state.identity, request.app.state.execution.maintain)
        selected.clear()
    stale: list[str] = []

    def plan():
        """Choose in one read snapshot, which ends before the write takes the lock and rechecks the choice."""
        with deps.store.read() as c:
            return request.app.state.execution.plan_claim(c, request.state.identity, body, failed=failed, skip=stale)

    # Only a pick from _idle_claim proves the notice sweep was empty. plan() skips that check.
    notices_checked = bool(selected)
    # A job whose checks raised on this snapshot is held by the write below, which takes the next candidate.
    if not selected and not failed:
        selected.append(plan())

    fresh_claim = False
    finance_for: list[str] = []
    prompt_ctx: dict[str, object] = {}

    def work(write):
        nonlocal fresh_claim
        fresh_claim = True
        finance_for.clear()
        prompt_ctx.clear()
        chosen = {"selected": selected[0], "prepared": True} if selected else {}
        return request.app.state.execution.claim(
            write,
            request.state.identity,
            body,
            **chosen,
            notices_checked=notices_checked,
            maintained=True,
            failed=failed,
            finance_for=finance_for,
            prompt_ctx=prompt_ctx,
            replan=stale,
        )

    # Read-only prompt assembly and privacy check run in a pooled read snapshot right below, outside WriterGate.
    answer = deps.mutate(request, body, work, checked=True)
    # A choice that went stale between its read and the write is chosen again in a new snapshot, never by scanning the
    # queue under the write lock. A pass that hands out nothing keeps no receipt, so the same key asks again.
    for passes in range(1, CLAIM_PICKS):
        if len(stale) < passes:
            break
        selected[:] = [plan()]
        answer = deps.mutate(request, body, work, checked=True)
    # Read after the claim's write, outside it: prompt assembly, privacy check, card, credentials and Finance brief.
    if isinstance(answer, dict) and isinstance(attempt := answer.get("attempt"), dict):
        runner_id = request.state.identity.runner_id
        if prompt_ctx or attempt.get("_deferred"):
            with deps.store.read_transaction() as c:
                answer, refused = request.app.state.execution.finalize_claim_prompt(
                    c, request.state.identity, answer, prompt_ctx or None
                )
            if refused is not None:
                if not fresh_claim:
                    raise refused
                refusal, reason = refused.detail, "privacy: " + refused.detail
                waiting = {"attempt": None, "waiting": reason}
                key = request.headers.get("idempotency-key")
                aid = attempt["id"]
                job_id = attempt.get("job_id")

                def undo_privacy(write):
                    from . import bot_stops

                    returned = request.app.state.execution.return_payer_claim(
                        write, runner_id, aid, cancel_stopped=True, why=refusal
                    )
                    if job_id:
                        write.execute("UPDATE jobs SET attempt_id=NULL WHERE id=? AND attempt_id=?", (job_id, aid))
                        bot_stops.hold_job(write, deps.store.settings, job_id, reason)
                    if key and (
                        returned
                        or write.execute(
                            "SELECT 1 FROM attempts WHERE id=? AND runner_id=? "
                            "AND state='expired' AND started_at IS NULL",
                            (aid, runner_id),
                        ).fetchone()
                    ):
                        write.execute(
                            "UPDATE idempotency SET response=? WHERE binding IS NULL AND actor=? "
                            "AND operation=? AND key=?",
                            (
                                encode(waiting),
                                deps.store._principal(request.state.identity),
                                request.url.path,
                                key,
                            ),
                        )

                deps.store.write(request.state.identity, undo_privacy)
                return waiting
            attempt = answer["attempt"]
        if header := run_header.build(deps.store, deps.auth, attempt, runner_id):
            answer = {**answer, "attempt": {**attempt, "run_header": header}}
        primary = attempt.get("attempt_credential_required")
        shell = any(
            p["runtime"] == "codex" and p["runtime"] != attempt["config"]["runtime"] and p["source"] == "agent"
            for p in attempt.get("subscriptions", [])
        )
        burst = attempt.get("burst_repository")
        if burst and not (primary or shell):
            with deps.store.read() as c:
                lease = cloud_machines.burst_lease(c, runner_id)
        elif primary or shell:
            from . import model_subscriptions

            vault, aid = request.app.state.vault, attempt["id"]

            def credentials(c):
                credential = model_subscriptions.claim_credential(c, vault, runner_id, aid) if primary else {}
                shell_value = model_subscriptions.claim_credential(c, vault, runner_id, aid, "shell") if shell else None
                return credential, shell_value

            # Read once the header is built, never with the prompt above: the header may take 0.3 s on its own
            # connection, and a sign-in revoked meanwhile is not handed out.
            with deps.store.read_transaction() as c:
                credential, shell_value = credentials(c)
                current = deps.store.plan_exit_current(c)
                lease = cloud_machines.burst_lease(c, runner_id) if burst else None
            if not current:
                with deps.store.transaction() as c:
                    credential, shell_value = credentials(c)
            if primary and not credential:
                waiting = {"attempt": None, "waiting": model_subscriptions.PAYER_UNAVAILABLE}
                key = request.headers.get("idempotency-key")

                def undo(write):
                    returned = request.app.state.execution.return_payer_claim(
                        write, runner_id, attempt["id"], cancel_stopped=fresh_claim
                    )
                    if key and (
                        returned
                        or (
                            fresh_claim
                            and write.execute(
                                "SELECT 1 FROM attempts WHERE id=? AND runner_id=? "
                                "AND state='expired' AND started_at IS NULL",
                                (attempt["id"], runner_id),
                            ).fetchone()
                        )
                    ):
                        write.execute(
                            "UPDATE idempotency SET response=? WHERE binding IS NULL AND actor=? "
                            "AND operation=? AND key=?",
                            (
                                encode(waiting),
                                deps.store._principal(request.state.identity),
                                request.url.path,
                                key,
                            ),
                        )

                deps.store.write(request.state.identity, undo)
                return waiting
            if shell_value:
                credential = {**(credential or {}), "shell": shell_value}
            if credential:
                answer = {**answer, "attempt": {**answer["attempt"], "attempt_credential": credential}}
        if burst and lease:
            answer["burst_lease"] = lease
        if finance_for:
            answer = _with_finance(request, deps, answer, finance_for[0])
    return answer


def _with_finance(request: Request, deps: Injected, answer: dict, reader: str) -> dict:
    """The handed-out turn's Finance brief (Execution.claim `finance_for`), worked out after the claim's write. When
    lines are handed, the claim's saved answer gets them in the same short write, so a retry of this claim replays them:
    the brief records them as handed and would not hand them again."""
    key = request.headers.get("idempotency-key")
    aid = answer["attempt"]["id"]
    saved_as = (deps.store._principal(request.state.identity), request.url.path, key)

    def keep(write, lines):
        row = write.execute(
            "SELECT response FROM idempotency WHERE binding IS NULL AND actor=? AND operation=? AND key=?", saved_as
        ).fetchone()
        saved = json.loads(row["response"]) if row else None
        if isinstance(saved, dict) and isinstance(saved.get("attempt"), dict) and saved["attempt"].get("id") == aid:
            saved["attempt"]["finance"] = lines
            write.execute(
                "UPDATE idempotency SET response=? WHERE binding IS NULL AND actor=? AND operation=? AND key=?",
                (encode(saved), *saved_as),
            )

    lines = area_hooks.finance().turn_brief(deps.store, reader, keep if key else None)
    return {**answer, "attempt": {**answer["attempt"], "finance": lines}} if lines else answer


@runner_router.post("/api/v2/attempts/{aid}/renew")
async def renew(request: Request, aid: str, body: M.Empty, deps: Injected):
    with request.app.state.execution.calling(request.state.identity, aid) as arrived:
        return await anyio.to_thread.run_sync(
            _renew, request, aid, body, deps, arrived, limiter=request.app.state.renew_threads
        )


def _renew(request: Request, aid: str, body: M.Empty, deps: Injected, arrived):
    if 0 < len(request.headers.get("idempotency-key", "")) <= 200:
        with deps.store.read_transaction() as c:
            validate_identity(c, request.state.identity)
            fresh = (
                None
                if deps.store.saved(c, request.state.identity, request.url.path, request.headers.get("idempotency-key"))
                else request.app.state.execution.renew(c, request.state.identity, aid, if_fresh=True)
            )
            if fresh is not None:
                return fresh
    return deps.mutate(
        request,
        body,
        lambda c: request.app.state.execution.renew(c, request.state.identity, aid, arrived=arrived),
        checked=True,
    )


@runner_router.post("/api/v2/attempts/{aid}/start-place")
async def start_place(request: Request, aid: str, body: M.StartPlace, deps: Injected):
    return await anyio.to_thread.run_sync(
        _start_place, request, aid, body, deps, limiter=request.app.state.start_threads
    )


def _start_place(request: Request, aid: str, body: M.StartPlace, deps: Injected):
    # The answer is a grant, its time or what the start waits for: it names nothing to check after the commit.
    return deps.mutate(
        request,
        body,
        lambda c: request.app.state.execution.start_place(c, request.state.identity, aid, body),
        checked=True,
    )


@runner_router.post("/api/v2/attempts/{aid}/started")
async def started(request: Request, aid: str, body: M.Started, deps: Injected):
    return await anyio.to_thread.run_sync(_started, request, aid, body, deps, limiter=request.app.state.start_threads)


def _started(request: Request, aid: str, body: M.Started, deps: Injected):
    from . import automations  # the turn's start acts for the turn (automations.for_attempt)

    def begin(c):
        with automations.for_attempt(c, aid):
            return request.app.state.execution.started(c, request.state.identity, aid, body)

    # The answer is a flag, or a refusal's code and why it waits: it names nothing to check after the commit.
    out = deps.mutate(request, body, begin, checked=True)
    # A refused start is kept with the write (request.app.state.execution.refuse_start), then answered as the wait it is.
    if isinstance(out, dict) and out.get("refused"):
        raise Problem(out["refused"]["code"], out["refused"]["detail"], 409)
    return out


@runner_router.post("/api/v2/attempts/{aid}/thread")
async def attempt_thread(request: Request, aid: str, body: M.AttemptThread, deps: Injected):
    return await anyio.to_thread.run_sync(
        answering_json(_attempt_thread), request, aid, body, deps, limiter=request.app.state.runner_threads
    )


def _attempt_thread(request: Request, aid: str, body: M.AttemptThread, deps: Injected):
    # The answer repeats the session id this runner sent: it names nothing to check after the commit.
    return deps.mutate(
        request,
        body,
        lambda c: request.app.state.execution.thread(c, request.state.identity, aid, body),
        checked=True,
    )


@runner_router.post("/api/v2/attempts/{aid}/events")
async def events(request: Request, aid: str, body: M.EventBatch, deps: Injected):
    with request.app.state.execution.calling(request.state.identity, aid):
        return await anyio.to_thread.run_sync(
            _events, request, aid, body, deps, limiter=request.app.state.output_threads
        )


def _events(request: Request, aid: str, body: M.EventBatch, deps: Injected):
    body = scrub_attempt(aid, body)  # a secret set in this run never reaches the record
    # Warm neutral provenance in a read snapshot. The transaction checks current
    # permissions again, and only reuses this graph while its source clock matches. A run
    # whose graph is already shared at this clock has nothing to warm.
    with deps.store.read_transaction() as c:
        kinds = ("meeting_attempt", "attempt_tasks", "attempt_pages")  # what privacy.attempt_readable shares
        warm = all(provenance_clock.known(c, (kind, aid)) for kind in kinds)
        if not warm and not deps.store.saved(
            c, request.state.identity, request.url.path, request.headers.get("idempotency-key")
        ):
            request.app.state.execution.attempt(
                c, request.state.identity, aid, active=False, voice_control=True, reading=True
            )
    from . import skill_runtime

    has_skill_calls = bool(skill_runtime.skill_calls(body.events))  # read before the write lock; most batches have none

    def ingest(c):
        # Events after it are new: a resent batch counts nothing.
        before = skill_runtime.last_seq(c, aid) if has_skill_calls else None
        acked = request.app.state.execution.events(c, request.state.identity, aid, body)
        if has_skill_calls and not (acked["historical"] and calls().closed_attempt(c, aid)):
            skill_runtime.record_runner_usage(
                c, aid, body.events, after_seq=before
            )  # a Skill call's name, scrubbed above
        return acked

    # The answer is a sequence number and a flag: it names nothing to check after the commit.
    return deps.mutate(request, body, ingest, checked=True)


@runner_router.post("/api/v2/attempts/{aid}/capture")
# Up to 5 MB of a run's raw provider frames, escaped once more as a JSON string.
@api_routing.guarded(body_limit=api_routing.BodyLimit(12_000_000, roles=("runner",)))
async def keep_capture(request: Request, aid: str, body: M.StreamCapture, deps: Injected):
    return await anyio.to_thread.run_sync(
        answering_json(_keep_capture), request, aid, body, deps, limiter=request.app.state.output_threads
    )


def _keep_capture(request: Request, aid: str, body: M.StreamCapture, deps: Injected):
    from . import stream_capture

    body = scrub_attempt(aid, body)  # a secret set in this run never reaches the record
    prepared = stream_capture.prepare(body.frames)
    return deps.mutate(
        request,
        body,
        lambda c: stream_capture.keep(
            c,
            request.app.state.execution.attempt(c, request.state.identity, aid, active=False),
            body,
            prepared=prepared,
        ),
    )


@runner_router.post("/api/v2/attempts/{aid}/diagnostics")
async def attempt_diagnostics(request: Request, aid: str, body: M.AttemptStderr, deps: Injected):
    return await anyio.to_thread.run_sync(
        answering_json(_attempt_diagnostics), request, aid, body, deps, limiter=request.app.state.output_threads
    )


def _attempt_diagnostics(request: Request, aid: str, body: M.AttemptStderr, deps: Injected):
    from . import run_diagnostics

    body = scrub_attempt(aid, body)
    return deps.mutate(
        request,
        body,
        lambda c: run_diagnostics.keep(
            c, request.app.state.execution.attempt(c, request.state.identity, aid, active=False), body
        ),
    )


@runner_router.get("/api/v2/attempts/{aid}/capture")
def export_capture(request: Request, aid: str, deps: Injected, full: bool = True):
    from . import stream_capture

    with deps.store.read() as c:
        return stream_capture.export(c, request.state.identity, deps.auth, aid, full=full)


@runner_router.post("/api/v2/attempts/{aid}/inputs")
async def inputs(request: Request, aid: str, body: M.Empty, deps: Injected, voice: VoicePhase = "ready"):
    return await anyio.to_thread.run_sync(
        answering_json(_inputs), request, aid, body, deps, voice, limiter=request.app.state.runner_threads
    )


def _empty_poll(c, idle: dict) -> bool:
    """Whether an idle poll's answer has nothing left to check: it carries no words, and Execution.attempt read the
    run's access in this snapshot. That read is as the bot, so a run of the shared Assistant is still checked as the
    person it works for (privacy.require_payload), whose lost access ends the turn."""
    if idle.get("messages") or idle.get("call_voice") not in (None, {"closed": True}):
        return False
    aid = idle.get("attempt_id")
    if not aid:
        return True
    from .execution import Execution

    row = Execution._attempt_row(c, aid, reading=True)
    return row is None or "bot:" + row["bot_id"] != H.assistant_actor(c)


def _inputs(request: Request, aid: str, body: M.Empty, deps: Injected, voice: VoicePhase):
    key = request.headers.get("idempotency-key", "")
    phase = {"voice": voice} if voice != "ready" else {}
    if 0 < len(key) <= 200:
        with deps.store.read_transaction() as c:
            validate_identity(c, request.state.identity)
            if not c.execute(
                "SELECT 1 FROM idempotency WHERE binding IS NULL AND actor=? AND operation=? AND key=?",
                (request.state.identity.actor, request.url.path, key),
            ).fetchone():
                idle = request.app.state.execution.idle_inputs(c, request.state.identity, aid, **phase)
                if idle is not None:
                    if not _empty_poll(c, idle):
                        privacy.require_payload(c, request.state.identity, idle)
                    return idle
    return deps.mutate(
        request, body, lambda c: request.app.state.execution.inputs(c, request.state.identity, aid, **phase)
    )


@runner_router.post("/api/v2/attempts/{aid}/inputs/{mid}/ack")
async def input_ack(request: Request, aid: str, mid: str, body: M.Empty, deps: Injected):
    return await anyio.to_thread.run_sync(
        answering_json(_input_ack), request, aid, mid, body, deps, limiter=request.app.state.runner_threads
    )


def _input_ack(request: Request, aid: str, mid: str, body: M.Empty, deps: Injected):
    # The answer is one flag: it names nothing to check after the commit.
    return deps.mutate(
        request,
        body,
        lambda c: request.app.state.execution.acknowledge_input(c, request.state.identity, aid, mid),
        checked=True,
    )


@runner_router.post("/api/v2/attempts/{aid}/background-done")
async def background_done(request: Request, aid: str, body: M.BackgroundDone, deps: Injected):
    return await anyio.to_thread.run_sync(
        answering_json(_background_done), request, aid, body, deps, limiter=request.app.state.runner_threads
    )


def _background_done(request: Request, aid: str, body: M.BackgroundDone, deps: Injected):
    body = scrub_attempt(aid, body)  # a secret set in this run never reaches the wake
    # The answer is whether the bot was woken, never the notice: it names nothing to check after the commit.
    return deps.mutate(
        request,
        body,
        lambda c: request.app.state.execution.background_done(c, request.state.identity, aid, body),
        checked=True,
    )


@runner_router.post("/api/v2/attempts/{aid}/late-reply")
async def late_reply(request: Request, aid: str, body: M.LateReply, deps: Injected):
    return await anyio.to_thread.run_sync(
        answering_json(_late_reply), request, aid, body, deps, limiter=request.app.state.runner_threads
    )


def _late_reply(request: Request, aid: str, body: M.LateReply, deps: Injected):
    body = scrub_attempt(aid, body)  # a secret set in this run never reaches the wake
    # The answer is whether the bot was woken, never the notice: it names nothing to check after the commit.
    return deps.mutate(
        request,
        body,
        lambda c: request.app.state.execution.late_reply(c, request.state.identity, aid, body),
        checked=True,
    )


completion_router = api_routing.router()


@completion_router.post("/api/v2/attempts/{aid}/complete")
async def complete(request: Request, aid: str, body: M.Completion, deps: Injected):
    arrived, checked = time.time(), None
    if _may_check(request, body):
        checked = await anyio.to_thread.run_sync(
            _checked, request, aid, body, deps, limiter=request.app.state.rule_check_threads
        )
    return await anyio.to_thread.run_sync(
        _complete, request, aid, body, deps, arrived, checked, limiter=request.app.state.finish_threads
    )


def _may_check(request, body) -> bool:
    """Whether a completion has a reply to check, sent as the write takes one: by a computer, under a key. The write
    refuses any other, so none takes a check's thread or asks its model."""
    key = request.headers.get("idempotency-key") or ""
    return bool(
        body.outcome == "completed" and body.text and request.state.identity.role == "runner" and 0 < len(key) <= 200
    )


def _checked(request: Request, aid: str, body: M.Completion, deps: Injected):
    """The completion with any secret set in its run taken out, its rule check, and how long that took (ms). It writes
    nothing of the completion: a check that raises, or a request that ends here, leaves the runner to send it again."""
    body = scrub_attempt(aid, body)
    began = time.perf_counter()
    rc = completion_rule_check(request, deps, aid, body)
    return body, rc, round((time.perf_counter() - began) * 1000)


def _complete(request: Request, aid: str, body: M.Completion, deps: Injected, arrived, checked):
    from . import automations  # the turn's end acts for the turn (automations.for_attempt)
    from .performance import ServerClock, note_timings

    body, rc, rule_check_ms = checked or (scrub_attempt(aid, body), None, 0)

    def finish(c):
        clock = ServerClock(rule_check_ms, arrived)  # made here: a write tried again starts from an unused one
        with automations.for_attempt(c, aid):
            done = request.app.state.execution.complete(
                c, request.state.identity, aid, body, rule_check=rc, clock=clock
            )
        if body.timings is not None and not clock.noted:
            note_timings(c, aid, rule_check_ms, arrived)
        return done

    def receipt(result):
        if isinstance(result, dict) and result.get("burst_complete"):
            with deps.store.read() as c:
                return deps.auth.runner_receipt_principal(c, request.state.identity, aid, burst_complete=True)
        return None

    result = deps.mutate(request, body, finish, receipt=receipt)
    result.pop("burst_complete", None)
    if result == CLOSED_COMPLETION:
        # The route already authenticated the runner for this ID. The acknowledgement carries no call data.
        return {"attempt_id": aid, **result}
    return result


def _posts_to_nobody(c, aid, actor, msg, target, task) -> bool:
    """Whether `Execution.complete` posts a reply to `target` nowhere: Tico and the bot itself read no reply, except a
    check the bot was handed on its own task (check_models), whose review is posted in its room. The check handed out is
    read here and forgotten only by the completion."""
    if target not in (H.TICO_ACTOR, actor):
        return False
    if target != actor or not task or msg["sender_id"] != H.TICO_ACTOR:
        return True
    from .repositories import metadata

    check = metadata(c, "check-attempt:" + aid)
    return not (check and check.get("task_id") == task["id"])


def completion_rule_check(request, deps, aid, body):
    """The org rule check of a turn's reply, before the completion's write (backend/org_rule_check.py): the reply
    as the completion would post it, to whom it would post it. None when there is nothing to check, and
    `org_rule_check.UNADDRESSED`, with no model asked, when the completion posts this reply to nobody."""
    if not _may_check(request, body):
        return None
    from .execution import reply_source, reply_target, split_runner_notices, work_task_id

    with deps.store.read() as c:
        if not org_rule_check.R.any_active(c):
            return None  # no rule in force: the completion reads nothing more for its check
        if deps.store.saved(c, request.state.identity, request.url.path, request.headers.get("idempotency-key")):
            return None  # a retry answers from its saved result; nothing is checked again
        # Only a turn the write may still take from this computer. It posts a reply without a check as it is, so what is
        # left out here must be what it refuses: another computer's turn, a revoked computer, a turn already ended.
        row = c.execute(
            "SELECT a.bot_id, a.purpose, a.state, a.lease_until, j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
            "JOIN runners r ON r.id=a.runner_id WHERE a.id=? AND a.runner_id=? AND r.revoked_at IS NULL "
            "AND a.state IN ('leased','running','expired')",
            (aid, request.state.identity.runner_id),
        ).fetchone()
        msg = (
            H.message(c, row["message_id"], include_deleted=True)
            if row and not calls().closed_attempt(c, aid)
            else None
        )
        if not msg or msg["deleted_at"] is not None:
            return None
        # A carrier-started turn answers the message it carries, so its reply is checked as going to that sender.
        msg = reply_source(c, msg)
        if not msg or msg["deleted_at"] is not None:
            return None
        conv = H.conversation(c, msg["conversation_id"])
        tid = work_task_id(msg, conv)
        task = H.task_untagged(c, tid) if tid else None
        assistant_follow_up = (
            msg["sender_id"] == H.TICO_ACTOR
            and (conv or {}).get("scope") == "personal"
            and (conv or {}).get("room_key") == "assistant"
            and (H._json(msg.get("refs"), {}) or {}).get("wake") == "assistant_follow_up"
        )
        if not (msg["kind"] in ("say", "ask", "steer") or task or assistant_follow_up):
            return None
        # Whom `Execution.complete` addresses, by its own order: a task's wake first, then the Assistant's follow-up.
        if assistant_follow_up and not task:
            target = (conv or {}).get("owner_id") or H.TICO_ACTOR
        else:
            target = reply_target(msg, conv, task)
        # A late result keeps its check whoever it is for: the verdict decides whether its text stays on the run
        # (Execution.forget_late_reply). A lapsed lease no sweep has caught yet is late too: the completion lapses it.
        late = row["state"] == "expired" or row["lease_until"] <= H.now()
        if not late and (
            row["purpose"] == "keep warm" or _posts_to_nobody(c, aid, "bot:" + row["bot_id"], msg, target, task)
        ):
            return org_rule_check.UNADDRESSED
    bot = Identity("bot:" + row["bot_id"], "bot", attempt_id=aid)
    text, _ = split_runner_notices(body.text)
    with flight.part("rule_check"):
        return org_rule_check.preflight(
            deps.store,
            request.app.state.judge,
            bot,
            "reply",
            text,
            [target],
            context={"task": task["title"]} if task else None,
        )


@completion_router.get("/api/v2/bots/{bot}/execution-review")
def execution_review(request: Request, bot: str, deps: Injected):
    with deps.store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        return request.app.state.execution.review_jobs(c, request.state.identity, bot)


@completion_router.post("/api/v2/jobs/{jid}/reconcile")
def reconcile_job(request: Request, jid: str, body: M.ReconcileJob, deps: Injected):
    return deps.mutate(
        request, body, lambda c: request.app.state.execution.reconcile_job(c, request.state.identity, jid, body)
    )


@completion_router.post(
    "/api/v2/jobs/{jid}/retry",
    **api_v2(
        "Bots",
        "retryJob",
        "Retry an interrupted job after reviewing its effects",
        M.RetryJobResult,
        parameters={"jid": "The job id from the stopped run"},
        responses={
            "403": error("Only the bot's operator may retry the job"),
            "409": error("Recovery is unacknowledged, unavailable, or needs an explicit fresh-session request"),
        },
    ),
)
def retry(request: Request, jid: str, body: M.Retry, deps: Injected):
    return deps.mutate(request, body, lambda c: request.app.state.execution.retry(c, request.state.identity, jid, body))
