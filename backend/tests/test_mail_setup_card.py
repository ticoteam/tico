"""The mail setup's Confirm card in a person's chat (part 2 of "Owner-confirmed mailbox and sending setup for one bot"):
Agent Ops, in its turn for the person, sends them a message whose `refs.shows` names the setup (`mail_setup:<id>`), and
the web app draws the live card from GET /api/v2/mail-setups/{id} for whoever reads it (web/src/conversation/Message.tsx).

The server takes the reference only for a setup that exists and that its sender may read, so a message never points a
person at someone else's setup. Synthetic accounts only (backend/tests/helpers/api_app.py: Ana the owner, Cara a person;
bot `ops` plays Outreach on ana@acme.example).
"""

from backend.modules.channels.mail import mailbox_access as MA
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.api import get, post
from backend.tests.helpers.member_bots import agent_ops, finish, turn  # noqa: F401  (fixture)

ANA = "ana@acme.example"


def mailbox(api):
    with api.app.state.store.transaction() as c:
        return MA.ensure_mailbox(c, ANA, person_id="ana", created_by="human:ana")


def prepared(api, agent_ops, access="read_write"):
    """Agent Ops, asked by Ana in its chat, prepares a setup of `ops` on her mailbox."""
    lent = turn(api, agent_ops, person="ana-test", text="Set up ops to send from my mailbox")
    body = {"mailbox": ANA, "policy": {"daily_cap": 20}} | ({"access": access} if access else {})
    res = act(api, lent, "POST", "bots/ops/mail-setups", body)
    finish(api, agent_ops, lent)
    assert res.status_code == 200, res.text
    return res.json()


def shows(sid):
    return {"shows": ["mail_setup:" + sid]}


def test_agent_ops_puts_the_card_in_the_persons_chat_when_ticos_is_gone(api, agent_ops):
    """Tico posts the card itself (test_mail_setup_posted.py); one its reader no longer has is shown again."""
    mailbox(api)
    setup = prepared(api, agent_ops)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET deleted_at=created_at WHERE sender_id='keeper' AND recipient_id='human:ana'")
    lent = turn(api, agent_ops, person="ana-test", text="Show me the card")
    sent = act(
        api, lent, "POST", "messages", {"to": "human:ana", "text": "Here it is.", "refs": shows(setup["id"])}, ref=""
    )
    finish(api, agent_ops, lent)
    assert sent.status_code == 200, sent.text
    assert sent.json()["refs"]["shows"] == ["mail_setup:" + setup["id"]]


def test_a_card_for_a_setup_that_does_not_exist_or_its_sender_cannot_read_is_refused(api, agent_ops):
    mailbox(api)
    setup = prepared(api, agent_ops)
    for who, sid in (("ana-test", "no-such-setup"), ("cara-test", setup["id"]), ("ana-test", "")):
        refused = post(api, "messages", {"to": "human:ana", "text": "Here.", "refs": shows(sid)}, who, expected=422)
        assert refused["error"]["code"] == "reference"


def test_the_mailboxs_page_finds_a_setup_that_grants_no_access(api, agent_ops):
    """The inbox page lists the setups on its mailbox itself: one that only sets the bot's sending policy gives the
    bot no access, so the bot is not among the mailbox's agents, and the page still shows it to revoke."""
    box = mailbox(api)
    setup = prepared(api, agent_ops, access=None)
    assert [line["setting"] for line in setup["lines"]] == ["daily_cap"]
    listed = get(api, f"mailboxes/{box['id']}/mail-setups")["setups"]
    assert [s["id"] for s in listed] == [setup["id"]]
    # A person who only reads the bot does not read its setups, on the mailbox's page either.
    assert get(api, f"mailboxes/{box['id']}/mail-setups", "cara-test")["setups"] == []
    get(api, "mailboxes/no-such-mailbox/mail-setups", expected=404)
