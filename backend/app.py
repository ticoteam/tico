"""Authenticated, deterministic API. No runtime launch or local-machine dependency."""

import asyncio
import logging
import os
import time
from dataclasses import replace
import re
import sqlite3
from contextlib import asynccontextmanager
from urllib.parse import urlencode, urlsplit

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.exceptions import RequestValidationError
from starlette.requests import ClientDisconnect


from . import agents, app_view, mcp_oauth, oidc, runner_online, views
from . import outcome_stats
from . import pipeline_judges
from . import why_here
from . import tools_delegation
from . import routine_principal
from . import setup_failures
from . import sources as SRC
from . import owner_link, setup_handoff
from . import account_routes, org_routes
from . import org_rule_check
from . import cors, roadmaps
from . import rule_breaks
from . import task_rule_gate
from . import bot_home_merge
from . import cloud_access
from . import counsel
from . import thread_api
from . import turn_budgets, task_caps, reach
from . import (
    profiles,
    run_triggers,
    team_rules,
    update_feeds,
    visuals,
    wake_rules,
)
from . import task_privacy as privacy
from . import task_text_keys
from . import turns as turn_work
from . import models as M
from .auth import CURRENT_CONFIRMED_IDENTITY, LOCAL_SIGNIN_PATH, LOGOUT_PATH, Auth
from .config import Settings
from .observability import Observability, route as error_route
from .execution import (
    Execution,
    flag_cut,
    reset_bot_sessions,
)
from .onboarding import AGENT_OPS, Onboarding
from . import names as actor_names
from . import api_routing, deps
from . import settings_catalog
from .files import raw_media
from . import company_server
from .downloads import PUBLIC_PATHS as DOWNLOAD_PATHS
from . import hosted_updates, releases, runner_versions
from .census import Census
from .providers import MODEL_BY_ID
from .settings_admin import SettingsAdmin
from .readiness import absolute as absolute_link
from . import credential_cards
from .github import PATH as GITHUB_WEBHOOK_PATH
from .github_app import CALLBACK_PATH as GITHUB_APP_CALLBACK_PATH
from .triggers import PATH as TRIGGER_HOOK_PATH
from .listening import PUSH_PATH as LISTENING_PUSH_PATH
from .tool_proxy import PREFIX as TOOL_PROXY_PATH
from .mcp_connect import CALLBACK_PATH as MCP_SIGN_IN_PATH
from .store import H, Problem, Store
from . import bot_settings as BS
from . import bot_status_routes, computers_routes
from . import brand_icons
from .bot_status_routes import INBOX_LIMIT  # noqa: F401
from .bot_status_routes import INBOX_PAGE  # noqa: F401
from .bot_status_routes import _first_visible  # noqa: F401
from . import (
    providers_routes,
    billing_routes,
    access_routes,
    people_routes,
    task_list_routes,
    task_moves_routes,
    task_links_routes,
    bot_seats_routes,
    fleet_runner_routes,
    web_routes,
)
from .api_contract import api_v2
from backend import task_actions_routes
from backend import task_latest_routes


# Gateway image calls in flight per process (each holds a thread up to 130 s); more answer 429 with Retry-After.
GATEWAY_IMAGE_SLOTS = 4


def _vault_start(store, cipher):
    """The KMS data key, outside any request; then any secret an earlier start could not move into the vault (KMS was
    unreachable then: backend/migrations/20261117103033_one_encrypted_store.py, and a Growth file source's signing
    secret, backend/migrations/20261128182807_growth_source_secrets_to_vault.py)."""
    import importlib

    cipher.warm(store)
    for move in ("20261117103033_one_encrypted_store", "20261128182807_growth_source_secrets_to_vault"):
        importlib.import_module("backend.migrations." + move).settle(store, cipher)


def create_app(settings=None):
    settings = settings or Settings.from_env()
    api_routing.register_modules()  # Support's hooks in Core: sign-in, watchers, the hourly sweep (backend/api_routing.py)
    SRC.set_assistant_name(settings.assistant_name)  # the labels of source lines (backend/sources.py)
    telemetry = Observability(settings)
    from . import flight

    recorder = flight.Recorder() if settings.flight_recorder else None
    store = Store(settings, recorder)
    # The schema comes first, before any install below opens a transaction: a new file takes the baseline and an
    # upgraded one its pending migrations, so install-time code and every commit's hooks find the tables they name, and
    # a database below the floor is refused before anything writes to it. Startup's store.initialize does the rest.
    store.migrate()
    # How each optional module runs from this start, read before any route is added: a store that boots Finance off
    # gets none of Finance's routes and only its custody (backend/module_state.py, Store.boot_modules).
    store.boot_modules()
    census = Census(store, settings)
    releases.CHECKER.bind(census)
    auth = Auth(store)
    execution = Execution(store, auth)
    settings_admin = SettingsAdmin(store, auth, execution, MODEL_BY_ID, reset_bot_sessions)
    onboarding = Onboarding(store, auth, settings_admin, execution, MODEL_BY_ID)
    execution.runner_enrolled = onboarding.on_runner_enrolled

    lifespan = _lifespan(
        auth, execution, flight, onboarding, recorder, lambda: screen_sessions, settings, store, telemetry
    )

    app = FastAPI(
        title=settings.app_name + " API",
        version="2.0.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.store, app.state.auth, app.state.execution = store, auth, execution
    app.state.module_boot = dict(store.module_boot)  # how each optional module runs, read once (Store.boot_modules)
    app.state.onboarding = onboarding  # tests build a picked team as bots
    screen_sessions = _configure_app(
        app,
        settings,
        store,
        auth,
        execution,
        settings_admin,
        onboarding,
        telemetry,
        census,
        recorder,
        flight,
    )
    return app


def _configure_app(
    app, settings, store, auth, execution, settings_admin, onboarding, telemetry, census, recorder, flight
):
    assistant_direct, assistant_instruction, assistant_mod, assistant_valid, agent_ops_act, create_proposal = (
        _install_request_guard(
            lambda: MAX_REPORT_BYTES,
            lambda *args, **kwargs: act_for_requester(*args, **kwargs),
            app,
            auth,
            lambda *args, **kwargs: agent_ops_owns_task(*args, **kwargs),
            census,
            lambda *args, **kwargs: confirm_for_carried(*args, **kwargs),
            recorder,
            settings,
            store,
            telemetry,
        )
    )

    may_edit_routines = _routine_permissions(auth, lambda *args, **kwargs: delegated_identity(*args, **kwargs))

    flight.install_middleware(app, recorder)

    # Every route answers through TicoRoute (backend/api_routing.py). HTTP middleware's call_next wraps every response
    # as a stream, hiding its original type: names are added before that wrapping, so file and stream answers stay.
    app.router.route_class = api_routing.TicoRoute

    api_routing.include(app, flight.timing_router)

    mutate = _mutation(auth, store)
    app.state.deps = deps.Deps(
        store=store, auth=auth, mutate=mutate, settings=settings
    )  # route modules' services (backend/deps.py)

    mover, task_view, task_views, visible_tasks = task_list_routes.readers(auth)

    visual_view = visuals.wire(app, settings)
    api_routing.include(app, visuals.router)

    named_destination, send = thread_api.message_sender(
        app,
        auth,
        lambda *args, **kwargs: automations.may_reference(*args, **kwargs),
        lambda *args, **kwargs: routed_message(*args, **kwargs),
        visual_view,
    )

    _register_environment(app, settings, store)

    updater_only = _register_updates(
        app,
        census,
        mutate,
        lambda *args, **kwargs: owner_only(*args, **kwargs),
        lambda *args, **kwargs: person_only(*args, **kwargs),
        settings,
        store,
    )

    providers_routes.wire(app, updater_only=updater_only, gateway_image_slots=GATEWAY_IMAGE_SLOTS)
    api_routing.include(app, providers_routes.router)

    # ------------------------------------------------------------------ people and access
    def owner_only(who, what):
        auth.domain(who)
        if who.role != "owner":
            raise Problem("forbidden", "Only the owner " + what, 403)

    def admin_only(who, what):
        auth.domain(who)
        if not auth.bot_admin(who):
            raise Problem("forbidden", "Only an owner or an admin " + what, 403)

    from .modules.demo import demo_billing

    billing_routes.wire(app, admin_only=admin_only, demo_billing=demo_billing)
    api_routing.include(app, billing_routes.router)

    access_routes.wire(
        app,
        admin_only=admin_only,
        owner_only=owner_only,
        delegated_identity=lambda *args, **kwargs: delegated_identity(*args, **kwargs),
        propose_card=lambda *args, **kwargs: propose_card(*args, **kwargs),
        risky=lambda *args, **kwargs: risky(*args, **kwargs),
    )
    api_routing.include(app, access_routes.people_router)

    api_routing.include(app, access_routes.router)
    api_routing.include(app, account_routes.router)
    api_routing.include(app, oidc.router)
    owner_link.wire(app)
    api_routing.include(app, owner_link.router)
    setup_handoff.wire(app)
    api_routing.include(app, setup_handoff.router)
    api_routing.include(app, mcp_oauth.router)
    api_routing.include(app, account_routes.session_router)
    org_routes.wire(app, settings_admin=settings_admin)
    api_routing.include(app, org_routes.router)

    people_routes.wire(
        app, delegated_identity=lambda *args, **kwargs: delegated_identity(*args, **kwargs), visual_view=visual_view
    )
    api_routing.include(app, people_routes.router)

    (
        chat_place,
        home_place,
        rule_check,
        rule_comment_audience,
        rule_create_text,
        rule_message_audience,
        rule_message_place,
        rule_public,
        rule_summary_allowance,
        rule_target,
        rule_task_audience,
        rule_update_audience,
        rule_update_check,
        rule_update_text,
        rule_warned_fields,
        task_place,
    ) = _rule_checks(app, assistant_mod, auth, lambda *args, **kwargs: routed_message(*args, **kwargs), settings, store)

    chat_upload_checks, chat_upload_write, checked_write, routed_message, say = thread_api.messages(
        app,
        auth,
        chat_place,
        home_place,
        may_edit_routines,
        mutate,
        named_destination,
        onboarding,
        owner_only,
        rule_check,
        rule_message_audience,
        rule_message_place,
        lambda *args, **kwargs: saved_retry(*args, **kwargs),
        send,
        settings,
        store,
        task_view,
        visual_view,
    )

    api_routing.include(app, task_latest_routes.router)  # before /api/v2/tasks/{tid} would take "latest" for an id
    cap_before_preflight, create_task, handoff_preflight, saved_retry, task_create = task_actions_routes.core(
        app,
        assistant_direct,
        assistant_instruction,
        assistant_mod,
        auth,
        lambda *args, **kwargs: carried_request(*args, **kwargs),
        lambda *args, **kwargs: delegated_identity(*args, **kwargs),
        mover,
        mutate,
        lambda *args, **kwargs: person_only(*args, **kwargs),
        rule_check,
        rule_comment_audience,
        rule_create_text,
        rule_public,
        rule_summary_allowance,
        rule_target,
        rule_task_audience,
        rule_update_check,
        rule_update_text,
        rule_warned_fields,
        send,
        settings,
        settings_admin,
        store,
        task_place,
        task_view,
        visible_tasks,
        visual_view,
    )

    def person_only(who, doing):
        if who.role == "bot" or getattr(who, "via", "") or getattr(who, "task_actor", None):
            raise Problem("forbidden", "Only a person, signed in as themselves, " + doing, 403)

    task_links_routes.wire(app, mover=mover, person_only=person_only, task_view=task_view)
    api_routing.include(app, task_links_routes.router)
    from . import issue_sync_routes

    api_routing.include(app, issue_sync_routes.router)  # a task synced with an outside issue, and status maps
    from . import linear_routes

    api_routing.include(app, linear_routes.router)  # a Linear connection bound to its workspace

    bot_seats_routes.wire(
        app,
        delegated_identity=lambda *args, **kwargs: delegated_identity(*args, **kwargs),
        settings_admin=settings_admin,
    )
    api_routing.include(app, bot_seats_routes.router)

    (
        act_for_requester,
        agent_ops_owns_task,
        carried_request,
        confirm_for_carried,
        delegated_identity,
        propose_card,
        risky,
    ) = agent_ops_act.configure(app, assistant_valid, auth, create_proposal, settings, store)

    # The task-write rule check, also for task writes outside the v3 routes (backend/goal_routes.py).
    task_rules = app.state.task_rules = task_rule_gate.TaskRules(
        auth, rule_check, rule_task_audience, rule_target, store
    )
    # After delegated_identity: a change Agent Ops makes for a person is made as them.
    task_moves_routes.wire(
        app,
        delegated_identity=delegated_identity,
        handoff_preflight=handoff_preflight,
        mover=mover,
        task_rules=task_rules,
        task_view=task_view,
    )
    api_routing.include(app, task_moves_routes.router)
    api_routing.include(app, task_moves_routes.many_router)
    task_moves_routes.place_many(app)
    api_routing.include(app, task_moves_routes.late_router)
    bot_status_routes.wire(
        app, delegated_identity=delegated_identity, settings_admin=settings_admin, reset_bot_sessions=reset_bot_sessions
    )
    api_routing.include(app, bot_status_routes.router)

    api_routing.include(app, computers_routes.router)

    computer_rows, place_now = fleet_runner_routes.placement(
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
    )

    rule_audiences = fleet_runner_routes.completion(
        auth,
        rule_message_audience,
        rule_public,
        rule_target,
        rule_task_audience,
        rule_update_audience,
    )
    api_routing.include(app, fleet_runner_routes.completion_router)

    MAX_REPORT_BYTES, automations, screen_sessions = _install_features(
        app,
        auth,
        cap_before_preflight,
        census,
        chat_upload_checks,
        chat_upload_write,
        checked_write,
        computer_rows,
        create_task,
        delegated_identity,
        execution,
        flight,
        mover,
        mutate,
        onboarding,
        place_now,
        propose_card,
        rule_audiences,
        rule_check,
        say,
        send,
        settings,
        settings_admin,
        store,
        task_create,
        task_view,
        task_views,
    )

    return screen_sessions


def default_pool():
    """The event loop's default pool for one run of the lifespan (64 threads, see the lifespan). The seam a test uses to
    hold one call on it, as a busy pool would."""
    from concurrent.futures import ThreadPoolExecutor

    return ThreadPoolExecutor(max_workers=64, thread_name_prefix="tico")


def _forget_loops(app, loops):
    """The way out of the run that made `loops`: app.state stops naming them, unless a later run's are there."""
    if getattr(app.state, "loops", None) is loops:
        app.state.loops = None


def _forget_maintenance(app, store, runs):
    """After the way out drained `runs`: app.state stops naming them, and Maintenance stops launching into them."""
    from . import maintenance

    maintenance.release(store, runs)
    if getattr(app.state, "maintenance", None) is runs:
        app.state.maintenance = None


def _lifespan(auth, execution, flight, onboarding, recorder, get_screen_sessions, settings, store, telemetry):
    async def start(app, workers):
        """Everything the server starts before it serves. Each worker, the stop that ends it and the cleanup after it go
        on `workers` (backend/lifespan_workers.py) as they start, so the way out covers whatever had started."""
        screen_sessions = get_screen_sessions()
        from concurrent.futures import ThreadPoolExecutor

        store.initialize()
        # How each optional module runs from this start (backend/module_state.py).
        app.state.module_boot = dict(store.module_boot)
        from . import lifespan_workers

        lifespan_workers.forget(store)  # every worker starts again below: a death recorded before no longer holds
        # Maintenance runs, the schedule's and Run now's, are this run's from here (backend/maintenance.py `Runs`): the way
        # out stops them and waits for each before the store closes, so none reaches the store the next start opens.
        from . import maintenance

        maintenance_runs = maintenance.own(store)
        app.state.maintenance = maintenance_runs
        workers.on_stop("maintenance", maintenance_runs.stop)
        workers.task("maintenance", maintenance_runs.drained())
        workers.on_exit("maintenance", lambda: _forget_maintenance(app, store, maintenance_runs))
        # A cloud agent request a stopped process left filing is released before any request is served.
        from . import cloud_agents

        cloud_agents.release_abandoned(store)
        # Files go to the company's own bucket from the first request, when the owner set one.
        from . import company_storage

        company_storage.startup(store, app.state.vault, app.state.blobs)
        cloud_access.current(store)  # a lock kept from before the restart holds from the first request
        workers.job("auth_warm", auth.warm)  # Cloudflare's keys, before anyone signs in
        workers.job("vault_start", _vault_start, store, app.state.vault.cipher)
        # Finance on every install (backend/modules/finance/finance/setup.py): idempotent, after the migrations, one short transaction.
        try:
            from . import area_hooks

            with store.transaction() as c:
                area_hooks.finance().ensure_setup(c, settings.owner_email)
        except Exception as exc:
            telemetry.capture("finance_setup", exc)
        # The Assistant's routines it never had, the Finance Owner once Finance is set up and the rest of what completes a
        # company run with the start jobs, below (Onboarding.complete_company).
        # A strategy research run the last process was doing has no thread now: it stops, and setup shows the form.
        try:
            from . import strategy_setup

            with store.transaction() as c:
                strategy_setup.stop_running(c)
        except Exception as exc:
            telemetry.capture("strategy_setup", exc)

        # An assistant still named after the company becomes "Assistant" (idempotent).
        try:
            with store.transaction() as c:
                onboarding.name_default_assistant(c)
        except Exception as exc:
            telemetry.capture("assistant_name", exc)
        # The runs the last process still held were cut by its stop, unless their computers carry on: flagged, they
        # resume on the next sweep if they lapse (execution.cut_by_update).
        try:
            with store.transaction() as c:
                flag_cut(c, "restart")
        except Exception as exc:
            telemetry.capture("flag_cut", exc)
        # A deploy keeps the API down longer than a lease; do not fail turns for that.
        execution.grace_leases()
        # A live support session picks its link to HQ back up (backend/modules/support/support_access.py). Before serving: it also gives
        # the link worker its loop, which a support session started by the first request needs, and it re-mints the
        # token of whichever session is live, so run later it could replace the token of a session started just now.
        try:
            from .modules.support import support_access

            support_access.started(app, asyncio.get_running_loop())
        except Exception as exc:
            telemetry.capture("support_access", exc)
        telemetry.start()
        from .repositories import stop_sync

        workers.on_exit_thread("repository_sync", stop_sync, app.state.github_app)
        workers.on_stop("repository_sync", app.state.github_app.repository_stop.set)
        workers.on_stop("live_meeting_routing", app.state.live_meeting_routing.stop)

        # Work no request depends on runs beside the server; initialization and the restart repairs stay above.
        from . import start_jobs

        # TICO_START_JOBS=inline (the tests, conftest.py) runs them before serving, as a start did before.
        if os.environ.get("TICO_START_JOBS") == "inline":
            start_jobs.run(store, onboarding, telemetry, app.state.vault)
        else:
            # Short, and each job in its own transaction: it has no stop, and the way out lets it finish.
            # A one-off batch, not a loop: a failure is logged and sent to telemetry, never a dead-worker alert.
            workers.job("start_jobs", start_jobs.run, store, onboarding, telemetry, app.state.vault)
        stop = asyncio.Event()
        workers.on_stop("loops", stop.set)
        # This run's periodic loops (backend/loops.py): each a worker on `workers`, all ended by `stop`.
        from . import loops as loops_registry

        loops = loops_registry.Loops(workers, stop)
        app.state.loops = loops
        workers.on_exit("loops_state", lambda: _forget_loops(app, loops))
        # Always runs: local 90-day retention must not depend on the inbound key or HQ (sync itself stays off).
        loops.start(app.state.inbound.periodic())
        # Before the relay starts, so a start that fails after it still closes the client (closing twice is harmless: the
        # relay's run closes it too).
        workers.on_exit("screen_sessions", screen_sessions.http.close)
        if settings.screen_relay_url:
            await asyncio.to_thread(screen_sessions.start)
            loops.start(screen_sessions.periodic())
        # The lag probe rests half a second at a time on the event loop; the stop ends its rest at once.
        loops.start(flight.watch(app.state.timing))
        recorder_thread = flight.Flight(recorder, store, settings) if recorder else None
        if recorder_thread:
            recorder_thread.start()
            workers.on_stop(
                "flight_recorder", recorder_thread.halt.set
            )  # it stops sampling now; joined after the workers
            workers.on_exit_thread("flight_recorder", recorder_thread.stop)
            # SIGUSR1 (stacks) and SIGUSR2 (memory top 50) for `python -m backend.flight stacks|memory`.
            from .flight_file import install_signals

            install_signals(recorder_thread.folder, recorder_thread.file)

        async def schedule_loop():
            from .scheduler import Scheduler

            scheduler = Scheduler(store, execution, github_app=app.state.github_app)
            from . import system_routines

            def recorded(key, work):
                # One system routine's run, recorded for Settings > Routines (backend/system_routines.py).
                with system_routines.recording(store, key) as run:
                    work()
                    run.did("Done", quiet=True)

            def release_check():
                # The release check (and the anonymous count that rides on it) runs even when nobody has the
                # page open; it is a no-op until its six hours are up.
                releases.notice()
                # Subscribed updates for bots, as quiet notes; nothing is fetched while no bot subscribes.
                update_feeds.tick(store)

            # The automation queue, the email sends and the Workspace key check, each on a worker of its own beside
            # this loop (backend/drains.py): the beat's due times and recovery never wait for Gmail or a connector.
            from . import drains

            drain = drains.Drains(
                store,
                auth,
                on_error=lambda name, exc: telemetry.capture(drains.TELEMETRY[name], exc),
                stopping=stop.is_set,
            ).start()
            scheduler.drains = drain
            # The steps that call GitHub, and the release check and update feeds, on a worker of their own beside
            # this loop (backend/heartbeat.py `Outside`): a slow GitHub never holds up a due time or a recovery.
            from . import heartbeat

            outside = heartbeat.Outside(
                scheduler,
                app=app,
                telemetry=telemetry,
                also=lambda: recorded("release_check", release_check),
                stopping=stop.is_set,
            ).start()
            scheduler.outside = outside
            scheduler.retention = retention
            try:
                await run_passes(scheduler)
            finally:
                # No new claims or passes; a call already started finishes within its own timeout.
                outside.stop.set()
                await workers.offload("scheduler", drain.stop, 75)
                await workers.offload("scheduler", outside.halt, 15)

        async def run_passes(scheduler):
            from . import heartbeat

            rest = heartbeat.Rest()
            # Each pass runs on a thread fenced to this run of the store (Store.fenced): a pass the way out could not wait
            # for opens no connection to the store a later start reopened, and launches Maintenance only into this
            # run's owner (backend/maintenance.py `_owner`).
            epoch = maintenance_runs.epoch

            def fenced(work):
                def run(*args):
                    with store.fenced(epoch):
                        return work(*args)

                return run

            while not stop.is_set():
                # The Heartbeat (backend/heartbeat.py): personal alerts, the tick's due-time and recovery steps and the
                # call sweeps, in that order, each on its own (one failing never stops the next; each goes to
                # telemetry as before). The outside polls' worker is asked for its pass at the beat's time first, so
                # it runs beside the beat and never more than one pass at a time.
                ctx = heartbeat.Context(scheduler, app=app, telemetry=telemetry)
                if scheduler.outside is not None:
                    scheduler.outside.wake(ctx.at)
                try:
                    await workers.offload("scheduler", fenced(heartbeat.beat), ctx)
                except Exception as exc:
                    telemetry.capture("heartbeat", exc)
                # The rest of the pass, at most every 10 s however short the beat (heartbeat.REST_FLOOR). A skipped
                # pass's beat failures ride on the next one, so they still reach the scheduler's health row.
                if rest.due(ctx):
                    try:
                        await workers.offload("scheduler", fenced(scheduler.tick), ctx.at, ctx)
                        if scheduler.outside is not None:
                            # The release check, here only while the worker's thread is dead.
                            await workers.offload("scheduler", fenced(scheduler.outside.rest_fallback))
                    except Exception as exc:
                        telemetry.capture("scheduler", exc)
                        import logging

                        logging.getLogger("tico.scheduler").error("Scheduler tick failed: %s", type(exc).__name__)
                try:
                    # Seconds between beats (Automations > Heartbeat), read each pass: 10 by default, 5 to 60.
                    await asyncio.wait_for(
                        stop.wait(), timeout=await workers.offload("scheduler", fenced(heartbeat.interval), store)
                    )
                except TimeoutError:
                    pass

        # A rehearsal never runs them, whatever else says so (docs/install.md, "Rehearse a migration").
        timers = settings.scheduler_enabled and not settings.rehearsal
        webhooks_on = timers or settings.rehearsal
        if webhooks_on:
            # The outbound gate and the webhook deliveries below, all stopped together on the way out
            # (backend/background.py).
            from . import background

            # Told to stop with the other stops (a join of no time), then joined after the workers end.
            workers.on_stop("background", lambda: background.stop_all(0))
            workers.on_exit_thread("background", lambda: background.stop_all())
        if timers:
            # The outbound gate's worker (backend/outbound_actions.py): rung by each commit that queues an action. A
            # rehearsal copy never runs it, and a dev copy empties its table.
            from . import issue_sync, outbound_actions

            outbound_actions.start(store)
            # Two-way issue sync's engine (backend/issue_sync.py): the change log, the gate's finished writes and the
            # sweep of every active pair. Its writes go through the outbound gate above.
            issue_sync.start(store)
        # Outgoing webhooks (backend/webhook_delivery.py): a rehearsal copy runs the workers too, only to mark what is
        # due as withheld, so nothing queued there ever waits for a send that cannot happen.
        if webhooks_on:
            from . import webhook_delivery

            webhook_delivery.start(store, app.state.vault, rehearsal=settings.rehearsal)
        # Each module's own background work (backend/module_lifespans.py): Finance's workers and its upkeep
        # (backend/modules/finance/finance/lifespan.py) decide from this run what they start, rehearsal and demo included.
        from . import module_lifespans

        module_lifespans.start(
            module_lifespans.Run(
                app=app,
                store=store,
                vault=app.state.vault,
                settings=settings,
                workers=workers,
                loops=loops,
                onboarding=onboarding,
                auth=auth,
                telemetry=telemetry,
                timers=timers,
                rehearsal=settings.rehearsal,
                demo=settings.demo,
            )
        )
        if timers:
            # Webhooks waiting at Tico Gateway; the loop does nothing without a relay or a key.
            loops.start(app.state.hook_relay.periodic())
            # Physical mail (backend/modules/channels/mail/postal_mail.py): reads and routes the letters the relay and the mail-intake inbox kept.
            loops.start(app.state.postal_mail.periodic())
            loops.start(app.state.letters.periodic())
            # Sleep when idle (backend/sleep_idle.py): looks every five minutes (a cell: every minute), and only on a hosted server that asked for it.
            loops.start(app.state.sleep_idle.periodic())
            # Bots' own cloud machines (backend/cloud_machines.py): started for work, stopped when idle; Tico Cloud only.
            loops.start(app.state.cloud_machines.periodic())
            # Thread retention (backend/thread_retention.py): this run's own worker and cursor; its failures go on the
            # scheduler's health row, as when the scheduler ran it.
            from . import thread_retention

            retention = thread_retention.Retention(store)
            loops.start(retention.periodic())
            workers.task("scheduler", schedule_loop())
            loops.start(app.state.directory.periodic(telemetry))
            loops.start(app.state.granola.periodic())
        # Its loop closes it too as it ends (closing twice is harmless); this covers a start that failed before it.
        workers.on_exit("granola", app.state.granola.close)
        if timers and not settings.demo:
            loops.start(app.state.doc_sources.periodic())
        workers.on_stop("docs", app.state.doc_sources.stop.set)
        # A demo runs no scheduler: nothing fires, and nothing waits for a bot that will never run.
        import threading

        copy_stop = threading.Event()
        workers.on_stop("storage_copy", copy_stop.set)
        # The storage probe observes copy_stop even while its bounded SDK call is in flight.
        workers.thread("storage_copy", app.state.blobs.storage_loop, store, copy_stop)

        def media_stop():
            app.state.file_metadata.stop.set()
            app.state.file_metadata.wake.set()

        workers.on_stop("media", media_stop)
        loops.start(app.state.file_metadata.periodic())
        # History rows' read dependencies, settled beside the server (backend/read_deps.py); a read of a row not
        # settled yet walks its provenance as before.
        from . import read_deps

        reads_stop = threading.Event()
        workers.on_stop("read_deps", reads_stop.set)
        if timers:
            loops.start(read_deps.periodic(store, reads_stop))
        # Library › Files: search text for files published before it existed, and bytes a hard delete still has to
        # remove from storage (backend/file_library.py).
        from . import file_library

        library_stop = threading.Event()
        workers.on_stop("file_library", library_stop.set)
        if timers:
            loops.start(file_library.periodic(store, app.state.blobs, library_stop))
        if settings.demo:
            from .modules.demo import demo

            workers.task("demo", demo.keep_alive(store, stop))
        # Sign-in's own threads, one pool per run of the app: an app built and served again and again (a demo build,
        # every test) would otherwise keep 16 idle threads, and the app they hold, for the life of the process.
        # A test can run the same app's lifespan inside another (two clients on one app), so each run keeps its own
        # pool and clears the shared slot only while that slot is still its own.
        auth_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="tico-auth")
        app.state.auth_pool = auth_pool

        def auth_pool_stop():
            # Requests are done by the time the server shuts down.
            if app.state.auth_pool is auth_pool:
                app.state.auth_pool = None
            auth_pool.shutdown(wait=False, cancel_futures=True)

        workers.on_stop("auth_pool", auth_pool_stop)
        from . import needs_lane

        lane = needs_lane.start(app)  # Needs you's own build threads (backend/needs_lane.py)
        workers.on_stop("needs_lane", lambda: needs_lane.stop(app, lane))

    @asynccontextmanager
    async def lifespan(app):
        # The way out (backend/lifespan_workers.py): every stop first, then every worker under one deadline, then the
        # cleanups. It runs over whatever had started, also when the start fails part way or a worker raised.
        from . import lifespan_workers
        from .maintenance_steps import check_health

        # The default pool is min(32, cpus + 4) threads, about 6 on the server. Long waits (every
        # open chat stream's polls, uploads) filled it, and
        # every request's sign-in queued behind them for seconds. Give the loop a
        # roomier pool, and sign-in its own (app.state.auth_pool, made in the start and shut down on the way out).
        pool = default_pool()
        asyncio.get_running_loop().set_default_executor(pool)
        # A worker's death files its own Agent Ops alert at once: the Maintenance run that files the others runs on the
        # scheduler, which may be the worker that died.
        workers = lifespan_workers.Workers(
            store, telemetry, on_death=lambda: check_health.file_check_now(store, "worker_died")
        )
        try:
            await start(app, workers)
            yield
        finally:
            try:
                await workers.shutdown()
            finally:
                telemetry.close()  # never raises
                # Every worker has ended or, past the deadline, been named in the log as left behind: no read of
                # theirs is in flight, and a connection one still holds is closed when it is given back.
                store.close()
                pool.shutdown(wait=False, cancel_futures=True)  # nothing queued behind a stuck thread runs after this

    return lifespan


def _install_request_guard(
    get_report_limit,
    act_for_requester,
    app,
    auth,
    agent_ops_owns_task,
    census,
    confirm_for_carried,
    recorder,
    settings,
    store,
    telemetry,
):
    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Field names and reasons are useful; invalid input can hold credentials and is never echoed.
        detail = "; ".join(".".join(str(part) for part in error["loc"]) + ": " + error["msg"] for error in exc.errors())
        return JSONResponse({"error": {"code": "validation", "detail": detail, "retryable": False}}, status_code=422)

    app.state.observability = telemetry
    app.state.census = census
    from .fair_share import FairShare

    app.state.fair_share = FairShare.from_settings(settings)

    def raw_who_may(c, request, acting):
        """The catalogue's who-may line for a setting's write its route refused this person (settings_catalog)."""
        return settings_catalog.raw_refusal(
            c,
            auth,
            acting,
            request.method,
            request.url.path,
            agent_ops_act.parse_body(getattr(request, "_body", b"")),
            settings.public_url,
        )

    @app.exception_handler(Problem)
    async def problem_handler(request, exc):
        if getattr(exc, "payload", None) is not None:
            # A refusal whose body is its own flat payload (task_caps.Capped: CONTRACT §1), not the usual error envelope.
            return JSONResponse(exc.payload, status_code=exc.status)
        if exc.status >= 500:
            telemetry.capture("request", exc, exc.status, route=error_route(request))
            request.state.telemetry_captured = True
        caller = getattr(request.state, "privacy_source", None)
        if caller is not None and caller.actor == "bot:" + AGENT_OPS and exc.status == 403:
            # A bot handed Agent Ops a person's request that lends nothing: the person gets a Confirm card, not a refusal.
            card = await asyncio.get_running_loop().run_in_executor(None, confirm_for_carried, request, exc)
            if card:
                return JSONResponse(card)
        if (
            caller is not None
            and caller.actor == "bot:" + AGENT_OPS
            and not caller.view  # a read-only view's refusal is its own, not one to relay to a person
            and exc.status in (403, 409)
            and "fix" not in getattr(exc, "extra", {})
        ):
            # Agent Ops relays a refusal to a person: what to click, and where (agent_ops_act.fix).
            acting = getattr(request.state, "identity", None) or caller

            def hint():
                parts = request.url.path.split("/")
                with store.read() as c:
                    names = actor_names.lookup(
                        c,
                        [acting.actor]
                        + (
                            ["bot:" + (H.resolve_bot(c, parts[4]) or {}).get("id", parts[4])]
                            if parts[3:4] == ["bots"] and len(parts) > 4
                            else []
                        ),
                    )
                hint = agent_ops_act.fix(request.url.path, exc.code, exc.status, acting, names, settings.public_url)
                if (
                    hint
                    and hint["fix"].startswith(agent_ops_act.ROLE_FIX)
                    and exc.code == "forbidden"
                    and H.is_human(acting.actor)
                ):
                    # A setting's own route said no to a person it isn't theirs to change: rather than "ask an owner
                    # or admin", who may, as `tico settings` says it.
                    with store.read() as c:
                        hint = raw_who_may(c, request, acting) or hint
                return hint

            found = await asyncio.get_running_loop().run_in_executor(None, hint)
            if found:
                exc.extra = {**getattr(exc, "extra", {}), **found}
        acting = getattr(request.state, "identity", None)
        if (
            exc.status == 403
            and exc.code == "forbidden"
            and getattr(acting, "via", None) == "assistant"
            and H.is_human(acting.actor)
            and "fix" not in getattr(exc, "extra", {})
        ):
            # The person's Assistant wrote for them and the setting's route said no: who may, as `tico settings` says.
            def assistant_who_may():
                with store.read() as c:
                    return raw_who_may(c, request, acting)

            said = await asyncio.get_running_loop().run_in_executor(None, assistant_who_may)
            if said:
                exc.extra = {**getattr(exc, "extra", {}), **said}
        if getattr(exc, "extra", None) and str(exc.extra.get("link") or "").startswith("#/"):
            exc.extra = absolute_link(exc.extra, settings.public_url)
        if setup_failures.step(request.method, getattr(request.scope.get("route"), "path", "")):
            # A refused setup step leaves its category, status and ids on the server, and the answer carries the
            # row's reference (backend/setup_failures.py).
            ref = await asyncio.get_running_loop().run_in_executor(
                None, setup_failures.record, store, request, exc.code, exc.status, getattr(exc, "extra", None)
            )
            if ref:
                exc.extra = {**getattr(exc, "extra", {}), "ref": ref}
        if str(exc.code).startswith("task_"):
            # The engine's refusal, flat (docs/dev/pipelines-v3-cutover.md, "HTTP"): the rule, one line, what is
            # missing, the commands allowed next and the task's version.
            return JSONResponse(
                {"error": exc.code, "detail": exc.detail, "retryable": exc.retryable, **getattr(exc, "extra", {})},
                status_code=exc.status,
            )
        extra = getattr(exc, "extra", None) or {}
        headers = {"Retry-After": str(extra["retry_after"])} if exc.status == 429 and extra.get("retry_after") else None
        return JSONResponse(
            {
                "error": {
                    "code": exc.code,
                    "detail": exc.detail,
                    "retryable": exc.retryable,
                    **extra,
                }
            },
            status_code=exc.status,
            headers=headers,
        )

    @app.exception_handler(sqlite3.OperationalError)
    async def storage_handler(request, exc):
        telemetry.capture("request", exc, 503, route=error_route(request))
        request.state.telemetry_captured = True
        # The write lock stayed taken past store.WRITE_WAIT: a load answer, not a fault. Clients retry with the same
        # Idempotency-Key (runner, clients/tico.py, ui/app/api.ts), so the write lands once.
        if "locked" in str(exc) or "busy" in str(exc):
            return JSONResponse(
                {"error": {"code": "busy", "detail": "Tico is busy; retry shortly", "retryable": True}},
                status_code=503,
                headers={"Retry-After": "2"},
            )
        # No SQL, database paths, or request bodies in client-facing diagnostics.
        return JSONResponse(
            {"error": {"code": "storage_unavailable", "detail": "Please retry shortly", "retryable": True}},
            status_code=503,
        )

    # Bot text reaches the page as HTML; scripts run only from our own files (the web app's build), so a tag that slips
    # through a renderer cannot run. The page carries no inline script, and any inline script is refused.
    PAGE_POLICY = "script-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'self'"

    from .flight import Timing

    app.state.auth_pool = None  # the lifespan's own, while it runs; outside it sign-in uses the loop's default pool
    app.state.needs_lane = None  # the same for Needs you's builds (backend/needs_lane.py)
    app.state.loops = None  # the running lifespan's periodic loops (backend/loops.py `Loops`)
    app.state.maintenance = None  # the running lifespan's Maintenance runs (backend/maintenance.py `Runs`)
    app.state.timing = Timing()
    app.state.timing.recorder = recorder
    app.state.flight = recorder

    from .assistant import write_allowed as assistant_writes, create_proposal
    from .assistant import valid_operation as assistant_valid
    from .assistant import instruction as assistant_instruction
    from . import goal_read_back
    from . import assistant as assistant_mod
    from . import agent_ops_act

    def assistant_owns(task_id, actor, shared=False):
        """The task is the person's alone: theirs, no bot on it and none delegated. With `shared`, bots may be on it
        (a comment on it still goes to no other person)."""
        with store.read() as c:
            row = H.task(c, task_id)
            if not row:
                return False
            people = (row["owner_id"], row["requester_id"], H.task_origin(c, row))
            if shared:
                return all(a == actor or not str(a).startswith("human:") for a in people)
            if row["owner_id"] != actor:
                return False
            # Alone: no bot and no other person on it (a human requester is another person, who would see the comment).
            if any(str(a).startswith("bot:") or (str(a).startswith("human:") and a != actor) for a in people):
                return False
            return not c.execute(
                "SELECT 1 FROM task_delegations WHERE task_id=? AND expires_at>?", (task_id, H.now())
            ).fetchone()

    def assistant_to_bot(name):
        with store.read() as c:
            return str(H.resolve_actor(c, name) or "").startswith("bot:")

    def assistant_direct():
        with store.read() as c:
            return team_rules.load(c)["delegated_bots_direct"]

    def assistant_confirm_hint():
        """What a write the person's Assistant may not make on its own is refused with (`confirm_required`)."""
        return (
            "The " + settings.assistant_name + " does not make this on its own: it sends outside the company or "
            "spends money, or the owner turned off \u201cAssistant acts without asking\u201d. Propose it with `tico assistant propose` (or POST /api/v2/assistant/actions) and the person "
            "confirms a card in " + settings.app_name + "."
        )

    @app.middleware("http")
    async def request_guard(request, call_next):
        via_reset = delegation_reset = origin_reset = confirmed_reset = run_reset = cause_reset = token_reset = (
            share
        ) = None
        try:
            # The sign-in exemptions below match on prefixes; a dot segment would carry one of
            # them onto the static files ("/download/../index.html").
            if any(part in (".", "..") for part in request.url.path.split("/")):
                raise Problem("not_found", "Not found", 404)
            # An author's page runs on the visual address with same-origin (visuals.PAGE_SANDBOX), so that host answers
            # its visuals and health alone: no sign-in, API, files or web app a page there could reach as its own.
            if _on_visual_host(settings, request) and not (
                request.method in ("GET", "HEAD")
                and (request.url.path.startswith("/visuals/") or request.url.path == "/healthz")
            ):
                raise Problem("not_found", "Not found", 404)
            if request.url.path == "/healthz":
                return await call_next(request)
            # An outside requester's withdrawal link (backend/roadmaps.py withdraw): its token is the credential.
            if request.method == "DELETE" and cors.WITHDRAW_PATH.fullmatch(request.url.path):
                return await call_next(request)
            # A visual in a reply (backend/visuals.py): its signed token is the credential, and the app's cookies are
            # never read there. Its own headers stand: nothing below adds the app's framing or caching rules.
            if request.url.path.startswith("/visuals/") and request.method in ("GET", "HEAD"):
                return await call_next(request)
            # The diagram frame's page and scripts (backend/web_routes.py): the frame has no origin and sends no cookies,
            # and they are the build's own static files. Their route sets their headers.
            if request.method in ("GET", "HEAD") and web_routes.sandboxed(settings, request.url.path):
                return await call_next(request)
            if request.url.path == "/_tico/screen/v1/authorize":
                from .screen_relay import private_request

                if not private_request(request, settings):
                    raise Problem("forbidden", "Private relay key required", 403)
                chunks, total = [], 0
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > 16384:
                        raise Problem("too_large", "Relay authorization exceeds its limit", 413)
                    chunks.append(chunk)
                request._body = b"".join(chunks)
                return await call_next(request)
            # Minting a loopback session is the one unauthenticated read: it carries its own
            # secret and is refused outright unless local sign-in is configured.
            if request.url.path in (LOCAL_SIGNIN_PATH, LOGOUT_PATH, *oidc.AUTH_PATHS) and request.method == "GET":
                return await call_next(request)
            # The hosted owner's sign-in link: the page with its button, and the press that spends it (backend/owner_link.py).
            if request.url.path == owner_link.LINK_PATH and request.method in ("GET", "POST"):
                return await call_next(request)
            if request.url.path == owner_link.SCRIPT_PATH and request.method == "GET":
                return await call_next(request)
            # The setup handoff's one trade: the owner's agent holds a one-time secret and no token yet (backend/setup_handoff.py).
            if request.url.path == setup_handoff.PATH and request.method == "POST":
                return await call_next(request)
            # A frontend's one-time sign-in code, exchanged with its PKCE verifier (backend/oidc.py).
            if request.url.path == oidc.TOKEN_PATH and request.method == "POST":
                return await call_next(request)
            # The iPhone app's one-time code, spent for its web view's session cookie: the route checks its own
            # sign-in header and origin, and reads a bounded body (backend/oidc.py native_session).
            if request.url.path == oidc.SESSION_PATH and request.method == "POST":
                return await call_next(request)
            # The desktop app's installer for each system (backend/downloads.py): a link a visitor follows before
            # they have a session, and an installer is nothing to protect.
            if request.url.path in DOWNLOAD_PATHS and request.method == "GET":
                return await call_next(request)
            if request.url.path == "/api/v2/team/icon" and request.method == "GET":
                return await call_next(request)
            # The server's icons (backend/brand_icons.py): the two root icons and the brand files a page links, and nothing
            # else under /assets/.
            if request.method in ("GET", "HEAD") and brand_icons.public(request.url.path):
                return brand_icons.harden(await call_next(request))
            # Tico HQ's check that a self-run server is the one at its address (backend/company_server.py): only a
            # digest, and only while an owner's connect is pending.
            if request.url.path == company_server.PROOF_PATH and request.method == "GET":
                return await call_next(request)
            # The repository webhook (backend/github.py) carries its own HMAC signature.
            if request.url.path == GITHUB_WEBHOOK_PATH and request.method == "POST":
                return await call_next(request)
            # A webhook trigger's address carries its own secret (backend/triggers.py).
            if request.url.path.startswith(TRIGGER_HOOK_PATH) and request.method == "POST":
                return await call_next(request)
            # A file source's signed address (backend/modules/growth/growth.py): its HMAC signature is the right to post.
            if request.url.path.startswith("/api/v2/growth/in/") and request.method == "POST":
                return await call_next(request)
            # A listening's push address carries its own token (backend/listening.py).
            if request.url.path.startswith(LISTENING_PUSH_PATH) and request.method == "POST":
                return await call_next(request)
            # A proxied tool call (backend/tool_proxy.py) carries its own signed token where the vendor's key goes, and
            # no Tico identity: the route refuses anything not signed for that tool and a live run.
            if request.url.path.startswith(TOOL_PROXY_PATH):
                return await call_next(request)
            # An agent signing in to the MCP server over OAuth (backend/mcp_oauth.py): the metadata it reads first, and
            # the registration, token and revocation endpoints, which carry their own codes and secrets.
            if request.url.path.startswith(
                ("/api/v2/oauth/", "/.well-known/oauth-", "/.well-known/openid-configuration/")
            ) and (request.method == "GET" or request.url.path.endswith(("/register", "/token", "/revoke"))):
                return await call_next(request)
            # SCIM carries its own bearer token, which an identity provider holds (backend/scim.py).
            if request.url.path.startswith("/scim/v2/"):
                return await call_next(request)
            # A Hermes profile with no credential pairs itself (backend/agents.py): it asks for a code, polls with its own
            # secret, and fetches the source-available connector it runs. The person's approval is the authenticated step.
            # Tools > Settings > Email's setup command (backend/google_workspace.py): the script, and the key upload and its keep
            # check when they carry the command's code. Nothing else passes without a session. The body is read here,
            # bounded, the way the relay's is, and the route reads it again from the buffer.
            from . import google_workspace as workspace_setup

            if workspace_setup.exempt(request):
                chunks, total = [], 0
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > workspace_setup.KEY_BYTES:
                        raise Problem("too_large", "The setup upload exceeds its limit", 413)
                    chunks.append(chunk)
                request._body = b"".join(chunks)
                return await call_next(request)
            # A person's skills helper with no token yet (backend/skill_devices.py): it asks for a code and polls for its
            # token with its own secret, and its source is served to anyone. The person's approval is the signed-in step.
            from . import skill_devices

            if (
                skill_devices.public(request)
                or request.url.path == "/api/v2/skills/helper.mjs"
                and request.method == "GET"
            ):
                return await call_next(request)
            agent_door = (
                request.url.path == "/api/v2/agents/pairings"
                and request.method == "POST"
                or request.url.path.startswith("/api/v2/agents/pairings/")
                and request.method == "GET"
                or request.url.path in ("/api/v2/agents/setup-script", "/api/v2/agents/sync-skill")
                and request.method == "GET"
            )
            if request.url.path != "/api/v2/runners/enroll" and not agent_door:
                began = time.perf_counter()
                try:
                    who = await asyncio.get_running_loop().run_in_executor(
                        app.state.auth_pool, auth.authenticate, request.headers, request.url.path, request.method
                    )
                except Problem as exc:
                    # GitHub's return for the App's setup (backend/github_app.py) comes in the browser, which may hold no owner
                    # session: only the missing identity passes, and the route parks the code. Any other refusal stands.
                    # So does an MCP tool's sign-in return (backend/mcp_connect.py): its one-time state is its only right.
                    if (
                        exc.code != "identity"
                        or request.url.path not in (GITHUB_APP_CALLBACK_PATH, MCP_SIGN_IN_PATH)
                        or request.method != "GET"
                    ):
                        raise
                    return await call_next(request)
                if who.support:
                    # Again on the path as sent, still percent-encoded: the gate then reads the address the router
                    # will, not a decoded one that could differ from it.
                    from .modules.support import support_access

                    raw = request.scope.get("raw_path") or b""
                    support_access.gate(who, raw.decode("latin-1") if raw else request.url.path, request.method)
                if who.view:
                    # A bot's read-only view (backend/app_view.py), on the path as sent as well.
                    raw = request.scope.get("raw_path") or b""
                    app_view.gate(raw.decode("latin-1") if raw else request.url.path, request.method)
                if who.via == "assistant" and not who.confirmed and not who.task_actor and not who.attempt_id:
                    who = replace(who, task_actor="bot:" + settings.assistant_bot)
                request.state.auth_ms = (time.perf_counter() - began) * 1000
                request.state.identity = who
                # One API client's burst waits its turn, not the company's (backend/fair_share.py): refused before it
                # reads anything else.
                share = app.state.fair_share.admit(who, request.url.path)
                app.state.sleep_idle.seen(who, request.url.path)
                # A locked Tico Cloud company (backend/cloud_access.py): people reach only billing and the download.
                cloud_access.gate(store, who, request.url.path)
                # The Rules Owner sends nothing outside Tico (backend/counsel.py OUTWARD): refused on the server, not only in its tools.
                if counsel.is_counsel(who) and await asyncio.get_running_loop().run_in_executor(
                    None, counsel.refused, store, who, request.url.path, request.method
                ):
                    raise Problem("forbidden", counsel.REFUSED, 403)
                # The Rules Owner calls only its own routes (backend/counsel.py COUNSEL_ROUTES), and a Rules Owner run reads on them
                # only its own task, its read's document version and its own run (read_refused).
                if counsel.is_counsel(who) and (
                    reason := await asyncio.get_running_loop().run_in_executor(
                        None,
                        counsel.read_refused,
                        store,
                        auth,
                        who,
                        request.method,
                        request.url.path,
                        dict(request.query_params),
                    )
                ):
                    raise Problem("privacy", reason, 403)
                if census.person_due(who):
                    await asyncio.get_running_loop().run_in_executor(None, census.note_person, who)
                if who.via:
                    # The Assistant acting for a person (backend/assistant.py): what it writes is
                    # recorded via assistant, and unless the person just confirmed a proposal it may
                    # write only what is low-risk.
                    via_reset = H.VIA.set(who.via)
                    if who.confirmed and who.action_id:
                        confirmed_reset = CURRENT_CONFIRMED_IDENTITY.set(who)
                        origin_reset = H.DELEGATION_ORIGIN.set(
                            H.make_delegation_origin(
                                principal=who.actor,
                                delegate=who.task_actor or "",
                                via=who.via,
                                kind="confirm_card",
                                cited=who.action_id,
                                attempt_id=who.attempt_id or "",
                                confirmed=True,
                            )
                        )
                elif who.via_token:
                    # A personal token: what it writes in the person's name is not by their hand (H.delegated).
                    token_reset = H.BY_TOKEN.set(True)
                if (
                    who.attempt_id
                    and who.role != "runner"
                    and not request.url.path.startswith(run_triggers.RUNNER_PATHS)
                ):
                    # A run's own tool call: what it writes counts toward whether the run acted.
                    run_reset = H.RUN.set(who.attempt_id)
                if who.role != "runner":
                    # Whose request this is: a bot's own writes never wake that bot (backend/wake_rules.py).
                    cause_reset = wake_rules.CAUSE.set(who.actor)
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                origin = request.headers.get("origin")
                if origin and not settings.allows_origin(origin):
                    raise Problem("origin", "Cross-site writes are not allowed", 403)
                size = request.headers.get("content-length", "0")
                if not size.isdigit():
                    raise Problem("content_length", "Invalid Content-Length", 400)
                upload = request.url.path in (
                    "/api/notes",
                    "/api/send",
                    "/api/v2/uploads/tasks",
                    "/api/v2/uploads/assistant/messages",
                    "/api/v2/meetings/import",
                    "/api/v2/growth/customers",  # customer facts as CSV: 100,000 customers is about 7 MB
                ) or re.fullmatch(
                    r"/api/(?:meetings/[^/]+/send|v2/uploads/chat/[^/]+|v2/uploads/threads/[^/]+/messages)",
                    request.url.path,
                )
                docs_import = request.url.path in (
                    "/api/v2/docs/import",
                    "/api/v2/market/import",
                ) and request.state.identity.role in ("human", "owner", "bot")
                # A bot's computer publishes files up to 25 MB as raw bytes (backend/files.py).
                published = request.url.path in (
                    "/api/v2/files/uploads",
                    "/api/v2/files/imports",
                ) and request.state.identity.role in ("bot", "runner")
                # A run's raw provider stream: up to 5 MB of frames, escaped once more as a JSON string.
                captured = (
                    request.url.path.startswith("/api/v2/attempts/")
                    and request.url.path.endswith("/capture")
                    and request.state.identity.role == "runner"
                )
                memory_report = (
                    bool(re.fullmatch(r"/api/v2/bots/[^/]+/memory/report", request.url.path))
                    and request.state.identity.role == "runner"
                )
                # A bot's video or audio file streams to disk up to the server's upload limit (backend/files.py).
                media_raw = published and raw_media(request, imported=request.url.path == "/api/v2/files/imports")
                streamed = media_raw or bool(
                    re.fullmatch(r"/api/v2/tasks/[^/]+/files", request.url.path)
                    and request.headers.get("content-type", "").lower().startswith("multipart/form-data")
                )
                limit = (
                    1024 * 1024
                    if request.url.path == "/api/v2/team/icon"
                    else settings.upload_max_bytes
                    if media_raw
                    else settings.upload_max_bytes + 11_000_000
                    if streamed
                    else 14_500_000
                    if re.fullmatch(r"/api/v2/tasks/[^/]+/files", request.url.path)
                    else get_report_limit()
                    if memory_report
                    else 27_000_000
                    if published
                    else 12_000_000
                    if captured
                    else 20_000_000
                    if docs_import or upload and request.state.identity.role in ("human", "owner")
                    else 14_200_000  # a website tool's upload, 10 MB in base64 (backend/browser_commands.py)
                    if request.url.path == "/api/v2/browser/commands"
                    else 20_100_000  # a website tool's download, from the computer
                    if re.fullmatch(r"/api/v2/runner-browser-commands/[^/]+/file", request.url.path)
                    else 2_000_000
                )
                if int(size) > limit:
                    raise Problem(
                        "too_large",
                        f"Upload exceeds the file limit of {settings.upload_max_bytes} bytes"
                        if streamed
                        else "Request exceeds the upload limit",
                        413,
                    )
                # Streaming/chunked requests also have a hard limit. Starlette caches body()
                # for downstream parsing; collect only a bounded amount before assigning it.
                if streamed:
                    receive = request._receive
                    total = 0

                    async def bounded_receive():
                        nonlocal total
                        message = await receive()
                        total += len(message.get("body", b""))
                        if total > limit:
                            raise Problem(
                                "too_large", f"Upload exceeds the file limit of {settings.upload_max_bytes} bytes", 413
                            )
                        return message

                    request._receive = bounded_receive
                else:
                    chunks, total = [], 0
                    async for chunk in request.stream():
                        total += len(chunk)
                        if total > limit:
                            raise Problem("too_large", "Request exceeds the upload limit", 413)
                        chunks.append(chunk)
                    request._body = b"".join(chunks)
                    # The pieces are a second copy of the body, kept for as long as the route runs below this frame.
                    del chunks
                    # A key in task text is refused before any route reads the body (backend/task_text_keys.py).
                    if task_text_keys.scope(request.method, request.url.path):
                        await asyncio.to_thread(
                            task_text_keys.refusal,
                            store,
                            str(getattr(getattr(request.state, "identity", None), "actor", "") or ""),
                            request.method,
                            request.url.path,
                            request._body,
                            request.headers.get("content-type", ""),
                        )
                    # Bind confirmed Confirm-card dispatches strictly to the normalized body & step index stored on the card.
                    confirmed_who = getattr(request.state, "identity", None)
                    if confirmed_who and confirmed_who.confirmed and confirmed_who.action_id:

                        def _check_confirmed_body():
                            with store.read() as c:
                                return assistant_mod.matches_confirmed_body(
                                    c,
                                    confirmed_who.action_id,
                                    confirmed_who.action_step,
                                    request.method,
                                    request.url.path,
                                    request._body,
                                )

                        if not await asyncio.to_thread(_check_confirmed_body):
                            raise Problem(
                                "assistant_action",
                                "Confirmed request body does not match the Confirm card",
                                403,
                            )
                # assistant_owns reads the database: off the event loop.
                if (
                    getattr(request.state, "identity", None)
                    and request.state.identity.via
                    and not request.state.identity.confirmed
                    # A routine turn's write is one of its few mail routes (backend/routine_principal.py), already
                    # checked against its person's own mailbox; it cites no chat message, having none.
                    and not (
                        request.state.identity.via == routine_principal.VIA
                        and routine_principal.allowed(request.method, request.url.path)
                    )
                    and not await asyncio.to_thread(
                        lambda: assistant_writes(
                            request.method,
                            request.url.path,
                            settings,
                            getattr(request, "_body", b""),
                            request.state.identity.actor,
                            lambda tid, shared: assistant_owns(tid, request.state.identity.actor, shared),
                            assistant_direct(),
                            assistant_to_bot,
                        )
                    )
                ):
                    # A write the person's own Assistant run makes (backend/assistant.py): the run cites the message that
                    # started it (its turn), unless the request names another (`X-Tico-On-Behalf-Of`), and the write runs as
                    # the person, recorded via assistant for that message. Their rights are the ceiling: the route checks them.
                    header = request.headers.get(agent_ops_act.HEADER)
                    asked = header or "turn"
                    raw = getattr(request, "_body", b"")
                    # A setting from the catalogue is refused here only when only the person may change it (class `person`,
                    # `require_direct_setting`).
                    setting = request.state.identity.via == "assistant" and assistant_mod.catalogue_setting(
                        request.method, request.url.path, raw
                    )
                    # A goal change the owner's Assistant makes is saved only by their tap on its read-back's Confirm
                    # card (backend/goal_read_back.py): no unconfirmed turn of it (a cited chat turn, a Make Page turn,
                    # direct actions on or off) writes a goal or settles a suggestion, and a colour, done, dropped or
                    # reopened stays the owner's own click.
                    if goal_read_back.assistant_turn(request.state.identity):
                        if goal_read_back.saving(request.method, request.url.path):
                            raise goal_read_back.not_agreed(
                                "A goal change is saved only by the owner's tap on its read-back's Confirm card"
                            )
                        if goal_read_back.click_only(request.method, request.url.path):
                            raise Problem("stays_a_click", goal_read_back.NOT_READ_BACK, 403)
                    # The owner's "no" to a suggestion in their chat (backend/goal_read_back.py `turns_down`): admitted on
                    # their cited turn, and not on the autonomous-action setting, which only gates the other writes.
                    goal_no = (
                        asked
                        and request.state.identity.via == "assistant"
                        and goal_read_back.turns_down(request.method, request.url.path)
                    )
                    # Every write the turn makes runs on its cited words as the person, except a send or a spend (a
                    # Confirm card) and what only the person signed in does (backend/assistant.py `allowed`).
                    verdict = (
                        await asyncio.to_thread(assistant_mod.allowed, request.method, request.url.path, raw, store)
                        if request.state.identity.via == "assistant"
                        else assistant_mod.CARD_VERDICT
                    )
                    if not goal_no and verdict == assistant_mod.PERSON_VERDICT:
                        raise Problem("person_only", assistant_mod.PERSON_ONLY_HINT, 403)
                    # The switch "Assistant acts without asking" holds back writes. The HTTP MCP envelope makes no product
                    # change itself (only its usage event), and each tool call in it meets this guard as its own request.
                    if not goal_no and (
                        verdict != assistant_mod.RUN
                        or not (assistant_direct() or assistant_mod.relays_calls(request.method, request.url.path))
                    ):
                        raise Problem("confirm_required", assistant_confirm_hint(), 403)

                    def cited():
                        with store.read() as c:
                            try:
                                record = assistant_instruction(c, request.state.identity, asked)
                            except Problem:
                                if header:
                                    raise
                                # No message of the person's own is behind this run, so it is a card, as it always was.
                                raise Problem("confirm_required", assistant_confirm_hint(), 403) from None
                            assistant_mod.require_on_task(c, auth, request.state.identity, request.url.path)
                            if setting:

                                def trial(e, target, body):
                                    # The route's own rule (repositories.needs_card), tried and rolled back.
                                    from . import repositories

                                    with store.transaction() as tc:
                                        return repositories.card_words(
                                            tc, settings, auth, request.state.identity, target["bot"], body
                                        )[0]

                                assistant_mod.require_direct_setting(
                                    c, request.method, request.url.path, raw, trial, settings.public_url
                                )
                            return record

                    record = await asyncio.to_thread(cited)
                    delegation_reset = H.DELEGATION.set(record)
                    if isinstance(record, dict) and origin_reset is None:
                        origin_reset = H.DELEGATION_ORIGIN.set(
                            H.make_delegation_origin(
                                principal=str(record.get("for") or request.state.identity.actor),
                                delegate=request.state.identity.task_actor or ("bot:" + settings.assistant_bot),
                                via="assistant",
                                kind=str(record.get("run") or "asked"),
                                cited=str(record.get("cited") or ""),
                                attempt_id=request.state.identity.attempt_id or "",
                                confirmed=False,
                            )
                        )
            early = None
            caller = getattr(request.state, "identity", None)
            if caller:
                request.state.privacy_source = caller
            if caller and request.method not in ("GET", "HEAD", "OPTIONS"):
                # A bot caller walks its run's provenance here: in a thread, so the event loop keeps serving.
                def guard():
                    with store.read() as c:
                        privacy.guard_write(c, caller, request.url.path, auth)

                await asyncio.to_thread(guard)
            # The Assistant's citation was checked above; only Agent Ops borrows a requester's identity here.
            on_behalf = None if getattr(caller, "via", "") == "assistant" else request.headers.get(agent_ops_act.HEADER)
            if (
                not on_behalf
                and getattr(request.state, "identity", None) is not None
                and request.state.identity.actor == "bot:" + AGENT_OPS
                and request.url.path.startswith("/api/v2/")
                and request.url.path not in ("/api/v2/me", "/api/v2/mcp")
            ):
                body = agent_ops_act.parse_body(getattr(request, "_body", b""))
                on_behalf = (body.get("on_behalf_of") if isinstance(body, dict) else None) or request.query_params.get(
                    "on_behalf_of"
                )

                # The default applies only to what Agent Ops does for a person (the delegable routes). Its own run's
                # plumbing (credentials, attempts, jobs, its status) and its own messages stay Agent Ops': a run's
                # credential fetch as the person was refused, and every human-requested turn failed to start.
                # A bot's route is read by the bot's id (agent_ops_act.by_id), looked up off the event loop and only
                # for a bot's route.
                route = agent_ops_act.BOT_ROUTE.fullmatch(agent_ops_act.normalize(request.url.path) or "")
                named = {}
                if route and not on_behalf:

                    def bot_id(ref):
                        with store.read() as c:
                            return (H.resolve_bot(c, ref) or {}).get("id")

                    named[route.group(1)] = await asyncio.to_thread(bot_id, route.group(1))
                if not on_behalf and agent_ops_act.default_delegable(
                    request.method, request.url.path, body, request.query_params, resolve=named.get
                ):
                    on_behalf = "default"
            elif (
                not on_behalf
                and getattr(request.state, "identity", None) is not None
                and request.state.identity.role == "bot"
                and not request.state.identity.via
                and tools_delegation.route(request.method, request.url.path)
            ):
                # A Tools change by a bot: the Tools Owner makes it with the rights of the person who asked it
                # (backend/tools_delegation.py); any other bot keeps its own (`act_for_requester`).
                body = agent_ops_act.parse_body(getattr(request, "_body", b""))
                on_behalf = (
                    (body.get("on_behalf_of") if isinstance(body, dict) else None)
                    or request.query_params.get("on_behalf_of")
                    or "default"
                )
            if (
                on_behalf
                and getattr(request.state, "identity", None) is not None
                and request.state.identity.actor == "bot:" + AGENT_OPS
                and agent_ops_owns_task(request.url.path, agent_ops_act.parse_body(getattr(request, "_body", b"")))
            ):
                on_behalf = None  # Agent Ops' own task: its own words, with its own rights
            if getattr(caller, "view", None):
                on_behalf = None  # a bot's read-only view (backend/app_view.py) reads as that bot, never for a person
            if on_behalf and getattr(request.state, "identity", None) is not None:
                # Agent Ops doing what the person who asked it could do in the app (backend/agent_ops_act.py).
                early, acted = await asyncio.get_running_loop().run_in_executor(
                    None, act_for_requester, request, on_behalf
                )
                if acted is not None:
                    request.state.identity = replace(acted, task_actor=caller.task_actor or caller.actor)
                    if via_reset is None:
                        via_reset = H.VIA.set(acted.via if acted.via in tools_delegation.DELEGATE_VIAS else "botops")
                    if getattr(request.state, "delegation", None):
                        delegation_reset = H.DELEGATION.set(request.state.delegation)
                    if getattr(request.state, "delegation_origin", None) and origin_reset is None:
                        origin_reset = H.DELEGATION_ORIGIN.set(request.state.delegation_origin)
                    lent = (getattr(request.state, "delegation", None) or {}).get("for")
                    if H.is_human(lent) and cause_reset is not None:
                        # What Agent Ops does with a person's rights is that person's act: its notices wake as the same
                        # act from the app would (backend/wake_rules.py ALWAYS_WAKE "person", wake presets).
                        wake_rules.CAUSE.set(lent)
            response = early or await call_next(request)
            if response.status_code >= 500:
                from .diagnostics import request_failure

                request_failure(request, response.status_code)
            if response.status_code >= 500 and not getattr(request.state, "telemetry_captured", False):
                telemetry.capture("request", status=response.status_code, route=error_route(request))
            # The page and its files (each sent with an ETag) may be kept by the browser and
            # revalidated: an unchanged file comes back as a 304, not in
            # full on every load (slow loads on a phone). A deploy writes new files, so the
            # ETag changes and the new page arrives at once. Icons and images under /assets/ are
            # fresh for an hour. Everything else, the API above all, is never stored. Nothing
            # is kept by the CDN.
            # A route may say its answer keeps (a person's photo, a week): that stands, for the
            # browser only. The org tree asked for 26 photos on every load, 813 KB in all.
            route_keeps = (
                request.url.path.startswith("/api/")
                and request.method == "GET"
                and response.status_code in (200, 302)
                and str(response.headers.get("cache-control", "")).startswith("private, max-age=")
            )
            file_bytes = (
                request.method in ("GET", "HEAD")
                and re.fullmatch(r"/api/v2/files/[^/]+(?:/(?:poster|thumb|versions/[0-9]+))?", request.url.path)
                and response.status_code in (200, 206, 302, 304, 416)
                and "cache-control" in response.headers
            )
            # A route's no-transform (file_delivery.serve, visuals._headers) survives the rewrite below.
            transform_off = "no-transform" in str(response.headers.get("cache-control", ""))
            if route_keeps or file_bytes:
                pass  # the route's own "private, max-age=…" stands
            elif (
                request.url.path.startswith(web_routes.ASSETS_PREFIX)
                and response.status_code in (200, 304)
                and response.headers.get("cache-control") == web_routes.IMMUTABLE
            ):
                pass  # a file of the web app's build is named by its content: kept for a year
            elif not request.url.path.startswith("/api") and "etag" in response.headers:
                response.headers["Cache-Control"] = (
                    "private, max-age=3600" if request.url.path.startswith("/assets/") else "private, no-cache"
                )
            else:
                response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
                response.headers["Pragma"] = "no-cache"
            if transform_off and "no-transform" not in response.headers["Cache-Control"]:
                response.headers["Cache-Control"] += ", no-transform"
            response.headers["CDN-Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "same-origin"
            # The page frames its own PDF previews, and nothing else frames it.
            response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
            if "content-security-policy" not in response.headers:
                page = not request.url.path.startswith("/api") and response.headers.get("content-type", "").startswith(
                    "text/html"
                )
                response.headers["Content-Security-Policy"] = PAGE_POLICY if page else "frame-ancestors 'self'"
            if settings.public_url.startswith("https://"):
                response.headers["Strict-Transport-Security"] = "max-age=31536000"
            return response
        except Problem as exc:
            if exc.code == "bot_archived" and exc.extra.get("bot"):
                # The archived bot's agent is still using its credential: Health says so (views.operation_issues).
                await asyncio.get_running_loop().run_in_executor(None, agents.note_archived, store, exc.extra["bot"])
            # A browser opening a page goes to the login screen; API calls keep their 401.
            path = request.url.path
            if (
                exc.status == 401
                and auth.proxy
                and auth.proxy.name == "oidc"
                and request.method in ("GET", "HEAD")
                and not hasattr(request.state, "identity")
                and not path.startswith(("/api", "/mcp"))
                and "authorization" not in request.headers
                and "text/html" in request.headers.get("accept", "")
            ):
                back = path + ("?" + request.url.query if request.url.query else "")
                return RedirectResponse(
                    auth.proxy.sign_in_path + "?" + urlencode({"next": oidc.safe_next(back)}), status_code=302
                )
            if (
                exc.status == 401
                and auth.proxy
                and auth.proxy.name == owner_link.KIND
                and request.method in ("GET", "HEAD")
                and not hasattr(request.state, "identity")
                and not path.startswith(("/api", "/mcp"))
                and "authorization" not in request.headers
                and "text/html" in request.headers.get("accept", "")
            ):
                return RedirectResponse(owner_link.LINK_PATH, status_code=302)
            response = await problem_handler(request, exc)
            if exc.status == 401 and path == mcp_oauth.MCP_PATH:
                # Where an agent with no token can sign in (backend/mcp_oauth.py, RFC 9728).
                response.headers["WWW-Authenticate"] = mcp_oauth.challenge_header(settings)
            return response
        except ClientDisconnect:
            # The caller hung up while its request body was read (a closed tab, a canceled call): nothing failed here.
            # It ends as 499, client closed request, which the flight recorder and Sentry don't count as a server error.
            # The method only: some addresses carry their own secret (a webhook trigger's).
            logging.getLogger("tico.request").info(
                "%s request: the client disconnected before its body was read", request.method
            )
            return Response(status_code=499)
        except Exception as exc:
            from .diagnostics import request_failure

            request_failure(request, 500, exc)
            telemetry.capture("request", exc, 500, route=error_route(request))
            if setup_failures.step(request.method, getattr(request.scope.get("route"), "path", "")):
                await asyncio.get_running_loop().run_in_executor(
                    None, setup_failures.record, store, request, "server_error", 500, None, exc
                )
            raise
        finally:
            app.state.fair_share.done(share)
            if via_reset is not None:
                H.VIA.reset(via_reset)
            if token_reset is not None:
                H.BY_TOKEN.reset(token_reset)
            if delegation_reset is not None:
                H.DELEGATION.reset(delegation_reset)
            if origin_reset is not None:
                H.DELEGATION_ORIGIN.reset(origin_reset)
            if confirmed_reset is not None:
                CURRENT_CONFIRMED_IDENTITY.reset(confirmed_reset)
            if run_reset is not None:
                H.RUN.reset(run_reset)
            if cause_reset is not None:
                wake_rules.CAUSE.reset(cause_reset)

    return assistant_direct, assistant_instruction, assistant_mod, assistant_valid, agent_ops_act, create_proposal


def _routine_permissions(auth, delegated_identity):
    def may_edit_routines(c, who, bot):
        """The bot itself, or a person who manages it (its owners, its operator, an Admin, whoever it reports up
        to). A routine is the bot's standing work: the people who direct the bot set it, and the bot may set up
        its own. Agent Ops does it as the person whose chat message started its turn, checked with their rights;
        with no such person (a bot built during setup) only for a bot still being built from its template."""
        auth.domain(who)
        row = BS.one(c, bot)
        if not H.bot(c, bot):
            raise Problem("not_found", "Unknown bot", 404)
        if who.actor == "bot:" + bot:
            return
        if who.actor == "bot:" + AGENT_OPS:
            try:
                person = delegated_identity(c, who, "turn")
            except Problem:
                person = None
            if person is not None and person.actor != who.actor:
                if auth.bot_manager(c, person, bot) or auth.operator(c, person, bot):
                    return
                raise Problem("forbidden", "The person Agent Ops is acting for may not change this bot's routines", 403)
            declared = H._json(row["config"], {}) if row else {}
            if (
                (H.bot(c, bot) or {}).get("state") == "planned"
                and isinstance(declared, dict)
                and declared.get("template")
            ):
                return
            raise Problem(
                "forbidden", "Agent Ops sets routines only as the person who asked it, or on a bot it is building", 403
            )
        if auth.bot_manager(c, who, bot) or auth.operator(c, who, bot):
            return
        raise Problem("forbidden", "You cannot change this bot's routines", 403)

    return may_edit_routines


def _mutation(auth, store):
    def mutate(request, body, fn, check=None, durable=False, retry_body=None, receipt=None, checked=False):
        """`checked`: `fn` checked its own answer inside the write (Execution.claim_checked); a replay is checked by
        Store.mutate. Every other write's answer is checked here, after it commits."""

        def current_access(c):
            # Privacy can narrow after middleware preflight, including before a cached retry.
            source = getattr(request.state, "privacy_source", request.state.identity)
            privacy.guard_write(c, source, request.url.path, auth)
            if check:
                check(c)
            batch_path = re.fullmatch(r"/api/v2/batch/([^/]+)/(next|respond|commit)", request.url.path)
            if batch_path:
                row = c.execute(
                    "SELECT * FROM batches WHERE id=? AND person=?", (batch_path[1], request.state.identity.actor)
                ).fetchone()
                privacy.require_batch(c, request.state.identity, row)

        def protected_write(c):
            source = getattr(request.state, "privacy_source", request.state.identity)
            token = H.PRIVATE_WRITE.set(H.PRIVATE_WRITE.get() or privacy.private_execution(c, source))
            path = org_rule_check.PATH.set(request.url.path)  # a hold keeps its route, for Send anyway's guard
            try:
                # Only bot refusals count; human-only routes also address tasks in the trash.
                tid = request.path_params.get("tid") if H.is_bot(request.state.identity.actor) else None
                task_id = auth.resolve_task(c, request.state.identity, tid) if tid else None
                with H.refusal_task(task_id):
                    if task_id:
                        H._writer(c, request.state.identity.actor, task_id=task_id)
                    return fn(c)
            except H.Refused as exc:
                exc.private = getattr(exc, "private", False) or H.PRIVATE_WRITE.get()
                raise
            finally:
                org_rule_check.PATH.reset(path)
                H.PRIVATE_WRITE.reset(token)

        # Money writes and approval decisions pass `durable`; every other keyed write keeps the call it always made.
        money = {"durable": True} if durable else {}
        if retry_body:
            money["retry_body"] = retry_body
        if receipt:
            money["receipt"] = receipt
        result = store.mutate(
            request.state.identity,
            request.url.path,
            request.headers.get("idempotency-key"),
            body.model_dump(),
            protected_write,
            check=current_access,
            **money,
        )

        if isinstance(result, dict) and "_refusal" in result:
            refusal = result["_refusal"]
            raise Problem(
                refusal["code"],
                refusal["detail"],
                refusal["status"],
                extra={**(refusal.get("extra") or {}), "idempotency_refused": True},
            )
        if not checked:
            with store.read() as c:
                privacy.require_payload(c, (receipt and receipt(result)) or request.state.identity, result)
        return result

    return mutate


def _on_visual_host(settings, request):
    """Whether the request came to the visual address: its hostname in any port, a trailing dot dropped (check_origin
    keeps that hostname apart from the app's)."""
    host = visuals.hostname("//" + request.headers.get("host", "")).rstrip(".")
    return bool(settings.visual_origin) and host == visuals.hostname(settings.visual_origin)


def _on_app_host(settings, request):
    """Whether the request came to the app's own address, settings.public_url: one Host header with its hostname
    (any case, a trailing dot dropped) and its port (a default port the same as none). An alias
    (TICO_DOMAIN_ALIASES), the visual address and any other name the server answers on are not it."""
    hosts = request.headers.getlist("host")
    canonical = urlsplit(settings.public_url)
    if len(hosts) != 1 or not canonical.hostname:
        return False
    default = 443 if canonical.scheme == "https" else 80
    try:
        incoming = urlsplit("//" + hosts[0])
        port = incoming.port
        if incoming.username is not None or incoming.password is not None or incoming.netloc != hosts[0]:
            return False
        return (incoming.hostname or "").rstrip(".") == canonical.hostname.rstrip(".") and (
            port if port is not None else default
        ) == (canonical.port if canonical.port is not None else default)
    except ValueError:
        return False


def _register_environment(app, settings, store):
    # Liveness reads the database on its own two threads: when slow handlers hold every worker in the shared
    # pool, a probe queued behind them would time out and mark a working server unhealthy.
    health_threads = anyio.CapacityLimiter(2)

    def health_check():
        with store.read() as c:
            c.execute("SELECT 1 FROM schema_migrations").fetchone()

    @app.get("/healthz", **api_v2("Health", "getLiveness", "Is the server up (no sign-in)", security=[]))
    async def health(request: Request):
        await anyio.to_thread.run_sync(health_check, limiter=health_threads)
        answer = {
            "ok": True,
            "service": "tico",
            "protocol": 2,
            "release": settings.release_id,
            "environment_id": settings.environment_id,
        }
        # The iPhone app gives a page its bridge only on a server that names it, and signs in through the system sheet
        # (backend/oidc.py SESSION_PATH) only where OIDC is on. Only on the app's own address: an author's page on the
        # visual address, or a page on an alias whose cookies are not the app's, must not be taken for the app.
        if _on_app_host(settings, request) and not _on_visual_host(settings, request):
            answer["native_bridge"] = 1
            if isinstance(request.app.state.auth.proxy, oidc.Oidc):
                answer["native_sign_in"] = True
        return answer

    @app.get("/api/v2/config", **api_v2("Team", "getConfig", "Team and app names, version, setup state", "Config"))
    def environment(request: Request):
        """Everything a client needs to name this environment and reach its runner."""
        from .onboarding import client_features, config_view

        with store.read_transaction() as c:
            return {**config_view(c, settings, request.state.identity), "features": client_features(request.app)}


def _register_updates(app, census, mutate, owner_only, person_only, settings, store):
    def updater_only(who, what):
        """The owner, or an `update` service key (backend/service_keys.py) held by a release bot on another install."""
        if who.role == "service" and who.scope == "update":
            return
        owner_only(who, what)

    @app.get("/api/v2/system/update")
    def system_update_status(request: Request):
        updater_only(request.state.identity, "sees update progress")
        result = releases.status()
        if result.get("state") in ("healthy", "rolled_back", "failed"):
            record_update_outcome(result)
        # What this server really ran: the updater's `from` only knows in-app updates.
        with store.read() as c:
            ran = releases.history(c)
        result["running"] = releases.version()
        result["previous"] = ran[-2]["version"] if len(ran) > 1 else ""
        result["history"] = ran[-5:]
        # How the computers stand against this server's release, so a rollout can see them follow.
        result["computers"] = computer_releases()
        return result

    def computer_releases():
        """Online computers counted by state (backend/runner_versions.py): current, updating, needs_update, ..."""
        counts = {}
        with store.read() as c:
            cutoff = runner_online.cutoff()
            known = runner_versions.load(c)
            for row in c.execute(
                "SELECT id FROM runners_with_state WHERE revoked_at IS NULL AND last_seen_at>?", (cutoff,)
            ):
                state = runner_versions.view(known.get(row["id"]))["state"]
                counts[state] = counts.get(state, 0) + 1
        return counts

    @app.get("/api/v2/system/suggestions")
    def suggestion_settings(request: Request):
        from . import suggestions

        owner_only(request.state.identity, "sees suggestion privacy settings")
        with store.read() as c:
            return suggestions.privacy(c, settings)

    @app.put("/api/v2/system/suggestions")
    def suggestion_settings_save(request: Request, body: M.SuggestionSettings):
        from . import suggestions

        owner_only(request.state.identity, "changes suggestion privacy settings")
        if body.share_stats_for_suggestions is not None:
            person_only(request.state.identity, "consents to sharing suggestion statistics")
        return mutate(
            request,
            body,
            lambda c: suggestions.save_privacy(
                c, settings, request.state.identity.actor, body.model_dump(exclude_none=True)
            ),
        )

    @app.get("/api/v2/system/usage-count")
    def usage_count_status(request: Request):
        owner_only(request.state.identity, "sees the anonymous usage count settings")
        with store.read() as c:
            return census.view(c)

    @app.put("/api/v2/system/usage-count")
    def usage_count_set(request: Request, body: M.UsageCount):
        owner_only(request.state.identity, "changes the anonymous usage count")
        return census.set_enabled(body.enabled, request.state.identity.actor)

    @app.post("/api/v2/system/usage-count/reset")
    def usage_count_reset(request: Request):
        owner_only(request.state.identity, "resets the install ID")
        return census.reset_id(request.state.identity.actor)

    @app.post("/api/v2/system/usage-count/notice")
    def usage_count_notice(request: Request, body: M.UsageCountNotice):
        owner_only(request.state.identity, "sees the anonymous usage count notice")
        census.set_notice(body.state)
        return {"ok": True}

    @app.post("/api/v2/system/update/check")
    def system_update_check(request: Request):
        updater_only(request.state.identity, "checks for updates")
        return releases.check_now()

    # The updater restarts this process, so the outcome is written by whichever process first
    # sees a final state after a start; a marker row keeps it to one event per update.
    def record_update_outcome(result):
        with store.transaction() as c:
            hosted_updates.record_outcome(c, result)

    return updater_only


def _rule_checks(app, assistant_mod, auth, routed_message, settings, store):
    # transaction (`rule_check`); the verdict is applied inside it, and a held write writes nothing but its hold.
    def rule_target(c, who, ref):
        try:
            return auth.target(c, who, ref)
        except Problem:
            return H.resolve_actor(c, ref) or str(ref or "")

    def rule_task_audience(c, row, author, text="", *extra):
        """A task write's audience: owner, requester, the people a comment @mentions (each of whom it reaches and may
        add to Who can see: threads.widen), and anyone else named."""
        from . import threads as T

        people = T.mentioned_people(c, text, author) if text else []
        return [a for a in dict.fromkeys((row["owner_id"], row["requester_id"], *people, *extra)) if a]

    def rule_comment_audience(c, who, row, text, *extra):
        return rule_task_audience(c, row, who.actor, text, *extra)

    def rule_message_to(c, who, body):
        """The actor a message goes to, as `send` writes it: `to: assistant` is the person's Assistant bot."""
        if str(body.to).lower() == "assistant" and who.role in ("human", "owner") and not who.via:
            return assistant_mod.availability(c, settings, who)["bot"]
        return body.to

    def rule_message_audience(c, who, body):
        """A message's audience as the check reads it: its target and its conversation's participants. Both are
        authorized first, as the write authorizes them: a caller who cannot name the target or read the conversation
        gets 404 here, so no check reads the participants and no hold names them."""
        body = routed_message(c, who, body)
        out = {auth.target(c, who, rule_message_to(c, who, body))}
        if body.conversation_id:
            out |= set(auth.conversation(c, who, body.conversation_id).get("participants") or [])
        return sorted(out)

    def rule_message_place(who, body):
        """A message's place, as `where:` reads it: its conversation (none for a direct chat, which is a DM). The
        conversation is authorized first, as `rule_message_audience` does."""

        def place(c, author, recipients):
            if body.conversation_id:
                auth.conversation(c, who, body.conversation_id)
            return org_rule_check.place_for(c, author, recipients, body.conversation_id or "")

        return place

    def chat_place(who, bot):
        """A person's chat with a bot is the direct chat it lands in: its conversation id is the thread `where:` names.
        The chat route names no conversation, so the check finds the open chat (none yet: a DM with no thread). Once the
        bot's chats have moved, that chat is its Home (backend/bot_home_merge.py home_for_chat)."""

        def place(c, author, recipients):
            home = bot_home_merge.home_for_chat(c, who.actor, bot, create=False)
            chat = (views.direct_chat(c, who.actor, bot) or {}).get("id") or ""
            return org_rule_check.place_for(c, author, recipients, home or chat)

        return place

    def home_place(home):
        """A place that is one Home: a write there is in `where: thread:<home>`, and its kind is a thread."""

        def place(c, author, recipients):
            return org_rule_check.place_for(c, author, recipients, home)

        return place

    def task_place(who, tid):
        """A task comment's place: its task's conversation, the thread its comments are in (`where: thread:<id>`)."""

        def place(c, author, recipients):
            row = H.task(c, auth.resolve_task(c, who, tid))
            return org_rule_check.place_for(c, author, recipients, (row or {}).get("conversation_id") or "")

        return place

    def rule_check(who, operation, output, audience, obj="", context=None, place=None, *, track_route=False):
        """The check for one write by a person or a bot, or None (nothing to judge). An audience the caller may not name
        is `org_rule_check.refused`: never unchecked, the write fails with that error (`apply`). `place`: the write's
        place, or a function of (c, author, recipients) that reads it. `track_route` keeps the audience even when
        nothing matches, so a send cannot move to an unchecked recipient."""
        author = org_rule_check.author_of(who, settings.assistant_bot)
        if not track_route and (not output or not author):
            return None
        with store.read() as c:
            in_force = org_rule_check.in_force(c, org_rule_check.asking(place))
            if not track_route and not in_force:
                return None  # no rule in force: the audience (a roster read, @mentions) is never resolved
            try:
                recipients = audience(c)
            except Problem as exc:
                return org_rule_check.refused(exc)
            # A route that no rule meets keeps its place too: a rule added before the write commits is matched where
            # the write goes (org_rule_check.apply's `no_rules`).
            where = place(c, author or who.actor, recipients) if track_route and callable(place) else place
        verdict = (
            org_rule_check.preflight(
                store, app.state.judge, who, operation, output, recipients, context, obj, place=place
            )
            if in_force and output and author
            else None
        )
        if track_route and verdict is None:
            return {
                "author": author or who.actor,
                "operation": operation,
                "outcome": "no_rules",
                "recipients": sorted({r for r in recipients if r and r != (author or who.actor)}),
                "place": where or None,
            }
        return verdict

    def rule_public(body):
        """Whether a task write makes the task public: the whole company reads it."""
        return getattr(body, "visibility", None) == "public" or bool(
            getattr(body, "public_title", None) or getattr(body, "public_summary", None)
        )

    def rule_create_text(body):
        """What a new task says, as the rule check reads it: its title and first message, and its public title and
        summary."""
        return "\n\n".join(
            filter(
                None,
                (body.title, body.body, getattr(body, "public_title", None), getattr(body, "public_summary", None)),
            )
        )

    def rule_warned_fields(gate, body, row=None, approved=False):
        """A warned task write's recipient copies: the warning on every multi-line text field the write sets. A title
        (and public title) is kept whole and unmarked: a new task carries the line on its body, and on its public
        summary when the store makes it public (its type's default included: H.task_create's `public_warning`). A
        change that publishes (a public title on a task that is or becomes public, or making it public) carries the
        line on the public summary the roadmap shows. Neither does when the public text goes out only as a person
        approved it (`approved`, roadmaps.exact_approval): that text is kept exactly as approved, the approver its
        safeguard. Any other change that sets no other text field (a title, a hand-off alone) puts the line before the
        task's note (`row`'s), which stays whole."""
        out = {}
        for key in ("body", "note") if approved or row is None else ("body", "note", "public_summary"):
            value = getattr(body, key, None)
            if value:
                out[key] = org_rule_check.warned_text(gate, value)
        if row is None:
            if "body" not in out:
                out["body"] = org_rule_check.warned_note(gate, getattr(body, "body", None) or "")
            return out
        if not approved and "public_summary" not in out and rule_shows_public(body, row):
            # Public text is the public title and summary, never the note: the line goes on the summary it
            # will show (the one kept, or the line alone when there is none), the title kept whole.
            summary = getattr(body, "public_summary", None)
            # A kept summary warned before carries only this line: the bot's own text stays within the cap.
            kept = summary if summary is not None else org_rule_check.unwarned(row.get("public_summary"))
            out["public_summary"] = org_rule_check.warned_note(gate, kept)
        if not out:
            out["note"] = org_rule_check.warned_note(gate, row.get("note") or "")
        return out

    def rule_summary_allowance(gate, warned):
        """How far a warned public summary may pass the cap: the length of the line the server put before it."""
        line = org_rule_check.warn_line(gate)
        return len(line) + 2 if line and "public_summary" in warned else 0

    def rule_newly_public(body, row):
        """Whether a task change makes a task public that was not: its public text, written before, now reaches
        everyone."""
        return getattr(body, "visibility", None) == "public" and row.get("visibility") != "public"

    def rule_shows_public(body, row):
        """Whether a task change publishes public text: it makes the task public, or
        gives one that is or becomes public a new public title."""
        public = (getattr(body, "visibility", None) or row.get("visibility")) == "public"
        return public and (rule_newly_public(body, row) or bool(getattr(body, "public_title", None)))

    def rule_publishes(body, row):
        """Whether a task change puts text before the whole company: it writes public text, or makes the task
        public."""
        return bool(getattr(body, "public_title", None) or getattr(body, "public_summary", None)) or rule_newly_public(
            body, row
        )

    def rule_update_audience(c, who, body, row):
        """A task change's audience: the task's people and a new owner, and the whole company when it publishes."""
        return rule_task_audience(
            c,
            row,
            who.actor,
            "",
            *([rule_target(c, who, body.owner)] if getattr(body, "owner", None) else []),
            *(org_rule_check.company(c) if rule_publishes(body, row) else []),
        )

    def rule_update_text(c, body, row):
        """What a task change says, as the rule check reads it: its text fields, the task itself (its title and what it
        asks, `H.task_words`) when it is handed to a new owner, and the public text already written when the change
        alone makes the task public."""
        parts = [
            f"{label}: {value}"
            for key, label in (
                ("title", "Title"),
                ("note", "Note"),
                ("public_title", "Public title"),
                ("public_summary", "Public summary"),
            )
            if (value := getattr(body, key, None))
        ]
        if rule_newly_public(body, row):
            parts += [
                f"{label}: {row[key]}"
                for key, label in (("public_title", "Public title"), ("public_summary", "Public summary"))
                if row.get(key) and getattr(body, key, None) is None
            ]  # an explicit "" clears it: no text
        if getattr(body, "owner", None):
            parts.append(f"Assigned: {row['title']}\n\n{H.task_words(c, row['id'])}".rstrip())
        return "\n\n".join(parts)

    def rule_update_check(who, tid, body, row=None):
        """The check for one task change (`POST /api/v2/tasks/{tid}`, each task of a bulk change)."""
        if not org_rule_check.author_of(who, settings.assistant_bot):
            return None
        if row is None:
            with store.read() as c:
                try:
                    row = auth.task(c, who, auth.resolve_task(c, who, tid))
                except Problem as exc:
                    return org_rule_check.refused(exc)
        with store.read() as c:
            text = rule_update_text(c, body, row)
        if not text:
            return None
        only_owner = getattr(body, "owner", None) and not any(
            getattr(body, k, None) for k in ("title", "note", "public_title", "public_summary")
        )
        return rule_check(
            who,
            "task_owner" if only_owner else "task_update",
            text,
            lambda c: rule_update_audience(c, who, body, row),
            obj=f"{row['id']}@{row['version']}",
            context={"task": row["title"]},
        )

    return (
        chat_place,
        home_place,
        rule_check,
        rule_comment_audience,
        rule_create_text,
        rule_message_audience,
        rule_message_place,
        rule_public,
        rule_summary_allowance,
        rule_target,
        rule_task_audience,
        rule_update_audience,
        rule_update_check,
        rule_update_text,
        rule_warned_fields,
        task_place,
    )


def _install_features(
    app,
    auth,
    cap_before_preflight,
    census,
    chat_upload_checks,
    chat_upload_write,
    checked_write,
    computer_rows,
    create_task,
    delegated_identity,
    execution,
    flight,
    mover,
    mutate,
    onboarding,
    place_now,
    propose_card,
    rule_audiences,
    rule_check,
    say,
    send,
    settings,
    settings_admin,
    store,
    task_create,
    task_view,
    task_views,
):
    from .tags import router as tags_router, wire as wire_tags

    wire_tags(app, task_views=task_views)
    api_routing.include(app, tags_router)
    # One stream of live events for people's pages (backend/events.py).
    from . import events

    events.wire(app, store, task_views, task_view)
    api_routing.include(app, events.router)
    app.state.task_view = task_view  # for the events' read in tests (backend/tests/test_payload_budgets.py)
    # And one for each computer, in place of its polls (runner-rs/src/events.rs).
    events.wire_runner(app, store, execution)
    api_routing.include(app, events.runner_router)

    roadmaps.wire(app, mover=mover)
    api_routing.include(app, roadmaps.internal_router)
    api_routing.include(app, roadmaps.router)
    from . import service_keys

    api_routing.include(app, service_keys.router)
    # People's own Claude Code (docs/skills.md, People's Claude Code): the helper's devices, then its marketplace.
    from . import skill_devices, skill_marketplace

    api_routing.include(app, skill_devices.router)
    api_routing.include(app, skill_marketplace.router)
    views.wire(app, task_view=task_view)
    api_routing.include(app, views.router)

    @app.get("/api/v2/attempts/{aid}/goal")
    def attempt_goal(request: Request, aid: str):
        with store.read() as c:
            attempt = execution.attempt(c, request.state.identity, aid)
            msg = H.message(c, c.execute("SELECT message_id FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()[0])
            from .chat_goals import current

            return {"goal": current(c, msg["conversation_id"])}

    from . import skill_runtime

    api_routing.include(app, skill_runtime.router)  # company skills a runner stages, and their use
    from . import chat_goals

    chat_goals.wire(app, send=send)
    api_routing.include(app, chat_goals.router)
    from . import bot_task_tabs

    bot_task_tabs.wire(app, task_views)
    api_routing.include(app, bot_task_tabs.router)
    from . import cards

    cards.wire(app, task_view)
    api_routing.include(app, cards.router)

    api_routing.include(app, turn_work.router)
    from . import run_view

    api_routing.include(app, run_view.router)
    from . import documents

    api_routing.include(app, documents.router)
    from . import docs

    docs.wire(app, store, auth, mutate)
    api_routing.include(app, docs.router)
    from . import context_search

    api_routing.include(app, context_search.router)
    from . import task_context

    api_routing.include(app, task_context.router)
    from .modules.market import market

    api_routing.include(app, market.router)
    from .modules.market import market_watch

    api_routing.include(app, market_watch.router)
    from .modules.market import market_briefing

    api_routing.include(app, market_briefing.router)
    from .modules.market import market_spend

    api_routing.include(app, market_spend.router)
    api_routing.include(app, market_spend.strategy_cards_router())
    # The Strategy page's market cards install with the spend routes (backend/modules/market/market_strategy.py).
    from . import strategy

    api_routing.include(app, strategy.router)
    from . import brand

    api_routing.include(app, brand.router)
    from .modules.growth import growth, growth_computed, growth_core, growth_customers
    from .modules.growth import growth_segments as SEG

    # channels, sources, cohorts, unit economics, KPIs; first the routes Growth's own build on
    api_routing.include(app, growth_customers.router)  # customer facts in: load, delete
    api_routing.include(app, SEG.router)  # who the team sells to
    api_routing.include(app, growth_computed.router)  # cohorts computed from them
    api_routing.include(app, growth_core.router)  # cohort rows, costs and the one read
    api_routing.include(app, growth.router)
    from .modules.growth import growth_numbers

    api_routing.include(app, growth_numbers.router)  # the Growth page's numbers and the Growth line
    from .modules.growth import growth_finance

    growth_finance.wire(app)
    api_routing.include(app, growth_finance.router)  # Finance ad spend source: the campaign mapping step
    from . import strategy_setup

    api_routing.include(app, strategy_setup.router)

    from . import listening

    api_routing.include(app, listening.router)
    from . import archive

    api_routing.include(app, archive.router)
    from . import file_details, file_library, file_signings, files, media, page_apps, pages

    # Blobs, file metadata, files, the library, pages, page apps and signings, made where install_media made them; the
    # routes in its order: the files' PATCH before the library's DELETE, the library before media's GET /files/{bid}.
    media.wire(app, store, auth, mutate, task_create, chat_upload_checks, chat_upload_write)
    api_routing.include(app, files.router)
    api_routing.include(app, file_library.router)
    api_routing.include(app, file_details.router)
    api_routing.include(app, pages.router)
    api_routing.include(app, page_apps.router)  # the page apps' routes after the pages' own
    api_routing.include(app, files.late_router)
    api_routing.include(app, file_signings.router)
    api_routing.include(app, media.router)
    from . import downloads

    downloads.wire(app)
    api_routing.include(app, downloads.router)
    from . import team_icon

    api_routing.include(app, team_icon.router)
    from .modules.channels.calls import meeting_items

    meeting_items.wire(app, task_create)
    api_routing.include(app, meeting_items.router)
    pipeline_judges.install(app, store, mutate, auth)
    from . import presence

    api_routing.include(app, presence.router)
    from . import screen_actions

    screen_actions.wire(app)
    api_routing.include(app, screen_actions.router)
    from .modules.channels.calls import meeting_task_links

    api_routing.include(app, meeting_task_links.router)
    from . import connectors, google_connect

    google_connect.wire(app)
    api_routing.include(app, google_connect.router)
    api_routing.include(app, connectors.router)
    from .modules.channels.calendar import calendar_api

    calendar_api.wire(app)
    api_routing.include(app, calendar_api.router)
    from . import imports

    imports.wire(app, store=store, auth=auth, execution=execution)
    api_routing.include(app, imports.router)
    api_routing.include(app, imports.importer_routes(app))
    from .modules.channels.calls import granola_mcp

    granola_mcp.wire(app)
    api_routing.include(app, granola_mcp.router)
    from .modules.channels.calls import meeting_review

    api_routing.include(app, meeting_review.router)
    from . import credentials

    credentials.wire(app, store, delegate=delegated_identity, propose=propose_card)
    api_routing.include(app, credentials.router)
    from . import api_tools

    api_routing.include(app, api_tools.router)  # Tools: API tools, their keys and levels, and the tool index
    from . import access_requests

    api_routing.include(app, access_requests.router)  # a bot asks for a level on a tool or a repository
    from . import website_tools

    website_tools.wire(app)
    api_routing.include(app, website_tools.router)  # Tools: website tools and their accounts
    from . import tool_settings, tool_templates

    api_routing.include(app, tool_settings.router)  # Tools: an API tool's Settings, its non-secret values
    api_routing.include(app, tool_templates.router)  # Tools: multi-secret templates, paste to classify, ungroup
    from . import tool_proxy

    tool_proxy.wire(app)
    api_routing.include(app, tool_proxy.router)
    from . import rule_links

    api_routing.include(app, rule_links.router)  # Rules › Links: each way out and its checked writes
    from . import mcp_connect

    api_routing.include(app, mcp_connect.router)  # Tools: remote MCP servers, by token or OAuth sign-in
    from . import browser_commands

    browser_commands.wire(app, store)
    api_routing.include(app, browser_commands.router)  # website tools' browser: bots' verbs, computers, live view
    from . import google_workspace

    google_workspace.wire(app)
    api_routing.include(app, google_workspace.router)
    from . import web_push

    web_push.wire(app)  # after credentials.wire: the VAPID key is sealed with the vault
    api_routing.include(app, web_push.router)
    from .modules.channels.mail import mailboxes

    api_routing.include(app, mailboxes.router)
    credential_cards.wire(app, app.state.vault, AGENT_OPS, delegated_identity, settings_admin._manager)
    api_routing.include(app, credential_cards.router)
    from . import company_storage

    company_storage.wire(app)
    api_routing.include(app, company_storage.router)
    from . import tico_storage

    tico_storage.wire(app)
    api_routing.include(app, tico_storage.router)
    from . import sql

    sql.wire(app, store=store)
    api_routing.include(app, sql.router)
    from . import judge

    judge.wire(app)
    api_routing.include(app, judge.router)
    from . import thread_catchup

    api_routing.include(app, thread_catchup.router)
    from . import flow_opinions

    api_routing.include(app, flow_opinions.router)
    from . import flow_ping

    api_routing.include(app, flow_ping.router)  # Flow's "Ping your bots": bots ask the person their questions
    from . import setup_gaps

    api_routing.include(app, setup_gaps.router)  # what of the setup still waits on a person, and which bot asks for it
    from . import ask_snoozes, needs_order, stage_order

    api_routing.include(app, ask_snoozes.router)  # a person's snooze of one ask in their own Needs you
    from . import inbox, inbox_marks

    api_routing.include(app, inbox.router)  # the derived Inbox: Tasks, Threads and the person's own Mail, one list
    api_routing.include(app, inbox_marks.router)  # a person's snoozes, Done and pins on their own Inbox items
    from . import wake_retry

    api_routing.include(app, wake_retry.router)  # a person's Retry of a wake whose run stopped before replying
    api_routing.include(app, needs_order.router)  # the Needs you page's ask for Tico to sort it
    api_routing.include(app, stage_order.router)  # a stage list's ask for Tico to sort it by priority, for its person
    from . import maintenance, system_routines

    api_routing.include(app, system_routines.router)
    api_routing.include(app, maintenance.router)
    from . import heartbeat as heartbeat_screen

    api_routing.include(app, heartbeat_screen.router)
    from . import rules as wake_rules_api

    api_routing.include(app, wake_rules_api.router)  # the event catalog; wake rules are automations now
    turn_budgets.wire(app, settings_admin=settings_admin)
    api_routing.include(app, turn_budgets.router)
    from . import limits_catalog

    api_routing.include(app, limits_catalog.router)
    from . import automation_overview, automations

    automations.wire(app, store)
    api_routing.include(app, automations.router)
    api_routing.include(app, automation_overview.router)  # /runs and /stats, before /{aid} reads them as ids
    api_routing.include(app, automations.late_router)
    from . import audit_log

    api_routing.include(app, audit_log.router)
    from . import permissions_view

    api_routing.include(app, permissions_view.router)
    from . import module_state

    api_routing.include(app, module_state.router)
    api_routing.include(app, task_caps.router)
    from . import ci_runs

    ci_runs.wire(app)
    api_routing.include(app, ci_runs.router)  # CI build time: a builder's remote-run permit, a ticket's extension
    from . import org_rules

    # Org rule checks first: their /api/v2/rules/stats and /check come before org_rules' /api/v2/rules/{rule_id}.
    from .automations import replay_audience, replay_step

    org_rule_check.REPLAY["automation"] = replay_step
    org_rule_check.AUDIENCE.update(rule_audiences())
    org_rule_check.AUDIENCE["automation"] = replay_audience
    org_rule_check.wire(app, store=store)
    api_routing.include(app, org_rule_check.router)
    api_routing.include(app, rule_breaks.router)
    thread_api.wire(app, rule_check=rule_check)
    api_routing.include(app, thread_api.router)  # thread routes (§3.4); /threads/search before /threads/{id}
    from . import thread_tasks

    thread_tasks.wire(app, create_task=create_task, public_url=settings.public_url or "")
    api_routing.include(app, thread_tasks.router)  # Make task from a message
    api_routing.include(app, counsel.router)  # before org_rules: /rules/read and /rules/ask come before /rules/{id}
    api_routing.include(app, org_rules.router)
    from . import risk

    api_routing.include(app, risk.router)  # risks, matters and their links (Risk plan, slice 1)
    from . import stage_rules_api

    api_routing.include(app, stage_rules_api.router)  # stage rules: the Rules button, the Rules page's groups
    from . import monitors_api

    api_routing.include(app, monitors_api.router)  # what watches a task, stage or pipeline; preview and save
    from . import pipeline_notes_api

    api_routing.include(app, pipeline_notes_api.router)  # pipeline and stage notes, served to a bot's first turn
    api_routing.include(app, why_here.router)  # GET /api/v2/origins/{ref}: why an item is on the list
    from . import page_history

    api_routing.include(app, page_history.router)  # the pages a person opened, kept for Tico (backend/page_history.py)
    api_routing.include(app, reach.router)  # Rules › Internal: who reaches whom (docs/reach.md)
    from .modules.feedback import feedback

    api_routing.include(app, feedback.router)  # 👍/👎 on bot and person work (backend/modules/feedback/feedback.py)
    profiles.wire(app, settings_admin=settings_admin)
    api_routing.include(app, profiles.router)
    from . import screening

    screening.wire(app, store=store, auth=auth)  # prompt-injection screening at webhooks, mail, ideas and watchers
    api_routing.include(app, screening.router)
    from .modules.finance import registration as finance_module

    # Finance: budgets, P&L, expenses and actions, ad spend import settings on ad tools' pages, and the bills address
    # (emailed bills become draft bills), all under /api/v2/finance/ (backend/modules/finance/registration.py). None of
    # them when the store boots Finance off: the served OpenAPI document then lists no /api/v2/finance path.
    if store.module_boot.get("finance") != "off":
        finance_module.mount(app)
    from .entities import routes as entity_routes

    api_routing.include(app, entity_routes.router)  # Contacts: `tico contacts` (backend/entities/routes.py)
    from . import products

    api_routing.include(app, products.router)  # Company › Products: `tico products` (backend/products.py)
    api_routing.include(app, outcome_stats.router)
    from .modules.channels.calls import live_meetings

    live_meetings.wire(app)
    api_routing.include(app, live_meetings.router)
    from .modules.channels.calls import call_follow_ups, calls

    calls.wire(app)  # Tico Meet calls in threads (backend/modules/channels/calls/calls.py)
    api_routing.include(app, call_follow_ups.router)
    api_routing.include(app, calls.router)
    from .modules.channels.calls import call_notes

    api_routing.include(
        app, call_notes.router
    )  # the meeting window's notes and ringing (backend/modules/channels/calls/call_notes.py)
    from .modules.channels.mail import mail

    api_routing.include(app, mail.router)
    from . import messaging

    api_routing.include(app, messaging.router)
    from . import integrations

    integrations.wire(app, store)
    api_routing.include(app, integrations.router)
    from . import memory_history
    from .memory_history import MAX_REPORT_BYTES

    api_routing.include(app, memory_history.router)
    from . import template_refresh

    api_routing.include(app, template_refresh.router)  # a bot follows its template (docs/updates.md)
    from . import dream

    dream.wire(app, task_create, cap_before_preflight)
    api_routing.include(app, dream.router)  # a bot's Dream (docs/learnings.md)
    from . import learnings

    api_routing.include(app, learnings.router)
    from . import learned

    api_routing.include(app, learned.router)
    from . import mcp

    mcp.wire(app)
    api_routing.include(app, mcp.router)
    from . import github

    api_routing.include(app, github.router)
    from . import triggers

    triggers.wire(app)
    api_routing.include(app, triggers.router)
    from . import webhooks

    webhooks.wire(app)
    api_routing.include(app, webhooks.router)
    from . import outbound_actions

    outbound_actions.wire(app)
    api_routing.include(app, outbound_actions.router)
    # GitHub App per company: manifest setup, installation tokens for runners (docs/github-app.md).
    from . import github_app

    github_app.wire(app, settings=settings, store=store)
    api_routing.include(app, github_app.router)
    from . import worktrees

    api_routing.include(app, worktrees.router)
    # Slack tokens for the gateway container/process: sealed here, opened only there (docs/slack.md).
    from .modules.channels.slack import slack_app

    api_routing.include(app, slack_app.router)
    from .modules.channels.slack import slack_channels

    api_routing.include(app, slack_channels.router)
    # Bots read and post in Slack through the gateway, never with a token of their own (connectors/slack.py).
    from .modules.channels.slack import slack_bots

    slack_bots.wire(app, checked_write, say)
    api_routing.include(app, slack_bots.router)
    from .modules.channels.slack import slack_threads

    api_routing.include(app, slack_threads.router)
    from . import directory

    directory.wire(app)
    api_routing.include(app, directory.router)
    from . import scim

    scim.wire(app)
    api_routing.include(app, scim.router)
    from . import getting_started

    api_routing.include(app, getting_started.router)
    from . import health

    api_routing.include(app, health.router)
    flight.wire(app)
    api_routing.include(app, flight.router)
    from . import assistant

    assistant.wire(app, onboarding)
    api_routing.include(app, assistant.router)
    from . import tico_feed_routes

    api_routing.include(
        app, tico_feed_routes.router
    )  # what Tico's chat draws beside its messages (backend/tico_feed.py)
    from . import librarian, librarian_setup

    api_routing.include(app, librarian.router)
    api_routing.include(app, librarian_setup.router)
    from . import goal_routes

    api_routing.include(app, goal_routes.router)
    from . import history_log

    api_routing.include(app, history_log.router)
    from .usage import router as usage_router

    api_routing.include(app, usage_router)
    from . import bot_tools

    def as_requester(c, who):
        """Agent Ops with no `X-Tico-On-Behalf-Of` header is still doing a person's errand in a turn their chat message
        started (an older client, a route's plain tool): check the person, never Agent Ops, who manages no one's bot."""
        if who.actor != "bot:" + AGENT_OPS:
            return who
        try:
            return delegated_identity(c, who, "turn")
        except Problem:
            return who

    bot_tools.wire(app, as_requester)
    api_routing.include(app, bot_tools.router)
    from . import tool_guides

    tool_guides.wire(app, as_requester)
    api_routing.include(app, tool_guides.router)  # the Tools registry
    from .modules.channels.mail import mail_settings

    api_routing.include(app, mail_settings.router)
    from .modules.channels.mail import email_sending

    email_sending.wire(app)
    api_routing.include(app, email_sending.router)
    from . import personal_alerts

    personal_alerts.wire(app, store=store, settings=settings, auth=auth)
    api_routing.include(app, personal_alerts.router)
    from . import shared_bots

    shared_bots.wire(app, settings_admin=settings_admin)
    api_routing.include(app, shared_bots.router)
    from . import bot_copy

    bot_copy.wire(app, settings_admin=settings_admin, place_now=place_now)
    api_routing.include(app, bot_copy.router)
    # Usage reads and suggestions first: `skills/usage`, `skills/installed`, `skills/install-targets` and
    # `skills/suggestions` are not skill names.
    from . import skill_usage

    api_routing.include(app, skill_usage.router)
    from . import skill_suggestions

    api_routing.include(app, skill_suggestions.router)
    from . import skills

    api_routing.include(app, skills.router)
    from . import subscription_identity, subscription_refresh, subscriptions

    # A plan's weekly read on its computer, a subscription's name, then the subscriptions themselves.
    api_routing.include(app, subscription_refresh.router)
    api_routing.include(app, subscription_identity.router)
    subscriptions.wire(app, computer_rows=computer_rows)
    api_routing.include(app, subscriptions.router)
    from . import claude_login, model_subscriptions, plan_exits

    model_subscriptions.wire(app)
    api_routing.include(app, plan_exits.router)
    api_routing.include(app, model_subscriptions.router)
    api_routing.include(app, claude_login.router)
    from . import groups

    api_routing.include(app, groups.router)
    from . import report_order

    api_routing.include(app, report_order.router)
    api_routing.include(app, settings_catalog.router)
    from .modules.support import support

    support.wire(app, census)
    api_routing.include(app, support.router)
    from . import cloud_agents

    cloud_agents.wire(app, settings_admin)
    api_routing.include(app, cloud_agents.router)
    from . import inbound

    inbound.wire(app)
    api_routing.include(app, inbound.router)
    from . import hook_relay

    hook_relay.wire(app)
    api_routing.include(app, hook_relay.router)
    from .modules.channels.mail import postal_mail

    postal_mail.wire(app)
    api_routing.include(app, postal_mail.router)
    from .modules.channels.mail import letters

    letters.wire(app)
    api_routing.include(app, letters.router)
    from . import sleep_idle

    sleep_idle.wire(app, settings=settings, store=store, auth=auth)
    api_routing.include(app, sleep_idle.router)
    from . import cloud_machines

    cloud_machines.wire(app, settings, store, execution)
    api_routing.include(app, cloud_machines.router)
    from . import compute_pool

    api_routing.include(app, compute_pool.router)
    api_routing.include(app, company_server.router)
    from .modules.support import support_access

    support_access.wire(app)
    api_routing.include(app, support_access.router)
    from . import watchers

    api_routing.include(app, watchers.router)
    from . import maintenance_health

    api_routing.include(app, maintenance_health.router)
    from . import general_manager

    general_manager.wire(app, onboarding=onboarding, settings_admin=settings_admin)
    api_routing.include(app, general_manager.router)
    # A computer's screen in the app (backend/screen.py); its websockets go before the static mounts below.
    from . import screen, screen_relay

    screen.wire(app)
    api_routing.include(app, screen_relay.router)  # the relay's private policy route, before the screen's own
    api_routing.include(app, screen.router)
    screen_sessions = screen.registry(store)
    from . import performance

    api_routing.include(app, performance.router)
    # A bot's read-only view of the app, for its own screenshots (backend/app_view.py).
    api_routing.include(app, app_view.router)
    # A bot's browser through another computer's internet (backend/browser_exit.py); the same relay as the screen.
    from . import browser_exit

    browser_exit.wire(app, execution=execution, sessions=screen_sessions, vault=app.state.vault)
    api_routing.include(app, browser_exit.router)

    api_routing.include(app, web_routes.router)  # /next before anything else could answer it (backend/web_routes.py)
    api_routing.include(app, brand_icons.router)
    app.mount("/assets", brand_icons.files(), name="assets")
    if settings.demo:
        from .modules.demo import demo

        demo.install(app, auth, settings)
    api_routing.include(app, web_routes.page_router)  # last: every address nothing above answered is the web app's page
    from . import cors

    cors.install(app, settings)  # last, so it is outermost: a preflight is answered before sign-in
    org_rule_check.seal(app)  # every write registered above can be sent from a hold, whatever installed when
    return MAX_REPORT_BYTES, automations, screen_sessions
