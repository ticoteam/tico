"""A new database and the oldest one this code opens, upgraded, end up with the same schema.

A new file loads the baseline (backend/migrations/baseline.sql) and runs only the migration files written after it; a
database at the compatibility floor (a v0.6.450 install, fixtures/schema_floor.sql) runs every file the floor did
not ship. Both then take the same start. If the baseline lacks something the files make, or a file was folded into
the baseline that a floor database never ran, the two differ here: table by table, column by column, and every index,
view and trigger by its SQL. Tables made on first use count too: the fixture holds the floor's, and both sides get
this source's.
"""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from backend import migrations
from backend.config import Settings
from backend.store import Store
from backend.tests import schema_source as S

ROOT = Path(__file__).resolve().parents[2]
FLOOR = Path(__file__).parent / "fixtures" / "schema_floor.sql"
# Rows a migration the baseline records wrote on every database it ran on (scripts/schema_baseline.py SEEDS): a new
# file has them from the baseline, an upgraded one from running that migration. Ids and times may differ.
SEED_ROWS = (
    "SELECT id FROM acl_epoch",
    "SELECT key, label, kind FROM tags WHERE kind = 'builtin'",
    "SELECT id, name, on_kind, target_id, then_do, status FROM stage_rules WHERE id LIKE 'builtin:%'",
)
# Tables only an install's own past fills: the floor fixture's cutover records, the profile its strategy wrote, and
# the change feed and history its retired Strategy and Market wrote (a new file has neither).
HISTORY = {"company_profile", "redesign_migrated", "changes", "history_events"}


def start(path):
    Store(Settings(db_path=path)).initialize()


def read(path, creates, columns):
    with closing(sqlite3.connect(path)) as conn:
        S.add_lazy_tables(conn, creates, columns)
        conn.commit()
        return S.shape(conn), sorted(r[0] for r in conn.execute("SELECT version FROM schema_migrations"))


def rows(path):
    """The seed rows SEED_ROWS reads, and the tables that hold any row."""
    with closing(sqlite3.connect(path)) as conn:
        seeds = [sorted(conn.execute(query).fetchall()) for query in SEED_ROWS]
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return seeds, {t for t in tables if conn.execute(f'SELECT 1 FROM "{t}" LIMIT 1').fetchone()}


@pytest.fixture(scope="module")
def shapes(tmp_path_factory):
    """(new, upgraded, new after a second start): each a (shape, recorded migrations) pair, then the rows (`rows`) of
    the new one and the upgraded one. Built once: three starts."""
    creates, columns = S.statements(ROOT)
    tmp = tmp_path_factory.mktemp("baseline")
    new = tmp / "new.sqlite"
    start(new)
    first = read(new, creates, columns)
    start(new)
    again = read(new, creates, columns)
    old = tmp / "floor.sqlite"
    with closing(sqlite3.connect(old)) as conn:
        conn.executescript(FLOOR.read_text())
    start(old)
    return first, read(old, creates, columns), again, rows(new), rows(old)


def differences(a, b):
    out = []
    for name in sorted(set(a) | set(b)):
        if a.get(name) != b.get(name):
            out.append(f"{name}: new={a.get(name)!r} upgraded={b.get(name)!r}"[:600])
    return out


def test_a_new_database_has_the_schema_of_the_floor_upgraded(shapes):
    (new, _), (upgraded, _), *_ = shapes
    assert not differences(new, upgraded)


def test_a_new_database_has_the_seed_rows_of_the_floor_upgraded(shapes):
    """A migration the baseline records never runs on a new file: the rows it wrote must come from the baseline."""
    *_, (new_seeds, new_filled), (upgraded_seeds, upgraded_filled) = shapes
    assert all(upgraded_seeds), "the floor upgraded lacks a seed row SEED_ROWS reads"
    assert new_seeds == upgraded_seeds
    assert upgraded_filled - new_filled - HISTORY == set(), "tables only the upgraded database has rows in"


def test_neither_hub_has_a_flight_table_the_recorders_own_file_has_them(shapes):
    """backend/flight.py makes the flight_* tables in hub.flight.db: the lazy-table scan must not add them to the hub."""
    (new, _), (upgraded, _), *_ = shapes
    assert [n for n in (*new, *upgraded) if n.split(" ", 1)[1].startswith("flight")] == []  # "table flight_db"


def test_both_record_every_migration_file_and_a_second_start_changes_nothing(shapes):
    (new, recorded), (_, upgraded), (again, recorded_again), *_ = shapes
    files = {m.version for m in migrations.files()}
    assert files <= set(recorded) and files <= set(upgraded)
    assert again == new and recorded_again == recorded


def test_a_database_below_the_floor_is_refused_before_anything_is_written(tmp_path):
    """A file with tables but without the floor's migration: an older Tico's, or not Tico's."""
    path = tmp_path / "hub.sqlite"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(FLOOR.read_text())
        conn.execute("DELETE FROM schema_migrations WHERE version=?", (max(migrations.retired()),))
        conn.commit()
    before = path.read_bytes()
    with pytest.raises(migrations.MigrationError, match="run Tico 0.6.450 on it once"):
        start(path)
    assert path.read_bytes() == before


def test_a_new_file_that_fails_its_baseline_is_left_empty(tmp_path, monkeypatch):
    """The baseline loads in one transaction: a failure part way leaves no table, so the next start is a new file."""
    broken = tmp_path / "migrations"
    broken.mkdir()
    text = (migrations.DIRECTORY / migrations.BASELINE).read_text()
    (broken / migrations.BASELINE).write_text(text + "\nCREATE TABLE bots(id TEXT);\n")
    conn = sqlite3.connect(":memory:", isolation_level=None)
    with pytest.raises(sqlite3.OperationalError, match="already exists"):
        migrations.apply(conn, broken)
    assert not conn.execute("SELECT 1 FROM sqlite_master").fetchone()
