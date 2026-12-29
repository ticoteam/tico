# pyright: strict
"""C4, read state: read marks (`mark_read`, `mark_all_read`), what is unread (`unread`, `unread_message_sql`), revived
roots, a task thread's open and hidden checks, and the sub-thread summaries.

Split out of threads.py, which re-exports every name here, so `threads.mark_read` and `from .threads import ...`
callers are unchanged. This module imports nothing from threads at load, so threads can import it; it reaches threads'
names (its own moved ones too) through `_T()` when it runs, so a test that patches `threads.MANY_DELIVERIES` patches every
caller. The contract is docs/dev/threads-contract.md.
"""

import json
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from . import read_cache
from .store import H as _hubdb

H: Any = _hubdb  # hubdb is partly typed: read it as Any, as the strict hubdb splits read their untyped modules

# What threads re-exports: the private ones too, which threads itself and its callers use.
__all__ = [
    "mark_read",
    "_read_to",
    "task_opened",
    "mark_all_read",
    "unread_message_sql",
    "unread",
    "DM_WITH_SHOWN",
    "_SUBTREE",
    "_SUBTREE_OPEN",
    "FINISHED_TASKS",
    "_finish_sql",
    "revived_roots",
    "REVIVED_CHUNK",
    "revived_within",
    "_revived_roots",
    "_revival_checked",
    "prime_checks",
    "task_open_sql",
    "task_hidden",
    "_subtree_mark",
    "MANY_DELIVERIES",
    "_many_deliveries",
    "_subtree_unread_sql",
    "subtree_summaries",
    "_backfill_floor",
    "unread_dms",
]


def _T() -> Any:
    from . import threads

    return threads


# ----------------------------------------------------------------------------- C4: read state
def mark_read(c: Any, v: Any, thread_id: Any, seq: Any):
    """Advance the viewer's read mark in this thread (max wins: another device may be ahead)."""
    T = _T()
    v = T.viewer(None, v)
    _, _, row = T._require_thread(c, v, thread_id)
    seq = min(max(int(seq or 0), 0), int(row.get("last_seq") or 0))
    return {"thread_id": row["id"], "last_read_seq": T._read_to(c, row, v.actor, seq)}


def _read_to(c: Any, row: Any, actor: Any, seq: Any):
    """Move `actor`'s read mark in a thread up to `seq` (never back), and read the deliveries up to it. Returns the mark."""
    _read_each(c, actor, [(row["id"], seq)])
    got = c.execute(
        "SELECT last_read_seq FROM thread_followers WHERE thread_id=? AND actor=?", (row["id"], actor)
    ).fetchone()
    return got[0] if got else seq


def _read_each(c: Any, actor: Any, marks: "list[tuple[Any, int]]"):
    """`_read_to` for each (thread id, seq) in `marks`, in one statement for the read marks and one for the deliveries.
    A bot's deliveries are its runs' to finish, never read here."""
    T = _T()
    now = T._now()
    c.execute(
        "INSERT INTO thread_followers(id,thread_id,actor,following,notify,reason,last_read_seq,created_at,"
        "updated_at) SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]'),?,0,'live','read',"
        "json_extract(value,'$[2]'),?,? FROM json_each(?) WHERE true ON CONFLICT(thread_id,actor) DO UPDATE SET "
        "last_read_seq=MAX(last_read_seq,excluded.last_read_seq), updated_at=excluded.updated_at "
        "WHERE excluded.last_read_seq>last_read_seq",
        (actor, now, now, json.dumps([(T._new_id(), *mark) for mark in marks])),
    )
    if H.is_bot(actor):
        return
    # CROSS JOIN keeps the threads outermost: each is one seek for this reader's deliveries there.
    c.execute(
        "UPDATE message_deliveries SET state='read', read_at=?, updated_at=? WHERE id IN (SELECT d.id "
        "FROM json_each(?) t CROSS JOIN message_deliveries d ON d.thread_id=json_extract(t.value,'$[0]') "
        "AND d.recipient=? AND d.state IN ('pending','delivered') CROSS JOIN messages m ON m.id=d.message_id "
        "AND m.conversation_id=d.thread_id AND m.seq<=json_extract(t.value,'$[1]'))",
        (now, now, json.dumps(marks), actor),
    )


def task_opened(c: Any, conversation: Any, actor: Any, requester: Any, notice: Any):
    """A task's own thread, as hubdb.task_create makes it (a thread of its own, not a chat it was filed from). Its maker
    reads the thread up to now, so the notice their own action wrote is not unread for them. The requester gets no
    delivery for the "New task from" notice: it is task news (hubdb.task_news), shown on the task only."""
    T = _T()
    row = T.thread_row(c, conversation["id"])
    if row is None:
        return
    if H.is_human(actor):
        T._read_to(c, row, actor, int(row.get("last_seq") or 0))
    message = H.message(c, notice["id"]) if notice and notice.get("id") else None
    if message and H.is_human(requester) and requester != actor:
        T._insert_delivery(c, message, requester, row, T.root_of(c, row), "none", "member")


def mark_all_read(c: Any, v: Any, thread_id: Any, ago_ms: Any = None):
    """Read up to now in the thread and every sub-thread under it; with `ago_ms`, only what was written by then."""
    T = _T()
    v = T.viewer(None, v)
    row = T.require(c, v, thread_id)
    path = row.get("path") or f"/{row['id']}/"
    by = None
    if ago_ms:
        by = (datetime.now(timezone.utc) - timedelta(milliseconds=ago_ms)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    ids = [
        sub["id"]
        for sub in c.execute(
            "SELECT id FROM conversations WHERE path LIKE ? ESCAPE '\\'",
            (path.replace("%", "\\%").replace("_", "\\_") + "%",),
        )
    ]
    # Each sub-thread keeps its own check (its task, meeting or grant can be narrower than the root's), on rows read
    # together. All are checked before the first write, which drops those rows from the snapshot.
    from . import task_privacy

    cast(Any, task_privacy).prime_rooms(c, ids)
    marks, writes = cast("list[tuple[Any, int]]", []), cast("set[Any]", set())
    for thread in ids:
        sub = T.require(c, v, thread)
        task = sub.get("task_id")
        if task not in writes:  # who may write is asked once a task: nothing else about the thread changes it
            H._writer(c, v.actor, task_id=task)
            writes.add(task)
        marks.append((sub["id"], int(sub.get("last_seq") or 0)))
    if by:
        upto = cast("dict[Any, Any]", {})
        for part in H.chunks(ids):
            upto.update(
                c.execute(
                    "SELECT conversation_id, MAX(seq) FROM messages WHERE conversation_id IN (%s) AND created_at<=? "
                    "GROUP BY conversation_id" % ",".join("?" * len(part)),
                    (*part, by),
                ).fetchall()
            )
        marks = [(i, min(max(int(upto.get(i) or 0), 0), last)) for i, last in marks]
    _read_each(c, v.actor, marks)
    return {"threads": len(ids)}


def unread_message_sql(m: Any = "m", *, me: Any = "?", delivery: Any = None):
    """What makes a message unread for a reader once it is past their mark (contract §5), as SQL over a messages row:
    written by a person or delivered to the reader, not their own, not withdrawn by its author (thread_edits.
    withdraw_mentions), and not history written back. Takes the reader's actor twice. Every surface
    that counts unread (the thread, the sidebar, DMs, email digests) reads this one rule. `delivery`, when given, is the
    already joined unique delivery for this message and reader; `me` can name a shared SQL parameter."""
    T = _T()
    delivered = (
        H.delivery_counts_sql(m, delivery + '.recipient', delivery + '.reason')
        if delivery
        else f"EXISTS (SELECT 1 FROM message_deliveries unread_d WHERE unread_d.message_id={m}.id "
        f"AND unread_d.recipient={me} AND {H.delivery_counts_sql(m, 'unread_d.recipient', 'unread_d.reason')})"
    )
    return (
        f"{m}.deleted_at IS NULL AND {m}.withdrawn_at IS NULL AND {m}.sender_id<>{me} AND NOT {T._backfill_sql(m)} "
        f"AND ({m}.sender_id LIKE 'human:%' OR {delivered})"
    )


def unread(c: Any, v: Any, thread_id: Any, *, follower: Any = None):
    """{unread, activity}: messages after the viewer's mark written by a person or delivered to the viewer (not their
    own) count; other bot posts only make it active."""
    T = _T()
    v = T.viewer(None, v)
    row = T.thread_row(c, thread_id)
    if row is None:
        return {"unread": 0, "activity": False}
    f = (
        follower
        if follower is not None
        else c.execute(
            "SELECT last_read_seq FROM thread_followers WHERE thread_id=? AND actor=?", (row["id"], v.actor)
        ).fetchone()
    )
    # No follower row: the viewer has read nothing here, so the mark is 0 and the contract's rule counts every human or
    # addressed message (a deliveries-only count missed the humans in a sub-thread the viewer never followed).
    # What the migration carried over is never unread (no read marks came with it), nor is imported history.
    mark = max(0 if f is None else (f[0] if not isinstance(f, int) else f), T._backfill_floor(c, v))
    if int(row.get("last_seq") or 0) <= mark:
        return {"unread": 0, "activity": False}
    n = c.execute(
        f"SELECT COUNT(*) FROM messages m WHERE m.conversation_id=? AND m.seq>? AND {T.unread_message_sql()}",
        (row["id"], mark, v.actor, v.actor),
    ).fetchone()[0]
    return {"unread": n, "activity": True}


# How many of a DM's other people a thread view names; a title shows three and counts the rest.
DM_WITH_SHOWN = 4
# The threads of a root that are not archived or closed, with the viewer's mark in each (`_subtree_mark`): what its row
# in a list sums up.
_SUBTREE = "conversations s LEFT JOIN thread_followers f ON f.thread_id=s.id AND f.actor={me} "
_SUBTREE_OPEN = "s.archived_at IS NULL AND s.closed_at IS NULL"


FINISHED_TASKS = "'done','closed'"


def _finish_sql(t: Any = "t"):
    """SQL: when the task `t` last finished: its latest move into a Done or Closed stage, else its timestamps."""
    return (
        f"COALESCE((SELECT MAX(h.created_at) FROM history_events h WHERE h.subject_type='task' "
        f"AND h.subject_id={t}.id AND h.kind='move' "
        f"AND h.new IN (SELECT id FROM stages WHERE kind IN ('done','closed'))),"
        f"{t}.closed_at,{t}.done_at,{t}.updated_at)"
    )


def revived_roots(c: Any, v: Any, roots: Any = None, *, per_row: Any = False):
    """The root ids (of `roots`, else every finished-task thread) that a post the viewer reads brings back. A plain post
    (not restricted, no legacy audience) is counted in SQL by task_open_sql. A restricted or legacy post is read as any
    other message is (message_readable: its thread, task privacy, meetings, legacy readers), so a reader who may not
    read it is not shown that the thread has moved again. The posts are read whole and their checks primed together
    (`prime_checks`), and the answer for every root is kept for the snapshot: the rail and its Catch up walk both ask."""
    T = _T()
    v = T.viewer(None, v)
    if roots is None:
        from . import task_privacy

        # Everything readable_sql and the per-message checks read from the viewer, so a snapshot that ever serves two
        # viewers never hands one the other's answer.
        key = ("revived_roots", repr(cast(Any, task_privacy).actor(v.who)), v.role, v.runner_turn)
        return read_cache.value(c, key, lambda: T._revived_roots(c, v, None), shared=True)
    return T._revived_roots(c, v, roots, per_row=per_row)


REVIVED_CHUNK = 400  # roots per revival query when a caller names them (revived_within)


def revived_within(c: Any, v: Any, within: Any, args: Any = None, *, source: Any = "conversations r"):
    """revived_roots for only the finished-task roots that match `within` (SQL over a conversations row `r`, with
    `args`): the roots a caller's own query could return, so a page that lists no task threads (the rail's lists,
    Browse) checks none, and Catch up checks only the ones its walk reaches, not every finished task in the company.
    Each root's answer is kept for the snapshot, so the rail's lists and its Catch up walk check a root once. `source`
    is the FROM naming `r` (an INDEXED BY whose WHERE terms `within` holds)."""
    T = _T()
    v = T.viewer(None, v)
    roots = [
        row[0]
        for row in c.execute(
            # The task's status by its key, per row: a caller's `within` that names its few roots by id is read from
            # them, never crossed with every finished task's id.
            f"SELECT r.id FROM {source} WHERE r.parent_id IS NULL AND EXISTS (SELECT 1 FROM tasks ft "
            f"WHERE ft.id=r.task_id AND ft.status IN ({T.FINISHED_TASKS})) AND ({within})",
            args or {},
        )
    ]
    if not roots:
        return frozenset()
    from . import task_privacy

    values = read_cache.cache(c)
    key = ("revived_root", repr(cast(Any, task_privacy).actor(v.who)), v.role, v.runner_turn)
    known: dict[Any, Any] = values.setdefault(key, {}) if values is not None else {}
    missing = sorted({root for root in roots if root not in known})
    for start in range(0, len(missing), T.REVIVED_CHUNK):
        part = missing[start : start + T.REVIVED_CHUNK]
        found = T._revived_roots(c, v, part, per_row=True)
        known.update({root: root in found for root in part})
    return frozenset(root for root in roots if known[root])


REVIVED_PLACES = 21  # places of each root's posts one statement finds: the first three rounds' (1, 4 and 16)


def _revived_roots(c: Any, v: Any, roots: Any, *, per_row: Any = False):
    """The roots (of `roots`, else every finished-task root) that a restricted or legacy post the viewer reads, after
    the task's finish, brings back. Each root's finish is worked out once (a materialized table of the roots), not
    once per post. Named roots have their posts' places found once for the first REVIVED_PLACES, not once a round, and
    their posts read whole oldest first in rounds of 1, 4, 16, ... places a root, and a root
    is done at its first post that passes, so a root with many posts after its finish reads few; every round reads
    only the roots still unproved that filled their last round, until none is left, so each answer is exact. `per_row`:
    the roots are few (at most REVIVED_CHUNK), so their readable check is readable_sql's per-row form, not the list of
    every readable root it otherwise builds."""
    T = _T()
    finished = (
        f"SELECT r.id AS root, {T._finish_sql('t')} AS finish FROM tasks t JOIN conversations r ON r.task_id=t.id "
        f"AND r.parent_id IS NULL WHERE t.status IN ({T.FINISHED_TASKS}) "
        f"AND {T.readable_sql(c, v, 'r', per_row=per_row)}"
    )
    posts = (
        "FROM fin JOIN conversations s ON s.root_id=fin.root JOIN messages m ON m.conversation_id=s.id "
        "WHERE m.kind<>'notice' AND m.deleted_at IS NULL "
        "AND (m.restricted IS NULL OR m.restricted<>0 OR m.legacy_audience IS NOT NULL) AND m.created_at>fin.finish"
    )
    if roots is None:
        rows = c.execute(f"WITH fin AS MATERIALIZED ({finished}) SELECT fin.root AS revived_root, m.* {posts}")
        return frozenset(T._revival_checked(c, v, rows, set()))
    found: set[Any] = set()
    waiting, low, size = sorted(roots), 0, 1
    placed: list[Any] = []  # (post id, root, place) of the places up to `upto`
    upto = 0
    while waiting:
        if low >= upto:
            upto = low + max(size, REVIVED_PLACES)
            placed = c.execute(
                f"WITH fin AS MATERIALIZED ({finished} AND r.id IN {T._qlist(waiting)}) SELECT mid, root, k FROM "
                "(SELECT fin.root AS root, m.id AS mid, ROW_NUMBER() OVER (PARTITION BY fin.root "
                f"ORDER BY m.created_at, m.id) AS k {posts}) WHERE k>? AND k<=?",
                (low, upto),
            ).fetchall()
        asked = set(waiting)
        root_of = {mid: root for mid, root, k in placed if low < k <= low + size and root in asked}
        rows = [
            {**dict(row), "revived_root": root_of[row["id"]]}
            for part in H.chunks(list(root_of))
            for row in c.execute(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(part))})", part)
        ]
        read: dict[Any, int] = {}
        for row in rows:
            read[row["revived_root"]] = read.get(row["revived_root"], 0) + 1
        T._revival_checked(c, v, rows, found)
        # A root that filled its round may hold more posts; one that read fewer has none left.
        waiting = [root for root in waiting if root not in found and read.get(root, 0) == size]
        low, size = low + size, size * 4
    return frozenset(found)


def _revival_checked(c: Any, v: Any, stored: Any, found: Any):
    """Add to `found` the root (`revived_root`) of each of these stored posts that passes its own thread's check and the
    per-message check, their checks primed together; a root already in `found` is not checked again. `found`."""
    T = _T()
    from . import task_privacy

    rows: list[Any] = []
    for m in stored:
        message = dict(m)
        root_id = message.pop("revived_root")
        if root_id not in found:
            rows.append((root_id, message))
    if not rows:
        return found
    T.prime_checks(c, [message for _, message in rows])
    # Each post's own thread (a sub-thread may be narrower than its root) in one read, then the per-message check.
    places, _ = T.read_threads(c, v, [message["conversation_id"] for _, message in rows])
    cast(Any, task_privacy).prime_rooms(c, list(places))
    tasks = {p["task_id"] for p in places.values() if p.get("task_id")}
    H.prime_tasks(c, tasks, with_tags=False)  # the thread checks read each task row; the per-message checks its parties
    cast(Any, task_privacy)._task_rows(c, tasks)
    for root_id, message in rows:
        place = places.get(message["conversation_id"])
        if (
            root_id not in found
            and place is not None
            and T.thread_readable(c, v, place)
            and T.message_readable(c, v, message, thread_checked=True)
        ):
            found.add(root_id)
    return found


def prime_checks(c: Any, rows: Any):
    """Before the per-message check of these stored rows: seed the message lookups with them and the messages they reply
    to, the tasks and pages their refs name, and runs named by either together, so a reader
    with hundreds of bot replies to check costs a fixed number of statements, not several per reply."""
    if not rows:
        return
    from . import provenance_clock, task_privacy

    ancestry = H.prime_message_rows(c, rows) or rows
    runs, every = cast("set[Any]", set()), cast("list[Any]", [H._json(r["refs"], {}) or {} for r in ancestry])
    for refs in every:
        run = cast("dict[str, Any]", refs).get("run") if isinstance(refs, dict) else None
        aid = (cast("dict[str, Any]", refs).get("turn_id") if isinstance(refs, dict) else None) or (
            cast("dict[str, Any]", run).get("attempt_id") if isinstance(run, dict) else None
        )
        if isinstance(aid, str) and aid:
            runs.add(aid)
    cast(Any, task_privacy).prime_references(c, every)  # the tasks and pages their refs could name
    # A run whose tasks were worked out since the last provenance change needs only its messages; the rest (after any
    # new message, so most loads) get their whole provenance read together.
    cast(Any, task_privacy).prime_attempts(
        c, [aid for aid in runs if not cast(Any, provenance_clock).known(c, ("attempt_tasks", aid))]
    )
    cast(Any, task_privacy).prime_attempt_messages(c, runs)
    cast(Any, task_privacy).prime_reply_chains(c, runs)


def task_open_sql(c: Any, v: Any, r: Any = "r", revived: Any = frozenset(), *, per_row: Any = False):
    """SQL: a thread on a task is open unless its task is done or closed and no post the viewer reads has come
    since: a plain post in its subtree (readable_sql on the sub-thread), or a root in `revived` (revived_roots). A notice
    (what the task's own changes write into its thread) is not a post. The finish is the task's latest move to Done or Closed, so
    a later edit to the task neither hides a thread someone posted in nor brings a finished one back. `per_row`: the
    post's readable check is readable_sql's per_row form, for a query that reaches this check for few rows."""
    T = _T()
    v = T.viewer(None, v)
    plain = (
        f"EXISTS (SELECT 1 FROM conversations s JOIN messages m ON m.conversation_id=s.id WHERE s.root_id={r}.id "
        f"AND m.kind<>'notice' AND m.deleted_at IS NULL AND m.restricted=0 AND m.legacy_audience IS NULL "
        f"AND m.created_at>{T._finish_sql('t')} AND {T.readable_sql(c, v, 's', per_row=per_row)})"
    )
    kept = f" OR {r}.id IN {T._qlist(sorted(revived))}" if revived else ""
    return (
        f"NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id={r}.task_id AND t.status IN ({T.FINISHED_TASKS}) "
        f"AND NOT ({plain}{kept}))"
    )


def task_hidden(c: Any, v: Any, root_id: Any):
    """Whether the rail leaves this root out for its task: finished, and no post the viewer reads since. One root, so its
    readable checks are per row: building the list of every readable thread and task cost more than the rest of a
    thread's view (13 ms each at 19k conversations)."""
    T = _T()
    v = T.viewer(None, v)
    revived = T.revived_roots(c, v, [root_id], per_row=True)
    row = c.execute(
        f"SELECT {T.task_open_sql(c, v, 'r', revived, per_row=True)} FROM conversations r WHERE r.id=?",
        (root_id,),
    ).fetchone()
    return row is not None and not row[0]


def _subtree_mark(c: Any, v: Any):
    """A viewer's mark in a subtree's row, as SQL: their read point, and at least what the migration carried over, which
    is never unread (`unread`)."""
    T = _T()
    return f"MAX(COALESCE(f.last_read_seq,0),{int(T._backfill_floor(c, v))})"


# A reader with more deliveries than this has its delivered bot posts found from the roots asked for, not by walking
# every delivery to them (`_subtree_unread_sql`).
MANY_DELIVERIES = 1000


def _many_deliveries(c: Any, v: Any):
    """Whether this reader has more than MANY_DELIVERIES deliveries: read once a Viewer, at most that many index rows."""
    T = _T()
    if v._many_deliveries is None:
        v._many_deliveries = (
            c.execute(
                "SELECT COUNT(*) FROM (SELECT 1 FROM message_deliveries WHERE recipient=? LIMIT ?)",
                (v.actor, T.MANY_DELIVERIES + 1),
            ).fetchone()[0]
            > T.MANY_DELIVERIES
        )
    return v._many_deliveries


def _unread_columns(senders: bool):
    """The columns of an unread candidate, from its thread `s` and message `m`."""
    return (
        "SELECT s.root_id AS root, s.id AS thread, s.last_unread_seq, m.id, m.seq, "
        "(m.restricted=0 AND m.legacy_audience IS NULL) AS plain " + (", m.sender_id, m.created_at " if senders else "")
    )


def _human_unread_sql(where: str, *, senders: bool = False):
    """SQL: the unread candidates people wrote in the threads `where` names."""
    T = _T()
    return (
        f"{_unread_columns(senders)}FROM {T._SUBTREE.format(me=':me')}CROSS JOIN messages m "
        f"INDEXED BY messages_thread_human ON m.conversation_id=s.id WHERE {where} AND m.sender_id LIKE 'human:%' "
        f"AND {T.unread_message_sql(me=':me')}"
    )


def _walked_unread_sql(where: str, *, senders: bool = False):
    """SQL: the unread candidates anyone else wrote in the threads `where` names, from every delivery to the reader."""
    T = _T()
    return (
        f"{_unread_columns(senders)}FROM message_deliveries d INDEXED BY message_deliveries_recipient CROSS JOIN "
        f"messages m ON m.id=d.message_id CROSS JOIN {T._SUBTREE.format(me=':me')}WHERE s.id=m.conversation_id "
        f"AND d.recipient=:me AND m.sender_id NOT LIKE 'human:%' AND {where} "
        f"AND {T.unread_message_sql(me=':me', delivery='d')}"
    )


def _unread_where(c: Any, v: Any, roots: str):
    """SQL: an open thread `s` of `roots` (SQL over it) with something past the reader's mark, and a message `m` there."""
    T = _T()
    mark = T._subtree_mark(c, v)
    return f"{roots} AND {T._SUBTREE_OPEN} AND s.last_unread_seq>{mark} AND m.seq>{mark}"


def _root_args(v: Any, root_ids: Any):
    """(SQL naming these roots, its args), with the reader as `:me`."""
    args = {"me": v.actor, **{f"root{i}": root for i, root in enumerate(root_ids)}}
    return f"s.root_id IN ({','.join(f':root{i}' for i in range(len(root_ids)))})", args


def _subtree_unread_sql(c: Any, v: Any, root_ids: Any, *, senders: bool = False):
    """(SQL, args) for unread candidates in these roots' open subtrees. The human half seeks messages_thread_human from
    each thread's mark. The bot half reaches the reader's delivered bot posts one of two ways. Most readers have a few
    hundred deliveries at most, and it walks them all (`unread_candidates` keeps that walk for the snapshot). A reader
    with thousands (MANY_DELIVERIES) would pay for all of them on every chunk of roots, so for them it seeks each unread
    thread's messages past its mark (messages_thread_seq, which holds their ids) and probes each one's delivery to this
    reader. Either way the thread is the message's own, never the delivery's copy of it, which a move leaves stale. A
    delivery is unique per (message, recipient), and the halves are disjoint, so UNION ALL counts each once. `senders`
    adds each message's sender_id and created_at, from the row the read already holds."""
    T = _T()
    roots, args = _root_args(v, root_ids)
    where = _unread_where(c, v, roots)
    if T._many_deliveries(c, v):
        # The CASE names the delivery, so SQLite asks what the message itself says only once one is found: a busy
        # thread's thousands of undelivered posts then cost two index entries each, and none of their rows is read.
        bots = (
            f"{_unread_columns(senders)}FROM {T._SUBTREE.format(me=':me')}CROSS JOIN messages m INDEXED BY "
            "messages_thread_seq ON m.conversation_id=s.id CROSS JOIN message_deliveries d INDEXED BY "
            f"message_deliveries_recipient ON d.message_id=m.id AND d.recipient=:me WHERE {where} "
            "AND CASE WHEN d.message_id=m.id THEN (m.sender_id NOT LIKE 'human:%' "
            f"AND {T.unread_message_sql(me=':me', delivery='d')}) END"
        )
    else:
        bots = _walked_unread_sql(where, senders=senders)
    return f"{_human_unread_sql(where, senders=senders)} UNION ALL {bots}", args


def _delivered_unread(c: Any, v: Any):
    """{root id: its unread candidates that no person wrote, as `_unread_columns` with their senders}, for every root."""
    out = cast("dict[Any, list[Any]]", {})
    sql = _walked_unread_sql(_unread_where(c, v, "s.root_id IS NOT NULL"), senders=True)
    for row in c.execute(sql, {"me": v.actor}):
        out.setdefault(row[0], []).append(tuple(row))
    return out


def unread_candidates(c: Any, v: Any, root_ids: Any, *, senders: bool = False, page: bool = False):
    """`_subtree_unread_sql`'s rows for these roots, as (SQL, args). A list asks for them a chunk of roots at a time, and
    a reader with few deliveries has every one of theirs walked for each chunk, so here that walk is made once a snapshot
    and each chunk takes its own roots' rows from it. A `page` asks for all its roots at once, most often the only ask of
    its snapshot, so the first one stays one statement unless the walk is already kept."""
    T = _T()
    values = read_cache.cache(c)
    key, asked = ("thread_reads.delivered_unread", v.actor), ("thread_reads.delivered_asked", v.actor)
    first = values is not None and page and key not in values and asked not in values
    if values is None or first or T._many_deliveries(c, v):
        if values is not None:
            values[asked] = True
        return T._subtree_unread_sql(c, v, root_ids, **({"senders": True} if senders else {}))
    found = read_cache.value(c, key, lambda: _delivered_unread(c, v), shared=True)
    roots, args = _root_args(v, root_ids)
    args["delivered"] = json.dumps([row for root in dict.fromkeys(root_ids) for row in found.get(root, ())])
    columns = ",".join(f"json_extract(value,'$[{i}]')" for i in range(8 if senders else 6))
    human = _human_unread_sql(_unread_where(c, v, roots), senders=senders)
    return f"{human} UNION ALL SELECT {columns} FROM json_each(:delivered)", args


def subtree_summaries(c: Any, v: Any, root_ids: Any):
    """Per root, for this viewer, from the counters of its whole subtree (contract §5): {root id: {"unread",
    "activity", "activity_seq", "last_message_at"}}, and `new_at` when what is new starts in a sub-thread: the oldest
    unread message, else the sub-thread with the newest activity. A reply under an old parent may be pages up the root's
    timeline, so a row opens the place itself. Asked of the rows a page lists, so its cost follows the page."""
    T = _T()
    v = T.viewer(None, v)
    out, newest, oldest = cast("dict[Any, Any]", {}), cast("dict[Any, Any]", {}), cast("dict[Any, Any]", {})
    subtree, mark = T._SUBTREE.format(me=":me"), T._subtree_mark(c, v)
    parts = H.chunks(list(dict.fromkeys(root_ids)))
    for part in parts:
        unread_sql, args = unread_candidates(c, v, part, page=len(parts) == 1)
        marks = ",".join(f":root{i}" for i in range(len(part)))
        # One pass holds both counters and unread, including threads with no unread. Candidates come from the human
        # index and this reader's deliveries, never through the company's plain bot history.
        # With one MIN, SQLite takes m.id from the oldest unread row; the other bare columns belong to this thread.
        for r in c.execute(
            f"WITH unread AS ({unread_sql}) "
            f"SELECT s.root_id AS root, s.id AS thread, s.last_seq AS seq, s.last_message_at AS at, "
            f"s.last_seq>{mark} AS active, COUNT(m.seq) AS n, MIN(m.seq) AS oldest, m.id AS message "
            f"FROM {subtree}LEFT JOIN unread m ON m.thread=s.id "
            f"WHERE s.root_id IN ({marks}) AND {T._SUBTREE_OPEN} GROUP BY s.root_id, s.id",
            args,
        ):
            root = r["root"]
            summary = out.setdefault(root, {"unread": 0, "activity": False, "activity_seq": 0, "last_message_at": None})
            summary["activity_seq"] = max(summary["activity_seq"], int(r["seq"] or 0))
            if r["at"] is not None and (summary["last_message_at"] is None or r["at"] > summary["last_message_at"]):
                summary["last_message_at"] = r["at"]
            if r["active"]:
                summary["activity"] = True
                if root not in newest or r["seq"] > newest[root]["seq"]:
                    newest[root] = r
            summary["unread"] += r["n"]
            if r["n"] and (root not in oldest or r["oldest"] < oldest[root]["oldest"]):
                oldest[root] = r
    for root, summary in out.items():
        target = oldest.get(root) or newest.get(root)
        if target and (root in oldest or target["thread"] != root):
            summary["new_at"] = (
                None
                if target["thread"] == root
                else {"thread_id": target["thread"], "message_id": target["message"] if root in oldest else None}
            )
    return out


def _backfill_floor(c: Any, v: Any):
    """The last seq the threads migration carried over, 0 on an install that had nothing to carry. Read once per
    Viewer: a sidebar asks for it per thread."""
    T = _T()
    if v._backfill is None:
        row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (T.MIGRATION_KEY,)).fetchone()
        v._backfill = int(cast("dict[str, Any]", H._json(row[0], {}) or {}).get("seq") or 0) if row else 0
    return v._backfill


def unread_dms(c: Any, v: Any, *, limit: Any = 50):
    """The viewer's DMs with unread messages, newest first (Needs attention)."""
    T = _T()
    v = T.viewer(None, v)
    out: list[Any] = []
    for r in c.execute(
        "SELECT c.* FROM conversations c JOIN thread_followers f ON f.thread_id=c.id AND f.actor=? "
        "WHERE COALESCE(c.audience,'participants') IN ('personal','participants') "
        "AND c.parent_id IS NULL AND c.last_unread_seq>f.last_read_seq ORDER BY c.last_unread_seq DESC LIMIT ?",
        (v.actor, max(1, min(int(limit), T.MAX_PAGE))),
    ).fetchall():
        if T.thread_readable(c, v, r["id"]):
            u = T.unread(c, v, r["id"])
            if u["unread"]:
                out.append({"thread_id": r["id"], "title": r["subject"] or "", **u})
    return out
