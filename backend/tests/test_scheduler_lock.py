"""The scheduler tick never holds the write lock for the whole pass (support ticket TK-RCZJXEWA).

A tick on a hub with many tasks and routines (schedule automations now) used to run every step, every routine and the
due-date reminder scan in one write transaction; the reminder scan read every task row under it, so the lock was held 20-30 s.
Due-date reminders are gone (a due date sets Late); the bound still holds for every step left.
Work under the lock is counted in SQLite VM instructions, not seconds, so the bound holds on a slow machine.
"""

import json
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone

from backend.tests.helpers.api import post  # noqa: F401
from backend import release_schedule_routes as RS
from backend import routines
from backend.scheduler import Scheduler, stamp
from backend.store import H
from backend.tests.helpers import engine as X

AT = datetime(2026, 9, 10, 17, 0, tzinfo=timezone.utc)  # 10:00 Pacific: the default release hour (release_hour.py)
TASKS = 40000
ROUTINES = 80
# Instructions a single write transaction may run, in units of STEP. A full scan of the seeded tasks table
# runs about a million; a step, a routine or a reminder batch here runs well under a quarter of that.
STEP = 1000
BOUND = 250


SHIP = (
    {"name": "Build", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
    {
        "name": "Ship",
        "owner": "assignee",
        "requirements": [{"kind": "item", "source": "github", "condition": "in_release"}],
    },
)


def release_waiter(c):
    """The Release Owner (ops), the 10:00 release hour, and one task built and waiting in Ship for a release."""
    X.bot(c, "ops")
    X.pipeline(c, "ship", "Shipping", SHIP)
    waiter = X.new_task(c, X.ANA, "Fix the login loop", "ship", assignee="bot:ops")
    X.say_done(c, waiter)
    X.E.move(c, waiter["id"], X.E.NEXT, "bot:ops", seen_version=X.E.task(c, waiter["id"])["version"])
    RS.save(c, X.ANA, {"on": True, "times": ["10:00"], "bot": "ops"})
    return waiter["id"]


def seed(store):
    """Many wide live tasks in no stage, a few hundred with due dates that keep coming back, one task waiting in a stage
    for a release, and many routines not yet due. With every other task in no stage, ANALYZE says a stage matches every
    task: the statistics under which SQLite 3.45 scans tasks_stage for an equality (RS.IN_STAGE)."""
    body = "x" * 2000
    rows = []
    for i in range(TASKS):
        status = "open"  # a row made by hand may only start open (tasks_enter_only)
        owner = "bot:assistant" if i % 3 else "ana"
        due = None
        if i % 50 == 0:
            # due tomorrow (inside the day of slack), or long past and owned by a paused bot
            due = stamp(AT + timedelta(hours=10)) if i % 100 else "2026-09-01"
            owner = "bot:assistant" if i % 100 else "bot:finance"
        rows.append(
            (
                str(uuid.uuid4()),
                f"Task {i}",
                body,
                "ana",
                owner,
                status,
                due,
                None,
                "2026-01-01T00:00:00Z",
                "2026-01-01T00:00:00Z",
            )
        )
    with store.transaction() as c:
        c.executemany(
            "INSERT INTO tasks(id,title,body,requester_id,owner_id,status,due_at,conversation_id,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        release_waiter(c)
        for i in range(ROUTINES):  # each moves to its schedule automation
            routine(c, f"r{i}", f"Routine {i}")
        c.execute("UPDATE bots SET state='paused' WHERE slug='finance'")


def routine(c, key, title, due=None):
    """A routine of the COO's, seeded the way Tico seeds one: its schedule automation, due at `due` when given."""
    aid = routines.create(
        c, H.TICO_ACTOR, "assistant", {"title": title, "cron": "0 9 * * *", "timezone": "UTC", "text": "Do it"}, key=key
    )["automation"]
    if due:
        c.execute("UPDATE automations SET next_due_at=? WHERE id=?", (due, aid))
    return aid


def watch(store, monkeypatch):
    """Every write transaction the tick opens: its instruction count and how long it held the lock."""
    seen = []
    original = store.transaction

    @contextmanager
    def counted():
        with original() as c:
            entry = {"steps": 0, "started": time.monotonic()}

            def tick():
                entry["steps"] += 1
                return 0

            c.set_progress_handler(tick, STEP)
            try:
                yield c
            finally:
                c.set_progress_handler(None, 0)
                entry["ms"] = (time.monotonic() - entry["started"]) * 1000
                seen.append(entry)

    monkeypatch.setattr(store, "transaction", counted)
    return seen


SLOT = "2026-09-10T10:00"  # the release hour at AT, in company time (release_hour.due)


def release_slots(store):
    """The release hour's fired slots (release_schedule_routes.FIRED)."""
    with store.read() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key='release-schedule-fired'").fetchone()
    return json.loads(row[0]) if row and row[0] else {}


def test_tick_holds_the_write_lock_only_briefly_per_step(api, monkeypatch):
    store = api.app.state.store
    seed(store)
    scheduler = Scheduler(store, api.app.state.execution)
    # The first tick, just before the release hour: every routine gets its next_due. The release hour then fires in
    # the timed tick, every run: fired in the first tick it was never timed, and timed only when that tick failed to
    # fire it, which made its scan of every open task (280 steps) a red now and then.
    scheduler.tick(AT - timedelta(seconds=10))
    assert SLOT not in release_slots(store), "the release hour fired in the warm-up tick, outside the measurement"
    seen = watch(store, monkeypatch)
    started = time.monotonic()
    result = scheduler.tick(AT + timedelta(seconds=10))
    tick_ms = (time.monotonic() - started) * 1000
    assert not result["failures"]
    assert seen, "the tick writes its health row"
    assert SLOT in release_slots(store), "the release hour did not fire in the timed tick"
    assert release_slots(store)[SLOT]["tasks"] == 1, "the release hour missed the task waiting for a release"
    worst = max(seen, key=lambda e: e["steps"])
    print(
        f"tick {tick_ms:.0f} ms, {len(seen)} write transactions, longest hold {max(e['ms'] for e in seen):.0f} ms, "
        f"most work {worst['steps'] * STEP} instructions"
    )
    assert worst["steps"] < BOUND, worst
    with store.read() as c:
        health = json.loads(c.execute("SELECT detail FROM service_health WHERE service='scheduler'").fetchone()[0])
    assert {"tick_ms", "hold_ms", "hold_step", "wait_ms"} <= set(health)


def plan(c, sql, *args):
    return " | ".join(row[-1] for row in c.execute("EXPLAIN QUERY PLAN " + sql, args))


def test_the_release_hour_reads_only_release_stages_when_every_task_is_in_general(api):
    """A real hub puts every new task in General: 40,000 open there, one waiting in Ship for a release. Reading what
    waits for a release (RS.pending, under the scheduler's write lock at the release hour) seeks the release stage; it
    never steps through General's open tasks, as the read did before (320k instructions on SQLite 3.54.1)."""
    store = api.app.state.store
    with store.transaction() as c:
        waiter = release_waiter(c)
        placed(c, "general", "general-todo", "open")  # as task_engine.enter places a new task
    assert read_waiting(store) == [waiter]


def test_the_release_hour_reads_only_the_open_tasks_of_a_release_stage_with_a_long_history(api):
    """A stage keeps the tasks that finished in it: 40,000 done in Ship, one waiting there for a release. Reading
    what waits seeks the stage's open tasks; it never steps through the ones that are done."""
    store = api.app.state.store
    with store.transaction() as c:
        waiter = release_waiter(c)
        placed(c, "ship", "ship-ship", "done")
    assert read_waiting(store) == [waiter]


def placed(c, pipeline, stage, status):
    """TASKS tasks in `stage` with `status`. These rows are only for the query planner and the read, so the insert
    trigger is set aside for them and put back in the same transaction."""
    [sql] = c.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='tasks_enter_only'").fetchone()
    c.execute("DROP TRIGGER tasks_enter_only")
    c.executemany(
        "INSERT INTO tasks(id,title,requester_id,owner_id,status,pipeline_id,stage_id,created_at,updated_at) "
        "VALUES(?,?,'human:ana','bot:assistant',?,?,?,?,?)",
        [
            (str(uuid.uuid4()), f"Task {i}", status, pipeline, stage, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z")
            for i in range(TASKS)
        ],
    )
    c.execute(sql)


def read_waiting(store):
    """RS.pending on a fresh, analysed connection, as the scheduler's write lock reads it: its plan seeks tasks_stage
    on both columns, and the read stays under 10k instructions. Returns what it found."""
    with closing(sqlite3.connect(store.settings.db_path)) as c:
        c.execute("ANALYZE tasks")
        c.execute("ANALYZE requirements")
        c.commit()
    with closing(sqlite3.connect(store.settings.db_path)) as c:  # a connection reads sqlite_stat1 when it opens
        found = plan(c, RS.IN_STAGE, "ship-ship")
        assert found.startswith("SEARCH tasks USING INDEX tasks_stage") and "status" in found, (
            sqlite3.sqlite_version,
            found,
        )
        steps = [0]

        def tick():
            steps[0] += 1
            return 0

        c.set_progress_handler(tick, STEP)
        waiting = RS.pending(c)
        c.set_progress_handler(None, 0)
    assert steps[0] < 10, (sqlite3.sqlite_version, steps[0] * STEP)
    return waiting


def test_a_release_stage_is_sought_when_every_task_sits_in_one_stage(api):
    """ANALYZE on a hub whose open tasks all sit in one stage says a stage matches every row; SQLite 3.45 then scans
    all of tasks_stage for an equality on it. The release hour's read of a stage still seeks it (RS.IN_STAGE)."""
    store = api.app.state.store
    with closing(sqlite3.connect(store.settings.db_path)) as c:
        c.execute("ANALYZE tasks")  # makes sqlite_stat1
        c.execute("DELETE FROM sqlite_stat1 WHERE tbl='tasks'")
        c.executemany(
            "INSERT INTO sqlite_stat1(tbl, idx, stat) VALUES('tasks', ?, ?)",
            [("tasks_stage", "40000 40000 40000"), ("sqlite_autoindex_tasks_1", "40000 1")],
        )
        c.commit()
    with closing(sqlite3.connect(store.settings.db_path)) as c:  # a connection reads sqlite_stat1 when it opens
        assert c.execute("SELECT stat FROM sqlite_stat1 WHERE idx='tasks_stage'").fetchone() == ("40000 40000 40000",)
        found = plan(c, RS.IN_STAGE, "ship-ship")
    assert found.startswith("SEARCH tasks USING INDEX tasks_stage") and "status" in found, (
        sqlite3.sqlite_version,
        found,
    )


def test_split_tick_still_fires_each_occurrence_once(api):
    store = api.app.state.store
    with store.transaction() as c:
        made = [routine(c, f"m{i}", f"Morning {i}", due="2026-09-09T16:00:00.000000Z") for i in range(3)]
    # Two schedulers, as across a restart: the occurrences do not fire twice.
    first = Scheduler(store, api.app.state.execution).tick(AT)
    second = Scheduler(store, api.app.state.execution).tick(AT)
    assert not first["failures"] and not second["failures"]
    with store.read() as c:
        runs = [
            r[0] for r in c.execute("SELECT automation_id FROM automation_runs WHERE automation_id IN (?,?,?)", made)
        ]
        assert sorted(runs) == sorted(made)
        assert (
            c.execute(
                "SELECT count(*) FROM tasks WHERE owner_id='bot:assistant' AND title LIKE 'Morning %'"
            ).fetchone()[0]
            == 3
        )
