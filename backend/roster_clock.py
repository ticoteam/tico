"""Share the roster's whole-table reads, every bot, every bot's settings and every person's name, between requests
until one of them changes.

Most requests read all of `bots` and `bot_config` (with `bot_settings`) once in their snapshot (backend/read_cache.py), and those rows change
a few times an hour at most: on a busy server the two reads were a tenth of all SQL time. SQLite triggers count every
change from every connection, as provenance_clock does, so the rows read at one count are the rows at that count.
These are neutral stored rows, never a permission result.
"""

import sqlite3
from threading import Lock
from types import MappingProxyType

from . import bot_settings as BS

_LOCK = Lock()


def _publish(store, key, clock, value):
    with _LOCK:
        current = store.get(key)
        if current is None or current[0] < clock:
            store[key] = (clock, value)


TABLES = ("bots", "bot_config", "bot_settings", "humans")
# Every bot's settings and declaration. `bots` itself is read once per snapshot instead (read_cache.rows): a finished
# turn writes its `last_turn_at`, so a shared copy would be out of date after every turn.
STATEMENTS = frozenset({BS.ROW_SQL})
# Every column of `bots` but `last_turn_at` moves the clock, for the values `shared` builds from a bot's id or slug
# (views.entries). The turn's write moved it too, which threw the shared settings and entries away on every finished
# turn on a busy server (migration 20261118211741).
BOTS_CLOCKED = ("id", "slug", "display_name", "effort", "state", "created_at")
# Of a person only what `shared` values read (names._human_names): working hours, availability and sign-in columns
# change without moving the clock.
HUMANS_CLOCKED = ("id", "name")
CLOCKED = {"bots": BOTS_CLOCKED, "humans": HUMANS_CLOCKED}


def ensure(c):
    c.execute("CREATE TABLE IF NOT EXISTS roster_clock(id INTEGER PRIMARY KEY CHECK(id=1), value INTEGER NOT NULL)")
    c.execute("INSERT OR IGNORE INTO roster_clock VALUES(1,0)")
    for table in TABLES:
        for operation in ("INSERT", "UPDATE", "DELETE"):
            clocked = CLOCKED.get(table, ()) if operation == "UPDATE" else ()
            columns = f" OF {', '.join(clocked)}" if clocked else ""
            # The directory sync and a saved access list write every person's name back unchanged, which would throw
            # the shared settings and entries away each time: only a name that differs counts.
            when = (
                "WHEN " + " OR ".join(f"OLD.{column} IS NOT NEW.{column}" for column in clocked) + " "
                if table == "humans" and clocked
                else ""
            )
            c.execute(
                f"CREATE TRIGGER IF NOT EXISTS roster_clock_{table}_{operation.lower()} AFTER {operation}{columns} "
                f"ON {table} {when}BEGIN UPDATE roster_clock SET value=value+1 WHERE id=1; END"
            )


def _clock(c):
    # One snapshot sees one count, and its own writes discard read_cache: the count is read once per snapshot.
    from . import read_cache

    values = read_cache.cache(c)
    if values is None:
        return c.execute("SELECT value FROM roster_clock WHERE id=1").fetchone()[0]
    from . import row_clock

    return row_clock.counters(c, values)["roster"]


def rows(c, statement):
    """`statement`'s rows, one of STATEMENTS. A miss reads the clock and the rows in one snapshot (the caller's read
    transaction, or one opened here), so the rows stored under a count are exactly the rows at that count."""
    shared = getattr(c, "roster_rows", None)
    # A connection that has written may hold uncommitted roster changes, which can roll back to a count a later write
    # reuses: it reads its own rows and shares none (provenance_clock.cached).
    if shared is None or c.total_changes != getattr(c, "provenance_changes", None):
        return tuple(c.execute(statement))
    try:
        clock = _clock(c)
    except (sqlite3.OperationalError, TypeError):
        # Not made yet (a file opened before Store.initialize): read without sharing. Asking sqlite_master instead costs
        # a statement on every fresh connection.
        return tuple(c.execute(statement))
    hit = shared.get(statement)
    if hit is not None and hit[0] == clock:
        return hit[1]
    if c.in_transaction:
        found = tuple(c.execute(statement))
    else:
        c.execute("BEGIN")
        try:
            clock = _clock(c)
            found = tuple(c.execute(statement))
        except BaseException:
            c.rollback()
            raise
        c.commit()
    if not getattr(c, "write_transaction", False):
        _publish(shared, statement, clock, found)
    return found


def shared(c, key, build):
    """`build()`'s value for `key`, shared between snapshots while the roster tables (TABLES) are unchanged. `build`
    may read only those tables (of CLOCKED's, only the columns it lists), and what `key` names; the value is then the
    same as building it in this snapshot. Mirrors rows(): the clock is read in the snapshot the build runs in, and a
    connection with writes of its own shares nothing. Callers must not change the value, which every later snapshot
    gets as it is."""
    store = getattr(c, "roster_rows", None)
    if store is None or c.total_changes != getattr(c, "provenance_changes", None):
        return build()
    from . import read_cache

    writing = getattr(c, "write_transaction", False)
    values = None if writing else read_cache.cache(c)
    snap_key = ("roster_clock_val", key)
    if values is not None and snap_key in values:
        return values[snap_key]
    try:
        clock = _clock(c)
    except (sqlite3.OperationalError, TypeError):
        return build()
    hit = store.get(key)
    if hit is not None and hit[0] == clock:
        if values is not None:
            values[snap_key] = hit[1]
        return hit[1]
    if c.in_transaction:
        found = build()
    else:
        c.execute("BEGIN")
        try:
            clock = _clock(c)
            found = build()
        except BaseException:
            c.rollback()
            raise
        c.commit()
    if not writing:
        _publish(store, key, clock, found)
        if values is not None:
            values[snap_key] = found
    return found


CONFIGS = ("bot_settings.one",)


def configs(c, *, populate=True):
    """{bot: its declaration as JSON text} for every bot with a bot_config row, the text BS.ONE_SQL reads (the same
    CONFIG expression over the same rows), or None when this connection should read its one row instead: it is not a
    pooled one, it has written, or it is in a write transaction (or `populate=False`) and no reader shared the map at
    this count, where reading every bot's settings for one bot would cost more than the read it saves."""
    store = getattr(c, "roster_rows", None)
    if store is None or c.total_changes != getattr(c, "provenance_changes", None):
        return None
    if not populate or getattr(c, "write_transaction", False):
        hit = store.get(CONFIGS)
        row_hit = store.get(BS.ROW_SQL)
        if hit is None and row_hit is None:
            return None
        try:
            clock = _clock(c)
        except (sqlite3.OperationalError, TypeError):
            return None
        if hit is not None and hit[0] == clock:
            return hit[1]
        if row_hit is not None and row_hit[0] == clock:
            built = MappingProxyType({row["bot"]: row["config"] for row in row_hit[1]})
            if not getattr(c, "write_transaction", False):
                _publish(store, CONFIGS, clock, built)
            return built
        return None
    return shared(c, CONFIGS, lambda: MappingProxyType({row["bot"]: row["config"] for row in rows(c, BS.ROW_SQL)}))
