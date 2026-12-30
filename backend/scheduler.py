"""Deterministic, transactionally deduplicated scheduling independent of local runners."""

import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from itertools import batched
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from croniter import croniter

from . import goals as G
from . import delivery, placement
from . import system_routines as SR
from .batch_work import isolated
from .store import H, encode
from . import sources as SRC

if TYPE_CHECKING:
    from .heartbeat import Context, Outside
    from .drains import Drains
    from .thread_retention import Retention

LOG = logging.getLogger("tico.scheduler")
# Idle ticks skip rewriting `service_health ('scheduler')` until this keepalive elapses (half of heartbeat.ALIVE_MIN = 60s)
# so liveness checks and CloudWatch SchedulerAgeSeconds stay fresh without writing SQLite every 10 seconds when idle.
HEALTH_KEEPALIVE = timedelta(seconds=30)
# A module's own hourly sweep, fn(store, at), run with the hour's deadlines (Support's triage: a held ticket goes to a
# person after an hour, backend/modules/support/registration.py).
HOURLY_SWEEPS = []


def register_hourly_sweep(sweep):
    if sweep not in HOURLY_SWEEPS:
        HOURLY_SWEEPS.append(sweep)


def stamp(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _fixed_hour_cron(expr):
    parts = str(expr or "").strip().split()
    if len(parts) < 5:
        return parts[:1] != ["@hourly"]
    hour = parts[1]
    return "*" not in hour and "/" not in hour


def next_due(expr, at, zone):
    # Preserve the existing Tico's AND semantics for day-of-month and day-of-week.
    it = croniter(expr, at.astimezone(ZoneInfo(zone)), day_or=False)
    nxt = it.get_next(datetime)
    if _fixed_hour_cron(expr):
        # Skip the repeated fall-back wall-clock hour so daily/fixed-hour routines fire once per day.
        while nxt.fold == 1:
            nxt = it.get_next(datetime)
    return nxt


# The controlled system routines' blocks (backend/system_routines.py CONTROLS), shared by the scheduler and Run now: a
# manual run goes through the same code, so the same limits.
def run_invariants(store, auth, at, failures=None):
    # Plain SQL over the hub (backend/invariants.py): no model. Reads take no write lock; a run is recorded only when a
    # check changed, inside the one write transaction that changes it. A quiet sweep writes nothing.
    from . import invariants

    run = SR.Run("invariant_checks")

    def record(c, counts):
        firing = [key for key, n in counts.items() if n]
        SR.keep(c, run.did(f"{len(firing)} failing: {', '.join(firing)}" if firing else "All checks pass"))

    try:
        with SRC.writing_as("check-health"):
            invariants.sweep(store, auth, store.settings, at, record=record)
    except Exception as exc:
        run.error = SR.failure_words(exc)
        if failures is None:
            raise
        failures.append({"invariants": type(exc).__name__})
        SR.write(store, run)


def run_bookkeeper_check(store, auth, at, failures=None):
    # The Finance Owner's Finance work queue, read in plain code (backend/modules/finance/bookkeeper.py). Nothing new is a quiet run: no task
    # and no model call. Something new opens or updates one "Books check" task for the Finance Owner.
    with SR.recording(store, "bookkeeper_check", failures, "bookkeeper") as run:
        from . import area_hooks

        made = area_hooks.finance().books_check(store, auth, stamp(at))
        run.did(made["words"], quiet=not made["items"])


def run_bookkeeper_watch(store, auth, at, failures=None):
    # The Finance Owner's Watch (backend/modules/finance/bookkeeper.py watch): runway, unusual spend, duplicate charges and price increases,
    # read in plain code. Nothing new is a quiet run; something new opens or updates one "Watch" task for the Finance Owner.
    with SR.recording(store, "bookkeeper_watch", failures, "bookkeeper") as run:
        from . import area_hooks

        made = area_hooks.finance().books_watch(store, auth, stamp(at))
        run.did(made["words"], quiet=not made["items"])


def run_bookkeeper_rules_digest(store, auth, at, failures=None):
    # The weekly digest of posting rules made that week (backend/modules/finance/bookkeeper.py rules_digest). No new rule is a quiet run.
    with SR.recording(store, "bookkeeper_rules_digest", failures, "bookkeeper") as run:
        from . import area_hooks

        with store.transaction() as c:
            made = area_hooks.finance().rules_digest(c, auth, stamp(at))
        run.did(made["words"], quiet=not made["items"])


def run_thread_digest(store, auth, at, failures=None):
    # One email an hour to each person with threads to list on digest (backend/thread_digest.py). Nothing unread is a
    # quiet run: no mail and no write. A Heartbeat step: returns its (words, quiet).
    from . import thread_digest

    sent = thread_digest.sweep(store, thread_digest.sender_for(auth))
    return SR.words_of(sent, "digest", "No digests to send"), SR.nothing(sent)


def run_thread_bot_digest(store, auth, at, failures=None):
    # A bot on digest gets one run an hour for what its threads gathered (backend/thread_bot_digest.py). Plain code: a
    # model runs only when a batch has something in it. A Heartbeat step: returns its (words, quiet).
    from . import thread_bot_digest

    woken = thread_bot_digest.sweep(store)
    return SR.words_of(woken, "bot", "No bot digests"), SR.nothing(woken)


def run_skill_usage_rollup(store, auth, at, failures=None):
    # Skill uses folded into daily counts and raw uses past 90 days deleted (backend/skill_usage.py). Plain code;
    # nothing new is a quiet run.
    from . import skill_usage

    with SR.recording(store, "skill_usage_rollup", failures, "skills") as run:
        said = skill_usage.words(skill_usage.run(store, at))
        run.did(said or "Nothing new", quiet=not said)


# The two thread digests are Heartbeat steps (backend/heartbeat.py STEPS), timed from their last start.
QUICK = {
    "bookkeeper_check": run_bookkeeper_check,
}

# The Finance Owner's Watch (daily) and rules digest (weekly): their own cadence, not controlled jobs (CONTROLS has the
# a person switches). The Finance Owner's pause is their off switch.
FIXED = {
    "bookkeeper_watch": (run_bookkeeper_watch, timedelta(days=1)),
    "bookkeeper_rules_digest": (run_bookkeeper_rules_digest, timedelta(days=7)),
    "skill_usage_rollup": (run_skill_usage_rollup, timedelta(hours=1)),
}


def run_now(store, auth, key, actor):
    """Run now (Automations > Routines): one controlled job, once. A plain-code job runs here and its run record is on its
    row when this returns (a failure is recorded, not raised). Returns whether
    background work started."""
    from .store import Problem

    at = datetime.now(timezone.utc)
    from . import heartbeat

    if key in QUICK:
        QUICK[key](store, auth, at, [])
        running = False
    elif key in heartbeat.CONTROLLED:
        heartbeat.run_now(store, auth, key)  # a Heartbeat step's block once, its outcome on its step row
        running = False
    else:
        raise Problem("invalid", "Nothing to run", 422)
    with store.transaction() as c:
        H.event(c, actor, "system_routines.run_now", key, {"running": running})
    return running


# ----------------------------------------------------------------------------- the Heartbeat's steps from the tick
# Each was a recorded block of Scheduler.tick; backend/heartbeat.py STEPS runs them, in this order, before the rest of
# the tick. Moved as they were: each returns its (words, quiet), and a raise is its failure, which the beat records,
# adds to the pass's `failures` and sends to telemetry as the tick's raise was.
def step_stall_marks(ctx):
    # Stall marks and the server's run cap first, in their own short write, every minute: a slow step below must not
    # keep a silent run unmarked, and a run past its limit lapses here, before plain expiry looks at it.
    from . import run_diagnostics

    at, listening_since = stamp(ctx.at), ctx.scheduler.listening_since
    # Read first: most minutes no run is silent and nothing is old enough to clear, so they take no write lock.
    with ctx.store.read() as c:
        if not run_diagnostics.sweep_due(c, at, listening_since=listening_since):
            return "Checked", True
    with ctx.locked("stall_marks") as c:
        run_diagnostics.sweep(c, at, listening_since=listening_since)
    return "Checked", True


def _org_turns_due(c):
    from . import org_turns

    adm = org_turns.admission(c)
    return bool(
        org_turns.needs_observation(c, adm)
        or adm["at_warning"]
        or adm["at_stop"]
        or c.execute("SELECT 1 FROM org_turn_waits LIMIT 1").fetchone()
    )


def _source_outages_due(c, settings=None):
    from . import execution, login_holds, performance, source_outages

    if c.execute(login_holds.OPEN_SQL + " LIMIT 1").fetchone():
        return True
    now_ts = H.parse_ts(H.now()).timestamp()
    runner_ids = [r[0] for r in c.execute("SELECT id FROM runners WHERE revoked_at IS NULL")]
    if runner_ids and any(s["overloaded"] for s in performance.load_statuses(c, runner_ids, now=now_ts).values()):
        return True
    for (raw,) in c.execute(
        "SELECT value FROM registry_metadata WHERE key LIKE ?", (source_outages.PREFIX + "%",)
    ).fetchall():
        if (H._json(raw, {}) or {}).get("active"):
            return True
    # Queued work alone is no outage: only a held-back bot's notices that one wake can carry need the write lock.
    for bot in source_outages.batchable_bots(c):
        if (settings is None or execution.cooling_off(c, settings, bot)) and source_outages._batch_groups(c, bot):
            return True
    return False


def _placement_due(c, execution):
    from .agents import external_harness
    from . import cloud_machines, pool_scheduler

    rows = c.execute(
        "SELECT b.id FROM bots b JOIN bot_config bc ON bc.bot=b.id LEFT JOIN assignments a ON a.bot=b.id "
        "WHERE b.state='active' AND a.bot IS NULL ORDER BY b.slug LIMIT ?",
        (placement.SWEEP_LIMIT,),
    ).fetchall()
    if not rows:
        return False
    offered = cloud_machines.hosted_offered(c, execution.store.settings)
    for row in rows:
        bot = row["id"]
        if external_harness(c, bot):
            continue
        pool = c.execute("SELECT pool_id FROM bot_pools WHERE bot=?", (bot,)).fetchone()
        if not pool and offered:
            return True
        if pool and pool_scheduler.options(c, pool[0], bot):
            return True
        if not pool and placement.candidates(c, bot):
            return True
    return False


def _housekeeping_due(c, execution):
    """Strictly conservative read-first check naming the housekeeping sub-steps with candidate rows."""
    from . import compute_pool, hubdb_quiet_notes, paid_renders

    now = H.now()
    due = set()
    if c.execute(
        "SELECT 1 FROM jobs INDEXED BY jobs_uncertain WHERE state='uncertain' AND attempt_id IS NOT NULL LIMIT 1"
    ).fetchone() or (
        H._has_table(c, "burst_guests")
        and c.execute(
            "SELECT 1 FROM burst_guests WHERE return_pending NOT IN (?,'revoke','expired','settled') LIMIT 1",
            (compute_pool.STICKY,),
        ).fetchone()
    ):
        due.add("auto_reconcile")
    if (
        c.execute(
            "SELECT 1 FROM bots b JOIN bot_control ctl ON ctl.bot=b.id WHERE ctl.draining=1 AND b.state='active' LIMIT 1"
        ).fetchone()
        or c.execute("SELECT 1 FROM registry_metadata WHERE key LIKE 'deployment-drain:%' LIMIT 1").fetchone()
    ):
        due.add("release_deploy_drains")
    if c.execute("SELECT 1 FROM bot_status WHERE state='limited' LIMIT 1").fetchone():
        due.add("release_limits")
    if _source_outages_due(c, execution.store.settings):
        due.add("source_outages_tick")
    if _org_turns_due(c):
        due.add("company_turns_tick")
    if c.execute(
        "SELECT 1 FROM events s WHERE s.action=? AND s.created_at>=? AND s.created_at<=? "
        f"AND {paid_renders._LATER} LIMIT 1",
        (
            paid_renders.SENT,
            H.shift(now, days=-paid_renders.SWEEP_DAYS),
            H.shift(now, minutes=-paid_renders.STALE_MINUTES),
            *paid_renders.ACTIONS,
        ),
    ).fetchone():
        due.add("paid_renders_sweep")
    if (
        c.execute(
            "SELECT 1 FROM jobs INDEXED BY jobs_held_queued WHERE held=1 AND state='queued' "
            "AND (hold_until IS NULL OR hold_until<=?) LIMIT 1",
            (now,),
        ).fetchone()
        or c.execute(
            "SELECT 1 FROM holds INDEXED BY holds_open WHERE kind='limited' AND released_at IS NULL "
            "AND until_at<=? LIMIT 1",
            (now,),
        ).fetchone()
    ):
        due.add("wake_presets_tick")
    if (
        c.execute(
            "SELECT 1 FROM bots b CROSS JOIN jobs j CROSS JOIN messages m "
            "WHERE NOT EXISTS(SELECT 1 FROM assignments a WHERE a.bot=b.id) "
            "AND j.bot_id=b.id AND j.state='queued' AND m.id=j.message_id AND m.kind='notice' LIMIT 1"
        ).fetchone()
        or c.execute(
            "SELECT 1 FROM jobs j JOIN bots b ON b.id=j.bot_id WHERE j.state='queued' AND b.state='archived' LIMIT 1"
        ).fetchone()
        or c.execute(
            "SELECT 1 FROM registry_metadata r "
            "JOIN tasks t ON t.id=substr(r.key,15) "
            "JOIN task_check_models k ON k.task_id=t.id AND k.created_by=t.owner_id "
            "CROSS JOIN jobs j "
            "WHERE r.key>='check-limited:' AND r.key<'check-limited;' "
            f"AND t.status NOT IN ({','.join('?' * len(H.ACTIVE_STATUSES))}) "
            "AND t.owner_id LIKE 'bot:%' AND j.bot_id=substr(t.owner_id,5) AND j.state='queued' LIMIT 1",
            H.ACTIVE_STATUSES,
        ).fetchone()
    ):
        due.add("hold_unrunnable")
    if _placement_due(c, execution):
        due.add("placement_sweep")
    if c.execute(
        "SELECT 1 FROM holds INDEXED BY holds_open WHERE kind='quarantine' AND released_at IS NULL "
        "AND (until_at<=? OR (until_at IS NULL AND ((holdable_type='bot' AND created_by_id=? AND reason LIKE 'escape:%') "
        "OR (holdable_type IN ('task','conversation') AND created_at<=?)))) LIMIT 1",
        (now, H.TICO_ACTOR, H.shift(now, seconds=-H.QUARANTINE_COOLDOWN_S)),
    ).fetchone():
        due.add("lift_cooled_quarantines")
    if c.execute(
        "SELECT 1 FROM holds INDEXED BY holds_open WHERE kind='runaway' AND holdable_type='bot' "
        "AND released_at IS NULL LIMIT 1"
    ).fetchone():
        due.add("release_due")
    if c.execute(
        "SELECT 1 FROM holds INDEXED BY holds_open WHERE kind='cant_start' AND holdable_type='task' "
        "AND released_at IS NULL AND (until_at<=? OR (until_at IS NULL AND created_at<=?)) LIMIT 1",
        (now, H.shift(now, hours=-24)),
    ).fetchone():
        due.add("release_cant_start_due")
    if H.notes_settle_catch_up is not hubdb_quiet_notes.notes_settle_catch_up or (
        H._has_table(c, "attempts")
        and c.execute(
            "SELECT 1 FROM notes n JOIN attempts a ON a.id=n.carried_by "
            "WHERE n.carried_by IS NOT NULL AND n.settled_at IS NULL AND a.state='completed' LIMIT 1"
        ).fetchone()
    ):
        due.add("notes_catch_up")
    return due


def step_turn_fixer(ctx):
    # The turn fixer first: a start it proves dead is freed with a note on its task before plain expiry takes it.
    # Fleet classification for the Health finding runs on a read connection between two short writes, so claim
    # renewals and events are not parked behind every queued bot's refusal check (TK / #1654 residual).
    from . import org_turns, turn_fixer

    # Skip both write transactions on idle ticks when nothing is dead and no incident or admission transition is pending.
    with ctx.store.read() as c:
        has_dead = bool(turn_fixer.dead(c))
        incident = org_turns.saved(c, org_turns.INCIDENT)
        needs_tend = bool(
            has_dead
            or _org_turns_due(c)
            or incident.get("active")
            or (incident.get("id") and incident.get("task_id") and not incident.get("told_resolved"))
        )
    if not needs_tend:
        return turn_fixer.words(0, incident), True
    freed, incident = turn_fixer.run_split(ctx.execution, ctx.settings, ctx.locked, ctx.store.read)
    return turn_fixer.words(freed, incident), not freed


def step_run_housekeeping(ctx):
    # Lease expiry and the per-tick run steps are one job, Run housekeeping.
    store, execution, locked = ctx.store, ctx.execution, ctx.locked
    from . import wake_presets

    def wake_presets_tick(c):
        wake_presets.tick(c, H.now())

    def placement_sweep(c):
        placement.sweep(c, execution)

    def notes_catch_up(c):
        # A completed run's notes are settled where its result is recorded; this settles any that path missed.
        H.notes_settle_catch_up(c, 500)

    def source_outages_tick(c):
        from . import source_outages

        source_outages.sync(c, store.settings)

    def company_turns_tick(c):
        from . import org_turns

        org_turns.observe(c, store.settings, detailed=False)

    def paid_renders_sweep(c):
        # A paid shot a restart left unanswered asks its card's person to reconcile it, with no request needed.
        from . import paid_renders

        paid_renders.sweep(c)

    with store.read() as c:
        from . import start_places

        expired = [
            row[0]
            for row in c.execute(
                "SELECT id FROM attempts WHERE state IN ('leased','running') AND lease_until<=? ORDER BY lease_until,id",
                (H.now(),),
            )
        ]
        expired = list(dict.fromkeys([*expired, *start_places.overdue(c)]))
        # When nothing is expiring, check all sub-steps in this same read snapshot to avoid write-lock churn.
        due = None if expired else _housekeeping_due(c, execution)
    for aid in expired:
        with locked("expire:" + aid) as c:
            execution.expire(c, attempt_ids=[aid])
    if due is None:
        with store.read() as c:
            due = _housekeeping_due(c, execution)
    from . import bot_stops, turn_budgets

    for step in (
        # Interrupted work that needs no eyes is settled here, so what a person is shown
        # is only the runs that used tools before they stopped.
        execution.auto_reconcile,
        execution.release_deploy_drains,
        execution.release_limits,  # a usage limit lifts at its reset, not at the next claim
        source_outages_tick,
        company_turns_tick,
        paid_renders_sweep,
        wake_presets_tick,  # wake presets let go of the notices and sweeps now due
        execution.hold_unrunnable,
        placement_sweep,  # an active bot with no computer gets one
        H.lift_cooled_quarantines,
        turn_budgets.release_due,
        bot_stops.release_cant_start_due,
        notes_catch_up,
    ):
        name = getattr(step, "__name__", "step")
        if name not in due:
            continue
        with locked(name) as c:
            step(c)
    return (SR.count_words(len(expired), "lapsed run ended", "lapsed runs ended") if expired else "Done"), not expired


def step_ship_deployed(ctx):
    # a merged pull request whose push record arrived after the deploy still ships
    from .github import DEPLOY_QUERY, ship_deployed

    commit, repo = ctx.settings.release_commit, ctx.settings.release_repo
    if not commit or not repo:
        return "Nothing to ship", True
    pattern = "https://github.com/" + repo.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/pull/%"
    with ctx.store.read() as c:
        if not c.execute(DEPLOY_QUERY + " LIMIT 1", (pattern,)).fetchone():
            return "Nothing to ship", True
    with ctx.locked("ship_deployed") as c:
        shipped = ship_deployed(c, ctx.settings)
    return SR.words_of(shipped, "pull request shipped", "Nothing to ship", "pull requests shipped"), SR.nothing(shipped)


def step_never_stuck(ctx: "Context") -> tuple[str, bool]:
    # Pipelines v3: one pass over every open task on the engine (backend/never_stuck.py). A task it cannot work out is
    # left as it was and reported; the rest of the pass still happens.
    from . import never_stuck
    from .batch_work import report
    from .heartbeat import Failed

    failed: list[tuple[str, Exception]] = []
    # In a read snapshot first: a pass with nothing to write never takes the write lock (never_stuck.check_read_first).
    done = never_stuck.check_read_first(ctx.store, lambda: ctx.locked("never_stuck"), stamp(ctx.at), failed)
    # service_health (the pass's failures) is readable by everyone (sql.py): it holds error types and counts, never a
    # task's id, which may be a private task's. The server log names the task.
    kinds: dict[str, int] = {}
    for task_id, error in failed:
        kinds[type(error).__name__] = kinds.get(type(error).__name__, 0) + 1
        report("never_stuck", task_id, error)
    ctx.failures.extend({"never_stuck": kind, "tasks": str(count)} for kind, count in kinds.items())
    if failed:
        raise Failed(f"Failed: {SR.count_words(len(failed), 'task')} could not be checked")
    return SR.words_of(done, none="Nothing to do"), SR.nothing(done)


def step_deferred(ctx: "Context") -> tuple[str, bool]:
    # Deferred items whose deadline came: one run per session carries them (backend/delivery.py). A snooze's end is the
    # never-stuck check's (backend/never_stuck.py).
    at_stamp = stamp(ctx.at)
    with ctx.store.read() as c:
        has_work = bool(
            c.execute(
                "SELECT 1 FROM deferrals WHERE settled_at IS NULL AND fired_job IS NOT NULL AND "
                "NOT EXISTS(SELECT 1 FROM jobs j WHERE j.id=deferrals.fired_job "
                "AND j.state IN ('queued','leased','running','input')) LIMIT 1"
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM deferrals d JOIN bots b ON b.id=d.bot WHERE d.settled_at IS NULL "
                "AND d.fired_job IS NULL AND d.due_at IS NOT NULL AND d.due_at<=? AND b.state='active' LIMIT 1",
                (at_stamp,),
            ).fetchone()
        )
    if not has_work:
        return "Nothing due", True
    with ctx.locked("deferred") as c:
        carried = delivery.due(c, at_stamp, ctx.failures)
    return SR.words_of(carried, "deferred run started", "Nothing due", "deferred runs started"), SR.nothing(carried)


def step_queue_check(ctx):
    # The fleet scan is a read: it runs outside the write lock, in one snapshot, so the bots' shared reads (runners,
    # providers, holds) are read once and other writers are not held while it runs.
    from . import queue_refusals

    with ctx.store.read_transaction() as c:
        observations = queue_refusals.pending(c, ctx.settings, stamp(ctx.at), ctx.failures)
    # Each observation is its own short write: the writer gate is not reentrant, so one inside "deferred" would wait out its timeout.
    # Only a new, changed or cleared hold counts; the minutely refresh of the same one is a quiet run.
    changed = 0
    for change in observations:
        with ctx.locked("queue_refusals:" + change[0]) as c:
            with isolated(c, "queue_refusals", change[0], ctx.failures):
                changed += bool(queue_refusals.apply(c, change))
    return SR.words_of(changed, "bot's queue noted", "Nothing new", "bots' queues noted"), SR.nothing(changed)


def _updates_due(c, at, build):
    from . import updates

    now = H.now()
    if c.execute(
        "SELECT 1 FROM suggestions s JOIN jobs j ON j.message_id=s.message_id AND j.bot_id=s.owner_bot_id "
        "WHERE j.state='completed' AND s.status='sent' AND s.outcome IS NULL LIMIT 1"
    ).fetchone():
        return True
    if c.execute(
        "SELECT 1 FROM suggestions WHERE status='sent' AND outcome IS NULL AND cooldown_until<=? LIMIT 1", (now,)
    ).fetchone():
        return True
    if c.execute(
        "SELECT 1 FROM update_queue WHERE bot LIKE 'human:%' AND state IN ('queued','sent') LIMIT 1"
    ).fetchone():
        return True
    local = updates.local_now(at)
    day = local.date().isoformat()
    if build and local.hour >= updates.START_HOUR:
        due = updates.due_bots(c)
        if due:
            open_ = {r[0] for r in c.execute("SELECT DISTINCT bot FROM update_queue WHERE state IN ('queued','sent')")}
            if any(bot not in open_ for bot in due):
                return True
    # SQLite needs the IN term from update_queue_open even when the equality implies it.
    if c.execute("SELECT 1 FROM update_queue WHERE state IN ('queued','sent') AND state='sent' LIMIT 1").fetchone():
        return True
    if c.execute(
        "SELECT 1 FROM update_queue WHERE state IN ('queued','sent') AND state='queued' AND (day<=? OR redo=1) LIMIT 1",
        (day,),
    ).fetchone():
        return True
    return False


def step_updates(ctx):
    # Updates (backend/updates.py): queue the bots whose update has gone stale and ask one at a time. Its own short
    # transaction, so a failure here never holds back the routines above. Each bot's cadence is its own clock, so the
    # pump queues them on every tick while Maintenance runs with its Update step on; paused, it only settles.
    from . import maintenance, updates

    with ctx.store.read() as c:
        step = maintenance.steps_of(c).get("update")
        build = not maintenance.run_settings(c)["paused"] and bool(step and step["enabled"])
        if not _updates_due(c, ctx.at, build):
            return "Nobody due", True
    with ctx.store.transaction() as c:
        step = maintenance.steps_of(c).get("update")
        build = not maintenance.run_settings(c)["paused"] and bool(step and step["enabled"])
        sent = updates.dispatch(c, ctx.at, build=build)
    return ("1 asked" if sent else "Nobody due"), not sent


def step_thread_digest(ctx):
    return run_thread_digest(ctx.store, ctx.auth, ctx.at)


def step_thread_bot_digest(ctx):
    return run_thread_bot_digest(ctx.store, ctx.auth, ctx.at)


def step_thread_loop_guard(ctx):
    # Bot wakes the loop guard held: they go by themselves as their root's rolling hour reopens. Plain SQL, no model.
    from . import threads

    resumed = threads.reopen_due(ctx.store)
    return (
        SR.count_words(resumed, "paused reply", "paused replies") + " let go" if resumed else "Nothing paused"
    ), not resumed


def step_ci_sweep(ctx: "Context") -> tuple[str, bool]:
    # The repository's workflow runs since the last sweep: recorded, priced and posted to Finance (backend/ci_runs.py).
    from . import ci_runs
    from .store import H

    settings = ctx.settings
    return ci_runs.sweep(ctx.store, ctx.github_app, settings.release_repo, settings.ci_rate_per_job_minute, H.now())


def step_go_live_expiry(ctx):
    # A go-live waiting for a computer that never reports still ends, with its notice (backend/go_live.py).
    from . import go_live

    with ctx.store.read() as c:
        if not any(not record.get("failed") and go_live.expired(record, ctx.at) for _, _, record in go_live.rows(c)):
            return "Nothing to end", True
    with ctx.locked("go_live_expiry") as c:
        ended = go_live.expire(c, ctx.at)
    return SR.words_of(ended, "go-live ended", "Nothing to end", "go-lives ended"), SR.nothing(ended)


def step_drop_unreadable(ctx: "Context") -> tuple[str, bool]:
    # Every minute: queued jobs whose message their bot may no longer read, which no claim would ever take, are dropped.
    # The privacy scan is a read and does not need the writer lock; each drop is its own short write.
    from . import execution, task_privacy

    with ctx.store.read_transaction() as c:
        queued = c.execute(
            "SELECT j.id AS job_id,j.bot_id,m.* FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.state='queued'"
        ).fetchall()
        job_ids = []
        for part in batched(queued, execution.PRIME_QUEUED):
            # prime_queued strips job_id and caches the rest as a stored message. bot_id belongs to the job too.
            messages = [dict(row) for row in part]
            for message in messages:
                del message["bot_id"]
            task_privacy.prime_queued(c, messages)
            job_ids.extend(
                row["job_id"]
                for row in part
                if not task_privacy.message_readable(c, "bot:" + row["bot_id"], row, current=True)
            )
    for job_id in job_ids:
        with ctx.locked("drop_unreadable:" + job_id) as c:
            ctx.execution.drop_unreadable(c, job_ids=[job_id])
    return SR.words_of(
        len(job_ids), "unreadable job dropped", "Nothing to drop", "unreadable jobs dropped"
    ), not job_ids


# Initial offsets (seconds after boot) for non-urgent cadence guards so a server restart does not fire all 12
# checks at T=0s. Each tuple is (attribute, interval, offset_seconds); the guard is seeded to `at - interval + offset`.
STARTUP_STAGGER = (
    ("hosted_checked", timedelta(minutes=1), 60),
    ("cloud_checked", timedelta(minutes=1), 75),
    ("tools_checked", timedelta(minutes=5), 90),
    ("invariants_checked", timedelta(minutes=15), 110),
    ("swept", timedelta(hours=1), 130),
    ("never_stuck_read", timedelta(hours=1), 155),
    ("goals_checked", timedelta(hours=1), 180),
    ("renewals_swept", timedelta(hours=1), 205),
    ("access_swept", timedelta(hours=1), 230),
    ("gateway_checked", timedelta(hours=1), 255),
    ("billing_checked", timedelta(hours=1), 280),
    ("planner_checked", timedelta(hours=1), 300),
)


class Scheduler:
    def __init__(self, store, execution, github_app=None, *, stagger=None):
        self.store, self.execution = store, execution
        self.github_app = github_app
        self.listening_since = H.now()  # when this server began listening; a computer is not silent before it
        self.swept = None
        self.planner_checked = None
        self.never_stuck_read = None
        self.goals_checked = None
        self.gateway_checked = None
        self.tools_checked = None
        self.access_swept = None
        self.renewals_swept = None
        self.billing_checked = None
        self.cloud_checked = None
        self.hosted_checked = None
        self.invariants_checked = None
        self._stagger = stagger
        self._staggered = False
        self._planner_started = False
        if stagger is True:
            self.stagger_from(H.parse_ts(self.listening_since))
        self.marks = {}  # a controlled job's last start in this process, if its record could not be written
        self.step_marks = {}  # a Heartbeat step's last start in this process (backend/heartbeat.py `_due`)
        # The server's drain workers (backend/drains.py) while it runs them: the automation queue, its email sends and
        # the Workspace key check run on them, beside this pass; without them the tick drains the queue itself.
        self.drains: "Drains | None" = None
        # The outside polls' worker (backend/heartbeat.py `Outside`) while the server runs it: the steps that call
        # GitHub run on it, beside the beat; without it the beat runs them in its own order.
        self.outside: "Outside | None" = None
        # The app's thread retention worker (backend/thread_retention.py `Retention`, a loop of its own) while the
        # server runs it: its failures go on this pass's health row.
        self.retention: "Retention | None" = None
        self._last_health_at: datetime | None = None
        self._last_health_had_error: bool = False

    def due(self, key, at, cfgs, last):
        """Whether a controlled job (backend/system_routines.py CONTROLS) runs now: on, and due on its saved preset since
        its last start. Marked first, so a failing job retries on its preset, not every tick. A job whose preset waits
        for its own times (SR.WAITS_FOR_ANCHOR) and has never run waits for its next one after this process first sees it
        on, so a deploy does not run it at once."""
        cfg = cfgs[key]
        mark = max([t for t in (self.marks.get(key), last.get(key)) if t], default=None)
        if mark is None and cfg["on"] and cfg.get("preset") in SR.WAITS_FOR_ANCHOR:
            mark = self.marks.setdefault(key, at)
        if not cfg["on"] or not SR.due(cfg, at, mark):
            return False
        self.marks[key] = at
        return True

    def tick(self, at=None, ctx=None):
        """The rest of the 10-second pass, after the Heartbeat's beat (backend/heartbeat.py), in the beat's `ctx`: its
        failures and write-lock holds go on this pass's service_health row. Called on its own, it beats first."""
        from . import heartbeat

        if ctx is None:
            ctx = heartbeat.Context(self, at)
            heartbeat.beat(ctx)
        # tick_ms is this tick's own time; the beat records its own (heartbeat_beats.total_ms).
        started = time.monotonic()
        try:
            return self._pass(ctx)
        except Exception as exc:
            ctx.failures.append({"scheduler": type(exc).__name__})
            raise
        finally:
            if self.drains is not None:
                # Each worker is asked for its pass (one more after a pass still running, never two at once), even
                # when a step of this pass raised: the workers have no timer of their own.
                self.drains.wake()
            # Written once the whole pass has run, so every job's failure in it is on the row.
            self._record_health(ctx, started)

    def _record_health(self, ctx, started):
        failures, holds = ctx.failures, ctx.holds
        if (
            self._last_health_at is not None
            and not failures
            and not self._last_health_had_error
            and not holds
            and abs(ctx.at - self._last_health_at) < HEALTH_KEEPALIVE
        ):
            return
        longest = max(holds, default=(0, 0, None))
        with self.store.transaction() as c:
            c.execute(
                "INSERT INTO service_health VALUES('scheduler',?,?,?) ON CONFLICT(service) DO UPDATE SET "
                "last_succeeded_at=excluded.last_succeeded_at,last_error=excluded.last_error,detail=excluded.detail",
                (
                    stamp(ctx.at),
                    "schedule errors" if failures else None,
                    # How long the pass took, the longest any one of its locked steps held the write lock and which
                    # step that was, and the longest it waited for the lock behind other writers.
                    encode(
                        {
                            "failures": failures,
                            "tick_ms": round((time.monotonic() - started) * 1000),
                            "hold_ms": round(longest[0] * 1000),
                            "hold_step": longest[2],
                            "wait_ms": round(max((h[1] for h in holds), default=0) * 1000),
                            "transactions": len(holds),
                        }
                    ),
                ),
            )
        self._last_health_at = ctx.at
        self._last_health_had_error = bool(failures)

    def stagger_from(self, at):
        """Seed unset non-urgent cadence guards so they fire 60-300 s after `at` instead of all at T=0s."""
        for attr, interval, offset_s in STARTUP_STAGGER:
            if getattr(self, attr) is None:
                setattr(self, attr, at - interval + timedelta(seconds=offset_s))
        self._staggered = True

    def _pass(self, ctx):
        at = ctx.at
        if not self._staggered:
            self._staggered = True
            # In a served process (backend/app.py), drains/outside are attached before the first tick; stagger the
            # non-urgent guards automatically while leaving direct one-off `Scheduler().tick()` calls immediate.
            if self._stagger is None and (self.drains is not None or self.outside is not None):
                self.stagger_from(at)
        fired, failures, locked = [], ctx.failures, ctx.locked
        # A running turn's step the bot status throttle held back is sent now (backend/thread_bot_status.py).
        from . import thread_bot_status

        with self.store.read() as c:
            trailing = thread_bot_status.trailing_roots(c)
        if trailing:
            with locked("thread_bot_status") as c:
                with isolated(c, "thread_bot_status", "trailing", failures):
                    thread_bot_status.send_trailing(c, trailing)
        try:
            # The controlled jobs' saved settings; if they cannot be read, only those jobs wait for the next tick.
            with self.store.read() as c:
                cfgs = SR.config(c)
                last = SR.last_started(c, list(SR.QUICK_KEYS))
        except Exception as exc:
            cfgs = None
            failures.append({"system_routines": type(exc).__name__})
        # Maintenance (backend/maintenance.py): the run starts when its schedule says it is due; its steps run on a thread.
        from . import maintenance

        maintenance.tick(self.store, self.execution.auth, at, failures)
        try:
            from . import automations

            # Schedules, batch times, answered turns, the leases' upkeep; the queue too, unless a worker drains it.
            automations.tick(self.store, at, drain=self.drains is None)
        except Exception as exc:
            failures.append({"automations": type(exc).__name__})
        if self.drains is not None:
            # The drains' failures since the last pass go on this pass's health row, as when they ran in it.
            failures.extend(self.drains.take_failures())
        if self.outside is not None:
            # Likewise the outside polls' failures (backend/heartbeat.py `Outside`).
            failures.extend(self.outside.take_failures())
        if self.retention is not None:
            # Likewise thread retention's, which ran in this pass as a fixed-cadence job before.
            failures.extend(self.retention.take_failures())
        with SR.recording(self.store, "screening", failures) as run:
            from . import screening

            screening.tick(self.store)  # outside text a restart left waiting for its check
            run.did("Done", quiet=True)
        try:
            from . import webhook_delivery

            webhook_delivery.ensure()  # a delivery worker that died comes back on the next tick
        except Exception as exc:
            failures.append({"webhook_delivery": type(exc).__name__})
        try:
            from . import outbound_actions

            outbound_actions.ensure()  # the outbound gate's worker, if it died
        except Exception as exc:  # noqa: BLE001 - one step's fault goes on this pass's health row
            failures.append({"outbound_actions": type(exc).__name__})
        try:
            from . import issue_sync

            issue_sync.ensure()  # two-way issue sync's engine, if it died
        except Exception as exc:  # noqa: BLE001 - one step's fault goes on this pass's health row
            failures.append({"issue_sync": type(exc).__name__})
        if self.swept is None or at - self.swept >= timedelta(hours=1):
            # Deadline work that cannot wait for Clean up (backend/maintenance_steps/clean_up.py holds the pruning). Marked
            # first, so a failing sweep retries hourly, not every tick.
            self.swept = at
            with SR.recording(self.store, "hourly_deadlines", failures, "deadlines") as run:
                with self.store.transaction() as c:
                    from . import webhooks

                    off = webhooks.auto_disable(
                        c, stamp(at)
                    )  # an endpoint that failed every attempt for five days is off
                try:
                    from . import computers

                    computers.sweep(self.store, stamp(at))  # replaced self-hosted computers retire only when unused
                except Exception as exc:
                    LOG.exception("Computer retirement failed")
                    failures.append({"computer_retirement": type(exc).__name__})
                for sweep in HOURLY_SWEEPS:
                    sweep(self.store, stamp(at))  # a module's own: a support ticket waits in triage at most an hour
                from . import bot_stops, org_rule_check

                with self.store.transaction() as c:
                    org_rule_check.expire_unreviewed(c, H.now())  # a held write nobody decided is kept, unsent
                    bot_stops.close_ended_items(c)  # a held run that ended another way leaves no ask behind
                from . import screening

                screening.sweep(self.store, stamp(at))  # a screened item waits at most an hour
                run.did(SR.words_of(off, "webhook turned off", "Done", "webhooks turned off"), quiet=not off)
        if self.planner_checked is None or at - self.planner_checked >= timedelta(hours=1):
            # The planner's statistics (backend/planner_stats.py): hourly the stale tables, and every table once a week,
            # never on the first pass after a start, when the page cache is cold and a release's writes are catching up.
            start, self._planner_started, self.planner_checked = not self._planner_started, True, at
            try:
                from . import planner_stats

                planner_stats.refresh(self.store, start=start)
            except sqlite3.Error as exc:
                failures.append({"planner_stats": type(exc).__name__})
        if self.never_stuck_read is None or at - self.never_stuck_read >= timedelta(hours=1):
            # The never-stuck check's rules over every open task, and where the ladder has them, for Health (S15).
            # The check itself runs every minute (step_never_stuck); this reading is the hourly proof that it holds.
            self.never_stuck_read = at
            with SR.recording(self.store, "never_stuck_reading", failures) as run:
                from . import health

                reading = health.record_never_stuck(self.store)
                run.did(
                    "All rules hold"
                    if not reading["broken"]
                    else SR.count_words(reading["broken"], "rule break", "rule breaks"),
                    quiet=not reading["broken"],
                )
        if self.goals_checked is None or at - self.goals_checked >= timedelta(hours=1):
            # Data goes stale as time passes, so every goal's automatic colour is worked out again once an
            # hour, whether or not a reading arrived (a person's colour is only ever suggested over).
            self.goals_checked = at
            with SR.recording(self.store, "goal_colours", failures, "goals") as run:
                with self.store.read() as c:
                    goal_ids = G.outdated(c)
                for goal_id in goal_ids:
                    with locked("goal_colour:" + goal_id) as c:
                        G.refresh(c, [goal_id])
                run.did("Done")
        # The controlled jobs, each on its saved preset (Automations > Routines): goal asks and Books check.
        for key, run in QUICK.items():
            if cfgs and self.due(key, at, cfgs, last):
                run(self.store, self.execution.auth, at, failures)
        # The Finance Owner's fixed-cadence jobs (FIXED): due one interval after their last start, as controlled jobs are.
        if cfgs is not None:
            for key, (run, every) in FIXED.items():
                mark = max([t for t in (self.marks.get(key), last.get(key)) if t], default=None)
                if mark is None or at - mark >= every:
                    self.marks[key] = at
                    run(self.store, self.execution.auth, at, failures)
        # Proposed skills and updates waiting for their screen (backend/skill_screening.py): on their own thread, since a
        # screen's model call can take 90 seconds. The pass records its own run.
        try:
            from . import skill_screening

            skill_screening.kick(self.store)
        except Exception as exc:
            failures.append({"skill_screening": type(exc).__name__})
        # Production invariants every 15 minutes (backend/invariants.py): plain SQL, no model.
        if self.invariants_checked is None or at - self.invariants_checked >= timedelta(minutes=15):
            self.invariants_checked = at
            run_invariants(self.store, self.execution.auth, at, failures)
        if self.tools_checked is None or at - self.tools_checked >= timedelta(minutes=5):
            # API tools on the proxy with a check path, each every 30 minutes (backend/api_tools.py): a real call with
            # each key, on its own thread, so a slow vendor never holds a tick.
            self.tools_checked = at
            with SR.recording(self.store, "tool_checks", failures, "tools"):
                from . import api_tools

                api_tools.check_soon(self.store, self.store.settings)
        if self.renewals_swept is None or at - self.renewals_swept >= timedelta(hours=1):
            # API tools whose key ends within api_tools.EXPIRING_DAYS get their Renew task, checked or not
            # (backend/reconnect_tasks.py `sweep`): plain SQL, no vendor call.
            self.renewals_swept = at
            with SR.recording(self.store, "tool_renewals", failures, "tools") as run:
                from . import reconnect_tasks

                synced = reconnect_tasks.sweep(self.store)
                run.did(
                    f"Looked at {synced} tools with a key ending soon" if synced else "No keys ending soon",
                    quiet=not synced,
                )
        if self.access_swept is None or at - self.access_swept >= timedelta(hours=1):
            # Access requests whose access exists by a path no write announced, and old free-text access tasks
            # (backend/access_requests.py).
            self.access_swept = at
            with SR.recording(self.store, "access_requests", failures, "access_requests") as run:
                from . import access_requests

                run.did(access_requests.sweep(self.store))
        if self.gateway_checked is None or at - self.gateway_checked >= timedelta(hours=1):
            # Every hour, while a gateway key or an invite is set: the Tico AI Gateway's word on it (revoked, 80% of the month's cap,
            # the cap reached), for Settings and Health. On its own thread: a tick never waits on the Gateway.
            self.gateway_checked = at
            with SR.recording(self.store, "gateway_check", failures, "gateway") as run:
                from . import gateway_connection
                from .credentials import Vault

                with self.store.read() as c:
                    # An install command's invite, or the identity a first sign-up gave the install, also makes it
                    # due: the install enrolls for its own key, at start and hourly until it has one, and rotates it
                    # when the Gateway says.
                    due = gateway_connection.connected(c, self.store.settings) or gateway_connection.maintained(
                        c, self.store.settings
                    )
                if due:
                    gateway_connection.check_soon(self.store, Vault(self.store), self.store.settings)
                    # And whether this company uses Tico file hosting, with this server's total for HQ's estimate
                    # (backend/tico_storage.py).
                    from . import tico_storage

                    tico_storage.sync_later(self.store, report=True)
                run.did("Checked" if due else "No Agent Tools key set")
        from . import cloud_access

        if cloud_access.due(self.store, at, self.cloud_checked):
            # A Tico Cloud company's access (open, frozen or locked) from HQ: every minute while it is a cloud company,
            # hourly otherwise (backend/cloud_access.py). On its own thread; nothing at all without a gateway key.
            self.cloud_checked = at
            from . import gateway_connection
            from .credentials import Vault

            with self.store.read() as c:
                linked = gateway_connection.connected(c, self.store.settings)
            if linked:
                with SR.recording(self.store, "cloud_access", failures) as run:
                    cloud_access.sync_later(self.store, Vault(self.store), self.store.settings)
                    run.did("Asked HQ", quiet=True)
        # Tico file hosting's keys last an hour: HQ is asked again every 5 minutes while the company has it, and
        # before they end (backend/tico_storage.py `_plan`). On its own thread; nothing at all without it.
        from . import tico_storage

        # The outcome lands on its thread, after this run is written: the run says only that HQ was asked, in the access
        # check's words, so the two fold into one row.
        if tico_storage.sync_later(self.store, due_only=True):
            SR.write(self.store, SR.Run("cloud_access").did("Asked HQ", quiet=True))
        if self.billing_checked is None or at - self.billing_checked >= timedelta(hours=1):
            # Every hour, while this server holds HQ's read-only staff key (the Tico team's own install only): HQ's
            # nightly billing check for the owner's Health page (backend/billing_check.py). On its own thread.
            self.billing_checked = at
            with SR.recording(self.store, "billing_check", failures) as run:
                from . import billing_check

                held = billing_check.env_key(self.store.settings)
                if held:
                    billing_check.read_later(self.store, self.store.settings)
                run.did("Checked" if held else "Not used on this server")
            # And once a day, while this self-run server is linked to its Tico company (backend/company_server.py):
            # its version, for app.tico.dev and admin. On its own thread; no model turn.
            with SR.recording(self.store, "company_heartbeat", failures) as run:
                from . import company_server

                due = company_server.heartbeat_due(self.store)
                if due:
                    company_server.heartbeat_later(self.store)
                run.did("Sent" if due else "Nothing to send", quiet=not due)
        if self.hosted_checked is None or at - self.hosted_checked >= timedelta(minutes=1):
            # Every minute on a hosted server: the release Tico support scheduled for it, read from HQ every 15
            # minutes, started once no bot turn runs (backend/hosted_updates.py). On its own thread; nothing at all on
            # a self-run server, and nothing until support sets one.
            self.hosted_checked = at
            from . import hosted_updates

            if hosted_updates.on(self.store.settings):
                with SR.recording(self.store, "hosted_update", failures) as run:
                    due = hosted_updates.due(self.store)
                    if due:
                        hosted_updates.tick_later(self.store)
                    run.did("Checked" if due else "Nothing scheduled", quiet=not due)
        # The daily release hour (backend/release_hour.py): a routine on the Release Owner, once per slot. A read
        # on every pass; the write lock only when a slot is due and has not fired.
        with SR.recording(self.store, "release_hour", failures) as run:
            from . import release_hour

            with self.store.read() as c:
                due = release_hour.unfired(c, at)
            answer = None
            if due is not None:
                with self.store.transaction() as c:
                    answer = release_hour.tick(c, at)
            said = release_hour.words(answer)
            run.did(said or "Nothing due", quiet=not said)
        return {"fired": fired, "failures": failures}
