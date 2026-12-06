"""An app a test builds on a new database starts from a copy of the same app's database made earlier in this worker.

A new hub database takes about 7,700 schema statements to migrate and initialize (1.2 s of CPU, 2-3 s on a CI vCPU), and
the helper fixtures (tasks_board, onboarding, github_app and others) built one per test: that was most of a 3.4 s median
test. conftest.py apps_start_from_snapshot puts `snapshot_store` in place of backend.app's Store for each test.

When create_app opens a file that does not exist yet, the app's fingerprint is looked up:
- seen before in this worker: the file starts as a copy of that app's database right after its first initialize, and
  startup runs initialize on it again, as the `api` fixture's copies do;
- not seen: the app migrates the empty file as always, and after initialize its database is kept for the next one.

The fingerprint is everything initialize reads that a test can vary: the Settings with the test's directory written as
`<tmp>`, the contents of files the test wrote there (registry, catalog, token), TICO_ environment variables, each
attribute or item the test monkeypatched (value, or a function's name), and today's date (time_machine moves it). A
database whose rows hold the test's directory is never kept, and a demo build (its ids come from a counter) neither
keeps nor takes one. A file that exists (an old schema, a copied hub) is never touched; a Store a test builds itself
gets only the migrated schema (below). @pytest.mark.fresh_database turns both off for a test.

A Store a test builds itself on a new file (`Store(settings).initialize()`, or its first connection) starts from a
copy of this worker's migrated empty database: the baseline and every migration file, nothing a start writes. Its own
initialize then runs once, as it did on the file it migrated, so the rows, the files and the in-memory state a start
makes are the test's own. The copy is keyed by what migrating reads that a test can vary (TICO_ and HUB_ variables,
monkeypatched attributes and items, the source scope, today's date); a test that patches the migration code itself
(backend.migrations, backend.hubdb, the Store) migrates its own file as before.

Every kept database is a file on its own (its WAL folded in, no -wal or -shm beside it), so a copy is a file copy.
"""

import dataclasses
import functools
import hashlib
import os
import re
import shutil
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

PLAIN = (str, int, float, bool, type(None), bytes)


def describe(value):
    """A stable description of a patched or configured value: equal for equal plain values and for the same function."""
    if isinstance(value, PLAIN):
        return repr(value)
    if isinstance(value, Path):
        return f"Path({value})"
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        fields = [(field.name, describe(getattr(value, field.name))) for field in dataclasses.fields(value)]
        return type(value).__qualname__ + repr(fields)
    if isinstance(value, (tuple, list, frozenset, set)):
        items = [describe(item) for item in value]
        return type(value).__name__ + repr(sorted(items) if isinstance(value, (set, frozenset)) else items)
    if isinstance(value, dict):
        return "dict" + repr(sorted((describe(k), describe(v)) for k, v in value.items()))
    name = getattr(value, "__qualname__", None) or type(value).__qualname__
    return f"{getattr(value, '__module__', type(value).__module__)}.{name}"


def file_digest(path):
    """A digest of a file, or of every file under a directory, by relative name and content."""
    digest = hashlib.sha256()
    files = sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else [path]
    for file in files:
        digest.update(str(file.relative_to(path) if path.is_dir() else file.name).encode() + b"\0")
        digest.update(file.read_bytes() + b"\0")
    return digest.hexdigest()


def fingerprint(settings, monkeypatch, own):
    """What makes two new apps' databases equal right after initialize (see the module docstring)."""
    base = str(Path(settings.db_path).parent)
    parts = [datetime.now(timezone.utc).date().isoformat()]
    for field in dataclasses.fields(settings):
        value = getattr(settings, field.name)
        if isinstance(value, Path) and str(value).startswith(base) and value.exists() and field.name != "db_path":
            parts.append(f"{field.name}=file:{file_digest(value)}")
        parts.append(f"{field.name}={describe(value).replace(base, '<tmp>')}")
    parts += sorted(f"env {k}={v}" for k, v in os.environ.items() if k.startswith("TICO_"))
    for target, name, _old in getattr(monkeypatch, "_setattr", []):
        if (target, name) != own:
            owner = getattr(target, "__name__", type(target).__qualname__)
            parts.append(f"attr {owner}.{name}={describe(getattr(target, name, None))}")
    for target, name, _old in getattr(monkeypatch, "_setitem", []):
        if target is not os.environ:  # the environment is in already, whole
            parts.append(f"item {name}={describe(target.get(name))}")
    return hashlib.sha256("\n".join(parts).replace(base, "<tmp>").encode()).hexdigest()


def holds(path, text):
    """Whether any row of the database at `path` mentions `text` (a test's own directory)."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as c:
        for (table,) in c.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            if re.search("_fts|^sqlite_", table):
                continue
            quoted = '"' + table.replace('"', '""') + '"'
            if any(text in repr(row) for row in c.execute(f"SELECT * FROM {quoted}")):
                return True
    return False


def deterministic(settings):
    """A demo build makes its ids from a counter (backend/modules/demo/demo_seed.py swaps uuid4 and hubdb.new_id while it seeds): a
    copy of an earlier build's rows would hold the ids it is about to make again."""
    return getattr(settings, "demo", False) or getattr(uuid.uuid4, "__module__", "uuid") != "uuid"


SIDECARS = ("-wal", "-shm")


def sidecars(path):
    return [Path(str(path) + suffix) for suffix in SIDECARS]


def standalone(path):
    """Fold the file's WAL into it and remove the -wal and -shm, so the file alone is the whole database. Nothing else
    may have it open. A plain connection's last close checkpoints and deletes them (hubdb.connect's do not:
    leave_wal_for_litestream)."""
    with closing(sqlite3.connect(path)) as c:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    left = [str(sidecar) for sidecar in sidecars(path) if sidecar.exists()]
    if left:
        raise RuntimeError(f"{left} still there after the last close: something else has {path} open")
    return path


def snapshot(source, target):
    """`target` as a standalone copy of the database at `source`, which may be open and in WAL mode (an app's)."""
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as a, closing(sqlite3.connect(target)) as b:
        a.backup(b)
    return standalone(target)


def restore(kept, target):
    """`target`, a new file, as a copy of a kept standalone database. A -wal or -shm left at `target` (a file deleted
    under an open connection) would be read as part of the copy, so then SQLite copies it page by page instead."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if any(sidecar.exists() for sidecar in sidecars(target)):
        with closing(sqlite3.connect(kept.as_uri() + "?mode=ro", uri=True)) as a, closing(sqlite3.connect(target)) as b:
            a.backup(b)
        return
    # Copied beside it and renamed into place: a connection opening the file meanwhile finds it missing or whole.
    copying = target.with_name(target.name + ".copying")
    shutil.copyfile(kept, copying)
    os.replace(copying, target)


def snapshot_store(store_class, kept, folder, monkeypatch, own):
    """backend.app's Store for one test. `kept` ({fingerprint: snapshot path, or None when it may not be kept}) and
    `folder` live for the worker; `own` is the (module, "Store") patch itself, left out of the fingerprint."""

    class SnapshotStore(store_class):
        def __init__(self, settings, *args, **kwargs):
            path = Path(settings.db_path)
            self._keep_as = None
            if not path.exists() and not deterministic(settings):
                key = fingerprint(settings, monkeypatch, own)
                if kept.get(key):
                    restore(kept[key], path)
                elif key not in kept:
                    self._keep_as = key
            super().__init__(settings, *args, **kwargs)

        def initialize(self, *args, **kwargs):
            result = super().initialize(*args, **kwargs)
            key, self._keep_as = self._keep_as, None
            if key is not None and not args and not kwargs:
                path = Path(self.settings.db_path)
                if holds(path, str(path.parent)):
                    kept[key] = None
                else:
                    kept[key] = snapshot(path, folder / f"{key[:16]}.db")
            return result

    SnapshotStore.__name__ = SnapshotStore.__qualname__ = store_class.__name__
    return SnapshotStore


# What migrating a new file runs; a test that patches any of it migrates its own file.
MIGRATION_CODE = ("backend.hubdb", "backend.store", "backend.migrations")


def migration_key(monkeypatch, own):
    """What migrating an empty file reads that a test can vary, or None when the test patched the migration code."""
    from backend import sources

    parts = ["migrated", datetime.now(timezone.utc).date().isoformat(), f"scope {sources.scope()}"]
    parts += sorted(f"env {k}={v}" for k, v in os.environ.items() if k.startswith(("TICO_", "HUB_")))
    for target, name, _old in getattr(monkeypatch, "_setattr", []):
        if (target, name) in own:
            continue
        owner = getattr(target, "__name__", type(target).__qualname__)
        module = str(getattr(target, "__module__", None) if isinstance(target, type) else owner)
        if any(module == code or module.startswith(code + ".") for code in MIGRATION_CODE):
            return None
        parts.append(f"attr {owner}.{name}={describe(getattr(target, name, None))}")
    for target, name, _old in getattr(monkeypatch, "_setitem", []):
        if target is not os.environ:
            parts.append(f"item {name}={describe(target.get(name))}")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def from_migrated(settings, kept, folder, monkeypatch, own):
    """Put a copy of this worker's migrated empty database at the settings' new database file (see the module
    docstring). Only a file that does not exist yet: never one that exists, even empty (a connection may have it open),
    a database in memory, a link, or a demo build."""
    path = getattr(settings, "db_path", None)
    if path is None or str(path) == ":memory:" or deterministic(settings):
        return
    path = Path(path)
    if path.is_symlink() or path.exists():
        return
    key = migration_key(monkeypatch, own)
    if key is None:
        return
    key = "migrated:" + key
    # A test's threads may start stores at once: one builds the copy, and one puts a file in place while no other looks.
    with _MIGRATED:
        if key not in kept:
            from backend import hubdb

            template = folder / f"migrated-{key[9:25]}.db"
            hubdb.connect(template).close()
            standalone(template)
            kept[key] = None if holds(template, str(folder)) else template
        if kept[key] is not None and not path.exists():
            restore(kept[key], path)


_MIGRATED = threading.RLock()


def migrated_stores(store_class, kept, folder, monkeypatch):
    """Patch `store_class` (backend.store.Store) for one test so a new file starts from the migrated copy, both where a
    file is first migrated: `migrate` (create_app, a first connection) and `initialize`. With `monkeypatch` None (a
    process a test starts, `process_migrated_stores`) the patch stays for the process and the key reads no patches."""
    from backend import sources

    migrate, initialize = store_class.migrate, store_class.initialize
    own = {(store_class, "migrate"), (store_class, "initialize")}

    @functools.wraps(migrate)
    def migrate_from_copy(self):
        with sources.writing_as("system:migration"):  # the scope Store.migrate migrates in
            from_migrated(self.settings, kept, folder, monkeypatch, own)
        return migrate(self)

    @functools.wraps(initialize)
    def initialize_from_copy(self, *args, **kwargs):
        from_migrated(self.settings, kept, folder, monkeypatch, own)
        return initialize(self, *args, **kwargs)

    patch = monkeypatch.setattr if monkeypatch is not None else setattr
    patch(store_class, "migrate", migrate_from_copy)
    patch(store_class, "initialize", initialize_from_copy)


def process_migrated_stores(folder):
    """For a process a test starts that builds many stores of its own (the screening eval): every new Store file starts
    from one migrated copy kept in `folder`, as in the test worker. Nothing it reads is patched by a test."""
    from backend.store import Store

    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    migrated_stores(Store, {}, folder, None)
