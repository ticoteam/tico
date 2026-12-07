"""The flight recorder keeps its tables in a file of its own beside the server's database (`<stem>.flight.db`): the
server's database gets no recorder write, the file is owner-only from the start and made so again if opened up, a file
that is not a database is replaced, a new file starts with the server database's recent recorder rows (an upgrade moves
the history before the drop), and backups never carry it."""

import json
import os
import sqlite3
import stat
import time
from contextlib import closing

import pytest
from backend import backup, flight, migrations
from backend.config import Settings
from backend.store import Store
from backend.tests.helpers.api import headers  # noqa: F401  (the api fixture)

NOW = 1_700_000_040


@pytest.fixture
def store(tmp_path):
    s = Store(Settings(db_path=tmp_path / "hub.db", registry_dir=tmp_path), flight.Recorder())
    s.initialize(seed_market=False)
    flight._READY.clear()
    return s


def hub_flight_tables(db_path):
    """The flight_* tables (and their indexes) in the server's own database: none since the drop migration."""
    with closing(sqlite3.connect(db_path)) as c:
        return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE name LIKE 'flight%'")}


def hub_flight_rows(store):
    """Rows in the server database's old copies of the recorder's tables, which a test made as an older server had."""
    with closing(sqlite3.connect(store.settings.db_path)) as c:
        return {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in flight.TABLES}


def make_old_hub_tables(c):
    """What a server before the flight file (and before the drop migration) had in its own database."""
    for statement in flight.SCHEMA:
        c.execute(statement)


def flight_rows(db_path):
    with closing(sqlite3.connect(flight.path(db_path))) as c:
        return {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in flight.TABLES}


def test_the_flight_database_sits_beside_the_servers_and_memory_has_none(tmp_path):
    assert flight.path(tmp_path / "hub.sqlite") == tmp_path / "hub.flight.db"
    assert flight.path(tmp_path / "hub.db") == tmp_path / "hub.flight.db"
    assert flight.path(":memory:") is None and flight.path("") is None


def test_every_recorder_write_goes_to_its_own_file_and_none_to_the_servers_database(store, tmp_path):
    rec = store.recorder
    sampler = flight.Flight(rec, store, store.settings, folder=tmp_path / "flight")
    rec.request("GET /api/v2/tasks", "bot", 200, 1500, 100, "bot:finance", [30, 80, 12])  # slow: a flight_slow row
    rec.web_timing("lcp", "/tasks", 900)
    rec.event("catch_up_unchecked", {"n": 1})
    minute = int(time.time()) // 60 * 60
    rec.drain(minute)
    sampler.record_start()
    sampler.flush(minute)
    sampler.size_db(time.time())
    flight.record_event(store, "note", {"x": 1})
    flight.sweep(store)
    sampler.file.close()

    assert hub_flight_tables(store.settings.db_path) == set()
    got = flight_rows(store.settings.db_path)
    assert got["flight_requests"] and got["flight_slow"] and got["flight_process"] and got["flight_web"]
    assert got["flight_db"] == 1 and got["flight_events"] >= 3  # start, the request's event, the note
    with store.read() as c:  # the readers Health uses, on the server's connection, find the rows
        assert flight.start_times(c) and flight.latest_db_sample(c)["bytes"] > 0
        out = flight.view(c, minutes=5, now=minute + 60)
    assert out["requests"]["n"] == 1 and out["events"]["start"] and "flight_db" not in out


def test_the_file_and_its_wal_and_shm_are_owner_only(store):
    old = os.umask(0o022)
    try:
        flight.record_event(store, "note", {})
        target = flight.path(store.settings.db_path)
        with closing(sqlite3.connect(target)) as c:  # an open connection keeps the -wal and -shm on disk
            c.execute("INSERT INTO flight_events(created_at,kind,detail) VALUES(1,'x','{}')")
            c.commit()
            modes = {name: stat.S_IMODE(os.stat(f"{target}{name}").st_mode) for name in ("", "-wal", "-shm")}
    finally:
        os.umask(old)
    assert modes == {"": 0o600, "-wal": 0o600, "-shm": 0o600}
    with closing(sqlite3.connect(target)) as c:
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_a_new_file_is_owner_only_before_anything_is_written_to_it(store, monkeypatch):
    """Made owner-only when it is made, not chmod-ed afterwards: no moment where others can read it."""
    seen, schema = [], flight._schema
    monkeypatch.setattr(
        flight, "_schema", lambda target, *a: (seen.append(stat.S_IMODE(os.stat(target).st_mode)), schema(target, *a))
    )
    old = os.umask(0o022)
    try:
        flight.record_event(store, "note", {})
    finally:
        os.umask(old)
    assert seen == [0o600]


def test_a_file_made_readable_by_others_is_made_owner_only_again(store):
    flight.record_event(store, "note", {})
    target = flight.path(store.settings.db_path)
    os.chmod(target, 0o644)
    flight._READY.clear()  # the next process
    flight.record_event(store, "note", {})
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600


def test_a_file_that_is_not_a_database_is_replaced_by_the_next_write(store, tmp_path):
    target = flight.path(store.settings.db_path)
    target.write_bytes(b"not a database, " * 512)
    with store.read() as c:  # readers first: empty, never an error
        assert flight.view(c, minutes=5)["flight_db"] == "unreadable"
        assert flight.long_hold_count(c, 0) == 0 and flight.start_times(c) == []
    sampler = flight.Flight(store.recorder, store, store.settings, folder=tmp_path / "flight")
    sampler.record_start()
    sampler.file.close()
    with closing(sqlite3.connect(target)) as c:
        assert c.execute("SELECT kind FROM flight_events").fetchall() == [("start",)]
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600


def test_a_new_file_takes_the_servers_recent_recorder_rows_once(store, monkeypatch):
    monkeypatch.setattr(flight, "_now", lambda: NOW)
    with store.transaction() as c:  # what an older server left in its own database
        make_old_hub_tables(c)
        for at in (NOW - 600, NOW - flight.SEED_SECONDS - 60):
            c.execute(
                "INSERT INTO flight_requests VALUES(?,60,'GET /api/v2/tasks','human',3,0,30,30.0,10,10,10,'{}')", (at,)
            )
        c.execute(
            "INSERT INTO flight_events(created_at,kind,detail) VALUES(?,'start','{\"version\":\"0.1.0\"}')",
            (NOW - 30 * 86400,),
        )
        c.execute("INSERT INTO flight_events(created_at,kind,detail) VALUES(?,'stall','{}')", (NOW - 30 * 86400,))
        c.execute(
            "INSERT INTO flight_slow(created_at,route,ms,parts) VALUES(?,'GET /x',1500,'{\"walk\":3}')", (NOW - 60,)
        )
        c.execute("INSERT INTO flight_db VALUES(?,1,0,0,'{}')", (NOW - 86400,))  # sizes go back further, for 24h growth
    before = hub_flight_rows(store)

    flight.record_event(store, "note", {})

    with flight.tables(store) as c:
        assert [r[0] for r in c.execute("SELECT created_at FROM flight_requests")] == [NOW - 600]
        assert c.execute("SELECT parts FROM flight_slow").fetchone()[0] == '{"walk":3}'
        kinds = [r[0] for r in c.execute("SELECT kind FROM flight_events ORDER BY id")]
        seeded = json.loads(c.execute("SELECT detail FROM flight_events WHERE kind='seeded'").fetchone()[0])
    assert kinds == ["start", "seeded", "note"]  # every start, nothing older than SEED_SECONDS
    assert seeded["rows"] == {"flight_db": 1, "flight_events": 1, "flight_requests": 1, "flight_slow": 1}
    assert hub_flight_rows(store) == before  # only read

    flight._READY.clear()  # the next start: the file is not new, so nothing is copied again
    flight.record_event(store, "note", {})
    with flight.tables(store) as c:
        assert c.execute("SELECT count(*) FROM flight_requests").fetchone()[0] == 1


def old_server_database(store, monkeypatch):
    """The store's database as a release before the flight file left it: the drop migration not run, the seven tables
    in it with recent rows, and no hub.flight.db beside it."""
    monkeypatch.setattr(flight, "_now", lambda: NOW)
    version = next(m for m in migrations.files() if m.version.endswith("_drop_hub_flight_tables")).version
    with closing(sqlite3.connect(store.settings.db_path, isolation_level=None)) as c:
        make_old_hub_tables(c)
        c.execute(
            "INSERT INTO flight_requests VALUES(?,60,'GET /api/v2/tasks','human',3,0,30,30.0,10,10,10,'{}')",
            (NOW - 600,),
        )
        c.execute(
            "INSERT INTO flight_events(created_at,kind,detail) VALUES(?,'start','{\"version\":\"0.6.0\"}')",
            (NOW - 86400,),
        )
        c.execute("DELETE FROM schema_migrations WHERE version=?", (version,))
    flight._READY.clear()
    return flight.path(store.settings.db_path)


def test_an_upgrade_from_before_the_flight_file_moves_the_history_into_it_before_the_drop(store, monkeypatch):
    """A company updating straight from a release before hub.flight.db: the boot's drop migration first makes the file
    from the old tables (the release comparison's last hour, every start), then takes them out of hub.sqlite."""
    target = old_server_database(store, monkeypatch)
    assert not target.exists()

    Store(Settings(db_path=store.settings.db_path, registry_dir=store.settings.registry_dir)).initialize(
        seed_market=False
    )

    assert hub_flight_tables(store.settings.db_path) == set()
    with flight.tables(store) as c:
        assert [r[0] for r in c.execute("SELECT created_at FROM flight_requests")] == [NOW - 600]
        assert [r[0] for r in c.execute("SELECT kind FROM flight_events ORDER BY id")] == ["start", "seeded"]
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600


def test_a_backup_snapshot_carries_the_servers_database_and_not_the_flight_file(store, tmp_path):
    flight.record_event(store, "note", {})
    for c in store.pool:
        c.close()
    store.pool.clear()
    out = tmp_path / "out"
    out.mkdir()
    backup.snapshot(store.settings.db_path, out / "hub.db")
    assert sorted(p.name for p in out.iterdir() if not p.name.endswith(("-wal", "-shm"))) == ["hub.db"]
