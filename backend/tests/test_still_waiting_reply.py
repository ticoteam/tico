"""A bot woken by Tico on a task that still waits on a person, whose turn changed nothing, posts no reply: "Nothing has
changed, Ana hasn't answered yet" is no news, and the person's ask is in their Inbox already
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
    ("waiting", "cause", "withhold"),
    [(True, None, True), (False, None, False), (True, "human:ana", False)],
    ids=["asks-a-person", "waits-on-nobody", "a-persons-act-woke-it"],
)
def test_a_tico_wake_on_a_task_still_waiting_on_a_person_posts_no_no_news_reply(api, waiting, cause, withhold):
    r = setup(api)
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Pick the launch date", "Ask Ana which date.", "bot:cpo")
        if waiting:
            person_asks.mention(c, "bot:cpo", task["id"], "human:ana", "@ana which launch date?")
        c.execute("DELETE FROM jobs")
        row = E.task(c, task["id"])  # the Quiet floor's wake: from Tico, not a person
        task_wakes.add(c, row, "bot:cpo", row["visit"], "Quiet for 3 days: carry on.", wake_key=f"{task['id']}:q", refs={"monitor": "quiet", **({wake_rules.CAUSED_BY: cause} if cause else {})})
    aid = _turn(api, r, NO_NEWS)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT final_text FROM attempts WHERE id=?", (aid,)).fetchone()[0] == NO_NEWS  # kept on the run
        withheld = c.execute(
            "SELECT 1 FROM events WHERE action='reply.withheld' AND target=? AND detail LIKE '%still_waiting%'", (aid,)
        ).fetchone()
    if withhold:
        assert _posted(api, task["id"], NO_NEWS) == 0 and withheld
    else:  # the controls: a task that waits on nobody, or a wake a person's act caused, is posted as before
        assert _posted(api, task["id"], NO_NEWS) == 1 and not withheld


def test_a_persons_answer_is_always_replied_to_even_while_another_ask_waits(api):
    r = setup(api)
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Pick the launch date", "Ask Ana and Ben.", "bot:cpo")
        person_asks.mention(c, "bot:cpo", task["id"], "human:ben", "@ben which launch date?")
        c.execute("DELETE FROM jobs")
        H.task_comment(c, "human:ana", task["id"], "@cpo any update?", session="bot:cpo")
    _turn(api, r, "Still waiting on Ben.")
    assert _posted(api, task["id"], "Still waiting on Ben.") == 1
