"""The Assistant works with its person's rights, so its replies can link tasks only the person reads. Its next turn in
that person's Assistant room is claimed with the person's rights too: before, the claim was checked as the Assistant bot
and refused (403) on every retry, so the chat stopped answering (TIDY, Nov 18). The claim's history is built as the run
reads (rooms.run_scope), so its check and its idempotent replay read the same way: a message the person sent with their
personal token or in a sub-thread of their room, and a turn woken by anyone else there (a customer, v0.6.451)."""

import json

import pytest

from backend import hubdb as H
from backend import rooms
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
    """A customer's stop: `tico assistant send` writes refs.via "token", and every claim retry was refused."""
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
        attempt = {**first, "bot_id": "assistant"}
        for payload in ({"attempt_id": first["id"], "task_id": hidden}, {"attempt": attempt, "task_id": hidden}):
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


def private_task(api, reader):
    with api.app.state.store.transaction() as c:
        tid = H.task_create(c, "bot:ops", "Send an email", "To the landlord.", "bot:ops", private=True)["id"]
        c.execute("UPDATE tasks SET readers=? WHERE id=?", (json.dumps([reader]), tid))
    return tid


def answered(api, machine, attempt, text):
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "turn-" + attempt["id"]}, token=machine["token"])
    done = {"outcome": "completed", "last_seq": 0, "text": text}
    return post(api, f"attempts/{attempt['id']}/complete", done, token=machine["token"])["message"]


OPEN_HOLD = "kind='claim_error' AND holdable_id=? AND released_at IS NULL"


def leased(api):
    with api.app.state.store.read() as c:
        return c.execute("SELECT count(*) FROM attempts WHERE state IN ('leased','running')").fetchone()[0]


def test_a_claim_refused_for_privacy_commits_no_lease_and_holds_its_job_with_the_reason(api):
    """The ghost lease: the claim's answer was checked after its lease committed, so the computer got a 403, never
    learned the run and the lease lapsed 90 s later as "Runner lease expired". Now nothing is leased, the job waits on
    its claim hold with the real reason, and the computer is told to wait."""
    machine, first = assistant_turn(api, "ben-test", "Hello")
    answered(api, machine, first, "Hi")
    hidden = private_task(api, "human:ben")
    say(api, f"Look at [Send an email](#/task/{hidden})", "ben-test")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET readers=? WHERE id=?", (json.dumps(["human:ana"]), hidden))
    answer = post(api, "jobs/claim", {}, token=machine["token"])
    assert answer["attempt"] is None
    assert answer["waiting"].startswith("privacy: ")
    assert leased(api) == 0
    with api.app.state.store.read() as c:
        job = c.execute(
            "SELECT id,state,attempt_id FROM jobs WHERE id<>? ORDER BY created_at DESC LIMIT 1", (first["job_id"],)
        ).fetchone()
        assert job["state"] == "queued" and job["attempt_id"] is None
        hold = c.execute(f"SELECT details FROM holds WHERE {OPEN_HOLD}", (job["id"],)).fetchone()
        assert json.loads(hold["details"])["error"] == answer["waiting"]
        # The run's own record says why, not that a plan's sign-in was missing.
        said = c.execute("SELECT final_text FROM attempts WHERE job_id=?", (job["id"],)).fetchone()[0]
        assert "privacy: " + said == answer["waiting"]
    assert post(api, "jobs/claim", {}, token=machine["token"])["attempt"] is None
    assert leased(api) == 0
    # Its wait ends and it is refused again: the count goes on from the last try, so the waits get longer.
    for tries in (2, 3):
        with api.app.state.store.transaction() as c:
            c.execute(f"UPDATE holds SET until_at=? WHERE {OPEN_HOLD}", (H.now(), job["id"]))
        assert post(api, "jobs/claim", {}, token=machine["token"])["waiting"] == answer["waiting"]
        with api.app.state.store.read() as c:
            assert [r[0] for r in c.execute(f"SELECT streak FROM holds WHERE {OPEN_HOLD}", (job["id"],))] == [tries]


def test_a_message_the_run_no_longer_reads_is_left_out_of_the_rooms_history(api):
    """Fail-soft history: an older reply linking a task the person has since lost no longer refuses every later claim
    of their room; it is only left out of what the run is handed."""
    machine, first = assistant_turn(api, "ben-test", "Is my email working?")
    tid = private_task(api, "human:ben")
    stale = answered(api, machine, first, f"Two replies wait: [Send an email](#/task/{tid})")["id"]
    say(api, "Anything else?", "ben-test")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET readers=? WHERE id=?", (json.dumps(["human:ana"]), tid))
    claimed = claimed_twice(api, machine)
    assert claimed["history"]
    assert stale not in {item["id"] for item in claimed["history"]}


def scope(api, attempt):
    with api.app.state.store.read() as c:
        return rooms.run_scope(c, attempt["id"])


@pytest.mark.parametrize(
    ("change", "person"),
    [
        ({}, "human:ana"),
        ({"refs": {"assistant": True, "via": "token"}}, "human:ana"),
        ({"refs": {"assistant": True, "via": "assistant"}}, ""),
        ({"refs": {"assistant": True, "via": "botops"}}, ""),
        ({"refs": {}}, ""),
        ({"sender_id": "human:ben"}, ""),
        ({"sender_id": H.TICO_ACTOR}, ""),
        ({"recipient_id": "bot:ops"}, ""),
        ({"deleted_at": "2026-01-01T00:00:00Z"}, ""),
    ],
)
def test_one_rule_names_whose_own_turn_a_message_is(api, change, person):
    """rooms.assistant_turn_person is the one rule the claim's check (task_privacy.assistant_room_actor), the run's
    reads (rooms.run_scope) and the run's own calls (auth.assistant_principal) take."""
    say(api, "Hello", "ana-test")
    with api.app.state.store.read() as c:
        sent = {**message(ana_room(api)), **change}
        assert rooms.assistant_turn_person(c, sent, "bot:assistant") == person
        assert task_privacy.assistant_room_actor(c, "bot:assistant", sent) == (person or "bot:assistant")


def test_no_ones_turn_once_the_room_is_closed_or_its_person_may_not_sign_in(api):
    machine, first = assistant_turn(api, "ana-test", "Hello")
    sent = message(ana_room(api))
    assert scope(api, first) == ("person", "human:ana")
    sign_in_off(api, "ana")
    with api.app.state.store.read() as c:
        assert rooms.assistant_turn_person(c, sent, "bot:assistant") == ""
    assert scope(api, first) == ("gone", "")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET closed_at=? WHERE id=?", (H.now(), ana_room(api)))
        assert rooms.assistant_root(c, ana_room(api)) is None
    assert scope(api, first) == ("", "")


def wake(api, machine, room, sender):
    with api.app.state.store.transaction() as c:
        note = H.say(c, sender, "bot:assistant", "A reminder", room)
        c.execute(
            "INSERT INTO jobs(id,message_id,bot_id,created_at) VALUES(?,?,?,?)",
            (note["id"], note["id"], "assistant", H.now()),
        )
    return claimed_twice(api, machine)


@pytest.mark.parametrize("sender", [H.TICO_ACTOR, "bot:ops"])
def test_a_turn_woken_by_no_person_in_the_room_reads_as_its_person(api, sender):
    """A morning brief, a notice or another bot's wake in the person's room: not their own message, so the Assistant
    bot is checked for it, yet the run reads as the room's person (run_scope) and its claim is handed out."""
    machine, _, room = linked(api)
    claimed = wake(api, machine, room, sender)
    assert scope(api, claimed) == ("person", "human:ana")


def test_a_voice_call_pinned_to_someone_gone_reads_nothing(api):
    """A voice session pinned to its person at its claim (pin_call_lease) reads nothing once they may not sign in."""
    machine, first = assistant_turn(api, "ana-test", "Hello")
    with api.app.state.store.transaction() as c:
        H.event(c, H.TICO_ACTOR, rooms.CALL_LEASE, first["id"], {"person": "human:ben"})
    assert scope(api, first) == ("person", "human:ana")
    sign_in_off(api, "ben")
    assert scope(api, first) == ("gone", "")


def test_a_run_is_refused_to_a_computer_that_no_longer_hosts_its_bot(api):
    machine, first = assistant_turn(api, "ana-test", "Hello")
    runner = Identity("runner:" + machine["runner_id"], "runner", runner_id=machine["runner_id"])
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot='assistant' AND runner_id=?", (machine["runner_id"],))
        with pytest.raises(Problem) as refused:
            task_privacy.require_payload(c, runner, {"attempt": first})
    assert refused.value.status == 403 and "no longer assigned" in refused.value.detail
