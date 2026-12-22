"""Pins, the thread rail, Browse and Catch up (docs/dev/threads-contract.md §10.1).

A reader pins a root for themselves (`thread_pins`, pinned 1) and unpins it for themselves over a manager's pin for
everyone (`conversations.pinned_for_everyone_at`, pinned 0). Their own row wins; without one the pin for everyone counts.

The rail is the threads a reader is in, by title: company, team and members roots and group DMs (two or more others),
never a 1:1 DM, a Home, a task's thread or a meeting. `pinned` holds the ones pinned for them, `threads` the rest, paged.
Browse lists the company and team roots a reader may read and is not in yet; following one (PUT .../follow) puts it in
the rail. Catch up lists each root with something new for the reader, and each open Needs attention item, with the new
messages in tree order. The rail's first page also lists, as `unread`, each Catch up item the rail does not hold (a 1:1
DM, a Home, a task's thread), so every chat the badge counts has a row.

Every row passes the same read check as the sidebar (`threads.readable_sql`, then `thread_readable`), so a thread hidden
from the reader never shows, nor does its existence. Each list is paged and byte-capped.
"""

import base64
import itertools
import json
import logging

from . import flight, read_cache, task_privacy, thread_views
from . import threads as T
from .store import H, Problem

RAIL_LIMIT = 100
PINNED_MAX = 200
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
COUNT_ROUNDS = 4  # rounds `_count_exact` shares CATCH_UP_COUNTED over, at most
CATCH_UP_SCAN = 1000  # roots one Catch up looks at, over all its pages
CATCH_UP_BATCH = 100  # roots read and checked together
CATCH_UP_SHOWN = 99  # `count` stops here (the sidebar badge), and the rail's `unread` with it
ATTENTION_SCAN = 500  # roots with open mentions and asks read for one Catch up, the newest first
ATTENTION_EACH = CATCH_UP_MESSAGES  # open mentions and asks read of one root, the newest first: what its card shows
DONE = 0  # a rail cursor's list that has no more rows
EVERYONE_REFUSED = ("home", "shared", "task", "meeting")
log = logging.getLogger(__name__)


# ----------------------------------------------------------------------------- shared SQL
def _audience():
    return "COALESCE(r.audience,'participants')"


def _is_dm():
    return f"{_audience()} IN ('personal','participants')"


def _group_dm():
    """A DM root that may hold two or more others: Python confirms each (`_others`)."""
    return (
        f"({_is_dm()} AND ((SELECT COUNT(*) FROM thread_members gm WHERE gm.thread_id=r.id)>=3 OR "
        "(CASE WHEN json_valid(r.participants) THEN json_array_length(r.participants) ELSE 0 END)>=3))"
    )


def _in(names_sql):
    """The reader is in root `r`: its starter, a member (or in a member group), following it or any thread under it,
    one of its participants (on non-task threads), or the task's owner or requester (on a task's own thread, where
    legacy `participants` entries can otherwise hold someone a bot once addressed who is not a party to the task).
    `:me` is the reader."""
    return (
        f"(r.owner_id=:me OR EXISTS (SELECT 1 FROM thread_members im WHERE im.thread_id=r.id AND im.actor IN "
        f"({names_sql})) OR r.id IN (SELECT COALESCE(s.root_id,s.id) FROM thread_followers f JOIN conversations s ON "
        f"s.id=f.thread_id WHERE f.actor=:me AND f.following=1 AND {T._SUBTREE_OPEN}) OR "
        f"({_audience()}<>'task' AND EXISTS (SELECT 1 FROM {T._PARTICIPANTS.format(r='r')} WHERE value=:me)) OR "
        f"({_audience()}='task' AND r.task_id IS NOT NULL AND EXISTS (SELECT 1 FROM tasks pt WHERE pt.id=r.task_id "
        "AND (pt.owner_id=:me OR pt.requester_id=:me))))"
    )


PINNED_SQL = (
    "(EXISTS (SELECT 1 FROM thread_pins p WHERE p.thread_id=r.id AND p.actor=:me AND p.pinned=1) OR "
    "(r.pinned_for_everyone_at IS NOT NULL AND NOT EXISTS (SELECT 1 FROM thread_pins p WHERE p.thread_id=r.id "
    "AND p.actor=:me AND p.pinned=0)))"
)


DM_MATCH_AUDIENCES = f"{_audience()} IN ('company','team','members','personal','participants')"
OPEN_ROOT = "r.parent_id IS NULL AND r.archived_at IS NULL AND r.closed_at IS NULL"
# The open roots a thread list can hold, read from the index of exactly these (migration
# 20261118222618_open_thread_titles) in the rail's title order: a few hundred roots, not every task thread. Its terms
# are the index's WHERE, so a query naming the index must AND them in.
OPEN_THREADS = f"{OPEN_ROOT} AND {DM_MATCH_AUDIENCES}"
OPEN_THREADS_FROM = "conversations r INDEXED BY conversations_open_thread_titles"


def root_open(c, v, within=None, args=None):
    """The roots the rail, Browse and Catch up list for this reader: not archived or closed, and not hidden for a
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


def _others(c, v, root, members):
    return [a for a in T._dm_members(c, root, rows=members) if a != v.actor]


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


def _views(c, v, rows, *, summaries=None):
    """Each root row as a list shows it: its whole subtree's unread and activity, its DM title, the reader's pin."""
    ids = [r["id"] for r in rows]
    if v._members is None:
        v._members = {}
    v._members.update(T._prefetch_members(c, v, ids))
    if not (v.is_person and v.admin(c)):  # an admin manages every thread without the owner check
        T.prime_owners(c, v, rows)
    summaries = T.subtree_summaries(c, v, ids) if summaries is None else summaries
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


# ----------------------------------------------------------------------------- the rail
_TITLE_ORDER = ("CASE WHEN TRIM(COALESCE(r.subject,''))='' THEN 1 ELSE 0 END", "lower(COALESCE(r.subject,''))")


def _title_page(c, v, where, args, after, limit, source="conversations r"):
    """Up to `limit` readable roots in title order (unnamed last) after `after`, and whether more follow. Rows the read
    check refuses are skipped, so a batch is read again past them."""
    rows, position = [], after
    fetch = limit + 20
    while True:
        cond, at = "", {}
        if position:
            cond = (
                " WHERE t_blank>:at_blank OR (t_blank=:at_blank AND (t_key>:at_key OR (t_key=:at_key AND id>:at_id)))"
            )
            at = {"at_blank": int(position[0]), "at_key": str(position[1]), "at_id": str(position[2])}
        sql = (
            f"SELECT * FROM (SELECT r.*, {_TITLE_ORDER[0]} AS t_blank, {_TITLE_ORDER[1]} AS t_key FROM {source} "
            f"WHERE {where}){cond} ORDER BY t_blank, t_key, id LIMIT :fetch"
        )
        page = c.execute(sql, {**args, **at, "fetch": fetch})
        found = [row for r in page if (row := T.thread_row(c, dict(r))) is not None]  # never None: a stored row
        T.prime_members(c, v, [r["id"] for r in found], roots=[r["id"] for r in found])
        task_privacy.prime_rooms(c, [r["id"] for r in found])  # each readable check's room and meeting provenance
        dms, members = [r["id"] for r in found if T.audience_of(r) in ("personal", "participants")], {}
        if dms:
            members = T._member_rows(c, v, dms)
        for r in found:
            position = [r["t_blank"], r["t_key"], r["id"]]
            if not T.thread_readable(c, v, r):
                continue
            if r["id"] in members and len(_others(c, v, r, members[r["id"]])) < 2:
                continue
            if len(rows) >= limit:
                return rows, True
            rows.append(r)
        if len(found) < fetch:
            return rows, False


def _rail_cursor(cursor):
    """A rail cursor: where `pinned` and `threads` each go on, or DONE."""
    position = _decode(cursor, 2)
    for part in position:
        if part != DONE and not (isinstance(part, list) and len(part) == 3):
            raise Problem("cursor", "Unknown cursor", 422)
    return position


def _rail_next(rows, items, more):
    if not more or not items:
        return DONE
    last = rows[len(items) - 1]
    return [last["t_blank"], last["t_key"], last["id"]]


_RAIL_KIND = f"({_audience()} IN ('company','team','members') OR {_group_dm()})"  # a thread or a group DM


def _rail_lists(c, v, marks):
    """(FROM, Pinned's WHERE, Threads' WHERE) for the rail's two title-ordered lists: open threads and group DMs the
    reader reads, pinned for them or (Threads) not pinned and theirs (`marks`: their member names). Both read the
    open-thread index (_RAIL_KIND admits only its audiences, so its terms change no answer) and test the finished-task
    check last, after every cheaper term."""
    readable = T.readable_sql(c, v, "r", per_row=True)  # the index's few hundred rows, each looked up by id
    base = [OPEN_THREADS, _RAIL_KIND, readable]
    open_task = task_open(c, v, " AND ".join(base), source=OPEN_THREADS_FROM, per_row=True)
    return (
        OPEN_THREADS_FROM,
        " AND ".join([*base, PINNED_SQL, open_task]),
        " AND ".join([*base, _in(marks), f"NOT {PINNED_SQL}", open_task]),
    )


def rail(c, v, *, cursor=None, limit=RAIL_LIMIT):
    """The reader's threads by title: {"pinned", "threads", "catch_up", "catch_up_ids", "dms", "next_cursor"}.
    `pinned` holds the ones pinned for them (threads pinned for everyone they read but never joined among them), at most
    PINNED_MAX a page; `threads` the others they are in. Both go on through `next_cursor` until each is done.
    `catch_up` is Catch up's count, `catch_up_ids` the roots it counts, `unread` the Catch up items the rail does not
    hold (`_unread_items`), and `dms` the unread in each one-teammate DM (bots and people), on the first page only (later
    pages: null, [], [] and {}). Count, ids and `unread` come from one Catch up walk, so they agree."""
    v = _viewer(v)
    limit = _limit(limit, RAIL_LIMIT, T.MAX_PAGE)
    first = not cursor
    pinned_at, threads_at = (None, None) if first else _rail_cursor(cursor)
    extra, marks = _names(v, c)
    args = {"me": v.actor, **extra}
    source, pinned_where, threads_where = _rail_lists(c, v, marks)
    v._members = {}
    try:
        pinned_rows, pinned_more = (
            ([], False) if pinned_at == DONE else _title_page(c, v, pinned_where, args, pinned_at, PINNED_MAX, source)
        )
        threads_rows, threads_more = (
            ([], False) if threads_at == DONE else _title_page(c, v, threads_where, args, threads_at, limit, source)
        )
        rows = pinned_rows + threads_rows
        pairs = T._one_dm_pairs(c, v) if first else {}
        summaries = T.subtree_summaries(c, v, list(dict.fromkeys([r["id"] for r in rows] + list(pairs))))
        shown = _views(c, v, rows, summaries=summaries)
    finally:
        v._members = None
    pinned_items, pinned_cut = _fits([shown[r["id"]] for r in pinned_rows], T.MAX_PAGE_BYTES // 4)
    thread_items, threads_cut = _fits([shown[r["id"]] for r in threads_rows], T.MAX_PAGE_BYTES // 2)
    position = [
        _rail_next(pinned_rows, pinned_items, pinned_more or pinned_cut),
        _rail_next(threads_rows, thread_items, threads_more or threads_cut),
    ]
    found = _first(_walk(c, v, _flags(c, v)), CATCH_UP_SHOWN) if first else []
    return {
        "pinned": pinned_items,
        "threads": thread_items,
        "catch_up": len(found) if first else None,
        "catch_up_ids": [it["row"]["id"] for it in found],
        "unread": _unread_items(c, v, found, _RAIL_KIND, args, marks),
        "dms": T.one_dm_unread(c, v, pairs=pairs, summaries=summaries) if first else {},
        "next_cursor": None if position == [DONE, DONE] else _encode(position),
    }


def _unread_items(c, v, found, kind, args, marks):
    """The Catch up items (`_walk`'s, in its order: mentions first, then newest activity) that the rail does not hold, as
    the rail's Unread rows: {id, title, name, audience, dm_with, dm_with_count, home_actor, new_count, mention, task_id,
    last_message_at}. A root is on the rail when it is a thread or group DM (`kind`) the reader is in or has pinned."""
    if not found:
        return []
    rows = {it["row"]["id"]: it["row"] for it in found}
    held = set()
    for part in H.chunks(list(rows)):
        marks_ids = ",".join(f":id{i}" for i in range(len(part)))
        held.update(
            r[0]
            for r in c.execute(
                f"SELECT r.id FROM conversations r WHERE r.id IN ({marks_ids}) AND {kind} "
                f"AND ({_in(marks)} OR {PINNED_SQL})",
                {**args, **{f"id{i}": rid for i, rid in enumerate(part)}},
            )
        )
    dms = [r for rid, r in rows.items() if rid in held and T.audience_of(r) in ("personal", "participants")]
    if dms:
        members = T._member_rows(c, v, [r["id"] for r in dms])
        held -= {r["id"] for r in dms if len(_others(c, v, r, members[r["id"]])) < 2}
    off = [it for it in found if it["row"]["id"] not in held]
    _count_exact(c, v, off)
    with_dm = T.dm_with(c, v, [it["row"] for it in off])
    _prime_names(c, v, [it["row"] for it in off])
    out = []
    for it in off:
        r = it["row"]
        title = T._shown_title(c, v, r)
        audience = T.audience_of(r)
        dm = with_dm.get(r["id"]) or {}
        out.append(
            {
                "id": r["id"],
                "title": title,
                "name": T._name(c, v, r, title),
                "audience": audience,
                "dm_with": dm.get("dm_with") or [],
                "dm_with_count": int(dm.get("dm_with_count") or 0),
                "home_actor": T.home_owner(r) if audience in T.HOME_AUDIENCES else None,
                "new_count": it["new_count"],
                "new_count_partial": not it.get("exact", True),
                "mention": it["mention"],
                "task_id": r.get("task_id"),
                "last_message_at": r.get("last_message_at"),
            }
        )
    return out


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
    is the thread view and its `member_count` (its members and followers). Following one puts it in the rail."""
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
    found = (
        f"SELECT m.id, m.conversation_id, {PLAIN} AS plain, COALESCE(cv.root_id, cv.id) AS root, m.created_at "
        "FROM message_deliveries d INDEXED BY message_deliveries_addressed CROSS JOIN messages m ON m.id=d.message_id "
        "CROSS JOIN conversations cv ON cv.id=m.conversation_id "
        f"WHERE d.recipient=? AND {ADDRESSED} AND m.sender_id<>? "
        f"AND {H.delivery_counts_sql('m', 'd.recipient', 'd.reason')} "
        "AND m.deleted_at IS NULL AND m.superseded_at IS NULL AND (m.kind<>'ask' OR m.answered_by_id IS NULL) "
        "AND cv.task_id IS NULL AND cv.closed_at IS NULL AND cv.archived_at IS NULL "
        f"AND NOT (d.reason='reply' AND m.sender_id LIKE 'bot:%' AND {_bot_home('cv')}) "
        "AND NOT EXISTS (SELECT 1 FROM messages r WHERE r.conversation_id=m.conversation_id AND r.sender_id=? "
        "AND r.created_at>m.created_at AND r.deleted_at IS NULL) "
        "AND (m.sender_id LIKE 'human:%' OR m.kind='ask' OR d.reason IN ('mention','reply'))"
        + (f" AND {OPEN_FOR_READER}" if open_only else "")
    )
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
    for hold in holds:
        place = org_rule_check.held_thread(c, v, hold["id"])
        row = T.thread_row(c, place) if place else None
        if row is not None:
            held.add(row.get("root_id") or row["id"])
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


def _unread_groups(c, v, roots):
    """({root id: new messages the reader surely may read}, {root id: {thread id: messages that can hide}}, {thread id:
    the oldest message in it that can hide}) for these roots' open subtrees: subtree_summaries' unread, through the
    thread check for each sub-thread (at most CATCH_UP_THREADS a root). A plain message counts here in SQL; a restricted
    one, or any in a migrated Home, can hide and waits for the per-message check (`_hidden_window`)."""
    legacy = T._legacy_homes(c)
    groups = []
    for part in H.chunks(list(roots)):
        unread_sql, args = T._subtree_unread_sql(c, v, part)
        groups += [
            dict(r)
            for r in c.execute(
                f"WITH unread AS ({unread_sql}) SELECT root, thread, plain, n, oldest FROM ("
                "SELECT root, thread, SUM(plain) AS plain, COUNT(*) AS n, "
                "MIN(CASE WHEN NOT plain OR thread IN (SELECT value FROM json_each(:legacy)) "
                "THEN printf('%020d',seq)||id END) AS oldest, "
                "ROW_NUMBER() OVER (PARTITION BY root ORDER BY last_unread_seq DESC) AS k "
                "FROM unread GROUP BY thread) WHERE k<=:cap",
                {**args, "legacy": json.dumps(sorted(legacy)), "cap": CATCH_UP_THREADS},
            )
        ]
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
        unread_sql, args = T._subtree_unread_sql(c, v, part)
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


def _readable_new(c, v, roots, left, later=0):
    """{root id: (new messages the reader may read, at least; whether that is every one)} for Catch up's walk, which
    only asks whether a root has one. A root with a plain new message has it; any other is checked a message at a time,
    oldest first, in rounds of 1, 4, 16, ... places a sub-thread, every root having its turn before any has more, until
    one passes or every message that can hide has been checked. `left` ([checks left]) is the walk's budget,
    CATCH_UP_HIDDEN over all its batches, and `later` the roots a later batch could still bring: past a root's first check
    one check each is kept for them, so every root of the walk gets its first check before any root gets more. A root still unproved when the budget runs out is left
    out and recorded (`catch_up_unchecked`, in the flight recorder's events)."""
    sure, hidden, oldest = _unread_groups(c, v, roots)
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
    """Give these Catch up items (the cards on a page, the rail's Unread rows) their whole count: every new message of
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


def _walk(c, v, flags, after=None, include_held=True, settled=None):
    """Catch up's items in order, read a batch at a time: the roots that mention the reader first, then the rest, each
    newest activity first. With `include_held` False a root held for the reader's review is an item only for what else
    is in it (the Inbox lists the held write in its Tasks lane). At most CATCH_UP_SCAN roots are looked at in all: a page's cursor carries how many came
    before it, so a later page goes on from there and pages, `count` and `catch_up_ids` agree. Each phase's roots are
    ordered once, up to what is left of CATCH_UP_SCAN, then read whole and checked a batch at a time. Each item is
    {"row", "rank", "activity", "mention", "new_count", "unread", "attention", "scanned"}. A root `settled` names (as
    `_flags` takes it) is not looked at, so it takes none of the CATCH_UP_SCAN places either."""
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
    maybe_new_ids = sorted(set(flagged) | set(T.maybe_unread_roots(c, v)))
    if not maybe_new_ids:
        return
    args = {
        "me": v.actor,
        "flagged": json.dumps(flagged),
        # The roots `new` below can admit, read by id: some thousands, where the company has tens of thousands.
        "maybe_new": json.dumps(maybe_new_ids),
        "mentions": json.dumps(sorted(mentions)),
        "history": json.dumps(history),
        "to_viewer": json.dumps(sorted(thread_views.to_viewer_ids(c, v))),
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
        f"({is_mention} OR NOT EXISTS (SELECT 1 FROM thread_followers mf WHERE mf.thread_id=r.id "
        "AND mf.actor=:me AND mf.notify='muted'))"
    )
    # The reader's own roots with something new, before the readable check: building it reads what they may see, which a
    # reader with nothing new never needs. Each term is asked once a root here, and never again as the walk orders them.
    # `mine` goes first: most candidates are other people's tasks, and `new` looks for a message in every thread of one.
    args["maybe_new"] = _passing(c, [mine, unmuted, new], args)
    if settled is not None:  # asked of the reader's own roots alone: it reads each one's task and Done mark
        own = json.loads(args["maybe_new"])
        args["maybe_new"] = json.dumps(sorted(set(own) - settled(own)))
    if args["maybe_new"] == "[]":
        return
    args["maybe_new"] = _passing(c, [T.readable_sql(c, v, "r", per_row=True)], args)
    if args["maybe_new"] == "[]":
        return
    scanned = int(after[3]) if after else 0
    left = [CATCH_UP_HIDDEN]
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
        order = _open_tasks(
            c,
            v,
            c.execute(
                f"SELECT id, activity, task_id FROM (SELECT r.id, r.task_id, {ACTIVITY} AS activity FROM {WALK_FROM} "
                f"WHERE {OPEN_ROOT} AND {phase}){cond} ORDER BY activity DESC, id DESC",
                {**args, **at},
            ).fetchall(),
        )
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
            counts = _readable_new(c, v, [i for i in readable if i not in skip], left, later)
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
        shown = {row[0] for row in part if row[2] is None}
        if len(shown) < len(part):
            args = {"maybe_new": json.dumps([row[0] for row in part if row[2] is not None])}
            shown.update(json.loads(_passing(c, [task_open(c, v, "1", args, source=WALK_FROM, per_row=True)], args)))
        yield from (row for row in part if row[0] in shown)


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
    ranked thread list for it. One read of the followed roots, their members and their subtree counts."""
    v = _viewer(v)
    if not v.is_person:
        return []
    ids = [
        r[0]
        for r in c.execute(
            "SELECT cv.id FROM thread_followers f JOIN conversations cv ON cv.id=f.thread_id WHERE f.actor=? "
            "AND f.following=1 AND cv.parent_id IS NULL AND cv.closed_at IS NULL AND cv.archived_at IS NULL "
            "AND COALESCE(cv.audience,'participants')='personal' ORDER BY cv.id",
            (v.actor,),
        )
    ]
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
    attention_all = [mid for it in page for mid in it["attention"]]
    if attention_all:
        H.prime_messages(c, attention_all)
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
        messages, rest, used = _new_messages(
            c, v, it["row"], it["attention"], it["unread"], budget - head_size, force=not items
        )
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


def _new_messages(c, v, root, attention_ids, unread, budget, *, force=False):
    """([message], more, bytes used): the new messages of a root's open subtree for the reader, in tree order (a message,
    then the sub-thread under it), the first CATCH_UP_MESSAGES that pass the per-message check and fit `budget` bytes
    (a message that does not fit goes clipped; with `force`, the first one always goes), and how many more the reader
    may read (`unread`, the walk's count, plus the open mentions and asks already read). An open mention's or ask's own
    message is among them even when it was read. Candidates are taken in tree order from every unread sub-thread (at
    most CATCH_UP_THREADS), a few per thread at a time, and at most CATCH_UP_READS batches are read whole."""
    import heapq

    mark, subtree, unread_sql = T._subtree_mark(c, v), T._SUBTREE.format(me="?"), T.unread_message_sql()
    places = {
        r["id"]: dict(r)
        for r in c.execute(
            f"SELECT s.id, s.path FROM {subtree}WHERE (s.root_id=? OR s.id=?) AND {T._SUBTREE_OPEN} "
            f"AND s.last_unread_seq>{mark} ORDER BY s.last_unread_seq DESC LIMIT ?",
            (v.actor, root["id"], root["id"], CATCH_UP_THREADS),
        )
    }
    extras, total = [], int(unread or 0)
    att_threads = {}
    if attention_ids:
        H.prime_messages(c, attention_ids)
        att_messages = [(mid, found) for mid in attention_ids if (found := H.message(c, mid))]
        att_cids = list(dict.fromkeys(m["conversation_id"] for _, m in att_messages if m.get("conversation_id")))
        if att_cids:
            att_threads, _ = T.read_threads(c, v, att_cids)
        matching = []
        for mid, found in att_messages:
            place = att_threads.get(found["conversation_id"])
            if not place or (place.get("root_id") or place["id"]) != root["id"]:
                continue
            matching.append((mid, found, place))
        unread_mids = set()
        if matching:
            for part in H.chunks(list(dict.fromkeys(mid for mid, _, _ in matching))):
                unread_mids.update(
                    r[0]
                    for r in c.execute(
                        f"SELECT m.id FROM {subtree}JOIN messages m ON m.conversation_id=s.id AND m.seq>{mark} "
                        f"WHERE m.id IN ({','.join('?' * len(part))}) AND {unread_sql}",
                        (v.actor, *part, v.actor, v.actor),
                    )
                )
        for mid, found, place in matching:
            new = mid in unread_mids
            total += not new  # an unread one is in `unread` already
            if new and place["id"] in places:
                continue  # its thread's candidates hold it
            places.setdefault(place["id"], {"id": place["id"], "path": place.get("path")})
            extras.append({"id": mid, "conversation_id": place["id"], "seq": int(found.get("seq") or 0)})
    missing_places = [t for t in places if t != root["id"] and t not in att_threads]
    rows = {t: att_threads[t] for t in places if t != root["id"] and t in att_threads}
    if missing_places:
        fetched, _ = T.read_threads(c, v, missing_places)
        rows.update(fetched)
    places = {t: p for t, p in places.items() if t == root["id"] or (rows.get(t) and T.thread_readable(c, v, rows[t]))}
    # A message's place in tree order: the seqs of the messages its thread hangs from, then its own.
    paths = {tid: [p for p in str(t.get("path") or f"/{tid}/").split("/") if p] for tid, t in places.items()}
    anchors = {}
    for part in H.chunks(sorted({p for path in paths.values() for p in path[1:]})):
        for r in c.execute(
            "SELECT s.id, (SELECT seq FROM messages WHERE id=s.parent_message_id) FROM conversations s "
            f"WHERE s.id IN ({','.join('?' * len(part))})",
            part,
        ):
            anchors[r[0]] = int(r[1] or 0)
    keys = {tid: [anchors.get(p, 0) for p in path[1:]] for tid, path in paths.items()}
    per = CATCH_UP_MESSAGES + 5
    heap, left, last, full, extra_ids = [], {}, {}, set(), {m["id"] for m in extras}

    def take(found):
        for m in found:
            tid = m["conversation_id"]
            last[tid] = max(last.get(tid, 0), m["seq"])
            if m["id"] in extra_ids:
                continue  # it goes once, as an open mention's or ask's message
            heapq.heappush(heap, (keys[tid] + [m["seq"]], m["id"], tid))
            left[tid] = left.get(tid, 0) + 1

    light = f"SELECT m.id, m.conversation_id, m.seq FROM {subtree}JOIN messages m ON m.conversation_id=s.id AND m.seq>{mark} "
    for part in H.chunks(list(places)):
        found = [
            dict(r)
            for r in c.execute(
                f"SELECT id, conversation_id, seq FROM (SELECT m.id, m.conversation_id, m.seq, ROW_NUMBER() OVER "
                f"(PARTITION BY m.conversation_id ORDER BY m.seq) AS n FROM {subtree}JOIN messages m ON "
                f"m.conversation_id=s.id AND m.seq>{mark} WHERE s.id IN ({','.join('?' * len(part))}) AND {unread_sql}) "
                "WHERE n<=?",
                (v.actor, *part, v.actor, v.actor, per),
            )
        ]
        counted = {}
        for m in found:
            counted[m["conversation_id"]] = counted.get(m["conversation_id"], 0) + 1
        full.update(t for t, n in counted.items() if n >= per)
        take(found)
    for m in extras:
        if m["conversation_id"] in places:
            heapq.heappush(heap, (keys[m["conversation_id"]] + [m["seq"]], m["id"], ""))

    def pop():
        _, mid, tid = heapq.heappop(heap)
        if tid:
            left[tid] -= 1
            if not left[tid] and tid in full:
                full.discard(tid)
                more = [
                    dict(r)
                    for r in c.execute(
                        f"{light}WHERE s.id=? AND m.seq>? AND {unread_sql} ORDER BY m.seq LIMIT ?",
                        (v.actor, tid, last[tid], v.actor, v.actor, per),
                    )
                ]
                if len(more) >= per:
                    full.add(tid)
                take(more)
        return mid

    known = v.known(c)
    out, used, cut, reads = [], 0, False, 0
    while heap and not cut and len(out) < CATCH_UP_MESSAGES and reads < CATCH_UP_READS:
        reads += 1
        chunk = []
        while heap and len(chunk) < per:
            chunk.append(pop())
        found = {
            r["id"]: dict(r)
            for r in c.execute(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(chunk))})", chunk)
        }
        _prime(c, list(found.values()))
        marks = T.reactions(c, chunk)
        for mid in chunk:
            m = found.get(mid)
            if m is None or not T.message_readable(c, v, m, thread_checked=True):
                continue
            item = {**known.message(T._message_out(m)), "depth": len(paths[m["conversation_id"]]) - 1}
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
    return out, max(0, total - len(out)), used
