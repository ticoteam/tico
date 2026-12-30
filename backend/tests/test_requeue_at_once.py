"""A run its computer reports interrupted is settled as the report arrives, by the rules the 10-second sweep uses
(execution.auto_reconcile), and never handed out where the old run may still be alive. The sweep stays the fallback."""

import json
import threading

import pytest

from backend import execution, runner_versions
from backend.run_diagnostics import RESTART_TEXT
from backend.tests.helpers.api import claim, expire, headers, post, ready, setup_attempt
from backend.tests.helpers.execution_review import job_state, sweep
from backend.tests.helpers.held_runs import agent_ops

SINCE = runner_versions.ENDS_LEFT_TURNS


def on_release(api, machine, release=SINCE):
    """The computer's heartbeat names its release, as a real runner's does."""
    ready(api, machine, ["ops"])
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO runner_versions(runner_id,release,kind,reported_at) VALUES(?,?,'linux','') "
            "ON CONFLICT(runner_id) DO UPDATE SET release=excluded.release",
            (machine["runner_id"], release),
        )


def begin(api, machine, attempt, command=None):
    """The run starts, says it reports its tool calls, and maybe runs a shell command."""
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t1"}, machine["token"])
    events = [{"seq": 1, "kind": "status", "payload": {"state": "active", "tool_events": True}}]
    if command:
        call = {"tool": "Bash", "status": "started", "item_id": "b1", "summary": command}
        events.append({"seq": 2, "kind": "tool", "payload": call})
    post(api, f"attempts/{attempt['id']}/events", {"events": events}, machine["token"])
    return len(events)


def cut(api, machine, attempt, seq, key=None, expected=200):
    """The computer was killed and its next runner reports the run."""
    body = {"outcome": "interrupted", "last_seq": seq, "text": RESTART_TEXT}
    return post(api, f"attempts/{attempt['id']}/complete", body, machine["token"], key=key, expected=expected)


def decisions(api, job_id):
    with api.app.state.store.read() as c:
        rows = c.execute(
            "SELECT detail FROM events WHERE action='job.auto_reconcile' AND target=? ORDER BY rowid", (job_id,)
        ).fetchall()
    return [json.loads(row[0])["decision"] for row in rows]


def running(api, release=SINCE, command=None):
    machine, _, attempt = setup_attempt(api)
    on_release(api, machine, release)
    return machine, attempt, begin(api, machine, attempt, command)


def test_a_cut_run_is_queued_as_its_report_arrives_and_handed_out_once(api):
    machine, attempt, seq = running(api, command="cargo check")
    cut(api, machine, attempt, seq)
    assert job_state(api, attempt["job_id"]) == "queued"
    again = claim(api, machine)
    assert again["job_id"] == attempt["job_id"] and again["id"] != attempt["id"]
    assert "Check what already happened first" in again["message"]["body"]
    assert claim(api, machine) is None and sweep(api) == []
    assert decisions(api, attempt["job_id"]) == ["resume"]


def test_a_request_that_keeps_killing_its_runner_runs_twice_and_no_more(api):
    machine, attempt, seq = running(api)
    cut(api, machine, attempt, seq)
    again = claim(api, machine)
    cut(api, machine, again, begin(api, machine, again))
    assert job_state(api, attempt["job_id"]) == "canceled"
    assert decisions(api, attempt["job_id"]) == ["resume", "dismiss"]
    assert claim(api, machine) is None


@pytest.mark.parametrize("release", ["", "0.6.618"])
def test_a_runner_that_may_leave_the_old_run_alive_waits_for_the_sweep(api, release):
    machine, attempt, seq = running(api, release)
    cut(api, machine, attempt, seq)
    assert job_state(api, attempt["job_id"]) == "uncertain" and claim(api, machine) is None
    assert [d["state"] for d in sweep(api)] == ["queued"]


def test_a_run_that_may_have_acted_outside_is_held_not_queued(api):
    agent_ops(api)
    machine, attempt, seq = running(api, command="gh pr merge 42 --squash")
    cut(api, machine, attempt, seq)
    assert job_state(api, attempt["job_id"]) == "uncertain" and decisions(api, attempt["job_id"]) == []
    assert sweep(api) == [] and claim(api, machine) is None
    with api.app.state.store.read() as c:
        held = c.execute("SELECT count(*) FROM events WHERE action='job.held' AND target=?", (attempt["id"],))
        assert held.fetchone()[0] == 1


def test_a_stopped_run_stays_stopped(api):
    machine, attempt, seq = running(api)
    post(api, "bots/ops/stop", {})
    cut(api, machine, attempt, seq)
    assert job_state(api, attempt["job_id"]) == "canceled" and decisions(api, attempt["job_id"]) == []
    assert claim(api, machine) is None


def test_a_cut_run_waits_while_a_live_run_may_be_doing_the_same_work(api):
    machine, attempt, seq = running(api)
    post(api, "tasks", {"owner": "ops", "title": "Price page", "body": "Draft it."})
    other = claim(api, machine)
    post(api, f"attempts/{other['id']}/started", {"thread_id": "t2"}, machine["token"])
    with api.app.state.store.transaction() as c:  # it took in a message of the cut run's chat
        c.execute(
            "INSERT INTO attempt_conversations(attempt_id,conversation_id) "
            "SELECT ?,m.conversation_id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.id=?",
            (other["id"], attempt["job_id"]),
        )
    cut(api, machine, attempt, seq)
    assert job_state(api, attempt["job_id"]) == "uncertain"
    done = {"outcome": "completed", "last_seq": 0, "text": "Done."}
    post(api, f"attempts/{other['id']}/complete", done, machine["token"])
    assert [d["state"] for d in sweep(api)] == ["queued"]


def test_a_late_second_report_leaves_the_new_run_alone(api):
    machine, attempt, seq = running(api)
    cut(api, machine, attempt, seq, key="first")
    again = claim(api, machine)
    cut(api, machine, attempt, seq, key="first")  # the same report sent again: its first answer
    cut(api, machine, attempt, seq, key="second", expected=409)
    assert job_state(api, attempt["job_id"]) not in ("queued", "uncertain", "canceled")
    assert decisions(api, attempt["job_id"]) == ["resume"]
    assert begin(api, machine, again) == 1  # the new run still holds its place


def test_two_reports_at_once_queue_the_run_once(api):
    machine, attempt, seq = running(api)
    body, codes = {"outcome": "interrupted", "last_seq": seq, "text": RESTART_TEXT}, []
    gate = threading.Barrier(2)

    def send():
        gate.wait()
        sent = api.post(f"/api/v2/attempts/{attempt['id']}/complete", json=body, headers=headers(machine["token"]))
        codes.append(sent.status_code)

    threads = [threading.Thread(target=send) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(codes) == [200, 409]
    assert job_state(api, attempt["job_id"]) == "queued" and decisions(api, attempt["job_id"]) == ["resume"]


def test_a_report_after_the_lease_lapsed_queues_the_run_once(api):
    machine, attempt, seq = running(api, command="cargo check")
    expire(api, attempt["id"])
    assert claim(api, machine) is None and job_state(api, attempt["job_id"]) == "uncertain"
    cut(api, machine, attempt, seq)
    assert job_state(api, attempt["job_id"]) == "queued"
    assert sweep(api) == [] and decisions(api, attempt["job_id"]) == ["resume"]


def test_a_failed_settlement_keeps_the_report_for_the_sweep(api, monkeypatch):
    machine, attempt, seq = running(api)

    def broken(self, c, **kwargs):
        c.execute("UPDATE jobs SET state='queued' WHERE id=?", (attempt["job_id"],))
        raise ValueError("no")

    with monkeypatch.context() as patch:
        patch.setattr(execution.Execution, "auto_reconcile", broken)
        cut(api, machine, attempt, seq)
    assert job_state(api, attempt["job_id"]) == "uncertain"
    assert [d["state"] for d in sweep(api)] == ["queued"]
