"""The one migration authority for the hub database.

A database starts from the baseline, `baseline.sql` here: every table, index, view and trigger a new database had when
it was written, the rows that schema holds, and a schema_migrations row for each migration file it already contains.
A new file (no tables) loads it in one transaction; then `apply` runs each migration file the database has not
recorded, in version order. scripts/schema_baseline.py writes the baseline, and only when the compatibility floor moves.

A schema change that persists is a file in this directory: `YYYYMMDDHHMMSS_name.sql` (its statements, UTC) or `.py`
(a module whose `up(conn)` makes the change, without committing). Each one runs in its own transaction together with
its `schema_migrations` row, so a failure leaves neither behind and the next start tries it again. An applied file is
never edited: its checksum is recorded, and a start refuses a database whose recorded checksum no longer matches its
file. Create one with `python3 scripts/new_migration.py name` (add `--py` for `up(conn)`). Every pending file runs, even
if a newer version has already run. A migration must not depend on another unmerged migration's schema: each stands
alone, so parallel PRs may merge in either order. CI requires new files to use unique UTC timestamps.

The compatibility floor is v0.6.450: the oldest database this code opens is one that release made or upgraded,
which has every migration file that release shipped recorded. Those files are gone (`retired.txt` lists them):
such a database recorded them, a new one has their changes in the baseline, and neither runs them again. A database below
the floor (an older 0.6 release's, Tico 0.5 and older, or a file this Tico did not make) is refused before anything is
written to it.

A `.py` migration that rebuilds a table may set `FOREIGN_KEYS_OFF = True`. Foreign keys can only be switched off
outside a transaction, so the runner turns them off before BEGIN, runs `PRAGMA foreign_key_check` before COMMIT and
rolls back when the migration left a broken reference the database did not already have, then restores the setting.
A whole-database check reads every row (about 5 minutes on an 8.5 GB company, longer than a release may take to start),
so such a migration also names the tables it rewrites: `FOREIGN_KEY_TABLES = ("name", ...)` in the module, or an entry
in FOREIGN_KEY_TABLES here for a file already shipped (an applied file is never edited). The check then covers those
tables and every table whose foreign keys point at them.

`preflight` runs before anything writes to a database. It refuses a file below the floor, a recorded migration this
code does not know (a newer Tico wrote it) and one whose file has changed. `apply` refuses the same on every
connection, before its first write.
"""

import functools
import hashlib
import importlib.util
import logging
import re
import shutil
import sqlite3
import tempfile
import time
from collections import Counter
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from .. import hubdb as H

DIRECTORY = Path(__file__).parent
BASELINE = "baseline.sql"
CUTOVER_PREREQUISITES = {
    # `compute_jobs.docker` goes on the table the compute jobs migration makes, and `stuck_at` and `filled` come after it,
    # then `moves` and `leaving`, then `short_at`, `woke` and `added`, then `restartable`, `repo` and `ref`, whichever
    # runs first.
    "20261223201500_compute_jobs_docker": ("20261223132338_compute_jobs.sql",),
    "20261224010500_compute_jobs_stuck": (
        "20261223132338_compute_jobs.sql",
        "20261223201500_compute_jobs_docker.sql",
    ),
    "20261224013000_compute_jobs_moves": ("20261224010500_compute_jobs_stuck.sql",),
    "20261224080000_compute_jobs_room": ("20261224013000_compute_jobs_moves.sql",),
    "20261226184145_compute_jobs_v2": ("20261224080000_compute_jobs_room.sql",),
    # `compute_pools.guidance` goes on the table the Pools migration makes, whichever runs first.
    "20261223150000_pool_guidance": ("20261217071708_compute_pools.py",),
    # An endpoint's `booking_url` goes on the table the availability migration makes, whichever runs first.
    "20261215220142_availability_booking_url": ("20261215130501_availability.py",),
    "20261225124637_availability_guests_and_reminders": ("20261215130501_availability.py",),
    # `update_settings.every_hours` goes after `every_days`, whichever runs first.
    "20261204200054_update_every_hours": ("20261203213818_update_every_days.sql",),
    # `update_queue.batch_id` goes after `asked_at`, whichever runs first.
    "20261204205528_update_queue_batch_id": ("20261204013906_update_queue_asked_at.sql",),
    # `tasks.origin_thread_id` goes after `delegation_origin`, whichever runs first.
    "20261206082520_task_origin_thread": ("20261204235000_permissions_w3b_rules_and_delegation_origin.py",),
    # `stage_rules` Monitor columns exist before health_monitor seeds `builtin:health`.
    "20261204105251_health_monitor": ("20261204085648_monitors_and_engine_cutover.py",),
    # Plain Rules cutover runs after retire_while_here (reads stage_rule_marks), monitors cutover, and health_monitor.
    "20261204120000_plain_rules_and_drop_stage_rule_marks": (
        "20261203210802_retire_while_here.py",
        "20261204085648_monitors_and_engine_cutover.py",
        "20261204105251_health_monitor.py",
    ),
    # inbox_marks runs first, whichever order they are run in, so the `qmark:` marks it carries over from ask_snoozes go.
    "20261206143114_retire_qmarks_batch_opinions": ("20261205234103_inbox_marks.py",),
    # `inbox_marks.kept_version` goes on the table the inbox_marks migration makes, whichever runs first.
    "20261219113707_inbox_marks_kept": ("20261205234103_inbox_marks.py",),
    # `inbox_answers` clarity columns go on the table the inbox_kept_answers migration makes, whichever runs first.
    "20261220190600_inbox_answers_clarity": ("20261219033757_inbox_kept_answers.sql",),
    # The runs index holds `attempts.idle_s`, so that column is made first, whichever runs first.
    "20261222223000_usage_runs_index": ("20261126063935_attempts_idle_s.py",),
}
RETIRED_LIST = "retired.txt"
# The tables a shipped FOREIGN_KEYS_OFF migration rewrites, when its file does not say (see the module docstring).
FOREIGN_KEY_TABLES = {"20261218225657_improve_briefs": ("improve_items",)}
# Older releases recorded their pre-file history as `legacy_user_version_<N>` and `legacy_cloud_<N>` rows with this
# checksum. They name steps every database at the floor ran; nothing reads them.
LEGACY = "legacy"
TABLE = (
    "CREATE TABLE IF NOT EXISTS schema_migrations(version TEXT PRIMARY KEY, checksum TEXT NOT NULL, "
    "applied_at TEXT NOT NULL)"
)
NAME = re.compile(r"(\d{14})_[a-z0-9_]+\.(sql|py)")
# Tables a database may hold before Tico first writes to it: SQLite's own and Litestream's.
NOT_TICO = re.compile(r"sqlite_|_litestream_")
BELOW_FLOOR = (
    "This database was made by a Tico older than 0.6.450, or not by Tico. Nothing was changed. A database Tico 0.6.0 or "
    "later made updates in two steps: run Tico 0.6.450 on it once, then this release. Tico 0.5 and older does not carry "
    "tasks over: set up a new company on this release."
)


class MigrationError(RuntimeError):
    """This code cannot open the database. The server does not start on it."""


class Migration:
    """One file: its version is its name without the extension, its checksum is the SHA-256 of the file's bytes."""

    def __init__(self, path):
        self.path = path
        self.version = path.stem
        self.kind = NAME.fullmatch(path.name).group(2)
        self.checksum = hashlib.sha256(path.read_bytes()).hexdigest()


_READ = {}  # {path: ((mtime_ns, size), Migration)}: a test process opens thousands of databases


def _migration(path):
    """The Migration for a file, read and hashed again only when the file's mtime or size changed."""
    stat = path.stat()
    stamp = (stat.st_mtime_ns, stat.st_size)
    known = _READ.get(path)
    if known is None or known[0] != stamp:
        known = _READ[path] = (stamp, Migration(path))
    return known[1]


def files(directory=None):
    """The migration files in full string version order. Digit-led names use YYYYMMDDHHMMSS_ and .sql/.py.
    A name that does not match is an error, not skipped. Only digit-led names are listed, so this module does not
    read every tracked file (a bare "*" listing makes the dependency map treat any change as its input)."""
    found = []
    for path in Path(directory or DIRECTORY).glob("[0-9]*"):
        if not NAME.fullmatch(path.name):
            raise MigrationError(f"{path.name} is not a migration name: use YYYYMMDDHHMMSS_name.sql or .py")
        found.append(_migration(path))
    found.sort(key=lambda migration: migration.version)
    numbers = [migration.version.split("_", 1)[0] for migration in found]
    if len(set(numbers)) != len(numbers):
        raise MigrationError("Two migration files share a number: " + ", ".join(m.version for m in found))
    return found


def statements(sql):
    """The complete statements of a file. Comment lines go; a trigger body keeps its own semicolons."""
    buffer = ""
    for line in sql.splitlines(keepends=True):
        if line.lstrip().startswith("--"):
            continue
        buffer += line
        if sqlite3.complete_statement(buffer):
            yield buffer.strip()
            buffer = ""
    if buffer.strip():
        yield buffer.strip()


def _module(migration):
    spec = importlib.util.spec_from_file_location(f"migration_{migration.version}", migration.path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not callable(getattr(module, "up", None)):
        raise MigrationError(f"{migration.path.name} must define up(conn)")
    return module


@functools.cache
def _retired(path):
    if not path.is_file():
        return frozenset()
    lines = path.read_text(encoding="utf-8").splitlines()
    return frozenset(line.strip() for line in lines if line.strip() and not line.startswith("#"))


def retired(directory=None):
    """The versions of the files the floor retired: recorded on a database at the floor, never run again. The newest
    of them is the floor itself."""
    return _retired(Path(directory or DIRECTORY) / RETIRED_LIST)


def _verify(recorded, known, gone):
    """Refuse a recorded version this code does not know, and a file whose checksum changed after it was applied."""
    by_version = {migration.version: migration for migration in known}
    for version, checksum in recorded:
        if version in by_version:
            current = by_version[version].checksum
            if checksum != current:
                raise MigrationError(
                    f"Migration {version} was applied to this database with checksum {checksum[:12]}, but its file now "
                    f"has {current[:12]}. An applied migration is never edited: make the change in a new file."
                )
        elif version not in gone and not (checksum == LEGACY and version.startswith("legacy_")):
            raise MigrationError(
                f"This database has schema migration {version}, which this code does not know. It was written by a "
                "newer Tico: run that release, or restore a backup taken before it."
            )


def _tables(conn):
    return {
        row[0]
        for row in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'")
        if not NOT_TICO.match(row[0])
    }


def _at_floor(conn, tables, directory=None):
    """Refuse a database below the floor: it has tables, but not every migration the floor retired. The newest alone
    is not enough: a file missing an older one lacks what it made, and would fail later on a table it never got. A
    directory that retired no files has no floor."""
    gone = retired(directory)
    if not gone:
        return
    if "schema_migrations" not in tables or not gone <= {
        row[0] for row in conn.execute("SELECT version FROM schema_migrations")
    }:
        raise MigrationError(BELOW_FLOOR)


@contextmanager
def read_only(path):
    """A connection that reads the database as it is, with what its write-ahead log holds, and changes no byte of it,
    of its -wal or of its -shm. A read-write connection would merge the log into the
    file when it closes; a plain read-only one still writes the -shm index and makes a missing -wal and -shm.
    - No log (a clean stop): the file alone is the database, read as immutable (no locks, no -shm, no -wal).
    - A log and its index (a running server, or one that stopped without closing): the index is opened read-only, and
      SQLite reads the log itself where the index cannot be trusted.
    - A log without its index (copied without it): the file and its log are read from a copy, since SQLite reads a log
      only through an index it can write. The copy is as large as the database, so it goes in an owner-only directory
      beside the file, on the same disk, removed after: never /tmp, which a container keeps in memory."""
    wal, shm = Path(f"{path}-wal"), Path(f"{path}-shm")
    uri = path.resolve().as_uri()
    if not wal.is_file() or wal.stat().st_size == 0:
        with closing(sqlite3.connect(f"{uri}?mode=ro&immutable=1", uri=True)) as conn:
            yield conn
    elif shm.is_file():
        with closing(sqlite3.connect(f"{uri}?mode=ro&readonly_shm=1", uri=True)) as conn:
            yield conn
    else:
        with tempfile.TemporaryDirectory(dir=path.parent, prefix=f".{path.name}-preflight-") as scratch:
            copy = Path(scratch) / path.name
            shutil.copyfile(path, copy)
            shutil.copyfile(wal, f"{copy}-wal")
            with closing(sqlite3.connect(copy)) as conn:
                yield conn


def preflight(path, *, directory=None, on_read=None):
    """Refuse a database this code must not open, before anything writes to it. A missing or empty file is new."""
    path = Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        return None
    with read_only(path) as conn:
        tables = _tables(conn)
        if not tables:
            return None
        _at_floor(conn, tables, directory)
        recorded = conn.execute("SELECT version, checksum FROM schema_migrations").fetchall()
        _verify(recorded, files(directory), retired(directory))
        return on_read(conn) if on_read is not None else None


@functools.cache
def _baseline(path):
    """The baseline's statements, one by one: they run inside a transaction the loader holds, which executescript
    would commit first."""
    if not path.is_file():
        return None
    out, buffer = [], ""
    for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            out.append(buffer)
            buffer = ""
    if buffer.strip():
        raise MigrationError(f"{path.name} ends inside a statement")
    return tuple(out)


def _load_baseline(conn, directory=None):
    """A new file takes the baseline in one transaction: a failure leaves it empty. The write lock comes first and the
    file is looked at again under it, so of two starts that both found it empty (two processes, or a request beside the
    start) one loads the baseline and the other finds it loaded. Rows go in before the triggers, so none fires; foreign
    keys are checked at COMMIT."""
    script = _baseline(Path(directory or DIRECTORY) / BASELINE)
    if script is None:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not _tables(conn):
            conn.execute("PRAGMA defer_foreign_keys=ON")
            for statement in script:
                conn.execute(statement)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _checked_tables(conn, named):
    """`named` and every table whose foreign keys point at one of them; None (the whole database) when none is named."""
    if not named:
        return None
    named = {name.lower() for name in named}
    found = set(named)
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        parents = conn.execute("SELECT * FROM pragma_foreign_key_list(?)", (table,))
        if table.lower() in named or any(row[2].lower() in named for row in parents):
            found.add(table.lower())
    return sorted(found)


def _broken_references(conn, tables=None):
    """How many rows of each (table, parent) refer to a missing row, in `tables` (None: the whole database)."""
    if tables is None:
        return Counter((row[0], row[2]) for row in conn.execute("PRAGMA foreign_key_check"))
    found = Counter()
    for table in tables:
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? COLLATE NOCASE", (table,)
        ).fetchone():
            found.update((row[0], row[2]) for row in conn.execute(f'PRAGMA foreign_key_check("{table}")'))
    return found


def _archived_bot_ids(conn):
    return {bot for (bot,) in conn.execute("SELECT id FROM bots WHERE state='archived'")}


def _bot_archive_checkpoint(conn, migration):
    # The shipped Strategy Owner archive has a separate repair. Standalone migration fixtures may have no bots.
    if migration.version == "20261210064341_remove_strategy_brand_and_strategy_owner" or not H._has_table(conn, "bots"):
        return None
    return _archived_bot_ids(conn), conn.execute("SELECT COALESCE(MAX(rowid),0) FROM events").fetchone()[0]


def _check_bot_archives(conn, migration, checkpoint):
    if checkpoint is None:
        return
    before, last_event = checkpoint
    retired = _archived_bot_ids(conn) - before
    if not retired:
        return
    # The app records these after the archive's effects. A past archive of a restored bot is not evidence.
    archived = {
        bot
        for (bot,) in conn.execute(
            "SELECT target FROM events WHERE rowid>? AND action IN ('bot.archived','bot.branch_archived')",
            (last_event,),
        )
    }
    if missing := retired - archived:
        raise MigrationError(
            f"Migration {migration.version} archived {', '.join(sorted(missing))} without the app handover. "
            "Use backend.migrations.retire_builtin_bot."
        )


def _run(conn, migration, finished=None):
    """One migration in one transaction with its row, so a failure rolls back both. `conn` must be in autocommit."""
    module = _module(migration) if migration.kind == "py" else None
    # A cutover can need both the tables and the data made by an earlier migration on an install at the floor.
    for filename in CUTOVER_PREREQUISITES.get(migration.version, ()):
        path = migration.path.with_name(filename)
        if not conn.execute("SELECT 1 FROM schema_migrations WHERE version=?", (path.stem,)).fetchone():
            _run(conn, _migration(path), finished)
    started = time.monotonic() if finished is not None else 0
    keys_off = bool(module and getattr(module, "FOREIGN_KEYS_OFF", False))
    prior = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    if keys_off:
        # A no-op inside a transaction, so it goes off before BEGIN.
        conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Another start may have run it since this one read the records: under the write lock, look again.
            if conn.execute("SELECT 1 FROM schema_migrations WHERE version=?", (migration.version,)).fetchone():
                conn.execute("ROLLBACK")
                return
            named = getattr(module, "FOREIGN_KEY_TABLES", None) or FOREIGN_KEY_TABLES.get(migration.version)
            checked = _checked_tables(conn, named) if keys_off else None
            before = _broken_references(conn, checked) if keys_off else None
            archive_checkpoint = _bot_archive_checkpoint(conn, migration)
            if module:
                module.up(conn)
            else:
                for statement in statements(migration.path.read_text(encoding="utf-8")):
                    conn.execute(statement)
            _check_bot_archives(conn, migration, archive_checkpoint)
            if keys_off:
                # Only references this migration broke count: a file may already hold some from before.
                # Both lists: a rebuild that renames a parent aside repoints its children's REFERENCES at the old
                # name, so after the old table is dropped only the list from before still names those children.
                again = None if checked is None else sorted(set(checked) | set(_checked_tables(conn, named)))
                after = _broken_references(conn, again)
                broken = {key: n - before.get(key, 0) for key, n in after.items() if n > before.get(key, 0)}
                if broken:
                    raise MigrationError(
                        f"Migration {migration.version} left rows referring to missing rows "
                        f"(table, parent: rows): {broken}. Nothing was changed."
                    )
            conn.execute(
                "INSERT INTO schema_migrations(version,checksum,applied_at) VALUES(?,?,?)",
                (migration.version, migration.checksum, H.now()),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        if keys_off:
            conn.execute(f"PRAGMA foreign_keys={'ON' if prior else 'OFF'}")

    if finished is not None:
        finished(migration.version, time.monotonic() - started)


@contextmanager
def _report_progress(conn, path):
    """Update a container-local marker as SQLite executes instructions, including inside a single CREATE INDEX."""
    if path is None:
        yield
        return

    path = Path(path)
    temporary = path.with_suffix(".tmp")
    last = -2_000_000_000

    def advance():
        nonlocal last
        now = time.monotonic_ns()
        if now - last >= 2_000_000_000:
            last = now
            try:
                temporary.write_text(f"{now}\n")
                temporary.replace(path)
            except OSError:
                # A missing progress signal must not abort a migration.
                logging.getLogger(__name__).warning("Could not write migration progress", exc_info=True)
        return 0

    advance()
    conn.set_progress_handler(advance, 100_000)
    try:
        yield
    finally:
        conn.set_progress_handler(None, 0)
        for marker in (temporary, path):
            with suppress(OSError):
                marker.unlink()


def apply(conn, directory=None, *, progress_path=None, finished=None):
    """Load the baseline into a new file, or refuse one below the floor; then run each migration file the database has
    not recorded, in version order. `conn` must be in autocommit. If given, `finished(version, seconds)`
    receives the time of each migration that committed, including prerequisites."""
    tables = _tables(conn)
    if tables:
        _at_floor(conn, tables, directory)
    else:
        _load_baseline(conn, directory)
    conn.execute(TABLE)
    known = files(directory)
    recorded = conn.execute("SELECT version, checksum FROM schema_migrations").fetchall()
    _verify(recorded, known, retired(directory))
    applied = {version for version, _ in recorded}
    pending = [migration for migration in known if migration.version not in applied]
    if pending:
        with _report_progress(conn, progress_path):
            for migration in pending:
                _run(conn, migration, finished)


def retire_builtin_bot(conn, bot_id):
    """Retire a built-in bot by its stable ID inside a migration's transaction, using the app's archive operation."""
    row = H.bot(conn, bot_id)
    if not row or row["state"] == "archived":
        return

    from ..api_routing import register_modules
    from ..settings_admin import archive_bot

    # Database-only upgraders also run migrations. Archive needs the app's registered lifecycle hooks.
    register_modules()
    archive_bot(conn, H.TICO_ACTOR, bot_id)
