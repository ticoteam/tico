"""Migration 20261204182918_retire_task_sweep: the "Sweep stuck tasks" routine Tico seeded for Agent Ops is deleted, as
the automation it became (found with or without its schedule row) and as its schedule row; its unfinished runs never
run, its finished runs stay, and nothing else is touched. Synthetic rows on the baseline schema."""

import importlib
import json
import sqlite3
from contextlib import closing

import pytest

from backend import migrations

MIGRATION = importlib.import_module("backend.migrations.20261204182918_retire_task_sweep")


@pytest.fixture
def c():
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        conn.executescript((migrations.DIRECTORY / migrations.BASELINE).read_text(encoding="utf-8"))
        yield conn


def schedule(c, sid, bot, key):
    c.execute(
        "INSERT INTO schedules(id, bot, routine_key, title, next_due_at) VALUES(?,?,?,?,?)", (sid, bot, key, sid, "x")
    )


def automation(c, aid, source=None, recorded=True):
    flow = {"source": {"kind": "routine", "id": source}} if source else {}
    c.execute(
        "INSERT INTO automations(id, name, owner_id, trigger_type, enabled, flow, version, created_at, created_by_id, "
        "updated_at, next_due_at) VALUES(?,?,?,'schedule',1,?,1,'t','tico','t','x')",
        (aid, aid, "bot:botops", json.dumps(flow)),
    )
    if source and recorded:
        c.execute(
            "INSERT INTO redesign_migrated(kind, id, migration, automation) VALUES('routine',?,'m',?)", (source, aid)
        )


def run(c, rid, aid, status):
    c.execute(
        "INSERT INTO automation_runs(id, automation_id, version, started_at, status) VALUES(?,?,1,'t',?)",
        (rid, aid, status),
    )
    c.execute(
        "INSERT INTO automation_mail_actions(id, automation_id, run_id, mailbox, msg_id, action, args, state, "
        "created_at) VALUES(?,?,?,'m','x','archive','{}','queued','t')",
        ("mail-" + rid, aid, rid),
    )


def live(c, table):
    return [r[0] for r in c.execute(f"SELECT id FROM {table} WHERE deleted_at IS NULL ORDER BY id")]


def statuses(c, table, column):
    return dict(c.execute(f"SELECT id, {column} FROM {table} ORDER BY id").fetchall())


def snapshot(c):
    return [
        c.execute(f"SELECT * FROM {t} ORDER BY id").fetchall() for t in ("automations", "automation_runs", "schedules")
    ]


def test_the_seeded_sweep_goes_its_queued_runs_never_run_and_a_second_run_changes_nothing(c):
    schedule(c, "botops:task-sweep", "botops", "task-sweep")
    automation(c, "a-sweep", source="botops:task-sweep")
    schedule(c, "botops:other", "botops", "other")
    automation(c, "a-other", source="botops:other")
    schedule(c, "ops:task-sweep", "ops", "task-sweep")  # another bot's routine of the same key is a person's
    for rid, status in (("r-ok", "ok"), ("r-queued", "queued"), ("r-waiting", "waiting"), ("r-held", "held")):
        run(c, rid, "a-sweep", status)
    run(c, "r-other", "a-other", "queued")
    MIGRATION.up(c)
    assert live(c, "automations") == ["a-other"]
    assert live(c, "schedules") == ["botops:other", "ops:task-sweep"]
    assert c.execute("SELECT enabled, next_due_at FROM automations WHERE id='a-sweep'").fetchone() == (0, None)
    assert statuses(c, "automation_runs", "status") == {
        "r-ok": "ok",
        "r-held": "skipped",
        "r-other": "queued",
        "r-queued": "skipped",
        "r-waiting": "skipped",
    }
    canceled = c.execute("SELECT run_id FROM automation_mail_actions WHERE state='canceled' ORDER BY run_id")
    assert [r[0] for r in canceled] == ["r-held", "r-queued", "r-waiting"]
    before = snapshot(c)
    MIGRATION.up(c)
    assert snapshot(c) == before


def test_a_moved_sweep_whose_schedule_row_and_record_are_gone_still_goes(c):
    automation(c, "a-sweep", source="botops:task-sweep", recorded=False)
    run(c, "r-queued", "a-sweep", "queued")
    MIGRATION.up(c)
    assert live(c, "automations") == []
    assert statuses(c, "automation_runs", "status") == {"r-queued": "skipped"}


def test_a_database_without_the_tables_is_passed_over():
    with closing(sqlite3.connect(":memory:")) as conn:
        MIGRATION.up(conn)
        conn.execute(
            "CREATE TABLE schedules(id TEXT, bot TEXT, routine_key TEXT, deleted_at TEXT, updated_at TEXT, next_due_at TEXT)"
        )
        conn.execute("INSERT INTO schedules(id, bot, routine_key) VALUES('botops:task-sweep','botops','task-sweep')")
        MIGRATION.up(conn)
        assert conn.execute("SELECT deleted_at IS NOT NULL FROM schedules").fetchone() == (1,)
