# pyright: strict
"""The task calls under hubdb's names: done, move, close, reassign, asks, answers and snooze.

They live in backend/task_calls.py. This module is the one place hubdb takes them from, so every caller keeps
`H.task_move(...)`, `H.TASK_DONE` and `from .hubdb import task_done`, and each name is task_calls' own object. Like
task_calls, it imports nothing from hubdb at load; task_calls reads hubdb when a call runs.
"""

from . import task_calls as _task_calls
from .task_calls import (
    attempt as attempt,
    task_answer as task_answer,
    task_answer_undo as task_answer_undo,
    task_ask as task_ask,
    task_close as task_close,
    task_done as task_done,
    task_give as task_give,
    task_let_see as task_let_see,
    task_move as task_move,
    task_move_to as task_move_to,
    task_page_attach as task_page_attach,
    task_reassign as task_reassign,
    task_release as task_release,
    task_requeue as task_requeue,
    task_snooze as task_snooze,
    task_try_again as task_try_again,
    task_unsnooze as task_unsnooze,
    task_view as task_view,
    task_waits as task_waits,
    task_withdraw_ask as task_withdraw_ask,
)

# What hubdb re-exports, under the names its callers use.
__all__ = [
    "_task_calls",
    "attempt",
    "task_answer",
    "task_answer_undo",
    "task_ask",
    "task_close",
    "task_done",
    "task_give",
    "task_let_see",
    "task_move",
    "task_move_to",
    "task_page_attach",
    "task_reassign",
    "task_release",
    "task_requeue",
    "task_snooze",
    "task_try_again",
    "task_unsnooze",
    "task_view",
    "task_waits",
    "task_withdraw_ask",
    "TASK_NEXT",
    "TASK_DONE",
    "TASK_CLOSED",
    "TASK_REOPEN",
    "task_can_work",
]

TASK_NEXT, TASK_DONE, TASK_CLOSED, TASK_REOPEN = (
    _task_calls.NEXT,
    _task_calls.DONE,
    _task_calls.CLOSED,
    _task_calls.REOPEN,
)
task_can_work = _task_calls.can_work
