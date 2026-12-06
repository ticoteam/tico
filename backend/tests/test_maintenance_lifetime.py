"""Maintenance runs belong to the run of the server's lifespan that started them (backend/maintenance.py `Runs`, #6521).
The way out stops them and waits for each before the store closes, so a run never reaches the database the next start
opens; a run left past the way out's deadline opens no connection to the reopened store (Store.fenced). A run the way out
stopped starts no further step and is finished "Stopped". Both entry points, the schedule and Run now, launch through it.
Synthetic fixtures only: a fresh database per test, and the api fixture's people (backend/tests/helpers/api_app.py)."""

import dataclasses
import threading
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from backend import lifespan_workers, migrations
from backend import maintenance as M
from backend.app import create_app
from backend.store import Problem, StoreClosed
from backend.tests.helpers.api import api_settings
from backend.tests.helpers.api import get, headers  # noqa: F401  (fixtures and helpers)


def test_the_way_out_ends_a_scheduled_run_before_the_store_closes_and_the_next_start_opens_it(tmp_path, monkeypatch):
    """The release failure (QA's probe on SQLite 3.54.1): the first start's scheduled run was still a thread between
    connections when the next start's migration preflight opened the file read-only, and that start could not write."""
    app = create_app(dataclasses.replace(api_settings(tmp_path), scheduler_enabled=True))
    store = app.state.store
    order = []
    held, way_out = threading.Event(), threading.Event()
    real_execute, real_close, real_shutdown = M._execute, store.close, lifespan_workers.Workers.shutdown

    def execute(*args, **kwargs):
        if held.is_set():
            return real_execute(*args, **kwargs)  # a later run (the second start's schedule) runs as it would
        held.set()
        assert way_out.wait(20), "the first start's way out began"
        real_execute(*args, **kwargs)
        order.append("first run ended")

    async def shutdown(workers):
        way_out.set()
        await real_shutdown(workers)

    def close():
        order.append("store closed")
        real_close()

    def preflight(path):
        order.append("next start's preflight")
        return real_preflight(path)

    real_preflight = migrations.preflight
    monkeypatch.setattr(M, "_execute", execute)
    monkeypatch.setattr(lifespan_workers.Workers, "shutdown", shutdown)
    monkeypatch.setattr(store, "close", close)
    with TestClient(app):
        assert held.wait(20), "the schedule started a Maintenance run"
        assert app.state.maintenance is not None and app.state.maintenance.running(), "the run is this start's"
    monkeypatch.setattr(migrations, "preflight", preflight)
    with TestClient(app):
        with store.transaction() as c:  # the second start writes
            c.execute("UPDATE maintenance_steps SET enabled=enabled")
    assert order[:3] == ["first run ended", "store closed", "next start's preflight"]


def test_a_run_left_past_the_way_outs_deadline_opens_no_connection_to_the_reopened_store(tmp_path, monkeypatch):
    """The way out's deadline cancels the wait for a run that does not end (a model call that hangs); that run's thread
    goes on, and the next start reopens the same store. Run now's run is fenced to the run of the store it started in."""
    app = create_app(api_settings(tmp_path))
    store, auth = app.state.store, app.state.auth
    started, restarted, tried = threading.Event(), threading.Event(), threading.Event()
    outcome = []

    def execute(store, auth, run_id, only=None, **kwargs):
        started.set()
        assert restarted.wait(20), "the next start is up"
        try:
            with store.read() as c:
                c.execute("SELECT 1").fetchone()
            outcome.append("read the reopened store")
        except StoreClosed:
            outcome.append("refused")
        finally:
            tried.set()

    monkeypatch.setattr(M, "_execute", execute)
    monkeypatch.setattr(lifespan_workers, "SHUTDOWN_SECONDS", 0.0)  # the deadline passes at once
    with TestClient(app):
        run, launched = M.run_now(store, auth, "system")
        assert launched and started.wait(20)
    monkeypatch.setattr(lifespan_workers, "SHUTDOWN_SECONDS", 120.0)
    with TestClient(app):
        restarted.set()
        assert tried.wait(20)
        assert outcome == ["refused"]
        with store.read() as c:  # the reopened store serves everyone else
            assert c.execute("SELECT id FROM maintenance_runs WHERE id=?", (run["id"],)).fetchone() is not None


@pytest.fixture
def owned(api):
    """The api app's store and auth with a lifespan's owner of their runs, as the server has while it runs."""
    store, auth = api.app.state.store, api.app.state.auth
    runs = M.own(store)
    yield store, auth, runs
    M.release(store, runs)


def test_a_run_started_once_the_way_out_has_begun_does_not_start_and_is_finished_stopped(owned, monkeypatch):
    store, auth, runs = owned
    launched = []
    monkeypatch.setattr(M, "_execute", lambda *args, **kwargs: launched.append(args))
    runs.stop()
    run, started = M.run_now(store, auth, "human:ana")
    assert started and launched == [] and runs.running() == []
    done = M.get_run(store, run["id"])
    assert (done["finished_at"] is not None, done["ok"], done["result"]) == (True, 0, "Stopped: ServerStopping")
    assert done["steps"] == []


def test_a_live_run_starts_no_further_step_once_the_way_out_has_begun(owned):
    store, auth, _ = owned
    with store.transaction() as c:
        run_id = M._insert(c, "run_now:test", "run_now", None, M.H.now())
    asked = []

    def stopping():
        asked.append(True)
        return len(asked) > 1  # the way out begins while the first step runs

    M._execute(store, auth, run_id, None, stopping=stopping)
    done = M.get_run(store, run_id)
    assert [step["step"] for step in done["steps"]] == [M.ORDER[0]]
    assert (done["ok"], done["result"]) == (0, "Stopped: ServerStopping")


def test_a_run_admitted_before_a_close_and_restart_is_fenced_to_the_run_of_the_store_it_was_admitted_in(tmp_path):
    """The owner takes the store's run when the lifespan makes it, not when a run's thread starts: a launch that loses
    the processor between its admission and its thread across a close and a restart still meets the old run's fence."""
    store = create_app(api_settings(tmp_path)).state.store
    store.initialize()
    runs = M.own(store)
    try:
        store.close()
        store.initialize()  # the next start reopened it before the admitted run's thread asked for a connection
        outcome, tried = [], threading.Event()

        def work():
            try:
                with store.read() as c:
                    c.execute("SELECT 1").fetchone()
                outcome.append("read the reopened store")
            except StoreClosed:
                outcome.append("refused")
            finally:
                tried.set()

        assert runs.launch(store, work)
        assert tried.wait(20) and outcome == ["refused"]
    finally:
        M.release(store, runs)
        store.close()


def test_each_scheduler_pass_runs_fenced_to_the_run_of_the_store_its_lifespan_opened(tmp_path, monkeypatch):
    app = create_app(dataclasses.replace(api_settings(tmp_path), scheduler_enabled=True))
    seen, ticked = [], threading.Event()
    real_tick = M.tick

    def tick(store, auth, at, failures=None):
        seen.append(store.thread_fence())
        ticked.set()
        return real_tick(store, auth, at, failures)

    monkeypatch.setattr(M, "tick", tick)
    with TestClient(app):
        assert ticked.wait(20), "the scheduler made a pass"
        assert seen[0] is not None and seen[0] == app.state.maintenance.epoch


@pytest.mark.parametrize(
    "held_at, released",
    [
        ("before the claim", "in the next start's preflight"),
        ("after the claim", "in the next start's preflight"),
        ("after the claim", "once the next start owns its runs"),
    ],
)
def test_a_scheduler_pass_left_behind_by_the_way_out_never_reaches_the_reopened_store(tmp_path, held_at, released):
    """A scheduler pass (fenced to its lifespan's run of the store, as above) that the way out's deadline left behind,
    held there across the close and released while the next start opens the store: it neither reads nor writes the
    reopened store, and its claimed run is launched neither on a thread of its own nor into the next start's owner."""
    app = create_app(api_settings(tmp_path))
    store, auth = app.state.store, app.state.auth
    store.initialize()
    first = M.own(store)
    ready, release, done = threading.Event(), threading.Event(), threading.Event()
    executed, outcome = [], {}
    real_execute = M._execute

    def execute(store, auth, run_id, *args, **kwargs):
        executed.append(run_id)
        return real_execute(store, auth, run_id, *args, **kwargs)

    def scheduler_pass():
        try:
            with store.fenced(first.epoch):
                if held_at == "after the claim":
                    with store.transaction() as c:
                        outcome["run"] = M._insert(c, "schedule:held", "schedule", None, M.H.now())
                ready.set()  # at its hold point: claimed, when it claims, in the run of the store it started in
                assert release.wait(20), "released"
                if held_at == "before the claim":
                    failures = []
                    outcome["claimed"] = M.tick(store, auth, M.datetime.now(M.timezone.utc), failures)
                    outcome["failures"] = failures
                else:
                    M._start(store, auth, outcome["run"], None, False)
        finally:
            done.set()

    second = None
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(M, "_execute", execute)
        worker = threading.Thread(target=scheduler_pass, daemon=True)
        worker.start()
        assert ready.wait(20), "the pass is at its hold point"
        first.stop()  # the way out: its deadline passes with the pass still held
        M.release(store, first)
        store.close()
        try:
            if released == "in the next start's preflight":
                with migrations.read_only(store.settings.db_path):  # what the next start's preflight holds open
                    release.set()
                    assert done.wait(20)
                store.initialize()
                second = M.own(store)
            else:
                store.initialize()
                second = M.own(store)
                release.set()
                assert done.wait(20)
            assert executed == [] and second.running() == [], "the held pass launched its run"
            if held_at == "before the claim":
                assert outcome == {"claimed": None, "failures": [{"maintenance": "StoreClosed"}]}
            else:
                run = M.get_run(store, outcome["run"])
                assert run["finished_at"] is None and run["steps"] == [], "the old pass wrote to the reopened store"
            with store.transaction() as c:  # the next start writes
                c.execute("UPDATE maintenance_steps SET enabled=enabled")
        finally:
            if second is not None:
                M.release(store, second)
            store.close()


def test_a_run_whose_last_step_was_in_progress_when_the_way_out_began_ends_stopped(owned):
    store, auth, _ = owned
    with store.transaction() as c:
        run_id = M._insert(c, "run_now:test", "run_now", M.ORDER[0], M.H.now())
    asked = []

    def stopping():
        asked.append(True)
        return len(asked) > 1  # asked before its only step (not yet), then at its end (the way out has begun)

    M._execute(store, auth, run_id, M.ORDER[0], stopping=stopping)
    done = M.get_run(store, run_id)
    assert [(step["step"], step["status"]) for step in done["steps"]] == [(M.ORDER[0], "ran")]
    assert (done["ok"], done["result"]) == (0, "Stopped: ServerStopping")


@pytest.mark.parametrize("released", ["in the next start's preflight", "once the next start owns its runs"])
def test_a_run_now_held_after_its_claim_never_reaches_the_reopened_store_or_the_next_starts_owner(
    tmp_path, monkeypatch, released
):
    """Run now belongs to the lifespan that accepted it (#6574). A request thread that loses the processor after its claim
    and receipt commit, past the way out's deadline, and resumes while the next start opens the store: it launches its
    run neither on a thread of its own nor into the next start's owner, and does not read the run back from the reopened
    store. It answers 503, and its Idempotency-Key's receipt still names the run it claimed."""
    app = create_app(api_settings(tmp_path))
    store, auth = app.state.store, app.state.auth
    store.initialize()
    first = M.own(store)
    claimed, release, done = threading.Event(), threading.Event(), threading.Event()
    executed, outcome, caller = [], {}, {}
    real_transaction = store.transaction

    @contextmanager
    def transaction(*args, **kwargs):
        with real_transaction(*args, **kwargs) as c:
            yield c
        if threading.current_thread() is caller.get("thread") and not claimed.is_set():
            claimed.set()  # the claim and its receipt have committed
            assert release.wait(20), "released"

    def manual():
        try:
            outcome["answer"] = M.run_now(store, auth, "human:ana", key="held")
        except Problem as exc:
            outcome["problem"] = (exc.status, exc.code)
        except Exception as exc:
            outcome["raised"] = type(exc).__name__
        finally:
            done.set()

    monkeypatch.setattr(M, "_execute", lambda *args, **kwargs: executed.append(args))
    monkeypatch.setattr(store, "transaction", transaction)
    caller["thread"] = threading.Thread(target=manual, daemon=True)
    caller["thread"].start()
    assert claimed.wait(20), "the request claimed its run"
    first.stop()  # the way out: its deadline passes with the request still held
    M.release(store, first)
    store.close()
    second = None
    try:
        if released == "in the next start's preflight":
            with migrations.read_only(store.settings.db_path):  # what the next start's preflight holds open
                release.set()
                assert done.wait(20)
            store.initialize()
            second = M.own(store)
        else:
            store.initialize()
            second = M.own(store)
            release.set()
            assert done.wait(20)
        assert executed == [] and second.running() == [], "the held request launched its run"
        assert outcome == {"problem": (503, "unavailable")}
        with store.read() as c:
            (run_id,) = c.execute(
                "SELECT maintenance_run_id FROM maintenance_requests WHERE request_key='held'"
            ).fetchone()
        again, started = M.run_now(store, auth, "human:ana", key="held")  # the receipt holds in the next start
        assert (again["id"], started, again["steps"]) == (run_id, False, [])
        assert executed == []
        with store.transaction() as c:  # the next start writes
            c.execute("UPDATE maintenance_steps SET enabled=enabled")
    finally:
        if second is not None:
            M.release(store, second)
        store.close()


@pytest.mark.parametrize("held_in", ["the claim read", "the wait for the step's start write"])
def test_a_step_not_yet_admitted_when_the_way_out_begins_does_not_start(owned, monkeypatch, held_in):
    """A step is admitted by its start write (#6574). The way out beginning while the run's thread waits before that write,
    in the read that checks the run is still its own or for the write lock, keeps the step from starting: no step row,
    its handler never called, and the run ends "Stopped". A step admitted before the way out drains (the test above)."""
    store, auth, runs = owned
    key = M.ORDER[0]
    invoked, holding, release = [], threading.Event(), threading.Event()
    monkeypatch.setitem(M.LIVE, key, lambda c, ctx: invoked.append(ctx["run_id"]) or {"status": "ran"})
    if held_in == "the claim read":
        real_claimed = M._claimed

        def claimed(store, run_id):
            answer = real_claimed(store, run_id)
            holding.set()
            assert release.wait(20), "released"
            return answer

        monkeypatch.setattr(M, "_claimed", claimed)
    else:
        real_transaction, held = store.transaction, []

        @contextmanager
        def transaction(*args, **kwargs):
            if threading.current_thread().name == "maintenance-run" and not held:
                held.append(True)
                holding.set()  # the run's thread is about to wait for the write lock of its step's start
                assert release.wait(20), "released"
            with real_transaction(*args, **kwargs) as c:
                yield c

        monkeypatch.setattr(store, "transaction", transaction)
    run, started = M.run_now(store, auth, "human:ana", step=key)
    assert started and holding.wait(20), "the run's thread is at its hold point"
    runs.stop()
    release.set()
    assert all(ended.wait(20) for ended in runs.running())
    done = M.get_run(store, run["id"])
    assert invoked == [] and done["steps"] == [], "a step started after the way out began"
    assert (done["ok"], done["result"]) == (0, "Stopped: ServerStopping")
