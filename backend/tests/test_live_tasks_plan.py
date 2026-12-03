"""The claim's live-turn fences (execution_claims.live_tasks and live_lanes) read the partial index of live attempts,
whatever sqlite_stat1 says: attempts keeps every finished turn, and without the hint live_tasks walked the covering
attempts_task_bot_state_started over every task-linked attempt ever run, on each populated claim and its writer
recheck."""

import sqlite3

import pytest

from backend import execution_claims
from backend.config import Settings
from backend.store import Store

# No stats (Tico never runs ANALYZE), and stats that make the task-leading covering index look cheap.
STATS = {
    "none": None,
    "history": [
        ("attempts", None, "600000"),
        ("attempts", "attempts_task_bot_state_started", "600000 3 2 2 1"),
        ("attempts", "attempts_live_lease", "40 1 1"),
    ],
}


@pytest.mark.parametrize("stats", list(STATS.values()), ids=list(STATS))
def test_live_turn_fences_read_only_the_live_attempts(tmp_path, stats):
    path = tmp_path / "hub.sqlite"
    Store(Settings(db_path=path)).initialize(seed_market=False)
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
