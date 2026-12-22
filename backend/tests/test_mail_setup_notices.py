"""Approval choices that survive the end of a mail setup, using only synthetic accounts."""

import json

import pytest

from backend.modules.channels.mail import mail_setup as MS
from backend.modules.channels.mail import mailbox_access as MA
from backend.tests.helpers.api import get, post, put
from backend.tests.helpers.mail_setup import ANA, SHARED, confirm, mailbox, state

POLICY = "bots/ops/email-sending-policy"
CHOICES = {
    "approvers": ["ben"],
    "who_can_ok": "named_people",
    "owner_handles": ["billing@acme.example"],
}


def apply(api, policy, address=ANA, **fields):
    setup = post(api, "bots/ops/mail-setups", {"mailbox": address, "policy": policy, **fields})
    res = confirm(api, setup)
    assert res.status_code == 200 and res.json()["state"] == "active", res.text
    return setup["id"]


def revoke(api, sid, expected=200):
    return post(api, f"mail-setups/{sid}/revoke", {}, expected=expected)


def notices(api, sid):
    with api.app.state.store.read() as c:
        return [
            (r["recipient_id"], r["body"], json.loads(r["refs"])["shows"])
            for r in c.execute(
                "SELECT recipient_id,body,refs FROM messages WHERE sender_id=? AND kind='notice' "
                "AND json_extract(refs,'$.setup')=? ORDER BY recipient_id",
                (MS.H.TICO_ACTOR, sid),
            )
        ]


@pytest.mark.parametrize("ending", ["revoke", "expiry", "archive", "stop", "leave"])
def test_each_ending_notifies_every_admin_once_and_leaves_confirmed_choices(api, monkeypatch, ending):
    store = api.app.state.store
    address = "ben@acme.example" if ending == "leave" else ANA
    box = mailbox(api, address, person="ben" if ending == "leave" else "ana")
    if ending == "leave":
        post(api, "access/humans/cara", {"role": "admin"})
    previous = {"approvers": ["ana"], "who_can_ok": "inbox_admins", "owner_handles": []}
    put(api, POLICY, previous)
    end_date = MS.H.shift(MS.H.now(), days=1)
    sid = apply(api, CHOICES, address, ends_at=end_date)
    with store.read() as c:
        before = MS._row(c, sid)
        bot_name = MS.H.actor_name(c, "bot:ops")
        revision = c.execute("SELECT revision FROM bot_config WHERE bot='ops'").fetchone()[0]

    if ending == "revoke":
        revoke(api, sid)
        revoke(api, sid, expected=409)
    elif ending == "expiry":
        with monkeypatch.context() as clock:
            clock.setattr(MS.H, "now", lambda: end_date)
            MS.sweep(store)
            MS.sweep(store)
    elif ending == "archive":
        post(api, "bots/ops/archive", {"expected_revision": revision})
    elif ending == "stop":
        with store.transaction() as c:
            MA.stop(c, "human:ana", box["id"])
    else:
        post(api, "humans/ben", {"left": True})

    with store.read() as c:
        after = MS._row(c, sid)
    assert after["state"] == ("expired" if ending == "expiry" else "revoked")
    for key in ("content", "content_hash", "confirms"):
        assert after[key] == before[key]
    assert state(api, address=address)[1] == CHOICES
    result = get(api, f"mail-setups/{sid}")
    assert set(result["result"]["kept_looser"]) == CHOICES.keys()
    ended = next(event["after"] for event in result["history"] if event["after"]["event"] == after["state"])
    assert ended["kept_looser"] == result["result"]["kept_looser"]

    found = notices(api, sid)
    assert [recipient for recipient, _, _ in found] == ["human:ana", "human:cara" if ending == "leave" else "human:ben"]
    for _, body, cards in found:
        assert cards == ["mail_setup:" + sid]
        assert f"{bot_name}'s mail setup on {address} ended." in body
        assert "Approvers stayed at Ben. Before this setup it was Ana." in body
        assert "Who can OK stayed at named people. Before this setup it was inbox admins." in body
        assert "Handled by their owner stayed at billing@acme.example. Before this setup it was none." in body
        assert "tico email policy --bot ops" in body and "--settings" in body
    # This is the write behind tico email policy --bot ops --settings, including for the archived bot.
    put(api, POLICY, previous)
    assert state(api, address=address)[1] == previous


def test_notice_omits_hand_edits_and_choices_held_by_a_newer_setup(api):
    mailbox(api)
    older = apply(api, CHOICES)
    newer = apply(api, {"approvers": ["cara"]})
    put(api, POLICY, {"who_can_ok": "inbox_admins"})
    assert set(revoke(api, older)["result"]["changed_since"]) == {"approvers", "who_can_ok"}
    found = notices(api, older)
    assert len(found) == 2
    for _, body, _ in found:
        assert "Handled by their owner" in body
        assert "Approvers" not in body and "Who can OK" not in body
    revoke(api, newer)
    assert [body.count("Approvers") for _, body, _ in notices(api, newer)] == [1, 1]


def test_same_choices_and_tighter_limits_do_not_raise_notices(api):
    mailbox(api)
    put(api, POLICY, CHOICES)
    for policy in ({"daily_cap": 10, "blocked_recipients": ["a@acme.example"]}, CHOICES):
        sid = apply(api, policy)
        revoke(api, sid)
        assert notices(api, sid) == []


@pytest.mark.parametrize("already_same_everywhere", [False, True])
def test_notice_uses_every_mailbox_even_when_the_setup_mailbox_already_named_the_approver(api, already_same_everywhere):
    support = mailbox(api, SHARED)
    ana = mailbox(api)
    with api.app.state.store.transaction() as c:
        for box in (support, ana):
            MA.grant(c, "human:ana", box["id"], "bot", "ops", "read_write")
    put(api, "email/sending-policy", {"approvers": ["ben"], "who_can_ok": "named_people"})
    put(api, f"email/inboxes/{SHARED}/sending-policy", {"approvers": ["ben"]})
    other_inbox = f"email/inboxes/{ANA}/sending-policy"
    put(api, other_inbox, {"approvers": ["ben" if already_same_everywhere else "ana"]})

    sid = apply(api, {"approvers": ["ben"]}, SHARED)
    if already_same_everywhere:
        # The setup was a no-op, even though removing its setting now would change Ana's mailbox.
        put(api, other_inbox, {"approvers": ["ana"]})
    done = revoke(api, sid)
    assert done["result"]["kept_looser"] == ["approvers"]
    assert state(api, address=SHARED)[1] == {"approvers": ["ben"]}
    found = notices(api, sid)
    if already_same_everywhere:
        assert found == []
    else:
        assert [recipient for recipient, _, _ in found] == ["human:ana", "human:ben"]
        for _, body, _ in found:
            assert SHARED in body
            assert "Approvers stayed at Ben for the bot" in body
            assert f"the inbox policy would use Ana on {ANA}" in body


def test_failed_notice_preparation_does_not_undo_the_ending(api, monkeypatch):
    mailbox(api)
    sid = apply(api, {"approvers": ["ben"]}, access="read")

    def unavailable(*args):
        raise RuntimeError("test notice preparation failure")

    monkeypatch.setattr(MS, "_choice_words", unavailable)
    done = revoke(api, sid)
    assert done["state"] == "revoked"
    assert state(api) == ("none", {"approvers": ["ben"]})
    assert notices(api, sid) == []


def test_failed_notice_write_does_not_undo_the_ending_or_other_notices(api):
    mailbox(api)
    sid = apply(api, {"approvers": ["ben"]}, access="read")
    with api.app.state.store.transaction() as c:
        c.execute(
            "CREATE TRIGGER refuse_ben_notice AFTER INSERT ON messages "
            "WHEN NEW.kind='notice' AND NEW.recipient_id='human:ben' "
            "AND json_extract(NEW.refs,'$.setup') IS NOT NULL "
            "BEGIN SELECT RAISE(FAIL, 'test notice failure'); END"
        )
    done = revoke(api, sid)
    assert done["state"] == "revoked"
    assert done["result"]["restored"] == ["access"]
    assert state(api) == ("none", {"approvers": ["ben"]})
    assert [recipient for recipient, _, _ in notices(api, sid)] == ["human:ana"]
