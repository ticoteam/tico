"""A runner renews each lease and asks for inputs every few seconds. A renewal nothing can bring back is refused from the
read, a running one never asks about a start it has made, and a poll with nothing queued reads neither the room, the
task nor the bot's settings. What a turn is refused, stopped by or given stays the same."""

import pytest

from backend import start_places, task_engine
from backend.store import H
from backend.tests.helpers.api import claim, expire, post, runner, setup_attempt
from backend.tests.helpers.claim_statements import traced
from backend.tests.helpers.task_lanes import new_task, task_bot

EXPIRED = {"code": "stale_lease", "detail": "Execution ownership expired; stop this attempt", "retryable": False}
NOT_YOURS = {"code": "forbidden", "detail": "This execution attempt is not yours", "retryable": False}
HEAVY = ("task_tags", "bot_settings", "bot_config", "conversations", "j.id AS job_id")


def naming(statements, *words):
    return [s for s in statements if any(word in s for word in words)]


def wrote(statements):
    return [s for s in statements if s.strip().upper().startswith("BEGIN IMMEDIATE")]


def update(api, sql, *args):
    with api.app.state.store.transaction() as c:
        c.execute(sql, args)


def stored(api, sql, *args):
    with api.app.state.store.read() as c:
        return c.execute(sql, args).fetchone()


def running(api):
    machine, _, attempt = setup_attempt(api)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "synthetic-thread"}, machine["token"])
    return machine["token"], attempt["id"]


def renew(api, aid, token, expected=200):
    """The answer to one renewal, and the statements it ran."""
    with traced(api) as seen:
        answer = post(api, f"attempts/{aid}/renew", {}, token, expected=expected)
    return answer if expected == 200 else answer["error"], seen


def lease_ends_soon(api, aid):
    """The next renewal is written under the lock, not answered from the read."""
    near = H.shift(H.now(), seconds=10)
    update(api, "UPDATE attempts SET lease_until=? WHERE id=?", near, aid)
    return near


def poll(api, monkeypatch, aid, token):
    """The ids one inputs poll gives the turn, every statement it ran, and those of its read after the ownership check
    that every call on a run makes."""
    execution, own, checked = api.app.state.execution, [], [0]
    check, idle_inputs = execution.attempt, execution.idle_inputs
    with traced(api) as seen, monkeypatch.context() as patched:

        def attempt(*args, **kwargs):
            row = check(*args, **kwargs)
            checked[0] = len(seen)
            return row

        def idle(*args, **kwargs):
            answer = idle_inputs(*args, **kwargs)
            own.extend(seen[checked[0] :])
            return answer

        patched.setattr(execution, "attempt", attempt)
        patched.setattr(execution, "idle_inputs", idle)
        answer = post(api, f"attempts/{aid}/inputs", {}, token)
    assert answer["attempt_id"] == aid and own
    return [m["id"] for m in answer["messages"]], seen, own


def test_a_running_renewal_never_asks_whether_its_start_waits(api):
    token, aid = running(api)
    answer, seen = renew(api, aid, token)
    assert "stop" not in answer and not wrote(seen) and not naming(seen, "start_places"), seen
    near = lease_ends_soon(api, aid)
    answer, seen = renew(api, aid, token)
    assert answer["lease_until"] > near and "stop" not in answer
    assert wrote(seen) and not naming(seen, "start_places"), seen


@pytest.mark.parametrize("written", [False, True], ids=["read", "written"])
def test_a_waiting_start_is_still_stopped_once_its_task_ends(api, monkeypatch, written):
    asked, is_waiting = [], start_places.is_waiting

    def recorded(c, aid):
        asked.append(aid)
        return is_waiting(c, aid)

    monkeypatch.setattr(start_places, "is_waiting", recorded)
    machine = task_bot(api, lanes=True)
    task = new_task(api, "Work finished while its turn waits")
    aid = claim(api, machine)["id"]
    post(api, f"attempts/{aid}/start-place", {"waiting": "pre-start requirements"}, machine["token"])
    asked.clear()
    if written:
        lease_ends_soon(api, aid)
    answer, seen = renew(api, aid, machine["token"])
    assert "stop" not in answer and asked == [aid] and bool(wrote(seen)) is written
    with api.app.state.store.transaction() as c:
        task_engine.move(c, task["id"], task_engine.DONE, "human:ana", "Finished by hand")
    if written:
        lease_ends_soon(api, aid)
    assert renew(api, aid, machine["token"])[0]["stop"] is True


@pytest.mark.parametrize("ending", ["completed", "interrupted"])
def test_a_finished_turns_renewal_is_refused_without_the_write_lock(api, ending):
    token, aid = running(api)
    if ending == "interrupted":
        post(api, "bots/ops/stop", {"run_id": aid})
    post(api, f"attempts/{aid}/complete", {"outcome": ending, "text": "Done.", "last_seq": 0}, token)
    assert stored(api, "SELECT state FROM attempts WHERE id=?", aid)[0] == ending
    api.app.state.execution.served_at = None
    error, seen = renew(api, aid, token, expected=409)
    assert error == EXPIRED and not wrote(seen), seen
    assert api.app.state.execution.served_at, "its computer is still in contact"


def test_only_the_turns_own_computer_renews_it(api):
    _, aid = running(api)
    other = runner(api, label="Another Mac")
    lease_ends_soon(api, aid)
    before = tuple(stored(api, "SELECT state,lease_until FROM attempts WHERE id=?", aid))
    for turn in (aid, "no-such-turn"):
        error, seen = renew(api, turn, other["token"], expected=403)
        assert error == NOT_YOURS and not wrote(seen), seen
    api.app.state.execution.served_at = None
    error, seen = renew(api, aid, "ana-test", expected=403)
    assert error["code"] == "identity" and not wrote(seen), seen
    assert api.app.state.execution.served_at is None, "a person's call is no computer's contact"
    assert tuple(stored(api, "SELECT state,lease_until FROM attempts WHERE id=?", aid)) == before


@pytest.mark.parametrize("state", ["running", "interrupted"])
def test_a_closed_calls_turn_still_hears_stop(api, state):
    token, aid = running(api)
    near = lease_ends_soon(api, aid)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET state=?,stop_requested_at=? WHERE id=?", (state, H.TICO_ACTOR, aid))
        H.event(c, H.TICO_ACTOR, "attempt.stop", aid, {"reason": "call_closed"})
    answer, seen = renew(api, aid, token)
    assert answer == {
        "lease_until": near,
        "lease_seconds": api.app.state.store.settings.lease_seconds,
        "stop": True,
    }
    assert not wrote(seen), seen


def test_an_expired_turn_still_comes_back(api):
    token, aid = running(api)
    expire(api, aid)
    with api.app.state.store.transaction() as c:
        api.app.state.execution.expire(c, attempt_ids=[aid])
    assert stored(api, "SELECT state FROM attempts WHERE id=?", aid)[0] == "expired"
    answer, seen = renew(api, aid, token)
    assert wrote(seen) and answer["lease_until"] > H.now() and "stop" not in answer
    assert stored(api, "SELECT state FROM attempts WHERE id=?", aid)[0] == "running"


def test_a_poll_reads_the_room_and_settings_only_when_work_could_join_the_turn(api, monkeypatch):
    token, aid = running(api)
    given, seen, own = poll(api, monkeypatch, aid, token)
    assert given == [] and not wrote(seen) and not naming(own, *HEAVY), own
    follow = post(api, "chat/ops", {"text": "Also include the weekly numbers."})["id"]
    for kept_back, free in (("held=1", "held=0"), ("redirect=1", "redirect=0"), ("slot='visit:ops'", "slot=NULL")):
        update(api, f"UPDATE jobs SET {kept_back} WHERE message_id=?", follow)
        given, seen, own = poll(api, monkeypatch, aid, token)
        assert given == [] and not wrote(seen) and not naming(own, *HEAVY), (kept_back, own)
        update(api, f"UPDATE jobs SET {free} WHERE message_id=?", follow)
    given, seen, _ = poll(api, monkeypatch, aid, token)
    assert given == [follow] and wrote(seen) and not naming(seen, "task_tags"), seen
    assert tuple(stored(api, "SELECT state,attempt_id FROM jobs WHERE message_id=?", follow)) == ("input", aid)
    # Nothing is queued now, and the input is given again until the runner says it has it.
    given, seen, own = poll(api, monkeypatch, aid, token)
    assert given == [follow] and not wrote(seen) and not naming(own, "bot_settings", "j.id AS job_id"), own
    post(api, f"attempts/{aid}/inputs/{follow}/ack", {}, token)
    assert poll(api, monkeypatch, aid, token)[0] == []


def test_a_turn_started_from_a_chat_takes_follow_ups_from_its_tasks_room_and_that_chat(api, monkeypatch):
    machine = task_bot(api, lanes=True)
    task = new_task(api, "Check the export")["id"]
    update(api, "UPDATE jobs SET state='canceled' WHERE state='queued'")
    about = {"to": "ops", "kind": "say", "refs": {"task": task}}
    post(api, "messages", {**about, "text": "Check the totals too."})
    attempt = claim(api, machine)
    aid, token = attempt["id"], machine["token"]
    post(api, f"attempts/{aid}/started", {"thread_id": "synthetic-thread"}, token)
    rooms = stored(
        api,
        "SELECT m.conversation_id,t.conversation_id FROM jobs j JOIN messages m ON m.id=j.message_id "
        "JOIN tasks t ON t.id=? WHERE j.id=?",
        task,
        attempt["job_id"],
    )
    assert attempt["lane"] == "task:" + task and rooms[0] != rooms[1]
    comment = {"text": "Use the August numbers.", "delivery": "steer", "to": "bot:ops"}
    in_room = post(api, f"tasks/{task}/comments", comment)["comment"]["id"]
    given, seen, _ = poll(api, monkeypatch, aid, token)
    assert given == [in_room] and not naming(seen, "task_tags"), seen
    in_chat = post(api, "messages", {**about, "text": "And the archive."})["id"]
    new_task(api, "Check the archive")  # another task's work waits for its own turn
    given, _, _ = poll(api, monkeypatch, aid, token)
    assert sorted(given) == sorted([in_room, in_chat])
