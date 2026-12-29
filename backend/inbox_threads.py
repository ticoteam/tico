"""The Inbox's Threads lane (backend/inbox.py): each thread root with something new for the person or an open @ of them.

Catch up's own walk (backend/thread_rail.py `_walk`, with its read checks, its order and its caps), less the writes held
for the person's review, which the Tasks lane lists (`include_held` False: one item each), with a message only written to
the person (`to_actor`) read as unread until read, never an open @ (`open_only`, thread_rail.OPEN_FOR_READER), and with
the open @mentions on a task's own thread (TASK_MENTIONS_SQL), which the walk does not read. A root is one item,
whichever way it came in, however many messages raised it. Every message passes the thread and per-message check
before its root is listed.

A bot and a person are read alike: a bot's @ of the person, its reply to a message of theirs and its unread DM each
raise a root as a person's do. None of it is a wait: a task waits on a person only by an ask (the task-turn
contract, docs/dev/pipelines-v3-cutover.md, C28), and those are in the Tasks lane. So that a crowd of bots cannot
bury a person's own threads, a root raised by bots alone (of what raises it, its open @s, replies and asks of the person
and its new messages they may read, none is a person's, and the newest is a bot's) takes a place in the main list only
for BOT_ROOTS_EACH roots a bot and BOT_ROOTS in all, the newest raising message first (`left_out`, which the Inbox
applies once each item has its section, so a Done, snoozed or hidden root takes no place); the rest stay readable in
Threads and Catch up, unread as they were. That is a rule, not a read cut short, so it leaves `partial` (and the Inbox
count's 99+) as it was. A root the person pinned or snoozed is always listed, read or not, so a snooze wakes into the
list. The INBOX_MAX_AGE_DAYS drop spares a root a person waits on in (an open @ of the reader, or an unread message of
theirs in a DM: `_person`, which no rule hides and no cleaner clears) and a pinned, snoozed or undone root.

A root whose newest message (in its open subtree: its version) the person wrote, themselves or an agent or their
Assistant posting as them, is the person's sent mail: the ball is in someone else's court. It carries `_mine_last`, and
the Inbox lists it in Hidden, asking Decide nothing of it (inbox_rank `mine_last`), until anyone else writes in it.
Never a pinned root. An @ of the person keeps nothing in main here, even one still open in another sub-thread: their
word is the root's newest, so it is after every @ in it, and their newest word counts as their answer; their @ of
themselves is no one asking. Only a newer message brings it back. Such a root does not stop the walk. A mentions-mode
card's version is its @ (`mention_versions`), but the rule never reads the @ itself, which is someone else's: a task's
thread (a pipeline's) reads its root's newest message, as any root does; a channel (Slack) reads the newest message of
the @'s own Slack thread, when newer than the @ (`_thread_newest`), so the person's reply there answers it, while their
chatter elsewhere in the channel answers nothing and leaves it where it is.

An item's version is its root's activity (the newest message seq in its open subtree), so a Done or a snooze lapses at
the next message; a mentions-mode channel's is its newest @ of the person (`mention_versions`), so only a new @ ends
one. The walk goes on past the roots the person marked Done or snoozed at their current version (`marked`) and past the
roots bots alone raised until CATCH_UP_SHOWN others are found, so a hundred Done threads or bot @s never hide the next
one that needs them. `partial` says the read stopped at a cap (CATCH_UP_SCAN roots, ATTENTION_SCAN roots with open
mentions, the CATCH_UP_SHOWN items a count shows, or TASK_MENTIONS roots on task threads) and the lane may
hold more. Each item's `line` is the newest
message of its root the person may read, its first line clipped, or "", and its `sender` who wrote that message, when
the person may be told.

The threads sidebar ranks first the roots `attention` names: the same open @s and asks, writes held for the person's
review, and unread DMs.
"""

from dataclasses import dataclass
from datetime import timezone
import itertools
import json

from . import read_cache
from . import teammate_access
from . import thread_rail as R
from . import thread_reads
from . import threads as T
from .store import H

TASK_MENTIONS = 200  # open mentions on task threads read for one Inbox
TOLD_TASKS = 200  # unread Done/Closed notices on finished tasks read for one Inbox
LINE_MAX = 240
LINE_TRIES = 5  # newest messages of a root read for its line: first non-watcher message the person may read
BOT_ROOTS_EACH = 5  # roots one bot alone raised that one Inbox lists
BOT_ROOTS = 20  # roots bots alone raised that one Inbox lists, all bots together
INBOX_MAX_AGE_DAYS = 45  # unpinned, unsnoozed threads older than this stay out of Inbox by default
FINISHED_TASK_STATUSES = ("done", "closed")

# The delivery states that still wait on the person.
WAITING = ("pending", "delivered", "read")
# The partial index message_deliveries_addressed (migration 0056, redefined in 20261106040000) holds these reasons in these
# states. SQLite uses a partial index only when the query names its terms, so the query lists the index's reasons and
# narrows to the reasons that count (R.WAITING_TASK): `reason = 'mention'` alone plans a scan of
# the person's every delivery (a follower's many follower rows), which is what the index exists to avoid.
INDEXED_REASONS = ("mention", "ask", "assign", "addressed", "reply")


def _in(values):
    return ",".join(f"'{v}'" for v in values)


# The open @mentions of a person on tasks' own threads, of the TASK_MENTIONS roots with the newest, the newest
# thread_rail.ATTENTION_EACH of each (thread_rail.newest_roots), newest first, with `restricted` and `legacy_audience`,
# which the per-message check reads (thread_rail._readable_rows). Open: its delivery still waits on the person (pending,
# delivered or read: not moot after an edit or a delete, not held or capped), its message is neither deleted nor
# superseded, its conversation is open, and the person has posted nothing in that conversation since. A bot's @ or reply
# counts as a person's does. Parameters: the person, three times, then the roots and the mentions of each.
TASK_MENTIONS_FOUND = R.addressed_found() + R.WAITING_TASK
TASK_MENTIONS_SQL = R.newest_roots(TASK_MENTIONS_FOUND)
# The same, of people's @s alone: read once the read above is full, so however many task threads bots @ the person on,
# a person's @ is never crowded out of its TASK_MENTIONS roots.
PEOPLE_TASK_MENTIONS_SQL = R.newest_roots(TASK_MENTIONS_FOUND + " AND m.sender_id LIKE 'human:%'")


def viewer(auth, who):
    return T.viewer(auth, who)


def task_mentions(c, me, limit=TASK_MENTIONS, people_only=False):
    """The open @mentions of `me` on tasks' own threads (TASK_MENTIONS_SQL: of `limit` roots), newest first, as dicts,
    unchecked: each reader checks what `me` may read of each. `people_only`: people's @s alone."""
    if not people_only and limit == TASK_MENTIONS and read_cache.cache(c) is not None:
        return [dict(r) for r in R.inbox_deliveries(c, me)[1]]
    sql = PEOPLE_TASK_MENTIONS_SQL if people_only else TASK_MENTIONS_SQL
    return [dict(r) for r in c.execute(sql, (me, me, me, limit, R.ATTENTION_EACH))]


def _told_tasks(c, v, me, limit=TOLD_TASKS):
    """Done-task roots with an unread Done notice delivered to `me` (task_effects._tell_people) that `me` explicitly
    opted into via `task_notify_done`. Closed tasks never surface in Inbox. Read-checked against both the thread and
    the notice message."""
    sql = (
        "SELECT m.id, m.conversation_id, coalesce(cv.root_id, cv.id) AS root, m.sender_id, m.created_at, m.seq, "
        "(m.restricted=0 AND m.legacy_audience IS NULL) AS plain "
        "FROM message_deliveries d INDEXED BY message_deliveries_addressed_cover "
        "CROSS JOIN messages m ON m.id=d.message_id "
        "CROSS JOIN conversations cv ON cv.id=m.conversation_id "
        "JOIN tasks t ON t.id=cv.task_id "
        "LEFT JOIN thread_followers tf ON tf.thread_id=m.conversation_id AND tf.actor=d.recipient "
        f"WHERE d.recipient=? AND d.reason IN ({_in(INDEXED_REASONS)}) AND d.state IN ({_in(WAITING)}) "
        "AND d.reason='addressed' "
        f"AND m.sender_id='{H.TICO_ACTOR}' "
        "AND json_valid(m.refs) AND json_extract(m.refs,'$.told')='done' "
        "AND COALESCE(json_extract(m.refs,'$.task'),'')='' "
        "AND m.deleted_at IS NULL AND m.superseded_at IS NULL "
        "AND cv.closed_at IS NULL AND cv.archived_at IS NULL AND cv.parent_id IS NULL "
        "AND t.status='done' "
        "AND m.seq > COALESCE(tf.last_read_seq, 0) "
        "AND EXISTS (SELECT 1 FROM task_notify_done nd WHERE nd.task_id=t.id AND nd.actor=d.recipient) "
        "ORDER BY m.seq DESC, m.id DESC LIMIT ?"
    )
    raw = [dict(r) for r in c.execute(sql, (me, limit + 1))]
    capped = len(raw) > limit
    deduped = []
    seen_roots = set()
    for r in raw[:limit]:
        rid = str(r["root"])
        if rid in seen_roots:
            continue
        seen_roots.add(rid)
        deduped.append(r)
    if not deduped:
        return {}, capped
    from . import task_privacy

    conv_rows = R._rows_by_id(c, list(seen_roots))
    T.prime_members(c, v, list(conv_rows), roots=list(conv_rows))
    task_privacy.prime_rooms(c, list(conv_rows))
    readable_roots = {}
    for rid, crow in conv_rows.items():
        trow = T.thread_row(c, crow)
        if trow and T.thread_readable(c, v, trow):
            readable_roots[rid] = trow
    kept_msgs = [r for r in deduped if str(r["root"]) in readable_roots]
    ok_roots = {str(m["root"]) for m in R._readable_rows(c, v, kept_msgs, {})}
    return {rid: readable_roots[rid] for rid in readable_roots if rid in ok_roots}, capped


def versions(c, roots):
    """{root id: its version}, the activity of each root's open subtree (thread_rail.ACTIVITY)."""
    if not roots:
        return {}
    rows = c.execute(
        f"SELECT r.id, {R.ACTIVITY} AS activity FROM conversations r WHERE r.id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(roots)),),
    ).fetchall()
    return {str(r[0]): str(int(r[1] or 0)) for r in rows}


# A mentions-mode channel's version counts these reasons. The query names INDEXED_REASONS too, so that SQLite uses the
# partial index (above), then narrows to them.
VERSION_REASONS = ("mention", "reply", "ask", "assign")
_VERSION_LIVE = (
    f"d.recipient=? AND d.reason IN ({_in(VERSION_REASONS)}) AND d.state IN ({_in(WAITING)}) "
    "AND m.deleted_at IS NULL AND m.superseded_at IS NULL"
)
# The person's every such delivery, the newest message of each thread, from their own index entries: each thread's
# conversation is read once, for the root it is under now.
MENTION_VERSIONS_SQL = (
    "SELECT g.root, s.id AS thread, s.root_id AS top, g.seq FROM ("
    "SELECT COALESCE(d.root_id, d.thread_id) AS root, d.thread_id AS thread_id, MAX(m.seq) AS seq "
    "FROM message_deliveries d INDEXED BY message_deliveries_addressed CROSS JOIN messages m ON m.id=d.message_id "
    f"WHERE {_VERSION_LIVE} AND d.reason IN ({_in(INDEXED_REASONS)}) GROUP BY 1, 2) g "
    "CROSS JOIN conversations s ON s.id=g.thread_id WHERE g.seq IS NOT NULL"
)


def _mentions_by_place(c, actor):
    """{thread or root id: {root id: the newest seq that names `actor` there}}, read once a snapshot: the Inbox asks for
    each batch of roots its walk reads, and a channel's sub-threads are thousands."""

    def build():
        out = {}
        for r in c.execute(MENTION_VERSIONS_SQL, (actor,)):
            for place in {r["thread"], r["top"]} - {None}:
                at = out.setdefault(str(place), {})
                at[str(r["root"])] = max(at.get(str(r["root"]), 0), int(r["seq"]))
        return out

    return read_cache.value(c, ("inbox_threads.mention_versions", actor), build, shared=True)


def mention_versions(c, actor, roots):
    """{root id: its version as a mentions-mode channel card holds it}: the seq of the newest message under the root
    that @'d, replied to, asked or assigned `actor` (a live delivery, as the attention read counts), so a channel's later chatter that never
    names them moves neither the card's version nor its place. Roots with no such message are left out. For the lane's
    whole read; one root's mark asks `_mention_versions_of`."""
    ids = {str(r) for r in roots if r}
    if not ids:
        return {}
    places, out = _mentions_by_place(c, actor), {}
    for place in ids & places.keys():
        for root, seq in places[place].items():
            out[root] = max(out.get(root, 0), seq)
    return {root: str(seq) for root, seq in out.items()}


def _mention_versions_of(c, actor, roots):
    """`mention_versions` of a few roots, from their own threads' deliveries: a mark on one item is made in a write, where
    no snapshot keeps the person's whole read, and never reads every message that ever named them."""
    out = {}
    for part in H.chunks(sorted({str(r) for r in roots if r})):
        for r in c.execute(
            "SELECT COALESCE(d.root_id, d.thread_id) AS root, MAX(m.seq) AS seq "
            "FROM message_deliveries d INDEXED BY message_deliveries_thread "
            "CROSS JOIN messages m ON m.id=d.message_id "
            "WHERE d.thread_id IN (SELECT id FROM conversations WHERE id IN (SELECT value FROM json_each(?)) "
            f"OR root_id IN (SELECT value FROM json_each(?))) AND {_VERSION_LIVE} GROUP BY root",
            (json.dumps(part), json.dumps(part), actor),
        ):
            if r["seq"] is not None:
                out[str(r["root"])] = str(int(r["seq"]))
    return out


def _mentions_mode_roots(c, actor, root_ids, modes=None, *, sourced=None):
    """The roots of `root_ids` that are external channels (Slack) or pipelines the person reads in `mentions` mode."""
    from . import inbox

    wanted_ids = {str(r) for r in root_ids if r}
    if not wanted_ids:
        return set()
    sourced = _source_roots(c, list(wanted_ids)) if sourced is None else sourced
    if not sourced:
        return set()
    modes = inbox.sources_of(c, actor) if modes is None else modes
    return {
        rid
        for rid, (sid, default_mode) in sourced.items()
        if rid in wanted_ids and modes.get(sid, default_mode) == "mentions"
    }


def _finished_task_roots(c, root_ids):
    """Subset of `root_ids` whose conversation belongs to a finished (`done`/`closed`) task."""
    ids = sorted({str(r) for r in root_ids if r})
    if not ids:
        return set()
    out = set()
    for part in H.chunks(ids):
        for r in c.execute(
            "SELECT cv.id FROM conversations cv JOIN tasks t ON t.id=cv.task_id "
            f"WHERE cv.id IN (SELECT value FROM json_each(?)) AND t.status IN ({_in(FINISHED_TASK_STATUSES)})",
            (json.dumps(part),),
        ):
            out.add(str(r["id"]))
    return out


def current_versions(c, actor, roots, modes=None, *, sourced=None):
    """{root id: its current Inbox version}: activity for ordinary roots and finished tasks (such as opted-in Done
    notices), newest @ (`mention_versions`) for open mentions-mode roots, matching `readable_version`."""
    ids = sorted({str(r) for r in roots if r})
    if not ids:
        return {}
    out = versions(c, ids)
    mentions_roots = _mentions_mode_roots(c, actor, ids, modes, sourced=sourced)
    if mentions_roots:
        mentions_roots -= _finished_task_roots(c, mentions_roots)
        if mentions_roots:
            snapshot = read_cache.cache(c) is not None and not getattr(c, "write_transaction", False)
            named = (mention_versions if snapshot else _mention_versions_of)(c, actor, mentions_roots)
            out.update((rid, named[rid]) for rid in mentions_roots if rid in named)
    return out


def _rank_ver(row, act, raw):
    """Rank-cache freshness version: combines mention version and raw activity on mentions-mode task threads whose
    later replies feed ranking, so non-mention replies still invalidate `inbox_cache` without changing `item_version`."""
    a, r = str(int(act or 0)), str(int(raw or 0))
    return f"{a}:{r}" if row.get("task_id") and r != a else a


def _task_pipelines(c, task_ids):
    """{task_id: (pipeline_id, pipeline_name)} for task threads, read in one batched projected query."""
    ids = sorted({str(t) for t in task_ids if t})
    if not ids:
        return {}
    out = {}
    for part in H.chunks(ids):
        for r in c.execute(
            "SELECT t.id, t.pipeline_id, p.name AS pipeline_name "
            "FROM tasks t LEFT JOIN pipelines p ON p.id=t.pipeline_id "
            "WHERE t.id IN (SELECT value FROM json_each(?))",
            (json.dumps(part),),
        ):
            if r["pipeline_id"] and r["pipeline_name"]:
                out[str(r["id"])] = (str(r["pipeline_id"]), str(r["pipeline_name"]))
    return out


def _is_task_started(refs):
    if not refs:
        return False
    try:
        data = json.loads(refs) if isinstance(refs, str) else refs
    except ValueError:
        return False
    return isinstance(data, dict) and bool(data.get("task_started"))


def _newest_messages(c, newest):
    """The live newest message of each root of `newest` ({root id: the seq of its newest message}), as rows ("root",
    "sender_id", "notice": one Tico or an agent wrote, "task_id": the task it is about, hubdb.MESSAGE_TASK_SQL). Each
    seq is read once a snapshot, so the rules that ask about the same roots share one read."""
    by_seq = {seq: rid for rid, seq in newest.items() if seq}
    kept = read_cache.value(c, "inbox.newest_messages", dict, shared=True)
    for part in H.chunks(sorted(by_seq.keys() - kept.keys())):
        kept.update((seq, []) for seq in part)
        for r in c.execute(
            # By seq: never by sender (messages_from_kind), which would read every message a person ever wrote.
            "SELECT m.seq, COALESCE(cv.root_id, cv.id) AS root, m.sender_id, "
            "(m.kind='notice' AND m.sender_id NOT LIKE 'human:%') AS notice, "
            f"CASE WHEN json_valid(m.refs) THEN {H.MESSAGE_TASK_SQL} ELSE cv.task_id END AS task_id "
            "FROM messages m INDEXED BY messages_seq CROSS JOIN conversations cv ON cv.id=m.conversation_id "
            "WHERE m.seq IN (SELECT value FROM json_each(?)) AND m.seq IS NOT NULL AND m.deleted_at IS NULL",
            (json.dumps(part),),
        ):
            kept[int(r["seq"])].append(r)
    return [r for seq, rid in by_seq.items() for r in kept[seq] if r["root"] == rid]


def _notice_last(c, newest):
    """The roots of `newest` ({root id: its activity, the seq of its newest message}) whose newest message is a notice
    Tico or an agent wrote: a "Started task" notice in a chat with an agent, an agent's Update in its Home. Such a root
    is read on its thread or the agent's page and never raised in the Inbox (`items`), until someone writes in it. The
    caller asks only about roots bots alone raised (`_raisers`): never one a person raised, that @s the person or that
    they pinned."""
    return {r["root"] for r in _newest_messages(c, newest) if r["notice"]}


def _mine_last(c, me, newest):
    """The roots of `newest` ({root id: its activity, the seq of its newest message in its open subtree}) whose newest
    message `me` wrote: their own words, or an agent's or their Assistant's posted as them (its sender is theirs). The
    caller leaves out the roots the person pinned; an @ of them anywhere in the root is no exception: it is older than
    their word, which counts as their answer (or it is their own)."""
    return {r["root"] for r in _newest_messages(c, newest) if r["sender_id"] == me}


def _thread_newest(c, ats):
    """{root id: the seq of the newest message in the Slack thread of its @} for `ats` ({root id: the seq of a
    mentions-mode channel's @ of the person}), where that message is newer than the @. The @'s Slack thread is its own
    sub-thread, or, for an @ at the channel's top level, the sub-thread started on it (threads_parent_message). Read by
    seq and by id, never by sender; `_mine_last` then reads who wrote it."""
    by_seq = {int(seq): rid for rid, seq in ats.items() if seq}
    at = {}  # root id: (the key its Slack thread is found by, the @'s seq)
    for part in H.chunks(sorted(by_seq)):
        for r in c.execute(
            "SELECT m.seq, m.id, m.conversation_id, COALESCE(s.root_id, s.id) AS root FROM messages m "
            "INDEXED BY messages_seq CROSS JOIN conversations s ON s.id=m.conversation_id "
            "WHERE m.seq IN (SELECT value FROM json_each(?)) AND m.seq IS NOT NULL",
            (json.dumps(part),),
        ):
            root = str(r["root"])
            if by_seq.get(int(r["seq"])) == root:
                top = str(r["conversation_id"]) == root
                at[root] = (
                    ("message" if top else "thread", str(r["id"] if top else r["conversation_id"])),
                    int(r["seq"]),
                )
    newest = {}
    keys = sorted({key for key, _ in at.values()})
    for part in H.chunks(keys):
        threads_ = json.dumps([k for kind, k in part if kind == "thread"])
        messages_ = json.dumps([k for kind, k in part if kind == "message"])
        for r in c.execute(
            "SELECT 'thread' AS kind, id AS k, last_seq FROM conversations "
            "WHERE id IN (SELECT value FROM json_each(?)) "
            "UNION ALL SELECT 'message', parent_message_id, last_seq FROM conversations "
            "WHERE parent_message_id IN (SELECT value FROM json_each(?))",
            (threads_, messages_),
        ):
            newest[(str(r["kind"]), str(r["k"]))] = int(r["last_seq"] or 0)
    return {rid: newest[key] for rid, (key, seq) in at.items() if newest.get(key, 0) > seq}


def _preview_line(body):
    from . import org_rule_check

    clean = org_rule_check.unwarned(str(body or ""))
    first = next((part.strip() for part in clean.splitlines() if part.strip()), "")
    line = first if len(first) <= LINE_MAX else first[: LINE_MAX - 1].rstrip() + "…"
    return line, clean


def _is_quiet_notice(wrote, m, clean):
    return clean.lstrip().startswith("Watcher note.") or (
        wrote == H.TICO_ACTOR
        and m.get("kind") == "notice"
        and (_is_task_started(m.get("refs")) or clean.lstrip().startswith("Started task:"))
    )


# The newest `?` messages of each conversation in a JSON list, newest first: a seek each, so a thread of thousands costs
# what a new one does. Numbering them with a window function reads every message, body and all.
NEWEST_SQL = (
    f"SELECT m.id, m.conversation_id, m.sender_id, m.body, m.seq, m.kind, m.refs, {R.PLAIN} AS plain "
    "FROM json_each(?) cv CROSS JOIN messages m ON m.id IN (SELECT n.id FROM messages n INDEXED BY messages_thread_seq "
    "WHERE n.conversation_id=cv.value AND n.deleted_at IS NULL AND n.superseded_at IS NULL "
    "ORDER BY n.seq DESC, n.rowid DESC LIMIT ?) ORDER BY m.conversation_id, m.seq DESC, m.rowid DESC"
)


def _lines(c, v, conv_ids, seen=None):
    """({conv id: (preview line, preview sender, newest sender, newest id, newest body, preview id, preview seq,
    preview body)}, {conv id: (max seq, msg id)}) of each conversation's newest LINE_TRIES readable messages (the
    second map tracks the newest non-quiet non-empty message for later-reply detection)."""
    ids = sorted({str(cid) for cid in conv_ids if cid})
    if not ids:
        return {}, {}
    rows = []
    for part in H.chunks(ids):
        rows += [dict(r) for r in c.execute(NEWEST_SQL, (json.dumps(part), LINE_TRIES))]
    out = {}
    newest = {}
    latest_reply = {}
    for m in R._readable_rows(c, v, rows, {} if seen is None else seen):
        cid = str(m["conversation_id"])
        line, clean = _preview_line(m["body"])
        wrote = str(m.get("sender_id") or "")
        msg_id = str(m.get("id") or "")
        seq = int(m.get("seq") or 0)
        if cid not in newest:
            newest[cid] = (line, wrote, msg_id, seq, clean)
        # Skip automated "Watcher note." and quiet "Started task:" notices when picking the preview line and checking
        # for later replies, while keeping the true newest message in `newest` for the stale-`direct` check.
        if _is_quiet_notice(wrote, m, clean):
            continue
        if clean.strip():
            prev = latest_reply.get(cid)
            if prev is None or (seq, msg_id) > prev:
                latest_reply[cid] = (seq, msg_id)
        if cid not in out:
            out[cid] = (line, wrote, msg_id, seq, clean)
    lines = {
        cid: (
            out[cid][0] if cid in out else line,
            out[cid][1] if cid in out else wrote,
            wrote,
            msg_id,
            clean,
            out[cid][2] if cid in out else msg_id,
            out[cid][3] if cid in out else seq,
            out[cid][4] if cid in out else clean,
        )
        for cid, (line, wrote, msg_id, seq, clean) in newest.items()
    }
    return lines, latest_reply


def _mention_previews(c, v, roots_to_ids, seen):
    """{root id: (line, sender_id, message id, created_at, its thread, seq, unwarned body)} for the newest readable
    attention message per root."""
    if not roots_to_ids:
        return {}
    id_to_root = {}
    for rid, mids in roots_to_ids.items():
        for mid in mids:
            id_to_root[str(mid)] = str(rid)
    rows = []
    for part in H.chunks(sorted(id_to_root)):
        rows += [
            dict(r)
            for r in c.execute(
                f"SELECT m.id, m.conversation_id, m.sender_id, m.body, m.seq, m.created_at, {R.PLAIN} AS plain "
                "FROM messages m WHERE m.id IN (SELECT value FROM json_each(?)) "
                "AND m.deleted_at IS NULL AND m.superseded_at IS NULL",
                (json.dumps(part),),
            )
        ]
    best = {}
    for m in R._readable_rows(c, v, rows, seen):
        mid = str(m["id"])
        rid = id_to_root.get(mid)
        if not rid:
            continue
        key = (int(m.get("seq") or 0), mid)
        prev = best.get(rid)
        if prev is None or key > prev[0]:
            line, clean = _preview_line(m["body"])
            best[rid] = (
                key,
                line,
                str(m.get("sender_id") or ""),
                str(m.get("created_at") or ""),
                str(m["conversation_id"]),
                clean,
            )
    return {
        rid: (line, wrote, key[1], at, thread, key[0], clean)
        for rid, (key, line, wrote, at, thread, clean) in best.items()
        if line
    }


def _card(c, v, row, activity, mention, new_count, line="", sender=None, name=None, bot=None, direct=None, mine=False):
    """One root's item. `bot` (the bot that alone raised it, and when: `_raisers`) is private (`_bot`, `_bot_at`), for
    the cap on such roots (`left_out`); so is `mine` (`_mine_last`: the person wrote its newest message). `items` adds
    `_person` when a person waits on the reader in it (`_person_waits`)."""
    audience = T.audience_of(row)
    return {
        **(sender or {}),
        **({"_bot": bot[0], "_bot_at": bot[1]} if bot else {}),
        **({"_mine_last": True} if mine else {}),
        "item_ref": "thread:" + row["id"],
        "lane": "threads",
        "kind": "thread",
        "thread_id": row["id"],
        "title": str((T.shown_name(c, v, row) if name is None else name) or "")[:200],
        "line": line,
        "audience": audience,
        "task_id": row.get("task_id"),
        "created_at": row.get("last_message_at") or row.get("updated_at") or row.get("created_at") or "",
        "item_version": str(int(activity or 0)),
        "mention": bool(mention),
        "new_count": int(new_count or 0),
        "direct": (bool(mention) or audience == "personal") if direct is None else bool(direct),
    }


def open_task_mentions(c, me):
    """(task_mentions' rows, whether that read reached TASK_MENTIONS roots). A full read is read again of people's @s
    alone, and the roots it missed are added, so bots' newer @s never crowd a person's out."""
    rows = task_mentions(c, me)
    capped = len({r["root"] for r in rows}) >= TASK_MENTIONS
    if capped:
        have = {r["root"] for r in rows}
        rows += [r for r in task_mentions(c, me, people_only=True) if r["root"] not in have]
    return rows, capped


def _mentions_by_root(rows):
    """{root id: [(message id, sender, created_at)]} of `rows` (open_task_mentions), in their order."""
    out = {}
    for r in rows:
        out.setdefault(str(r["root"]), []).append((str(r["id"]), str(r["sender_id"] or ""), str(r["created_at"] or "")))
    return out


def _settler(c, me, unchecked, marked, dones, pinned, modes):
    """settled(root ids) -> those of them the lane leaves out whatever the reader may read in them, each worked out
    once: a finished task's thread (`_finished_roots`; `unchecked` is its open @s before their per-message check, so a
    root any of them could keep is not settled), and a root whose Done mark is at its present version. A mentions-mode
    root's version is its @ in one place and its activity in another, so its mark is left to `items`."""
    known, out = set(), set()

    def settled(root_ids):
        ids = {str(r) for r in root_ids} - known
        known.update(ids)
        if ids:
            out.update(_finished_roots(c, me, _task_rooms(c, ids), unchecked, pinned))
            done = (ids & dones.keys()) - out if marked else set()
            done -= _mentions_mode_roots(c, me, done, modes)
            out.update(rid for rid, version in versions(c, done).items() if marked(rid, version, False) == "done")
        return out

    return settled


def _walk_settler(c, settled, spared, modes, cutoff_dt):
    """`settled` for the walk alone, which also leaves out the roots `items` drops however new they are: an external
    source's in `off` or `mentions` mode, and one other than a DM with no activity since `cutoff_dt`. `spared` are the
    roots neither rule may take: those that name the reader, and any their marks could hold or put in a section."""

    def walk_settled(root_ids):
        base = settled(root_ids)
        ids = {str(r) for r in root_ids} - base - spared
        sourced = _source_roots(c, ids).items()
        quiet = {rid for rid, (sid, default_mode) in sourced if modes.get(sid, default_mode) in ("off", "mentions")}
        old = {}
        for part in H.chunks(sorted(ids - quiet)):
            for r in c.execute(
                "SELECT id, last_message_at, updated_at, created_at FROM conversations "
                "WHERE id IN (SELECT value FROM json_each(?)) AND COALESCE(audience,'participants')<>'personal'",
                (json.dumps(part),),
            ):
                if _is_stale(dict(r), {}, cutoff_dt):  # by its own row first: only then are its sub-threads read
                    old[str(r["id"])] = dict(r)
        times = _activity_times(c, old)
        return base | quiet | {rid for rid, row in old.items() if _is_stale(row, times, cutoff_dt)}

    return walk_settled


def _task_rooms(c, ids):
    """{root id: {"task_id"}} of `ids` on a task."""
    out = {}
    for part in H.chunks(sorted(ids)):
        for r in c.execute(
            "SELECT id, task_id FROM conversations WHERE id IN (SELECT value FROM json_each(?)) "
            "AND task_id IS NOT NULL",
            (json.dumps(part),),
        ):
            out[str(r["id"])] = {"task_id": r["task_id"]}
    return out


def _opened(c, ids):
    """{message id: (message id, sender, created_at)} of these messages."""
    out = {}
    for part in H.chunks(sorted(ids)):
        for r in c.execute(
            "SELECT id, sender_id, created_at FROM messages WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(part),),
        ):
            out[str(r[0])] = (str(r[0]), str(r[1] or ""), str(r[2] or ""))
    return out


def _raisers(c, v, roots, opened, seen):
    """{root id: (the bot that alone raised it, when)} of `roots`. What raises a root is its open @s, replies and asks
    of the reader (`opened`: {root id: [(message id, sender, created_at)]}, each already checked) and the new messages
    of its open subtree past the reader's mark (thread_reads.unread_candidates), the newest of a person's and of
    anyone else's (thread_rail.RAISER_TRIES of each), through the thread and per-message check (`seen`, as
    thread_rail._readable_rows) until one settles the root: never a message the reader already read, nor one they may
    not read. A bot alone raised it when none of those is a person's and the newest is that bot's; `when` is that
    message's time. Also the roots a person (not the reader) raised."""
    found = {rid: list(opened.get(rid, ())) for rid in roots}
    need_sql = [rid for rid, raised in found.items() if not any(H.is_human(s) and s != v.actor for _, s, _ in raised)]
    kept = R.kept_raisers(c, v) or {}  # what the walk read of these roots beside its own count
    rows = [r for rid in need_sql for r in kept.get(rid, ())]
    for part in H.chunks([rid for rid in need_sql if rid not in kept]):
        unread_sql, args = thread_reads.unread_candidates(c, v, part, senders=True)
        found_rows = c.execute(f"WITH unread AS ({unread_sql}) {R.UNREAD_RAISERS}", {**args, "tries": R.RAISER_TRIES})
        rows += [R.raiser_row(r) for r in found_rows]
    # Other people's first, then the rest, each newest first: one readable message of a person's settles its root, and
    # without one the newest readable of the rest does, so the check stops at the first that passes.
    rows.sort(key=lambda r: (str(r["created_at"] or ""), str(r["id"])), reverse=True)
    rows.sort(key=lambda r: not (H.is_human(str(r["sender_id"] or "")) and r["sender_id"] != v.actor))
    for rid, passed in R._first_readable(c, v, R._by_root(rows), seen).items():
        found[rid] += [(str(r["id"]), str(r["sender_id"] or ""), str(r["created_at"] or "")) for r in passed]
    out, people = {}, set()
    for rid, raised in found.items():
        if any(H.is_human(s) and s != v.actor for _, s, _ in raised):
            people.add(rid)
            continue
        if not raised:
            continue
        _, sender, at = max(raised, key=lambda m: (m[2], m[0]))
        if sender.startswith("bot:"):
            out[rid] = (sender, at)
    return out, people


def _ask_raisers(c, me, flags, on_tasks, pinned):
    """The roots the walk does not count (`flags`: its mentions and bots' Homes) whose unread `_raisers` will read: not
    pinned, and with no open @, reply or ask by another person, which settles a root by itself. Read from the deliveries
    this snapshot already holds, so outside one, where the walk keeps no raisers either, there is none."""
    if read_cache.cache(c) is None:
        return frozenset()
    people = {
        str(r["id"])
        for rows in R.inbox_deliveries(c, me)
        for r in rows
        if H.is_human(str(r["sender_id"] or "")) and r["sender_id"] != me
    }
    mentions, _, homes = flags
    return frozenset(
        rid
        for rid in {*mentions, *homes} - set(pinned)
        if people.isdisjoint(mentions.get(rid) or ())
        and not any(H.is_human(s) and s != me for _, s, _ in on_tasks.get(rid, ()))
    )


def _person_waits(row, opened, people, me):
    """Whether a person waits on the reader in this root: a person's open @, reply or ask of them (`opened`: [(message
    id, sender, created_at)]), or, in a DM, a person's message they have not read (`people`, from `_raisers`). No rule
    hides such a root, no cleaner clears it, and the INBOX_MAX_AGE_DAYS drop spares it (inbox_rank.protected)."""
    if any(H.is_human(s) and s != me for _, s, _ in opened):
        return True
    return T.audience_of(row) == "personal" and row["id"] in people


def left_out(cards):
    """The item refs of `cards` (the Inbox's main list's threads, less the pinned ones) that the cap on roots bots alone
    raised (`_bot`) leaves out: past BOT_ROOTS_EACH for their bot or BOT_ROOTS in all, the newest raising message
    first. Done, snoozed and hidden roots are not in the main list, so they take no place."""
    each, total, out = {}, 0, set()
    for cd in sorted(
        (cd for cd in cards if cd.get("_bot")), key=lambda cd: (cd["_bot_at"], cd["item_ref"]), reverse=True
    ):
        bot = cd["_bot"]
        if each.get(bot, 0) >= BOT_ROOTS_EACH or total >= BOT_ROOTS:
            out.add(cd["item_ref"])
            continue
        each[bot] = each.get(bot, 0) + 1
        total += 1
    return out


def _finished_tasks(c, task_ids):
    """Task ids in `task_ids` that are finished (done or closed): their task threads never appear in Inbox."""
    ids = sorted({str(t) for t in task_ids if t})
    if not ids:
        return set()
    out = set()
    values = read_cache.cache(c)
    missing = []
    if values is not None:
        for tid in ids:
            key = ("one", H.TASK_SQL, (tid,))
            if key in values:
                row = values[key]
                if row is not None and row["status"] in FINISHED_TASK_STATUSES:
                    out.add(tid)
            else:
                missing.append(tid)
    else:
        missing = ids
    # +status: by id even without planner statistics, never through every finished task of the company
    for part in H.chunks(missing):
        for r in c.execute(
            f"SELECT tasks.id FROM tasks WHERE tasks.id IN (SELECT value FROM json_each(?)) "
            f"AND +tasks.status IN ({_in(FINISHED_TASK_STATUSES)})",
            (json.dumps(part),),
        ):
            out.add(str(r[0]))
    return out


def _finished_at(c, task_ids):
    """{task_id: when it was finished (done_at or closed_at, the later)} of `task_ids`."""
    ids = sorted({str(t) for t in task_ids if t})
    out = {}
    for part in H.chunks(ids):
        for r in c.execute(
            "SELECT id, MAX(COALESCE(done_at, ''), COALESCE(closed_at, '')) AS at FROM tasks "
            "WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(part),),
        ):
            out[str(r["id"])] = str(r["at"] or "")
    return out


def _person_at_since_finished(c, me, finished_roots, on_tasks):
    """The roots of `finished_roots` ({root id: its finished task}) where a person other than `me` has an open @ of
    `me` (`on_tasks`, already read-checked) made after the task was finished: such a root stays in the Inbox."""
    asked = {
        rid: tid
        for rid, tid in finished_roots.items()
        if any(H.is_human(sender) and sender != me for _, sender, _ in on_tasks.get(rid, ()))
    }
    if not asked:
        return set()
    at = _finished_at(c, set(asked.values()))
    out = set()
    for rid, tid in asked.items():
        since = _utc(at.get(tid))
        for _, sender, made in on_tasks[rid]:
            when = _utc(made)
            if H.is_human(sender) and sender != me and when is not None and (since is None or when > since):
                out.add(rid)
                break
    return out


def _finished_roots(c, me, rows, on_tasks, pinned):
    """The ids of `rows` ({root id: its row}) on a Done or closed task that leave the Inbox: every one but those where a
    person @'d `me` after the task finished (`_person_at_since_finished`) or that `me` pinned. Each root on its own: two
    roots of one task (its room and an older chat about it) are kept or dropped apart."""
    finished = _finished_tasks(c, [row.get("task_id") for row in rows.values() if row])
    if not finished:
        return set()
    roots = {rid: row["task_id"] for rid, row in rows.items() if row and row.get("task_id") in finished}
    return roots.keys() - _person_at_since_finished(c, me, roots, on_tasks) - pinned


def _utc(ts):
    """A stored moment as an aware UTC datetime (one written without a zone is UTC), or None."""
    at = H.parse_ts(ts) if ts else None
    return at.replace(tzinfo=timezone.utc) if at is not None and at.tzinfo is None else at


def _about_finished(c, newest):
    """The roots of `newest` ({root id: its activity, the seq of its newest message}) whose newest message is about a
    task that is Done or closed (hubdb.MESSAGE_TASK_SQL: its refs' task, else its thread's). The caller asks only about
    roots agents alone raised (`_raisers`), never one a person raised or the reader pinned."""
    rows = _newest_messages(c, newest)
    finished = _finished_tasks(c, [r["task_id"] for r in rows])
    return {r["root"] for r in rows if str(r["task_id"]) in finished}


def _task_owners(c, task_ids):
    """{task_id: owner_id} for `task_ids`: used to tell when a reader is not the task's active owner."""
    ids = sorted({str(t) for t in task_ids if t})
    if not ids:
        return {}
    out = {}
    values = read_cache.cache(c)
    missing = []
    if values is not None:
        for tid in ids:
            key = ("one", H.TASK_SQL, (tid,))
            if key in values:
                row = values[key]
                if row is not None:
                    out[tid] = str(row["owner_id"] or "")
            else:
                missing.append(tid)
    else:
        missing = ids
    for part in H.chunks(missing):
        for r in c.execute(
            "SELECT id, owner_id FROM tasks WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(part),),
        ):
            out[str(r[0])] = str(r[1] or "")
    return out


def _activity_times(c, root_ids):
    """{root_id: newest ISO timestamp across the root and its open subthreads}."""
    ids = sorted({str(r) for r in root_ids if r})
    if not ids:
        return {}
    out = {}
    for part in H.chunks(ids):
        for r in c.execute(
            "WITH target(id) AS (SELECT value FROM json_each(?)), "
            "sub AS ("
            "  SELECT id AS root, COALESCE(NULLIF(last_message_at, ''), created_at) AS latest "
            "  FROM conversations WHERE id IN (SELECT id FROM target) AND archived_at IS NULL AND closed_at IS NULL "
            "  UNION ALL "
            "  SELECT root_id AS root, COALESCE(NULLIF(last_message_at, ''), created_at) AS latest "
            "  FROM conversations WHERE root_id IN (SELECT id FROM target) AND archived_at IS NULL AND closed_at IS NULL"
            ") "
            "SELECT root, MAX(latest) AS latest FROM sub GROUP BY root",
            (json.dumps(part),),
        ):
            out[str(r["root"])] = str(r["latest"] or "")
    return out


def _is_stale(row, latest_map, cutoff_dt):
    """Whether a thread's latest open-subtree activity is older than `cutoff_dt`."""
    if cutoff_dt is None:
        return False
    ts = (
        latest_map.get(str(row["id"]))
        or row.get("last_message_at")
        or row.get("updated_at")
        or row.get("created_at")
        or ""
    )
    dt = H.parse_ts(ts) if ts else None
    if dt is not None and dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt is not None and dt < cutoff_dt


def _mention_seqs(c, msg_ids):
    """{message_id: seq} for open-attention message ids, looked up by primary key."""
    ids = sorted({str(m) for m in msg_ids if m})
    if not ids:
        return {}
    out = {}
    for part in H.chunks(ids):
        for r in c.execute(
            "SELECT id, seq FROM messages WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(part),),
        ):
            out[str(r[0])] = int(r[1] or 0)
    return out


def _mentions_after(c, v, thresholds):
    """{root_id: its mention/ask/assign/reply rows for `v.actor` with `m.seq > done_seq`} of `thresholds` ({root_id:
    done_seq}), read from the few roots asked for (each one's messages past its own mark), not every addressed
    delivery for the reader. Unchecked: the caller checks what the reader may read of them."""
    if not thresholds:
        return {}
    rows = [
        dict(r)
        for r in c.execute(
            "WITH asked AS (SELECT key AS root, value AS done FROM json_each(?)), target AS ("
            "SELECT s.id, a.root, a.done FROM asked a CROSS JOIN conversations s ON s.root_id=a.root "
            f"WHERE {T._SUBTREE_OPEN} UNION ALL "
            "SELECT s.id, a.root, a.done FROM asked a CROSS JOIN conversations s ON s.id=a.root "
            f"WHERE s.root_id IS NULL AND {T._SUBTREE_OPEN}) "
            f"SELECT m.id, m.conversation_id, m.seq, {R.PLAIN} AS plain, t.root FROM target t "
            "CROSS JOIN messages m INDEXED BY messages_thread_seq ON m.conversation_id=t.id AND m.seq>t.done "
            "CROSS JOIN message_deliveries d ON d.message_id=m.id AND d.recipient=? "
            f"WHERE d.reason IN ('mention', 'reply', 'ask', 'assign') AND d.state IN ({_in(WAITING)}) "
            "AND m.sender_id<>? AND m.deleted_at IS NULL AND m.superseded_at IS NULL "
            f"AND {H.delivery_counts_sql('m', 'd.recipient', 'd.reason')}",
            (json.dumps(thresholds), v.actor, v.actor),
        )
    ]
    return R._by_root(rows)


def _source_roots(c, root_ids):
    """{root_id: (source_id, default_mode)} for roots owned by any registered thread-backed InboxSourceProvider."""
    from . import channel_hooks, inbox

    inbox._ensure_pipeline_source()
    ids = sorted({str(r) for r in root_ids if r})
    if not ids:
        return {}
    out = {}
    for provider in channel_hooks.inbox_sources():
        for rid, sid in provider.thread_roots(c, ids).items():
            out.setdefault(str(rid), (str(sid), str(provider.default_mode)))
    return out


@dataclass(frozen=True)
class _Entry:
    row: dict
    activity: object
    mention: bool
    new_count: int
    bot: tuple[str, str] | None = None
    mine: bool = False
    raw: object = None
    person: bool = False
    attention: frozenset[str] = frozenset()


def _walk_entries(c, v, me, walk, flags, on_tasks, recheck, marked, pinned, modes, dones, cutoff_dt, held, seen):
    """Walk Catch Up batches until CATCH_UP_SHOWN non-bot, non-mine-last roots are found."""
    found, snoozed, scanned, people, full = [], [], 0, 0, False
    channel_mentions = set()
    later_mentions = None
    while not full:
        batch = list(itertools.islice(walk, R.CATCH_UP_BATCH))
        if not batch:
            break
        rows = {it["row"]["id"]: it["row"] for it in batch if it["row"]["id"] in recheck}
        finished = _finished_roots(c, me, rows, on_tasks, pinned)
        sourced = _source_roots(c, [it["row"]["id"] for it in batch])
        by_mention = {rid for rid, (sid, default_mode) in sourced.items() if modes.get(sid, default_mode) == "mentions"}
        by_mention -= _finished_task_roots(c, by_mention)
        mention_seq = mention_versions(c, me, by_mention)
        for it in batch:
            it["newest"] = int(it["activity"] or 0)
            rid = it["row"]["id"]
            if rid in mention_seq:
                it["activity"] = int(mention_seq[rid])
                if not it["row"].get("task_id"):
                    channel_mentions.add(rid)
        active_batch = []
        for it in batch:
            scanned = int(it["scanned"])
            rid = it["row"]["id"]
            if rid in finished:
                continue
            it["mention"] = bool(it["mention"]) or rid in on_tasks
            section = marked(rid, str(int(it["activity"] or 0)), it["mention"]) if marked else None
            if section in ("snoozed", "passed") and len(snoozed) < R.CATCH_UP_SHOWN:
                snoozed.append(it)
                continue
            if section:
                continue
            active_batch.append(it)
        done_check_ids, fallback_ids = set(), set()
        for it in active_batch:
            rid = it["row"]["id"]
            if (
                not it["mention"]
                or rid not in sourced
                or rid in pinned
                or rid not in dones
                or modes.get(*sourced[rid]) != "mentions"
            ):
                continue
            if it.get("attention"):
                done_check_ids.update(it["attention"])
            else:
                fallback_ids.add(rid)
        att_seqs = _mention_seqs(c, done_check_ids)
        fallback_new = set()
        if fallback_ids:
            if later_mentions is None:
                unnamed = [
                    rid
                    for rid in dones
                    if rid not in pinned and (rid in flags[0] or rid in on_tasks) and not flags[0].get(rid)
                ]
                asked = _mentions_mode_roots(c, me, unnamed, modes)
                later_mentions = _mentions_after(c, v, {rid: dones[rid] for rid in asked})
            fallback_new = set(
                R._first_readable(c, v, {rid: later_mentions.get(rid, []) for rid in fallback_ids}, seen)
            )
        batch_times = _activity_times(c, [it["row"]["id"] for it in active_batch if it["row"]["id"] not in pinned])
        listed = []
        for it in active_batch:
            rid = it["row"]["id"]
            kept = rid in pinned or (held is not None and held(rid, str(int(it["activity"] or 0))))
            it["stale"] = not kept and _is_stale(it["row"], batch_times, cutoff_dt)
            if it["stale"] and not (it["mention"] or T.audience_of(it["row"]) == "personal"):
                continue
            if rid in sourced and rid not in pinned:
                mode = modes.get(*sourced[rid])
                if mode == "off":
                    continue
                if mode == "mentions":
                    if not it["mention"]:
                        continue
                    done_seq = dones.get(rid)
                    if done_seq is not None:
                        att = it.get("attention") or ()
                        if not (any(att_seqs.get(m, 0) > done_seq for m in att) if att else rid in fallback_new):
                            continue
            listed.append(it)
        opened = _opened(c, {m for it in listed for m in it.get("attention") or ()})
        raised = {
            it["row"]["id"]: [opened[m] for m in it.get("attention") or () if m in opened]
            + on_tasks.get(it["row"]["id"], [])
            for it in listed
        }
        bots, by_people = _raisers(
            c, v, [it["row"]["id"] for it in listed if it["row"]["id"] not in pinned], raised, seen
        )
        for it in listed:
            it["person"] = _person_waits(it["row"], raised[it["row"]["id"]], by_people, me)
        listed = [it for it in listed if not it["stale"] or it["person"]]
        task_owners = _task_owners(c, [it["row"].get("task_id") for it in listed if it["row"].get("task_id")])
        unpinned = [it for it in listed if it["row"]["id"] not in pinned]
        channels = {
            it["row"]["id"] for it in unpinned if it["row"]["id"] in mention_seq and not it["row"].get("task_id")
        }
        newest = {it["row"]["id"]: it["newest"] for it in unpinned if it["row"]["id"] not in channels}
        newest.update(
            _thread_newest(
                c, {it["row"]["id"]: int(it["activity"] or 0) for it in unpinned if it["row"]["id"] in channels}
            )
        )
        mine = _mine_last(c, me, newest)
        notices = _notice_last(
            c,
            {
                it["row"]["id"]: int(it["activity"] or 0)
                for it in listed
                if bots.get(it["row"]["id"]) is not None
                and it["row"]["id"] not in pinned
                and not it["mention"]
                and it["row"]["id"] not in sourced
            },
        )
        about_done = _about_finished(
            c,
            {
                it["row"]["id"]: int(it["activity"] or 0)
                for it in listed
                if bots.get(it["row"]["id"]) is not None
                and it["row"]["id"] not in pinned
                and it["row"]["id"] not in sourced
                and not it["row"].get("task_id")
            },
        )
        for it in listed:
            rid = it["row"]["id"]
            it["bot"] = bots.get(rid)
            it["mine_last"] = rid in mine
            tid = it["row"].get("task_id")
            if rid in notices or rid in about_done:
                continue
            if tid and rid not in pinned and it["bot"] is not None and not it["mention"] and task_owners.get(tid) != me:
                continue
            found.append(it)
            if it["bot"] is None and not it["mine_last"]:
                people += 1
                if people >= R.CATCH_UP_SHOWN:
                    full = True
                    break
    entries = [
        _Entry(
            row=it["row"],
            activity=it["activity"],
            mention=bool(it["mention"]),
            new_count=int(it["new_count"]),
            bot=it.get("bot"),
            mine=bool(it.get("mine_last")),
            raw=it.get("newest", it["activity"]),
            person=bool(it.get("person")),
            attention=frozenset(it.get("attention") or ())
            | frozenset(m for m, _, _ in on_tasks.get(it["row"]["id"], ())),
        )
        for it in (found + snoozed)
    ]
    return entries, channel_mentions, scanned, full


def _extra_entries(c, v, me, roots, on_tasks, marked, pinned, snoozes, modes, dones, cutoff_dt, held, seen):
    """Open @s on task threads plus pinned/snoozed roots not already yielded by the walk."""
    rows = R._rows_by_id(c, sorted((set(on_tasks) | pinned | snoozes) - roots))
    finished_extra = _finished_roots(c, me, rows, on_tasks, pinned)
    open_rows = {
        rid: T.thread_row(c, row)
        for rid, row in rows.items()
        if row.get("parent_id") is None
        and not row.get("archived_at")
        and not row.get("closed_at")
        and rid not in finished_extra
    }
    marks_only = [rid for rid, row in open_rows.items() if row and rid not in on_tasks]
    if marks_only:
        from . import task_privacy

        T.prime_members(c, v, marks_only, roots=marks_only)
        task_privacy.prime_rooms(c, marks_only)
        for rid in marks_only:
            if not T.thread_readable(c, v, open_rows[rid]):
                open_rows[rid] = None
    live_extra_ids = [rid for rid, row in open_rows.items() if row]
    extra_sourced = _source_roots(c, live_extra_ids)
    raw_activity = versions(c, list(open_rows))
    extra_mention_roots = _mentions_mode_roots(
        c, me, [rid for rid in live_extra_ids if rid not in pinned], modes, sourced=extra_sourced
    )
    if extra_mention_roots:
        extra_mention_roots -= _finished_task_roots(c, extra_mention_roots)
    extra_mentions = mention_versions(c, me, extra_mention_roots)
    activity = {**raw_activity, **extra_mentions}
    extra_sections = {
        rid: (marked(rid, activity.get(rid, "0"), rid in on_tasks) if marked else None)
        for rid, row in open_rows.items()
        if row
    }
    extra_times = _activity_times(
        c,
        [rid for rid, sec in extra_sections.items() if sec not in ("done", "snoozed") and rid not in pinned],
    )
    extra_done_mids = {
        mid
        for rid, sec in extra_sections.items()
        if sec not in ("done", "snoozed", "passed")
        and rid not in pinned
        and rid in extra_sourced
        and rid in dones
        and modes.get(*extra_sourced[rid]) == "mentions"
        for mid, _, _ in on_tasks.get(rid, ())
    }
    extra_att_seqs = _mention_seqs(c, extra_done_mids)
    extra, extra_person = {}, set()
    for rid, sec in extra_sections.items():
        if sec == "done":
            continue
        protected = (
            rid in pinned or sec in ("snoozed", "passed") or (held is not None and held(rid, activity.get(rid, "0")))
        )
        if rid not in on_tasks and not protected:
            continue
        if not protected and rid in extra_sourced:
            mode = modes.get(*extra_sourced[rid])
            if mode == "off":
                continue
            if mode == "mentions" and rid in dones:
                if not any(extra_att_seqs.get(mid, 0) > dones[rid] for mid, _, _ in on_tasks.get(rid, ())):
                    continue
        if _person_waits(open_rows[rid], on_tasks.get(rid, ()), (), me):
            extra_person.add(rid)
        if protected or rid in extra_person or not _is_stale(open_rows[rid], extra_times, cutoff_dt):
            extra[rid] = open_rows[rid]
    bots, _people = _raisers(c, v, [rid for rid in extra if rid not in pinned], on_tasks, seen)
    unpinned_extra = [rid for rid in extra if rid not in pinned]
    extra_channels = {rid for rid in unpinned_extra if rid in extra_mentions and not extra[rid].get("task_id")}
    extra_newest = {rid: int(raw_activity.get(rid, "0") or 0) for rid in unpinned_extra if rid not in extra_channels}
    extra_newest.update(_thread_newest(c, {rid: int(extra_mentions[rid] or 0) for rid in extra_channels}))
    extra_mine = _mine_last(c, me, extra_newest)
    return [
        _Entry(
            row=row,
            activity=activity.get(rid, "0"),
            mention=rid in on_tasks,
            new_count=int(rid in on_tasks),
            bot=bots.get(rid),
            mine=rid in extra_mine,
            raw=raw_activity.get(rid),
            person=rid in extra_person,
            attention=frozenset(m for m, _, _ in on_tasks.get(rid, ())),
        )
        for rid, row in extra.items()
    ]


def _told_entries(c, v, me, already, marked, pinned, cutoff_dt):
    """Opted-in Done task notices not already in the walk or extra sets."""
    told_map, told_capped = _told_tasks(c, v, me)
    told_candidates = {rid: row for rid, row in told_map.items() if rid not in already}
    told_activity = versions(c, list(told_candidates))
    told_sections = {
        rid: (marked(rid, told_activity.get(rid, "0"), False) if marked else None)
        for rid, row in told_candidates.items()
        if row
    }
    told_times = _activity_times(
        c,
        [rid for rid, sec in told_sections.items() if sec not in ("done", "snoozed") and rid not in pinned],
    )
    told_extra = {
        rid: told_candidates[rid]
        for rid, sec in told_sections.items()
        if sec != "done"
        and (
            sec in ("snoozed", "passed") or rid in pinned or not _is_stale(told_candidates[rid], told_times, cutoff_dt)
        )
    }
    told_mine = _mine_last(
        c, me, {rid: int(told_activity.get(rid, "0") or 0) for rid in told_extra if rid not in pinned}
    )
    entries = [
        _Entry(
            row=row,
            activity=told_activity.get(rid, "0"),
            mention=False,
            new_count=1,
            mine=rid in told_mine,
            raw=told_activity.get(rid, "0"),
        )
        for rid, row in told_extra.items()
    ]
    return entries, told_capped


def _light_card(c, v, e):
    """An entry's card with what a count needs of it: its section, version and marks, never its message or names."""
    direct = e.mention or T.audience_of(e.row) == "personal"
    return _marked_card(
        e, _card(c, v, e.row, e.activity, e.mention, e.new_count, name="", bot=e.bot, direct=direct, mine=e.mine)
    )


def _marked_card(e, cd):
    """`cd` with its rank-cache version, where that is not its own, and whether a person waits in it."""
    rv = _rank_version_of(e)
    if rv != cd["item_version"]:
        cd["_rank_version"] = rv
    if e.person:
        cd["_person"] = True
    return cd


def _rank_version_of(e):
    return _rank_ver(e.row, e.activity, e.activity if e.raw is None else e.raw)


def _render_cards(c, auth, who, v, me, entries, channel_mentions, count_only, need_cards, seen):
    """The entries' cards, in their order: whole for a list. A count's are light, but for the ones `need_cards` names of
    {item ref: rank version}, whose Decide input only a whole card holds."""
    if not count_only:
        return _whole_cards(c, auth, who, v, me, entries, channel_mentions, seen)
    asked = need_cards({"thread:" + e.row["id"]: _rank_version_of(e) for e in entries}) if need_cards else ()
    moved = [e for e in entries if "thread:" + e.row["id"] in asked]
    cards = _whole_cards(c, auth, who, v, me, moved, channel_mentions, seen) if moved else []
    whole = {cd["thread_id"]: cd for cd in cards}
    return [whole.get(e.row["id"]) or _light_card(c, v, e) for e in entries]


def _whole_cards(c, auth, who, v, me, entries, channel_mentions, seen):
    """Full Inbox thread cards: each entry's newest line and who wrote it, its names and its open @."""
    mentioned = {e.row["id"]: set(e.attention) for e in entries if e.mention and e.attention}
    previews = _mention_previews(c, v, mentioned, seen)
    subthreads = {thread for _, (_, _, _, _, thread, _, _) in previews.items() if thread}
    entry_ids = [e.row["id"] for e in entries]
    lines, latest_reply = _lines(c, v, [*entry_ids, *(subthreads - set(entry_ids))], seen)
    all_rows = [e.row for e in entries]
    names = T.shown_names(c, v, all_rows)
    task_pipelines = _task_pipelines(c, [r.get("task_id") for r in all_rows if r.get("task_id")])
    known = teammate_access.Known(c, who, auth)

    my_tokens = None
    names_cache = {}

    def _names_me(rid, clean):
        if rid in names_cache:
            return names_cache[rid]
        if "@" not in clean:
            names_cache[rid] = False
            return False
        nonlocal my_tokens
        if my_tokens is None:
            my_tokens = [tok for actor, toks in T.mention_names(c) if actor == me for tok in toks]
        hit = any(T._spot(clean, tok) is not None for tok in my_tokens)
        names_cache[rid] = hit
        return hit

    focus, mention_at = {}, {}
    for rid, (mline, mwrote, mid, at_ts, thread, mseq, mclean) in previews.items():
        focus[rid] = (mid, thread, mseq, mclean)
        _, _, newest_wrote, msg_id, clean, _, _, _ = lines.get(rid, ("", "", "", "", "", "", 0, ""))
        if rid in channel_mentions:
            mention_at[rid] = at_ts
        elif msg_id in mentioned.get(rid, ()) or _names_me(rid, clean):
            continue
        lines[rid] = (mline, mwrote, newest_wrote, msg_id, clean, mid, mseq, mclean)

    from . import inbox, inbox_pass, inbox_rewrite

    if known.people:
        known._prime_members(entry_ids)
    senders = {rid: known.name(lines[rid][1], rid) for rid in entry_ids if rid in lines and lines[rid][1]}
    display = inbox._actor_names(c, {actor for actor in senders.values() if actor})
    out = []
    for e in entries:
        rid = e.row["id"]
        line, preview_wrote, newest_wrote, msg_id, clean, preview_id, _preview_seq, preview_clean = lines.get(
            rid, ("", "", "", "", "", "", 0, "")
        )
        actor = senders.get(rid)
        sender = {"sender": actor, "_from": display[actor]} if actor else {}
        audience = T.audience_of(e.row)
        direct = e.mention or audience == "personal"
        if direct and audience == "task" and newest_wrote.startswith("bot:"):
            if msg_id not in e.attention and not _names_me(rid, clean):
                direct = False
        cd = _card(
            c,
            v,
            e.row,
            e.activity,
            e.mention,
            e.new_count,
            line,
            sender,
            names.get(rid, ""),
            e.bot,
            direct=direct,
            mine=e.mine,
        )
        _marked_card(e, cd)
        tid = e.row.get("task_id")
        if tid and str(tid) in task_pipelines:
            cd["_pipeline_id"], cd["_pipeline_name"] = task_pipelines[str(tid)]
        if rid in mention_at:
            cd["created_at"] = mention_at[rid]
        if e.mention and rid in focus:
            cd["focus_message_id"], at_thread, focus_seq, focus_clean = focus[rid]
            if at_thread != rid:
                cd["reply_thread_id"] = at_thread
            # Top-level @ in a mentions-mode channel: later main-channel messages are unrelated chatter.
            latest = latest_reply.get(at_thread)
            has_later_replies = not (rid in channel_mentions and at_thread == rid) and (
                latest is not None and latest > (focus_seq, cd["focus_message_id"])
            )
            if (
                not has_later_replies
                and at_thread == rid
                and cd["focus_message_id"] == preview_id == msg_id
                and preview_wrote.startswith("human:")
                and sender
            ):
                cd["_matchable"] = True
                if focus_clean.strip():
                    cd["_match_text"] = focus_clean
        first_line = next((part.strip() for part in str(preview_clean or "").splitlines() if part.strip()), "")
        if first_line and inbox_rewrite.prefix_has_secret(first_line, LINE_MAX):
            cd["_line_secret"] = True
        out.append(cd)

    pf = inbox_pass.passed_from_map(c, [str(cd.get("thread_id") or "") for cd in out], me)
    if pf:
        for cd in out:
            tid = str(cd.get("thread_id") or "")
            if tid in pf:
                cd["passed_from"] = pf[tid]
    return out


def items(
    c,
    auth,
    who,
    marked=None,
    pinned=frozenset(),
    source_modes=None,
    done_versions=None,
    *,
    count_only=False,
    snoozes=frozenset(),
    held=None,
    need_cards=None,
    marked_roots=None,
):
    """(the lane's items, newest activity first as the walk orders them; whether it is partial; whether the walk stopped
    at CATCH_UP_SHOWN roots a person raised, so the count may be past the badge's cap)."""
    v = R._viewer(viewer(auth, who))
    me = str(who.actor)
    stats, seen = {}, {}
    asks, capped = open_task_mentions(c, me)
    unchecked = _mentions_by_root(asks)
    modes = source_modes or {}
    dones = done_versions or {}
    settled = _settler(c, me, unchecked, marked, dones, pinned, modes)
    on_tasks = _mentions_by_root(R._readable_rows(c, v, R._unsettled(asks, settled), {}))
    flags = R._flags(c, v, include_held=False, stats=stats, open_only=True, settled=settled)
    cutoff_dt = H.parse_ts(H.shift(H.now(), days=-INBOX_MAX_AGE_DAYS))
    walk_settled = settled
    if marked_roots is not None or (marked is None and held is None):
        spared = {*pinned, *snoozes, *(marked_roots or ()), *flags[0], *on_tasks}
        walk_settled = _walk_settler(c, settled, spared, modes, cutoff_dt)
    R.kept_raisers(c, v, keep=True)
    # The Inbox settler keeps pinned and post-finish mentions. Catch up's revival rule can drop those again.
    raised = _ask_raisers(c, me, flags, on_tasks, pinned)
    walk = R._walk(c, v, flags, include_held=False, settled=walk_settled, check_finished_tasks=False, raised=raised)
    recheck = {rid for rid, ats in unchecked.items() if len(on_tasks.get(rid, ())) < len(ats)}

    walked, channel_mentions, scanned, full = _walk_entries(
        c, v, me, walk, flags, on_tasks, recheck, marked, pinned, modes, dones, cutoff_dt, held, seen
    )
    partial = bool(stats.get("capped")) or full or scanned >= R.CATCH_UP_SCAN
    walked_ids = {e.row["id"] for e in walked}
    extra = _extra_entries(c, v, me, walked_ids, on_tasks, marked, pinned, snoozes, modes, dones, cutoff_dt, held, seen)
    already = walked_ids | {e.row["id"] for e in extra}
    told, told_capped = _told_entries(c, v, me, already, marked, pinned, cutoff_dt)
    out = _render_cards(c, auth, who, v, me, walked + extra + told, channel_mentions, count_only, need_cards, seen)
    return out, partial or capped or told_capped, full


def attention(c, v):
    """{root id: extra row fields} for the threads sidebar's first group (thread_views._attention_roots), read once a
    snapshot: the roots with an open @, reply or ask for the viewer, by a person or a bot, until they post after it
    (thread_rail._waiting with `open_only`: never a message only written to them; on a task's own thread
    TASK_MENTIONS_SQL), marked `mentioned`, with `new_at` where
    the oldest is when a sub-thread holds it; the roots a write held for their review would land in; and their unread
    DMs, but a DM with one bot and no one else, whose bot's row in Team counts it (threads.bot_dm_unread). Each copy is
    the caller's."""
    v = R._viewer(v)
    found = read_cache.value(c, ("inbox_threads.attention", v.auth, v.who), lambda: _attention(c, v), shared=True)
    return {root: dict(fields) for root, fields in found.items()}


def _attention(c, v):
    # Only what still waits on the reader: a root Catch up flags just for an @ past their mark (`_flags`) waits on
    # nothing more once they have answered it.
    mentions, held = R._waiting(c, v, {}, open_only=True)
    out = {}
    for r in R._readable_rows(c, v, open_task_mentions(c, v.actor)[0], {}):
        mentions.setdefault(str(r["root"]), []).append(str(r["id"]))
    where = {}
    ids = sorted({m for found in mentions.values() for m in found})
    for chunk in range(0, len(ids), 500):
        for r in c.execute(
            "SELECT id, conversation_id, created_at FROM messages WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids[chunk : chunk + 500]),),
        ):
            where[str(r[0])] = (str(r[2] or ""), str(r[1]))
    for root, found in mentions.items():
        oldest = min((where[m] + (m,) for m in found if m in where), default=None)
        new_at = {"thread_id": oldest[1], "message_id": oldest[2]} if oldest and oldest[1] != root else None
        out[root] = {"new_at": new_at, "mentioned": True}
    for root in held:
        out.setdefault(root, {"new_at": None})
    for root in _unread_dms(c, v):
        out.setdefault(root, {"new_at": None})
    return out


def _unread_dms(c, v):
    """The viewer's open DMs, not muted (not one with a single bot), with a message past their read point that is unread
    for them (threads.unread_message_sql: a group DM's bot post reaches each member by a delivery, with no
    `to_actor`) and that they may read."""
    me = v.actor
    found = c.execute(
        "SELECT cv.id, f.last_read_seq FROM thread_followers f JOIN conversations cv ON cv.id=f.thread_id "
        "WHERE f.actor=? AND f.following=1 AND f.notify<>'muted' "
        "AND (cv.audience='personal' OR (cv.audience='participants' AND cv.parent_id IS NULL)) "
        "AND cv.closed_at IS NULL AND cv.archived_at IS NULL AND cv.last_unread_seq>f.last_read_seq",
        (me,),
    ).fetchall()
    # Each DM's row, members and room provenance are read together, not once per DM.
    from . import task_privacy

    rows, members = T.read_threads(c, v, [cv["id"] for cv in found])
    task_privacy.prime_rooms(c, list(rows))
    eligible = []
    for cv in found:
        if not T.readable(c, v, rows[cv["id"]]):
            continue
        others = [a for a in T._dm_members(c, rows[cv["id"]], rows=members[cv["id"]]) if a != me]
        if len(others) == 1 and others[0].startswith("bot:"):
            continue
        eligible.append(cv)
    if not eligible:
        return []
    unread_sql = T.unread_message_sql()
    # Each DM's newest unread message, a seek each, in one statement.
    first_by_dm = {
        m["conversation_id"]: dict(m)
        for m in c.execute(
            f"SELECT m.id, m.conversation_id, m.seq, {R.PLAIN} AS plain FROM json_each(:marks) dm CROSS JOIN messages m "
            "ON m.id=(SELECT n.id FROM messages n WHERE n.conversation_id=dm.key AND n.seq>dm.value "
            f"AND {T.unread_message_sql('n', me=':me')} ORDER BY n.seq DESC LIMIT 1)",
            {"marks": json.dumps({cv["id"]: cv["last_read_seq"] for cv in eligible}), "me": me},
        )
    }
    seen = {}
    readable_dms = {m["conversation_id"] for m in R._readable_rows(c, v, list(first_by_dm.values()), seen)}
    for cv in eligible:
        first = first_by_dm.get(cv["id"])
        if first is None or cv["id"] in readable_dms:
            continue
        cursor = c.execute(
            f"SELECT m.id, m.conversation_id, {R.PLAIN} AS plain FROM messages m WHERE m.conversation_id=? "
            f"AND m.seq>? AND m.seq<=? AND m.id<>? AND {unread_sql} ORDER BY m.seq DESC",
            (cv["id"], cv["last_read_seq"], first["seq"], first["id"], me, me),
        )
        while batch := cursor.fetchmany(50):
            if R._readable_rows(c, v, [dict(m) for m in batch], seen):
                readable_dms.add(cv["id"])
                break
    return [cv["id"] for cv in eligible if cv["id"] in readable_dms]


def readable_versions(c, auth, who, root_ids):
    """Current versions only for roots this viewer can still read. Prime inputs, then check each root as for a mark."""
    from . import task_privacy

    rows = R._rows_by_id(c, sorted({rid for rid in root_ids if rid}))
    roots = {rid: T.thread_row(c, row) for rid, row in rows.items() if not row.get("parent_id")}
    if not roots:
        return {}
    v = viewer(auth, who)
    T.prime_members(c, v, roots, roots=roots)
    task_ids = [row["task_id"] for row in roots.values() if row.get("task_id")]
    if task_ids:
        H.prime_tasks(c, task_ids, with_tags=False)
    task_privacy.prime_rooms(c, roots)
    allowed = [rid for rid, row in roots.items() if T.readable(c, v, row)]
    return current_versions(c, str(who.actor), allowed)


def readable_version(c, auth, who, root_id):
    """The root's current version when the person may read it, else None: a mark is made only on what they read."""
    return readable_versions(c, auth, who, [root_id]).get(root_id)
