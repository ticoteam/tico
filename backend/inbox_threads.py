"""The Inbox's Threads lane (backend/inbox.py): each thread root with something new for the person or an open @ of them.

Catch up's own walk (backend/thread_rail.py `_walk`, with its read checks, its order and its caps), less the writes held
for the person's review, which the Tasks lane lists (`include_held` False: one item each), and with the open @mentions
on a task's own thread (open_mentions.ON_TASK_THREADS), which the walk does not read. A root is one item, whichever
way it came in. Every message passes the thread and per-message check before its root is listed.

An item's version is its root's activity (the newest message seq in its open subtree), so a Done or a snooze lapses at
the next message. The walk goes on past the roots the person marked Done or snoozed at their current version (`marked`)
until CATCH_UP_SHOWN others are found, so a hundred Done threads never hide the next one that needs them. `partial`
says the read stopped at a cap (CATCH_UP_SCAN roots, ATTENTION_SCAN mentions, the CATCH_UP_SHOWN items a count shows,
or TASK_MENTIONS on task threads) and the lane may hold more. Each item's `line` is the newest message of its root the
person may read, its first line clipped, or "", and its `sender` who wrote that message, when the person may be told.
"""

import json

from . import open_mentions
from . import teammate_access
from . import thread_rail as R
from . import threads as T
from .store import H

TASK_MENTIONS = 200  # open mentions on task threads read for one Inbox
LINE_MAX = 240
LINE_TRIES = 3  # newest messages of a root read for its line: the first the person may read is it


def viewer(auth, who):
    return T.viewer(auth, who)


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
    """{root id: root row} of open mentions on task threads the walk did not list, each readable; and whether the read
    reached TASK_MENTIONS."""
    rows = [
        {**dict(r), "root": r["root_id"]} for r in c.execute(open_mentions.ON_TASK_THREADS, (me, me, me, TASK_MENTIONS))
    ]
    capped = len(rows) >= TASK_MENTIONS
    readable = R._readable_rows(c, v, rows, {})
    found = {}
    wanted = sorted({str(r["root"]) for r in readable} - set(roots))
    for rid, row in R._rows_by_id(c, wanted).items():
        if row.get("parent_id") is None and not row.get("archived_at") and not row.get("closed_at"):
            found[rid] = T.thread_row(c, row)
    return found, capped, {str(r["root"]) for r in readable}


def items(c, auth, who, marked=None):
    """(the lane's items, newest activity first as the walk orders them; whether it is partial). `marked(root, version,
    mention)` names the section a mark puts a root in ("done", "snoozed" or None): a Done root is left out, a snoozed one
    listed for the Snoozed section; neither counts toward the CATCH_UP_SHOWN the walk stops at."""
    v = R._viewer(viewer(auth, who))
    stats = {}
    flags = R._flags(c, v, include_held=False, stats=stats)
    task_mentions, capped, mentioned = _task_mentions(c, v, str(who.actor), set())
    found, snoozed, scanned = [], [], 0
    for it in R._walk(c, v, flags, include_held=False):
        scanned = int(it["scanned"])
        rid = it["row"]["id"]
        it["mention"] = bool(it["mention"]) or rid in mentioned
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
    extra = {rid: row for rid, row in task_mentions.items() if rid not in roots and row}
    lines = _lines(c, v, [*roots, *extra])
    known = teammate_access.Known(c, who, auth)

    def card(row, activity, mention, new_count):
        line, wrote = lines.get(row["id"], ("", ""))
        return _card(c, v, row, activity, mention, new_count, line, _from(c, known, row["id"], wrote))

    out = [card(it["row"], it["activity"], it["mention"], it["new_count"]) for it in walked]
    activity = versions(c, list(extra))
    out += [card(row, activity.get(rid, "0"), True, 1) for rid, row in extra.items()]
    return out, partial or capped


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
