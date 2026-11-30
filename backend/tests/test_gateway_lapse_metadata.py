"""FV-15 bug 2: what a claim handed a Gateway run (`gateway_connection.hand_out`) outlives a lapsed lease.

A lapse that leaves the run `uncertain`, or that a late completion makes itself (`expire(completing=True)`), must keep
it: the late result is judged by it (a Gateway refusal, the Gateway login's hold) and a restored run asks for its key
again. It goes when the run settles for good: its result is filed, or a person (or the sweep) decides the job."""

import pytest

from backend.store import H
from backend.tests.helpers.api import assign, claim, post, runner  # noqa: F401
from backend.tests.helpers.gateway_connection import KEY, fake_gateway, handed_to, put_bot_on, ready, save, setup

NO_ROUTE = "Tico AI Gateway: no Tico route for this request (no_route)"


def gateway_run(api, monkeypatch):
    """A started run on a Tico model, its key handed out, whose lease has just lapsed."""
    setup(api, monkeypatch)
    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)
    put_bot_on(api, "ops", "tico-medium-1.0")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    post(api, "chat/ops", {"text": "Use only the synthetic fixture"})
    attempt = claim(api, machine, "ops")
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "gateway"}, machine["token"])
    assert "TICOAI_GATEWAY_KEY" in handed_to(api, machine, attempt)
    return machine, attempt


def lapse(api, attempt, sweep=True):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=-120), attempt["id"]))
        if sweep:
            api.app.state.execution.expire(c, attempt_ids=[attempt["id"]])


def remembered(api, attempt):
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT count(*) FROM registry_metadata WHERE key=?", ("gateway-attempt:" + attempt["id"],)
        ).fetchone()[0]


def refused(api, machine, attempt):
    post(
        api,
        f"attempts/{attempt['id']}/events",
        {"events": [{"seq": 1, "kind": "error", "payload": {"error": NO_ROUTE, "limit": False}}]},
        machine["token"],
    )
    return post(
        api, f"attempts/{attempt['id']}/complete", {"outcome": "failed", "last_seq": 1, "text": ""}, machine["token"]
    )


@pytest.mark.parametrize("swept", [False, True])
def test_a_gateway_refusal_reported_after_the_lease_lapsed_still_reads_as_the_gateways(api, monkeypatch, swept):
    """The result arrives late, before (completing) or after (the sweep left it uncertain) the lapse was swept. It is
    still a Gateway refusal, said as one, not a plain crash: the claim's record of the Tico model is still there."""
    machine, attempt = gateway_run(api, monkeypatch)
    lapse(api, attempt, sweep=swept)
    assert remembered(api, attempt) == 1
    refused(api, machine, attempt)
    with api.app.state.store.read() as c:
        status = H.status(c, "ops")
    assert status["focus"] == "No Tico route for this request. This run is saved for later", status["focus"]
    # Settled for good: nothing is left behind.
    assert remembered(api, attempt) == 0


def test_a_restored_gateway_run_is_handed_its_key_again(api, monkeypatch):
    """The lease lapsed mid-turn and the runner came back within STALL_MAX: the turn on the computer never stopped,
    so its relay still needs the Gateway key the claim handed it."""
    machine, attempt = gateway_run(api, monkeypatch)
    lapse(api, attempt)
    post(api, f"attempts/{attempt['id']}/renew", {}, token=machine["token"])
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0] == "running"
    assert "TICOAI_GATEWAY_KEY" in handed_to(api, machine, attempt)


@pytest.mark.parametrize("decision", ["resume", "dismiss"])
def test_deciding_a_lapsed_gateway_run_forgets_what_it_was_handed(api, monkeypatch, decision):
    machine, attempt = gateway_run(api, monkeypatch)
    lapse(api, attempt)
    assert remembered(api, attempt) == 1
    post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            "decision": decision,
            "note": "Checked the synthetic fixture.",
            "acknowledge_uncertain_effects": True,
            "run_id": attempt["id"],
        },
    )
    assert remembered(api, attempt) == 0


def test_a_late_result_only_filed_forgets_what_the_run_was_handed(api, monkeypatch):
    """A Stop pressed after the lapse stands over the late answer: the result is only filed on its run
    (`file_result`), and that is the run's end, so the claim's record goes with it."""
    machine, attempt = gateway_run(api, monkeypatch)
    lapse(api, attempt)
    assert post(api, "bots/ops/stop", {"run_id": attempt["id"]}) == {"run_id": attempt["id"], "stopping": True}
    assert remembered(api, attempt) == 1
    filed = post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Synthetic answer."},
        machine["token"],
    )
    assert filed["filed"] is True
    assert remembered(api, attempt) == 0
