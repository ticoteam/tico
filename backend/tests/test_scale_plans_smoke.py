"""The scale plan check (scripts/check_scale_plans.py) at a fifth of its size: every hot call seeks on a company with
ANALYZE statistics, and each guard fails, naming the bad plan, when the index it needs is gone or a read regresses to
a scan, a sort or a correlated subquery. Release validation runs the full size."""

import importlib.util
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("check_scale_plans", ROOT / "scripts" / "check_scale_plans.py")
assert _SPEC and _SPEC.loader
S = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(S)

# Before Batch 1: the roster's people who cannot act were walked again for every person (task_requirements).
OLD_ACTIVE_PEOPLE_SQL = (
    "SELECT h.id FROM humans h WHERE NOT EXISTS (SELECT 1 FROM registry_metadata m, "
    "json_each(CASE WHEN json_valid(m.value) THEN m.value ELSE '{}' END, '$.people') p "
    "WHERE m.key='people' AND json_extract(p.value, '$.id') = h.id "
    "AND (json_extract(p.value, '$.hidden') OR json_extract(p.value, '$.directory_left') "
    "OR json_extract(p.value, '$.sign_in') = 0))"
)


@pytest.fixture(scope="module")
def company(tmp_path_factory):
    path = tmp_path_factory.mktemp("scale") / "scale.sqlite"
    counts = S.build(path, fast=True)
    assert counts["events"] >= 5000 and counts["fin_feed_txns"] >= 2400, counts
    with closing(sqlite3.connect(path)) as c:
        analysed = {r[0] for r in c.execute("SELECT DISTINCT tbl FROM sqlite_stat1")}
    assert {"attempts", "changes", "events", "fin_feed_txns", "requirements", "visits"} <= analysed
    return path


def test_every_hot_call_seeks_on_a_company_with_statistics(company):
    results = S.audit(company, S.checks(), repeat=1)
    assert not S.failed(results), S.table(results)
    assert all(r.plans for r in results)


def test_each_guard_fails_when_the_index_it_needs_is_gone(company, tmp_path):
    missed = []
    for i, check in enumerate(S.checks()):
        names = {n.removeprefix("COVERING INDEX ") for need in check.need for n in need.split("|")}
        if not names:
            continue  # ACTIVE_PEOPLE_SQL needs no index: its guard is the correlated subquery, proved below
        copy = tmp_path / f"{i}.sqlite"
        shutil.copy(company, copy)
        with closing(sqlite3.connect(copy)) as c:
            for name in sorted(names):
                c.execute(f"DROP INDEX {name}")
            c.commit()
        (result,) = S.audit(copy, [check], repeat=1)
        if result.ok:
            missed.append((check.name, sorted(names), result.plans))
        else:
            # Each diagnostic names what went wrong: the bad plan step, the unused index, or the missing index's error.
            assert any(
                word in p
                for p in result.problems
                for word in ("table scan", "temp B-tree", "not used", "no such index")
            ), result.problems
    assert not missed, missed


def test_a_correlated_or_unindexed_read_fails_with_its_plan_named(company):
    old_people, unindexed, partly_sorted, gone = S.audit(
        company,
        [
            S.Check("old ACTIVE_PEOPLE_SQL", lambda c: c.execute(OLD_ACTIVE_PEOPLE_SQL).fetchall(), lambda s: True),
            S.Check(
                "events by detail, newest target first",
                lambda c: c.execute("SELECT id FROM events WHERE detail=? ORDER BY target LIMIT 5", ("{}",)).fetchall(),
                lambda s: "FROM events" in s,
            ),
            S.Check(
                "new feed rows by day, then amount",  # fin_feed_txns_status seeks and orders the day, not the amount
                lambda c: c.execute(
                    "SELECT id FROM fin_feed_txns WHERE status='new' ORDER BY txn_date, amount LIMIT 5"
                ).fetchall(),
                lambda s: "FROM fin_feed_txns" in s,
            ),
            S.Check("a read that moved", lambda c: None, lambda s: True, need=["events_action_ts"]),
        ],
        repeat=1,
    )
    assert any(p.startswith("correlated subquery: 'CORRELATED SCALAR SUBQUERY") for p in old_people.problems), (
        old_people
    )
    assert any(p.startswith("table scan: 'SCAN events") for p in unindexed.problems), unindexed.problems
    assert any(p.startswith("sort in a temp B-tree") for p in unindexed.problems), unindexed.problems
    # SQLite 3.54 says "LAST TERM OF ORDER BY", 3.45 (CI's Python) "RIGHT PART OF ORDER BY": both sort part of it.
    partial = re.compile(r"^sort in a temp B-tree: 'USE TEMP B-TREE FOR (?:LAST TERM|RIGHT PART) OF ORDER BY'")
    assert any(partial.match(p) for p in partly_sorted.problems), partly_sorted.plans
    assert "SEARCH fin_feed_txns USING INDEX fin_feed_txns_status" in partly_sorted.plans[0][1][0]
    assert gone.problems == ["the call ran no statement this check reads: follow the code to its new SQL"]
    report = S.table([old_people, unindexed, partly_sorted, gone])
    assert report.count("| FAIL: ") == 4 and "SCAN events" in report
