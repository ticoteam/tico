"""Share neutral reads between requests until a change counter moves: the private tasks' parties rows
(privacy_index.ReadIndex, once per privacy-checked request), the owner/access/rules registry rows (auth.sync_access,
once per request), the task ids and room-to-task map (ReadIndex, once per SQL request and per task list), every bot's
row (H.bots, `last_turn_at` included, so a finished turn moves it), and the Rules Owner's page copies
(counsel.page_copies, once per ReadIndex and per tag check). The people roster, active rules and budget nodes
each have their own counter. So does what makes a queued notice obsolete, of which only "none" is kept
(obsolete_notices).

Each is stored rows, never a permission result: each request still decides what its caller may read from them. The
counters move only for the columns these reads name, so a task's status or an unrelated metadata row bumps nothing.
SQLite triggers count writes from every connection. A connection that has written in its current checkout, or is in
a write transaction, reads its own rows and shares none: its uncommitted changes can roll back to a count another
connection later reuses (roster_clock, provenance_clock.cached).
"""

import json
import sqlite3
from copy import deepcopy
from threading import Event, Lock
from types import MappingProxyType
from typing import Any

OPS = ("INSERT", "UPDATE", "DELETE")

# tasks_private_status finds the private rows under this WHERE, word for word; assignee_id and live_meeting_id come from
# the rows themselves, so the org-chain check (visibility.readable) needs no second read of every private task.
PARTIES = (
    "SELECT id,requester_id,owner_id,readers,private,assignee_id,live_meeting_id "
    "FROM tasks INDEXED BY tasks_private_status WHERE private IS NOT 0"
)
ACCESS = "SELECT key,value FROM registry_metadata WHERE key IN ('owner','access','rules')"
_IN_ACCESS = "IN ('owner','access','rules')"
# Every task id, and every room's task. Only the existence of a task and a room's task reference are shared: a status
# change or a renamed room moves nothing.
TASK_IDS = "SELECT id FROM tasks"
ROOM_TASKS = "SELECT id,task_id FROM conversations INDEXED BY conversations_id_task"

_read_cache_module: Any = None


def _read_cache() -> Any:
    """backend.read_cache, which imports this module at its top, so it is imported here on the first call. A read asks
    for it once a row: an import statement there would count references on objects every request thread shares."""
    global _read_cache_module
    if _read_cache_module is None:
        from . import read_cache

        _read_cache_module = read_cache
    return _read_cache_module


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
        "VALUES('parties',0),('access',0),('refs',0),('bots',0),('copies',0),('page_identities',0),('bot_owners',0),"
        "('people',0),('org_rules',0),('budget_nodes',0),('obsolete_notices',0)"
    )
    bump = "UPDATE row_clock SET value=value+1 WHERE name='%s'"
    triggers = (
        ("row_clock_parties_insert", "AFTER INSERT ON tasks WHEN NEW.private IS NOT 0", bump % "parties"),
        ("row_clock_parties_delete", "AFTER DELETE ON tasks WHEN OLD.private IS NOT 0", bump % "parties"),
        (
            "row_clock_parties_update",
            "AFTER UPDATE OF requester_id,owner_id,readers,private,assignee_id,live_meeting_id ON tasks WHEN "
            "(OLD.requester_id IS NOT NEW.requester_id OR OLD.owner_id IS NOT NEW.owner_id OR OLD.readers IS NOT NEW.readers "
            "OR OLD.private IS NOT NEW.private OR OLD.assignee_id IS NOT NEW.assignee_id "
            "OR OLD.live_meeting_id IS NOT NEW.live_meeting_id) AND (OLD.private IS NOT 0 OR NEW.private IS NOT 0)",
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
        ("row_clock_people_insert", "AFTER INSERT ON registry_metadata WHEN NEW.key='people'", bump % "people"),
        ("row_clock_people_delete", "AFTER DELETE ON registry_metadata WHEN OLD.key='people'", bump % "people"),
        (
            "row_clock_people_update",
            "AFTER UPDATE OF key,value ON registry_metadata WHEN OLD.key='people' OR NEW.key='people'",
            bump % "people",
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
    # Unlike roster_clock, the full rows include last_turn_at and every human field in the fallback roster.
    for table, counter in (
        ("bots", "bots"),
        ("humans", "people"),
        ("org_rules", "org_rules"),
        ("budget_nodes", "budget_nodes"),
    ):
        triggers += tuple((f"row_clock_{table}_{op.lower()}", f"AFTER {op} ON {table}", bump % counter) for op in OPS)
    triggers += _bot_owners_triggers(bump % "bot_owners")
    triggers += _copies_triggers(bump % "copies")
    triggers += _page_identities_triggers(bump % "page_identities")
    triggers += _obsolete_notices_triggers(bump % "obsolete_notices")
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


def _deleted_page_digest_sql(expr):
    """Whether `expr` (a digest or source_digest) matches a deleted page's version or purged alias, so a live
    non-page file with that digest can supersede it in `files._identities`."""
    return (
        f"({expr} IS NOT NULL AND ("
        f"EXISTS (SELECT 1 FROM bot_file_versions dv JOIN pages dp ON dp.file_id=dv.file_id "
        f"JOIN bot_files df ON df.id=dp.file_id WHERE dv.digest={expr} AND df.state='deleted') "
        f"OR EXISTS (SELECT 1 FROM bot_file_versions dv JOIN pages dp ON dp.file_id=dv.file_id "
        f"JOIN bot_files df ON df.id=dp.file_id WHERE dv.source_digest={expr} AND df.state='deleted') "
        f"OR EXISTS (SELECT 1 FROM page_identities pi JOIN bot_files df ON df.id=pi.file_id "
        f"WHERE pi.identity={expr} AND df.state='deleted')))"
    )


def _page_identities_triggers(action):
    """What files._identities reads: pages, page_identities aliases, and bot_files / bot_file_versions rows that
    either belong to a page or carry a digest that can supersede a deleted page's digest. Ordinary non-page file
    uploads and metadata updates leave `page_identities` untouched instead of forcing full map rebuilds."""
    found = []
    for table, columns in (
        ("pages", ("file_id",)),
        ("page_identities", ("identity", "file_id")),
    ):
        cols = ",".join(columns)
        changed = " OR ".join(f"OLD.{col} IS NOT NEW.{col}" for col in columns)
        found += [
            (f"row_clock_page_ids_{table}_insert", f"AFTER INSERT ON {table}", action),
            (f"row_clock_page_ids_{table}_delete", f"AFTER DELETE ON {table}", action),
            (f"row_clock_page_ids_{table}_update", f"AFTER UPDATE OF {cols} ON {table} WHEN {changed}", action),
        ]

    # bot_file_versions: bump only for rows belonging to a page or carrying a digest that matches a deleted page.
    bfv_cols = ("file_id", "blob_id", "poster_blob_id", "thumb_blob_id", "digest", "source_digest")
    bfv_changed = " OR ".join(f"OLD.{col} IS NOT NEW.{col}" for col in bfv_cols)

    def bfv_relevant(prefix):
        return (
            f"(EXISTS (SELECT 1 FROM pages WHERE file_id={prefix}.file_id) "
            f"OR {_deleted_page_digest_sql(prefix + '.digest')} "
            f"OR {_deleted_page_digest_sql(prefix + '.source_digest')})"
        )

    found += [
        (
            "row_clock_page_ids_bot_file_versions_insert",
            f"AFTER INSERT ON bot_file_versions WHEN {bfv_relevant('NEW')}",
            action,
        ),
        (
            "row_clock_page_ids_bot_file_versions_delete",
            f"AFTER DELETE ON bot_file_versions WHEN {bfv_relevant('OLD')}",
            action,
        ),
        (
            "row_clock_page_ids_bot_file_versions_update",
            f"AFTER UPDATE OF {','.join(bfv_cols)} ON bot_file_versions "
            f"WHEN ({bfv_changed}) AND ({bfv_relevant('NEW')} OR {bfv_relevant('OLD')})",
            action,
        ),
    ]

    # bot_files: bump only for page files or files with a version whose digest matches a deleted page.
    bf_cols = ("id", "state", "task_id", "bot_id", "scope", "conversation_id")
    bf_changed = " OR ".join(f"OLD.{col} IS NOT NEW.{col}" for col in bf_cols)

    def bf_relevant(prefix):
        return (
            f"(EXISTS (SELECT 1 FROM pages WHERE file_id={prefix}.id) "
            f"OR EXISTS (SELECT 1 FROM bot_file_versions v WHERE v.file_id={prefix}.id "
            f"AND ({_deleted_page_digest_sql('v.digest')} OR {_deleted_page_digest_sql('v.source_digest')})))"
        )

    found += [
        ("row_clock_page_ids_bot_files_insert", f"AFTER INSERT ON bot_files WHEN {bf_relevant('NEW')}", action),
        ("row_clock_page_ids_bot_files_delete", f"AFTER DELETE ON bot_files WHEN {bf_relevant('OLD')}", action),
        (
            "row_clock_page_ids_bot_files_update",
            f"AFTER UPDATE OF {','.join(bf_cols)} ON bot_files "
            f"WHEN ({bf_changed}) AND ({bf_relevant('NEW')} OR {bf_relevant('OLD')})",
            action,
        ),
    ]
    return tuple(found)


def _obsolete_notices_triggers(action):
    """Every write that can make execution.obsolete_notices_sql find a notice it did not find before. A write that can
    only take one away moves nothing: a deleted assignment, message, task or snooze, a job that leaves the queue. Nor
    does a lease renewal, which every live run makes several times a minute.

    A message's room and a job's message exist before it (foreign keys), so an inserted room or message has no queued
    job yet. A task can be named by a notice, or snoozed, before its own row is there: neither is a foreign key. An
    INSERT OR REPLACE fires no DELETE trigger, so job_recovery's insert counts too: it can take the place of the
    decision that kept a notice queued (quarantine_stops.requeue)."""

    def changed(*columns):
        return "(" + " OR ".join(f"OLD.{col} IS NOT NEW.{col}" for col in columns) + ")"

    queued = "NEW.state='queued' AND coalesce(NEW.held,0)=0"
    ended = "NEW.status IN ('done','closed')"
    found = (
        ("jobs_insert", f"AFTER INSERT ON jobs WHEN {queued}"),
        ("jobs_update", f"AFTER UPDATE OF id,message_id,bot_id,state,held,attempt_id ON jobs WHEN {queued}"),
        ("assignments_insert", "AFTER INSERT ON assignments"),
        (
            "assignments_update",
            f"AFTER UPDATE OF bot,runner_id ON assignments WHEN {changed('bot', 'runner_id')}",
        ),
        (
            "messages_update",
            "AFTER UPDATE OF id,conversation_id,sender_id,recipient_id,kind,body,refs ON messages "
            "WHEN NEW.kind='notice'",
        ),
        ("conversations_update", f"AFTER UPDATE OF id,task_id ON conversations WHEN {changed('id', 'task_id')}"),
        (
            "tasks_insert",
            f"AFTER INSERT ON tasks WHEN {ended} "
            "OR EXISTS (SELECT 1 FROM snoozes WHERE task_id=NEW.id AND ended_at IS NULL)",
        ),
        (
            "tasks_update",
            "AFTER UPDATE OF id,status,pipeline_id,owner_id ON tasks "
            f"WHEN {changed('id', 'status', 'pipeline_id', 'owner_id')}",
        ),
        ("snoozes_insert", "AFTER INSERT ON snoozes WHEN NEW.ended_at IS NULL"),
        ("snoozes_update", "AFTER UPDATE OF task_id,until_at,ended_at ON snoozes WHEN NEW.ended_at IS NULL"),
        ("task_links_insert", "AFTER INSERT ON task_links WHEN NEW.kind='pr'"),
        ("task_links_delete", "AFTER DELETE ON task_links WHEN OLD.kind='pr'"),
        (
            "task_links_update",
            "AFTER UPDATE OF task_id,kind,state,detail ON task_links "
            f"WHEN (OLD.kind='pr' OR NEW.kind='pr') AND {changed('task_id', 'kind', 'state', 'detail')}",
        ),
        # An attempt only ever keeps a notice (its filing turn is live, or it yielded), so a new one adds none.
        ("attempts_delete", "AFTER DELETE ON attempts"),
        (
            "attempts_update",
            "AFTER UPDATE OF id,state,started_at,result ON attempts "
            f"WHEN {changed('id', 'state', 'started_at', 'result')}",
        ),
        ("job_recovery_insert", "AFTER INSERT ON job_recovery"),
        ("job_recovery_delete", "AFTER DELETE ON job_recovery"),
        ("job_recovery_update", "AFTER UPDATE OF job_id,attempt_id,decision ON job_recovery"),
    )
    return tuple((f"row_clock_obsolete_{name}", when, action) for name, when in found)


def _bot_owners_triggers(action):
    """What teammate_access.levels_many reads of bot_config: each bot's owner_id and bot_owners."""
    cols = ("bot", "owner_id", "bot_owners")
    changed = " OR ".join(f"OLD.{col} IS NOT NEW.{col}" for col in cols)
    return (
        ("row_clock_bot_owners_insert", "AFTER INSERT ON bot_config", action),
        ("row_clock_bot_owners_delete", "AFTER DELETE ON bot_config", action),
        (
            "row_clock_bot_owners_update",
            f"AFTER UPDATE OF {','.join(cols)} ON bot_config WHEN {changed}",
            action,
        ),
    )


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
    values = _read_cache().cache(c)
    if values is None:
        return c.execute("SELECT value FROM row_clock WHERE name=?", (name,)).fetchone()[0]
    return counters(c, values)[name]


def _written(c):
    return getattr(c, "write_transaction", False) or c.total_changes != getattr(c, "provenance_changes", None)


def _shared(c, name, statement, build, writer_reads=False):
    cache = getattr(c, "row_cache", None)
    if cache is None:
        return build(c, statement)
    values = _read_cache().cache(c)
    snap_key = ("row_clock_val", name)
    if values is not None and snap_key in values:
        return values[snap_key]
    if _written(c):
        found = _writer_read(c, cache, name, statement, build) if writer_reads else build(c, statement)
        # A targeted page lookup probes for the whole map with a builder that returns None on a miss.
        # A later page_graph in the same snapshot still needs to build the map.
        if values is not None and found is not None:
            values[snap_key] = found
        return found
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
        flight.ok = flight.found is not None and (c.in_transaction or _clock(c, name) == clock)
    finally:
        with cache.lock:
            del cache.building[key]
            # The counters only go up: a slow read at an older clock never replaces a newer one's entry.
            current = cache.values.get(name)
            if flight.ok and (current is None or current[0] < clock):
                cache.values[name] = (clock, flight.found)
        flight.done.set()
    if values is not None and flight.found is not None:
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
    """Every private task's PARTIES columns, as dicts the caller must not mutate."""
    return _shared(c, "parties", PARTIES, _rows, writer_reads=True)


def _access(c, statement):
    rows = tuple(sorted(tuple(r) for r in c.execute(statement)))
    try:
        rules = json.loads(dict(rows).get("rules", "{}"))
    except (TypeError, ValueError):
        rules = {}
    return rows, rules if isinstance(rules, dict) else {}


def access_rows(c):
    """The owner, access and rules registry rows, sorted, as (key, value_json) tuples."""
    return _shared(c, "access", ACCESS, _access, writer_reads=True)[0]


def stored_rules(c):
    """Only the stored values share a clock. Defaults can change independently of the database."""
    return deepcopy(_shared(c, "access", ACCESS, _access, writer_reads=True)[1])


def _refs_rows(conn, _statement):
    return (frozenset(row[0] for row in conn.execute(TASK_IDS)), MappingProxyType(dict(conn.execute(ROOM_TASKS))))


def refs_kept(c: Any) -> bool:
    """Whether `refs` answers from memory in this snapshot, reading neither table. A kept entry is pinned to the
    snapshot, so a newer one that replaces it cannot turn the `refs` that follows into a read."""
    values = _read_cache().cache(c)
    key = ("row_clock_val", "refs")
    if values is not None and key in values:
        return True
    cache = getattr(c, "row_cache", None)
    if cache is None or values is None:
        return False
    with cache.lock:
        hit = cache.values.get("refs")
    try:
        if hit is None or hit[0] != _clock(c, "refs"):
            return False
    except (sqlite3.OperationalError, TypeError, KeyError):
        return False
    values[key] = hit[1]
    return True


def refs(c):
    """(task ids, {room: task}), as read-only values the caller must not change."""
    return _shared(c, "refs", TASK_IDS + " | " + ROOM_TASKS, _refs_rows, writer_reads=True)


# Every bot, every column: H.bots without a state.
BOTS = "SELECT * FROM bots ORDER BY slug"


def _bots(c, statement):
    rows = tuple(c.execute(statement))
    return rows, MappingProxyType({r["id"]: r for r in rows})


def bots(c):
    """Every bot's row (sqlite3.Row, which no caller can change), ordered by slug."""
    return _shared(c, "bots", BOTS, _bots, writer_reads=True)[0]


BOT_MISS = object()


def bot(c: Any, bot_id: str) -> sqlite3.Row | None | object:
    """Probe an existing index only. None means the bot is absent, BOT_MISS calls for a primary-key lookup."""
    values = _read_cache().cache(c)
    key = ("row_clock_val", "bots")
    if values is not None and key in values:
        return values[key][1].get(bot_id)
    cache = getattr(c, "row_cache", None)
    if cache is None:
        return BOT_MISS
    with cache.lock:
        hit = cache.values.get("bots")
    if hit is None:
        return BOT_MISS
    clock, bots_at_clock = hit
    try:
        if clock != _clock(c, "bots"):
            return BOT_MISS
    except (sqlite3.OperationalError, TypeError, KeyError):
        return BOT_MISS
    if values is not None:
        values[key] = bots_at_clock
    return bots_at_clock[1].get(bot_id)


def active_rules(c, statement, build):
    return _shared(c, "org_rules", statement, build, writer_reads=True)


def budget_nodes(c, statement, build):
    return _shared(c, "budget_nodes", statement, build, writer_reads=True)


def _readonly(*args, **kwargs):
    raise TypeError("The shared roster is read-only")


# Keep JSON and isinstance compatibility for people.load and the views. A caller that edits its roster gets
# ordinary mutable containers all the way down, including each person's lists and each group's fields.
class _RosterDict(dict):
    __setitem__ = __delitem__ = __ior__ = clear = pop = popitem = setdefault = update = _readonly

    def __deepcopy__(self, memo):
        return {k: deepcopy(v, memo) for k, v in self.items()}


class _RosterList(list):
    __setitem__ = __delitem__ = __iadd__ = __imul__ = _readonly
    append = clear = extend = insert = pop = remove = reverse = sort = _readonly

    def __deepcopy__(self, memo):
        return [deepcopy(v, memo) for v in self]


def _freeze(value):
    if isinstance(value, dict):
        return _RosterDict({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return _RosterList(_freeze(v) for v in value)
    return value


def read_only(value):
    """`value`'s dicts and lists as ones that refuse a change, for a value several requests share."""
    return _freeze(value)


def load_roster(c):
    from . import hubdb, people

    row = _read_cache().metadata(c, "people")
    return people.load(json.loads(row[0]) if row else {"people": hubdb.humans(c)})


def roster(c, shared=False, *, build=load_roster):
    if getattr(c, "row_cache", None) is None:
        # SQL inventory reads have a snapshot cache but no Store cache. Reuse the roster across their privacy checks.
        found = _read_cache().value(c, ("row_clock_val", "people"), lambda: _freeze(build(c)), shared=True)
    else:
        found = _shared(c, "people", "people", lambda conn, _statement: _freeze(build(conn)), writer_reads=True)
    return found if shared else deepcopy(found)


def page_copies(c, build):
    """counsel.page_copies' value, `build(c)`, shared until a rule read or what it reads changes. Callers must not
    change it. A write transaction reads the shared value too (_writer_read): every task readability check in a write
    asks for it, and the snapshot cache clears at each change the write makes."""
    return _shared(c, "copies", "page_copies", lambda conn, _statement: build(conn), writer_reads=True)


def page_identities(c, build):
    """files.page_identities' compact map, `build(c)`, shared until pages, versions, files or aliases change.
    Callers must not mutate the returned mapping or its frozenset values."""
    return _shared(c, "page_identities", "page_identities", lambda conn, _statement: build(conn), writer_reads=True)


BOT_OWNERS = "SELECT bot,owner_id,bot_owners FROM bot_config"


def bot_owners(c):
    """{bot: sqlite3.Row(bot, owner_id, bot_owners)} shared across requests until bot_config ownership changes."""
    return _shared(
        c,
        "bot_owners",
        BOT_OWNERS,
        lambda conn, statement: MappingProxyType({r["bot"]: r for r in conn.execute(statement)}),
        writer_reads=True,
    )


def obsolete_notices(c, runner_id, now, look):
    """Whether this computer has an obsolete notice queued at `now`: `look()`, unless it was already seen to have none
    at this count. Only "none" is kept. Of what execution.obsolete_notices_sql reads, the time alone moves without a
    write, and it is read once: a snooze that runs past `now` makes a notice obsolete. A snooze that runs past a later
    time runs past an earlier one too, so none at one time is none at every later time until the count moves. An
    earlier time is looked at again."""
    name = "obsolete_notices"
    cache = getattr(c, "row_cache", None)
    if cache is None or _written(c) or not c.in_transaction:
        return look()  # the count and the rows are one state only in a snapshot of committed rows
    try:
        clock = _clock(c, name)
    except (sqlite3.OperationalError, TypeError, KeyError):
        return look()
    with cache.lock:
        hit = cache.values.get(name)
        since = hit[1].get(runner_id) if hit is not None and hit[0] == clock else None
    if since is not None and now >= since:
        return False
    if look():
        return True
    with cache.lock:
        hit = cache.values.get(name)
        # The counters only go up: a slow look at an older count never replaces a newer one's entry.
        if hit is None or hit[0] < clock:
            hit = cache.values[name] = (clock, {})
        if hit[0] == clock:
            hit[1][runner_id] = min(now, hit[1].get(runner_id, now))
    return False
