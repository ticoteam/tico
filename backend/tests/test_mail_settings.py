"""A bot's "send without approval" switch is its layer of the one sending policy, set only by a person who manages the
bot (backend/modules/channels/mail/mail_settings.py over backend/modules/channels/mail/email_sending.py). A bot, or Agent Ops in its own run or acting for a person,
cannot set it, and bot.yaml asks for nothing.
"""

import json

from backend.modules.channels.mail import email_sending as S
from backend.tests.helpers.api import get, headers, setup_attempt  # noqa: F401
from backend.tests.helpers.agent_ops_parity import _wake, act
from backend.tests.helpers.member_bots import agent_ops, finish, turn  # noqa: F401  (fixture)


def setting(api, token="ana-test", bot="ops"):
    return get(api, f"bots/{bot}/mail-settings", token=token)


def change(api, body, token="ana-test", bot="ops"):
    return api.post(f"/api/v2/bots/{bot}/mail-settings", json=body, headers=headers(token))


def test_only_a_company_admin_who_manages_the_bot_turns_sending_on(api, agent_ops):
    assert setting(api) == {**setting(api), "set": False, "outbound_send": False, "forward_to": []}
    _, _, attempt = setup_attempt(api, "ops")
    # The bot reads its own setting (its mail connector does) but never sets it.
    assert setting(api, attempt["token"])["set"] is False
    assert change(api, {"outbound_send": True}, attempt["token"]).status_code == 403
    # Nor Agent Ops: not in its own run (the daily update), not as the person who asked it.
    own = _wake(api, agent_ops)
    assert act(api, own, "POST", "bots/ops/mail-settings", {"outbound_send": True}, ref=None).status_code == 403
    finish(api, agent_ops, own)
    lent = turn(api, agent_ops, person="ana-test", text="Let ops send mail")
    assert act(api, lent, "POST", "bots/ops/mail-settings", {"outbound_send": True}).status_code == 403
    # A person who does not manage the bot is refused too.
    assert change(api, {"outbound_send": True}, "cara-test").status_code == 403
    assert setting(api)["set"] is False

    # Forward targets are retired: a forward is a send, decided and approved like any other.
    assert change(api, {"outbound_send": True, "forward_to": ["me@personal.example"]}, "ben-test").status_code == 422
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET bot_owners=? WHERE bot='ops'", (json.dumps(["cara"]),))
    assert change(api, {"outbound_send": True}, "cara-test").status_code == 403
    r = change(api, {"outbound_send": True})
    assert r.status_code == 200, r.text
    seen = setting(api, attempt["token"])
    assert (seen["set"], seen["outbound_send"], seen["forward_to"], seen["updated_by"]) == (True, True, [], "human:ana")
    assert seen["sending_policy"]["mode"] == "on_their_own"
    with api.app.state.store.read() as c:
        assert S.saved(c, "bot:ops")["mode"] == "on_their_own" and S.sends_on_own(c, "ops")
    # A bot manager can turn off autonomy.
    assert change(api, {"outbound_send": False}, "cara-test").status_code == 200
    with api.app.state.store.read() as c:
        assert S.saved(c, "bot:ops")["mode"] == "ask_first" and not S.sends_on_own(c, "ops")


def test_legacy_switch_settings_cannot_lift_never(api):
    assert change(api, {"outbound_send": True}).status_code == 200
    assert api.put("/api/v2/email/sending-policy", json={"mode": "never"}, headers=headers()).status_code == 200
    assert setting(api)["sending_policy"]["mode"] == "never"
    assert change(api, {"outbound_send": False}, "ben-test").status_code == 200
    assert setting(api)["sending_policy"]["mode"] == "never"
    assert (
        api.put("/api/v2/bots/ops/email-sending-policy", json={"mode": "never"}, headers=headers()).status_code == 200
    )
    assert api.put("/api/v2/email/sending-policy", json={"inherit": True}, headers=headers()).status_code == 200
    assert change(api, {"outbound_send": False}, "ben-test").status_code == 200
    assert setting(api)["sending_policy"]["mode"] == "never"
