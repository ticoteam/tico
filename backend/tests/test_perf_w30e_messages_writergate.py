"""A send answers each question once while it holds the write lock: the room it lands in, whether the sender may write
there, the message it replies to, and the message's stored references. The task checks around it read no tags."""

import sys
from pathlib import Path

import pytest

from backend import recipients
from backend.store import H
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.files import publish, turn
from backend.tests.helpers.org_rules import as_bot
from backend.tests.helpers.task_privacy_reads import traced
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)


@pytest.fixture
def calls(api, monkeypatch):
    """(what, the function that asked, the id it asked for) for each lookup a send makes inside its write. The checks
    before the write make their own, which are left out."""
    seen = []

    def watch(owner, name, asked_id):
        original = getattr(owner, name)

        def recorded(*args, **kwargs):
            caller = frame = sys._getframe(1)
            while frame and frame.f_code.co_name != "message_write":
                frame = frame.f_back
            if frame:
                label = "auth.conversation" if owner is api.app.state.auth else name
                seen.append((label, caller.f_code.co_name, asked_id(args)))
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, recorded)

    watch(recipients, "named_destination", lambda args: args[2].conversation_id)
    watch(api.app.state.auth, "conversation", lambda args: args[2])
    watch(H, "message", lambda args: args[1])
    watch(H, "conversation", lambda args: args[1])
    return seen


def by_gate(calls, what):
    """The ids the recipient gate itself asked `what` for, in order."""
    return [asked for label, caller, asked in calls if (label, caller) == (what, "require_recipient")]


def test_a_reply_checks_its_room_and_reads_its_original_once(api, calls):
    first = post(api, "chat/ops", {"text": "Is the launch note ready?"})
    room = first["conversation_id"]
    calls.clear()
    body = {"to": "bot:ops", "text": "Today, please.", "conversation_id": room, "in_reply_to": first["id"]}
    sent = post(api, "messages", body)
    assert (sent["conversation_id"], sent["in_reply_to"]) == (room, first["id"])
    assert [c for c in calls if c[0] == "named_destination"] == [("named_destination", "named_destination", room)]
    assert by_gate(calls, "auth.conversation") == [room]
    assert by_gate(calls, "message") == [first["id"]]
    assert by_gate(calls, "conversation") == [room]


def test_a_reply_to_another_rooms_message_is_refused_as_before(api, calls):
    ops, finance = (post(api, "chat/" + bot, {"text": "Hello"}) for bot in ("ops", "finance"))
    calls.clear()
    body = {"to": "bot:finance", "text": "Hi", "in_reply_to": ops["id"], "conversation_id": finance["conversation_id"]}
    error = post(api, "messages", body, expected=422)["error"]
    assert (error["code"], error["detail"]) == ("reference", "Reply belongs to a different conversation")
    # The original's own room is another one, so the sender's right to write there is still checked.
    assert by_gate(calls, "auth.conversation") == [finance["conversation_id"], ops["conversation_id"]]


@pytest.mark.parametrize("names_room", [True, False])
def test_a_reply_to_a_message_the_sender_cannot_read_never_confirms_it(api, names_room):
    hidden = post(api, "chat/ops", {"text": "Between Ana and Ops"})
    own = post(api, "chat/ops", {"text": "Hello"}, "cara-test")
    body = {"to": "bot:ops", "text": "Hi", "in_reply_to": hidden["id"]}
    if names_room:
        body["conversation_id"] = own["conversation_id"]
    error = post(api, "messages", body, "cara-test", expected=404)["error"]
    assert (error["code"], error["detail"]) == ("not_found", "Conversation not found")

    if not names_room:
        with api.app.state.store.transaction() as c:
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at) "
                "VALUES('roomless-reply-1',NULL,'human:ana','bot:ops','chat','orphan','{}',?)",
                (H.now(),),
            )
        roomless = post(
            api,
            "messages",
            {"to": "bot:ops", "text": "Hi", "in_reply_to": "roomless-reply-1"},
            "ben-test",
            expected=404,
        )["error"]
        assert (roomless["code"], roomless["detail"]) == ("not_found", "Conversation not found")


@pytest.fixture
def task_reads(monkeypatch):
    """The (file, function) of every caller that reads a task with its tags, and of every one that reads it without."""
    readers = {"task": set(), "task_untagged": set()}

    def watch(name):
        original, seen = getattr(H, name), readers[name]

        def recorded(*args, **kwargs):
            caller = sys._getframe(1).f_code
            seen.add((Path(caller.co_filename).name, caller.co_name))
            return original(*args, **kwargs)

        monkeypatch.setattr(H, name, recorded)

    for name in readers:
        watch(name)
    return readers


def tagged_by_send(task_reads):
    return {who for who in task_reads["task"] if who[0] in ("recipients.py", "thread_api.py")}


def test_a_message_on_a_tasks_thread_checks_its_task_without_tags(api, task_reads):
    task = post(api, "tasks", {"owner": "ops", "title": "Launch note", "body": "Write it."}, "ben-test")
    hidden = post(api, "tasks", {"owner": "ops", "title": "Payroll", "body": "Check it.", "private": True}, "ben-test")
    for reads in task_reads.values():
        reads.clear()

    def send(row, token, expected=200):
        body = {"to": "bot:finance", "text": "Check the totals.", "conversation_id": row["conversation_id"]}
        return post(api, "messages", body, token, expected=expected)

    sent = send(task, "ben-test")
    assert sent["conversation_id"] == task["conversation_id"]
    with api.app.state.store.read() as c:
        assert H.message(c, sent["id"])["session_agent_id"] == "bot:finance"
    # Finance reads the open task and not the private one; Cara reads the open task and may not direct it.
    assert send(hidden, "ben-test", expected=403)["error"]["detail"] == "Recipient is not a conversation participant"
    assert send(task, "cara-test", expected=403)["error"]["code"] == "delivery"
    assert tagged_by_send(task_reads) == set()
    assert {("recipients.py", "require_recipient"), ("thread_api.py", "_task_session")} <= task_reads["task_untagged"]


def test_a_bots_deferred_message_names_its_task_without_reading_tags(api, task_reads):
    as_bot(api, "ops", "ops-test")
    task = post(api, "tasks", {"owner": "ops", "title": "Launch note", "body": "Write it."})
    for reads in task_reads.values():
        reads.clear()
    body = {"to": "bot:finance", "text": "The totals moved.", "delivery": "defer", "refs": {"task": task["id"]}}
    sent = post(api, "messages", body, "ops-test")
    with api.app.state.store.read() as c:
        note = c.execute("SELECT body FROM notes WHERE message_id=?", (sent["id"],)).fetchone()["body"]
    assert f"on task {task['title']} ({task['id']})" in note
    assert tagged_by_send(task_reads) == set()
    assert ("thread_api.py", "send") in task_reads["task_untagged"]


def test_a_chat_goal_and_attachments_are_stored_in_one_write(api):
    _, attempt = turn(api)
    made = publish(api, attempt)
    assert made.status_code == 200, made.text
    fid, room = made.json()["file"]["id"], attempt["message"]["conversation_id"]

    def send(**body):
        body = {"to": "bot:ops", "text": "See this.", "conversation_id": room, **body}
        response, statements = traced(api, lambda: api.post("/api/v2/messages", json=body, headers=headers("ben-test")))
        assert response.status_code == 200, response.text
        sent = response.json()
        with api.app.state.store.read() as c:
            stored = H.message(c, sent["id"])["refs"]
        # SQLite's trace repeats a statement for each step of its triggers. Two writes would differ in what they store.
        writes = {s for s in statements if s.startswith("UPDATE messages SET refs=") and sent["id"] in s}
        return sent, stored, len(writes)

    sent, stored, writes = send(attachments=[f"{fid}@1"])
    assert writes == 1 and "goal_context" not in stored
    alone = stored["attachments"]
    assert [a["ref"] for a in alone] == [f"{fid}@1"]

    at = H.now()
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO chat_goals(id,conversation_id,bot,objective,status,set_by,set_at,updated_at) "
            "VALUES('goal-1',?,'ops','Ship the note','active','human:ben',?,?)",
            (room, at, at),
        )
    goal = {"id": "goal-1", "updated_at": at}

    # `delivery` is a mark the send itself stored: both additions go beside it.
    sent, stored, writes = send(attachments=[f"{fid}@1"], delivery="queue")
    assert writes == 1
    assert (stored["goal_context"], stored["attachments"], stored["delivery"]) == (goal, alone, "queue")
    assert sent["refs"]["goal_context"] == goal
    assert [a["ref"] for a in sent["refs"]["attachments"]] == [v["ref"] for v in sent["visuals"]] == [f"{fid}@1"]

    sent, stored, writes = send()
    assert writes == 1
    assert sent["refs"]["goal_context"] == stored["goal_context"] == goal
    assert "attachments" not in stored and "visuals" not in sent
