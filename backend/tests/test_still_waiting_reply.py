"""A bot woken by Tico on a task that asks a person, whose turn changed nothing and names only her, posts no reply:
"Nothing has changed, @ana hasn't answered yet" is no news, and her ask is in her Inbox already
(execution.waiting_recheck). Its text stays on the run."""

import pytest

from backend import hubdb as H
from backend import person_asks, task_wakes
from backend import task_engine as E
from backend import wake_rules
from backend.tests.helpers.api import post
from backend.tests.helpers.wake_rules import claim, setup

NO_NEWS = "Nothing has changed: @ana hasn't answered yet, so I'm still waiting."  # names her: told_only lets it by


def _turn(api, r, text):
    attempt = claim(api, r, "cpo")
    assert attempt is not None, "the wake starts a run"
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "t-" + aid}, token=r["token"])
    post(api, f"attempts/{aid}/complete", {"outcome": "completed", "text": text, "last_seq": 0}, token=r["token"])
    return aid


def _posted(api, task_id, text):
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT count(*) FROM messages m JOIN tasks t ON t.conversation_id=m.conversation_id "
            "WHERE t.id=? AND m.sender_id='bot:cpo' AND m.body LIKE ?",
            (task_id, f"%{text}%"),
        ).fetchone()[0]


@pytest.mark.parametrize(
    ("waiting", "cause", "text", "withhold"),
    [
        (True, None, NO_NEWS, True),
        (False, None, NO_NEWS, False),
        (True, "human:ana", NO_NEWS, False),
        (True, None, "@ben here are both drafts: A or B?", False),
    ],
    ids=["asks-her-again", "asks-nobody", "a-persons-act-woke-it", "asks-someone-new"],
)
def test_a_tico_wake_whose_reply_only_restates_an_open_ask_posts_nothing(api, waiting, cause, text, withhold):
    r = setup(api)
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Pick the launch date", "Ask Ana which date.", "bot:cpo")
        if waiting:
            person_asks.mention(c, "bot:cpo", task["id"], "human:ana", "@ana which launch date?")
        c.execute("DELETE FROM jobs")
        row = E.task(c, task["id"])  # a wake from Tico (a Monitor's, a restart's), not a person
        refs = {wake_rules.CAUSED_BY: cause} if cause else {}
        task_wakes.add(c, row, "bot:cpo", row["visit"], "Look again.", wake_key=f"{task['id']}:again", refs=refs)
    aid = _turn(api, r, text)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT final_text FROM attempts WHERE id=?", (aid,)).fetchone()[0] == text  # kept on the run
        withheld = c.execute(
            "SELECT 1 FROM events WHERE action='reply.withheld' AND target=? AND detail LIKE '%still_waiting%'", (aid,)
        ).fetchone()
    if withhold:
        assert _posted(api, task["id"], text) == 0 and withheld
    else:  # no ask, a person's act behind the wake, or a new person asked: posted as before
        assert _posted(api, task["id"], text) == 1 and not withheld
