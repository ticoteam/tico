"""Share neutral reads between requests until a change counter moves: the private tasks' parties rows
(privacy_index.ReadIndex, once per privacy-checked request), the owner/access/rules registry rows (auth.sync_access,
once per request), the task ids and room-to-task map (ReadIndex, once per SQL request and per task list), every bot's
row (H.bots, `last_turn_at` included, so a finished turn moves it), and the Rules Owner's page copies
(counsel.page_copies, once per ReadIndex and per tag check).

Each is stored rows, never a permission result: each request still decides what its caller may read from them. The
counters move only for the columns these reads name, so a task's status or an unrelated metadata row bumps nothing.
SQLite triggers count writes from every connection. A connection that has written in its current checkout, or is in
a write transaction, reads its own rows and shares none: its uncommitted changes can roll back to a count another
connection later reuses (roster_clock, provenance_clock.cached).
"""

import sqlite3
from threading import Event, Lock
from types import MappingProxyType

OPS = ("INSERT", "UPDATE", "DELETE")

# tasks_private_status holds these columns (and two more) under this WHERE, word for word: the read never touches a body.
PARTIES = (
    "SELECT id,requester_id,owner_id,readers,private FROM tasks INDEXED BY tasks_private_status WHERE private IS NOT 0"
)
ACCESS = "SELECT key,value FROM registry_metadata WHERE key IN ('owner','access','rules')"
_IN_ACCESS = "IN ('owner','access','rules')"
# Every task id, and every room's task. Only the existence of a task and a room's task reference are shared: a status
# change or a renamed room moves nothing.
TASK_IDS = "SELECT id FROM tasks"
ROOM_TASKS = "SELECT id,task_id FROM conversations INDEXED BY conversations_id_task"


class Cache:
    """{name: (clock, rows)} for one Store, replaced when its database file is replaced. `building` holds the read in
    progress per (name, clock): readers that miss at the same clock wait for it instead of each reading the same rows
    (tens of thousands of task ids at TIDY's size) at once."""

    def __init__(self):
        self.values, self.lock, self.building = {}, Lock(), {}


class _Flight:
    """One build of a name at a clock, which the readers that missed at that clock wait on."""

    def __init__(self):
        self.done, self.found, self.ok = Event(), None, False


def ensure(c):
    c.execute("CREATE TABLE IF NOT EXISTS row_clock(name TEXT PRIMARY KEY, value INTEGER NOT NULL)")
    c.execute(
        "INSERT OR IGNORE INTO row_clock "
        "VALUES('parties',0),('access',0),('refs',0),('bots',0),('copies',0),('page_identities',0)"
    )
    bump = "UPDATE row_clock SET value=value+1 WHERE name='%s'"
    triggers = (
        ("row_clock_parties_insert", "AFTER INSERT ON tasks WHEN NEW.private IS NOT 0", bump % "parties"),
        ("row_clock_parties_delete", "AFTER DELETE ON tasks WHEN OLD.private IS NOT 0", bump % "parties"),
        (
            "row_clock_parties_update",
            "AFTER UPDATE OF requester_id,owner_id,readers,private ON tasks WHEN "
            "(OLD.requester_id IS NOT NEW.requester_id OR OLD.owner_id IS NOT NEW.owner_id OR OLD.readers IS NOT NEW.readers "
            "OR OLD.private IS NOT NEW.private) AND (OLD.private IS NOT 0 OR NEW.private IS NOT 0)",
            bump % "parties",
        ),
        (
            "row_clock_parties_id_update",
            "AFTER UPDATE OF id ON tasks WHEN OLD.id IS NOT NEW.id AND (OLD.private IS NOT 0 OR NEW.private IS NOT 0)",
            bump % "parties",
        ),
        ("row_clock_access_insert", f"AFTER INSERT ON registry_metadata WHEN NEW.key {_IN_ACCESS}", bump % "access"),
        ("row_clock_access_delete", f"AFTER DELETE ON registry_metadata WHEN OLD.key {_IN_ACCESS}", bump % "access"),
        (
            "row_clock_access_update",
            f"AFTER UPDATE OF key,value ON registry_metadata WHEN OLD.key {_IN_ACCESS} OR NEW.key {_IN_ACCESS}",
            bump % "access",
        ),
        ("row_clock_refs_task_insert", "AFTER INSERT ON tasks", bump % "refs"),
        ("row_clock_refs_task_delete", "AFTER DELETE ON tasks", bump % "refs"),
        (
            "row_clock_refs_task_update",
            "AFTER UPDATE OF id ON tasks WHEN OLD.id IS NOT NEW.id",
            bump % "refs",
        ),
        ("row_clock_refs_room_insert", "AFTER INSERT ON conversations", bump % "refs"),
        ("row_clock_refs_room_delete", "AFTER DELETE ON conversations", bump % "refs"),
        (
            "row_clock_refs_room_update",
            "AFTER UPDATE OF id,task_id ON conversations WHEN OLD.id IS NOT NEW.id OR OLD.task_id IS NOT NEW.task_id",
            bump % "refs",
        ),
    )
    # Every column of every bot, `last_turn_at` with them (roster_clock leaves it out): H.bots reads them all.
    triggers += tuple((f"row_clock_bots_{op.lower()}", f"AFTER {op} ON bots", bump % "bots") for op in OPS)
    triggers += _copies_triggers(bump % "copies")
    triggers += _page_identities_triggers(bump % "page_identities")
    existing = {
        row[0]: row[1]
        for row in c.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'row_clock_%'")
    }
    for name, when, action in triggers:
        want = f"CREATE TRIGGER {name} {when} BEGIN {action}; END"
        if existing.get(name) == want:
            continue
        if name in existing:
            c.execute(f"DROP TRIGGER {name}")
        c.execute(want)


def _page_identities_triggers(action):
    """What files._identities reads: pages, bot_file_versions identity columns, page_identities aliases, and
    bot_files identity/context/state columns (including live non-page files that supersede a deleted page's digest).
    Update triggers require a watched column's value to change so no-op rewrites (e.g. file_metadata setting
    poster_blob_id/thumb_blob_id=NULL on plain files) do not bump page_identities."""
    found = []
    for table, columns in (
        ("pages", ("file_id",)),
        ("bot_file_versions", ("file_id", "blob_id", "poster_blob_id", "thumb_blob_id", "digest", "source_digest")),
        ("page_identities", ("identity", "file_id")),
        ("bot_files", ("id", "state", "task_id", "bot_id", "scope", "conversation_id")),
    ):
        cols = ",".join(columns)
        changed = " OR ".join(f"OLD.{col} IS NOT NEW.{col}" for col in columns)
        found += [
            (f"row_clock_page_ids_{table}_insert", f"AFTER INSERT ON {table}", action),
            (f"row_clock_page_ids_{table}_delete", f"AFTER DELETE ON {table}", action),
            (f"row_clock_page_ids_{table}_update", f"AFTER UPDATE OF {cols} ON {table} WHEN {changed}", action),
        ]
    return tuple(found)


def _copies_triggers(action):
    """What counsel.page_copies reads: every rule read; a read's file (all its columns), whether that file is a page,
    and its task (whether it exists, its body). A file, page or task no rule read names moves nothing, so the counter
    stays put through ordinary task edits: one primary-key or rule_reads_version probe per write."""
    read_of = "EXISTS (SELECT 1 FROM rule_reads WHERE {column}={row})"
    found = [(f"row_clock_copies_reads_{op.lower()}", f"AFTER {op} ON rule_reads", action) for op in OPS]
    for table, column, key, update in (
        ("bot_files", "file_id", "id", "UPDATE"),
        ("pages", "file_id", "file_id", "UPDATE OF file_id"),
        ("tasks", "task_id", "id", "UPDATE OF id,body"),
    ):
        new, old = read_of.format(column=column, row="NEW." + key), read_of.format(column=column, row="OLD." + key)
        found += [
            (f"row_clock_copies_{table}_insert", f"AFTER INSERT ON {table} WHEN {new}", action),
            (f"row_clock_copies_{table}_delete", f"AFTER DELETE ON {table} WHEN {old}", action),
            (f"row_clock_copies_{table}_update", f"AFTER {update} ON {table} WHEN {new} OR {old}", action),
        ]
    return tuple(found)


# Every counter a snapshot reads, roster_clock's and provenance_clock's too (made beside these at Store.initialize),
# in one statement.
COUNTERS = (
    "SELECT name,value FROM row_clock UNION ALL SELECT 'roster',value FROM roster_clock WHERE id=1 "
    "UNION ALL SELECT 'provenance',value FROM provenance_clock WHERE id=1"
)


def counters(c, values):
    """Every counter as this snapshot sees it, read once: a request asks for several (parties, refs, bots, copies,
    the roster, provenance) and each was its own read. `values` is the snapshot's read_cache."""
    if ("row_clock",) not in values:
        values[("row_clock",)] = dict(c.execute(COUNTERS).fetchall())
    return values[("row_clock",)]


def _clock(c, name):
    """The counter `name` as this snapshot sees it; outside one it reads `name` alone, as the count can move between
    two reads. KeyError or TypeError: no such counter (not made yet)."""
    from . import read_cache

    values = read_cache.cache(c)
    if values is None:
        return c.execute("SELECT value FROM row_clock WHERE name=?", (name,)).fetchone()[0]
    return counters(c, values)[name]


def _written(c):
    return getattr(c, "write_transaction", False) or c.total_changes != getattr(c, "provenance_changes", None)


def _shared(c, name, statement, build, writer_reads=False):
    cache = getattr(c, "row_cache", None)
    if cache is None:
        return build(c, statement)
    if _written(c):
        return _writer_read(c, cache, name, statement, build) if writer_reads else build(c, statement)
    from . import read_cache

    values = read_cache.cache(c)
    snap_key = ("row_clock_val", name)
    if values is not None and snap_key in values:
        return values[snap_key]
    try:
        clock = _clock(c, name)
    except (sqlite3.OperationalError, TypeError, KeyError):
        # Not made yet (a file opened before Store.initialize): read without sharing.
        return build(c, statement)
    key = (name, clock)
    while True:
        with cache.lock:
            hit = cache.values.get(name)
            if hit is not None and hit[0] == clock:
                if values is not None:
                    values[snap_key] = hit[1]
                return hit[1]
            flight = cache.building.get(key)
            if flight is None:
                flight = cache.building[key] = _Flight()
                break
        flight.done.wait()
        if flight.ok:
            # The same clock is the same committed rows, so the leader's read is this reader's too.
            if values is not None:
                values[snap_key] = flight.found
            return flight.found
        # The leader's read failed or was not this clock's: one of its waiters reads next, the others wait for it.
    try:
        flight.found = build(c, statement)
        # Outside a snapshot the clock and the rows are two reads: the rows are this clock's only if no change
        # committed between them, as the counters only go up. Otherwise this reader keeps its rows and shares none.
        flight.ok = c.in_transaction or _clock(c, name) == clock
    finally:
        with cache.lock:
            del cache.building[key]
            # The counters only go up: a slow read at an older clock never replaces a newer one's entry.
            current = cache.values.get(name)
            if flight.ok and (current is None or current[0] < clock):
                cache.values[name] = (clock, flight.found)
        flight.done.set()
    if values is not None:
        values[snap_key] = flight.found
    return flight.found


def _writer_read(c, cache, name, statement, build):
    """A connection that has written reads a shared entry only at the clock its own snapshot sees, and never shares
    its own read. Shared entries are committed rows. The triggers move the counter inside its own transaction when it
    changes a row the read names, and no other connection commits while it holds uncommitted changes, so that change
    puts its counter past every shared entry; at an equal clock it sees the entry's committed rows."""
    try:
        clock = _clock(c, name)
    except (sqlite3.OperationalError, TypeError, KeyError):
        return build(c, statement)
    with cache.lock:
        hit = cache.values.get(name)
    return hit[1] if hit is not None and hit[0] == clock else build(c, statement)


def _rows(c, statement):
    return tuple(dict(r) for r in c.execute(statement))


def parties(c):
    """Every private task's (id, requester, owner, readers, private), as dicts the caller must not mutate."""
    return _shared(c, "parties", PARTIES, _rows, writer_reads=True)


def access_rows(c):
    """The owner, access and rules registry rows, sorted, as (key, value_json) tuples."""
    return _shared(
        c,
        "access",
        ACCESS,
        lambda conn, statement: tuple(sorted(tuple(r) for r in conn.execute(statement))),
        writer_reads=True,
    )


def _refs_rows(conn, _statement):
    return (frozenset(row[0] for row in conn.execute(TASK_IDS)), MappingProxyType(dict(conn.execute(ROOM_TASKS))))


def refs(c):
    """(task ids, {room: task}), as read-only values the caller must not change."""
    return _shared(c, "refs", TASK_IDS + " | " + ROOM_TASKS, _refs_rows, writer_reads=True)


# Every bot, every column: H.bots without a state.
BOTS = "SELECT * FROM bots ORDER BY slug"


def bots(c):
    """Every bot's row (sqlite3.Row, which no caller can change), ordered by slug."""
    return _shared(c, "bots", BOTS, lambda conn, statement: tuple(conn.execute(statement)), writer_reads=True)


def page_copies(c, build):
    """counsel.page_copies' value, `build(c)`, shared until a rule read or what it reads changes. Callers must not
    change it. A write transaction reads the shared value too (_writer_read): every task readability check in a write
    asks for it, and the snapshot cache clears at each change the write makes."""
    return _shared(c, "copies", "page_copies", lambda conn, _statement: build(conn), writer_reads=True)


def page_identities(c, build):
    """files.page_identities' compact map, `build(c)`, shared until pages, versions, files or aliases change.
    Callers must not mutate the returned mapping or its frozenset values."""
    return _shared(c, "page_identities", "page_identities", lambda conn, _statement: build(conn), writer_reads=True)
