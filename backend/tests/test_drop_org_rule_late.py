"""Migration 20261204085951_drop_org_rule_late: the late-check queue goes unless something outside Tico depends on it.
Synthetic rows on the baseline schema."""

import importlib
import sqlite3
from contextlib import closing

import pytest

from backend import migrations

MIGRATION = importlib.import_module("backend.migrations.20261204085951_drop_org_rule_late")


@pytest.fixture
def c():
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        conn.executescript((migrations.DIRECTORY / migrations.BASELINE).read_text(encoding="utf-8"))
        conn.execute("PRAGMA foreign_keys=ON")
        yield conn


def present(c):
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='org_rule_late'").fetchone() is not None


def test_the_queue_goes_with_its_rows_and_a_second_run_changes_nothing(c):
    assert present(c), "the baseline has the queue"
    c.execute("INSERT INTO org_rule_late(id, verdict, output, created_at) VALUES('l1', '{}', 'x', '2026-12-01')")
    MIGRATION.up(c)
    MIGRATION.up(c)
    assert not present(c)


@pytest.mark.parametrize(
    "outside",
    [
        "CREATE VIEW outside_late AS SELECT id FROM org_rule_late",
        "CREATE TABLE outside_late(id TEXT PRIMARY KEY, l TEXT REFERENCES org_rule_late(id))",
        'CREATE TABLE "outside ""late"""(id TEXT PRIMARY KEY, l TEXT REFERENCES org_rule_late(id))',
    ],
    ids=["view", "foreign-key", "quoted-name"],
)
def test_a_queue_something_else_depends_on_stays(c, outside):
    c.execute(outside)
    MIGRATION.up(c)
    assert present(c)


def test_a_table_named_with_a_quote_does_not_stop_the_drop(c):
    c.execute('CREATE TABLE "odd""name"(id TEXT PRIMARY KEY)')
    MIGRATION.up(c)
    assert not present(c)
