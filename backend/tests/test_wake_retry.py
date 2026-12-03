"""A wake whose run stopped before replying stays on its chat until it is retried, superseded or its task ends, and a
person's Retry of it claims it once (backend/wake_retry.py, docs/dev/threads-contract.md §4.10). Fictional people
only: ana (owner), ben and cara."""

import threading

import pytest

from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend import thread_bot_status, threads, wake_retry
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, headers, post, ready, restrict, runner  # noqa: F401  (fixture)
from backend.tests.helpers.thread_halfway import bot_status, new_thread, say
from backend.tests.helpers.threads_delivery import bot_post


def machine_for(api):
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    return machine


def stop(api, attempt, job_state="canceled", acted=False, fresh=False):
    """The run ends without completing, longer ago than the minute an ended run used to be shown (`fresh`: just now),
    and its job is left `job_state`. `acted`: it started and called a tool that can change things, on a host that
    reports its tools."""
    ended = H.now() if fresh else H.shift(H.now(), seconds=-(thread_bot_status.ENDED_S + 120))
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
    [shown] = bot_status(api, thread["id"])  # the row offers no Retry the route would refuse
    assert (shown["state"], shown["retryable"], shown["retry_id"]) == ("stopped", False, None)
    r = retry(api, row)
    assert (r.status_code, r.json()["error"]["code"]) == (409, held), r.text
    assert one(api, "SELECT count(*) FROM wake_retries") == [(0,)]
    assert one(api, "SELECT state FROM jobs WHERE attempt_id=?", attempt["id"]) == [("canceled",)]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE id='ops'")
    assert retry(api, row).json()["state"] == "queued"


def run_post(api, attempt, thread_id, text):
    """A post the run makes itself, as a tool call: the run's token sets H.RUN for its requests (app.py)."""
    reset = H.RUN.set(attempt["id"])
    try:
        return bot_post(api, "bot:ops", thread_id, text)
    finally:
        H.RUN.reset(reset)


def code_of(r):
    return r.status_code, r.json()["error"]["code"]


def test_a_message_steered_into_another_chats_run_retries_nothing_there(api):
    machine = machine_for(api)
    first = new_thread(api)
    say(api, first["id"], "@ops can you check the launch date?")
    attempt = claim(api, machine)
    other = new_thread(api, title="Elsewhere")
    steered = say(api, other["id"], "@ops and the budget?")
    with api.app.state.store.transaction() as c:  # it went into the running turn as an input, with no job of its own
        c.execute("DELETE FROM jobs WHERE bot_id='ops' AND state='queued'")
        c.execute("INSERT INTO attempt_inputs(attempt_id, message_id) VALUES (?,?)", (attempt["id"], steered["id"]))
    stop(api, attempt)
    [row] = bot_status(api, other["id"])
    assert (row["state"], row["retryable"], row["retry_id"]) == ("stopped", False, None)
    assert code_of(retry(api, row, retry_id=attempt["id"])) == (409, "not_retryable")
    assert one(api, "SELECT state FROM jobs WHERE attempt_id=?", attempt["id"]) == [("canceled",)]


def test_a_run_that_wrote_to_tico_is_not_retryable(api):
    machine = machine_for(api)
    thread = new_thread(api)
    _, attempt = stopped_wake(api, machine, thread["id"])
    with api.app.state.store.transaction() as c:  # never started by its events, but it wrote (hubdb_audit counts it)
        c.execute("UPDATE attempts SET writes=1 WHERE id=?", (attempt["id"],))
    [row] = bot_status(api, thread["id"])
    assert (row["state"], row["retryable"], row["retry_id"]) == ("stopped", False, None)
    assert code_of(retry(api, row, retry_id=attempt["id"])) == (409, "not_retryable")


def test_a_run_that_answered_before_it_stopped_leaves_nothing_to_retry(api):
    machine = machine_for(api)
    thread = new_thread(api)
    asked = say(api, thread["id"], "@ops can you check this?")
    attempt = claim(api, machine)
    run_post(api, attempt, thread["id"], "Checked: all fine.")
    stop(api, attempt)
    assert bot_status(api, thread["id"]) == []
    [(wake_id,)] = one(api, "SELECT id FROM message_deliveries WHERE message_id=? AND recipient='bot:ops'", asked["id"])
    assert code_of(retry(api, {"wake_id": wake_id}, retry_id=attempt["id"])) == (409, "answered")


def test_a_run_its_recovery_review_dismissed_is_not_retryable(api):
    machine = machine_for(api)
    thread = new_thread(api)
    _, attempt = stopped_wake(api, machine, thread["id"])
    with api.app.state.store.transaction() as c:  # as execution_review._decide records a dismissal
        c.execute(
            "INSERT INTO job_recovery SELECT id, attempt_id, 'dismiss', 'Not needed', 'human:ana', ? FROM jobs "
            "WHERE attempt_id=?",
            (H.now(), attempt["id"]),
        )
    [row] = bot_status(api, thread["id"])
    assert (row["state"], row["retryable"], row["retry_id"]) == ("stopped", False, None)
    assert code_of(retry(api, row, retry_id=attempt["id"])) == (409, "dismissed")
    assert one(api, "SELECT state FROM jobs WHERE attempt_id=?", attempt["id"]) == [("canceled",)]


def test_a_reused_key_answers_nothing_once_the_caller_may_no_longer_wake_the_agent(api):
    machine = machine_for(api)
    thread = new_thread(api)
    stopped_wake(api, machine, thread["id"])
    [row] = bot_status(api, thread["id"])
    assert retry(api, row, key="same-click").status_code == 200
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET archived_at=? WHERE id=?", (H.now(), thread["id"]))
    assert retry(api, row, key="same-click").status_code == 403


def test_a_wake_in_an_archived_sub_thread_cannot_be_retried_from_its_open_root(api):
    machine = machine_for(api)
    thread = new_thread(api)
    parent = say(api, thread["id"], "Planning notes")
    side = post(
        api, "threads", {"title": "Side", "audience": "members", "members": [], "parent_message_id": parent["id"]}
    )
    _, attempt = stopped_wake(api, machine, side["id"])
    [row] = bot_status(api, thread["id"])
    assert row["retryable"] is True
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET archived_at=? WHERE id=?", (H.now(), side["id"]))
    assert [r["retryable"] for r in bot_status(api, thread["id"])] in ([], [False])
    assert retry(api, row).status_code in (403, 404)
    assert one(api, "SELECT state FROM jobs WHERE attempt_id=?", attempt["id"]) == [("canceled",)]


def test_a_newer_message_clears_a_stopped_wake_within_its_first_minute(api):
    machine = machine_for(api)
    thread = new_thread(api)
    stopped_wake(api, machine, thread["id"], fresh=True)
    assert [r["state"] for r in bot_status(api, thread["id"])] == ["stopped"]
    newer = say(api, thread["id"], "@ops never mind, check the totals")
    assert [(r["state"], r["message_id"]) for r in bot_status(api, thread["id"])] == [("up_next", newer["id"])]


def test_a_stopped_wake_on_a_task_in_another_chat_clears_live_when_a_turn_completes(api):
    machine = machine_for(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Close the month", "body": "Reconcile May."})
    with api.app.state.store.transaction() as c:
        owner_wake = c.execute("SELECT id FROM jobs WHERE state='queued'").fetchone()[0]
        c.execute("UPDATE jobs SET state='completed' WHERE state='queued'")
    chat = new_thread(api)
    asked, attempt = stopped_wake(api, machine, chat["id"])
    with api.app.state.store.transaction() as c:  # the message is on the task by its refs, and so is its run
        c.execute(
            "UPDATE messages SET refs=json_set(COALESCE(refs,'{}'),'$.task',?) WHERE id=?", (task["id"], asked["id"])
        )
        c.execute("UPDATE attempts SET task_id=? WHERE id=?", (task["id"], attempt["id"]))
    assert [r["state"] for r in bot_status(api, chat["id"])] == ["stopped"]

    def changes():
        return one(api, "SELECT count(*) FROM changes WHERE kind='bot_status' AND subject_id=?", chat["id"])[0][0]

    before = changes()
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='queued' WHERE id=?", (owner_wake,))
    turn = claim(api, machine)
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t-" + turn["id"]}, token=machine["token"])
    post(api, f"attempts/{turn['id']}/complete", {"outcome": "completed", "last_seq": 0}, token=machine["token"])
    assert changes() > before
    assert bot_status(api, chat["id"]) == []


def test_a_stopped_wake_already_cleared_writes_no_status_change_on_later_turns_or_the_tasks_end(api):
    """Only a wake that stood until the event says so: a task whose stopped run an earlier turn superseded writes no
    `bot_status` change on each later turn, and its end writes none for chats with no stopped wake standing."""
    machine = machine_for(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Close the month", "body": "Reconcile May."})
    with api.app.state.store.transaction() as c:
        owner_wake = c.execute("SELECT id FROM jobs WHERE state='queued'").fetchone()[0]
        c.execute("UPDATE jobs SET state='completed' WHERE state='queued'")
    chat = new_thread(api)
    asked, attempt = stopped_wake(api, machine, chat["id"])
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE messages SET refs=json_set(COALESCE(refs,'{}'),'$.task',?) WHERE id=?", (task["id"], asked["id"])
        )
        c.execute("UPDATE attempts SET task_id=? WHERE id=?", (task["id"], attempt["id"]))

    def changes(root):
        return one(api, "SELECT count(*) FROM changes WHERE kind='bot_status' AND subject_id=?", root)[0][0]

    def turn():
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE jobs SET state='queued' WHERE id=?", (owner_wake,))
        run = claim(api, machine)
        post(api, f"attempts/{run['id']}/started", {"thread_id": "t-" + run["id"]}, token=machine["token"])
        post(api, f"attempts/{run['id']}/complete", {"outcome": "completed", "last_seq": 0}, token=machine["token"])
        return run

    before = changes(chat["id"])
    turn()
    assert changes(chat["id"]) == before + 1  # the turn that superseded it
    later = turn()
    assert changes(chat["id"]) == before + 1, "a later turn clears nothing"
    with api.app.state.store.transaction() as c:  # nor reads the superseded run's chat again
        ran = []
        c.set_trace_callback(ran.append)
        assert thread_bot_status.send_for_task(c, task["id"], "ops", later["id"]) == 0
        c.set_trace_callback(None)
        assert len(ran) == 1, ran
    room = changes(task["conversation_id"])
    post(api, f"tasks/{task['id']}/done", {"version": get(api, f"tasks/{task['id']}")["task"]["version"]})
    assert (changes(chat["id"]), changes(task["conversation_id"])) == (before + 1, room)


def test_one_tasks_end_does_not_clear_a_wake_another_tasks_end_cleared(api):
    """A chat's newest stopped wake is on task B, which ended; an older stopped run there is on task A. A's end changes
    nothing that chat shows, so it writes no `bot_status` change for it."""
    machine = machine_for(api)
    a = post(api, "tasks", {"owner": "ops", "title": "Close the month", "body": "Reconcile May."})
    b = post(api, "tasks", {"owner": "ops", "title": "Pay the vendors", "body": "June run."})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='completed' WHERE state='queued'")
    chat = new_thread(api)
    for task, text in ((a, "@ops can you check May?"), (b, "@ops and the vendors?")):
        asked, attempt = stopped_wake(api, machine, chat["id"], text)
        with api.app.state.store.transaction() as c:
            c.execute(
                "UPDATE messages SET refs=json_set(COALESCE(refs,'{}'),'$.task',?) WHERE id=?",
                (task["id"], asked["id"]),
            )
            c.execute("UPDATE attempts SET task_id=? WHERE id=?", (task["id"], attempt["id"]))

    def changes():
        return one(api, "SELECT count(*) FROM changes WHERE kind='bot_status' AND subject_id=?", chat["id"])[0][0]

    assert [r["state"] for r in bot_status(api, chat["id"])] == ["stopped"]
    before = changes()
    post(api, f"tasks/{b['id']}/done", {"version": b["version"]})
    assert changes() == before + 1 and bot_status(api, chat["id"]) == []
    post(api, f"tasks/{a['id']}/done", {"version": a["version"]})
    assert changes() == before + 1


def test_a_newer_wake_dropped_as_moot_does_not_supersede(api):
    machine = machine_for(api)
    thread = new_thread(api)
    _, attempt = stopped_wake(api, machine, thread["id"])
    newer = say(api, thread["id"], "@ops and this?")
    with api.app.state.store.transaction() as c:  # it never reached the bot (thread_record: no carrier)
        c.execute("UPDATE message_deliveries SET state='moot' WHERE message_id=?", (newer["id"],))
        c.execute(
            "UPDATE jobs SET state='canceled' WHERE message_id IN (SELECT carrier_id FROM message_deliveries "
            "WHERE message_id=?) OR message_id=?",
            (newer["id"], newer["id"]),
        )
    [row] = bot_status(api, thread["id"])
    assert (row["state"], row["retry_id"], row["retryable"]) == ("stopped", attempt["id"], True)
    assert retry(api, row).json()["state"] == "queued"


def test_a_long_chat_after_a_stopped_wake_is_not_read_for_its_reply(api):
    machine = machine_for(api)
    thread = new_thread(api)
    stopped_wake(api, machine, thread["id"])
    # the bot's later posts name another run, not the one in question
    said = bot_post(api, "bot:ops", thread["id"], "A later note.", refs={"turn_id": "elsewhere-run"})
    store = api.app.state.store
    with store.read() as c:
        ana = threads.viewer(None, api.app.state.auth.identity_for_actor(c, "human:ana"))

    def steps():
        n = [0]
        with store.read() as c:
            c.set_progress_handler(lambda: n.__setitem__(0, n[0] + 1), 100)
            try:
                [row] = thread_bot_status.status(c, ana, thread["id"])
            finally:
                c.set_progress_handler(None, 0)
        assert row["state"] == "stopped"
        return n[0]

    before = steps()
    with store.transaction() as c:  # three hundred more of the bot's posts in the chat since the wake
        cols = [r[1] for r in c.execute("PRAGMA table_info(messages)") if r[1] != "id"]
        for n in range(300):
            c.execute(
                f"INSERT INTO messages(id,{','.join(cols)}) SELECT ?,{','.join(cols)} FROM messages WHERE id=?",
                (f"{said['id']}-{n}", said["id"]),
            )
    assert steps() - before <= 5, before  # each step is 100 SQLite instructions


def test_the_retry_route_says_it_answers_404(api):
    spec = api.get("/api/v2/openapi.json", headers=headers()).json()
    assert "404" in spec["paths"]["/api/v2/wakes/{wake_id}/retry"]["post"]["responses"]
