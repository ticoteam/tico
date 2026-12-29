"""Wait batches and Decide admission on synthetic tasks and events."""

from contextlib import closing, contextmanager
import json
import sqlite3
from types import SimpleNamespace

import pytest

from backend import judge, limits, read_cache, task_engine as E, waiting_on as W
from backend.tests.helpers import engine as X, statement_scope
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.judge import QUESTIONS, events, fake
from backend.tests.helpers.judge_spend import spend

STATS = [
    ("visits", "sqlite_autoindex_visits_1", "90000 1"),
    ("visits", "visits_task", "90000 4 1"),
    ("visits", "visits_open_entered", "22000 1 1"),
    ("visits", "visits_open", "22000 1"),
    ("snoozes", "sqlite_autoindex_snoozes_1", "10000 1"),
    ("snoozes", "snoozes_open", "250 1"),
    ("events", "events_action_created_id", "779695 63 1 1"),
    ("events", "events_action_target", "779695 63 1 1"),
    ("events", "sqlite_autoindex_events_1", "779695 1"),
    ("events", "events_spend_cost", "123358 123358 2 2"),
]
DEC = "2026-12-31T12:00:00Z"


@contextmanager
def traced(c):
    seen = []
    c.set_trace_callback(statement_scope.recorder(seen))
    try:
        with statement_scope.measuring(seen):
            yield seen
    finally:
        c.set_trace_callback(None)


@pytest.fixture(params=[[], STATS], ids=["no-stats", "large"])
def planned(company, request):
    with company.transaction() as c:
        c.execute("ANALYZE sqlite_schema")
        c.execute("DELETE FROM sqlite_stat1")
        c.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", request.param)
        c.execute("ANALYZE sqlite_schema")
        yield c


def plan(c, sql):
    return [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + sql)]


def batches(sql):
    return [
        s
        for s in sql
        if "json_each" in s
        and (" visits " in s or " snoozes " in s)
        and s.startswith(("SELECT * ", "SELECT v.* ", "SELECT s.* "))
    ]


def test_each_requested_id_seeks_its_unique_visit_and_snooze(planned):
    c = planned
    X.pipeline(c)
    tid = X.new_task(c, X.ANA, "Read the draft")["id"]
    read_cache.cache(c).clear()
    with traced(c) as seen:
        W.prime(c, [tid])
    visits, snoozes = batches(seen)
    for sql, alias, index in [(visits, "visits", "visits_open"), (snoozes, "s", "snoozes_open")]:
        steps = plan(c, sql)
        print(index, steps)
        assert len(steps) == 2 and steps[0].startswith("SCAN j")
        assert steps[1] == f"SEARCH {alias} USING INDEX {index} (task_id=?)"


@pytest.fixture
def tasks(company):
    with company.transaction() as c:
        X.pipeline(c)
        active, asleep, done, closed = [
            X.new_task(c, X.ANA, name)["id"] for name in ("Open", "Later", "Finished", "Cancelled")
        ]
        E.snooze(c, asleep, X.ANA, "Later")
        E.move(c, done, E.DONE, X.ANA, "Finished")
        E.snooze(c, closed, X.ANA, "Later")
        E.move(c, closed, E.CLOSED, X.ANA, "Cancelled")
        c.execute("INSERT INTO tasks(id,title) VALUES('legacy','Before pipelines')")
    return active, asleep, done, closed, "legacy"


def test_waits_skip_terminal_visits_without_hiding_them_from_task_views(company, tasks):
    active, asleep, done, closed, legacy = tasks
    with company.read() as c:
        expected = {tid: W.waiting_on(c, tid) for tid in tasks}
    assert expected[active] and expected[asleep][0].state == W.SNOOZED
    assert not any(expected[tid] for tid in (done, closed, legacy))
    with company.read_transaction() as c, traced(c) as seen:
        assert W.waiting_on_many(c, tasks) == expected
        queries = batches(seen)
        print("mixed waits", len(queries), "batches for", len(tasks), "tasks")
        assert len(queries) == 2
        for sql in queries:
            assert active in sql and asleep in sql and all(tid not in sql for tid in (done, closed, legacy))
        seen.clear()
        assert W.waiting_on_many(c, tasks) == expected
        assert not batches(seen)
        for tid in (done, closed):
            assert E.task(c, tid)["visit"]["left_at"] is None
    with company.read_transaction() as c, traced(c) as seen:
        assert W.waiting_on_many(c, (done, closed, legacy)) == {done: [], closed: [], legacy: []}
        print("ended and non-engine waits", len(batches(seen)), "batches")
        assert not any(" visits " in sql or " snoozes " in sql for sql in seen), seen


def test_displayed_waits_batch_current_terminal_visits_for_briefs(company, tasks):
    active, asleep, done, closed, legacy = tasks
    with company.read() as c:
        current = {tid: E.task(c, tid)["visit"] for tid in (done, closed)}
    with company.read_transaction() as c, traced(c) as seen:
        waits = W.waiting_on_many(c, tasks, shown=True)
        assert not any(waits[tid] for tid in (done, closed, legacy))
        visits, snoozes = batches(seen)
        assert all(tid in visits for tid in (active, asleep, done, closed)) and legacy not in visits
        assert all(tid not in snoozes for tid in (done, closed, legacy))
        seen.clear()
        for tid, expected in current.items():
            visit = read_cache.one_dict(c, "SELECT * FROM visits WHERE task_id=? AND left_at IS NULL", (tid,))
            assert visit == expected and visit["left_at"] is None
        assert seen == []


@pytest.mark.parametrize("slim", [False, True])
def test_non_engine_rows_prime_misses_and_terminal_task_views_keep_their_visit(company, tasks, slim):
    _, _, done, closed, legacy = tasks
    with company.read_transaction() as c, traced(c) as seen:
        assert W.prime(c, [legacy, "missing"], slim=slim) == {}
        assert not batches(seen)
        seen.clear()
        for tid in (legacy, "missing"):
            assert read_cache.one(c, "SELECT * FROM visits WHERE task_id=? AND left_at IS NULL", (tid,)) is None
        assert seen == []
        rows = W.prime(c, [done, closed], slim=slim)
        for tid in (done, closed):
            assert rows[tid]["visit"]["stage_id"] == rows[tid]["stage_id"]
            assert rows[tid]["snooze"] is None
        seen.clear()
        for tid in (done, closed):
            assert E.task(c, tid)["visit"] == rows[tid]["visit"]
        assert not any(" visits " in sql or " snoozes " in sql for sql in seen)


def record(c, key, cost, at=DEC):
    c.execute(
        "INSERT INTO events(id,created_at,action,detail) VALUES(?,?,'judge.spend',?)",
        (key, at, json.dumps({"cost_usd": cost})),
    )


def test_spend_plans_bound_small_deltas_and_cover_large_ones(planned):
    c = planned
    short = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + judge.NEW_SPEND_SQL, (1, 10, DEC, judge.SPEND_ACTION))]
    print("small delta", short)
    assert short == ["SEARCH events USING INTEGER PRIMARY KEY (rowid>? AND rowid<?)"]
    for sql, args in ((judge.MONTH_SPEND_SQL, (DEC,)), (judge.LARGE_SPEND_SQL, (DEC, 1, 3000))):
        steps = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, args)]
        print("spend", steps)
        assert steps == ["SEARCH events USING COVERING INDEX events_spend_cost (action=? AND created_at>?)"]
        # SQLite opens a deferred table cursor for an expression index. All values must come from the index.
        root = c.execute("SELECT rootpage FROM sqlite_schema WHERE name='events'").fetchone()[0]
        ops = list(c.execute("EXPLAIN " + sql, args))
        table = {r[2] for r in ops if r[1] == "OpenRead" and r[3] == root}
        assert not any(r[1] in ("Column", "Rowid", "SeekRowid", "FinishSeek") and r[2] in table for r in ops)


def spend_queries(company, expected):
    with company.read() as c, traced(c) as seen:
        assert judge.spent_this_month(c, DEC) == expected
        return [s for s in seen if "FROM events" in s]


def test_spend_cursor_includes_unrelated_events_and_skips_unchanged_tails(company, monkeypatch):
    monkeypatch.setattr(judge, "_SPEND", {})
    with company.transaction() as c:
        record(c, "first", 1)
    assert "events_spend_cost" in spend_queries(company, 1)[-1]
    assert spend_queries(company, 1) == [judge.NEWEST_EVENT_SQL]
    with company.transaction() as c:
        record(c, "next", 2)
        c.execute("INSERT INTO events(id,action,detail) VALUES('noise','other','unrelated')")
    short = spend_queries(company, 3)
    with company.read() as c:
        assert plan(c, short[-1]) == ["SEARCH events USING INTEGER PRIMARY KEY (rowid>? AND rowid<?)"]
    assert spend_queries(company, 3) == [judge.NEWEST_EVENT_SQL]
    with company.transaction() as c:
        c.executemany(
            "INSERT INTO events(id,action,detail) VALUES(?,'other','unrelated')",
            [(str(i),) for i in range(judge.SPEND_DELTA_ROWS + 1)],
        )
        record(c, "later", 4)
    burst = spend_queries(company, 7)
    assert "rowid>" in burst[-1] and "rowid<=" in burst[-1]
    with company.read() as c:
        assert plan(c, burst[-1]) == [
            "SEARCH events USING COVERING INDEX events_spend_cost (action=? AND created_at>?)"
        ]
    assert spend_queries(company, 7) == [judge.NEWEST_EVENT_SQL]


def test_old_reader_and_rolled_back_writer_leave_the_latest_spend_cursor_intact(company, monkeypatch):
    monkeypatch.setattr(judge, "_SPEND", {})
    with company.transaction() as c:
        record(c, "first", 1)
    with company.read_transaction() as old:
        assert judge.spent_this_month(old, DEC) == 1
        with company.transaction() as c:
            record(c, "next", 2)
        spend_queries(company, 3)
        assert judge.spent_this_month(old, DEC) == 1
        assert spend_queries(company, 3) == [judge.NEWEST_EVENT_SQL]
    with pytest.raises(RuntimeError), company.transaction() as c:
        record(c, "lost", 9)
        assert judge.spent_this_month(c, DEC) == 12
        raise RuntimeError("roll back")
    with company.transaction() as c:
        record(c, "lost", 4)
    spend_queries(company, 7)


def test_reused_event_tip_invalidates_the_total_even_when_the_rowid_is_unchanged(company, monkeypatch):
    monkeypatch.setattr(judge, "_SPEND", {})
    with company.transaction() as c:
        record(c, "before", 1)
    spend_queries(company, 1)
    with company.transaction() as c:
        c.execute("DELETE FROM events WHERE id='before'")
        record(c, "after", 2)
    assert "events_spend_cost" in spend_queries(company, 2)[-1]
    with company.transaction() as c:
        c.execute("DELETE FROM events")
    assert spend_queries(company, 0) == [judge.NEWEST_EVENT_SQL]
    assert not judge._SPEND


def test_memory_databases_with_the_same_event_id_do_not_share_spend(company, monkeypatch):
    monkeypatch.setattr(judge, "_SPEND", {})
    with company.read() as real:
        schema = [
            r[0]
            for r in real.execute(
                "SELECT sql FROM sqlite_schema WHERE name IN ('events','events_spend_cost') ORDER BY type DESC"
            )
        ]
    for cost in (1, 2):
        with closing(sqlite3.connect(":memory:")) as c:
            for sql in schema:
                c.execute(sql)
            record(c, "same", cost)
            borrowed = SimpleNamespace(execute=c.execute, total_changes=0, provenance_changes=0)
            assert judge.spent_this_month(borrowed, DEC) == cost


def test_decision_checks_before_writing_and_rechecks_under_the_meter(api, monkeypatch, inside_one_half_hour):
    store = api.app.state.store
    store.settings.decisions_monthly_usd = 10
    model = fake(api)
    original = judge.spent_this_month
    reads = []

    def counted(*args, **kwargs):
        if statement_scope.belongs(reads):
            reads.append(judge._METER.locked())
        return original(*args, **kwargs)

    monkeypatch.setattr(judge, "spent_this_month", counted)
    body = {"state": {"team": "Acme"}, "questions": QUESTIONS}
    with statement_scope.measuring(reads):
        post(api, "decisions", body)
    print("decision spend reads with meter lock", reads)
    assert reads == [False, True]
    with store.read() as c:
        remaining = 8 - original(c)
    spend(api, remaining)
    model.free = True
    writes = []
    transaction = store.transaction

    def counted_transaction(*args, **kwargs):
        if statement_scope.belongs(writes):
            writes.append(1)
        return transaction(*args, **kwargs)

    with monkeypatch.context() as patch, statement_scope.measuring(writes):
        patch.setattr(store, "transaction", counted_transaction)
        result = api.post("/api/v2/decisions", json=body, headers=headers())
    assert writes == []
    assert result.status_code == 429 and result.json()["error"]["code"] == "spend_cap"
    assert get(api, "decisions")["used_today"] == 1
    # A full actor allowance, invalid question or missing provider cannot mask the team's spend cap.
    monkeypatch.setitem(limits.CEILINGS, judge.DECIDE_CALL, {"day": 1})
    for questions in (QUESTIONS, {"bad": {}}):
        result = api.post("/api/v2/decisions", json={**body, "questions": questions}, headers=headers())
        assert result.status_code == 429 and result.json()["error"]["code"] == "spend_cap"
    api.app.state.judge = None
    result = api.post("/api/v2/decisions", json=body, headers=headers())
    assert result.status_code == 429 and result.json()["error"]["code"] == "spend_cap"
    assert len(model.calls) == len(events(api, X.ANA)) == 1
    assert judge._RESERVED[0] == 0
