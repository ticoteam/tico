"""Migration 20261204064009_drop_dead_tables_and_collect: the dead tables and columns go unless something outside Tico
depends on them, and the Collect step's past runs stay readable. Synthetic rows on the baseline schema."""

import importlib
import sqlite3
from contextlib import closing

import pytest

from backend import ask_ingest as A
from backend import maintenance as M
from backend import migrations

MIGRATION = importlib.import_module("backend.migrations.20261204064009_drop_dead_tables_and_collect")


@pytest.fixture
def c():
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript((migrations.DIRECTORY / migrations.BASELINE).read_text(encoding="utf-8"))
        conn.execute("PRAGMA foreign_keys=ON")
        yield conn


def tables(c):
    return {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def columns(c, table):
    return {row[1] for row in c.execute(f"PRAGMA table_info({table})")}


def test_everything_dead_goes_on_a_plain_database(c):
    present = [t for t in MIGRATION.TABLES if t in tables(c)]
    assert present, "the baseline has the dead tables"
    MIGRATION.up(c)
    MIGRATION.up(c)  # again: nothing more
    assert not set(MIGRATION.TABLES) & tables(c)
    assert "keep_warm_hours" not in columns(c, "pipelines")
    assert "chores_budget" not in columns(c, "ask_ingest_settings")


def test_what_something_else_depends_on_stays(c):
    c.execute("CREATE VIEW outside_entity_views AS SELECT * FROM entity_views")
    c.execute("CREATE TABLE outside_followups(id TEXT PRIMARY KEY, f TEXT REFERENCES thread_followups(id))")
    c.execute("CREATE INDEX outside_chores ON ask_ingest_settings(chores_budget)")
    c.execute("CREATE VIEW outside_warm AS SELECT id, keep_warm_hours FROM pipelines")
    MIGRATION.up(c)
    left = tables(c)
    assert {"entity_views", "thread_followups"} <= left
    assert not {"factory_manager_runs", "call_voice_options", "memory_tidy_passes"} & left
    assert "chores_budget" in columns(c, "ask_ingest_settings")
    assert "keep_warm_hours" in columns(c, "pipelines")
    # The settings write still fills the column it left (NOT NULL, no default).
    A.save(c, "human:ana", "human:ana", {"mode": "on", "budget": 10, "criteria": []})
    assert c.execute("SELECT chores_budget FROM ask_ingest_settings WHERE person='human:ana'").fetchone()[0] == 5


def test_a_past_collect_run_still_shows_its_step(c):
    c.execute(
        "INSERT INTO maintenance_runs(id,occurrence_key,trigger,step,started_at,heartbeat_at,finished_at,ok) "
        "VALUES('mr1','run_now:mr1','run_now','collect','2026-11-20T10:00:00.000000Z','2026-11-20T10:00:00.000000Z',"
        "'2026-11-20T10:01:00.000000Z',1)"
    )
    c.execute(
        "INSERT INTO maintenance_run_steps(id,maintenance_run_id,step,status,reason,started_at,finished_at,details) "
        "VALUES('s1','mr1','collect','ran','did work','2026-11-20T10:00:00.000000Z','2026-11-20T10:01:00.000000Z','{}')"
    )
    MIGRATION.up(c)
    view = M._run_view(c, c.execute("SELECT * FROM maintenance_runs WHERE id='mr1'").fetchone())
    assert view["step"] == "collect" and [s["step"] for s in view["steps"]] == ["collect"]
    assert "collect" not in M.ORDER, "nothing lists or runs it"
