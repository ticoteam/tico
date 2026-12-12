"""The Maintenance run (docs/maintenance.md): the work the team's background jobs used to do on their own timers, now one
run that goes through its steps in a fixed order and logs each one.

When it runs: on its schedule (every hour by default, every 2, 3, 6 or 12 hours, or once a day), with day boundaries at
05:00 company time (updates.ZONE). Run now starts one at once. A run is claimed in one write transaction: while a run is
live, nothing else starts, and a schedule bucket that already has a run in it is not run again. A run whose heartbeat is
30 minutes old is abandoned: it is marked failed with its pending steps, and its occurrence key is renamed so its bucket
can run again.

A step is a module in backend/maintenance_steps/ exposing run(c, ctx) -> dict. The contract (frozen for the builders):
- c is a pooled connection with no transaction open. Read with it. Each write goes in its own store.transaction(), since
  what a step calls (the sweeps, Improve's task) opens its own.
- ctx: run_id, window_start, window_end, settings (the step's row as a dict), now, cap (the month's spend cap in USD),
  store and auth. The last two are added for steps that open their own transactions. Times are H.now() strings.
- It returns {status: ran|skipped|failed|pending, reason, checked, found, woke, cost_usd, details}. `ran` moves the step's
  cursor to window_end in the same transaction as its log row. `pending` leaves the cursor; complete_pending writes the
  later result against the same row.
- A step that raises is logged as failed (a Problem's detail, else the exception's name), and the run goes on.
- A step that returns after its run was abandoned has its result dropped; its cost still counts on the run.
A step-only Run now does not hold its schedule bucket: the bucket's full run still starts.
"""

import asyncio
import json
import logging
import threading
import weakref
from contextlib import contextmanager, nullcontext
from datetime import datetime, time, timedelta, timezone

from fastapi import Request

from . import api_routing, suggestions, updates
from . import models as M
from .maintenance_steps import check_health, clean_up, improve, suggest, update
from .store import H, Problem, StoreClosed
from .updates import START_HOUR, ZONE
from . import sources as SRC
from .api_contract import api_v2
from .api_answers.health import Maintenance, MaintenanceRunStarted, MaintenanceRuns
from .deps import Injected

LOG = logging.getLogger("tico.maintenance")
REGISTRY_KEY = "maintenance"  # registry_metadata: the run's schedule, pause and monthly cap
STEP_SOURCES = {"check_health": "check-health"}  # what a step's own lines are written as
# Stuck tasks are the never-stuck check's, on the Heartbeat (backend/never_stuck.py): no Maintenance step. A stored
# find_stuck row from migration 0090 is left alone: only the steps named here run or show.
ORDER = ("clean_up", "check_health", "suggest", "update", "improve")
NAMES = {
    "clean_up": "Clean up",
    "check_health": "Check health",
    "suggest": "Suggest",
    "update": "Update",
    "improve": "Improve",
}
EVERY_RUN = ("clean_up", "check_health")  # "How often" is every run, and fixed
LIVE = {
    "clean_up": clean_up.run,
    "check_health": check_health.run,
    "suggest": suggest.run,
    "update": update.run,
    "improve": improve.run,
}
SCHEDULES = {"hourly": 1, "2h": 2, "3h": 3, "6h": 6, "12h": 12, "daily": 0}
MAX_BOTS_STEPS: tuple[str, ...] = ()  # the steps that take "Most bots per run": none since auto dreams retired
STATUSES = ("ran", "skipped", "failed", "pending")
ABANDONED_MINUTES = 30  # a live run with no heartbeat this long is abandoned
HEARTBEAT_SECONDS = 60
WINDOW_BACK = timedelta(days=1)  # a step that has never moved its cursor looks back this far
DETAILS_MAX = 20000


def _stamp(at):
    """A datetime as an H.now() string: the format every timestamp column keeps."""
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _dump(value):
    text = json.dumps(value, default=str, sort_keys=True)
    return text if len(text) <= DETAILS_MAX else json.dumps({"truncated": True})


def _loads(text):
    try:
        value = json.loads(text) if text else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _stored(c):
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (REGISTRY_KEY,)).fetchone()
    return _loads(row[0]) if row else {}


def run_settings(c):
    """The run's own settings: the schedule (hourly by default), whether it is paused, and the monthly cap saved here
    (None when none is saved, so the environment's TICO_DECISIONS_MONTHLY_USD holds)."""
    stored = _stored(c)
    cap = stored.get("monthly_cap_usd")
    return {
        "schedule": stored.get("schedule") if stored.get("schedule") in SCHEDULES else "hourly",
        "paused": stored.get("paused") is True,
        "monthly_cap_usd": float(cap) if isinstance(cap, (int, float)) and not isinstance(cap, bool) else None,
    }


def steps_of(c):
    return {row["key"]: dict(row) for row in c.execute("SELECT * FROM maintenance_steps")}


def day_start(at):
    """The most recent 05:00 company time at or before `at`: where a day's "once a day" work starts."""
    local = at.astimezone(ZONE)
    start = local.replace(hour=START_HOUR, minute=0, second=0, microsecond=0)
    return start if local >= start else start - timedelta(days=1)


# How early a week or custom step still counts as due: a run starts a few seconds into its bucket.
DUE_SLACK = timedelta(minutes=5)


def due(row, at):
    """Whether a step is due at `at` by its "How often". The clock counts from its last attempt, not its last success:
    a step that failed does not retry every run. A week or custom cadence is due DUE_SLACK early: a step's clock is its
    run's start, which lands a few seconds into a bucket, so an exact comparison misses the bucket it was meant for by
    seconds and slips a whole bucket (a 6-hour step ran 7 hours apart)."""
    if row["frequency"] == "run" or not row["last_started_at"]:
        return True
    last = H.parse_ts(row["last_started_at"])
    if row["frequency"] == "day":
        return last < day_start(at)
    if row["frequency"] == "week":
        return at - last >= timedelta(days=7) - DUE_SLACK
    every = row["custom_every"] or 1
    gap = timedelta(hours=every) if row["custom_unit"] == "hours" else timedelta(days=every)
    return at - last >= gap - DUE_SLACK


def bucket(schedule, at):
    """The company-time start of the schedule bucket `at` falls in: company midnight plus whole N-hour steps, or 05:00
    for a daily run."""
    local = at.astimezone(ZONE)
    if schedule == "daily":
        return datetime.combine((local - timedelta(hours=START_HOUR)).date(), time(START_HOUR), ZONE)
    every = SCHEDULES[schedule]
    return datetime.combine(local.date(), time(local.hour // every * every), ZONE)


def next_bucket(schedule, at):
    start = bucket(schedule, at)
    return start + (timedelta(days=1) if schedule == "daily" else timedelta(hours=SCHEDULES[schedule]))


def live_run(c, now):
    """The live run: not finished, and its heartbeat fresh. A stale one is for recover() to end."""
    cutoff = H.shift(now, minutes=-ABANDONED_MINUTES)
    return c.execute(
        "SELECT id, started_at FROM maintenance_runs WHERE finished_at IS NULL AND heartbeat_at>=? "
        "ORDER BY started_at DESC LIMIT 1",
        (cutoff,),
    ).fetchone()


def recover(c, now):
    """Abandoned runs: live with no heartbeat for ABANDONED_AFTER. Marked failed with their pending steps, and the key
    renamed so the occurrence it claimed can run again."""
    cutoff = H.shift(now, minutes=-ABANDONED_MINUTES)
    for (run_id,) in c.execute(
        "SELECT id FROM maintenance_runs WHERE finished_at IS NULL AND heartbeat_at<?", (cutoff,)
    ).fetchall():
        _abandon(c, run_id, now)


def _abandon(c, run_id, now):
    """Ends an unfinished run no worker will finish, with its pending steps, and renames its key so the occurrence it
    claimed can run again."""
    c.execute(
        "UPDATE maintenance_run_steps SET status='failed', reason='abandoned', finished_at=? "
        "WHERE maintenance_run_id=? AND status='pending'",
        (now, run_id),
    )
    c.execute(
        "UPDATE maintenance_runs SET finished_at=?, ok=0, result='abandoned', "
        "occurrence_key=occurrence_key||':abandoned:'||id WHERE id=?",
        (now, run_id),
    )


def _insert(c, key, trigger, step, now):
    run_id = H.new_id()
    c.execute(
        "INSERT INTO maintenance_runs(id,occurrence_key,trigger,step,started_at,heartbeat_at,result) "
        "VALUES(?,?,?,?,?,?,'')",
        (run_id, key, trigger, step, now, now),
    )
    return run_id


def _stale(c, now):
    """A run whose heartbeat has gone quiet but which nothing has ended yet. recover() ends it, before any guard reads."""
    return c.execute(
        "SELECT 1 FROM maintenance_runs WHERE finished_at IS NULL AND heartbeat_at<? LIMIT 1",
        (H.shift(now, minutes=-ABANDONED_MINUTES),),
    ).fetchone()


def _held(c, now, start):
    """Whether a schedule run may not start in this bucket: a run is live, or a run already claimed the bucket. A step-only
    Run now claims nothing, so it does not hold the bucket for the schedule. A stale run is for recover() to release."""
    return (
        live_run(c, now)
        or c.execute(
            "SELECT 1 FROM maintenance_runs WHERE started_at>=? AND result<>'abandoned' AND step IS NULL "
            "AND (finished_at IS NOT NULL OR heartbeat_at>=?) LIMIT 1",
            (start, H.shift(now, minutes=-ABANDONED_MINUTES)),
        ).fetchone()
    )


def next_due(c, at):
    """When Maintenance needs the server up: a live run, or the first unclaimed bucket with Update due.
    Other steps catch up after a wake. Paused runs schedule no wake. Stale runs do not hold a bucket. Reads only."""
    cfg, now = run_settings(c), _stamp(at)
    if live_run(c, now):
        return at
    if cfg["paused"]:
        return None
    steps = [row for key, row in steps_of(c).items() if key == "update" and row["enabled"]]
    if not steps:
        return None
    when = next_bucket(cfg["schedule"], at) if _held(c, now, _stamp(bucket(cfg["schedule"], at))) else at
    for _ in range(24 * 8):  # at most eight days of hourly buckets: a cadence never due wakes no one
        if any(due(row, when) for row in steps):
            return when
        when = next_bucket(cfg["schedule"], when)
    return None


def tick(store, auth, at, failures=None):
    """From the scheduler's tick: start a run when the schedule says one is due. One per bucket, none while paused, none
    beside a live run. Returns the run id it started, else None. Errors go to `failures`; a tick never raises."""
    now = H.now()
    try:
        _complete_updates(store)
        with store.read() as c:
            cfg = run_settings(c)
            # Most ticks stop here, without a write transaction. A stale run is not a stop: recover() ends it first.
            if not _stale(c, now) and (cfg["paused"] or _held(c, now, _stamp(bucket(cfg["schedule"], at)))):
                return None
        with store.transaction() as c:
            recover(c, now)
            cfg = run_settings(c)
            start = _stamp(bucket(cfg["schedule"], at))
            if cfg["paused"] or _held(c, now, start):
                return None
            run_id = _insert(c, "schedule:" + start, "schedule", None, now)
            _claimed_in(store, run_id)
    except Exception as exc:
        LOG.exception("maintenance tick failed")
        if failures is not None:
            failures.append({"maintenance": type(exc).__name__})
        return None
    _start(store, auth, run_id, None, wait=False)
    return run_id


def _receipt(c, actor, key):
    """The run this actor's Idempotency-Key was given (the run its first request started or joined), or None."""
    row = c.execute(
        "SELECT maintenance_run_id FROM maintenance_requests WHERE actor=? AND request_key=?", (actor, key)
    ).fetchone()
    return row[0] if row else None


def run_now(store, auth, actor, step=None, wait=False, key=None, runs=None):
    """Run now (POST /api/v2/maintenance/run, `tico maintenance run`): one run, claimed like a scheduled one. A plain run keeps
    the due rules. `step` runs only that step, due or not (a switched off step stays off). A run already live is returned
    as it is, so Run now and the schedule give one run. With an Idempotency-Key (`key`), the request leaves a receipt, and
    a repeat of the key returns the run that first request started or joined, even once that run has finished or been
    recovered, and starts nothing. Returns (run, started).
    The run belongs to the lifespan that accepted the request (#6574): `runs`, that lifespan's owner, which the route takes
    from the request's lifespan state (LIFESPAN_STATE, copied into each request as it arrives), else the owner now. Its
    claim, its launch and its read back are fenced to the run of the store that lifespan opened, and it claims nothing
    once that lifespan's way out has begun: a request that resumes late reaches neither the store a later start reopened
    nor that start's owner, and answers 503. A receipt it already wrote keeps the run it claimed."""
    if step is not None and step not in ORDER:
        raise Problem("invalid", f"No such Maintenance step: {step}", 422)
    if runs is None:
        runs = _owner(store)
    before = getattr(_ACCEPTED, "runs", _ASK)
    _ACCEPTED.runs = runs
    try:
        with store.fenced(runs.epoch if isinstance(runs, Runs) else None):
            return _run_now(store, auth, actor, step, wait, key, runs)
    except StoreClosed:
        raise _stopping_problem() from None
    finally:
        _ACCEPTED.runs = before


def _stopping_problem():
    return Problem("unavailable", "The server is stopping; run Maintenance again once it is back", 503, True)


def _run_now(store, auth, actor, step, wait, key, runs):
    now = H.now()
    with store.transaction() as c:
        if isinstance(runs, Runs) and runs.stopping.is_set():
            raise _stopping_problem()  # the lifespan that accepted it is on its way out: nothing is claimed
        recover(c, now)
        run_id = _receipt(c, actor, key) if key else None
        started = False
        if run_id is None:
            live = live_run(c, now)
            if live:
                run_id = live["id"]
            else:
                run_id = _insert(c, "run_now:" + H.new_id(), "run_now", step, now)
                H.event(c, actor, "maintenance.run_now", run_id, {"step": step})
                _claimed_in(store, run_id)
                started = True
            if key:
                c.execute(
                    "INSERT INTO maintenance_requests(actor,request_key,maintenance_run_id,created_at) VALUES(?,?,?,?)",
                    (actor, key, run_id, now),
                )
    if started:
        _start(store, auth, run_id, step, wait)
    return get_run(store, run_id), started


class Runs:
    """The Maintenance runs of one run of the server's lifespan (backend/app.py `_lifespan`): each run the schedule or
    Run now starts while the server runs is a thread this owns. The way out stops it (`stop`: no run starts after, and
    a live run starts no further step) and its worker (`drained`) waits for every run's thread before the store closes.
    A thread still running past the way out's deadline is fenced to the run of the store it started in (Store.fenced):
    it opens no connection once the store has closed, so it never reaches a store a later start reopened (#6521)."""

    def __init__(self, epoch):
        self.epoch = (
            epoch  # the run of the store this lifespan opened (Store.fence): every run it admits is fenced to it
        )
        self.lock = threading.Lock()
        self.live = set()  # one Event per running thread, set as it ends
        self.stopping = threading.Event()  # read by each run's thread before its next step
        self.way_out = asyncio.Event()  # what `drained` waits for, on the event loop

    def launch(self, store, work, *args):
        """Runs `work(*args)` on a thread this owns, fenced to the run of the store this lifespan opened (never the one
        current when the thread starts: a close and a restart can come between). False, and nothing runs, once the way
        out has stopped it."""
        with self.lock:
            if self.stopping.is_set():
                return False
            ended = threading.Event()
            self.live.add(ended)

        def run():
            try:
                with store.fenced(self.epoch):
                    work(*args)
            finally:
                with self.lock:
                    self.live.discard(ended)
                ended.set()

        try:
            threading.Thread(target=run, name="maintenance-run", daemon=True).start()
        except BaseException:
            with self.lock:
                self.live.discard(ended)
            raise
        return True

    def stop(self):
        """The way out's stop, on the event loop: no run starts after it, and a live one starts no further step."""
        self.stopping.set()
        self.way_out.set()

    def running(self):
        with self.lock:
            return list(self.live)

    async def drained(self):
        """The lifespan's worker: once stopped, it ends when every run this started has ended. The way out's deadline
        cancels it; a run left behind then is fenced (above)."""
        from . import lifespan_workers

        await self.way_out.wait()
        while pending := self.running():
            await lifespan_workers.wait_events(pending, lifespan_workers.SHUTDOWN_SECONDS)


# The running lifespans' owners, per store, newest last (a test can run one app's lifespan inside another).
_OWNERS = weakref.WeakKeyDictionary()
_OWNERS_LOCK = threading.Lock()


def own(store):
    """A run of the lifespan takes ownership of the store's Maintenance runs until `release`, from the run of the store
    open now (call it after the start's store.initialize)."""
    runs = Runs(store.fence())
    _end_unlaunched(store, runs.epoch)
    with _OWNERS_LOCK:
        _OWNERS.setdefault(store, []).append(runs)
    return runs


# The runs claimed in this process under a lifespan's fence, per store: run id -> the run of the store it was claimed in.
_CLAIMS = weakref.WeakKeyDictionary()


def _claimed_in(store, run_id):
    """Notes a claim, in its transaction, made on a thread fenced to a run of the store (a scheduler pass,
    backend/app.py). Every worker such a claim can have is fenced to that run too (Runs.launch, `_owner`), so once a
    later start has reopened the store, nothing can finish it. A claim made unfenced (a script, a test) may have a live
    thread of its own: it is not noted, and only heartbeat recovery ends it. `_finish` forgets a run it ended."""
    fence = store.thread_fence() if hasattr(store, "thread_fence") else None
    if fence is not None:
        with _OWNERS_LOCK:
            _CLAIMS.setdefault(store, {})[run_id] = fence
        # Checked under the claim's write lock, after it is noted: a claim whose run of the store closed while it was
        # in flight (its connection checked out before the close) is rolled back, and one that passes is in the notes
        # before the next start reads them, so that start's write (which waits for this commit) ends it.
        if fence != store.fence():
            raise StoreClosed("this claim's run of the store has closed")


def _end_unlaunched(store, epoch):
    """At a start, before it serves: ends each unfinished run that never admitted a step, which an earlier start in this
    process claimed under its fence (`_claimed_in`). Its launch may never have happened (the way out had begun, or the
    store closed between the claim and the launch), and its worker, if it had one, can no longer write. Left alone, it
    would look live until heartbeat recovery ended it (ABANDONED_MINUTES), holding back the schedule and joining a new
    Run now meanwhile. A note is dropped only once the write that ends its run has committed."""
    with _OWNERS_LOCK:
        claims = _CLAIMS.get(store) or {}
        ended = [run_id for run_id, fence in claims.items() if fence < epoch]
    if not ended:
        return
    now = H.now()
    try:
        with store.transaction() as c:
            marks = ",".join("?" * len(ended))
            for (run_id,) in c.execute(
                # Only a run that never admitted a step. One that did is left to recovery, its slot held meanwhile: a
                # pending step's queue still completes it (Update), and a step that ran may have sent work out (Suggest)
                # that a replacement in the same bucket would send again.
                f"SELECT id FROM maintenance_runs r WHERE finished_at IS NULL AND id IN ({marks}) AND NOT EXISTS "
                "(SELECT 1 FROM maintenance_run_steps s WHERE s.maintenance_run_id=r.id)",
                ended,
            ).fetchall():
                LOG.warning("maintenance run %s was left unfinished by an earlier start; ending it", run_id)
                _abandon(c, run_id, now)
    except Exception:
        # Kept in the notes: the next start tries again, and recovery ends them meanwhile.
        LOG.exception("could not end the Maintenance runs an earlier start left; the next start tries again")
        return
    with _OWNERS_LOCK:
        for run_id in ended:
            claims.pop(run_id, None)


def release(store, runs):
    """After the way out has drained `runs`: a run started after that (outside any lifespan, as a test does) runs on a
    thread of its own again."""
    with _OWNERS_LOCK:
        owners = _OWNERS.get(store, [])
        if runs in owners:
            owners.remove(runs)


_GONE = object()  # the lifespan a fenced caller belongs to has released its runs: nothing launches
_ASK = object()  # no Run now on this thread: `_owner` reads the fence
LIFESPAN_STATE = "maintenance_runs"  # the lifespan state key of its owner (backend/app.py), read by the Run now route
_ACCEPTED = threading.local()  # `runs`: the owner of the lifespan that accepted the calling thread's Run now (run_now)


def _owner(store):
    """The owner a launch from this thread goes to. A thread fenced to a run of the store (the scheduler's passes,
    backend/app.py) launches only into the lifespan that opened that run, or nowhere once it has gone, never into a
    later start's or onto a thread of its own. An unfenced caller gets the newest lifespan's, else None: outside any
    lifespan (a test, a script) a run has a thread of its own. Run now's request thread launches into the owner it was
    accepted by, taken before its claim (or onto a thread of its own when it was accepted outside any lifespan)."""
    accepted = getattr(_ACCEPTED, "runs", _ASK)
    if accepted is not _ASK:
        return accepted
    fence = store.thread_fence() if hasattr(store, "thread_fence") else None
    with _OWNERS_LOCK:
        owners = _OWNERS.get(store) or []
        if fence is None:
            return owners[-1] if owners else None
        return next((runs for runs in owners if runs.epoch == fence), _GONE)


def _start(store, auth, run_id, only, wait):
    if wait:
        _execute(store, auth, run_id, only)
        return
    runs = _owner(store)
    if runs is None:
        # Outside the lifespan (a test, a script): no way out to drain it.
        threading.Thread(target=_execute, args=(store, auth, run_id, only), name="maintenance-run", daemon=True).start()
        return
    # The launch reads `_execute` when its thread runs it, as the thread above does.
    if runs is _GONE or not runs.launch(
        store, lambda: _execute(store, auth, run_id, only, stopping=runs.stopping.is_set)
    ):
        # Once its run of the store has closed, this write is refused (StoreClosed) and logged: recovery ends the run.
        _finish(store, run_id, {}, STOPPING)


STOPPING = "ServerStopping"  # a run the way out stopped: "Stopped: ServerStopping"


class _Stopped(Exception):
    pass


def _execute(store, auth, run_id, only=None, stopping=None):
    tally, error = {}, None
    try:
        _steps(store, auth, run_id, only, tally, stopping)
    except _Stopped:
        LOG.warning("maintenance run %s stopped with the server; its remaining steps do not start", run_id)
        error = STOPPING
    except Exception as exc:
        LOG.exception("maintenance run %s stopped", run_id)
        error = type(exc).__name__
    if error is None and stopping is not None and stopping():
        error = STOPPING  # the server began stopping during its last step: a run live at the stop ends "Stopped"
    _finish(store, run_id, tally, error)


def _steps(store, auth, run_id, only, tally, stopping=None):
    from .judge import budget_cap

    now = H.now()
    at = H.parse_ts(now)
    with store.read() as c:
        steps = steps_of(c)
        cap = budget_cap(c, store.settings)
    names = [key for key in ORDER if only in (None, key)]
    plan = {}
    for key in names:
        row = steps[key]
        if not row["enabled"]:
            plan[key] = ("off", "switched off")
        elif only is None and not due(row, at):  # a step-only Run now runs that step whether or not it is due
            plan[key] = ("skipped", "not due")
        elif key == "update" and at.astimezone(ZONE).hour < START_HOUR:
            # An early skip must not start Update's cadence before the day's queue can be built.
            plan[key] = ("skipped", f"before {START_HOUR:02d}:00 Pacific: today's cycle has not started")
        else:
            plan[key] = ("run", None)
    # Each step reads from its own cursor.
    windows = {
        key: steps[key]["cursor_at"] or H.shift(now, days=-WINDOW_BACK.days) for key in names if plan[key][0] == "run"
    }
    for key in names:
        status, reason = plan[key]
        # One stop check per step: a step that runs has it in its start write (`_run_step`), after the claim read.
        if status != "run" and stopping is not None and stopping():
            raise _Stopped
        if not _claimed(store, run_id):
            LOG.warning("maintenance run %s was recovered; its remaining steps do not start", run_id)
            return
        if status != "run":
            _log(store, run_id, key, status, reason, now, tally)
            continue
        _run_step(store, auth, run_id, key, steps[key], windows[key], now, cap, tally, stopping)


def _log(store, run_id, key, status, reason, now, tally):
    """One step's log row for a step that did not run this time (off, skipped), written finished."""
    with store.transaction() as c:
        c.execute(
            "INSERT INTO maintenance_run_steps(id,maintenance_run_id,step,status,reason,started_at,finished_at,details) "
            "VALUES(?,?,?,?,?,?,?,'{}')",
            (H.new_id(), run_id, key, status, reason, now, now),
        )
        c.execute("UPDATE maintenance_runs SET heartbeat_at=? WHERE id=?", (H.now(), run_id))
    tally[status] = tally.get(status, 0) + 1


def _claimed(store, run_id):
    """Whether the run is still this worker's. recover() ends a run whose heartbeat went quiet, and an ended run starts no
    more steps: its old worker must not run beside the run that replaced it."""
    with store.read() as c:
        return (
            c.execute("SELECT 1 FROM maintenance_runs WHERE id=? AND finished_at IS NULL", (run_id,)).fetchone()
            is not None
        )


def _still_pending(c, row_id):
    """Whether a step's row is still pending in a run that is still live. A step that returns after recover() has ended
    its run finds neither, and its late result must not write over the abandoned row or move the cursor."""
    return (
        c.execute(
            "SELECT 1 FROM maintenance_run_steps s JOIN maintenance_runs r ON r.id=s.maintenance_run_id "
            "WHERE s.id=? AND s.status='pending' AND s.finished_at IS NULL AND r.finished_at IS NULL",
            (row_id,),
        ).fetchone()
        is not None
    )


@contextmanager
def heartbeat(store, run_id, row_id):
    """Keep a claimed step alive while its model calls run outside a write transaction."""
    stopped = threading.Event()
    # Its run's fence (Runs.launch) holds on this thread too: a beat never reaches a store a later start reopened.
    fence = store.thread_fence() if hasattr(store, "thread_fence") else None

    def beat():
        while not stopped.wait(HEARTBEAT_SECONDS):
            with store.fenced(fence) if fence is not None else nullcontext(), store.transaction() as c:
                if not _still_pending(c, row_id):
                    return
                c.execute("UPDATE maintenance_runs SET heartbeat_at=? WHERE id=?", (H.now(), run_id))

    worker = threading.Thread(target=beat, name="maintenance-heartbeat", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stopped.set()
        worker.join()


def _move_cursor(c, key, window_end, ran_at):
    """A step's cursor moves forward only: a late `ran` for an older window does not move it back."""
    c.execute(
        "UPDATE maintenance_steps SET cursor_at=CASE WHEN cursor_at IS NULL OR cursor_at<? THEN ? ELSE cursor_at END, "
        "last_ran_at=? WHERE key=?",
        (window_end, window_end, ran_at, key),
    )


def _run_step(store, auth, run_id, key, row, window_start, now, cap, tally, stopping=None):
    row_id = H.new_id()
    window = {"window_start": window_start, "window_end": now}
    with store.transaction() as c:
        # Admission (#6574): this check, made with the write lock held, after every wait before it (the claim read, the
        # lock). The way out's stop sets the same Event (Runs.stop), so it either came first and no step starts, or came
        # after: the step was admitted, writes its row and runs, and the way out's drain waits for it.
        if stopping is not None and stopping():
            raise _Stopped
        c.execute(
            "INSERT INTO maintenance_run_steps(id,maintenance_run_id,step,status,reason,started_at,window_end,details) "
            "VALUES(?,?,?,'pending','',?,?,?)",
            (row_id, run_id, key, now, now, _dump(window)),
        )
        c.execute("UPDATE maintenance_steps SET last_started_at=? WHERE key=?", (now, key))
        c.execute("UPDATE maintenance_runs SET heartbeat_at=? WHERE id=?", (H.now(), run_id))
    ctx = {
        "run_id": run_id,
        "step_id": row_id,
        "window_start": window_start,
        "window_end": now,
        "settings": row,
        "now": now,
        "cap": cap,
        "store": store,
        "auth": auth,
    }
    try:
        with SRC.writing_as(STEP_SOURCES.get(key, "maintenance")), store.read() as c:
            result = _normal(LIVE[key](c, ctx))
    except Exception as exc:
        LOG.exception("maintenance step %s failed", key)
        result = _failed(exc)
    with store.transaction() as c:
        if not _still_pending(c, row_id):
            # recover() ended this run while the step ran. The result is dropped; its cost still counts on the run.
            LOG.warning("maintenance step %s returned after run %s was abandoned; its result is dropped", key, run_id)
            c.execute("UPDATE maintenance_runs SET cost_usd=cost_usd+? WHERE id=?", (result["cost_usd"], run_id))
            return
        _finish_row(c, row_id, result)
        if result["status"] == "skipped" and result["details"].get("limited"):
            # A limited skip defers the attempt, leaving the step due on a later run.
            c.execute(
                "UPDATE maintenance_steps SET last_started_at=? WHERE key=? AND last_started_at=?",
                (row["last_started_at"], key, now),
            )
        if result["status"] == "ran":
            _move_cursor(c, key, now, H.now())
        c.execute(
            "UPDATE maintenance_runs SET cost_usd=cost_usd+?, heartbeat_at=? WHERE id=?",
            (result["cost_usd"], H.now(), run_id),
        )
    tally[result["status"]] = tally.get(result["status"], 0) + 1


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _normal(result):
    """A step's result, checked. A step that returns nothing, or a status it does not have, is a failure, not a skip."""
    if not isinstance(result, dict):
        return _result("failed", "returned no result")
    if result.get("status") not in STATUSES:
        return _result("failed", f"returned status {result.get('status')!r}")
    cost = result.get("cost_usd")
    return {
        "status": result["status"],
        "reason": str(result.get("reason") or "")[:300],
        "checked": _count(result.get("checked")),
        "found": _count(result.get("found")),
        "woke": _count(result.get("woke")),
        "cost_usd": float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0 else 0.0,
        "details": result["details"] if isinstance(result.get("details"), dict) else {},
    }


def _result(status, reason):
    return {"status": status, "reason": reason, "checked": 0, "found": 0, "woke": 0, "cost_usd": 0.0, "details": {}}


def _failed(exc):
    detail = getattr(exc, "detail", None) if isinstance(exc, Problem) else None
    return _result("failed", str(detail or type(exc).__name__)[:300])


def _finish_row(c, row_id, result):
    prior = c.execute("SELECT details FROM maintenance_run_steps WHERE id=?", (row_id,)).fetchone()
    details = {**_loads(prior[0] if prior else None), **result["details"]}
    finished = None if result["status"] == "pending" else H.now()
    c.execute(
        "UPDATE maintenance_run_steps SET status=?, reason=?, checked=?, found=?, woke=?, cost_usd=?, "
        "finished_at=?, details=? WHERE id=?",
        (
            result["status"],
            result["reason"],
            result["checked"],
            result["found"],
            result["woke"],
            result["cost_usd"],
            finished,
            _dump(details),
            row_id,
        ),
    )


def complete_pending(store, row_id, result):
    """A pending step's later completion (the contract's `pending`), written against its own run-step row. A `ran` moves
    the step's cursor forward to the window end that row kept. The run takes this result's cost, and is not ok once a
    step has failed. Returns False when the row is not pending."""
    result = _normal(result)
    with store.transaction() as c:
        row = c.execute(
            "SELECT maintenance_run_id, step, window_end FROM maintenance_run_steps WHERE id=? AND status='pending'",
            (row_id,),
        ).fetchone()
        if row is None:
            return False
        _finish_row(c, row_id, result)
        if result["status"] == "ran" and row["window_end"]:
            _move_cursor(c, row["step"], row["window_end"], H.now())
        c.execute(
            "UPDATE maintenance_runs SET cost_usd=cost_usd+?, ok=CASE WHEN ?='failed' THEN 0 ELSE ok END WHERE id=?",
            (result["cost_usd"], result["status"], row["maintenance_run_id"]),
        )
    return True


def _complete_updates(store):
    """The queue keeps pumping after the run ends. Complete its pending Update row once that day's cycle drains,
    even while Maintenance is paused or the step is not due. An idle pass takes no write lock."""
    ready = []
    with store.read() as c:
        for row in c.execute(
            "SELECT id, checked, found, woke, details FROM maintenance_run_steps "
            "WHERE step='update' AND status='pending'"
        ).fetchall():
            details = _loads(row["details"])
            day = details.get("day")
            if day and updates.cycle_done(c, day):
                ready.append(
                    (
                        row["id"],
                        {
                            **dict(row),
                            "status": "ran",
                            "reason": f"Update cycle for {day} complete",
                            "cost_usd": 0.0,
                            "details": {**details, "open": 0},
                        },
                    )
                )
    for row_id, result in ready:
        complete_pending(store, row_id, result)


def _finish(store, run_id, tally, error):
    now = H.now()
    text = f"Stopped: {error}" if error else (", ".join(f"{n} {k}" for k, n in sorted(tally.items())) or "Nothing ran")
    try:
        _complete_updates(store)
        with store.transaction() as c:
            # ok reads the stored rows, not the tally: a pending step that failed later may already have been recorded.
            failed = c.execute(
                "SELECT 1 FROM maintenance_run_steps WHERE maintenance_run_id=? AND status='failed' LIMIT 1", (run_id,)
            ).fetchone()
            ok = error is None and failed is None
            c.execute(
                "UPDATE maintenance_runs SET finished_at=?, ok=?, result=?, heartbeat_at=? "
                "WHERE id=? AND finished_at IS NULL",
                (now, int(bool(ok)), text[:300], now, run_id),
            )
    except Exception:
        LOG.exception("could not finish maintenance run %s; recovery will end it", run_id)
        return
    with _OWNERS_LOCK:
        (_CLAIMS.get(store) or {}).pop(run_id, None)


def save_settings(c, actor, schedule=None, paused=None, monthly_cap_usd=None):
    """The run's schedule, pause and Decide's monthly cap (org rule checks spend from it too); only what is sent
    changes."""
    if schedule is not None and schedule not in SCHEDULES:
        raise Problem("invalid", "Run every hour, every 2, 3, 6 or 12 hours, or once a day", 422)
    before, stored = run_settings(c), _stored(c)
    if schedule is not None:
        stored["schedule"] = schedule
    if paused is not None:
        stored["paused"] = bool(paused)
    if monthly_cap_usd is not None:
        stored["monthly_cap_usd"] = round(float(monthly_cap_usd), 2)
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (REGISTRY_KEY, json.dumps(stored, sort_keys=True)),
    )
    after = run_settings(c)
    if after != before:
        H.event(c, actor, "maintenance.updated", "", {"before": before, "after": after})


STEP_FIELDS = ("enabled", "frequency", "custom_every", "custom_unit", "max_bots")


def save_step(c, actor, change):
    """One step's switch, "How often", custom interval and "Most bots per run"; only what is sent changes."""
    key = change["key"]
    row = c.execute("SELECT * FROM maintenance_steps WHERE key=?", (key,)).fetchone() if key in ORDER else None
    if row is None:
        raise Problem("not_found", "No such Maintenance step", 404)
    before = dict(row)
    after = {field: before[field] for field in STEP_FIELDS}
    for field in STEP_FIELDS:
        if change.get(field) is not None:
            after[field] = change[field]
    after["enabled"] = bool(after["enabled"])
    if key in EVERY_RUN and after["frequency"] != "run":
        raise Problem("invalid", f"{NAMES[key]} runs every run", 422)
    if after["frequency"] == "custom":
        if after["custom_every"] is None or after["custom_unit"] not in ("hours", "days"):
            raise Problem("invalid", "A custom schedule needs a number and hours or days", 422)
    else:
        after["custom_every"] = after["custom_unit"] = None
    if change.get("max_bots") is not None and key not in MAX_BOTS_STEPS:
        raise Problem("invalid", f"{NAMES[key]} takes no number of bots", 422)
    c.execute(
        "UPDATE maintenance_steps SET enabled=?, frequency=?, custom_every=?, custom_unit=?, max_bots=?, "
        "updated_at=?, updated_by_id=? WHERE key=?",
        (
            int(after["enabled"]),
            after["frequency"],
            after["custom_every"],
            after["custom_unit"],
            after["max_bots"],
            H.now(),
            str(actor),
            key,
        ),
    )
    changed = {field: after[field] for field in STEP_FIELDS if after[field] != before[field]}
    if changed:
        H.event(c, actor, "maintenance.step_updated", key, {"changed": changed})


def get_run(store, run_id):
    with store.read() as c:
        row = c.execute("SELECT * FROM maintenance_runs WHERE id=?", (run_id,)).fetchone()
        return _run_view(c, row) if row else None


def _run_view(c, row, details=True):
    """A run with its step rows. A list leaves each step's details out (they can be long); one run keeps them."""
    view = dict(row)
    view["steps"] = []
    columns = "step,status,reason,checked,found,woke,cost_usd,started_at,finished_at" + (",details" if details else "")
    for step in c.execute(
        f"SELECT {columns} FROM maintenance_run_steps WHERE maintenance_run_id=? ORDER BY started_at, rowid",
        (row["id"],),
    ).fetchall():
        item = dict(step)
        if details:
            item["details"] = _loads(item["details"])
        view["steps"].append(item)
    return view


def runs(c, limit=25, before=None):
    """One page of runs, newest first, each with its step rows. `next` is the cursor for the page after, or None."""
    limit = max(1, min(int(limit), 100))
    if before:
        rows = c.execute(
            "SELECT * FROM maintenance_runs WHERE started_at<? ORDER BY started_at DESC LIMIT ?", (before, limit)
        ).fetchall()
    else:
        rows = c.execute("SELECT * FROM maintenance_runs ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
    out = [_run_view(c, row, details=False) for row in rows]
    return {"runs": out, "next": out[-1]["started_at"] if len(out) == limit else None}


def listing(c, settings, auth, who):
    """What GET /api/v2/maintenance returns: the run's settings, every step, the last and the live run, and the next run."""
    from .judge import budget_cap

    cfg, steps, now = run_settings(c), steps_of(c), H.parse_ts(H.now())
    rows = []
    for key in ORDER:
        step = steps[key]
        rows.append(
            {
                "key": key,
                "name": NAMES[key],
                "enabled": bool(step["enabled"]),
                "frequency": step["frequency"],
                "custom_every": step["custom_every"],
                "custom_unit": step["custom_unit"],
                "max_bots": step["max_bots"],
                "fixed": key in EVERY_RUN,
                "last_started_at": step["last_started_at"],
                "last_ran_at": step["last_ran_at"],
                "cursor_at": step["cursor_at"],
            }
        )
        if key == "suggest":
            rows[-1]["consent"] = suggestions.privacy(c, settings)["share_stats_for_suggestions"]
    last = c.execute("SELECT id FROM maintenance_runs ORDER BY started_at DESC LIMIT 1").fetchone()
    live = live_run(c, H.now())
    return {
        "settings": {
            **cfg,
            "monthly_cap_usd_in_effect": budget_cap(c, settings),
        },
        "steps": rows,
        "last_run": _run_view(c, c.execute("SELECT * FROM maintenance_runs WHERE id=?", (last[0],)).fetchone())
        if last
        else None,
        "live_run_id": live["id"] if live else None,
        "next_run_at": None if cfg["paused"] else _stamp(next_bucket(cfg["schedule"], now)),
        "can_change": can_change(auth, who),
    }


def can_change(auth, who):
    if getattr(who, "support", None) == "app":
        return False  # Tico support reads as an admin, but its app tier writes none of these
    try:
        may_change(auth, who)
        return True
    except Problem:
        return False


def may_change(auth, who):
    """An owner or an admin changes the schedule, the steps and Run now. Raises a 403 for anyone else."""
    auth.domain(who)
    if getattr(who, "support", None) == "app" or not auth.bot_admin(who):
        raise Problem("forbidden", "Only an owner or an admin changes Maintenance", 403)


router = api_routing.router()


@router.get(
    "/api/v2/maintenance",
    **api_v2(
        "Health",
        "getMaintenance",
        "The Maintenance run: its schedule, pause and monthly judge cap, each step with its switch, how often it runs and its cursor, the last run, the live run, the next run, and whether the viewer may change it",
        Maintenance,
    ),
)
def maintenance(request: Request, deps: Injected):
    """The Maintenance run: its schedule, pause and monthly cap, each step with its switch, "How often" and cursor,
    the last run, the live run, the next run, and `can_change` for this viewer. Any signed-in person reads it."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        return listing(c, store.settings, auth, who)


@router.patch(
    "/api/v2/maintenance",
    **api_v2(
        "Health",
        "saveMaintenance",
        "The owner or an admin: change the schedule, the pause or the monthly cap, and each step's switch, how often it runs or its number of bots. Only what is sent changes",
        Maintenance,
    ),
)
def maintenance_save(request: Request, body: M.MaintenanceUpdate, deps: Injected):
    """Change the run's schedule, pause or monthly cap, and each step's switch, "How often" or number of bots. Only
    what is sent changes. An owner or an admin."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    may_change(auth, who)

    def work(c):
        save_settings(c, who.actor, body.schedule, body.paused, body.monthly_cap_usd)
        for change in body.steps or []:
            save_step(c, who.actor, change.model_dump())

    mutate(request, body, work)
    with store.read() as c:
        return listing(c, store.settings, auth, who)


@router.get(
    "/api/v2/maintenance/runs",
    **api_v2(
        "Health",
        "listMaintenanceRuns",
        "Maintenance runs, newest first, a page at a time, each with its step rows. Pass `next` back as `before`",
        MaintenanceRuns,
    ),
)
def maintenance_runs(request: Request, deps: Injected, limit: int = 25, before: str | None = None):
    """Maintenance runs, newest first, a page at a time, each with its step rows. Pass `next` back as `before`."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        return runs(c, limit, before)


@router.post(
    "/api/v2/maintenance/run",
    **api_v2(
        "Health",
        "runMaintenance",
        "The owner or an admin: run now, every step or only `step`, due by the same rules as a scheduled run; a run already live is returned instead of a second one",
        MaintenanceRunStarted,
    ),
)
def maintenance_run(request: Request, body: M.MaintenanceRunRequest, deps: Injected):
    """Run now: one run, due by the same rules as a scheduled one. `step` runs only that step, even when it is not due. A run already live is
    returned instead of a second, and a repeat of the same Idempotency-Key returns the run that key made. `started` is false in either case.
    An owner or an admin."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    may_change(auth, who)
    # The lifespan that accepted the request, as it arrived (#6574); none outside a lifespan.
    accepted = request.scope.get("state", {}).get(LIFESPAN_STATE)
    run, started = run_now(store, auth, who.actor, body.step, key=request.headers.get("idempotency-key"), runs=accepted)
    return {"run": run, "started": started}
