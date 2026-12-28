"""A bot's turn in a native thread, from the claim to the reply (docs/dev/threads-contract.md sections 4.4, 8, 11).

A mention in a thread starts the bot's run through a carrier, a Tico notice that names the message it carries; the
turn answers that message, in its thread (a sub-thread included), as the bot under its turn's grant. The claim names
the thread's root and audience class, which key the runner's session; the runner sends back the sub-thread's parent
from the claim, and the reply stays in that sub-thread. A runner claims and completes turns over the attempt endpoints, as runner-rs does.
"""

import pytest

from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend import execution, org_rule_check, threads
from backend.store import H
from backend.tests.helpers.api import assign, claim, post, ready, runner  # noqa: F401  (the api fixture)
from backend.tests.helpers.threads_runner import make_thread, say, write


def bot_runner(api, bot="cpo"):
    r = runner(api)
    assign(api, r, bot)
    ready(api, r, [bot])
    return r


def finish(api, r, attempt, text, **extra):
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "local-thread"}, token=r["token"])
    event = {"events": [{"seq": 1, "kind": "message", "payload": {"text": text, "final": True}}]}
    post(api, f"attempts/{aid}/events", event, token=r["token"])
    return post(
        api,
        f"attempts/{aid}/complete",
        {"outcome": "completed", "text": text, "last_seq": 1, **extra},
        token=r["token"],
    )


def rows(api, sql, args=()):
    with api.app.state.store.read() as c:
        return [dict(row) for row in c.execute(sql, args)]


def replies(api, bot="cpo"):
    return rows(
        api,
        "SELECT id, conversation_id, recipient_id, in_reply_to, body FROM messages WHERE sender_id=? ORDER BY rowid",
        ("bot:" + bot,),
    )


@pytest.mark.parametrize("echo", [True, False], ids=["runner-names-parent", "older-runner"])
def test_a_mention_in_a_sub_thread_is_answered_in_that_sub_thread_to_the_asker(api, echo):
    r = bot_runner(api)
    tid = make_thread(api, title="Launch", members=["bot:cpo"])
    parent = say(api, tid, "Kickoff notes")
    asked = say(api, tid, "@cpo list the risks", parent=parent["id"])
    sub = asked["conversation_id"]
    assert sub != tid
    attempt = claim(api, r, "cpo")
    assert attempt is not None, "a mention in a sub-thread starts the bot's run"
    assert (attempt["message"]["refs"] or {}).get("carries") == asked["id"], "the run starts from the carrier"
    assert attempt["conversation"]["root_id"] == tid and attempt["conversation"]["audience_class"] == "private"
    # The Rust runner sends back the sub-thread's parent from the claim (reply_parent); an older one sends nothing.
    named = attempt["conversation"].get("parent_message_id")
    assert named == parent["id"]
    finish(api, r, attempt, "Risks: pricing, timing", **({"parent_message_id": named} if echo else {}))
    [reply] = replies(api)
    assert reply["conversation_id"] == sub, "the answer lands in the sub-thread that asked, never the root"
    assert reply["recipient_id"] == "human:ana" and reply["in_reply_to"] == asked["id"]


def test_exhausted_start_retries_reply_to_the_person_whose_message_was_carried(api, monkeypatch):
    monkeypatch.setattr(execution, "PRE_START_TRIES", 1)
    machine = bot_runner(api)
    tid = make_thread(api, title="Launch", members=["bot:cpo"])
    parent = say(api, tid, "Kickoff notes")
    asked = say(api, tid, "@cpo list the risks", parent=parent["id"])
    attempt = claim(api, machine, "cpo")
    assert attempt["message"]["refs"]["carries"] == asked["id"]
    result = post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "interrupted", "last_seq": 0},
        machine["token"],
    )
    assert result["job_state"] == "failed"
    [notice] = replies(api)
    assert notice["conversation_id"] == asked["conversation_id"]
    assert notice["recipient_id"] == "human:ana"
    assert notice["in_reply_to"] == asked["id"]


def test_a_carrier_turns_reply_is_withheld_when_the_bot_can_no_longer_post_there(api):
    r = bot_runner(api)
    tid = make_thread(api, title="Board prep", members=["bot:cpo"])
    say(api, tid, "@cpo draft the board note")
    attempt = claim(api, r, "cpo")
    assert attempt is not None
    with api.app.state.store.transaction() as c:  # archived mid-turn: nobody posts in it any more
        c.execute("UPDATE conversations SET archived_at=? WHERE id=?", (H.now(), tid))
    finish(api, r, attempt, "Here is the note")
    assert replies(api) == [], "the write door refuses the reply; nothing is posted"
    [run] = rows(api, "SELECT state, final_text FROM attempts WHERE id=?", (attempt["id"],))
    assert run == {"state": "completed", "final_text": "Here is the note"}, "the run itself is still done"
    assert rows(api, "SELECT 1 FROM events WHERE action='reply.withheld' AND target=?", (attempt["id"],))


def test_a_carried_message_taken_back_mid_turn_gets_no_reply(api):
    r = bot_runner(api)
    tid = make_thread(api, title="Pricing", members=["bot:cpo"])
    asked = say(api, tid, "@cpo check the tiers")
    attempt = claim(api, r, "cpo")
    assert attempt is not None
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (H.now(), asked["id"]))
    finish(api, r, attempt, "Tiers look fine")
    assert replies(api) == []


def test_a_carrier_turns_reply_is_rule_checked_as_going_to_the_carried_sender(api, monkeypatch):
    r = bot_runner(api)
    tid = make_thread(api, title="Launch", members=["bot:cpo"])
    say(api, tid, "@cpo what is left?")
    attempt = claim(api, r, "cpo")
    checked = []
    monkeypatch.setattr(org_rule_check.R, "any_active", lambda c: True)
    monkeypatch.setattr(
        org_rule_check,
        "preflight",
        lambda store, judge, who, operation, text, recipients, **kw: checked.append(recipients),
    )
    finish(api, r, attempt, "Two items")
    assert checked == [["human:ana"]], "a carrier reply is never posted unchecked"


def test_only_the_tico_notice_is_a_carrier():
    msg = {"id": "m1", "conversation_id": "t1", "from_actor": "human:ana", "refs": {"carries": "m0"}}
    assert execution.reply_source(None, msg) is msg, "a carries ref on a person's message is ignored"


def test_a_sub_thread_turn_carries_its_roots_session_epoch(api):
    # The sub-thread continues the root's session, so a Clear on the root (its epoch) must start that session anew
    # whichever of its threads the next turn comes from.
    r = bot_runner(api)
    tid = make_thread(api, title="Launch", members=["bot:cpo"])
    parent = say(api, tid, "Kickoff notes")
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO session_epochs VALUES(?,1,?)", (tid, H.now()))
    say(api, tid, "@cpo list the risks", parent=parent["id"])
    attempt = claim(api, r, "cpo")
    assert attempt["conversation"]["id"] != tid and attempt["conversation"]["root_id"] == tid
    assert attempt["session_epoch"] == 1
