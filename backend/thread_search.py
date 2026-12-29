"""Full-text search over thread messages: SQLite FTS5, kept in step with `messages` by triggers.

A message is indexed while it has text, is not deleted, and is not a carrier (a Tico notice that starts a second
bot's run, `refs.carries`, which no timeline shows). An edit re-indexes it, and a tombstone or a hard delete removes it,
so search never returns text the thread no longer shows. Only the start of a long body is indexed (TEXT_MAX), which
bounds what a write pays for.

Search never decides who may read. The caller passes the visibility of the thread as SQL over a `conversations` row
(alias `cv`), of the message as SQL over a `messages` row (alias `m`), and the full decision on each candidate as
`readable` (threads.readable_sql, threads.message_sql and threads.message_readable, through threads.search). All three
are required, so nothing is searched unfiltered. A hit the viewer may not read is not counted, paged or sent, and a
hidden thread's existence does not show: a page that comes back empty has no `next_cursor`, whatever the hidden rows
hold. Candidates are read in batches until the page fills or SCAN_MAX of them have been decided. `Requests` (a
task search's match in task requests) only narrows: its caller has already applied the task's visibility and
decides each message it uses with threads.message_readable.

Rows are keyed by `message_search_keys.id`, which is the FTS rowid. An update or delete finds its index row through
that key, so no write scans the index.
"""

import array
import bisect
import json
import re

HITS_MAX = 50  # hits in one page
SCAN_BATCH = 200  # candidates read at a time
SCAN_MAX = 2000  # candidates one page decides; a full scan with hits still offers the next page
MATCH_WORDS = 16  # words a query may use; the rest are dropped
TEXT_MAX = 20_000  # characters of a body that are indexed (written into migration 0047's triggers)
EXCERPT_WORDS = 16  # words of text each hit shows
BROAD = 10_000  # index matches past which a task search reads requests task by task (Requests)
REQUEST_BATCH = 200  # tasks whose requests one statement reads, on that path
REQUEST_TASKS = 2_000  # tasks whose requests one search reads on that path, in the order asked
WORD = re.compile(r"\w+")


def ensure(c):
    """Whether the index is there to search: migration 0047 makes it, its key table and its triggers, and fills it from
    the messages a file already has. False on a SQLite built without FTS5 (search then finds nothing)."""
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_search'").fetchone() is not None


def match_expression(query):
    """The query as FTS5: its words, each a prefix match, ANDed. Punctuation and operators never reach MATCH."""
    words = WORD.findall(str(query or "").casefold())[:MATCH_WORDS]
    return " AND ".join(f'"{word}"*' for word in words)


class Requests:
    """Which tasks' requests (a task's first message, hubdb_tasks.REQUEST_REF) hold every word of `query` as a prefix.
    Only narrows: the caller has applied the tasks' visibility and decides each message in full
    (threads.message_readable) before it uses a hit. Nothing is read until `hits` is first asked.

    A query the index matches in at most BROAD messages is joined to the requests in one statement that reads ids alone.
    A broader one keeps the matching index rows as a sorted array of ints and reads the asked tasks' requests a batch at
    a time, so a caller that stops once its page is full reads no more of them, and a common word read in every
    message costs eight bytes a match. The index is read only up to the newest request a batch holds (`_read_to`), so a
    caller that asks for no batch reads BROAD + 1 rows of it. That path reads the requests of at most REQUEST_TASKS
    tasks per search, in the order the caller asks (the palette: open tasks first, in the list's order), so a word in
    most messages but few requests stays bounded; no chat message ever takes a request's place."""

    def __init__(self, c, query):
        self.c, self.query, self.match = c, query, match_expression(query)
        self.loaded = False
        self.found = {}  # task id -> its matching requests' ids, oldest first (narrow queries)
        self.keys = None  # the matching index rows up to `read_to`, ascending (broad queries)
        self.read_to = 0
        self.budget = REQUEST_TASKS

    def _load(self):
        self.loaded = True
        if not self.match or not ensure(self.c):
            return
        # The first BROAD + 1 rows say which path; a broad query reads the rest only as its batches need it.
        rows = self.c.execute(
            "SELECT rowid FROM message_search WHERE message_search MATCH ? ORDER BY rowid", (self.match,)
        )
        keys = array.array("q", (r[0] for r in rows.fetchmany(BROAD + 1)))
        rows.close()
        if len(keys) > BROAD:
            self.keys, self.read_to = keys, keys[-1]
            return
        if not keys:
            return
        found = self.c.execute(
            "SELECT json_extract(m.refs, '$.task'), m.id FROM json_each(?) j "
            "JOIN message_search_keys k ON k.id=j.value JOIN messages m ON m.id=k.message_id "
            "WHERE json_extract(m.refs, '$.request')=1 "
            "AND json_extract(m.refs, '$.task') IS NOT NULL AND m.deleted_at IS NULL ORDER BY m.created_at, m.rowid",
            (json.dumps(keys.tolist()),),
        )
        for task_id, message_id in found:
            self.found.setdefault(str(task_id), []).append(str(message_id))

    def _read_to(self, keys, key):
        """Extend `keys`, the matching index rows of a broad query, as far as `key`: what an earlier batch read is not
        read again."""
        if key > self.read_to:
            keys.extend(
                r[0]
                for r in self.c.execute(
                    "SELECT rowid FROM message_search WHERE message_search MATCH ? AND rowid>? AND rowid<=? "
                    "ORDER BY rowid",
                    (self.match, self.read_to, key),
                )
            )
            self.read_to = key

    def tasks(self):
        """The ids of the tasks whose request matches, or None when the query is broad (each asked task is then read
        alone, in `hits`)."""
        if not self.loaded:
            self._load()
        return None if self.keys is not None else set(self.found)

    def hits(self, task_ids):
        """(task id, [its matching requests' ids, oldest first]) for each of `task_ids` whose request matches, in their
        order; lazy, so the caller reads no further than it takes."""
        for batch in self.hit_batches(task_ids):
            yield from batch

    def hit_batches(self, task_ids):
        """`hits`, a list at a time: on a broad query each list is what one statement read (REQUEST_BATCH asked
        tasks), on a narrow one up to REQUEST_BATCH tasks of the answer already read. A caller reads a list's messages
        together before it checks them one by one, and no statement past the list it stops in runs."""
        if not self.loaded:
            self._load()
        keys = self.keys
        if keys is None:
            found = [(tid, self.found[tid]) for tid in task_ids if tid in self.found]
            for start in range(0, len(found), REQUEST_BATCH):
                yield found[start : start + REQUEST_BATCH]
            return
        for start in range(0, len(task_ids), REQUEST_BATCH):
            part = task_ids[start : start + min(REQUEST_BATCH, self.budget)]
            if not part:
                return
            self.budget -= len(part)
            mine = {}
            # Each task's messages by messages_refs_task, the requests among them kept when the index matched them.
            rows = self.c.execute(
                "SELECT json_extract(m.refs, '$.task'), m.id, k.id FROM json_each(?) j CROSS JOIN messages m "
                "CROSS JOIN message_search_keys k WHERE json_extract(m.refs, '$.task')=j.value AND k.message_id=m.id "
                "AND json_extract(m.refs, '$.request')=1 AND m.deleted_at IS NULL ORDER BY m.created_at, m.rowid",
                (json.dumps(part),),
            ).fetchall()
            self._read_to(keys, max((row[2] for row in rows), default=0))
            for task_id, message_id, key in rows:
                at = bisect.bisect_left(keys, key)
                if at < len(keys) and keys[at] == key:
                    mine.setdefault(str(task_id), []).append(str(message_id))
            batch = [(tid, mine[tid]) for tid in part if tid in mine]
            if batch:
                yield batch


def has_words(body, query):
    """Whether `body` holds each word of `query` past the MATCH_WORDS the index was asked, each as a word's prefix."""
    rest = WORD.findall(str(query or "").casefold())[MATCH_WORDS:]
    if not rest:
        return True
    words = WORD.findall(str(body or "").casefold())
    return all(any(w.startswith(r) for w in words) for r in rest)


def search(c, query, *, thread_sql, message_sql, readable, args=(), limit=20, before=None):
    """The newest visible hits for `query`: {"hits": [...], "next_cursor"}. `thread_sql` and `message_sql` are SQL
    booleans over `cv` and `m` (see the module docstring), `args` their parameters, in order; `readable(message)` decides
    each candidate from its row. `before` is the `next_cursor` of the page before. Each hit: message_id, thread_id,
    title, from_actor, created, excerpt.

    Every batch is read and decided in one snapshot: the caller's, or one opened here (a read, rolled back at the end)
    when the connection has none, so the rows each check reads are read for the whole batch at once (`_prime`)."""
    match = match_expression(query)
    if not match:
        return {"hits": [], "next_cursor": None}
    if c.in_transaction:
        return _search(c, match, thread_sql, message_sql, readable, args, limit, before)
    c.execute("BEGIN")
    try:
        return _search(c, match, thread_sql, message_sql, readable, args, limit, before)
    finally:
        c.rollback()


def _prime(c, rows):
    """Before a batch of candidates is checked one by one: their rooms, and for a message that may name something
    private (not restricted=0) its stored row, ancestry and provenance, read together. Neutral rows only, kept for this
    snapshot (read_cache); each candidate is still decided by `readable`. The batch's own rows carry the join's extra
    columns, so the stored rows are read again rather than seeded from them."""
    from . import task_privacy

    task_privacy.prime_rooms(c, {row["conversation_id"] for row in rows})
    restricted = [row for row in rows if row["restricted"] != 0]
    if restricted:
        task_privacy.prime_messages(c, restricted)


def _search(c, match, thread_sql, message_sql, readable, args, limit, before):
    limit = max(1, min(int(limit or 20), HITS_MAX))
    # The bound and the order are written on the index's own rowid (k.id is the same number) and CROSS JOIN keeps the
    # index outermost, so FTS5 walks its matches newest first and stops once the batch is full. Written on k.id, neither
    # reaches FTS5: every match in all of history is joined, checked and given an excerpt, then sorted, for one batch.
    sql = (
        "SELECT m.*, message_search.rowid AS search_key, cv.subject AS search_title, "
        f"snippet(message_search, 0, '', '', '…', {EXCERPT_WORDS}) AS excerpt "
        "FROM message_search CROSS JOIN message_search_keys k ON k.id=message_search.rowid "
        "CROSS JOIN messages m ON m.id=k.message_id CROSS JOIN conversations cv ON cv.id=m.conversation_id "
        f"WHERE message_search MATCH ? AND ({thread_sql}) AND ({message_sql}) AND message_search.rowid<? "
        "ORDER BY message_search.rowid DESC LIMIT ?"
    )
    if before in (None, ""):
        below = 1 << 62
    else:
        from .store import Problem

        try:
            below = int(str(before).strip())
        except ValueError:
            raise Problem("cursor", "Invalid cursor", 422) from None
        if below < 0 or below > (1 << 63) - 1:
            raise Problem("cursor", "Invalid cursor", 422)
    page, scanned, more, last_key = [], 0, False, None
    while scanned < SCAN_MAX and not more:
        rows = c.execute(sql, (match, *args, below, SCAN_BATCH)).fetchall()
        if rows:
            _prime(c, rows)
        for row in rows:
            below = row["search_key"]
            scanned += 1
            message = dict(row)
            if not readable(message):
                continue
            if len(page) == limit:
                more = True
                break
            last_key = row["search_key"]
            page.append(
                {
                    "message_id": message["id"],
                    "thread_id": message["conversation_id"],
                    "title": message["search_title"],
                    "sender_id": message["sender_id"],
                    "created_at": message["created_at"],
                    "excerpt": message["excerpt"],
                }
            )
        if len(rows) < SCAN_BATCH:
            break
    else:
        more = more or scanned >= SCAN_MAX  # the budget ran out with candidates left: the page after goes on
    return {"hits": page, "next_cursor": str(last_key) if more and page else None}
