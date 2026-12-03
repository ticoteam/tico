"""Reads that ran on hot paths as scans now seek: a bot's status change finds its tasks through indexes inside the
writer (task_reads.status_moved), the roster's people who cannot act are read once per statement, not once per person
(task_requirements.ACTIVE_PEOPLE_SQL), and the company-wide file library pages through an ordered index
(file_library.scan). Each keeps its answer."""

import json
from contextlib import closing

import pytest

from backend import file_library, task_reads
from backend import hubdb as H
from backend import task_requirements as R

OLD_ACTIVE_PEOPLE_SQL = (
    "SELECT h.id FROM humans h WHERE NOT EXISTS (SELECT 1 FROM registry_metadata m, "
    "json_each(CASE WHEN json_valid(m.value) THEN m.value ELSE '{}' END, '$.people') p "
    "WHERE m.key='people' AND json_extract(p.value, '$.id') = h.id "
    "AND (json_extract(p.value, '$.hidden') OR json_extract(p.value, '$.directory_left') "
    "OR json_extract(p.value, '$.sign_in') = 0))"
)


@pytest.fixture
def c(tmp_path):
    with closing(H.connect(tmp_path / "hub.db")) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")  # bare rows: no bots, stages or pipelines behind them
        yield conn


def plan(c, sql, args=()):
    return [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + sql, args)]


def statements(c, call):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        call()
    finally:
        c.set_trace_callback(None)
    return seen


def test_a_bots_status_change_finds_its_tasks_through_indexes_and_only_its_open_ones(c, monkeypatch):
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
        c.execute("INSERT OR REPLACE INTO task_move_guards(id,open,task_id) VALUES(1,1,?)", (tid,))  # as move() does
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
    ran = statements(c, lambda: task_reads.status_moved(c, ["ops"]))
    assert sent == [(["on-stage", "on-visit", "owned"], "status")]
    found = [s for s in ran if "FROM requirements" in s]
    assert len(found) == 1
    steps = plan(c, found[0])
    assert not [s for s in steps if s.startswith("SCAN v")], steps  # never every open visit, inside the writer
    assert any("visits_stage_open" in s for s in steps) and any("requirements_person" in s for s in steps), steps


def test_a_delta_past_its_cap_is_a_full_read(c):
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
def test_the_people_who_can_act_are_read_once_per_statement_with_the_same_answer(c, people):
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
    steps = plan(c, R.ACTIVE_PEOPLE_SQL)
    assert not [s for s in steps if "CORRELATED" in s], steps


def test_the_file_library_pages_through_its_ordered_index_and_keeps_every_file_once(c):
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
    steps = plan(c, later)
    assert any("SEARCH f USING INDEX bot_files_active_recent" in s for s in steps), steps
    assert not [s for s in steps if "TEMP B-TREE" in s], steps
