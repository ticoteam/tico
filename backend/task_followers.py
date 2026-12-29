"""A task's own thread and its per-person "Notify me when done" opt-in.

Task comments remain a log: nobody follows a task's comments (a comment reaches only whom it addresses;
threads.plan), and `thread_followers` rows on a task thread stay read marks only. The task followers API
(`GET/PUT /api/v2/tasks/{tid}/followers` and `tico task follow`) stores whether a person opted into
receiving the task's closing "Done:" notice in Inbox (`task_notify_done`).
"""

from . import hubdb as H


def thread_id(conn, row):
    """The task's own thread, or None for a task that lives in a shared chat (or a database from before threads)."""
    if not row or not row.get("conversation_id") or not H._has_table(conn, "thread_followers"):
        return None
    conv = H.conversation(conn, row["conversation_id"])
    return conv["id"] if conv and conv.get("task_id") == row["id"] else None


def notify_done_actors(conn, task_id: str) -> list[str]:
    """Human actors who opted into being notified when `task_id` ends, oldest first."""
    if not task_id:
        return []
    return [
        str(r[0])
        for r in conn.execute(
            "SELECT actor FROM task_notify_done WHERE task_id=? ORDER BY created_at, actor",
            (task_id,),
        )
    ]


def is_notify_done(conn, task_id: str, actor: str | None) -> bool:
    """Whether `actor` opted into being notified when `task_id` ends."""
    if not task_id or not actor or not H.is_human(actor):
        return False
    return (
        conn.execute(
            "SELECT 1 FROM task_notify_done WHERE task_id=? AND actor=? LIMIT 1",
            (task_id, actor),
        ).fetchone()
        is not None
    )


def set_notify_done(conn, task_id: str, actor: str, enabled: bool) -> bool:
    """Turn 'Notify me when done' on or off for a human `actor` on `task_id`."""
    if not task_id or not H.is_human(actor):
        return False
    if enabled:
        conn.execute(
            "INSERT OR IGNORE INTO task_notify_done (task_id, actor, created_at) VALUES (?, ?, ?)",
            (task_id, actor, H.now()),
        )
        return True
    conn.execute("DELETE FROM task_notify_done WHERE task_id=? AND actor=?", (task_id, actor))
    return False
