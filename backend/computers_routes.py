"""Computer routes: enrollment, heartbeat, runner logins and harness actions, revoke."""

import json
from typing import TYPE_CHECKING

import anyio.to_thread
from fastapi import Request
from . import (
    api_routing,
    bot_settings as BS,
    cloud_machines,
    compute_pool,
    harness_actions,
    inbox_isolation,
    model_login,
    models as M,
    providers as Providers,
    quarantine_stops,
    runner_versions,
    views,
)
from .auth import Identity, validate_identity
from .execution import runner_repository
from .deps import Injected
from .fast_json import answering_json
from .store import H, P, Problem

if TYPE_CHECKING:
    from .execution import Execution
    from .observability import Observability


router = api_routing.router()


@router.post("/api/v2/enrollments")
def issue_enrollment(request: Request, deps: Injected, body: M.EnrollmentRequest):
    mutate = deps.mutate
    execution: Execution = request.app.state.execution
    return mutate(request, body, lambda c: execution.issue_enrollment(c, request.state.identity, body))


@router.post("/api/v2/runners/enroll")
@api_routing.guarded(public_auth="sign_in")
def enroll(request: Request, body: M.Enrollment):
    execution: Execution = request.app.state.execution
    return execution.enroll(body)


@router.post("/api/v2/runners/errors")
def runner_errors(request: Request, body: M.RunnerErrors):
    """Where a runner panicked, for the install's opt-in error reporting; dropped when that is off."""
    telemetry: Observability = request.app.state.observability
    if request.state.identity.role != "runner":
        raise Problem("identity", "A registered runner is required", 403)
    telemetry.capture_runner(request.state.identity.runner_id, body.version, body.panics)
    return {"ok": True}


@router.post("/api/v2/runners/heartbeat")
async def heartbeat(request: Request, deps: Injected, body: M.Heartbeat):
    return await anyio.to_thread.run_sync(
        answering_json(_heartbeat), request, deps, body, limiter=request.app.state.runner_threads
    )


def _heartbeat(request: Request, deps: Injected, body: M.Heartbeat):
    store = deps.store
    mutate = deps.mutate
    execution: Execution = request.app.state.execution
    from .worktrees import live_turn_cache

    # Keep the expensive, repeated provenance walks off the write lock, and close the read connection
    # before queuing on WriterGate so heartbeats never hold two pooled connections at once.
    with store.read() as snapshot:
        snapshot.execute("BEGIN")
        try:
            validate_identity(snapshot, request.state.identity)
            execution.require_runner(request.state.identity)
            selected = live_turn_cache(snapshot, request.state.identity.runner_id)
        finally:
            snapshot.rollback()

    from .execution_machines import prepare_heartbeat

    prepared = prepare_heartbeat(body)

    def work(c):
        from . import provenance_clock

        clock = selected.get(("provenance_clock",))
        unchanged = clock is not None and provenance_clock.current(c) == clock
        return execution.heartbeat(
            c, request.state.identity, body, live_tasks=selected if unchanged else None, prepared=prepared
        )

    result = mutate(request, body, work)
    # Idempotent heartbeat replays also need the remaining time at this read.
    with store.read() as c:
        if lease := cloud_machines.burst_lease(c, request.state.identity.runner_id):
            result["burst_lease"] = lease
    return result


@router.get("/api/v2/runners/desired")
def desired_runner_release(request: Request, deps: Injected, kind: str = ""):
    store = deps.store
    execution: Execution = request.app.state.execution
    with store.read() as c:
        runner = execution.runner(c, request.state.identity)
        burst = compute_pool.target(c, runner)
        # `kind`: what the runner says it is, before its first report (runner_versions.through).
        wanted = runner_versions.desired_for(c, request.state.identity.runner_id, kind)
    # `screen_v1`: this server takes the capability and `readiness.screen` (an older one refuses the heartbeat).
    # `screen_displays_v1`: `readiness.screen.displays` may list active per-turn virtual displays (an older one refuses it).
    # `limit_resets_at`: a run's result may say when its usage limit resets (an older one refuses the field).
    # `usage_requests`: a run's usage may carry each model request's tokens (an older one refuses the field).
    # `usage_request_main`: ... and a fourth count marking the bot's own requests (an older one refuses it).
    # `usage_cache_writes`: a run's usage may carry `cache_write_tokens` apart from `input_tokens` (an older one refuses
    # the field; the runner then counts cache writes in input, as before).
    # `usage_cache_write_1h`: ... and `cache_write_1h_tokens`, the part of them written with the 1-hour TTL (an older
    # one refuses the field; the runner then leaves it out and the server guesses the split from the sign-in).
    # `run_pushes`: a run's result may list the pushes its task worktrees made (an older one refuses the field).
    # `run_rotation`: a run's result may say it started a fresh session and why (an older one refuses the field).
    # `run_session`: a run's result may say whether it resumed its session or started a new one, and why (an older
    # one refuses the field). The claim's config may carry `compact_first` for a runner that sends it.
    # `load_snapshot`: start and completion may carry an instantaneous load reading.
    # `attempt_thread`: a running attempt may name its thread after its start (`attempts/{aid}/thread`), once the
    # harness confirmed a new session (an older one has no such route).
    # `capacity_continue`: a run the model's capacity stopped after it acted may say its thread was kept
    # (`continues`), and a claim may name that thread (`continue_thread`) for the next turn to continue.
    # `run_failure`: a failed run's result may carry its typed failure (`failure`: kind, code, retryable, capacity),
    # which decides over its error's words (an older one refuses it).
    # `run_notes`: a run's result may say what its prompt did with the task's notes lists (`notes`; an older one
    # refuses it).
    # `run_timings`: a run's result may carry where its time went on the computer (`timings`; an older one refuses it).
    # `run_timings_turn`: those timings may say how many model requests the turn made and whether it ran warm
    # (`model_calls`, `warm`; an older one refuses them).
    # `runner_entry`: a heartbeat may say which package started the runner (`entry`; an older one refuses it).
    return {
        **wanted,
        "features": {
            "task_files_multipart": True,
            "runner_commit": True,
            "screen_v1": True,
            "screen_displays_v1": True,
            "limit_resets_at": True,
            "run_failure": True,
            "turn_memory_limit": True,
            "usage_requests": True,
            "usage_request_main": True,
            "usage_cache_writes": True,
            "usage_cache_write_1h": True,
            "run_pushes": True,
            "run_rotation": True,
            "run_session": True,
            "run_notes": True,
            "run_diagnostics": True,
            "load_snapshot": True,
            "attempt_thread": True,
            "runner_drain": True,
            "planned_drain": True,
            "capacity_continue": True,
            "source_continue": True,
            "run_timings": True,
            "run_timings_turn": True,
            "runner_entry": True,
            **({"burst_preparation": True} if burst else {}),
        },
    }


@router.get("/api/v2/runners/assignments")
def assigned(request: Request, deps: Injected, burst: bool = False):
    store = deps.store
    execution: Execution = request.app.state.execution
    with store.read_transaction() as c:
        if burst:
            entry = compute_pool.offer(c, execution, execution.runner(c, request.state.identity), prepare=True)
            return [entry] if entry else []
        return execution.assigned(c, request.state.identity)


@router.get("/api/v2/runners/eligible")
def eligible(request: Request, deps: Injected):
    store = deps.store
    settings = deps.settings
    execution: Execution = request.app.state.execution
    with store.read() as c:
        runner = execution.runner(c, request.state.identity)
        rows = c.execute(
            f"SELECT bc.bot,bc.team,bc.owner_id,{BS.CONFIG} AS config,x.state,"
            "coalesce(a.generation,0) AS generation,a.runner_id "
            f"FROM bot_config bc {BS.JOIN} JOIN bots x ON x.id=bc.bot LEFT JOIN assignments a ON a.bot=bc.bot "
            "WHERE bc.owner_id=? ORDER BY bc.bot",
            (runner["owner_id"],),
        ).fetchall()
        result = []
        company = Providers.load(c, settings)
        from .repositories import Homes

        homes = Homes(c)
        for row in rows:
            value = dict(row)
            from .shared_bots import follow

            value["config"] = Providers.fill(company, follow(c, row["bot"], json.loads(value.pop("config"))))
            value["repository"] = runner_repository(c, settings, row["bot"], homes=homes)
            result.append(value)
        return result


@router.post("/api/v2/runners/adopt")
def adopt(request: Request, deps: Injected, body: M.Adopt):
    mutate = deps.mutate
    execution: Execution = request.app.state.execution
    who = request.state.identity

    def work(c):
        runner = execution.runner(c, who)
        bot = (H.resolve_bot(c, body.bot) or {}).get("id", body.bot)
        row = c.execute("SELECT owner_id FROM bot_config WHERE bot=?", (bot,)).fetchone()
        if not row or row["owner_id"] != runner["owner_id"]:
            raise Problem("forbidden", "This bot is outside your enrolled operator's scope", 403)
        # Enrollment delegates hosting of the operator's assigned team, never human data access.
        operator = Identity("human:" + runner["owner_id"], "human")
        result = execution.assign(
            c, operator, bot, M.Assignment(runner_id=who.runner_id, expected_generation=body.expected_generation)
        )
        H.event(c, who.actor, "runner.adopt", bot)
        return result

    return mutate(request, body, work)


@router.post("/api/v2/computers/{rid}/restart")
def restart_runner(request: Request, deps: Injected, rid: str, body: M.ComputerRestart):
    """Restart a computer's runner on the latest code. The runner pulls main when that is safe and restarts once no
    turn is running; it gives running turns a few minutes. `interrupt` stops them now, and their work goes back in the
    queue (quarantine_stops.restart)."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        runner = c.execute("SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (rid,)).fetchone()
        if not runner or not (
            auth.bot_admin(who) or who.role == "human" and who.actor == "human:" + runner["owner_id"]
        ):
            raise Problem("forbidden", "You cannot restart this runner", 403)
        c.execute("UPDATE runners SET restart_requested_at=? WHERE id=?", (H.now(), rid))
        interrupted = 0
        if body.interrupt:
            live = c.execute(
                "SELECT * FROM attempts WHERE runner_id=? AND state IN ('leased','running') AND lease_until>?",
                (rid, H.now()),
            ).fetchall()
            interrupted = sum(quarantine_stops.restart(c, row, "The computer was restarted") for row in live)
        H.event(c, who.actor, "runner.restart", rid, {"interrupted": interrupted} if body.interrupt else None)
        return {"requested": True, "running": views.runner_busy(c, rid), "interrupted": interrupted}

    return mutate(request, body, work)


@router.post("/api/v2/computers/{rid}/inbox-only")
def inbox_only(request: Request, deps: Injected, rid: str, body: M.InboxOnly):
    """Keep this computer for inbox bots, or stop (backend/inbox_isolation.py)."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        runner = c.execute("SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (rid,)).fetchone()
        if not runner or not (
            auth.bot_admin(who) or who.role == "human" and who.actor == "human:" + runner["owner_id"]
        ):
            raise Problem("forbidden", "You cannot change this computer", 403)
        people = views.roster(c)
        # A guest on a pool computer that comes back here counts as this computer's (compute_pool.homed_on).
        hosted = [b[0] for b in c.execute("SELECT bot FROM assignments WHERE runner_id=?", (rid,)).fetchall()]
        if body.enabled and (
            others := sorted({b for b in [*hosted, *compute_pool.homed_on(c, rid)] if not P.inbox_person(b, people)})
        ):
            raise Problem(
                "inbox_isolation",
                "Move these bots to another computer first: " + ", ".join(others),
                409,
            )
        inbox_isolation.set_inbox_only(c, rid, body.enabled, people)
        H.event(c, who.actor, "runner.inbox_only", rid, {"enabled": body.enabled})
        return {"enabled": body.enabled}

    return mutate(request, body, work)


@router.post("/api/v2/computers/{rid}/logins")
def start_login(request: Request, deps: Injected, rid: str, body: M.LoginStart):
    auth = deps.auth
    mutate = deps.mutate
    return mutate(
        request,
        body,
        lambda c: model_login.start(
            c, request.state.identity, rid, body.runtime, body.profile, auth=auth, switch=body.switch, to=body.to
        ),
    )


# Sign a login out (the computer's own, or a named subscription's); it is read back like a sign-in.
@router.post("/api/v2/computers/{rid}/logouts")
def start_logout(request: Request, deps: Injected, rid: str, body: M.LogoutStart):
    auth = deps.auth
    mutate = deps.mutate
    return mutate(
        request,
        body,
        lambda c: model_login.sign_out(c, request.state.identity, rid, body.runtime, body.profile, auth=auth),
    )


# The bots a sign-out would stop, for the confirmation.
@router.get("/api/v2/computers/{rid}/logouts/bots")
def logout_bots(request: Request, deps: Injected, rid: str, runtime: str, profile: str = ""):
    store = deps.store
    auth = deps.auth
    with store.read() as c:
        return model_login.affected_bots(c, request.state.identity, rid, runtime, profile, store.settings, auth=auth)


# Take a named subscription off a computer (refused, naming them, while bots run on it); read back like a sign-in.
@router.post("/api/v2/computers/{rid}/removals")
def start_removal(request: Request, deps: Injected, rid: str, body: M.RemovalStart):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    return mutate(
        request,
        body,
        lambda c: model_login.remove(
            c, request.state.identity, rid, body.runtime, body.profile, store.settings, auth=auth
        ),
    )


# A signed-out computer login takes the key it is given again. Attaching a shared key (`credential`) is refused:
# keys are given to computers in Settings > Providers now.
@router.post("/api/v2/computers/{rid}/shared-key")
def use_shared_key(request: Request, deps: Injected, rid: str, body: M.SharedKeyUse):
    auth = deps.auth
    mutate = deps.mutate
    if body.credential:
        raise Problem("moved", model_login.MOVED, 410)
    return mutate(
        request,
        body,
        lambda c: model_login.use_shared_key(c, request.state.identity, rid, body.runtime, auth=auth),
    )


# Add, Replace and Clear key, and Switch to API key, from Settings > Computers. No v0.6.0-rc.1 runner or CLI
# calls these; a page drawn before D11-5 calls one once, and is told where keys are changed now. The body (a
# pasted key included) is never read.
def moved(request: Request, rid: str):
    raise Problem("moved", model_login.MOVED, 410)


router.get("/api/v2/computers/{rid}/keys", include_in_schema=False)(moved)
router.post("/api/v2/computers/{rid}/keys", include_in_schema=False)(moved)
router.post("/api/v2/computers/{rid}/keys/clear", include_in_schema=False)(moved)


@router.get("/api/v2/computers/{rid}/logins/{lid}")
def read_login(request: Request, deps: Injected, rid: str, lid: str):
    # A read that also expires: a sign-in nobody finished does not stay open. Polled while a sign-in runs, so the
    # write lock is taken only when something has run out.
    store = deps.store
    auth = deps.auth
    with store.read_plan_upkeep() as c:
        if not model_login.sweep_due(c, rid):
            answer = model_login.read(c, request.state.identity, rid, lid, auth=auth, swept=False)
            if store.plan_exit_current(c):
                return answer
    with store.transaction() as c:
        return model_login.read(c, request.state.identity, rid, lid, auth=auth)


@router.post("/api/v2/computers/{rid}/logins/{lid}/code")
def login_code(request: Request, deps: Injected, rid: str, lid: str, body: M.LoginCode):
    auth = deps.auth
    mutate = deps.mutate
    return mutate(
        request, body, lambda c: model_login.submit_code(c, request.state.identity, rid, lid, body.code, auth=auth)
    )


@router.post("/api/v2/computers/{rid}/logins/{lid}/cancel")
def cancel_login(request: Request, deps: Injected, rid: str, lid: str, body: M.Empty):
    auth = deps.auth
    mutate = deps.mutate
    return mutate(request, body, lambda c: model_login.cancel(c, request.state.identity, rid, lid, auth=auth))


# The runner asks for work here and reports back; nothing listens on the runner.
@router.get("/api/v2/runner-logins")
def runner_logins(request: Request, deps: Injected):
    store = deps.store
    execution: Execution = request.app.state.execution
    who = request.state.identity
    with store.read_plan_upkeep() as c:
        execution.require_runner(who)
        if not model_login.sweep_due(c, who.runner_id):
            answer = model_login.pending(c, who.runner_id, swept=False)
            if store.plan_exit_current(c):
                return {"logins": answer}
    with store.transaction() as c:
        execution.require_runner(who)
        return {"logins": model_login.pending(c, who.runner_id)}


@router.post("/api/v2/runner-logins/{lid}/report")
def report_login(request: Request, deps: Injected, lid: str, body: M.LoginReport):
    store = deps.store
    mutate = deps.mutate
    execution: Execution = request.app.state.execution
    who = request.state.identity
    return mutate(
        request,
        body,
        lambda c: (execution.require_runner(who), model_login.report(c, who.runner_id, lid, body, store.settings))[1],
    )


@router.post("/api/v2/computers/{rid}/harness-actions")
def harness_action(request: Request, deps: Injected, rid: str, body: M.HarnessAction):
    mutate = deps.mutate
    return mutate(
        request, body, lambda c: harness_actions.request(c, request.state.identity, rid, body.harness, body.action)
    )


@router.post("/api/v2/computers/{rid}/harness-choices")
def harness_choice(request: Request, deps: Injected, rid: str, body: M.HarnessChoice):
    mutate = deps.mutate
    settings = deps.settings
    return mutate(
        request,
        body,
        lambda c: harness_actions.choose(c, request.state.identity, rid, body.harness, body.enabled, settings),
    )


@router.get("/api/v2/runner-harness-actions")
def runner_harness_actions(request: Request, deps: Injected):
    store = deps.store
    execution: Execution = request.app.state.execution
    who = request.state.identity
    with store.read() as c:
        execution.require_runner(who)
        if not harness_actions.sweep_due(c):
            return {
                "actions": harness_actions.pending(c, who.runner_id, swept=False),
                "choices": harness_actions.choices(c, who.runner_id),
            }
    with store.transaction() as c:
        execution.require_runner(who)
        return {
            "actions": harness_actions.pending(c, who.runner_id),
            "choices": harness_actions.choices(c, who.runner_id),
        }


@router.post("/api/v2/runner-harness-actions/{aid}/report")
def report_harness_action(request: Request, deps: Injected, aid: str, body: M.HarnessActionReport):
    mutate = deps.mutate
    execution: Execution = request.app.state.execution
    who = request.state.identity
    return mutate(
        request, body, lambda c: (execution.require_runner(who), harness_actions.report(c, who.runner_id, aid, body))[1]
    )


class ComputerRevoke(M.Empty):
    # A lost or compromised computer must still be removable immediately.
    confirm_assigned: bool = False


@router.post("/api/v2/computers/{rid}/revoke")
def revoke(request: Request, deps: Injected, rid: str, body: ComputerRevoke):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    execution: Execution = request.app.state.execution
    from . import computers

    who = request.state.identity

    def work(c):
        runner = c.execute(
            "SELECT r.*,EXISTS(SELECT 1 FROM burst_guests WHERE runner_id=r.id) AS guests "
            "FROM runners_with_state r WHERE id=?",
            (rid,),
        ).fetchone()
        if not runner or not (
            auth.bot_admin(who) or who.role == "human" and who.actor == "human:" + runner["owner_id"]
        ):
            raise Problem("forbidden", "You cannot revoke this runner", 403)
        if not runner["revoked_at"] and not body.confirm_assigned:
            assigned = c.execute(
                "SELECT b.slug FROM assignments a JOIN bots b ON b.id=a.bot "
                "WHERE a.runner_id=? AND b.state='active' ORDER BY b.slug LIMIT 6",
                (rid,),
            ).fetchall()
            if assigned:
                names = ", ".join(row["slug"] for row in assigned[:5])
                if len(assigned) > 5:
                    names += ", and others"
                raise Problem(
                    "computer_has_active_bots",
                    f"{runner['label']} still runs {names}. Move them to another computer before removing it.",
                    409,
                )
        return {"revoked": computers.revoke(c, who.actor, rid, execution=execution if runner["guests"] else None)}

    result = mutate(request, body, work)
    computers.disconnect(store, rid)
    return result
