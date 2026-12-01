"""Until the owner of a company a setup file made connects a plan, its agents wait (`needs_plan`) instead of running on
Gateway credit; the assistant, and a company whose setup is done, run as before (backend/setup_drafts.py plan_owed)."""

import json

import pytest

from backend import check_models, setup_drafts
from backend.tests.helpers.api import assign, post, ready, runner
from backend.tests.helpers.gateway_connection import KEY, fake_gateway, put_bot_on, save, setup

GATEWAY_CHECK = {"runtime": "pi", "model": "tico-medium-1.0", "harness": "pi", "effort": "", "role": "review"}


def on_gateway(api, monkeypatch, bot, owed):
    """A task for `bot` whose check runs on a Gateway model, on a ready computer, in a company that does (or does not)
    owe its setup from a setup file (company_import sets `live_owed`)."""
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)
    put_bot_on(api, bot, "kimi-k3")
    machine = runner(api)
    assign(api, machine, bot)
    ready(api, machine, [bot])
    task = post(api, "tasks", {"owner": bot, "title": "Synthetic check", "body": "Use only the synthetic fixture"})
    with api.app.state.store.transaction() as c:
        check_models.record(c, "bot:" + bot, (task.get("task") or task)["id"], GATEWAY_CHECK)
        row = c.execute("SELECT value FROM registry_metadata WHERE key='onboarding'").fetchone()
        record = {**(json.loads(row[0]) if row else {}), "live_owed": owed}
        c.execute(
            "INSERT INTO registry_metadata VALUES('onboarding',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(record),),
        )
        assert not setup_drafts.plan_connected(c)
    return machine


def claim(api, machine, bot):
    return post(api, "jobs/claim", {"bot": bot, "start_places": True}, token=machine["token"])


def test_an_agent_waits_for_a_plan_while_setup_is_owed_and_runs_once_one_is_connected(api, monkeypatch):
    machine = on_gateway(api, monkeypatch, "ops", owed=True)
    answer = claim(api, machine, "ops")
    assert answer["attempt"] is None and answer["waiting"] == setup_drafts.NEEDS_PLAN, answer
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM jobs WHERE state='queued'").fetchone()[0] == 1
    monkeypatch.setattr(setup_drafts, "plan_connected", lambda c: True)
    assert claim(api, machine, "ops")["attempt"]["config"]["model"] == GATEWAY_CHECK["model"]


@pytest.mark.parametrize(("bot", "owed"), [("assistant", True), ("ops", False)], ids=["assistant", "setup-done"])
def test_the_assistant_and_a_company_whose_setup_is_done_run_on_the_gateway_as_before(api, monkeypatch, bot, owed):
    machine = on_gateway(api, monkeypatch, bot, owed=owed)
    answer = claim(api, machine, bot)
    assert (answer["attempt"] or {}).get("config", {}).get("model") == GATEWAY_CHECK["model"], answer
