"""The lifespan's periodic loops (backend/loops.py): a Periodic's schedule, the per-lifespan Loops registry, and the
request_guard each pass runs under. Rests are scripted (`Script`) or ended by the stop, never waited out on a clock."""

import asyncio
import contextlib
import logging
import threading

import pytest
from fastapi.testclient import TestClient

from backend import cloud_machines, hubdb_audit, lifespan_workers, sleep_idle, wake_rules
from backend.app import create_app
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
    assert (periodic.passes, periodic.failures, periodic.running) == (1, 1, False)


def test_request_guard_lets_a_cancel_through():
    errors = []
    periodic = Periodic("docs", lambda: None, every=5, on_error=errors.append)
    with pytest.raises(asyncio.CancelledError):
        with request_guard(periodic):
            raise asyncio.CancelledError
    assert errors == [] and periodic.failures == 0 and not periodic.running


# ----------------------------------------------------------------------------------------------- the registry
def test_the_stop_ends_a_rest_at_once_and_a_pass_in_flight_finishes_first():
    # The real rest, an hour long: the stop ends it, so the way out never waits it out.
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
        "ended": True,
    }


def test_a_loop_cancelled_mid_pass_ends_and_runs_no_further_pass():
    # The way out's deadline cancels a worker still running: the loop's task ends cancelled, at once.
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
        registry = Loops(workers, stop)
        task = registry.start(Periodic("cloud_machines", work, every=0))
        assert await asyncio.to_thread(entered.wait, HANG)
        task.cancel()
        hold.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, HANG)
        return task.cancelled(), registry.get("cloud_machines")

    cancelled, periodic = asyncio.run(go())
    assert cancelled and calls == [True]
    assert (periodic.running, periodic.failures) == (False, 0), "a cancel is not a failed pass"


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

    asyncio.run(go())


def test_each_run_of_the_lifespan_has_its_own_registry_and_the_way_out_forgets_it(tmp_path):
    app = create_app(api_settings(tmp_path))
    seen = []
    with TestClient(app):
        first = app.state.loops
        seen.append(isinstance(first, Loops) and not first.stop.is_set())
    assert app.state.loops is None and first.stop.is_set()
    assert all(entry["ended"] for entry in first.snapshot())
    with TestClient(app):
        seen.append(app.state.loops is not first and isinstance(app.state.loops, Loops))
    assert seen == [True, True]


# --------------------------------------------------------------------------------------- the loops in wave 1
@pytest.fixture
def app(tmp_path):
    return create_app(api_settings(tmp_path))


def runs_of(store, job):
    with store.read() as c:
        return [row[0] for row in c.execute("SELECT job FROM system_runs WHERE job=?", (job,))]


def a_failed_pass_records(app, service, periodic, monkeypatch):
    """The system routine a pass of `periodic` records itself as (Settings > Routines), read from the run its failure
    leaves (a quiet "Done" of a job that does not apply here is not kept), and that the failure reaches the guard."""

    def broken():
        raise RuntimeError("the supplier is down")

    monkeypatch.setattr(service, "tick", broken)
    with pytest.raises(RuntimeError):
        periodic.work()
    with app.state.store.read() as c:
        return [row[0] for row in c.execute("SELECT job FROM system_runs WHERE ok=0")]


def test_the_directory_ticks_at_once_then_every_minute_and_a_failure_goes_to_telemetry(app, monkeypatch):
    telemetry = Telemetry()
    periodic = app.state.directory.periodic(telemetry)
    assert (periodic.name, periodic.interval(), periodic.wait_first) == ("directory", 60, False)
    periodic.on_error(RuntimeError("GitHub is down"))
    assert telemetry.captured == [("directory", "RuntimeError")]
    periodic.work()  # nothing configured: no sync is due, and nothing is recorded
    assert runs_of(app.state.store, "directory_sync") == []
    calls = []
    monkeypatch.setattr(app.state.directory, "tick", lambda record=False: calls.append(record))
    periodic.work()
    assert calls == [True], "the server's own timer records its run (Settings > Routines)"


def test_doc_sources_tick_at_once_then_every_five_seconds_and_a_failure_is_logged(app, caplog):
    periodic = app.state.doc_sources.periodic()
    assert (periodic.name, periodic.interval(), periodic.wait_first) == ("docs", 5, False)
    with caplog.at_level(logging.ERROR, logger="tico.doc_sources"):
        try:
            raise OSError("disk")
        except OSError as exc:
            periodic.on_error(exc)
    (record,) = caplog.records
    assert record.getMessage() == "Doc source worker failed" and record.exc_info


def test_gateway_webhooks_pull_at_once_at_the_pace_the_last_pull_set(app, monkeypatch):
    relay = app.state.hook_relay
    periodic = relay.periodic()
    assert (periodic.name, periodic.wait_first) == ("hook_relay", False)
    relay.interval = 123
    assert periodic.interval() == 123
    assert a_failed_pass_records(app, relay, periodic, monkeypatch) == ["gateway_webhooks"]
    assert periodic.on_error is Periodic.on_error, "a failed pull is dropped, as before"


def test_sleep_when_idle_rests_first_then_looks(app, monkeypatch):
    periodic = app.state.sleep_idle.periodic()
    assert (periodic.name, periodic.wait_first) == ("sleep_idle", True)
    monkeypatch.setattr(sleep_idle.cloud_access, "strict_cell", lambda: True)
    assert periodic.interval() == sleep_idle.CELL_EVERY
    monkeypatch.setattr(sleep_idle.cloud_access, "strict_cell", lambda: False)
    assert periodic.interval() == sleep_idle.EVERY
    assert a_failed_pass_records(app, app.state.sleep_idle, periodic, monkeypatch) == ["sleep_idle"]
    assert periodic.on_error is Periodic.on_error, "a failed look is dropped, as before"


def test_cloud_machines_rest_tick_seconds_first_then_look_and_a_failure_is_logged(app, monkeypatch, caplog):
    periodic = app.state.cloud_machines.periodic()
    assert (periodic.name, periodic.wait_first, periodic.interval()) == ("cloud_machines", True, cloud_machines.TICK)
    monkeypatch.setattr(cloud_machines, "TICK", 42)
    assert periodic.interval() == 42, "TICK is read at each rest"
    with caplog.at_level(logging.ERROR, logger=cloud_machines.log.name):
        periodic.on_error(RuntimeError("HQ is down"))
    assert [record.getMessage() for record in caplog.records] == ["Cloud machines look failed"]
    assert a_failed_pass_records(app, app.state.cloud_machines, periodic, monkeypatch) == ["cloud_machines"]
