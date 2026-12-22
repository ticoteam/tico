"""Whatever order a self-hosted owner connects a model in, the agents they already have start on it: the documented
first run is one card, so nobody has to find Paid by on each agent before the Assistant answers."""

import json

import pytest

from backend import agent_subscriptions as paid_by
from backend import bot_settings as BS
from backend import first_payer, providers
from backend.tests.helpers.fresh_install import (  # noqa: F401
    booted,
    environment,
    machine,
    signed_in,
)
from backend.tests.helpers.model_subscriptions import TOKEN as PLAN
from backend.tests.helpers.model_subscriptions import codex_file

KEY = "sk-ant-api03-" + "a" * 40


def call(api, method, path, body=None):
    done = api.request(method, "/api/v2/" + path, json=body, headers=signed_in())
    assert done.status_code == 200, done.text
    return done.json()


def connect(api, how):
    """What the setup chat's card saves: a plan of the owner's, or a key of the company's."""
    key = {"kind": "anthropic_key", "secret": KEY, "owner_id": ""}
    body = {"kind": "claude_token", "secret": PLAN} if how == "plan" else key
    return call(api, "POST", "model-subscriptions", body)


def paid(api, tool="claude"):
    """{slug: (kind, whose or which)} for `tool`, for every agent."""
    with api.app.state.store.read() as c:
        found = {}
        for bot, slug in c.execute("SELECT id,slug FROM bots WHERE state<>'archived' ORDER BY slug").fetchall():
            pick = paid_by.picks(c, bot).get(tool)
            found[slug] = (pick["kind"], pick["person"] or pick["subscription_id"]) if pick else None
        return found


@pytest.mark.parametrize("how", ["plan", "key"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_every_built_in_starts_on_the_first_plan_or_key(environment, how, when):  # noqa: F811
    api = environment()
    machine(api)
    if when == "before":
        saved = connect(api, how)
    call(api, "POST", "setup/complete", {})
    if when == "after":
        saved = connect(api, how)
    payer = ("pool", "human:owner") if how == "plan" else ("key", saved["id"])
    assert set(paid(api).values()) == {payer}, paid(api)


def heartbeat(api, box, state, tool="claude"):
    """The computer's own sign-in to the tool, as its runner reports it."""
    runtimes = {tool: {"installed": True, "authenticated": state}}
    body = {
        "version": "test",
        "platform": "test",
        "capabilities": [],
        "readiness": {"schema_version": 1, "runtimes": runtimes},
    }
    headers = {"Authorization": "Bearer " + box["token"], "Idempotency-Key": "beat-1"}
    done = api.post("/api/v2/runners/heartbeat", json=body, headers=headers)
    assert done.status_code == 200, done.text


@pytest.mark.parametrize("kind", ["codex_login", "openai_key"])
def test_an_openai_plan_or_key_first_pays_for_the_model_it_moves_the_agents_to(environment, kind):  # noqa: F811
    api = environment()
    machine(api)
    secret = codex_file() if kind == "codex_login" else "sk-proj-" + "a" * 40
    owned = {} if kind == "codex_login" else {"owner_id": ""}
    call(api, "POST", "model-subscriptions", {"kind": kind, "secret": secret, **owned})
    call(api, "POST", "setup/complete", {})
    store = api.app.state.store
    with store.read() as c:
        for (bot,) in c.execute("SELECT id FROM bots").fetchall():
            config = json.loads(c.execute(BS.ROW_SQL + " WHERE bc.bot=?", (bot,)).fetchone()["config"] or "{}")
            runtime, _model = providers.bot_choice(c, store.settings, config)
            assert runtime == "codex" and runtime in paid_by.picks(c, bot)


def test_a_new_agent_starts_on_the_company_key_until_its_owner_has_a_plan(environment):  # noqa: F811
    api = environment()
    machine(api)
    key = connect(api, "key")
    call(api, "POST", "bots", {"slug": "writer", "display_name": "Writer"})
    assert paid(api)["writer"] == ("key", key["id"])
    connect(api, "plan")
    call(api, "POST", "bots", {"slug": "editor", "display_name": "Editor"})
    assert paid(api)["editor"] == ("pool", "human:owner")
    assert paid(api)["writer"] == ("key", key["id"])  # a later plan never moves an agent that has a payer


def test_each_tools_first_key_pays_and_a_removed_key_gives_way_to_the_next(environment):  # noqa: F811
    api = environment()
    machine(api)
    first = connect(api, "key")["id"]
    openai = {"kind": "openai_key", "secret": "sk-proj-" + "a" * 40, "owner_id": ""}
    codex = call(api, "POST", "model-subscriptions", openai)["id"]
    second = connect(api, "key")["id"]
    pay(api, "agent-ops", None)
    pay(api, "agent-ops", {"kind": "key", "subscription_id": first})  # the same key, now a person's choice
    assert set(paid(api).values()) == {("key", first)} and set(paid(api, "codex").values()) == {("key", codex)}
    call(api, "DELETE", f"model-subscriptions/{first}?confirm=1")
    after = paid(api)
    assert after.pop("agent-ops") is None  # a person picked that key, so nothing else is picked for them
    assert set(after.values()) == {("key", second)}
    call(api, "DELETE", f"model-subscriptions/{second}?confirm=1")
    assert set(paid(api).values()) == {None} and set(paid(api, "codex").values()) == {("key", codex)}


def pay(api, slug, claude):
    call(api, "PUT", f"bots/{slug}/subscriptions", {"subscriptions": {"claude": claude}})


def test_an_agent_whose_payer_a_person_cleared_stays_clear(environment):  # noqa: F811
    api = environment()
    machine(api)
    key = connect(api, "key")["id"]
    pay(api, "agent-ops", None)
    connect(api, "key")
    connect(api, "plan")
    after = paid(api)
    assert after.pop("agent-ops") is None and set(after.values()) == {("key", key)}


def test_removing_a_key_clears_its_agents_when_a_computer_can_run_them(environment):  # noqa: F811
    api = environment()
    box = machine(api)
    first = connect(api, "key")["id"]
    connect(api, "key")
    heartbeat(api, box, "ready")
    call(api, "DELETE", f"model-subscriptions/{first}?confirm=1")
    assert set(paid(api).values()) == {None}


def test_agents_that_follow_a_second_plan_are_paid_by_it_whatever_another_computer_runs(environment):  # noqa: F811
    api = environment()
    machine(api)
    key = connect(api, "key")["id"]
    heartbeat(api, machine(api), "ready", "codex")
    call(api, "POST", "model-subscriptions", {"kind": "codex_login", "secret": codex_file()})
    assert set(paid(api).values()) == {("key", key)}
    assert set(paid(api, "codex").values()) == {("pool", "human:owner")}


@pytest.mark.parametrize("how", ["plan", "key"])
@pytest.mark.parametrize("claude", ["ready", "failed"])  # failed: the computer could not check, so it may be signed in
def test_a_computers_own_sign_in_keeps_running_the_agents(environment, how, claude):  # noqa: F811
    """A key saved for Decide must not start charging agents that already run on a computer's subscription."""
    api = environment()
    heartbeat(api, machine(api), claude)
    connect(api, how)
    assert set(paid(api).values()) == {None}
    call(api, "POST", "bots", {"slug": "writer", "display_name": "Writer"})
    assert paid(api)["writer"] == (("pool", "human:owner") if how == "plan" else None)


def test_the_gateway_keeps_running_the_agents(environment, monkeypatch):  # noqa: F811
    api = environment()
    machine(api)
    monkeypatch.setattr(first_payer.PRESET, "gateway_on", lambda record: True)
    connect(api, "key")
    assert set(paid(api).values()) == {None}
