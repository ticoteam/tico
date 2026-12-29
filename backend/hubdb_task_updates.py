# pyright: strict
"""When a message counts as an update to its task: it shows on the task's comments view (task_comments).

Split out of hubdb.py, which re-exports every name here. This module imports nothing from hubdb at load, so hubdb can
import it.
"""

from typing import Any

from .hubdb_core import TICO_ACTOR
from .hubdb_message_refs import message_task_id

__all__ = ["shows_on_task", "bump_task"]


def shows_on_task(m: Any, conv: Any, task_id: Any) -> bool:
    """The message names the task and is of a kind the task's comments list shows."""
    return message_task_id(m, conv) == task_id and m.get("kind") in ("say", "ask", "answer")


def bump_task(conn: Any, actor: Any, conv: Any, row: Any, refs: Any) -> None:
    """A new message that shows on an open task moves its updated_at: written in the task's room or a Home it moved
    into, naming the task, not session traffic the comments view hides (threads.session_sql), and not Tico's."""
    if actor == TICO_ACTOR or row["kind"] not in ("say", "ask", "answer"):
        return
    task_id = message_task_id({"refs": refs or {}, "kind": row["kind"]}, conv)
    if not task_id:
        return
    found = conn.execute("SELECT conversation_id FROM tasks WHERE id=? AND status='open'", (task_id,)).fetchone()
    if not found or not found[0]:
        return
    from . import bot_home_merge as home_merge

    merges: Any = home_merge
    if conv["id"] != found[0] and conv["id"] not in merges.history_ids(conn, found[0]):
        return
    if row["session_agent_id"] is not None:
        parent = (
            row["in_reply_to"]
            and conn.execute("SELECT session_agent_id FROM messages WHERE id=?", (row["in_reply_to"],)).fetchone()
        )
        if not parent or parent[0] is not None:
            return
    conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (row["created_at"], task_id))
