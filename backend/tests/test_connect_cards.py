"""Connect cards (backend/connect_cards.py): a bot puts the live Connect Google card in a person's chat
(`refs.shows: ["connect:google"]`, `tico message send ... --show connect:google`), and when that person finishes
connecting, by their own Google sign-in or as an admin by the Workspace key's first passing check, the bot hears it once,
as their next message in that chat, so it checks the connection without being asked again. No card, an old one or one
already answered wakes nobody, and a wake that fails never undoes the connection.

Google is never asked: its token endpoint and API calls are fakes (backend/tests/helpers/google_connect.py and
google_workspace.py). Made-up people and mailboxes on acme.example only."""

import json

import pytest

from backend import connect_cards, page_owners
from backend.store import H
from backend.tests.helpers.api import post
from backend.tests.helpers.automation_cli import Client
from backend.tests.helpers.company import bot
from backend.tests.helpers.google_connect import app, signed_in  # noqa: F401
from backend.tests.helpers.google_workspace import (  # noqa: F401
    MAILBOX,
    check,
    covered,
    fresh_state,
    google,
    key_json,
    keys,
    new_code,
    private,
    upload,
)
from clients import hubcli, remotecli
from clients.commands import tools_admin
from clients.tico import APIError

CARD = {"shows": [connect_cards.GOOGLE]}


def card(api, to="human:cara", token="ops-test", text="Connect your Google here."):
    """The bot's message to `to` with the Connect Google card on it."""
    bot(api, token.removesuffix("-test"))
    return post(api, "messages", {"to": to, "text": text, "refs": CARD}, token=token)


def wakes(api, bot_actor="bot:ops"):
    """The connect wakes `bot_actor` got: (sender, conversation, the card they answer, body), oldest first."""
    with api.app.state.store.read() as c:
        return [
            (r["sender_id"], r["conversation_id"], json.loads(r["refs"])[connect_cards.DONE], r["body"])
            for r in c.execute(
                "SELECT * FROM messages WHERE recipient_id=? AND json_extract(refs,'$.connect_done') IS NOT NULL "
                "ORDER BY created_at",
                (bot_actor,),
            )
        ]


def jobs(api, message_id):
    with api.app.state.store.read() as c:
        return c.execute("SELECT count(*) FROM jobs WHERE message_id=?", (message_id,)).fetchone()[0]


def test_a_bot_s_message_carries_the_connect_google_card_and_nothing_else_it_names(api):
    sent = card(api)
    assert sent["refs"]["shows"] == [connect_cards.GOOGLE]
    refused = post(
        api,
        "messages",
        {"to": "human:cara", "text": "Here.", "refs": {"shows": ["browser:stripe/acct-9"]}},
        "ops-test",
        expected=403,
    )
    assert refused["error"]["code"] == "forbidden"
    assert "an ask is marked by the server" in refused["error"]["detail"]
    for shows in (
        ["connect:slack"],
        "connect:google",
        [],
        [connect_cards.GOOGLE, "page:1"],
        [{}],
        [[]],
    ):
        refused = post(
            api, "messages", {"to": "human:cara", "text": "Here.", "refs": {"shows": shows}}, "ops-test", expected=422
        )
        assert refused["error"]["code"] == "reference"


def test_the_cli_and_its_tool_send_the_card_and_read_how_google_connects(api, monkeypatch):
    bot(api, "ops")
    monkeypatch.setenv("HUB_API_URL", "http://hub.test")
    monkeypatch.setattr(remotecli, "Client", lambda *a, **k: Client(api, "ops-test"))
    line = ["message", "send", "human:cara", "Connect your Google here.", "--show", connect_cards.GOOGLE]
    sent = remotecli.run(hubcli.parser().parse_args(line))
    assert sent["refs"]["shows"] == [connect_cards.GOOGLE] and sent["recipient_id"] == "human:cara"
    with pytest.raises(SystemExit):  # only a card the server takes
        hubcli.parser().parse_args([*line[:-1], "connect:slack"])
    seen = remotecli.run(hubcli.parser().parse_args(["tool", "google"]))
    assert set(seen) >= {"workspace", "pending", "oauth", "permissions", "can_admin", "people"}
    assert seen["workspace"] is None and seen["oauth"]["configured"] is False and seen["can_admin"] is False
    assert seen["people"] is None  # a bot that does not look after Tools reads no one's mailbox status
    # A person reads their own: an admin may set it up, and their mailbox is named.
    monkeypatch.setattr(remotecli, "Client", lambda *a, **k: Client(api, "ana-test"))
    mine = remotecli.run(hubcli.parser().parse_args(["tool", "google"]))
    assert mine["can_admin"] is True and mine["me"]["mailbox"] == "ana@acme.example"
    # The Tools Owner reads each person's mailbox status in the same answer.
    with api.app.state.store.transaction() as c:
        page_owners.save(c, "human:ana", "tools", "ops")
    monkeypatch.setattr(remotecli, "Client", lambda *a, **k: Client(api, "ops-test"))
    seen = remotecli.run(hubcli.parser().parse_args(["tool", "google"]))
    assert {row["person_id"]: row["status"] for row in seen["people"]["people"]}["cara"] == "none"


def test_tool_google_passes_on_a_team_list_failure_that_is_not_a_refusal():
    class Down:
        def get(self, path, /, **query):
            if path == "me":
                return {"kind": "member"}
            if path == "google":
                return {}
            raise APIError("unavailable", "The server is restarting", 503)

    with pytest.raises(APIError):
        tools_admin.tool_google(Down(), {})


def test_finishing_their_own_google_sign_in_wakes_the_bot_that_showed_the_card_once(app):
    shown = card(app)
    signed_in(app)
    told = wakes(app)
    assert [(who, room, answers) for who, room, answers, _ in told] == [
        ("human:cara", shown["conversation_id"], shown["id"])
    ]
    assert "cara@acme.example" in told[0][3]
    with app.app.state.store.read() as c:
        wake = c.execute("SELECT id FROM messages WHERE json_extract(refs,'$.connect_done')=?", (shown["id"],))
        assert jobs(app, wake.fetchone()[0]) == 1  # a run for the bot, as the person's own message starts
    signed_in(app, code="c-2")  # connecting again answers no card twice
    assert len(wakes(app)) == 1


def test_no_card_an_old_one_or_one_to_someone_else_wakes_nobody(app):
    signed_in(app)
    assert wakes(app) == []
    shown = card(app)
    with app.app.state.store.transaction() as c:
        old = H.shift(H.now(), minutes=-(connect_cards.WINDOW_MINUTES + 1))
        c.execute("UPDATE messages SET created_at=? WHERE id=?", (old, shown["id"]))
    signed_in(app, code="c-2")
    assert wakes(app) == []
    card(app, to="human:ben")
    signed_in(app, code="c-3")
    assert wakes(app) == []


def test_the_newest_card_is_the_one_answered(app):
    card(app, token="ops-test", text="First card.")
    newest = card(app, token="cpo-test", text="Second card.")
    signed_in(app)
    assert wakes(app) == []
    assert [answers for _, _, answers, _ in wakes(app, "bot:cpo")] == [newest["id"]]


def test_a_wake_that_cannot_be_written_never_undoes_the_connection(app, monkeypatch):
    card(app)

    def broken(*_args, **_kwargs):
        raise RuntimeError("no room for it")

    monkeypatch.setattr(H, "_write_message", broken)
    signed_in(app)
    monkeypatch.undo()
    assert wakes(app) == []
    with app.app.state.store.read() as c:
        assert c.execute("SELECT status FROM google_connects WHERE person_id='cara'").fetchone()[0] == "connected"


def test_only_a_person_s_connection_wakes(company):
    with company.transaction() as c:
        assert connect_cards.connected(c, "system:google", MAILBOX) is None
        assert connect_cards.connected(c, "bot:ops", MAILBOX) is None


def test_an_admin_s_workspace_key_passing_its_first_check_wakes_the_bot_that_showed_them_the_card(
    api, private, covered, google
):
    covered((MAILBOX, "inbox-cara"))
    shown = card(api, to="human:ana")
    upload(api, new_code(api), key_json(private))
    assert check(api, {"mailbox": MAILBOX})["ok"] is True
    told = wakes(api)
    assert [(who, answers) for who, _, answers, _ in told] == [("human:ana", shown["id"])]
    assert "acme.example Workspace" in told[0][3]
    assert check(api, {"mailbox": MAILBOX})["ok"] is True  # a check of a key already connected tells nobody
    assert len(wakes(api)) == 1
