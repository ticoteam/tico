"""Tico itself posts a mail setup's Confirm card, in the write that prepares the setup (mail_setup.post_cards): one to
each person who must confirm a part, in their private chat with Agent Ops, or nothing is prepared. Synthetic accounts
only (backend/tests/helpers/api_app.py: Ana the owner, Ben an admin, Cara a person; bot `ops` plays Outreach)."""

import json
import sqlite3

import pytest

from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.mail_setup import ANA, OUTREACH, SHARED, bot_owner, confirm, mailbox, prepared
from backend.tests.helpers.member_bots import agent_ops, finish, turn  # noqa: F401  (fixture)

CARAS = "cara@acme.example"
WHOLE = {"mailbox": ANA, "access": "read_write", "policy": OUTREACH}


def cards(api, sid):
    """{person: [message]} of every message that shows this setup's card, whoever sent it."""
    out: dict = {}
    with api.app.state.store.read() as c:
        for r in c.execute(
            "SELECT * FROM messages m WHERE deleted_at IS NULL AND EXISTS "
            "(SELECT 1 FROM json_each(m.refs,'$.shows') WHERE value=?) ORDER BY created_at",
            ("mail_setup:" + sid,),
        ):
            out.setdefault(r["recipient_id"], []).append(dict(r))
    return out


def prepare(api, agent_ops, body, person="ana-test", text="Set up ops"):
    """The prepare call itself, as Agent Ops in its turn for `person`: its answer, refused or not."""
    lent = turn(api, agent_ops, person=person, text=text)
    res = act(api, lent, "POST", "bots/ops/mail-setups", body)
    finish(api, agent_ops, lent)
    return res


def test_tico_posts_the_card_where_the_owner_and_agent_ops_talk_and_it_reaches_their_inbox(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    found = cards(api, setup["id"])
    assert list(found) == ["human:ana"] and len(found["human:ana"]) == 1
    card = found["human:ana"][0]
    assert card["sender_id"] == "keeper"
    # The chat Agent Ops's page opens for her, read by her alone.
    room = get(api, "threads/dm?with=bot:botops", "ana-test")
    assert card["conversation_id"] == room["id"]
    assert api.get(f"/api/v2/threads/{room['id']}", headers=headers("ben-test")).status_code == 404
    assert get(api, f"threads/{room['id']}/timeline?flat=1", "ana-test")["messages"][-1]["id"] == card["id"]
    waiting = get(api, "inbox", "ana-test")["items"]
    assert [(i["thread_id"], i["section"], i["sender"]) for i in waiting] == [(room["id"], "main", "keeper")]
    # It gives Agent Ops no run.
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM jobs WHERE message_id=?", (card["id"],)).fetchone()


def test_each_person_who_must_confirm_a_part_gets_one(api, agent_ops):
    """Cara's own mailbox, and looser sending on a bot she does not manage: her part and an admin's. Ana asked and holds
    the sending part, so she is that admin."""
    mailbox(api, CARAS, person="cara")
    setup = prepared(api, agent_ops, {**WHOLE, "mailbox": CARAS})
    assert {who: len(rows) for who, rows in cards(api, setup["id"]).items()} == {"human:ana": 1, "human:cara": 1}


def test_a_part_the_asker_does_not_hold_goes_to_everyone_who_does(api, agent_ops):
    """Cara asks for looser sending on a shared inbox: only an admin may confirm either part, so both admins are asked
    and Cara, who may confirm nothing, is not."""
    mailbox(api, SHARED)
    bot_owner(api, "cara")
    setup = prepared(api, agent_ops, {**WHOLE, "mailbox": SHARED}, person="cara-test")
    assert sorted(cards(api, setup["id"])) == ["human:ana", "human:ben"]


def test_a_setup_nobody_can_be_asked_about_is_not_prepared(api, agent_ops):
    """The mailbox's own person cannot sign in to confirm it, so there is nobody to post to: refused, nothing saved."""
    mailbox(api, "dee@acme.example", person="dee")
    res = prepare(api, agent_ops, {"mailbox": "dee@acme.example", "access": "read"})
    assert (res.status_code, res.json()["error"]["code"]) == (409, "nobody_to_confirm")
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM mail_setups").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM audit_log WHERE object LIKE 'mail_setup:%'").fetchone()[0] == 0


def test_a_card_that_cannot_be_posted_leaves_the_waiting_setup_standing(api, agent_ops):
    """The chat takes no writes (the messages table refuses them): the new setup is not saved, and the one it would
    have replaced still waits."""
    mailbox(api)
    first = prepared(api, agent_ops)
    lent = turn(api, agent_ops, person="ana-test", text="Now 10 a day")
    with api.app.state.store.transaction() as c:
        c.execute(
            "CREATE TRIGGER no_cards BEFORE INSERT ON messages WHEN NEW.sender_id='keeper' "
            "BEGIN SELECT RAISE(ABORT,'no writes'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="no writes"):
        act(api, lent, "POST", "bots/ops/mail-setups", {**WHOLE, "policy": {"daily_cap": 10}})
    with api.app.state.store.read() as c:
        assert [tuple(r) for r in c.execute("SELECT id, state FROM mail_setups")] == [(first["id"], "proposed")]


def test_agent_ops_attaching_the_card_too_leaves_the_owner_one(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    lent = turn(api, agent_ops, person="ana-test", text="Show me the card")
    body = {"to": "human:ana", "text": "It waits above.", "refs": {"shows": ["mail_setup:" + setup["id"]]}}
    sent = act(api, lent, "POST", "messages", body, ref="")
    finish(api, agent_ops, lent)
    assert sent.status_code == 200, sent.text
    assert "shows" not in sent.json()["refs"]
    assert {who: len(rows) for who, rows in cards(api, setup["id"]).items()} == {"human:ana": 1}


def test_someone_without_a_card_may_still_be_shown_it(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    shows = {"shows": ["mail_setup:" + setup["id"]]}
    sent = post(api, "messages", {"to": "human:ben", "text": "Could you look?", "refs": shows}, "ana-test")
    assert sent["refs"]["shows"] == shows["shows"]


def test_a_repeated_prepare_answers_the_waiting_setup_and_posts_nothing_more(api, agent_ops):
    mailbox(api)
    first = prepared(api, agent_ops)
    again = prepare(api, agent_ops, WHOLE, text="Again, please").json()
    assert again["id"] == first["id"] and again["state"] == "proposed"
    assert len(cards(api, first["id"])["human:ana"]) == 1
    other = prepare(api, agent_ops, {**WHOLE, "policy": {"daily_cap": 10}}, text="10 a day").json()
    assert other["id"] != first["id"]
    assert get(api, f"mail-setups/{first['id']}", "ana-test")["state"] == "voided"


def test_the_posted_words_say_nothing_of_the_setup(api, agent_ops):
    """The message goes to notifications and search as text: the bot, the mailbox and the values are on the card
    alone, which reads the setup with its reader's own rights."""
    mailbox(api)
    setup = prepared(api, agent_ops)
    said = cards(api, setup["id"])["human:ana"][0]["body"].lower()
    assert said and not any(word in said for word in ("ana@", "acme", "ops", "read", "20"))
    refused = api.get(f"/api/v2/mail-setups/{setup['id']}", headers=headers("cara-test"))
    missing = api.get("/api/v2/mail-setups/no-such-setup", headers=headers("cara-test"))
    assert refused.status_code == missing.status_code == 404
    assert refused.json()["error"]["detail"] == missing.json()["error"]["detail"]


def test_a_reader_is_told_which_buttons_are_theirs(api, agent_ops):
    """Ana holds the sending part, Cara the mailbox's: each may confirm until they have. Ben, an admin who reads it but
    holds only what Ana already confirmed, may not."""
    mailbox(api, CARAS, person="cara")
    sid = prepared(api, agent_ops, {**WHOLE, "mailbox": CARAS})["id"]

    def mine(token):
        seen = get(api, f"mail-setups/{sid}", token)
        return seen["may_confirm"], seen["may_decline"]

    assert mine("ana-test") == mine("cara-test") == mine("ben-test") == (True, True)
    assert confirm(api, get(api, f"mail-setups/{sid}", "ana-test")).status_code == 200
    assert mine("ana-test") == mine("ben-test") == (False, True)
    assert mine("cara-test") == (True, True)
    assert confirm(api, get(api, f"mail-setups/{sid}", "cara-test"), "cara-test").json()["may_confirm"] is False
    assert mine("cara-test") == (False, False)
