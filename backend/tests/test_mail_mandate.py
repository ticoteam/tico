"""An owner's standing mandate for one bot's mailbox setup (backend/modules/channels/mail/mail_mandate.py): who signs it,
what Agent Ops may then apply without a click, what it may not, and how it ends. Synthetic accounts only.

The fixture's team (backend/tests/helpers/api_app.py): Ana is the owner, Ben an admin, Cara a member. Bot `ops` plays
Outreach; ana@acme.example is Ana's own mailbox, support@acme.example a shared inbox.
"""

import json

import pytest
from pydantic import ValidationError

from backend import scheduler
from backend.auth import Identity
from backend.modules.channels.mail import email_sending as S
from backend.modules.channels.mail import mail_mandate as MM
from backend.modules.channels.mail import mail_setup as MS
from backend.modules.channels.mail import mailbox_access as MA
from backend.modules.support import support_access
from backend.store import H, Problem, digest
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.api import get, headers, post, setup_attempt
from backend.tests.helpers.assistant import assistant_turn
from backend.tests.helpers.mail_mandate import (
    INSIDE,
    LIMITS,
    asked,
    cards,
    decide,
    drafted,
    events,
    signed,
    standing,
    terms,
    used,
)
from backend.tests.helpers.mail_setup import ANA, OUTREACH, SHARED, audit, confirm, mailbox, state
from backend.tests.helpers.member_bots import agent_ops, turn  # noqa: F401  (fixture)

BEN = "ben@acme.example"


def write(api, change):
    with api.app.state.store.transaction() as c:
        return change(c)


def rules(api, scope, **values):
    """A person changes sending rules by hand."""
    write(api, lambda c: S.update_policy(c, Identity("human:ana", "owner", ANA), scope, S.PolicyUpdate(**values)))


def confirm_card(api, mandate, setup, why, person="human:ana"):
    """Nothing was applied: the setup waits for a person, whom Tico posted its Confirm card."""
    assert setup["state"] == "proposed" and why in setup["mandate_refused"], setup.get("mandate_refused")
    assert len(cards(api, person, "mail_setup:" + setup["id"])) == 1
    last = events(api, mandate)[-1]
    assert (last["event"], last["setup"]) == ("not_used", setup["id"]) and why in last["why"]
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM mail_mandate_uses WHERE setup_id=?", (setup["id"],)).fetchone()


# --------------------------------------------------------------------------------------------- drafting and signing
def test_a_signature_records_who_signed_what_and_tells_every_admin(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    assert draft["state"] == "draft" and state(api) == ("none", {})
    assert len(cards(api, "human:ana", "mail_mandate:" + draft["id"])) == 1  # Tico itself showed her the card
    done = decide(api, draft).json()
    assert done["state"] == "active" and state(api) == ("none", {})
    active = events(api, draft)[-1]
    assert (active["event"], active["agent"], active["bot"], active["mailbox"]) == ("active", "botops", "ops", ANA)
    assert active["limits"] == {**LIMITS, "mode": "ask_first"} and active["expires_at"] == draft["expires_at"]
    assert {(part, s["by"], s["how"], s["content_sha256"]) for part, s in active["signs"].items()} == {
        ("access", "human:ana", "click", draft["content_sha256"]),
        ("policy", "human:ana", "click", draft["content_sha256"]),
    }
    assert [e["event"] for e in events(api, draft)] == ["drafted", "signed", "active"]
    assert len(cards(api, "human:ana", "mail_mandate:" + draft["id"])) == 2
    assert len(cards(api, "human:ben", "mail_mandate:" + draft["id"])) == 1


def test_no_bot_token_assistant_support_or_view_signs_and_each_try_is_recorded(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    body = {"content_sha256": draft["content_sha256"]}
    for what in ("sign", "revoke"):
        res = asked(api, agent_ops, f"mail-mandates/{draft['id']}/{what}", body if what == "sign" else {})
        assert res.status_code == 403, res.text
    personal = post(api, "me/tokens", {"label": "Mine"}, token="ana-test")["token"]
    for token in (setup_attempt(api, "ops")[2]["token"], personal):
        assert decide(api, draft, token=token).status_code == 403
    refused = [e for e in events(api, draft) if e["event"] == "refused"]
    assert len(refused) == 4 and {e["rule"] for e in refused} == {"own_click"}
    for who in (
        Identity("human:ana", "owner", ANA, via="assistant", task_actor="bot:assistant"),
        Identity("human:tico-support", "owner", via_token=True, support="full"),
        Identity("human:ana", "owner", ANA, local_bearer=True),
        Identity("human:ana", "owner", ANA, view="human:ben"),
    ):
        with pytest.raises(Problem) as e:
            write(api, lambda c, who=who: MM.sign(c, api.app.state.auth, who, draft["id"], MM.Sign(**body)))
        assert e.value.code == "own_click", who
    assert standing(api, draft) == "draft"


def support_session(api, monkeypatch, tier="full"):
    monkeypatch.setenv("TICO_SUPPORT_ACCESS", "on")
    for name in ("TICO_SUPPORT", "TICO_TELEMETRY", "DO_NOT_TRACK"):
        monkeypatch.delenv(name, raising=False)
    token = support_access.TOKEN_PREFIX + "made-up"
    row = ("s1", "t1", tier, "human:ana", H.now(), H.shift(H.now(), hours=1), digest(token))
    columns = "id, ticket_id, tier, started_by, started_at, expires_at, token_hash"
    write(api, lambda c: c.execute(f"INSERT INTO support_access({columns}) VALUES(?,?,?,?,?,?,?)", row))
    return token


@pytest.mark.parametrize("what", ["sign", "decline", "revoke"])
@pytest.mark.parametrize("caller", ["support", "view", "assistant", "other site", "service", "no such card"])
def test_a_try_the_request_guard_refuses_is_recorded_too(api, agent_ops, monkeypatch, caller, what):
    """None of these callers reaches the route: its sign-in or the request guard refuses it first."""
    mailbox(api)
    draft = drafted(api, agent_ops)
    extra = {}
    if caller == "support":
        token, actor = support_session(api, monkeypatch), support_access.SUPPORT_ACTOR
    elif caller == "view":
        post(api, "bots/ops/app-view", {"on": True}, token="ana-test")
        token, actor = post(api, "app-view", {}, token=setup_attempt(api, "ops")[2]["token"])["token"], "bot:ops"
    elif caller == "assistant":
        token, actor = assistant_turn(api, "ana-test")[1]["token"], "human:ana"
        extra = {"X-Tico-On-Behalf-Of": "turn"}
    elif caller == "service":
        made = post(api, "service-keys", {"label": "Acme reporting"})
        token, actor = made["key"], "service:" + made["id"]
    elif caller == "no such card":
        token, actor, extra = "ana-test", "human:ana", {"X-Tico-Assistant-Action": "none.none"}
    else:
        token, actor, extra = "ana-test", "human:ana", {"Origin": "https://elsewhere.example"}
    body = {"content_sha256": draft["content_sha256"]} if what == "sign" else {}
    path = f"/api/v2/mail-mandates/{draft['id']}/{what}"
    res = api.post(path, json=body, headers={**headers(token), **extra})
    assert res.status_code == 403, res.text
    last = events(api, draft)[1:]
    assert [(e["event"], e["actor"], e["rule"]) for e in last] == [("refused", actor, res.json()["error"]["code"])]
    assert last[0]["content_sha256"] == draft["content_sha256"] and last[0]["mandate"] == draft["id"]
    assert standing(api, draft) == "draft"
    unknown = api.post(f"/api/v2/mail-mandates/none/{what}", json=body, headers={**headers(token), **extra})
    assert unknown.status_code == 403 and unknown.json()["error"]["code"] == res.json()["error"]["code"]


def test_a_refusal_answers_the_same_when_its_record_cannot_be_written(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    path = f"/api/v2/mail-mandates/{draft['id']}/sign"
    body, elsewhere = {"content_sha256": draft["content_sha256"]}, {"Origin": "https://elsewhere.example"}
    before = api.post(path, json=body, headers={**headers("ana-test"), **elsewhere})
    full = "CREATE TRIGGER disk_full BEFORE INSERT ON audit_log BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    write(api, lambda c: c.execute(full))
    after = api.post(path, json=body, headers={**headers("ana-test"), **elsewhere})
    assert before.status_code == after.status_code == 403 and before.json()["error"] == after.json()["error"]
    write(api, lambda c: c.execute("DROP TRIGGER disk_full"))
    assert len(events(api, draft)) == 2 and standing(api, draft) == "draft"  # drafted, and the first refusal


def test_a_signature_for_other_content_is_refused(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    assert decide(api, draft, sha="0" * 64).status_code == 409
    assert standing(api, draft) == "draft"


def test_two_people_both_sign_before_it_allows_anything(api, agent_ops):
    mailbox(api, BEN, person="ben")
    post(api, "access/humans/ben", {"role": "member"})
    draft = drafted(api, agent_ops, terms(mailbox=BEN), person="ben-test")
    half = decide(api, draft, token="ben-test").json()
    assert half["state"] == "draft" and [p["signed_by"] for p in half["parts"]] == ["human:ben", None]
    setup = used(api, agent_ops, draft, {**INSIDE, "mailbox": BEN}, person="ben-test")
    assert setup["state"] == "proposed" and "not signed yet" in setup["mandate_refused"]
    assert decide(api, draft, token="cara-test").status_code == 403
    assert decide(api, draft, token="ana-test").json()["state"] == "active"


@pytest.mark.parametrize(
    "bot, body, status",
    [
        ("any", {}, 404),
        ("ops", {"mailbox": "any mailbox"}, 404),
        ("ops", {"agent": "ops"}, 422),
        ("botops", {}, 403),
        ("ops", {"expires_at": None}, 422),
        ("ops", {"days": 91}, 422),
        ("ops", {"limits": {}}, 422),
        ("ops", {"limits": {**LIMITS, "second_review": False}}, 422),
        ("ops", {"limits": {**LIMITS, "who_can_ok": "bot_managers"}}, 422),
        ("ops", {"limits": {"access": "read_write", "mode": "on_their_own"}}, 422),
    ],
)
def test_a_draft_that_is_too_wide_is_refused(api, agent_ops, bot, body, status):
    mailbox(api)
    sent = {k: v for k, v in terms(**body).items() if v is not None}
    res = asked(api, agent_ops, f"bots/{bot}/mail-mandates", sent)
    assert res.status_code == status, res.text
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM mail_mandates").fetchone()[0] == 0


def test_a_bot_never_drafts_one_and_a_bot_on_two_mailboxes_gets_none(api, agent_ops):
    box = mailbox(api, SHARED)
    mailbox(api)
    token = setup_attempt(api, "ops")[2]["token"]
    assert api.post("/api/v2/bots/ops/mail-mandates", json=terms(), headers=headers(token)).status_code == 403
    write(api, lambda c: MA.grant(c, "human:ana", box["id"], "bot", "ops", "read"))
    assert asked(api, agent_ops, "bots/ops/mail-mandates", terms()).json()["error"]["code"] == "other_mailbox"


# -------------------------------------------------------------------------------------------------- inside it
def test_a_setup_inside_it_applies_with_one_notice_and_no_card(api, agent_ops):
    mailbox(api)
    mandate = signed(api, agent_ops)
    setup = used(api, agent_ops, mandate)
    assert setup["state"] == "active" and state(api) == ("read_write", OUTREACH)
    assert len(cards(api, "human:ana", "mail_setup:" + setup["id"])) == 1  # one notice, and nothing asks her
    shown = get(api, "mail-setups/" + setup["id"])
    lines = {line["setting"]: (line["before"], line["after"]) for line in shown["lines"]}
    assert lines["access"] == ("none", "read_write") and lines["daily_cap"] == (50, 20)
    assert not shown["may_confirm"]


def test_no_notice_of_it_names_the_bot_the_mailbox_or_a_person(api, agent_ops):
    """Its words reach notifications and search as plain text; only the card, read with its reader's rights, says more.
    The message that asks a signer names both: they must know what their yes does."""
    mailbox(api)
    mandate = signed(api, agent_ops)
    setup = used(api, agent_ops, mandate)
    said = [
        *cards(api, "human:ana", MM.CARD + mandate["id"])[1:],
        *cards(api, "human:ana", "mail_setup:" + setup["id"]),
    ]
    assert len(said) == 2
    for text in said:
        assert not any(name in text.lower() for name in ("acme", "ana", "ops bot", "outreach")), text


def test_every_record_of_a_use_names_the_agent_and_the_mandate_never_a_confirm(api, agent_ops):
    mailbox(api)
    mandate = signed(api, agent_ops)
    setup = used(api, agent_ops, mandate)
    applied = audit(api, setup)[-1]
    under = applied["mandate"]
    assert applied["event"] == "applied" and "confirms" not in applied
    assert (under["id"], under["content_sha256"]) == (mandate["id"], mandate["content_sha256"])
    assert under["agent"] == "botops" and set(under["signers"].values()) == {"human:ana"}
    assert setup["mandate"] == under and {p["confirmed_by"] for p in setup["parts"]} == {None}
    with api.app.state.store.read() as c:
        found = c.execute(
            "SELECT actor, detail FROM events WHERE action IN ('email.policy','mailbox.access_granted')"
        ).fetchall()
        assert len(found) == 2 and {r["actor"] for r in found} == {"bot:botops"}
        assert all(json.loads(r["detail"])["mandate"]["id"] == mandate["id"] for r in found)
        assert c.execute("SELECT granted_by FROM mailbox_accesses").fetchone()[0] == "bot:botops"
        assert c.execute("SELECT updated_by FROM email_sending_policies").fetchone()[0] == "bot:botops"
        assert {r[0] for r in c.execute("SELECT written_by FROM mail_value_writes")} == {"bot:botops"}
    use = events(api, mandate)[-1]
    assert (use["event"], use["actor"], use["setup"], use["asked_by"]) == (
        "used",
        "bot:botops",
        setup["id"],
        "human:ana",
    )


def test_no_notice_no_setup(api, agent_ops, monkeypatch):
    mailbox(api)
    mandate = signed(api, agent_ops)
    real = H.say

    def say(c, actor, target, text, **kw):
        if text == MM.USED_WORDS:
            raise Problem("down", "The notice was not written", 503)
        return real(c, actor, target, text, **kw)

    monkeypatch.setattr(H, "say", say)
    res = asked(api, agent_ops, "bots/ops/mail-setups", {**INSIDE, "mandate": mandate["id"]})
    assert res.status_code == 503 and state(api) == ("none", {})
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM mail_mandate_uses").fetchone()[0] == 0


# ------------------------------------------------------------------------------------------------- outside it
@pytest.mark.parametrize(
    "body, why",
    [
        ({"policy": {**OUTREACH, "daily_cap": 21}}, "Daily cap (agent) would end looser than 20"),
        ({"policy": {**OUTREACH, "to": "anyone"}}, "To would end looser than Known addresses"),
        ({"policy": {**OUTREACH, "mode": "on_their_own"}}, "Sending would end looser than Ask first"),
        ({"policy": {**OUTREACH, "undo_seconds": 300}}, "does not cover undo_seconds"),
        ({"policy": {**OUTREACH, "ask_lint": True}}, "does not cover ask_lint"),
        ({"policy": {}}, "would end looser than"),  # leaves the limited settings at the looser defaults
        ({"ends_at": "2099-01-01T00:00:00Z"}, "it ends after the mandate does"),
    ],
)
def test_a_setup_past_a_limit_is_not_trimmed_but_waits_for_a_confirm(api, agent_ops, body, why):
    mailbox(api)
    mandate = signed(api, agent_ops)
    setup = used(api, agent_ops, mandate, {**INSIDE, **body})
    confirm_card(api, mandate, setup, why)
    assert state(api) == ("none", {}) and standing(api, mandate) == "active"
    assert confirm(api, setup).json()["state"] == "active"  # her own click still applies it


def test_another_mailbox_or_an_unknown_mandate_waits_for_a_confirm(api, agent_ops):
    mailbox(api)
    mailbox(api, SHARED)
    mandate = signed(api, agent_ops)
    confirm_card(api, mandate, used(api, agent_ops, mandate, {**INSIDE, "mailbox": SHARED}), "another agent or mailbox")
    unknown = used(api, agent_ops, {"id": "no-such-mandate"})
    assert unknown["state"] == "proposed" and unknown["mandate_refused"] == "there is no such mandate"


def test_a_new_use_replaces_the_one_before_it_and_keeps_what_that_one_found(api, agent_ops):
    mailbox(api)
    rules(api, "bot:ops", daily_cap=5)
    mandate = signed(api, agent_ops)
    first = used(api, agent_ops, mandate)
    assert state(api)[1]["daily_cap"] == 20
    second = used(api, agent_ops, mandate, {**INSIDE, "policy": {**OUTREACH, "daily_cap": 10}})
    assert second["state"] == "active" and state(api) == ("read_write", {**OUTREACH, "daily_cap": 10})
    lines = {line["setting"]: (line["before"], line["after"]) for line in second["lines"]}
    assert lines["daily_cap"] == (20, 10) and lines["access"] == ("read_write", "read_write")
    assert get(api, "mail-setups/" + first["id"])["state"] == "revoked" and standing(api, mandate) == "active"
    assert events(api, mandate)[-1]["replaced"] == [first["id"]]
    decide(api, mandate, "revoke")
    assert state(api)[0] == "none" and state(api)[1]["daily_cap"] == 5


def test_a_replacing_use_says_what_it_no_longer_sets(api, agent_ops):
    """Settings only the setup before it changed go back, and the notice says so."""
    mailbox(api)
    rules(api, "bot:ops", what="replies_only", to="internal", daily_cap=5)
    mandate = signed(api, agent_ops)
    used(api, agent_ops, mandate)
    second = used(api, agent_ops, mandate, {"mailbox": ANA, "policy": {"daily_cap": 10}})
    assert second["state"] == "active" and state(api)[0] == "none"
    assert get(api, "mail-setups/" + second["id"])["lines"] == [
        {"setting": "access", "before": "read_write", "after": "none"},
        {"setting": "daily_cap", "before": 20, "after": 10},
        {"setting": "to", "before": "known_addresses", "after": "internal"},
        {"setting": "what", "before": "replies_and_new", "after": "replies_only"},
    ]


def test_a_use_that_fails_leaves_the_one_before_it_in_force(api, agent_ops, monkeypatch):
    mailbox(api)
    mandate = signed(api, agent_ops)
    first = used(api, agent_ops, mandate)
    before = state(api)

    def fails(*_a, **_kw):
        raise MS.PartFailed("policy", Problem("down", "The rules could not be written", 503))

    monkeypatch.setattr(MS, "_write", fails)
    second = used(api, agent_ops, mandate, {**INSIDE, "policy": {**OUTREACH, "daily_cap": 10}})
    confirm_card(api, mandate, second, "could not be written")
    assert state(api) == before and get(api, "mail-setups/" + first["id"])["state"] == "active"
    assert standing(api, mandate) == "active"


# Every value a setup can give each sending setting that is one of a list, or a number either side of the limit.
VALUES = {
    "mode": MS.ORDER["mode"],
    "what": MS.ORDER["what"],
    "to": MS.ORDER["to"],
    "daily_cap": (0, 20, 21, 5000),
    "max_outside_recipients": (0, 5, 100),
    "undo_seconds": (0, 600),
    "pacing_seconds": (0, 600),
}


@pytest.mark.parametrize("key", sorted(set(S.DEFAULTS) - set(S.LISTS)))
def test_no_setting_ends_looser_than_the_mandate_whether_named_or_left_out(api, agent_ops, key):
    """For each sending setting: any value a setup gives it, and the loosest one already there when it is left out."""
    mailbox(api)
    values = VALUES.get(key) or ((True, False) if isinstance(S.DEFAULTS[key], bool) else ())
    if not values:
        with pytest.raises(ValidationError):  # who may approve and the wider caps are no mandate's to give
            MM.Limits(access="read", **{key: "x"})
        return
    mandate = signed(api, agent_ops)
    limits = {**LIMITS, "mode": "ask_first"}
    stood = _effective(api)[key]
    for value in values:
        setup = used(api, agent_ops, mandate, {**INSIDE, "policy": {**OUTREACH, key: value}})
        now = _effective(api)[key]
        if key not in limits:
            assert setup["state"] == "proposed" and now == stood
        else:
            assert not MS.looser(key, limits[key], now if setup["state"] == "active" else limits[key])
            assert (setup["state"] == "active") == (not MS.looser(key, limits[key], value))
    if key in limits:
        left_out = {k: v for k, v in OUTREACH.items() if k != key}
        decide(api, mandate, "revoke")
        with api.app.state.store.transaction() as c:
            c.execute("DELETE FROM email_sending_policies WHERE scope='bot:ops'")
        loosest = {"mode": "on_their_own", "what": "replies_and_new", "to": "anyone", "daily_cap": 5000}[key]
        rules(api, "bot:ops", **{key: loosest})
        again = signed(api, agent_ops)
        setup = used(api, agent_ops, again, {**INSIDE, "policy": left_out})
        assert (setup["state"] == "active") == (not MS.looser(key, limits[key], loosest)), setup


# -------------------------------------------------------------------------------------- whose message started it
def test_only_a_signers_own_typed_message_starts_a_use(api, agent_ops):
    mailbox(api)
    mandate = signed(api, agent_ops)
    confirm_card(api, mandate, used(api, agent_ops, mandate, person="ben-test"), "a message a signer typed")
    personal = post(api, "me/tokens", {"label": "Mine"}, token="ana-test")["token"]
    confirm_card(api, mandate, used(api, agent_ops, mandate, person=personal), "a message a signer typed")
    direct = post(api, "bots/ops/mail-setups", {**INSIDE, "mandate": mandate["id"]})  # her own call, no Agent Ops
    assert direct["state"] == "proposed" and "not asked by a person" in direct["mandate_refused"]
    assert state(api) == ("none", {})


def test_the_servers_local_owner_token_starts_no_use(api, agent_ops):
    mailbox(api)
    signed(api, agent_ops)
    sent = post(api, "chat/botops", {"text": "Set ops up"})

    def noted(c):
        return c.execute("SELECT count(*) FROM mail_mandate_asks").fetchone()[0]

    assert write(api, noted) == 1
    write(api, lambda c: c.execute("DELETE FROM mail_mandate_asks"))
    typed = {"who": Identity("human:ana", "owner", ANA, local_bearer=True), "auth": None, "text": "", "attached": False}
    write(api, lambda c: MM.note_ask(c, typed, sent))
    assert write(api, noted) == 0


@pytest.mark.parametrize(
    "change, why",
    [
        ("UPDATE messages SET edited_at=:now WHERE id=:id", "edited or deleted"),
        ("UPDATE messages SET body='Something else' WHERE id=:id", "edited or deleted"),
        ("UPDATE messages SET deleted_at=:now WHERE id=:id", "edited or deleted"),
        ("UPDATE mail_mandate_asks SET sent_at=:old WHERE message_id=:id", "over 24 hours old"),
    ],
)
def test_an_edited_or_old_message_starts_no_use(api, agent_ops, change, why):
    mailbox(api)
    mandate = signed(api, agent_ops)
    # signed two days ago, so that a message a day old came after it
    write(api, lambda c: c.execute("UPDATE mail_mandates SET signed_at=?", (H.shift(H.now(), days=-2),)))
    lent = turn(api, agent_ops, person="ana-test", text="Set ops up on my mailbox")

    def edit(c):
        mid = c.execute("SELECT message_id FROM mail_mandate_asks").fetchone()[0]
        c.execute(change, {"id": mid, "now": H.now(), "old": H.shift(H.now(), hours=-25)})

    write(api, edit)
    res = act(api, lent, "POST", "bots/ops/mail-setups", {**INSIDE, "mandate": mandate["id"]})
    # A request the platform already refuses for such a message applies nothing either.
    if res.status_code == 200:
        confirm_card(api, mandate, res.json(), why)
    else:
        assert res.status_code == 403, res.text
    assert state(api) == ("none", {})


def test_one_message_starts_one_use(api, agent_ops):
    mailbox(api)
    mandate = signed(api, agent_ops)
    lent = turn(api, agent_ops, person="ana-test", text="Set ops up on my mailbox")
    body = {**INSIDE, "ends_at": H.shift(H.now(), days=1), "mandate": mandate["id"]}
    first = act(api, lent, "POST", "bots/ops/mail-setups", body).json()
    assert first["state"] == "active", first
    write(api, lambda c: MS.revoke(c, None, None, first["id"], why=MS.EXPIRED))  # its own end keeps the mandate
    assert standing(api, mandate) == "active"
    second = act(api, lent, "POST", "bots/ops/mail-setups", {**body, "ends_at": H.shift(H.now(), days=2)}).json()
    confirm_card(api, mandate, second, "already used")


# ---------------------------------------------------------------------------------- what changed since the signing
def test_a_persons_change_since_the_signing_waits_for_a_confirm(api, agent_ops):
    box = mailbox(api)
    mandate = signed(api, agent_ops)
    rules(api, "bot:ops", daily_cap=5)
    rules(api, "bot:ops", inherit=True)  # put back by hand: still changed
    confirm_card(api, mandate, used(api, agent_ops, mandate), "Daily cap (agent) was changed since")
    write(api, lambda c: MA.grant(c, "human:ana", box["id"], "bot", "ops", "read"))
    assert "was changed since" in used(api, agent_ops, mandate)["mandate_refused"]


@pytest.mark.parametrize("scope", ["company", "inbox:" + ANA])
def test_a_company_or_inbox_rule_changed_since_waits_for_a_confirm(api, agent_ops, scope):
    mailbox(api)
    mandate = signed(api, agent_ops)
    rules(api, scope, undo_seconds=60)
    confirm_card(api, mandate, used(api, agent_ops, mandate), "the company's or the inbox's sending rules")


def test_a_second_mailbox_waits_for_a_confirm(api, agent_ops):
    mailbox(api)
    other = mailbox(api, SHARED)
    mandate = signed(api, agent_ops)
    write(api, lambda c: MA.grant(c, "human:ana", other["id"], "bot", "ops", "read"))
    confirm_card(api, mandate, used(api, agent_ops, mandate), "the mailboxes the agent uses")


def _effective(api):
    with api.app.state.store.read() as c:
        return S.effective(c, ANA, "ops")


def test_new_blocked_recipients_and_handles_do_not_stop_a_use_and_stay(api, agent_ops):
    mailbox(api)
    mandate = signed(api, agent_ops)
    rules(api, "company", blocked_recipients=["no@example.com"], owner_handles=["vip@example.com"])
    rules(api, "bot:ops", blocked_recipients=["never@example.com"])
    lists = {key: _effective(api)[key] for key in S.LISTS}
    assert lists["blocked_recipients"] and lists["owner_handles"]
    assert used(api, agent_ops, mandate)["state"] == "active"
    assert {key: _effective(api)[key] for key in S.LISTS} == lists
    decide(api, mandate, "revoke")
    assert {key: _effective(api)[key] for key in S.LISTS} == lists


def test_a_company_never_stays_a_never(api, agent_ops):
    mailbox(api)
    rules(api, "company", mode="never")
    mandate = signed(api, agent_ops)
    assert used(api, agent_ops, mandate)["state"] == "active"
    for _ in range(2):  # while it is in force, and after it ended
        assert _effective(api)["mode"] == "never"
        decide(api, mandate, "revoke")


# -------------------------------------------------------------------------------------------------- how it ends
def ended(api, mandate, setup, as_state="revoked"):
    """Over, with its setup undone: the access is gone and the tighter values stay, never looser than before."""
    assert standing(api, mandate) == as_state
    level, layer = state(api)
    assert level == "none" and layer["daily_cap"] == 20 and layer["to"] == "known_addresses" and "what" not in layer
    with api.app.state.store.read() as c:
        assert MS._row(c, setup["id"])["state"] == "revoked"


def test_revoking_it_undoes_its_setup_and_no_agent_can(api, agent_ops):
    mailbox(api)
    mandate = signed(api, agent_ops)
    setup = used(api, agent_ops, mandate)
    assert asked(api, agent_ops, f"mail-mandates/{mandate['id']}/revoke", {}).status_code == 403
    assert decide(api, mandate, "revoke", "cara-test").status_code == 403
    assert decide(api, mandate, "revoke").status_code == 200
    ended(api, mandate, setup)
    assert (events(api, mandate)[-1]["event"], events(api, mandate)[-1]["actor"]) == ("revoked", "human:ana")
    assert "revoked" in used(api, agent_ops, mandate)["mandate_refused"]


def test_revoking_its_setup_ends_the_mandate(api, agent_ops):
    mailbox(api)
    mandate = signed(api, agent_ops)
    setup = used(api, agent_ops, mandate)
    post(api, f"mail-setups/{setup['id']}/revoke", {})
    ended(api, mandate, setup)


def test_the_hourly_sweep_ends_an_expired_one_with_its_setup(api, agent_ops):
    mailbox(api)
    mandate = signed(api, agent_ops)
    setup = used(api, agent_ops, mandate)
    write(api, lambda c: c.execute("UPDATE mail_mandates SET expires_at=?", (H.shift(H.now(), minutes=-1),)))
    assert MS.sweep in scheduler.HOURLY_SWEEPS
    MS.sweep(api.app.state.store)
    ended(api, mandate, setup, "expired")


def test_an_expired_one_allows_nothing_before_the_sweep(api, agent_ops):
    mailbox(api)
    mandate = signed(api, agent_ops)
    write(api, lambda c: c.execute("UPDATE mail_mandates SET expires_at=?", (H.shift(H.now(), minutes=-1),)))
    confirm_card(api, mandate, used(api, agent_ops, mandate), "the mandate is expired")
    assert standing(api, mandate) == "expired"


@pytest.mark.parametrize("why", ["expired", "revoked"])
def test_the_card_after_a_mandate_ended_unswept_is_of_the_values_it_left(api, agent_ops, why):
    """The mandate's own setup is undone first, so the setup that then waits can still be confirmed."""
    mailbox(api)
    rules(api, "bot:ops", daily_cap=5)
    mandate = two_signers(api, agent_ops, box=False)
    first = used(api, agent_ops, mandate)
    if why == "expired":
        write(api, lambda c: c.execute("UPDATE mail_mandates SET expires_at=?", (H.shift(H.now(), minutes=-1),)))
    else:
        post(api, "access/humans/ben", {"role": "member"})
    setup = used(api, agent_ops, mandate, {**INSIDE, "policy": {**OUTREACH, "daily_cap": 10}})
    confirm_card(api, mandate, setup, "the mandate is " + why)
    assert get(api, "mail-setups/" + first["id"])["state"] == "revoked" and state(api)[1]["daily_cap"] == 5
    assert setup["policy"]["daily_cap"] == {"before": 5, "after": 10}
    assert confirm(api, setup).json()["state"] == "active"
    assert state(api)[1]["daily_cap"] == 10


def two_signers(api, agent_ops, box=True):
    """Ana's mailbox, and Ben the admin who signs the sending rules before her."""
    if box:
        mailbox(api)
    draft = drafted(api, agent_ops)
    assert decide(api, draft, token="ben-test").json()["state"] == "draft"
    assert decide(api, draft).json()["state"] == "active"
    return draft


@pytest.mark.parametrize("swept", [True, False])
def test_a_signer_who_lost_the_right_ends_it(api, agent_ops, swept):
    mandate = two_signers(api, agent_ops)
    setup = None if not swept else used(api, agent_ops, mandate)
    post(api, "access/humans/ben", {"role": "member"})
    if swept:
        MS.sweep(api.app.state.store)
        ended(api, mandate, setup)
    else:
        confirm_card(api, mandate, used(api, agent_ops, mandate), "the mandate is revoked")
        assert state(api) == ("none", {})


def test_a_signer_who_leaves_ends_it_at_once(api, agent_ops):
    mandate = two_signers(api, agent_ops)
    setup = used(api, agent_ops, mandate)
    write(api, lambda c: MS.end_for(c, MS.PERSON_LEFT, person_id="ben"))
    ended(api, mandate, setup)


@pytest.mark.parametrize("gone", ["bot", "mailbox"])
def test_an_archived_bot_or_a_stopped_mailbox_ends_it_at_once(api, agent_ops, gone):
    box = mailbox(api)
    mandate = signed(api, agent_ops)
    setup = used(api, agent_ops, mandate)
    if gone == "bot":
        write(api, lambda c: MS.end_for(c, MS.BOT_ARCHIVED, bot="ops"))
    else:
        write(api, lambda c: MA.stop(c, "human:ana", box["id"]))
    ended(api, mandate, setup)


def test_a_draft_nobody_signs_lapses(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    write(api, lambda c: c.execute("UPDATE mail_mandates SET draft_expires_at=?", (H.shift(H.now(), minutes=-1),)))
    assert decide(api, draft).status_code == 409
    MS.sweep(api.app.state.store)
    assert standing(api, draft) == "voided"


# ----------------------------------------------------------------------------------------------------- reading it
def test_who_reads_it(api, agent_ops):
    box = mailbox(api)
    mandate = signed(api, agent_ops)
    used(api, agent_ops, mandate)
    for path in ("bots/ops/mail-mandates", f"mailboxes/{box['id']}/mail-mandates"):
        (seen,) = get(api, path)["mandates"]
        assert (seen["id"], seen["uses_total"], len(seen["uses"])) == (mandate["id"], 1, 1)
        assert get(api, path, "cara-test")["mandates"] == []
    assert get(api, "mail-mandates/" + mandate["id"])["history"]
    get(api, "mail-mandates/" + mandate["id"], "cara-test", expected=404)
    # Agent Ops reads it as the person it works for, so it tells nobody a mandate they may not read.
    for person, count in (("ana-test", 1), ("cara-test", 0)):
        read = asked(api, agent_ops, "bots/ops/mail-mandates", None, person, "What may you do?", "GET")
        assert len(read.json()["mandates"]) == count
    with api.app.state.store.read() as c:
        row = MM._row(c, mandate["id"])
        assert MM._reads(c, api.app.state.auth, Identity("bot:botops", "bot"), row)
        assert not MM._reads(c, api.app.state.auth, Identity("bot:ops", "bot"), row)


# ---------------------------------------------------------------------- checks already off, and a tighter inbox rule
ALONE = {**LIMITS, "mode": "on_their_own", "max_outside_recipients": 5}
CHECKS = ("second_review", "ask_legal_money", "ask_attachments", "ask_lint")


@pytest.mark.parametrize("scope", ["company", "inbox:" + ANA, "bot:ops"])
@pytest.mark.parametrize("check", CHECKS)
def test_sending_on_its_own_is_not_signed_while_a_check_is_off(api, agent_ops, scope, check):
    mailbox(api)
    rules(api, scope, **{check: False})
    draft = drafted(api, agent_ops, terms(ALONE))
    assert decide(api, draft).json()["error"]["code"] == "checks_off"
    assert standing(api, draft) == "draft"


def test_a_check_on_only_for_the_inbox_is_off_for_sends_from_none(api, agent_ops):
    mailbox(api)
    rules(api, "company", ask_lint=False)
    rules(api, "inbox:" + ANA, ask_lint=True)
    draft = drafted(api, agent_ops, terms(ALONE))
    assert decide(api, draft).json()["error"]["code"] == "checks_off"


def test_a_mandate_signed_before_a_check_went_off_allows_no_use(api, agent_ops):
    mailbox(api)
    mandate = signed(api, agent_ops, terms(ALONE))
    setup = {"ends_at": None, "policy": {}, "access": None}
    with api.app.state.store.transaction() as c:
        row = MM._row(c, mandate["id"])
        assert MM.CHECKS["second_review"] not in MM._outside_limits(c, row, setup)
    rules(api, "bot:ops", second_review=False)
    with api.app.state.store.transaction() as c:
        assert MM.CHECKS["second_review"] in MM._outside_limits(c, row, setup)


def test_sending_on_its_own_applies_with_every_check_on(api, agent_ops):
    mailbox(api)
    mandate = signed(api, agent_ops, terms(ALONE))
    policy = {**OUTREACH, "mode": "on_their_own", "max_outside_recipients": 5}
    assert used(api, agent_ops, mandate, {**INSIDE, "policy": policy})["state"] == "active"


@pytest.mark.parametrize("key, before", [("daily_cap", 5), ("to", "internal")])
def test_ending_it_leaves_no_value_looser_than_the_inbox_rule_gave(api, agent_ops, key, before):
    mailbox(api)
    rules(api, "inbox:" + ANA, **{key: before})
    mandate = signed(api, agent_ops)
    used(api, agent_ops, mandate)
    decide(api, mandate, "revoke")
    assert _effective(api)[key] == before
