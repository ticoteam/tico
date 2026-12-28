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


def test_legacy_and_timed_holds_expire_without_closing_agent_ops_ticket(api, monkeypatch):
    from backend import bot_stops, holds

    now = HELD
    deadline = H.shift(HELD, hours=24)
    monkeypatch.setattr(H, "now", lambda: now)
    store = api.app.state.store
    with store.transaction() as c:
        review = _task(c, "Find why")
        legacy, current = _task(c, "Review the PR"), _task(c, "Check the build")
        for task, until in [(legacy, None), (current, deadline)]:
            holds.put(
                c,
                holds.CANT_START,
                "task",
                task,
                bot_id="ops",
                actor=H.TICO_ACTOR,
                upkeep_task_id=review,
                until_at=until,
            )
    now = H.shift(deadline, seconds=-1)
    with store.transaction() as c:
        bot_stops.release_cant_start_due(c)
        assert all(holds.why(c, "ops", task_id=task) == holds.CANT_START for task in (legacy, current))
        assert not holds.why(c, "ops", task_id=current, human=True)
    now = deadline
    with store.transaction() as c:
        bot_stops.release_cant_start_due(c)
        assert not holds.on_tasks(c, [legacy, current])
        assert H.task(c, review)["status"] == "open"
