"""Kept app databases (backend/tests/app_snapshots.py): two apps share one only when nothing initialize reads differs, and
a Store a test builds on a new file starts from the migrated schema and initializes itself."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from backend.auth import Identity
from backend.config import Settings
from backend.store import Store
from backend.tests import app_snapshots
from backend.tests.app_snapshots import (
    Unnamed,
    exact,
    fingerprint,
    holds,
    migrated_stores,
    migration_key,
    publish,
    restore,
    snapshot_store,
    staging,
    standalone,
)


def settings(tmp_path, owner="ana@acme.example", registry="owner: ana@acme.example\n"):
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "registry").mkdir(exist_ok=True)
    (tmp_path / "registry" / "hub-access.yaml").write_text(registry)
    return Settings(
        db_path=tmp_path / "hub.db",
        registry_dir=tmp_path / "registry",
        owner_email=owner,
        test_identities={"ana-test": Identity("human:ana", "owner", owner)},
    )


def test_the_same_app_in_another_test_directory_has_the_same_fingerprint_and_any_difference_another(tmp_path):
    patched = pytest.MonkeyPatch()
    same = fingerprint(settings(tmp_path / "a"), patched, None)
    assert fingerprint(settings(tmp_path / "b"), patched, None) == same
    assert fingerprint(settings(tmp_path / "c", owner="ben@acme.example"), patched, None) != same
    assert fingerprint(settings(tmp_path / "d", registry="owner: ben@acme.example\n"), patched, None) != same
    import backend.hubdb

    patched.setattr(backend.hubdb, "CAP_PER_HOUR", backend.hubdb.CAP_PER_HOUR)
    try:
        assert fingerprint(settings(tmp_path / "e"), patched, None) != same
        assert fingerprint(settings(tmp_path / "e"), patched, (backend.hubdb, "CAP_PER_HOUR")) == same
    finally:
        patched.undo()


def test_a_database_that_holds_its_own_directory_is_found(tmp_path):
    path = tmp_path / "hub.db"
    with closing(sqlite3.connect(path)) as c:
        c.execute("CREATE TABLE files(path TEXT)")
        c.execute("INSERT INTO files VALUES('elsewhere')")
        c.commit()
    assert not holds(path, str(tmp_path))
    with closing(sqlite3.connect(path)) as c:
        c.execute("INSERT INTO files VALUES(?)", (str(tmp_path / "catalog"),))
        c.commit()
    assert holds(path, str(tmp_path))


def schema(path):
    with closing(sqlite3.connect(path)) as c:
        objects = set(c.execute("SELECT type, name, sql FROM sqlite_master"))
        return objects, {row[0] for row in c.execute("SELECT version FROM schema_migrations")}


def started(path):
    with closing(sqlite3.connect(path)) as c:
        return c.execute("SELECT value FROM registry_metadata WHERE key='release-history'").fetchone()


@pytest.mark.fresh_database  # the conftest's own copy is off: this test installs its own
def test_a_new_store_starts_from_one_migrated_copy_and_its_own_start_runs_once(tmp_path):
    from backend import hubdb

    kept, folder, patched = {}, tmp_path / "kept", pytest.MonkeyPatch()
    folder.mkdir()
    stores = []
    try:
        stores.append(Store(settings(tmp_path / "in-place")))
        stores[-1].initialize()  # migrated and started where it lies, as before
        migrated_stores(Store, kept, folder, patched)
        for name in ("a", "b"):
            stores.append(Store(settings(tmp_path / name)))
            stores[-1].initialize()
        assert [key for key in kept if key.startswith("migrated:")] == list(kept) and len(kept) == 1
        template = next(iter(kept.values()))
        hubdb.connect(tmp_path / "migrated.db").close()
        assert schema(template) == schema(tmp_path / "migrated.db")
        assert schema(tmp_path / "b" / "hub.db") == schema(tmp_path / "in-place" / "hub.db")
        # The copy holds nothing a start writes: each store's initialize wrote its own, once.
        assert started(template) is None
        assert started(tmp_path / "a" / "hub.db") and started(tmp_path / "b" / "hub.db")
        # A file that exists is never replaced: a second start on it keeps its first start's record.
        before = started(tmp_path / "b" / "hub.db")
        stores.append(Store(settings(tmp_path / "b")))
        stores[-1].initialize()
        assert started(tmp_path / "b" / "hub.db") == before
    finally:
        patched.undo()
        for store in stores:
            store.close()


def test_a_test_that_patches_the_migration_code_or_its_inputs_gets_no_shared_copy():
    import backend.migrations
    from backend import pipeline_settings

    patched = pytest.MonkeyPatch()  # this test's own patches only, not the conftest's
    try:
        plain = migration_key(patched, set())
        patched.setenv("TICO_CREDENTIAL_KMS_KEY", "a-key")  # read by migrations
        changed = migration_key(patched, set())
        assert None not in (plain, changed) and changed != plain
        patched.setattr(pipeline_settings, "ensure_presets", pipeline_settings.ensure_presets)
        assert migration_key(patched, set()) not in (None, changed)
        patched.setattr(backend.migrations, "DIRECTORY", backend.migrations.DIRECTORY)
        assert migration_key(patched, set()) is None
    finally:
        patched.undo()


@pytest.mark.fresh_database  # the conftest's own copy is off: this test installs its own
def test_a_patched_settings_object_is_compared_by_identity_never_hashed(tmp_path):
    kept, folder, patched = {}, tmp_path / "kept", pytest.MonkeyPatch()
    folder.mkdir()
    mine = settings(tmp_path / "a")
    with pytest.raises(TypeError):
        hash(mine)  # a dataclass that compares by value
    store = Store(mine)
    try:
        migrated_stores(Store, kept, folder, patched)
        patched.setattr(mine, "owner_email", "ben@acme.example")
        store.migrate()  # an instance's attribute has no name a key could hold: it migrates its own file
        assert kept == {} and (tmp_path / "a" / "hub.db").exists()
    finally:
        patched.undo()
        store.close()


def test_a_value_no_name_finds_or_a_moved_clock_gets_no_shared_copy():
    import functools

    import time_machine
    from datetime import datetime, timezone

    from backend import pipeline_settings

    def presets(answer):
        def ensure_presets(*args, **kwargs):  # the same qualified name for every answer
            return answer

        return ensure_presets

    assert exact(pipeline_settings.ensure_presets) == "backend.pipeline_settings.ensure_presets"
    for unnamed in (presets(1), lambda: 0, functools.wraps(pipeline_settings.ensure_presets)(presets(2)), object()):
        with pytest.raises(Unnamed):
            exact(unnamed)
    patched = pytest.MonkeyPatch()
    try:
        plain = migration_key(patched, set())
        patched.setattr(pipeline_settings, "ensure_presets", presets(1))
        assert plain is not None and migration_key(patched, set()) is None
    finally:
        patched.undo()
    with time_machine.travel(datetime(2026, 12, 6, 8, tzinfo=timezone.utc), tick=False):
        assert migration_key(patched, set()) is None  # migrations write when they ran


def test_a_patch_in_a_package_migrating_never_imports_keeps_the_shared_copy():
    import boto3

    from backend import pipeline_settings

    patched = pytest.MonkeyPatch()
    try:
        plain = migration_key(patched, set())
        patched.setattr(boto3, "client", lambda service, **options: None)  # Unnamed, and never read by migrating
        assert migration_key(patched, set()) == plain is not None
        patched.setattr(pipeline_settings, "ensure_presets", lambda *args, **kwargs: None)  # read by migrations
        assert migration_key(patched, set()) is None
    finally:
        patched.undo()


def test_migrating_a_new_file_imports_none_of_the_packages_left_out_of_its_key(tmp_path):
    import subprocess
    import sys

    script = (
        "import sys\n"
        "from backend import hubdb, store\n"
        f"hubdb.connect({str(tmp_path / 'hub.db')!r}).close()\n"
        f"print(sorted(m for m in sys.modules if m.split('.')[0] in {app_snapshots.NEVER_MIGRATING!r}))\n"
    )
    root = Path(__file__).resolve().parents[2]
    done = subprocess.run([sys.executable, "-c", script], cwd=root, capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def database(path, value):
    with closing(sqlite3.connect(path)) as c:
        c.execute("CREATE TABLE t(x)")
        c.execute("INSERT INTO t VALUES(?)", (value,))
        c.commit()
    return standalone(path)


def value(path):
    with closing(sqlite3.connect(path)) as c:
        return c.execute("SELECT x FROM t").fetchone()[0]


def test_a_copy_goes_only_where_nothing_is_and_never_replaces_a_file_made_meanwhile(tmp_path, monkeypatch):
    kept = database(tmp_path / "kept.db", "kept")
    assert restore(kept, tmp_path / "new" / "hub.db") and value(tmp_path / "new" / "hub.db") == "kept"
    theirs = database(tmp_path / "theirs.db", "theirs")
    assert not restore(kept, theirs) and value(theirs) == "theirs"
    (tmp_path / "left" / "hub.db-wal").parent.mkdir()
    (tmp_path / "left" / "hub.db-wal").write_bytes(b"")  # a file deleted under an open connection
    assert not restore(kept, tmp_path / "left" / "hub.db") and not (tmp_path / "left" / "hub.db").exists()
    copy = app_snapshots.shutil.copyfile
    raced = tmp_path / "raced" / "hub.db"

    def copy_then_another_makes_it(source, target):
        copy(source, target)
        database(raced, "another")

    monkeypatch.setattr(app_snapshots.shutil, "copyfile", copy_then_another_makes_it)
    assert not restore(kept, raced) and value(raced) == "another"
    assert list(tmp_path.rglob("*.staging")) == []


def test_each_key_is_kept_once_and_a_later_copy_is_discarded(tmp_path):
    kept = {}
    first, second = staging(tmp_path, "k"), staging(tmp_path, "k")
    assert first != second
    publish(kept, "k", first)
    publish(kept, "k", second)
    publish(kept, "k", None)
    assert kept == {"k": first} and first.exists() and not second.exists()


def test_a_start_whose_rows_name_its_directory_only_in_the_wal_is_not_kept(tmp_path):
    """holds() reads the standalone copy: an immutable read of the live file would skip rows still in its -wal."""

    class Started:
        def __init__(self, settings):
            self.settings = settings

        def initialize(self):
            self.conn = sqlite3.connect(self.settings.db_path)  # left open, so nothing leaves the -wal
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA wal_autocheckpoint=0")
            self.conn.execute("CREATE TABLE files(path TEXT)")
            self.conn.execute("INSERT INTO files VALUES(?)", (str(self.settings.db_path.parent),))
            self.conn.commit()

    kept, folder = {}, tmp_path / "kept"
    folder.mkdir()
    store = snapshot_store(Started, kept, folder, pytest.MonkeyPatch(), None)(settings(tmp_path / "a"))
    try:
        store.initialize()
        assert Path(str(store.settings.db_path) + "-wal").stat().st_size > 0
        assert list(kept.values()) == [None] and list(folder.iterdir()) == []
    finally:
        store.conn.close()
