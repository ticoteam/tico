# pyright: strict
"""SQLite's planner statistics (sqlite_stat1), by which it picks an index for each read. A file without them guesses,
and on a large company a guess can step through a whole table that an index would have found: the hosted TIDY company
had none on Nov 19 (1.9 GB), and one read scanned 29k messages per row.

The scheduler calls `refresh` on its first pass after a start and hourly after that, for the tables that are stale:
never analysed, given an index with no statistics (a migration's), or grown or shrunk tenfold since (PRAGMA optimize).
Every table is analysed again (`every`) once FULL_EVERY has passed since the last full pass, on an hourly pass, never
the first after a start: on a large hosted deployment a full pass 44 s after a start, from a cold page cache, held the write lock 7.8 s and
8.2 s.
Each table is analysed in its own write transaction, so the write lock is held for one table's scan at a time; on a
fictional 1.8 GB company of TIDY's shape the longest hold (events, 364k rows, seven indexes) was 0.19 s and the whole
pass 0.6 s warm (1.4 s and 3.4 s from a cold page cache), and an hourly pass with nothing stale 9 ms. No
analysis_limit unless a table's full scan would pass HOLD_MAX: a limit of 1000 rows put the rows per key of events' actor index at 69,
where there are 1354.

A connection reads the statistics when it opens and keeps them, so after a refresh that analysed anything the store's
pooled connections are retired: each is closed when it is next given back, and new reads open new ones."""

import logging
import re
import sqlite3
import time
from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, cast

# Below this the file is read from memory whatever plan a read takes, and its statistics wait for it to grow: a test's
# database (a few MB) and a new company skip the pass.
MIN_BYTES = 16 * 1024 * 1024
# 0x10000: every table, not only those this connection read; 0x02: ANALYZE where it helps; 0x01: list those statements
# instead of running them, so each can run in a transaction of its own.
LIST = "PRAGMA optimize=0x10003"
_LISTED = re.compile(r'ANALYZE "main"\."((?:[^"]|"")+)"')
# A table's ANALYZE holds the write lock at most this long, well inside the store's WRITE_WAIT (10 s) that queued writers
# wait: past it the scan is interrupted and the table is analysed again from a sample of LIMITED rows per index.
HOLD_MAX = 3.0
LIMITED = 1000
STEPS = 10_000  # SQLite VM steps between deadline checks
# When the last full pass finished (registry_metadata), so a release does not start one.
FULL_KEY = "planner_stats.full_at"
FULL_EVERY = timedelta(days=7)
LOG = logging.getLogger(__name__)


class Store(Protocol):
    """What a refresh uses of backend/store.py's Store."""

    def read(self) -> AbstractContextManager[sqlite3.Connection]: ...
    def transaction(self) -> AbstractContextManager[sqlite3.Connection]: ...
    def retire_pool(self) -> None: ...


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def stale(c: sqlite3.Connection, every: bool = False) -> list[str]:
    """The tables to analyse, each holding at least one row (an empty table gets no statistics, so it would be named
    again every hour): all of them with `every`, else those with no statistics yet, those with an index that has none
    (ANALYZE gives every index of a table a row, an empty partial one "0 0"), and those PRAGMA optimize names (changed
    tenfold; SQLite before 3.46 names none, and the next full pass catches them)."""
    tables = [
        str(row[0])
        for row in c.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "AND sql NOT LIKE 'CREATE VIRTUAL %' ORDER BY name"
        )
    ]
    if not every:
        has = c.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_stat1'").fetchone()
        analysed: set[str] = (
            {str(row[0]) for row in c.execute("SELECT DISTINCT tbl FROM sqlite_stat1")} if has else set()
        )
        unread: set[str] = (
            {
                str(row[0])
                for row in c.execute(
                    "SELECT s.tbl_name FROM sqlite_schema s WHERE s.type='index' AND NOT EXISTS "
                    "(SELECT 1 FROM sqlite_stat1 t WHERE t.tbl=s.tbl_name AND t.idx=s.name)"
                )
            }
            if has
            else set()
        )
        listed = (str(row[0]) for row in c.execute(LIST))
        changed = {m.group(1).replace('""', '"') for s in listed if (m := _LISTED.fullmatch(s))}
        tables = [name for name in tables if name not in analysed or name in unread or name in changed]
    return [name for name in tables if c.execute(f"SELECT 1 FROM {_quote(name)} LIMIT 1").fetchone()]


def _analyse(store: Store, name: str, limit: int) -> bool:
    """ANALYZE one table in its own write transaction, rolled back HOLD_MAX after it began; False when it was."""
    try:
        with store.transaction() as c:
            # From BEGIN: time spent waiting for the writer is not the scan's, or a wait would leave it no time at all.
            deadline = time.monotonic() + HOLD_MAX
            # analysis_limit lasts on the connection, so it is closed after this write, not reused. An interrupted
            # ANALYZE also leaves the progress handler on, which closes it as well (backend/store.py _pooled).
            cast(Any, c).tainted = True
            c.set_progress_handler(lambda: time.monotonic() > deadline, STEPS)
            c.execute(f"PRAGMA analysis_limit={int(limit)}")
            c.execute(f"ANALYZE main.{_quote(name)}")
            c.set_progress_handler(None, 0)
    except sqlite3.OperationalError as exc:
        if "interrupt" not in str(exc):
            raise
        return False
    return True


def _full_due(c: sqlite3.Connection, now: datetime) -> bool:
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (FULL_KEY,)).fetchone()
    try:
        return found is None or now - datetime.fromisoformat(str(found[0])) >= FULL_EVERY
    except (ValueError, TypeError):  # not a time, or one without a zone: start over
        return True


def refresh(store: Store, every: bool = False, min_bytes: int = MIN_BYTES, *, start: bool = False) -> int:
    """Analyse the stale tables, one write transaction each; returns how many. Every table with `every`, or when
    FULL_EVERY has passed since the last full pass, unless this is the first pass after a `start`. A table whose full
    scan would hold the write lock past HOLD_MAX is analysed from a sample (LIMITED rows per index) instead, and skipped
    if even that takes too long."""
    now = datetime.now(timezone.utc)
    with store.read() as c:
        size = c.execute("PRAGMA page_count").fetchone()[0] * c.execute("PRAGMA page_size").fetchone()[0]
        if size < min_bytes:
            return 0
        every = every or (not start and _full_due(c, now))
        names = stale(c, every)
    done = 0
    try:
        for name in names:
            if _analyse(store, name, 0) or _analyse(store, name, LIMITED):
                done += 1
            else:
                LOG.warning("planner statistics: %s not analysed within %.0f s", name, HOLD_MAX)
    finally:
        if done:
            store.retire_pool()
    # Stamped even when a table was given up on: one never analysed stays stale and is tried hourly, one analysed before
    # keeps its statistics until the next full pass.
    if every:
        with store.transaction() as c:
            c.execute(
                "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (FULL_KEY, now.isoformat()),
            )
    return done
