"""A bot asking a person on a task, as the product does it: a comment on the task's chat that @mentions them
(backend/person_asks.py `mention`), open in their Inbox's Threads until they reply."""

from backend import person_asks


def ask(c, bot, task_id, person, line):
    """`bot`'s comment asking `person` `line` on the task, letting them read a private task first. Returns the comment."""
    return person_asks.mention(c, bot, task_id, person, line, let_in=True)
