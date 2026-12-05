"""Until the owner of a company a setup file made connects a plan, its agents wait (`needs_plan`) instead of running on
Gateway credit; the assistant, and a company whose setup is done, run as before (backend/setup_drafts.py plan_owed)."""

import json

import pytest

from backend import check_models, execution, models_preset, setup_drafts
from backend.store import H
from backend.tests.helpers import credentials
from backend.tests.helpers.api import assign, post, ready, runner
from backend.tests.helpers.gateway_connection import KEY, fake_gateway, put_bot_on, save, setup
from backend.tests.helpers.model_subscriptions import on
from backend.tests.helpers.models_preset import CLAUDE, choose

GATEWAY_CHECK = {"runtime": "pi", "model": "tico-medium-1.0", "harness": "pi", "effort": "", "role": "review"}


def company(api, monkeypatch, bots, owed):
    """`bots` on one ready computer with the Gateway connected, in a company that does (or does not) owe its setup from
    a setup file (an install from before setup files were retired holds `live_owed`), with no plan connected."""
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)
    machine = runner(api)
    for bot in bots:
        put_bot_on(api, bot, "kimi-k3")
        assign(api, machine, bot)
    ready(api, machine, bots)
    owe(api, owed)
    return machine


def owe(api, owed):
    """The company owes (or does not owe) its setup from a setup file (`live_owed`, kept from an older install); no plan."""
    with api.app.state.store.transaction() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key='onboarding'").fetchone()
        record = {**(json.loads(row[0]) if row else {}), "live_owed": owed}
        c.execute(
            "INSERT INTO registry_metadata VALUES('onboarding',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(record),),
        )
        assert not setup_drafts.plan_connected(c)


def task_on_gateway(api, bot):
    """A task for `bot` whose check runs on a Gateway model."""
    task = post(api, "tasks", {"owner": bot, "title": "Synthetic check", "body": "Use only the synthetic fixture"})
    with api.app.state.store.transaction() as c:
        check_models.record(c, "bot:" + bot, (task.get("task") or task)["id"], GATEWAY_CHECK)


def claim(api, machine, bot=None):
    return post(api, "jobs/claim", {"bot": bot, "start_places": True}, token=machine["token"])["attempt"]


def refusals(api, bot):
    with api.app.state.store.read() as c:
        jobs = c.execute("SELECT * FROM jobs WHERE bot_id=? AND state='queued'", (bot,)).fetchall()
        return [execution.job_refusal(c, dict(j), {}, {}, set(), settings=api.app.state.store.settings) for j in jobs]


def test_an_agent_waits_for_a_plan_while_setup_is_owed_and_runs_once_one_is_connected(api, monkeypatch):
    machine = company(api, monkeypatch, ["ops"], owed=True)
    task_on_gateway(api, "ops")
    assert claim(api, machine, "ops") is None
    # passed over when the claim picks, so held work never fills its picks ahead of the assistant's
    assert refusals(api, "ops") == [setup_drafts.NEEDS_PLAN]
    monkeypatch.setattr(setup_drafts, "plan_connected", lambda c: True)
    assert claim(api, machine, "ops")["config"]["model"] == GATEWAY_CHECK["model"]


def test_a_meta_key_saved_for_retired_muse_code_is_no_plan(api, monkeypatch):
    """A lone Meta key from Muse Code, and an older computer's Muse sign-in, run nothing: the agent still waits."""
    machine = company(api, monkeypatch, ["ops"], owed=True)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO model_subscriptions(id,name,kind,sealed,status,added_by,created_at,updated_at) "
            "VALUES('meta-1','Meta','meta_key','','working','human:ana',?,?)",
            (H.now(), H.now()),
        )
        readiness = {"schema_version": 1, "runtimes": {"musecode": {"installed": True, "authenticated": "ready"}}}
        c.execute(
            "UPDATE runner_states SET readiness=? WHERE runner_id=?", (json.dumps(readiness), machine["runner_id"])
        )
        assert not setup_drafts.plan_connected(c)
        assert setup_drafts.plan_owed(c)


def test_the_assistant_runs_though_agents_waiting_for_a_plan_are_ahead_of_it(api, monkeypatch):
    """The recommended path: agents on Claude, nobody signed in yet, so every turn would move to the Gateway."""
    credentials.setup(api)
    monkeypatch.setenv("TICO_GATEWAY_KEY", KEY)
    choose(api, models_preset.RECOMMENDED)
    bots = ["ops", "assistant"]
    machine = runner(api)
    for bot in bots:
        on(api, bot, "claude", CLAUDE["model"])
        assign(api, machine, bot)
    with api.app.state.store.read() as c:  # readiness names each bot by its id
        ids = {bot: (H.resolve_bot(c, bot) or {}).get("id", bot) for bot in bots}
    signed_out = {"runtime": "claude", "model": CLAUDE["model"], "repository_present": True}
    readiness = {
        "schema_version": 1,
        "isolated": True,
        "runtimes": {
            "claude": {"installed": True, "authenticated": "missing"},
            "pi": {"installed": True, "authenticated": "ready"},
        },
        "bots": {ids[bot]: {**signed_out, "ready": False, "configuration_valid": True} for bot in bots},
    }
    heartbeat = {"version": "test", "platform": "test", "readiness": readiness}
    post(api, "runners/heartbeat", {**heartbeat, "capabilities": ["attempt_credentials_v1"]}, token=machine["token"])
    owe(api, True)
    for n in range(execution.CLAIM_PICKS + 1):
        post(
            api, "tasks", {"owner": "ops", "title": "Synthetic check %d" % n, "body": "Use only the synthetic fixture"}
        )
    post(api, "tasks", {"owner": "assistant", "title": "Summarize", "body": "Use only the synthetic fixture"})
    with api.app.state.store.transaction() as c:  # the agent's work first in the claim's order
        c.execute("UPDATE jobs SET redirect=1 WHERE bot_id='ops'")
    attempt = post(api, "jobs/claim", {"start_places": True}, token=machine["token"])["attempt"]
    assert attempt and attempt["bot"] == "assistant" and attempt["config"]["waiting_for_sign_in"] == "claude"
    with api.app.state.store.read() as c:
        queued = c.execute("SELECT count(*) FROM jobs WHERE bot_id='ops' AND state='queued'").fetchone()[0]
        assert queued == execution.CLAIM_PICKS + 1


@pytest.mark.parametrize(("bot", "owed"), [("assistant", True), ("ops", False)], ids=["assistant", "setup-done"])
def test_the_assistant_and_a_company_whose_setup_is_done_run_on_the_gateway_as_before(api, monkeypatch, bot, owed):
    machine = company(api, monkeypatch, [bot], owed=owed)
    task_on_gateway(api, bot)
    attempt = claim(api, machine, bot)
    assert (attempt or {}).get("config", {}).get("model") == GATEWAY_CHECK["model"], attempt
