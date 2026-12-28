"""The recorder's hourly sizes take a table's row count from sqlite_stat1 when its rowids cannot be sampled: counting
read_deps, message_links and file_text_data read every page of each, 48 s an hour on a large company."""

import re
import sqlite3
from contextlib import contextmanager

import pytest

from backend.flight import _object_sizes, _rows, _sample

ROWS = 700
KEYED = ("read_deps", "message_links")
FTS = "file_text_data"
_COUNT = re.compile(r"\bcount\s*\(", re.IGNORECASE)


class _Store:
    """What `_object_sizes` uses of the store: a connection to read."""

    def __init__(self, c):
        self.c = c

    @contextmanager
    def read(self):
        yield self.c


@pytest.fixture
def c(tmp_path):
    c = sqlite3.connect(tmp_path / "w44d.sqlite", isolation_level=None)
    c.executescript(
        """
        CREATE TABLE read_deps(dep TEXT NOT NULL, key TEXT NOT NULL, PRIMARY KEY(dep, key)) WITHOUT ROWID;
        CREATE INDEX read_deps_key ON read_deps(key);
        CREATE TABLE message_links(message_id TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
          PRIMARY KEY(kind, target, message_id)) WITHOUT ROWID;
        CREATE VIRTUAL TABLE file_text USING fts5(title, text);
        """
    )
    c.executemany("INSERT INTO read_deps VALUES(?,?)", [(f"d{i}", f"k{i % 9}") for i in range(ROWS)])
    c.executemany("INSERT INTO message_links VALUES(?,'task',?)", [(f"m{i}", f"t{i % 9}") for i in range(ROWS)])
    c.executemany("INSERT INTO file_text VALUES(?,?)", [(f"Doc {i}", f"body {i} " * 200) for i in range(60)])
    yield c
    c.close()


def _true_rows(c, table):
    return c.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


@contextmanager
def _counts(c):
    """The `count(*)` statements `c` runs in the block."""
    seen = []
    c.set_trace_callback(lambda sql: seen.append(sql) if _COUNT.search(sql) else None)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def _sizes(c):
    objects = c.execute(
        "SELECT name, type, tbl_name, sql FROM sqlite_master WHERE type IN ('table','index')"
    ).fetchall()
    return _object_sizes(_Store(c), 1, objects)


def test_an_analysed_table_is_sized_without_counting_it(c):
    fts_rows, before = _true_rows(c, FTS), _sizes(c)
    c.execute("ANALYZE")
    # Rows added since: the answer is the statistics' count, not a new one.
    c.executemany("INSERT INTO read_deps VALUES(?,'k')", [(f"later{i}",) for i in range(5)])
    with _counts(c) as counts:
        for table in KEYED:
            assert _rows(c, table) == ROWS
            assert _sample(c, table)[0] == ROWS
        assert _sample(c, FTS, exact=True)[0] == fts_rows
        after = _sizes(c)
    assert counts == []
    assert after["message_links"] == before["message_links"]
    assert after[FTS] == before[FTS]
    assert after["read_deps"] == pytest.approx(before["read_deps"], rel=0.02)


def test_a_table_emptied_since_it_was_analysed_has_no_rows(c):
    c.execute("ANALYZE")
    for table in (*KEYED, FTS):
        c.execute(f"DELETE FROM {table}")
    with _counts(c) as counts:
        for table in KEYED:
            assert _rows(c, table) == 0
            assert _sample(c, table)[0] == 0
        assert _sample(c, FTS, exact=True)[0] == 0
    assert counts == []


@pytest.mark.parametrize("statistics", ["no sqlite_stat1", "no row for it", "unreadable"])
def test_a_table_without_statistics_is_counted(c, statistics):
    if statistics != "no sqlite_stat1":
        c.execute("ANALYZE")
        c.execute("DELETE FROM sqlite_stat1" if statistics == "no row for it" else "UPDATE sqlite_stat1 SET stat=''")
    fts_rows = _true_rows(c, FTS)
    with _counts(c) as counts:
        for table in KEYED:
            assert _rows(c, table) == ROWS
            assert _sample(c, table)[0] == ROWS
        assert _sample(c, FTS, exact=True)[0] == fts_rows
    assert len(counts) == 5


def test_a_partial_indexs_statistic_is_not_the_tables_row_count(c):
    # Named to come before the table's own statistic, whatever order the rows are read in.
    c.execute("CREATE INDEX a_partial ON message_links(message_id) WHERE target='t1'")
    c.execute("ANALYZE")
    partial = c.execute("SELECT stat FROM sqlite_stat1 WHERE idx='a_partial'").fetchone()[0]
    assert 0 < int(partial.split()[0]) < ROWS
    with _counts(c) as counts:
        assert _rows(c, "message_links") == ROWS
    assert counts == []
