"""Signing a mailbox mandate by a typed yes (backend/modules/channels/mail/mail_mandate.py): the word alone, as a reply
to the message in which Tico asked that person, sent by them while signed in to Tico. Synthetic accounts only.

The fixture's team: Ana is the owner, Ben an admin, Cara a member. Bot `ops` plays Outreach.
"""

import pytest

from backend.auth import Identity
from backend.modules.channels.mail import email_sending as S
from backend.modules.channels.mail import mail_mandate as MM
from backend.store import H, Problem
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.api import claim, headers, post, setup_attempt
from backend.tests.helpers.mail_mandate import (
    INSIDE,
    ask,
    cards,
    decide,
    drafted,
    events,
    reply,
    said,
    signed,
    standing,
    terms,
    used,
)
from backend.tests.helpers.mail_setup import ANA, OUTREACH, mailbox, state
from backend.tests.helpers.member_bots import agent_ops  # noqa: F401  (fixture)
from backend.tests.helpers.org_rule_check import COLOR, color_rule, ruled  # noqa: F401  (fixture)

ANA_IN = Identity("human:ana", "owner", ANA)


def write(api, change):
    with api.app.state.store.transaction() as c:
        return change(c)


def count(api, sql, *args):
    with api.app.state.store.read() as c:
        return c.execute(sql, args).fetchone()[0]


def jobs(api):
    return count(api, "SELECT count(*) FROM jobs WHERE bot_id='botops'")


def asks(api):
    return count(api, "SELECT count(*) FROM mail_mandate_asks")


def refused(api, draft, rule, actor="human:ana", signs="{}"):
    """Nothing was signed, and the last audit row says who tried and why."""
    last = events(api, draft)[-1]
    assert (last["event"], last["rule"], last["actor"]) == ("refused", rule, actor), last
    assert count(api, "SELECT signs FROM mail_mandates WHERE id=?", draft["id"]) == signs
    assert last["draft"]
    return last


def say_as(api, who, draft, text="yes", chat=None):
    """`who` posts a reply to Ana's draft through the write every route shares, marked as that request marks it."""
    to = ask(api, draft)

    def send(c):
        with H.typed_by(api.app.state.auth, who, text):
            return H.say(c, who.actor, "bot:botops", text, conversation_id=chat or to["chat"], in_reply_to=to["id"])

    return write(api, send)


# ------------------------------------------------------------------------------------------------------ it signs
def test_the_draft_says_what_yes_does_in_a_chat_only_its_signer_and_the_agent_read(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    to = ask(api, draft)
    first = to["body"].splitlines()[0]
    assert ANA in first and MM._day(draft["expires_at"]) in first and "yes" in first.lower()
    with api.app.state.store.read() as c:
        assert MM._own_chat(c, to["chat"], "human:ana") and not MM._own_chat(c, to["chat"], "human:ben")


@pytest.mark.parametrize("text", ["yes", "Yes", " YES. "])
def test_a_typed_yes_signs_as_a_click_does_and_is_answered_at_once(api, agent_ops, text):
    mailbox(api)
    draft = drafted(api, agent_ops)
    to = ask(api, draft)
    sent = reply(api, to, text)
    assert standing(api, draft) == "active" and state(api) == ("none", {})
    active = events(api, draft)[-1]
    assert active["event"] == "active" and set(active["signs"]) == {"access", "policy"}
    for sign in active["signs"].values():
        assert sign == {
            "by": "human:ana",
            "at": sign["at"],
            "how": "yes",
            "content_sha256": draft["content_sha256"],
            "draft": to["id"],
            "reply": sent["id"],
        }
    signing = events(api, draft)[-2]
    assert (signing["event"], signing["how"], signing["draft"], signing["reply"]) == (
        "signed",
        "yes",
        to["id"],
        sent["id"],
    )
    answer = cards(api, "human:ana", MM.CARD + draft["id"])
    assert len(answer) == 2 and answer[-1].startswith("Signed.") and MM._day(draft["expires_at"]) in answer[-1]


def test_the_yes_starts_no_run_no_setup_and_is_never_the_message_that_asks_for_a_use(api, agent_ops):
    mailbox(api)
    signed(api, agent_ops)  # an older mandate of hers is in force
    write(api, lambda c: c.execute("UPDATE mail_mandates SET state='revoked'"))
    draft = drafted(api, agent_ops)
    write(api, lambda c: c.execute("DELETE FROM mail_mandate_asks"))
    before = jobs(api)
    sent = reply(api, ask(api, draft))
    assert standing(api, draft) == "active" and asks(api) == 0
    assert jobs(api) == before  # nor does Tico's answer in that chat
    assert count(api, "SELECT count(*) FROM mail_setups") == 0
    write(api, lambda c: c.execute("UPDATE mail_mandates SET state='active' WHERE id=?", (draft["id"],)))
    assert reply(api, ask(api, draft), "yes please, and set it up")["id"] and asks(api) == 0  # nor any reply to a draft
    assert jobs(api) == before + 1  # which still reaches Agent Ops, as any message does
    assert sent["id"]


def test_a_new_message_after_the_yes_starts_a_use_with_no_click(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    to = ask(api, draft)
    reply(api, to)
    post(api, f"threads/{to['chat']}/messages", {"text": "Now set ops up on my mailbox"}, token="ana-test")
    lent = claim(api, agent_ops, "botops")
    setup = act(api, lent, "POST", "bots/ops/mail-setups", {**INSIDE, "mandate": draft["id"]}).json()
    assert setup["state"] == "active", setup
    assert state(api) == ("read_write", OUTREACH)


def test_the_same_yes_sent_twice_signs_once(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    to = ask(api, draft)
    body = {"text": "yes", "in_reply_to": to["id"]}
    for _ in range(2):
        res = api.post(
            f"/api/v2/threads/{to['chat']}/messages",
            json=body,
            headers={**headers("ana-test"), "Idempotency-Key": "one-yes"},
        )
        assert res.status_code == 200, res.text
    assert [e["event"] for e in events(api, draft)] == ["drafted", "signed", "active"]
    reply(api, to, "Yes")
    assert [e["event"] for e in events(api, draft)][:3] == ["drafted", "signed", "active"]
    assert "already signed" in said(api)


def test_changing_the_yes_later_changes_nothing(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    sent = reply(api, ask(api, draft))
    for text in ("no", "yes"):
        res = api.patch(f"/api/v2/messages/{sent['id']}", json={"text": text}, headers=headers("ana-test"))
        assert res.status_code == 200, res.text
    assert api.delete(f"/api/v2/messages/{sent['id']}", headers=headers("ana-test")).status_code == 200
    assert standing(api, draft) == "active" and events(api, draft)[-1]["event"] == "active"


def two_drafts(api, agent_ops):
    """A bot Ana's mailbox and Ben, a member, share: Ben signs for his mailbox, an admin for the sending rules."""
    mailbox(api, "ben@acme.example", person="ben")
    post(api, "access/humans/ben", {"role": "member"})
    return drafted(api, agent_ops, terms(mailbox="ben@acme.example"), person="ben-test")


@pytest.mark.parametrize("second", ["yes", "click"])
def test_two_signers_each_answer_their_own_draft(api, agent_ops, second):
    mailbox_draft = two_drafts(api, agent_ops)
    hers, his = ask(api, mailbox_draft, "ana"), ask(api, mailbox_draft, "ben")
    assert hers["chat"] != his["chat"]
    reply(api, his, token="ben-test")
    assert standing(api, mailbox_draft) == "draft" and "until" in said(api, "ben")
    if second == "yes":
        reply(api, hers)
    else:
        assert decide(api, mailbox_draft).status_code == 200
    assert standing(api, mailbox_draft) == "active"
    signs = events(api, mailbox_draft)[-1]["signs"]
    assert {part: (sign["by"], sign["how"]) for part, sign in signs.items()} == {
        "access": ("human:ben", "yes"),
        "policy": ("human:ana", second),
    }


# ----------------------------------------------------------------------------------------------- who it is not from
@pytest.mark.parametrize(
    "who",
    [
        Identity("human:ana", "owner", ANA, via="assistant", task_actor="bot:assistant"),
        Identity("human:ana", "owner", ANA, via="botops", task_actor="bot:botops"),
        Identity("human:ana", "owner", ANA, via_token=True),
        Identity("human:ana", "owner", ANA, local_bearer=True),
        Identity("human:ana", "owner", ANA, support="full"),
        Identity("human:ana", "owner", ANA, view="human:ben"),
    ],
    ids=["assistant", "agent-ops", "token", "local-owner", "support", "view-as"],
)
def test_a_yes_in_her_name_that_is_not_her_own_sign_in_signs_nothing(api, agent_ops, who):
    mailbox(api)
    draft = drafted(api, agent_ops)
    say_as(api, who, draft)
    refused(api, draft, "own_reply")
    assert said(api).startswith("Not signed.")


def test_a_yes_by_her_personal_token_signs_nothing(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    token = post(api, "me/tokens", {"label": "Mine"}, token="ana-test")["token"]
    reply(api, ask(api, draft), token=token)
    assert refused(api, draft, "own_reply")["via"] == "token"


def test_a_yes_written_in_her_name_with_no_request_of_hers_signs_nothing(api, agent_ops):
    """As Slack, a channel or Tico itself writes a person's message."""
    mailbox(api)
    draft = drafted(api, agent_ops)
    to = ask(api, draft)
    write(api, lambda c: H.say(c, "human:ana", "bot:botops", "yes", conversation_id=to["chat"], in_reply_to=to["id"]))
    refused(api, draft, "own_reply")


def test_a_bots_yes_signs_nothing(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    to = ask(api, draft)
    write(api, lambda c: H.say(c, "bot:botops", "human:ana", "yes", conversation_id=to["chat"], in_reply_to=to["id"]))
    refused(api, draft, "own_reply", "bot:botops")
    token = setup_attempt(api, "ops")[2]["token"]
    res = api.post(
        "/api/v2/messages", json={"to": "human:ana", "text": "yes", "in_reply_to": to["id"]}, headers=headers(token)
    )
    if res.status_code == 200:
        refused(api, draft, "own_reply", "bot:ops")
    assert standing(api, draft) == "draft"


def test_another_persons_yes_signs_nothing(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    to = ask(api, draft)
    reply(api, to, token="ben-test", expected=404)  # he cannot even see her chat
    refused(api, draft, "not_yours", "human:ben")
    post(api, "messages", {"to": "bot:botops", "text": "yes", "in_reply_to": to["id"]}, token="ben-test", expected=404)
    refused(api, draft, "not_yours", "human:ben")
    assert ANA not in said(api, "ben")
    ben = Identity("human:ben", "owner", "ben@acme.example")  # an admin: he could sign the sending rules by a click

    def send(c):
        with H.typed_by(api.app.state.auth, ben, "yes"):
            H.say(c, "human:ben", "bot:botops", "yes", in_reply_to=to["id"])

    write(api, send)
    refused(api, draft, "not_yours", "human:ben")


def test_no_client_makes_a_message_look_like_a_draft(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    for path in ("messages", "chat/botops"):
        body = {"text": "Reply yes", "refs": {"shows": [MM.CARD + draft["id"]]}}
        res = api.post(
            f"/api/v2/{path}",
            json={**body, **({"to": "bot:botops"} if path == "messages" else {})},
            headers=headers("ana-test"),
        )
        assert res.status_code == 422, res.text


# ----------------------------------------------------------------------------------------------- what it is not to
def test_a_yes_that_answers_no_draft_is_an_ordinary_message(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    to = ask(api, draft)
    look = write(api, lambda c: H.say(c, "bot:botops", "human:ana", to["body"], conversation_id=to["chat"]))
    before = events(api, draft)
    reply(api, {"id": look["id"], "chat": to["chat"]})
    post(api, f"threads/{to['chat']}/messages", {"text": "Yes"}, token="ana-test")
    assert standing(api, draft) == "draft" and events(api, draft) == before


def test_a_yes_to_a_replaced_draft_signs_neither(api, agent_ops):
    mailbox(api)
    old = drafted(api, agent_ops)
    new = drafted(api, agent_ops, terms(days=20))
    reply(api, ask(api, old))
    refused(api, old, "not_open")
    assert standing(api, new) == "draft" and [e["event"] for e in events(api, new)] == ["drafted"]


def test_a_yes_a_day_late_signs_nothing_but_the_button_still_does(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    write(api, lambda c: c.execute("UPDATE mail_mandate_drafts SET sent_at=?", (H.shift(H.now(), hours=-24),)))
    reply(api, ask(api, draft))
    refused(api, draft, "too_old")
    assert decide(api, draft).json()["state"] == "active"


def test_a_yes_to_a_deleted_draft_signs_nothing_and_says_so(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    to = ask(api, draft)
    write(api, lambda c: c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (H.now(), to["id"])))
    reply(api, to, expected=422)
    refused(api, draft, "deleted")
    assert "deleted" in said(api)
    assert len(events(api, draft)) == 2
    body = {"to": "bot:botops", "conversation_id": to["chat"], "text": "yes", "in_reply_to": to["id"]}
    api.post("/api/v2/messages", json=body, headers=headers("ana-test"))
    assert len(events(api, draft)) == 3 and refused(api, draft, "deleted")
    say_as(api, ANA_IN, draft)  # deleted between the route's own check and the write
    assert len(events(api, draft)) == 4 and refused(api, draft, "deleted")


def test_a_yes_from_another_chat_signs_nothing(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    to = ask(api, draft)
    other = post(api, "chat/botops", {"text": "Hello"}, token="ana-test")["conversation_id"]
    assert other != to["chat"]
    body = {"to": "bot:botops", "conversation_id": other, "text": "yes", "in_reply_to": to["id"]}
    post(api, "messages", body, token="ana-test", expected=422)
    refused(api, draft, "other_chat")
    say_as(api, ANA_IN, draft, chat=other)  # nor once such a reply is written
    refused(api, draft, "other_chat")


def test_a_yes_in_a_chat_someone_else_joined_signs_nothing(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    chat = ask(api, draft)["chat"]
    write(
        api,
        lambda c: c.execute(
            "INSERT INTO thread_members(id, thread_id, actor, added_by, created_at, updated_at) "
            "VALUES('m', ?, 'human:ben', 'human:ana', ?, ?)",
            (chat, H.now(), H.now()),
        ),
    )
    say_as(api, ANA_IN, draft)
    refused(api, draft, "other_chat")


@pytest.mark.parametrize("text", ["yes please", "yes!", "y", "ok", "sí", "no", "\U0001f44d", "yes, but until May"])
def test_more_or_other_than_the_word_signs_nothing_and_goes_to_the_agent(api, agent_ops, text):
    mailbox(api)
    draft = drafted(api, agent_ops)
    before = jobs(api)
    reply(api, ask(api, draft), text)
    refused(api, draft, "not_yes")
    assert jobs(api) == before + 1


def test_a_yes_with_a_file_signs_nothing(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    to = ask(api, draft)

    def send(c):
        with H.typed_by(api.app.state.auth, ANA_IN, "yes", ["a file"]):
            H.say(c, "human:ana", "bot:botops", "yes", conversation_id=to["chat"], in_reply_to=to["id"])

    write(api, send)
    refused(api, draft, "not_yes")
    res = api.post(
        f"/api/v2/uploads/threads/{to['chat']}/messages",
        data={"text": "yes", "in_reply_to": to["id"]},
        files={"files": ("a.txt", b"hello", "text/plain")},
        headers=headers("ana-test"),
    )
    assert res.status_code == 200, res.text
    assert standing(api, draft) == "draft" and events(api, draft)[-1]["event"] == "refused"


def test_a_message_edited_to_yes_signs_nothing(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    sent = reply(api, ask(api, draft), "What is a daily cap?")
    res = api.patch(f"/api/v2/messages/{sent['id']}", json={"text": "yes"}, headers=headers("ana-test"))
    assert res.status_code == 200, res.text
    refused(api, draft, "edited")


# ------------------------------------------------------------------------------------------------ what changed since
@pytest.mark.parametrize("how", ["yes", "click"])
@pytest.mark.parametrize("scope", ["bot:ops", "company"])
def test_a_rule_changed_since_the_draft_stops_the_signature(api, agent_ops, how, scope):
    mailbox(api)
    draft = drafted(api, agent_ops)
    write(api, lambda c: S.update_policy(c, ANA_IN, scope, S.PolicyUpdate(undo_seconds=60)))
    if how == "yes":
        reply(api, ask(api, draft))
        refused(api, draft, "changed")
    else:
        assert decide(api, draft).json()["error"]["code"] == "changed"
    assert standing(api, draft) == "draft"


def test_a_right_lost_since_the_draft_stops_the_yes(api, agent_ops):
    draft = two_drafts(api, agent_ops)
    his = ask(api, draft, "ben")
    write(api, lambda c: c.execute("UPDATE mailboxes SET person_id='cara' WHERE person_id='ben'"))
    reply(api, his, token="ben-test")
    refused(api, draft, "forbidden", "human:ben")


def test_a_yes_a_company_rule_holds_signs_nothing_then_or_when_let_through(ruled, agent_ops):  # noqa: F811
    api, judge = ruled
    mailbox(api)
    draft = drafted(api, agent_ops)
    to = ask(api, draft)
    judge.needles = {COLOR: "yes"}
    color_rule(api, who={"everyone": True})
    held = reply(api, to)["held"]
    refused(api, draft, "held")
    assert "held" in said(api)
    view = api.get(f"/api/v2/rule-holds/{held['id']}", headers=headers("ana-test")).json()
    post(api, f"rule-holds/{held['id']}/send", {"nonce": view["nonce"]}, token="ana-test")
    assert count(api, "SELECT count(*) FROM messages WHERE in_reply_to=? AND sender_id='human:ana'", to["id"]) == 1
    refused(api, draft, "own_reply")
    assert standing(api, draft) == "draft"


def test_the_mark_is_for_her_next_message_only(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    to = ask(api, draft)

    def send(c):
        with H.typed_by(api.app.state.auth, ANA_IN, "Hello"):
            H.say(c, "human:ana", "bot:botops", "Hello", conversation_id=to["chat"])
            H.say(c, "human:ana", "bot:botops", "yes", conversation_id=to["chat"], in_reply_to=to["id"])

    write(api, send)
    refused(api, draft, "own_reply")


def test_a_use_is_asked_for_only_in_a_signers_own_chat_with_the_agent(api, agent_ops):
    mailbox(api)
    mandate = signed(api, agent_ops)
    before = asks(api)
    write(api, lambda c: c.execute("UPDATE conversations SET audience='team' WHERE room_key='botops'"))
    setup = used(api, agent_ops, mandate)
    assert asks(api) == before and setup["state"] == "proposed" and "own chat" in setup["mandate_refused"]


def test_no_draft_and_no_signature_without_the_agent(api, agent_ops):
    mailbox(api)
    draft = drafted(api, agent_ops)
    write(api, lambda c: c.execute("UPDATE bots SET state='archived' WHERE id='botops'"))
    assert decide(api, draft).json()["error"]["code"] == "no_agent"
    with pytest.raises(Problem) as e:
        write(api, lambda c: MM.draft(c, api.app.state.auth, ANA_IN, "ops", MM.Draft(**terms())))
    assert e.value.code == "no_agent"
