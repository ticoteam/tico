"""Wave 10A: the WAL is copied into the database file outside the writer gate, and a stalled GitHub holds no thread the
database routes share."""

import os
import sqlite3
import threading

import anyio.to_thread
import pytest

from backend import flight
from backend import github_app as G
from backend import store as S
from backend.config import Settings
from backend.tests.helpers.github_app import api, connect, gh, runner_token, turn_token  # noqa: F401 (fixtures)

MB = 1024 * 1024


class Passes:
    """The PASSIVE passes a store's checkpoints make: whether each held the writer gate, and a hold before or after one."""

    def __init__(self):
        self.gated, self.fail = [], False
        self.entered, self.before, self.after = threading.Event(), threading.Event(), threading.Event()
        self.before.set()
        self.after.set()

    def watch(self, s):
        passes, base = self, s.pooled

        class Watched(base):
            def execute(self, statement, *args):
                if statement != "PRAGMA wal_checkpoint(PASSIVE)":
                    return super().execute(statement, *args)
                passes.gated.append(bool(s.writer.queue))
                if passes.fail:
                    raise sqlite3.OperationalError("disk I/O error")
                if not passes.before.is_set():
                    passes.entered.set()
                    assert passes.before.wait(10)
                done = super().execute(statement, *args)
                if not passes.after.is_set():
                    passes.entered.set()
                    assert passes.after.wait(10)
                return done

        s.pooled = Watched


@pytest.fixture
def passes():
    return Passes()


@pytest.fixture
def store(tmp_path, monkeypatch, passes):
    """A store whose WAL starts empty and is looked at after every write."""
    monkeypatch.setattr(S, "WAL_LOOK_SECONDS", 0.0)
    s = S.Store(Settings(db_path=tmp_path / "hub.sqlite"))
    passes.watch(s)
    with s.transaction() as c:
        c.execute("CREATE TABLE w10a(id INTEGER PRIMARY KEY, body BLOB)")
    _settle(s)
    with s.read() as c:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    s._checkpointer = None
    passes.gated.clear()
    yield s
    passes.before.set()
    passes.after.set()
    s.close()


def _settle(s):
    if s._checkpointer is not None:
        s._checkpointer.join(10)
        assert not s._checkpointer.is_alive()


def _write(s, size, row=1):
    with s.transaction() as c:
        c.execute("INSERT OR REPLACE INTO w10a VALUES(?, ?)", (row, os.urandom(size)))


def _frames(s):
    """(frames in the WAL, those already in the database file)"""
    with s.read() as c:
        return tuple(c.execute("PRAGMA wal_checkpoint(NOOP)").fetchone())[1:]


def _wal(s):
    return os.stat(f"{s.settings.db_path}-wal").st_size


def test_a_commit_never_checkpoints_and_a_thread_outside_the_gate_does(store, passes):
    with store.read() as c:
        assert c.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 0
    _write(store, MB)
    assert store._checkpointer is None  # under the threshold
    frames, copied = _frames(store)
    assert frames > 200 and copied == 0

    passes.before.clear()
    _write(store, 5 * MB)
    assert passes.entered.wait(10)
    running = store._checkpointer
    for row in range(2, 6):  # writers commit while the checkpoint is still going, and start no second one
        _write(store, 100, row)
    assert store._checkpointer is running and running.is_alive()
    passes.before.set()
    _settle(store)
    assert passes.gated == [False]
    frames, copied = _frames(store)
    assert frames == copied > 1000
    size = _wal(store)
    _write(store, 100, row=99)
    assert _frames(store)[0] < 100 and _wal(store) == size  # the next write starts the WAL over, in the same file


def test_a_large_file_with_little_left_to_copy_is_left_alone(store, passes):
    _write(store, 5 * MB)
    _settle(store)
    first = store._checkpointer
    _write(store, 100, row=99)
    _settle(store)
    assert store._checkpointer is not first and _wal(store) > S.WAL_CHECKPOINT_BYTES  # it looked
    assert passes.gated == [False]  # and did not copy


def test_writes_beside_every_checkpoint_do_not_grow_the_wal_without_end(store, passes, monkeypatch):
    """A write lands beside each pass, with a short read open: no write ever finds the whole WAL copied and unread."""
    monkeypatch.setattr(S.H, "WAL_SIZE_LIMIT", 8 * MB)
    peak = 0
    for turn in range(12):
        passes.before.clear()
        passes.after.clear()
        _write(store, 5 * MB, row=100 + turn)
        assert passes.entered.wait(10)
        passes.entered.clear()
        with store.read() as c:
            c.execute("BEGIN")
            c.execute("SELECT id FROM w10a").fetchall()
            passes.before.set()
            assert passes.entered.wait(10)
            passes.entered.clear()
            _write(store, 100, turn + 2)
            c.execute("ROLLBACK")
        passes.after.set()
        _settle(store)
        peak = max(peak, _wal(store))
    assert passes.gated == [False, False, False, True] * 6  # writers are held only past the limit
    assert peak < 12 * MB  # 60 MB were written


def test_a_checkpoint_that_keeps_writers_out_is_in_the_flight_record(store, passes, monkeypatch):
    rec = flight.Recorder()
    monkeypatch.setattr(store, "recorder", rec)
    monkeypatch.setattr(flight, "LONG_HOLD_MS", 0)  # every hold is named
    monkeypatch.setattr(S.H, "WAL_SIZE_LIMIT", MB)
    _write(store, 5 * MB)
    _settle(store)
    assert passes.gated == [False, False, True]
    assert not rec.waiting and not rec.holding and not store.writer.queue
    rec.drain()
    assert rec.txns == 2 and rec.hold_max > 0  # the write, and the pass that held the gate
    assert [hold["route"] for hold in rec.long_holds] == [None, "WAL checkpoint"]


def test_a_long_reader_is_neither_waited_for_nor_cut_off(store, passes, monkeypatch):
    """What Litestream does: it holds a read transaction so nobody starts the WAL over under it."""
    monkeypatch.setattr(S.H, "WAL_SIZE_LIMIT", MB)
    _write(store, 100)
    with store.read() as c:
        c.execute("BEGIN")
        before = c.execute("SELECT body FROM w10a WHERE id=1").fetchone()[0]
        _write(store, 5 * MB)
        _settle(store)
        assert passes.gated == [False]  # what a reader holds back is no reason to stop the writers
        frames, copied = _frames(store)
        assert frames > 1000 and copied < 100
        assert c.execute("SELECT body FROM w10a WHERE id=1").fetchone()[0] == before
        c.execute("ROLLBACK")


def test_close_waits_for_a_running_checkpoint_and_leaves_no_thread_or_connection(store, passes):
    passes.before.clear()
    _write(store, 5 * MB)
    assert passes.entered.wait(10)
    running = store._checkpointer
    closing = threading.Thread(target=store.close)
    closing.start()
    closing.join(0.1)
    assert closing.is_alive()
    passes.before.set()
    closing.join(10)
    assert not closing.is_alive() and not running.is_alive() and store.pool == []


def test_a_write_that_ends_as_the_store_closes_starts_no_checkpoint(store, passes, monkeypatch):
    """close() returns between the write leaving the gate and its look at the WAL."""
    look = store._checkpoint_soon

    def closed_first(run):
        store.close()
        look(run)

    monkeypatch.setattr(store, "_checkpoint_soon", closed_first)
    _write(store, 5 * MB)
    assert _wal(store) > S.WAL_CHECKPOINT_BYTES
    assert store._checkpointer is None and passes.gated == [] and store.pool == []


def test_a_failed_checkpoint_is_logged_and_the_next_write_tries_again(store, passes, caplog):
    passes.fail = True
    _write(store, 5 * MB)
    _settle(store)
    assert "WAL checkpoint failed" in caplog.text and _frames(store)[1] == 0
    passes.fail = False
    _write(store, 100)
    _settle(store)
    assert _frames(store)[1] > 1000


def test_a_stalled_github_leaves_the_database_routes_answering(api, gh, monkeypatch):  # noqa: F811
    connect(api)
    runner_token(api, "cpo")
    entered, release, answers, lanes = threading.Semaphore(0), threading.Event(), [], api.app.state.outbound_lanes
    mint = G.GitHubApp.mint_turn

    def stall(self, *args, **kwargs):
        entered.release()
        assert release.wait(10)
        return mint(self, *args, **kwargs)

    monkeypatch.setattr(G.GitHubApp, "mint_turn", stall)

    async def resize(tokens):
        shared = anyio.to_thread.current_default_thread_limiter()
        before, shared.total_tokens = shared.total_tokens, tokens
        return before

    before = api.portal.call(resize, 1)  # one thread for every ordinary route
    calls = [threading.Thread(target=lambda: answers.append(turn_token(api))) for _ in range(3)]
    try:
        for call in calls:
            call.start()
        for _ in calls:
            assert entered.acquire(timeout=10)
        assert {name: lane.borrowed_tokens for name, lane in lanes.items()} == {**dict.fromkeys(lanes, 0), "github": 3}
        assert api.get("/api/v2/github/app", headers={"Authorization": "Bearer owner-test"}).status_code == 200
        assert answers == []
    finally:
        release.set()
        for call in calls:
            call.join(10)
        api.portal.call(resize, before)
    assert [r.status_code for r in answers] == [200] * 3 and all(r.json()["token"] for r in answers)
    assert all(lane.borrowed_tokens == 0 for lane in lanes.values())
