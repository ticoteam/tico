"""Migration 20261204175153_retire_task_sweep: the "Sweep stuck tasks" routine Tico seeded for Agent Ops is deleted, as
its automation once moved and as its schedule row before, and nothing else is. Synthetic rows on the baseline schema."""

import sqlite3
from contextlib import closing

import pytest

from backend import migrations

SQL = (migrations.DIRECTORY / "20261204175153_retire_task_sweep.sql").read_text(encoding="utf-8")


@pytest.fixture
def c():
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        conn.executescript((migrations.DIRECTORY / migrations.BASELINE).read_text(encoding="utf-8"))
        yield conn


def schedule(c, sid, bot, key):
    c.execute(
        "INSERT INTO schedules(id, bot, routine_key, title, next_due_at) VALUES(?,?,?,?,?)", (sid, bot, key, sid, "x")
    )


def automation(c, aid, moved_from=None):
    c.execute(
        "INSERT INTO automations(id, name, owner_id, trigger_type, enabled, flow, version, created_at, created_by_id, "
        "updated_at, next_due_at) VALUES(?,?,?,'schedule',1,'{}',1,'t','tico','t','x')",
        (aid, aid, "bot:botops"),
    )
    if moved_from:
        c.execute(
            "INSERT INTO redesign_migrated(kind, id, migration, automation) VALUES('routine',?,'m',?)",
            (moved_from, aid),
        )


def live(c, table):
    return [r[0] for r in c.execute(f"SELECT id FROM {table} WHERE deleted_at IS NULL ORDER BY id")]


def test_the_seeded_sweep_goes_moved_or_not_and_a_second_run_changes_nothing(c):
    schedule(c, "botops:task-sweep", "botops", "task-sweep")
    automation(c, "a-sweep", moved_from="botops:task-sweep")
    schedule(c, "botops:other", "botops", "other")
    automation(c, "a-other", moved_from="botops:other")
    schedule(c, "ops:task-sweep", "ops", "task-sweep")  # another bot's routine of the same key is a person's
    c.executescript(SQL)
    assert live(c, "automations") == ["a-other"]
    assert live(c, "schedules") == ["botops:other", "ops:task-sweep"]
    gone = c.execute("SELECT enabled, next_due_at FROM automations WHERE id='a-sweep'").fetchone()
    assert gone == (0, None)
    stamp = c.execute("SELECT deleted_at FROM automations WHERE id='a-sweep'").fetchone()[0]
    c.executescript(SQL)
    assert c.execute("SELECT deleted_at FROM automations WHERE id='a-sweep'").fetchone()[0] == stamp
