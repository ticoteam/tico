"""A WITHOUT ROWID table's row count is found in its statistics, so a large one is analysed from a sample; and the rows
events.prime_status_lines primes have the shape SQLite answers for the statements they are primed under."""

import json
import sqlite3
from contextlib import closing

import pytest

from backend import execution, planner_stats, read_cache
from backend.config import Settings
from backend.events import prime_status_lines
from backend.store import Store

ROWS = 300
KEYED = ("message_links", "read_deps")
AT = "2026-12-01T10:00:00Z"
LATER = "2026-12-02T10:00:00Z"


def _grow(c, first, last):
    c.executemany("INSERT INTO read_deps VALUES(?,?)", [(f"d{i}", f"k{i % 9}") for i in range(first, last)])
    c.executemany("INSERT INTO message_links VALUES(?,'task',?)", [(f"m{i}", f"t{i % 9}") for i in range(first, last)])


@pytest.fixture
def keyed(tmp_path):
    """A store with two WITHOUT ROWID tables: read_deps has no other index, message_links only a partial one, named to
    be read before the table's own statistic."""
    path = tmp_path / "w45c.sqlite"
    with closing(sqlite3.connect(path)) as c:
        c.executescript(
            """
            CREATE TABLE registry_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE read_deps(dep TEXT NOT NULL, key TEXT NOT NULL, PRIMARY KEY(dep, key)) WITHOUT ROWID;
            CREATE TABLE message_links(message_id TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
              PRIMARY KEY(kind, target, message_id)) WITHOUT ROWID;
            CREATE INDEX a_partial ON message_links(message_id) WHERE target='t1';
            """
        )
        _grow(c, 0, ROWS)
        c.commit()
    store = Store(Settings(db_path=path))
    yield store
    store.close()


def test_a_without_rowid_tables_rows_are_its_primary_keys(keyed):
    with keyed.transaction() as c:
        c.execute("ANALYZE")
        partial = c.execute("SELECT stat FROM sqlite_stat1 WHERE idx='a_partial'").fetchone()[0]
        assert 0 < int(partial.split()[0]) < ROWS
        for table in KEYED:
            assert planner_stats._rows(c, table) == (table, ROWS)
            assert planner_stats._rows(c, table, table) == (table, ROWS)
        assert planner_stats._rows(c, "message_links", "a_partial") is None
        c.execute("DELETE FROM sqlite_stat1 WHERE idx='message_links'")
        assert planner_stats._rows(c, "message_links") is None  # only the partial index's count is left


def test_a_large_without_rowid_table_goes_straight_to_the_sample(keyed, monkeypatch):
    monkeypatch.setattr(planner_stats, "LARGE_TABLE_ROWS", ROWS)
    analyse, scans = planner_stats._analyse, []

    def noted(store, name, limit, at="", before=None):
        scans.append((name, limit))
        return analyse(store, name, limit, at, before)

    monkeypatch.setattr(planner_stats, "_analyse", noted)
    planner_stats.refresh(keyed, every=True, min_bytes=0)
    assert {name for name, _ in scans} >= set(KEYED)
    scans.clear()
    planner_stats.refresh(keyed, every=True, min_bytes=0)  # the weekly pass leaves a large table alone
    assert not {name for name, _ in scans} & set(KEYED)
    with keyed.transaction() as c:
        _grow(c, ROWS, ROWS * 40)
    scans.clear()
    planner_stats.refresh(keyed, min_bytes=0)
    assert [scan for scan in scans if scan[0] in KEYED] == [(table, planner_stats.LIMITED) for table in KEYED]
    with keyed.read() as c:
        assert planner_stats.misjudged(c) == set()


def test_a_without_rowid_table_that_had_not_grown_is_marked_misjudged(keyed):
    planner_stats.refresh(keyed, every=True, min_bytes=0)
    for table in KEYED:
        with keyed.read() as c:
            before = planner_stats._rows(c, table)
        assert planner_stats._analyse(keyed, table, 0, AT, before)
    with keyed.read() as c:
        assert planner_stats.misjudged(c) == set(KEYED)


def _same_row(primed, raw):
    assert tuple(primed) == tuple(raw)
    assert list(primed.keys()) == list(raw.keys())
    assert dict(primed) == dict(raw)
    assert len(primed) == len(raw)
    assert [primed[i] for i in range(len(raw))] == [raw[i] for i in range(len(raw))]
    assert [primed[name] for name in raw.keys()] == list(raw)


# (job, bot, state, attempt), in the order written: w45c-tie's two were held at the same instant, so the last is taken.
JOBS = (
    ("w45c-j-crash", "w45c-crash", "uncertain", "w45c-a-crash"),
    ("w45c-j-newer", "w45c-crash", "uncertain", "w45c-a-newer"),
    ("w45c-j-tie1", "w45c-tie", "uncertain", "w45c-a-tie1"),
    ("w45c-j-tie2", "w45c-tie", "uncertain", "w45c-a-tie2"),
    ("w45c-j-lapse", "w45c-lapse", "queued", None),
    ("w45c-j-norun", "w45c-norun", "uncertain", None),
    ("w45c-j-gone", "w45c-gone", "uncertain", "w45c-a-gone"),  # its run is no longer stored
)
ATTEMPTS = (
    ("w45c-a-crash", "w45c-crash", "w45c-j-crash", "expired", AT, LATER),
    ("w45c-a-newer", "w45c-crash", "w45c-j-newer", "failed", AT, LATER),
    ("w45c-a-tie1", "w45c-tie", "w45c-j-tie1", "failed", AT, LATER),
    ("w45c-a-tie2", "w45c-tie", "w45c-j-tie2", "interrupted", None, LATER),
    ("w45c-a-lapse", "w45c-lapse", "w45c-j-lapse", "expired", None, LATER),
)
MARKS = {"w45c-crash": "w45c-a-crash", "w45c-lapse": "w45c-a-lapse"}
STATES = {
    "w45c-crash": "crashed",
    "w45c-tie": "crashed",
    "w45c-lapse": "idle",
    "w45c-norun": "crashed",
    "w45c-gone": "crashed",
    "w45c-bare": "idle",
}


def test_status_line_rows(api):
    store = api.app.state.store
    with store.transaction() as c:
        for bot in STATES:
            c.execute("INSERT INTO bots(id,slug,state,created_at) VALUES(?,?,'active',?)", (bot, bot, AT))
        for job, bot, state, attempt in JOBS:
            c.execute("INSERT INTO messages(id,created_at) VALUES(?,?)", ("m-" + job, AT))
            c.execute(
                "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES(?,?,?,?,?,?)",
                (job, "m-" + job, bot, state, LATER if job == "w45c-j-newer" else AT, attempt),
            )
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('w45c-rn','Mac','ana','w45c-th',?)",
            (AT,),
        )
        for attempt, bot, job, state, started, finished in ATTEMPTS:
            c.execute(
                "INSERT INTO attempts(id,bot_id,job_id,state,created_at,started_at,finished_at,runner_id,generation,"
                "token_hash,lease_until) VALUES(?,?,?,?,?,?,?,'w45c-rn',1,?,?)",
                (attempt, bot, job, state, AT, started, finished, "th-" + attempt, LATER),
            )
        for bot, attempt in MARKS.items():
            c.execute(
                "INSERT INTO registry_metadata(key,value) VALUES(?,?)",
                (execution.LAST_STOP + bot, json.dumps({"attempt_id": attempt})),
            )

    def lines(c):
        return {bot: execution.last_stop(c, bot, {"state": state}) for bot, state in STATES.items()}

    with store.read() as c:
        unprimed = lines(c)
    assert {bot for bot, line in unprimed.items() if line is None} == {"w45c-bare"}

    with store.read_transaction() as c:
        seen = []
        c.set_trace_callback(seen.append)  # before anything is primed: setting it empties the connection's read cache
        prime_status_lines(c, list(STATES))
        assert seen

        def cached(read, *args):
            """`read(*args)`'s answer, which must take no statement."""
            seen.clear()
            found = read(*args)
            assert seen == []
            return found

        assert cached(lines, c) == unprimed  # the reader asks with these statements

        for bot in STATES:
            args = (execution.LAST_STOP + bot,)
            raw = c.execute(read_cache.METADATA, args).fetchall()
            primed = cached(read_cache.rows, c, read_cache.METADATA, args)
            assert len(primed) == len(raw) == (bot in MARKS)
            for kept, row in zip(primed, raw, strict=True):
                _same_row(kept, row)

        for statement, args, exists in (
            (execution.STOP_JOB_SQL, ("w45c-j-crash",), True),
            (execution.STOP_JOB_SQL, ("w45c-j-lapse",), True),
            (execution.HELD_SQL, ("w45c-crash",), True),
            (execution.HELD_SQL, ("w45c-tie",), True),
            (execution.HELD_SQL, ("w45c-norun",), True),
            (execution.HELD_SQL, ("w45c-lapse",), False),
            (execution.HELD_SQL, ("w45c-bare",), False),
            (execution.HELD_RUN_SQL, ("w45c-crash", "w45c-a-crash"), True),
            (execution.HELD_RUN_SQL, ("w45c-lapse", "w45c-a-lapse"), False),
            (execution.HELD_ATTEMPT_SQL, ("w45c-a-crash",), True),
            (execution.HELD_ATTEMPT_SQL, ("w45c-a-newer",), True),
            (execution.HELD_ATTEMPT_SQL, ("w45c-a-tie2",), True),
            (execution.HELD_ATTEMPT_SQL, ("w45c-a-gone",), False),
        ):
            raw = c.execute(statement, args).fetchone()
            primed = cached(read_cache.one, c, statement, args)
            as_dict = cached(read_cache.one_dict, c, statement, args)
            assert (raw is not None) == exists
            if raw is None:
                assert primed is None and as_dict is None
                continue
            _same_row(primed, raw)
            assert as_dict == dict(raw)
