# pyright: strict
"""Reads: bots, people, conversations, messages, the inbox, tasks and their lists, status, turns and events.

The one-row reads (`bot`, `human`, `conversation`, `message`, `task`), the snapshot primers (`prime_*`), the list
reads (`bots`, `conversations_for`, `messages`, `inbox_pages`, `tasks`, `task_flow`), and status, turn, refusal and
event reads.

Split out of hubdb.py, which re-exports every name here, so `H.task` and `from .hubdb import ...` callers are
unchanged. This module imports nothing from hubdb at load, so hubdb can import it; it reaches hubdb's names (its own
moved ones too) through `_H()` when it runs, so a test that patches `H.task` or `H.message` patches every caller.
Four constants of this section stay in hubdb.py, since each reads a hubdb name at load: `WAITING_TERMS` and
`UNREAD_PAGE_SQL` (`delivery_counts_sql`), `TASK_SQL` (`TASKS`) and `_TASK_ROW_READS` (`TASK_SQL`).
"""

import json
import re
import threading
from collections.abc import Callable
from typing import Any, cast

from .hubdb_core import hub as _H


# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "BOT_SQL",
    "bot",
    "resolve_bot",
    "rename_bot",
    "archived_bots",
    "bot_roster",
    "bots",
    "HUMAN_ACCOUNT_COLUMNS",
    "human",
    "humans",
    "CONVERSATION_SQL",
    "conversation",
    "prime_conversations",
    "conversation_rows",
    "conversations_for",
    "chats_with",
    "MESSAGE_SQL",
    "message",
    "prime_messages",
    "_prime_message_lookups",
    "MESSAGE_PARENT_DEPTH",
    "prime_message_rows",
    "message_view",
    "messages",
    "undelivered",
    "inbox_pages",
    "mark_answered",
    "inbox",
    "notices",
    "TASK_ROW_SQL",
    "prime_task_rows",
    "prime_tasks",
    "task",
    "task_untagged",
    "task_labels",
    "labels_in_use",
    "FINISHED_WHEN",
    "KEYSET_SQL",
    "TASK_ORDERS",
    "task_sort_key",
    "tasks",
    "_kept_task_rows",
    "task_flow",
    "status",
    "status_live",
    "status_all",
    "status_history",
    "turns",
    "refusals_for",
    "events",
    "TASK_ORIGIN_SQL",
    "prime_task_origins",
    "task_origin",
]


BOT_SQL = "SELECT * FROM bots WHERE id=?"


def bot(conn: Any, bot_id: Any):
    """The bot with this id: an actor's id, or a foreign key's value. Never a slug: a person's or a client's input
    goes through resolve_bot, which accepts either."""
    H = _H()
    return H._one(conn, H.BOT_SQL, (H.actor_id(bot_id),))


def resolve_bot(conn: Any, ref: Any):
    """The bot a person or a client named, by id or by slug (a route, a field, a command argument), or None.
    No slug can name another bot's id (bots_identity_insert), so at most one row can match."""
    H = _H()
    value = str(ref or "").strip()
    if value.startswith("bot:"):
        value = value[4:]
    if not value:
        return None
    return H._one(conn, "SELECT * FROM bots WHERE id=? OR slug=?", (value, value))


def rename_bot(conn: Any, bot_id: Any, new_slug: Any):
    """Give a bot a new slug. Only the label changes: its id, and so every actor string, reference and history row
    that names it, stays as it was. A slug may not name another bot's id (bots_identity_slug)."""
    H = _H()
    slug = str(new_slug or "").strip()
    row = H.bot(conn, bot_id)
    if row is None:
        raise ValueError(f"no bot {bot_id!r}")
    if not slug:
        raise ValueError("a bot needs a slug")
    conn.execute("UPDATE bots SET slug=? WHERE id=?", (slug, row["id"]))
    return H.bot(conn, row["id"])


def bots(conn: Any, state: Any = None):
    """Every bot, or those in `state`, ordered by slug: each a dict of the caller's own. Every bot's row is shared
    between requests until a bot changes (row_clock.bots), and a state is picked from it."""
    return [dict(row) for row in _bot_rows(conn) if not state or row["state"] == state]


def _bot_rows(conn: Any) -> Any:
    """Every bot's shared row, never to be changed."""
    H = _H()
    from .read_cache import cache, prime, rows  # pyright: ignore[reportUnknownVariableType]
    from .row_clock import BOTS

    found = cast(Any, rows)(conn, BOTS)
    values = cast(Any, cache)(conn)
    if values is not None and ("bots primed",) not in values:
        # Every bot, once a snapshot: each bot() lookup that follows reads none.
        cast(Any, prime)(conn, H.BOT_SQL, {(row["id"],): row for row in found})
        values[("bots primed",)] = True
    return found


def bot_roster(conn: Any) -> list[dict[str, Any]]:
    """Every bot as H.bots gives it but without `last_turn_at`, for a caller that reads none of it: shared between
    requests until a bot is added, removed, renamed or changes state (roster_clock), which a finished turn is not."""
    from . import roster_clock

    # The columns roster_clock counts: all but `last_turn_at`, which every finished turn writes.
    sql = f"SELECT {','.join(roster_clock.BOTS_CLOCKED)} FROM bots ORDER BY slug"
    found = roster_clock.shared(conn, ("bot_roster",), lambda: tuple(conn.execute(sql)))
    return [dict(row) for row in found]


def archived_bots(conn: Any) -> frozenset[str]:
    """The archived bots' ids, picked from H.bots' shared rows: a page that asks reads every bot's row anyway (and its
    bot() lookups come from them), so its own read of the archived ones was one statement more. Picked once a snapshot:
    a permission check over every bot asks it once per bot (Auth.manages)."""
    from .read_cache import value

    return value(
        conn,
        ("archived_bots",),
        lambda: frozenset(row["id"] for row in _bot_rows(conn) if row["state"] == "archived"),
        shared=True,
    )


# The Tico account a person signed in with (backend/oidc.py `person`): matched by the sign-in only, never sent out.
HUMAN_ACCOUNT_COLUMNS = ("idp_issuer", "idp_sub")


def human(conn: Any, pid: Any):
    H = _H()
    row = H._one(conn, "SELECT * FROM humans WHERE id=?", (H.actor_id(pid),))
    if row:
        row["teams"] = H._json(row.get("teams"), []) or cast("list[Any]", [])
        for key in H.HUMAN_ACCOUNT_COLUMNS:
            row.pop(key, None)
    return row


def humans(conn: Any):
    H = _H()
    out = H._rows(conn.execute("SELECT * FROM humans ORDER BY id"))
    for row in out:
        row["teams"] = H._json(row.get("teams"), []) or cast("list[Any]", [])
        for key in H.HUMAN_ACCOUNT_COLUMNS:
            row.pop(key, None)
    return out


CONVERSATION_SQL = "SELECT * FROM conversations WHERE id=?"


def conversation(conn: Any, conversation_id: Any):
    H = _H()
    row = H._one(conn, H.CONVERSATION_SQL, (conversation_id,))
    if row:
        row["participants"] = H._json(row.get("participants"), []) or cast("list[Any]", [])
    return row


def prime_conversations(conn: Any, ids: Any):
    """Read these conversations in one query per 500 for the conversation() lookups that follow in this snapshot."""
    H = _H()
    from .read_cache import cache, prime

    values = cast(Any, cache)(conn)
    wanted = {cid for cid in ids if cid}
    if values is not None:
        wanted = {cid for cid in wanted if ("one", H.CONVERSATION_SQL, (cid,)) not in values}
    for part in H.chunks(sorted(wanted)):
        found = {
            row["id"]: row
            for row in conn.execute("SELECT * FROM conversations WHERE id IN (%s)" % ",".join("?" * len(part)), part)
        }
        cast(Any, prime)(conn, H.CONVERSATION_SQL, {(cid,): found.get(cid) for cid in part})


def conversation_rows(conn: Any, ids: Any):
    """{id: stored row} for these conversations (a missing one left out), sharing the snapshot's one-conversation reads:
    only those not read yet are read, one query per 500 (prime_conversations). Outside a snapshot, one query per 500."""
    H = _H()
    from .read_cache import cache

    ids = list(dict.fromkeys(cid for cid in ids if cid))
    values = cast(Any, cache)(conn)
    if values is None:
        found: dict[Any, Any] = {}
        for part in H.chunks(ids):
            for row in conn.execute("SELECT * FROM conversations WHERE id IN (%s)" % ",".join("?" * len(part)), part):
                found[row["id"]] = row
    else:
        H.prime_conversations(conn, ids)  # reads nothing it writes: `values` is still the snapshot's
        found = {cid: values.get(("one", H.CONVERSATION_SQL, (cid,))) for cid in ids}
    # In the order asked, either way.
    out: dict[Any, Any] = {}
    for cid in ids:
        row = found.get(cid)
        if row is not None:
            out[cid] = row
    return out


def conversations_for(conn: Any, actor: Any, limit: Any = 100):
    """Every conversation this actor is a participant in, newest first."""
    H = _H()
    # Filtered in SQL: a window of the newest conversations company-wide lost an older chat behind many newer ones.
    out: list[Any] = []
    for row in H._rows(
        conn.execute(
            "SELECT * FROM conversations c WHERE EXISTS (SELECT 1 FROM "
            "json_each(CASE WHEN json_valid(c.participants) THEN c.participants END) WHERE value=?) ORDER BY "
            "COALESCE(c.last_message_at, c.created_at) DESC LIMIT ?",
            (actor, limit),
        )
    ):
        row["participants"] = H._json(row.get("participants"), []) or cast("list[Any]", [])
        out.append(row)
    return out


def chats_with(conn: Any, actor: Any, bot_actor_id: Any):
    """The actor's open chat with this bot, or its readable Home after the bot's chats move, newest first.
    Found directly, not from the newest conversations: a bot's page opened a month after the last
    message still finds its chat (conversations_for scans a recent window only)."""
    H = _H()
    from . import rooms

    out: list[Any] = []
    for row in H._rows(
        conn.execute(
            "SELECT * FROM conversations WHERE kind='chat' AND task_id IS NULL "
            "AND closed_at IS NULL AND participants LIKE ? ORDER BY "
            "COALESCE(last_message_at, created_at) DESC",
            (f'%"{bot_actor_id}"%',),
        )
    ):
        row["participants"] = H._json(row.get("participants"), []) or cast("list[Any]", [])
        if actor not in row["participants"] or bot_actor_id not in row["participants"]:
            continue
        # With the Assistant, a person's chat is their Main; its other threads are GET /api/v2/assistant/threads'.
        if row.get("scope") == rooms.PERSONAL and row.get("room_key") == rooms.ASSISTANT_ROOM:
            if row["id"] != rooms.main_assistant_id(conn, row.get("owner_id")):
                continue
        out.append(row)
    from . import bot_home_merge

    home_id = cast(Any, bot_home_merge).home_for_chat(conn, actor, bot_actor_id, create=False)
    if home_id:
        home = H._one(conn, "SELECT * FROM conversations WHERE id=?", (home_id,))
        if home and all(row["id"] != home_id for row in out):
            home["participants"] = H._json(home.get("participants"), []) or cast("list[Any]", [])
            out.append(home)
            out.sort(
                key=lambda row: (row.get("last_message_at") or row.get("created_at") or "", row["id"]), reverse=True
            )
    return out


MESSAGE_SQL = "SELECT * FROM messages WHERE id=?"


def message(conn: Any, message_id: Any, *, include_deleted: Any = False):
    H = _H()
    row = H._one(conn, H.MESSAGE_SQL + ("" if include_deleted else " AND deleted_at IS NULL"), (message_id,))
    return H.message_view(conn, row)


def prime_messages(conn: Any, ids: Any):
    """Read these messages in one query per 500 for the message() lookups that follow in this snapshot, deleted or not.
    Returns {id: stored row} of those found (empty outside a snapshot, where nothing is kept)."""
    H = _H()
    from .read_cache import cache

    values = cast(Any, cache)(conn)
    if values is None:
        return cast("dict[Any, Any]", {})
    wanted = {mid for mid in ids if mid}
    known = {mid for mid in wanted if ("one", H.MESSAGE_SQL, (mid,)) in values}
    out = {
        mid: values[("one", H.MESSAGE_SQL, (mid,))]
        for mid in known
        if values[("one", H.MESSAGE_SQL, (mid,))] is not None
    }
    for part in H.chunks(sorted(wanted - known)):
        found = {
            row["id"]: row
            for row in conn.execute("SELECT * FROM messages WHERE id IN (%s)" % ",".join("?" * len(part)), part)
        }
        H._prime_message_lookups(conn, part, found)
        out.update(found)
    return out


def _prime_message_lookups(conn: Any, ids: Any, found: Any):
    """Seed both message() lookups for `ids` from `found`, {id: stored row}: a row missing from it is no message."""
    H = _H()
    from .read_cache import prime

    cast(Any, prime)(conn, H.MESSAGE_SQL, {(mid,): found.get(mid) for mid in ids})
    live = {mid: row for mid, row in found.items() if row["deleted_at"] is None}
    cast(Any, prime)(conn, H.MESSAGE_SQL + " AND deleted_at IS NULL", {(mid,): live.get(mid) for mid in ids})


MESSAGE_PARENT_DEPTH = 100  # task_privacy and live_privacy refuse a provenance walk of more messages than this


def prime_message_rows(conn: Any, rows: Any):
    """Seed message() with stored rows already read whole in this snapshot (a join's `m.*`), then read the messages
    they reply to or answer, and their question replies, a level at a time in one query per 500 each, so the walks
    (task_privacy.message_tasks, live_privacy) read none of them one by one. Returns every row seeded or read."""
    H = _H()
    from .read_cache import cache

    values = cast(Any, cache)(conn)
    if values is None:
        return cast("list[Any]", [])
    rows = {row["id"]: row for row in rows if row and row["id"]}
    H._prime_message_lookups(conn, list(rows), rows)
    level, seen = list(rows.values()), set(rows)
    for _ in range(H.MESSAGE_PARENT_DEPTH):
        parents: set[Any] = set()
        answers = {row["id"]: row for row in H.prime_review_answers(conn, level)}
        H._prime_message_lookups(conn, list(answers), answers)
        parents.update(answers)
        for row in level:
            refs = H._json(row["refs"], {}) or cast("dict[Any, Any]", {})
            parents.add(row["in_reply_to"])
            for key in ("answers", "inputs"):
                if isinstance(refs, dict) and isinstance(cast("dict[str, Any]", refs).get(key), list):
                    parents.update(v for v in cast("list[Any]", refs[key]) if isinstance(v, str))
        wanted = {mid for mid in parents if mid and mid not in seen}
        if not wanted:
            break
        seen |= wanted
        level = list(H.prime_messages(conn, wanted).values())
        rows.update((row["id"], row) for row in level)
    return list(rows.values())


def message_view(conn: Any, row: Any):
    """Decorate a complete stored row without reading the same message again. Its wake key stays the engine's: it may
    name a task the reader may not open (task_privacy.INTERNAL_MESSAGE_COLUMNS)."""
    H = _H()
    if row:
        row = dict(row)
        row.pop("wake_key", None)
        row["refs"] = H._json(row.get("refs"), {}) or cast("dict[Any, Any]", {})
        if row["kind"] == "ask" and row["refs"].get("questions"):
            row["ask"] = {k: row["refs"].get(k) for k in ("questions", "who")}
            row["answers"] = H.review_answers(conn, row["id"])
        if row["refs"].get("answer"):
            row["answer"] = row["refs"]["answer"]
    return row


def messages(conn: Any, conversation_id: Any, since: Any = None, limit: Any = 200):
    H = _H()
    sql = "SELECT * FROM messages WHERE conversation_id=? AND deleted_at IS NULL"
    args = [conversation_id]
    if since:
        sql += " AND created_at > ?"
        args.append(since)
    out = H._rows(conn.execute(sql + " ORDER BY created_at LIMIT ?", (*args, limit)))
    for row in out:
        row["refs"] = H._json(row.get("refs"), {}) or cast("dict[Any, Any]", {})
    return out


def undelivered(conn: Any, to_actor: Any = None, limit: Any = 200):
    """What Tico's mailbox loop reads: messages no runtime has accepted yet. For one recipient, its pending
    deliveries (message_deliveries: the messages addressed to it and those that reach it otherwise)."""
    H = _H()
    if to_actor:
        out = H._rows(
            conn.execute(
                "SELECT m.* FROM message_deliveries d JOIN messages m ON m.id=d.message_id WHERE d.recipient=? "
                "AND d.state='pending' AND m.deleted_at IS NULL ORDER BY d.created_at LIMIT ?",
                (to_actor, limit),
            )
        )
        for row in out:
            row["refs"] = H._json(row.get("refs"), {}) or cast("dict[Any, Any]", {})
        return out
    sql = "SELECT * FROM messages WHERE delivered_at IS NULL AND deleted_at IS NULL"
    args: list[Any] = []
    out = H._rows(conn.execute(sql + " ORDER BY created_at LIMIT ?", (*args, limit)))
    for row in out:
        row["refs"] = H._json(row.get("refs"), {}) or cast("dict[Any, Any]", {})
    return out


def inbox_pages(conn: Any, actor: Any, at: Any = None, size: Any = 100):
    """`actor`'s unread or undelivered messages, newest first, `size` at a time, each once. A bot that never marks
    messages read holds thousands, and a reader that wants only the newest few stops paging: the rest are not read.
    Each page carries on below the last (created, rowid) of the one before, so messages sent in the same instant are
    neither repeated nor skipped. Read the pages in one snapshot."""
    H = _H()
    at = at or H.now()
    created, seq = "\uffff", 1 << 62  # above every stored time and rowid: the first page is the newest
    while True:
        rows = H._rows(conn.execute(H.UNREAD_PAGE_SQL, (actor, at, created, created, seq, size)))
        if not rows:
            return
        created, seq = rows[-1]["_at"], rows[-1]["_seq"]
        for row in rows:
            del row["_seq"], row["_at"]
            row["refs"] = H._json(row.get("refs"), {}) or cast("dict[Any, Any]", {})
        yield rows
        if len(rows) < size:
            return


def mark_answered(conn: Any, rows: Any):
    """Set each message's `answered_at`, kept on the inbox shape: always None, since nothing asks in a message now.
    A wake's key stays the server's (it may name a task the reader may not open): the inbox serves no `wake_key`."""
    for row in rows:
        row["answered_at"] = None
        row.pop("wake_key", None)
    return rows


def inbox(conn: Any, actor: Any, at: Any = None):
    """What is waiting for me: unread or undelivered messages, oldest first, and my open tasks."""
    H = _H()
    rows = [row for page in H.inbox_pages(conn, actor, at, size=500) for row in page][::-1]
    return {
        "actor": actor,
        "messages": H.mark_answered(conn, rows),
        "tasks": H.tasks(conn, owner=actor, status=H.ACTIVE_STATUSES),
    }


def notices(conn: Any, actor: Any, at: Any = None):
    """The inbox tab: unexpired notices, unread first."""
    H = _H()
    at = at or H.now()
    rows = H._rows(
        conn.execute(
            "SELECT * FROM messages WHERE recipient_id=? AND kind='notice' "
            "AND (expires_at IS NULL OR expires_at > ?) "
            "ORDER BY (read_at IS NOT NULL), created_at DESC",
            (actor, at),
        )
    )
    for row in rows:
        row["refs"] = H._json(row.get("refs"), {}) or cast("dict[Any, Any]", {})
    return rows


# The same one-task read as task_engine.task, task_privacy and waiting_on.prime key it in the snapshot (read_cache.one).
TASK_ROW_SQL = "SELECT * FROM tasks WHERE id=?"


def prime_task_rows(conn: Any, rows: Any):
    """Seed both one-task reads (TASK_SQL, TASK_ROW_SQL) with whole task rows (`SELECT *`, as stored) already read in
    this snapshot, so neither task() nor task_engine.task() nor waiting_on.prime reads them again."""
    H = _H()
    from .read_cache import prime

    found = {(row["id"],): row for row in rows}
    cast(Any, prime)(conn, H.TASK_SQL, found)
    cast(Any, prime)(conn, H.TASK_ROW_SQL, found)


def prime_tasks(conn: Any, ids: Any, with_tags: Any = True):
    """Read these tasks and their tags in one query each per 500, for the task() lookups that follow in this snapshot
    (a list that reads each task, its ancestors and its relations one at a time). `with_tags=False`: the rows only."""
    H = _H()
    from .read_cache import cache, prime, prime_rows

    values = cast(Any, cache)(conn)
    if values is None:
        return
    wanted = {tid for tid in ids if tid}
    # A row already read in this snapshot, under either one-task read, is not read again (it stands for the other read
    # too); only its missing tags are.
    for have, other in ((H.TASK_ROW_SQL, H.TASK_SQL), (H.TASK_SQL, H.TASK_ROW_SQL)):
        known = [tid for tid in wanted if ("one", have, (tid,)) in values and ("one", other, (tid,)) not in values]
        cast(Any, prime)(conn, other, {(tid,): values[("one", have, (tid,))] for tid in known})
    unread = sorted(tid for tid in wanted if ("one", H.TASK_SQL, (tid,)) not in values)
    for part in H.chunks(unread):
        marks = ",".join("?" * len(part))
        found = {row["id"]: row for row in conn.execute(f"SELECT * FROM {H.TASKS} tasks WHERE id IN ({marks})", part)}
        cast(Any, prime)(conn, H.TASK_SQL, {(tid,): found.get(tid) for tid in part})
        cast(Any, prime)(conn, H.TASK_ROW_SQL, {(tid,): found.get(tid) for tid in part})
    for part in H.chunks(sorted(tid for tid in wanted if with_tags and (H.TASK_TAGS_SQL % "?", (tid,)) not in values)):
        marks = ",".join("?" * len(part))
        tags: dict[Any, list[Any]] = {tid: [] for tid in part}
        for row in conn.execute(H.TASK_TAGS_SQL % marks, part):
            tags[row["task_id"]].append(row)
        cast(Any, prime_rows)(conn, H.TASK_TAGS_SQL % "?", {(tid,): found for tid, found in tags.items()})


def task(conn: Any, task_id: Any):
    H = _H()
    row = H._one(conn, H.TASK_SQL, (task_id,))
    if row:
        H.hydrate_task_tags(conn, [row])
    return row


def task_untagged(conn: Any, task_id: Any):
    """The task row without its tags: for a check that reads none of them (who may read it), so a page of checks
    primed by prime_tasks(with_tags=False) reads no tags one task at a time."""
    H = _H()
    return H._one(conn, H.TASK_SQL, (task_id,))


def task_labels(row: Any):
    return [tag["key"] for tag in (row or cast("dict[Any, Any]", {})).get("tags", [])]


def labels_in_use(conn: Any, visible: Any = "1"):
    """Every label on a task that is still open, most used first. `visible` limits it to
    the tasks the caller may read (`Auth.task_sql`)."""
    H = _H()
    marks = ",".join("?" * len(H.ACTIVE_STATUSES))
    return [
        r[0]
        for r in conn.execute(
            f"SELECT tags.key, COUNT(*) n FROM (SELECT id FROM tasks WHERE status IN ({marks}) "
            f"AND ({visible})) visible_tasks JOIN task_tags ON task_tags.task_id=visible_tasks.id "
            "JOIN tags ON tags.id=task_tags.tag_id "
            "GROUP BY tags.key ORDER BY n DESC, tags.key",
            H.ACTIVE_STATUSES,
        )
    ]


# A keyset page starts after the last row's sort key: queue order (rank-less last, rank, created, id), finished order
# (most recently finished first, id), or made order (newest or oldest first, id). Row values compare left to right as
# the ORDER BY sorts. created_at is a nullable
# column: a missing date is '' here, which sorts where NULL does (before every date ascending, after every date
# descending), so a row with none is still reached and its key still round-trips as a string.
# When a finished task finished: its first time set, or '' (never NULL), the archive's order and its index's
# (tasks_finished_time) word for word.
FINISHED_WHEN = "COALESCE(done_at,closed_at,updated_at,created_at,'')"


KEYSET_SQL = {
    "queue": "((rank IS NULL), COALESCE(rank, 0), COALESCE(created_at, ''), id) > (?, ?, ?, ?)",
    # The second term holds no row the first does not: it is the range SQLite seeks in the index, which it does not do
    # for the pair, so a deep page starts at its place instead of walking every row before it.
    "finished": f"({FINISHED_WHEN}, id) < (?, ?) AND {FINISHED_WHEN} <= ?",
    "newest": "(COALESCE(created_at, ''), id) < (?, ?)",
    "oldest": "(COALESCE(created_at, ''), id) > (?, ?)",
}


# The ORDER BY of each list order. Made order sorts the same COALESCE KEYSET_SQL compares, so a missing created_at and
# '' are one key (first oldest, last newest) and a page boundary between them loses no row.
TASK_ORDERS = {
    "queue": "(rank IS NULL), rank, created_at, id",
    "finished": f"{FINISHED_WHEN} DESC, id DESC",  # most recently done first
    "newest": "COALESCE(created_at, '') DESC, id DESC",
    "oldest": "COALESCE(created_at, ''), id",
}


def task_sort_key(row: Any, order: Any = "queue"):
    """The sort key `tasks(after=...)` takes, of one raw task row, as a list that survives JSON."""
    if order == "queue":
        return [int(row.get("rank") is None), row.get("rank") or 0, row.get("created_at") or "", row["id"]]
    if order in ("newest", "oldest"):
        # the order's name first: a page start is only ever taken in the order that gave it
        return [order, row.get("created_at") or "", row["id"]]
    when = next((row[k] for k in ("done_at", "closed_at", "updated_at", "created_at") if row.get(k) is not None), "")
    return [when, row["id"]]


def tasks(
    conn: Any,
    owner: Any = None,
    requester: Any = None,
    status: Any = None,
    limit: int | None = 500,
    lane: Any = None,
    label: Any = None,
    offset: Any = 0,
    order: Any = "queue",
    visible: Any = None,
    number: Any = None,
    updated_since: Any = None,
    member: Any = None,
    role: Any = None,
    ids: Any = None,
    snoozed: Any = None,
    q: Any = None,
    exclude_owner: Any = None,
    match: Any = (),
    after: Any = None,
    keys_only: Any = False,
    per_stage: Any = False,
    per_stage_limit: int | None = None,
    leave_out: Any = (),
):
    """Tasks, newest work first. `visible` is a WHERE fragment over the task's own columns (from
    `Auth.task_sql`), so a caller's page and its `offset` are cut in the query. `updated_since` is a stored timestamp.
    `member` keeps the tasks that actor is on
    in some role (task_roles), or in `role` when given. `ids` limits it to those tasks (a delta
    read's changed ones). `snoozed` is "hide" (leave out snoozed tasks), "only", or None for both.
    `exclude_owner` leaves out one owner's tasks. `limit=None` reads every match. `match` is more WHERE fragments
    over the task's own columns, each with its arguments (backend/task_match.py, the Tasks page's filters). `after` is
    a keyset start: the sort key of the last row a page gave (`task_sort_key`), so the page holds the rows after it.
    `keys_only` answers every match's (id, title, number, status) in order instead (the first `limit`), for a filter
    worked out in Python.
    `per_stage` answers {stage_id: count} of every match instead (None for tasks in no stage), in one grouped read
    that loads no row: the same selection whatever the page, its order or its keyset start.
    `leave_out` names columns the rows are read without (a list's `body` and `checkpoint`, up to pages of text each,
    which it never shows): such rows serve this snapshot's slim one-task reads only (waiting_on.SLIM_TASK_SQL)."""
    H = _H()
    sql, args, where = "SELECT * FROM tasks", cast("list[Any]", []), cast("list[Any]", [])
    columns = _task_columns(conn, leave_out)
    for fragment, values in match:
        where.append("(" + fragment + ")")
        args += list(values)
    wanted = [status] if status and isinstance(status, str) else list(status or ())
    if q and q.strip():
        query = q.strip()[:1000]
        if re.fullmatch(r"#\d+", query):
            where.append("number=?")
            args.append(int(query[1:]) if len(query) <= 10 else -1)
        else:
            # Titles are read from tasks_title_search alone, never from the wide rows; the status narrows that read.
            words = query.split()
            inner = ["title IS NOT NULL"]  # the index's own condition: SQLite uses it only for a read that has it
            if wanted:
                inner.append(f"status IN ({','.join('?' * len(wanted))})")
            inner += ["instr(lower(title),lower(?))>0"] * len(words)
            where.append(f"id IN (SELECT id FROM tasks WHERE {' AND '.join(inner)})")
            args += [*wanted, *words]
    if member:
        where.append(H.TRo.member_sql(role))
        args += [member] + ([role] if role else [])
    if visible and visible != "1":
        where.append("(" + visible + ")")
    if owner:
        where.append("owner_id=?")
        args.append(owner)
    if exclude_owner:
        where.append("owner_id IS NOT ?")  # NULL-safe: a task with no owner is not that owner's either
        args.append(exclude_owner)
    if requester:
        where.append("requester_id=?")
        args.append(requester)
    if lane:
        where.append("lane=?")
        args.append(lane)
    if number is not None:
        where.append("number=?")
        args.append(number)
    if updated_since:
        where.append("updated_at>?")
        args.append(updated_since)
    if ids is not None:
        where.append("id IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(list(ids)))
    if snoozed in ("hide", "only"):
        # A blocked task is listed as blocked, never as snoozed, even under a snooze a bot left open (task_depends).
        from . import task_depends

        aside = f"({H.SNOOZED % 'tasks'} AND NOT {task_depends.BLOCKED % 'tasks'})"
        where.append(("NOT " if snoozed == "hide" else "") + aside)
    if label:
        where.append(
            "EXISTS (SELECT 1 FROM task_tags JOIN tags ON tags.id=task_tags.tag_id "
            "WHERE task_tags.task_id=tasks.id AND tags.key=?)"
        )
        args.append(str(label).strip().lower())
    if status:
        # The finished list's hot path uses a matching partial index (tasks_finished_lane_time). The values are fixed
        # constants, while every other caller remains parameterized.
        if tuple(wanted) == ("done", "closed"):
            where.append("status IN ('done','closed')")
        else:
            where.append(f"status IN ({','.join('?' * len(wanted))})")
            args += wanted
            if order == "finished" and set(wanted) <= {"done", "closed"}:
                # The same rows, in the words of tasks_finished_time's WHERE: SQLite uses a partial index only for a
                # query that names its condition, and a bound status never does.
                where.append("status IN ('done','closed')")
            elif order in ("newest", "oldest") and wanted == ["open"]:
                # The same, for the open tasks' partial covering indexes (tasks_open_pipeline, tasks_open_owner_flow):
                # a made-order page then reads its ids without a table lookup per row.
                where.append("status='open'")
    ordering = H.TASK_ORDERS.get(order)
    if ordering is None:
        raise ValueError("task order is queue, finished, newest or oldest")
    if per_stage:
        # Before the keyset start: a count is of the whole selection, not of the pages after one row.
        clause = " WHERE " + " AND ".join(where) if where else ""
        return {
            r[0]: r[1] for r in conn.execute(f"SELECT stage_id, COUNT(*) FROM tasks{clause} GROUP BY stage_id", args)
        }
    if after is not None:
        # The same tuple the ORDER BY sorts on; a rank-less row's rank is never compared (its first part decides).
        where.append(H.KEYSET_SQL[order])
        if order == "finished":
            args += [*after, after[0]]
        else:
            # a made-order start leads with its order's name (task_sort_key), which the SQL does not compare
            args += list(after[1:]) if order in ("newest", "oldest") else list(after)
    if where:
        sql += " WHERE " + " AND ".join(where)
    if keys_only:
        cut = "" if limit is None else f" LIMIT {max(1, int(limit))}"
        return conn.execute(
            "SELECT id, title, number, status" + sql[len("SELECT *") :] + f" ORDER BY {ordering}{cut}", args
        ).fetchall()
    if per_stage_limit is not None:
        cap = max(1, int(per_stage_limit))
        ids = [
            row[0]
            for row in conn.execute(
                "SELECT id FROM ("
                f"SELECT id, stage_id, ROW_NUMBER() OVER (PARTITION BY stage_id ORDER BY {ordering}) AS rn"
                + sql[len("SELECT *") :]
                + ") WHERE rn <= ? ORDER BY stage_id, rn",
                (*args, cap),
            )
        ]
        stage_by_id: dict[Any, Any] = {}
        for part in H.chunks(ids):
            read = conn.execute(
                f"SELECT {columns} FROM {H.TASKS} tasks WHERE id IN ({','.join('?' * len(part))})", part
            )
            stage_by_id.update((row["id"], row) for row in H._kept_task_rows(conn, read.fetchall(), columns != "*"))
        rows = [stage_by_id[ident] for ident in ids if ident in stage_by_id]
        H.hydrate_task_tags(conn, rows)
        return rows
    page = (*args, -1 if limit is None else max(1, int(limit)), max(0, int(offset)))
    if order != "finished" and limit is not None:
        # The page's ids first, then its full rows. Sorting `SELECT *` copied every visible task's body into the
        # sorter (26 MB of bodies at TIDY's 10.8k tasks) on each list page; tasks_queue_cover answers the ids alone.
        ids = [
            row[0]
            for row in conn.execute(
                "SELECT id" + sql[len("SELECT *") :] + f" ORDER BY {ordering} LIMIT ? OFFSET ?", page
            )
        ]
        by_id: dict[Any, Any] = {}
        for part in H.chunks(ids):
            read = conn.execute(
                f"SELECT {columns} FROM {H.TASKS} tasks WHERE id IN ({','.join('?' * len(part))})", part
            )
            by_id.update((row["id"], row) for row in H._kept_task_rows(conn, read.fetchall(), columns != "*"))
        rows = [by_id[ident] for ident in ids if ident in by_id]
    else:
        read = conn.execute(
            f"SELECT {columns} FROM {H.TASKS} tasks"
            + sql[len("SELECT * FROM tasks") :]
            + f" ORDER BY {ordering} LIMIT ? OFFSET ?",
            page,
        )
        rows = H._kept_task_rows(conn, read.fetchall(), columns != "*")
    H.hydrate_task_tags(conn, rows)
    return rows


_TASK_COLUMNS_LOCK = threading.Lock()


def _task_columns_cache(conn: Any) -> dict[Any, tuple[str, ...]] | None:
    """Per-store `{pool_file: (col, ...)}` cache on the store's pooled connection class, separate from `tables_seen`.
    Returns None for non-pooled connections so callers fall back cleanly to `PRAGMA table_info(tasks)`."""
    if getattr(conn, "pool_file", None) is None or getattr(conn, "tables_seen", None) is None:
        return None
    cls = type(conn)
    cache: dict[Any, tuple[str, ...]] | None = getattr(cls, "task_columns_seen", None)
    if cache is None:
        with _TASK_COLUMNS_LOCK:
            cache = getattr(cls, "task_columns_seen", None)
            if cache is None:
                cache = {}
                cast(Any, cls).task_columns_seen = cache
    return cache


def _task_columns(conn: Any, leave_out: Any) -> str:
    """The select list of a task row without the columns `leave_out` names: `*` when it names none."""
    if not leave_out:
        return "*"
    cache = _task_columns_cache(conn)
    pool_file = conn.pool_file if cache is not None else None
    cols = cache.get(pool_file) if cache is not None else None
    if cols is None:
        cols = tuple(str(row[1]) for row in conn.execute("PRAGMA table_info(tasks)"))
        if cache is not None and cols:
            cache[pool_file] = cols
    left = set(leave_out)
    return ",".join(f'"{col}"' for col in cols if col not in left)


def _kept_task_rows(conn: Any, found: Any, partial: bool = False):
    """`found` (task rows) as dicts, kept for this snapshot's one-task reads of them: a list page's turn and late
    columns read each listed task again (waiting_on.prime, one statement for the page), which on TIDY re-read the 500
    rows just read, 0.7-1.3 s of a busy server's /api/v2/tasks (Nov 19). A `partial` row (read without some columns)
    answers only the slim read, never a `SELECT *` one, whose callers may read any column."""
    H = _H()
    from .read_cache import cache, prime, projected

    if cast(Any, cache)(conn) is not None:
        # A row with no id answers no one-task read (`id=?` never matches NULL).
        kept = {(row["id"],): row for row in found if row["id"] is not None}
        if partial:
            from .waiting_on import SLIM_TASK_COL_NAMES, SLIM_TASK_SQL

            cast(Any, prime)(
                conn,
                SLIM_TASK_SQL,
                {key: projected(row, SLIM_TASK_COL_NAMES) for key, row in kept.items()},
            )
        else:
            for statement in H._TASK_ROW_READS:
                cast(Any, prime)(conn, statement, kept)
    return [dict(row) for row in found]


def task_flow(
    conn: Any,
    since: Any,
    until: Any = None,
    tz_minutes: Any = 0,
    visible: Any = "1",
    owner: Any = None,
    requester: Any = None,
    owner_kind: Any = None,
    label: Any = None,
    recurring: Any = None,
):
    """How tasks moved through their statuses between `since` and `until`, read from the task history.

    Every status change is already an event, so nothing extra is stored. `days` counts the tasks
    that entered each status on each local day ("created" is a new task, "open" a reopened one). `stages` is how
    long tasks sat in a status they left in the window, and `people` is the same count by the
    task's current owner. `visible` is the caller's WHERE fragment over task columns
    (`Auth.task_sql`); the other filters also apply to the task as it is now.
    """
    H = _H()
    where, args = ["(" + (visible or "1") + ")", "lane='company'"], cast("list[Any]", [])
    if owner:
        where.append("owner_id=?")
        args.append(owner)
    if requester:
        where.append("requester_id=?")
        args.append(requester)
    if owner_kind in ("bot", "human"):
        where.append("owner_id LIKE ?")
        args.append(owner_kind + ":%")
    if label:
        where.append(
            "EXISTS (SELECT 1 FROM task_tags JOIN tags ON tags.id=task_tags.tag_id "
            "WHERE task_tags.task_id=tasks.id AND tags.key=?)"
        )
        args.append(str(label).strip().lower())
    if recurring is not None:
        if H._has_table(conn, "schedule_occurrences"):
            where.append(
                ("" if recurring else "NOT ") + "EXISTS (SELECT 1 FROM schedule_occurrences o WHERE o.task_id=tasks.id)"
            )
        elif recurring:
            where.append("0")
    picked = "picked AS (SELECT id, owner_id FROM tasks WHERE " + " AND ".join(where) + ")"
    fields = "e.subject_type='task' AND e.kind='status'"
    window = f"{fields} AND e.created_at>=?" + (" AND e.created_at<?" if until else "")
    window_args = [since] + ([until] if until else [])
    stage = "CASE WHEN e.old IS NULL THEN 'created' ELSE e.new END"
    days, people = cast("dict[Any, dict[Any, Any]]", {}), cast("dict[Any, dict[Any, Any]]", {})
    for day, owner_actor, name, n in conn.execute(
        f"WITH {picked} SELECT date(e.created_at, ?) AS day, t.owner_id, {stage} AS stage, count(*) FROM history_events e "
        f"JOIN picked t ON t.id=e.subject_id WHERE {window} GROUP BY day, t.owner_id, stage",
        (*args, f"{int(tz_minutes):+d} minutes", *window_args),
    ):
        days.setdefault(day, {})
        days[day][name] = days[day].get(name, 0) + n
        people.setdefault(owner_actor, {})
        people[owner_actor][name] = people[owner_actor].get(name, 0) + n
    # Time in a status: from entering it to the next change, for statuses left in the window.
    spans: dict[Any, Any] = {}
    for name, hours in conn.execute(
        f"WITH {picked}, s AS (SELECT e.kind, e.new, e.created_at, LEAD(e.created_at) OVER "
        "(PARTITION BY e.subject_id, e.kind ORDER BY e.created_at, e.id) AS left_at FROM history_events e "
        f"WHERE {fields} AND e.subject_id IN (SELECT e.subject_id FROM history_events e JOIN picked t "
        f"ON t.id=e.subject_id WHERE {window})) SELECT new, "
        "(julianday(left_at)-julianday(created_at))*24 FROM s WHERE new IS NOT NULL AND left_at>=?"
        + (" AND left_at<?" if until else ""),
        (*args, *window_args, *window_args),
    ):
        spans.setdefault(name, []).append(hours)

    def summary(values: Any):
        values = sorted(values)
        pick: Callable[[float], Any] = lambda q: round(values[min(len(values) - 1, int(q * len(values)))], 2)
        return {"n": len(values), "median_hours": pick(0.5), "p90_hours": pick(0.9)}

    totals: dict[Any, Any] = {}
    for counts in days.values():
        for name, n in counts.items():
            totals[name] = totals.get(name, 0) + n
    return {
        "days": [{"day": day, **days[day]} for day in sorted(days)],
        "totals": totals,
        "stages": {name: summary(values) for name, values in spans.items()},
        "people": sorted(
            ({"actor": actor, **counts} for actor, counts in people.items()),
            key=lambda row: (-sum(v for k, v in row.items() if k != "actor"), row["actor"]),
        ),
    }


def status(conn: Any, bot_slug: Any):
    """A bot's status row as stored. Its counts are recounted on every change that moves them
    (`_recount`); `status_live` counts them afresh for a display."""
    H = _H()
    return H._one(conn, "SELECT * FROM bot_status WHERE bot=?", (H.actor_id(bot_slug),))


def status_live(conn: Any, bot_slug: Any):
    """`status`, with `open_tasks` and `needs_human` counted now: for what a person is shown."""
    H = _H()
    row = H.status(conn, bot_slug)
    if row:
        row["open_tasks"], row["needs_human"] = H.status_counts(conn, H.bot_actor(row["bot"]))
    return row


def status_all(conn: Any):
    H = _H()
    return H._rows(conn.execute("SELECT * FROM bot_status ORDER BY bot"))


def status_history(conn: Any, bot_slug: Any, since: Any = None, limit: Any = 200):
    H = _H()
    sql = "SELECT * FROM bot_status_history WHERE bot=?"
    args = [H.actor_id(bot_slug)]
    if since:
        sql += " AND started_at >= ?"
        args.append(since)
    return H._rows(conn.execute(sql + " ORDER BY started_at DESC LIMIT ?", (*args, limit)))


def turns(conn: Any, bot_slug: Any = None, since: Any = None, limit: Any = 200):
    """Runs' records (TURN_SELECT), newest first."""
    H = _H()
    sql, args, where = (
        f"SELECT {H.TURN_SELECT} FROM attempts",
        cast("list[Any]", []),
        ["(job_id IS NULL OR trigger IS NOT NULL)"],
    )
    if bot_slug:
        where.append("bot_id=?")
        args.append(H.actor_id(bot_slug))
    if since:
        where.append("created_at >= ?")
        args.append(since)
    sql += " WHERE " + " AND ".join(where)
    return H._rows(conn.execute(sql + " ORDER BY created_at DESC LIMIT ?", (*args, limit)))


def refusals_for(conn: Any, actor: Any = None, day: Any = None):
    H = _H()
    sql, args, where = "SELECT * FROM refusals", cast("list[Any]", []), cast("list[Any]", [])
    if actor:
        where.append("actor=?")
        args.append(actor)
    if day:
        where.append("substr(created_at,1,10)=?")
        args.append(day)
    if where:
        sql += " WHERE " + " AND ".join(where)
    out = H._rows(conn.execute(sql + " ORDER BY created_at", args))
    for row in out:
        row["detail"] = (H._json(row.get("detail"), {}) or cast("dict[Any, Any]", {})).get("detail", "")
    return out


def events(conn: Any, since: Any = None, actor: Any = None, limit: Any = 200):
    H = _H()
    sql, args, where = "SELECT * FROM events", cast("list[Any]", []), cast("list[Any]", [])
    if since:
        where.append("created_at >= ?")
        args.append(since)
    if actor:
        where.append("actor=?")
        args.append(actor)
    if where:
        sql += " WHERE " + " AND ".join(where)
    out = H._rows(conn.execute(sql + " ORDER BY created_at DESC LIMIT ?", (*args, limit)))
    for row in out:
        row["detail"] = H._json(row.get("detail"), None)
    return out


TASK_ORIGIN_SQL = (
    "SELECT detail FROM events WHERE actor=? AND action='task.origin' AND target=? ORDER BY created_at DESC LIMIT 1"
)


def prime_task_origins(conn: Any, ids: Any):
    """Read the origin events of these tasks in one query per 500, for the task_origin() calls that follow."""
    H = _H()
    from .read_cache import cache, prime

    if cast(Any, cache)(conn) is None:
        return
    for part in H.chunks(sorted({tid for tid in ids if tid})):
        found: dict[Any, Any] = {}
        for row in conn.execute(
            "SELECT target,detail FROM events WHERE actor=? AND action='task.origin' "
            "AND target IN (%s) ORDER BY created_at DESC" % ",".join("?" * len(part)),
            (H.TICO_ACTOR, *part),
        ):
            found.setdefault(row["target"], {"detail": row["detail"]})
        cast(Any, prime)(conn, H.TASK_ORIGIN_SQL, {(H.TICO_ACTOR, tid): found.get(tid) for tid in part})


def task_origin(conn: Any, row: Any):
    """Trusted origin for a Tico review, including pre-metadata records; never parse titles."""
    H = _H()
    explicit = H._one(conn, H.TASK_ORIGIN_SQL, (H.TICO_ACTOR, row["id"]))
    if explicit:
        origin = (H._json(explicit["detail"], {}) or cast("dict[Any, Any]", {})).get("bot")
        return origin if H.is_bot(origin) else None
    if row.get("requester_id") != H.TICO_ACTOR or row.get("owner_id") != H.human_actor(H.default_human(conn)):
        return None
    # Legacy _escalate wrote no foreign key. Require its exact canonical body and a
    # unique sensitive refusal immediately preceding creation. The actor comes from
    # the trusted refusal record, not a bot name supplied in the title/body.
    origins, candidates = cast("set[Any]", set()), cast("set[Any]", set())
    said = row.get("body") or H.task_request_text(conn, row["id"])  # moved to its first message
    for refusal in H._rows(
        conn.execute(
            "SELECT actor,detail FROM refusals WHERE severity IN ('sensitive','escape') "
            "AND created_at>=? AND created_at<=?",
            (H.shift(row["created_at"], seconds=-5), row["created_at"]),
        )
    ):
        actor = refusal["actor"]
        if not H.is_bot(actor):
            continue
        candidates.add(actor)
        detail = (H._json(refusal["detail"], {}) or cast("dict[Any, Any]", {})).get("detail", "")
        body = (
            f"{H.actor_name(conn, actor)} tried a write that touches something you care about and it was "
            f"turned down: {H._clip(detail)}. Tell me whether that is a mistake to fix or a "
            f"limit to keep."
        )
        if said == body:
            origins.add(actor)
    return next(iter(origins)) if len(origins) == 1 and len(candidates) == 1 else None
