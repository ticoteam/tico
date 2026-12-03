# pyright: strict
"""The reviews a QA page is judged against (task #6060): the task's accepted Review page and the second reviews
recorded on it, so the decision model can check who found what instead of taking the QA page's word for it.

- `refs` names that evidence (the Review page as `file_id@version`, each recorded second review as its task, its state and the
  time its outcome was written). The verdict key carries it (page_verdicts.key_now), so a page judged without the
  evidence, or against an older Review page or outcome, is judged again.
- `shown` is what the model reads beside the page (`work.context.recorded_reviews`): the Review page's text and each
  recorded second review's model, state and outcome, each cut to a bound.

The Review page is the newest page still pinned (not replaced) to one of the task's page requirements whose rubric is
Tico's Review check (pipeline_judges.check_of: "review" or "two_reviews"). The pipeline moves on from Review only when
that page passes (or a person moves it on), so it is the accepted one. A second review is a `--role review` check-model
subtask the task filed (check_models.py); its outcome is the checkpoint its reviewer wrote. A read: it writes nothing.
"""

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]
REVIEWS = ("review", "two_reviews")  # pipeline_judges.CHECKS that are a Review page
CHECKS = ("qa",)  # the checks judged against the recorded reviews
PAGE_CHARS = 16_000  # of the Review page's text shown
OUTCOME_CHARS = 2_000  # of each recorded second review's outcome
SECOND_REVIEWS = 4  # the newest this many recorded second reviews

_PINS = (
    "SELECT p.file_id, p.version, r.settings FROM requirement_pages p JOIN visits v ON v.id = p.visit_id "
    "JOIN requirements r ON r.id = p.requirement_id WHERE v.task_id = ? AND p.replaced_at IS NULL "
    "AND r.kind = 'page' ORDER BY v.entered_at DESC, p.created_at DESC, p.id DESC"
)
_SECOND = (
    "SELECT t.id, t.status, t.checkpoint, t.checkpoint_at, m.runtime, m.model FROM links l "
    "JOIN tasks t ON t.id = l.to_task_id JOIN task_check_models m ON m.task_id = t.id "
    "WHERE l.from_task_id = ? AND m.role = 'review' ORDER BY l.created_at DESC, l.id DESC LIMIT ?"
)


def judged(rubric: object) -> bool:
    """Whether a page under this rubric is judged against the recorded reviews: Tico's QA check."""
    from . import pipeline_judges as PJ

    return PJ.check_of(rubric) in CHECKS


def _review_page(conn: "sqlite3.Connection", task_id: str) -> tuple[str, int] | None:
    from . import pipeline_judges as PJ

    for file_id, version, settings in conn.execute(_PINS, (task_id,)).fetchall():
        try:
            rubric = (json.loads(settings or "{}") or {}).get("rubric")
        except ValueError:
            continue
        if PJ.check_of(rubric) in REVIEWS:
            return str(file_id), int(version)
    return None


def _second(conn: "sqlite3.Connection", task_id: str) -> list[Row]:
    return [
        {
            "task": str(found[0]),
            "status": str(found[1] or ""),
            "outcome": str(found[2] or ""),
            "at": found[3],
            "model": ":".join(str(part) for part in (found[4], found[5]) if part),
        }
        for found in conn.execute(_SECOND, (task_id, SECOND_REVIEWS)).fetchall()
    ]


def refs(conn: "sqlite3.Connection", task_id: str) -> Row:
    """The evidence a QA page on this task is judged against, by reference: what the verdict key holds."""
    page = _review_page(conn, task_id)
    return {
        "review_page": f"{page[0]}@{page[1]}" if page else None,
        "second_reviews": [[one["task"], one["status"], one["at"]] for one in _second(conn, task_id)],
    }


def shown(conn: "sqlite3.Connection", task_id: str) -> Row:
    """What the decision model reads beside the QA page: the Review page's text (None when the task has none) and each
    recorded second review (model, state, outcome), newest first; `cut` when a text was cut to its bound."""
    from . import pipeline_judges as PJ

    page = _review_page(conn, task_id)
    text: str | None = None
    cut = False
    if page:
        found = conn.execute(
            "SELECT mime, digest, size FROM bot_file_versions WHERE file_id=? AND version=?", page
        ).fetchone()
        if found:
            text, cut = PJ.text_of(conn, {"mime": found[0], "blob_digest": found[1], "blob_size": found[2]})
        if text is not None and len(text) > PAGE_CHARS:
            text, cut = text[:PAGE_CHARS], True
    second: list[Row] = []
    for one in _second(conn, task_id):
        outcome = one["outcome"]
        second.append(
            {
                "model": one["model"],
                "state": one["status"],
                "outcome": outcome[:OUTCOME_CHARS] or None,
                **({"outcome_truncated": True} if len(outcome) > OUTCOME_CHARS else {}),
            }
        )
    return {
        "review_page": text,
        **({"review_page_truncated": True} if cut else {}),
        "second_reviews": second,
    }
