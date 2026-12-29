"""Pins, Browse and Catch up (docs/dev/threads-contract.md §10.1).

A reader pins a root for themselves (`thread_pins`, pinned 1) and unpins it for themselves over a manager's pin for
everyone (`conversations.pinned_for_everyone_at`, pinned 0). Their own row wins; without one the pin for everyone counts.

Browse lists the company and team roots a reader may read and is not in yet; following one (PUT .../follow) takes it off
Browse. Catch up lists each root with something new for the reader, and each open Needs attention item, with the new
messages in tree order.

Every row passes the same read check as the sidebar (`threads.readable_sql`, then `thread_readable`), so a thread hidden
from the reader never shows, nor does its existence. Each list is paged and byte-capped.
"""

import base64
import heapq
import itertools
import json
import logging

from . import flight, read_cache, task_privacy, thread_reads, thread_views
from . import threads as T
from .store import H, Problem

BROWSE_LIMIT = 50
CATCH_UP_LIMIT = 20
CATCH_UP_MAX_LIMIT = 50
CATCH_UP_MESSAGES = 20  # an item shows this many new messages; `more` counts the rest
CATCH_UP_THREADS = 1000  # threads of one subtree an item reads its new messages from
CATCH_UP_BODY = 4000  # a shown message's text is cut here (`clipped`); the thread has it whole
CATCH_UP_CLIP = 500  # a message too big for what is left of the page goes without refs, its text cut here
CATCH_UP_READS = 5  # batches of candidate messages one item reads whole, at most
CATCH_UP_HIDDEN = 2000  # messages that can hide, read whole in one walk to prove each root has a new one to show
CATCH_UP_COUNTED = 2000  # messages that can hide, read whole to count the new messages of the items one load shows
RAISER_TRIES = 20  # a root's newest new messages read for who raised it: this many of a person's, this many of others'
COUNT_ROUNDS = 4  # rounds `_count_exact` shares CATCH_UP_COUNTED over, at most
CATCH_UP_SCAN = 1000  # roots one Catch up looks at, over all its pages
CATCH_UP_BATCH = 100  # roots read and checked together
CATCH_UP_SHOWN = 99  # `count` stops here (the sidebar badge)
ATTENTION_SCAN = 500  # roots with open mentions and asks read for one Catch up, the newest first
ATTENTION_EACH = CATCH_UP_MESSAGES  # open mentions and asks read of one root, the newest first: what its card shows
EVERYONE_REFUSED = ("home", "shared", "task", "meeting")
log = logging.getLogger(__name__)


# ----------------------------------------------------------------------------- shared SQL
def _audience():
    return "COALESCE(r.audience,'participants')"


def _in(names_sql):
    """The reader is in root `r`: its starter, a member (or in a member group), following it or any thread under it,
    one of its participants (on non-task threads), or the task's owner or requester (on a task's own thread, where
    legacy `participants` entries can otherwise hold someone a bot once addressed who is not a party to the task).
    `:me` is the reader. Their memberships, follows and tasks are each a list built once a statement from the index by
    actor, never a lookup a root: a statement tests thousands of roots, and a task's row is a wide one to read."""
    return (
        f"(r.owner_id=:me OR r.id IN (SELECT im.thread_id FROM thread_members im WHERE im.actor IN "
        f"({names_sql})) OR r.id IN (SELECT COALESCE(s.root_id,s.id) FROM thread_followers f JOIN conversations s ON "
        f"s.id=f.thread_id WHERE f.actor=:me AND f.following=1 AND {T._SUBTREE_OPEN}) OR "
        f"({_audience()}<>'task' AND EXISTS (SELECT 1 FROM {T._PARTICIPANTS.format(r='r')} WHERE value=:me)) OR "
        f"({_audience()}='task' AND r.task_id IS NOT NULL AND "
        "(r.task_id IN (SELECT pt.id FROM tasks pt WHERE pt.owner_id=:me) OR "
        "r.task_id IN (SELECT pt.id FROM tasks pt WHERE pt.requester_id=:me))))"
    )


PINNED_SQL = (
    "(r.id IN (SELECT p.thread_id FROM thread_pins p WHERE p.actor=:me AND p.pinned=1) OR "
    "(r.pinned_for_everyone_at IS NOT NULL AND "
    "r.id NOT IN (SELECT p.thread_id FROM thread_pins p WHERE p.actor=:me AND p.pinned=0)))"
)


DM_MATCH_AUDIENCES = f"{_audience()} IN ('company','team','members','personal','participants')"
OPEN_ROOT = "r.parent_id IS NULL AND r.archived_at IS NULL AND r.closed_at IS NULL"
# The open roots a thread list can hold, read from the index of exactly these (migration
# 20261118222618_open_thread_titles): a few hundred roots, not every task thread. Its terms
# are the index's WHERE, so a query naming the index must AND them in.
OPEN_THREADS = f"{OPEN_ROOT} AND {DM_MATCH_AUDIENCES}"
OPEN_THREADS_FROM = "conversations r INDEXED BY conversations_open_thread_titles"


def root_open(c, v, within=None, args=None):
    """The roots Browse and Catch up list for this reader: not archived or closed, and not hidden for a
    finished task (T.task_open_sql, which a post the reader reads brings back). `within` (SQL over `r`, with `args`) is
    the rest of the caller's filter, or a looser one: only the finished-task roots it admits have their posts checked
    (T.revived_within), so a query that can return no task thread checks none. Without it, every finished task's."""
    return f"{OPEN_ROOT} AND {task_open(c, v, within, args)}"


def task_open(c, v, within=None, args=None, source="conversations r", per_row=False):
    """root_open's task half alone (`within` and `args` as there; `source` the FROM its revival check reads), for a
    query that puts it after its cheaper terms: SQLite tests a WHERE's correlated subqueries in the order written.
    `per_row`: T.task_open_sql's, for a query that reaches the check for few rows."""
    revived = T.revived_roots(c, v) if within is None else T.revived_within(c, v, within, args, source=source)
    return T.task_open_sql(c, v, "r", revived, per_row=per_row)


ACTIVITY = (
    f"COALESCE((SELECT MAX(s.last_seq) FROM conversations s WHERE s.root_id=r.id AND {T._SUBTREE_OPEN}),r.last_seq,0)"
)


def _names(v, c):
    names = v.member_names(c)
    return {f"name{i}": name for i, name in enumerate(names)}, ",".join(f":name{i}" for i in range(len(names)))


def _encode(position):
    return base64.urlsafe_b64encode(json.dumps(position, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode(cursor, size):
    if not cursor:
        return None
    try:
        raw = base64.urlsafe_b64decode(str(cursor) + "=" * (-len(str(cursor)) % 4))
        position = json.loads(raw)
    except (ValueError, TypeError):
        raise Problem("cursor", "Unknown cursor", 422) from None
    if not isinstance(position, list) or len(position) != size:
        raise Problem("cursor", "Unknown cursor", 422)
    return position


def _limit(limit, default, most):
    try:
        return max(1, min(int(limit or default), most))
    except (TypeError, ValueError):
        raise Problem("limit", "limit is a number", 422) from None


def _viewer(v):
    return T.viewer(None, v) if not isinstance(v, T.Viewer) else v


def _fits(rows, budget):
    """The rows that fit `budget` bytes, in order, and whether any were left out. The first row always goes, so a page
    over the budget still moves its cursor on."""
    out = []
    for row in rows:
        budget -= len(json.dumps(row, default=str))
        if budget < 0 and out:
            return out, True
        out.append(row)
    return out, False


def _views(c, v, rows):
    """Each root row as a list shows it: its whole subtree's unread and activity, its DM title, the reader's pin."""
    ids = [r["id"] for r in rows]
    if v._members is None:
        v._members = {}
    v._members.update(T._prefetch_members(c, v, ids))
    if not (v.is_person and v.admin(c)):  # an admin manages every thread without the owner check
        T.prime_owners(c, v, rows)
    summaries = T.subtree_summaries(c, v, ids)
    followers = T._followers_of(c, v, ids)
    dms = T.dm_with(c, v, rows)
    pins = T.pin_rows(c, v.actor, ids)
    calls = T.live_calls(c, ids)
    from . import rooms

    # The untitled Assistant threads' first messages, which name them (`view`), read together.
    untitled = [
        r["id"]
        for r in rows
        if r.get("scope") == rooms.PERSONAL
        and r.get("room_key") == rooms.ASSISTANT_ROOM
        and not r.get("subject")
        and not r.get("parent_id")
    ]
    firsts = T.first_bodies(c, untitled)
    _prime_names(c, v, rows)
    out = {}
    for r in rows:
        summary = summaries.get(r["id"]) or {"unread": 0, "activity": False}
        item = T.view(
            c,
            v,
            r,
            summary=summary,
            dm=dms.get(r["id"]),
            follower=followers.get(r["id"], {}),
            pins=pins,
            calls=calls,
            firsts=firsts,
        )
        if summary.get("last_message_at"):
            item["last_message_at"] = summary["last_message_at"]
        item["activity_seq"] = int(summary.get("activity_seq") or r.get("last_seq") or 0)
        out[r["id"]] = item
    return out


# ----------------------------------------------------------------------------- pins
def _pin_root(c, principal, thread_id):
    actor, v, row = T._require_thread(c, principal, thread_id)
    if row.get("parent_id"):
        raise Problem("pin_root", "Only a root thread is pinned: pin the thread it is under", 422)
    return actor, v, row


def _pin_audit(c, actor, root_id, before, after, action):
    T._event(c, actor, action, root_id, {"pinned": after})
    T._audit(c, actor, "thread:" + root_id, {"pinned": before}, {"pinned": after})


def pin(c, principal, thread_id):
    """Pin a root thread for the caller. Reading it is enough; a thread they may not read is a 404."""
    actor, v, row = _pin_root(c, principal, thread_id)
    own = T.pin_rows(c, actor, [row["id"]]).get(row["id"])
    before = T.pinned(row.get("pinned_for_everyone_at"), own)
    now = T._now()
    c.execute(
        "INSERT INTO thread_pins(id,thread_id,actor,pinned,created_at,updated_at) VALUES(?,?,?,1,?,?) "
        "ON CONFLICT(thread_id,actor) DO UPDATE SET pinned=1, updated_at=excluded.updated_at",
        (T._new_id(), row["id"], actor, now, now),
    )
    _pin_audit(c, actor, row["id"], before, True, "thread.pinned")
    return T.view(c, principal, T.thread_row(c, row["id"]))


def unpin(c, principal, thread_id):
    """Unpin a root thread for the caller: over a pin for everyone, a row that unpins it for them alone."""
    actor, v, row = _pin_root(c, principal, thread_id)
    own = T.pin_rows(c, actor, [row["id"]]).get(row["id"])
    before = T.pinned(row.get("pinned_for_everyone_at"), own)
    now = T._now()
    if row.get("pinned_for_everyone_at"):
        c.execute(
            "INSERT INTO thread_pins(id,thread_id,actor,pinned,created_at,updated_at) VALUES(?,?,?,0,?,?) "
            "ON CONFLICT(thread_id,actor) DO UPDATE SET pinned=0, updated_at=excluded.updated_at",
            (T._new_id(), row["id"], actor, now, now),
        )
    else:
        c.execute("DELETE FROM thread_pins WHERE thread_id=? AND actor=?", (row["id"], actor))
    _pin_audit(c, actor, row["id"], before, False, "thread.unpinned")
    return T.view(c, principal, T.thread_row(c, row["id"]))


def set_pinned_for_everyone(c, principal, thread_id, value):
    """Pin a root for everyone who reads it, or take that pin off: a manager's call (as a rename is). Never on a 1:1 DM,
    a Home, a task's thread or a meeting. Taking it off drops the rows that unpinned it for one reader."""
    actor, v, row = _pin_root(c, principal, thread_id)
    if v is not None and not T.can_manage(c, v, row):
        raise Problem("forbidden", "Only the thread's owner or an admin pins it for everyone", 403)
    audience = T.audience_of(row)
    if audience in EVERYONE_REFUSED or (
        audience in ("personal", "participants") and len([a for a in T._dm_members(c, row) if a != actor]) < 2
    ):
        raise Problem("pin_everyone", "Only a thread or a group DM is pinned for everyone", 422)
    before = bool(row.get("pinned_for_everyone_at"))
    value = bool(value)
    if value != before:
        now = T._now()
        c.execute(
            "UPDATE conversations SET pinned_for_everyone_at=?, updated_at=? WHERE id=?",
            (now if value else None, now, row["id"]),
        )
        if not value:
            c.execute("DELETE FROM thread_pins WHERE thread_id=? AND pinned=0", (row["id"],))
    T._event(c, actor, "thread.pinned_for_everyone", row["id"], {"pinned_for_everyone": value})
    T._audit(c, actor, "thread:" + row["id"], {"pinned_for_everyone": before}, {"pinned_for_everyone": value})
    return T.view(c, principal, T.thread_row(c, row["id"]))


def _prime_names(c, v, rows):
    """Read together the names `T._name` gives these rows one at a time: each untitled root's members, or its owner for
    a Home, so naming them reads no bot or person again (names.lookup keeps them for the snapshot). A row named by its
    title or task needs neither; one missed here is still named, by its own read."""
    from . import names

    untitled = [r for r in rows if not r.get("subject") and not r.get("task_id")]
    homes = [r for r in untitled if T.audience_of(r) in T.HOME_AUDIENCES]
    others = [r for r in untitled if T.audience_of(r) not in T.HOME_AUDIENCES]
    members = T._member_rows(c, v, [r["id"] for r in others])
    actors = {a for r in homes if (a := T.home_owner(r))}
    actors.update(a for r in others for a in T._dm_members(c, r, members[r["id"]]))
    if actors:
        names.lookup(c, sorted(actors))


# ----------------------------------------------------------------------------- browse
def _browse_where(c, v, marks):
    """(FROM, WHERE terms) for Browse: open company and team roots the reader may read and is not in (`marks`: their
    member names). Those are open-thread index rows (its audiences hold both), so they are read from it, a few hundred,
    not every root, and only its finished-task roots have their posts checked, last."""
    base = [OPEN_THREADS, f"{_audience()} IN ('company','team')"]
    open_task = task_open(c, v, " AND ".join(base), source=OPEN_THREADS_FROM)
    return OPEN_THREADS_FROM, [*base, T.readable_sql(c, v, "r"), f"NOT {_in(marks)}", open_task]


def browse(c, v, *, q=None, cursor=None, limit=BROWSE_LIMIT):
    """Company and team roots the reader may read and is not in, newest activity first; `q` matches the title. Each row
    is the thread view and its `member_count` (its members and followers). Following one takes it off this list."""
    v = _viewer(v)
    limit = _limit(limit, BROWSE_LIMIT, T.MAX_PAGE)
    after = _decode(cursor, 2)
    extra, marks = _names(v, c)
    args = {"me": v.actor, **extra}
    source, where = _browse_where(c, v, marks)
    text = str(q or "").strip()
    if text:
        args["q"] = "%" + text.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("lower(COALESCE(r.subject,'')) LIKE :q ESCAPE '\\'")
    rows, position, fetch = [], after, limit + 20
    more = False
    v._members = {}
    try:
        while True:
            cond, at = "", {}
            if position:
                cond = " WHERE activity<:at_seq OR (activity=:at_seq AND id<:at_id)"
                at = {"at_seq": int(position[0]), "at_id": str(position[1])}
            page = c.execute(
                f"SELECT * FROM (SELECT r.*, {ACTIVITY} AS activity FROM {source} WHERE "
                f"{' AND '.join(where)}){cond} ORDER BY activity DESC, id DESC LIMIT :fetch",
                {**args, **at, "fetch": fetch},
            )
            found = [row for r in page if (row := T.thread_row(c, dict(r))) is not None]
            if found:
                ids = [r["id"] for r in found]
                T.prime_members(c, v, ids, roots=ids)
                task_privacy.prime_rooms(c, ids)
            for r in found:
                position = [r["activity"], r["id"]]
                if not T.thread_readable(c, v, r):
                    continue
                if len(rows) >= limit:
                    more = True
                    break
                rows.append(r)
            if more or len(found) < fetch:
                break
        counts = _member_counts(c, [r["id"] for r in rows])
        shown = _views(c, v, rows)
    finally:
        v._members = None
    items, cut = _fits(
        [{**shown[r["id"]], "member_count": counts.get(r["id"], 0)} for r in rows], T.MAX_PAGE_BYTES // 2
    )
    last = rows[len(items) - 1] if items else None
    return {
        "threads": items,
        "next_cursor": _encode([last["activity"], last["id"]]) if (more or cut) and last else None,
    }


def archived(c, v, *, cursor=None, limit=None):
    """The roots the reader archived and may still manage (only a manager can unarchive), newest activity first: Browse
    threads' Archived view, in pages. A deleted thread is not listed. Each row is the thread view, as a list shows it.
    The page is filled from the rows that pass the read and manage checks, so a reader with many archived threads they
    cannot manage still gets a full page and the cursor reaches the rest."""
    v = _viewer(v)
    limit = _limit(limit, BROWSE_LIMIT, T.MAX_PAGE)
    after = _decode(cursor, 2)
    args = {"me": v.actor, **{f"name{i}": n for i, n in enumerate(v.member_names(c))}}
    from . import rooms

    where = [
        "r.parent_id IS NULL",
        "r.archived_at IS NOT NULL",
        "r.deleted_at IS NULL",
        f"NOT {rooms.side_assistant_sql('r.id')}",  # archived Assistant threads list at GET /api/v2/assistant/threads
        T.readable_sql(c, v, "r"),
    ]
    rows, position, fetch = [], after, limit + 20
    more = False
    v._members = {}
    try:
        while True:
            cond, at = "", {}
            if position:
                cond = " WHERE activity<:at_seq OR (activity=:at_seq AND id<:at_id)"
                at = {"at_seq": int(position[0]), "at_id": str(position[1])}
            page = c.execute(
                f"SELECT * FROM (SELECT r.*, {ACTIVITY} AS activity FROM conversations r WHERE {' AND '.join(where)})"
                f"{cond} ORDER BY activity DESC, id DESC LIMIT :fetch",
                {**args, **at, "fetch": fetch},
            )
            found = [row for r in page if (row := T.thread_row(c, dict(r))) is not None]
            if found:
                ids = [r["id"] for r in found]
                T.prime_members(c, v, ids, roots=ids)
                task_privacy.prime_rooms(c, ids)
                if not (v.is_person and v.admin(c)):
                    T.prime_owners(c, v, found)
            for r in found:
                position = [r["activity"], r["id"]]
                if not (T.thread_readable(c, v, r) and T.can_manage(c, v, r)):
                    continue
                if len(rows) >= limit:
                    more = True
                    break
                rows.append(r)
            if more or len(found) < fetch:
                break
        shown = _views(c, v, rows)
    finally:
        v._members = None
    items, cut = _fits([shown[r["id"]] for r in rows], T.MAX_PAGE_BYTES // 2)
    last = rows[len(items) - 1] if items else None
    return {
        "threads": items,
        "next_cursor": _encode([last["activity"], last["id"]]) if (more or cut) and last else None,
    }


def assistant_threads(c, v, *, archived=False, cursor=None, limit=None):
    """The reader's own Assistant threads (rooms.ASSISTANT_ROOM), open or `archived`, newest activity first, in pages:
    each row the thread view as a list shows it. A deleted or closed one is not listed. Main (rooms.main_assistant_room)
    is never archived."""
    from . import rooms

    v = _viewer(v)
    limit = _limit(limit, BROWSE_LIMIT, T.MAX_PAGE)
    after = _decode(cursor, 2)
    cond, at = "", {}
    if after:
        if not isinstance(after[0], int) or isinstance(after[0], bool) or not isinstance(after[1], str):
            raise Problem("cursor", "Unknown cursor", 422)
        cond = " WHERE activity<:at_seq OR (activity=:at_seq AND id<:at_id)"
        at = {"at_seq": after[0], "at_id": after[1]}
    found = [
        T.thread_row(c, dict(r))
        for r in c.execute(
            f"SELECT * FROM (SELECT r.*, {ACTIVITY} AS activity FROM conversations r WHERE r.scope='personal' "
            "AND r.owner_id=:me AND r.room_key=:key AND r.closed_at IS NULL AND r.deleted_at IS NULL "
            f"AND r.parent_id IS NULL AND r.archived_at IS {'NOT ' if archived else ''}NULL)"
            f"{cond} ORDER BY activity DESC, id DESC LIMIT :fetch",
            {"me": v.actor, "key": rooms.ASSISTANT_ROOM, **at, "fetch": limit + 1},
        )
    ]
    rows = found[:limit]
    v._members = {}
    try:
        shown = _views(c, v, rows)
    finally:
        v._members = None
    items, cut = _fits([shown[r["id"]] for r in rows], T.MAX_PAGE_BYTES // 2)
    last = rows[len(items) - 1] if items else None
    return {
        "threads": items,
        "next_cursor": _encode([last["activity"], last["id"]]) if (len(found) > limit or cut) and last else None,
    }


def _member_counts(c, ids):
    """{root id: how many teammates are in it}: its members and its followers, each once."""
    out = {}
    for part in H.chunks(list(ids)):
        marks = ",".join("?" * len(part))
        for r in c.execute(
            f"SELECT thread_id, COUNT(DISTINCT actor) FROM (SELECT thread_id, actor FROM thread_members "
            f"WHERE thread_id IN ({marks}) UNION SELECT thread_id, actor FROM thread_followers WHERE "
            f"following=1 AND thread_id IN ({marks})) GROUP BY thread_id",
            (*part, *part),
        ):
            out[r[0]] = int(r[1])
    return out


# ----------------------------------------------------------------------------- catch up
# A message the per-message check passes as it stands, without reading it whole: not restricted, no old Home history.
# Any other, and every message of a migrated Home's thread (`threads._legacy_homes`), is read whole for the check.
PLAIN = "(m.restricted=0 AND m.legacy_audience IS NULL)"


def _readable_ids(c, v, light):
    """The ids of these message rows ({"id", "conversation_id", "plain"}, their threads already checked) the reader may
    read: a plain one passes as it is; any other is read whole for the per-message check."""
    legacy = T._legacy_homes(c)
    out, whole = set(), []
    for m in light:
        (out.add if m["plain"] and m["conversation_id"] not in legacy else whole.append)(m["id"])
    rows = [
        dict(r)
        for part in H.chunks(whole)
        for r in c.execute(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(part))})", part)
    ]
    _prime(c, rows)
    out.update(r["id"] for r in rows if T.message_readable(c, v, r, thread_checked=True))
    return out


def _prime(c, rows):
    """Before the per-message check of these stored rows: their lookups, reply chains, refs and runs read together
    (threads.prime_checks), and each room's conversation and meeting provenance, so a reader with hundreds of bot
    replies waiting costs a fixed number of statements."""
    if not rows:
        return
    from . import task_privacy

    T.prime_checks(c, rows)
    rooms = {r["conversation_id"] for r in rows}
    # A message on a task's thread is about that task (H.message_task_id): its parties row is read here for every
    # room together, not once per message by the check.
    convs = H.conversation_rows(c, rooms)
    task_privacy._task_rows(c, {cv["task_id"] for cv in convs.values() if cv["task_id"]})
    if read_cache.cache(c) is not None:  # each room's meeting provenance, kept only while this snapshot's cache lives
        task_privacy.meeting_sources(c).prime_conversations(rooms)


def _readable_rows(c, v, rows, seen):
    """These message rows ({"id", "conversation_id", "plain", ...}) whose thread and message the reader may read.
    `seen` ({message id: readable}) holds the answers already given in this snapshot, to this reader: a message that
    another of `_flags`' reads found too is not checked again."""
    todo = list({r["id"]: r for r in rows if r["id"] not in seen}.values())
    task_privacy.prime_rooms(c, {r["conversation_id"] for r in todo})  # each room's checks read together, not per room
    found, _ = T.read_threads(c, v, [r["conversation_id"] for r in todo])
    threads_ok = [
        r
        for r in todo
        if found.get(r["conversation_id"]) is not None and T.thread_readable(c, v, found[r["conversation_id"]])
    ]
    ok = _readable_ids(c, v, threads_ok)
    seen.update((r["id"], r["id"] in ok) for r in todo)
    return [r for r in rows if seen[r["id"]]]


def _first_readable(c, v, queues, seen):
    """{key: its readable rows in the round that found one} of `queues` ({key: message rows, as `_readable_rows` takes
    them}), for a caller that asks only for the first the reader may read: each queue is checked in order, in rounds of
    1, 4, 16, ... rows, until one passes or none is left. Most first rows pass, so a root with twenty new messages costs
    one check, not twenty. A key with no readable row is left out."""
    found, waiting, low, size = {}, {key: rows for key, rows in queues.items() if rows}, 0, 1
    while waiting:
        window = {key: rows[low : low + size] for key, rows in waiting.items()}
        ok = {r["id"] for r in _readable_rows(c, v, [r for rows in window.values() for r in rows], seen)}
        for key, rows in window.items():
            if passed := [r for r in rows if r["id"] in ok]:
                found[key] = passed
        low, size = low + size, size * 4
        waiting = {key: rows for key, rows in waiting.items() if key not in found and len(rows) > low}
    return found


def _unsettled(rows, settled):
    """`rows` less those of the roots `settled(root ids)` names, or all of them without it (`_flags`)."""
    if settled is None or not rows:
        return rows
    out = settled({str(r["root"]) for r in rows})
    return [r for r in rows if str(r["root"]) not in out]


def _by_root(rows):
    """{root id: these rows of it, in their order}."""
    out = {}
    for r in rows:
        out.setdefault(str(r["root"]), []).append(r)
    return out


def _bot_home(cv):
    """SQL: the root of thread `cv` is a bot's Home that is not the reader's (`:me` or the first `?` it is given)."""
    return (
        f"EXISTS (SELECT 1 FROM conversations hr WHERE hr.id=COALESCE({cv}.root_id,{cv}.id) "
        f"AND hr.audience IN ('home','shared') AND hr.owner_id LIKE 'bot:%')"
    )


# A reply to a message of the recipient's in the same thread root, as threads._replied_author reads it: the reply target's
# sender decides, not the delivery's winning reason (a reply that also addresses the person may keep another reason, since
# threads.plan ranks the reasons). A Tico message is read as the message it carries. Over a delivery `d`, its message `m`
# and that message's conversation `cv`.
REPLIED_TO_RECIPIENT = (
    "(EXISTS (SELECT 1 FROM messages p JOIN conversations pc ON pc.id=p.conversation_id "
    "WHERE p.id=m.in_reply_to AND p.sender_id=d.recipient AND COALESCE(pc.root_id,pc.id)=COALESCE(cv.root_id,cv.id)) "
    "OR EXISTS (SELECT 1 FROM messages p JOIN messages k ON k.id=json_extract(CASE WHEN json_valid(p.refs) THEN p.refs END,'$.carries') "
    "JOIN conversations kc ON kc.id=k.conversation_id "
    f"WHERE p.id=m.in_reply_to AND p.sender_id='{H.TICO_ACTOR}' AND k.sender_id=d.recipient "
    "AND COALESCE(kc.root_id,kc.id)=COALESCE(cv.root_id,cv.id)))"
)

# What waits on the reader until they post after it, for the Inbox and the threads sidebar: an @ of them, a reply to a
# message of theirs, an ask, or a person's assignment. A message only written to them (`to_actor`, delivery reason
# `addressed`) is unread until read, no more.
OPEN_FOR_READER = (
    "(m.kind='ask' OR d.reason IN ('mention','reply') OR (m.sender_id LIKE 'human:%' AND d.reason IN ('ask','assign')) "
    f"OR {REPLIED_TO_RECIPIENT})"
)


# The terms of the partial index message_deliveries_addressed over a delivery `d`, as SQLite needs them written to use it:
# a reader's follower deliveries, many times these, are then never read.
ADDRESSED = "d.reason IN ('mention','ask','assign','addressed','reply') AND d.state IN ('pending','delivered','read')"


def newest_roots(found_sql):
    """SQL over `found_sql` (rows with `id`, `root` and `created_at`): its rows of the roots with the newest rows, at
    most `?` roots, and of each root its newest `?` rows, newest first. One busy root then takes one place of the cap,
    never every place. Materialized: both readers of `found` share one run of it, which SQLite would otherwise do twice."""
    return (
        f"WITH found AS MATERIALIZED ({found_sql}), roots AS (SELECT root FROM found GROUP BY root "
        "ORDER BY MAX(created_at) DESC, root DESC LIMIT ?) SELECT * FROM (SELECT f.*, ROW_NUMBER() OVER "
        "(PARTITION BY f.root ORDER BY f.created_at DESC, f.id DESC) AS k FROM found f "
        "WHERE f.root IN (SELECT root FROM roots)) WHERE k<=? ORDER BY created_at DESC, id DESC"
    )


def _flags(c, v, include_held=True, stats=None, open_only=False, settled=None):
    """({root id: [message ids]}, {root ids}, {root id: count}): `_waiting`'s two, with the roots a new message past the
    reader's mark names them in added to the first, with no ids (`_mentioned`); and the bots' Homes with a reply or
    mention for them past their mark (`_home_replies`). A bot's reply in its own Home is not an open item: it counts
    while unread, so reading it clears it. `settled(root ids)`, when given, is those the caller leaves out whatever is
    in them: none of their messages is checked."""
    seen = {}
    mentions, held = _waiting(c, v, seen, include_held, stats, open_only, settled)
    for root in _mentioned(c, v, seen, mentions, settled):
        mentions[root] = []
    return mentions, held, _home_replies(c, v, seen, settled)


def addressed_found(extra=""):
    return (
        f"SELECT m.id, m.conversation_id, {PLAIN} AS plain, COALESCE(cv.root_id,cv.id) AS root, m.created_at, m.sender_id{extra} "
        "FROM message_deliveries d INDEXED BY message_deliveries_addressed_cover CROSS JOIN messages m ON m.id=d.message_id "
        "CROSS JOIN conversations cv ON cv.id=m.conversation_id "
        f"WHERE d.recipient=? AND {ADDRESSED} AND m.sender_id<>? "
        f"AND {H.delivery_counts_sql('m', 'd.recipient', 'd.reason')} "
        "AND m.deleted_at IS NULL AND m.superseded_at IS NULL AND cv.closed_at IS NULL AND cv.archived_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM messages r WHERE r.conversation_id=m.conversation_id AND r.sender_id=? "
        "AND r.created_at>m.created_at AND r.deleted_at IS NULL) AND "
    )


WAITING_THREAD = (
    "cv.task_id IS NULL AND (m.kind<>'ask' OR m.answered_by_id IS NULL) "
    f"AND NOT (d.reason='reply' AND m.sender_id LIKE 'bot:%' AND {_bot_home('cv')}) "
    "AND (m.sender_id LIKE 'human:%' OR m.kind='ask' OR d.reason IN ('mention','reply'))"
)
WAITING_TASK = f"cv.task_id IS NOT NULL AND (d.reason IN ('reply','mention') OR {REPLIED_TO_RECIPIENT})"


def inbox_deliveries(c, me):
    """The Inbox and sidebar need both sets. Read the viewer's addressed deliveries once, keeping each set's
    predicate, root cap and per-root cap separate. Only these unchecked rows are shared within the snapshot."""
    from . import inbox_threads

    def build():
        found = addressed_found(", cv.task_id IS NOT NULL AS on_task")
        ordinary = newest_roots("SELECT * FROM addressed WHERE on_task=0")
        tasks = newest_roots("SELECT * FROM addressed WHERE on_task=1")
        sql = (
            f"WITH addressed AS MATERIALIZED ({found}(({WAITING_THREAD} AND {OPEN_FOR_READER}) OR ({WAITING_TASK}))) "
            f"SELECT * FROM ({ordinary}) UNION ALL SELECT * FROM ({tasks}) ORDER BY created_at DESC, id DESC"
        )
        args = (me, me, me, ATTENTION_SCAN, ATTENTION_EACH, inbox_threads.TASK_MENTIONS, ATTENTION_EACH)
        groups = ([], [])
        for row in c.execute(sql, args):
            item = dict(row)
            groups[item.pop("on_task")].append(item)
        return groups

    key = ("rail.inbox_deliveries", me, ATTENTION_SCAN, ATTENTION_EACH, inbox_threads.TASK_MENTIONS)
    return read_cache.value(c, key, build, shared=True)


def _waiting(c, v, seen, include_held=True, stats=None, open_only=False, settled=None):
    """({root id: [message ids]}, {root ids}): the roots that mention the reader, with their open mentions' and asks'
    messages (Catch up's own rule, OPEN_FOR_READER; ids only, the ATTENTION_SCAN roots with the newest, ATTENTION_EACH
    of each); and the roots of writes held for their review (none with `include_held` False: the Inbox lists a held
    write once, in its Tasks lane). Every message passes the thread and the per-message check (`seen`, as
    `_readable_rows`); only one that can hide is read whole. `stats`, when given, gets `capped`: whether the roots read
    reached ATTENTION_SCAN. `open_only` keeps only what waits on the reader until they post (OPEN_FOR_READER): the Inbox
    and the threads sidebar read a message only written to them as unread until read, where Catch up lists it with its
    mentions. `settled`, as `_flags`."""
    from . import org_rule_check

    me = v.actor
    if open_only and read_cache.cache(c) is not None:
        rows, _ = inbox_deliveries(c, me)
    else:
        found = addressed_found() + WAITING_THREAD + (f" AND {OPEN_FOR_READER}" if open_only else "")
        rows = [dict(r) for r in c.execute(newest_roots(found), (me, me, me, ATTENTION_SCAN, ATTENTION_EACH))]
    if stats is not None:
        stats["capped"] = len({r["root"] for r in rows}) >= ATTENTION_SCAN
    mentions = {}
    for r in _readable_rows(c, v, _unsettled(rows, settled), seen):
        mentions.setdefault(r["root"], []).append(r["id"])
    held = set()
    # Only a held native post or edit has a place in a thread (`held_thread`), so only those are read: the reader's
    # own candidates, through an index, the oldest ATTENTION_SCAN (org_rule_check.held_for).
    holds = org_rule_check.held_messages(c, v, ATTENTION_SCAN, ("threads", "threads_edit")) if include_held else []
    if holds:
        places = {
            r[0]
            for r in c.execute(
                "SELECT COALESCE(NULLIF(json_extract(h.payload,'$.replay.thread_id'),''), m.conversation_id) "
                "FROM org_rule_holds h LEFT JOIN messages m ON m.id=json_extract(h.payload,'$.replay.message_id') "
                "AND m.deleted_at IS NULL "
                "WHERE h.id IN (SELECT value FROM json_each(?)) AND h.operation IN ('threads','threads_edit')",
                (json.dumps([h["id"] for h in holds]),),
            )
            if r[0]
        }
        rows, _ = T.read_threads(c, v, places)
        task_privacy.prime_rooms(c, places)
        held.update(row.get("root_id") or row["id"] for row in rows.values() if T.thread_readable(c, v, row))
    return mentions, held


def _named_past_mark(c, v):
    """(the messages past the reader's mark that name them, those in a bot's Home that is not theirs and reply to them or
    name them), as light rows ({"id", "conversation_id", "plain", "root"}), at most ATTENTION_SCAN of each: `_mentioned`
    and `_home_replies` ask of the same deliveries, so they are walked once a snapshot. A message names the reader by a
    mention, an ask or an assignment."""
    return read_cache.value(c, ("rail.named_past_mark", v.actor), lambda: _read_named(c, v), shared=True)


def _read_named(c, v):
    mark = T._subtree_mark(c, v)
    named, homes = [], []
    for r in c.execute(
        f"SELECT m.id, m.conversation_id, {PLAIN} AS plain, COALESCE(s.root_id,s.id) AS root, d.reason, "
        f"{_bot_home('s')} AS bot_home FROM message_deliveries d INDEXED BY message_deliveries_addressed "
        "CROSS JOIN messages m ON m.id=d.message_id "
        "CROSS JOIN conversations s ON s.id=m.conversation_id LEFT JOIN thread_followers f ON f.thread_id=s.id AND "
        f"f.actor=d.recipient WHERE d.recipient=? AND {ADDRESSED} AND d.reason<>'addressed' "
        f"AND m.seq>{mark} AND m.sender_id<>? AND m.deleted_at IS NULL AND {T._SUBTREE_OPEN} "
        f"AND {H.delivery_counts_sql('m', 'd.recipient', 'd.reason')}",
        (v.actor, v.actor),
    ):
        row = {k: r[k] for k in ("id", "conversation_id", "plain", "root")}
        if r["reason"] != "reply" and len(named) < ATTENTION_SCAN:
            named.append(row)
        if r["bot_home"] and len(homes) < ATTENTION_SCAN:
            homes.append(row)
        if len(named) >= ATTENTION_SCAN and len(homes) >= ATTENTION_SCAN:
            break
    return named, homes


def _home_replies(c, v, seen, settled=None):
    """{root id: how many}: the bots' Homes (not the reader's) holding messages past the reader's mark that reply to them
    (`in_reply_to` one of their messages: delivery reason `reply`) or mention, ask or assign them, each through the thread
    and per-message check (`seen`, as `_readable_rows`). Only these count in a bot's Home: its unprompted posts are
    Updates. At most ATTENTION_SCAN."""
    out = {}
    for r in _readable_rows(c, v, _unsettled(_named_past_mark(c, v)[1], settled), seen):
        out[r["root"]] = out.get(r["root"], 0) + 1
    return out


def _mentioned(c, v, seen, known=(), settled=None):
    """The roots, less those in `known`, with a new message past the reader's mark that names them (a mention, an ask or
    an assignment) and that they may read: the thread and the per-message check, as `_flags` (`seen`, as
    `_readable_rows`). One readable message is enough, so a root's others are not checked."""
    rows = _unsettled([r for r in _named_past_mark(c, v)[0] if r["root"] not in known], settled)
    return set(_first_readable(c, v, _by_root(rows), seen))


# Two reads of `unread` (thread_reads.unread_candidates), in the same columns so one statement can hold both: what
# each sub-thread holds, and (of `senders` rows) each root's newest RAISER_TRIES of a person's and of anyone else's.
UNREAD_THREADS = (
    "SELECT root, thread, plain, n, oldest, NULL AS id, NULL AS sender_id, NULL AS created_at FROM ("
    "SELECT root, thread, SUM(plain) AS plain, COUNT(*) AS n, "
    "MIN(CASE WHEN NOT plain OR thread IN (SELECT value FROM json_each(:legacy)) "
    "THEN printf('%020d',seq)||id END) AS oldest, "
    "ROW_NUMBER() OVER (PARTITION BY root ORDER BY last_unread_seq DESC) AS k "
    "FROM unread GROUP BY thread) WHERE k<=:cap"
)
UNREAD_RAISERS = (
    "SELECT root, thread, plain, NULL AS n, NULL AS oldest, id, sender_id, created_at FROM ("
    "SELECT root, thread, plain, id, sender_id, created_at, ROW_NUMBER() OVER (PARTITION BY root, "
    "sender_id LIKE 'human:%' ORDER BY created_at DESC, id DESC) AS k FROM unread) WHERE k<=:tries"
)


def raiser_row(r):
    """One UNREAD_RAISERS row as the read checks take a message (`_readable_rows`)."""
    return {**{k: r[k] for k in ("root", "id", "plain", "sender_id", "created_at")}, "conversation_id": r["thread"]}


def kept_raisers(c, v, keep=False):
    """{root id: its UNREAD_RAISERS rows} that `_unread_groups` read beside its own in this snapshot, or None when none
    are kept. `keep` starts keeping them: only the Inbox asks who raised a root, so Catch up never pays for them."""
    values = read_cache.cache(c)
    if values is None:
        return None
    key = ("rail.unread_raisers", v.actor)
    return values.setdefault(key, {}) if keep else values.get(key)


def maybe_unread(c, v):
    """threads.maybe_unread_roots, kept for the snapshot: no other root has an unread candidate for the reader, as each is
    in an open thread whose `last_unread_seq` is past their mark. The walk asks it, then the menu's DMs."""
    return read_cache.value(
        c, ("rail.maybe_unread", v.actor), lambda: frozenset(T.maybe_unread_roots(c, v)), shared=True
    )


def _unread_groups(c, v, roots, also=()):
    """({root id: new messages the reader surely may read}, {root id: {thread id: messages that can hide}}, {thread id:
    the oldest message in it that can hide}) for these roots' open subtrees: subtree_summaries' unread, through the
    thread check for each sub-thread (at most CATCH_UP_THREADS a root). A plain message counts here in SQL; a restricted
    one, or any in a migrated Home, can hide and waits for the per-message check (`_hidden_window`). `also` names roots
    not counted here whose raisers are kept (`kept_raisers`) from the same read; with nothing to count, none is made."""
    legacy = T._legacy_homes(c)
    groups, raisers, counted = [], kept_raisers(c, v), set(roots)
    for part in H.chunks([*roots, *(also if raisers is not None and counted else ())]):
        if raisers is None:
            unread_sql, args = thread_reads.unread_candidates(c, v, part)
            sql = f"WITH unread AS ({unread_sql}) {UNREAD_THREADS}"
        else:
            unread_sql, args = thread_reads.unread_candidates(c, v, part, senders=True)
            sql = f"WITH unread AS MATERIALIZED ({unread_sql}) {UNREAD_THREADS} UNION ALL {UNREAD_RAISERS}"
            raisers.update({root: [] for root in part})  # a root with nothing unread is answered too
        args |= {"legacy": json.dumps(sorted(legacy)), "cap": CATCH_UP_THREADS, "tries": RAISER_TRIES}
        for r in c.execute(sql, args):
            if r["n"] is None:
                raisers[r["root"]].append(raiser_row(r))
            elif r["root"] in counted:
                groups.append(r)
    found, _ = T.read_threads(c, v, [g["thread"] for g in groups if g["thread"] != g["root"]])
    if found:
        task_privacy.prime_rooms(c, list(found))
    sure, hidden, oldest = {}, {}, {}
    for g in groups:
        if g["thread"] != g["root"] and not (found.get(g["thread"]) and T.thread_readable(c, v, found[g["thread"]])):
            continue
        plain = 0 if g["thread"] in legacy else int(g["plain"] or 0)
        sure[g["root"]] = sure.get(g["root"], 0) + plain
        if int(g["n"]) > plain:
            hidden.setdefault(g["root"], {})[g["thread"]] = int(g["n"]) - plain
            oldest[g["thread"]] = g["oldest"][20:]  # its id, after the 20 digits of its seq
    return sure, hidden, oldest


def _hidden_window(c, v, hidden, low, high, most, oldest):
    """The messages that can hide at places low < k <= high (oldest first) of each thread in `hidden` ({root id: {thread
    id: ...}}), at most `most` in all, the nearest places first so every thread gets its share: [(root id, row)]. One
    statement a chunk of roots for the places, then the rows read whole in chunks, primed for the per-message check.
    `oldest` (`_unread_groups`) already holds each thread's first place, so a round of only those asks for no places."""
    if most <= 0 or not hidden:
        return []
    legacy = T._legacy_homes(c)
    first = (low, high) == (0, 1)
    places = sorted((root, oldest[t]) for root, ts in hidden.items() for t in ts)[:most] if first else []
    for part in [] if first else H.chunks(list(hidden)):
        unread_sql, args = thread_reads.unread_candidates(c, v, part)
        wanted = [t for r in part for t in hidden[r]]
        places += [
            (r["root"], r["id"])
            for r in c.execute(
                f"WITH unread AS ({unread_sql}) SELECT root, id FROM (SELECT root, id, ROW_NUMBER() OVER "
                "(PARTITION BY thread ORDER BY seq, id) AS k FROM unread WHERE thread IN (SELECT value FROM "
                "json_each(:wanted)) AND (NOT plain OR thread IN (SELECT value FROM json_each(:legacy)))) "
                "WHERE k>:low AND k<=:high ORDER BY k, root, id LIMIT :most",
                {
                    **args,
                    "wanted": json.dumps(wanted),
                    "legacy": json.dumps(sorted(t for t in wanted if t in legacy)),
                    "low": low,
                    "high": high,
                    "most": most - len(places),
                },
            )
        ]
        if len(places) >= most:
            break
    root_of = dict((mid, root) for root, mid in places)
    rows = [
        dict(r)
        for part in H.chunks(list(root_of))
        for r in c.execute(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(part))})", part)
    ]
    _prime(c, rows)
    return [(root_of[r["id"]], r) for r in rows]


def _after_round(waiting, low, rows, found=()):
    """`waiting` ({root id: {thread id: messages that can hide}}) after a round that read `rows` from place `low` on:
    the threads that still hold unread places, under the roots not yet `found`, and whether every thread read its whole
    share (False when the round's budget cut it short)."""
    got = {}
    for _, r in rows:
        got[r["conversation_id"]] = got.get(r["conversation_id"], 0) + 1
    out = {}
    for root, ts in waiting.items():
        if root in found:
            continue
        rest = {t: n for t, n in ts.items() if n > low + got.get(t, 0)}
        if rest:
            out[root] = rest
    return out, got


def _readable_new(c, v, roots, left, later=0, also=()):
    """{root id: (new messages the reader may read, at least; whether that is every one)} for Catch up's walk, which
    only asks whether a root has one. A root with a plain new message has it; any other is checked a message at a time,
    oldest first, in rounds of 1, 4, 16, ... places a sub-thread, every root having its turn before any has more, until
    one passes or every message that can hide has been checked. `left` ([checks left]) is the walk's budget,
    CATCH_UP_HIDDEN over all its batches, and `later` the roots a later batch could still bring: past a root's first check
    one check each is kept for them, so every root of the walk gets its first check before any root gets more. A root still unproved when the budget runs out is left
    out and recorded (`catch_up_unchecked`, in the flight recorder's events). `also`, as `_unread_groups`."""
    sure, hidden, oldest = _unread_groups(c, v, roots, also) if also else _unread_groups(c, v, roots)
    out = {r: (n, r not in hidden) for r, n in sure.items()}
    waiting = {r: dict(t) for r, t in hidden.items() if not sure.get(r)}
    found, low, size = set(), 0, 1
    while waiting:
        # A root's first check always goes; a further round keeps one check for each root a later batch could bring.
        spend = left[0] - (later if low else 0)
        if spend <= 0:
            break
        rows = _hidden_window(c, v, waiting, low, low + size, spend, oldest)
        left[0] -= len(rows)
        for root, r in rows:
            if root not in found and T.message_readable(c, v, r, thread_checked=True):
                found.add(root)
        if len(rows) >= spend:  # the budget ran out inside this round: what is still waiting stays unproved
            waiting = {r: t for r, t in waiting.items() if r not in found}
            break
        waiting, _ = _after_round(waiting, low, rows, found)
        low, size = low + size, size * 4
    for root in found:
        out[root] = (1, sum(hidden[root].values()) == 1)
    if waiting:
        log.warning("catch_up_unchecked reader=%s roots=%d", v.actor, len(waiting))
        flight.note(c, "catch_up_unchecked", {"reader": v.actor, "roots": len(waiting)})
    return out


def _count_exact(c, v, items):
    """Give these Catch up items (the cards on a page) their whole count: every new message of
    the subtree the reader may read, each message that can hide read whole for its check, CATCH_UP_COUNTED in all,
    shared out evenly over the threads. An item whose count stops there keeps what was found and `exact` false."""
    todo = {it["row"]["id"]: it for it in items if not it.get("exact", True)}
    if not todo:
        return
    sure, hidden, oldest = _unread_groups(c, v, list(todo))
    counts, low, left, rounds = dict(sure), 0, CATCH_UP_COUNTED, 0
    waiting = {r: dict(t) for r, t in hidden.items()}
    while waiting and left > 0 and rounds < COUNT_ROUNDS:
        rounds += 1
        high = low + max(1, left // sum(len(t) for t in waiting.values()))
        rows = _hidden_window(c, v, waiting, low, high, left, oldest)
        left -= len(rows)
        for root, r in rows:
            if T.message_readable(c, v, r, thread_checked=True):
                counts[root] = counts.get(root, 0) + 1
        before = waiting
        waiting, got = _after_round(waiting, low, rows)
        # A thread the budget cut short read fewer than its share: the round's places are not all read, so stop.
        if any(got.get(t, 0) < min(n, high) - low for ts in before.values() for t, n in ts.items()):
            break
        low = high
    for root, it in todo.items():
        n = counts.get(root, 0)
        it["unread"], it["exact"] = n, root not in waiting
        it["new_count"] = n or 1


def _walk(c, v, flags, after=None, include_held=True, settled=None, *, check_finished_tasks=True, raised=frozenset()):
    """Catch up's items in order, read a batch at a time: the roots that mention the reader first, then the rest, each
    newest activity first. With `include_held` False a root held for the reader's review is an item only for what else
    is in it (the Inbox lists the held write in its Tasks lane). At most CATCH_UP_SCAN roots are looked at in all: a page's cursor carries how many came
    before it, so a later page goes on from there and pages, `count` and `catch_up_ids` agree. Each phase's roots are
    ordered once, up to what is left of CATCH_UP_SCAN, then read whole and checked a batch at a time. Each item is
    {"row", "rank", "activity", "mention", "new_count", "unread", "attention", "scanned"}. A root `settled` names (as
    `_flags` takes it) is not looked at, so it takes none of the CATCH_UP_SCAN places either. `raised` names the roots
    whose raisers the caller asks for next (`kept_raisers`): those the walk does not count are read beside those it does."""
    mentions, held, homes = flags
    if not include_held:
        held = set()
    history = T._history_only_roots(c, v)
    extra, marks = _names(v, c)
    flagged = sorted(set(mentions) | held | set(homes))
    # A root that mentions the reader or holds their review is an item whatever is new in it: the walk leaves its count
    # to the page that shows it (`_count_exact`), so the badge's walk never counts it. A history-only root counts none.
    uncounted = (set(mentions) | held) - set(history)
    audience = _audience()
    maybe_new_ids = sorted(set(flagged) | maybe_unread(c, v))
    if not maybe_new_ids:
        return
    to_viewer_ids = thread_views.to_viewer_ids(c, v)
    args = {
        "me": v.actor,
        "flagged": json.dumps(flagged),
        # The roots `new` below can admit, read by id: some thousands, where the company has tens of thousands.
        "maybe_new": json.dumps(maybe_new_ids),
        "mentions": json.dumps(sorted(mentions)),
        "history": json.dumps(history),
        "to_viewer": json.dumps(sorted(to_viewer_ids)),
        **extra,
    }
    by_person, to_viewer = T.unread_terms(c, v)
    is_flagged = "r.id IN (SELECT value FROM json_each(:flagged))"
    is_mention = "r.id IN (SELECT value FROM json_each(:mentions))"
    new = f"({is_flagged} OR (r.id NOT IN (SELECT value FROM json_each(:history)) AND ({to_viewer} OR {by_person})))"
    mine = (
        f"(({audience} IN ('company','team','members','personal','participants','task') AND "
        f"({_in(marks)} OR {PINNED_SQL})) OR ({audience}='home' AND r.owner_id=:me) OR {is_flagged})"
    )
    # A muted root shows only for a mention.
    unmuted = (
        f"({is_mention} OR r.id NOT IN (SELECT mf.thread_id FROM thread_followers mf WHERE mf.actor=:me "
        "AND mf.notify='muted'))"
    )
    # The reader's own roots with something new, before the readable check: building it reads what they may see, which a
    # reader with nothing new never needs. Each term is asked once a root here, and never again as the walk orders them.
    # `mine` goes first: most candidates are other people's tasks, and `new` looks for a message in every thread of one.
    own = set(json.loads(_passing(c, [mine, unmuted], args)))
    if settled is not None:  # before `new`, which costs far more a root than what it reads
        own -= settled(sorted(own))
    # All of `new` but a person's message is already read above: only a root those sets leave open looks for one.
    passed = own & (to_viewer_ids.difference(history) | set(flagged))
    unsure = own.difference(passed, history)
    if unsure:
        passed.update(json.loads(_passing(c, [new], {**args, "maybe_new": json.dumps(sorted(unsure))})))
    args["maybe_new"] = json.dumps(sorted(passed))
    if not passed:
        return
    args["maybe_new"] = _passing(c, [T.readable_sql(c, v, "r", per_row=True)], args)
    if args["maybe_new"] == "[]":
        return
    scanned = int(after[3]) if after else 0
    left = [CATCH_UP_HIDDEN]
    uncounted_raised = []  # roots of `raised` the last batch did not count, until a batch that reads some takes them
    for rank, phase in ((0, is_mention), (1, f"NOT {is_mention}")):
        if after and int(after[0]) > rank:
            continue
        position = [int(after[1]), str(after[2])] if after and int(after[0]) == rank else None
        if scanned >= CATCH_UP_SCAN:
            continue
        cond, at = "", {}
        if position:
            cond = " WHERE activity<:at_seq OR (activity=:at_seq AND id<:at_id)"
            at = {"at_seq": position[0], "at_id": position[1]}
        ordered = c.execute(
            f"SELECT id, activity, task_id FROM (SELECT r.id, r.task_id, {ACTIVITY} AS activity FROM {WALK_FROM} "
            f"WHERE {OPEN_ROOT} AND {phase}){cond} ORDER BY activity DESC, id DESC",
            {**args, **at},
        ).fetchall()
        order = _open_tasks(c, v, ordered) if check_finished_tasks else iter(ordered)
        while True:
            batch = min(CATCH_UP_BATCH, CATCH_UP_SCAN - scanned)
            part = list(itertools.islice(order, batch))
            whole = _rows_by_id(c, [row[0] for row in part])
            found = [T.thread_row(c, {**whole[row[0]], "activity": row[1]}) for row in part if row[0] in whole]
            ids = [r["id"] for r in found if r]
            T.prime_members(c, v, ids, roots=ids)
            task_privacy.prime_rooms(c, ids)  # their meeting provenance too, not one room at a time
            task_ids = [r["task_id"] for r in found if r and r.get("task_id")]
            if task_ids:
                H.prime_tasks(c, task_ids, with_tags=False)
            readable = {r["id"] for r in found if T.thread_readable(c, v, r)}
            # A bot's Home counts only `_home_replies`, already checked: counting its messages again would spend the
            # per-message checks (and CATCH_UP_HIDDEN) on a number that is never used.
            bot_homes = {r["id"] for r in found if r and _is_bot_home(r, v)}
            later = max(0, CATCH_UP_SCAN - scanned - len(found))  # roots a later batch could still bring
            skip = uncounted.union(history, bot_homes)
            # No root of the first phase is counted, and the caller asks about a page of both phases at once: the roots
            # of a batch that reads nothing wait for the next one's read.
            asked, counted = [i for i in readable if i in skip and i in raised], [i for i in readable if i not in skip]
            counts = _readable_new(c, v, counted, left, later, [*uncounted_raised, *asked])
            uncounted_raised = [] if counted else asked
            for r in found:
                scanned += 1
                position = [int(r["activity"] or 0), r["id"]]
                if r["id"] not in readable:
                    continue
                mention = r["id"] in mentions
                # In a bot's Home only its replies and mentions for the reader count (`_home_replies`).
                rid = str(position[1])
                if _is_bot_home(r, v):
                    unread, exact = homes.get(rid, 0), True
                else:
                    unread, exact = counts.get(rid, (0, rid not in uncounted))
                # An item has a new message the reader may read, or an open attention item they read.
                if not unread and r["id"] not in held and not mention:
                    continue
                yield {
                    "row": r,
                    "rank": rank,
                    "activity": position[0],
                    "mention": mention,
                    "new_count": unread or 1,
                    "unread": unread,
                    "exact": exact,
                    "attention": mentions.get(r["id"]) or [],
                    "scanned": scanned,
                }
            if len(part) < batch or scanned >= CATCH_UP_SCAN:
                break


def _rows_by_id(c, ids):
    """{id: the conversation row} for these ids, read together."""
    out = {}
    for part in H.chunks(ids):
        out.update(
            (r["id"], dict(r))
            for r in c.execute(f"SELECT * FROM conversations WHERE id IN ({','.join('?' * len(part))})", part)
        )
    return out


WALK_FROM = "json_each(:maybe_new) nw CROSS JOIN conversations r ON r.id=nw.value"


def _passing(c, terms, args):
    """The open roots of `:maybe_new` that pass every one of `terms`, as the JSON list `:maybe_new` is."""
    where = " AND ".join([OPEN_ROOT, *terms])
    return json.dumps([row[0] for row in c.execute(f"SELECT r.id FROM {WALK_FROM} WHERE {where}", args)])


def _open_tasks(c, v, order):
    """The rows (id, activity, task_id) of `order` whose root no finished task hides (task_open), in order. The ones
    with a task are checked CATCH_UP_BATCH rows at a time, as the walk reaches them: telling whether a post brings a
    finished task's thread back reads the thread's posts, and a walk that has found its items stops long before the
    oldest of them."""
    for start in range(0, len(order), CATCH_UP_BATCH):
        part = order[start : start + CATCH_UP_BATCH]
        tasks = {row[2] for row in part if row[2] is not None}
        if tasks:
            # Only confirmed unfinished tasks bypass task_open. A dangling task link still takes the full check.
            tasks.difference_update(
                r[0]
                for r in c.execute(
                    f"SELECT id FROM tasks WHERE id IN (SELECT value FROM json_each(?)) AND +status NOT IN ({T.FINISHED_TASKS})",
                    (json.dumps(sorted(tasks)),),
                )
            )
        if not tasks:
            yield from part
            continue
        args = {"maybe_new": json.dumps([row[0] for row in part if row[2] in tasks])}
        shown = set(json.loads(_passing(c, [task_open(c, v, "1", args, source=WALK_FROM, per_row=True)], args)))
        yield from (row for row in part if row[2] not in tasks or row[0] in shown)


def _is_bot_home(row, v):
    owner = str(row.get("owner_id") or "")
    return T.audience_of(row) in T.HOME_AUDIENCES and owner.startswith("bot:") and owner != v.actor


def _first(items, n):
    out = []
    for item in items:
        out.append(item)
        if len(out) >= n:
            break
    return out


def catch_up_count(c, v):
    """(how many Catch up items the reader has, at most CATCH_UP_SHOWN; their root ids; the mention roots among them):
    the menu's badge and asks, and the set a client keeps from the live stream. It stops at CATCH_UP_SHOWN, and reads a
    message whole only where the walk's per-message check needs it: no card, thread view or message to show."""
    v = _viewer(v)
    with flight.part("flags"):
        flags = _flags(c, v)
    with flight.part("walk"):
        found = _first(_walk(c, v, flags), CATCH_UP_SHOWN)
    with flight.part("mentions"):
        mentions = _mention_roots(c, v, [it["row"] for it in found if it["mention"]])
    return len(found), [it["row"]["id"] for it in found], mentions


def human_dm_asks(c, v):
    """[{id, with}]: the reader's open DMs (audience personal) that they follow, muted or not, whose first other member
    as `dm_with` lists them is a person and whose subtree has something unread for them, at most CATCH_UP_SHOWN, by id.
    The menu's Dot on that DM and on that teammate (web asksOf), read with Catch up's count so the menu never reads the
    ranked thread list for it. One read of the followed roots, their members and their subtree counts, and only of the
    DMs that may hold something unread (`maybe_unread`): with none, no row, member or count is read."""
    v = _viewer(v)
    if not v.is_person:
        return []
    maybe = maybe_unread(c, v)
    ids = [
        r[0]
        for r in c.execute(
            "SELECT cv.id FROM thread_followers f JOIN conversations cv ON cv.id=f.thread_id WHERE f.actor=? "
            "AND f.following=1 AND cv.parent_id IS NULL AND cv.closed_at IS NULL AND cv.archived_at IS NULL "
            "AND COALESCE(cv.audience,'participants')='personal' ORDER BY cv.id",
            (v.actor,),
        )
        if r[0] in maybe
    ]
    if not ids:
        return []
    rows, _ = T.read_threads(c, v, ids)
    roots = [
        rows[i] for i in ids if i in rows and T.audience_of(rows[i]) == "personal" and T.thread_readable(c, v, rows[i])
    ]
    summaries = T.subtree_summaries(c, v, [r["id"] for r in roots])
    unread = [r for r in roots if (summaries.get(r["id"]) or {}).get("unread")]
    dms = T.dm_with(c, v, unread)
    out = []
    for r in unread:
        others = [m["actor"] for m in (dms.get(r["id"]) or {}).get("dm_with") or [] if m.get("actor") != v.actor]
        if others and str(others[0]).startswith("human:"):
            out.append({"id": r["id"], "with": others[0]})
            if len(out) >= CATCH_UP_SHOWN:
                break
    return out


def _mention_roots(c, v, rows):
    """The menu's asks among Catch up's items: for each root that mentions the reader, in order, {id, audience, kind,
    task_id} and, for a 1:1 DM, `with`, the other member (an actor id, never a name). The walk has already checked that
    the reader may read each one; who is in a DM is told as `dm_with` tells it."""
    dms = T.dm_with(c, v, [r for r in rows if T.audience_of(r) == "personal"])
    out = []
    for r in rows:
        item = {"id": r["id"], "audience": T.audience_of(r), "kind": r.get("kind"), "task_id": r.get("task_id")}
        dm = dms.get(r["id"]) or {}
        if dm.get("dm_with_count") == 1 and dm.get("dm_with"):
            item["with"] = dm["dm_with"][0]["actor"]
        out.append(item)
    return out


def catch_up(c, v, *, cursor=None, limit=CATCH_UP_LIMIT):
    """{"items", "count", "next_cursor"}: each root with something new for the reader, and each open mention, ask or
    held write, the ones that mention them first, then newest activity. An item is its thread view, `new_count` (the
    new messages of its subtree the reader may read, or 1 for an attention item alone), `mention`, and its new messages
    in tree order, at most CATCH_UP_MESSAGES, each with its `depth` and through the per-message check; `more` counts the
    rest the reader may read. Cards and their messages stop at the page's byte budget, and a message's text at
    CATCH_UP_BODY. `count` is every item, at most CATCH_UP_SHOWN. Reading one is POST .../read-all; muting one is
    following it with notify `muted`."""
    v = _viewer(v)
    limit = _limit(limit, CATCH_UP_LIMIT, CATCH_UP_MAX_LIMIT)
    after = _decode(cursor, 4)
    if after:
        if not all(isinstance(after[i], int) and not isinstance(after[i], bool) for i in (0, 1, 3)):
            raise Problem("cursor", "Unknown cursor", 422)
        after[3] = max(0, min(after[3], CATCH_UP_SCAN))
    with flight.part("flags"):
        flags = _flags(c, v)
    with flight.part("walk"):
        if after:
            after_rank, after_seq, after_id = int(after[0]), int(after[1]), str(after[2])
            found, count = [], 0
            for it in _walk(c, v, flags):
                if count < CATCH_UP_SHOWN:
                    count += 1
                is_after = it["rank"] > after_rank or (
                    it["rank"] == after_rank
                    and (it["activity"] < after_seq or (it["activity"] == after_seq and it["row"]["id"] < after_id))
                )
                if is_after and len(found) < limit + 1:
                    found.append(it)
                if count >= CATCH_UP_SHOWN and len(found) >= limit + 1:
                    break
        else:
            found = _first(_walk(c, v, flags), max(limit + 1, CATCH_UP_SHOWN))
            count = min(len(found), CATCH_UP_SHOWN)
    with flight.part("cards"):
        return _cards(c, v, found, limit, count)


def _cards(c, v, found, limit, count):
    """Catch up's page from the walk's items (`found`): the first `limit` as cards with their new messages, within the
    page's byte budget, and the cursor on."""
    page, more = found[:limit], len(found) > limit
    _count_exact(c, v, page)
    v._members = {}
    try:
        shown = _views(c, v, [it["row"] for it in page])
    finally:
        v._members = None
    new = _NewMessages(c, v, page)
    items, budget, tail = [], T.MAX_PAGE_BYTES, None
    for it in page:
        head = {
            "thread": shown[it["row"]["id"]],
            "new_count": it["new_count"],
            "new_count_partial": not it.get("exact", True),
            "mention": it["mention"],
        }
        head_size = len(json.dumps(head, default=str)) + 32
        if items and head_size > budget:
            more = True
            break
        messages, rest, used = new.of(it["row"]["id"], budget - head_size, force=not items)
        if items and not messages and rest:
            more = True
            break
        if head["new_count_partial"]:  # a count cut short is at least the messages the card shows
            head["new_count"] = max(head["new_count"], len(messages))
        items.append({**head, "messages": messages, "more": rest})
        budget -= head_size + used
        tail = it
    return {
        "items": items,
        "count": count,
        "next_cursor": (
            _encode([tail["rank"], tail["activity"], tail["row"]["id"], tail["scanned"]]) if more and tail else None
        ),
    }


def _clip(item, budget):
    """A message cut down to fit `budget` bytes, marked `clipped`: first without its refs and reactions, then with its
    text cut to CATCH_UP_CLIP too. (size, item)."""
    small = {k: val for k, val in item.items() if k != "reactions"}
    small.update(refs={}, clipped=True)
    size = len(json.dumps(small, default=str)) + 2
    if size > budget and len(str(small.get("body") or "")) > CATCH_UP_CLIP:
        small["body"] = str(small["body"])[:CATCH_UP_CLIP].rstrip() + "…"
        size = len(json.dumps(small, default=str)) + 2
    return size, small


class _Fresh:
    """One card's candidates for its new messages, taken in tree order: a heap of (place in the tree, message id, its
    thread, "" for an open mention's or ask's own message) that holds a few of each thread at a time."""

    def __init__(self, unread, attention):
        self.total, self.attention = int(unread or 0), attention
        self.places, self.extras = {}, []  # {thread id: path}; the open mentions' and asks' own messages
        self.keys, self.heap = {}, []
        self.left, self.last, self.full = {}, {}, set()  # by thread: how many are held, the newest seq, more to read
        self.first = []  # the first batch of ids, read for every card of the page together


class _NewMessages:
    """The new messages of each root's open subtree for the reader, for the cards of one page (`page`, the walk's items).
    What every card needs is read once for the page: the unread sub-threads (at most CATCH_UP_THREADS a root) and their
    checks, the places they hang from, a few candidates per thread, and each card's first batch of messages with their
    per-message lookups and reactions. Only a card that needs more (many of its first ones hidden) reads on alone, at
    most CATCH_UP_READS batches in all."""

    def __init__(self, c, v, page):
        self.c, self.v, self.known = c, v, v.known(c)
        self.per = CATCH_UP_MESSAGES + 5  # candidates held of one thread, and messages read whole at a time
        self.mark, self.subtree = T._subtree_mark(c, v), T._SUBTREE.format(me="?")
        self.unread_sql = T.unread_message_sql()
        self.cards = {it["row"]["id"]: _Fresh(it["unread"], it["attention"]) for it in page}
        self._find_places()
        self._place_in_tree()
        self._find_candidates()
        for card in self.cards.values():
            card.first = self._take(card)
        self.found, self.marks = self._read([mid for card in self.cards.values() for mid in card.first])

    def _find_places(self):
        """Each card's threads with something unread, and those of its open mentions and asks, that the reader may read."""
        c, v = self.c, self.v
        for part in H.chunks(self.cards):
            roots = json.dumps(part)
            for r in c.execute(
                "SELECT root, id, path FROM (SELECT COALESCE(s.root_id,s.id) AS root, s.id, s.path, ROW_NUMBER() OVER "
                f"(PARTITION BY COALESCE(s.root_id,s.id) ORDER BY s.last_unread_seq DESC) AS n FROM {self.subtree}"
                "WHERE (s.root_id IN (SELECT value FROM json_each(?)) OR s.id IN (SELECT value FROM json_each(?))) "
                f"AND {T._SUBTREE_OPEN} AND s.last_unread_seq>{self.mark}) WHERE n<=?",
                (v.actor, roots, roots, CATCH_UP_THREADS),
            ):
                (self.cards.get(r["root"]) or self.cards[r["id"]]).places[r["id"]] = r["path"]
        asked = [mid for card in self.cards.values() for mid in card.attention]
        H.prime_messages(c, asked)
        messages = {mid: found for mid in dict.fromkeys(asked) if (found := H.message(c, mid))}
        rows, _ = T.read_threads(
            c,
            v,
            [m["conversation_id"] for m in messages.values()]
            + [tid for root, card in self.cards.items() for tid in card.places if tid != root],
        )
        self._find_extras(messages, rows)
        kept = {tid for root, card in self.cards.items() for tid in card.places if tid != root}
        task_privacy.prime_rooms(c, kept)
        for root, card in self.cards.items():
            card.places = {
                tid: path
                for tid, path in card.places.items()
                if tid == root or (rows.get(tid) and T.thread_readable(c, v, rows[tid]))
            }

    def _find_extras(self, messages, rows):
        """An open mention's or ask's own message is among a card's messages even when it was read. One that is unread
        in a thread the card reads anyway is left to that thread's candidates."""
        named = [
            (root, card, mid, place)
            for root, card in self.cards.items()
            for mid in card.attention
            if mid in messages
            and (place := rows.get(messages[mid]["conversation_id"]))
            and (place.get("root_id") or place["id"]) == root
        ]
        unread = set()
        for part in H.chunks(dict.fromkeys(mid for _, _, mid, _ in named)):
            unread.update(
                r[0]
                for r in self.c.execute(
                    f"SELECT m.id FROM {self.subtree}JOIN messages m ON m.conversation_id=s.id AND m.seq>{self.mark} "
                    f"WHERE m.id IN ({','.join('?' * len(part))}) AND {self.unread_sql}",
                    (self.v.actor, *part, self.v.actor, self.v.actor),
                )
            )
        for _, card, mid, place in named:
            card.total += mid not in unread  # an unread one is in the walk's count already
            if mid in unread and place["id"] in card.places:
                continue
            card.places.setdefault(place["id"], place.get("path"))
            card.extras.append((mid, place["id"], int(messages[mid].get("seq") or 0)))

    def _place_in_tree(self):
        """A message's place in tree order: the seqs of the messages its thread hangs from, then its own."""
        paths = {
            tid: [p for p in str(path or f"/{tid}/").split("/") if p]
            for card in self.cards.values()
            for tid, path in card.places.items()
        }
        self.depth = {tid: len(path) - 1 for tid, path in paths.items()}
        anchors = {}
        for part in H.chunks(sorted({p for path in paths.values() for p in path[1:]})):
            for r in self.c.execute(
                "SELECT s.id, (SELECT seq FROM messages WHERE id=s.parent_message_id) FROM conversations s "
                f"WHERE s.id IN ({','.join('?' * len(part))})",
                part,
            ):
                anchors[r[0]] = int(r[1] or 0)
        for card in self.cards.values():
            card.keys = {tid: [anchors.get(p, 0) for p in paths[tid][1:]] for tid in card.places}

    def _find_candidates(self):
        """The oldest `per` unread messages of every thread the page reads."""
        of = {tid: card for card in self.cards.values() for tid in card.places}
        for tid, rows in self._candidates(of):
            self._hold(of[tid], tid, rows)
        for card in self.cards.values():
            for mid, tid, seq in card.extras:
                if tid in card.places:
                    heapq.heappush(card.heap, (card.keys[tid] + [seq], mid, ""))

    def _candidates(self, places, after=0):
        """Read a bounded prefix by sequence even if none of it is unread. Short and dense threads finish here.
        A sparse thread seeks the rest from the human index and the reader's delivered bot messages."""
        sql = (
            "SELECT s.id, (SELECT json_group_array(json_array(id,seq,unread)) FROM ("
            f"SELECT m.id, m.seq, ({T.unread_message_sql(me=':me')}) AS unread FROM messages m INDEXED BY messages_thread_seq "
            f"WHERE m.conversation_id=s.id AND m.seq>MAX(:after, {self.mark}) ORDER BY m.seq LIMIT :probe)) "
            f"FROM {T._SUBTREE.format(me=':me')}WHERE s.id IN (SELECT value FROM json_each(:ids))"
        )
        sparse = {}
        for part in H.chunks(places):
            args = {"me": self.v.actor, "ids": json.dumps(part), "probe": self.per * 2, "after": after}
            for tid, raw in self.c.execute(sql, args):
                head = json.loads(raw)
                rows = [(mid, seq) for mid, seq, unread in head if unread]
                if len(rows) >= self.per or len(head) < args["probe"]:
                    yield tid, rows[: self.per]
                else:
                    sparse[tid] = (head[-1][1], rows)
        if sparse:
            yield from self._sparse_candidates(sparse)

    def _cached_sparse_rows(self, marks, args, people):
        values = read_cache.cache(self.c)
        found = values.get(("thread_reads.delivered_unread", self.v.actor)) if values is not None else None
        if found is None:
            return None
        # The snapshot walk only covers open, rooted threads past the viewer's mark. An attention item can
        # bring in another thread, so fall back to the delivery query unless the walk covers the whole batch.
        covered = self.c.execute(
            f"SELECT t.key, s.root_id, {people} FROM json_each(:marks) t CROSS JOIN {T._SUBTREE.format(me=':me')}"
            f"WHERE s.id=t.key AND s.root_id IS NOT NULL AND {T._SUBTREE_OPEN} "
            f"AND s.last_unread_seq>{self.mark} AND t.value>={self.mark}",
            args,
        ).fetchall()
        if len(covered) != len(marks):
            return None
        bots = {tid: [] for tid in marks}
        for root in {r[1] for r in covered}:
            # _delivered_unread uses the same bot and unread predicates, in delivery order, across all subthreads.
            for _, tid, _, mid, seq, *_ in found.get(root, ()):
                if tid in marks and seq > marks[tid]:
                    bots[tid].append([mid, seq])
        for rows in bots.values():
            rows.sort(key=lambda row: row[1])
        return ((tid, humans, bots[tid]) for tid, _, humans in covered)

    def _sparse_rows(self, marks):
        # A delivery's thread_id can be NULL or stale after a move. Use the message's current conversation.
        human = (
            "SELECT m.id, m.seq FROM messages m INDEXED BY messages_thread_human "
            "WHERE m.conversation_id=t.key AND m.seq>t.value AND m.sender_id LIKE 'human:%' "
            f"AND {T.unread_message_sql(me=':me')} ORDER BY m.seq LIMIT :per"
        )
        delivered = f"m.sender_id NOT LIKE 'human:%' AND {T.unread_message_sql(me=':me', delivery='d')}"
        people = f"(SELECT json_group_array(json_array(id,seq)) FROM ({human}))"
        args = {"me": self.v.actor, "marks": json.dumps(marks), "per": self.per}
        if T._many_deliveries(self.c, self.v):
            prefix = ""
            # The sequence index holds the rowid too. Seek the message row only after its delivery matches.
            bot = (
                "SELECT i.id, i.seq FROM messages i INDEXED BY messages_thread_seq "
                "CROSS JOIN message_deliveries d INDEXED BY message_deliveries_recipient "
                "ON d.message_id=i.id AND d.recipient=:me CROSS JOIN messages m ON m.rowid=i.rowid "
                "WHERE i.conversation_id=t.key AND i.seq>t.value "
                f"AND CASE WHEN d.message_id=i.id THEN ({delivered}) END ORDER BY i.seq LIMIT :per"
            )
        else:
            cached = self._cached_sparse_rows(marks, args, people)
            if cached is not None:
                return cached
            # A small delivery history is cheaper to read once than a long run of undelivered bot chatter.
            prefix = (
                "WITH bots AS MATERIALIZED (SELECT m.conversation_id, m.id, m.seq "
                "FROM message_deliveries d INDEXED BY message_deliveries_recipient CROSS JOIN messages m ON m.id=d.message_id "
                "WHERE d.recipient=:me AND m.conversation_id IN (SELECT key FROM json_each(:marks)) "
                f"AND {delivered}) "
            )
            bot = "SELECT id, seq FROM bots WHERE conversation_id=t.key AND seq>t.value ORDER BY seq LIMIT :per"
        sql = (
            f"{prefix}SELECT t.key, {people}, (SELECT json_group_array(json_array(id,seq)) FROM ({bot})) "
            "FROM json_each(:marks) t"
        )
        return ((tid, humans, json.loads(bots)) for tid, humans, bots in self.c.execute(sql, args))

    def _sparse_candidates(self, sparse):
        marks = {tid: mark for tid, (mark, _) in sparse.items()}
        for tid, people, bots in self._sparse_rows(marks):
            rows = sparse[tid][1]
            merged = heapq.merge(json.loads(people), bots, key=lambda row: row[1])
            rows.extend(itertools.islice(merged, self.per - len(rows)))
            yield tid, rows

    def _hold(self, card, tid, rows):
        extra = {mid for mid, _, _ in card.extras}
        if len(rows) >= self.per:
            card.full.add(tid)
        for mid, seq in rows:
            card.last[tid] = max(card.last.get(tid, 0), seq)
            if mid not in extra:  # it goes once, as an open mention's or ask's message
                heapq.heappush(card.heap, (card.keys[tid] + [seq], mid, tid))
                card.left[tid] = card.left.get(tid, 0) + 1

    def _refill(self, card):
        """Read on in each thread whose held candidates ran out: the next message in tree order may be in it."""
        for tid in [t for t in card.full if not card.left.get(t)]:
            card.full.discard(tid)
            for _, rows in self._candidates([tid], card.last[tid]):
                self._hold(card, tid, rows)

    def _take(self, card):
        """The next batch of candidate ids in tree order, at most `per`. A thread is read on in only when one more is
        wanted after its last held one, so a page's first batches read no thread twice."""
        out = []
        while len(out) < self.per:
            self._refill(card)
            if not card.heap:
                break
            _, mid, tid = heapq.heappop(card.heap)
            if tid:
                card.left[tid] -= 1
            out.append(mid)
        return out

    def _read(self, ids):
        """({id: row}, {id: reactions}) of these messages, whole, with what their checks and their names look up."""
        from .files import prime_page_references

        c, found = self.c, {}
        for part in H.chunks(ids):
            for r in c.execute(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(part))})", part):
                found[r["id"]] = dict(r)
        rows = list(found.values())
        _prime(c, rows)
        shown = [T._message_out(m) for m in rows]
        prime_page_references(c, shown)
        self.known.prime(shown)
        return found, T.reactions(c, ids)

    def of(self, root, budget, *, force=False):
        """([message], more, bytes used): the root's new messages in tree order (a message, then the sub-thread under
        it), the first CATCH_UP_MESSAGES that pass the per-message check and fit `budget` bytes (a message that does not
        fit goes clipped; with `force`, the first one always goes), and how many more the reader may read (the walk's
        count, plus the open mentions and asks already read)."""
        c, v, known, card = self.c, self.v, self.known, self.cards[root]
        out, used, cut = [], 0, False
        chunk, found, marks, reads = card.first, self.found, self.marks, 1
        while chunk and not cut:
            for mid in chunk:
                m = found.get(mid)
                if m is None or not T.message_readable(c, v, m, thread_checked=True):
                    continue
                item = {**known.message(T._message_out(m)), "depth": self.depth[m["conversation_id"]]}
                if len(str(item.get("body") or "")) > CATCH_UP_BODY:
                    item.update(body=str(item["body"])[:CATCH_UP_BODY].rstrip() + "…", clipped=True)
                if mid in marks:
                    item["reactions"] = known.reactions(marks[mid], m["conversation_id"])
                size = len(json.dumps(item, default=str)) + 2
                if size > budget - used:
                    size, item = _clip(item, budget - used)
                    if size > budget - used and (out or not force):
                        cut = True
                        break
                out.append(item)
                used += size
                if len(out) >= CATCH_UP_MESSAGES:
                    break
            if cut or len(out) >= CATCH_UP_MESSAGES or reads >= CATCH_UP_READS:
                break
            reads += 1
            chunk = self._take(card)
            if chunk:
                found, marks = self._read(chunk)
        return out, max(0, card.total - len(out)), used
