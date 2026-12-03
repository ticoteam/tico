"""The Assistant works with its person's rights, so its replies can link tasks only the person reads. Its next turn in
that person's Assistant room is claimed with the person's rights too: before, the claim was checked as the Assistant bot
and refused (403) on every retry, so the chat stopped answering (TIDY, Nov 18). The claim's history is built as the run
reads (rooms.run_scope), so its check and its idempotent replay read the same way: a message the person sent with their
personal token or in a sub-thread of their room, and a turn woken by anyone else there (HotMic, v0.6.451)."""

import json

import pytest

from backend import hubdb as H
from backend import task_privacy
from backend.auth import Identity
from backend.store import Problem
from backend.tests.helpers.api import post
from backend.tests.helpers.assistant import assistant_turn, say, turn_message


def private_task_only_ana_reads(api):
    with api.app.state.store.transaction() as c:
        tid = H.task_create(c, "bot:ops", "Send an email", "To the landlord.", "bot:ops", private=True)["id"]
        c.execute("UPDATE tasks SET readers=? WHERE id=?", (json.dumps(["human:ana"]), tid))
    with api.app.state.store.read() as c:
        assert task_privacy.readable(c, "human:ana", {tid})
        assert not task_privacy.readable(c, "human:ben", {tid})
        assert not task_privacy.readable(c, "bot:assistant", {tid})
    return tid


def linked(api, parent=False):
    """Ana's first turn, answered with a link to a task only she reads; with `parent`, the answer opens a sub-thread
    under her message. Returns (machine, task id, the room the answer landed in)."""
    machine, first = assistant_turn(api, "ana-test", "Is my email working?")
    tid = private_task_only_ana_reads(api)
    post(api, f"attempts/{first['id']}/started", {"thread_id": "turn-1"}, token=machine["token"])
    done = {"outcome": "completed", "last_seq": 0, "text": f"Two replies wait for you: [Send an email](#/task/{tid})"}
    if parent:
        done["parent_message_id"] = turn_message(api, first)
    answer = post(api, f"attempts/{first['id']}/complete", done, token=machine["token"])["message"]
    return machine, tid, answer["conversation_id"]


def claimed_twice(api, machine):
    """The next claim, and its replay under the same key (a computer retries a lost answer with it)."""
    claimed = post(api, "jobs/claim", {}, token=machine["token"], key="claim:second")["attempt"]
    assert claimed is not None
    again = post(api, "jobs/claim", {}, token=machine["token"], key="claim:second")["attempt"]
    assert again["id"] == claimed["id"]
    return claimed


def token_identity(api):
    api.app.state.auth.settings.test_identities["ana-token"] = Identity(
        "human:ana", "owner", "ana@acme.example", via_token=True
    )
    return "ana-token"


def sign_in_off(api, person):
    with api.app.state.store.transaction() as c:
        doc = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
        for entry in doc["people"]:
            if entry.get("id") == person:
                entry["sign_in"] = False
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (json.dumps(doc),))


def ana_room(api):
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT id FROM conversations WHERE scope='personal' AND room_key='assistant' AND owner_id='human:ana'"
        ).fetchone()[0]


def test_next_assistant_turn_is_claimed_after_a_reply_links_a_task_only_the_person_reads(api):
    machine, _, _ = linked(api)
    say(api, "Does anything need fixing?", "ana-test")
    claimed_twice(api, machine)


def test_a_message_sent_with_the_persons_token_is_claimed_and_replayed(api):
    """The HotMic stop: `tico assistant send` writes refs.via "token", and every claim retry was refused."""
    machine, _, _ = linked(api)
    say(api, "Does anything need fixing?", token_identity(api))
    claimed = claimed_twice(api, machine)
    with api.app.state.store.read() as c:
        message = H.message(c, turn_message(api, claimed))
        assert message["refs"]["via"] == "token"
        assert task_privacy.assistant_room_actor(c, "bot:assistant", message) == "human:ana"


def test_a_token_message_that_links_the_private_task_itself_is_handed_out(api):
    """The hand-out check (execution.refuse_unreadable) reads the run's own message as it did: no refusal for a link
    the person wrote to a task they read."""
    machine, tid, _ = linked(api)
    say(api, f"Look at [Send an email](#/task/{tid})", token_identity(api))
    claimed_twice(api, machine)


def test_a_message_in_a_sub_thread_of_the_persons_room_is_claimed_and_replayed(api):
    machine, _, sub = linked(api, parent=True)
    with api.app.state.store.transaction() as c:
        assert H.conversation(c, sub)["root_id"] == ana_room(api) != sub
        H.say(c, "human:ana", "bot:assistant", "And then?", sub, refs={"assistant": True})
    claimed_twice(api, machine)


def test_a_turn_someone_else_wakes_in_the_persons_room_is_claimed_and_replayed(api):
    """A wake the person did not send there (a voice call pinned to them, a notice) reads as the run does."""
    machine, _, room = linked(api)
    with api.app.state.store.transaction() as c:
        note = H.say(c, H.TICO_ACTOR, "bot:assistant", "A reminder", room)
        c.execute(
            "INSERT INTO jobs(id,message_id,bot_id,created_at) VALUES(?,?,?,?)",
            (note["id"], note["id"], "assistant", H.now()),
        )
    claimed = claimed_twice(api, machine)
    with api.app.state.store.read() as c:
        assert task_privacy.assistant_room_actor(c, "bot:assistant", H.message(c, note["id"])) == "bot:assistant"
        assert H.read_as(c, H.run_principal("bot:assistant", claimed["id"])) == "human:ana"


def test_a_replayed_claim_is_refused_once_the_person_may_no_longer_sign_in(api):
    machine, _, _ = linked(api)
    say(api, "Does anything need fixing?", token_identity(api))
    claimed_twice(api, machine)
    sign_in_off(api, "ana")
    post(api, "jobs/claim", {}, token=machine["token"], key="claim:second", expected=403)


def test_a_task_the_person_cannot_read_is_still_refused_on_their_turn(api):
    machine, first = assistant_turn(api, "ben-test", "Is my email working?")
    hidden = private_task_only_ana_reads(api)
    runner = Identity("runner:" + machine["runner_id"], "runner", runner_id=machine["runner_id"])
    bot = Identity("bot:assistant", "bot", attempt_id=first["id"])
    with api.app.state.store.read() as c:
        assert task_privacy.attempt_reader(c, bot, first["id"]) == "human:ben"
        for payload in ({"attempt_id": first["id"], "task_id": hidden}, {"attempt": first, "task_id": hidden}):
            with pytest.raises(Problem) as refused:
                task_privacy.require_payload(c, runner, payload)
            assert refused.value.status == 403


def message(room, sender="human:ana", **refs):
    return {
        "conversation_id": room,
        "sender_id": sender,
        "recipient_id": "bot:assistant",
        "refs": {"assistant": True, **refs},
    }


@pytest.mark.parametrize("via", ["assistant", "botops", "slack"])
def test_a_message_written_for_the_person_is_read_as_the_assistant_bot(api, via):
    say(api, "Hello", "ana-test")
    with api.app.state.store.read() as c:
        assert task_privacy.assistant_room_actor(c, "bot:assistant", message(ana_room(api), via=via)) == "bot:assistant"
        assert task_privacy.assistant_room_actor(c, "bot:assistant", message(ana_room(api), via="token")) == "human:ana"


def test_another_persons_message_is_still_read_as_the_assistant_bot(api):
    say(api, "Hello", "ana-test")
    with api.app.state.store.read() as c:
        loose = {"recipient_id": "bot:assistant", "sender_id": "human:ben", "refs": {"assistant": True}}
        assert task_privacy.assistant_room_actor(c, "bot:assistant", loose) == "bot:assistant"
        inside = message(ana_room(api), sender="human:ben")
        assert task_privacy.assistant_room_actor(c, "bot:assistant", inside) == "bot:assistant"


def test_a_closed_sub_thread_is_no_ones_chat(api):
    _, _, sub = linked(api, parent=True)
    with api.app.state.store.transaction() as c:
        assert task_privacy.assistant_room_actor(c, "bot:assistant", message(sub)) == "human:ana"
        c.execute("UPDATE conversations SET closed_at=? WHERE id=?", (H.now(), sub))
        assert task_privacy.assistant_room_actor(c, "bot:assistant", message(sub)) == "bot:assistant"


def test_a_make_page_request_lends_the_persons_rights_only_by_their_own_hand(api):
    say(api, "Hello", "ana-test")
    page = {"task": "t1"}
    with api.app.state.store.read() as c:
        room = ana_room(api)
        assert task_privacy.make_page_actor(c, "bot:assistant", message(room, make_page=page)) == "human:ana"
        for via in ("token", "assistant"):
            asked = message(room, make_page=page, via=via)
            assert task_privacy.make_page_actor(c, "bot:assistant", asked) == "bot:assistant"
