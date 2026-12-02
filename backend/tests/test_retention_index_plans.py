"""Reads that run on every wake or every pass seek their own rows: a computer's stream reads only that computer's
`runner` rows (changes_runner), the minute diagnostics sweep finds week-old failed-tool summaries on their index, and
the event retention sweep reads its candidates from events_action_ts alone, never the wide audit rows."""

import sqlite3
from contextlib import closing

import pytest

from backend import events, run_diagnostics
from backend.store import EVENT_TIER_SQL, H
from backend.tests.helpers.migrations import fresh


@pytest.fixture
def c(tmp_path):
    with closing(sqlite3.connect(fresh(tmp_path))) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('mac','Mac','human:ana','h',?)",
            (H.now(),),
        )
        conn.commit()
        yield conn


def plans(c, run):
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


def test_a_computers_stream_reads_only_its_own_runner_rows(c):
    found = plans(c, lambda: events.runner_read(c, "mac", "runner:mac", 0))
    # The first step is the scan of changes; the rest is the voice-hint ownership check per row it finds.
    read = [
        plan.split(" | ")[0] for sql, plan in found.items() if "topic='runner'" in sql and "subject_id='mac'" in sql
    ]
    assert read == ["SEARCH ch USING INDEX changes_runner (subject_id=? AND seq>?)"], found


def test_the_runner_bell_reads_only_the_rows_past_its_last_look(c):
    plan = " | ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN " + events.RUNNER_NEWS, (0,)))
    assert plan.startswith("SEARCH changes USING INDEX changes_topic (topic=? AND seq>?)"), plan


def test_the_diagnostics_sweep_seeks_old_failed_tool_summaries(c):
    found = plans(c, lambda: run_diagnostics.sweep(c, H.now(), H.now()))
    cleared = [plan for sql, plan in found.items() if sql.startswith("UPDATE attempt_diagnostics SET failed_tools=")]
    assert cleared == ["SEARCH attempt_diagnostics USING INDEX attempt_diagnostics_failed_tools (failed_tools_at<?)"]
    c.rollback()


def test_the_event_retention_scan_is_covered_by_the_action_index(c):
    plan = " | ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN " + EVENT_TIER_SQL, ("sql.query", "", "z", 500)))
    assert plan == "SEARCH events USING COVERING INDEX events_action_ts (action=? AND created_at>? AND created_at<?)"
