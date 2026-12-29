"""What a claim reads while it prepares its run under the single write lock (Execution.start_claimed): each thing once,
and nothing whose answer it already knows. The turns that do need a read (the Assistant's, a resumed or a continued
job's) still get what it says."""

import json
import sys

import pytest

from backend import bot_settings as BS
from backend import chat_goals, execution, providers, task_wakes
from backend import relationship_runs as runs
from backend.entities import store as entities
from backend.store import H
from backend.tests.helpers.api import assign, get, post, ready, runner
from backend.tests.helpers.assistant import say
from backend.tests.helpers.claim_statements import traced
from backend.tests.helpers.credentials import setup as credentials_on
from backend.tests.helpers.make_page import start as make_page
from backend.tests.helpers.meeting_task_links import task as person_task
from backend.tests.helpers.model_subscriptions import add, company, machine as paid_machine, on, pick
from backend.tests.helpers.task_lanes import RUNNER_CAPABILITIES

START = "start_claimed"
CONTINUES = ["capacity_continue_v1", "source_continue_v1"]
SAVED = {
    "thread_id": "side-thread",
    "runtime": "codex",
    "harness": "codex",
    "model": "synthetic",
    "profile": "",
    "epoch": None,
}


def spy(monkeypatch, owner, name):
    """Every call of `owner.name`: (the functions that called it, nearest first; its arguments; its answer)."""
    calls, original = [], getattr(owner, name)

    def recorded(*args, **kwargs):
        frame, callers = sys._getframe(1), []
        while frame and len(callers) < 3:
            callers.append(frame.f_code.co_name)
            frame = frame.f_back
        answer = original(*args, **kwargs)
        calls.append((callers, args, answer))
        return answer

    monkeypatch.setattr(owner, name, recorded)
    return calls


def from_start(calls, through=None):
    """The calls start_claimed makes itself, or through the one function `through`."""
    return [c for c in calls if c[0][0] == START or (through and c[0][:2] == [through, START])]


def claimed(api, machine, key=None):
    """The claim's attempt, and the statements it ran under the write lock. It asks for no start place, whose own
    grant reads the new attempt (start_places.admit)."""
    with traced(api) as seen:
        attempt = post(api, "jobs/claim", {}, token=machine["token"], key=key)["attempt"]
    assert attempt is not None
    locked, inside = [], False
    for sql in (s.strip() for s in seen):
        if sql.upper().startswith("BEGIN IMMEDIATE"):
            inside = True
        elif sql.upper().startswith(("COMMIT", "ROLLBACK")) and not sql.upper().startswith("ROLLBACK TO"):
            inside = False
        elif inside:
            locked.append(sql)
    assert any(s.startswith("INSERT INTO attempts") for s in locked)
    return attempt, locked


def ran(statements, start, *names):
    return [s for s in statements if s.startswith(start) and all(f"'{name}'" in s for name in names)]


def own_attempt(statements, attempt):
    return ran(statements, "SELECT * FROM attempts WHERE id=", attempt["id"])


def ops_machine(api, capabilities=()):
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"], capabilities)
    return machine


def queued_again(api, attempt, result=None, note=""):
    """The attempt's run was cut off, with `result` saved on it, and its job waits in the queue to run again; with
    `note`, because its operator chose to resume it."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE attempts SET state='interrupted',finished_at=?,lease_until=?,thread_id='own-thread',result=? "
            "WHERE id=?",
            (H.now(), H.now(), json.dumps(result or {}), attempt["id"]),
        )
        c.execute("UPDATE jobs SET state='queued' WHERE id=?", (attempt["job_id"],))
        if note:
            c.execute(
                "INSERT INTO job_recovery VALUES(?,?,'resume',?,'human:ana',?)",
                (attempt["job_id"], attempt["id"], note, H.now()),
            )


def test_a_fresh_subtask_claim_reads_each_thing_once_and_hands_out_the_whole_task(api, monkeypatch):
    with api.app.state.store.transaction() as c:
        BS.write(c, "ops", {**BS.read(c, "ops"), "session": "task"})
        parent = H.task_create(
            c, "human:ana", "Plan the launch", "Do this step.", "bot:ops", labels=["parent-label"], lint=False
        )["id"]
    machine = ops_machine(api, RUNNER_CAPABILITIES)
    first, _ = claimed(api, machine)
    assert first["task"]["id"] == parent
    post(api, f"attempts/{first['id']}/started", {"thread_id": "parent-thread"}, machine["token"])
    with api.app.state.store.transaction() as c:
        sub = H.task_create(
            c,
            "human:ana",
            "Write the launch note",
            "Do this step.",
            "bot:ops",
            parent_id=parent,
            labels=["sub-label"],
            lint=False,
        )["id"]
    done = {"outcome": "completed", "last_seq": 0, "text": "Planned."}
    post(api, f"attempts/{first['id']}/complete", done, machine["token"])

    loads = spy(monkeypatch, providers, "load")
    sources = spy(monkeypatch, execution, "source_continuation")
    tagged = spy(monkeypatch, H, "hydrate_task_tags")
    principals = spy(monkeypatch, api.app.state.auth, "assistant_principal")
    goals = spy(monkeypatch, chat_goals, "current")
    turn, locked = claimed(api, machine)

    assert (turn["task"]["id"], turn["task"]["session_task_id"]) == (sub, parent)
    assert ran(locked, "SELECT * FROM job_recovery") == []
    assert own_attempt(locked, turn) == [] and from_start(principals) == []
    [job] = ran(locked, "SELECT wake_class", turn["job_id"])
    assert job.startswith("SELECT wake_class,hold_until,release,released,attempt_id FROM jobs")
    assert len(from_start(loads, "bot_choice")) == 1
    assert len(from_start(sources, "continuation_thread")) == 1
    # The write of its attempt empties the snapshot's reads, so a continuation asked for after it is read again.
    after = locked[next(n for n, s in enumerate(locked) if s.startswith("INSERT INTO attempts")) :]
    assert ran(after, execution.CONTINUATION_SQL.split("?")[0], turn["job_id"]) == []
    assert [[row["id"] for row in args[1]] for _, args, _ in from_start(tagged, "task")] == [[sub]]
    assert len(from_start(goals)) == 1  # an ordinary turn still asks for its chat's goal

    # The payload is whole: the task's own tags, and the checkpoint its session's root kept.
    assert [tag["key"] for tag in turn["task"]["tags"]] == ["sub-label"]
    with api.app.state.store.read() as c:
        root = H.task(c, parent)
    # The runner's wire sends `checkpoint_by_id` under its old name (backend/runner_wire.py).
    kept = {"checkpoint": "checkpoint", "checkpoint_at": "checkpoint_at", "checkpoint_by": "checkpoint_by_id"}
    assert root["checkpoint"] == "Planned."
    assert {key: turn["task"][key] for key in kept} == {key: root[column] for key, column in kept.items()}
    assert turn["recovery"] is None and "continue_thread" not in turn


def test_a_tasks_request_and_routine_are_read_after_the_write_and_again_by_a_retry(api):
    machine = ops_machine(api)
    with api.app.state.store.transaction() as c:
        made = H.task_create(
            c, "human:ana", "Tidy the shared inbox", "Start with last week.", "bot:ops", housekeeping=True, lint=False
        )["id"]
    turn, locked = claimed(api, machine, key="words")
    request, routine = turn["task"]["request"], turn["routine"]
    assert request == {"from": "human:ana", "text": "Start with last week."}
    assert routine == {"id": made, "title": "Tidy the shared inbox"}
    words = ("'$.request')=1", "'$.instructions')", "schedule_occurrences o JOIN")
    assert not [s for s in locked if s.startswith("SELECT") and any(word in s for word in words)]

    def retried():
        return post(api, "jobs/claim", {}, token=machine["token"], key="words")["attempt"]

    again = retried()
    assert (again["id"], again["task"]["request"], again["routine"]) == (turn["id"], request, routine)

    # A claim saved by a version that wrote the task's words into its receipt keeps them on a retry after the update.
    with api.app.state.store.transaction() as c:
        saved = json.loads(c.execute("SELECT response FROM idempotency WHERE key='words'").fetchone()[0])
        assert "request" not in saved["attempt"]["task"]
        del saved["attempt"]["_deferred"]["instructed"]
        saved["attempt"]["task"]["request"] = {"from": "human:ana", "text": "As saved then."}
        saved["attempt"]["routine"] = {"id": made, "title": "As saved then"}
        c.execute("UPDATE idempotency SET response=? WHERE key='words'", (json.dumps(saved),))
    old = retried()
    assert (old["task"]["request"]["text"], old["routine"]["title"]) == ("As saved then.", "As saved then")


def test_a_task_gives_its_instructions_unless_the_waking_message_itself_carries_them(api):
    machine = ops_machine(api)
    with api.app.state.store.transaction() as c:
        made = H.task_create(c, H.TICO_ACTOR, "Set yourself up", "Read the docs.", "bot:ops", lint=False)["id"]
    first, _ = claimed(api, machine)
    assert task_wakes.INSTRUCTIONS_HEAD in first["message"]["body"] and "instructions" not in first["task"]
    post(api, f"attempts/{first['id']}/started", {"thread_id": "t"}, machine["token"])
    done = {"outcome": "completed", "last_seq": 0, "text": "Read them."}
    post(api, f"attempts/{first['id']}/complete", done, machine["token"])
    with api.app.state.store.transaction() as c:
        H.task_comment(c, H.TICO_ACTOR, made, "VERDICT: the setup is good", extra_refs={"subtask": "check-1"})
    later, _ = claimed(api, machine)
    assert later["task"]["instructions"] == "Read the docs."
    # The heading in words a resume adds is not the waking message carrying them.
    queued_again(api, later, note=f"You were told: {task_wakes.INSTRUCTIONS_HEAD}")
    resumed, _ = claimed(api, machine)
    assert resumed["job_id"] == later["job_id"] and task_wakes.INSTRUCTIONS_HEAD in resumed["message"]["body"]
    assert resumed["task"]["instructions"] == "Read the docs."


def test_the_assistants_turn_still_acts_for_its_person(api, monkeypatch):
    machine = runner(api)
    assign(api, machine, "assistant")
    ready(api, machine, ["assistant"])
    say(api, "Please plan my week around the launch")
    principals = spy(monkeypatch, api.app.state.auth, "assistant_principal")
    turn, locked = claimed(api, machine)
    [(_, _, acting)] = from_start(principals)
    assert acting.actor == turn["principal"] == "human:ana"
    assert len(own_attempt(locked, turn)) == 1
    assert "hub_mcp" not in turn  # a person's own Assistant turn is listed tools
    assert get(api, "me", turn["token"])["actor"] == "human:ana"


def test_a_resumed_job_still_carries_its_operators_instructions(api):
    machine = ops_machine(api)
    post(api, "chat/ops", {"text": "Please summarize the current work."})
    first, _ = claimed(api, machine)
    queued_again(api, first, note="The report is saved. Send it once.")
    again, locked = claimed(api, machine)
    assert again["job_id"] == first["job_id"]
    assert len(ran(locked, "SELECT * FROM job_recovery", first["job_id"], first["id"])) == 1
    assert again["message"]["body"].endswith(
        "\n\nOperator recovery instructions (human:ana):\nThe report is saved. Send it once."
    )
    assert set(again["recovery"]) == {"resume_session"}


@pytest.mark.parametrize(
    ("result", "thread"),
    [
        ({}, None),
        ({"capacity_continue": True}, "own-thread"),
        ({"lease_continue": True}, "own-thread"),
        ({"source_continue": True, "source_continuation": SAVED}, "side-thread"),
        ({"source_continue": True}, "own-thread"),  # stopped on its source, with no session of the source's saved
    ],
)
def test_a_continued_job_names_the_thread_its_cut_off_run_saved(api, result, thread):
    machine = ops_machine(api, CONTINUES)
    post(api, "chat/ops", {"text": "Please summarize the current work."})
    first, _ = claimed(api, machine)
    queued_again(api, first, result)
    again, _ = claimed(api, machine)
    assert again["job_id"] == first["job_id"]
    with api.app.state.store.read() as c:
        assert execution.continuation_thread(c, first["job_id"]) == thread
    assert again.get("continue_thread") == thread
    assert again.get("source_continuation") == result.get("source_continuation")
    assert again["message"]["body"].endswith(execution.CONTINUE_NOTE) == bool(result.get("capacity_continue"))


def test_a_job_with_its_own_payer_never_continues_the_source_session(api):
    credentials_on(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    machine = paid_machine(api, signed_in=True)
    pick(api, "ops", "claude", add(api)["id"])
    post(api, "chat/ops", {"text": "Please summarize the current work."})
    first, _ = claimed(api, machine)
    assert first["attempt_credential_required"] is True
    queued_again(api, first, {"source_continue": True, "source_continuation": SAVED})
    again, _ = claimed(api, machine)
    assert again["job_id"] == first["job_id"] and again["attempt_credential_required"] is True
    with api.app.state.store.read() as c:
        assert execution.continuation_thread(c, first["job_id"]) == "side-thread"  # saved, and not this payer's
    assert "continue_thread" not in again and "source_continuation" not in again


def test_a_page_request_asks_for_no_chat_goal(api, monkeypatch):
    task = person_task(api, private=False)
    goals = spy(monkeypatch, chat_goals, "current")
    _, attempt, _ = make_page(api, task["id"])
    assert from_start(goals) == [] and attempt["chat_goal"] is None
    assert attempt["make_page"]["task"]["id"] == task["id"]


def test_a_relationship_run_asks_for_no_chat_goal(api, monkeypatch):
    auth = api.app.state.auth
    with api.app.state.store.transaction() as c:
        owner = auth.owner_identity(c)
        entity = entities.upsert(c, owner.actor, "organization", name="North", match={})["id"]
        wake = runs.enqueue(c, auth, owner, entity, "Summarize")
        BS.write(c, runs.BOT, {**BS.read(c, runs.BOT), "runtime": "claude"})
    machine = runner(api)
    assign(api, machine, runs.BOT)
    bot = {"ready": True, "repository_present": False, "configuration_valid": True, "sign_in": "ready"}
    readiness = {
        "schema_version": 1,
        "relationship_lanes": True,
        "bots": {runs.BOT: {**bot, "runtime": "claude", "harness": "claude"}},
        "runtimes": {"claude": {"installed": True, "authenticated": "ready"}},
    }
    beat = {"version": "test", "platform": "mac", "readiness": readiness, "capabilities": ["task_lanes_v2"]}
    post(api, "runners/heartbeat", beat, token=machine["token"])
    goals = spy(monkeypatch, chat_goals, "current")
    attempt, _ = claimed(api, machine)
    assert attempt["message"]["id"] == wake
    assert from_start(goals) == [] and attempt["chat_goal"] is None
