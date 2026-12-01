"""Until the owner of a company a setup file made connects a plan, its agents wait (`needs_plan`) instead of running on
Gateway credit; the assistant, and a company whose setup is done, run as before (backend/setup_drafts.py plan_owed)."""

import json

import pytest

from backend import check_models, execution, setup_drafts
from backend.tests.helpers.api import assign, post, ready, runner
from backend.tests.helpers.gateway_connection import KEY, fake_gateway, put_bot_on, save, setup

GATEWAY_CHECK = {"runtime": "pi", "model": "tico-medium-1.0", "harness": "pi", "effort": "", "role": "review"}


def company(api, monkeypatch, bots, owed):
    """`bots` on one ready computer with the Gateway connected, in a company that does (or does not) owe its setup from
    a setup file (company_import sets `live_owed`), with no plan connected."""
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)
    machine = runner(api)
    for bot in bots:
        put_bot_on(api, bot, "kimi-k3")
        assign(api, machine, bot)
    ready(api, machine, bots)
    with api.app.state.store.transaction() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key='onboarding'").fetchone()
        record = {**(json.loads(row[0]) if row else {}), "live_owed": owed}
        c.execute(
            "INSERT INTO registry_metadata VALUES('onboarding',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(record),),
        )
        assert not setup_drafts.plan_connected(c)
    return machine


def task_on_gateway(api, bot, title="Synthetic check"):
    """A task for `bot` whose check runs on a Gateway model."""
    task = post(api, "tasks", {"owner": bot, "title": title, "body": "Use only the synthetic fixture"})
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
    assert refusals(api, "ops") == [setup_drafts.NEEDS_PLAN]
    monkeypatch.setattr(setup_drafts, "plan_connected", lambda c: True)
    assert claim(api, machine, "ops")["config"]["model"] == GATEWAY_CHECK["model"]


def test_the_assistant_runs_though_agents_work_waiting_for_a_plan_is_ahead_of_it(api, monkeypatch):
    machine = company(api, monkeypatch, ["ops", "assistant"], owed=True)
    for n in range(execution.CLAIM_PICKS + 1):
        task_on_gateway(api, "ops", "Synthetic check %d" % n)
    task_on_gateway(api, "assistant")
    attempt = claim(api, machine)
    assert attempt and attempt["bot"] == "assistant" and attempt["config"]["model"] == GATEWAY_CHECK["model"]


@pytest.mark.parametrize(("bot", "owed"), [("assistant", True), ("ops", False)], ids=["assistant", "setup-done"])
def test_the_assistant_and_a_company_whose_setup_is_done_run_on_the_gateway_as_before(api, monkeypatch, bot, owed):
    machine = company(api, monkeypatch, [bot], owed=owed)
    task_on_gateway(api, bot)
    attempt = claim(api, machine, bot)
    assert (attempt or {}).get("config", {}).get("model") == GATEWAY_CHECK["model"], attempt
