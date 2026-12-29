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

Each table's last pass is kept in registry_metadata (TABLES_KEY), written in the transaction that analysed it (or
right after the one given up on), so a restart keeps it: when it ran, whether it finished, and whether its full scan
passed HOLD_MAX, in which case the next one goes straight to the sample (the weekly full pass tries the full scan
again). The weekly pass leaves a table of LARGE_TABLE_ROWS or more alone unless it is stale (its `misjudged` mark, below,
stays too): its rows per key hardly move, and even a sample counts every index's rows under the write lock. A table
given up on, even from the sample, is not tried again for RECHECK (a day), whatever made it stale: on the hosted TIDY
company (8.7 GB, Dec 18) audit_log (1.2M rows) was scanned on every pass and each start (dozens a day while the server
was being killed for memory), a full scan and then a sample, holding the write lock 8.5 s and 5.5-8 s.
The scan checks its deadline every STEPS VM steps: at 10,000 steps the check came seconds late on a cold page cache,
where each step can wait on the disk. ANALYZE begins each index by counting its rows, from a sample too, and that count
is one step that reads the whole index: on the hosted TIDY company it held the write lock 18-28 s on events from a cold
page cache. So the deadline also interrupts the connection from a thread (`_interrupted_after`), which stops a scan
inside a step. The table is not read ahead of the write: that would push the pages requests use out of the cache of a
server short of memory.

A table analysed before that only lacks an index's statistics (a migration's new index) has that index analysed on its
own, after one read of it outside the write lock: ANALYZE of a whole table counts every index first, so on the hosted
TIDY company (12 GB, Dec 23) its eleven largest tables were given up on every day, and 23 of their indexes never got
statistics. Without them the planner took audit_log's new index on the actor (1,000 to 480,000 rows a person) over the
one on the object (27 rows), and one object's history took 1 to 30 s. Reading that index took 7 s from a cold page
cache, and counting it again 15 ms.

PRAGMA optimize judges a table's size from its first pages (the b-tree's leftmost path), so a table whose oldest rows
are wide is named every hour though its statistics are fresh: audit_log, whose first rows keep whole objects (2-6 KB)
and its newest a line, was analysed hourly on the hosted TIDY company, to 8.6 s of write lock and growing with the
table. A table taken only because optimize named it, whose row count (the same whole-table index's statistic before
and after) then moved less than MISJUDGED_RATIO, is marked `misjudged` in its pass, and optimize's naming it is ignored
until the next full pass rewrites the mark.

A connection reads the statistics when it opens and keeps them, so after a refresh that analysed anything the store's
pooled connections are retired: each is closed when it is next given back, and new reads open new ones."""

import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager, suppress
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, cast

# Below this the file is read from memory whatever plan a read takes, and its statistics wait for it to grow: a test's
# database (a few MB) and a new company skip the pass.
MIN_BYTES = 16 * 1024 * 1024
# 0x10000: every table, not only those this connection read; 0x02: ANALYZE where it helps; 0x01: list those statements
# instead of running them, so each can run in a transaction of its own.
LIST = "PRAGMA optimize=0x10003"
_LISTED = re.compile(r'ANALYZE "main"\."((?:[^"]|"")+)"')
_PARTIAL = re.compile(r"\sWHERE\s.*", re.IGNORECASE | re.DOTALL)  # a partial index's own condition
# A table's ANALYZE holds the write lock at most this long, as every save on the server waits for it: past it the scan is
# interrupted and the table is analysed again from a sample of LIMITED rows per index.
HOLD_MAX = 0.5
LIMITED = 1000
STEPS = 250  # SQLite VM steps between deadline checks
INTERRUPT_EVERY = 0.05  # seconds between interrupts past the deadline: one sent between two statements stops nothing
# Tables already known to exceed this row count skip the unbounded full scan and go straight to a bounded sample, so
# million-row tables (events, audit_log, attempt_events) never hold the single write lock for tens of seconds.
LARGE_TABLE_ROWS = 200_000
# When the last full pass finished (registry_metadata), so a release does not start one.
FULL_KEY = "planner_stats.full_at"
FULL_EVERY = timedelta(days=7)
# {table: {"at": when last analysed or given up on, "done": it was analysed, "sampled": analysed from a sample,
# "misjudged": optimize named it though its row count had not moved}}
TABLES_KEY = "planner_stats.tables"
MISJUDGED_RATIO = 2
RECHECK = timedelta(days=1)
LOG = logging.getLogger(__name__)


class Store(Protocol):
    """What a refresh uses of backend/store.py's Store."""

    def read(self) -> AbstractContextManager[sqlite3.Connection]: ...
    def transaction(self) -> AbstractContextManager[sqlite3.Connection]: ...
    def retire_pool(self) -> None: ...


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def passes(c: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Each table's last pass (TABLES_KEY), {} when none is kept or it cannot be read."""
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (TABLES_KEY,)).fetchone()
    try:
        kept = json.loads(found[0]) if found else {}
    except (TypeError, ValueError):
        return {}
    return {str(k): v for k, v in kept.items() if isinstance(v, dict)} if isinstance(kept, dict) else {}


def _recent(entry: dict[str, Any], now: datetime) -> bool:
    try:
        return now - datetime.fromisoformat(str(entry.get("at"))) < RECHECK
    except (ValueError, TypeError):  # not a time, or one without a zone: not recent
        return False


def _unread(c: sqlite3.Connection) -> dict[str, list[str]]:
    """The indexes with no statistics, by table (ANALYZE gives every index of a table a row, an empty partial one
    "0 0")."""
    found: dict[str, list[str]] = {}
    for table, name in c.execute(
        "SELECT s.tbl_name, s.name FROM sqlite_schema s WHERE s.type='index' AND NOT EXISTS "
        "(SELECT 1 FROM sqlite_stat1 t WHERE t.tbl=s.tbl_name AND t.idx=s.name) ORDER BY s.tbl_name, s.name"
    ):
        found.setdefault(str(table), []).append(str(name))
    return found


def misjudged(c: sqlite3.Connection) -> set[str]:
    """The tables PRAGMA optimize named that had not changed size when analysed, since the last full pass."""
    return {name for name, entry in passes(c).items() if entry.get("misjudged")}


def _rows(c: sqlite3.Connection, name: str, index: str | None = "") -> tuple[str | None, int] | None:
    """The table's row count in its statistics, and the statistic it came from: the table's own row (no index), a
    whole-table index's or a WITHOUT ROWID table's primary key's, never a partial index's (which counts only its rows).
    `index` reads that statistic only; "", the first such. None when there is none."""
    # ANALYZE names a WITHOUT ROWID table's primary key as the table, where index_list says sqlite_autoindex_<name>_1.
    # No index can take a table's name, so that is never a partial index.
    whole = {None, name, *(str(row[1]) for row in c.execute(f"PRAGMA index_list({_quote(name)})") if not row[4])}
    for idx, stat in c.execute("SELECT idx, stat FROM sqlite_stat1 WHERE tbl=? ORDER BY idx", (name,)):
        if idx not in whole or index != "" and idx != index:
            continue
        try:
            return idx, int(str(stat).split()[0])
        except (ValueError, IndexError):
            return None
    return None


def stale(c: sqlite3.Connection, every: bool = False, now: datetime | None = None) -> list[str]:
    """What to analyse, of tables holding at least one row (an empty table gets no statistics, so it would be named
    again every hour): every table with `every`, else the tables with no statistics yet and those PRAGMA optimize names
    (changed tenfold; SQLite before 3.46 names none, and the next full pass catches them) unless it misjudged them
    before, then each index of the other tables that has none, by its own name. A table or an index given up on within
    RECHECK waits whatever made it stale."""
    return _stale(c, every, now)[0]


def _stale(c: sqlite3.Connection, every: bool, now: datetime | None) -> tuple[list[str], set[str]]:
    """`stale`'s names, and the tables of them taken only because PRAGMA optimize names them."""
    tables = [
        str(row[0])
        for row in c.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "AND sql NOT LIKE 'CREATE VIRTUAL %' ORDER BY name"
        )
    ]
    tables = [name for name in tables if c.execute(f"SELECT 1 FROM {_quote(name)} LIMIT 1").fetchone()]
    listed: set[str] = set()
    lone: list[str] = []
    if not every:
        has = c.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_stat1'").fetchone()
        analysed: set[str] = (
            {str(row[0]) for row in c.execute("SELECT DISTINCT tbl FROM sqlite_stat1")} if has else set()
        )
        unread = _unread(c) if has else {}
        named = (str(row[0]) for row in c.execute(LIST))
        kept, now = passes(c), now or datetime.now(timezone.utc)
        changed = {m.group(1).replace('""', '"') for s in named if (m := _LISTED.fullmatch(s))}
        changed -= {name for name, entry in kept.items() if entry.get("misjudged")}
        changed -= unread.keys()  # named for that index alone, as far as it says: a changed table is named again after
        given_up = {name for name, entry in kept.items() if not entry.get("done") and _recent(entry, now)}
        listed = changed & analysed
        whole = [name for name in tables if name not in given_up and (name not in analysed or name in changed)]
        lone = [i for name in tables if name not in whole for i in unread.get(name, []) if i not in given_up]
        tables = whole
    return tables + lone, listed & set(tables)


def _mark(c: sqlite3.Connection, name: str, entry: dict[str, Any]) -> None:
    """Keep `name`'s last pass under TABLES_KEY, dropping tables and indexes no longer in the file."""
    here = {str(r[0]) for r in c.execute("SELECT name FROM sqlite_schema WHERE type IN ('table','index')")}
    kept = {k: v for k, v in {**passes(c), name: entry}.items() if k in here}
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (TABLES_KEY, json.dumps(kept)),
    )


@contextmanager
def _interrupted_after(c: sqlite3.Connection, seconds: float) -> Generator[None]:
    """Interrupt what `c` runs in this block once `seconds` have passed. The thread has ended when the block is left, so
    no later statement (the COMMIT) is interrupted."""
    left = threading.Event()

    def interrupt() -> None:
        wait = seconds
        while not left.wait(wait):
            c.interrupt()
            wait = INTERRUPT_EVERY

    thread = threading.Thread(target=interrupt, name="planner-stats-deadline", daemon=True)
    thread.start()
    try:
        yield
    finally:
        left.set()
        thread.join()


def _analyse(store: Store, name: str, limit: int, at: str = "", before: tuple[str | None, int] | None = None) -> bool:
    """ANALYZE one table (or one index) in its own write transaction, rolled back HOLD_MAX after it began; False when it
    was. With `at`, its pass is kept (`_mark`) in the same transaction. With `before` (the row count of a table taken
    only because optimize named it, and its statistic), the pass is marked misjudged when that count moved less than
    MISJUDGED_RATIO."""
    try:
        with store.transaction() as c:
            # From BEGIN: time spent waiting for the writer is not the scan's, or a wait would leave it no time at all.
            deadline = time.monotonic() + HOLD_MAX
            # analysis_limit lasts on the connection, so it is closed after this write, not reused. An interrupted
            # ANALYZE also leaves the progress handler on, which closes it as well (backend/store.py _pooled).
            cast(Any, c).tainted = True
            c.set_progress_handler(lambda: time.monotonic() > deadline, STEPS)
            c.execute(f"PRAGMA analysis_limit={int(limit)}")
            with _interrupted_after(c, HOLD_MAX):
                c.execute(f"ANALYZE main.{_quote(name)}")
            c.set_progress_handler(None, 0)
            if at:
                entry: dict[str, Any] = {"at": at, "done": True, "sampled": limit > 0}
                after = _rows(c, name, before[0]) if before else None
                if before and after and before[1] and after[1]:
                    if max(before[1], after[1]) < MISJUDGED_RATIO * min(before[1], after[1]):
                        entry["misjudged"] = True
                _mark(c, name, entry)
    except sqlite3.OperationalError as exc:
        if "interrupt" not in str(exc):
            raise
        return False
    return True


def _read_index(store: Store, table: str, index: str) -> None:
    """Read one index through, outside the write lock, so ANALYZE counts it from memory (`_analyse`). One that cannot
    be read this way is analysed all the same, within HOLD_MAX."""
    with suppress(sqlite3.OperationalError), store.read() as c:
        sql = str(c.execute("SELECT sql FROM sqlite_schema WHERE name=?", (index,)).fetchone()[0] or "")
        only = _PARTIAL.search(sql)
        c.execute(
            f"SELECT count(*) FROM {_quote(table)} INDEXED BY {_quote(index)}{only[0] if only else ''}"
        ).fetchone()


def _full_due(c: sqlite3.Connection, now: datetime) -> bool:
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (FULL_KEY,)).fetchone()
    try:
        return found is None or now - datetime.fromisoformat(str(found[0])) >= FULL_EVERY
    except (ValueError, TypeError):  # not a time, or one without a zone: start over
        return True


def refresh(store: Store, every: bool = False, min_bytes: int = MIN_BYTES, *, start: bool = False) -> int:
    """Analyse what is `stale`, one write transaction each; returns how many. Every table with `every`, or when
    FULL_EVERY has passed since the last full pass, unless this is the first pass after a `start`. A table whose full
    scan would hold the write lock past HOLD_MAX is analysed from a sample (LIMITED rows per index) instead, and skipped
    for RECHECK if even that takes too long (TABLES_KEY). A table taken only because PRAGMA optimize named it, whose row
    count then moved less than MISJUDGED_RATIO, is marked misjudged in its pass. A lone index is read first."""
    now = datetime.now(timezone.utc)
    with store.read() as c:
        size = c.execute("PRAGMA page_count").fetchone()[0] * c.execute("PRAGMA page_size").fetchone()[0]
        if size < min_bytes:
            return 0
        every = every or (not start and _full_due(c, now))
        names, listed = _stale(c, every, now)
        before = {name: _rows(c, name) for name in listed}
        has_stat1 = bool(c.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_stat1'").fetchone())
        table_of = {str(i): str(t) for i, t in c.execute("SELECT name, tbl_name FROM sqlite_schema WHERE type='index'")}
        due = _stale(c, False, now)[0] if every else names
        known_rows = (
            {name: (r[1] if (r := _rows(c, table_of.get(name, name))) else 0) for name in {*names, *due}}
            if has_stat1
            else {}
        )
        kept = passes(c)
        if every:
            names = [name for name in names if name in due or known_rows.get(name, 0) < LARGE_TABLE_ROWS]
            names += [name for name in due if name in table_of and table_of[name] not in names]
    done, at = 0, now.isoformat()
    try:
        for name in names:
            # Tables past LARGE_TABLE_ROWS go straight to a bounded sample so ANALYZE never stalls writers for tens of
            # seconds; smaller tables still try a full scan (and retry full on the weekly pass).
            too_large = known_rows.get(name, 0) >= LARGE_TABLE_ROWS
            full = not too_large and (every or not (kept.get(name) or {}).get("sampled"))
            was = before.get(name)
            if name in table_of:
                _read_index(store, table_of[name], name)
            if (full and _analyse(store, name, 0, at, was)) or _analyse(store, name, LIMITED, at, was):
                done += 1
                continue
            LOG.warning("planner statistics: %s not analysed within %.1f s", name, HOLD_MAX)
            with store.transaction() as c:
                _mark(c, name, {"at": at, "done": False, "sampled": True})
    finally:
        if done:
            store.retire_pool()
    # Stamped even when a table was given up on: it waits RECHECK, and one analysed before keeps its statistics until
    # the next full pass.
    if every:
        with store.transaction() as c:
            c.execute(
                "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (FULL_KEY, now.isoformat()),
            )
    return done
