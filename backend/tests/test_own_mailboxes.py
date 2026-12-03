"""A person's own mailbox is watched with no message bot: Connect Google, or the company's Workspace key covering their
address, makes their `mailboxes` row (backend/modules/channels/mail/mailbox_access.py `ensure_own_mailboxes`), and the
readers that once went only through an `inbox_bot` read those rows, the message bots' mailboxes still first.

The default company (backend/tests/helpers/company.py) has no message bot: Ana, Ben and Cara on acme.example."""

from datetime import datetime, timedelta, timezone

import pytest
import time_machine

from backend import access as Access
from backend import bot_settings as BS
from backend import gmail_watch, routines
from backend import google_workspace as W
from backend import hubdb as H
from backend import reconnects as R
from backend.views import roster
from backend.modules.channels.mail import mailbox_access as MA
from backend.tests.helpers.api import get, post, setup_attempt
from backend.tests.helpers.fake_gmail import fake_gmail  # noqa: F401
from backend.tests.helpers.google_connect import app, signed_in  # noqa: F401
from backend.tests.helpers.google_workspace import (  # noqa: F401
    check as check_key,
    fresh_state,
    google,
    key_json,
    keys,
    new_code,
    personal,
    private,
    upload,
)

CARA = "cara@acme.example"
T0 = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)
NOOP = {
    "id": "sort",
    "type": "filter",
    "rules": [
        {"when": [{"field": "message.subject", "op": "contains", "value": "zz-never"}], "then": [{"do": "archive"}]}
    ],
}


@pytest.fixture
def just_booted(monkeypatch):
    monkeypatch.setattr(gmail_watch, "_monotonic", lambda: 0.0)


def due(api):
    gmail_watch._TRIED.clear()
    with api.app.state.store.read() as c:
        return {box["address"] for box in gmail_watch.due(c)}


def mailbox(api, address):
    with api.app.state.store.read() as c:
        found = c.execute("SELECT * FROM mailboxes WHERE address=?", (address,)).fetchone()
        return dict(found) if found else None


@pytest.mark.usefixtures("just_booted")
def test_connecting_google_watches_their_mailbox_and_fires_their_automation_with_no_message_bot(app, fake_gmail):
    assert get(app, "mail/google", "cara-test")["syncing"] is False
    assert mailbox(app, CARA) is None and CARA not in due(app)
    signed_in(app)
    row = mailbox(app, CARA)
    assert (row["status"], row["kind"], row["person_id"]) == ("active", "personal", "cara")
    assert CARA in due(app)
    assert get(app, "mail/google", "cara-test")["syncing"] is True
    aid = post(
        app,
        "automations",
        {"name": "Mail", "owner": "person:cara", "trigger": {"type": "message", "inbox": CARA}, "steps": [NOOP]},
        "cara-test",
    )["id"]
    fake_gmail.add(CARA, "hello", epoch=int((T0 - timedelta(hours=1)).timestamp()))
    with time_machine.travel(T0, tick=False):
        assert gmail_watch.drain(app.app.state.store) == 1
    runs = get(app, f"automations/{aid}/runs", "cara-test")["runs"]
    assert [r["trigger_ref"] for r in runs] == [f"mail:{CARA}:hello"]


@pytest.mark.usefixtures("just_booted")
def test_a_workspace_key_passes_its_check_with_no_message_bot_and_watches_the_team_but_no_awaiting_mailbox(
    api, private, google
):
    with api.app.state.store.transaction() as c:
        MA.ensure_mailbox(c, "dan@acme.example")  # nobody on the team has it: awaiting its person
    upload(api, new_code(api), key_json(private))
    answer = check_key(api)
    assert answer["ok"] is True, answer
    watched = due(api)
    assert {"ana@acme.example", "ben@acme.example", CARA} <= watched
    assert "dan@acme.example" not in watched and mailbox(api, "dan@acme.example")["person_id"] is None
    # Someone who joins while the key works is watched from then on.
    with api.app.state.store.transaction() as c:
        Access.add_person(c, "human:ana", roster(c), name="Eve", email="eve@acme.example")
    assert "eve@acme.example" in due(api)


@pytest.mark.usefixtures("just_booted")
def test_the_start_backfill_makes_rows_for_live_grants_once_and_keeps_a_stopped_mailbox_stopped(api):
    personal(api, "cara", CARA)
    personal(api, "ben", "ben@acme.example")
    personal(api, "ana", "ana@acme.example", grant=None)  # a connect that never got a grant
    with api.app.state.store.transaction() as c:
        MA.ensure_mailbox(c, "ben@acme.example", person_id="ben")
        c.execute("UPDATE mailboxes SET status='stopped' WHERE address='ben@acme.example'")
    for _ in range(2):
        with api.app.state.store.transaction() as c:
            W.backfill_mailboxes(c)
    with api.app.state.store.read() as c:
        rows = {r["address"]: (r["status"], r["person_id"]) for r in c.execute("SELECT * FROM mailboxes")}
    assert rows == {CARA: ("active", "cara"), "ben@acme.example": ("stopped", "ben")}
    assert due(api) == {CARA}


def test_tools_list_a_person_s_mailbox_and_a_shared_inbox_to_the_bot_granted_on_it_with_no_message_bot(api):
    with api.app.state.store.transaction() as c:
        MA.ensure_mailbox(c, CARA, person_id="cara")
        shared = MA.ensure_mailbox(c, "support@acme.example", kind="shared", created_by="human:ana")
        MA.give(c, shared, "bot", "ops", "read", "human:ana")

    def mailboxes(token):
        return {r["id"]: r for r in get(api, "tool-index", token)["rows"] if r["kind"] == "mailbox"}

    assert set(mailboxes("ana-test")) == {"mailbox:" + CARA, "mailbox:support@acme.example"}
    assert set(mailboxes("cara-test")) == {"mailbox:" + CARA}
    # A bot reads the list from the mailboxes it holds a grant on (backend/connections.py), never a person's own.
    seen = mailboxes(setup_attempt(api, "ops")[2]["token"])
    assert set(seen) == {"mailbox:support@acme.example"}
    assert seen["mailbox:support@acme.example"]["detail"] == "Shared inbox"


def test_a_refused_mailbox_stops_the_bot_granted_on_it_and_cards_its_person_with_no_message_bot(api):
    t = post(api, "tasks", {"owner": "ops", "title": "Reply to Acme", "body": "Draft it."})
    with api.app.state.store.transaction() as c:
        row = MA.ensure_mailbox(c, "ana@acme.example", person_id="ana")
        MA.give(c, row, "bot", "ops", "read", "human:ana")
        H.turn_start(c, H.TICO_ACTOR, "ops", task_id=t["id"])
        assert R.google_failing(c, ["ana@acme.example"]) == [t["id"]]
        assert [r["person"] for r in c.execute("SELECT person FROM task_reconnects WHERE task_id=?", (t["id"],))] == [
            "human:ana"
        ]


def test_the_start_backfill_repairs_a_legacy_shared_row_at_a_person_s_own_email(api, private, google):
    """A pre-P1 mailbox row for a person's own email stored as kind='shared', person_id=NULL is repaired to
    kind='personal', person_id=<pid> by the startup backfill, preserving existing bot grants."""
    with api.app.state.store.transaction() as c:
        row = MA.ensure_mailbox(c, CARA, kind="shared", created_by="legacy")
        MA.give(c, row, "bot", "ops", "read", "human:ana")
    legacy = mailbox(api, CARA)
    assert (legacy["kind"], legacy["person_id"]) == ("shared", None)
    upload(api, new_code(api), key_json(private))
    check_key(api)
    repaired = mailbox(api, CARA)
    assert (repaired["kind"], repaired["person_id"]) == ("personal", "cara")
    assert repaired["id"] == legacy["id"]
    with api.app.state.store.read() as c:
        grant = c.execute(
            "SELECT level FROM mailbox_accesses WHERE mailbox_id=? AND grantee_type='bot' AND grantee_id='ops'",
            (legacy["id"],),
        ).fetchone()
    assert grant and grant["level"] == "read"
    with api.app.state.store.read() as c:
        evts = c.execute("SELECT action FROM events WHERE action='mailbox.claimed'").fetchall()
    assert len(evts) == 1


def test_a_message_bot_s_declared_mailbox_still_stands_for_its_person_before_their_own(api):
    post(api, "access/humans/cara", {"inbox_bot": "ops", "mailbox": "sales@acme.example"})
    with api.app.state.store.transaction() as c:
        MA.ensure_mailbox(c, CARA, person_id="cara")
        roster = routines._roster(c)
        boxes = MA.person_mailboxes(c, roster)
        cara = next(p for p in roster["people"] if p["id"] == "cara")
        assert [(b["address"], b["bot"]) for b in boxes] == [("sales@acme.example", "ops"), (CARA, "")]
        assert routines.mailbox_of(cara, boxes) == "sales@acme.example"
        assert routines.person_for_mailbox(CARA, boxes, roster)["id"] == "cara"
        # Someone gone from the directory no longer stands for their mailbox, though its row stays.
        MA.ensure_mailbox(c, "ben@acme.example", person_id="ben")
        assert ("ben@acme.example", "") in [(b["address"], b["bot"]) for b in MA.person_mailboxes(c, roster)]
        left = {**roster, "people": [{**p, "directory_left": p["id"] == "ben"} for p in roster["people"]]}
        assert "ben@acme.example" not in [b["address"] for b in MA.person_mailboxes(c, left)]


def test_a_paused_inbox_manager_still_named_as_a_message_bot_keeps_its_grant_watch_and_automation(app, fake_gmail):
    """An install from before the Inbox Manager template and its start-up linking were retired: Cara's `inbox_bot` still
    names her paused Inbox Manager. Its grant, her mailbox's watch and her inbox's Message automation work as they did,
    with no template or linking left to lean on, until a person moves her off it."""
    with app.app.state.store.transaction() as c:
        gmail = {"service": "gmail", "identity": CARA, "can": ["read", "draft"]}
        BS.write(c, "ops", {**BS.read(c, "ops"), "template": "inbox-manager", "tools": [gmail]})
    post(app, "access/humans/cara", {"inbox_bot": "ops", "mailbox": CARA})
    with app.app.state.store.transaction() as c:
        H.status_set(c, "bot:ops", "ops", state="paused", reason="Paused before the move to the Assistant")
    signed_in(app)
    with app.app.state.store.read() as c:
        assert H.bot(c, "ops")["state"] == "paused"
        assert [(b["address"], b["level"]) for b in MA.mailboxes_for(c, "bot:ops")] == [(CARA, "read_write")]
        assert [(b["address"], b["bot"]) for b in routines.message_bot_mailboxes(c)] == [(CARA, "ops")]
    row = mailbox(app, CARA)
    assert (row["status"], row["kind"], row["person_id"]) == ("active", "personal", "cara")
    assert CARA in due(app)
    aid = post(
        app,
        "automations",
        {"name": "Mail", "owner": "person:cara", "trigger": {"type": "message", "inbox": CARA}, "steps": [NOOP]},
        "cara-test",
    )["id"]
    fake_gmail.add(CARA, "hello", epoch=int((T0 - timedelta(hours=1)).timestamp()))
    with time_machine.travel(T0, tick=False):
        assert gmail_watch.drain(app.app.state.store) == 1
    runs = get(app, f"automations/{aid}/runs", "cara-test")["runs"]
    assert [r["trigger_ref"] for r in runs] == [f"mail:{CARA}:hello"]
