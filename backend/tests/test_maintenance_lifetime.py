"""Maintenance runs belong to the run of the server's lifespan that started them (backend/maintenance.py `Runs`, #6521).
The way out stops them and waits for each before the store closes, so a run never reaches the database the next start
opens; a run left past the way out's deadline opens no connection to the reopened store (Store.fenced). A run the way out
stopped starts no further step and is finished "Stopped". Both entry points, the schedule and Run now, launch through it.
Synthetic fixtures only: a fresh database per test, and the api fixture's people (backend/tests/helpers/api_app.py)."""

import dataclasses
import sqlite3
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
    """A scheduled run claimed before the stop and launched after it (Run now claims nothing once its lifespan's way out
    has begun: test_a_run_now_accepted_by_a_lifespan_that_has_gone_claims_nothing)."""
    store, auth, runs = owned
    launched = []
    monkeypatch.setattr(M, "_execute", lambda *args, **kwargs: launched.append(args))
    with store.transaction() as c:
        run_id = M._insert(c, "schedule:test", "schedule", None, M.H.now())
    runs.stop()
    M._start(store, auth, run_id, None, False)
    assert launched == [] and runs.running() == []
    done = M.get_run(store, run_id)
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


def test_run_now_takes_the_lifespan_that_accepted_the_request_from_its_lifespan_state(api, monkeypatch):
    """The route passes Run now the owner in the request's lifespan state, which the server copies into each request as
    it arrives (#6574): a request delayed before its handler runs still belongs to the lifespan that accepted it."""
    seen = []
    real_run_now = M.run_now

    def run_now(*args, **kwargs):
        seen.append(kwargs.get("runs"))
        return real_run_now(*args, **kwargs)

    monkeypatch.setattr(M, "run_now", run_now)
    monkeypatch.setattr(M, "_execute", lambda *args, **kwargs: None)
    newer = M.own(api.app.state.store)  # a newer owner, as Run now would pick by the time a delayed handler runs
    try:
        response = api.post("/api/v2/maintenance/run", json={}, headers=headers("ana-test"))
    finally:
        M.release(api.app.state.store, newer)
    assert response.status_code == 200, response.text
    assert seen == [api.app.state.maintenance] and seen[0] is not None


@pytest.mark.parametrize(
    "resumed", ["once the way out has begun", "in the next start's preflight", "once the next start owns its runs"]
)
def test_a_run_now_accepted_by_a_lifespan_that_has_gone_claims_nothing(tmp_path, monkeypatch, resumed):
    """A request accepted by one lifespan (its owner taken as it arrived) whose handler reaches Run now only after that
    lifespan's way out began, or after the next start reopened the store: nothing is claimed, no receipt written, nothing
    launched into the next start's owner or onto a thread of its own. It answers 503, and the key is free to use again."""
    app = create_app(api_settings(tmp_path))
    store, auth = app.state.store, app.state.auth
    store.initialize()
    accepted = M.own(store)  # the request arrived while this lifespan ran
    executed, second = [], None
    monkeypatch.setattr(M, "_execute", lambda *args, **kwargs: executed.append(args))
    accepted.stop()

    def late():
        with pytest.raises(Problem) as refused:
            M.run_now(store, auth, "human:ana", key="late", runs=accepted)
        assert (refused.value.status, refused.value.code) == (503, "unavailable")

    try:
        if resumed == "once the way out has begun":
            late()
        else:
            M.release(store, accepted)
            store.close()
            if resumed == "in the next start's preflight":
                with migrations.read_only(store.settings.db_path):  # what the next start's preflight holds open
                    late()
                store.initialize()
                second = M.own(store)
            else:
                store.initialize()
                second = M.own(store)
                late()
        assert executed == [] and (second is None or second.running() == [])
        with store.read() as c:
            assert c.execute("SELECT COUNT(*) FROM maintenance_runs").fetchone()[0] == 0, "a run was claimed"
            assert c.execute("SELECT COUNT(*) FROM maintenance_requests").fetchone()[0] == 0, "a receipt was written"
    finally:
        if second is not None:
            M.release(store, second)
        M.release(store, accepted)
        store.close()


def test_a_step_admitted_just_before_the_way_out_runs_and_the_drain_waits_for_it(owned, monkeypatch):
    """Admission is the stop check made inside the step's start write (#6574). The way out beginning right after that
    check, before the row is written: the step was admitted, so it writes its row and runs once, its run stays among
    those the way out's drain waits for until it ends, and the run ends "Stopped"."""
    store, auth, runs = owned
    key = M.ORDER[0]
    invoked, running, finish, checked = [], threading.Event(), threading.Event(), threading.Event()

    def step(c, ctx):
        invoked.append(ctx["run_id"])
        running.set()
        assert finish.wait(20), "finished"
        return {"status": "ran"}

    class StopRightAfterTheCheck(threading.Event):
        def is_set(self):
            answer = super().is_set()
            if threading.current_thread().name == "maintenance-run" and not checked.is_set():
                checked.set()
                runs.stop()  # the way out begins between the admission check and the start write
            return answer

    monkeypatch.setitem(M.LIVE, key, step)
    monkeypatch.setattr(runs, "stopping", StopRightAfterTheCheck())
    run, started = M.run_now(store, auth, "human:ana", step=key)
    assert started and running.wait(20), "the admitted step runs"
    pending = runs.running()
    assert len(pending) == 1 and not pending[0].is_set(), "the drain waits for the admitted step"
    finish.set()
    assert pending[0].wait(20)
    done = M.get_run(store, run["id"])
    assert len(invoked) == 1 and [(s["step"], s["status"]) for s in done["steps"]] == [(key, "ran")]
    assert (done["ok"], done["result"]) == (0, "Stopped: ServerStopping")


def _restart(store, first):
    """The way out of the lifespan that owns `first`, then the next start in the same process: it reopens the store and
    owns its runs (backend/app.py `_lifespan`)."""
    first.stop()
    M.release(store, first)
    store.close()
    store.initialize()
    return M.own(store)


def test_a_scheduled_run_claimed_but_never_launched_before_a_restart_is_ended_at_the_next_start(tmp_path, monkeypatch):
    """A scheduler pass that committed its claim and lost its launch to the way out (its owner was stopping, or the
    store closed) leaves a run no worker will ever finish. Its pass was fenced to the run of the store it claimed in, so
    nothing can write to it now: the next start ends it then, rather than after the 30-minute heartbeat recovery, and
    the schedule runs again in the same bucket."""
    app = create_app(api_settings(tmp_path))
    store, auth = app.state.store, app.state.auth
    store.initialize()
    first = M.own(store)
    second = None
    try:
        at = M.datetime.now(M.timezone.utc)  # both passes in the same bucket
        with monkeypatch.context() as patched:
            patched.setattr(M, "_start", lambda *args, **kwargs: None)  # the launch the way out took from it
            with store.fenced(first.epoch):  # a scheduler pass (backend/app.py fences each one)
                claimed = M.tick(store, auth, at)
        assert claimed is not None, "the pass claimed a run"
        second = _restart(store, first)
        run = M.get_run(store, claimed)
        assert run["finished_at"] is not None and run["result"] == "abandoned", "the next start ended the claim"
        with store.read() as c:
            assert M.live_run(c, M.H.now()) is None
        with monkeypatch.context() as patched:
            patched.setattr(M, "_start", lambda *args, **kwargs: None)
            with store.fenced(second.epoch):
                again = M.tick(store, auth, at)
        assert again is not None and again != claimed, "the schedule runs again in the same bucket"
    finally:
        if second is not None:
            M.release(store, second)
        store.close()


def test_a_run_now_claimed_on_an_unfenced_thread_is_left_to_its_worker_at_the_next_start(tmp_path, monkeypatch):
    """Only a claim made under a lifespan's fence is known dead after a restart. A run claimed outside any (a script, a
    test) runs on a thread of its own that the restart does not stop, so the next start leaves it to that worker."""
    app = create_app(api_settings(tmp_path))
    store, auth = app.state.store, app.state.auth
    store.initialize()
    first = M.own(store)
    second = None
    try:
        M.release(store, first)  # outside any lifespan: its run would have a thread of its own
        with monkeypatch.context() as patched:
            patched.setattr(M, "_start", lambda *args, **kwargs: None)  # that thread is still at work
            run, started = M.run_now(store, auth, "user:test", key="unfenced")
        assert started
        second = _restart(store, first)
        assert M.get_run(store, run["id"])["finished_at"] is None, "the next start ended a run another worker holds"
    finally:
        if second is not None:
            M.release(store, second)
        store.close()


def test_a_run_now_claimed_but_never_launched_before_a_restart_does_not_hold_the_next_run_now(tmp_path, monkeypatch):
    """Run now claims under its lifespan's fence (#6574). One whose claim committed but whose launch never happened (it
    answered 503 once the store closed) is ended at the next start: a Run now there with a new Idempotency-Key starts
    a run of its own instead of joining the dead one, and the first key's receipt still names the run it claimed."""
    app = create_app(api_settings(tmp_path))
    store, auth = app.state.store, app.state.auth
    store.initialize()
    first = M.own(store)
    second = None
    try:
        with monkeypatch.context() as patched:
            patched.setattr(M, "_start", lambda *args, **kwargs: None)  # the launch it lost
            held, started = M.run_now(store, auth, "human:ana", key="before", runs=first)
        assert started
        second = _restart(store, first)
        assert M.get_run(store, held["id"])["result"] == "abandoned", "the next start ended the claim"
        with monkeypatch.context() as patched:
            patched.setattr(M, "_start", lambda *args, **kwargs: None)
            fresh, started = M.run_now(store, auth, "human:ana", key="after", runs=second)
            again, repeated = M.run_now(store, auth, "human:ana", key="before", runs=second)
        assert started and fresh["id"] != held["id"], "a new Run now starts its own run"
        assert (again["id"], repeated) == (held["id"], False), "the first key's receipt names the run it claimed"
    finally:
        if second is not None:
            M.release(store, second)
        store.close()


def test_a_claim_admitted_to_the_write_gate_before_a_restart_does_not_commit_after_it(tmp_path, monkeypatch):
    """A scheduler pass admitted to the store's write gate with its connection checked out, but not yet at BEGIN, when
    the way out closes the store (the fence is checked at checkout only). Held there while the next start reopens the
    store and owns its runs, finding nothing to end: when it resumes, its claim is refused before it commits, so no run
    is left that looks live, and a fresh Run now starts its own."""
    from backend import flight

    app = create_app(api_settings(tmp_path))
    store, auth = app.state.store, app.state.auth
    store.initialize()
    first = M.own(store)
    checked_out, release, done = threading.Event(), threading.Event(), threading.Event()
    outcome, caller = {}, {}
    real_begin = flight.begin

    def begin(conn, recorder=None, *, gate=None, checkout=None):
        if threading.current_thread() is not caller.get("thread") or checked_out.is_set() or checkout is None:
            return real_begin(conn, recorder, gate=gate, checkout=checkout)
        borrowed = []

        def held_checkout():
            borrowed.append(checkout())
            checked_out.set()  # the gate admitted it and its connection is out; BEGIN IMMEDIATE has not run
            assert release.wait(20), "released"
            return borrowed[0]

        return real_begin(conn, recorder, gate=gate, checkout=held_checkout)

    def scheduler_pass():
        try:
            failures = []
            with store.fenced(first.epoch):
                outcome["claimed"] = M.tick(store, auth, M.datetime.now(M.timezone.utc), failures)
            outcome["failures"] = failures
        finally:
            done.set()

    second = None
    with monkeypatch.context() as patched:
        patched.setattr(flight, "begin", begin)
        patched.setattr(M, "_complete_updates", lambda store: None)  # the pass's first write is its claim
        patched.setattr(M, "_start", lambda *args, **kwargs: None)
        caller["thread"] = threading.Thread(target=scheduler_pass, daemon=True)
        caller["thread"].start()
        try:
            assert checked_out.wait(20), "the pass holds the write gate and a connection"
            first.stop()
            M.release(store, first)
            store.close()
            store.initialize()
            second = M.own(store)  # the next start: nothing to end yet
            release.set()
            assert done.wait(20)
            assert outcome == {"claimed": None, "failures": [{"maintenance": "StoreClosed"}]}
            with store.read() as c:
                assert M.live_run(c, M.H.now()) is None, "the late claim committed"
            fresh, started = M.run_now(store, auth, "human:ana", key="fresh", runs=second)
            assert started, "a fresh Run now joined the late claim"
        finally:
            release.set()
            if second is not None:
                M.release(store, second)
            store.close()


def test_a_claim_the_next_start_could_not_end_is_ended_by_the_start_after(tmp_path, monkeypatch):
    """The next start's write that ends an earlier start's claims fails (the database is busy): it keeps them, and the
    start after ends them, well within the heartbeat window."""
    app = create_app(api_settings(tmp_path))
    store, auth = app.state.store, app.state.auth
    store.initialize()
    first = M.own(store)
    second = third = None
    try:
        with monkeypatch.context() as patched:
            patched.setattr(M, "_start", lambda *args, **kwargs: None)
            with store.fenced(first.epoch):
                claimed = M.tick(store, auth, M.datetime.now(M.timezone.utc))
        assert claimed is not None
        with monkeypatch.context() as patched:

            def busy(*args, **kwargs):
                raise sqlite3.OperationalError("database is locked")

            patched.setattr(store, "transaction", busy)
            second = _restart(store, first)
        assert M.get_run(store, claimed)["finished_at"] is None, "the failed write ended it"
        third = _restart(store, second)
        assert M.get_run(store, claimed)["result"] == "abandoned", "the start after ended it"
    finally:
        for runs in (second, third):
            if runs is not None:
                M.release(store, runs)
        store.close()


@pytest.mark.parametrize("step, status", [("update", "pending"), ("suggest", "failed")])
def test_a_run_that_admitted_a_step_is_left_to_recovery_at_the_next_start(tmp_path, monkeypatch, step, status):
    """A claim whose worker had admitted a step is not ended at the next start. A pending Update's queue can still
    complete its row; a Suggest that sent its request and recorded a failure must not be sent again by a replacement in
    the same bucket. The slot stays held until heartbeat recovery, as before."""
    app = create_app(api_settings(tmp_path))
    store, auth = app.state.store, app.state.auth
    store.initialize()
    first = M.own(store)
    second = None
    try:
        with monkeypatch.context() as patched:
            patched.setattr(M, "_start", lambda *args, **kwargs: None)
            with store.fenced(first.epoch):
                claimed = M.tick(store, auth, M.datetime.now(M.timezone.utc))
        assert claimed is not None
        with store.transaction() as c:
            c.execute(
                "INSERT INTO maintenance_run_steps(id,maintenance_run_id,step,status,reason,started_at,details) "
                "VALUES(?,?,?,?,'',?,'{}')",
                (M.H.new_id(), claimed, step, status, M.H.now()),
            )
        second = _restart(store, first)
        run = M.get_run(store, claimed)
        assert run["finished_at"] is None and [s["status"] for s in run["steps"]] == [status]
    finally:
        if second is not None:
            M.release(store, second)
        store.close()
