"""What a finished turn left running on its computer (backend/kept_sessions.py): the computer names it, the thread's bot
status shows it to who may stop it, and a Stop or its task's close has the computer end it."""

import pytest

from backend import events as E
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner, setup_attempt  # noqa: F401
from backend.tests.helpers.close_stops_work import requester, task_turn


def beat(api, machine, *kept, expected=200):
    body = {"version": "test", "platform": "test", "readiness": {}, "kept_sessions": list(kept)}
    return post(api, "runners/heartbeat", body, token=machine["token"], expected=expected)


def finish(api, machine, attempt):
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "thread"}, machine["token"])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "The build runs in the background."},
        machine["token"],
    )


def left(api, thread, token="ana-test"):
    return get(api, f"threads/{thread}/bot-status", token=token)["left_running"]


def close(api, task):
    with api.app.state.store.transaction() as c:
        H.task_close(c, requester(api, task["id"]), task["id"], note="Done.")


def told_since(api, machine, seq):
    with api.app.state.store.read() as c:
        sent = E.runner_read(c, machine["runner_id"], "runner:" + machine["runner_id"], seq)[0]
        return [data["kind"] for _, data in sent if data["kind"] == "kept_sessions"]


def newest(api):
    with api.app.state.store.read() as c:
        return E.latest(c)


def chat_turn(api):
    machine, message, attempt = setup_attempt(api)
    finish(api, machine, attempt)
    with api.app.state.store.read() as c:
        thread = c.execute(
            "SELECT m.conversation_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
            "JOIN messages m ON m.id=j.message_id WHERE a.id=?",
            (attempt["id"],),
        ).fetchone()[0]
    return machine, attempt["id"], thread


def test_a_stop_after_the_turn_ends_what_it_left_running(api):
    machine, run, thread = chat_turn(api)
    assert "end_kept" not in beat(api, machine, run)
    [row] = left(api, thread)
    assert (row["actor"], row["run_id"], row["stopping"]) == ("bot:ops", run, False)
    page = get(api, f"threads/{thread}/timeline?flat=1")
    assert page["left_running"] == [row]
    seq = newest(api)
    assert post(api, "bots/ops/stop", {"run_id": run}) == {"run_id": run, "stopping": True}
    assert told_since(api, machine, seq) == ["kept_sessions"]
    assert left(api, thread)[0]["stopping"] is True
    # A second press asks nothing new.
    seq = newest(api)
    post(api, "bots/ops/stop", {"run_id": run})
    assert told_since(api, machine, seq) == []
    assert beat(api, machine, run)["end_kept"] == [run]
    assert "end_kept" not in beat(api, machine)
    assert left(api, thread) == []
    post(api, "bots/ops/stop", {"run_id": run}, expected=409)


def test_a_stop_without_a_run_takes_the_only_one_left_running(api):
    machine, run, thread = chat_turn(api)
    beat(api, machine, run)
    post(api, "chat/ops", {"text": "Now check the footer."})
    ready(api, machine, ["ops"])
    second = claim(api, machine)
    finish(api, machine, second)
    beat(api, machine, run, second["id"])
    refused = post(api, "bots/ops/stop", {}, expected=409)
    assert refused["error"]["code"] == "ambiguous" and set(refused["error"]["runs"]) == {run, second["id"]}
    beat(api, machine, second["id"])
    assert post(api, "bots/ops/stop", {})["run_id"] == second["id"]


def test_only_who_manages_the_bot_sees_and_stops_what_is_left_running(api):
    machine, run, thread = chat_turn(api)
    beat(api, machine, run)
    post(api, "bots/ops/stop", {"run_id": run}, token="cara-test", expected=403)
    response = api.get(f"/api/v2/threads/{thread}/bot-status", headers=headers("cara-test"))
    assert response.status_code != 200 or response.json()["left_running"] == []
    assert left(api, thread)[0]["stopping"] is False


def test_closing_a_task_ends_what_its_finished_turn_left_running(api):
    machine, task, attempt, conversation = task_turn(api)
    finish(api, machine, attempt)
    assert "end_kept" not in beat(api, machine, attempt["id"])
    seq = newest(api)
    close(api, task)
    assert told_since(api, machine, seq) == ["kept_sessions"]
    assert beat(api, machine, attempt["id"])["end_kept"] == [attempt["id"]]


def test_a_command_reported_only_after_the_close_ends_too(api):
    machine, task, attempt, conversation = task_turn(api)
    finish(api, machine, attempt)
    close(api, task)
    assert beat(api, machine, attempt["id"])["end_kept"] == [attempt["id"]]


@pytest.mark.parametrize(
    "spared",
    ["UPDATE attempts SET lane='main' WHERE id=?", "UPDATE attempts SET created_at='2999-01-01T00:00:00Z' WHERE id=?"],
    ids=["a session other work shares", "a turn begun after the close"],
)
def test_a_close_leaves_other_work_running(api, spared):
    machine, task, attempt, conversation = task_turn(api)
    finish(api, machine, attempt)
    with api.app.state.store.transaction() as c:
        c.execute(spared, (attempt["id"],))
    close(api, task)
    assert "end_kept" not in beat(api, machine, attempt["id"])


def test_a_removed_computer_leaves_nothing_to_stop(api):
    machine, run, thread = chat_turn(api)
    beat(api, machine, run)
    post(api, "bots/ops/stop", {"run_id": run})
    seq = newest(api)
    post(api, f"computers/{machine['runner_id']}/revoke", {"confirm_assigned": True})
    assert left(api, thread) == []
    with api.app.state.store.read() as c:
        moved = c.execute("SELECT kind FROM changes WHERE seq>? AND topic='threads'", (seq,)).fetchall()
    assert ("bot_status",) in [tuple(row) for row in moved], "an open chat is told"
    post(api, "bots/ops/stop", {"run_id": run}, expected=409)


def test_a_computer_names_only_its_own_turns_and_an_older_one_names_none(api):
    machine, run, thread = chat_turn(api)
    other = runner(api, label="Other")
    beat(api, other, run, "no-such-run")
    assert left(api, thread) == []
    beat(api, machine, run)
    beat(api, other)
    assert len(left(api, thread)) == 1
    # Put back to a release that sends no field, the computer has none to end.
    ready(api, machine, ["ops"])
    assert left(api, thread) == []
