"""A task's cant_start hold ends moot when the held task closes, and Agent Ops's task stays open."""

from backend.store import H
from backend.tests.helpers.api import post  # noqa: F401  (the api fixture)

HELD = "2026-11-16T12:00:00.000000Z"


def _task(c, title):
    return H.task_create(c, H.TICO_ACTOR, title, "Why.", "human:ana", lint=False)["id"]


def test_a_held_task_that_closes_ends_its_cant_start_hold(api):
    with api.app.state.store.transaction() as c:
        review, held_task = _task(c, "Find why"), _task(c, "Review the PR")
        c.execute(
            "INSERT INTO holds(id,kind,holdable_type,holdable_id,bot_id,upkeep_task_id,created_by_id,created_at,"
            "updated_at) VALUES('x','cant_start','task',?,'ops',?,'keeper',?,?)",
            (held_task, review, HELD, HELD),
        )
        H.task_close(c, H.TICO_ACTOR, held_task, "Not needed.")
        row = c.execute("SELECT released_how FROM holds WHERE id='x'").fetchone()
        assert row[0] == "moot"
        assert c.execute("SELECT status FROM tasks WHERE id=?", (review,)).fetchone()[0] == "open"
