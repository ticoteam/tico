"""The Inbox's open @s on task threads (backend/inbox_threads.py, task_mentions) plan from the person's deliveries whatever
sqlite_stat1 says. TIDY's stale stats (messages analysed when small) once put messages first: a scan of every message a call,
which grew to minutes and queued every other request behind it (v0.5.56, Nov 3)."""

import sqlite3

import pytest

from backend import inbox_threads
from backend import threads
from backend.auth import Identity
from backend.config import Settings
from backend.store import Store

STALE = [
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


@pytest.mark.parametrize("stats", [STALE, RECIPIENT_STALE], ids=["stale", "recipient-index"])
def test_addressed_reads_the_persons_deliveries_first_even_with_stale_stats(tmp_path, stats):
    path = tmp_path / "hub.sqlite"
    Store(Settings(db_path=path)).initialize(seed_market=False)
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
        assert inbox_threads.task_mentions(c, "human:ana") == []
    finally:
        c.set_trace_callback(None)
    [sql] = [s for s in seen if "FROM message_deliveries d" in s]
    plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, ("human:ana",) * sql.count("?"))]
    # The roots-first cap (thread_rail.newest_roots) runs the read as a co-routine: its first table read is deliveries.
    first = next(p for p in plan if p.startswith(("SEARCH", "SCAN")))
    assert "message_deliveries_addressed" in first, plan
    assert not any(p.startswith(("SCAN m", "SCAN cv", "SCAN d")) for p in plan), plan


def test_subtree_unread_seeks_human_messages_and_the_readers_deliveries_with_stale_stats(tmp_path):
    path = tmp_path / "hub.sqlite"
    Store(Settings(db_path=path)).initialize(seed_market=False)
    with sqlite3.connect(path) as c:
        c.execute("ANALYZE")
        c.execute("DELETE FROM sqlite_stat1")
        c.executemany("INSERT INTO sqlite_stat1(tbl,idx,stat) VALUES(?,?,?)", STALE)
    with sqlite3.connect(path) as c:
        c.row_factory = sqlite3.Row
        v = threads.Viewer(None, Identity("human:ana", "human"))
        v._backfill = 0
        sql, args = threads._subtree_unread_sql(c, v, ["root"])
        plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, args)]
    assert any("SEARCH m USING INDEX messages_thread_human" in p for p in plan), plan
    assert any(p.startswith("SEARCH d ") and "recipient=?" in p for p in plan), plan
    assert not any(p.startswith(("SCAN m", "SCAN d")) for p in plan), plan
