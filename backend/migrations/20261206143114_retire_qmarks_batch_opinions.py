"""Retire the ❓ marks, the Needs-you batches and the flow opinions.

A bot asks a person in a comment that @mentions them now (backend/person_asks.py `mention`), and the Inbox lists it in
Threads; a person goes through what needs them in the Inbox. So `question_marks` goes with its indexes and every trigger
that writes to it (the ones on `tasks` and `messages` stay behind a dropped table otherwise, and fail each write), and
so do `batches` and `ask_opinions`. Each person's Inbox mark on a ❓ (`qmark:<id>`) names nothing now and goes too.
Messages are left as they are: a ❓'s message is a comment like any other, and its `refs.question` is read by nothing.
A question's comment names the person it asks in `refs.asks`, which `messages_asks` finds without reading every message
(browser_commands.asks_person: whether a browser ask still waits on someone).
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


def up(conn):
    for name in TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    for name in TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {name}")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbox_marks'").fetchone():
        conn.execute("DELETE FROM inbox_marks WHERE item_ref LIKE 'qmark:%'")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS messages_asks ON messages(json_extract(refs, '$.asks')) "
        "WHERE json_extract(refs, '$.asks') IS NOT NULL"
    )
