"""Mail setups of one bot that overlap (backend/modules/channels/mail/mail_setup.py `_undo`, mail_values.py): whatever order they end
in, the bot is back to what it had before the first, never to a value an ended setup had set. Synthetic accounts only.

The fixture's team (backend/tests/helpers/api_app.py): Ana is the owner, Ben an admin at acme.example. Bot `ops` starts
with no access and the default 50 sends a day (`daily_cap` not set on its own layer).
"""

import importlib
import itertools
import json

import pytest

from backend.modules.channels.mail import mail_setup as MS
from backend.modules.channels.mail import mailbox_access as MA
from backend.store import H
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.mail_setup import ANA, SHARED, audit, confirm, mailbox, state

BEN = "ben@acme.example"
START = ("none", {})
MIGRATION = "backend.migrations.20261222004221_mail_value_writes"


def active(api, cap=None, access=None, address=ANA, person="ana-test"):
    """One more active setup of `ops`; every part of it is confirmed by Ana, and by Ben for his own mailbox."""
    body = {"mailbox": address, "policy": {} if cap is None else {"daily_cap": cap}}
    if access:
        body["access"] = access
    res = api.post("/api/v2/bots/ops/mail-setups", json=body, headers=headers(person))
    assert res.status_code == 200, res.text
    setup = res.json()
    done = confirm(api, setup, person).json()
    assert done["state"] == "active", done
    return setup


def example(api, address=ANA, person="ana-test"):
    a = active(api, 80, "read", address, person)
    b = active(api, 90, "read_write", address, person)
    assert state(api, address=address) == ("read_write", {"daily_cap": 90})
    return a, b


def end(api, setup):
    res = api.post(f"/api/v2/mail-setups/{setup['id']}/revoke", headers=headers())
    assert res.status_code == 200, res.text
    return res.json()["result"]


def by_hand(api, cap):
    res = api.put("/api/v2/bots/ops/email-sending-policy", json={"daily_cap": cap}, headers=headers())
    assert res.status_code == 200, res.text


def applied_in_reverse(api, *setups):
    """Store the rows the other way round, so a read with no order meets them in the other order."""
    with api.app.state.store.transaction() as c:
        rows = [dict(c.execute("SELECT * FROM mail_setups WHERE id=?", (s["id"],)).fetchone()) for s in setups]
        for row in rows:
            c.execute("DELETE FROM mail_setups WHERE id=?", (row["id"],))
        for row in reversed(rows):
            marks = ",".join("?" * len(row))
            c.execute(f"INSERT INTO mail_setups({','.join(row)}) VALUES({marks})", tuple(row.values()))


def test_the_older_ends_first_then_the_newer(api):
    mailbox(api)
    a, b = example(api)
    first = end(api, a)
    assert state(api) == ("read_write", {"daily_cap": 90})  # B is still active: its values stay
    assert first == {"restored": [], "kept_looser": [], "changed_since": ["access", "daily_cap"]}
    second = end(api, b)
    assert state(api) == START
    assert second == {"restored": ["access", "daily_cap"], "kept_looser": [], "changed_since": []}
    for setup, result in ((a, first), (b, second)):  # the record and its audit row say it; what was confirmed stands
        with api.app.state.store.read() as c:
            row = MS._row(c, setup["id"])
        assert json.loads(row["result"]) == result
        assert row["content_hash"] == setup["content_sha256"] == MS._hash(json.loads(row["content"]))
        last = audit(api, setup)[-1]
        assert last["event"] == "revoked" and {key: last[key] for key in result} == result
        assert last["content_sha256"] == setup["content_sha256"]


def test_the_newer_ends_first_then_the_older(api):
    mailbox(api)
    a, b = example(api)
    end(api, b)
    assert state(api) == ("read", {"daily_cap": 80})  # A is still active: its values are back
    end(api, a)
    assert state(api) == START


@pytest.mark.parametrize("reverse", [False, True])
def test_the_sweep_ends_both_whichever_row_is_read_first(api, reverse):
    mailbox(api)
    a, b = example(api)
    if reverse:
        applied_in_reverse(api, a, b)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE mail_setups SET ends_at=?", (H.shift(H.now(), minutes=-1),))
    MS.sweep(api.app.state.store)
    assert state(api) == START
    with api.app.state.store.read() as c:
        assert {MS._row(c, s["id"])["state"] for s in (a, b)} == {"expired"}


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("what", ["bot archived", "mailbox stopped", "person left"])
def test_what_they_were_given_for_going_away_ends_both(api, what, reverse):
    box = mailbox(api, BEN, person="ben")
    a, b = example(api, BEN, "ben-test")
    if reverse:
        applied_in_reverse(api, a, b)
    if what == "bot archived":
        with api.app.state.store.read() as c:
            revision = c.execute("SELECT revision FROM bot_config WHERE bot='ops'").fetchone()[0]
        post(api, "bots/ops/archive", {"expected_revision": revision})
    elif what == "mailbox stopped":
        with api.app.state.store.transaction() as c:
            MA.stop(c, "human:ana", box["id"])
    else:
        post(api, "humans/ben", {"left": True})
    assert state(api, address=BEN) == START


@pytest.mark.parametrize("older_first", [True, False])
def test_setups_on_two_mailboxes_share_the_bots_sending_rules(api, older_first):
    mailbox(api)
    mailbox(api, SHARED)
    a = active(api, 80, "read")
    b = active(api, 90, "read_write", SHARED)
    for setup in (a, b) if older_first else (b, a):
        end(api, setup)
    assert state(api) == START and state(api, address=SHARED) == START


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
def test_three_setups_end_in_any_order(api, order):
    mailbox(api)
    a, b = example(api)
    setups = [a, b, active(api, 95)]
    for i in order:
        end(api, setups[i])
    assert state(api) == START


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
def test_a_newer_setup_that_tightened_leaves_nothing_looser_than_the_start(api, order):
    """B tightens what A gave. When B ends, A's looser value is not put back, so B's own stays; once A and C end too,
    that leftover is a setup's value like any other and goes."""
    mailbox(api)
    setups = [
        active(api, 90, "read_write"),
        active(api, 70, "read"),
        active(api, 75),
    ]
    for i in order:
        end(api, setups[i])
    assert state(api) == START


def test_a_value_set_by_hand_between_two_setups_is_no_setups_value(api):
    mailbox(api)
    a = active(api, 80)
    by_hand(api, 70)
    b = active(api, 90)
    assert end(api, a)["changed_since"] == ["daily_cap"]
    assert end(api, b)["restored"] == ["daily_cap"]
    assert state(api) == ("none", {"daily_cap": 70})


def test_a_value_set_by_hand_after_the_last_setup_is_kept_and_named(api):
    """By hand back to A's 80 while B holds 90: A does not hold it, B does not either."""
    mailbox(api)
    a, b = example(api)
    by_hand(api, 80)
    assert end(api, a)["changed_since"] == ["access", "daily_cap"]
    assert end(api, b) == {"restored": ["access"], "kept_looser": [], "changed_since": ["daily_cap"]}
    assert state(api) == ("none", {"daily_cap": 80})


def test_a_start_looser_than_now_is_not_put_back(api):
    mailbox(api)
    by_hand(api, 100)
    a = active(api, 50)
    b = active(api, 80)
    end(api, a)
    assert end(api, b) == {"restored": [], "kept_looser": ["daily_cap"], "changed_since": []}
    assert state(api) == ("none", {"daily_cap": 80})


@pytest.mark.parametrize("reverse", [False, True])
def test_setups_that_expire_together_end_newest_first(api, reverse):
    """Unwound as they were stacked, A's tighter 50 is reached; the other way round would leave B's 80."""
    mailbox(api)
    by_hand(api, 100)
    a, b = active(api, 50), active(api, 80)
    if reverse:
        applied_in_reverse(api, a, b)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE mail_setups SET ends_at=?", (H.shift(H.now(), minutes=-1),))
    MS.sweep(api.app.state.store)
    assert state(api) == ("none", {"daily_cap": 50})


def test_a_setup_begun_after_the_last_one_ended_goes_back_to_what_it_found(api):
    """A ended before B began, leaving its tighter 50: that is B's start, not a value to look behind."""
    mailbox(api)
    by_hand(api, 100)
    end(api, active(api, 50))
    end(api, active(api, 80))
    assert state(api) == ("none", {"daily_cap": 50})


def test_two_setups_of_one_value_hold_it_until_both_end(api):
    mailbox(api)
    a, b = active(api, 80), active(api, 80)
    end(api, a)
    assert state(api) == ("none", {"daily_cap": 80})
    end(api, b)
    assert state(api) == START


def test_a_hand_value_equal_to_a_setups_is_still_a_persons(api):
    """80 is A's value. Set by hand to 70 and then to 80 again, it is the person's, and what B goes back to."""
    mailbox(api)
    a = active(api, 80)
    by_hand(api, 70)
    by_hand(api, 80)
    b = active(api, 90)
    assert end(api, a)["changed_since"] == ["daily_cap"]
    assert end(api, b) == {"restored": ["daily_cap"], "kept_looser": [], "changed_since": []}
    assert state(api) == ("none", {"daily_cap": 80})


def test_a_hand_value_equal_to_the_setup_still_active_is_kept_and_named(api):
    mailbox(api)
    a = active(api, 80)
    by_hand(api, 70)
    by_hand(api, 80)
    assert end(api, a) == {"restored": [], "kept_looser": [], "changed_since": ["daily_cap"]}
    assert audit(api, a)[-1]["changed_since"] == ["daily_cap"]
    assert state(api) == ("none", {"daily_cap": 80})


def test_access_taken_away_and_given_again_by_hand_is_a_persons(api):
    box = mailbox(api)
    a = active(api, access="read")
    with api.app.state.store.transaction() as c:
        held = c.execute("SELECT id FROM mailbox_accesses WHERE grantee_id='ops'").fetchone()[0]
        MA.revoke(c, "human:ana", box["id"], held)
        MA.grant(c, "human:ana", box["id"], "bot", "ops", "read")
    b = active(api, access="read_write")
    assert end(api, a)["changed_since"] == ["access"]
    assert end(api, b)["restored"] == ["access"]
    assert state(api) == ("read", {})


def test_a_value_removed_by_hand_is_a_persons(api):
    """The bot's own cap cleared by hand (`null`), then set again: neither is A's."""
    mailbox(api)
    by_hand(api, 60)
    a = active(api, 80)
    by_hand(api, None)
    b = active(api, 90)
    end(api, a)
    assert end(api, b)["restored"] == ["daily_cap"]
    assert state(api) == START


def test_saving_the_same_value_again_does_not_make_it_a_persons(api):
    """Nothing changed, so nothing was edited: a setup's value saved back with a form still goes when the setup ends."""
    mailbox(api)
    a = active(api, 80)
    by_hand(api, 80)
    end(api, a)
    assert state(api) == START


@pytest.mark.parametrize("clock", ["stopped", "backwards"])
@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0), (1, 0, 2), (2, 0, 1)])
def test_the_order_changes_were_made_in_does_not_come_from_the_clock(api, monkeypatch, clock, order):
    mailbox(api)
    start = H.now()
    ticks = itertools.count()
    monkeypatch.setattr(H, "now", lambda: H.shift(start, seconds=-next(ticks) if clock == "backwards" else 0))
    setups = [active(api, 90, "read_write"), active(api, 70, "read"), active(api, 75)]
    for i in order:
        end(api, setups[i])
    assert state(api) == START


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("why", ["sweep", "archived"])
def test_ending_together_on_a_stopped_clock_ends_newest_first(api, monkeypatch, why, reverse):
    mailbox(api)
    by_hand(api, 100)
    start = H.now()
    monkeypatch.setattr(H, "now", lambda: start)
    a, b = active(api, 50), active(api, 80)
    if reverse:
        applied_in_reverse(api, a, b)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE mail_setups SET ends_at=?", (start,))
        if why == "archived":
            assert MS.end_for(c, MS.BOT_ARCHIVED, bot="ops") == 2
    MS.sweep(api.app.state.store)
    with api.app.state.store.read() as c:
        results = [json.loads(MS._row(c, s["id"])["result"]) for s in (a, b)]
        states = {MS._row(c, s["id"])["state"] for s in (a, b)}
    assert states == {"expired" if why == "sweep" else "revoked"}
    assert results[0]["kept_looser"] == ["daily_cap"] and results[1]["restored"] == ["daily_cap"]
    assert state(api) == ("none", {"daily_cap": 50})


# --------------------------------------------------------------------------- setups from before writes were recorded
def upgraded(api):
    """What the migration makes of the setups already applied: only their own rows and audit rows to go by."""
    with api.app.state.store.transaction() as c:
        c.execute("DROP TABLE mail_value_writes")
        importlib.import_module(MIGRATION).up(c)


def ended_by_an_older_version(api, setup, restored=(), changed=()):
    result = {"restored": list(restored), "kept_looser": [], "changed_since": list(changed)}
    with api.app.state.store.transaction() as c:
        row = MS._set(
            c, setup["id"], state="revoked", ended_at=H.now(), ended_by="human:ana", result=json.dumps(result)
        )
        MS._audit(c, row, "revoked", "human:ana", result)


@pytest.mark.parametrize("newer_first", [False, True])
def test_setups_applied_before_the_upgrade_end_as_any_other(api, newer_first):
    mailbox(api)
    a, b = example(api)
    upgraded(api)
    for setup in (b, a) if newer_first else (a, b):
        end(api, setup)
    assert state(api) == START


def test_a_setup_that_ended_before_the_upgrade_is_seen_through(api):
    mailbox(api)
    a, b = example(api)
    ended_by_an_older_version(api, a, changed=["access", "daily_cap"])
    upgraded(api)
    end(api, b)
    assert state(api) == START


def test_a_value_an_older_version_put_back_from_an_ended_setup_is_still_a_setups(api):
    """Z, A and B overlap; an older version ended A, then B, and put A's 80 back. Z's end clears it."""
    mailbox(api)
    z = active(api, 60)
    a, b = active(api, 80), active(api, 90)
    ended_by_an_older_version(api, a, changed=["daily_cap"])
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE email_sending_policies SET settings='{\"daily_cap\":80}' WHERE scope='bot:ops'")
    ended_by_an_older_version(api, b, restored=["daily_cap"])
    upgraded(api)
    end(api, z)
    assert state(api) == START


def test_a_hand_value_from_before_the_upgrade_is_a_persons(api):
    mailbox(api)
    a = active(api, 80)
    by_hand(api, 70)
    b = active(api, 90)
    upgraded(api)
    end(api, a)
    end(api, b)
    assert state(api) == ("none", {"daily_cap": 70})
