"""The Strategy Owner writes the strategy only on what the owner told it (backend/strategy.py owners_words): another
bot naming a task still only proposes, and a first message counts only as the words of whoever wrote it. Acme is the
fictional company; Ana is its owner."""

import json

from backend import goals as G
from backend.store import H
from backend.tests.helpers.api import get, headers, post  # noqa: F401  (the api fixture)
from backend.tests.helpers.goal_asks import goal_manager
from backend.tests.helpers.strategy_bot import as_bot

BOT = "strategy-owner-test"
SAID = "We serve small landlords and never sell to enterprise property managers."


def revision(api):
    return get(api, "strategy")["draft"]["revision"]


def asked(api, said=SAID, title="Who we serve"):
    """An add-to-flow question of the Strategy Owner's, which Ana answered on its task."""
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, G.AUTO_ACTOR, title, "Write it into the strategy.", G.AUTO_ACTOR, lint=False)
        if said:
            H.task_comment(c, "human:ana", task["id"], said)
    return task["id"]


def history(api, kind):
    with api.app.state.store.read() as c:
        return [
            json.loads(r["data"])
            for r in c.execute(
                "SELECT data FROM history_events WHERE subject_type='strategy' AND kind=? ORDER BY created_at", (kind,)
            )
        ]


def draft(api, body, expected=200, token=BOT):
    r = api.put("/api/v2/strategy/draft", json={"revision": revision(api), **body}, headers=headers(token))
    assert r.status_code == expected, r.text
    return r.json()


def test_another_bot_naming_a_task_still_only_proposes(api):
    goal_manager(api)
    task = asked(api)
    as_bot(api, "finance")
    r = api.put(
        "/api/v2/strategy/draft",
        json={"revision": revision(api), "summary": "x", "task": task},
        headers=headers("finance-test"),
    )
    assert r.status_code == 403, r.text


def test_a_first_message_counts_only_as_the_words_of_whoever_wrote_it(api):
    """A task has no description a bot could write or rewrite for the owner: what it asks is its first message, from
    whoever wrote it. The bot's own words, even quoting the owner, prove nothing; only the owner's own messages and
    answers on the task do, and nobody can put words in the task some other way."""
    goal_manager(api)
    as_bot(api, "strategy-owner")
    with api.app.state.store.transaction() as c:
        filed = H.task_create(c, G.AUTO_ACTOR, "Update who we serve", SAID, G.AUTO_ACTOR, lint=False)
        empty = H.task_create(c, G.AUTO_ACTOR, "Question", "", G.AUTO_ACTOR, lint=False)
        assert H.task_request(c, filed["id"])["from"] == G.AUTO_ACTOR
    assert (
        draft(api, {"sections": {"serve": "Small landlords."}, "task": filed["id"]}, 422)["error"]["code"] == "invalid"
    )
    r = api.post(f"/api/v2/tasks/{empty['id']}", json={"body": SAID, "version": empty["version"]}, headers=headers(BOT))
    assert r.status_code == 422, r.text
    assert (
        draft(api, {"sections": {"serve": "Small landlords."}, "task": empty["id"]}, 422)["error"]["code"] == "invalid"
    )
