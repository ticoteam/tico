"""Planner statistics (backend/planner_stats.py): a fresh file gets sqlite_stat1, reads after a refresh plan with it,
the hourly pass analyses only what is stale, a full pass waits for its week and never runs on a start, and no table
holds the write lock past HOLD_MAX after its transaction began."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend import planner_stats
from backend.config import Settings
from backend.store import Store

# y has two values, x one per row: with statistics the planner takes x's index for a narrow x range; without them it
# guesses that y=? is the better key and steps through half the table.
PLAN = "EXPLAIN QUERY PLAN SELECT * FROM t WHERE y=1 AND x>49990"


def store(tmp_path):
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


def plan(c):
    return " ".join(row[3] for row in c.execute(PLAN))


def test_a_fresh_file_gets_statistics_and_every_read_after_plans_with_them(tmp_path):
    s = store(tmp_path)
    assert planner_stats.refresh(s) == 0  # a few MB: below MIN_BYTES, nothing to gain
    with s.read() as idle:
        assert "t_y" in plan(idle)
    with s.read() as held:  # out of the pool while the refresh runs
        assert planner_stats.refresh(s, min_bytes=0, start=True) == 2  # `t`, registry_metadata; never `empty`
        assert "t_y" in plan(held)  # an open connection keeps what it read when it opened
    with s.read() as after:
        assert after is not idle and after is not held
        assert "t_x" in plan(after)
        assert after.execute("SELECT stat FROM sqlite_stat1 WHERE idx='t_x'").fetchone()[0] == "50000 1"
    s.close()


def test_the_hourly_pass_keeps_the_pool_when_nothing_is_stale(tmp_path):
    s = store(tmp_path)
    assert planner_stats.refresh(s, every=True, min_bytes=0) == 2
    with s.read() as kept:
        pass
    assert planner_stats.refresh(s, min_bytes=0) == 0
    with s.read() as c:
        assert c is kept
    s.close()


def test_a_table_never_analysed_is_found_hourly_and_a_scan_past_its_deadline_lets_go_of_the_lock(tmp_path, monkeypatch):
    s = store(tmp_path)
    assert planner_stats.refresh(s, every=True, min_bytes=0) == 2
    with s.transaction() as c:
        c.execute("INSERT INTO empty VALUES(1)")
    with s.read() as c:
        assert planner_stats.stale(c) == ["empty"]
    monkeypatch.setattr(planner_stats, "HOLD_MAX", 0.0)
    monkeypatch.setattr(planner_stats, "STEPS", 1)
    assert planner_stats.refresh(s, every=True, min_bytes=0) == 0  # each scan, full and sampled, is given up
    with s.transaction() as c:  # the lock is free again
        c.execute("INSERT INTO empty VALUES(2)")
    with s.read() as c:
        assert c.execute("SELECT stat FROM sqlite_stat1 WHERE idx='t_x'").fetchone()[0] == "50000 1"  # as it was
        assert planner_stats.stale(c) == []  # given up on: left for RECHECK, not tried again each hour
        later = datetime.now(timezone.utc) + planner_stats.RECHECK
        assert planner_stats.stale(c, now=later) == ["empty"]
    s.close()


def test_a_scan_inside_one_long_step_lets_go_of_the_lock(tmp_path, monkeypatch):
    # ANALYZE counts an index's rows in one VM step, however large the index: the check between steps never comes.
    s = store(tmp_path)
    with s.transaction() as c:
        c.execute("CREATE TABLE wide(body TEXT)")
        c.execute("CREATE INDEX wide_body ON wide(body)")
        c.execute(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<300000) "
            "INSERT INTO wide SELECT printf('%0100d', i) FROM n"
        )
    monkeypatch.setattr(planner_stats, "STEPS", 1_000_000_000)
    monkeypatch.setattr(planner_stats, "HOLD_MAX", 0.002)
    assert planner_stats._analyse(s, "wide", 0) is False
    monkeypatch.setattr(planner_stats, "HOLD_MAX", 60.0)
    assert planner_stats._analyse(s, "wide", 0) is True  # the lock is free again, and nothing interrupts this one
    s.close()


def test_a_tables_indexes_are_read_before_its_write_transaction_begins(tmp_path, monkeypatch):
    # From a cold page cache the disk is waited for while nobody waits for the write lock.
    s = store(tmp_path)
    with s.transaction() as c:
        c.execute("CREATE INDEX t_part ON t(y) WHERE y=5")
        c.execute("CREATE TABLE keyed(a TEXT PRIMARY KEY) WITHOUT ROWID")
        c.execute("INSERT INTO keyed VALUES('a')")
        c.execute("CREATE TABLE bare(z)")
        c.execute("INSERT INTO bare VALUES(1)")
    ran, real_read, real_write = [], s.read, s.transaction

    @contextmanager
    def traced(real, label):
        with real() as c:
            c.set_trace_callback(lambda sql: ran.append((label, sql)))
            yield c

    monkeypatch.setattr(s, "read", lambda: traced(real_read, "read"))
    monkeypatch.setattr(s, "transaction", lambda: traced(real_write, "write"))
    assert planner_stats.refresh(s, every=True, min_bytes=0) == 4
    order = [(label, sql) for label, sql in ran if sql.startswith(("SELECT count(*)", "ANALYZE"))]
    t = [step for step in order if '"t"' in step[1]]
    assert sorted(t[:2]) == [
        ("read", 'SELECT count(*) FROM "t" INDEXED BY "t_x"'),
        ("read", 'SELECT count(*) FROM "t" INDEXED BY "t_y"'),
    ]
    assert t[2:] == [("write", 'ANALYZE main."t"')]
    for name in ("bare", "keyed"):
        assert [label for label, sql in order if f'"{name}"' in sql] == ["read", "write"]
    s.close()


def test_a_table_too_big_to_scan_goes_straight_to_the_sample_until_the_weekly_pass(tmp_path, monkeypatch):
    s = store(tmp_path)
    assert planner_stats.refresh(s, every=True, min_bytes=0) == 2
    limits, analyse = [], planner_stats._analyse

    def full_scan_too_long(st, name, limit, at="", before=None):
        limits.append((name, limit))
        return limit != 0 and analyse(st, name, limit, at, before)

    monkeypatch.setattr(planner_stats, "_analyse", full_scan_too_long)
    with s.transaction() as c:
        c.execute("DELETE FROM t WHERE x>2000")  # changed tenfold: PRAGMA optimize names it
    assert planner_stats.refresh(s, min_bytes=0) == 1
    assert limits == [("t", 0), ("t", planner_stats.LIMITED)]
    with s.read() as c:
        assert planner_stats.passes(c)["t"] | {"at": None} == {"at": None, "done": True, "sampled": True}
    with s.transaction() as c:
        c.execute("DELETE FROM t WHERE x>20")
    limits.clear()
    assert planner_stats.refresh(s, min_bytes=0) == 1
    assert limits == [("t", planner_stats.LIMITED)]  # the full scan passed HOLD_MAX last time: not tried again
    limits.clear()
    assert planner_stats.refresh(s, every=True, min_bytes=0) == 2
    assert ("t", 0) in limits  # the weekly pass tries the full scan again
    s.close()


def test_each_tables_pass_is_kept_as_it_is_analysed_so_a_failure_after_it_loses_none(tmp_path, monkeypatch):
    s = store(tmp_path)
    analyse = planner_stats._analyse

    def broken_on_t(st, name, limit, at="", before=None):
        if name == "t":
            raise sqlite3.OperationalError("disk I/O error")
        return analyse(st, name, limit, at, before)

    monkeypatch.setattr(planner_stats, "_analyse", broken_on_t)
    with pytest.raises(sqlite3.OperationalError):
        planner_stats.refresh(s, every=True, min_bytes=0)  # registry_metadata first, then t
    with s.read() as c:
        assert set(planner_stats.passes(c)) == {"registry_metadata"}
    s.close()


def test_a_start_analyses_only_what_is_stale_and_the_full_pass_waits_for_an_hourly_pass_once_a_week(tmp_path):
    s = store(tmp_path)
    assert planner_stats.refresh(s, min_bytes=0, start=True) == 2  # never analysed: a start still reads them
    assert planner_stats.refresh(s, min_bytes=0, start=True) == 0  # a release's start rescans nothing
    with s.transaction() as c:
        c.execute("CREATE INDEX t_xy ON t(x, y)")  # a migration's new index on an analysed table
    assert planner_stats.refresh(s, min_bytes=0, start=True) == 1
    with s.read() as c:
        assert c.execute("SELECT stat FROM sqlite_stat1 WHERE idx='t_xy'").fetchone()[0] == "50000 1 1"
    assert planner_stats.refresh(s, min_bytes=0) == 2  # no full pass yet: due on the first hourly pass
    assert planner_stats.refresh(s, min_bytes=0) == 0  # stamped: not again within the week
    with s.transaction() as c:
        c.execute(
            "UPDATE registry_metadata SET value='2020-01-01T00:00:00+00:00' WHERE key=?", (planner_stats.FULL_KEY,)
        )
    assert planner_stats.refresh(s, min_bytes=0, start=True) == 0  # due, but never on a start
    assert planner_stats.refresh(s, min_bytes=0) == 2
    s.close()


def test_the_hold_deadline_starts_when_the_write_transaction_does_not_while_it_waits(tmp_path, monkeypatch):
    s = store(tmp_path)
    clock = [0.0]
    monkeypatch.setattr(planner_stats, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(planner_stats, "STEPS", 1)
    real = s.transaction

    @contextmanager
    def after_a_wait():
        clock[0] += 2 * planner_stats.HOLD_MAX  # the writer gate was busy this long
        with real() as c:
            yield c

    monkeypatch.setattr(s, "transaction", after_a_wait)
    limits = []
    analyse = planner_stats._analyse
    monkeypatch.setattr(
        planner_stats,
        "_analyse",
        lambda st, name, limit, at="", before=None: limits.append(limit) or analyse(st, name, limit, at, before),
    )
    assert planner_stats.refresh(s, every=True, min_bytes=0) == 2
    assert limits == [0, 0]  # each full scan finished: none was given up for the wait before it
    s.close()


def test_a_table_optimize_misjudges_for_its_wide_first_rows_is_analysed_once_until_the_next_full_pass(tmp_path):
    # Wide first rows (whole objects, as audit_log's oldest) and narrow ones after: PRAGMA optimize reads the table's size
    # from its first pages and names it again right after an ANALYZE.
    s = store(tmp_path)
    with s.transaction() as c:
        c.execute("CREATE TABLE log(id INTEGER PRIMARY KEY, at TEXT, body TEXT)")
        c.execute("CREATE INDEX log_at ON log(at)")
        c.execute(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<60000) "
            "INSERT INTO log SELECT i, printf('%09d', i), CASE WHEN i<=1000 THEN zeroblob(3000) ELSE 'x' END FROM n"
        )
    assert planner_stats.refresh(s, every=True, min_bytes=0) == 3
    with s.read() as c:
        assert planner_stats.stale(c) == ["log"]  # named, though its statistics are fresh
    assert planner_stats.refresh(s, min_bytes=0) == 1  # analysed once: its count did not move
    with s.read() as c:
        assert planner_stats.misjudged(c) == {"log"}
        assert planner_stats.stale(c) == []
    assert planner_stats.refresh(s, min_bytes=0) == 0
    assert planner_stats.refresh(s, every=True, min_bytes=0) == 3  # the full pass reads it and starts the list again
    with s.read() as c:
        assert planner_stats.misjudged(c) == set()
    s.close()


def test_a_table_that_grew_is_not_called_misjudged_by_its_partial_index_count(tmp_path):
    # A partial index's statistic counts only its own rows ("1 1" for one rare row): the growth is read from a
    # whole-table index, so a table that grew tenfold stays a table optimize named rightly.
    s = store(tmp_path)
    with s.transaction() as c:
        c.execute("CREATE TABLE log(id INTEGER PRIMARY KEY, at TEXT, kind TEXT)")
        c.execute("CREATE INDEX a_rare ON log(kind) WHERE kind='rare'")  # sorts before log_at
        c.execute("CREATE INDEX log_at ON log(at)")
        c.execute(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<500) "
            "INSERT INTO log SELECT i, printf('%09d', i), CASE WHEN i=1 THEN 'rare' ELSE 'x' END FROM n"
        )
    assert planner_stats.refresh(s, every=True, min_bytes=0) >= 1
    with s.transaction() as c:
        c.execute(
            "WITH RECURSIVE n(i) AS (SELECT 501 UNION ALL SELECT i+1 FROM n WHERE i<20000) "
            "INSERT INTO log SELECT i, printf('%09d', i), 'x' FROM n"
        )
    with s.read() as c:
        assert planner_stats.stale(c) == ["log"]
        assert planner_stats._rows(c, "log") == ("log_at", 500)
    assert planner_stats.refresh(s, min_bytes=0) == 1
    with s.read() as c:
        assert planner_stats._rows(c, "log", "log_at") == ("log_at", 20000)
        assert planner_stats.misjudged(c) == set()
    s.close()
