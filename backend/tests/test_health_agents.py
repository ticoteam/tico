"""GET /api/v2/health/agents: whether each active agent has something to run on, which `tico-setup doctor` prints on a
local install (setup/local.py)."""

from types import SimpleNamespace

import pytest

from backend import agent_subscriptions, bot_settings as BS, providers
from backend.store import H
from backend.tests.helpers.api import assign, get, post, runner

AGENTS = {"signed": "claude", "unsigned": "codex", "homeless": "claude", "resting": "codex", "undecided": ""}


def seed(api):
    with api.app.state.store.transaction() as c:
        H.sync_registry(
            c,
            {s: {"name": s.title(), "runtime": "fake", "status": "active"} for s in AGENTS},
            {"people": [{"id": p, "email": p + "@acme.example"} for p in ("ana", "ben", "cara")]},
        )
        for slug, runtime in AGENTS.items():
            c.execute("INSERT INTO bot_config(bot,team,owner_id) VALUES(?,?,?)", (slug, None, "ana"))
            BS.write(c, slug, {"name": slug, "runtime": runtime, "harness": runtime} if runtime else {"name": slug})
        c.execute("UPDATE bots SET state='paused' WHERE id='resting'")
    computer = runner(api, "ana", "Server computer")
    for slug in ("signed", "unsigned", "undecided"):
        assign(api, computer, slug)
    heartbeat(api, computer, signed=READY)
    return computer


READY = {"ready": True, "repository_present": True, "configuration_valid": True, "problems": []}


def heartbeat(api, computer, **rows):
    """The computer's report; each bot's row runs the model the server gives it unless the row says otherwise."""
    with api.app.state.store.read() as c:
        for slug, row in rows.items():
            runtime, model = providers.bot_choice(c, api.app.state.store.settings, {"runtime": AGENTS[slug]})
            rows[slug] = {"runtime": runtime, "model": model, **row}
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capabilities": ["computer_logins_v1"],
            "readiness": {
                "schema_version": 1,
                "runtimes": {
                    "claude": {"installed": True, "authenticated": "ready", "account": {"kind": "subscription"}},
                    "codex": {"installed": True, "authenticated": "missing"},
                },
                "bots": rows,
            },
        },
        computer["token"],
    )


def agents(api, token="ana-test"):
    return {row["bot"]: row for row in get(api, "health/agents", token=token)["agents"]}


def test_each_active_agent_says_whether_it_has_something_to_run_on(api):
    seed(api)
    found = agents(api)
    assert set(AGENTS) & set(found) == {"signed", "unsigned", "homeless", "undecided"}  # a paused agent runs nothing
    assert found["signed"]["can_run"] is True and found["signed"]["problem"] == ""
    assert found["unsigned"]["can_run"] is False
    assert found["unsigned"]["problem"] == "codex is not signed in on Server computer"
    assert found["unsigned"]["fix"].startswith("Sign in codex on Server computer")
    assert found["homeless"]["computer"] is None and found["homeless"]["can_run"] is not True


def test_an_agent_with_no_model_to_run_is_a_problem(api):
    seed(api)
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM registry_metadata WHERE key='providers'")
    row = agents(api)["undecided"]
    assert row["can_run"] is False and row["problem"] == "No AI provider is chosen yet"


def test_an_agent_on_a_silent_computer_is_offline_and_not_ready(api):
    computer = seed(api)
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), hours=-3), computer["runner_id"]),
        )
    row = agents(api)["signed"]
    assert row["can_run"] is None and row["online"] is False and "offline" in row["problem"]


def test_a_person_hears_only_of_agents_they_may_read_and_a_bot_is_refused(api):
    from backend.tests.helpers.api import as_member, restrict

    computer = seed(api)
    as_member(api, "ben@acme.example")
    with api.app.state.store.transaction() as c:
        restrict(c, "unsigned", people=["ana"])
    assert "unsigned" in agents(api) and "unsigned" not in agents(api, token="ben-test")
    assert api.get("/api/v2/health/agents", headers={"Authorization": "Bearer " + computer["token"]}).status_code == 403


def test_a_signed_in_agent_its_computer_cannot_start_is_not_ready(api):
    """The claim refuses it (execution_claims), whatever its runtime's sign-in says."""
    computer = seed(api)
    missing = {"ready": False, "repository_present": False, "problems": ["Missing bot repository or AGENTS.md"]}
    heartbeat(api, computer, signed={**READY, **missing})
    row = agents(api)["signed"]
    assert row["can_run"] is False and row["problem"] == "Missing bot repository or AGENTS.md" and row["fix"]


@pytest.mark.parametrize("rows", [{}, {"signed": {**READY, "model": "an-earlier-model"}}])
def test_an_agent_its_computer_has_not_reported_as_it_is_set_now_is_unknown(api, rows):
    heartbeat(api, seed(api), **rows)
    row = agents(api)["signed"]
    assert row["can_run"] is None and row["online"] is True and "has not reported" in row["problem"]


def test_an_agent_whose_plan_signs_each_turn_in_needs_only_its_checkout_and_settings(api, monkeypatch):
    """As the claim judges a paid turn: the computer's own sign-in does not decide, a missing checkout does."""
    computer = seed(api)
    monkeypatch.setattr(agent_subscriptions, "picks", lambda c, bot: {"claude": {}})
    monkeypatch.setattr(agent_subscriptions, "for_runner", lambda *a, **k: SimpleNamespace(subscription={"id": "s1"}))
    heartbeat(api, computer, signed={**READY, "ready": False, "problems": ["Claude login required"]})
    assert agents(api)["signed"]["can_run"] is True
    heartbeat(api, computer, signed={**READY, "ready": False, "repository_present": False, "problems": ["No checkout"]})
    assert agents(api)["signed"]["can_run"] is False
