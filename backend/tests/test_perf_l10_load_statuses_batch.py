"""Trace whole outage and finding passes with the same work and different fleet sizes."""

import json
import time
from contextlib import contextmanager

import pytest

from backend import models, org_turns, performance, scheduler, source_outages, start_places, turn_fixer
from backend.store import H
from backend.tests.helpers.statement_scope import measuring, recorder


@contextmanager
def trace(c):
    statements = []
    c.set_trace_callback(recorder(statements))
    try:
        with measuring(statements):
            yield statements
    finally:
        c.set_trace_callback(None)


def add_runners(c, ids, revoked=False):
    now = H.now()
    c.executemany(
        "INSERT INTO runners(id,label,owner_id,token_hash,created_at,revoked_at) "
        "VALUES(?,?,(SELECT id FROM humans LIMIT 1),?,?,?)",
        [(rid, rid.upper(), rid, now, now if revoked else None) for rid in ids],
    )


def readings(c, rid):
    now = int(time.time())
    c.executemany(
        "INSERT INTO runner_load_samples(runner_id,created_at,sampled_at,cpu_pct,mem_used,mem_total,running_turns) "
        "VALUES(?,?,?,95,1,4,2)",
        [(rid, at, at) for at in range(now - 300, now + 1, 60)],
    )
    return now


@pytest.mark.parametrize("path", ["due", "sync", "finding"])
def test_quiet_fleet_statement_count(company, path):
    counts = []
    with company.transaction() as c:
        add_runners(c, ["b", "a"])
        for active in (2, 20):
            if active == 20:
                add_runners(c, [f"extra-{i}" for i in range(18)])
                add_runners(c, [f"retired-{i}" for i in range(30)], revoked=True)
                readings(c, "retired-0")
            with trace(c) as sql:
                if path == "due":
                    assert not scheduler._source_outages_due(c)
                elif path == "sync":
                    source_outages.sync(c, company.settings)
                else:
                    turns = dict(running=0, starting=0, warning=1, stop=2, in_use=0)
                    result = turn_fixer.finding(c, company.settings, turns)
                    assert len(result["computers"]) == min(active, 10)
                    assert [x["label"] for x in result["computers"][:2]] == ["A", "B"]
                    assert not result["waits"]
            counts.append(len(sql))
            assert not incidents(c)
        assert counts[0] == counts[1] > 0


def test_finding_reuses_snapshot_summaries_under_writer(company):
    with company.transaction() as c:
        add_runners(c, ["b", "a"])
        # Installing a trace clears the connection cache, so start tracing before the snapshot populates it.
        with trace(c) as sql:
            turns = org_turns.snapshot(c, company.settings)
            sql.clear()
            found = turn_fixer.finding(c, company.settings, turns)
        assert [x["label"] for x in found["computers"]] == ["A", "B"]
        assert not [q for q in sql if "FROM runners_with_state" in q]
        assert len([q for q in sql if "FROM runner_load_samples" in q]) == 1


def test_finding_batches_only_missing_summaries_after_a_write(company):
    with company.transaction() as c:
        add_runners(c, ["a", "b"])
        with trace(c) as sql:
            turns = org_turns.snapshot(c, company.settings)
            add_runners(c, ["c"])
            start_places.summary(c, "a", company.settings)
            sql.clear()
            found = turn_fixer.finding(c, company.settings, turns)
        assert [x["label"] for x in found["computers"]] == ["A", "B", "C"]
        (batch,) = [q for q in sql if "FROM runners_with_state" in q]
        assert "'a'" not in batch and "'b'" in batch and "'c'" in batch


def incidents(c):
    rows = c.execute(
        "SELECT value FROM registry_metadata WHERE key LIKE ? ORDER BY rowid", (source_outages.PREFIX + "%",)
    )
    records = (json.loads(raw) for (raw,) in rows)
    return {record["source"]: record["active"] for record in records}


def test_overload_order_and_recovery_after_revocation(company):
    with company.transaction() as c:
        add_runners(c, ["b", "a", "idle"])
        readings(c, "a")
        readings(c, "b")
        assert scheduler._source_outages_due(c)
        source_outages.sync(c, company.settings)
        assert list(incidents(c)) == ["computer:a", "computer:b"]
        assert all(incidents(c).values())

        turns = dict(running=0, starting=0, warning=1, stop=2, in_use=0)
        result = turn_fixer.finding(c, company.settings, turns)
        busy = dict(cpu_pct=95, mem_pct=25, stale=False, overloaded=True, running=0)
        idle = dict(cpu_pct=None, mem_pct=None, stale=False, overloaded=False, running=0)
        assert result["computers"] == [dict(label="A", **busy), dict(label="B", **busy), dict(label="IDLE", **idle)]

        c.execute("UPDATE runners SET revoked_at=? WHERE id='b'", (H.now(),))
        source_outages.sync(c, company.settings)
        assert incidents(c) == {"computer:a": True, "computer:b": False}
        c.execute("UPDATE runners SET revoked_at=?", (H.now(),))
        assert scheduler._source_outages_due(c)
        source_outages.sync(c, company.settings)
        assert not any(incidents(c).values())
        assert not scheduler._source_outages_due(c)
        assert turn_fixer.finding(c, company.settings, turns)["computers"] == []


def attempt(c):
    add_runners(c, ["a"])
    c.execute("INSERT INTO attempts(id,runner_id,bot_id,created_at) VALUES('turn','a','ops',?)", (H.now(),))


def test_unknown_start_issues_no_snapshot_write(company):
    with company.transaction() as c:
        attempt(c)
        with trace(c) as sql:
            performance.stamp_attempt(c, "turn", "a", "start")
        assert not [s for s in sql if "attempt_load_snapshots" in s]


@pytest.mark.parametrize("mode", ["on", "off", "revoked"])
def test_fallback_reads_mode_once_and_respects_opt_out(company, mode):
    with company.transaction() as c:
        attempt(c)
        at = readings(c, "a")
        if mode == "off":
            c.execute("UPDATE runners SET performance='off'")
        elif mode == "revoked":
            c.execute("UPDATE runners SET revoked_at=?", (H.now(),))
        with trace(c) as sql:
            performance.stamp_attempt(c, "turn", "a", "start")
        rows = c.execute("SELECT at_start,at_end FROM attempt_load_snapshots").fetchall()
        snapshot = models.LoadSnapshot(at=at, cpu_pct=10, mem_pct=20, running_turns=1)
        performance.stamp_attempt(c, "turn", "a", "end", snapshot)
        if mode == "on":
            assert len(rows) == 1 and rows[0]["at_end"] is None
            start = dict(at=at, cpu_pct=95, mem_pct=25, running_turns=2)
            assert json.loads(rows[0]["at_start"]) == start
            assert performance.attempt_snapshots(c, "turn")["load_end"] == snapshot.model_dump()
            c.execute("UPDATE runners SET performance='off'")
            performance.stamp_attempt(c, "turn", "a", "end")
            assert performance.attempt_snapshots(c, "turn") == {"load_start": start, "load_end": None}
        else:
            assert not rows
            assert not c.execute("SELECT 1 FROM attempt_load_snapshots").fetchone()
        assert len([s for s in sql if "FROM runners " in s]) == 1
        if mode != "on":
            assert not [s for s in sql if "attempt_load_snapshots" in s]
