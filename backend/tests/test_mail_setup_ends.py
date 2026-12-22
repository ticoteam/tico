"""A mail setup ends by itself when what it was given for goes away (backend/modules/channels/mail/mail_setup.py
`end_for`), and admins hear of a confirmer who no longer holds the right they used (`sweep`): the Security Owner's
follow-ups to the owner-confirmed setup, on synthetic accounts only.

The fixture's team (backend/tests/helpers/api_app.py): Ana is the owner, Ben and Cara people at acme.example. Bot
`ops` plays Outreach; ana@ and ben@ are personal mailboxes.
"""

import json

from backend.modules.channels.mail import mail_setup as MS
from backend.modules.channels.mail import mailbox_access as MA
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.member_bots import agent_ops  # noqa: F401  (fixture)
from backend.tests.helpers.mail_setup import ANA, bot_owner, confirm, mailbox, prepared, state

BEN = "ben@acme.example"
TIGHTEN = {"mailbox": ANA, "access": "read", "policy": {"daily_cap": 10}}


def row(api, setup):
    with api.app.state.store.read() as c:
        return MS._row(c, setup["id"])


def active(api, agent_ops, body=TIGHTEN):
    setup = prepared(api, agent_ops, body)
    assert confirm(api, setup).json()["state"] == "active"
    assert state(api) == ("read", {"daily_cap": 10})
    return setup


def not_an_admin(api, pid="ben"):
    """The fixture's Ben is an admin, who manages every bot: make him a member."""
    post(api, "access/humans/" + pid, {"role": "member"})


def ended_by_itself(api, setup, why):
    """Revoked by Tico as one step, saying why: the access goes; the tighter cap stays, as removing it would loosen."""
    found = row(api, setup)
    assert (found["state"], found["ended_by"]) == ("revoked", "system"), found
    result = json.loads(found["result"])
    assert result == {"restored": ["access"], "kept_looser": ["daily_cap"], "changed_since": [], "why": why}
    assert state(api, address=json.loads(found["content"])["mailbox"]["address"]) == ("none", {"daily_cap": 10})


def test_archiving_the_bot_revokes_its_setup_and_voids_its_proposal(api, agent_ops):
    mailbox(api)
    mailbox(api, BEN, person="ben")
    setup = active(api, agent_ops)
    waiting = prepared(api, agent_ops, {"mailbox": BEN, "access": "read"}, person="ben-test")
    with api.app.state.store.read() as c:
        revision = c.execute("SELECT revision FROM bot_config WHERE bot='ops'").fetchone()[0]
    post(api, "bots/ops/archive", {"expected_revision": revision})
    ended_by_itself(api, setup, "the agent was archived")
    assert row(api, waiting)["state"] == "voided"


def test_stopping_the_mailbox_revokes_the_setup_on_it(api, agent_ops):
    box = mailbox(api)
    setup = active(api, agent_ops)
    with api.app.state.store.transaction() as c:
        MA.stop(c, "human:ana", box["id"])
    ended_by_itself(api, setup, "the mailbox was stopped")


def test_the_mailbox_person_leaving_revokes_the_setup_on_their_mailbox(api, agent_ops):
    mailbox(api, BEN, person="ben")
    not_an_admin(api)
    bot_owner(api, "cara")  # Ben does not manage the bot: he confirms only his mailbox's part
    setup = prepared(api, agent_ops, {**TIGHTEN, "mailbox": BEN}, person="ben-test")
    assert confirm(api, setup, "ben-test").json()["state"] == "proposed"  # Ben's own mailbox: the access part
    assert confirm(api, setup).json()["state"] == "active"  # Ana manages the bot: the policy part
    post(api, "humans/ben", {"left": True})
    ended_by_itself(api, setup, "the mailbox's person left")


def test_another_mailbox_and_another_bot_keep_their_setups(api, agent_ops):
    mailbox(api)
    box = mailbox(api, BEN, person="ben")
    setup = active(api, agent_ops)
    with api.app.state.store.transaction() as c:
        MA.stop(c, "human:ana", box["id"])
        assert MS.end_for(c, "the agent was archived", bot="someone-else") == 0
    assert row(api, setup)["state"] == "active"


def notices(api):
    with api.app.state.store.read() as c:
        return [
            r[0]
            for r in c.execute(
                "SELECT body FROM messages WHERE recipient_id='human:ana' AND kind='notice' AND body LIKE '%confirmed%' "
                "AND json_extract(refs,'$.shows') IS NULL"
            )
        ]


def test_admins_hear_once_of_a_confirmer_who_lost_the_right_they_used(api, agent_ops):
    mailbox(api)
    not_an_admin(api)
    bot_owner(api, "ben")
    setup = prepared(api, agent_ops, TIGHTEN)
    assert confirm(api, setup, "ben-test").json()["state"] == "proposed"  # Ben manages the bot: the policy part
    assert confirm(api, setup).json()["state"] == "active"
    MS.sweep(api.app.state.store)
    assert notices(api) == []  # Ben still manages the bot
    bot_owner(api, "cara")  # Ben no longer does
    MS.sweep(api.app.state.store)
    MS.sweep(api.app.state.store)
    (said,) = notices(api)
    assert "Ben" in said and ANA in said
    assert row(api, setup)["state"] == "active"  # flagged, not revoked: an admin decides
    with api.app.state.store.read() as c:
        found = c.execute("SELECT after FROM audit_log WHERE object=?", ("mail_setup:" + setup["id"],)).fetchall()
    events = [json.loads(r[0])["event"] for r in found]
    assert events.count("confirmer_lost_right") == 1


def test_an_admin_who_still_is_one_is_not_reported(api, agent_ops):
    mailbox(api)
    bot_owner(api, "cara")  # Ben manages the bot only as an admin
    setup = prepared(api, agent_ops, TIGHTEN)
    assert confirm(api, setup, "ben-test").json()["state"] == "proposed"
    assert confirm(api, setup).json()["state"] == "active"
    MS.sweep(api.app.state.store)
    assert notices(api) == []


def test_a_person_revoking_by_hand_is_unchanged(api, agent_ops):
    mailbox(api)
    setup = active(api, agent_ops)
    done = api.post(f"/api/v2/mail-setups/{setup['id']}/revoke", headers=headers()).json()
    assert (done["state"], done["ended_by"]) == ("revoked", "human:ana")
    assert "why" not in done["result"]


def test_archiving_a_shared_bot_ends_its_branchs_setups_and_restoring_it_brings_none_back(api, agent_ops):
    from backend import bot_settings as BS
    from backend import shared_bots

    mailbox(api)
    mailbox(api, BEN, person="ben")
    setup = active(api, agent_ops)  # on the branch, `ops`
    waiting = prepared(api, agent_ops, {"mailbox": BEN, "access": "read"}, person="ben-test")
    with api.app.state.store.transaction() as c:
        BS.write(c, "ops", {**shared_bots.declared(c, "ops"), "shared_from": "lead"})  # ops is a branch of lead
        shared_bots.cascade_archive(c, "human:ana", "lead")
    ended_by_itself(api, setup, "the agent was archived")
    assert row(api, waiting)["state"] == "voided"
    with api.app.state.store.transaction() as c:
        shared_bots.cascade_restore(c, "human:ana", "lead")
    assert row(api, setup)["state"] == "revoked"
    assert state(api) == ("none", {"daily_cap": 10})  # the branch comes back without the mailbox access


def test_the_sweep_leaves_the_servers_credential_admins_to_the_request_that_changes_roles(api, agent_ops):
    from backend import access as Access

    store, settings = api.app.state.store, api.app.state.store.settings
    assert settings.credential_admins_follow_owner
    not_an_admin(api)
    assert settings.credential_admins == ("ana@acme.example",)  # the owner alone holds the credentials
    with store.transaction() as c:  # Cara made an admin, stored before any request adopts it
        lists = Access.load_access(c, settings)
        admins = [*lists["admins"], "cara@acme.example"]
        Access.save_access(
            c,
            "human:ana",
            {"expected_revision": lists["revision"]},
            "2026-12-21T00:00:00Z",
            bot_admins=admins,
            settings=settings,
        )
    MS.sweep(store)
    post(api, "access/humans/cara", {"role": "member"})  # and a member again
    assert "cara@acme.example" not in settings.credential_admins
