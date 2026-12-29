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
patched attributes named exactly, the source scope, today's date); a patch in a package migrating never imports (boto3,
httpx) is not part of it. A test migrates its own file as before when it patched the migration code itself
(backend.migrations, backend.hubdb, the Store), moved the clock, patched a dictionary other than the environment, or
patched in a value no name finds (a lambda, a closure, an instance, a mock).

Every kept database is a file on its own (its WAL folded in, no -wal or -shm beside it), so a copy is a file copy. Each is
made in a file of its own and kept once, never written again; a copy is linked into place only where nothing is.
"""

import dataclasses
import enum
import functools
import hashlib
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import types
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
        if own is None or not (target is own[0] and name == own[1]):  # by identity: a patched Settings is unhashable
            owner = getattr(target, "__name__", type(target).__qualname__)
            parts.append(f"attr {owner}.{name}={describe(getattr(target, name, None))}")
    for target, name, _old in getattr(monkeypatch, "_setitem", []):
        if target is not os.environ:  # the environment is in already, whole
            parts.append(f"item {name}={describe(target.get(name))}")
    return hashlib.sha256("\n".join(parts).replace(base, "<tmp>").encode()).hexdigest()


def holds(path, text):
    """Whether any row of the database at `path` mentions `text` (a test's own directory)."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as c:  # no -wal or -shm made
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


def staging(folder, name):
    """A new empty file of this process's own in `folder`, where a copy is made before it is put in place."""
    handle, path = tempfile.mkstemp(dir=folder, prefix=f"{name}.", suffix=".staging")
    os.close(handle)
    return Path(path)


def publish(kept, key, staged):
    """Keep `staged` (a standalone file, or None) as `kept[key]` unless another store kept one first: each key is put
    in place once, and a kept file is never written again, so a copy of it never reads one half made."""
    with _PUBLISHING:
        if key not in kept:
            kept[key] = staged
            return
    if staged is not None:
        staged.unlink(missing_ok=True)


_PUBLISHING = threading.Lock()


def restore(kept, target):
    """Put a copy of a kept standalone database at `target` when nothing is there: no file and no -wal or -shm (a
    file deleted under an open connection, which SQLite would read as part of the copy). Whether it did. The copy is
    made beside it and linked into place, which fails rather than replace a file another connection made meanwhile."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or any(sidecar.exists() for sidecar in sidecars(target)):
        return False
    staged = staging(target.parent, target.name)
    try:
        shutil.copyfile(kept, staged)
        os.link(staged, target)
    except FileExistsError:
        return False
    finally:
        staged.unlink(missing_ok=True)
    return True


def restore_new(kept, target):
    """`restore` for a fixture whose database file is its own and new: anything already there is a mistake."""
    if not restore(kept, target):
        raise FileExistsError(f"{target} (or its -wal or -shm) is already there")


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
                    restore(kept[key], path)  # a file made meanwhile stays, and migrates as always
                elif key not in kept:
                    self._keep_as = key
            super().__init__(settings, *args, **kwargs)

        def initialize(self, *args, **kwargs):
            result = super().initialize(*args, **kwargs)
            key, self._keep_as = self._keep_as, None
            if key is not None and not args and not kwargs:
                # holds() reads the standalone copy, never the live file: an immutable read skips the live -wal.
                path = Path(self.settings.db_path)
                copy = snapshot(path, staging(folder, key[:16]))
                if holds(copy, str(path.parent)):
                    copy.unlink()
                    copy = None
                publish(kept, key, copy)
            return result

    SnapshotStore.__name__ = SnapshotStore.__qualname__ = store_class.__name__
    SnapshotStore.tico_snapshot_of = store_class
    return SnapshotStore


# What migrating a new file runs; a test that patches any of it migrates its own file.
MIGRATION_CODE = ("backend.hubdb", "backend.store", "backend.migrations")

# Packages migrating a new file never imports (test_app_snapshots checks it in a fresh process), so nothing patched in
# them can change what it writes: a patch there, a closure standing in for boto3.client say, is left out of the key.
NEVER_MIGRATING = ("boto3", "botocore", "httpx", "requests", "urllib3")


class Unnamed(Exception):
    """A value a key cannot name exactly: two of them may differ while their names agree."""


class Absent:
    """What an attribute monkeypatch.delattr removed is named as."""


def exact(value):
    """A name for `value` that two values share only when they are equal plain data or the same function or class, or
    Unnamed. A function or class is named by where it lives, and only when that name finds this very object: a lambda,
    a closure, a functools.wraps copy, an instance or a mock is Unnamed."""
    if isinstance(value, enum.Enum):
        return f"{exact(type(value))}.{value.name}"
    if isinstance(value, PLAIN):
        return f"{type(value).__name__}:{value!r}"
    if isinstance(value, Path):
        return f"Path({value})"
    if isinstance(value, type) and "tico_snapshot_of" in vars(value):
        return f"snapshot_store({exact(value.tico_snapshot_of)})"  # conftest's Store for create_app migrates as its own
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        fields = [(field.name, exact(getattr(value, field.name))) for field in dataclasses.fields(value)]
        return exact(type(value)) + repr(fields)
    if isinstance(value, (tuple, list, frozenset, set)):
        items = [exact(item) for item in value]
        return type(value).__name__ + repr(sorted(items) if isinstance(value, (set, frozenset)) else items)
    if isinstance(value, dict):
        return "dict" + repr(sorted((exact(k), exact(v)) for k, v in value.items()))
    if isinstance(value, functools.partial):
        return f"partial({exact(value.func)}, {exact(value.args)}, {exact(value.keywords)})"
    if isinstance(value, types.MethodType):
        return f"{exact(value.__self__)}.{value.__name__}"
    if isinstance(value, types.ModuleType):
        if sys.modules.get(value.__name__) is value:
            return f"module {value.__name__}"
        raise Unnamed(value)
    module, qualname = getattr(value, "__module__", None), getattr(value, "__qualname__", None)
    found = sys.modules.get(module) if isinstance(module, str) and isinstance(qualname, str) else None
    for part in qualname.split(".") if found is not None else []:
        found = getattr(found, part, None)
    if found is None or found is not value:
        raise Unnamed(value)
    return f"{module}.{qualname}"


def migration_key(monkeypatch, own):
    """What migrating an empty file reads that a test can vary, or None when it cannot be named exactly: the test
    patched the migration code, moved the clock (migrations write when they ran), patched a dictionary other than the
    environment, or patched in a value `exact` cannot name. `own` holds (id(target), name) of the patches that install
    the copy, by identity: a patched target need not be hashable."""
    from backend import sources

    clock = sys.modules.get("time_machine")
    if clock is not None and clock.escape_hatch.is_travelling():
        return None
    parts = ["migrated", datetime.now(timezone.utc).date().isoformat(), f"scope {sources.scope()}"]
    parts += sorted(f"env {k}={v}" for k, v in os.environ.items() if k.startswith(("TICO_", "HUB_")))
    try:
        for target, name, _old in getattr(monkeypatch, "_setattr", []):
            if (id(target), name) in own:
                continue
            module = target.__name__ if isinstance(target, types.ModuleType) else getattr(target, "__module__", "")
            if isinstance(module, str) and module.split(".")[0] in NEVER_MIGRATING:
                continue
            where = exact(target) if isinstance(target, (types.ModuleType, type)) else None
            if where is None or any(module == code or module.startswith(code + ".") for code in MIGRATION_CODE):
                return None
            parts.append(f"attr {where}.{name}={exact(getattr(target, name, Absent))}")
        for target, name, _old in getattr(monkeypatch, "_setitem", []):
            if target is not os.environ:
                return None
    except Unnamed:
        return None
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
    # A test's threads may start stores at once: one builds the copy, and the others wait for it.
    with _MIGRATED:
        if key not in kept:
            from backend import hubdb

            template = staging(folder, f"migrated-{key[9:25]}")
            hubdb.connect(template).close()
            standalone(template)
            publish(kept, key, None if holds(template, str(folder)) else template)
    if kept[key] is not None:
        restore(kept[key], path)


_MIGRATED = threading.RLock()


def migrated_stores(store_class, kept, folder, monkeypatch):
    """Patch `store_class` (backend.store.Store) for one test so a new file starts from the migrated copy, both where a
    file is first migrated: `migrate` (create_app, a first connection) and `initialize`."""
    from backend import sources

    migrate, initialize = store_class.migrate, store_class.initialize
    own = {(id(store_class), "migrate"), (id(store_class), "initialize")}

    @functools.wraps(migrate)
    def migrate_from_copy(self):
        with sources.writing_as("system:migration"):  # the scope Store.migrate migrates in
            from_migrated(self.settings, kept, folder, monkeypatch, own)
        return migrate(self)

    @functools.wraps(initialize)
    def initialize_from_copy(self, *args, **kwargs):
        from_migrated(self.settings, kept, folder, monkeypatch, own)
        return initialize(self, *args, **kwargs)

    monkeypatch.setattr(store_class, "migrate", migrate_from_copy)
    monkeypatch.setattr(store_class, "initialize", initialize_from_copy)
