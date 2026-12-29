"""What keeps a bot's question to a person (backend/person_asks.py `mention`) honest: only the server marks one, it
mentions its person alone, it waits only while its task is open and its person may still read it, a `kind:ask` org rule
checks a bot's comment that asks a person, and the person's plain reply reaches the bot that asked."""

import pytest

from backend.store import H
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.org_rule_check import (  # noqa: F401 - fixtures
    color_rule,
    not_a_friday,
    ruled,
    sql,
    task_for_ops,
)
from backend.tests.helpers.task_readers import task as private_task

SHOW = "browser:t-acme/a-acme"


@pytest.fixture(autouse=True)
def private_tasks_have_an_unrelated_manager(api):
    from backend.tests.helpers.api import unrelated_task_managers

    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)


def ask(api, task_id, person="human:ben", text="Which DSN should production use?", **more):
    from backend import person_asks

    with api.app.state.store.transaction() as c:
        return person_asks.mention(c, "bot:ops", task_id, person, text, **more)


def waits(api, message_id, task_id, person="human:ben"):
    """(open_mention, open_on_task, the browser it shows still lets the person in)."""
    from backend import browser_commands, person_asks

    with api.app.state.store.read() as c:
        return (
            person_asks.open_mention(c, message_id),
            person_asks.open_on_task(c, task_id),
            browser_commands.asks_person(c, SHOW, person),
        )


def test_a_client_cannot_mark_a_message_as_asking_a_person_or_showing_a_browser(api):
    task = post(api, "tasks", {"owner": "ops", "title": "Pick the DSN", "body": "Production."})
    room = sql(api, "SELECT conversation_id FROM tasks WHERE id=?", (task["id"],))[0]["conversation_id"]
    for refs in ({"asks": "human:ben"}, {"shows": [SHOW]}, {"asks": "human:ben", "shows": [SHOW]}):
        r = api.post(
            f"/api/v2/threads/{room}/messages",
            json={"text": "Take the browser.", "refs": refs},
            headers=headers("ben-test"),
        )
        assert r.status_code == 403, r.text
    assert sql(api, "SELECT id FROM messages WHERE json_valid(refs) AND json_extract(refs, '$.asks') IS NOT NULL") == []
    with api.app.state.store.read() as c:
        from backend import browser_commands

        assert not browser_commands.asks_person(c, SHOW, "human:ben")


def test_an_ask_ends_when_its_task_closes(api):
    task = post(api, "tasks", {"owner": "ops", "title": "Pick the DSN", "body": "Production."})
    said = ask(api, task["id"], refs={"shows": [SHOW]})
    assert waits(api, said["id"], task["id"]) == (True, True, True)
    with api.app.state.store.transaction() as c:
        H.task_close(c, "human:ana", task["id"], "Not needed")
    assert waits(api, said["id"], task["id"]) == (False, False, False)


def test_an_ask_ends_when_its_person_may_no_longer_read_the_task_or_leaves(api):
    row = private_task(api, "bot:ops", "bot:ops", "Zip triage")
    said = ask(api, row["id"], let_in=True, refs={"shows": [SHOW]})
    assert waits(api, said["id"], row["id"]) == (True, True, True)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET readers='[]' WHERE id=?", (row["id"],))
    assert waits(api, said["id"], row["id"]) == (False, False, False)

    task = post(api, "tasks", {"owner": "ops", "title": "Pick the DSN", "body": "Production."})
    said = ask(api, task["id"])
    assert waits(api, said["id"], task["id"])[:2] == (True, True)
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM humans WHERE id='ben'")
    assert waits(api, said["id"], task["id"])[:2] == (False, False)


def test_an_ask_mentions_its_person_alone_whatever_its_words_name(api):
    with api.app.state.store.transaction() as c:
        # a bot whose name is Ben's id: "@ben" in words names it too
        c.execute(
            "INSERT INTO bots (id, slug, display_name, created_at) VALUES ('benbot', 'benbot', 'ben', ?)", (H.now(),)
        )
        c.execute("INSERT INTO bot_config (bot, owner_id) VALUES ('benbot', 'ana')")
    row = private_task(api, "bot:ops", "bot:ops", "Zip triage")
    said = ask(api, row["id"], text="Should @cara see the advisory first?", let_in=True)
    assert said["body"].startswith("@ben ")
    mentioned = sql(api, "SELECT actor FROM message_mentions WHERE message_id=?", (said["id"],))
    assert [m["actor"] for m in mentioned] == ["human:ben"]
    with api.app.state.store.read() as c:
        task = H.task(c, row["id"])
        assert H.task_private_readable(c, "human:ben", task)
        assert not H.task_private_readable(c, "human:cara", task), "a name in its words lets no one in"
        assert not H.task_private_readable(c, "bot:benbot", task)


def test_a_kind_ask_rule_checks_a_bots_comment_that_asks_a_person(ruled):
    api, judge = ruled
    color_rule(api, where=["kind:ask"])
    task = task_for_ops(api)
    plain = post(api, f"tasks/{task['id']}/comments", {"text": "Our favorite color is red."}, token="ops-test")
    assert "held" not in plain and judge.calls == [], "a comment that asks no one is no ask"
    asked = post(api, f"tasks/{task['id']}/comments", {"text": "@ana our favorite color is red, OK?"}, token="ops-test")
    assert asked.get("held"), asked
    assert len(judge.calls) == 1


def test_a_persons_plain_reply_reaches_the_bot_that_asked(api):
    task = post(api, "tasks", {"owner": "ops", "title": "Pick the DSN", "body": "Production."})
    said = ask(api, task["id"], person="human:ben")
    reply = post(api, f"tasks/{task['id']}/comments", {"text": "Done"}, token="ben-test")
    delivered = sql(
        api, "SELECT recipient, reason FROM message_deliveries WHERE message_id=?", (reply["comment"]["id"],)
    )
    assert {"recipient": "bot:ops", "reason": "reply"} in delivered, delivered
    with api.app.state.store.read() as c:
        from backend import person_asks

        assert not person_asks.open_mention(c, said["id"]), "the reply answers it"
