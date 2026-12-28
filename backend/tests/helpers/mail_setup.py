"""Shared by the mail setup tests (backend/modules/channels/mail/mail_setup.py): the fixture's mailboxes, Agent Ops
preparing a setup for a person, a person's confirm, and what the bot then holds. Synthetic accounts only."""

import json

from backend.modules.channels.mail import email_sending as S
from backend.modules.channels.mail import mail_setup as MS
from backend.modules.channels.mail import mailbox_access as MA
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.member_bots import finish, turn

ANA, SHARED = "ana@acme.example", "support@acme.example"
OUTREACH = {"what": "replies_and_new", "to": "known_addresses", "daily_cap": 20}


def mailbox(api, address=ANA, **kw):
    with api.app.state.store.transaction() as c:
        if address == SHARED:
            return MA.ensure_mailbox(c, address, kind="shared", created_by="human:ana")
        return MA.ensure_mailbox(c, address, person_id=kw.get("person", "ana"), created_by="human:ana")


def prepared(api, agent_ops, body=None, person="ana-test"):
    """Agent Ops, asked by `person` in its chat, prepares the setup: the spec's way in."""
    lent = turn(api, agent_ops, person=person, text="Set up ops to send from my mailbox")
    body = body or {"mailbox": ANA, "access": "read_write", "policy": OUTREACH}
    res = act(api, lent, "POST", "bots/ops/mail-setups", body)
    finish(api, agent_ops, lent)
    assert res.status_code == 200, res.text
    return res.json()


def confirm(api, setup, token="ana-test", sha=None):
    return api.post(
        f"/api/v2/mail-setups/{setup['id']}/confirm",
        json={"content_sha256": sha or setup["content_sha256"]},
        headers=headers(token),
    )


def state(api, bot="ops", address=ANA):
    with api.app.state.store.read() as c:
        row = MA._row(c, address)
        level = MS._access_level(c, row["id"], bot) if row else "none"
        return level, {k: v for k, v in S.saved(c, "bot:" + bot).items() if k in S.DEFAULTS}


def audit(api, setup):
    with api.app.state.store.read() as c:
        return [
            r["after"]
            for r in reversed(
                [
                    dict(r) | {"after": json.loads(r["after"])}
                    for r in c.execute(
                        "SELECT * FROM audit_log WHERE object=? ORDER BY created_at DESC, id DESC",
                        ("mail_setup:" + setup["id"],),
                    )
                ]
            )
        ]


def make_admin(api, email="ben@acme.example"):
    post(api, "access/humans/" + email.split("@")[0], {"role": "admin"}, token="ana-test")


def bot_owner(api, pid):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET bot_owners=? WHERE bot='ops'", (json.dumps([pid]),))
