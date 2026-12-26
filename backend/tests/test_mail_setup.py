"""One owner-confirmed setup of a bot's mailbox access and sending policy (backend/modules/channels/mail/mail_setup.py):
the spec's acceptance criteria 1 to 11 and the Security Owner's launch lines 1 to 4, on synthetic accounts only.

The fixture's team (backend/tests/helpers/api_app.py): Ana is the owner, Ben and Cara people at acme.example. Bot
`ops` plays Outreach; ana@acme.example is Ana's own mailbox, support@acme.example a shared inbox.
"""

import json

import pytest

from backend import scheduler
from backend.auth import Identity
from backend.modules.channels.mail import email_sending as S
from backend.modules.channels.mail import mail_setup as MS
from backend.modules.channels.mail import mailbox_access as MA
from backend.store import H, Problem
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.api import headers, post, setup_attempt
from backend.tests.helpers.email_sending import inbox, mime, queue  # noqa: F401  (fixture)
from backend.tests.helpers.fake_gmail import fake_gmail  # noqa: F401  (fixture)
from backend.tests.helpers.member_bots import agent_ops, finish, turn  # noqa: F401  (fixture)
from backend.tests.helpers.mail_setup import (
    ANA,
    OUTREACH,
    SHARED,
    mailbox,
    prepared,
    confirm,
    state,
    audit,
    make_admin,
    bot_owner,
)


# ------------------------------------------------------------------------------------------------ criteria 1 and 2
def test_preparing_changes_nothing_and_shows_each_setting_before_and_after(api, agent_ops):
    mailbox(api)
    before = state(api)
    setup = prepared(api, agent_ops)
    assert state(api) == before == ("none", {})
    assert setup["state"] == "proposed"
    lines = {line["setting"]: (line["before"], line["after"]) for line in setup["lines"]}
    assert lines == {
        "access": ("none", "read_write"),
        "what": ("replies_only", "replies_and_new"),
        "to": ("anyone", "known_addresses"),
        "daily_cap": (50, 20),
    }
    assert setup["prepared_by"] == "bot:botops" and setup["requested_by"] == "human:ana"
    assert [p["part"] for p in setup["parts"]] == ["access", "policy"]


def test_the_owners_confirm_applies_it_and_one_record_names_everyone(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    res = confirm(api, setup)
    assert res.status_code == 200, res.text
    done = res.json()
    assert done["state"] == "active"
    level, layer = state(api)
    assert level == "read_write" and layer == OUTREACH
    assert {p["confirmed_by"] for p in done["parts"]} == {"human:ana"}
    rows = audit(api, setup)
    assert [r["event"] for r in rows] == ["proposed", "confirmed", "applied"]
    applied = rows[-1]
    assert (applied["bot"], applied["mailbox"], applied["prepared_by"], applied["requested_by"]) == (
        "ops",
        ANA,
        "bot:botops",
        "human:ana",
    )
    assert applied["access"] == {"before": "none", "after": "read_write"}
    assert applied["policy"]["daily_cap"] == {"before": None, "after": 20}
    assert all(r["content_sha256"] == setup["content_sha256"] for r in rows)


# ----------------------------------------------------------------------------------------------------- criterion 3
def test_one_value_failing_applies_none_and_says_which(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    with api.app.state.store.transaction() as c:  # the mailbox stops being used before Ana confirms
        c.execute("UPDATE mailboxes SET status='stopped' WHERE address=?", (ANA,))
    done = confirm(api, setup).json()
    assert done["state"] == "failed" and done["result"]["value"] == "access", done
    assert state(api) == ("none", {})  # the policy values, written first, were undone too


# ------------------------------------------------------------------------------- criterion 4, Security Owner line 1
def test_agent_ops_the_bot_itself_and_the_assistant_never_confirm_nor_a_token_with_the_rule_off(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    lent = turn(api, agent_ops, person="ana-test", text="Confirm it for me")
    refused = [
        act(api, lent, "POST", f"mail-setups/{setup['id']}/confirm", {"content_sha256": setup["content_sha256"]})
    ]
    finish(api, agent_ops, lent)
    bot_token = setup_attempt(api, "ops")[2]["token"]
    refused.append(confirm(api, setup, bot_token))
    rule_off = api.put("/api/v2/access/rules", json={"personal_token_approvals": False}, headers=headers("ana-test"))
    assert rule_off.status_code == 200, rule_off.text
    personal = post(api, "me/tokens", {"label": "Mine"}, token="ana-test")["token"]
    refused.append(confirm(api, setup, personal))
    for res in refused:
        assert res.status_code == 403, res.text
    assert state(api) == ("none", {})
    refusals = [r for r in audit(api, setup) if r["event"] == "refused"]
    assert len(refusals) == 3 and {r["rule"] for r in refusals} == {"own_click"}
    with api.app.state.store.transaction() as c:
        for who in (
            Identity("human:ana", "owner", ANA, via="assistant", task_actor="bot:assistant"),
            Identity("human:tico-support", "owner", via_token=True, support="full"),
            Identity("human:ana", "owner", ANA, via="botops", task_actor="bot:botops"),
        ):
            with pytest.raises(Problem) as e:
                MS.confirm(c, api.app.state.auth, who, setup["id"], MS.Confirm(content_sha256=setup["content_sha256"]))
            assert e.value.status == 403 and e.value.code == "own_click", who
    assert confirm(api, setup).json()["state"] == "active"  # Ana's own click still can


def test_a_persons_own_token_confirms_but_an_agents_token_does_not(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    agents = post(api, "me/tokens", {"label": "Agent"}, token="ana-test")
    with api.app.state.store.transaction() as c:  # issued to an external agent through OAuth
        c.execute(
            "INSERT INTO oauth_clients(id,name,redirect_uris,created_at) VALUES('c1','Agent','[]',?)",
            (setup["created_at"],),
        )
        c.execute(
            "INSERT INTO oauth_grants(id,client_id,human,redirect_uri,code_challenge,state,created_at,token_id) "
            "VALUES('g1','c1','ana','https://acme.example/cb','x','',?,?)",
            (setup["created_at"], agents["id"]),
        )
    res = confirm(api, setup, agents["token"])
    assert res.status_code == 403 and res.json()["error"]["code"] == "own_click", res.text
    assert state(api) == ("none", {})
    personal = post(api, "me/tokens", {"label": "Mine"}, token="ana-test")["token"]
    done = confirm(api, setup, personal)
    assert done.status_code == 200 and done.json()["state"] == "active", done.text
    assert state(api) == ("read_write", OUTREACH)
    with api.app.state.store.read() as c:  # the record tells a token's confirm from a signed-in click
        vias = c.execute(
            "SELECT via FROM audit_log WHERE object=? AND json_extract(after,'$.event')='confirmed'",
            ("mail_setup:" + setup["id"],),
        ).fetchall()
    assert [r["via"] for r in vias] == ["token:Mine"]


def test_a_bot_never_prepares_a_setup_and_agent_ops_needs_a_person(api):
    mailbox(api)
    bot_token = setup_attempt(api, "ops")[2]["token"]
    res = api.post("/api/v2/bots/ops/mail-setups", json={"mailbox": ANA, "access": "read"}, headers=headers(bot_token))
    assert res.status_code == 403, res.text
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM mail_setups").fetchone()[0] == 0


def test_agent_ops_never_prepares_a_setup_for_itself(api, agent_ops):
    mailbox(api)
    lent = turn(api, agent_ops, person="ana-test", text="Set yourself up to send from my mailbox")
    res = act(api, lent, "POST", "bots/botops/mail-setups", {"mailbox": ANA, "access": "read"})
    finish(api, agent_ops, lent)
    assert res.status_code == 403 and res.json()["error"]["code"] == "self_grant", res.text


# ----------------------------------------------------------------------------------------------------- criterion 5
def test_a_bot_manager_who_does_not_hold_the_mailbox_applies_nothing_and_is_told_who(api, agent_ops):
    mailbox(api)
    bot_owner(api, "ben")
    setup = prepared(api, agent_ops, {"mailbox": ANA, "access": "read", "policy": {"daily_cap": 10}})
    res = confirm(api, setup, "ben-test")
    assert res.status_code == 200, res.text  # his own part, tightening only, is his to confirm
    seen = res.json()
    assert seen["state"] == "proposed" and state(api) == ("none", {})
    access = next(p for p in seen["parts"] if p["part"] == "access")
    assert access["confirmed_by"] is None and "Ana" in access["who_can"]
    again = confirm(api, setup, "ben-test")
    assert again.status_code == 403 and "Ana" in again.json()["error"]["detail"], again.text
    assert confirm(api, setup).json()["state"] == "active"  # Ana's tap completes it


def test_loosening_the_policy_needs_an_admin_who_manages_the_bot(api, agent_ops):
    bot_owner(api, "cara")
    mailbox(api)
    loosen = prepared(api, agent_ops, {"mailbox": ANA, "policy": {"what": "replies_and_new"}})
    assert loosen["loosens"] == ["what"]
    res = confirm(api, loosen, "cara-test")
    assert res.status_code == 403 and "admin" in res.json()["error"]["detail"], res.text
    # Ana prepares the second herself: a person may, as Agent Ops may for her.
    res = api.post("/api/v2/bots/ops/mail-setups", json={"mailbox": ANA, "policy": {"daily_cap": 5}}, headers=headers())
    assert res.status_code == 200, res.text
    tighten = res.json()
    assert (tighten["prepared_by"], tighten["requested_by"]) == ("human:ana", "human:ana")
    assert confirm(api, tighten, "cara-test").json()["state"] == "active"
    assert state(api)[1] == {"daily_cap": 5}


def test_a_personal_mailbox_needs_its_own_person_not_the_bot_owner(api, agent_ops):
    mailbox(api, "cara@acme.example", person="cara")
    setup = prepared(api, agent_ops, {"mailbox": "cara@acme.example", "access": "read_write"})
    res = confirm(api, setup)  # Ana owns the company and the bot, not Cara's mailbox
    assert res.status_code == 403 and "Cara" in res.json()["error"]["detail"], res.text
    assert confirm(api, setup, "cara-test").json()["state"] == "active"
    assert state(api, address="cara@acme.example")[0] == "read_write"


# ----------------------------------------------------------------------------------------------------- criterion 6
def test_waiting_sends_keep_their_hold_and_ok_state(inbox, agent_ops):
    task = None
    with inbox.app.state.store.transaction() as c:
        task = H.task_create(c, "bot:ops", "Winberg: records", "Answer.", "bot:ops", lint=False)["id"]
    first = queue(inbox, raw=mime(body="One."), actor="bot:ops")
    held = queue(inbox, raw=mime(body="Two."), actor="bot:ops", task_id=task)

    def sends():
        with inbox.app.state.store.read() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT id,state,queue_state,approval_id,send_after,decision FROM outbound_email WHERE id IN (?,?)",
                    (first["id"], held["id"]),
                )
            ]

    before = sends()
    assert {r["state"] for r in before} == {"waiting_approval"}
    setup = prepared(inbox, agent_ops, {"mailbox": ANA, "policy": {"mode": "on_their_own"}})
    assert setup["kept"]["waiting_sends"] == 2
    assert confirm(inbox, setup).json()["state"] == "active"
    assert sends() == before
    assert inbox.post(f"/api/v2/mail-setups/{setup['id']}/revoke", headers=headers()).status_code == 200
    assert sends() == before


# ----------------------------------------------------------------------------------------------------- criterion 7
def test_a_company_never_stays_never_and_the_card_says_so(api, agent_ops):
    mailbox(api)
    assert api.put("/api/v2/email/sending-policy", json={"mode": "never"}, headers=headers()).status_code == 200
    setup = prepared(api, agent_ops, {"mailbox": ANA, "policy": {"mode": "on_their_own"}})
    assert setup["never_stays"] is True and setup["kept"]["never"] == "company"
    assert confirm(api, setup).json()["state"] == "active"
    with api.app.state.store.read() as c:
        assert S.effective(c, ANA, "ops")["mode"] == "never"


# ----------------------------------------------------------------------------------------------------- criterion 8
def test_blocked_recipients_and_owner_handles_are_unchanged_by_confirm_and_revoke(api, agent_ops):
    mailbox(api)
    company = {"blocked_recipients": ["rival.example"], "owner_handles": ["ceo@client.example"]}
    assert api.put("/api/v2/email/sending-policy", json=company, headers=headers()).status_code == 200
    setup = prepared(api, agent_ops, {"mailbox": ANA, "policy": {"blocked_recipients": ["spam.example"]}})
    assert confirm(api, setup).json()["state"] == "active"
    with api.app.state.store.read() as c:
        eff = S.effective(c, ANA, "ops")
        assert eff["blocked_recipients"] == ["rival.example", "spam.example"]  # merged, never replaced
        assert eff["owner_handles"] == ["ceo@client.example"]
    done = api.post(f"/api/v2/mail-setups/{setup['id']}/revoke", headers=headers()).json()
    assert done["result"]["kept_looser"] == ["blocked_recipients"]  # dropping an entry would loosen
    with api.app.state.store.read() as c:
        assert S.saved(c, "company")["blocked_recipients"] == ["rival.example"]
        assert S.effective(c, ANA, "ops")["owner_handles"] == ["ceo@client.example"]


# -------------------------------------------------------------------------------------------- criteria 9, 10 and 11
def test_revoke_puts_back_the_stored_values_and_records_who(api, agent_ops):
    """Criterion 9, under the Security Owner's rule: what the setup loosened goes back to its stored value; what it
    tightened stays, since putting it back would leave the bot looser than at revoke time."""
    mailbox(api)
    setup = prepared(api, agent_ops)
    confirm(api, setup)
    res = api.post(f"/api/v2/mail-setups/{setup['id']}/revoke", headers=headers())
    assert res.status_code == 200, res.text
    done = res.json()
    assert (done["state"], done["ended_by"]) == ("revoked", "human:ana") and done["ended_at"]
    assert done["result"] == {"restored": ["access", "what"], "kept_looser": ["daily_cap", "to"], "changed_since": []}
    assert state(api) == ("none", {"daily_cap": 20, "to": "known_addresses"})
    assert audit(api, setup)[-1]["event"] == "revoked"


def test_a_value_changed_by_hand_since_is_kept_and_named(api, agent_ops):
    mailbox(api)
    setup = prepared(
        api, agent_ops, {"mailbox": ANA, "access": "read", "policy": {"what": "replies_and_new", "daily_cap": 80}}
    )
    confirm(api, setup)
    assert api.put("/api/v2/bots/ops/email-sending-policy", json={"daily_cap": 7}, headers=headers()).status_code == 200
    done = api.post(f"/api/v2/mail-setups/{setup['id']}/revoke", headers=headers()).json()
    assert done["result"] == {"restored": ["access", "what"], "kept_looser": [], "changed_since": ["daily_cap"]}
    assert state(api) == ("none", {"daily_cap": 7})


def test_a_passed_end_date_revokes_it_as_expired(api, agent_ops):
    mailbox(api)
    body = {"mailbox": ANA, "access": "read", "policy": {"what": "replies_and_new"}, "ends_at": "2099-01-31T00:00:00Z"}
    setup = prepared(api, agent_ops, body)
    assert setup["ends_at"].startswith("2099-01-31")
    confirm(api, setup)
    assert state(api) == ("read", {"what": "replies_and_new"})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE mail_setups SET ends_at=? WHERE id=?", (H.shift(H.now(), minutes=-1), setup["id"]))
    assert MS.sweep in scheduler.HOURLY_SWEEPS
    MS.sweep(api.app.state.store)
    with api.app.state.store.read() as c:
        row = MS._row(c, setup["id"])
    assert (row["state"], row["ended_by"]) == ("expired", "system")
    assert state(api) == ("none", {})


# --------------------------------------------------------------------------------------- Security Owner, lines 2 and 3
def test_the_confirm_is_bound_to_the_exact_content_and_used_once(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    wrong = confirm(api, setup, sha="0" * 64)
    assert wrong.status_code == 409 and state(api) == ("none", {})
    assert confirm(api, setup).json()["state"] == "active"
    twice = confirm(api, setup)
    assert twice.status_code == 409, twice.text


def test_a_before_value_changed_underneath_voids_it(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    assert (
        api.put("/api/v2/bots/ops/email-sending-policy", json={"daily_cap": 30}, headers=headers()).status_code == 200
    )
    res = confirm(api, setup)
    assert res.status_code == 409, res.text
    with api.app.state.store.read() as c:
        assert MS._row(c, setup["id"])["state"] == "voided"
    assert state(api) == ("none", {"daily_cap": 30})


def test_a_proposal_lapses_after_its_days(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE mail_setups SET expires_at=? WHERE id=?", (H.shift(H.now(), seconds=-1), setup["id"]))
    assert confirm(api, setup).status_code == 409
    assert state(api) == ("none", {})


def test_revoke_never_turns_sending_on_their_own_back_on(api, agent_ops):
    mailbox(api)
    make_admin(api)
    assert (
        api.put("/api/v2/bots/ops/email-sending-policy", json={"mode": "on_their_own"}, headers=headers()).status_code
        == 200
    )
    setup = prepared(api, agent_ops, {"mailbox": ANA, "policy": {"mode": "ask_first", "daily_cap": 80}})
    assert setup["loosens"] == ["daily_cap"]
    assert confirm(api, setup).json()["state"] == "active"
    done = api.post(f"/api/v2/mail-setups/{setup['id']}/revoke", headers=headers()).json()
    assert done["result"] == {"restored": ["daily_cap"], "kept_looser": ["mode"], "changed_since": []}
    assert state(api)[1] == {"mode": "ask_first"}


@pytest.mark.parametrize("key", MS.KEYS)
def test_no_key_is_looser_after_revoke_than_at_revoke_time(key):
    """Property over every bot-layer key: restoring a prior looser value is refused, a stricter one allowed."""
    strict, loose = {
        "mode": ("ask_first", "on_their_own"),
        "what": ("replies_only", "replies_and_new"),
        "to": ("internal", "anyone"),
        "daily_cap": (5, 50),
        "max_outside_recipients": (1, 10),
        "pacing_seconds": (60, 0),
        "undo_seconds": (300, 0),
        "blocked_recipients": (["a.example", "b.example"], ["a.example"]),
        "owner_handles": (["a@x.example"], []),
        "who_can_ok": ("bot_managers", "named_people"),
        "approvers": (["ana"], ["ben"]),
    }.get(key, (True, False))
    assert MS.looser(key, strict, loose) is True
    if key not in MS.UNORDERED:
        assert MS.looser(key, loose, strict) is False
    assert MS.looser(key, strict, strict) is False


# ---------------------------------------------------------------------------------------------- Security Owner, line 4
def test_the_record_and_its_history_are_read_by_the_people_it_names_only(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    confirm(api, setup)
    mine = api.get(f"/api/v2/mail-setups/{setup['id']}", headers=headers()).json()
    assert [r["after"]["event"] for r in mine["history"]] == ["proposed", "confirmed", "applied"]
    assert all("body" not in r["after"] and "raw" not in r["after"] for r in mine["history"])
    from backend.tests.helpers.api import as_member

    as_member(api, "cara@acme.example")
    with api.app.state.store.transaction() as c:  # Cara may not read ops at all
        c.execute("UPDATE bot_config SET bot_owners='[]', owner_id='ana' WHERE bot='ops'")
    other = api.get(f"/api/v2/mail-setups/{setup['id']}", headers=headers("cara-test"))
    assert other.status_code in (403, 404) or "history" not in other.json(), other.text
    bot_token = setup_attempt(api, "ops")[2]["token"]
    own = api.get("/api/v2/bots/ops/mail-setups?state=active", headers=headers(bot_token))
    assert own.status_code == 200 and [s["id"] for s in own.json()["setups"]] == [setup["id"]]
    assert api.post(f"/api/v2/mail-setups/{setup['id']}/revoke", headers=headers(bot_token)).status_code == 403


def test_the_person_who_may_confirm_declines_it_and_nothing_changes(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    bot_token = setup_attempt(api, "ops")[2]["token"]
    assert api.post(f"/api/v2/mail-setups/{setup['id']}/decline", headers=headers(bot_token)).status_code == 403
    assert api.post(f"/api/v2/mail-setups/{setup['id']}/decline", headers=headers("cara-test")).status_code == 403
    res = api.post(f"/api/v2/mail-setups/{setup['id']}/decline", headers=headers())
    assert res.status_code == 200 and res.json()["state"] == "declined", res.text
    assert state(api) == ("none", {})
    assert [r["event"] for r in audit(api, setup)] == ["proposed", "refused", "refused", "declined"]
    assert confirm(api, setup).status_code == 409


# ------------------------------------------------------------------------- after review: the bot layer's whole reach
def grant_ops(api, address=SHARED, level="read_write"):
    box = mailbox(api, address)
    with api.app.state.store.transaction() as c:
        MA.grant(c, "human:ana", box["id"], "bot", "ops", level)


def test_a_value_that_tightens_one_mailbox_but_loosens_another_the_bot_uses_needs_an_admin(api, agent_ops):
    """The bot layer applies to every mailbox the bot uses: 20 a day is tighter than Ana's 50, looser than the shared
    inbox's 10, so it loosens and a bot manager who is not an admin may not confirm it."""
    mailbox(api)
    grant_ops(api)
    res = api.put(f"/api/v2/email/inboxes/{SHARED}/sending-policy", json={"daily_cap": 10}, headers=headers())
    assert res.status_code == 200, res.text
    bot_owner(api, "cara")
    setup = prepared(api, agent_ops, {"mailbox": ANA, "policy": {"daily_cap": 20}})
    assert setup["loosens"] == ["daily_cap"] and SHARED in setup["scope"]
    res = confirm(api, setup, "cara-test")
    assert res.status_code == 403 and "admin" in res.json()["error"]["detail"], res.text
    assert state(api) == ("none", {})


def test_a_company_value_changed_since_it_was_prepared_voids_it(api, agent_ops):
    """The confirm was shown 20 a day as a tightening; the company's cap dropped to 10 since, so it now loosens."""
    mailbox(api)
    setup = prepared(api, agent_ops, {"mailbox": ANA, "policy": {"daily_cap": 20}})
    assert setup["loosens"] == []
    assert api.put("/api/v2/email/sending-policy", json={"daily_cap": 10}, headers=headers()).status_code == 200
    res = confirm(api, setup)
    assert res.status_code == 409 and "company or inbox" in res.json()["error"]["detail"], res.text
    with api.app.state.store.read() as c:
        assert MS._row(c, setup["id"])["state"] == "voided"
    assert state(api) == ("none", {})


def test_a_new_mailbox_the_bot_uses_since_it_was_prepared_voids_it(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops, {"mailbox": ANA, "policy": {"daily_cap": 20}})
    grant_ops(api)
    res = confirm(api, setup)
    assert res.status_code == 409 and "mailboxes the agent uses" in res.json()["error"]["detail"], res.text
    assert state(api) == ("none", {})


def test_revoke_keeps_a_value_that_would_be_looser_on_another_mailbox_the_bot_uses(api, agent_ops):
    """Ana's inbox says Never, so restoring On their own is no looser there; on the shared inbox it would be."""
    mailbox(api)
    grant_ops(api)
    put = api.put("/api/v2/bots/ops/email-sending-policy", json={"mode": "on_their_own"}, headers=headers())
    assert put.status_code == 200, put.text
    res = api.put(f"/api/v2/email/inboxes/{ANA}/sending-policy", json={"mode": "never"}, headers=headers())
    assert res.status_code == 200, res.text
    setup = prepared(api, agent_ops, {"mailbox": ANA, "policy": {"mode": "ask_first"}})
    assert confirm(api, setup).json()["state"] == "active"
    done = api.post(f"/api/v2/mail-setups/{setup['id']}/revoke", headers=headers()).json()
    assert done["result"]["kept_looser"] == ["mode"], done
    assert state(api)[1] == {"mode": "ask_first"}


# --------------------------------------------------------------------- after review: the end date and who revokes
def test_a_setup_whose_end_date_passed_before_its_confirm_is_never_applied(api, agent_ops, monkeypatch):
    mailbox(api)
    end = H.shift(H.now(), days=1)
    setup = prepared(api, agent_ops, {"mailbox": ANA, "access": "read", "ends_at": end})
    later = H.shift(end, minutes=1)
    monkeypatch.setattr(H, "now", lambda: later)
    res = confirm(api, setup)
    assert res.status_code == 409 and "end date" in res.json()["error"]["detail"], res.text
    with api.app.state.store.read() as c:
        assert MS._row(c, setup["id"])["state"] == "voided"
    assert state(api) == ("none", {})


def test_a_confirmer_who_manages_nothing_else_still_revokes(api, agent_ops):
    """Cara confirmed the bot's tighter cap as its manager; she no longer manages it, and still revokes what she
    confirmed."""
    mailbox(api)
    bot_owner(api, "cara")
    setup = prepared(api, agent_ops, {"mailbox": ANA, "policy": {"daily_cap": 10}})
    assert confirm(api, setup, "cara-test").json()["state"] == "active"
    nobody_manages_ops(api)
    res = api.post(f"/api/v2/mail-setups/{setup['id']}/revoke", headers=headers("cara-test"))
    assert res.status_code == 200 and res.json()["state"] == "revoked", res.text


# ------------------------------------------------------------------------------- after review: who reads the record
def nobody_manages_ops(api):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET bot_owners='[]', owner_id='ana' WHERE bot='ops'")


def test_a_bot_reads_only_its_own_settings_and_a_reader_of_the_bot_reads_nothing(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    confirm(api, setup)
    bot_token = setup_attempt(api, "ops")[2]["token"]
    own = api.get(f"/api/v2/mail-setups/{setup['id']}", headers=headers(bot_token)).json()
    assert own == {
        "id": setup["id"],
        "state": "active",
        "bot": "ops",
        "mailbox": ANA,
        "access": "read_write",
        "policy": OUTREACH,
        "ends_at": None,
    }
    listed = api.get("/api/v2/bots/ops/mail-setups", headers=headers(bot_token)).json()["setups"]
    assert listed == [own]
    # Cara reads the bot (a member reads the team's bots) but neither confirms, revokes nor asked for it.
    nobody_manages_ops(api)
    assert api.get("/api/v2/bots/ops", headers=headers("cara-test")).status_code == 200
    assert api.get(f"/api/v2/mail-setups/{setup['id']}", headers=headers("cara-test")).status_code == 404
    seen = api.get("/api/v2/bots/ops/mail-setups", headers=headers("cara-test"))
    assert seen.status_code in (403, 404) or seen.json()["setups"] == [], seen.text


def test_the_inbox_setup_audit_lists_each_event_for_those_who_may_read_it(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    confirm(api, setup)
    twice = confirm(api, setup)  # the repeat reaches the service: refused, and recorded
    assert twice.status_code == 409, twice.text
    page = api.get(f"/api/v2/email/inboxes/{ANA}/setup-audit?limit=2", headers=headers()).json()
    assert [r["after"]["event"] for r in page["rows"]] == ["refused", "applied"] and page["next"]
    rest = api.get(f"/api/v2/email/inboxes/{ANA}/setup-audit?before={page['next']}", headers=headers()).json()
    assert [r["after"]["event"] for r in rest["rows"]] == ["confirmed", "proposed"] and rest["next"] is None
    assert page["rows"][0]["after"]["rule"] == "not_open"
    nobody_manages_ops(api)
    other = api.get(f"/api/v2/email/inboxes/{ANA}/setup-audit", headers=headers("cara-test")).json()
    assert other["rows"] == []


def test_setup_details_follow_the_readers_rights(api):
    box = mailbox(api)
    nobody_manages_ops(api)
    saved = {"blocked_recipients": ["sales.example"], "owner_handles": ["owner@acme.example"]}
    requested = {"blocked_recipients": ["support.example"], "owner_handles": ["ops@acme.example"]}
    owner = Identity("human:ana", "owner", "ana@acme.example")
    store = api.app.state.store

    def save_policy(values):
        with store.transaction() as c:
            S.update_policy(c, owner, "bot:ops", S.PolicyUpdate(**values))

    def check_policy(policy, entries):
        assert policy == {key: {"before_hidden": True, "after": values} for key, values in entries.items()}

    def check_setup(view, entries):
        assert "content_sha256" not in view
        assert "waiting_sends" not in view["kept"]
        check_policy(view["policy"], entries)
        check_policy(
            {line["setting"]: {k: v for k, v in line.items() if k != "setting"} for line in view["lines"]}, entries
        )

    def check_history(rows, entries):
        assert rows
        for row in rows:
            event = row["after"]
            assert "content_sha256" not in event and "kept_sends" not in event
            check_policy(event["policy"], entries)

    who = headers("cara-test")
    path = "/api/v2/bots/ops/mail-setups"
    body = {"mailbox": ANA, "policy": requested}
    save_policy(requested)
    first = api.post(path, headers=who, json=body)
    assert first.status_code == 200, first.text
    save_policy(saved)
    second = api.post(path, headers=headers("cara-test"), json=body)
    assert second.status_code == 200, second.text
    setup = second.json()
    for key in setup.keys() - {"id", "created_at", "expires_at"}:
        assert setup[key] == first.json()[key], key
    check_setup(setup, requested)
    assert api.post(path, headers=who, json=body).json() == first.json()
    assert api.post(path, headers=headers("cara-test"), json=body).json() == setup

    detail = f"/api/v2/mail-setups/{setup['id']}"
    for listing in (path, f"/api/v2/mailboxes/{box['id']}/mail-setups"):
        entries = api.get(listing, headers=who).json()["setups"]
        assert [entry["id"] for entry in entries] == [setup["id"]]
        check_setup(entries[0], requested)
    full = api.get(detail, headers=headers()).json()
    for key in saved:
        assert full["policy"][key] == {"before": saved[key], "after": saved[key] + requested[key]}
    assert confirm(api, full, sha="0" * 64).status_code == 409
    assert confirm(api, full).json()["state"] == "active"
    assert all(state(api)[1][key] == saved[key] + requested[key] for key in saved)

    def check_all_history(entries):
        visible = api.get(detail, headers=who).json()
        check_setup(visible, entries)
        check_history(visible["history"], entries)
        assert [row["after"]["event"] for row in visible["history"]] == ["proposed", "refused", "confirmed", "applied"]
        page = api.get(f"/api/v2/email/inboxes/{ANA}/setup-audit?limit=1", headers=who).json()
        assert page["rows"][0]["after"]["event"] == "applied" and page["next"]
        check_history(page["rows"], entries)
        team_audit = api.get("/api/v2/audit", params={"object": f"mail_setup:{setup['id']}"}, headers=who).json()
        check_history(team_audit["rows"], entries)

    check_all_history(requested)
    # A stored setup from before the request entries were recorded has the same audit row shape.
    with store.transaction() as c:
        row = MS._row(c, setup["id"])
        content = MS._content(row)
        del content["requested_lists"]
        MS._set(c, row["id"], content=S.dump(content), content_hash=MS._hash(content))
    check_all_history({key: [] for key in requested})


def test_setup_receipts_use_the_readers_current_rights(api):
    mailbox(api)
    bot_owner(api, "cara")
    path = "/api/v2/bots/ops/mail-setups"
    who = headers("cara-test")
    body = {"mailbox": ANA, "policy": {"daily_cap": 20}}
    first = api.post(path, headers=who, json=body).json()
    assert first["may_confirm"] and first["content_sha256"]
    nobody_manages_ops(api)
    replay = api.post(path, headers=who, json=body).json()
    assert replay["id"] == first["id"] and not replay["may_confirm"] and not replay["may_decline"]
    assert "content_sha256" not in replay


def test_setup_confirmation_checks_reader_rights_first(api):
    mailbox(api)
    nobody_manages_ops(api)
    store = api.app.state.store
    auth = api.app.state.auth
    reader = headers("cara-test")
    for key in S.LISTS:
        proposal = api.post(
            "/api/v2/bots/ops/mail-setups",
            headers=headers("cara-test"),
            json={"mailbox": ANA, "policy": {key: ["office@acme.example"]}},
        )
        assert proposal.status_code == 200, proposal.text
        sid = proposal.json()["id"]
        with store.transaction() as c:
            who = auth.identity_for_actor(c, "human:cara")
            # A reader without permission is refused without accessing confirmation content.
            with pytest.raises(MS.Refusal) as denied:
                MS.confirm(c, auth, who, sid, None)
            assert denied.value.status == 403 and denied.value.code == "forbidden"
            assert denied.value.detail == "You do not have permission to confirm this mail setup"
            row = MS._row(c, sid)
            MS._audit(c, row, MS.REFUSED, who.actor, {"rule": "forbidden", "why": "Manager approval required"})

        detail = f"/api/v2/mail-setups/{sid}"
        full = api.get(detail, headers=headers()).json()
        limited = api.get(detail, headers=reader).json()
        assert full["history"][-1]["after"]["why"] == "Manager approval required"
        assert limited["history"][-1]["after"]["why"] == "This action requires permission on the mail setup"


@pytest.mark.parametrize("ending", ["revoked", "expired", "changed"])
def test_ended_setup_details_follow_the_readers_rights(api, ending):
    mailbox(api)
    nobody_manages_ops(api)
    reader = headers("cara-test")
    owner = Identity("human:ana", "owner", "ana@acme.example")
    store = api.app.state.store
    with store.transaction() as c:
        S.update_policy(c, owner, "bot:ops", S.PolicyUpdate(**{key: ["office@acme.example"] for key in S.LISTS}))
    restored = "blocked_recipients" if ending == "expired" else "owner_handles"
    requested = {key: ["office@acme.example" if key == restored else "support@acme.example"] for key in S.LISTS}
    proposal = api.post(
        "/api/v2/bots/ops/mail-setups",
        headers=reader,
        json={"mailbox": ANA, "policy": {**requested, "what": "replies_and_new"}},
    )
    assert proposal.status_code == 200, proposal.text
    sid = proposal.json()["id"]
    detail = f"/api/v2/mail-setups/{sid}"
    full = api.get(detail, headers=headers()).json()
    assert confirm(api, full).json()["state"] == "active"
    if ending == "expired":
        with store.transaction() as c:
            MS._set(c, sid, ends_at=H.shift(H.now(), minutes=-1))
        MS.sweep(store)
    else:
        if ending == "changed":
            with store.transaction() as c:
                S.update_policy(c, owner, "bot:ops", S.PolicyUpdate(**{key: ["sales@acme.example"] for key in S.LISTS}))
        response = api.post(f"{detail}/revoke", headers=headers())
        assert response.status_code == 200, response.text

    full = api.get(detail, headers=headers()).json()
    if ending == "changed":
        assert set(full["result"]["changed_since"]) == set(S.LISTS)
    else:
        assert restored in full["result"]["restored"]
        assert full["result"]["kept_looser"] == [key for key in S.LISTS if key != restored]
    limited = api.get(detail, headers=reader).json()
    assert limited["state"] == ("expired" if ending == "expired" else "revoked")
    expected = {"restored": ["what"], "kept_looser": [], "changed_since": []}
    assert limited["result"] == expected
    audit_page = api.get(f"/api/v2/email/inboxes/{ANA}/setup-audit", headers=reader).json()
    for row in (limited["history"][-1], audit_page["rows"][0]):
        assert row["after"]["event"] == limited["state"]
        assert {key: row["after"][key] for key in expected} == expected


# --------------------------------------------------------------- after review: the queue pass after a setup applies
def test_a_queue_pass_keeps_a_waiting_send_and_its_ok_and_dispatch_still_enforces(inbox, agent_ops, monkeypatch):
    """A setup that turns the bot to Never: the next pass over the queue leaves the send waiting for its OK as it was,
    its OK still open, and the held pending send held; once the hold passes, dispatch refuses it under Never."""
    from backend import task_asks
    from backend.tests.helpers.email_sending import approved, dispatch

    with inbox.app.state.store.transaction() as c:
        case = H.task_create(c, "bot:ops", "Winberg: records", "Answer.", "bot:ops", lint=False)["id"]
        day = H.shift(H.now(), days=3)[:10]
        c.execute(
            "INSERT INTO matter_dates(id,task_id,label,starts_at,created_by_id,created_at,updated_by_id,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (H.new_id(), case, "Records produced", day, "human:ana", H.now(), "human:ana", H.now()),
        )
    waiting = queue(inbox, raw=mime(body="One."), actor="bot:ops")
    pending = queue(inbox, raw=mime(body="Two."), actor="bot:ops", task_id=case)
    approved(inbox, pending)
    with inbox.app.state.store.transaction() as c:  # its OK moves it to the queue, where its matter's date holds it
        S._lease(c, inbox.app.state.auth, ANA, "runner", lease=False)

    def rows():
        with inbox.app.state.store.read() as c:
            found = {
                r["id"]: (r["queue_state"], r["approval_id"])
                for r in c.execute("SELECT * FROM outbound_email WHERE id IN (?,?)", (waiting["id"], pending["id"]))
            }
            return found, task_asks.standing(c, waiting["approval_id"])

    before, standing = rows()
    assert before[waiting["id"]][0] == "waiting_approval" and before[pending["id"]][0] == "queued"
    assert standing == task_asks.WAITING
    setup = prepared(inbox, agent_ops, {"mailbox": ANA, "policy": {"mode": "never"}})
    assert confirm(inbox, setup).json()["state"] == "active"
    for lease in (False, True):
        with inbox.app.state.store.transaction() as c:
            assert S._lease(c, inbox.app.state.auth, ANA, "runner", lease=lease) is None
    assert dispatch(inbox) == []
    assert rows() == (before, task_asks.WAITING)
    monkeypatch.setattr(H, "now", lambda: day + "T23:00:00.000000Z")
    assert dispatch(inbox) == []  # the hold has passed; Never keeps it from going
    with inbox.app.state.store.read() as c:
        assert c.execute("SELECT queue_state FROM outbound_email WHERE id=?", (waiting["id"],)).fetchone()[0] == (
            "waiting_approval"
        )
