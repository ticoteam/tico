"""What each message's and run's readability depends on, kept per row so a SQL read of history is not a walk per row.

`ReadIndex.message` and `ReadIndex.attempt` (backend/privacy_index.py) walk a row's provenance on every read: its
refs, its room's task, the messages it replies to, answers or took in, and its run. Nearly every row's answer comes
down to one question: does that walk reach a task the reader may not read? So the walk runs once per row, here, with
every task treated as private, and records every node it touched:

  t:<string>  a string the walk asked about as a task (a task id, a `task:` reference, a task URL), whether or not a
              task has that id yet; a message id named this way (a moved input) is touched as one too
  m:<id>      a message it read (the row itself, a parent, a run's message or input), present or missing
  a:<id>      a run it read
  c:<id>      a room it read

A row is settled (`read_index`) when the walk finished with no meeting provenance, no error, and no message it read
naming a file (`names_file`: a reply inherits the file refusals above it, and a run those of its messages, which are
per reader). A reader then reads a settled row exactly when no `t:` node is one of their denied tasks: the walk's
private sources are its `t:` nodes that are private, and denied tasks are private. Everything else, and every row not
settled yet, keeps the walk.

Triggers keep it current from every writer: a change to a column the walk reads of a node's source row unsettles every
row that touched it and queues it, and a new message or run is queued. A run's state is not one: the walk never reads
it. A task turning private changes no node: denial is worked out per read. `sweep` settles queued rows in short
write transactions beside the server, and the rows no pass has seen yet (history an older server wrote). SQLite
refuses to drop a column a trigger names, so a migration dropping one of these columns rewrites the triggers here
first; a rename is carried.
"""

from functools import lru_cache
import json
import sqlite3
import time

from . import hubdb as H
from .store import Problem

SEARCHED_KEY = "read_deps.searched"  # registry_metadata: {table: {"rowid", "id"}}, see _load_searched
TABLES = (("messages", "m:"), ("attempts", "a:"))  # each searched table and its keys' prefix

# A walk that read a message naming a file records this node; such a row is not settled, and the node is not kept.
FILE = "file:"
BATCH = 100
SPAN = 2000  # rows one search statement reads
SAVE_SECONDS = 5  # a long search keeps how far it got this often, so a restart goes on from there
HOLD_MS = 50  # a sweep write gives the lock back once a row ends past this long, and queues again behind any waiter


def names_file(refs):
    """Whether stored `refs` may name a file (task_privacy.PAGE_MESSAGE_KEYS), read as the SQL page gate reads them: any
    key's quoted name, or an escape, counts. Wider than the file check itself, so a row it misses names no file."""
    from .task_privacy import PAGE_MESSAGE_KEYS

    text = refs if isinstance(refs, str) or refs is None else H._dump(refs)
    if text in (None, "", "{}"):
        return False
    return "\\" in text or any(f'"{key}"' in text for key in PAGE_MESSAGE_KEYS)


class _Rooms:
    """`conversation_tasks` for the walk: a room's task by its key, read when the walk first asks about the room and
    kept for the write. Records the rooms the walk reads."""

    def __init__(self, c, nodes):
        self.c, self.nodes, self.found = c, nodes, {}

    def get(self, cid, default=None):
        self.nodes.add("c:" + str(cid))
        if not isinstance(cid, (str, bytes)):
            return default  # a stored key is text or a blob: equal by key exactly when equal in Python
        if cid not in self.found:
            row = self.c.execute("SELECT task_id FROM conversations WHERE id=?", (cid,)).fetchone()
            self.found[cid] = (row[0],) if row else None
        hit = self.found[cid]
        return hit[0] if hit else default


class _Tasks:
    """`known_task` for the walk: whether a task has this id, read by its key when first asked and kept for the write.
    Records every string asked about as a task."""

    def __init__(self, c, nodes):
        self.c, self.nodes, self.found = c, nodes, {}

    def __call__(self, tid):
        self.nodes.add("t:" + str(tid))
        if not isinstance(tid, (str, bytes)):
            return False  # a stored key is text or a blob: equal by key exactly when equal in Python
        if tid not in self.found:
            self.found[tid] = self.c.execute("SELECT 1 FROM tasks WHERE id=?", (tid,)).fetchone() is not None
        return self.found[tid]


class _Everything:
    """`private` for the walk: every string it asks about is a candidate task, recorded."""

    def __init__(self, nodes):
        self.nodes = nodes

    def __contains__(self, value):
        self.nodes.add("t:" + str(value))
        return True


class Walk:
    """ReadIndex's own provenance walk, uncached so each row's nodes are complete, with every task private."""

    def __init__(self, c):
        from .auth import Identity
        from .privacy_index import ReadIndex

        # Built under the sweep's write lock, once per write, so it reads nothing up front: no per-task readability
        # (every task is private here, and nothing is denied), no meeting-room scan (the walk asks `meetings` room by
        # room), and no table of every task id and room (`_Tasks`, `_Rooms` read the ones the walk reaches by key). A
        # Walk that worked out every private task's readers and read every room held the lock 0.25 s on TIDY before
        # its first row, seconds on a busy host. The shared task-and-room map that replaced it is never shared inside a
        # write transaction (backend/row_clock.py), so each write reread all 37,000 rows: TIDY logged 500 sweep writes
        # holding the lock 5-40 s in two days, most of them caught in that read.
        self.index = ReadIndex(c, Identity("keeper", "owner"), denials=False)
        self.c, self.nodes = c, set()
        index = self.index
        index.private = _Everything(self.nodes)
        index.denied = set()
        index.known_task = _Tasks(c, self.nodes)
        index.conversation_tasks = _Rooms(c, self.nodes)
        index.target_message = self._message
        index.string_sources = index._string_sources
        index.message_sources = index._message_sources
        index.attempt_sources = self._attempt
        # `_attempt` reads a run's events again right after the index does: one read answers both.
        index.run_events = lru_cache(maxsize=1)(index.run_events)
        # aid -> (sources, nodes). Every message of a turn names its run, and a run's changed job or task re-queues them
        # all: each walked the run again, two events reads a message. A Walk lives for one write
        # transaction (`_settle_some`), where no source row changes, so a run is walked once and its nodes replayed.
        self.runs = {}

    def _message(self, mid):
        self.nodes.add("m:" + str(mid))
        found = H.message(self.c, mid, include_deleted=True)
        if found and names_file(found.get("refs")):
            self.nodes.add(FILE)
        return found

    def _attempt(self, aid):
        from .task_privacy import INPUT_MOVED

        known = self.runs.get(aid)
        if known is None:
            outer = set(self.nodes)
            self.nodes.clear()  # the same set the index's recorders hold, so cleared, not replaced
            try:
                self.nodes.add("a:" + str(aid))
                sources = self.index._attempt_sources(aid)
                # The meeting check also walks each input moved off this run (live_privacy `_attempt_from`), its room
                # and its ancestors, where the task walk only reads the moved event: walk them here so a change there
                # unsettles the run.
                for action, detail in self.index.run_events(aid):
                    if action != INPUT_MOVED:
                        continue
                    detail = H._json(detail, {}) or {}
                    if isinstance(detail, dict) and isinstance(detail.get("message_id"), str):
                        self.index.sources(self._message(detail["message_id"]), include_run=False)
                known = self.runs[aid] = (sources, frozenset(self.nodes))
            finally:
                self.nodes.update(outer)
        self.nodes.update(known[1])
        return known[0]

    def message(self, row):
        """(settled, nodes) for one messages row."""
        self.nodes.clear()
        self.nodes.add("m:" + row["id"])
        self.nodes.add("c:" + str(row["conversation_id"]))
        msg = {
            "id": row["id"],
            "conversation_id": row["conversation_id"],
            "refs": row["refs"],
            "in_reply_to": row["in_reply_to"],
        }
        try:
            self.index.sources(msg)
            meeting = bool(self.index.meetings.message(msg))
        except (ValueError, Problem):
            meeting = True
        return self._result(meeting)

    def _result(self, meeting):
        """(settled, nodes): not settled with meeting provenance or a message read that names a file."""
        nodes = set(self.nodes)
        file = FILE in nodes
        nodes.discard(FILE)
        return not meeting and not file, nodes

    def attempt(self, aid):
        self.nodes.clear()
        try:
            self._attempt(aid)
            meeting = bool(self.index.meetings.attempt(aid))
        except (ValueError, Problem):
            meeting = True
        return self._result(meeting)


def _chunks(values):
    """(placeholders, values) for each statement's share of a long list."""
    for start in range(0, len(values), 500):
        chunk = values[start : start + 500]
        yield ",".join("?" * len(chunk)), chunk


def settle(conn, keys, walk=None):
    """Walk these rows now and record what they touched; the caller holds the write transaction. `walk`: one Walk
    for the whole transaction, so its runs are walked once."""
    keys = list(dict.fromkeys(keys))
    if keys:
        _settle_until(conn, keys, walk or Walk(conn), lambda: False)


def _settle_until(conn, keys, walk, spent, known_empty=False):
    """Walk `keys` in order until `spent()`, asked after every row, then write the walked ones together; returns how
    many of `keys` that covers. A key given twice is walked once, and one whose row is gone is written as touching
    nothing. `known_empty`: as `_flush` takes it."""
    rows = {}
    for marks, chunk in _chunks([k[2:] for k in keys if k.startswith("m:")]):
        for row in conn.execute(
            f"SELECT id,conversation_id,refs,in_reply_to FROM messages WHERE id IN ({marks})", chunk
        ):
            rows["m:" + row["id"]] = row
    for marks, chunk in _chunks([k[2:] for k in keys if k.startswith("a:")]):
        for row in conn.execute(f"SELECT id FROM attempts WHERE id IN ({marks})", chunk):
            rows["a:" + row["id"]] = row
    want, settled, count = {}, set(), 0
    for key in keys:
        count += 1
        if key not in want:
            want[key] = set()
            if key in rows:
                ok, want[key] = walk.message(rows[key]) if key.startswith("m:") else walk.attempt(rows[key]["id"])
                if ok:
                    settled.add(key)
        if spent():
            break
    if known_empty:
        _flush(conn, want, settled, known_empty=True)
    else:
        _flush(conn, want, settled)
    return count


def _flush(conn, want, settled, known_empty=False):
    """Write what each walked row touched (`want`, {key: nodes}) and which of them are `settled`, and take them off the
    queue.

    Only the nodes that changed are written: a changed run queues every row naming it, and nearly all of them touch the
    same nodes as before. The walk reads none of the three tables written here, so it goes first.

    `known_empty`: the search just found that none of these rows has a node written, so there is nothing to compare
    with. Another process that settled one since only leaves it more nodes than it touches, which refuses a reader who
    could read it and never the reverse."""
    keys, have = list(want), {key: set() for key in want}
    for marks, chunk in _chunks([] if known_empty else keys):
        for key, dep in conn.execute(f"SELECT key,dep FROM read_deps WHERE key IN ({marks})", chunk):
            have[key].add(dep)
    gone = [(dep, key) for key in keys for dep in have[key] - want[key]]
    new = [(dep, key) for key in keys for dep in want[key] - have[key]]
    if gone:
        conn.executemany("DELETE FROM read_deps WHERE dep=? AND key=?", gone)
    if new:
        conn.executemany("INSERT OR IGNORE INTO read_deps VALUES(?,?)", new)
    for marks, chunk in _chunks([key for key in keys if key not in settled]):
        conn.execute(f"DELETE FROM read_index WHERE key IN ({marks})", chunk)
    if settled:
        conn.executemany("INSERT OR IGNORE INTO read_index VALUES(?)", [(key,) for key in settled])
    for marks, chunk in _chunks(keys):
        conn.execute(f"DELETE FROM read_dirty WHERE key IN ({marks})", chunk)


def _write(conn, work, gate=None):
    from .flight import begin

    done = begin(conn, gate=gate)
    try:
        work()
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        done()


def _warm(conn, keys):
    """Read the pages `_flush` compares these rows' nodes on, before the write lock is taken: cold, that read was most of
    a write's hold. Nothing here is kept: `_flush` reads them again under the lock, from memory now, since a row may
    change in between. It counts the entries of read_deps_key, which holds all that `_flush` reads, so no row reaches
    Python."""
    for marks, chunk in _chunks(list(dict.fromkeys(keys))):
        conn.execute(
            f"SELECT count(*) FROM read_deps INDEXED BY read_deps_key WHERE key IN ({marks})", chunk
        ).fetchone()


def _settle_some(conn, keys, gate=None, known_empty=False):
    """Settle the first of `keys` in one write, walked row by row until HOLD_MS has passed (the row that passes it is
    the last) and then written together; returns how many.

    The walks run under the lock (a walk outside it could miss a change landing before its write), so a write is cut
    short by time instead: a claim or heartbeat waiting at the gate goes before the next one (TK-INSRN53V). The clock is
    read after every row, so a starved write overruns the budget by one row and the one write of the walked rows.
    `known_empty`: as `_flush` takes it."""
    settled = [0]

    def work():
        start = time.monotonic()
        settled[0] = _settle_until(
            conn, keys, Walk(conn), lambda: (time.monotonic() - start) * 1000 >= HOLD_MS, known_empty
        )

    if not known_empty:
        _warm(conn, keys)
    _write(conn, work, gate)
    return settled[0]


def _unwalked(conn, table, prefix, after, top, span):
    """The keys of `table`'s rows that no pass has walked, as (cursor, keys) a page of `span` rows: once those keys are
    settled, `cursor` is the `after` that goes on from there. Each page is one statement, so no read holds its snapshot
    past `span` rows.

    A whole table is paged by id (`after` 0, then the last id of the page before), so indexes are read side by side in
    the same order and no message or run is opened; by rowid, each wide row was read and looked up at a random place in
    `read_deps`. Past the rows already searched (`after` a rowid), the few new ones are read by rowid. A row written
    meanwhile is queued by its insert trigger, wherever its id falls.

    `read_index` is asked first: a settled row was walked (`settle` writes both in one transaction), nearly every row is
    settled, and its index holds one entry a row where `read_deps` holds one for every node the row touched."""
    missing = (
        f"NOT EXISTS (SELECT 1 FROM read_index i WHERE i.key='{prefix}'||t.id) "
        f"AND NOT EXISTS (SELECT 1 FROM read_deps d WHERE d.key='{prefix}'||t.id)"
    )
    if isinstance(after, int) and after > 0:
        while after < top:
            rows = conn.execute(
                f"SELECT id, {missing}, rowid FROM {table} t WHERE rowid>? AND rowid<=? ORDER BY rowid LIMIT ?",
                (after, top, span),
            ).fetchall()
            after = rows[-1][2] if len(rows) == span else top
            yield after, [prefix + r[0] for r in rows if r[1]]
        return
    past, last = (">", after) if isinstance(after, str) else (">=", "")  # the first page takes an empty id too
    while True:
        rows = conn.execute(
            f"SELECT id, {missing} FROM {table} t WHERE id{past}? ORDER BY id LIMIT ?", (last, span)
        ).fetchall()
        if not rows:
            return
        past, last = ">", rows[-1][0]
        yield last, [prefix + r[0] for r in rows if r[1]]


def sweep(conn, batch=BATCH, span=SPAN, stop=None, gate=None, searched=None):
    """Settle the queued rows, then every message and run no pass has walked yet (a row any pass walked has a node of
    its own in `read_deps`). Each `batch` is walked and written in short write transactions (`_settle_some`), each
    admitted through `gate` (the server's writer queue) when one is given; the search reads `span` rows at a time
    outside the write lock (`_unwalked`). Returns how many rows it walked.

    `searched` ({table: rowid}), kept by the caller between passes, is how far a pass has walked every row. A walked
    row keeps its node, and a row inserted later is queued by its trigger, so the next pass searches only past it
    rather than every row again (about 90 ms per 20,000 rows, each pass). While a whole table is being searched it is
    {table: id} instead, the last id of the last page settled. It moves after every page and is stored every
    SAVE_SECONDS, so a pass that stops, fails or is killed part way is gone on with, not begun again."""

    def stopped():
        return stop is not None and stop.is_set()

    done, saved = 0, time.monotonic()
    while not stopped():
        keys = [r[0] for r in conn.execute("SELECT key FROM read_dirty LIMIT ?", (batch,))]
        if not keys:
            break
        done += _settle_some(conn, keys, gate)
    for table, prefix in TABLES:
        after = (searched or {}).get(table, 0)
        top = conn.execute(f"SELECT coalesce(max(rowid), 0) FROM {table}").fetchone()[0]
        if (isinstance(after, int) and after >= top) or stopped():
            continue
        for cursor, keys in _unwalked(conn, table, prefix, after, top, span):
            while keys:
                if stopped():
                    return done
                settled = _settle_some(conn, keys[:batch], gate, known_empty=True)
                keys, done = keys[settled:], done + settled
            if searched is not None:
                searched[table] = cursor
                if time.monotonic() - saved >= SAVE_SECONDS:
                    _checkpoint(conn, searched, gate)
                    saved = time.monotonic()
            if stopped():
                return done
        if searched is not None:
            searched[table] = top
    return done


def periodic(store, stop, seconds=10, first_wait=60):
    """`sweep` on its own connection beside the server (backend/loops.py), every `seconds`; a failed pass is logged and
    retried on the next. The first pass waits `first_wait` seconds: a server that has just started has every runner
    replaying its queued writes at once, and a pass started then competes with that burst for the CPU and the writer
    lock. `stop` (set on the lifespan's way out) ends a sweep part way."""
    from .loops import Periodic

    return Periodic("read_deps", Settling(store, stop).one_pass, every=seconds, first_wait=first_wait, on_error=_failed)


def _load_searched(conn):
    """How far the last server searched each table (`SEARCHED_KEY`), as `sweep` keeps it, for the tables where that still
    holds: {table: rowid}, or {table: id} for a whole search it left part way.

    A mark is a rowid and the row that had it. `messages` and `attempts` have text keys, so a VACUUM may renumber their
    rowids, and a copy may empty `read_deps` and keep the mark: a mark counts only while its rowid is still that row's
    and that row was walked (it has a node of its own in `read_deps`). Otherwise the table is searched from its first row.
    A search left part way is kept as the id it reached (`past`), which no VACUUM moves: it counts while that row's walk
    is there."""
    if not hasattr(conn, "execute"):
        return {}
    try:
        row = conn.execute("SELECT value FROM registry_metadata WHERE key=?", (SEARCHED_KEY,)).fetchone()
        stored = json.loads(row[0]) if row else {}
    except (sqlite3.Error, ValueError, TypeError):
        return {}
    if not isinstance(stored, dict):
        return {}
    out = {}
    for table, prefix in TABLES:
        kept = stored.get(table)
        past = kept.get("past") if isinstance(kept, dict) else None
        if isinstance(past, str):
            if _walked(conn, prefix + past):
                out[table] = past
            continue
        mark, row_id = (kept.get("rowid"), kept.get("id")) if isinstance(kept, dict) else (None, None)
        if isinstance(mark, bool) or not isinstance(mark, int) or mark <= 0 or not isinstance(row_id, str):
            continue
        found = conn.execute(f"SELECT id FROM {table} WHERE rowid=?", (mark,)).fetchone()
        if found is None or found[0] != row_id:
            continue
        if _walked(conn, prefix + row_id):
            out[table] = mark
    return out


def _walked(conn, key):
    return conn.execute("SELECT 1 FROM read_deps WHERE key=? LIMIT 1", (key,)).fetchone() is not None


def _marks(conn, searched):
    """`searched` as it is kept: each table's last row at or before its rowid (the row at a mark may be deleted, and a
    pass stopped part way ends between rows), or the id a whole search has reached."""
    if not hasattr(conn, "execute"):
        return {}
    out = {}
    for table, _prefix in TABLES:
        reached = searched.get(table, 0)
        if isinstance(reached, str):
            out[table] = {"past": reached}
            continue
        row = conn.execute(
            f"SELECT rowid,id FROM {table} WHERE rowid<=? ORDER BY rowid DESC LIMIT 1", (reached,)
        ).fetchone()
        if row:
            out[table] = {"rowid": row[0], "id": row[1]}
    return out


def _put_marks(conn, marks):
    conn.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (SEARCHED_KEY, json.dumps(marks, sort_keys=True)),
    )


def _checkpoint(conn, searched, gate=None):
    """Store `searched` while a sweep is still under way, in a write of its own on the sweep's connection."""
    try:
        marks = _marks(conn, searched)
        _write(conn, lambda: _put_marks(conn, marks), gate)
    except sqlite3.Error:
        pass  # the next one, or the end of the pass, saves it


def _save_searched(store, marks):
    try:
        with store.transaction() as c:
            _put_marks(c, marks)
    except sqlite3.Error:
        pass  # the next pass that moves saves it; until then a restart searches again


class Settling:
    """What one sweep leaves the next: how far every row was searched, in which database file."""

    def __init__(self, store, stop):
        self.store, self.stop = store, stop
        self.searched, self.file = {}, None

    def one_pass(self):
        with self.store.read() as conn:
            # The pool's identity is (file, age): retire_pool (after every hourly planner statistics refresh) ages the
            # pool on the same file, whose rows stay searched. A restored or replaced file is searched from its first
            # row again. On a fresh start (`self.file is None`), resume from the persisted high-water mark so deploys
            # do not rescan historical rows.
            pool = getattr(conn, "pool_file", None)
            file = pool[0] if isinstance(pool, tuple) else pool
            if self.file is None:
                self.file = file
                self.searched = _load_searched(conn)
            elif file != self.file:
                self.searched, self.file = {}, file
            before = dict(self.searched)
            sweep(conn, stop=self.stop, gate=self.store.writer, searched=self.searched)
            marks = _marks(conn, self.searched) if self.searched != before else None
        if marks:
            _save_searched(self.store, marks)


def _failed(exc):
    import logging

    logging.getLogger("tico.read_deps").error("Settling history reads failed: %s", type(exc).__name__)
