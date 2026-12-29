"""A person's message to the session of the agent holding a task wakes it at once, whatever the task waits on
(docs/tasks.md, Comments): a person's message is on the always-wake floor (backend/wake_rules.py), so neither a
sub-task, an OK asked of a person nor a snooze holds it back (execution.job_refusal)."""

import pytest

from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import claim, post  # noqa: F401
from backend.tests.helpers.task_lanes import task_bot


def finish(api, machine, attempt, text="Done."):
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "text": text, "last_seq": 0},
        machine["token"],
    )


def park(c, tid, wait):
    """Leave the bot's task waiting on `wait`, as its own turn would."""
    version = H.task(c, tid)["version"]
    if wait == "child":
        H.task_create(c, "bot:ops", "Review receipts", "Review #1994.", "bot:cpo", parent_id=tid, lint=False)
    elif wait == "person":
        shows = X.shown(c, bot="ops", task_id=tid)
        H.task_ask(c, "bot:ops", tid, "human:ben", "OK the release checklist?", shows=shows, seen_version=version)
    elif wait == "snooze":
        H.task_snooze(c, "bot:ops", tid, "Waiting for the freeze to end", H.shift(H.now(), hours=4), version)


def waiting_task(api, machine, wait, requester="human:ana"):
    """A task the bot worked once and left waiting on `wait`."""
    with api.app.state.store.transaction() as c:
        tid = H.task_create(c, requester, "Release v0.5.22 checklist", "Cut the release.", "bot:ops", lint=False)["id"]
    first = claim(api, machine)
    assert first["task"]["id"] == tid
    post(api, f"attempts/{first['id']}/started", {"thread_id": "release"}, machine["token"])
    with api.app.state.store.transaction() as c:
        park(c, tid, wait)
        assert H.task(c, tid)["status"] == "open"
        assert (H.task_view(c, tid)["snooze"] is not None) == (wait == "snooze")
    finish(api, machine, first, "Waiting.")
    return tid


@pytest.mark.parametrize(
    "wait,requester",
    [(w, "human:ana") for w in ["nothing", "child", "person", "snooze"]] + [("nothing", "bot:ops")],
)
def test_a_persons_comment_on_a_waiting_task_starts_the_bots_turn(api, wait, requester):
    machine = task_bot(api, lanes=True, others=("cpo",))
    tid = waiting_task(api, machine, wait, requester)
    sent = post(api, f"tasks/{tid}/comments", {"text": "Please cut the release now.", "to": "bot:ops"})
    assert sent["woke"] is True and sent["sent_as"] == {"delivery": "steer", "until": None}
    turn = claim(api, machine)
    assert turn and turn["message"]["id"] == sent["comment"]["id"], "the comment is the bot's next turn"
    assert turn["task"]["id"] == tid
