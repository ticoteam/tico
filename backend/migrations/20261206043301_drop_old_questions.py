"""Questions written before a question was a message marked ❓ go for good, each one still open taken back first.

20261117094959_no_structured_questions kept every question still open in `old_questions`, and each start since took
them back. A file that comes straight from before that migration runs both in one pass, before any start: so each
question still open on an open task, on the visit it was asked on, is taken back here as a start took it back. A note
goes in the task's history, and the bot that asked it (if one did and it still exists) is woken on the task with the
question's line and choices, to ask again with a ❓ if it still needs the answer. The wake is direct (a by-hand stage
or the bot's own snooze does not hold it); a snooze a person set stays theirs. Then the table goes. The note and the
wake are written by the engine's own writers, on the connection the migration runs on. Running it again changes
nothing: the table is gone.
"""

import json

NOTE = 'Questions are messages now: ask again with tico task ask <task> --to <person> "<question>".'
WAKE = (
    "Your question on this task was taken back: questions are messages now.\n{question}\n"
    'If you still need it answered, ask again by running tico task ask {task} --to <person> "<one short line>", '
    "with the options and your pick on the lines after it: that posts it marked ❓ in their Needs you. "
    "Writing ❓ in your reply asks no one."
)
LINE_MAX, CHOICE_MAX, CHOICES_MAX = 300, 120, 8
OPEN = (
    "SELECT q.id, q.task_id, q.added_by_id, q.line, q.choices FROM old_questions q "
    "JOIN visits v ON v.id=q.visit_id JOIN tasks t ON t.id=q.task_id WHERE v.left_at IS NULL AND t.status='open' "
    "ORDER BY q.created_at, q.id"
)


def _clip(text, limit):
    said = " ".join(str(text or "").split())
    return said if len(said) <= limit else said[: limit - 1].rstrip() + "…"


def question_of(line, choices):
    """The old question as its bot reads it back: its line, then each choice as a "- " line, every part capped."""
    try:
        picks = json.loads(choices) if isinstance(choices, str) and choices else []
    except ValueError:
        picks = []
    shown = [_clip(c, CHOICE_MAX) for c in (picks if isinstance(picks, list) else []) if str(c).strip()]
    more = len(shown) - CHOICES_MAX
    rows = [f"- {c}" for c in shown[:CHOICES_MAX]] + ([f"- (and {more} more)"] if more > 0 else [])
    return "\n".join([_clip(line, LINE_MAX) or "(no words)", *rows])


def up(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='old_questions'").fetchone():
        return
    found = conn.execute(OPEN).fetchall()
    if found:
        from backend import hubdb as H
        from backend import task_engine as E

        for qid, task_id, by, line, choices in found:
            E._event(conn, task_id, H.TICO_ACTOR, "requirement_withdrawn", qid, None, NOTE)
            if not (H.is_bot(by) and H.bot(conn, H.actor_id(str(by)))):
                continue
            snoozed = conn.execute(
                "SELECT by_id FROM snoozes WHERE task_id=? AND ended_at IS NULL", (task_id,)
            ).fetchone()
            now = not snoozed or not H.is_human(snoozed[0])
            H._wake(
                conn,
                H.task(conn, task_id),
                str(by),
                WAKE.format(question=question_of(line, choices), task=task_id),
                {"wake": "question_taken_back", **({"run_now": True} if now else {})},
                trigger="task_turn",
            )
    conn.execute("DROP TABLE IF EXISTS old_questions")
