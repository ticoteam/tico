"""A wake whose run stopped before replying stays on its chat until it is retried, superseded or its task ends, and a
person's Retry of it claims it once (backend/wake_retry.py, docs/dev/threads-contract.md §4.10). Fictional people
only: ana (owner), ben and cara."""

import threading

import pytest

from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend import thread_bot_status, wake_retry
from backend.store import H
from backend.tests.helpers.api import assign, claim, headers, post, ready, restrict, runner  # noqa: F401  (fixture)
from backend.tests.helpers.thread_halfway import bot_status, new_thread, say


def machine_for(api):
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    return machine


def stop(api, attempt, job_state="canceled", acted=False):
    """The run ends without completing, longer ago than the minute an ended run used to be shown, and its job is left
    `job_state`. `acted`: it started and called a tool that can change things, on a host that reports its tools."""
    ended = H.shift(H.now(), seconds=-(thread_bot_status.ENDED_S + 120))
    with api.app.state.store.transaction() as c:
        if acted:
            c.execute("UPDATE attempts SET started_at=? WHERE id=?", (ended, attempt["id"]))
            for seq, kind, payload in (
                (1, "status", '{"tool_events": true}'),
                (2, "tool", '{"tool": "Bash", "item_id": "t1", "status": "completed"}'),
            ):
                c.execute(
                    "INSERT INTO attempt_events(attempt_id, seq, kind, payload, created_at) VALUES (?,?,?,?,?)",
                    (attempt["id"], seq, kind, payload, ended),
                )
        c.execute("UPDATE attempts SET state='failed', finished_at=? WHERE id=?", (ended, attempt["id"]))
        c.execute("UPDATE jobs SET state=? WHERE attempt_id=?", (job_state, attempt["id"]))


def stopped_wake(api, machine, thread_id, text="@ops can you check this?", **how):
    asked = say(api, thread_id, text)
    attempt = claim(api, machine)
    stop(api, attempt, **how)
    return asked, attempt


def one(api, sql, *args):
    with api.app.state.store.read() as c:
        return [tuple(r) for r in c.execute(sql, args)]


def retry(api, row, token="ana-test", retry_id=None, key=None):
    return api.post(
        f"/api/v2/wakes/{row['wake_id']}/retry",
        json={"retry_id": retry_id or row["retry_id"]},
        headers=headers(token, key),
    )


def test_a_stopped_wake_stays_past_a_minute_until_a_newer_message_to_that_agent(api):
    machine = machine_for(api)
    thread = new_thread(api)
    asked, attempt = stopped_wake(api, machine, thread["id"])
    [row] = bot_status(api, thread["id"])
    [(wake_id,)] = one(api, "SELECT id FROM message_deliveries WHERE message_id=? AND recipient='bot:ops'", asked["id"])
    assert (row["state"], row["message_id"], row["wake_id"]) == ("stopped", asked["id"], wake_id)
    assert (row["retry_id"], row["retryable"]) == (attempt["id"], True)
    newer = say(api, thread["id"], "@ops never mind that, check the totals instead")
    rows = bot_status(api, thread["id"])
    assert [(r["state"], r["message_id"]) for r in rows] == [("up_next", newer["id"])]
    r = retry(api, row)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "superseded"), r.text


def test_a_stopped_wake_on_a_task_clears_when_the_task_ends(api):
    machine = machine_for(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Close the month", "body": "Reconcile May."})
    with api.app.state.store.transaction() as c:  # its own owner wake is out of the way: the comment's wake is the test
        c.execute("UPDATE jobs SET state='completed' WHERE state='queued'")
    room = task["conversation_id"]
    asked = post(api, f"tasks/{task['id']}/comments", {"text": "@ops can you check the May totals?"})
    stop(api, claim(api, machine))
    [row] = bot_status(api, room)
    assert (row["state"], row["message_id"]) == ("stopped", asked["comment"]["id"])
    before = one(api, "SELECT count(*) FROM changes WHERE kind='bot_status' AND subject_id=?", room)[0][0]
    post(api, f"tasks/{task['id']}/done", {"version": task["version"]})
    assert bot_status(api, room) == []
    # The end says so to the chat's readers live, though no wake, job or run changed.
    assert one(api, "SELECT count(*) FROM changes WHERE kind='bot_status' AND subject_id=?", room)[0][0] > before
    r = retry(api, row)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "ended"), r.text


def test_a_later_completed_turn_on_the_task_supersedes_a_stopped_wake(api):
    machine = machine_for(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Close the month", "body": "Reconcile May."})
    with api.app.state.store.transaction() as c:
        owner_wake = c.execute("SELECT id FROM jobs WHERE state='queued'").fetchone()[0]
        c.execute("UPDATE jobs SET state='completed' WHERE state='queued'")
    room = task["conversation_id"]
    post(api, f"tasks/{task['id']}/comments", {"text": "@ops can you check the May totals?"})
    stop(api, claim(api, machine))
    [row] = bot_status(api, room)
    assert row["state"] == "stopped"
    with api.app.state.store.transaction() as c:  # the task's own wake runs again, and its turn completes
        c.execute("UPDATE jobs SET state='queued' WHERE id=?", (owner_wake,))
    turn = claim(api, machine)
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t-" + turn["id"]}, token=machine["token"])
    post(api, f"attempts/{turn['id']}/complete", {"outcome": "completed", "last_seq": 0}, token=machine["token"])
    assert [r["state"] for r in bot_status(api, room)] == []
    r = retry(api, row)
    assert (r.status_code, r.json()["error"]["code"]) == (409, "superseded"), r.text


def test_a_retry_queues_the_job_once_and_a_second_click_answers_the_first(api):
    machine = machine_for(api)
    thread = new_thread(api)
    _, attempt = stopped_wake(api, machine, thread["id"])
    [row] = bot_status(api, thread["id"])
    first = retry(api, row)
    assert first.status_code == 200, first.text
    assert first.json()["state"] == "queued" and not first.json().get("replayed")
    again = retry(api, row)  # another click: a new Idempotency-Key
    assert again.status_code == 200, again.text
    assert again.json() == {**first.json(), "replayed": True}
    assert one(api, "SELECT state FROM jobs WHERE attempt_id=?", attempt["id"]) == [("queued",)]
    assert one(api, "SELECT count(*) FROM events WHERE action='wake.retry'") == [(1,)]
    assert [r["state"] for r in bot_status(api, thread["id"])] == ["up_next"]
    # The replacement run stops too: it is a new failure, with its own id, retried on its own.
    replacement = claim(api, machine)
    assert replacement["id"] != attempt["id"]
    stop(api, replacement)
    [after] = bot_status(api, thread["id"])
    assert (after["state"], after["retry_id"], after["wake_id"]) == ("stopped", replacement["id"], row["wake_id"])
    assert retry(api, after).json()["state"] == "queued"
    assert one(api, "SELECT count(*) FROM wake_retries") == [(2,)]


def test_simultaneous_retries_claim_once(api):
    machine = machine_for(api)
    thread = new_thread(api)
    _, attempt = stopped_wake(api, machine, thread["id"])
    [row] = bot_status(api, thread["id"])
    store, auth = api.app.state.store, api.app.state.auth
    with store.read() as c:
        who = auth.identity_for_actor(c, "human:ana")
    start, answers = threading.Barrier(2), []

    def click():
        start.wait()
        with store.transaction() as c:
            answers.append(wake_retry.retry(c, auth, who, row["wake_id"], row["retry_id"]))

    clicks = [threading.Thread(target=click) for _ in range(2)]
    for t in clicks:
        t.start()
    for t in clicks:
        t.join()
    assert sorted(bool(a.get("replayed")) for a in answers) == [False, True]
    assert one(api, "SELECT state FROM jobs WHERE attempt_id=?", attempt["id"]) == [("queued",)]
    assert one(api, "SELECT count(*) FROM events WHERE action='wake.retry'") == [(1,)]


@pytest.mark.parametrize("how", [{"job_state": "uncertain"}, {"acted": True}])
def test_a_run_that_may_have_acted_is_not_retryable_and_stays_with_its_recovery(api, how):
    machine = machine_for(api)
    thread = new_thread(api)
    _, attempt = stopped_wake(api, machine, thread["id"], **how)
    [row] = bot_status(api, thread["id"])
    assert (row["state"], row["retryable"], row["retry_id"]) == ("stopped", False, None)
    r = retry(api, row, retry_id=attempt["id"])
    assert (r.status_code, r.json()["error"]["code"]) == (409, "not_retryable"), r.text
    state = how.get("job_state", "canceled")
    assert one(api, "SELECT state FROM jobs WHERE attempt_id=?", attempt["id"]) == [(state,)]
    assert one(api, "SELECT count(*) FROM wake_retries") == [(0,)]


def test_a_person_who_may_not_wake_the_agent_cannot_retry(api):
    machine = machine_for(api)
    thread = new_thread(api, members=("human:ben", "human:cara", "bot:ops"))
    _, attempt = stopped_wake(api, machine, thread["id"])
    with api.app.state.store.transaction() as c:  # cara reads the agent but may not send it requests
        restrict(c, "ops", see={"people": ["ana", "cara"]}, read={"people": ["ana", "cara"]}, write={"people": ["ana"]})
    [row] = bot_status(api, thread["id"], "cara-test")
    assert (row["state"], row["retryable"], row["retry_id"]) == ("stopped", False, None)
    r = retry(api, row, token="cara-test", retry_id=attempt["id"])
    assert r.status_code == 403, r.text
    assert one(api, "SELECT state FROM jobs WHERE attempt_id=?", attempt["id"]) == [("canceled",)]


@pytest.mark.parametrize("held", ["paused", "quarantined"])
def test_a_paused_or_quarantined_agent_leaves_the_retry_unclaimed(api, held):
    machine = machine_for(api)
    thread = new_thread(api)
    _, attempt = stopped_wake(api, machine, thread["id"])
    [row] = bot_status(api, thread["id"])
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state=? WHERE id='ops'", (held,))
    r = retry(api, row)
    assert (r.status_code, r.json()["error"]["code"]) == (409, held), r.text
    assert one(api, "SELECT count(*) FROM wake_retries") == [(0,)]
    assert one(api, "SELECT state FROM jobs WHERE attempt_id=?", attempt["id"]) == [("canceled",)]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE id='ops'")
    assert retry(api, row).json()["state"] == "queued"
