"""The lifespan's periodic loops (backend/loops.py): a Periodic's schedule, the per-lifespan Loops registry, and the
request_guard each pass runs under. Rests are scripted (`Script`) or ended by the stop, never waited out on a clock."""

import asyncio
import contextlib
import dataclasses
import logging
import threading

import pytest
from fastapi.testclient import TestClient

from backend import cloud_machines, hubdb_audit, lifespan_workers, sleep_idle, wake_rules
from backend.app import create_app
from backend import loops as loops_module
from backend.loops import Loops, Periodic, request_guard
from backend.tests.helpers.api import api_settings

HANG = 30  # seconds before a test calls a wait hung; never a pace the code is held to


class Script:
    """A loop's rests, scripted: each records the seconds it was asked for in `log`, and the `stop_at`-th sets the stop
    and ends the loop, as the lifespan's way out would."""

    def __init__(self, log, stop_at):
        self.log, self.stop_at, self.rests = log, stop_at, 0

    async def __call__(self, stop, seconds):
        self.rests += 1
        self.log.append(("rest", seconds))
        if self.rests >= self.stop_at:
            stop.set()
        return stop.is_set()


class Store:
    """lifespan_workers.Workers' store: written only when a worker dies, which no test here wants."""

    def transaction(self):
        raise AssertionError("no worker died")


class Telemetry:
    def __init__(self):
        self.captured = []

    def capture(self, source, exc=None, *args, **kwargs):
        self.captured.append((source, type(exc).__name__))


def run(periodic):
    """`periodic` run on its own until its script stops it, with passes on threads as the lifespan runs them."""

    async def go():
        stop = asyncio.Event()
        await asyncio.wait_for(periodic.run(stop, offload), HANG)

    asyncio.run(go())


async def offload(name, work, *args):
    return await asyncio.to_thread(work, *args)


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


def test_each_run_of_the_lifespan_starts_wave_1_in_its_own_registry_and_the_way_out_ends_them(tmp_path):
    app = create_app(dataclasses.replace(api_settings(tmp_path), scheduler_enabled=True))
    runs = []
    for _ in range(2):
        with TestClient(app):
            registry = app.state.loops
            runs.append(registry)
            assert registry.names() == WAVE_1 and not registry.stop.is_set()
            assert not any(entry["ended"] for entry in registry.snapshot()), "every loop is running"
        assert app.state.loops is None and registry.stop.is_set()
        assert [(entry["name"], entry["ended"]) for entry in registry.snapshot()] == [(name, True) for name in WAVE_1]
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
    (Settings > Routines keeps the last run of each; a quiet "Done" of a job that does not apply here is not kept)."""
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
    assert calls == [True], "the server's own timer records its run (Settings > Routines)"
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
