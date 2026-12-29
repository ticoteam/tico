"""A message a person sends with their own personal token (refs.via "token": the `tico` CLI, MCP, a desktop script) is
their own words, as one typed in Tico is: it was refused as if the Assistant had written it, so a CLI request to Agent
Ops or to their Assistant lent nothing. Any other via (the Assistant, Agent Ops, the Tools Owner) is a bot writing in
their name and still lends nothing, so no bot instructs itself. A typed request also lends its words to the turn it
started however long that turn waited in the queue (it was refused after 30 minutes)."""

from types import SimpleNamespace

import pytest

from backend import assistant
from backend import bot_settings as BS
from backend.auth import Identity
from backend.message_via import is_delegated
from backend.store import H, Problem
from backend.tests.helpers import chat_goals
from backend.tests.helpers import credentials as creds
from backend.tests.helpers.api import assign, claim, headers, post, ready, runner
from backend.tests.helpers.assistant import assistant_turn, turn_message

DELEGATED = ["assistant", "botops", "tools-owner"]


@pytest.mark.parametrize(
    ("refs", "delegated"),
    [
        ({}, False),
        ({"via": ""}, False),
        ({"via": "token"}, False),
        ({"assistant": True}, False),
        ({"assistant": True, "via": "token"}, False),
        ({"via": "assistant"}, True),
        ({"via": "botops"}, True),
        ({"via": "tools-owner"}, True),
        (None, False),
    ],
)
def test_only_a_bots_via_is_delegated(refs, delegated):
    assert is_delegated(refs) is delegated


def said_as(c, via, sender, to, text, **kw):
    reset = H.VIA.set(via)
    try:
        return H.say(c, sender, to, text, kind="say", **kw)
    finally:
        H.VIA.reset(reset)


def agent_ops_turn(api, via):
    """Agent Ops's turn for Ana's message to it, the message carrying `via`."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO bots(id,slug,display_name,effort,state,created_at) "
            "VALUES('botops','botops','Agent Ops','','active',?)",
            (H.now(),),
        )
        c.execute("INSERT INTO bot_config(bot,team,owner_id) VALUES('botops',NULL,'ana')")
        BS.write(c, "botops", {"runtime": "fake", "host": "keeper"})
        msg = said_as(c, via, "human:ana", "bot:botops", "Rename the Ops bot to Operations")
    r = runner(api)
    assign(api, r, "botops")
    ready(api, r, ["botops"])
    return claim(api, r, "botops")["token"], msg


@pytest.mark.parametrize("via", ["token", *DELEGATED])
def test_agent_ops_takes_the_persons_token_message_as_their_own_and_refuses_a_bots(api, via):
    token, msg = agent_ops_turn(api, via)
    assert msg["refs"]["via"] == via
    body = {"display_name": "Operations", "expected_revision": 1, "on_behalf_of": msg["id"]}
    res = api.post("/api/v2/bots/ops/definition", json=body, headers=headers(token))
    if via == "token":
        assert res.status_code == 200, res.text
    else:
        assert res.status_code == 403 and "written by the Assistant" in res.text


def ana_turn(api, via=""):
    """Ana's Assistant turn and an Assistant-run identity for it; with `via`, her message carries that refs.via."""
    r, attempt = assistant_turn(api, "ana-test", "Archive the Ops bot")
    with api.app.state.store.transaction() as c:
        if via:
            c.execute("UPDATE messages SET refs=json_set(refs,'$.via',?) WHERE id=?", (via, turn_message(api, attempt)))
    who = SimpleNamespace(via="assistant", confirmed=False, attempt_id=attempt["id"], actor="human:ana")
    return attempt, who


def test_the_persons_token_message_lends_its_words_to_their_assistant(api):
    attempt, who = ana_turn(api, "token")
    with api.app.state.store.read() as c:
        assert assistant.instruction(c, who, "turn")["cited"] == turn_message(api, attempt)


@pytest.mark.parametrize("via", DELEGATED)
def test_a_message_a_bot_wrote_for_the_person_never_lends_their_words(api, via):
    _, who = ana_turn(api, via)
    with api.app.state.store.read() as c, pytest.raises(Problem) as refused:
        assistant.instruction(c, who, "turn")
    assert refused.value.code == "on_behalf_of"


def test_a_turn_that_waited_long_in_the_queue_still_acts_on_the_message_that_started_it(api):
    attempt, who = ana_turn(api)
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE messages SET created_at=? WHERE id=?",
            (H.shift(H.now(), seconds=-3 * 3600), turn_message(api, attempt)),
        )
    with api.app.state.store.read() as c:
        assert assistant.instruction(c, who, "turn")["cited"] == turn_message(api, attempt)
    # The same write a fresh message admits is admitted on the late turn, as the person (no card).
    res = api.post("/api/v2/bots/ops/archive", json={"expected_revision": 1}, headers=headers(attempt["token"]))
    assert res.status_code == 200, res.text


def test_a_deleted_message_lends_nothing(api):
    attempt, who = ana_turn(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (H.now(), turn_message(api, attempt)))
    with api.app.state.store.read() as c, pytest.raises(Problem):
        assistant.instruction(c, who, "turn")


def token_identity(api):
    api.app.state.auth.settings.test_identities["ana-token"] = Identity(
        "human:ana", "owner", "ana@acme.example", via_token=True
    )
    return "ana-token"


def card_for_ops_turn(api, write):
    """A bot's credential card, opened in its turn for the message `write` sent it: (status, answer)."""
    machine, _ = chat_goals.setup(api)
    creds.setup(api)
    write()
    bot = claim(api, machine)["token"]
    body = {"env": "ACME_ANALYTICS_KEY", "label": "the analytics key"}
    res = api.post("/api/v2/credential-requests", json=body, headers=headers(bot))
    return res.status_code, res.json()


def test_a_bots_credential_card_answers_the_persons_token_message(api):
    status, card = card_for_ops_turn(
        api, lambda: post(api, "chat/ops", {"text": "Connect our analytics"}, token_identity(api))
    )
    assert status == 200, card
    with api.app.state.store.read() as c:
        assert c.execute("SELECT requester FROM credential_requests").fetchone()[0] == "human:ana"


@pytest.mark.parametrize("via", DELEGATED)
def test_a_bots_credential_card_never_answers_a_message_a_bot_wrote_for_the_person(api, via):
    def write():
        with api.app.state.store.transaction() as c:
            said_as(c, via, "human:ana", "bot:ops", "Connect our analytics")

    status, refused = card_for_ops_turn(api, write)
    assert status == 409 and refused["error"]["code"] == "no_person", refused
