"""Shared by the mailbox mandate tests (backend/modules/channels/mail/mail_mandate.py): Agent Ops drafting a mandate for
a person, their signature, and a setup used under it. Synthetic accounts only."""

import json
from itertools import count

from backend.store import H
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.api import headers
from backend.tests.helpers.mail_setup import ANA, OUTREACH
from backend.tests.helpers.member_bots import finish, turn

NTH = count(1)
LIMITS = {"access": "read_write", "what": "replies_and_new", "to": "known_addresses", "daily_cap": 20}
INSIDE = {"mailbox": ANA, "access": "read_write", "policy": OUTREACH}


def terms(limits=None, days=30, **fields):
    return {
        "agent": "botops",
        "mailbox": ANA,
        "limits": LIMITS if limits is None else limits,
        "expires_at": H.shift(H.now(), days=days),
        **fields,
    }


def asked(api, agent_ops, path, body, person="ana-test", text="Set ops up on my mailbox", method="POST"):
    """Agent Ops, in the run `person`'s own chat message started, makes one call for them."""
    lent = turn(api, agent_ops, person=person, text=f"{text} ({next(NTH)})")  # the same words twice are one message
    res = act(api, lent, method, path, body)
    finish(api, agent_ops, lent)
    return res


def drafted(api, agent_ops, body=None, person="ana-test"):
    res = asked(api, agent_ops, "bots/ops/mail-mandates", body or terms(), person, "Draft me a mandate")
    assert res.status_code == 200, res.text
    return res.json()


def decide(api, mandate, what="sign", token="ana-test", sha=None):
    body = {"content_sha256": sha or mandate["content_sha256"]} if what == "sign" else {}
    return api.post(f"/api/v2/mail-mandates/{mandate['id']}/{what}", json=body, headers=headers(token))


def ask(api, mandate, person="ana"):
    """The message by which Tico asked `person` to sign: its id, its chat and its words."""
    with api.app.state.store.read() as c:
        found = c.execute(
            "SELECT m.id, m.conversation_id AS chat, m.body FROM mail_mandate_drafts d JOIN messages m "
            "ON m.id=d.message_id WHERE d.mandate_id=? AND d.person=?",
            (mandate["id"], "human:" + person),
        ).fetchone()
        return dict(found)


def reply(api, to, text="yes", token="ana-test", expected=200, **body):
    """`token` replies to a message in its chat, as the app posts it."""
    res = api.post(
        f"/api/v2/threads/{to['chat']}/messages",
        json={"text": text, "in_reply_to": to["id"], **body},
        headers=headers(token),
    )
    assert res.status_code == expected, res.text
    return res.json()


def said(api, person="ana"):
    """Tico's last words to a person."""
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT body FROM messages WHERE recipient_id=? AND sender_id=? ORDER BY rowid DESC LIMIT 1",
            ("human:" + person, H.TICO_ACTOR),
        ).fetchone()[0]


def signed(api, agent_ops, body=None):
    res = decide(api, drafted(api, agent_ops, body))
    assert res.status_code == 200 and res.json()["state"] == "active", res.text
    return res.json()


def used(api, agent_ops, mandate, body=None, **kw):
    """Agent Ops prepares a setup under the mandate, asked by its signer: the setup as it stands after."""
    res = asked(api, agent_ops, "bots/ops/mail-setups", {**(body or INSIDE), "mandate": mandate["id"]}, **kw)
    assert res.status_code == 200, res.text
    return res.json()


def standing(api, mandate):
    with api.app.state.store.read() as c:
        return c.execute("SELECT state FROM mail_mandates WHERE id=?", (mandate["id"],)).fetchone()[0]


def events(api, mandate):
    """The mandate's own audit rows, oldest first."""
    with api.app.state.store.read() as c:
        rows = c.execute(
            "SELECT actor, via, after FROM audit_log WHERE object=? ORDER BY created_at, rowid",
            ("mail_mandate:" + mandate["id"],),
        ).fetchall()
        return [{"actor": r["actor"], "via": r["via"], **json.loads(r["after"])} for r in rows]


def cards(api, person, shows):
    """What Tico told `person` with this card, oldest first."""
    with api.app.state.store.read() as c:
        rows = c.execute(
            "SELECT body FROM messages WHERE recipient_id=? AND sender_id=? "
            "AND EXISTS (SELECT 1 FROM json_each(refs,'$.shows') WHERE value=?) ORDER BY created_at",
            (person, H.TICO_ACTOR, shows),
        ).fetchall()
        return [r["body"] for r in rows]
