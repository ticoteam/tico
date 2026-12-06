"""Retire the ❓ marks, the Needs-you batches and the flow opinions.

A bot asks a person in a comment that @mentions them now (backend/person_asks.py `mention`), and the Inbox lists it in
Threads; a person goes through what needs them in the Inbox. So `question_marks` goes with its indexes and every trigger
that writes to it (the ones on `tasks` and `messages` stay behind a dropped table otherwise, and fail each write), and
so do `batches` and `ask_opinions`. Each person's Inbox mark on a ❓ (`qmark:<id>`) names nothing now and goes too.
A ❓ still open when the table goes (on a task still open, or in a direct chat, to a person still on the roster) becomes
what a question is now, so it still waits on its person: its message names them in `refs.asks`, its other refs kept,
and mentions them (`message_mentions`), so it is an open @ in their Inbox's Threads. Any other ❓'s message is a comment
like any other, and its `refs.question` is read by nothing. A question's comment names the person it asks in
`refs.asks`, which `messages_asks` finds without reading every message (browser_commands.asks_person: whether a browser
ask still waits on someone).
"""

TRIGGERS = (
    "question_marks_task_ends",
    "question_marks_task_deleted",
    "question_marks_message_deleted",
    "question_marks_message_removed",
    "question_marks_refs_open",
    "question_marks_refs_given",
    "question_marks_refs_cleared",
    "changes_question_marks_insert",
    "changes_question_marks_update",
)
TABLES = ("question_marks", "batches", "ask_opinions")
# The ❓s that still wait on their person: open, on a message not deleted, on a task still open or in a direct chat, to
# a person the roster still has.
OPEN_MARKS = (
    "FROM question_marks q JOIN messages m ON m.id = q.message_id WHERE q.cleared_at IS NULL AND m.deleted_at IS NULL "
    "AND (q.task_id = '' OR EXISTS (SELECT 1 FROM tasks t WHERE t.id = q.task_id AND t.status = 'open')) "
    "AND EXISTS (SELECT 1 FROM humans h WHERE 'human:' || h.id = q.person_id)"
)


def _has(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _carry_open_marks(conn):
    """Each open ❓ (OPEN_MARKS) as a question now is: `refs.asks` on its message, beside the refs it has, and its
    person @mentioned there."""
    conn.execute(
        "UPDATE messages SET refs = json_set(CASE WHEN json_valid(refs) THEN refs ELSE '{}' END, '$.asks', "
        "(SELECT q.person_id " + OPEN_MARKS + " AND q.message_id = messages.id ORDER BY q.created_at LIMIT 1)) "
        "WHERE id IN (SELECT q.message_id " + OPEN_MARKS + ")"
    )
    if _has(conn, "message_mentions"):
        conn.execute(
            "INSERT OR IGNORE INTO message_mentions (id, message_id, actor, kind, in_audience, created_at) "
            "SELECT lower(hex(randomblob(16))), q.message_id, q.person_id, 'mention', 1, q.created_at " + OPEN_MARKS
        )


def up(conn):
    # The triggers go first: theirs on messages' refs would answer the carry's own writes.
    for name in TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    if _has(conn, "question_marks"):
        _carry_open_marks(conn)
    for name in TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {name}")
    if _has(conn, "inbox_marks"):
        conn.execute("DELETE FROM inbox_marks WHERE item_ref LIKE 'qmark:%'")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS messages_asks ON messages(json_extract(refs, '$.asks')) "
        "WHERE json_extract(refs, '$.asks') IS NOT NULL"
    )
