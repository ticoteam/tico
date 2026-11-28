"""An Antigravity plan through its owner's plan exit, as Claude and ChatGPT plans go: its Connect runs on the exit, a turn
on another personal computer is handed the sign-in but sends agy's connections through the exit (runner-rs
model_exit/agy.rs), and only runners that report model_exit_antigravity_v1 take part."""

import json

from backend import plan_exits
from backend.tests.helpers.api import assign, get, post, put, runner
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import company, on, pick
from backend.tests.test_model_exit import SWITCH, claim_reply, grant, redeem
from backend.tests.test_model_exit import relay  # noqa: F401 - fixture

VALUE = json.dumps(
    {"token": {"access_token": "ya29.synthetic-plan-sign-in-0123456789", "expiry": "2099-01-01T00:00:00Z"}}
)
AGY = ["model_subscriptions_v1", "model_connect_v1", "attempt_credentials_v1", "antigravity_acp_v1"]
ROUTED = [*AGY, plan_exits.MODEL_CAPABILITY, plan_exits.ANTIGRAVITY_CAPABILITY]


def beat(api, m, caps=ROUTED, bot=None):
    readiness = {
        "schema_version": 1,
        "runtimes": {"antigravity": {"installed": True, "authenticated": "missing"}},
        "harnesses": {"antigravity": {"runtime": "antigravity", "installed": True, "version": "1.5.19"}},
        "bots": {bot: {"runtime": "antigravity", "ready": True}} if bot else {},
    }
    body = {"version": "test", "platform": "test", "capabilities": caps, "readiness": readiness}
    return post(api, "runners/heartbeat", body, token=m["token"])


def connected(api, m, body):
    login = post(api, "model-subscriptions/connect", body)
    assert login["runner_id"] == m["runner_id"]
    assert post(api, f"runner-logins/{login['id']}/subscription", {"value": VALUE}, m["token"])["state"] == "done"


def queue(api, relay, *, turn_caps=ROUTED, exit_caps=ROUTED):  # noqa: F811
    """Ana's Antigravity plan, signed in on her exit, routing on, and the ops agent's turn queued on another computer."""
    setup(api)
    company(api)
    exit_runner = runner(api, label="Owner exit")
    beat(api, exit_runner, exit_caps)
    connected(api, exit_runner, {"kind": "antigravity_login"})
    [plan] = [s for s in get(api, "model-subscriptions")["subscriptions"] if s["kind"] == "antigravity_login"]
    put(api, "model-subscriptions/plan-exits/ana", {"runner_id": exit_runner["runner_id"]})
    put(api, SWITCH, {"enabled": True})
    on(api, "ops", "antigravity", "gemini-4-neon")
    bot = runner(api, label="Ana laptop")
    assign(api, bot, "ops")
    beat(api, bot, turn_caps, "ops")
    pick(api, "ops", "antigravity", sid=plan["id"])
    post(api, "chat/ops", {"text": "Check the provider."})
    relay.online, relay.links = True, [exit_runner["runner_id"]]
    api.app.state.store.screen_sessions.tick()
    return bot, exit_runner, plan


def test_an_antigravity_turn_on_another_computer_goes_through_the_exit_with_its_sign_in(api, relay):
    bot, exit_runner, plan = queue(api, relay)
    # The exit holds its model link for the plan.
    assert beat(api, exit_runner)["model_exit"] is True
    attempt = claim_reply(api, bot)["attempt"]
    [payer] = attempt["subscriptions"]
    assert (payer["delivery"], payer["id"], payer["kind"]) == ("model_exit", plan["id"], "antigravity_login")
    assert payer["exit_generation"] >= 1
    # agy signs in with the plan's own file on the turn's computer: only its connections go through the exit.
    assert attempt["attempt_credential_required"] is True
    assert attempt["attempt_credential"]["id"] == plan["id"]
    assert attempt["attempt_credential"]["value"] == json.dumps(json.loads(VALUE), separators=(",", ":"))
    tunnel = bot, exit_runner, attempt, plan, payer["exit_generation"], relay
    ticket = grant(api, tunnel)
    assert relay.bindings[ticket["tunnel_id"]]["provider"] == "antigravity"
    assert redeem(api, ticket, bot["token"], 403)["error"]["code"] == "model_exit_forbidden"
    # No credential crosses the tunnel.
    assert redeem(api, ticket, exit_runner["token"]) == {"provider": "antigravity"}


def test_a_reconnect_signs_in_on_the_exit(api, relay):
    bot, exit_runner, plan = queue(api, relay)
    beat(api, bot, ROUTED, "ops")  # seen last: without routing a Connect could go here
    connected(api, exit_runner, {"subscription": plan["id"], "confirm": True})


def test_a_turn_computer_without_the_capability_is_refused_the_routed_plan(api, relay):
    bot, _, _ = queue(api, relay, turn_caps=[*AGY, plan_exits.MODEL_CAPABILITY])
    answer = post(api, "jobs/claim", {"bot": "ops", "start_places": True}, bot["token"])
    assert answer["attempt"] is None and answer["waiting"].startswith("Update ")


def test_an_exit_without_the_capability_holds_no_link_and_the_turn_waits_for_it(api, relay):
    bot, exit_runner, _ = queue(api, relay, exit_caps=[*AGY, plan_exits.MODEL_CAPABILITY, plan_exits.CLAUDE_CAPABILITY])
    assert "model_exit" not in beat(api, exit_runner, [*AGY, plan_exits.MODEL_CAPABILITY, plan_exits.CLAUDE_CAPABILITY])
    answer = post(api, "jobs/claim", {"bot": "ops", "start_places": True}, bot["token"])
    assert answer == {"attempt": None, "waiting": "Waiting for Owner exit"}
    assert beat(api, exit_runner)["model_exit"] is True
    assert claim_reply(api, bot)["attempt"]["subscriptions"][0]["delivery"] == "model_exit"


def test_a_turn_on_the_exit_itself_runs_direct(api, relay):
    bot, _, plan = queue(api, relay)
    put(api, "model-subscriptions/plan-exits/ana", {"runner_id": bot["runner_id"]})
    attempt = claim_reply(api, bot)["attempt"]
    [payer] = attempt["subscriptions"]
    assert payer.get("delivery") is None and payer["id"] == plan["id"]
    assert attempt["attempt_credential"]["id"] == plan["id"]


def test_routing_off_keeps_todays_direct_antigravity_turns(api, relay):
    bot, _, plan = queue(api, relay, turn_caps=AGY)
    put(api, SWITCH, {"enabled": False})
    attempt = claim_reply(api, bot)["attempt"]
    assert "exit_generation" not in attempt["subscriptions"][0]
    assert attempt["attempt_credential"]["id"] == plan["id"]


def test_upgrading_with_routing_already_on_fences_a_direct_antigravity_turn(api, relay, monkeypatch):
    bot, _, _ = queue(api, relay, turn_caps=AGY)
    put(api, SWITCH, {"enabled": False})
    attempt = claim_reply(api, bot)["attempt"]
    monkeypatch.setattr(plan_exits, "enabled", lambda _: True)
    with api.app.state.store.transaction() as c:
        plan_exits.initialize(c)
        assert c.execute("SELECT stop_requested_at FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0]
