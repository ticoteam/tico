"""A run whose harness said the same request fails the same way again (`failure` kind validation_error, retryable
false: a Codex start its managed requirements refuse, an HTTP 413) fails once: neither the quiet retry for a fast
failure nor the recovery sweep runs it again, and its reason is the run's text (#8134)."""

from backend.store import H
from backend.tests.helpers.api import claim, post, ready
from backend.tests.helpers.run_failures import at, fail, setup

REASON = "Codex's managed requirements on this computer do not allow the approval policy `Granular`."
TERMINAL = {"kind": "validation_error", "code": "codex_requirements", "retryable": False}


def runs_of(api, job_id):
    with api.app.state.store.read() as c:
        state = c.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
        runs = c.execute("SELECT COUNT(*) FROM attempts WHERE job_id=?", (job_id,)).fetchone()[0]
    return state, runs


def test_a_terminal_failure_is_never_run_again_by_the_quiet_retry_or_the_recovery_sweep(api, monkeypatch):
    machine = setup(api, monkeypatch, tasks=1)
    attempt = claim(api, machine)
    fail(api, machine, attempt, REASON, summary=REASON, failure=TERMINAL)
    assert runs_of(api, attempt["job_id"]) == ("failed", 1)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT final_text FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0] == REASON
    # A day on, the sweep that resumes stopped runs and the claim leave it as it was.
    at(monkeypatch, api, H.shift("2026-10-24T12:00:00.000000Z", hours=30))
    with api.app.state.store.transaction() as c:
        api.app.state.execution.auto_reconcile(c)
    ready(api, machine, ["ops"])
    assert claim(api, machine) is None
    assert runs_of(api, attempt["job_id"]) == ("failed", 1)


def test_without_the_terminal_field_the_run_is_not_failed_outright(api, monkeypatch):
    machine = setup(api, monkeypatch, tasks=1)
    attempt = claim(api, machine)
    fail(api, machine, attempt, REASON, summary=REASON, failure={**TERMINAL, "retryable": None})
    assert runs_of(api, attempt["job_id"])[0] != "failed"


def test_a_terminal_failure_after_a_tool_ran_is_held_for_review(api, monkeypatch):
    machine = setup(api, monkeypatch, tasks=1)
    attempt = claim(api, machine)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t-" + attempt["id"]}, machine["token"])
    tool = {"seq": 1, "kind": "tool", "payload": {"name": "Bash", "input": "git push"}}
    post(api, f"attempts/{attempt['id']}/events", {"events": [tool]}, machine["token"])
    body = {"outcome": "failed", "last_seq": 1, "text": REASON, "failure": TERMINAL}
    post(api, f"attempts/{attempt['id']}/complete", body, machine["token"])
    assert runs_of(api, attempt["job_id"]) == ("uncertain", 1)
