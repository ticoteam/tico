"""Pooled reads (backend/store.py Store.read): reused, rolled back, and never carrying a caller's state."""

import gc
import json
import os
import sqlite3
import weakref
from contextlib import ExitStack, closing, contextmanager

import pytest

from backend.config import Settings
from backend.credentials import Vault
from backend.store import Store
from backend import read_cache
from backend.sql import schema_columns


def store(tmp_path):
    """A store on a file of its own small schema: a file that already has tables is not given the baseline."""
    path = tmp_path / "hub.sqlite"
    with closing(sqlite3.connect(path)) as c:
        c.execute("CREATE TABLE t(x)")
        c.execute("INSERT INTO t VALUES(1)")
        c.commit()
    return Store(Settings(db_path=path))


def test_reads_reuse_a_connection_left_clean(tmp_path):
    s = store(tmp_path)
    with s.read() as first:
        first.execute("BEGIN")
        assert read_cache.rows(first, "SELECT x FROM t")[0][0] == 1
        enriched = read_cache.value(first, ("synthetic",), lambda: {"allowed": ["ana"]})
        enriched["allowed"].append("ben")
        assert read_cache.value(first, ("synthetic",), lambda: {}) == {"allowed": ["ana"]}
        first.execute("UPDATE t SET x=2")
        assert read_cache.rows(first, "SELECT x FROM t")[0][0] == 2
        first.rollback()
        first.execute("BEGIN")
        assert read_cache.rows(first, "SELECT x FROM t")[0][0] == 1
        first.commit()
        with s.transaction() as writer:
            writer.execute("UPDATE t SET x=3")
        first.execute("BEGIN")
        assert read_cache.rows(first, "SELECT x FROM t")[0][0] == 3
    with s.read() as second:
        assert second is first and not second.in_transaction
        assert second.execute("SELECT x FROM t").fetchone()["x"] == 3
        assert second.read_cache == {}


def test_after_a_burst_a_read_takes_a_connection_that_kept_its_page_cache(tmp_path, monkeypatch):
    """Past POOL_WARM idle, a connection given back hands back its page cache. The next read takes a warm one, not the
    cold one given back last, and giving it back again keeps its cache: the warm ones stay the working set."""
    from backend import store as store_module

    s = store(tmp_path)
    given = []
    give = s._give
    monkeypatch.setattr(s, "_give", lambda c: (given.append(c), give(c)))
    with ExitStack() as burst:
        for _ in range(store_module.POOL_WARM + 4):
            burst.enter_context(s.read())
    warm = set(given[: store_module.POOL_WARM])
    with s.read() as first:
        pass
    with s.read() as second:
        pass
    assert first in warm and second is first
    assert sum(1 for c in s.pool if c.pool_warm) == store_module.POOL_WARM


def test_each_connections_page_cache_is_configurable(tmp_path, monkeypatch):
    monkeypatch.delenv("TICO_SQLITE_CACHE_MIB", raising=False)
    s = store(tmp_path)
    with s.read() as c:
        assert c.execute("PRAGMA cache_size").fetchone()[0] == -8 * 1024
    for value, mib in (("2", 2), ("junk", 8)):
        monkeypatch.setenv("TICO_SQLITE_CACHE_MIB", value)
        s.retire_pool()
        with s.read() as c:
            assert c.execute("PRAGMA cache_size").fetchone()[0] == -mib * 1024


def test_transaction_control_with_a_semicolon_clears_the_reads(tmp_path):
    s = store(tmp_path)
    with s.read() as c:
        c.execute("BEGIN;")
        assert read_cache.rows(c, "SELECT x FROM t")[0][0] == 1
        c.execute("ROLLBACK;")
        assert c.read_cache == {}


def test_a_connection_a_caller_changed_is_not_reused(tmp_path):
    s = store(tmp_path)
    with s.read() as first:
        first.create_function("who", 0, lambda: "ana")
    with s.read() as second:
        assert second is not first
        assert second.execute("SELECT count(*) FROM pragma_function_list WHERE name='who'").fetchone()[0] == 0


def test_a_handler_authorizer_or_function_cleared_again_keeps_the_connection_and_one_left_on_closes_it(tmp_path):
    """A caller's own progress handler, authorizer or function, cleared before its read ends, leaves a connection the
    next read reuses (a heartbeat or a claimed job must not throw away a warm connection); one still installed, or one
    whose clearing SQLite refused, closes the connection, so nothing of a caller's reaches another caller's read."""
    s = store(tmp_path)
    with s.read() as first:
        first.set_progress_handler(lambda: 0, 1000)
        first.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        first.create_function("who", 0, lambda: "ana")
        assert first.execute("SELECT who() FROM t").fetchone()[0] == "ana"
        first.create_function("WHO", 0, None)  # function names are case-insensitive
        first.set_authorizer(None)
        first.set_progress_handler(None, 0)
    with s.read() as again:
        assert again is first
    for install in (
        lambda c: c.set_progress_handler(lambda: 0, 1000),
        lambda c: c.set_authorizer(lambda *_: sqlite3.SQLITE_OK),
        lambda c: c.create_function("who", 0, lambda: "ana"),
    ):
        with s.read() as left:
            install(left)
        with s.read() as after:
            assert after is not left
            assert after.execute("SELECT count(*) FROM pragma_function_list WHERE name='who'").fetchone()[0] == 0
    with s.read() as busy:
        busy.execute("INSERT INTO t VALUES(2)")
        busy.create_function("who", 0, lambda: "ana")
        running = busy.execute("SELECT who() FROM t")
        running.fetchone()
        with pytest.raises(sqlite3.OperationalError):
            busy.create_function("who", 0, None)  # a statement still runs it
        running.close()
    with s.read() as after:
        assert after is not busy


def test_a_replaced_database_file_drops_the_pool(tmp_path):
    s = store(tmp_path)
    with s.read() as first:
        assert schema_columns(first, s.settings.db_path).get("t") == ("x",)
    copy = tmp_path / "copy.sqlite"
    with closing(sqlite3.connect(copy)) as replacement:
        replacement.execute("CREATE TABLE t(y)")  # same schema version, different file/columns
        replacement.commit()
    os.replace(copy, s.settings.db_path)
    with s.read() as second:
        assert second is not first
        assert schema_columns(second, s.settings.db_path).get("t") == ("y",)


def test_failed_writer_releases_admission_and_rolls_back(tmp_path, monkeypatch):
    import pytest

    s = store(tmp_path)
    take = s._take

    def unavailable():
        raise sqlite3.OperationalError("synthetic connection failure")

    monkeypatch.setattr(s, "_take", unavailable)
    with pytest.raises(sqlite3.OperationalError):
        with s.transaction():
            raise AssertionError("unreachable")
    monkeypatch.setattr(s, "_take", take)
    with pytest.raises(KeyboardInterrupt):
        with s.transaction() as c:
            c.execute("UPDATE t SET x=2")
            raise KeyboardInterrupt
    # Failed BEGIN must release admission too, including when SQLite's writer belongs to another process.
    holder = sqlite3.connect(s.settings.db_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    borrowed = []

    def no_wait():
        c = take()
        borrowed.append((c, c.execute("PRAGMA busy_timeout").fetchone()[0]))
        c.execute("PRAGMA busy_timeout=0")
        return c

    monkeypatch.setattr(s, "_take", no_wait)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            with s.transaction():
                raise AssertionError("unreachable")
    finally:
        holder.rollback()
        holder.close()
        for c, timeout in borrowed:
            c.execute(f"PRAGMA busy_timeout={timeout}")
        monkeypatch.setattr(s, "_take", take)
    # Neither an acquisition failure nor an interrupted transaction can strand the next writer.
    with s.transaction() as c:
        assert c.execute("SELECT x FROM t").fetchone()[0] == 1
        assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 10000
        c.execute("UPDATE t SET x=3")


def test_writer_fifo_timeout_and_canceled_waiter_keep_the_next_writer_live(monkeypatch):
    from collections import deque
    from queue import Queue
    import threading
    import pytest
    from backend.store import WriterGate
    from backend import store as store_module

    arrivals, acquired = Queue(), Queue()

    class ObservedQueue(deque):
        def append(self, event):
            super().append(event)
            arrivals.put(event)

    gate = WriterGate()
    gate.queue = ObservedQueue()
    gate.acquire()
    arrivals.get(timeout=5)
    release = threading.Event()
    failures = []

    def write(name):
        try:
            gate.acquire()
            try:
                acquired.put(name)
                if name == "request":
                    assert release.wait(5)
            finally:
                gate.release()
        except BaseException as exc:
            failures.append(exc)

    request = threading.Thread(target=write, args=("request",), daemon=True)
    scheduler = threading.Thread(target=write, args=("scheduler",), daemon=True)
    try:
        request.start()
        arrivals.get(timeout=5)
        scheduler.start()
        arrivals.get(timeout=5)
    finally:
        gate.release()
    try:
        assert acquired.get(timeout=5) == "request"
        # The next scheduler tick must remain asleep until the already queued request finishes.
        assert acquired.empty()
    finally:
        release.set()
        request.join(5)
        scheduler.join(5)
    assert not request.is_alive() and not scheduler.is_alive() and not failures
    assert acquired.get(timeout=5) == "scheduler" and not gate.queue

    # Timeout and cancellation remove only their own waiter; the live holder retains admission.
    gate.acquire()
    holder = gate.queue[0]
    gate.timeout = 0
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        gate.acquire()
    assert list(gate.queue) == [holder]

    class Canceled:
        def wait(self, timeout):
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(store_module.threading, "Event", Canceled)
        with pytest.raises(KeyboardInterrupt):
            gate.acquire()
    assert list(gate.queue) == [holder]
    gate.release()
    gate.acquire()
    gate.release()
    assert not gate.queue


@pytest.mark.parametrize("recording", [False, True])
@pytest.mark.parametrize("error", [sqlite3.OperationalError, KeyboardInterrupt])
def test_provenance_initialization_failure_releases_writer(tmp_path, monkeypatch, recording, error):
    from backend import flight, provenance_clock

    s = store(tmp_path)
    rec = flight.Recorder() if recording else None
    s.recorder = rec
    monkeypatch.setattr(flight, "ACTIVE", None)
    original = provenance_clock.current
    borrowed = []

    def fail_once(c):
        assert c.in_transaction and len(s.writer.queue) == 1
        if rec:
            assert len(rec.holding) == 1
        borrowed.append(c)
        c.execute("UPDATE t SET x=2")
        monkeypatch.setattr(provenance_clock, "current", original)
        raise error("synthetic provenance failure")

    monkeypatch.setattr(provenance_clock, "current", fail_once)
    with pytest.raises(error, match="synthetic provenance failure"):
        with s.transaction():
            pytest.fail("initialization must fail before yielding")
    assert len(borrowed) == 1 and not borrowed[0].in_transaction
    assert not s.writer.queue
    if rec:
        assert not rec.holding and not rec.waiting
    with s.transaction() as c:
        assert c.execute("SELECT x FROM t").fetchone()[0] == 1
        c.execute("UPDATE t SET x=3")
    assert not s.writer.queue


def test_test_databases_skip_the_disk_sync_and_servers_keep_theirs(tmp_path, monkeypatch):
    from backend import hubdb as H

    sync = lambda c: c.execute("PRAGMA synchronous").fetchone()[0]  # 0 OFF, 1 NORMAL, 2 FULL
    s = store(tmp_path)
    assert os.environ["TICO_SQLITE_SYNC"] == "off"
    with s.transaction() as c:
        assert sync(c) == 0
    hub = H.connect(tmp_path / "hub.db")
    assert sync(hub) == 0
    hub.close()
    monkeypatch.delenv("TICO_SQLITE_SYNC")
    other = Store(Settings(db_path=tmp_path / "hub.sqlite"))
    with other.transaction() as c:
        assert sync(c) == 1
    other.close()
    hub = H.connect(tmp_path / "hub.db")
    assert sync(hub) == 1
    hub.close()


def test_a_durable_transaction_is_fully_synced_and_its_connection_goes_back_at_the_default(tmp_path, monkeypatch):
    """A money write's commit reaches the disk (FULL) and the pooled connection is not left at FULL, whether the
    transaction commits, its body fails, or BEGIN itself fails after the connection was taken."""
    from backend import flight
    from backend import hubdb as H

    sync = lambda c: c.execute("PRAGMA synchronous").fetchone()[0]  # 0 OFF, 1 NORMAL, 2 FULL
    s = store(tmp_path)
    default = {"OFF": 0, "NORMAL": 1}[H.synchronous("NORMAL")]
    with s.transaction(durable=True) as c:
        assert sync(c) == 2
        c.execute("INSERT INTO t VALUES(2)")
    with pytest.raises(RuntimeError):
        with s.transaction(durable=True) as c:
            assert sync(c) == 2
            c.execute("INSERT INTO t VALUES(3)")
            raise RuntimeError("the body failed")
    real_begin = flight.begin

    def begin_refused(conn, recorder=None, *, gate=None, checkout=None):
        checkout()  # the connection is taken, then BEGIN is refused
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(flight, "begin", begin_refused)
    with pytest.raises(sqlite3.OperationalError):
        with s.transaction(durable=True):
            pass
    monkeypatch.setattr(flight, "begin", real_begin)
    with s.transaction() as c:
        assert sync(c) == default  # an ordinary transaction is never durable
    assert s.pool and all(sync(p) == default for p in s.pool)
    with s.read() as c:
        assert [r[0] for r in c.execute("SELECT x FROM t ORDER BY x")] == [1, 2]


def test_sweep_deltas_drops_a_finished_runs_text_pieces_after_a_day_only(tmp_path):
    from backend.store import H, sweep_deltas

    s = store(tmp_path)
    now = H.now()
    day, hours = (lambda n: H.shift(now, days=-n)), (lambda n: H.shift(now, hours=-n))
    # (created, finished, final_text, final message?, job state): what a run's pieces are kept beside
    runs = {
        "a-old": (day(4), day(3), "", True, None),  # finished 3 days ago, its final message holds the text
        "b-recent": (day(3), hours(12), "", True, None),  # a long run finished 12 hours ago: a day has not passed
        "c-open": (day(3), None, "", False, None),  # still running
        "d-no-final": (day(4), day(3), "", False, None),  # only a partial message: its text is not whole anywhere
        "e-review": (day(4), day(3), "", True, "uncertain"),  # held for review: the card and auto_reconcile read it
        "f-final-text": (day(4), day(3), "Hello", False, None),  # no message, but attempts.final_text holds the reply
    }
    with s.transaction() as c:
        c.execute("CREATE TABLE attempts(id TEXT PRIMARY KEY, created_at TEXT, finished_at TEXT, final_text TEXT)")
        c.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY, attempt_id TEXT, state TEXT)")
        c.execute(
            "CREATE TABLE attempt_events(id INTEGER PRIMARY KEY, attempt_id TEXT, seq INTEGER, kind TEXT, "
            "payload TEXT, created_at TEXT, UNIQUE(attempt_id,seq))"
        )
        c.execute("CREATE TABLE registry_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        for aid, (created, finished, final_text, final_msg, job) in runs.items():
            c.execute("INSERT INTO attempts VALUES(?,?,?,?)", (aid, created, finished, final_text))
            if job:
                c.execute("INSERT INTO jobs VALUES(?,?,?)", ("job-" + aid, aid, job))
            events = [
                (1, "delta", '{"text":"Hel","delta_kind":"text"}'),
                (2, "delta", '{"text":"lo"}'),
                (3, "delta", '{"text":"hm","delta_kind":"thought"}'),
                (4, "message", '{"text":"Hello","final":true}' if final_msg else '{"text":"Hel"}'),
                (5, "tool", '{"tool":"x"}'),
            ]
            for seq, kind, payload in events:
                c.execute(
                    "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES(?,?,?,?,?)",
                    (aid, seq, kind, payload, created),
                )
    assert sweep_deltas(s, now, batch=1) == 4  # batch=1: found one row at a time, the pass still drains
    with s.read() as c:
        left = {(r[0], r[1]) for r in c.execute("SELECT attempt_id,seq FROM attempt_events")}
    everything = {(a, n) for a in runs for n in range(1, 6)}
    # Only a-old and f-final-text lose their two text pieces; the thought, the message and the tool all stay.
    assert left == everything - {("a-old", 1), ("a-old", 2), ("f-final-text", 1), ("f-final-text", 2)}
    assert sweep_deltas(s, now) == 0, "the mark moved past what was swept"


def test_a_run_the_sweeps_passed_before_it_could_go_is_swept_once_it_can(tmp_path):
    # Before: the creation-order walk passed a run still running or held for review for good, so its text pieces and
    # token rows were never swept. Now it waits beside the mark and goes once finished, settled and out of review.
    from backend.store import H, sweep_deltas, sweep_tokens

    s = store(tmp_path)
    now = H.now()
    day = lambda n, at=now: H.shift(at, days=-n)
    runs = {  # (created, finished, job state)
        "late": (day(9), None, None),  # still running when both walks pass it
        "review": (day(9), day(8), "uncertain"),  # finished, but held for review
        "stale": (day(40), None, None),  # begun more than SWEEP_WAITING_DAYS ago: let go, its rows stay
    }
    with s.transaction() as c:
        c.execute(
            "CREATE TABLE attempts(id TEXT PRIMARY KEY, created_at TEXT, finished_at TEXT, final_text TEXT, "
            "settled_at TEXT, input_tokens INTEGER, usage_reason TEXT)"
        )
        c.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY, attempt_id TEXT, state TEXT)")
        c.execute(
            "CREATE TABLE attempt_events(id INTEGER PRIMARY KEY, attempt_id TEXT, seq INTEGER, kind TEXT, "
            "payload TEXT, created_at TEXT, UNIQUE(attempt_id,seq))"
        )
        c.execute("CREATE TABLE registry_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        for aid, (created, finished, job) in runs.items():
            settled = (finished, 100) if finished else (None, None)
            c.execute("INSERT INTO attempts VALUES(?,?,?,'Hi',?,?,NULL)", (aid, created, finished, *settled))
            if job:
                c.execute("INSERT INTO jobs VALUES(?,?,?)", ("job-" + aid, aid, job))
            for seq, kind in ((1, "delta"), (2, "tokens"), (3, "tool")):
                c.execute(
                    "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES(?,?,?,'{}',?)",
                    (aid, seq, kind, created),
                )

    def left():
        with s.read() as c:
            return {(r[0], r[1]) for r in c.execute("SELECT attempt_id,kind FROM attempt_events WHERE kind<>'tool'")}

    def waiting(key):
        with s.read() as c:
            return {
                i
                for _, i in json.loads(
                    c.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()[0]
                )
            }

    everything = {(a, k) for a in runs for k in ("delta", "tokens")}
    assert (sweep_deltas(s, now), sweep_tokens(s, now)) == (0, 0)
    assert waiting("delta-sweep-mark-waiting") == waiting("tokens-sweep-mark-waiting") == {"late", "review"}
    with s.transaction() as c:
        c.execute("UPDATE jobs SET state='done'")
        c.execute("UPDATE attempts SET finished_at=?,settled_at=?,input_tokens=5 WHERE id='late'", (now, now))
    assert (sweep_deltas(s, now), sweep_tokens(s, now)) == (1, 1)  # review now; late finished inside both retentions
    assert left() == everything - {("review", "delta"), ("review", "tokens")}
    later = H.shift(now, days=8)
    assert (sweep_deltas(s, later), sweep_tokens(s, later)) == (1, 1)
    assert left() == {("stale", "delta"), ("stale", "tokens")}
    assert waiting("delta-sweep-mark-waiting") == waiting("tokens-sweep-mark-waiting") == set()
    assert (sweep_deltas(s, later), sweep_tokens(s, later)) == (0, 0)


def test_sweep_events_lets_waiting_saves_in_once_a_write_has_held_the_lock_long_enough(tmp_path, monkeypatch):
    """Every save waits while one of its writes holds the lock, so each write is bounded by time: with none left after
    the first few rows it commits, and the pass goes on in the next one."""
    from backend import store as store_module
    from backend.store import EVENT_NOISE_ACTIONS, H, sweep_events

    s = store(tmp_path)
    old = H.shift(H.now(), days=-400)
    with s.transaction() as c:
        c.execute("CREATE TABLE events(id TEXT PRIMARY KEY, created_at TEXT, action TEXT)")
        c.execute("CREATE INDEX events_action_created_id ON events(action, created_at, id)")
        c.execute("CREATE TABLE registry_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        c.executemany("INSERT INTO events VALUES(?,?,?)", [(str(n), old, EVENT_NOISE_ACTIONS[0]) for n in range(450)])
    left, transaction = [450], s.transaction

    @contextmanager
    def counted(*args, **kwargs):
        with transaction(*args, **kwargs) as c:
            yield c
            left.append(c.execute("SELECT count(*) FROM events").fetchone()[0])

    monkeypatch.setattr(s, "transaction", counted)
    monkeypatch.setattr(store_module, "SWEEP_HOLD", 0)
    assert sweep_events(s) == 450 and left[-1] == 0
    assert max(before - after for before, after in zip(left, left[1:], strict=False)) <= store_module.SWEEP_STEP


def test_a_clean_up_rests_after_each_write_with_the_lock_free(tmp_path, monkeypatch):
    """The backup checkpoints between a clean-up's writes, or the pages they changed pile up into one long checkpoint."""
    from backend import store as store_module
    from backend.store import delete_rows

    s = store(tmp_path)
    with s.transaction() as c:
        c.execute("CREATE TABLE old(id INTEGER PRIMARY KEY)")
        c.execute("CREATE TABLE saved(left_over INTEGER)")
        c.executemany("INSERT INTO old VALUES(?)", [(n,) for n in range(25)])
    rests = []

    def another_save(seconds):
        rests.append(seconds)
        with s.transaction() as c:
            c.execute("INSERT INTO saved SELECT count(*) FROM old")

    monkeypatch.setattr(store_module, "SWEEP_HOLD", 0)
    monkeypatch.setattr(store_module, "_sleep", another_save)
    assert delete_rows(s, "old", list(range(25))) == 25
    assert all(0 < rest <= store_module.SWEEP_REST_MAX for rest in rests)
    with s.read() as c:
        assert [row[0] for row in c.execute("SELECT left_over FROM saved ORDER BY rowid")] == [15, 5, 0]


def test_sweep_events_drops_each_tier_past_its_days_in_bounded_passes(tmp_path):
    from backend.store import EVENT_LATER_TIERS, EVENT_NOISE_ACTIONS, EVENT_SWEEP_ACTIONS, H, sweep_events

    s = store(tmp_path)
    now = H.now()
    day = lambda n: H.shift(now, days=-n)
    kept = (
        "task.create",
        "attempt.limited",
        "attempt.input.moved",
        "credential.revealed",
        "credential.sent_to_computer",
        "mail.read",
        "calendar.read",
        "github.token",
        "inbound.read",
        "message.say",
        "turn.outcome",
        "judge.call",  # a decision's ref and finance's Gateway cost attribution read it
        "mcp.call",  # tool-call stats and weekly totals
        "credential.proxied",  # each proxied use's detail
    )
    assert not {*EVENT_NOISE_ACTIONS, *EVENT_SWEEP_ACTIONS} & set(kept)
    rows = []  # (action, age in days)
    for action in EVENT_NOISE_ACTIONS:  # a week old goes; two days old stays
        rows += [(action, 8), (action, 2)]
    for action in EVENT_SWEEP_ACTIONS:  # eight days old stays; thirty-one goes
        rows += [(action, 31), (action, 8), (action, 2)]
    later = [(action, days) for _key, actions, days in EVENT_LATER_TIERS for action in actions]
    assert not {action for action, _days in later} & {*EVENT_NOISE_ACTIONS, *EVENT_SWEEP_ACTIONS, *kept}
    for action, days in later:  # a day past its tier's days goes, a day short stays; a retired action goes at any age
        rows += [(action, days + 1), (action, max(days - 1, 0) or 2)]
    for action in kept:  # never swept, however old
        rows += [(action, 40), (action, 2)]
    rows += [("sql.query", 40)] * 12  # a backlog of noise that drains over passes
    with s.transaction() as c:
        c.execute(
            "CREATE TABLE events(id TEXT PRIMARY KEY, created_at TEXT, actor TEXT, action TEXT, target TEXT, "
            "detail TEXT)"
        )
        c.execute("CREATE INDEX events_ts ON events(created_at)")
        c.execute("CREATE INDEX events_action_created_id ON events(action, created_at, id)")
        c.execute("CREATE TABLE registry_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        seen = {}
        for action, age in rows:
            n = seen[(action, age)] = seen.get((action, age), 0) + 1
            ident = f"{action}-{age}" if n == 1 else f"{action}-{age}-{n}"
            c.execute("INSERT INTO events VALUES(?,?,?,?,?,?)", (ident, day(age), "keeper", action, "t", None))
    expected = len(EVENT_NOISE_ACTIONS) + 12 + len(EVENT_SWEEP_ACTIONS) + sum(2 if not d else 1 for _a, d in later)
    passes = []
    while True:
        passes.append(sweep_events(s, now, batch=5, most=10))
        if not passes[-1]:
            break
    assert max(passes) <= 10 and sum(passes) == expected, passes
    assert sweep_events(s, now) == 0, "the marks moved past what was swept"
    with s.read() as c:
        left = {r[0] for r in c.execute("SELECT id FROM events")}
    assert left == (
        {f"{action}-2" for action in (*EVENT_NOISE_ACTIONS, *EVENT_SWEEP_ACTIONS, *kept)}
        | {f"{action}-8" for action in EVENT_SWEEP_ACTIONS}
        | {f"{action}-40" for action in kept}
        | {f"{action}-{days - 1}" for action, days in later if days}
    )


def test_sweep_events_merges_its_actions_in_time_order_and_resumes_inside_one_timestamp(tmp_path):
    """Each action is read on its own index range and the ranges merged: a batch is the tier's oldest rows whatever
    their action, so the mark never passes an older row of another action, and rows sharing the batch's last timestamp
    are found again by the next batch (the mark is inclusive)."""
    from backend.store import EVENT_NOISE_ACTIONS, H, sweep_events

    s = store(tmp_path)
    now = H.now()
    first, second, third = EVENT_NOISE_ACTIONS[:3]
    old, older, oldest = (H.shift(now, days=-n) for n in (8, 9, 10))
    rows = [
        (first, older),
        (second, oldest),
        (third, older),
        (second, older),
        (first, old),
        (second, old),
        (third, old),
        ("task.create", oldest),
    ]
    with s.transaction() as c:
        c.execute("CREATE TABLE events(id TEXT PRIMARY KEY, created_at TEXT, actor TEXT, action TEXT, detail TEXT)")
        c.execute("CREATE INDEX events_action_created_id ON events(action, created_at, id)")
        c.execute("CREATE TABLE registry_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        for n, (action, at) in enumerate(rows):
            c.execute("INSERT INTO events VALUES(?,?,?,?,?)", (f"e{n}", at, "keeper", action, None))
    order = []
    while True:
        with s.read() as c:
            before = {r[0] for r in c.execute("SELECT id FROM events")}
        if not sweep_events(s, now, batch=2, most=2):
            break
        with s.read() as c:
            order.append(before - {r[0] for r in c.execute("SELECT id FROM events")})
    assert order == [{"e1", "e0"}, {"e2", "e3"}, {"e4", "e5"}, {"e6"}]
    with s.read() as c:
        assert [r[0] for r in c.execute("SELECT id FROM events")] == ["e7"]


def test_sweep_tokens_drops_a_finished_runs_token_rows_after_a_week_only(tmp_path):
    from backend.store import H, sweep_tokens

    s = store(tmp_path)
    now = H.now()
    day = lambda n: H.shift(now, days=-n)
    # (created, finished, the run's record as (settled_at, input_tokens, usage_reason), job state): what the run's
    # totals are kept on
    runs = {
        "a-old": (day(10), day(9), (day(9), 100, None), None),  # finished nine days ago, totals written
        "b-recent": (day(9), day(3), (day(3), 100, None), None),  # finished three days ago: a week has not passed
        "c-open": (day(9), None, None, None),  # still running
        "d-no-turn": (day(10), day(9), None, None),  # no record: nothing records its totals
        "e-no-usage": (day(10), day(9), (day(9), None, "no_result"), None),  # a run with no usage still has a record
        "f-uncertain": (day(10), day(9), (day(9), 100, None), "uncertain"),  # held for review: auto_reconcile reads it
        "g-turn-open": (day(10), day(9), (None, None, None), None),  # the record was never settled
    }
    with s.transaction() as c:
        c.execute(
            "CREATE TABLE attempts(id TEXT PRIMARY KEY, created_at TEXT, finished_at TEXT, settled_at TEXT, "
            "input_tokens INTEGER, usage_reason TEXT)"
        )
        c.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY, attempt_id TEXT, state TEXT)")
        c.execute(
            "CREATE TABLE attempt_events(id INTEGER PRIMARY KEY, attempt_id TEXT, seq INTEGER, kind TEXT, "
            "payload TEXT, created_at TEXT, UNIQUE(attempt_id,seq))"
        )
        c.execute("CREATE TABLE registry_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        for aid, (created, finished, turn, job) in runs.items():
            c.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?)", (aid, created, finished, *(turn or (None,) * 3)))
            if job:
                c.execute("INSERT INTO jobs VALUES(?,?,?)", ("job-" + aid, aid, job))
            events = [
                (1, "delta", '{"text":"Hel"}'),
                (2, "tokens", '{"input":900,"output":12}'),
                (3, "message", '{"text":"Hello","final":true}'),
                (4, "tokens", '{"input":40,"output":0}'),
            ]
            for seq, kind, payload in events:
                c.execute(
                    "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES(?,?,?,?,?)",
                    (aid, seq, kind, payload, created),
                )
    with s.read() as c:
        totals = c.execute("SELECT id,settled_at,input_tokens,usage_reason FROM attempts ORDER BY id").fetchall()
    assert sweep_tokens(s, now, batch=1) == 4  # a-old and e-no-usage lose their two token rows each
    with s.read() as c:
        left = {(r[0], r[1]) for r in c.execute("SELECT attempt_id,seq FROM attempt_events")}
        assert (
            c.execute("SELECT id,settled_at,input_tokens,usage_reason FROM attempts ORDER BY id").fetchall() == totals
        )
    everything = {(a, n) for a in runs for n in range(1, 5)}
    assert left == everything - {("a-old", 2), ("a-old", 4), ("e-no-usage", 2), ("e-no-usage", 4)}
    assert sweep_tokens(s, now) == 0, "the mark moved past what was swept"


def test_closing_a_store_closes_its_idle_connections_and_a_later_read_does_not_pool_one(tmp_path):
    s = store(tmp_path)
    with s.read() as idle:
        pass
    assert idle in s.pool
    s.close()
    with pytest.raises(sqlite3.ProgrammingError):
        idle.execute("SELECT 1")
    with s.read() as later:
        assert later.execute("SELECT x FROM t").fetchone()["x"] == 1
    assert later not in s.pool
    with pytest.raises(sqlite3.ProgrammingError):
        later.execute("SELECT 1")


def test_a_freed_store_with_a_vault_is_collected_and_its_idle_connections_closed(tmp_path):
    """A pooled connection carries its store's vault while handed out (Finance seals with it), and the vault holds the
    store: one still carrying it while idle would keep a store nobody holds alive, its connections open."""
    s = store(tmp_path)
    s.credential_vault = Vault(s)  # as credentials.wire binds it
    with s.read() as idle:
        assert idle.credential_vault is s.credential_vault
    freed = weakref.ref(s)
    del s
    gc.collect()
    assert freed() is None, "the idle connection kept the store alive through its vault"
    with pytest.raises(sqlite3.ProgrammingError):
        idle.execute("SELECT 1")


def test_app_shutdown_closes_the_store_pool(tmp_path):
    from fastapi.testclient import TestClient

    from backend.app import create_app
    from backend.tests.helpers.api import api_settings

    app = create_app(api_settings(tmp_path))
    with TestClient(app):
        store_ = app.state.store
        with store_.read() as c:
            c.execute("SELECT 1").fetchone()
        idle = list(store_.pool)
        assert idle
    for c in idle:
        with pytest.raises(sqlite3.ProgrammingError):
            c.execute("SELECT 1")


def test_a_pooled_connection_whose_setup_fails_is_closed_before_the_error_reaches_the_caller(tmp_path):
    opened = []

    class FailsOnSetup(sqlite3.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            opened.append(self)

        def execute(self, statement, *args):
            if statement.startswith("PRAGMA journal_size_limit"):
                raise sqlite3.OperationalError("injected setup failure")
            return super().execute(statement, *args)

    s = Store(Settings(db_path=tmp_path / "hub.sqlite"))
    with pytest.raises(sqlite3.OperationalError, match="injected setup failure"):
        s.connect(factory=FailsOnSetup)
    (c,) = opened
    with pytest.raises(sqlite3.ProgrammingError):  # a closed connection refuses every operation
        c.total_changes


def test_after_commit_releases_writer_gate_for_non_barrier_hooks(tmp_path):
    """Non-barrier after_commit hooks run after WriterGate is released while seeing committed rows;
    barrier and hold_writer hooks stay inside the gate."""
    import threading

    from backend.store import hold_writer

    s = Store(Settings(db_path=tmp_path / "hub.sqlite"))
    with s.transaction() as c:
        c.execute("CREATE TABLE hook_test_items(id INTEGER PRIMARY KEY, val TEXT)")

    order = []
    hook_entered = threading.Event()
    other_done = threading.Event()
    seen_inside_hook = []
    other_errors = []

    class BarrierHook:
        barrier = True

        def __call__(self):
            assert len(s.writer.queue) == 1, "barrier hook must run while writer gate is held"
            order.append("barrier")

    def serialized_hook():
        assert len(s.writer.queue) == 1, "hold_writer hook must run while writer gate is held"
        order.append("hold_writer")

    def failing_serialized_hook():
        raise RuntimeError("serialized boom")

    def deferred_hook():
        # Committed row is visible on a fresh read, and another writer can acquire WriterGate now.
        with s.read() as r:
            seen_inside_hook.append(r.execute("SELECT val FROM hook_test_items WHERE id=1").fetchone()[0])
        order.append("deferred")
        hook_entered.set()
        assert other_done.wait(5), "second writer was blocked by non-barrier after_commit hook"

    def failing_deferred_hook():
        raise RuntimeError("deferred boom")

    def second_writer():
        try:
            assert hook_entered.wait(5)
            with s.transaction() as c2:
                c2.execute("INSERT INTO hook_test_items VALUES(2, 'concurrent')")
            other_done.set()
        except BaseException as exc:
            other_errors.append(exc)
            other_done.set()

    t = threading.Thread(target=second_writer, daemon=True)
    t.start()
    try:
        with s.transaction() as c:
            c.execute("INSERT INTO hook_test_items VALUES(1, 'committed')")
            c.after_commit.append(deferred_hook)
            c.after_commit.append(failing_deferred_hook)
            c.after_commit.append(hold_writer(serialized_hook))
            c.after_commit.append(hold_writer(failing_serialized_hook))
            c.after_commit.append(BarrierHook())
    finally:
        t.join(5)

    assert not other_errors, other_errors
    assert order == ["barrier", "hold_writer", "deferred"]
    assert seen_inside_hook == ["committed"]
    with s.read() as r:
        assert [row[0] for row in r.execute("SELECT val FROM hook_test_items ORDER BY id").fetchall()] == [
            "committed",
            "concurrent",
        ]

    # A failing barrier propagates and suppresses deferred hooks.
    suppressed = []

    class BrokenBarrier:
        barrier = True

        def __call__(self):
            raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        with s.transaction() as c:
            c.execute("INSERT INTO hook_test_items VALUES(3, 'barrier-fail')")
            c.after_commit.append(lambda: suppressed.append("ran"))
            c.after_commit.append(BrokenBarrier())
    assert suppressed == []


def test_give_runs_shrink_memory_outside_pool_lock_and_closes_if_pool_rotates(tmp_path):
    """Cold idle connections run PRAGMA shrink_memory without holding pool_lock, and close instead of rejoining if the
    pool rotates while shrink_memory is running."""
    from backend import store as store_module

    s = store(tmp_path)
    lock_states = []
    rotate_on_shrink = False
    shrunk_closed = []

    class SpyConnection(s.pooled):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._shrunk = False

        def execute(self, sql, *args, **kwargs):
            if sql == "PRAGMA shrink_memory":
                self._shrunk = True
                lock_states.append(s.pool_lock.locked())
                if rotate_on_shrink:
                    s.retire_pool()
            return super().execute(sql, *args, **kwargs)

        def close(self):
            if self._shrunk:
                shrunk_closed.append(True)
            return super().close()

    s.pooled = SpyConnection
    s.retire_pool()

    with ExitStack() as burst:
        for _ in range(store_module.POOL_WARM + 1):
            burst.enter_context(s.read())
    assert lock_states == [False]
    assert len(s.pool) == store_module.POOL_WARM + 1
    assert shrunk_closed == []

    # If the pool rotates while a cold connection runs shrink_memory, _give closes it instead of appending to the new pool.
    lock_states.clear()
    rotate_on_shrink = True
    with ExitStack() as burst:
        for _ in range(store_module.POOL_WARM + 1):
            burst.enter_context(s.read())
    assert lock_states == [False]
    assert shrunk_closed == [True]
    assert len(s.pool) == store_module.POOL_WARM


def test_take_calls_file_stat_outside_pool_lock(tmp_path, monkeypatch):
    """Store._take() stats the database file outside pool_lock on initial connect, pool hits, misses, and replacement."""
    s = store(tmp_path)
    lock_states = []
    real_file = s._file

    def tracked_file():
        lock_states.append(s.pool_lock.locked())
        return real_file()

    monkeypatch.setattr(s, "_file", tracked_file)
    # Initial connect (pool miss)
    with s.read():
        pass
    # Pool hit
    with s.read():
        pass
    # Concurrent miss while warm connection is checked out
    with s.read():
        with s.read():
            pass
    # File replacement
    copy = tmp_path / "replaced.sqlite"
    with closing(sqlite3.connect(copy)) as replacement:
        replacement.execute("CREATE TABLE t(x)")
        replacement.execute("INSERT INTO t VALUES(2)")
        replacement.commit()
    os.replace(copy, s.settings.db_path)
    with s.read() as c:
        assert c.execute("SELECT x FROM t").fetchone()["x"] == 2
    assert lock_states and all(locked is False for locked in lock_states), lock_states


def test_mutate_defers_hashing_for_runner_polls_and_reuses_replay_auth(api, monkeypatch):
    """Unconditional runner polls defer body hashing on normal misses while still replaying legacy receipts;
    replays reuse cached Auth without constructing a fresh Auth inside WriterGate."""
    from backend import auth as auth_mod
    from backend import store as store_mod
    from backend.auth import Identity
    from backend.tests.helpers.api import post, runner

    s = api.app.state.store
    machine = runner(api)
    runner_id = Identity("runner:" + machine["runner_id"], "runner", runner_id=machine["runner_id"])
    human = Identity("human:ana", "human")

    encode_calls = []
    real_encode = store_mod.encode

    def tracked_encode(value):
        encode_calls.append(value)
        return real_encode(value)

    monkeypatch.setattr(store_mod, "encode", tracked_encode)
    # Runner heartbeat and performance skip body hashing and idempotency lookup entirely.
    for op in ("/api/v2/runners/heartbeat", "/api/v2/runners/performance"):
        encode_calls.clear()
        seen_sql = []
        result = s.mutate(
            runner_id,
            op,
            "poll-key-1",
            {"version": "test"},
            lambda c: (seen_sql.append(c.in_transaction), {"ok": True})[1],
        )
        assert result == {"ok": True} and seen_sql == [True]
        assert encode_calls == [], f"{op} should not hash request body"

    # Attempt renew/events defer body hashing on normal misses (no legacy receipt).
    encode_calls.clear()
    assert s.mutate(runner_id, "/api/v2/attempts/a1/renew", "renew-key-1", {"seq": 1}, lambda c: {"ok": True}) == {
        "ok": True
    }
    assert encode_calls == [], "attempt renew miss should not hash request body"
    monkeypatch.setattr(store_mod, "encode", real_encode)

    # Non-replay writes never construct Auth; idempotency replays build it lazily once and reuse it.
    auth_inits = []
    real_auth_init = auth_mod.Auth.__init__

    def tracked_auth_init(self, *args, **kwargs):
        auth_inits.append(True)
        return real_auth_init(self, *args, **kwargs)

    monkeypatch.setattr(auth_mod.Auth, "__init__", tracked_auth_init)
    s._replay_auth = None
    first = s.mutate(human, "/api/v2/test-replay", "replay-key-1", {"n": 1}, lambda c: {"ok": 1})
    assert auth_inits == [], "Non-replay writes should not construct Auth"
    second = s.mutate(human, "/api/v2/test-replay", "replay-key-1", {"n": 1}, lambda c: {"ok": 2})
    third = s.mutate(human, "/api/v2/test-replay", "replay-key-1", {"n": 1}, lambda c: {"ok": 3})
    assert first == second == third == {"ok": 1}
    assert len(auth_inits) == 1, "Auth should be created once on first replay and reused on later replays"
    # Keep a regular route call working after cached Auth reuse.
    assert post(api, "tasks", {"title": "Replay smoke", "body": "ok", "owner": "bot:ops"})["id"]


def test_a_pass_takes_the_writer_only_when_it_writes_and_runs_whole_on_live_rows(tmp_path):
    s = store(tmp_path)
    opened, real = [], s.transaction
    s.transaction = lambda *a, **k: opened.append(1) or real(*a, **k)
    ran = []

    def look(c, upto):
        ran.append(upto)
        found = c.execute("SELECT x FROM t").fetchone()[0]
        c.execute("SAVEPOINT try")
        if found < upto:
            c.execute("UPDATE t SET x=?", (upto,))
        c.execute("RELEASE try")
        return found

    assert s.write_if_due(lambda c: look(c, 1)) == 1 and opened == [] and ran == [1]
    assert s.write_if_due(lambda c: look(c, 2)) == 1 and opened == [1] and ran == [1, 2, 2]
    assert s.write_if_due(lambda c: look(c, 2)) == 2 and opened == [1]
    with pytest.raises(sqlite3.OperationalError, match="no such table"):  # only the refused write is tried again
        s.write_if_due(lambda c: c.execute("SELECT 1 FROM missing"))
    with pytest.raises(ValueError, match="broken"):
        s.write_if_due(lambda c: (_ for _ in ()).throw(ValueError("broken")))
    assert opened == [1]
    with s.transaction() as c:  # the connection it borrowed writes again
        c.execute("UPDATE t SET x=3")
    with s.read() as c:
        assert c.execute("SELECT x FROM t").fetchone()[0] == 3 and not c.write_transaction


def test_a_pass_whose_connection_cannot_be_reset_never_lends_it_out_read_only(tmp_path):
    s = store(tmp_path)
    borrowed = []

    def stuck(c):
        borrowed.append(c)
        real = c.execute

        def execute(statement, *args):
            if statement == "PRAGMA query_only=0":
                raise sqlite3.OperationalError("disk I/O error")
            return real(statement, *args)

        c.execute = execute

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        s.write_if_due(stuck)
    assert borrowed[0].tainted and borrowed[0] not in s.pool
    with s.read() as c:
        c.execute("UPDATE t SET x=2")
        c.commit()

    def raised(c):  # an error with no SQLite code is the pass's own, never read as a refused write
        raise sqlite3.OperationalError("made up")

    with pytest.raises(sqlite3.OperationalError, match="made up"):
        s.write_if_due(raised)
