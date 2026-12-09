"""Bot settings routes: placement, models, turn and task limits, transitions, pause and control."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import Request
from . import (
    api_routing,
    agent_subscriptions,
    bot_settings as BS,
    company_billing,
    company_pause,
    gateway_connection,
    holds,
    login_holds,
    model_login,
    model_subscriptions,
    models as M,
    task_privacy as privacy,
    wake_presets,
)
from .execution import claim_scope, clear_limits, lift_after_model_change, model_choice, own_login_hold
from .harnesses import resolve_harness, runtime_of
from .providers import MODEL_BY_ID
from .readiness import absolute as absolute_link, can_run
from .store import H, Problem
from .api_contract import api_v2, error
from .deps import Injected

if TYPE_CHECKING:
    from .auth import Auth
    from .credentials import Vault
    from .execution import Execution
    from .settings_admin import SettingsAdmin


def _last_turn(c, settings, auth, who, bot, chosen):
    from . import read_cache as RC, shared_bots, usage_facts
    from .execution import PLACE_SQL, RUNNER_SQL, waiting_payers

    actor = privacy.actor(who)

    def reads_room(room):
        if not room:
            return True
        try:
            auth.conversation(c, who, room)
        except Problem:
            return False
        return True

    if chosen and (place := RC.one(c, PLACE_SQL, (bot,))) and place["runner_id"]:
        runner = RC.one(c, RUNNER_SQL, (place["runner_id"],))
        config = RC.one(c, BS.ONE_SQL, (bot,))
        if runner and not runner["revoked_at"] and config:
            followed = shared_bots.follow(c, bot, H._json(config["config"], {}) or {})
            waits = [
                {
                    "reason": payment.wait_text(auth, who),
                    "until": payment.until.isoformat() if payment.until else None,
                    "fixer": agent_subscriptions.wait_fixer(c, runner, chosen[runtime], payment),
                }
                for runtime, payment in waiting_payers(
                    c,
                    settings,
                    runner,
                    bot,
                    followed,
                    readable=lambda m: reads_room(m["conversation_id"]) and privacy.message_readable(c, actor, m),
                )
            ]
            if waits:
                return {"payers": [], "at": None, "waits": waits}

    for turn in c.execute(
        "SELECT a.id,a.settled_at,m.conversation_id FROM attempts a "
        "LEFT JOIN jobs j ON j.id=a.job_id LEFT JOIN messages m ON m.id=j.message_id "
        "WHERE a.bot_id=? AND a.started_at IS NOT NULL AND a.settled_at IS NOT NULL "
        "ORDER BY a.settled_at DESC,a.id DESC LIMIT 50",
        (bot,),
    ):
        if not reads_room(turn["conversation_id"]) or not privacy.attempt_readable(c, actor, turn["id"]):
            continue
        payers = []
        for segment in c.execute(
            "SELECT f.model,f.billing,s.subscription_id,p.name FROM usage_facts f "
            "LEFT JOIN attempt_subscriptions s ON s.attempt_id=f.run_id AND s.runtime=f.runtime "
            "LEFT JOIN model_subscriptions p ON p.id=s.subscription_id "
            "WHERE f.run_id=? AND f.source='estimate' ORDER BY f.position",
            (turn["id"],),
        ):
            if usage_facts.gateway_billed(segment["model"], segment["billing"]):
                payer = "Tico Gateway"
            elif segment["subscription_id"]:
                payer = segment["name"] or "Unknown"
            else:
                payer = "Computer sign-in" if segment["billing"] == "subscription" else "Unknown"
            if payer not in payers:
                payers.append(payer)
        return {"payers": payers or ["Unknown"], "at": turn["settled_at"], "waits": []}
    return None


@dataclass(frozen=True)
class Services:
    """What the routes take from create_app besides Deps, as fleet_runner_routes.placement had them."""

    admin_only: Callable[..., Any]
    closed_computer: Callable[..., Any]
    delegated_identity: Callable[..., Any]
    execution: "Execution"
    placement_summary: Callable[..., Any]
    propose_card: Callable[..., Any]
    risky: Callable[..., Any]
    settings_admin: "SettingsAdmin"
    reset_bot_sessions: Callable[..., Any]


def wire(
    app: Any,
    *,
    admin_only: Callable[..., Any],
    closed_computer: Callable[..., Any],
    delegated_identity: Callable[..., Any],
    execution: "Execution",
    placement_summary: Callable[..., Any],
    propose_card: Callable[..., Any],
    risky: Callable[..., Any],
    settings_admin: "SettingsAdmin",
    reset_bot_sessions: Callable[..., Any],
) -> None:
    app.state.bot_settings_routes_services = Services(
        admin_only=admin_only,
        closed_computer=closed_computer,
        delegated_identity=delegated_identity,
        execution=execution,
        placement_summary=placement_summary,
        propose_card=propose_card,
        risky=risky,
        settings_admin=settings_admin,
        reset_bot_sessions=reset_bot_sessions,
    )


def services(request: Request) -> Services:
    return request.app.state.bot_settings_routes_services


def _vault(request: Request) -> "Vault":
    """The app's vault, read on each request as the closure read `app.state.vault`."""
    vault: Vault = request.app.state.vault
    return vault


router = api_routing.router()


def _payer_bot(auth: "Auth", c, who, bot):
    auth.domain(who)
    model_subscriptions._reader(who)
    found = H.resolve_bot(c, bot)
    if not found:
        raise Problem("not_found", "Agent not found", 404)
    auth.require(c, who, found["id"], "read")
    return found["id"]


@router.get(
    "/api/v2/bots/{bot}/subscriptions",
    **api_v2(
        "Model subscriptions",
        "getBotSubscriptions",
        "An agent's Paid by per AI tool",
        "AgentSubscriptionList",
        responses={"403": error("This person cannot read Paid by"), "404": error("Agent not found")},
    ),
)
def get_bot_subscriptions(request: Request, deps: Injected, bot: str, last_turn: bool = False):
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    who = request.state.identity
    with store.read() as c:
        target = _payer_bot(auth, c, who, bot)
        picks = agent_subscriptions.picks(c, target)
        answer = {"subscriptions": picks, "can_edit": agent_subscriptions.can_edit(c, auth, who, target)}
        if last_turn:
            answer["last_turn"] = _last_turn(c, settings, auth, who, target, picks)
        return answer


@router.put(
    "/api/v2/bots/{bot}/subscriptions",
    **api_v2(
        "Model subscriptions",
        "setBotSubscriptions",
        "Change Paid by for the supplied AI tools. Use null to clear a tool. Changes apply at the next turn.",
        "AgentSubscriptionList",
        responses={
            "403": error("Only a pool owner or admin managing the agent can assign its payer"),
            "404": error("Agent or provider not found"),
        },
    ),
)
def set_bot_subscriptions(request: Request, bot: str, body: agent_subscriptions.ChangePicks, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        target = _payer_bot(auth, c, who, bot)
        return {"subscriptions": agent_subscriptions.save(c, auth, who, target, body.subscriptions)}

    return mutate(request, body, work, check=lambda c: _payer_bot(auth, c, who, bot))


@router.post("/api/v2/bots/{bot}/placement")
def placement(request: Request, bot: str, body: M.BotPlacement, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    closed_computer = services(request).closed_computer
    delegated_identity = services(request).delegated_identity
    execution = services(request).execution
    placement_summary = services(request).placement_summary
    propose_card = services(request).propose_card
    risky = services(request).risky
    settings_admin = services(request).settings_admin
    reset_bot_sessions = services(request).reset_bot_sessions
    caller = request.state.identity

    def work(c):
        nonlocal bot
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        who = delegated_identity(c, caller, body.on_behalf_of) if body.on_behalf_of else caller
        settings_admin._manager(c, who, bot)
        if risky(who) and closed_computer(c, who, bot, body.runner_id):
            return propose_card(
                c,
                who,
                "POST",
                "/api/v2/bots/" + bot + "/placement",
                body.model_dump(exclude={"on_behalf_of"}),
                placement_summary(c, bot, body.runner_id),
            )
        config = c.execute(BS.ROW_SQL + " WHERE bc.bot=?", (bot,)).fetchone()
        if not config:
            raise Problem("not_found", "Bot not found", 404)
        if config["revision"] != body.expected_revision:
            raise Problem("version_conflict", "Bot configuration changed; refresh before moving it", 409)
        runner = c.execute(
            "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (body.runner_id,)
        ).fetchone()
        if not runner:
            raise Problem("not_found", "Computer is not registered", 404)
        if (
            who.role != "owner"
            and not auth.bot_admin(who)
            and runner["owner_id"] != H.actor_id(who.actor)
            and not (runner["accepts_member_bots"] and auth.member_bot(c, bot))
        ):
            raise Problem(
                "forbidden",
                "You may use only your own registered computers, or ones an admin has opened to members' bots",
                403,
            )
        current = c.execute("SELECT * FROM assignments WHERE bot=?", (bot,)).fetchone()
        generation = current["generation"] if current else 0
        if generation != body.expected_generation:
            raise Problem("version_conflict", "Assignment changed; refresh before moving it", 409)
        # A member's bot stays its member's whatever computer it runs on: placing it never hands it to the
        # computer's operator.
        operator = config["owner_id"] if auth.member_bot(c, bot) else runner["owner_id"]
        if current and current["runner_id"] == runner["id"] and config["owner_id"] == operator:
            return {
                "bot": bot,
                "owner_id": config["owner_id"],
                "revision": config["revision"],
                "assignment": dict(current),
            }
        before = settings_admin.snapshot(c, bot, "placement")
        c.execute("UPDATE bot_config SET owner_id=?,revision=revision+1 WHERE bot=?", (operator, bot))
        assignment = execution.assign(c, who, bot, M.Assignment(runner_id=runner["id"], expected_generation=generation))
        reset = reset_bot_sessions(c, bot)
        settings_admin.record(c, who.actor, bot, "placement", before, settings_admin.snapshot(c, bot, "placement"))
        H.event(
            c,
            who.actor,
            "bot.placement_changed",
            bot,
            {"runner": runner["id"], "operator": operator, "sessions_reset": reset},
        )
        return {
            "bot": bot,
            "owner_id": operator,
            "revision": config["revision"] + 1,
            "assignment": assignment,
            "sessions_reset": reset,
        }

    return mutate(request, body, work)


@router.post("/api/v2/bots/{bot}/model")
def model(request: Request, bot: str, body: M.BotModel, deps: Injected):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    execution = services(request).execution
    settings_admin = services(request).settings_admin
    reset_bot_sessions = services(request).reset_bot_sessions
    who = request.state.identity
    with store.read() as c:  # the report-manager check below runs before the write, on the id
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)

    def work(c):
        from . import person_only

        # the owner's at every level
        person_only.gate(
            c, who.actor, "cost", f"change {(H.bot(c, bot) or {}).get('slug') or bot}'s model to {body.model}"
        )
        settings_admin._manager(c, who, bot, report="model")
        from .shared_bots import refuse_copy

        refuse_copy(c, bot)
        choice = MODEL_BY_ID.get(body.model)
        if not choice:
            raise Problem("model", "Choose one of the supported models", 422)
        settings_admin.refuse_retired(choice)
        row = c.execute(BS.ROW_SQL + " WHERE bc.bot=?", (bot,)).fetchone()
        if not row:
            raise Problem("not_found", "Bot not found", 404)
        if row["revision"] != body.expected_revision:
            raise Problem("version_conflict", "Bot configuration changed; refresh before changing models", 409)
        config = json.loads(row["config"])
        old_model = config.get("model") or ""
        old_runtime = config.get("runtime") or ""
        old_effort = config.get("reasoning_effort") or H.bot(c, bot).get("effort")
        old_harness = resolve_harness(config, old_runtime)
        effort = settings_admin._effort(choice, body.effort, old_effort)
        harness = settings_admin._harness(choice, body.harness, old_harness)
        runtime = runtime_of(harness) or choice["runtime"]
        manages = model_subscriptions._may_manage(auth, who)
        if old_model == choice["id"] and old_runtime == runtime and old_effort == effort and old_harness == harness:
            # Asking again for what is set is how a caller re-checks that the bot's computer runs it.
            return {
                "bot": bot,
                "model": choice["id"],
                "runtime": runtime,
                "harness": harness,
                "effort": effort,
                "revision": row["revision"],
                "sessions_reset": 0,
                "readiness": absolute_link(
                    can_run(c, bot, runtime, harness=harness, model=choice["id"], manages=manages),
                    settings.public_url,
                ),
            }
        before = settings_admin.snapshot(c, bot, "model")
        execution.expire(c)
        # A turn that is out finishes on the model its claim handed it and the next runs on the new one, as in
        # Settings (settings_admin._apply): a person must be able to move a rate-limited bot off its spent model
        # while a retry runs (Dev 353).
        # The same check a prepared change makes (settings_admin._target): a model the bot's computer reports it
        # cannot run is refused with the fix, not saved for a bot that then never runs.
        can = absolute_link(
            can_run(c, bot, runtime, harness=harness, model=choice["id"], manages=manages), settings.public_url
        )
        if can["can_run"] is False:
            raise Problem("runner_not_ready", can["problem"], 409, extra={"fix": can["fix"], "link": can["link"]})
        was = model_choice(c, settings, bot)
        config.update(
            {
                "model": choice["id"],
                "runtime": runtime,
                "harness": harness,
                "reasoning_effort": effort,
                "model_managed_by": "cloud",
            }
        )
        BS.write(c, bot, config)
        c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))
        c.execute("UPDATE bots SET effort=? WHERE id=?", (effort, bot))
        # Its shared copies follow it, so any bot may have moved onto another tool.
        model_login.hold_removals(c, settings)
        lift_after_model_change(c, settings, who.actor, bot, was)
        reset = reset_bot_sessions(c, bot)
        settings_admin.record(c, who.actor, bot, "model", before, settings_admin.snapshot(c, bot, "model"))
        H.event(
            c,
            who.actor,
            "bot.model_changed",
            bot,
            {
                "from": old_model,
                "to": choice["id"],
                "runtime": runtime,
                "harness": harness,
                "effort": effort,
                "sessions_reset": reset,
            },
        )
        return {
            "bot": bot,
            "model": choice["id"],
            "runtime": runtime,
            "harness": harness,
            "effort": effort,
            "revision": row["revision"] + 1,
            "sessions_reset": reset,
            "readiness": can,
        }

    return mutate(request, body, settings_admin.as_report_manager(who, bot, "model", work))


@router.post("/api/v2/bots/{bot}/fallback")
def fallback(request: Request, bot: str, body: M.BotFallback, deps: Injected):
    store = deps.store
    mutate = deps.mutate
    settings_admin = services(request).settings_admin
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    return mutate(request, body, lambda c: settings_admin.set_fallback(c, request.state.identity, bot, body))


@router.post(
    "/api/v2/bots/{bot}/turns-at-once",
    **api_v2(
        "Bots",
        "setBotTurnsAtOnce",
        "Set the most turns the bot runs at once on every computer: null is no limit, 1 to 256 otherwise",
    ),
)
def bot_turns_at_once(request: Request, bot: str, body: M.BotTurnsAtOnce, deps: Injected):
    """How many turns the bot runs at once across every computer; null is no limit (start_places.bot_limit)."""
    store = deps.store
    mutate = deps.mutate
    settings_admin = services(request).settings_admin
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    return mutate(request, body, lambda c: settings_admin.set_turns_at_once(c, request.state.identity, bot, body))


@router.post(
    "/api/v2/bots/{bot}/task-model",
    **api_v2(
        "Bots",
        "setBotTaskModel",
        "Set the harness, model, effort and context length the bot's tasks run on; null: the same as the bot",
        "BotTaskModelSaved",
        description="Whoever may manage the bot (the owner, an admin, one of its owners or a person it reports up "
        "to), or its manager bot where allowed. Send `expected_revision` from the bot's configuration. A missing "
        "model is the bot's own, so an effort or context length can be set alone. The bot's own model never "
        "changes. A model its computer cannot run saves all the same (`readiness` says so), and `warning` names a "
        "cheaper pick on a bot that sends, spends, publishes or writes. Audited as `bot.task_model_changed`.",
        parameters={"bot": "The bot's id or slug"},
        responses={
            "403": error("forbidden: the caller may not manage this bot"),
            "409": error(
                "version_conflict: the bot's configuration changed, refresh; unchanged: already selected; "
                "shared_copy: change the bot it follows"
            ),
            "422": error("model: not a supported model; harness: choose a task model to pick a harness for it"),
            "404": error("not_found: no such bot"),
        },
    ),
)
def bot_task_model(request: Request, bot: str, body: M.BotTaskModel, deps: Injected):
    """The harness, model and effort the bot's tasks run on, or null for the same as the bot
    (backend/task_models.py). The bot's own model (POST .../model) never changes it, and this never changes that.
    `warning` is plain words for a cheaper pick on a bot that sends, spends, publishes or writes; it still saves."""
    store = deps.store
    mutate = deps.mutate
    settings_admin = services(request).settings_admin
    who = request.state.identity
    with store.read() as c:  # the report-manager check below runs before the write, on the id
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)

    def work(c):
        return settings_admin.set_task_model(c, who, bot, body)

    return mutate(request, body, settings_admin.as_report_manager(who, bot, "task_model", work))


@router.post(
    "/api/v2/bots/{bot}/manages-reports",
    **api_v2(
        "Bots",
        "setBotManagesReports",
        "Whether the bot's manager bot may change its direct reports: true is on (the default), false is off; the owner's team rule overrides it",
    ),
)
def bot_manages_reports(request: Request, bot: str, body: M.BotManagesReports, deps: Injected):
    """Whether this bot changes its direct reports (backend/report_managers.py). A person who manages this bot sets
    it; with the owner's team rule `managers_manage_reports` off, no bot does, whatever this says."""
    store = deps.store
    mutate = deps.mutate
    settings_admin = services(request).settings_admin
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    return mutate(request, body, lambda c: settings_admin.set_manages_reports(c, request.state.identity, bot, body))


@router.post("/api/v2/bots/{bot}/compact-at")
def bot_compact_at(request: Request, bot: str, body: M.BotCompactAt, deps: Injected):
    store = deps.store
    mutate = deps.mutate
    settings_admin = services(request).settings_admin
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    return mutate(request, body, lambda c: settings_admin.set_compact_at(c, request.state.identity, bot, body))


@router.post("/api/v2/bots/{bot}/output-style")
def bot_output_style(request: Request, bot: str, body: M.BotOutputStyle, deps: Injected):
    """Claude Code's output style for the bot's turns (Concise, Explanatory, Learning, Proactive); null or Default
    is Claude Code's own. Only a Claude Code turn uses it."""
    store = deps.store
    mutate = deps.mutate
    settings_admin = services(request).settings_admin
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    return mutate(request, body, lambda c: settings_admin.set_output_style(c, request.state.identity, bot, body))


@router.post("/api/v2/bots/{bot}/verbosity")
def bot_verbosity(request: Request, bot: str, body: M.BotVerbosity, deps: Injected):
    """Codex's verbosity for the bot's turns (low, medium, high); null is the model's own. Only a Codex turn uses
    it."""
    store = deps.store
    mutate = deps.mutate
    settings_admin = services(request).settings_admin
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    return mutate(request, body, lambda c: settings_admin.set_verbosity(c, request.state.identity, bot, body))


@router.get("/api/v2/wake-presets/measures")
def wake_preset_measures(request: Request, deps: Injected, since: str | None = None, until: str | None = None):
    """Per wake preset a past job recorded, over jobs queued in [since, until) (the last 7 days by default): turns and
    tokens per accepted ticket, pickup latency, blocked time and missed actions. History only: the presets are
    retired and new jobs record none. Owners and admins."""
    store = deps.store
    admin_only = services(request).admin_only
    admin_only(request.state.identity, "sees wake preset measures")
    with store.read() as c:
        return wake_presets.measures(c, since or H.shift(H.now(), days=-7), until)


@router.post("/api/v2/bots/{bot}/transitions")
def begin_transition(request: Request, bot: str, body: M.BotTransitionCreate, deps: Injected):
    store = deps.store
    mutate = deps.mutate
    delegated_identity = services(request).delegated_identity
    settings_admin = services(request).settings_admin
    who = request.state.identity
    with store.read() as c:  # the report-manager check below runs before the write, on the id
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)

    from .execution import verified_revoked_repository

    verified = (
        verified_revoked_repository(store, request.app.state.github_app, deps.auth, who, bot)
        if body.kind == "machine"
        else None
    )

    def work(c):
        acting = delegated_identity(c, who, body.on_behalf_of) if body.on_behalf_of else who
        result = settings_admin.begin(c, acting, bot, body, verified_repository=verified)
        if acting is not who:
            H.event(
                c,
                who.actor,
                "bot.transition_delegated",
                bot,
                {"on_behalf_of": acting.actor, "message_id": body.on_behalf_of, "kind": body.kind},
            )
        return result

    scope = "model" if body.kind == "model" else None
    return mutate(request, body, settings_admin.as_report_manager(who, bot, scope, work))


@router.get("/api/v2/settings/transitions/{transition_id}")
def transition(request: Request, transition_id: str, deps: Injected):
    store = deps.store
    settings_admin = services(request).settings_admin
    with store.read() as c:
        return settings_admin.get(c, request.state.identity, transition_id)


@router.get("/api/v2/settings/history")
def settings_history(request: Request, deps: Injected, limit: int = 100, bot: str = "", before: str = ""):
    store = deps.store
    settings_admin = services(request).settings_admin
    # One snapshot for the bots and the changes, so the people and bot rules it reads are computed once for it.
    with store.read_transaction() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot) if bot else bot
        return settings_admin.history(c, request.state.identity, limit, bot=bot, before=before)


@router.post("/api/v2/settings/history/{change_id}/undo")
def undo_setting(request: Request, change_id: str, body: M.SettingsUndo, deps: Injected):
    mutate = deps.mutate
    settings_admin = services(request).settings_admin
    return mutate(request, body, lambda c: settings_admin.undo(c, request.state.identity, change_id, body))


@router.post("/api/v2/bots/{bot}/limit/retry")
def limit_retry(request: Request, bot: str, body: M.LimitRetry, deps: Injected):
    """Try now: a person who renewed a plan need not wait out the usage-limit cooldown."""
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    who = request.state.identity

    def work(c):
        nonlocal bot
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        if not (auth.operator(c, who, bot) or auth.bot_manager(c, who, bot)):
            raise Problem("forbidden", "Only a person who manages this bot can retry it now", 403)
        # A hold already ended (by itself or an earlier Try now) waits only on its one probe turn.
        if (H.status(c, bot) or {}).get("state") != "limited" and (
            own_login_hold(c, settings, bot).get("until") or ""
        ) <= H.now():
            raise Problem("not_limited", "This bot is not waiting on a usage limit", 409)
        if login_holds.probing(c, own_login_hold(c, settings, bot)):
            raise Problem("probing", "This bot's login is already trying one turn; its result decides the rest", 409)
        return {"cleared": clear_limits(c, settings, who.actor, bot)}

    return mutate(request, body, work)


@router.post("/api/v2/bots/{bot}/stop")
def stop_turn(request: Request, bot: str, body: M.StopTurn, deps: Injected):
    store = deps.store
    mutate = deps.mutate
    execution = services(request).execution
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    return mutate(request, body, lambda c: execution.stop(c, request.state.identity, bot, body.run_id, body.redirect))


@router.get(
    "/api/v2/bots/{bot}/pause-state",
    **api_v2(
        "Bots",
        "getBotPauseState",
        "Pause state and recorded person/time, readable open-task count and company billing pause; no billing amounts",
        "BotPauseState",
    ),
)
def bot_pause_state(request: Request, bot: str, deps: Injected):
    """The public pause banner, without billing amounts or unreadable task counts."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        auth.require_see(c, who, bot)
        row = H.bot(c, bot)
        if not row:
            raise Problem("not_found", "Bot not found", 404)
        config = c.execute("SELECT owner_id,revision FROM bot_config WHERE bot=?", (bot,)).fetchone()
        operator = (H.human(c, config["owner_id"]) or {}) if config else {}
        hold = holds.get(c, holds.PAUSED, "bot", bot)  # its own pause, by whom and since when
        paused_by = None
        if row["state"] == "paused" and hold and hold["created_by_id"].startswith("human:"):
            person = H.human(c, H.actor_id(hold["created_by_id"]))
            if person:
                paused_by = {"name": person["name"], "at": hold["created_at"]}
        tasks = H._rows(
            c.execute(
                "SELECT * FROM tasks WHERE owner_id=? AND status='open'",
                ('bot:' + bot,),
            )
        )
        count = sum(1 for task in tasks if privacy.task_readable(c, who, task))
        value = {
            "state": row["state"],
            "revision": config["revision"] if config else None,
            "can_control": bool(auth.operator(c, who, bot) or auth.bot_manager(c, who, bot)),
            "owner_id": operator.get("name") or (config["owner_id"] if config else "its operator"),
            "paused_by": paused_by,
            "open_tasks": count,
        }
        key, base = gateway_connection.target(c, _vault(request), settings)[:2]
    # HQ calls must never hold a database transaction. Only the pause bit leaves this route.
    value["company_paused"] = False if settings.demo else company_billing.paused(key, base)
    return value


@router.get("/api/v2/company/pause")
def company_pause_state(request: Request, deps: Injected):
    """The company-wide pause: whether it is on, who paused and when, the bots that stay paused on their own, and
    whether the viewer may pause or resume it. People only."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    if who.role not in ("owner", "human"):
        # The pause and who paused it are for people on the team; a bot or a service key does not read them.
        raise Problem("forbidden", "Only a person on Tico Team can see the company pause", 403)
    with store.read() as c:
        value: dict[str, object] = {**company_pause.read(c)}
        value["can_control"] = company_pause.may_control(auth, who)
        return value


@router.post("/api/v2/company/pause")
def company_pause_set(request: Request, body: M.CompanyPause, deps: Injected):
    """Pause every bot on the team until someone resumes it. Only the owner and admins may; a refusal says why and
    changes nothing. Already paused: nothing changes and the first pause stays on record."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    return mutate(request, body, lambda c: company_pause.pause(c, auth, who))


@router.post("/api/v2/company/resume")
def company_pause_clear(request: Request, body: M.CompanyPause, deps: Injected):
    """Lift the company pause. Only the owner and admins may. Bots paused on their own stay paused. Nothing paused:
    nothing changes."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    return mutate(request, body, lambda c: company_pause.resume(c, auth, who))


@router.post("/api/v2/bots/{bot}/control")
def control(request: Request, bot: str, body: M.BotControl, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    execution = services(request).execution
    settings_admin = services(request).settings_admin
    who = request.state.identity

    def work(c):
        nonlocal bot
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        if not (auth.operator(c, who, bot) or auth.bot_manager(c, who, bot)):
            raise Problem("forbidden", "You do not manage this bot", 403)
        config = c.execute(BS.ROW_SQL + " WHERE bc.bot=?", (bot,)).fetchone()
        if config["revision"] != body.expected_revision:
            raise Problem("version_conflict", "Bot configuration changed; refresh before controlling it", 409)
        if body.action in ("scope", "unscope"):
            # A narrower claim, never a wider one: the bot's pause, drain and every other claim check stand, and
            # the work outside the task stays queued as it is (execution.scoped_sql).
            task = H.task(c, body.task_id) if body.action == "scope" and body.task_id else None
            if body.action == "scope" and not (task and privacy.task_readable(c, who, task)):
                raise Problem("not_found", "No such task", 404)
            before = claim_scope(c, bot)
            c.execute(
                "INSERT INTO bot_control(bot,claim_task) VALUES(?,?) "
                "ON CONFLICT(bot) DO UPDATE SET claim_task=excluded.claim_task",
                (bot, task["id"] if task else None),
            )
            c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))
            H.event(
                c,
                who.actor,
                "bot." + body.action,
                bot,
                {"task_id": task["id"] if task else None, "previous": before},
            )
            return {
                "bot": bot,
                "action": body.action,
                "task_id": task["id"] if task else None,
                "revision": config["revision"] + 1,
            }
        state = (H.bot(c, bot) or {}).get("state")
        if state == "quarantined" and body.action != "drain":
            raise Problem("quarantined", "Review the refusal and use quarantine clear to resume this bot", 409)
        if body.action == "resume" and state != "active":
            # Only a paused (or otherwise inactive) bot is activated again. An active bot that was only drained
            # just takes work again: its computer may not have reported its repository yet (a bot moved to a new
            # cloud machine), and refusing would leave it drained with nothing to wake that machine.
            from . import bot_access as BA

            BA.check_live_leaf_invariant(c, bot)
            settings_admin.ensure_activation(c, who, bot)
        c.execute(
            "INSERT INTO bot_control(bot,draining) VALUES(?,?) "
            "ON CONFLICT(bot) DO UPDATE SET draining=excluded.draining",
            (bot, int(body.action in ("drain", "pause"))),
        )
        if body.action != "drain":
            # The bot's own pause is a hold, with bots.state kept in step (company_pause.pause_bot).
            if body.action == "pause":
                company_pause.pause_bot(c, who.actor, bot)
            else:
                company_pause.resume_bot(c, who.actor, bot)
                c.execute("UPDATE bots SET state='active' WHERE id=?", (bot,))
            if state == "archived":
                from . import task_caps

                task_caps.prune_stale(c)
            if body.action == "pause":
                paused_ids = [
                    r[0]
                    for r in c.execute(
                        "UPDATE attempts SET lease_until=? WHERE bot_id=? AND state IN ('leased','running') "
                        "RETURNING id",
                        (H.now(), bot),
                    ).fetchall()
                ]
                if paused_ids:
                    execution.expire(c, attempt_ids=paused_ids, paused=True)
            H.status_set(c, H.TICO_ACTOR, bot, state="paused" if body.action == "pause" else "idle")
        c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (bot,))
        H.event(c, who.actor, "bot." + body.action, bot)
        return {"bot": bot, "action": body.action, "revision": config["revision"] + 1}

    return mutate(request, body, work)
