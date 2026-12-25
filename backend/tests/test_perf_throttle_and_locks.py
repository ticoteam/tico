"""Regression tests for Wave 4 backend throttling and lock/scan fixes:
- FairShare full_task budget (GET /api/v2/tasks/{tid} without ?view=detail) + human session safety ceiling
- planner_stats skipping unbounded full ANALYZE scans on large tables (>= LARGE_TABLE_ROWS)
- read_deps persisting its high-water searched rowid across restarts
- audit_log / outside_audit_gate short-circuiting non-thread/message objects
- inbox/count singleflight coalescing concurrent cold builds
"""

import json
import sqlite3
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from backend import audit_log, devcopy, inbox, planner_stats, read_deps, threads
from backend.auth import Identity
from backend.config import Settings
from backend.fair_share import Budget, FairShare
from backend.store import H, Problem, Store, encode


class _Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def test_fair_share_throttles_full_task_reads_and_leaves_detail_and_exempt_routes_alone():
    clock = _Clock()
    fair = FairShare(
        {
            "token": Budget(4, 240),
            "bot": Budget(8, 600),
            "session": Budget(3, 10),
            "full_task": Budget(2, 3),
        },
        clock,
    )
    browser = Identity("human:ben", "human")
    runner = Identity("runner:r1", "runner", runner_id="r1")

    # Full GET /api/v2/tasks/{tid} without ?view=detail is capped at 2 concurrent.
    t1 = fair.admit(browser, "/api/v2/tasks/t1", query="", method="GET")
    t2 = fair.admit(browser, "/api/v2/tasks/t2", query="", method="GET")
    with pytest.raises(Problem) as exc:
        fair.admit(browser, "/api/v2/tasks/t3", query="", method="GET")
    assert exc.value.status == 429 and "?view=detail" in exc.value.detail
    # Refusal must not leak a slot on the session budget either: a ?view=detail read still fits in slot 3.
    t_detail = fair.admit(browser, "/api/v2/tasks/t3", query="view=detail", method="GET")
    assert t_detail is not None
    # Session slot 4 is refused.
    with pytest.raises(Problem) as sess_exc:
        fair.admit(browser, "/api/v2/tasks", query="status=open", method="GET")
    assert sess_exc.value.status == 429 and sess_exc.value.extra["window"] == "concurrent"
    # Exempt paths (SSE, /api/v2/me, static) and runners bypass session/full_task caps.
    assert fair.admit(browser, "/api/v2/events", method="GET") is None
    assert fair.admit(browser, "/api/v2/me", method="GET") is None
    assert fair.admit(browser, "/next/assets/app.js", method="GET") is None
    assert fair.admit(runner, "/api/v2/tasks/t1", method="GET") is None
    fair.done(t1)
    fair.done(t2)
    fair.done(t_detail)
    assert not fair.running

    # Full-task minute limit (3/min) triggers on the 4th full read without blocking ?view=detail.
    t3 = fair.admit(browser, "/api/v2/tasks/t3", query="", method="GET")
    fair.done(t3)
    with pytest.raises(Problem) as min_exc:
        fair.admit(browser, "/api/v2/tasks/t4", query="", method="GET")
    assert min_exc.value.status == 429 and min_exc.value.extra["window"] == "minute"
    # ?view=detail is unaffected by the full_task minute cap.
    d = fair.admit(browser, "/api/v2/tasks/t4", query="view=detail", method="GET")
    fair.done(d)


def test_only_a_task_id_is_a_full_task_read(api):
    """Every GET route with one fixed segment after /api/v2/tasks/ is a list of its own, not a task: a new one fails here
    until FULL_TASK leaves it out."""
    fixed = {
        path
        for path, operations in api.app.openapi()["paths"].items()
        if "get" in operations and path.startswith("/api/v2/tasks/") and path.count("/") == 4 and "{" not in path
    }
    assert {"/api/v2/tasks/latest", "/api/v2/tasks/labels"} <= fixed
    fair = FairShare({"session": Budget(0, 0), "full_task": Budget(1, 1)})
    browser = Identity("human:ben", "human")
    for path in sorted(fixed) * 3:
        assert fair.admit(browser, path, method="GET") is None, path
    # A task whose id only starts like one of them is a task.
    assert fair.admit(browser, "/api/v2/tasks/latest-2", method="GET") == "full_task:session:human:ben"


def test_support_sessions_and_a_pages_small_pictures_have_no_session_ceiling():
    fair = FairShare({"session": Budget(1, 1), "full_task": Budget(1, 1)})
    support = Identity("human:tico-support", "human", support="app", token_id="s1")
    for _ in range(3):
        assert fair.admit(support, "/api/v2/tasks", method="GET") is None
        assert fair.admit(support, "/api/v2/tasks/t1", method="GET") is None
    browser = Identity("human:ben", "human")
    for path in ("/api/v2/files/f1/thumb", "/api/v2/files/f1/poster", "/api/v2/team/icon") * 3:
        assert fair.admit(browser, path, method="GET") is None
    fair.admit(browser, "/api/v2/files/f1/versions", method="GET")
    with pytest.raises(Problem):
        fair.admit(browser, "/api/v2/files/search", method="GET")


def test_fair_share_from_settings_wires_session_and_full_task_budgets(api):
    settings = Settings(db_path=api.app.state.store.settings.db_path)
    fair = FairShare.from_settings(settings)
    assert fair.budgets["session"] == Budget(24, 600)
    assert fair.budgets["full_task"] == Budget(2, 300)
    assert fair.budgets["token"] == Budget(4, 300)

    # End-to-end HTTP test: a 3rd full task read when 2 slots are held returns 429 with ?view=detail hint.
    api.app.state.fair_share = FairShare(
        {"token": Budget(4, 240), "bot": Budget(8, 600), "session": Budget(24, 600), "full_task": Budget(1, 60)}
    )
    who = Identity("human:ana", "owner")
    held = api.app.state.fair_share.admit(who, "/api/v2/tasks/t-held", query="", method="GET")
    try:
        refused = api.get("/api/v2/tasks/t-other", headers={"Authorization": "Bearer ana-test"})
        assert refused.status_code == 429 and "?view=detail" in refused.json()["error"]["detail"]
        # ?view=detail still passes through (404 because t-other does not exist, not 429).
        detail = api.get("/api/v2/tasks/t-other?view=detail", headers={"Authorization": "Bearer ana-test"})
        assert detail.status_code == 404
    finally:
        api.app.state.fair_share.done(held)
    assert not api.app.state.fair_share.running


def _planner_store(tmp_path):
    path = tmp_path / "hub.sqlite"
    with closing(sqlite3.connect(path)) as c:
        c.execute("CREATE TABLE t(x INTEGER, y INTEGER)")
        c.execute("CREATE INDEX t_y ON t(y)")
        c.execute("CREATE INDEX t_x ON t(x)")
        c.execute("CREATE TABLE empty(z)")
        c.execute("CREATE TABLE registry_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        c.execute("INSERT INTO registry_metadata VALUES('people','{}')")
        c.execute(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<50000) "
            "INSERT INTO t SELECT i, i%2 FROM n"
        )
        c.commit()
    return Store(Settings(db_path=path))


def test_planner_stats_skips_unbounded_full_scan_for_large_tables(tmp_path, monkeypatch):
    s = _planner_store(tmp_path)
    assert planner_stats.refresh(s, every=True, min_bytes=0) == 2
    limits, real_analyse = [], planner_stats._analyse

    def spy_analyse(st, name, limit, at="", before=None):
        limits.append((name, limit))
        return real_analyse(st, name, limit, at, before)

    monkeypatch.setattr(planner_stats, "_analyse", spy_analyse)
    monkeypatch.setattr(planner_stats, "LARGE_TABLE_ROWS", 50_000)
    assert planner_stats.refresh(s, every=True, min_bytes=0) == 1
    assert limits == [("registry_metadata", 0)]  # not even a sample of "t": it counts every index's rows
    s.close()


def _history(store, *ids):
    now = H.now()
    with store.transaction() as c:
        c.execute(
            "INSERT INTO conversations(id,kind,participants,created_at) VALUES('rd-room','chat',?,?)",
            (encode(["human:ana", "bot:ops"]), now),
        )
        for mid in ids:
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,created_at,refs) "
                "VALUES(?,'rd-room','human:ana','bot:ops','say','hello',?,'{}')",
                (mid, now),
            )


def test_read_deps_settling_persists_high_water_mark_across_restarts(api, monkeypatch):
    store = api.app.state.store
    _history(store, "rd-m1")
    s1 = read_deps.Settling(store, threading.Event())
    s1.one_pass()
    with store.read() as c:
        top = c.execute("SELECT max(rowid) FROM messages").fetchone()[0]
    assert s1.searched["messages"] == top

    # A brand new Settling instance (simulating a deploy/restart) loads the persisted watermark and does not rescan rowid>0.
    seen_initial = []
    real_sweep = read_deps.sweep

    def spy_sweep(conn, **kw):
        seen_initial.append(dict(kw["searched"]))
        return real_sweep(conn, **kw)

    monkeypatch.setattr(read_deps, "sweep", spy_sweep)
    s2 = read_deps.Settling(store, threading.Event())
    s2.one_pass()
    assert seen_initial == [{"messages": top}]


def test_read_deps_mark_counts_only_while_its_row_keeps_its_rowid_and_its_walk(api):
    store = api.app.state.store
    _history(store, "rd-m1", "rd-m2", "rd-m3")
    read_deps.Settling(store, threading.Event()).one_pass()

    def loaded(sql="", *args):
        """What a restart resumes from once `sql` ran; undone after."""
        with store.transaction() as c:
            c.execute("SAVEPOINT trial")
            if sql:
                c.execute(sql, args)
            found = read_deps._load_searched(c)
            c.execute("ROLLBACK TO trial")
        return found

    def stored(value):
        return loaded("UPDATE registry_metadata SET value=? WHERE key=?", json.dumps(value), read_deps.SEARCHED_KEY)

    top = loaded()["messages"]
    # A VACUUM closes the gap a deleted row left: the mark's rowid is another row's, or no row's.
    assert loaded("DELETE FROM messages WHERE id='rd-m3'") == {}
    assert loaded("UPDATE messages SET rowid=rowid+100 WHERE id='rd-m3'") == {}
    assert stored({"messages": {"rowid": top - 1, "id": "rd-m3"}}) == {}
    # A copy that emptied read_deps and kept the mark.
    assert loaded("DELETE FROM read_deps") == {}
    # Not a mark: the first shape (a bare rowid), true for 1, no id, not an object.
    for value in (
        {"messages": top},
        {"messages": {"rowid": True, "id": "rd-m1"}},
        {"messages": {"rowid": top}},
        [top],
        None,
    ):
        assert stored(value) == {}, value
    assert loaded() == {"messages": top}


def test_read_deps_keeps_the_last_row_there_is_and_a_vacuum_never_leaves_a_wrong_mark(api):
    store = api.app.state.store
    _history(store, "rd-m1", "rd-m2", "rd-m3")
    read_deps.Settling(store, threading.Event()).one_pass()
    with store.transaction() as c:
        last = c.execute("SELECT max(rowid) FROM messages").fetchone()[0]
        c.execute("DELETE FROM messages WHERE id IN ('rd-m1','rd-m3')")
        # The row at the mark is gone: the mark kept is the last row before it.
        assert read_deps._marks(c, {"messages": last}) == {"messages": {"rowid": last - 1, "id": "rd-m2"}}
    read_deps._save_searched(store, {"messages": {"rowid": last - 1, "id": "rd-m2"}})
    store.retire_pool()
    with closing(sqlite3.connect(store.settings.db_path)) as c:
        c.execute("VACUUM")
    # SQLite may renumber these rowids or not (it promises neither): a mark that is taken names the row it was made on.
    with store.read() as c:
        found = read_deps._load_searched(c)
        now = c.execute("SELECT rowid FROM messages WHERE id='rd-m2'").fetchone()[0]
    assert found == ({"messages": now} if now == last - 1 else {})


def test_a_dev_copy_drops_the_read_deps_mark_with_the_rows_it_stands_for(api, tmp_path):
    store = api.app.state.store
    _history(store, "rd-m1")
    read_deps.Settling(store, threading.Event()).one_pass()
    with store.transaction() as c:
        c.execute("INSERT INTO registry_metadata VALUES('web_push_vapid','{}')")
        c.execute("SAVEPOINT trial")
        devcopy.prune(c, 0)
        kept = {r[0] for r in c.execute("SELECT key FROM registry_metadata")}
        c.execute("ROLLBACK TO trial")
        before = {r[0] for r in c.execute("SELECT key FROM registry_metadata")}
    assert before - kept == {"web_push_vapid", read_deps.SEARCHED_KEY}


def test_outside_audit_gate_short_circuits_non_thread_and_message_objects(api):
    gate = threads.outside_audit_gate("kind", "ident", "('in1')")
    assert "NOT IN ('thread','message')" in gate
    with api.app.state.store.transaction() as c:
        audit_log.write(c, "human:ana", "task_cap:c1", None, {"cap": 5})
    with api.app.state.store.read() as c:
        who = api.app.state.auth.identity_for_actor(c, "human:ana")
        found = audit_log.rows(c, who=who)
    assert any(r["object"] == "task_cap:c1" for r in found["rows"])


def test_inbox_count_singleflight_coalesces_concurrent_builds(api, monkeypatch):
    inbox._COUNT_CACHE.clear()
    inbox._COUNT_INFLIGHT.clear()
    entered = threading.Event()
    second_at_wait = threading.Event()
    release = threading.Event()
    calls = []
    real_build = inbox.build
    real_flight = inbox._CountFlight

    class _TrackedFlight(real_flight):
        def __init__(self):
            super().__init__()
            real_wait = self.done.wait

            def wait_and_release(*args, **kwargs):
                second_at_wait.set()
                release.set()
                return real_wait(*args, **kwargs)

            self.done.wait = wait_and_release  # type: ignore[method-assign]

    def slow_build(*args, **kwargs):
        calls.append(1)
        entered.set()
        release.wait(timeout=5)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(inbox, "_CountFlight", _TrackedFlight)
    monkeypatch.setattr(inbox, "build", slow_build)

    def fetch():
        r = api.get("/api/v2/inbox/count", headers={"Authorization": "Bearer ana-test"})
        assert r.status_code == 200
        return r.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(fetch)
        assert entered.wait(timeout=5)
        f2 = pool.submit(fetch)
        assert second_at_wait.wait(timeout=5)
        r1, r2 = f1.result(timeout=10), f2.result(timeout=10)
    assert r1 == r2
    assert len(calls) == 1
    assert not inbox._COUNT_INFLIGHT


def test_inbox_count_lets_waiters_go_when_keeping_the_answer_fails(api, monkeypatch):
    """An error after the build (here, keeping the answer) reaches the caller and leaves no flight behind: the next count
    builds anew rather than waiting for ever."""

    class Full(OrderedDict):
        def __setitem__(self, key, value):
            raise MemoryError("no room")

    flights = []

    class _Seen(inbox._CountFlight):
        def __init__(self):
            super().__init__()
            flights.append(self)

    inbox._COUNT_INFLIGHT.clear()
    monkeypatch.setattr(inbox, "_CountFlight", _Seen)
    ana = {"Authorization": "Bearer ana-test"}
    with monkeypatch.context() as broken:
        broken.setattr(inbox, "_COUNT_CACHE", Full())
        with pytest.raises(MemoryError):
            api.get("/api/v2/inbox/count", headers=ana)
    assert not inbox._COUNT_INFLIGHT
    [flight] = flights
    assert flight.done.is_set() and isinstance(flight.error, MemoryError) and flight.answer is None
    assert api.get("/api/v2/inbox/count", headers=ana).status_code == 200


def test_inbox_count_key_changes_when_a_threads_snooze_ends(api, monkeypatch):
    """A snooze ends with no write, so the kept count (30 s) must not outlive it."""
    with api.app.state.store.transaction() as c:
        inbox.inbox_marks._write(
            c, "human:ana", "thread:x", "human:ana", state="snoozed", until="2999-01-01T00:00:00.000000Z", version="1"
        )
    store = api.app.state.store

    def key():
        with store.read_transaction() as c:
            who = api.app.state.auth.identity_for_actor(c, "human:ana")
            return inbox._count_cache_key(c, who, store, "human:ana", "", False, prefetched_mail={})

    asleep = key()
    assert asleep is not None and key() == asleep
    monkeypatch.setattr(inbox.H, "now", lambda: "2999-01-01T00:00:00.000001Z")
    assert key() != asleep
