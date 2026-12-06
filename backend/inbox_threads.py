"""The Inbox's Threads lane (backend/inbox.py): each thread root with something new for the person or an open @ of them.

Catch up's own walk (backend/thread_rail.py `_walk`, with its read checks, its order and its caps), less the writes held
for the person's review, which the Tasks lane lists (`include_held` False: one item each), and with the open @mentions
on a task's own thread (TASK_MENTIONS_SQL), which the walk does not read. A root is one item, whichever way it came in,
however many messages raised it. Every message passes the thread and per-message check before its root is listed.

A bot and a person are read alike: a bot's @ of the person, its reply to a message of theirs and its unread DM each
raise a root as a person's do. None of it is a wait: a task waits on a person only by an ask or a ❓ (the task-turn
contract, docs/dev/pipelines-v3-cutover.md, C28), and those are in the Tasks lane. So that a crowd of bots cannot
bury a person's own threads, a root raised by bots alone (nothing new in it from a person, and the newest message
the person may read a bot's) is listed for at most BOT_ROOTS_EACH roots a bot and BOT_ROOTS in all, newest activity
first; the rest stay readable in Threads and Catch up, unread as they were. That is a rule, not a read cut short, so
it leaves `partial` (and the Inbox count's 99+) as it was. A root the person pinned is always listed.

An item's version is its root's activity (the newest message seq in its open subtree), so a Done or a snooze lapses at
the next message. The walk goes on past the roots the person marked Done or snoozed at their current version (`marked`)
until CATCH_UP_SHOWN others are found, so a hundred Done threads never hide the next one that needs them. `partial`
says the read stopped at a cap (CATCH_UP_SCAN roots, ATTENTION_SCAN mentions, the CATCH_UP_SHOWN items a count shows,
or TASK_MENTIONS on task threads) and the lane may hold more. Each item's `line` is the newest
message of its root the person may read, its first line clipped, or "", and its `sender` who wrote that message, when
the person may be told.

The threads sidebar ranks first the roots `attention` names: the same open @s and asks, writes held for the person's
review, and unread DMs.
"""

import json

from . import teammate_access
from . import thread_rail as R
from . import threads as T
from .store import H

TASK_MENTIONS = 200  # open mentions on task threads read for one Inbox
LINE_MAX = 240
LINE_TRIES = 3  # newest messages of a root read for its line: the first the person may read is it
BOT_ROOTS_EACH = 5  # roots one bot alone raised that one Inbox lists
BOT_ROOTS = 20  # roots bots alone raised that one Inbox lists, all bots together

# The delivery reasons that need the person: an @ of them (threads' delivery trigger), and a reply to a message of theirs
# (threads' reply trigger). Every other reason only marks the thread unread.
MENTION = "mention"
REPLY = "reply"
# The delivery states that still wait on the person.
WAITING = ("pending", "delivered", "read")
# The partial index message_deliveries_addressed (migration 0056, redefined in 20261106040000) holds these reasons in these
# states. SQLite uses a partial index only when the query names its terms, so the query lists the index's reasons and
# narrows to the reasons that count (MENTION and REPLY, in the WHERE below): `reason = 'mention'` alone plans a scan of
# the person's every delivery (a follower's many follower rows), which is what the index exists to avoid.
INDEXED_REASONS = ("mention", "ask", "assign", "addressed", "reply")


def _in(values):
    return ",".join(f"'{v}'" for v in values)


# A reply to a message of the recipient's in the same thread root, as threads._replied_author reads it: the reply target's
# sender decides, not the delivery's winning reason (a reply that also addresses the person may keep another reason, since
# threads.plan ranks the reasons). A Tico message is read as the message it carries.
REPLIED_TO_RECIPIENT = (
    "(EXISTS (SELECT 1 FROM messages p JOIN conversations pc ON pc.id=p.conversation_id "
    "WHERE p.id=m.in_reply_to AND p.sender_id=d.recipient AND COALESCE(pc.root_id,pc.id)=COALESCE(cv.root_id,cv.id)) "
    "OR EXISTS (SELECT 1 FROM messages p JOIN messages k ON k.id=json_extract(CASE WHEN json_valid(p.refs) THEN p.refs END,'$.carries') "
    "JOIN conversations kc ON kc.id=k.conversation_id "
    f"WHERE p.id=m.in_reply_to AND p.sender_id='{H.TICO_ACTOR}' AND k.sender_id=d.recipient "
    "AND COALESCE(kc.root_id,kc.id)=COALESCE(cv.root_id,cv.id)))"
)

# The open @mentions of a person on tasks' own threads, newest first, at most `?`, with `restricted` and
# `legacy_audience`, which the per-message check reads (thread_rail._readable_rows). Open: its delivery still waits on
# the person (pending, delivered or read: not moot after an edit or a delete, not held or capped), its message is
# neither deleted nor superseded, its conversation is open, and the person has posted nothing in that conversation
# since. A bot's @ or reply counts as a person's does. Parameters: the person, three times, then the limit.
TASK_MENTIONS_SQL = (
    "SELECT m.id, m.conversation_id, coalesce(cv.root_id, cv.id) AS root_id, m.sender_id, m.created_at, "
    "(m.restricted=0 AND m.legacy_audience IS NULL) AS plain "
    # Pin the partial index: the general recipient index would expand this to all of the person's deliveries. CROSS JOIN
    # keeps deliveries first whatever sqlite_stat1 says, then each message and conversation by key.
    "FROM message_deliveries d INDEXED BY message_deliveries_addressed "
    "CROSS JOIN messages m ON m.id=d.message_id CROSS JOIN conversations cv ON cv.id=m.conversation_id "
    f"WHERE d.recipient=? AND d.reason IN ({_in(INDEXED_REASONS)}) AND d.state IN ({_in(WAITING)}) "
    "AND m.sender_id<>? "
    f"AND (d.reason IN ('{REPLY}','{MENTION}') OR {REPLIED_TO_RECIPIENT}) "
    f"AND {H.delivery_counts_sql('m', 'd.recipient', 'd.reason')} "
    "AND m.deleted_at IS NULL AND m.superseded_at IS NULL AND cv.closed_at IS NULL AND cv.archived_at IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM messages r WHERE r.conversation_id=m.conversation_id AND r.sender_id=? "
    "AND r.created_at>m.created_at AND r.deleted_at IS NULL) "
    "AND cv.task_id IS NOT NULL ORDER BY m.created_at DESC, m.id DESC LIMIT ?"
)


def viewer(auth, who):
    return T.viewer(auth, who)


def task_mentions(c, me, limit=TASK_MENTIONS):
    """The open @mentions of `me` on tasks' own threads (TASK_MENTIONS_SQL), newest first, as dicts, unchecked: each
    reader checks what `me` may read of each."""
    return [{**dict(r), "root": r["root_id"]} for r in c.execute(TASK_MENTIONS_SQL, (me, me, me, limit))]


def versions(c, roots):
    """{root id: its version}, the activity of each root's open subtree (thread_rail.ACTIVITY)."""
    if not roots:
        return {}
    rows = c.execute(
        f"SELECT r.id, {R.ACTIVITY} AS activity FROM conversations r WHERE r.id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(roots)),),
    ).fetchall()
    return {str(r[0]): str(int(r[1] or 0)) for r in rows}


def _lines(c, v, roots):
    """{root id: (the first line of its newest message the reader may read, clipped; who wrote it)}."""
    rows = []
    for rid in roots:
        rows += [
            dict(r)
            for r in c.execute(
                f"SELECT m.id, m.conversation_id, m.sender_id, m.body, {R.PLAIN} AS plain FROM messages m WHERE m.conversation_id=? "
                "AND m.deleted_at IS NULL AND m.superseded_at IS NULL ORDER BY m.seq DESC LIMIT ?",
                (rid, LINE_TRIES),
            )
        ]
    out = {}
    for m in R._readable_rows(c, v, rows, {}):
        if m["conversation_id"] in out:
            continue
        first = next((part.strip() for part in str(m["body"] or "").splitlines() if part.strip()), "")
        line = first if len(first) <= LINE_MAX else first[: LINE_MAX - 1].rstrip() + "…"
        out[m["conversation_id"]] = (line, str(m.get("sender_id") or ""))
    return out


def _from(c, known, root, wrote):
    """The card's sender (an actor id) and the name Decide reads for it (inbox.score_input), or neither when the reader
    may not be told who wrote it (teammate_access.Known)."""
    actor = known.name(wrote, root) if wrote else ""
    return {"sender": actor, "_from": str(H.actor_name(c, actor))} if actor else {}


def _card(c, v, row, activity, mention, new_count, line="", sender=None):
    return {
        **(sender or {}),
        "item_ref": "thread:" + row["id"],
        "lane": "threads",
        "kind": "thread",
        "thread_id": row["id"],
        "title": str(T.shown_name(c, v, row) or "")[:200],
        "line": line,
        "audience": T.audience_of(row),
        "task_id": row.get("task_id"),
        "created_at": row.get("last_message_at") or row.get("updated_at") or row.get("created_at") or "",
        "item_version": str(int(activity or 0)),
        "mention": bool(mention),
        "new_count": int(new_count or 0),
        "direct": bool(mention) or T.audience_of(row) == "personal",
    }


def _task_mentions(c, v, me, roots):
    """({root id: root row} of open mentions on task threads the walk did not list, each readable; whether the read
    reached TASK_MENTIONS; {root id: the senders of its readable open mentions})."""
    rows = task_mentions(c, me)
    capped = len(rows) >= TASK_MENTIONS
    readable = R._readable_rows(c, v, rows, {})
    found, senders = {}, {}
    for r in readable:
        senders.setdefault(str(r["root"]), set()).add(str(r["sender_id"]))
    wanted = sorted(set(senders) - set(roots))
    for rid, row in R._rows_by_id(c, wanted).items():
        if row.get("parent_id") is None and not row.get("archived_at") and not row.get("closed_at"):
            found[rid] = T.thread_row(c, row)
    return found, capped, senders


def _senders(c, ids):
    """{message id: its sender} of these messages."""
    if not ids:
        return {}
    rows = c.execute(
        "SELECT id, sender_id FROM messages WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(sorted(ids)),)
    )
    return {str(r[0]): str(r[1] or "") for r in rows}


def _person_raised(c, v, roots, attention):
    """The roots of `roots` holding something new for the viewer from a person: an open @ or ask of theirs by a person
    (`attention`: {root id: the senders of its open ones}), or a person's message past the viewer's mark in its open
    subtree (thread_views.unread_terms)."""
    out = {rid for rid in roots if any(H.is_human(s) and s != v.actor for s in attention.get(rid, ()))}
    rest = sorted(set(roots) - out)
    if rest:
        by_person, _ = T.unread_terms(c, v)
        out |= {
            str(r[0])
            for r in c.execute(
                f"SELECT r.id FROM conversations r WHERE r.id IN (SELECT value FROM json_each(:ids)) AND {by_person}",
                {"ids": json.dumps(rest), "me": v.actor},
            )
        }
    return out


def _bot_guard(c, v, cards, lines, attention, exempt):
    """`cards` less the roots past BOT_ROOTS_EACH for their bot or BOT_ROOTS in all that bots alone raised, in the
    order listed. A root in `exempt` (pinned, snoozed) is kept and counts toward neither."""
    bots = {
        cd["thread_id"]: lines.get(cd["thread_id"], ("", ""))[1]
        for cd in cards
        if cd["thread_id"] not in exempt and lines.get(cd["thread_id"], ("", ""))[1].startswith("bot:")
    }
    if not bots:
        return cards
    raised = _person_raised(c, v, list(bots), attention)
    each, total, kept = {}, 0, []
    for cd in cards:
        bot = bots.get(cd["thread_id"])
        if bot is None or cd["thread_id"] in raised:
            kept.append(cd)
            continue
        if each.get(bot, 0) >= BOT_ROOTS_EACH or total >= BOT_ROOTS:
            continue
        each[bot] = each.get(bot, 0) + 1
        total += 1
        kept.append(cd)
    return kept


def items(c, auth, who, marked=None, pinned=frozenset()):
    """(the lane's items, newest activity first as the walk orders them; whether it is partial). `marked(root,
    version, mention)` names the section a mark puts a root in ("done", "snoozed" or None): a Done root is left out, a
    snoozed one listed for the Snoozed section; neither counts toward the CATCH_UP_SHOWN the walk stops at. `pinned`:
    the root ids the person pinned, which the bot guard (`_bot_guard`) never leaves out."""
    v = R._viewer(viewer(auth, who))
    stats = {}
    flags = R._flags(c, v, include_held=False, stats=stats)
    task_mentions_, capped, on_tasks = _task_mentions(c, v, str(who.actor), set())
    found, snoozed, scanned = [], [], 0
    for it in R._walk(c, v, flags, include_held=False):
        scanned = int(it["scanned"])
        rid = it["row"]["id"]
        it["mention"] = bool(it["mention"]) or rid in on_tasks
        section = marked(rid, str(int(it["activity"] or 0)), it["mention"]) if marked else None
        if section == "snoozed" and len(snoozed) < R.CATCH_UP_SHOWN:
            snoozed.append(it)
        if section:
            continue
        found.append(it)
        if len(found) >= R.CATCH_UP_SHOWN:
            break
    partial = bool(stats.get("capped")) or len(found) >= R.CATCH_UP_SHOWN or scanned >= R.CATCH_UP_SCAN
    walked = found + snoozed
    roots = {it["row"]["id"] for it in walked}
    extra = {rid: row for rid, row in task_mentions_.items() if rid not in roots and row}
    lines = _lines(c, v, [*roots, *extra])
    known = teammate_access.Known(c, who, auth)
    message_senders = _senders(c, {m for it in found for m in it.get("attention") or ()})
    attention = {rid: set(s) for rid, s in on_tasks.items()}
    for it in found:
        senders = attention.setdefault(it["row"]["id"], set())
        senders.update(message_senders.get(m, "") for m in it.get("attention") or ())

    def card(row, activity, mention, new_count):
        line, wrote = lines.get(row["id"], ("", ""))
        return _card(c, v, row, activity, mention, new_count, line, _from(c, known, row["id"], wrote))

    out = [card(it["row"], it["activity"], it["mention"], it["new_count"]) for it in walked]
    activity = versions(c, list(extra))
    out += [card(row, activity.get(rid, "0"), True, 1) for rid, row in extra.items()]
    # A snoozed root is listed for the Snoozed section, not the main list: the guard leaves it be.
    out = _bot_guard(c, v, out, lines, attention, {*pinned, *(it["row"]["id"] for it in snoozed)})
    return out, partial or capped


def attention(c, v):
    """{root id: extra row fields} for the threads sidebar's first group (thread_views._attention_roots), read once a
    snapshot: the roots with an open @ or ask of the viewer, by a person or a bot, until they post after it (Catch up's
    rule, thread_rail._flags, and on a task's own thread TASK_MENTIONS_SQL), marked `mentioned`, with `new_at` where
    the oldest is when a sub-thread holds it; the roots a write held for their review would land in; and their unread
    DMs, but a DM with one bot and no one else, whose bot's row in Team counts it (threads.bot_dm_unread). Each copy is
    the caller's."""
    from . import read_cache

    v = R._viewer(v)
    found = read_cache.value(c, ("inbox_threads.attention", v.auth, v.who), lambda: _attention(c, v), shared=True)
    return {root: dict(fields) for root, fields in found.items()}


def _attention(c, v):
    # A root Catch up flags only for an @ past the reader's mark (`_mentioned`, no message ids) waits on nothing more
    # once they have answered it: the sidebar keeps the open ones.
    flagged, held, _homes = R._flags(c, v)
    mentions = {root: found for root, found in flagged.items() if found}
    out = {}
    for r in R._readable_rows(c, v, task_mentions(c, v.actor), {}):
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
    # Each DM's row and members are read together (threads.read_threads), not once per DM.
    rows, members = T.read_threads(c, v, [cv["id"] for cv in found])
    out, seen = [], {}
    for cv in found:
        if not T.readable(c, v, rows[cv["id"]]):
            continue
        others = [a for a in T._dm_members(c, rows[cv["id"]], rows=members[cv["id"]]) if a != me]
        if len(others) == 1 and others[0].startswith("bot:"):
            continue
        for m in c.execute(
            f"SELECT m.id, m.conversation_id, {R.PLAIN} AS plain FROM messages m WHERE m.conversation_id=? AND m.seq>? "
            f"AND {T.unread_message_sql()} ORDER BY m.seq DESC",
            (cv["id"], cv["last_read_seq"], me, me),
        ):
            if R._readable_rows(c, v, [dict(m)], seen):
                out.append(cv["id"])
                break
    return out


def readable_version(c, auth, who, root_id):
    """The root's current version when the person may read it, else None: a mark is made only on what they read."""
    row = T.thread_row(c, root_id)
    if row is None or row.get("parent_id") or not T.readable(c, viewer(auth, who), row):
        return None
    return versions(c, [root_id]).get(root_id)


def gone_since(c, item_ref):
    """When a thread's root closed or was archived, or '' while it is open (an unknown root: the epoch)."""
    root = item_ref.partition(":")[2]
    row = c.execute("SELECT closed_at, archived_at FROM conversations WHERE id=?", (root,)).fetchone()
    if row is None:
        return "1970-01-01T00:00:00.000000Z"
    return str(row["closed_at"] or row["archived_at"] or "")
