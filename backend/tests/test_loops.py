"""The lifespan's periodic loops (backend/loops.py): a Periodic's schedule, the per-lifespan Loops registry, and the
request_guard each pass runs under. Rests are scripted (`Script`) or ended by the stop, never waited out on a clock."""

import asyncio
import concurrent.futures
import contextlib
import dataclasses
import logging
import threading

import pytest
from fastapi.testclient import TestClient

from backend import cloud_machines, file_library, hubdb_audit, lifespan_workers, read_deps, sleep_idle, wake_rules
from backend import app as app_module
from backend.app import create_app
from backend import loops as loops_module
from backend.loops import Loops, Periodic, request_guard
from backend.modules.channels.mail import postal_mail
from backend.store import H, Problem
from backend.tests.helpers.api import api_settings
from backend.tests.helpers.loops import HANG, Script, offload, run


class Store:
    """lifespan_workers.Workers' store: written only when a worker dies, which no test here wants."""

    def transaction(self):
        raise AssertionError("no worker died")


class Telemetry:
    def __init__(self):
        self.captured = []

    def capture(self, source, exc=None, *args, **kwargs):
        self.captured.append((source, type(exc).__name__))


def test_a_periodic_passes_at_once_then_rests_its_interval_until_the_stop():
    log = []
    periodic = Periodic("directory", lambda: log.append(("pass",)), every=60, rest=Script(log, stop_at=3))
    run(periodic)
    assert log == [("pass",), ("rest", 60), ("pass",), ("rest", 60), ("pass",), ("rest", 60)]
    assert periodic.passes == 3 and periodic.failures == 0 and not periodic.running


def test_a_periodic_that_waits_first_rests_before_its_first_pass():
    log = []
    periodic = Periodic("sleep_idle", lambda: log.append(("pass",)), every=300, wait_first=True)
    periodic.rest = Script(log, stop_at=3)
    run(periodic)
    assert log == [("rest", 300), ("pass",), ("rest", 300), ("pass",), ("rest", 300)]
    assert periodic.passes == 2


def test_a_stop_during_the_first_wait_runs_no_pass():
    log = []
    periodic = Periodic("sleep_idle", lambda: log.append(("pass",)), every=300, wait_first=True)
    periodic.rest = Script(log, stop_at=1)
    run(periodic)
    assert log == [("rest", 300)] and periodic.passes == 0


def test_the_interval_is_read_after_each_pass():
    # Gateway webhooks' pull sets its own pace: quick while a relay waits, slow otherwise.
    log, paces = [], iter([5, 300, 5])
    pace = {"now": 0}

    def pull():
        pace["now"] = next(paces)
        log.append(("pass",))

    periodic = Periodic("hook_relay", pull, every=lambda: pace["now"], rest=Script(log, stop_at=3))
    run(periodic)
    assert [seconds for what, *seconds in log if what == "rest"] == [[5], [300], [5]]


def test_a_failed_pass_goes_to_on_error_and_the_next_pass_still_runs():
    log, errors = [], []

    def work():
        log.append(("pass",))
        if len(log) == 1:
            raise ValueError("a supplier said no")

    periodic = Periodic("docs", work, every=5, on_error=errors.append, rest=Script(log, stop_at=2))
    run(periodic)
    assert log == [("pass",), ("rest", 5), ("pass",), ("rest", 5)]
    assert [type(exc).__name__ for exc in errors] == ["ValueError"]
    assert (periodic.passes, periodic.failures, periodic.last_error) == (2, 1, "ValueError")
    assert "a supplier said no" not in str(periodic.snapshot()), "the snapshot names the error's type, never its words"


# ---------------------------------------------------------------------------------------------------- request_guard
REQUEST = [
    (hubdb_audit.VIA, "assistant"),
    (hubdb_audit.BY_TOKEN, True),
    (hubdb_audit.RUN, "attempt-1"),
    (hubdb_audit.DELEGATION, {"for": "human:ana", "cited": "task-1", "run": "attempt-1"}),
    (wake_rules.CAUSE, "human:ana"),
]


def test_a_pass_never_carries_the_identity_of_whatever_started_its_loop():
    seen = []

    def work():
        seen.append([var.get() for var, _ in REQUEST])

    async def go():
        for var, value in REQUEST:  # as a request's guard sets them, in the context the loop starts from
            var.set(value)
        stop = asyncio.Event()
        await asyncio.wait_for(Periodic("directory", work, every=60, rest=Script([], 1)).run(stop, offload), HANG)
        return [var.get() for var, _ in REQUEST]

    after = asyncio.run(go())
    assert seen == [["", False, "", None, ""]]
    assert after == [value for _, value in REQUEST], "the starting context keeps its own values"


def test_request_guard_ends_a_failed_pass_and_puts_the_values_back():
    errors = []
    periodic = Periodic("docs", lambda: None, every=5, on_error=errors.append)
    token = hubdb_audit.VIA.set("assistant")
    try:
        with request_guard(periodic):
            assert hubdb_audit.VIA.get() == "" and periodic.running
            raise KeyError("row")
        assert hubdb_audit.VIA.get() == "assistant"
    finally:
        hubdb_audit.VIA.reset(token)
    assert [type(exc) for exc in errors] == [KeyError]
    assert (periodic.failures, periodic.running) == (1, False)


def test_request_guard_lets_a_cancel_through():
    errors = []
    periodic = Periodic("docs", lambda: None, every=5, on_error=errors.append)
    with pytest.raises(asyncio.CancelledError):
        with request_guard(periodic):
            raise asyncio.CancelledError
    assert errors == [] and periodic.failures == 0 and not periodic.running


def test_a_guard_entered_while_its_loop_has_a_pass_in_flight_raises_and_changes_nothing():
    periodic = Periodic("docs", lambda: None, every=5)
    with request_guard(periodic):
        token = hubdb_audit.VIA.set("assistant")  # what the pass in flight set for itself
        with pytest.raises(RuntimeError, match="in flight"):
            with request_guard(periodic):
                pass
        assert hubdb_audit.VIA.get() == "assistant", "the refused guard set nothing"
        assert (periodic.running, periodic.failures) == (True, 0), "the pass in flight is still in flight"
        hubdb_audit.VIA.reset(token)
    assert (periodic.running, periodic.failures) == (False, 0)


def test_an_on_error_that_fails_is_logged_and_the_loop_goes_on(caplog):
    log = []

    def work():
        log.append(("pass",))
        if len(log) == 1:
            raise ValueError("a supplier said no")

    def report(exc):
        raise ConnectionError("the error tracker is down")

    periodic = Periodic("docs", work, every=5, on_error=report, rest=Script(log, stop_at=2))
    with caplog.at_level(logging.ERROR, logger="tico.loops"):
        run(periodic)
    assert log == [("pass",), ("rest", 5), ("pass",), ("rest", 5)], "the next pass still ran"
    assert (periodic.passes, periodic.failures, periodic.last_error) == (2, 1, "ValueError")
    (record,) = caplog.records
    assert record.getMessage() == "Loop docs could not report its failed pass"
    assert record.exc_info[0] is ConnectionError


def test_a_cancel_from_on_error_still_passes_through():
    def report(exc):
        raise asyncio.CancelledError

    periodic = Periodic("docs", lambda: None, every=5, on_error=report)
    with pytest.raises(asyncio.CancelledError):
        with request_guard(periodic):
            raise KeyError("row")
    assert (periodic.running, periodic.failures) == (False, 1)


# ----------------------------------------------------------------------------------------------- the registry
def test_the_stop_ends_a_real_rest_the_loop_is_in():
    # The real rest, an hour long, entered before the stop: the stop ends it, so the way out never waits it out.
    resting = asyncio.Event()

    async def watched_rest(stop, seconds):
        resting.set()
        return await loops_module.rest(stop, seconds)

    async def go():
        workers = lifespan_workers.Workers(Store(), Telemetry())
        stop = asyncio.Event()
        workers.on_stop("loops", stop.set)
        registry = Loops(workers, stop)
        registry.start(Periodic("directory", lambda: None, every=3600, rest=watched_rest))
        await asyncio.wait_for(resting.wait(), HANG)
        assert not stop.is_set(), "the loop is in its rest before the stop"
        await asyncio.wait_for(workers.shutdown(), HANG)
        return registry.snapshot()

    (looked,) = asyncio.run(go())
    assert (looked["passes"], looked["ended"]) == (1, True)


def test_the_way_out_waits_for_a_pass_in_flight():
    entered, hold, done = threading.Event(), threading.Event(), []

    def work():
        entered.set()
        hold.wait(HANG)
        done.append(True)

    async def go():
        workers = lifespan_workers.Workers(Store(), Telemetry())
        stop = asyncio.Event()
        workers.on_stop("loops", stop.set)
        registry = Loops(workers, stop)
        registry.start(Periodic("directory", work, every=3600))
        assert await asyncio.to_thread(entered.wait, HANG), "the first pass ran at once"
        assert registry.snapshot()[0]["running"] is True
        teardown = asyncio.ensure_future(workers.shutdown())
        await asyncio.wait_for(stop.wait(), HANG)  # the way out's first step
        assert not teardown.done() and done == [], "the way out waits for the pass in flight"
        hold.set()
        await asyncio.wait_for(teardown, HANG)
        return registry.snapshot()

    (looked,) = asyncio.run(go())
    assert done == [True], "the pass in flight finished"
    assert looked == {
        "name": "directory",
        "passes": 1,
        "failures": 0,
        "last_error": "",
        "running": False,
        "in_thread": False,
        "ended": True,
    }


def test_a_pass_the_deadline_cancels_is_no_longer_running_but_its_thread_is_waited_for(monkeypatch):
    # The way out's deadline cancels a loop whose pass is still on its thread: the loop's task ends at once and runs no
    # further pass, but the pass is not counted as ended, and the way out still waits for its thread.
    monkeypatch.setattr(lifespan_workers, "SHUTDOWN_SECONDS", 0.1)  # the deadline, reached while the pass is held
    entered, hold, calls = threading.Event(), threading.Event(), []
    stop = loop = None

    def work():
        calls.append(True)
        if len(calls) > 1:  # a loop the cancel did not end: stop it here, so the test fails rather than hangs
            loop.call_soon_threadsafe(stop.set)
            return
        entered.set()
        hold.wait(HANG)

    async def go():
        nonlocal stop, loop
        loop = asyncio.get_running_loop()
        workers = lifespan_workers.Workers(Store(), Telemetry())
        stop = asyncio.Event()
        workers.on_stop("loops", stop.set)
        registry = Loops(workers, stop)
        task = registry.start(Periodic("cloud_machines", work, every=0))
        assert await asyncio.to_thread(entered.wait, HANG)
        teardown = asyncio.ensure_future(workers.shutdown())
        try:
            await asyncio.wait([task], timeout=HANG)
            held = (task.cancelled(), registry.snapshot()[0], [name for name, *_ in workers.threads], teardown.done())
        finally:
            hold.set()
        await asyncio.wait_for(teardown, HANG)
        return held, registry.snapshot()[0]

    (cancelled, during, threads, torn_down), after = asyncio.run(go())
    assert cancelled and calls == [True]
    assert (during["running"], during["in_thread"], during["passes"], during["failures"]) == (False, True, 0, 0)
    assert threads == ["cloud_machines"] and not torn_down, "the way out still waits for the pass's thread"
    assert (after["in_thread"], after["passes"], after["failures"], after["ended"]) == (False, 1, 0, True)


def test_the_registry_refuses_a_second_loop_of_one_name_and_a_start_after_the_stop():
    async def go():
        workers = lifespan_workers.Workers(Store(), Telemetry())
        stop = asyncio.Event()
        registry = Loops(workers, stop)
        registry.start(Periodic("docs", lambda: None, every=5, rest=Script([], 1)))
        with pytest.raises(ValueError, match="docs"):
            registry.start(Periodic("docs", lambda: None, every=5))
        stop.set()
        with pytest.raises(RuntimeError, match="sleep_idle"):
            registry.start(Periodic("sleep_idle", lambda: None, every=5))
        await workers.shutdown()
        return registry.names(), [name for name, _ in workers.tasks]

    assert asyncio.run(go()) == (["docs"], ["docs"])


def test_a_loop_whose_name_is_no_worker_name_is_refused_by_the_workers():
    async def go():
        registry = Loops(lifespan_workers.Workers(Store(), Telemetry()), asyncio.Event())
        with pytest.raises(ValueError, match="lowercase"):
            registry.start(Periodic("Docs-Loop", lambda: None, every=5))
        assert (registry.names(), registry.snapshot()) == ([], []), "a refused start leaves the registry as it was"

    asyncio.run(go())


WAVE_1 = ["cloud_machines", "directory", "docs", "hook_relay", "sleep_idle"]
WAVE_2 = ["file_library", "letters", "postal_mail", "read_deps", "thread_retention"]
# Wave 3: screen_relay starts only with a relay URL, which a test server has none of (test_screen_relay_loop.py).
WAVE_3 = ["granola", "inbound", "media", "timing"]
# Finance's own (backend/modules/finance/finance/lifespan.py), started through its module's lifespan registration.
MODULES = ["finance_upkeep"]
LOOPS = sorted(WAVE_1 + WAVE_2 + WAVE_3 + MODULES + ["compute_jobs", "pool_keeper"])


def test_each_run_of_the_lifespan_starts_its_loops_in_its_own_registry_and_the_way_out_ends_them(tmp_path):
    app = create_app(dataclasses.replace(api_settings(tmp_path), scheduler_enabled=True))
    runs = []
    for run_number in range(2):
        with TestClient(app):
            registry = app.state.loops
            runs.append(registry)
            assert registry.names() == LOOPS and not registry.stop.is_set()
            # The previews' own stop, set by the first way out, is never cleared (as on main): in a second run of the
            # same app its loop starts, then ends by itself at its first rest, so only the first run can pin it running.
            ended = [e["name"] for e in registry.snapshot() if e["ended"] and not (run_number and e["name"] == "media")]
            assert ended == [], "every loop is running"
        assert app.state.loops is None and registry.stop.is_set()
        assert [(entry["name"], entry["ended"]) for entry in registry.snapshot()] == [(name, True) for name in LOOPS]
    assert runs[0] is not runs[1]


# --------------------------------------------------------------------------------------- the loops in wave 1
@pytest.fixture
def app(tmp_path):
    app = create_app(api_settings(tmp_path))
    app.state.store.initialize()
    return app


def runs_of(store, job):
    with store.read() as c:
        return [row[0] for row in c.execute("SELECT job FROM system_runs WHERE job=?", (job,))]


def a_real_pass_fails(app, periodic, table):
    """Two real passes of `periodic` (its own tick, on a thread, under the guard) against a store whose `table` is gone,
    so each fails where a broken database would fail it, and the first failure does not end the loop. Returns the system routines its failure recorded
    (Automations > Routines keeps the last run of each; a quiet "Done" of a job that does not apply here is not kept)."""
    with app.state.store.transaction() as c:
        c.execute(f"ALTER TABLE {table} RENAME TO gone_{table}")
    periodic.rest = Script([], stop_at=3 if periodic.wait_first else 2)
    run(periodic)
    assert (periodic.passes, periodic.failures, periodic.last_error) == (2, 2, "OperationalError"), "the loop went on"
    with app.state.store.read() as c:
        return [row[0] for row in c.execute("SELECT job FROM system_runs WHERE ok=0")]


def test_the_directory_ticks_at_once_then_every_minute_and_a_failure_goes_to_telemetry(app, monkeypatch):
    telemetry = Telemetry()
    periodic = app.state.directory.periodic(telemetry)
    assert (periodic.name, periodic.interval(), periodic.wait_first) == ("directory", 60, False)
    periodic.work()  # nothing configured: no sync is due, and nothing is recorded
    assert runs_of(app.state.store, "directory_sync") == []
    calls = []
    with monkeypatch.context() as patched:
        patched.setattr(app.state.directory, "tick", lambda record=False: calls.append(record))
        periodic.work()
    assert calls == [True], "the server's own timer records its run (Automations > Routines)"
    a_real_pass_fails(app, app.state.directory.periodic(telemetry), "registry_metadata")
    assert telemetry.captured == [("directory", "OperationalError")] * 2


def test_doc_sources_tick_at_once_then_every_five_seconds_and_a_failure_is_logged(app, caplog):
    periodic = app.state.doc_sources.periodic()
    assert (periodic.name, periodic.interval(), periodic.wait_first) == ("docs", 5, False)
    with caplog.at_level(logging.ERROR, logger="tico.doc_sources"):
        a_real_pass_fails(app, periodic, "doc_sources")
    records = [record for record in caplog.records if record.name == "tico.doc_sources"]
    assert len(records) == 2
    record = records[0]
    assert record.getMessage() == "Doc source worker failed" and record.exc_info


def test_gateway_webhooks_pull_at_once_at_the_pace_the_last_pull_set(app):
    relay = app.state.hook_relay
    periodic = relay.periodic()
    assert (periodic.name, periodic.wait_first) == ("hook_relay", False)
    relay.interval = 123
    assert periodic.interval() == 123
    assert a_real_pass_fails(app, periodic, "trigger_relays") == ["gateway_webhooks"]
    assert periodic.on_error is Periodic.on_error, "a failed pull is dropped, as before"


def test_sleep_when_idle_rests_first_then_looks(app, monkeypatch):
    periodic = app.state.sleep_idle.periodic()
    assert (periodic.name, periodic.wait_first) == ("sleep_idle", True)
    monkeypatch.setattr(sleep_idle.cloud_access, "strict_cell", lambda: True)
    assert periodic.interval() == sleep_idle.CELL_EVERY
    monkeypatch.setattr(sleep_idle.cloud_access, "strict_cell", lambda: False)
    assert periodic.interval() == sleep_idle.EVERY
    assert a_real_pass_fails(app, periodic, "sleep_idle_state") == ["sleep_idle"]
    assert periodic.on_error is Periodic.on_error, "a failed look is dropped, as before"


def test_cloud_machines_rest_tick_seconds_first_then_look_and_a_failure_is_logged(app, monkeypatch, caplog):
    periodic = app.state.cloud_machines.periodic()
    assert (periodic.name, periodic.wait_first, periodic.interval()) == ("cloud_machines", True, cloud_machines.TICK)
    monkeypatch.setattr(cloud_machines, "TICK", 42)
    assert periodic.interval() == 42, "TICK is read at each rest"
    with caplog.at_level(logging.ERROR, logger=cloud_machines.log.name):
        assert a_real_pass_fails(app, periodic, "registry_metadata") == ["cloud_machines"]
    looked = [record.getMessage() for record in caplog.records if record.name == cloud_machines.log.name]
    assert looked == ["Cloud machines look failed"] * 2


# ------------------------------------------------------------------------ wave 2: what a Periodic gained for them
def test_a_first_wait_is_its_own_rest_before_the_first_pass_then_the_interval():
    log = []
    periodic = Periodic("read_deps", lambda: log.append(("pass",)), every=10, first_wait=60)
    assert periodic.wait_first, "a first wait is a rest first"
    periodic.rest = Script(log, stop_at=3)
    run(periodic)
    assert log == [("rest", 60), ("pass",), ("rest", 10), ("pass",), ("rest", 10)]


def test_a_failure_the_loop_does_not_catch_ends_it_and_its_worker_is_recorded_dead(app):
    # Letters sync catches a supplier's or the network's failure; anything else is a bug that must not go quiet.
    errors, passes = [], []

    def work():
        passes.append(True)
        if len(passes) == 1:
            raise ValueError("a supplier said no")  # caught: the next pass tries again
        raise KeyError("a bug")  # not caught: the loop ends, loudly

    async def go():
        telemetry = Telemetry()
        workers = lifespan_workers.Workers(app.state.store, telemetry)
        stop = asyncio.Event()
        workers.on_stop("loops", stop.set)
        registry = Loops(workers, stop)
        loop = Periodic("letters", work, every=30, on_error=errors.append, catches=(ValueError,))
        loop.rest = Script([], stop_at=5)
        task = registry.start(loop)
        await asyncio.wait([task], timeout=HANG)
        ended = task.exception()
        await asyncio.wait_for(workers.shutdown(), HANG)
        return ended, telemetry.captured, registry.snapshot()[0]

    ended, captured, looked = asyncio.run(go())
    assert type(ended) is KeyError and len(passes) == 2, "the second failure ended the loop: no third pass"
    assert [type(exc) for exc in errors] == [ValueError]
    assert (looked["passes"], looked["failures"], looked["running"], looked["ended"]) == (2, 1, False, True)
    assert captured == [("worker_letters", "KeyError")]
    with app.state.store.read() as c:
        assert [line.split(":")[0] for line in lifespan_workers.dead(c)] == ["letters"], "Health shows it dead"


def test_before_pass_runs_on_the_event_loop_just_before_each_pass_is_handed_on():
    log, loop_thread = [], []

    def before():
        log.append(("before", threading.current_thread() is loop_thread[0]))

    periodic = Periodic("postal_mail", lambda: log.append(("pass",)), every=60, before_pass=before)
    periodic.rest = Script(log, stop_at=2)

    async def go():
        loop_thread.append(threading.current_thread())
        await asyncio.wait_for(periodic.run(asyncio.Event(), offload), HANG)

    asyncio.run(go())
    assert log == [("before", True), ("pass",), ("rest", 60), ("before", True), ("pass",), ("rest", 60)]


def test_a_pass_still_waiting_for_a_thread_when_the_stop_comes_never_starts():
    # The pool is busy (one thread, held), so the loop's pass is handed on and waits for it. The way out sets the stop,
    # then the thread comes free: the pass never starts, and the way out has nothing of it to wait for.
    busy, free, ran = threading.Event(), threading.Event(), []

    def hold():
        busy.set()
        free.wait(HANG)

    async def go():
        loop = asyncio.get_running_loop()
        pool, aside = concurrent.futures.ThreadPoolExecutor(max_workers=1), concurrent.futures.ThreadPoolExecutor(1)
        loop.set_default_executor(pool)
        held = loop.run_in_executor(None, hold)
        assert await loop.run_in_executor(aside, busy.wait, HANG), "the pool's one thread is busy"
        workers = lifespan_workers.Workers(Store(), Telemetry())
        stop = asyncio.Event()
        workers.on_stop("loops", stop.set)
        registry = Loops(workers, stop)
        registry.start(Periodic("file_library", lambda: ran.append(True), every=60))
        await asyncio.wait_for(handed_on(workers), HANG)
        teardown = asyncio.ensure_future(workers.shutdown())
        await asyncio.wait_for(stop.wait(), HANG)
        free.set()  # the thread comes free only after the stop
        await asyncio.wait_for(teardown, HANG)
        await held
        aside.shutdown()
        return registry.snapshot()[0], workers.threads

    looked, threads = asyncio.run(go())
    assert ran == [], "the pass that waited for a thread never started"
    assert (looked["passes"], looked["failures"], looked["ended"]) == (0, 0, True) and threads == []


async def handed_on(workers):
    """Until a pass is handed to the executor (backend/lifespan_workers.py tracks each call it makes)."""
    while not workers.threads:
        await asyncio.sleep(0)


# --------------------------------------------------------------------------------------- the loops in wave 2
def failed_runs(store):
    with store.read() as c:
        return [row[0] for row in c.execute("SELECT job FROM system_runs WHERE ok=0")]


def test_letters_sync_at_once_then_every_thirty_seconds_and_a_supplier_failure_is_logged(app, monkeypatch, caplog):
    letters = app.state.letters
    periodic = letters.periodic()
    assert (periodic.name, periodic.interval(), periodic.wait_first) == ("letters", 30, False)
    failures = iter([Problem("gateway", "Tico Gateway is down", 503), OSError("reset"), ValueError("not JSON")])

    def drain():
        raise next(failures)

    monkeypatch.setattr(letters, "drain", drain)
    log = []
    periodic.rest = Script(log, stop_at=3)
    with caplog.at_level(logging.WARNING, logger="tico.letters"):
        run(periodic)
    assert log == [("rest", 30)] * 3 and (periodic.passes, periodic.failures) == (3, 3), "each next sync still ran"
    assert [record.getMessage() for record in caplog.records if record.name == "tico.letters"] == [
        "Letters sync failed: Problem",
        "Letters sync failed: OSError",
        "Letters sync failed: ValueError",
    ]
    assert "letters" in failed_runs(app.state.store), "Automations > Routines shows the failed run"


def test_a_letters_pass_that_fails_any_other_way_ends_the_loop_as_before(app):
    with app.state.store.transaction() as c:
        c.execute("ALTER TABLE letters RENAME TO gone_letters")
    periodic = app.state.letters.periodic()
    periodic.rest = Script([], stop_at=3)
    with pytest.raises(Exception) as ended:
        run(periodic)
    assert type(ended.value).__name__ == "OperationalError"
    assert (periodic.passes, periodic.failures, periodic.running) == (1, 0, False)
    assert failed_runs(app.state.store) == ["letters"]


class Looks:
    """Physical mail's looks for a kick while it rests, scripted: each records how many drains have run and whether a
    kick is waiting, and `at` maps a look's number to what happens during it ("kick": a letter came; "stop": the way
    out)."""

    def __init__(self, log, mail, at):
        self.log, self.mail, self.at, self.looks, self.periodic = log, mail, at, 0, None

    async def __call__(self, stop, seconds):
        self.looks += 1
        self.log.append(("look", seconds, self.periodic.passes, self.mail.kicked.is_set()))
        if self.at.get(self.looks) == "kick":
            self.mail.kick()
        if self.at.get(self.looks) == "stop":
            stop.set()
        return stop.is_set()


def physical_mail(app, at):
    """Physical mail's loop with its looks scripted, its drains real."""
    mail, log = app.state.postal_mail, []
    looks = Looks(log, mail, at)
    looks.periodic = periodic = mail.periodic(look=looks)
    return mail, periodic, log


def test_physical_mail_drains_at_once_then_every_minute_or_at_the_first_look_after_a_kick(app):
    mail, periodic, log = physical_mail(app, {14: "kick", 17: "stop"})
    assert (periodic.name, periodic.interval(), periodic.wait_first) == ("postal_mail", postal_mail.EVERY, False)
    mail.kick()  # a letter came before the loop started: the first drain takes it, the kick cleared first
    run(periodic)
    minute = postal_mail.EVERY // postal_mail.LOOK
    looked = [(passes, kicked) for _, _, passes, kicked in log]
    assert {seconds for _, seconds, _, _ in log} == {postal_mail.LOOK}
    # A minute of looks after the first drain, then one after the second and a kick in the next: a drain at once.
    assert looked == [(1, False)] * minute + [(2, False), (2, False), (3, False), (3, False), (3, False)]
    assert (periodic.passes, periodic.failures) == (3, 0)


def test_a_kick_that_comes_while_a_drain_waits_for_its_thread_brings_the_next_drain_at_the_first_look(app):
    # The kick is taken as the drain is handed on: a letter that comes after (the pool busy, the drain not started) is
    # one this drain may miss, so the next look drains again rather than waiting out the minute.
    mail, periodic, log = physical_mail(app, {2: "stop"})

    async def kicked_while_waiting(name, work, *args, unless=None):
        if periodic.passes == 0:
            mail.kick()
        return await offload(name, work, *args, unless=unless)

    run(periodic, offload=kicked_while_waiting)
    assert [(passes, kicked) for _, _, passes, kicked in log] == [(1, True), (2, False)]


def test_a_failed_physical_mail_drain_is_logged_and_the_next_one_still_runs(app, caplog):
    periodic = app.state.postal_mail.periodic()
    with caplog.at_level(logging.WARNING, logger="tico.postal_mail"):
        assert "physical_mail" in a_real_pass_fails(app, periodic, "mail_items")
    logged = [record.getMessage() for record in caplog.records if record.name == "tico.postal_mail"]
    assert logged == ["Physical mail drain failed: OperationalError"] * 2


def history(store, ids):
    """Messages no pass has walked yet: each queues itself for read_deps (its insert trigger)."""
    with store.transaction() as c:
        c.execute(
            "INSERT OR IGNORE INTO conversations(id,kind,participants,created_at) VALUES('history','chat',?,?)",
            ('["human:ana", "bot:ops"]', H.now()),
        )
        for ident in ids:
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,created_at,refs) "
                "VALUES(?,'history','human:ana','bot:ops','say','Synthetic history',?,'{}')",
                (ident, H.now()),
            )


def settled(store, ids):
    with store.read() as c:
        return [ident for ident in ids if c.execute("SELECT 1 FROM read_index WHERE key=?", ("m:" + ident,)).fetchone()]


def unsettled(store):
    with store.read() as c:
        return c.execute("SELECT count(*) FROM read_dirty").fetchone()[0]


class Writer:
    """The server's writer gate, counting each admission of a pass (on a thread, not the test's own writes); `on_admit`
    runs before the first."""

    def __init__(self, inner, on_admit=None):
        self.inner, self.on_admit, self.admitted = inner, on_admit, 0

    def acquire(self, *args, **kwargs):
        if threading.current_thread() is not threading.main_thread():
            if self.on_admit is not None and not self.admitted:
                self.on_admit()
            self.admitted += 1
        return self.inner.acquire(*args, **kwargs)

    def release(self):
        self.inner.release()


def test_history_reads_settle_after_a_minute_then_every_ten_seconds_searching_on_from_the_last_pass(app, monkeypatch):
    store, stop, log = app.state.store, threading.Event(), []
    history(store, ["old-0", "old-1", "old-2"])
    periodic = read_deps.periodic(store, stop)
    settling = periodic.work.__self__
    assert (periodic.name, periodic.first_wait, periodic.interval()) == ("read_deps", 60, 10)
    script, carried = Script(log, stop_at=3), []

    async def rest(stop_event, seconds):
        if script.rests == 1:  # after the first pass: what it searched, and a message written since
            log.append(("searched", dict(settling.searched)))
            carried.append(settling.searched)
            history(store, ["new-0"])
        return await script(stop_event, seconds)

    periodic.rest = rest
    monkeypatch.setattr(store, "writer", Writer(store.writer))  # the server's writer gate, counted
    run(periodic)
    with store.read() as c:
        top = c.execute("SELECT max(rowid) FROM messages").fetchone()[0]
    assert log[0] == ("rest", 60) and log[2:] == [("rest", 10), ("rest", 10)] and periodic.passes == 2
    assert log[1] == ("searched", {"messages": top - 1}), "the first pass searched every message there was"
    assert carried[0] is settling.searched and settling.searched["messages"] == top, "the second pass searched on"
    assert settled(store, ["old-0", "old-1", "old-2", "new-0"]) == ["old-0", "old-1", "old-2", "new-0"]
    assert unsettled(store) == 0 and store.writer.admitted > 0, "each write went through the server's writer gate"
    assert settling.stop is stop, "the sweep is given the lifespan's stop"


class Files:
    """A store whose database file can be swapped, as a restore does: `read()` gives a connection naming `file`."""

    def __init__(self):
        self.file, self.writer = "a.db", object()

    @contextlib.contextmanager
    def read(self):
        yield dataclasses.make_dataclass("Conn", [("pool_file", str)])(self.file)


def test_a_restored_database_is_searched_for_history_reads_from_its_first_row_again(monkeypatch):
    store, seen = Files(), []

    def sweep(conn, stop=None, gate=None, searched=None):
        seen.append(dict(searched))
        searched[conn.pool_file] = True
        return 0

    monkeypatch.setattr(read_deps, "sweep", sweep)
    periodic = read_deps.periodic(store, threading.Event())
    periodic.work()
    periodic.work()
    store.file = "restored.db"
    periodic.work()
    assert seen == [{}, {"a.db": True}, {}]


def test_a_failed_history_reads_pass_is_logged_and_the_next_one_still_runs(app, caplog):
    periodic = read_deps.periodic(app.state.store, threading.Event())
    with caplog.at_level(logging.ERROR, logger="tico.read_deps"):
        a_real_pass_fails(app, periodic, "read_dirty")
    logged = [record.getMessage() for record in caplog.records if record.name == "tico.read_deps"]
    assert logged == ["Settling history reads failed: OperationalError"] * 2


def test_the_way_out_ends_a_history_sweep_part_way_and_runs_no_further_pass(app, monkeypatch):
    # A real sweep of a backlog, one row a write (HOLD_MS 0), held at its first write until the way out sets the stops
    # as backend/app.py registers them (the lifespan test below checks that wiring): it settles that row and no more.
    store, entered = app.state.store, threading.Event()
    history(store, [f"old-{n}" for n in range(5)])
    queued = unsettled(store)
    monkeypatch.setattr(read_deps, "HOLD_MS", 0)

    async def go():
        workers = lifespan_workers.Workers(Store(), Telemetry())
        stop, reads_stop = asyncio.Event(), threading.Event()
        workers.on_stop("loops", stop.set)
        workers.on_stop("read_deps", reads_stop.set)

        def at_first_write():
            entered.set()
            assert reads_stop.wait(HANG), "the way out told the sweep in flight to stop"

        monkeypatch.setattr(store, "writer", Writer(store.writer, on_admit=at_first_write))
        registry = Loops(workers, stop)
        registry.start(read_deps.periodic(store, reads_stop, first_wait=0))
        assert await asyncio.to_thread(entered.wait, HANG)
        await asyncio.wait_for(workers.shutdown(), HANG)
        return registry.snapshot()[0], workers.threads

    looked, threads = asyncio.run(go())
    assert unsettled(store) == queued - 1 and store.writer.admitted == 1, "one row settled, then the sweep stopped"
    assert (looked["passes"], looked["failures"], looked["in_thread"], looked["ended"]) == (1, 0, False, True)
    assert threads == [], "nothing of the pass runs on after the way out"


def test_library_files_pass_after_five_seconds_then_every_minute_carrying_the_live_cursor(app, monkeypatch):
    stop, calls, log = threading.Event(), [], []
    cursors = iter(["a", "b", "c", "d", "e", ""])

    def backfill_live(store, blobs, after=""):
        calls.append(("live", after))
        return next(cursors)

    monkeypatch.setattr(file_library, "backfill", lambda store, blobs, **_: calls.append(("index",)) and False)
    monkeypatch.setattr(file_library, "backfill_live", backfill_live)
    monkeypatch.setattr(file_library, "drain", lambda store, blobs: calls.append(("purge",)))
    periodic = file_library.periodic(app.state.store, app.state.blobs, stop)
    assert (periodic.name, periodic.first_wait, periodic.interval()) == ("file_library", 5, 60)
    periodic.rest = Script(log, stop_at=3)
    run(periodic)
    assert log == [("rest", 5), ("rest", 60), ("rest", 60)]
    first = [("index",), ("live", ""), ("live", "a"), ("live", "b"), ("live", "c"), ("live", "d"), ("purge",)]
    assert calls == first + [("index",), ("live", "e"), ("purge",)], "the second pass went on from the first's cursor"


def test_a_library_files_pass_stops_indexing_part_way_at_the_way_out(app, monkeypatch):
    stop, calls = threading.Event(), []

    def backfill(store, blobs, **_):
        calls.append(("index",))
        stop.set()  # the way out, while the pass indexes
        return True

    monkeypatch.setattr(file_library, "backfill", backfill)
    monkeypatch.setattr(file_library, "backfill_live", lambda *args: calls.append(("live",)) or "")
    monkeypatch.setattr(file_library, "drain", lambda store, blobs: calls.append(("purge",)))
    file_library.periodic(app.state.store, app.state.blobs, stop).work()
    assert calls == [("index",), ("purge",)], "no more indexing once stopped; the purge of what is queued still runs"


def test_a_failed_library_files_pass_is_logged_and_the_next_one_still_runs(app, caplog):
    periodic = file_library.periodic(app.state.store, app.state.blobs, threading.Event())
    with caplog.at_level(logging.WARNING, logger=file_library.LOG.name):
        a_real_pass_fails(app, periodic, "bot_files")
    logged = [record for record in caplog.records if record.name == file_library.LOG.name]
    assert [record.getMessage() for record in logged] == ["Library files pass failed; trying again"] * 2
    assert all(record.exc_info for record in logged)


# ------------------------------------------------------------------------------ the lifespan's way out, wave 2
class HeldPool(concurrent.futures.ThreadPoolExecutor):
    """The lifespan's default executor (backend/app.py makes it at the start): every call runs at once, except the first
    pass of loop `name`, which waits (`held` set) until `armed` and then `release` are set before it gets a thread, as
    on a busy pool."""

    def __init__(self, name):
        super().__init__(max_workers=64, thread_name_prefix="tico")
        self.name, self.held, self.armed, self.release = name, threading.Event(), threading.Event(), None

    def submit(self, fn, /, *args, **kwargs):
        if self.held.is_set() or loop_of(fn) != self.name:
            return super().submit(fn, *args, **kwargs)
        self.held.set()
        later = concurrent.futures.Future()

        def when_free():
            if not (self.armed.wait(HANG) and self.release.wait(HANG)):
                later.set_exception(TimeoutError(f"the held {self.name} pass was never released"))
                return
            inner = concurrent.futures.ThreadPoolExecutor.submit(self, fn, *args, **kwargs)
            inner.add_done_callback(lambda done: copy(done, later))

        threading.Thread(target=when_free, name="held-pass").start()
        return later


def copy(done, later):
    if done.exception() is not None:
        later.set_exception(done.exception())
    else:
        later.set_result(done.result())


def loop_of(fn):
    """The loop whose pass `fn` runs (asyncio.to_thread's call of Workers.offload's `run`), if any."""
    run = fn.args[0] if getattr(fn, "args", None) else None
    cells = dict(zip(getattr(getattr(run, "__code__", None), "co_freevars", ()), getattr(run, "__closure__", ()) or ()))
    work = cells["work"].cell_contents if "work" in cells else None
    return getattr(getattr(work, "__self__", None), "name", None)


def test_the_way_out_drops_a_library_pass_still_waiting_for_a_thread_and_stops_what_the_loops_run(
    tmp_path, monkeypatch
):
    # A served app's real way out. Library files' first pass (at once here) waits for a thread until the way out has
    # set its stops; then it never starts, so the purge queued before stays queued. The stops the lifespan gives the
    # history sweep and Library indexing are set too.
    monkeypatch.setattr(file_library, "FIRST_WAIT", 0)
    app = create_app(dataclasses.replace(api_settings(tmp_path), scheduler_enabled=True))
    store, blobs = app.state.store, app.state.blobs
    store.initialize()
    digest = blobs.put(b"Acme bytes no file holds")
    blobs._fresh.clear()  # minutes later: a purge would remove them (blobs.FRESH_SECONDS)
    with store.transaction() as c:
        c.execute("INSERT INTO blob_purges(digest,kind,queued_at) VALUES(?,'',?)", (digest, H.now()))
    pool = HeldPool("file_library")
    monkeypatch.setattr(app_module, "default_pool", lambda: pool)  # the lifespan's pool seam
    with TestClient(app):
        registry = app.state.loops
        assert pool.held.wait(HANG), "Library files' first pass waits for a thread"
        library, reads = registry.get("file_library"), registry.get("read_deps")
        stops = [library.work.__self__.stop, reads.work.__self__.stop]
        assert not any(stop.is_set() for stop in stops)
        pool.release = library.work.__self__.stop  # the thread comes free once the way out has set the stops
        pool.armed.set()
    assert all(stop.is_set() for stop in stops), "backend/app.py gives each its stop on the way out"
    assert (library.passes, library.failures, library.in_thread) == (0, 0, False), "the waiting pass never started"
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM blob_purges").fetchone()[0] == 1, "no purge after the stop"
    assert (blobs.directory / blobs.key(digest)).is_file()


# ------------------------------------------------------------------------ wave 3: what a Periodic gained for them
def test_an_on_loop_pass_runs_on_the_event_loop_and_its_async_work_is_awaited():
    # Granola's pass is async work (its syncs are tasks on the loop); the timing probe measures the loop itself.
    log, threads = [], []

    async def sync_starts():
        threads.append(threading.get_ident())
        await asyncio.sleep(0)  # an async pass may await: the pass ends when its work does
        log.append(("pass",))

    periodic = Periodic("granola", sync_starts, every=30, on_loop=True, rest=Script(log, stop_at=2))

    async def go():
        here = threading.get_ident()
        await asyncio.wait_for(periodic.run(asyncio.Event(), offload_never), HANG)
        return here

    here = asyncio.run(go())
    assert log == [("pass",), ("rest", 30), ("pass",), ("rest", 30)]
    assert threads == [here, here], "each pass ran on the event loop's own thread"
    assert periodic.passes == 2 and not periodic.in_thread and not periodic.running


async def offload_never(name, work, *args, unless=None):
    raise AssertionError(f"{name}: an on_loop pass is never handed to a thread")


def test_an_on_loop_pass_that_fails_goes_to_on_error_and_the_next_pass_runs():
    log, errors = [], []

    def tick():
        log.append(("pass",))
        if len(log) == 1:
            raise OSError("the first pass fails")

    periodic = Periodic("granola", tick, every=30, on_loop=True, on_error=errors.append, rest=Script(log, stop_at=2))
    asyncio.run(asyncio.wait_for(periodic.run(asyncio.Event(), offload_never), HANG))
    assert log == [("pass",), ("rest", 30), ("pass",), ("rest", 30)]
    assert [type(e) for e in errors] == [OSError]
    assert (periodic.passes, periodic.failures, periodic.last_error) == (2, 1, "OSError")


def test_finish_runs_once_when_the_stop_ends_the_loop_and_an_async_finish_is_awaited():
    log = []

    async def finish():
        await asyncio.sleep(0)
        log.append(("finish",))

    periodic = Periodic("screen_relay", lambda: log.append(("pass",)), every=2, finish=finish)
    periodic.rest = Script(log, stop_at=2)
    run(periodic)
    assert log == [("pass",), ("rest", 2), ("pass",), ("rest", 2), ("finish",)]


def test_finish_runs_when_a_failure_the_loop_does_not_catch_ends_it_and_the_failure_still_ends_the_loop():
    log = []

    def tick():
        raise KeyError("not caught")

    periodic = Periodic(
        "timing", tick, every=0.5, catches=(), on_loop=True, finish=lambda: log.append("finish"), rest=Script([], 9)
    )
    with pytest.raises(KeyError):
        asyncio.run(periodic.run(asyncio.Event(), offload_never))
    assert log == ["finish"] and periodic.passes == 1 and periodic.failures == 0


def test_finish_runs_when_the_way_out_cancels_the_loop_mid_rest():
    log = []

    async def go():
        resting = asyncio.Event()

        async def rest(stop, seconds):
            resting.set()
            await asyncio.Event().wait()  # a rest the stop never ends: only the cancel does
            return True

        periodic = Periodic(
            "screen_relay", lambda: log.append("pass"), every=2, rest=rest, finish=lambda: log.append("finish")
        )
        task = asyncio.ensure_future(periodic.run(asyncio.Event(), offload))
        await asyncio.wait_for(resting.wait(), HANG)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert log == ["pass", "finish"]


def test_a_bell_rung_from_another_thread_ends_a_rest_at_once_and_the_ring_is_taken():
    bell = loops_module.Bell()

    async def go():
        stop = asyncio.Event()
        rest = asyncio.ensure_future(bell.wait(stop, HANG))
        while not bell._waiters:  # the rest has begun to wait: rung now, the ring must reach it
            await asyncio.sleep(0)
        ringer = threading.Thread(target=bell.set)
        ringer.start()
        stopped = await asyncio.wait_for(rest, HANG)
        ringer.join()
        return stopped

    assert asyncio.run(go()) is False, "a ring is not the stop"
    assert not bell.is_set() and not bell._waiters, "the rest took the ring and left no waiter behind"


def test_a_ring_while_no_rest_waits_is_kept_for_the_next_rest():
    bell = loops_module.Bell()
    bell.set()  # a file queued while the pass ran

    async def go():
        stop = asyncio.Event()
        return await asyncio.wait_for(bell.wait(stop, HANG), HANG)

    assert asyncio.run(go()) is False
    assert not bell.is_set(), "taken by the rest it ended"


def test_the_stop_ends_a_bell_rest_at_once():
    bell = loops_module.Bell()

    async def go():
        stop = asyncio.Event()
        rest = asyncio.ensure_future(bell.wait(stop, HANG))
        while not bell._waiters:
            await asyncio.sleep(0)
        stop.set()
        return await asyncio.wait_for(rest, HANG)

    assert asyncio.run(go()) is True
    assert not bell._waiters


def test_a_bell_rest_with_no_ring_lasts_its_seconds_and_a_cancelled_one_leaves_no_waiter():
    bell = loops_module.Bell()

    async def go():
        stop = asyncio.Event()
        assert await bell.wait(stop, 0) is False, "no ring and no stop: the rest just ends"
        rest = asyncio.ensure_future(bell.wait(stop, HANG))
        while not bell._waiters:
            await asyncio.sleep(0)
        rest.cancel()
        with pytest.raises(asyncio.CancelledError):
            await rest

    asyncio.run(go())
    assert not bell._waiters and not bell.is_set()


def test_served_loops_stagger_non_urgent_first_wait_while_keeping_urgent_immediate(monkeypatch):
    async def go():
        workers = lifespan_workers.Workers(Store(), Telemetry())
        stop = asyncio.Event()
        workers.on_stop("loops", stop.set)
        registry = Loops(workers, stop, stagger=True)
        inbound = Periodic("inbound", lambda: None, every=15)
        directory = Periodic("directory", lambda: None, every=60)
        timing = Periodic("timing", lambda: None, every=0.5, on_loop=True)
        explicit = Periodic("docs", lambda: None, every=5, first_wait=0)
        for loop in (inbound, directory, timing, explicit):
            registry.start(loop)
        assert inbound.wait_first is True and inbound.first_wait == loops_module.STARTUP_STAGGER["inbound"]
        assert directory.wait_first is True and directory.first_wait == loops_module.STARTUP_STAGGER["directory"]
        assert timing.wait_first is False and timing.first_wait is None
        assert explicit.first_wait == 0
        await asyncio.wait_for(workers.shutdown(), HANG)

    asyncio.run(go())
