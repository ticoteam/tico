"""Every call a runner makes about a turn reads its attempt, joined to its job and its bot, under the single write lock.
What that row holds is not read again by the rest of the call: the bot's state, and the job's message and slot. A row
the call reads again on the way (a quarantine's Stop, a lapsed lease's return) still holds them, and a row that never
had them is answered the same."""

import json
import sys

import pytest

from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.helpers.api import claim, expire, post, setup_attempt
from backend.tests.helpers.claim_statements import traced
from backend.tests.helpers.task_lanes import new_task, task_bot

JOINED = ("job_message_id", "job_slot", "bot_state")
BOT = "SELECT * FROM bots WHERE id="
JOB_MESSAGE = "SELECT message_id FROM jobs WHERE id="
JOB_SLOT = "SELECT message_id,slot FROM jobs WHERE id="
SAVED = {"thread_id": "side-thread", "runtime": "codex", "harness": "codex", "model": "synthetic"}


def ran(statements, *starts):
    return [s for s in statements if s.strip().startswith(starts)]


def update(api, sql, *args):
    with api.app.state.store.transaction() as c:
        c.execute(sql, args)


def stored(api, sql, *args):
    with api.app.state.store.read() as c:
        return c.execute(sql, args).fetchone()


def running(api):
    """A computer, and its turn of a person's chat, under way."""
    machine, _, attempt = setup_attempt(api)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "synthetic-thread"}, machine["token"])
    return machine, attempt


def who_is(machine):
    return Identity("runner:" + machine["runner_id"], "runner", runner_id=machine["runner_id"])


def lease_ends_soon(api, aid):
    """The next renewal is written under the lock, not answered from the read."""
    update(api, "UPDATE attempts SET lease_until=? WHERE id=?", H.shift(H.now(), seconds=10), aid)


def called(api, attempt, call, body, token, expected=200):
    """The answer to one call about the turn, every statement it ran, and those it ran under the write lock."""
    with traced(api) as seen:
        answer = post(api, f"attempts/{attempt['id']}/{call}", body, token, expected=expected)
    locked, inside = [], False
    for sql in (s.strip() for s in seen):
        if sql.upper().startswith("BEGIN IMMEDIATE"):
            inside = True
        elif sql.upper().startswith(("COMMIT", "ROLLBACK")) and not sql.upper().startswith("ROLLBACK TO"):
            inside = False
        elif inside:
            locked.append(sql)
    return answer, seen, locked


def bare(row):
    """The attempt's row as a caller that reads it without its job and bot has it."""
    return {key: row[key] for key in row.keys() if key not in JOINED}


def traced_call(c, call):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        return call(), seen
    finally:
        c.set_trace_callback(None)


def test_a_live_turns_writes_read_neither_its_bot_nor_its_job_again(api):
    machine, attempt = running(api)
    token = machine["token"]
    batch = {"events": [{"seq": 1, "kind": "message", "payload": {"text": "Synthetic output."}}]}
    lease_ends_soon(api, attempt["id"])
    renewed, seen, locked = called(api, attempt, "renew", {}, token)
    assert "stop" not in renewed and locked and not ran(locked, BOT) and not ran(seen, JOB_MESSAGE), seen
    sent, seen, locked = called(api, attempt, "events", batch, token)
    assert sent["ack_seq"] == 1 and locked and not ran(locked, BOT) and not ran(seen, JOB_MESSAGE), seen
    named, seen, locked = called(api, attempt, "thread", {"thread_id": "later-thread"}, token)
    assert named == {"thread_id": "later-thread"} and locked and not ran(seen, JOB_MESSAGE), seen
    assert stored(api, "SELECT thread_id FROM attempts WHERE id=?", attempt["id"])[0] == "later-thread"


@pytest.mark.parametrize("state", ["paused", "archived"])
def test_a_bot_that_is_not_active_still_loses_its_turn(api, state):
    machine, attempt = running(api)
    update(api, "UPDATE bots SET state=? WHERE id='ops'", state)
    refused, _, _ = called(api, attempt, "renew", {}, machine["token"], expected=409)
    assert refused["error"]["code"] == "stale_lease"


def test_a_quarantine_stops_the_turn_it_caught_and_not_a_persons_later_one(api):
    machine, attempt = running(api)
    token, aid = machine["token"], attempt["id"]
    with api.app.state.store.transaction() as c:
        H.quarantine(c, "ops", "10 refusals today")
    began = stored(api, "SELECT created_at FROM attempts WHERE id=?", aid)[0]
    since = stored(api, "SELECT created_at FROM holds WHERE kind='quarantine' AND holdable_id='ops'")[0]
    # The person's message was claimed after the quarantine began: the turn runs on.
    update(api, "UPDATE holds SET created_at=? WHERE kind='quarantine'", H.shift(began, seconds=-60))
    lease_ends_soon(api, aid)
    answer, _, locked = called(api, attempt, "renew", {}, token)
    assert "stop" not in answer and locked and not ran(locked, BOT), locked
    # It was under way when the quarantine began: it is stopped, with the reason.
    update(api, "UPDATE holds SET created_at=? WHERE kind='quarantine'", since)
    answer, _, _ = called(api, attempt, "renew", {}, token)
    assert answer["stop"] is True and answer["stop_reason"].startswith("Quarantined: 10 refusals today")
    assert stored(api, "SELECT stop_requested_at FROM attempts WHERE id=?", aid)[0] == H.TICO_ACTOR


@pytest.mark.parametrize("reading", [True, False], ids=["read", "written"])
@pytest.mark.parametrize("how", ["stopped", "restored"])
def test_a_row_read_again_on_the_way_keeps_its_job_and_bot(api, how, reading):
    machine, attempt = running(api)
    execution, store, aid = api.app.state.execution, api.app.state.store, attempt["id"]
    update(api, "UPDATE jobs SET slot='visit:ops' WHERE id=?", attempt["job_id"])
    if how == "stopped":
        with store.transaction() as c:
            H.quarantine(c, "ops", "10 refusals today")
    else:
        expire(api, aid)
        with store.transaction() as c:
            execution.expire(c, attempt_ids=[aid])
        assert stored(api, "SELECT state FROM attempts WHERE id=?", aid)[0] == "expired"
    with store.transaction() as c:
        row = execution.attempt(c, who_is(machine), aid, reading=reading)
        kept = c.execute("SELECT state,stop_requested_at FROM attempts WHERE id=?", (aid,)).fetchone()
        (owner, seen) = traced_call(c, lambda: execution.current_owner(c, who_is(machine), row))
    state = "quarantined" if how == "stopped" else "active"
    assert tuple(row[key] for key in JOINED) == (attempt["message"]["id"], "visit:ops", state)
    assert row["state"] == "running" and bool(row["stop_requested_at"]) is (how == "stopped")
    assert owner is True and not ran(seen, BOT), seen
    # A read shows the Stop or the return; only a write records it.
    if not reading:
        assert (kept["state"], kept["stop_requested_at"]) == (row["state"], row["stop_requested_at"])
    else:
        assert (kept["state"], kept["stop_requested_at"]) == ("running" if how == "stopped" else "expired", None)


@pytest.mark.parametrize("joined", [True, False], ids=["joined", "bare"])
def test_a_poll_keeps_a_card_slots_turn_to_its_own_job(api, monkeypatch, joined):
    machine, attempt = running(api)
    execution, token = api.app.state.execution, machine["token"]
    if not joined:
        whole = execution.attempt
        monkeypatch.setattr(execution, "attempt", lambda *args, **kwargs: bare(whole(*args, **kwargs)))
    follow = post(api, "chat/ops", {"text": "Also include the weekly numbers."})["id"]
    update(api, "UPDATE jobs SET slot='visit:ops' WHERE id=?", attempt["job_id"])
    given, seen, _ = called(api, attempt, "inputs", {}, token)
    assert given["messages"] == [] and bool(ran(seen, JOB_SLOT)) is not joined, seen
    assert stored(api, "SELECT state FROM jobs WHERE message_id=?", follow)[0] == "queued"
    update(api, "UPDATE jobs SET slot=NULL WHERE id=?", attempt["job_id"])
    given, seen, _ = called(api, attempt, "inputs", {}, token)
    assert [m["id"] for m in given["messages"]] == [follow] and bool(ran(seen, JOB_SLOT)) is not joined, seen


@pytest.mark.parametrize("continued", [False, True], ids=["own", "continued"])
def test_the_thread_a_turn_is_on_answers_its_message_without_reading_its_job(api, continued):
    machine, attempt = running(api)
    execution, store, who = api.app.state.execution, api.app.state.store, who_is(machine)
    if continued:
        saved = json.dumps({"source_continue": True, "source_continuation": SAVED})
        update(api, "UPDATE attempts SET result=? WHERE id=?", saved, attempt["id"])
    for strip in (dict, bare):
        with store.transaction() as c:
            row = strip(execution.attempt(c, who, attempt["id"]))
            if continued:
                with pytest.raises(Problem) as refused:
                    execution.record_thread(c, who, row, "another-thread")
                assert refused.value.code == "wrong_thread"
            message, seen = traced_call(c, lambda: execution.record_thread(c, who, row, "side-thread"))
        assert message == attempt["message"]["id"] and bool(ran(seen, JOB_MESSAGE)) is (strip is bare), seen
    assert stored(api, "SELECT thread_id FROM attempts WHERE id=?", attempt["id"])[0] == "side-thread"


@pytest.mark.parametrize(("state", "owns"), [("active", True), ("paused", False), ("quarantined", True)])
def test_a_row_without_its_bots_state_has_the_same_owner(api, state, owns):
    machine, attempt = running(api)
    execution, who = api.app.state.execution, who_is(machine)
    update(api, "UPDATE bots SET state=? WHERE id='ops'", state)
    with api.app.state.store.read() as c:
        row = execution.attempt(c, who, attempt["id"], active=False, reading=True)
        # A quarantined bot's computer still speaks for the turn, which has the quarantine's Stop on it.
        assert row["bot_state"] == state and bool(row["stop_requested_at"]) is (state == "quarantined")
        other = Identity("runner:other", "runner", runner_id="other")
        for given in (row, bare(row), {**bare(row), "bot_state": None}):
            assert execution.current_owner(c, who, given) is owns
            assert execution.current_owner(c, other, given) is False


@pytest.mark.parametrize(
    ("call", "body"),
    [
        ("background-done", {"commands": [{"description": "Run the checks", "exit": 0, "tail": "All passed"}]}),
        ("late-reply", {"text": "The checks passed.", "asked": []}),
    ],
)
def test_a_wake_after_the_turn_reads_neither_its_job_nor_its_tasks_tags(api, monkeypatch, call, body):
    machine = task_bot(api, lanes=True)
    task = new_task(api, "Check the export")
    attempt, token = claim(api, machine), machine["token"]
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "synthetic-thread"}, token)
    done = {"outcome": "completed", "text": "Checks running.", "last_seq": 0}
    post(api, f"attempts/{attempt['id']}/complete", done, token)
    hydrate, askers = H.hydrate_task_tags, []

    def recorded(*args, **kwargs):
        # Saying the notice may read a task's tags for its own rules: only the wake's own read of the task counts.
        askers.append(sys._getframe(2).f_code.co_name)
        return hydrate(*args, **kwargs)

    monkeypatch.setattr(H, "hydrate_task_tags", recorded)
    answer, seen, locked = called(api, attempt, call, body, token)
    assert answer == {"woke": True} and locked and not ran(seen, JOB_MESSAGE), seen
    assert "_wake_after_turn" not in askers
    notice = stored(
        api,
        "SELECT m.conversation_id=t.conversation_id FROM messages m JOIN tasks t ON t.id=json_extract(m.refs,'$.task') "
        "WHERE t.id=? AND m.recipient_id='bot:ops' AND json_extract(m.refs,'$.wake')=?",
        task["id"],
        call,
    )
    assert notice and notice[0] == 1, "it is said in the task's own room"
