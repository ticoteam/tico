"""Kept app databases (backend/tests/app_snapshots.py): two apps share one only when nothing initialize reads differs, and
a Store a test builds on a new file starts from the migrated schema and initializes itself."""

import sqlite3
from contextlib import closing

import pytest

from backend.auth import Identity
from backend.config import Settings
from backend.store import Store
from backend.tests.app_snapshots import fingerprint, holds, migrated_stores, migration_key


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
