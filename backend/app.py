"""Authenticated, deterministic API. No runtime launch or local-machine dependency."""

import asyncio
import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import anyio
from fastapi import FastAPI, Request


from . import app_view, mcp_oauth, oidc, runner_online, views
from . import outcome_stats
from . import pipeline_judges
from . import why_here
from . import sources as SRC
from . import owner_link, setup_handoff
from . import account_routes, org_routes
from . import org_rule_check
from . import api_deprecation, cors, task_publication
from . import rule_breaks
from . import task_rule_gate
from . import bot_home_merge
from . import cloud_access
from . import counsel
from . import thread_api
from . import turn_budgets, task_caps, reach
from . import (
    profiles,
    update_feeds,
    visuals,
)
from . import task_privacy as privacy
from . import turns as turn_work
from . import models as M
from .auth import Auth
from .config import Settings
from .observability import Observability
from .execution import (
    Execution,
    flag_cut,
    reset_bot_sessions,
)
from .onboarding import AGENT_OPS, Onboarding
from . import api_routing, deps, request_guard
from .deps import Injected
from .request_guard import on_visual_host as _on_visual_host
from . import settings_catalog
from . import company_server
from . import hosted_updates, releases, runner_versions
from .census import Census
from .providers import MODEL_BY_ID
from .settings_admin import SettingsAdmin
from . import credential_cards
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
    unreachable then: backend/vault_leftovers.py)."""
    from . import vault_leftovers

    cipher.warm(store)
    vault_leftovers.settle(store, cipher)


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
    settings_admin.first_run = onboarding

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
    from .mcp_analytics import McpAnalytics

    app.state.store, app.state.auth, app.state.execution = store, auth, execution
    app.state.mcp_analytics = McpAnalytics(settings, store)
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
    from .modules.support import support_access

    assistant_direct, assistant_instruction, assistant_mod, assistant_valid, agent_ops_act, create_proposal = (
        request_guard.install(
            app,
            settings=settings,
            store=store,
            auth=auth,
            census=census,
            telemetry=telemetry,
            recorder=recorder,
            act_for_requester=lambda *args, **kwargs: act_for_requester(*args, **kwargs),
            agent_ops_owns_task=lambda *args, **kwargs: agent_ops_owns_task(*args, **kwargs),
            confirm_for_carried=lambda *args, **kwargs: confirm_for_carried(*args, **kwargs),
            support_gate=support_access.gate,
        )
    )

    may_edit_routines = _routine_permissions(auth, lambda *args, **kwargs: delegated_identity(*args, **kwargs))

    flight.install_middleware(app, recorder)
    app.add_middleware(api_deprecation.DeprecationHeaders, routes=app.router)

    # Every route answers through TicoRoute (backend/api_routing.py), which adds names where an answer is still its
    # handler's own (a dict, a file, a stream), before the middleware sees only its messages.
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

    # Liveness reads the database on its own two threads: when slow handlers hold every worker in the shared
    # pool, a probe queued behind them would time out and mark a working server unhealthy.
    app.state.health_threads = anyio.CapacityLimiter(2)
    # Task page reads can occupy every default worker. Keep lease renewals independent
    # of those reads, expensive job selection and batches of runner output.
    app.state.renew_threads = anyio.CapacityLimiter(2)
    # What a run puts out: its event batches, stream capture and diagnostics.
    app.state.output_threads = anyio.CapacityLimiter(4)
    # Every other call a computer makes on a timer or during a turn (inputs, heartbeat, its lists): web reads that hold
    # the shared pool never make a computer look late or a steered message wait.
    app.state.runner_threads = anyio.CapacityLimiter(8)
    # The screen relay is asked over HTTP, one caller at a time: a slow one holds up only the lists of screens.
    app.state.screen_threads = anyio.CapacityLimiter(2)
    # A completion's org rule check waits on a model for seconds, so it never holds a slot that saves completions.
    app.state.rule_check_threads = anyio.CapacityLimiter(8)
    app.state.finish_threads = anyio.CapacityLimiter(2)
    # A poll still looking for work cannot take the last slot to start an existing lease.
    app.state.claim_threads = anyio.CapacityLimiter(4)
    app.state.start_threads = anyio.CapacityLimiter(2)
    # Grant delivery can write. Keep it independent of both task reads and start acknowledgements.
    app.state.grant_threads = anyio.CapacityLimiter(2)
    api_routing.include(app, environment_router)

    updater_only = _wire_updates(
        app,
        census,
        lambda *args, **kwargs: owner_only(*args, **kwargs),
        lambda *args, **kwargs: person_only(*args, **kwargs),
    )
    api_routing.include(app, updates_router)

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
    from . import improve

    improve.wire(app, settings_admin=settings_admin)
    api_routing.include(app, improve.router)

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
        rule_prepare,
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
        rule_prepare,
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
        auth, rule_prepare, rule_task_audience, rule_target, store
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

    automations, screen_sessions = _configure_features(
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


def _warm_caches(store):
    """Warm shared row_clock and roster_clock caches once before accepting requests so the first burst hits memory."""
    from . import counsel, files, read_cache, roster_clock, row_clock

    with store.read_transaction() as c:
        row_clock.parties(c)
        row_clock.access_rows(c)
        row_clock.refs(c)
        row_clock.bots(c)
        counsel.page_copies(c)
        files.all_page_identities(c)
        read_cache.configs(c)
        roster_clock.configs(c)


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
        import sqlite3

        try:
            await asyncio.to_thread(_warm_caches, store)
        except sqlite3.Error as exc:
            telemetry.capture("cache_warm", exc)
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

        from . import start_jobs

        # The owner can finish setup as soon as we serve. After that a staged brief would be discarded.
        start_jobs.ingest_setup_brief(store, telemetry)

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
        # The Slack gateway, a process of its own, rings this server's event streams through it.
        from . import events

        workers.task("other_processes", events.hear_other_processes(store, stop))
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
                # One system routine's run, recorded for Automations > Routines (backend/system_routines.py).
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
            # The steps that call GitHub, calls and models, and the release check and update feeds, on workers of their
            # own beside this loop (backend/heartbeat.py `Outside`): a slow one never holds up a due time or a recovery.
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
                    # Seconds between beats (Automations > Routines > Heartbeat), read each pass: 10 by default, 5 to 60.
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
            # Commands agents run on their Pool (backend/compute_jobs.py): placed, taken back and dropped.
            from . import compute_jobs

            loops.start(compute_jobs.Upkeep(store, execution).periodic())
            # Decide moves an agent when a computer is full or its Pool has guidance (backend/pool_keeper.py).
            from . import pool_keeper

            loops.start(pool_keeper.Keeper(store, execution).periodic())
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
        from . import mcp

        mcp_recorder = mcp.start_local_recorder(app)
        workers.on_stop("mcp_record", lambda: mcp.close_local_recorder(app, mcp_recorder))
        workers.on_exit_thread("mcp_record", mcp_recorder.stop)
        app.state.mcp_analytics.start()
        workers.on_stop("mcp_analytics", app.state.mcp_analytics.signal_stop)
        workers.on_exit_thread("mcp_analytics", app.state.mcp_analytics.close)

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
            from .server import require_free_threading

            require_free_threading()  # after every module the app and its start import
            from . import maintenance

            # Copied into each request as it arrives: Run now launches into the lifespan that accepted it (#6574).
            yield {maintenance.LIFESPAN_STATE: app.state.maintenance}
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
            # Inside the write, so privacy is read as it stands when the write commits, a cached retry's included.
            source = getattr(request.state, "privacy_source", request.state.identity)
            privacy.guard_write(c, source, request.url.path, auth)
            if ref := getattr(request.state, "inbox_read_ref", None):
                from .assistant import instruction

                if instruction(c, source, ref) != H.DELEGATION.get():
                    raise Problem("on_behalf_of", "The cited instruction changed before the read mark was saved", 403)
            if check:
                check(c)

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
                    credential_cards.scrub_words(request.state.identity.attempt_id, request.url.path, body)
                    return fn(c)
            except H.Refused as exc:
                exc.private = getattr(exc, "private", False) or H.PRIVATE_WRITE.get()
                raise
            finally:
                org_rule_check.PATH.reset(path)
                H.PRIVATE_WRITE.reset(token)

        if getattr(request.state, "write_preview", False):
            return store.preview(request.state.identity, current_access, protected_write)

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


environment_router = api_routing.router()


@environment_router.get("/healthz", **api_v2("Health", "getLiveness", "Is the server up (no sign-in)", security=[]))
async def health(request: Request, deps: Injected):
    store = deps.store
    settings = deps.settings

    def health_check():
        with store.read() as c:
            c.execute("SELECT 1 FROM schema_migrations").fetchone()

    await anyio.to_thread.run_sync(health_check, limiter=request.app.state.health_threads)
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


@environment_router.get(
    "/api/v2/config", **api_v2("Team", "getConfig", "Team and app names, version, setup state", "Config")
)
def environment(request: Request, deps: Injected):
    """Everything a client needs to name this environment and reach its runner."""
    from .onboarding import client_features, config_view

    with deps.store.read_transaction() as c:
        return {**config_view(c, deps.settings, request.state.identity), "features": client_features(request.app)}


@dataclass(frozen=True)
class _UpdatesServices:
    census: Census
    owner_only: Callable[..., Any]
    person_only: Callable[..., Any]
    updater_only: Callable[..., Any]


def _wire_updates(app, census, owner_only, person_only):
    def updater_only(who, what):
        """The owner, or an `update` service key (backend/service_keys.py) held by a release bot on another install."""
        if who.role == "service" and who.scope == "update":
            return
        owner_only(who, what)

    app.state.updates_services = _UpdatesServices(
        census=census,
        owner_only=owner_only,
        person_only=person_only,
        updater_only=updater_only,
    )
    return updater_only


def _computer_releases(store):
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


# The updater restarts this process, so the outcome is written by whichever process first
# sees a final state after a start; a marker row keeps it to one event per update.
def _record_update_outcome(store, result):
    with store.transaction() as c:
        hosted_updates.record_outcome(c, result)


updates_router = api_routing.router()


@updates_router.get("/api/v2/system/update")
def system_update_status(request: Request, deps: Injected):
    services: _UpdatesServices = request.app.state.updates_services
    services.updater_only(request.state.identity, "sees update progress")
    result = releases.status()
    if result.get("state") in ("healthy", "rolled_back", "failed"):
        _record_update_outcome(deps.store, result)
    # What this server really ran: the updater's `from` only knows in-app updates.
    with deps.store.read() as c:
        ran = releases.history(c)
    result["running"] = releases.version()
    result["previous"] = ran[-2]["version"] if len(ran) > 1 else ""
    result["history"] = ran[-5:]
    # How the computers stand against this server's release, so a rollout can see them follow.
    result["computers"] = _computer_releases(deps.store)
    return result


@updates_router.get("/api/v2/system/suggestions")
def suggestion_settings(request: Request, deps: Injected):
    from . import suggestions

    services: _UpdatesServices = request.app.state.updates_services
    services.owner_only(request.state.identity, "sees suggestion privacy settings")
    with deps.store.read() as c:
        return suggestions.privacy(c, deps.settings)


@updates_router.put("/api/v2/system/suggestions")
def suggestion_settings_save(request: Request, body: M.SuggestionSettings, deps: Injected):
    from . import suggestions

    services: _UpdatesServices = request.app.state.updates_services
    services.owner_only(request.state.identity, "changes suggestion privacy settings")
    if body.share_stats_for_suggestions is not None:
        services.person_only(request.state.identity, "consents to sharing suggestion statistics")
    return deps.mutate(
        request,
        body,
        lambda c: suggestions.save_privacy(
            c, deps.settings, request.state.identity.actor, body.model_dump(exclude_none=True)
        ),
    )


@updates_router.get("/api/v2/system/usage-count")
def usage_count_status(request: Request, deps: Injected):
    services: _UpdatesServices = request.app.state.updates_services
    services.owner_only(request.state.identity, "sees the anonymous usage count settings")
    with deps.store.read() as c:
        return services.census.view(c)


@updates_router.put("/api/v2/system/usage-count")
def usage_count_set(request: Request, body: M.UsageCount):
    services: _UpdatesServices = request.app.state.updates_services
    services.owner_only(request.state.identity, "changes the anonymous usage count")
    return services.census.set_enabled(body.enabled, request.state.identity.actor)


@updates_router.post("/api/v2/system/usage-count/reset")
def usage_count_reset(request: Request):
    services: _UpdatesServices = request.app.state.updates_services
    services.owner_only(request.state.identity, "resets the install ID")
    return services.census.reset_id(request.state.identity.actor)


@updates_router.post("/api/v2/system/usage-count/notice")
def usage_count_notice(request: Request, body: M.UsageCountNotice):
    services: _UpdatesServices = request.app.state.updates_services
    services.owner_only(request.state.identity, "sees the anonymous usage count notice")
    services.census.set_notice(body.state)
    return {"ok": True}


@updates_router.post("/api/v2/system/update/check")
def system_update_check(request: Request):
    services: _UpdatesServices = request.app.state.updates_services
    services.updater_only(request.state.identity, "checks for updates")
    return releases.check_now()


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

    def rule_reads(c, who, operation, output, audience, place, track_route):
        """What a check reads before its rules, on `c`: (who it reaches, its verdict when that is known already, whether
        to ask, the answer when no rule meets a tracked route)."""
        author = org_rule_check.author_of(who, settings.assistant_bot)
        in_force = org_rule_check.in_force(c, org_rule_check.asking(place, c))
        if not track_route and not in_force:
            return (
                None,
                None,
                False,
                None,
            )  # no rule in force: the audience (a roster read, @mentions) is never resolved
        try:
            recipients = audience(c)
        except Problem as exc:
            return None, org_rule_check.refused(exc), False, None
        unmet = None
        if track_route:
            # A route that no rule meets keeps its place too: a rule added before the write commits is matched where
            # the write goes (org_rule_check.apply's `no_rules`).
            where = place(c, author or who.actor, recipients) if callable(place) else place
            unmet = {
                "author": author or who.actor,
                "operation": operation,
                "outcome": "no_rules",
                "recipients": sorted({r for r in recipients if r and r != (author or who.actor)}),
                "place": where or None,
            }
        return recipients, None, bool(in_force and output and author), unmet

    def rule_check(
        who, operation, output, audience, obj="", context=None, place=None, *, track_route=False, task_gate=False
    ):
        """The check for one write by a person or a bot, or None (nothing to judge). An audience the caller may not name
        is `org_rule_check.refused`: never unchecked, the write fails with that error (`apply`). `place`: the write's
        place, or a function of (c, author, recipients) that reads it. `track_route` keeps the audience even when
        nothing matches, so a send cannot move to an unchecked recipient."""
        if not track_route and (not output or not org_rule_check.author_of(who, settings.assistant_bot)):
            return None
        with store.read() as c:
            recipients, known, asks, unmet = rule_reads(c, who, operation, output, audience, place, track_route)
        if known:
            return known
        verdict = (
            org_rule_check.preflight(
                store,
                app.state.judge,
                who,
                operation,
                output,
                recipients,
                context,
                obj,
                place=place,
                task_gate=task_gate,
            )
            if asks
            else None
        )
        return unmet if verdict is None else verdict

    def rule_prepare(
        c, who, operation, output, audience, obj="", context=None, place=None, *, track_route=False, task_gate=False
    ):
        """`rule_check` up to its call: all it reads, on the caller's connection, so a task write's reads share one
        snapshot. Returns what takes no argument and gives the verdict, to call once `c` is given back: it asks the
        judge, and no connection is held while a judge answers."""
        if not track_route and (not output or not org_rule_check.author_of(who, settings.assistant_bot)):
            return lambda: None
        recipients, known, asks, unmet = rule_reads(c, who, operation, output, audience, place, track_route)
        if known or not asks:
            answer = known or unmet
            return lambda: answer
        judged = org_rule_check.prepare(
            c,
            store,
            app.state.judge,
            who,
            operation,
            output,
            recipients,
            context,
            obj,
            place=place,
            task_gate=task_gate,
        )

        def finish():
            verdict = judged()
            return unmet if verdict is None else verdict

        return finish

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
        approved it (`approved`, task_publication.exact_approval): that text is kept exactly as approved, the approver its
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
        rule_prepare,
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


def _configure_features(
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

    task_publication.wire(app, mover=mover)
    api_routing.include(app, task_publication.internal_router)
    api_routing.include(app, task_publication.router)
    from . import service_keys

    api_routing.include(app, service_keys.router)
    # People's own Claude Code (docs/skills.md, People's Claude Code): the helper's devices, then its marketplace.
    from . import skill_devices, skill_marketplace

    api_routing.include(app, skill_devices.router)
    api_routing.include(app, skill_marketplace.router)
    views.wire(app, task_view=task_view)
    api_routing.include(app, views.router)

    from . import skill_runtime

    api_routing.include(app, skill_runtime.router)  # company skills a runner stages, and their use
    from . import chat_goals

    chat_goals.wire(app, send=send, execution=execution)
    api_routing.include(app, chat_goals.router)
    from . import bot_task_tabs

    bot_task_tabs.wire(app, task_views)
    api_routing.include(app, bot_task_tabs.router)
    from . import pins

    api_routing.include(app, pins.router)

    api_routing.include(app, turn_work.router)
    from . import run_view

    api_routing.include(app, run_view.router)
    from . import docs

    docs.wire(app, store, auth, mutate)
    api_routing.include(app, docs.router)
    from . import context_search

    api_routing.include(app, context_search.router)
    from . import task_context

    api_routing.include(app, task_context.router)

    from . import listening

    api_routing.include(app, listening.router)
    from . import archive

    api_routing.include(app, archive.router)
    from . import file_details, file_library, file_signings, files, media, page_apps, pages

    # Blobs, file metadata, files, the library, pages, page apps and signings, made where install_media made them; the
    # routes in its order: the files' PATCH before the library's DELETE, the library before media's GET /files/{bid}.
    media.wire(app, store, auth, mutate, task_create, chat_upload_checks, chat_upload_write)
    onboarding.files = app.state.files  # the pages a setup brief makes (backend/setup_brief_apply.py)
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
    from .modules.channels.calendar import availability

    api_routing.include(app, availability.router)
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
    from . import judge

    judge.wire(app)
    api_routing.include(app, judge.router)
    from . import setup_gaps

    api_routing.include(app, setup_gaps.router)  # what of the setup still waits on a person, and which bot asks for it
    from . import inbox, inbox_marks, inbox_pass, stage_order

    api_routing.include(app, inbox.router)  # the derived Inbox: Tasks, Threads and the person's own Mail, one list
    # a person's snoozes, Done and pins on their own Inbox items, and the snooze of one ask in their own Needs you
    api_routing.include(app, inbox_marks.router)
    api_routing.include(app, inbox_pass.router)
    from . import wake_retry

    api_routing.include(app, wake_retry.router)  # a person's Retry of a wake whose run stopped before replying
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
    from . import memory_report

    api_routing.include(app, memory_report.router)  # a no-op kept for v0.6.0 runners
    from . import template_refresh

    api_routing.include(app, template_refresh.router)  # a bot follows its template (docs/updates.md)
    from . import dream

    dream.wire(app, task_create, cap_before_preflight)
    api_routing.include(app, dream.router)  # a bot's Dream (docs/learnings.md)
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
    from . import debug_monitor

    api_routing.include(app, debug_monitor.router)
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
    from .modules.channels.mail import mail_setup

    api_routing.include(app, mail_setup.router)
    from . import scheduler as _scheduler

    _scheduler.register_hourly_sweep(mail_setup.sweep)  # a setup past its end date is revoked as expired
    from . import personal_alerts

    personal_alerts.wire(app, store=store, settings=settings, auth=auth)
    api_routing.include(app, personal_alerts.router)
    from . import shared_bots

    shared_bots.wire(app, settings_admin=settings_admin)
    api_routing.include(app, shared_bots.router)
    from . import bot_copy

    bot_copy.wire(app, settings_admin=settings_admin, place_now=place_now)
    api_routing.include(app, bot_copy.router)
    # Usage reads first: `skills/usage`, `skills/installed` and `skills/install-targets` are not skill names.
    from . import skill_usage

    api_routing.include(app, skill_usage.router)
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

    from .modules.channels.social import routes as social_routes

    api_routing.include(app, social_routes.router)
    from . import sleep_idle

    sleep_idle.wire(app, settings=settings, store=store, auth=auth)
    api_routing.include(app, sleep_idle.router)
    from . import cloud_machines, pools

    api_routing.include(app, pools.router)
    cloud_machines.wire(app, settings, store, execution)
    api_routing.include(app, cloud_machines.router)
    from . import compute_jobs, compute_pool

    api_routing.include(app, compute_pool.router)
    api_routing.include(app, compute_jobs.router)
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

    cors.install(app, settings)  # last, so it is outermost: a preflight is answered before sign-in
    org_rule_check.seal(app)  # every write registered above can be sent from a hold, whatever installed when
    return automations, screen_sessions
