"""Agent Ops takes a planned Feature Owner live on a new cloud company.

Agent Ops' queued work starts the shared machine. Once it enrolls, Agent Ops takes the Feature Owner live while its
repository is still missing. A runner heartbeat finishes the go-live, and the runner can then claim work for the
Feature Owner. HQ is a fake (helpers/cloud_machines.py). Agent Ops' turn token and the runner routes are real.
"""

import uuid

from backend import cloud_access
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.cloud_access import signals
from backend.tests.helpers.cloud_machines import FakeHQ
from backend.tests.helpers.fresh_install import (
    booted,
    environment,
    planned_bot,
    queue_agent_ops_task,
    queue_task,
    rows,
    signed_in,
)  # noqa: F401


def _post(api, path, body, token):
    return api.post(
        "/api/v2/" + path,
        json=body,
        headers={"Authorization": "Bearer " + token, "Idempotency-Key": str(uuid.uuid4())},
    )


def _report(api, computer, present=()):
    """The machine's heartbeat: every bot assigned to it, Agent Ops' repository and those in `present` there."""
    have = {"botops", *present}
    readiness = {
        row["bot"]: {
            "ready": row["bot"] in have,
            "runtime": "codex",
            "repository_present": row["bot"] in have,
            "configuration_valid": True,
            "problems": [] if row["bot"] in have else ["Missing bot repository or AGENTS.md"],
        }
        for row in rows(api, "SELECT bot FROM assignments WHERE runner_id=?", (computer["runner_id"],))
    }
    body = {"version": "test", "platform": "test", "capacity": 4, "readiness": {"schema_version": 1, "bots": readiness}}
    done = _post(api, "runners/heartbeat", body, computer["token"])
    assert done.status_code == 200, done.text


def _claim(api, computer, bot):
    found = _post(api, "jobs/claim", {"bot": bot, "start_places": True}, computer["token"])
    assert found.status_code == 200, found.text
    return found.json()["attempt"]


def _state(api, bot):
    return rows(api, "SELECT state FROM bots WHERE id=?", (bot,))[0]


def test_agent_ops_takes_the_feature_owner_live_on_the_shared_cloud_machine(environment, monkeypatch):
    api = environment()
    done = api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    assert done.status_code == 200, done.text
    slug = "feature-owner"
    bot = planned_bot(api, slug)
    setup = queue_agent_ops_task(api, "Take the Feature Owner live", "Start the teammate that builds features.")
    cloud_access.apply(api.app.state.store, cloud_access.parse(signals("open")))
    hq, manager = FakeHQ(), api.app.state.cloud_machines
    monkeypatch.setattr(manager, "client", hq)
    manager.tick()
    assert [call[1] for call in hq.calls if call[0] == "create"] == ["_shared"]
    assert rows(api, "SELECT placement FROM cloud_machines WHERE bot=?", (bot,)) == [{"placement": "shared"}]
    enrolled = _post(api, "runners/enroll", {"code": hq.calls[-1][3], "label": "boat-vm", "platform": "linux"}, "")
    assert enrolled.status_code == 200, enrolled.text
    computer = enrolled.json()
    manager.tick()
    _report(api, computer)
    attempt = _claim(api, computer, "botops")
    assert attempt and attempt["task"]["id"] == setup, "Agent Ops claims its setup work on the shared machine"
    live = act(api, attempt, "POST", f"bots/{slug}/go-live", {})
    assert live.status_code == 202, live.text
    assert _state(api, bot)["state"] == "planned"
    _report(api, computer, present=[bot])
    assert _state(api, bot)["state"] == "active"
    task = queue_task(api, bot, "Build the first feature", "Add a negate function.")
    work = _claim(api, computer, bot)
    assert work and work["task"]["id"] == task, f"the Feature Owner takes no work once live: {work}"
    assert not rows(api, "SELECT 1 FROM events WHERE action='bot.needs_onboarding'")
