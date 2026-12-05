"""Maintenance runs belong to the run of the server's lifespan that started them (backend/maintenance.py `Runs`, #6521).
The way out stops them and waits for each before the store closes, so a run never reaches the database the next start
opens; a run left past the way out's deadline opens no connection to the reopened store (Store.fenced). A run the way out
stopped starts no further step and is finished "Stopped". Both entry points, the schedule and Run now, launch through it.
Synthetic fixtures only: a fresh database per test, and the api fixture's people (backend/tests/helpers/api_app.py)."""

import dataclasses
import threading

import pytest
from fastapi.testclient import TestClient

from backend import lifespan_workers, migrations
from backend import maintenance as M
from backend.app import create_app
from backend.store import StoreClosed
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
