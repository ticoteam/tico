"""The faster defaults for permissions: what Agent Ops does with requester rights (docs/permissions.md). Ana owns the Team, Ben is an admin, Cara is a member (the base fixture)."""

from backend import agent_ops_act as B
from backend.tests.helpers.api import post, put, ready  # noqa: F401  (fixture)
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.member_bots import agent_ops, call, turn  # noqa: F401  (fixtures)
from backend.tests.helpers.retired_rules import store_retired


def test_which_routes_run_without_a_card_and_which_still_need_one():
    to_bot = lambda name: str(name).startswith("bot:")
    direct = [
        ("POST", "computers/r1/restart", None),
        ("POST", "credentials/c1/grants/g1/revoke", None),
        ("PUT", "usage/limits/ops", None),
        ("PUT", "usage/limits", None),
        ("PUT", "providers", None),
        ("POST", "chat/ops", None),
        ("POST", "messages", {"to": "bot:ops"}),
        ("POST", "computers/r1/logins", None),
        ("GET", "computers/r1/logins/l1", None),
        ("POST", "computers/r1/inbox-only", None),
        ("PUT", "bots/ops/github-repos", None),
        ("POST", "system/update", None),
        ("PUT", "access/rules", {"topic_fresh": True}),
    ]
    cards = [
        ("POST", "bots/ops/archive", None),
        ("PUT", "bots/ops/access", None),
        ("POST", "bots/ops/co-owners", None),
        ("PUT", "access/rules", {"agent_ops_manages_bots": False}),
        ("POST", "computers/r1/revoke", None),
        ("POST", "computers/r1/member-bots", None),
        ("PUT", "access/allow", None),
        ("PUT", "access/limits", None),
        ("POST", "messages", {"to": "human:ben"}),
        ("POST", "messages", {"to": "nobody"}),
        ("POST", "messages", None),
    ]
    for method, path, body in direct:
        assert B.classify(method, path, body, None, to_bot) == "do", (method, path)
    for method, path, body in cards:
        assert B.classify(method, path, body, None, to_bot) == "confirm", (method, path)
    # The pasted sign-in code and personal tokens are never Agent Ops's.
    assert B.classify("POST", "computers/r1/logins/l1/code", {}, None, to_bot) is None
    assert B.classify("POST", "me/tokens", {}, None, to_bot) is None
    # Turning `delegated_bots_direct` / `agent_ops_direct` off turns all delegated writes into Confirm cards.
    tight = {"delegated_bots_direct": False}
    for method, path in (
        ("PUT", "providers"),
        ("PUT", "usage/limits"),
        ("PUT", "usage/limits/ops"),
        ("POST", "computers/r1/restart"),
        ("POST", "chat/ops"),
        ("POST", "credentials/c1/grants/g1/revoke"),
    ):
        assert B.classify(method, path, {}, tight, to_bot) == "confirm", path
        assert B.classify(method, path, {}, {"agent_ops_direct": False}, to_bot) == "confirm", path


def test_agent_ops_restarts_a_computer_and_starts_a_model_sign_in_without_a_card(api, agent_ops):
    ready(api, agent_ops, ["botops"])
    ana = turn(api, agent_ops, person="ana-test", text="Restart the Mac and sign Claude in")
    restarted = act(api, ana, "POST", f"computers/{agent_ops['runner_id']}/restart", {})
    assert restarted.status_code == 200 and restarted.json()["requested"] is True, restarted.text
    started = act(api, ana, "POST", f"computers/{agent_ops['runner_id']}/logins", {"runtime": "claude"})
    assert started.status_code == 200 and started.json()["state"] == "requested", started.text
    read = act(api, ana, "GET", f"computers/{agent_ops['runner_id']}/logins/{started.json()['id']}")
    assert read.status_code == 200
    # Requester rights reach the code route; its sign-in state check still applies.
    assert (
        act(
            api,
            ana,
            "POST",
            f"computers/{agent_ops['runner_id']}/logins/{started.json()['id']}/code",
            {"code": "abcdef"},
        ).status_code
        == 409
    )
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM assistant_actions").fetchone()[0] == 0
        row = c.execute("SELECT actor,detail FROM events WHERE action='runner.restart'").fetchone()
        assert row["actor"] == "human:ana" and '"via": "botops"' in row["detail"]


def test_agent_ops_keeps_a_computer_for_inbox_bots_as_the_person_who_asked(api, agent_ops):
    ana = turn(api, agent_ops, person="ana-test", text="Stop keeping this computer for inbox bots")
    path = f"computers/{agent_ops['runner_id']}/inbox-only"
    assert act(api, ana, "POST", path, {"enabled": False}).json() == {"enabled": False}
    refused = act(api, ana, "POST", path, {"enabled": True})  # Agent Ops itself runs there
    assert refused.status_code == 409 and "Move these bots" in refused.json()["error"]["detail"]


def test_a_member_makes_a_personal_token_until_the_owner_says_otherwise(api):
    assert post(api, "me/tokens", {"label": "laptop"}, "cara-test")["token"].startswith("tico_pt_")
    store_retired(api, "member_tokens")  # the owner said so before the rule retired
    assert call(api, "post", "me/tokens", "cara-test", {"label": "again"}).status_code == 403
    assert call(api, "get", "me/tokens", "cara-test").json()["can_create"] is False  # no Connect on her row
    assert call(api, "get", "me/tokens", "ben-test").json()["can_create"] is True
    assert post(api, "me/tokens", {"label": "admin's"}, "ben-test")["token"]  # admins and the owner still do
