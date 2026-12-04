"""Reach `replies_only` (which replaced retired `bot_contact: replies`): a bot the rest of the fleet cannot ping,
and the ways back in.

Every run costs its operator money. A bot with a narrow job and an expensive model should not
be a free help desk for every other bot in the company, but it must still be reachable by a
person, by its manager, and by anyone it asked something of.
"""

from backend.store import H
from backend.tests.helpers.api import get, headers, post, put  # noqa: F401
from backend.tests.helpers.bot_contact import bot, token


def actor(api, slug):
    """A bot's actor is `bot:<id>`: the id (not the slug) is what tasks, messages and chats are addressed to."""
    with api.app.state.store.read() as c:
        return H.bot_actor(H.resolve_bot(c, slug)["id"])


def quiet(api, slug):
    return put(api, f"reach/settings/bot:{slug}", {"replies_only": True})


def fleet(api):
    """An analyst under a manager, and an unrelated bot with no business with it."""
    bot(api, "boss", "Manager")
    bot(api, "analyst", "Analyst", reports_to="boss")
    bot(api, "stranger", "Stranger")
    quiet(api, "analyst")
    return token(api, "boss"), token(api, "analyst"), token(api, "stranger")


def test_an_unrelated_bot_cannot_chat_it_or_put_a_task_on_it(api):
    boss, analyst, stranger = fleet(api)
    refused = post(api, "chat/analyst", {"text": "Quick question about the funnel."}, token=stranger, expected=409)
    assert refused["error"]["code"] == "reach_replies_only"
    assert "manager or a person" in refused["error"]["detail"]
    post(
        api,
        "tasks",
        {"owner": "analyst", "title": "Pull these numbers", "body": "Please."},
        token=stranger,
        expected=409,
    )
    # And it is not a silent drop: nothing was written either way.
    assert [t for t in get(api, "tasks")["tasks"] if t["owner_id"] == actor(api, "analyst")] == []
    # Manager and Agent Ops still reach it; a bot replying on a task analyst opened still reaches it.
    assert post(api, "notes", {"to": "analyst", "text": "The feed moved to v2."}, token=boss)["note"]
    bot(api, "botops", "Agent Ops")
    assert post(api, "notes", {"to": "analyst", "text": "Health check."}, token=token(api, "botops"))["note"]
    opened = post(api, "tasks", {"owner": "stranger", "title": "Need data", "body": "Pull Q3."}, token=analyst)
    assert post(api, f"tasks/{opened['id']}/comments", {"text": "Here it is."}, token=stranger)
