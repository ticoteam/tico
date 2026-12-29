"""Query plans: the hot reads seek their indexes, whatever sqlite_stat1 says. Each class is one read family, its stats
the shapes that once sent it to a scan. Each test's database is a copy of one made once per module (Store.initialize,
the migrations' boot, or hubdb's migrations alone): making one is most of a plan test's time, and a plan depends only on
the schema and the stats the test writes."""

import json
import re
import sqlite3
from contextlib import closing

import pytest

from backend import agent_subscriptions as paid_by
from backend import automations, bot_stops, claim_loads, company_pause, credentials, events, execution
from backend import (
    execution_claims,
    file_library,
    fleet_check,
    health,
    holds,
    inbox_threads,
    login_holds,
    model_subscriptions,
)
from backend import rule_links, run_diagnostics, run_failures, start_places, task_quarantine, task_reads, task_wakes
from backend import threads
from backend import hubdb as H
from backend import task_requirements as R
from backend.auth import Identity
from backend.config import Settings
from backend.credentials import Vault
from backend.store import EVENT_TIER_SQL, Store
from backend.tests.helpers.migrations import boot
from backend.tests.helpers.model_keys_seed import seed, seed_agent_payers


def copy_of(template, path):
    with closing(sqlite3.connect(template)) as source, closing(sqlite3.connect(path)) as target:
        source.backup(target)
    return path


@pytest.fixture(scope="module")
def initialized(tmp_path_factory):
    path = tmp_path_factory.mktemp("initialized") / "hub.sqlite"
    Store(Settings(db_path=path)).initialize()
    return path


@pytest.fixture(scope="module")
def booted(tmp_path_factory):
    path = tmp_path_factory.mktemp("booted") / "hub.sqlite"
    boot(path)
    return path


@pytest.fixture(scope="module")
def migrated(tmp_path_factory):
    path = tmp_path_factory.mktemp("migrated") / "hub.db"
    H.connect(path).close()
    return path


# A company with many released holds and a few open ones, bots and jobs to match (the PR's bench seed).
START_BIG = [
    ("holds", None, "2000"),
    ("holds", "holds_open", "50 25 2 1 1"),
    ("holds", "holds_bot", "50 1"),
    ("holds", "holds_released", "1950 2 1 1"),
    ("holds", "holds_bot_kind", "2000 10 5 2"),
    ("bots", None, "200"),
    ("jobs", None, "50000"),
    ("tasks", None, "20000"),
]


# Stats from when holds was nearly empty, the shape that once sent another read to a scan (TestAddressed).
START_STALE = [("holds", None, "1"), ("holds", "holds_bot_kind", "1 1 1 1"), ("bots", None, "1"), ("jobs", None, "1")]


def start_plan(c, sql):
    return [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, ("ops",) * sql.count("?"))]


def start_seeks(steps, alias, index, columns):
    found = [p for p in steps if re.match(rf"SEARCH {alias} USING (COVERING )?INDEX {index} \({re.escape(columns)}", p)]
    assert found, steps


def no_scan(steps):
    assert not any(re.match(r"SCAN (h|h2|holds|j|j2|jobs)\b", p) for p in steps), steps


def trigger_update(trigger):
    """The UPDATE a trigger runs, with the row it fires on as a parameter."""
    return trigger.split(" BEGIN ", 1)[1].rsplit("; END", 1)[0].replace("NEW.id", "?")


WAITING = f"j.state='queued' AND j.held=0 AND NOT {execution.CLAIM_WAITING_SQL}"


class TestHoldsStartFailures:
    """Start failures read from the holds table (backend/holds.py) by its indexes, whatever sqlite_stat1 says: a run's claim
    error wait (the fold and input reads), every job's open start-failure holds, the task holds' reads, the bot's Needs-you
    item, Health's list, and the two triggers that end the holds (holds_job_ends, holds_cant_start_closes) each seek
    holds_open or holds_bot, never a scan of holds or jobs."""

    @pytest.fixture(params=[START_BIG, START_STALE], ids=["big", "stale"])
    def c(self, initialized, tmp_path, request):
        path = tmp_path / "hub.sqlite"
        copy_of(initialized, path)
        with sqlite3.connect(path) as setup:
            setup.execute("ANALYZE")
            setup.execute("DELETE FROM sqlite_stat1")
            setup.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", request.param)
        conn = sqlite3.connect(path)  # a fresh connection loads the stats
        conn.row_factory = sqlite3.Row
        yield conn
        conn.close()

    @pytest.mark.parametrize(
        "sql",
        [
            f"SELECT 1 FROM jobs j WHERE j.bot_id=? AND {WAITING}",  # the fold and the inputs a running turn takes
            # The claim's bots with work (Execution.candidate): one seek per bot's first queued run.
            "SELECT a.bot FROM assignments a JOIN bots b ON b.id=a.bot WHERE a.runner_id=? AND b.state='active' "
            f"AND EXISTS(SELECT 1 FROM jobs j WHERE j.bot_id=a.bot AND {WAITING})",
        ],
        ids=["jobs", "claim_bots"],
    )
    def test_a_runs_claim_error_wait_is_one_seek_of_its_open_hold(self, c, sql):
        steps = start_plan(c, sql)
        start_seeks(steps, "j( EXISTS)?", "jobs_queue", "bot_id=? AND state=?")
        start_seeks(steps, "h", "holds_open", "kind=? AND holdable_type=? AND holdable_id=?")
        no_scan(steps)

    @pytest.mark.parametrize(
        "sql",
        [holds.JOB_HOLDS_SQL, holds.claim_held_sql(), holds.claim_held_sql(many=True)],
        ids=["job_holds", "claim_held", "claim_held_many"],
    )
    def test_the_job_holds_reads_start_from_the_open_ones(self, c, sql):
        steps = start_plan(c, sql)
        start_seeks(steps, "(h|holds)", "holds_open", "kind=? AND holdable_type=?")
        no_scan(steps)

    @pytest.mark.parametrize("many", [False, True], ids=["one", "many"])
    def test_a_tasks_cant_start_holds_seek_the_open_ones(self, c, many):
        steps = start_plan(c, holds.cant_start_sql(many))
        start_seeks(steps, "h", "holds_open", "kind=? AND holdable_type=?")
        start_seeks(steps, "r", "sqlite_autoindex_tasks_1", "id=?")
        no_scan(steps)

    def test_the_bots_needs_you_item_seeks_its_open_holds(self, c):
        steps = start_plan(c, bot_stops.CLAIM_ITEM_SQL)
        start_seeks(steps, "holds", "holds_bot", "bot_id=?")
        no_scan(steps)

    @pytest.mark.parametrize("trigger", ["holds_job_ends", "holds_cant_start_closes"])
    def test_the_triggers_that_end_the_holds_seek_the_open_ones(self, c, trigger):
        sql = c.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (trigger,)).fetchone()[0]
        steps = start_plan(c, trigger_update(sql))
        start_seeks(steps, "holds", "holds_open", "kind=? AND holdable_type=?")
        no_scan(steps)

    def test_a_jobs_claim_error_open_or_last_released_is_one_seek_of_each_partial_index(self, c):
        steps = start_plan(c, bot_stops.JOB_CLAIM_SQL.replace("?1", "?"))
        start_seeks(steps, "holds", "holds_open", "kind=? AND holdable_type=? AND holdable_id=?")
        start_seeks(steps, "holds", "holds_released", "holdable_type=? AND holdable_id=? AND kind=?")
        no_scan(steps)

    def test_health_reads_the_open_claim_errors_alone(self, c):
        statements = []
        c.set_trace_callback(statements.append)
        bot_stops.claim_holds(c)
        c.set_trace_callback(None)
        assert len(statements) == 2, statements
        for sql in statements:
            steps = start_plan(c, sql)
            start_seeks(steps, "h", "holds_open", "kind=? AND holdable_type=?")
            no_scan(steps)


# A company with many released holds and a few open ones, bots and jobs to match (the PR's bench seed).
QUARANTINE_BIG = [
    ("holds", None, "2000"),
    ("holds", "holds_open", "50 25 2 1 1"),
    ("holds", "holds_bot", "50 1"),
    ("holds", "holds_released", "1950 2 1 1"),
    ("holds", "holds_bot_kind", "2000 10 5 2"),
    ("bots", None, "200"),
    ("jobs", None, "50000"),
]


# Stats from when holds was nearly empty, the shape that once sent another read to a scan (TestAddressed).
QUARANTINE_STALE = [
    ("holds", None, "1"),
    ("holds", "holds_bot_kind", "1 1 1 1"),
    ("bots", None, "1"),
    ("jobs", None, "1"),
]


def quarantine_plan(c, sql):
    return [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, ("ops",) * sql.count("?"))]


def seeks_open_holds(steps):
    """A step seeks the bot's open holds by one of the bot's indexes (the planner may take either: both are a seek)."""
    found = [p for p in steps if re.match(r"SEARCH qh (EXISTS )?USING INDEX holds_bot(_kind)? \(bot_id=\?", p)]
    assert found, steps


def no_holds_scan(steps):
    assert not any(p.startswith(("SCAN qh", "SCAN holds", "SCAN h")) for p in steps), steps


class TestHoldsQuarantine:
    """Quarantines read from the holds table (backend/holds.py) by its indexes, whatever sqlite_stat1 says: the claim's queued
    jobs and a waiting note seek a bot's open holds (holds_bot or holds_bot_kind), the cooldown sweep the open quarantines
    (holds_open), and a refusal's escalation the bot's holds of the day (holds_bot_kind). The bot list reads bots alone."""

    @pytest.fixture(params=[QUARANTINE_BIG, QUARANTINE_STALE], ids=["big", "stale"])
    def c(self, initialized, tmp_path, request):
        path = tmp_path / "hub.sqlite"
        copy_of(initialized, path)
        with sqlite3.connect(path) as setup:
            setup.execute("ANALYZE")
            setup.execute("DELETE FROM sqlite_stat1")
            setup.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", request.param)
        conn = sqlite3.connect(path)  # a fresh connection loads the stats
        conn.row_factory = sqlite3.Row
        yield conn
        conn.close()

    @pytest.mark.parametrize("bots", [None, ["ops"], [f"b{n:03}" for n in range(200)]], ids=["claim", "one", "prime"])
    def test_the_claims_queued_jobs_seek_the_bots_open_holds(self, c, bots):
        steps = quarantine_plan(c, execution.queued_jobs_sql(bots))
        seeks_open_holds(steps)
        no_holds_scan(steps)

    def test_a_waiting_note_seeks_its_recipients_open_holds(self, c):
        steps = quarantine_plan(c, "SELECT 1 FROM notes n WHERE n.to_actor=? AND " + task_quarantine.notes_free_sql())
        seeks_open_holds(steps)
        no_holds_scan(steps)

    def test_an_escalation_seeks_the_bots_holds_of_the_day(self, c):
        steps = quarantine_plan(c, H.QUARANTINE_SCOPES_SQL)
        assert any(p.startswith("SEARCH holds USING INDEX holds_bot_kind (bot_id=? AND kind=?") for p in steps), steps
        no_holds_scan(steps)

    def test_the_cooldown_sweep_seeks_open_quarantines(self, c):
        steps = quarantine_plan(c, H.COOLED_BOTS_SQL)
        assert any(p.startswith("SEARCH h USING INDEX holds_open (kind=? AND holdable_type=?)") for p in steps), steps
        assert not any(p.startswith(("SCAN h", "SCAN b")) for p in steps), steps

    def test_the_bot_list_reads_bots_alone(self, c):
        seen = []
        c.set_trace_callback(seen.append)
        try:
            H.bots(c)
        finally:
            c.set_trace_callback(None)
        assert seen == ["SELECT * FROM bots ORDER BY slug"], seen


# A company with many released holds and a few open ones (the PR's bench seed).
GUARD_BIG = [
    ("holds", None, "2000"),
    ("holds", "holds_open", "50 25 2 1 1"),
    ("holds", "holds_bot", "50 1"),
    ("holds", "holds_released", "1950 2 1 1 1"),
    ("holds", "holds_bot_kind", "2000 10 5 2"),
    ("automation_runs", None, "50000"),
]


# Stats from when holds was nearly empty, the shape that once sent another read to a scan (TestAddressed).
GUARD_STALE = [("holds", None, "1"), ("holds", "holds_bot_kind", "1 1 1 1"), ("automation_runs", None, "1")]


def guard_plan(c, sql):
    return [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, ("a",) * sql.count("?"))]


def guard_seeks(steps, alias, index, columns):
    assert [
        p for p in steps if re.match(rf"SEARCH {alias} USING (COVERING )?INDEX {index} \({re.escape(columns)}", p)
    ], steps
    assert not any(re.match(r"SCAN (g|holds)\b", p) for p in steps), steps


OPEN = "kind=? AND holdable_type=? AND holdable_id=?"


class TestHoldsAutomationGuard:
    """The run guard reads its holds from the holds table (backend/holds.py) by its indexes, whatever sqlite_stat1 says: the
    automation's open hold, the counts and task it changes on that hold, where a run goes when it can run again, and the last
    release the guard counts from each seek holds_open or holds_released, never a scan of holds."""

    @pytest.fixture(params=[GUARD_BIG, GUARD_STALE], ids=["big", "stale"])
    def c(self, initialized, tmp_path, request):
        path = tmp_path / "hub.sqlite"
        copy_of(initialized, path)
        with sqlite3.connect(path) as setup:
            setup.execute("ANALYZE")
            setup.execute("DELETE FROM sqlite_stat1")
            setup.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", request.param)
        conn = sqlite3.connect(path)  # a fresh connection loads the stats
        conn.row_factory = sqlite3.Row
        yield conn
        conn.close()

    def test_the_automations_open_hold_is_one_seek(self, c):
        guard_seeks(guard_plan(c, holds.OPEN_SQL), "holds", "holds_open", OPEN)

    @pytest.mark.parametrize(
        "sql",
        [
            "UPDATE holds INDEXED BY holds_open SET details=json_set(details,'$.arrivals',1),updated_at=? "
            f"WHERE {automations.OPEN_HOLD}",
            f"UPDATE holds INDEXED BY holds_open SET upkeep_task_id=?,updated_at=? WHERE {automations.OPEN_HOLD}",
        ],
        ids=["counted", "task"],
    )
    def test_what_a_hold_counts_changes_its_open_row_alone(self, c, sql):
        guard_seeks(guard_plan(c, sql), "holds", "holds_open", "kind=? AND holdable_type=? AND holdable_id=?")

    def test_where_a_run_goes_next_seeks_its_automations_open_hold(self, c):
        steps = guard_plan(
            c,
            f"UPDATE automation_runs SET status={automations.RUNNABLE},wake_at=NULL WHERE status='waiting' AND wake_at<=?",
        )
        guard_seeks(steps, "g", "holds_open", "kind=? AND holdable_type=? AND holdable_id=?")

    def test_the_guard_counts_from_the_last_release_by_one_seek(self, c):
        guard_seeks(
            guard_plan(c, automations.LAST_RELEASE_SQL),
            "holds",
            "holds_released",
            "holdable_type=? AND holdable_id=? AND kind=?",
        )


# No stats (Tico never runs ANALYZE), stats that call holds tiny, and stats that call holds_open unselective.
FAILING_STATS = {
    "none": None,
    "tiny": [("holds", None, "10"), ("holds", "holds_open", "10 10 10 10 10")],
    "unselective": [("holds", None, "100000"), ("holds", "holds_open", "50 50 25 5 5")],
}


class TestFailingHold:
    """One bot's `failing` hold (holds.get) and the held list (run_failures.held) seek holds_open, and the claim's read of
    every open hold (claim_loads.open_holds, where it finds each bot's failing hold) walks holds_bot, never the whole of
    holds, whatever sqlite_stat1 says: holds keeps every release as history, so it only grows (PR #3973 moved run_backoff,
    one row per bot, into it)."""

    @pytest.mark.parametrize("stats", list(FAILING_STATS.values()), ids=list(FAILING_STATS))
    def test_failing_hold_reads_seek_holds_open(self, initialized, tmp_path, stats):
        path = tmp_path / "hub.sqlite"
        copy_of(initialized, path)
        if stats:
            c = sqlite3.connect(path)
            c.execute("ANALYZE")
            c.execute("DELETE FROM sqlite_stat1")
            c.executemany("INSERT INTO sqlite_stat1(tbl, idx, stat) VALUES (?,?,?)", stats)
            c.commit()
            c.close()
        c = sqlite3.connect(path)  # a fresh connection loads the stats
        c.row_factory = sqlite3.Row
        seen: list[str] = []
        c.set_trace_callback(seen.append)
        try:
            assert claim_loads.open_holds(c) == {}
            assert holds.get(c, holds.FAILING, "bot", "ops") is None
            assert run_failures.held(c) == []
        finally:
            c.set_trace_callback(None)
        reads = [s for s in seen if "FROM holds" in s]
        assert len(reads) == 3, reads
        for sql in reads:  # the trace has the values written in
            plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql)]
            if "holds_bot" in sql:  # every open hold: the partial index of open holds, whole
                assert plan and all("USING INDEX holds_bot" in p for p in plan if "holds" in p), (sql, plan)
                continue
            assert "USING INDEX holds_open (kind=? AND holdable_type=?" in plan[0], (sql, plan)
            assert not any(p.startswith("SCAN holds") for p in plan), (sql, plan)


# Stats a server analysed while `holds` was small, or skewed toward its history (SQLite 3.54.1).
PAUSED_BIG = [
    ("holds", None, "100000"),
    ("holds", "holds_open", "100000 2 2 1 1"),
    ("holds", "holds_bot", "100000 100000"),
    ("holds", "holds_released", "100000 50000 1 1 1"),
]


PAUSED_SKEW = [
    ("holds", None, "10"),
    ("holds", "holds_open", "5000 5000 5000 5000 5000"),
    ("holds", "holds_bot", "5000 5000"),
    ("holds", "holds_released", "1 1 1 1 1"),
]


PAUSED_TINY = [("holds", None, "1"), ("holds", "holds_open", "1 1 1 1 1"), ("holds", "holds_bot", "1 1")]


class TestHoldsPaused:
    """The pauses' reads and the bots.state switch of pauses and quarantines (backend/company_pause.py, holds._switch)
    plan from the holds indexes whatever sqlite_stat1 says. `holds` keeps every released hold as history, so a scan of the
    table grows with it; the open holds are a few dozen rows in holds_open (a partial index on released_at IS NULL)."""

    @pytest.mark.parametrize("stats", [PAUSED_BIG, PAUSED_SKEW, PAUSED_TINY], ids=["big", "skew", "tiny"])
    def test_pause_reads_and_the_state_switch_search_holds_open_even_with_stale_stats(
        self, initialized, tmp_path, stats
    ):
        path = tmp_path / "hub.sqlite"
        copy_of(initialized, path)
        with sqlite3.connect(path) as c:
            c.execute("INSERT INTO bots(id,slug,state,created_at) VALUES('ops','ops','active',?)", (H.now(),))
            c.execute("ANALYZE")
            c.execute("DELETE FROM sqlite_stat1 WHERE tbl='holds'")
            c.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", stats)
        c = sqlite3.connect(path)  # a fresh connection loads the stale stats
        c.row_factory = sqlite3.Row
        seen: list[str] = []
        c.set_trace_callback(seen.append)
        try:
            assert company_pause.record(c) is None
            company_pause.pause_bot(c, "human:ana", "ops")
            holds.put(c, holds.QUARANTINE, "bot", "ops", actor="bot:ops")
            holds.release(
                c, holds.QUARANTINE, "bot", "ops", actor="human:ana", how="person"
            )  # the switch: back to paused
            assert c.execute("SELECT state FROM bots WHERE id='ops'").fetchone()[0] == "paused"
            company_pause.resume_bot(c, "human:ana", "ops")
            assert c.execute("SELECT state FROM bots WHERE id='ops'").fetchone()[0] == "active"
        finally:
            c.set_trace_callback(None)
            c.rollback()
        reads = sorted(
            {s for s in seen if ("FROM holds" in s or s.startswith("UPDATE holds")) and not s.startswith("EXPLAIN")}
        )
        switch = [s for s in reads if s.lstrip().upper().startswith("UPDATE BOTS SET STATE=CASE")]
        assert switch, reads  # a release's switch: which stopping hold is still open on the bot
        assert len(reads) >= 3, reads
        for sql in reads:
            plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql)]
            on_holds = [step for step in plan if step.startswith(("SCAN holds", "SEARCH holds"))]
            assert on_holds and all("INDEX holds_open" in step for step in on_holds), (sql, plan)
            if sql in switch:  # one seek per stopping kind (holds.STATE_KINDS)
                assert len(on_holds) == len(holds.STATE_KINDS), (sql, plan)


# Stats under which the planner scans the whole table for "every open hold" (SQLite 3.54.1), and the analysed-small
# table a new server has.
LOGIN_BIG = [
    ("holds", None, "100000"),
    ("holds", "holds_open", "100000 2 2 1 1"),
    ("holds", "holds_bot", "100000 100000"),
    ("holds", "holds_released", "100000 50000 1 1 1"),
]


LOGIN_SKEW = [
    ("holds", None, "10"),
    ("holds", "holds_open", "5000 5000 5000 5000 5000"),
    ("holds", "holds_bot", "5000 5000"),
    ("holds", "holds_released", "1 1 1 1 1"),
]


LOGIN_TINY = [("holds", None, "1"), ("holds", "holds_open", "1 1 1 1 1"), ("holds", "holds_bot", "1 1")]


class TestHoldsUsageLimit:
    """The login holds' reads (backend/login_holds.py, claim_loads.open_holds) plan from the holds indexes whatever
    sqlite_stat1 says. `holds` keeps every released hold as history, so a scan of the table grows with it; the open holds
    are a few dozen rows in holds_open and holds_bot (partial indexes on released_at IS NULL)."""

    @pytest.mark.parametrize("stats", [LOGIN_BIG, LOGIN_SKEW, LOGIN_TINY], ids=["big", "skew", "tiny"])
    def test_login_hold_reads_search_the_open_holds_indexes_even_with_stale_stats(self, initialized, tmp_path, stats):
        path = tmp_path / "hub.sqlite"
        copy_of(initialized, path)
        with sqlite3.connect(path) as c:
            c.execute("ANALYZE")
            c.execute("DELETE FROM sqlite_stat1 WHERE tbl='holds'")
            c.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", stats)
        c = sqlite3.connect(path)  # a fresh connection loads the stale stats
        c.row_factory = sqlite3.Row
        seen: list[str] = []
        c.set_trace_callback(seen.append)
        try:
            assert claim_loads.open_holds(c) == {}
            assert login_holds.every(c) == []
            assert login_holds.on_runner(c, "mac") == []
            assert not login_holds.for_attempt(c, "a1")
            assert login_holds.get(c, "mac", "default", "claude") == {}
            assert not c.execute(holds.ANY_LOGIN_HOLD_SQL).fetchone()
            login_holds.clear(c, "mac", "default", "claude")
        finally:
            c.set_trace_callback(None)
            c.rollback()
        reads = sorted({s for s in seen if s.startswith(("SELECT", "UPDATE holds")) and " holds " in s})
        assert len(reads) >= 6 and any(s.startswith("UPDATE holds") for s in reads), reads
        for sql in reads:
            plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, ("x",) * sql.count("?"))]
            # Each step on holds walks a partial index of the open holds (a SEARCH, or a SCAN of those few rows on an
            # older SQLite), never the table and its history.
            on_holds = [step for step in plan if step.startswith(("SCAN holds", "SEARCH holds"))]
            assert on_holds and all("INDEX holds_open" in step or "INDEX holds_bot" in step for step in on_holds), (
                sql,
                plan,
            )


# No stats (Tico never runs ANALYZE), and stats that make the task-leading covering index look cheap.
LIVE_STATS = {
    "none": None,
    "history": [
        ("attempts", None, "600000"),
        ("attempts", "attempts_task_bot_state_started", "600000 3 2 2 1"),
        ("attempts", "attempts_live_lease", "40 1 1"),
    ],
}


class TestLiveTasks:
    """The claim's live-turn fences (execution_claims.live_tasks and live_lanes) read the partial index of live attempts,
    whatever sqlite_stat1 says: attempts keeps every finished turn, and without the hint live_tasks walked the covering
    attempts_task_bot_state_started over every task-linked attempt ever run, on each populated claim and its writer
    recheck."""

    @pytest.mark.parametrize("stats", list(LIVE_STATS.values()), ids=list(LIVE_STATS))
    def test_live_turn_fences_read_only_the_live_attempts(self, initialized, tmp_path, stats):
        path = tmp_path / "hub.sqlite"
        copy_of(initialized, path)
        if stats:
            c = sqlite3.connect(path)
            c.execute("ANALYZE")
            c.execute("DELETE FROM sqlite_stat1")
            c.executemany("INSERT INTO sqlite_stat1(tbl, idx, stat) VALUES (?,?,?)", stats)
            c.commit()
            c.close()
        c = sqlite3.connect(path)  # a fresh connection loads the stats
        seen: list[str] = []
        c.set_trace_callback(seen.append)
        try:
            assert execution_claims.live_tasks(c) == frozenset()
            assert execution_claims.live_lanes(c) == frozenset()
        finally:
            c.set_trace_callback(None)
        reads = [s for s in seen if "FROM attempts" in s]
        assert len(reads) == 2, reads
        for sql in reads:
            plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql)]
            assert plan == ["SCAN attempts USING INDEX attempts_live_lease"], (sql, plan)


AT = "2026-10-15T12:00:00.000000Z"


WATCHED = ("credentials", "humans", "bot_config", "credential_grants", "k", "g", "p", "bc")


def cred_plans(c, run):
    seen: list[str] = []
    c.set_trace_callback(seen.append)
    try:
        run()
    finally:
        c.set_trace_callback(None)
    return {
        sql: [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql)]
        for sql in dict.fromkeys(seen)
        if sql.lstrip().upper().startswith("SELECT")
    }


def scans(found):
    return {
        sql: plan for sql, plan in found.items() if any(p.startswith(tuple(f"SCAN {t}" for t in WATCHED)) for p in plan)
    }


class TestCredentialUse:
    """`credentials.usable` (a Finance connection's key check, run at connect and for every connection on every sync) reads
    only the one credential's rows by key. Its first version scanned credentials (`owned`), bot_config (`effective_grant`'s
    join) and humans (the owner by email); these plans keep those scans from coming back."""

    @pytest.fixture
    def c(self, initialized, tmp_path):
        path = tmp_path / "hub.sqlite"
        copy_of(initialized, path)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO credentials(id,name,kind,created_at,updated_at,updated_by,created_by) "
            "VALUES('key','key','token',?,?,'human:ana','human:ana')",
            (AT, AT),
        )
        conn.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at) "
            "VALUES('g1','key','bot:books','human:ana',?),('g2','key','human:ben','human:ana',?)",
            (AT, AT),
        )
        yield conn
        conn.close()

    def test_effective_grant_seeks_the_grant_and_its_bot_by_key(self, c):
        found = cred_plans(c, lambda: credentials.effective_grant(c, "key", "bot:books"))
        [plan] = found.values()
        assert any(p.startswith("SEARCH g USING INDEX credential_grant_active") for p in plan), plan
        assert not scans(found), found

    @pytest.mark.parametrize(
        "who",
        [
            Identity("human:ben", "human", email="ben@acme.example"),
            Identity("human:cara", "human", email="cara@acme.example"),
            Identity("human:ana", "owner", email="ana@acme.example"),
            Identity("bot:books", "bot"),
            Identity("bot:other", "bot"),
        ],
        ids=["person-granted", "person-not", "owner", "bot-granted", "bot-not"],
    )
    def test_usable_reads_only_this_credentials_rows(self, c, who):
        found = cred_plans(c, lambda: credentials.usable(c, who, "key", ("ana@acme.example",)))
        assert found, "usable ran no statement"
        assert not scans(found), scans(found)


# Stats from when the install was small (analysed with a few rows): a scan looks as cheap as a seek.
KEYS_STALE = [
    ("computer_subscriptions", None, "2"),
    ("computer_subscriptions", "sqlite_autoindex_computer_subscriptions_1", "2 1 1"),
    ("model_subscriptions", None, "2"),
    ("credentials", None, "2"),
    ("credential_grants", None, "3"),
    ("credential_grants", "credential_grant_active", "3 1 1"),
    ("credential_grants", "credential_grants_subject", "3 2"),
    ("bot_config", None, "1"),
]


def hub(initialized, tmp_path, stats):
    path = copy_of(initialized, tmp_path / "hub.sqlite")
    store = Store(Settings(db_path=path))
    vault = Vault(store)
    with store.transaction() as c:
        runners, bots = seed(c, vault, computers=10, subscriptions=20, bots=20)
        seed_agent_payers(c, runners, bots)
    with sqlite3.connect(path) as c:
        c.execute("ANALYZE")
        if stats is not None:
            c.execute("DELETE FROM sqlite_stat1")
            c.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", stats)
    c = sqlite3.connect(path)  # a fresh connection loads the stats
    c.row_factory = sqlite3.Row
    return c, vault, runners, bots


def keys_plans(c, call):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        call()
    finally:
        c.set_trace_callback(None)
    return {
        sql: [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, ("x",) * sql.count("?"))]
        for sql in dict.fromkeys(s for s in seen if s.lstrip().upper().startswith(("SELECT", "WITH")))
    }


class TestModelKeys:
    """Every runner polls `GET runner-model-credentials` (backend/model_subscriptions.py keys_for) and every claim reads the
    agent's selected payer (model_subscriptions.for_claim). Lookups by computer or agent must seek by key, whatever
    sqlite_stat1 says. The Computers page reads
    every computer's key in one pass (key_listing)."""

    @pytest.mark.parametrize("stats", [None, KEYS_STALE], ids=["analysed", "stale"])
    def test_the_key_poll_seeks_the_computers_key_and_scans_nothing(self, initialized, tmp_path, stats):
        c, vault, runners, _ = hub(initialized, tmp_path, stats)
        reply, _ = model_subscriptions.keys_for(c, vault, runners[0], "claude")  # the computer's own key
        assert reply["credentials"][0]["source"] == "computer"
        found = keys_plans(c, lambda: model_subscriptions.keys_for(c, vault, runners[-1], "claude"))  # the shared key
        [key] = [p for sql, p in found.items() if "FROM computer_subscriptions g" in sql]
        assert any(
            "SEARCH g USING INDEX sqlite_autoindex_computer_subscriptions_1 (runner_id=? AND runtime=?)" in p
            for p in key
        ), key
        assert any(p.startswith("SEARCH s USING INDEX sqlite_autoindex_model_subscriptions_1") for p in key), key
        assert any(p.startswith("SEARCH cr USING INDEX sqlite_autoindex_credentials_1") for p in key), key
        assert not [p for plan in found.values() for p in plan if p.startswith("SCAN")], found

    @pytest.mark.parametrize("stats", [None, KEYS_STALE], ids=["analysed", "stale"])
    def test_a_bots_payer_is_sought_by_agent_and_provider_indexes(self, initialized, tmp_path, stats):
        c, _, runners, bots = hub(initialized, tmp_path, stats)
        runner = {"id": runners[0], "capabilities": '["attempt_credentials_v1"]'}
        config = {"runtime": "claude"}
        assert (
            model_subscriptions.for_claim(c, runner, config, bot=bots[1])[0]["subscription"]["kind"] == "anthropic_key"
        )
        found = keys_plans(c, lambda: model_subscriptions.for_claim(c, runner, config, bot=bots[1]))
        # agent_subscriptions.read: the agent's picks, then each provider once; a person's pool and a delegated grant
        # (none of this agent's) are read the same way, by their own statements.
        found.update(keys_plans(c, lambda: paid_by._pool_members(c, {"human:ana"})))
        found.update(keys_plans(c, lambda: paid_by._grants(c, [{"bot": bots[1]}])))
        [picks] = [p for sql, p in found.items() if sql.startswith("SELECT p.*,s.owner_id AS reconnect_owner")]
        [providers] = [p for sql, p in found.items() if sql.startswith("SELECT s.*,m.value AS payer_usage")]
        [pool] = [p for sql, p in found.items() if "model_subscriptions_plan_pool" in sql]
        [grants] = [p for sql, p in found.items() if "JOIN credential_grants parent" in sql]
        assert picks == [
            "SEARCH p USING INDEX sqlite_autoindex_agent_subscriptions_1 (bot=? AND runtime=?)",
            "SEARCH s USING INDEX sqlite_autoindex_model_subscriptions_1 (id=?) LEFT-JOIN",
        ], picks
        assert any(p.startswith("SEARCH s USING INDEX sqlite_autoindex_model_subscriptions_1") for p in providers), (
            providers
        )
        assert any(p.startswith("SEARCH model_subscriptions USING INDEX model_subscriptions_plan_pool") for p in pool)
        assert any(p.startswith("SEARCH p USING INDEX sqlite_autoindex_agent_subscriptions_1") for p in grants), grants
        # By its id, or (stale stats) by its subject, the agent's owner: either way one person's grants, never all.
        assert any(p.startswith("SEARCH parent USING INDEX") for p in grants), grants
        assert not [p for p in [*picks, *providers, *pool, *grants] if p.startswith("SCAN")], found
        by_key = c.execute("EXPLAIN QUERY PLAN SELECT id FROM model_subscriptions WHERE credential_id=?", ("x",))
        assert [r[3] for r in by_key] == [
            "SEARCH model_subscriptions USING INDEX model_subscriptions_credential (credential_id=?)"
        ]

    @pytest.mark.parametrize("stats", [None, KEYS_STALE], ids=["analysed", "stale"])
    def test_the_computers_page_reads_every_local_key_in_one_pass(self, initialized, tmp_path, stats):
        """One read for the computers' local keys, with each provider and credential sought by id."""
        c, _, runners, _ = hub(initialized, tmp_path, stats)
        found = keys_plans(c, lambda: model_subscriptions.key_listing(c))
        listing = model_subscriptions.key_listing(c)
        assert set(listing) == set(runners[: len(runners) * 4 // 5])
        [key] = [p for sql, p in found.items() if "FROM computer_subscriptions g" in sql]
        assert any(p.startswith("SEARCH s USING INDEX sqlite_autoindex_model_subscriptions_1") for p in key), key
        assert any(p.startswith("SEARCH cr USING INDEX sqlite_autoindex_credentials_1") for p in key), key
        assert [p for p in key if p.startswith("SCAN")] in (
            ["SCAN g"],
            ["SCAN g USING INDEX sqlite_autoindex_computer_subscriptions_1"],
        ), key


ADDRESSED_STALE = [
    ("messages", None, "16000"),
    ("messages", "messages_conversation", "16000 2"),
    ("message_deliveries", None, "5000000"),
    ("conversations", None, "900000"),
]


# Stats under which the planner picks message_deliveries_recipient (every delivery of the person) over the partial index,
# found by a grid of stale stats on SQLite 3.54.1: the INDEXED BY pin must hold against them too.
RECIPIENT_STALE = [
    ("messages", None, "2"),
    ("messages", "sqlite_autoindex_messages_1", "1 1"),
    ("message_deliveries", None, "10"),
    ("message_deliveries", "message_deliveries_addressed", "5000000 5000000"),
    ("conversations", None, "10"),
    ("conversations", "sqlite_autoindex_conversations_1", "1 1"),
]


class TestAddressed:
    """The Inbox's open @s on task threads (backend/inbox_threads.py, task_mentions) plan from the person's deliveries whatever
    sqlite_stat1 says. TIDY's stale stats (messages analysed when small) once put messages first: a scan of every message a call,
    which grew to minutes and queued every other request behind it (v0.5.56, Nov 3)."""

    @pytest.mark.parametrize("people_only", [False, True], ids=["all", "people"])
    @pytest.mark.parametrize("stats", [ADDRESSED_STALE, RECIPIENT_STALE], ids=["stale", "recipient-index"])
    def test_addressed_reads_the_persons_deliveries_first_even_with_stale_stats(
        self, initialized, tmp_path, stats, people_only
    ):
        path = tmp_path / "hub.sqlite"
        copy_of(initialized, path)
        c = sqlite3.connect(path)
        c.execute("ANALYZE")
        c.execute("DELETE FROM sqlite_stat1")
        c.executemany("INSERT INTO sqlite_stat1(tbl, idx, stat) VALUES (?,?,?)", stats)
        c.commit()
        c.close()
        c = sqlite3.connect(path)  # a fresh connection loads the stale stats
        c.row_factory = sqlite3.Row
        seen = []
        c.set_trace_callback(seen.append)
        try:
            assert inbox_threads.task_mentions(c, "human:ana", people_only=people_only) == []
        finally:
            c.set_trace_callback(None)
        [sql] = [s for s in seen if "FROM message_deliveries d" in s]
        plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, ("human:ana",) * sql.count("?"))]
        # The roots-first cap (thread_rail.newest_roots) runs the read as a co-routine: its first table read is deliveries.
        first = next(p for p in plan if p.startswith(("SEARCH", "SCAN")))
        assert "message_deliveries_addressed" in first, plan
        assert not any(p.startswith(("SCAN m", "SCAN cv", "SCAN d")) for p in plan), plan

    def test_subtree_unread_seeks_human_messages_and_the_readers_deliveries_with_stale_stats(
        self, initialized, tmp_path
    ):
        path = tmp_path / "hub.sqlite"
        copy_of(initialized, path)
        with sqlite3.connect(path) as c:
            c.execute("ANALYZE")
            c.execute("DELETE FROM sqlite_stat1")
            c.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", ADDRESSED_STALE)
        with sqlite3.connect(path) as c:
            c.row_factory = sqlite3.Row
            v = threads.Viewer(None, Identity("human:ana", "human"))
            v._backfill = 0
            sql, args = threads._subtree_unread_sql(c, v, ["root"])
            plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, args)]
        assert any("SEARCH m USING INDEX messages_thread_human" in p for p in plan), plan
        assert any(p.startswith("SEARCH d ") and "recipient=?" in p for p in plan), plan
        assert not any(p.startswith(("SCAN m", "SCAN d")) for p in plan), plan


# A year of a busy company: every delivery ever made, a few hundred of them waiting for each reader.
DELIVERIES_BIG = [
    ("messages", None, "900000"),
    ("messages", "sqlite_autoindex_messages_1", "900000 1"),
    ("messages", "messages_conversation", "900000 12"),
    ("message_deliveries", None, "5000000"),
    ("message_deliveries", "message_deliveries_thread", "5000000 60 6"),
    ("message_deliveries", "message_deliveries_recipient", "5000000 25000 1 1"),
    ("message_deliveries", "message_deliveries_addressed", "400000 2000 1"),
    ("message_deliveries", "message_deliveries_waiting", "60000 300 1"),
    ("message_deliveries", "message_deliveries_waiting_thread", "60000 300 5 1 1 1"),
    ("conversations", None, "80000"),
    ("conversations", "sqlite_autoindex_conversations_1", "80000 1"),
    ("thread_followers", None, "120000"),
]


class TestDeliveriesOfAReader:
    """Catch up's and the Inbox count's reads of one person's deliveries start from that person's own index entries, then
    read each thread and message by its key, whatever sqlite_stat1 says."""

    @pytest.fixture(
        params=[DELIVERIES_BIG, ADDRESSED_STALE, RECIPIENT_STALE, []], ids=["big", "stale", "recipient-index", "none"]
    )
    def c(self, initialized, tmp_path, request):
        path = tmp_path / "hub.sqlite"
        copy_of(initialized, path)
        with closing(sqlite3.connect(path)) as setup, setup:
            setup.execute("ANALYZE")
            setup.execute("DELETE FROM sqlite_stat1")
            setup.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", request.param)
        with closing(sqlite3.connect(path)) as conn:  # a fresh connection loads the stats
            conn.row_factory = sqlite3.Row
            yield conn

    def test_the_roots_with_a_waiting_delivery_read_the_waiting_index_alone(self, c):
        v = threads.Viewer(None, Identity("human:ana", "human"))
        v._backfill = 0
        plan = seek_plan(c, threads._to_viewer_roots(c, v), {"me": "human:ana"})
        reads = [p for p in plan if p.startswith(("SEARCH", "SCAN"))]
        assert reads[0].startswith("SEARCH d USING COVERING INDEX message_deliveries_waiting_thread (recipient=?"), plan
        assert [p.split()[1] for p in reads[:4]] == ["d", "s", "f", "m"], plan  # a message only past its thread's mark
        assert not any(p.startswith("SCAN") for p in reads), plan

    def test_the_messages_that_name_a_reader_come_from_their_addressed_deliveries(self, c):
        plan = seek_plan(c, inbox_threads.MENTION_VERSIONS_SQL, ("human:ana",))
        reads = [p for p in plan if p.startswith(("SEARCH", "SCAN"))]
        assert reads[0].startswith("SEARCH d USING INDEX message_deliveries_addressed (recipient=?"), plan
        assert reads[1].startswith("SEARCH m USING INDEX sqlite_autoindex_messages_1 (id=?"), plan
        assert [p for p in reads if p.startswith("SCAN")] in ([], ["SCAN g"]), plan  # g: a row a thread, not a table


class TestReviewCommits:
    """A second review's named commits (backend/task_requirements.py `_named_commits`) read the review room's own messages by
    the room's index. With no sqlite_stat1, as on TIDY, SQLite took the kind index for its date order and read every say in
    the company for each review: 19 ms a review, eleven reviews in one Needs you build (Nov 19)."""

    def test_a_reviews_named_commits_read_the_review_rooms_messages_by_its_index(self, initialized, tmp_path):
        path = tmp_path / "hub.sqlite"
        copy_of(initialized, path)
        c = sqlite3.connect(path)
        if c.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone():
            c.execute("DELETE FROM sqlite_stat1")  # no stats, as TIDY has none
            c.commit()
            c.close()
            c = sqlite3.connect(path)
        seen = []
        c.set_trace_callback(seen.append)
        try:
            assert R._named_commits(c, {"id": "task-1", "conversation_id": "room-1"}, []) == []
        finally:
            c.set_trace_callback(None)
        [sql] = [s for s in seen if "FROM messages m" in s]
        plan = [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + sql, ("x",) * sql.count("?"))]
        assert "messages_conversation" in plan[0], plan


OLD_ACTIVE_PEOPLE_SQL = (
    "SELECT h.id FROM humans h WHERE NOT EXISTS (SELECT 1 FROM registry_metadata m, "
    "json_each(CASE WHEN json_valid(m.value) THEN m.value ELSE '{}' END, '$.people') p "
    "WHERE m.key='people' AND json_extract(p.value, '$.id') = h.id "
    "AND (json_extract(p.value, '$.hidden') OR json_extract(p.value, '$.directory_left') "
    "OR json_extract(p.value, '$.sign_in') = 0))"
)


def seek_plan(c, sql, args=()):
    return [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + sql, args)]


def statements(c, call):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        call()
    finally:
        c.set_trace_callback(None)
    return seen


class TestSeekingReads:
    """Reads that ran on hot paths as scans now seek: a bot's status change finds its tasks through indexes inside the
    writer (task_reads.status_moved), the roster's people who cannot act are read once per statement, not once per person
    (task_requirements.ACTIVE_PEOPLE_SQL), and the company-wide file library pages through an ordered index
    (file_library.scan). Each keeps its answer."""

    @pytest.fixture
    def c(self, migrated, tmp_path):
        with closing(H.connect(copy_of(migrated, tmp_path / "hub.db"))) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")  # bare rows: no bots, stages or pipelines behind them
            yield conn

    def test_a_restart_finds_leased_runs_without_reading_every_run(self, c):
        [found] = [q for q in statements(c, lambda: start_places.restore_waits(c)) if "FROM attempts" in q]
        steps = seek_plan(c, found)
        assert any("INDEX attempts_live_lease" in step for step in steps), steps

    def test_a_bots_status_change_finds_its_tasks_through_indexes_and_only_its_open_ones(self, c, monkeypatch):
        at = "2026-12-01T00:00:00Z"
        for tid, owner, status in (
            ("owned", "bot:ops", "open"),
            ("on-visit", "human:ana", "open"),
            ("on-stage", "human:ana", "open"),
            ("withdrawn", "human:ana", "open"),
            ("left", "human:ana", "open"),
            ("closed", "human:ana", "closed"),
            ("other", "human:ana", "open"),
        ):
            c.execute("INSERT INTO tasks(id,owner_id) VALUES(?,?)", (tid, owner))  # a task starts open
            c.execute(
                "INSERT OR REPLACE INTO task_move_guards(id,open,task_id) VALUES(1,1,?)", (tid,)
            )  # as move() does
            c.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))
        for vid, tid, stage, left in (
            ("v1", "on-visit", "s-a", None),
            ("v2", "on-stage", "s-review", None),
            ("v3", "withdrawn", "s-a", None),
            ("v4", "left", "s-gone", at),
            ("v5", "closed", "s-review", None),
            ("v6", "other", "s-a", None),
        ):
            c.execute(
                "INSERT INTO visits(id,task_id,stage_id,entered_at,entered_how,left_at,how) VALUES(?,?,?,?,'new',?,?)",
                (vid, tid, stage, at, left, "met" if left else None),
            )
        for rid, stage, visit, person, withdrawn in (
            ("r1", None, "v1", "bot:ops", None),
            ("r2", "s-review", None, "bot:ops", None),
            ("r3", None, "v3", "bot:ops", at),
            ("r4", "s-gone", None, "bot:ops", None),
            ("r5", None, "v6", "bot:other", None),
        ):
            c.execute(
                "INSERT INTO requirements(id,stage_id,visit_id,kind,person_id,created_at,withdrawn_at) "
                "VALUES(?,?,?,'ok',?,?,?)",
                (rid, stage, visit, person, at, withdrawn),
            )
        sent = []
        monkeypatch.setattr(task_reads, "_send", lambda _c, ids, kind: sent.append((sorted(ids), kind)))
        monkeypatch.setattr(task_reads, "_tells", lambda _c, ids, _actors: ids)  # bare rows wait on nobody
        ran = statements(c, lambda: task_reads.status_moved(c, ["ops"]))
        assert sent == [(["on-stage", "on-visit", "owned"], "status")]
        found = [s for s in ran if "FROM requirements" in s]
        assert len(found) == 1
        steps = seek_plan(c, found[0])
        assert not [s for s in steps if s.startswith("SCAN v")], steps  # never every open visit, inside the writer
        assert any("visits_stage_open" in s for s in steps) and any("requirements_person" in s for s in steps), steps

    def test_a_delta_past_its_cap_is_a_full_read(self, c):
        visible = "1"
        c.executemany(
            "INSERT INTO changes(topic,kind,subject_id,created_at) VALUES('tasks','visit',?,'2026-12-01T00:00:00Z')",
            [(f"t{i}",) for i in range(task_reads.CAP)],
        )
        after = f"0.{task_reads.access(visible)}"
        was, _ = task_reads.changed(c, after, visible)
        assert len(was) == task_reads.CAP
        c.execute("INSERT INTO changes(topic,kind,subject_id,created_at) VALUES('tasks','visit','t0','2026-12-01')")
        assert task_reads.changed(c, after, visible) is not None  # a task seen again is no new one
        c.execute("INSERT INTO changes(topic,kind,subject_id,created_at) VALUES('tasks','visit','late','2026-12-01')")
        assert task_reads.changed(c, after, visible) is None

    @pytest.mark.parametrize(
        "people",
        [
            [
                {"id": "gone", "hidden": True},
                {"id": "dropped", "directory_left": 1},
                {"id": "off", "sign_in": False},
                {"id": "off-zero", "sign_in": 0},
                {"id": "on-text", "sign_in": "0"},  # text '0' is not the number 0 in SQL
                {"id": "hidden-text", "hidden": "yes"},  # text that reads as 0 is not true
                {"id": "hidden-one", "hidden": "1"},
                {"id": 7, "hidden": True},  # a number matches its text id
                {"id": "here", "sign_in": True},
                {"hidden": True},  # no id: hides nobody
            ],
            "not json",
        ],
    )
    def test_the_people_who_can_act_are_read_once_per_statement_with_the_same_answer(self, c, people):
        for ident in ("gone", "dropped", "off", "off-zero", "on-text", "hidden-text", "hidden-one", "7", "here", "new"):
            c.execute("INSERT INTO humans(id) VALUES(?)", (ident,))
        value = people if isinstance(people, str) else json.dumps({"people": people})
        c.execute("INSERT INTO registry_metadata VALUES('people',?)", (value,))
        want = {row[0] for row in c.execute(OLD_ACTIVE_PEOPLE_SQL)}
        assert {row[0] for row in c.execute(R.ACTIVE_PEOPLE_SQL)} == want
        if not isinstance(people, str):
            assert want == {"on-text", "hidden-text", "here", "new"}
        for ident in ("gone", "here", "7", "nobody"):
            old = c.execute(OLD_ACTIVE_PEOPLE_SQL + " AND h.id=?", (ident,)).fetchone()
            assert (c.execute(R.ACTIVE_PEOPLE_SQL + " AND h.id=?", (ident,)).fetchone() is None) == (old is None)
            assert R.active_person(c, "human:" + ident) == (old is not None)  # outside a snapshot: the point lookup
        steps = seek_plan(c, R.ACTIVE_PEOPLE_SQL)
        assert not [s for s in steps if "CORRELATED" in s], steps

    def test_the_file_library_pages_through_its_ordered_index_and_keeps_every_file_once(self, c):
        for i in range(7):
            c.execute(
                "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,locator,first_activity_at,last_activity_at,"
                "archived,state) VALUES(?,'b','bot',?,'File','document','url',?,?,?,?)",
                (
                    f"f{i}",
                    f"i{i}",
                    "2026-12-01",
                    "2026-12-0" + str(1 + i // 3),
                    int(i == 5),
                    "deleted" if i == 6 else "ready",
                ),
            )
        where = ["f.state<>'deleted'", "f.archived=0 AND COALESCE(p.archived,0)=0"]
        select = "SELECT f.*,p.archived AS page_archived FROM bot_files f LEFT JOIN pages p ON p.file_id=f.id"
        key = b"k" * 32
        seen, cursor = [], ""
        while True:
            ran = []
            c.set_trace_callback(ran.append)
            try:
                rows, cursor = file_library.scan(c, select, where, [], 2, cursor, lambda r: True, cursor_key=key)
            finally:
                c.set_trace_callback(None)
            seen += [r["id"] for r in rows]
            if not cursor:
                break
        # Newest first, ties by id: f3 and f4 share a day, f0 to f2 another; archived f5 and deleted f6 are left out.
        assert seen == ["f4", "f3", "f2", "f1", "f0"]
        later = next(s for s in ran if "FROM bot_files" in s)
        steps = seek_plan(c, later)
        assert any("SEARCH f USING INDEX bot_files_active_recent" in s for s in steps), steps
        assert not [s for s in steps if "TEMP B-TREE" in s], steps


def retention_plans(c, run):
    seen: list[str] = []
    c.set_trace_callback(seen.append)
    try:
        run()
    finally:
        c.set_trace_callback(None)
    return {
        sql: " | ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql))
        for sql in dict.fromkeys(seen)
        if sql.lstrip().upper().startswith(("SELECT", "UPDATE"))
    }


class TestRetentionIndexes:
    """Reads that run on every wake or every pass seek their own rows: a computer's stream reads only that computer's
    `runner` rows (changes_runner), the minute diagnostics sweep finds week-old failed-tool summaries on their index, and
    the event retention sweep reads its candidates from events_action_created_id alone, never the wide audit rows."""

    @pytest.fixture
    def c(self, booted, tmp_path):
        with closing(sqlite3.connect(copy_of(booted, tmp_path / "hub.sqlite"))) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute(
                "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('mac','Mac','human:ana','h',?)",
                (H.now(),),
            )
            conn.commit()
            yield conn

    def test_a_computers_stream_reads_only_its_own_runner_rows(self, c):
        found = retention_plans(c, lambda: events.runner_read(c, "mac", "runner:mac", 0))
        # The first step is the scan of changes; the rest is the voice-hint ownership check per row it finds.
        read = [
            plan.split(" | ")[0] for sql, plan in found.items() if "topic='runner'" in sql and "subject_id='mac'" in sql
        ]
        assert read == ["SEARCH ch USING INDEX changes_runner (subject_id=? AND seq>?)"], found

    def test_the_runner_bell_reads_only_the_rows_past_its_last_look(self, c):
        plan = " | ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN " + events.RUNNER_NEWS, (0,)))
        assert plan.startswith("SEARCH changes USING COVERING INDEX changes_runner_seq (seq>?)"), plan

    def test_the_diagnostics_sweep_seeks_old_failed_tool_summaries(self, c):
        found = retention_plans(c, lambda: run_diagnostics.sweep(c, H.now(), H.now()))
        cleared = [
            plan for sql, plan in found.items() if sql.startswith("UPDATE attempt_diagnostics SET failed_tools=")
        ]
        assert cleared == [
            "SEARCH attempt_diagnostics USING INDEX attempt_diagnostics_failed_tools (failed_tools_at<?)"
        ]
        c.rollback()

    def test_the_event_retention_scan_is_covered_by_the_action_index(self, c):
        plan = " | ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN " + EVENT_TIER_SQL, ("sql.query", "", "z", 500)))
        assert plan == (
            "SEARCH events USING COVERING INDEX events_action_created_id (action=? AND created_at>? AND created_at<?)"
        )


# A large company's events statistics on Dec 18 2026, and what ANALYZE gives the partial cost indexes: each counts only its
# own action's rows, so the planner rates the action and actor indexes above them unless a read names them.
SPEND_STATS = [
    ("events", "events_action_created_id", "779695 63 1 1"),
    ("events", "events_action_target", "779695 63 1 1"),
    ("events", "events_task_origin", "779695 251 44 6 1"),
    ("events", "events_actor_action_created", "779695 251 44 1"),
    ("events", "events_ts", "779695 1"),
    ("events", "sqlite_autoindex_events_1", "779695 1"),
    ("events", "events_spend_cost", "123358 123358 2 2"),
    ("events", "events_judge_call_cost", "120506 110000 110000 2 2 2 2"),
]


class TestDecideSpend:
    """The month's Decide spend (tasks/done, every metered call after a start) and the people's rule-check cost (the
    Rules page, the hourly health scan) sum their cost from a partial index alone, never a month of wide event rows (22 s
    and 18 s cold)."""

    @pytest.fixture(params=[None, SPEND_STATS], ids=["no-stats", "large-stats"])
    def c(self, booted, tmp_path, request, monkeypatch):
        from types import SimpleNamespace

        from backend import channel_hooks

        monkeypatch.setattr(channel_hooks, "_mail", SimpleNamespace(readable_intake_inboxes=lambda c, who: []))
        with closing(sqlite3.connect(copy_of(booted, tmp_path / "hub.sqlite"))) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("ANALYZE sqlite_schema")
            conn.execute("DELETE FROM sqlite_stat1")
            if request.param:
                conn.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", request.param)
            conn.commit()
        with closing(sqlite3.connect(tmp_path / "hub.sqlite")) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def test_the_month_spend_and_the_people_cost_read_their_cost_index_alone(self, c, monkeypatch, tmp_path):
        from backend import judge, org_rule_check

        monkeypatch.setattr(judge, "_SPEND", {})  # summed from the month's start, as after a restart
        settings = Settings(db_path=tmp_path / "hub.sqlite")
        found = retention_plans(c, lambda: (judge.spent_this_month(c), org_rule_check.stats(c, settings)))
        sums = {sql: plan for sql, plan in found.items() if "sum(json_extract(detail,'$.cost_usd'))" in sql}
        assert sorted(sums.values()) == [
            "SEARCH events USING COVERING INDEX events_judge_call_cost (actor=? AND action=? AND created_at>?)",
            "SEARCH events USING COVERING INDEX events_spend_cost (action=? AND created_at>?)",
        ], found


# A large company's statistics: Tico wrote much of `messages`, and each index says how many rows one key of it holds.
CLAIM_HEALTH_STATS = [
    ("messages", "messages_refs_task", "1210000 40"),
    ("messages", "messages_from_kind", "2000000 90000 30000 1"),
    ("messages", "messages_sender_kind_created", "2000000 90000 30000 1"),
    ("messages", "messages_conversation", "2000000 60 1"),
    ("messages", "messages_task_instructions", "30000 2 1"),
    ("messages", "messages_task_request", "50000 2 1"),
    ("messages", "sqlite_autoindex_messages_1", "2000000 1"),
    ("bot_status_history", "status_history_bot", "900000 4000 1"),
    ("bot_status_history", "bot_status_history_paused", "3000 20 1 1"),
    ("bot_status_history", "sqlite_autoindex_bot_status_history_1", "900000 1"),
    *SPEND_STATS,
    ("events", "events_base_moved", "500 500 500 1 1"),
]


class TestClaimAndHealthReads:
    """What a claim tells a task's bot, and two of Health's reads, seek their own few rows: with statistics, the task's
    instructions were found by reading every message Tico ever sent (725 ms under the write lock)."""

    @pytest.fixture(params=[None, CLAIM_HEALTH_STATS], ids=["no-stats", "large-stats"])
    def c(self, initialized, tmp_path, request):
        path = copy_of(initialized, tmp_path / "hub.sqlite")
        with closing(sqlite3.connect(path)) as conn:
            # A computer silent since 2026 with a job waiting: Health then reads what its Pool moved away.
            conn.executescript(
                "INSERT INTO bots(id,slug,state) VALUES('ops','ops','active');"
                "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('mac','Mac','human:ana','h','2026');"
                "UPDATE runner_states SET last_seen_at='2026-01-01T00:00:00.000000Z' WHERE runner_id='mac';"
                "INSERT INTO assignments VALUES('ops','mac',1,'2026','human:ana');"
                "INSERT INTO jobs(id,message_id,bot_id,created_at) VALUES('j','m','ops','2026');"
                "ANALYZE sqlite_schema; DELETE FROM sqlite_stat1;"
            )
            conn.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", request.param or [])
            conn.commit()
        with Store(Settings(db_path=path)).read_transaction() as conn:
            yield conn

    def plan(self, c, run, words):
        """The plan of the one statement `run` makes that holds `words`."""
        found = retention_plans(c, run)
        [plan] = [plan for sql, plan in found.items() if words in sql]
        return plan

    def test_a_tasks_instructions_are_sought_in_order(self, c):
        plan = self.plan(c, lambda: task_wakes.instructions(c, "t"), "$.instructions")
        assert plan == "SEARCH messages USING INDEX messages_task_instructions (<expr>=?)"

    def test_a_tasks_request_is_sought_in_order(self, c):
        plan = self.plan(c, lambda: H.task_request(c, "t"), "$.request")
        assert plan == "SEARCH messages USING INDEX messages_task_request (<expr>=?)"

    def test_the_pause_reasons_read_the_pauses_alone(self, c):
        plan = self.plan(c, lambda: fleet_check.prime_pause_reasons(c, ["ops", "cpo"]), "bot_status_history")
        assert "SEARCH bot_status_history USING COVERING INDEX bot_status_history_paused (bot=?)" in plan, plan

    def test_the_work_moved_off_a_silent_computer_is_read_from_its_index_alone(self, c):
        plan = self.plan(c, lambda: health.silent_computers(c), "cloud_machine.base_moved")
        assert plan == ("SEARCH events USING COVERING INDEX events_base_moved (actor=? AND action=? AND created_at>?)")


# A large company's audit_log statistics on Dec 18 2026, with what ANALYZE gives the actor index.
AUDIT_STATS = [
    ("audit_log", "audit_log_at", "1211120 1"),
    ("audit_log", "audit_log_object", "1211120 2 1"),
    ("audit_log", "audit_log_actor", "1211120 170000 1"),
    ("audit_log", "sqlite_autoindex_audit_log_1", "1211120 1"),
]


class TestAuditPage:
    """A person's audit page seeks their own rows: a scan and sort of the whole log took 37 s."""

    @pytest.fixture(params=[None, AUDIT_STATS], ids=["no-stats", "large-stats"])
    def c(self, booted, tmp_path, request):
        with closing(sqlite3.connect(copy_of(booted, tmp_path / "hub.sqlite"))) as conn:
            conn.execute("ANALYZE sqlite_schema")
            conn.execute("DELETE FROM sqlite_stat1")
            if request.param:
                conn.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", request.param)
            conn.commit()
        with closing(sqlite3.connect(tmp_path / "hub.sqlite")) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def test_a_persons_audit_page_seeks_their_own_rows(self, c):
        from backend import audit_log

        found = retention_plans(c, lambda: audit_log.rows(c, actor="human:ana", who=Identity("human:ana", "human")))
        page = [plan for sql, plan in found.items() if sql.startswith("SELECT * FROM audit_log")]
        assert len(page) == 1 and page[0].startswith("SEARCH audit_log USING INDEX audit_log_actor (actor=?)"), found

    def test_a_persons_changes_to_one_object_are_found_by_the_object(self, c):
        from backend import audit_log

        who = Identity("human:ana", "human")
        found = retention_plans(c, lambda: audit_log.rows(c, obj="goal:g1", actor="human:ana", who=who))
        page = [plan for sql, plan in found.items() if sql.startswith("SELECT * FROM audit_log")]
        assert len(page) == 1 and page[0].startswith("SEARCH audit_log USING INDEX audit_log_object (object=?)"), found

    @pytest.mark.parametrize(
        "actor, seek",
        [
            (None, "SEARCH audit_log USING INDEX audit_log_at (created_at<?)"),
            ("human:ana", "SEARCH audit_log USING INDEX audit_log_actor (actor=? AND created_at<?)"),
        ],
    )
    def test_an_older_page_seeks_its_place_and_does_not_sort_every_older_row(self, c, actor, seek):
        from backend import audit_log

        class Bound:
            """The connection, keeping each statement with its parameters: a trace holds the values written in, and
            SQLite plans two equal values better than the two parameters the page is read with."""

            def __init__(self):
                self.asked = []

            def execute(self, sql, args=()):
                self.asked.append((sql, args))
                return c.execute(sql, args)

        bound = Bound()
        who = Identity("human:ana", "human" if actor else "owner")
        audit_log.rows(bound, actor=actor, who=who, before="2026-12-01T00:00:00Z|a")
        [(sql, args)] = [asked for asked in bound.asked if asked[0].startswith("SELECT * FROM audit_log")]
        plan = " | ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, args))
        assert plan.startswith(seek), plan
        assert "FOR ORDER BY" not in plan, "only rows sharing a time are sorted, never the whole log"


HOT_SWEEP_STATS = [
    ("messages", None, "500000"),
    ("messages", "messages_refs_automation", "5000 50 1"),
    ("messages", "messages_conversation", "500000 20 1"),
    ("notes", None, "200000"),
    ("notes", "notes_message", "150000 1"),
    ("task_delegations", None, "100000"),
    ("task_delegations", "task_delegations_task", "100000 3 2 1"),
    ("task_delegations", "task_delegations_delegate", "100000 500 50 1"),
    ("perf_points", None, "200000"),
    ("perf_points", "perf_points_span_created", "200000 100000 10"),
    ("perf_usage", None, "500000"),
    ("perf_usage", "perf_usage_span_created", "500000 250000 25"),
    ("runner_load_samples", None, "200000"),
    ("runner_load_samples", "runner_load_samples_created", "200000 10"),
    ("tool_calls", None, "500000"),
    ("tool_calls", "tool_calls_created", "500000 1"),
    ("tool_calls", "tool_calls_by_tool", "500000 25000 1 1 1"),
    ("tool_checks", None, "200000"),
    ("tool_checks", "tool_checks_checked", "200000 1"),
    ("tool_checks", "tool_checks_by_tool", "200000 10000 1"),
    ("automation_runs", None, "200000"),
    ("automation_runs", "automation_runs_finished", "50000 1"),
    ("automation_runs", "automation_runs_trigger_ref", "200000 2"),
    ("automation_runs", "automation_runs_started", "200000 1"),
    ("automation_runs", "automation_runs_trigger", "200000 1000 2"),
    ("automation_effects", None, "300000"),
    ("automation_effects", "automation_effects_created", "300000 1"),
    ("automation_turn_answers", None, "300000"),
    ("automation_turn_answers", "automation_turn_answers_created", "300000 1"),
    ("screening_verdicts", None, "300000"),
    ("screening_verdicts", "screening_verdicts_created", "300000 1"),
    ("refusals", None, "200000"),
    ("refusals", "refusals_created", "200000 1"),
    ("refusals", "refusals_actor_ts", "200000 10000 1"),
    ("automations", None, "200"),
]


HOT_SWEEP_CASES = [
    (
        "messages_refs_automation",
        "SELECT ref_task_id AS task FROM message_refs "
        "WHERE json_extract(refs,'$.automation')=? ORDER BY created_at DESC LIMIT 1",
        ("a1",),
    ),
    ("notes_message", "UPDATE notes SET body=? WHERE message_id=?", ("x", "m1")),
    (
        "task_delegations_task",
        "SELECT 1 FROM task_delegations WHERE task_id=? AND delegate=? AND expires_at>?",
        ("t1", "bot:ops", AT),
    ),
    (
        "task_delegations_delegate",
        "SELECT DISTINCT task_id FROM task_delegations WHERE delegate=? AND expires_at>?",
        ("bot:ops", AT),
    ),
    (
        "perf_points_span_created",
        "SELECT min(created_at) FROM perf_points WHERE span=? AND created_at<?",
        (60, 1000),
    ),
    (
        "perf_usage_span_created",
        "DELETE FROM perf_usage WHERE span=? AND created_at>=? AND created_at<?",
        (60, 0, 1000),
    ),
    ("runner_load_samples_created", "DELETE FROM runner_load_samples WHERE created_at<?", (1000,)),
    (
        "tool_calls_created",
        "DELETE FROM tool_calls WHERE rowid IN (SELECT rowid FROM tool_calls WHERE created_at<? LIMIT ?)",
        (AT, 500),
    ),
    (
        "tool_checks_checked",
        "DELETE FROM tool_checks WHERE rowid IN (SELECT rowid FROM tool_checks WHERE checked_at<? LIMIT ?)",
        (AT, 500),
    ),
    (
        "automation_runs_finished",
        "UPDATE automation_runs SET saved_state=NULL WHERE rowid IN "
        "(SELECT rowid FROM automation_runs WHERE saved_state IS NOT NULL AND finished_at IS NOT NULL "
        "AND finished_at<? AND wake_at IS NULL LIMIT ?)",
        (AT, 500),
    ),
    (
        "automation_runs_trigger_ref",
        "SELECT r.trigger_ref, a.name FROM automation_runs r JOIN automations a ON a.id=r.automation_id "
        "WHERE r.trigger_ref IN (?, ?) ORDER BY r.started_at",
        ("mail:1", "mail:2"),
    ),
    (
        "automation_effects_created",
        "DELETE FROM automation_effects WHERE rowid IN "
        "(SELECT rowid FROM automation_effects WHERE created_at<? LIMIT ?)",
        (AT, 500),
    ),
    (
        "automation_turn_answers_created",
        "DELETE FROM automation_turn_answers WHERE rowid IN "
        "(SELECT rowid FROM automation_turn_answers WHERE created_at<? LIMIT ?)",
        (AT, 500),
    ),
    (
        "screening_verdicts_created",
        "DELETE FROM screening_verdicts WHERE rowid IN "
        "(SELECT rowid FROM screening_verdicts WHERE created_at<? LIMIT ?)",
        (AT, 500),
    ),
    (
        "refusals_created",
        "SELECT actor, detail FROM refusals WHERE severity IN ('sensitive','escape') "
        "AND created_at>=? AND created_at<=?",
        (AT, AT),
    ),
]


class TestHotAndSweepIndexes:
    """Hot read paths and retention sweeps seek their indexes whether sqlite_stat1 is absent or large."""

    @pytest.fixture(params=[None, HOT_SWEEP_STATS], ids=["no-stats", "large-stats"])
    def c(self, booted, tmp_path, request):
        with closing(sqlite3.connect(copy_of(booted, tmp_path / "hub.sqlite"))) as conn:
            conn.execute("ANALYZE sqlite_schema")
            conn.execute("DELETE FROM sqlite_stat1")
            if request.param:
                conn.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", request.param)
            conn.commit()
        with closing(sqlite3.connect(tmp_path / "hub.sqlite")) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    @pytest.mark.parametrize("index,sql,args", HOT_SWEEP_CASES, ids=[c[0] for c in HOT_SWEEP_CASES])
    def test_hot_and_sweep_queries_seek_their_index(self, c, index, sql, args):
        steps = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, args)]
        assert any(f"INDEX {index}" in step for step in steps), (index, steps)
        assert not any(step.startswith("SCAN ") for step in steps), (index, steps)


ORIGIN_FLEET_STATS = [
    *HOT_SWEEP_STATS,
    ("attempts", None, "600000"),
    ("attempts", "attempts_created_id", "600000 1 1 1"),
    ("attempts", "attempts_live_lease", "40 1 1"),
]


class TestOriginAndFleetSeeks:
    """ "Why is this here?" counts an automation's or a rule's tasks by seeking its refs index (a LIKE on refs read every
    message in the window), and the fleet snapshot's live attempts read attempts_live_lease even before ANALYZE (ordered
    by attempts_created_id it walked every attempt ever made)."""

    @pytest.fixture(params=[None, ORIGIN_FLEET_STATS], ids=["no-stats", "large-stats"])
    def c(self, booted, tmp_path, request):
        with closing(sqlite3.connect(copy_of(booted, tmp_path / "hub.sqlite"))) as conn:
            conn.execute("ANALYZE sqlite_schema")
            conn.execute("DELETE FROM sqlite_stat1")
            if request.param:
                conn.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", request.param)
            conn.commit()
        with closing(sqlite3.connect(tmp_path / "hub.sqlite")) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def test_why_here_seeks_the_automations_messages(self, c):
        from backend import why_here

        for i, (cause, task) in enumerate([("c1", "t1"), ("c1", "t2"), ("c2", "t3"), ("c1", None)]):
            refs = json.dumps({"automation": cause, "task": task} if task else {"automation": cause})
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,body,refs,created_at) VALUES(?,?,?,?,?,?)",
                (f"m{i}", "conv", "bot:ops", "made", refs, H.now()),
            )
        found = {}
        ran = retention_plans(
            c, lambda: found.update(made=why_here.siblings_and_stops(c, {}, {"type": "automation", "id": "c1"}))
        )
        siblings = found["made"][0]
        assert siblings["made"] == 2  # t1 and t2: c2's and the one naming no task are not counted
        [plan] = [plan for sql, plan in ran.items() if "FROM messages" in sql]
        assert "INDEX messages_refs_automation" in plan and "SCAN" not in plan, plan

    def test_why_here_still_counts_a_rules_messages(self, c):
        from backend import why_here

        for i, (rule, task) in enumerate([("r1", "t1"), ("r2", "t2")]):
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,body,refs,created_at) VALUES(?,?,?,?,?,?)",
                (f"m{i}", "conv", "human:ana", "made", json.dumps({"rule": rule, "task": task}), H.now()),
            )
        siblings, _ = why_here.siblings_and_stops(c, {}, {"type": "rule", "id": "r1"})
        assert siblings["made"] == 1

    def test_the_fleets_live_attempts_seek_the_live_ones(self, c):
        from backend import views

        plan = seek_plan(c, views.LIVE_ATTEMPTS_SQL, (AT,))
        assert any("INDEX attempts_live_lease" in step for step in plan), plan
        assert not any(step.startswith("SCAN") for step in plan), plan


MENTION_STATS = [
    ("entity_mentions", "entity_mentions_entity", "36237 56 2"),
    ("entity_mentions", "entity_mentions_mentionable", "36237 18119 3"),
    ("entity_mentions", "sqlite_autoindex_entity_mentions_1", "36237 1"),
]


class TestMentionCount:
    """Each text the linker reads counts its entities' mentions again, under the write lock: the count reads an index
    alone, whether or not ANALYZE has seen that index yet, and never opens the mentions."""

    @pytest.fixture(params=[None, MENTION_STATS], ids=["no-stats", "large-stats"])
    def c(self, booted, tmp_path, request):
        with closing(sqlite3.connect(copy_of(booted, tmp_path / "hub.sqlite"))) as conn:
            conn.execute("ANALYZE sqlite_schema")
            conn.execute("DELETE FROM sqlite_stat1")
            if request.param:
                conn.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", request.param)
            conn.commit()
        with closing(sqlite3.connect(tmp_path / "hub.sqlite")) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def test_counting_an_entitys_mentions_again_opens_none_of_them(self, c):
        from backend.entities import store as entities

        c.execute(
            "INSERT INTO entity_mentions(id, mentionable_type, mentionable_id, entity_id, role, method, status, created_at) "
            "VALUES('men','message','m','acme','mentioned','exact','linked','2026-12-01T00:00:00Z')"
        )
        found = retention_plans(c, lambda: entities.replace_link_mentions(c, "message", "m", "2", []))
        count = [plan for sql, plan in found.items() if "SET mentions_count" in sql]
        assert len(count) == 1 and "SEARCH m USING COVERING INDEX entity_mentions_linked (entity_id=?)" in count[0], (
            found
        )


FINANCE_WRITE_STATS = [
    ("fin_holds", None, "47000"),
    ("fin_holds", "fin_holds_expiry", "47000 15000 1"),
    ("attempts", None, "600000"),
    ("attempts", "attempts_job", "600000 2"),
    ("usage_facts", None, "600000"),
    ("usage_facts", "usage_facts_run", "600000 1 1"),
]


class TestFinanceReadsUnderTheWriteLock:
    """What the hourly Gateway usage posting reads inside its write transactions stays on the few rows it wants. Each
    once read a whole table there (every hold, every run's usage), and the company's other writes waited behind it."""

    @pytest.fixture(params=[None, FINANCE_WRITE_STATS], ids=["no-stats", "large-stats"])
    def c(self, booted, tmp_path, request):
        with closing(sqlite3.connect(copy_of(booted, tmp_path / "hub.sqlite"))) as conn:
            conn.execute("ANALYZE sqlite_schema")
            conn.execute("DELETE FROM sqlite_stat1")
            if request.param:
                conn.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", request.param)
            conn.commit()
        with closing(sqlite3.connect(tmp_path / "hub.sqlite")) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def test_a_settled_holds_runs_are_looked_up_by_id(self, c):
        from backend.modules.finance.finance.store import tico

        def run(rid, job, *models, trigger=None, usage_model=None):
            c.execute(
                "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,"
                "settled_at,trigger,usage_model) VALUES(?,?,'ops','mac',1,?,'completed',?,?,?,?,?)",
                (rid, job, rid, AT, AT, AT, trigger, usage_model),
            )
            for n, (model, billing) in enumerate(models):
                c.execute(
                    "INSERT INTO usage_facts(source,run_id,position,model,billing,started_at,metered_at,created_at) "
                    "VALUES('estimate',?,?,?,?,?,?,?)",
                    (rid, n, model, billing, AT, AT, AT),
                )

        run("a1", "images", ("tico-image", None))
        run("a2", "images", ("tico-paint", None), ("gpt", None))  # a meter's image model; one not on the Gateway
        run("b1", "mixed", ("tico-image", None))
        run("b2", "mixed", ("tico-high", None))
        run("c1", "text", ("tico-high", None))
        run("d1", "own-plan", ("tico-image", "subscription"))
        run("e1", "no-facts", trigger="message", usage_model="tico-image")  # its own row says what it ran on
        jobs = ["images", "mixed", "text", "own-plan", "no-facts", "never-ran"]
        found = {}
        ran = retention_plans(c, lambda: found.update(jobs=tico.video_jobs(c, jobs, ["tico-paint"])))
        assert found["jobs"] == {"images", "no-facts"}
        for plan in ran.values():
            assert not re.search(r"SCAN [aft]\b", plan) and "SCAN attempts" not in plan, plan

    def test_settled_holds_are_read_without_the_ones_already_taken_in(self, c):
        from backend.modules.finance.finance.store import tico

        for hid, status, at in [
            ("h3", "settled", "2026-01-05T00:00:00.000000Z"),
            ("h1", "settled", "2026-01-04T00:00:00.000000Z"),
            ("h2", "released", "2026-01-04T00:00:00.000000Z"),
            ("h4", "settled", "2026-02-01T00:00:00.000000Z"),
            ("h5", "settled", "2026-01-04T00:00:00.000000Z"),
        ]:
            c.execute(
                "INSERT INTO fin_holds(id,budget_id,amount,currency,source,source_id,held_on,status,settled_at,"
                "created_at,created_by) VALUES(?,'b',1,'USD','run',?,?,?,?,?,'tico')",
                (hid, "job:" + hid, at[:10], status, at, at),
            )
        c.execute("UPDATE fin_holds SET entry_id='e' WHERE id='h5'")  # taken in by an entry, and still settled
        found = {}
        ran = retention_plans(
            c, lambda: found.update(rows=tico.run_holds_settled(c, "2026-01", "2026-01-31T00:00:00.000000Z", page=1))
        )
        assert found["rows"] == [("h1", "job:h1"), ("h3", "job:h3")]  # in order, a page at a time
        assert ran
        for plan in ran.values():
            assert "INDEX fin_holds_untaken (id>?)" in plan and "TEMP B-TREE" not in plan, plan


def test_a_search_of_the_bank_feed_compares_words_in_the_index(initialized, tmp_path):
    """A feed row holds the bank's whole raw answer: a search that finds little must not read them all."""
    from backend.modules.finance.finance.store import banking

    path = tmp_path / "hub.sqlite"
    copy_of(initialized, path)
    with closing(sqlite3.connect(path)) as c:
        c.row_factory = sqlite3.Row
        asked: list[str] = []
        c.set_trace_callback(asked.append)
        banking.feed_page(c, before=None, most=50, money_account_ids=["bank"], q="coffee")
        c.set_trace_callback(None)
        [sql] = asked
        steps = c.execute("EXPLAIN " + sql).fetchall()
        root = c.execute("SELECT rootpage FROM sqlite_master WHERE name='fin_feed_txns_account_day'").fetchone()[0]
    index = next(s["p1"] for s in steps if s["opcode"] == "OpenRead" and s["p2"] == root)
    compared = [n for n, s in enumerate(steps) if s["opcode"] == "Function" and s["p4"].startswith("like")]
    words = [s["p1"] for s in steps[: compared[1]] if s["opcode"] == "Column"]
    assert len(compared) == 2 and set(words) == {index}, [tuple(s) for s in steps]


def test_the_links_counts_seek_each_link_whatever_the_stats_say(initialized, tmp_path):
    """Rules › Links counts a link's checks by its own index range. With few actions in the log the planner would rather
    read every check of the company and look for each one in the list of links."""
    path = tmp_path / "hub.sqlite"
    copy_of(initialized, path)
    with sqlite3.connect(path) as setup:
        setup.execute("ANALYZE")
        setup.execute("DELETE FROM sqlite_stat1")
        setup.execute("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES('events','events_action_target','779695 63 1 1')")
    with closing(sqlite3.connect(path)) as c:  # a fresh connection loads the stats
        asked: list[str] = []
        c.set_trace_callback(asked.append)
        rule_links.counts(c, {f"tool:{n}": "2026-12-01T00:00:00Z" for n in range(100)})
        c.set_trace_callback(None)
        steps = [row[3] for sql in asked for row in c.execute("EXPLAIN QUERY PLAN " + sql)]
    assert any("events_action_target (action=? AND target=? AND created_at>?)" in step for step in steps), steps
