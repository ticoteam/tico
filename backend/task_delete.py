"""Deleting tasks made by mistake, such as a bulk import run twice, into a trash they can be restored from.

The API deletes one task at a time for a person (`POST /api/v2/tasks/{id}/delete`); the offline
command deletes a list. Either moves the tasks, their own rows (events, links, labels, delegations,
reminders, a service key's mapping) and the conversations that belong to them (`conversations.task_id`)
with every message into `task_trash`, in one transaction. A chat room a task only points at (a bot's
room, a person's room with it) is never moved: the task just stops pointing at it. Every read of
`tasks` then simply no longer sees the task, and a restore puts the same rows back. A task that
carries work is refused whole by the offline command, so nothing anyone or any bot did is touched: a turn, a
job, an approval, a bot's own file, a routine occurrence, a meeting delivery, a subtask or a blocked task
outside the list. A person's delete through the API takes it anyway (keep_work): the work stays where it is. Files attached to the task or its comments are part of it, not work: their
attachment rows go into the trash, a task file stays where it is (no one may open it while its task
is gone, since its visibility is the task's) and its append-only activity stays as history. Its relations to other tasks (task_relations, from either end) go into the trash with it, and a
restore puts back each one whose other task still exists. The audit log keeps one `task.deleted` (and `task.restored`, `task.purged`) event per task.
Purging is offline and separate; a purged task keeps only its trash row's number, so no new task takes it.
A file attached when the task was made (`task_assets`) leaves with the task like its other rows, but
`task_trash_assets` remembers it, through a purge too, so its uploader cannot open it once nothing
links it (task_privacy.blob_readable). A purge cannot remove a task's files, so it reports them.
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from . import bot_access as A
from .store import H
from . import task_relations as TR
from . import task_depends
from . import issue_sync
from .migrations import renames


# The trash keeps `owner` and `requester` until the second release; an audience clause names the tasks table's columns.
# Its other columns come from the saved row, never the live table.
READABLE = (
    "(SELECT *, task_id AS id, owner AS owner_id, requester AS requester_id, "
    "json_extract(rows,'$.rows.tasks[0].assignee_id') AS assignee_id, "
    "json_extract(rows,'$.rows.tasks[0].live_meeting_id') AS live_meeting_id FROM task_trash) tasks"
)
# Rows that only describe the task: kept with it in the trash.
TASK_ROWS = (
    "history_events",
    "task_wait_spans",  # closed first (task_engine.on_delete): a restore opens a new one
    "task_links",
    "task_tags",
    "task_delegations",
    "task_notify_done",
    "task_reminders",
    "service_key_tasks",
    "automation_task_keys",  # a restored task keeps its reuse keys and the events it already took
    "task_roles",
    "task_assets",
    "task_documents",
    "task_requesters",
    "task_check_models",
    "task_run_models",
    "hq_help_tasks",
    "meeting_task_links",
    "call_follow_ups",
    "maintenance_listings",
    "maintenance_handoffs",
    "holds",
    "matters",  # a risk's facts on the task (backend/risk.py)
    "matter_dates",  # its key dates (backend/risk.py)
)
# Where a task stands in its pipeline is not kept: its visits, answers, asks and snooze go with it
# (task_engine.on_delete), and a restore starts it on a new visit (task_engine.restore). The tasks it filed, and the
# task that filed it, keep their link to it: a deleted task counts as closed for the work that waited on it.
# A table whose rows name the task other than by `task_id`: its column and the rows of it that are a task's. A task's
# history is the shared history table's task rows (backend/migrations/baseline.sql).
TASK_KEYS = {
    "history_events": ("subject_id", "subject_type='task'"),
    "holds": ("holdable_id", "holdable_type='task'"),  # what holds a bot on the task (backend/holds.py)
}
# Columns naming a Directory record that may be gone by the time the task comes back (erased or purged since): a restore
# clears each one whose record is gone and keeps the rest of the row.
DIRECTORY_REFS = {
    "matters": ("party_entity_id", "place_id", "product_id"),
    "tasks": ("entity_id",),
    "conversations": ("entity_id",),
}
# Rows that are work done on the task: any one of them refuses the run.
TASK_WORK = (
    "attempts",
    "bot_tool_requests",
    "meeting_deliveries",
    "schedule_occurrences",
    "watcher_items",
)
# A file a person attached to the task itself (scope `task:<id>`) is not work; any other file touched on the task is.
# A verdict on a file under review (`reviewed`, backend/file_reviews.py) is not work either: the file is the work, and
# a deleted task's verdicts stop counting.
FILE_WORK = (
    ("bot_files", "SELECT count(*) FROM bot_files WHERE task_id IN ({}) AND scope <> 'task:' || task_id"),
    (
        "bot_file_activity",
        "SELECT count(*) FROM bot_file_activity a WHERE a.task_id IN ({}) "
        "AND a.action <> 'reviewed' AND NOT EXISTS "
        "(SELECT 1 FROM bot_files f WHERE f.id=a.file_id AND f.scope='task:' || a.task_id)",
    ),
    # A task file a bot made (from a run, or as itself) is work even though it sits on the task.
    (
        "bot_file_versions",
        "SELECT count(*) FROM bot_files f WHERE f.task_id IN ({}) AND f.scope='task:' || f.task_id "
        "AND EXISTS (SELECT 1 FROM bot_file_versions v WHERE v.file_id=f.id "
        "AND (v.attempt_id IS NOT NULL OR v.actor LIKE 'bot:%'))",
    ),
)
MESSAGE_WORK = (
    "attempts",
    "jobs",
    "attempt_inputs",
    "credential_requests",
    "bot_transition_checkpoints",
    "batches",
)
CONVERSATION_WORK = (
    "attempt_conversations",
    "session_epochs",
    "assistant_actions",
    "chat_goals",
    "credential_requests",
    "bot_transition_checkpoints",
)
# Delivery bookkeeping for the messages: kept with them.
MESSAGE_ROWS = (
    ("message_assets", "message_id"),
    ("slack_digests", "message_id"),
    ("update_queue", "message_id"),
    ("task_file_reviews", "comment_id"),
    ("task_file_reviews", "ask_message_id"),
)
CONVERSATION_ROWS = (("slack_digests", "conversation_id"), ("slack_threads", "conversation_id"))
# Rows that point at the task but belong to something else, by their key: restored only if still unset.
POINTERS = (("meeting_items", "id", "proposed_task_id"),)
LINKS = ("conversation_id",)
CORE = ("tasks", "conversations", "messages")
# A key a trashed row holds that is not a column: the rowid the snapshot read it with.
NOT_COLUMNS = {"_rowid"}
# What a restore does not put back as it was: the engine places the task (task_engine.restore).
PLACED = ("status", "pipeline_id", "stage_id", "owner_id", "assignee_id", "done_at", "closed_at", "closed_by_id")


def _columns(c, table):
    return [r[1] for r in c.execute(f"PRAGMA table_info('{table}')")]


def _has(c, table, column):
    """An older database may lack a table or a column; there is nothing in it to move."""
    have = _columns(c, table)
    return all(name in have for name in column.split("|"))


def _marks(values):
    return ",".join("?" * len(values))


def _parts(values):
    for i in range(0, len(values), 500):
        yield values[i : i + 500]


def _task_key(table):
    """(column, extra condition) that picks one of TASK_ROWS' tables' rows by task id."""
    return TASK_KEYS.get(table, ("task_id", None))


def _where(column, where, p):
    names = column.split("|")
    found = " OR ".join(f"{name} IN ({_marks(p)})" for name in names)
    return (f"{where} AND " if where else "") + (f"({found})" if len(names) > 1 else found)


def _args(column, p):
    """The parameters `_where` marks: `p` once for each column it names."""
    return list(p) * len(column.split("|"))


def _count(c, table, column, values, where=None):
    if not values or not _has(c, table, column):
        return 0
    return sum(
        c.execute(f"SELECT count(*) FROM {table} WHERE {_where(column, where, p)}", _args(column, p)).fetchone()[0]
        for p in _parts(values)
    )


def _rows(c, table, column, values, where=None):
    """Each row of `table` whose `column` is in `values`, with its rowid, as dicts."""
    if not values or not _has(c, table, column):
        return []
    out = []
    for p in _parts(values):
        out += [
            dict(r)
            for r in c.execute(
                f"SELECT rowid AS _rowid, * FROM {table} WHERE {_where(column, where, p)}", _args(column, p)
            )
        ]
    return out


def _delete(c, table, column, values, where=None):
    if not values or not _has(c, table, column):
        return 0
    return sum(
        c.execute(f"DELETE FROM {table} WHERE {_where(column, where, p)}", _args(column, p)).rowcount
        for p in _parts(values)
    )


def _column(c, sql, values):
    out = []
    for p in _parts(values):
        out += [r[0] for r in c.execute(sql.format(_marks(p)), p)]
    return out


def _owned_conversations(c, ids):
    """The conversations that belong to these tasks; a room a task merely points at is not one."""
    return list(dict.fromkeys(_column(c, "SELECT id FROM conversations WHERE task_id IN ({})", ids)))


def _rowid_alias(c, table):
    """The INTEGER PRIMARY KEY column that is the rowid, if any: a restore lets SQLite pick it anew."""
    pks = [r for r in c.execute(f"PRAGMA table_info('{table}')") if r[5]]
    return pks[0][1] if len(pks) == 1 and str(pks[0][2]).upper() == "INTEGER" else None


def _snapshot(c, tid, relations=None):
    """Every row deleting task `tid` removes, by table, in the order a restore puts them back."""
    task = dict(c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())
    # The retired Human (20261123231209_retire_task_human) is already the assignee or the `human` role: only a snapshot
    # taken before that carries it, and its restore moves it as the migration did (`_retired_human`).
    task.pop("human_id", None)
    conversations = _owned_conversations(c, [tid])
    messages = _column(c, "SELECT id FROM messages WHERE conversation_id IN ({})", conversations)
    rows = {
        "tasks": [task],
        "conversations": _rows(c, "conversations", "id", conversations),
        "messages": _rows(c, "messages", "id", messages),
    }
    seen = set()

    def add(table, found):
        for row in found:
            if (table, row["_rowid"]) not in seen:
                seen.add((table, row["_rowid"]))
                rows.setdefault(table, []).append(row)

    for table in TASK_ROWS:
        column, where = _task_key(table)
        add(table, _rows(c, table, column, [tid], where))
    # Taken for the whole list before any is deleted, so each entry keeps every relation it had.
    rows["task_relations"] = TR.snapshot_rows(c, tid) if relations is None else relations
    for table, column in MESSAGE_ROWS:
        add(table, _rows(c, table, column, messages))
    for table, column in CONVERSATION_ROWS:
        add(table, _rows(c, table, column, conversations))
    pointers = {f"{t}.{key}.{col}": [r[key] for r in _rows(c, t, col, [tid])] for t, key, col in POINTERS}
    return rows, conversations, messages, pointers


def _refusals(c, ids, conversations, messages):
    """The work `ids` carry, by where it sits: empty when deleting them takes nothing anyone did."""
    chosen = set(ids)
    refusals = {}
    for table in TASK_WORK:
        if n := _count(c, table, "task_id", ids):
            refusals[f"{table}.task_id"] = n
    for table, sql in FILE_WORK:
        if _has(c, "bot_files", "task_id") and (n := sum(_column(c, sql, ids))):
            refusals[f"{table}.task_id"] = n
    for table in MESSAGE_WORK:
        if n := _count(c, table, "message_id", messages):
            refusals[f"{table}.message_id"] = n
    for table in CONVERSATION_WORK:
        if n := _count(c, table, "conversation_id", conversations):
            refusals[f"{table}.conversation_id"] = n
    outside = [
        r
        for r in _column(c, "SELECT from_task FROM task_relations WHERE kind='parent' AND to_task IN ({})", ids)
        if r not in chosen
    ]
    if outside:
        refusals["subtasks outside the list"] = len(outside)
    pointing = (
        [
            r
            for r in _column(c, "SELECT task_id FROM task_delegations WHERE message_id IN ({})", messages)
            if r not in chosen
        ]
        if _has(c, "task_delegations", "message_id")
        else []
    )
    if pointing:
        refusals["delegations of another task"] = len(pointing)
    # A bot not yet woken about the task (its notice waits in a shared room) would wake to a missing task.
    # CROSS JOIN keeps jobs the outer loop: each job reads its message by primary key, where the plain JOIN
    # scanned every message to read its refs.
    waking = _column(
        c,
        "SELECT j.id FROM jobs j CROSS JOIN message_refs m ON m.id=j.message_id "
        "WHERE j.state NOT IN ('completed','canceled','failed') "
        "AND m.ref_task_id IN ({})",
        ids,
    )
    if waking:
        refusals["bot work queued about the task"] = len(waking)
    return refusals


def _task_work(c, tid):
    conversations = _owned_conversations(c, [tid])
    messages = _column(c, "SELECT id FROM messages WHERE conversation_id IN ({})", conversations)
    return _refusals(c, [tid], conversations, messages)


def delete_tasks(c, ids, apply=False, actor=None, keep_work=False):
    """What deleting `ids` moves to the trash, and with apply=True moves it. Refuses the whole list if
    any task is unknown or carries work; the report says which and why. With keep_work=True a task that
    carries work is deleted anyway: its conversation and messages stay where they are, since turns, jobs
    and runs point at them, and no one can read them while the task is gone (task_privacy.readable needs
    the task). Its queued bot jobs are canceled. A restore links the conversation back."""
    ids = list(dict.fromkeys(i.strip() for i in ids if i and i.strip()))
    found = set(_column(c, "SELECT id FROM tasks WHERE id IN ({})", ids))
    missing = [i for i in ids if i not in found]
    conversations = _owned_conversations(c, ids)
    messages = _column(c, "SELECT id FROM messages WHERE conversation_id IN ({})", conversations)
    refusals = _refusals(c, ids, conversations, messages)
    report = {
        "tasks": len(found),
        "missing": missing,
        "refused": refusals,
        "conversations": len(conversations),
        "messages": len(messages),
        "rows": {t: _count(c, t, _task_key(t)[0], ids, _task_key(t)[1]) for t in TASK_ROWS},
        "applied": False,
    }
    if missing or (refusals and not keep_work) or not apply:
        return report
    kept = {tid for tid in ids if _task_work(c, tid)} if refusals else set()
    if kept:
        # A bot not yet woken about the task would wake to a missing task.
        # Queued jobs only (jobs_queued), each checked against its own message by primary key.
        c.execute(
            "UPDATE jobs SET state='canceled' WHERE state='queued' AND EXISTS "
            "(SELECT 1 FROM message_refs m WHERE m.id=jobs.message_id AND (m.ref_task_id IN ({}) "
            "OR m.conversation_id IN (SELECT id FROM conversations WHERE task_id IN ({}))))".format(
                _marks(list(kept)), _marks(list(kept))
            ),
            [*kept, *kept],
        )
    actor = actor or H.TICO_ACTOR
    now = H.now()
    from . import merge_order, outbound_slack, task_engine

    # A task that went after one deleted unmerged is its owner's to queue, never Tico's (released once the rows go).
    after_deleted = merge_order.deleting(c, ids, actor)
    task_engine.on_delete(c, ids, actor)  # a deleted task's snooze ends: nothing waits for its date
    relations = {tid: TR.snapshot_rows(c, tid) for tid in ids}
    for tid in ids:
        rows, convs, msgs, pointers = _snapshot(c, tid, relations[tid])
        post_ids = set(_column(c, "SELECT id FROM outbound_actions WHERE channel='slack' AND id IN ({})", msgs))
        post_ids.update(_column(c, "SELECT message_id FROM slack_posts WHERE message_id IN ({})", msgs))
        post_ids.update(
            r[0] for r in c.execute("SELECT id FROM outbound_actions WHERE channel='slack' AND task_id=?", (tid,))
        )
        for mid in post_ids:
            outbound_slack.withdraw(c, mid)
        if tid in kept:
            for table in ("conversations", "messages", *{t for t, _ in MESSAGE_ROWS + CONVERSATION_ROWS}):
                rows.pop(table, None)
            convs, msgs = [], []
        task = rows["tasks"][0]
        c.execute(
            "INSERT INTO task_trash(task_id,number,title,requester,owner,status,private,deleted_at,"
            "deleted_by,rows,readers) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                tid,
                task.get("number"),
                task["title"],
                task["requester_id"],
                task["owner_id"],
                task["status"],
                task.get("private", 1) if task.get("private") is not None else 1,
                now,
                actor,
                json.dumps({"rows": rows, "pointers": pointers}, default=str),
                task.get("readers"),
            ),
        )
        for table, column in MESSAGE_ROWS:
            _delete(c, table, column, msgs)
        for table, column in CONVERSATION_ROWS:
            _delete(c, table, column, convs)
        if _has(c, "task_assets", "task_id"):
            c.execute(
                "INSERT OR IGNORE INTO task_trash_assets(task_id, blob_id) "
                "SELECT task_id, blob_id FROM task_assets WHERE task_id=?",
                (tid,),
            )
        issue_sync.detach_task(c, tid, "task_deleted", actor)  # a restore never brings the sync back
        for table in TASK_ROWS:
            column, where = _task_key(table)
            _delete(c, table, column, [tid], where)
        # A task that depended on this one is no longer blocked by it: its owner hears, once (task_depends.deleted).
        task_depends.deleted(c, tid, task.get("number"), actor)
        c.execute("DELETE FROM task_relations WHERE from_task=? OR to_task=?", (tid, tid))
        # Status lines and filed insights keep their own history; they only stop pointing at the task.
        if _has(c, "bot_status", "task_id"):
            c.execute("UPDATE bot_status SET task_id=NULL WHERE task_id=?", (tid,))
        if tid in kept and _has(c, "schedule_occurrences", "task_id"):
            # The routine's occurrence keeps its outcome, so it does not file the task again.
            c.execute("UPDATE schedule_occurrences SET task_id=NULL WHERE task_id=?", (tid,))
        for table, _, column in POINTERS:
            if _has(c, table, column):
                c.execute(f"UPDATE {table} SET {column}=NULL WHERE {column}=?", (tid,))
        _delete(c, "messages", "id", msgs)
        c.execute("UPDATE tasks SET conversation_id=NULL WHERE id=?", (tid,))
        _delete(c, "conversations", "id", convs)
    _delete(c, "tasks", "id", ids)
    for later in after_deleted:
        merge_order.release_one(c, later, actor)
    parties = []
    for tid in ids:
        t = c.execute("SELECT title,requester,owner,status FROM task_trash WHERE task_id=?", (tid,)).fetchone()
        parties += [t[1], t[2]]
        H.event(
            c,
            actor,
            "task.deleted",
            tid,
            {
                "title": t[0],
                "requester": t[1],
                "owner": t[2],
                "status": t[3],
                "restorable": True,
                **({"kept_work": True} if tid in kept else {}),
            },
        )
    H.recount(c, parties)  # what a bot waited on a person for leaves with the task
    # A task that waited on one of these (it filed it) is not told here: a deleted task counts as closed for it, and
    # the never-stuck check sees that on its next pass.
    report["applied"] = True
    return report


def audience_sql(c, auth, who):
    """The deleted tasks `who` may read, over READABLE: `auth.task_sql`, but a private task made from a meeting shows
    only to its two parties and whoever deleted it. Its meeting link left the live table with it, so the rule that
    keeps a private meeting's tasks from the Owner and managers (visibility.readable.task_chain_sql) cannot see it."""
    me = A.q(who.actor)
    return (
        f"({auth.task_sql(c, who)}) AND (coalesce(private,1)=0 OR {me} IN (owner_id, requester_id, deleted_by) "
        "OR NOT EXISTS (SELECT 1 FROM json_each(rows,'$.rows.meeting_task_links') link "
        "WHERE json_extract(link.value,'$.kind')='sent'))"
    )


def trash(c, actor=None, audience=None):
    """Deleted tasks, newest first. `audience` is the reader's visibility SQL (audience_sql),
    so a private task's title never shows to someone who could not open it; with `actor`, only the
    ones that person deleted or asked for."""
    sql = (
        "SELECT task_id AS id, number, title, requester, owner, status, deleted_at, deleted_by "
        f"FROM {READABLE} WHERE purged_at IS NULL"
    )
    args = []
    if audience:
        sql += f" AND ({audience})"
    if actor:
        sql += " AND (deleted_by=? OR requester=?)"
        args += [actor, actor]
    return [dict(r) for r in c.execute(sql + " ORDER BY deleted_at DESC, task_id", args)]


def trashed(c, ref, audience=None):
    """The restorable trash row for a task id or number (`42` or `#42`) the reader may see, or None."""
    where = "purged_at IS NULL" + (f" AND ({audience})" if audience else "")
    row = c.execute(f"SELECT * FROM {READABLE} WHERE task_id=? AND {where}", (ref,)).fetchone()
    if not row and str(ref).lstrip("#").isdigit():
        row = c.execute(f"SELECT * FROM {READABLE} WHERE number=? AND {where}", (int(str(ref).lstrip("#")),)).fetchone()
    return dict(row) if row else None


def _insert(c, table, row, skip=()):
    present = set(_columns(c, table))
    alias = _rowid_alias(c, table)
    data = {k: v for k, v in row.items() if k in present and k != alias and k not in skip}
    c.execute(f"INSERT INTO {table} ({','.join(data)}) VALUES ({_marks(list(data))})", list(data.values()))


def _without_gone_records(c, table, row):
    """`row` with each DIRECTORY_REFS column whose Directory record no longer exists cleared."""
    gone = [
        col
        for col in DIRECTORY_REFS.get(table, ())
        if row.get(col) and not c.execute("SELECT 1 FROM entities WHERE id=?", (row[col],)).fetchone()
    ]
    # tasks.entity_id is NOT NULL: no entity is ''.
    row = {**row, **dict.fromkeys(gone, "" if table == "tasks" else None)} if gone else row
    if table in ("tasks", "conversations") and row.get("entity_id"):
        from .entities import store as ES

        row = {**row, "entity_id": ES.kept(c, row["entity_id"])}  # merged since: the entity it went into
    return row


def _primary_free(c, table, row):
    """A deleted task's primary link to an outside item comes back as a plain typed link when another task was filed for
    that item meanwhile (POST /api/v2/tasks `primary_link`): one task holds an item's primary link, and the link is kept."""
    if table != "task_links" or not row.get("is_primary") or not row.get("source"):
        return row
    taken = c.execute(
        "SELECT 1 FROM task_links WHERE is_primary=1 AND source=? AND item_type=? AND item_key=? AND connection_id=?",
        (row["source"], row.get("item_type"), row.get("item_key"), row.get("connection_id") or ""),
    ).fetchone()
    return {**row, "is_primary": 0} if taken else row


def _try_insert(c, table, row, skipped):
    """Bookkeeping that something newer has taken (a service key's mapping, a Slack thread, a deleted label) is left
    out rather than failing the restore, and so is a row of a table a migration has dropped; the report counts both."""
    if not _columns(c, table):
        skipped[table] = skipped.get(table, 0) + 1
        return
    c.execute("SAVEPOINT trash_row")
    try:
        _insert(c, table, row)
        c.execute("RELEASE trash_row")
    except sqlite3.IntegrityError:
        c.execute("ROLLBACK TO trash_row")
        c.execute("RELEASE trash_row")
        skipped[table] = skipped.get(table, 0) + 1


def _current(snap):
    """A trash row's snapshot under this code's table and column names. It was saved with the names its rows had when
    the task was deleted, and a release since may have renamed them (backend/migrations/renames_data.py, every wave)."""
    pointers = {}
    for spec, keys in (snap.get("pointers") or {}).items():
        table, key, column = spec.split(".")
        table = renames.current_table(table)
        pointers[f"{table}.{renames.current_column(table, key)}.{renames.current_column(table, column)}"] = keys
    return {
        **snap,
        "rows": renames.current_rows(snap.get("rows") or {}),
        "pointers": pointers,
    }


def _unplaced(c, snap):
    """{table: [keys]} a snapshot holds, after the renames, that this database has no column for. Restoring it would
    drop them, and the snapshot goes once the task is back, so a restore with any is refused and the trash row kept.
    The relations are left out: they go back through task_relations.restore_row, which reads each by name, and so are
    the rows of a table a migration has dropped, which the restore's report counts."""
    out = {}
    for table, found in snap["rows"].items():
        if table == "task_relations" or not found:
            continue
        present = set(_columns(c, table))
        if not present:
            continue
        keys = {k for row in found for k in row} - present - NOT_COLUMNS
        if keys:
            out[table] = sorted(keys)
    return out


def restore_tasks(c, ids, actor=None):
    """Put trashed tasks back with every row they took. A task, conversation or message that cannot go
    back (its id in use again) refuses the whole restore with `conflict`; links to a task or room that
    is gone come back unset, and the report says which. A snapshot saved before a column was renamed is read under
    the new names; one holding a value this database has no column for refuses the whole restore with `unplaced`
    and stays in the trash, since restoring would lose that value for good.

    The row goes back open and in no stage, then its thread, messages and links, and last the engine places it
    (task_engine.restore): an open task on a new visit in the stage it was in while that stage may take it, else the
    first one; a done or closed one as it ended. A private task no stage may take is not restored (`not_shared`, with
    its cause and fix) and stays in the trash. What it was asked, and the wakes written for it, are not replayed."""
    actor = actor or H.TICO_ACTOR
    entries = []
    for tid in dict.fromkeys(ids):
        row = c.execute("SELECT * FROM task_trash WHERE task_id=? AND purged_at IS NULL", (tid,)).fetchone()
        if not row:
            return {"restored": [], "missing": [tid]}
        entries.append(dict(row))
    restoring = {e["task_id"] for e in entries}
    unlinked, skipped = {}, {}
    snapshots = [(e, _current(json.loads(e["rows"]))) for e in entries]
    unplaced = {e["task_id"]: found for e, snap in snapshots if (found := _unplaced(c, snap))}
    if unplaced:
        return {"restored": [], "unplaced": unplaced}
    c.execute("SAVEPOINT trash_restore_all")
    c.execute("SAVEPOINT trash_restore")
    try:
        for e, snap in snapshots:
            task = snap["rows"]["tasks"][0]
            number = task.get("number")
            if number is not None and c.execute("SELECT 1 FROM tasks WHERE number=?", (number,)).fetchone():
                task["number"] = None
                unlinked.setdefault(e["task_id"], []).append("number")
            task = _without_gone_records(c, "tasks", task)  # an entity erased meanwhile is named no more
            # Open and in no stage, as any new row: the engine places it once its thread and links are back.
            _insert(c, "tasks", {**task, "status": "open"}, skip=(*LINKS, *PLACED[1:]))
        messages = []
        for _e, snap in snapshots:
            for conv in snap["rows"].get("conversations", []):
                _insert(c, "conversations", _without_gone_records(c, "conversations", conv))
            for msg in snap["rows"].get("messages", []):
                _insert(c, "messages", msg)
                messages.append(msg["id"])
    except sqlite3.IntegrityError as error:
        c.execute("ROLLBACK TO trash_restore_all")
        c.execute("RELEASE trash_restore_all")
        return {"restored": [], "conflict": str(error)}
    c.execute("RELEASE trash_restore")
    # The messages were read long ago: putting them back must not wake a bot on them again. The insert above does not
    # call backend/enqueue.py, so it makes no job for them; the snapshot's own jobs come back below, as they were.
    _delete(c, "jobs", "message_id", messages)
    for _e, snap in snapshots:
        for table, found in snap["rows"].items():
            if table not in CORE and table != "task_relations":
                for row in found:
                    _try_insert(c, table, _primary_free(c, table, _without_gone_records(c, table, row)), skipped)
    for e, snap in snapshots:
        tid = e["task_id"]
        for row in snap["rows"].get("task_relations", []):
            if row["kind"] == "depends_on" and not task_depends.restores(c, row, tid):
                continue  # its dependents were released when it was deleted (task_depends.restores)
            if TR.restore_row(c, row) is False:
                unlinked.setdefault(tid, []).append(row["kind"])
    for e, snap in snapshots:
        task = snap["rows"]["tasks"][0]
        links = {}
        for column in LINKS:
            value = task.get(column)
            table = "conversations" if column == "conversation_id" else "tasks"
            if value and (value in restoring or c.execute(f"SELECT 1 FROM {table} WHERE id=?", (value,)).fetchone()):
                links[column] = value
            elif value:
                unlinked.setdefault(e["task_id"], []).append(column)
        if links:
            c.execute(
                f"UPDATE tasks SET {', '.join(k + '=?' for k in links)} WHERE id=?", (*links.values(), e["task_id"])
            )
        for spec, keys in snap.get("pointers", {}).items():
            table, key, column = spec.split(".")
            if not _has(c, table, column):  # a table gone since the task was trashed
                continue
            for value in keys:
                c.execute(f"UPDATE {table} SET {column}=? WHERE {key}=? AND {column} IS NULL", (e["task_id"], value))
        c.execute("DELETE FROM task_trash WHERE task_id=?", (e["task_id"],))
        c.execute("DELETE FROM task_trash_assets WHERE task_id=?", (e["task_id"],))
        H.event(
            c,
            actor,
            "task.restored",
            e["task_id"],
            {"title": e["title"], "deleted_by": e["deleted_by"], "unlinked": unlinked.get(e["task_id"], [])},
        )
    from . import task_engine

    for e, snap in snapshots:
        was = snap["rows"]["tasks"][0]
        try:
            task_engine.restore(c, e["task_id"], actor, _retired_human(c, e["task_id"], was))
            back = c.execute("SELECT pipeline_id FROM tasks WHERE id=? AND number IS NULL", (e["task_id"],)).fetchone()
            if back and back[0]:
                H.number_task(c, actor, e["task_id"], back[0], "Numbered when it was restored")
        except H.Refused as refused:
            # No stage may take it (a private task none of its owners could read): nothing comes back.
            c.execute("ROLLBACK TO trash_restore_all")
            c.execute("RELEASE trash_restore_all")
            extra = refused.extra or {}
            return {
                "restored": [],
                "not_shared": {e["task_id"]: {"cause": extra.get("cause"), "fix": extra.get("fix")}},
            }
    c.execute("RELEASE trash_restore_all")
    _mirror_parents(c, [e["task_id"] for e in entries])
    H.recount(c, [t for e in entries for t in (e["owner"], e["requester"])])
    # A task restorer may not read its meetings or calls, so skipped links must not reveal their count.
    skipped.pop("meeting_task_links", None)
    skipped.pop("call_follow_ups", None)
    return {"restored": [e["task_id"] for e in entries], "unlinked": unlinked, "skipped": skipped}


def _retired_human(c, tid, was):
    """Where the engine places a restored task (`PLACED`), with the Human of a snapshot taken before the Human was
    retired moved as 20261123231209_retire_task_human moved every live one: the assignee of a company task with none
    (its history saying who named them, Tico when nobody did), else nothing when that person already is its assignee,
    else the task's `human` role."""
    placed = {k: was.get(k) for k in PLACED}
    human = was.get("human_id")
    if not human:
        return placed
    # Judged on where it lands, never only on the snapshot: a person assignee reads a private task, so one that comes
    # back private keeps its Human as a label and lets nobody in.
    public = was.get("private") is not None and not was.get("private") and not _lands_private(c, was)
    if public and not placed.get("assignee_id"):
        named = c.execute(
            "SELECT actor_id FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='human_id' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (tid,),
        ).fetchone()
        H._task_event(c, tid, (named[0] if named and named[0] else H.TICO_ACTOR), "assignee_id", None, human, "")
        return {**placed, "assignee_id": human}
    if not (public and placed.get("assignee_id") == human):
        c.execute(
            "INSERT OR IGNORE INTO task_roles (task_id, role, actor, added_by, created_at) VALUES (?, 'human', ?, ?, ?)",
            (tid, human, H.TICO_ACTOR, H.now()),
        )
    return placed


def _lands_private(c, was):
    """Whether a company task restored from `was` may come back private before anyone is woken (task_engine.restore):
    the pipeline it goes back to (General when that one is gone or retired) is private, or its owner or any of that
    pipeline's work stages' owners makes the tasks it holds private."""
    from . import task_engine as E

    pipe = E.pipeline(c, str(was.get("pipeline_id") or "")) if was.get("pipeline_id") else None
    if not pipe or pipe.get("retired_at"):
        pipe = E.pipeline(c, H.GENERAL_PIPELINE)
    if not pipe:
        return False
    if pipe.get("private"):
        return True
    holders = {was.get("owner_id")} | {s.get("owner") for s in E.stages(c, pipe["id"]) if s.get("kind") == "work"}
    return any(H.private_tasks_default(c, who) for who in holders if who)


def _mirror_parents(c, ids):
    """A task's parent is kept twice: the engine's link (what it waits on) and the `parent` relation (the tree, and who
    may read what). A link outlives a deleted task; a relation to a task that is gone does not come back with a
    restore. So after a restore, every link with both ends here has its relation again, whichever end came back
    last."""
    for tid in ids:
        for parent, child, at in c.execute(
            "SELECT l.from_task_id, l.to_task_id, l.created_at FROM links l "
            "JOIN tasks p ON p.id = l.from_task_id JOIN tasks k ON k.id = l.to_task_id "
            "WHERE l.from_task_id=? OR l.to_task_id=?",
            (tid, tid),
        ).fetchall():
            if not c.execute("SELECT 1 FROM task_relations WHERE from_task=? AND kind='parent'", (child,)).fetchone():
                c.execute(
                    "INSERT INTO task_relations(from_task,to_task,kind,created_by,created_at) VALUES(?,?,'parent',NULL,?)",
                    (child, parent, at),
                )


def _files_left(c, tid):
    """The files attached to a deleted task, which a purge leaves behind: their versions and activity
    are append-only and their bytes may be shared with other files, so they stay, unreadable for good.
    `ids` are task files (with their versions); `attachments` are the blobs attached when the task was
    made that no counted version already holds."""
    scope = "task:" + tid
    ids, versions, size = [], 0, 0
    if _has(c, "bot_files", "scope"):
        ids = [r[0] for r in c.execute("SELECT id FROM bot_files WHERE scope=? ORDER BY id", (scope,))]
        versions, size = c.execute(
            "SELECT count(*), COALESCE(SUM(size),0) FROM bot_file_versions "
            "WHERE file_id IN (SELECT id FROM bot_files WHERE scope=?)",
            (scope,),
        ).fetchone()
    attached = (
        c.execute(
            "SELECT b.id, b.size FROM task_trash_assets a JOIN blobs b ON b.id=a.blob_id "
            "WHERE a.task_id=? AND NOT EXISTS (SELECT 1 FROM bot_file_versions v JOIN bot_files f "
            "ON f.id=v.file_id WHERE f.scope=? AND v.blob_id=b.id) ORDER BY b.id",
            (tid, scope),
        ).fetchall()
        if _has(c, "blobs", "size")
        else []
    )
    return {
        "ids": ids,
        "versions": versions,
        "attachments": [r[0] for r in attached],
        "bytes": size + sum(r[1] for r in attached),
    }


def purge_trash(c, older_than_days, apply=False, actor=None):
    """Remove for good what has been in the trash longer than `older_than_days`. Lists it unless apply.
    The trash row stays as a bare tombstone (number, title, who and when) so its number is never reused.
    The report and each `task.purged` event name the task files left behind (`files_left`)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    rows = [
        dict(r)
        for r in c.execute(
            "SELECT task_id, title, deleted_at, deleted_by FROM task_trash "
            "WHERE purged_at IS NULL AND deleted_at < ? ORDER BY deleted_at",
            (cutoff,),
        )
    ]
    left = {r["task_id"]: _files_left(c, r["task_id"]) for r in rows}
    report = {
        "tasks": len(rows),
        "older_than": cutoff,
        "applied": False,
        "files_left": {
            "files": sum(len(f["ids"]) + len(f["attachments"]) for f in left.values()),
            "versions": sum(f["versions"] for f in left.values()),
            "bytes": sum(f["bytes"] for f in left.values()),
            "ids": [i for f in left.values() for i in f["ids"]],
            "attachments": [i for f in left.values() for i in f["attachments"]],
        },
    }
    if not apply or not rows:
        return report
    now = H.now()
    for r in rows:
        c.execute("UPDATE task_trash SET rows='{}', purged_at=? WHERE task_id=?", (now, r["task_id"]))
        H.event(
            c,
            actor or H.TICO_ACTOR,
            "task.purged",
            r["task_id"],
            {
                "title": r["title"],
                "deleted_at": r["deleted_at"],
                "files_left": left[r["task_id"]]["ids"],
                "attachments_left": left[r["task_id"]]["attachments"],
            },
        )
    report["applied"] = True
    return report
