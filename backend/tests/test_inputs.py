import json

import pytest

from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner, setup_attempt, expire
from backend.tests.helpers.member_bots import agent_ops, turn, finish
from backend.tests.helpers.task_lanes import RUNNER_CAPABILITIES
from backend import bot_settings as BS


def test_interrupted_steered_question_is_not_silently_completed(api):
    r, _, a = setup_attempt(api)
    post(api, f"attempts/{a['id']}/started", {"thread_id": "thread"}, r["token"])
    # A second bot asks while COO is active.
    assign(api, r, "finance")
    ready(api, r, ["ops", "finance"], capabilities=RUNNER_CAPABILITIES)
    post(api, "chat/finance", {"text": "Ask COO"})
    finance = claim(api, r)
    q = post(
        api,
        "messages",
        {"to": "ops", "kind": "say", "needs_action": True, "text": "Any update?", "wait_s": 60},
        finance["token"],
    )
    post(api, f"attempts/{a['id']}/inputs", {}, r["token"])
    expire(api, a["id"])
    with api.app.state.store.transaction() as c:
        api.app.state.execution.expire(c)
        state = c.execute("SELECT state FROM jobs WHERE message_id=?", (q["id"],)).fetchone()[0]
    assert state == "uncertain"


def test_plain_message_from_another_conversation_does_not_interrupt_running_turn(api):
    r, _, active = setup_attempt(api)
    post(api, f"attempts/{active['id']}/started", {"thread_id": "thread"}, r["token"])
    assign(api, r, "finance")
    ready(api, r, ["ops", "finance"], capabilities=RUNNER_CAPABILITIES)
    post(api, "chat/finance", {"text": "Send COO a separate update"})
    finance = claim(api, r)
    update = post(
        api, "messages", {"to": "ops", "kind": "say", "text": "Separate FYI", "needs_action": True}, finance["token"]
    )

    assert post(api, f"attempts/{active['id']}/inputs", {}, r["token"])["messages"] == []
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE message_id=?", (update["id"],)).fetchone()[0] == "queued"


def test_agent_ops_continuation_keeps_the_requester_and_quiet_progress_stays_on_the_task(api, agent_ops):
    from backend.tests.helpers.agent_ops_parity import act

    active = turn(api, agent_ops, person="ana-test", text="Review ops and keep working until done")
    with api.app.state.store.read() as c:
        origin = c.execute(
            "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (active["id"],)
        ).fetchone()[0]
    task = post(
        api,
        "tasks",
        {"owner": "botops", "title": "Review ops", "body": "Finish the requested review", "request_id": origin},
        active["token"],
    )
    assert task["requester_id"] == "human:ana" and task["request_id"] == origin
    post(
        api,
        "tasks/" + task["id"],
        {"version": task["version"], "note": "QA detailed progress"},
        active["token"],
    )
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM messages WHERE body='QA detailed progress'").fetchone()
        assert c.execute("SELECT note FROM tasks WHERE id=?", (task["id"],)).fetchone()[0] == "QA detailed progress"
    finish(api, agent_ops, active)
    continuation = claim(api, agent_ops, "botops")
    changed = act(api, continuation, "GET", "bots/ops/access")
    assert changed.status_code == 200, changed.text


def test_acknowledged_input_requeued_by_a_finished_run_is_delivered_once_to_the_next_run(api):
    # TIDY v0.3.21: a folded, acknowledged input whose job went back to the queue made every later
    # inputs poll fail with UNIQUE constraint failed: attempt_inputs.message_id (a 500 each retry).
    r, origin, first = setup_attempt(api)
    post(api, f"attempts/{first['id']}/started", {"thread_id": "thread"}, r["token"])
    follow = post(api, "chat/ops", {"text": "Also include the weekly numbers"})
    assert [m["id"] for m in post(api, f"attempts/{first['id']}/inputs", {}, r["token"])["messages"]] == [follow["id"]]
    post(api, f"attempts/{first['id']}/inputs/{follow['id']}/ack", {}, r["token"])
    assert post(api, f"attempts/{first['id']}/inputs", {}, r["token"])["messages"] == []
    # The runtime could not renew its sign-in: nothing ran, so the turn and its input are requeued.
    post(
        api,
        f"attempts/{first['id']}/complete",
        {"outcome": "failed", "text": "sign-in lapsed", "last_seq": 0, "retryable": True},
        r["token"],
    )
    with api.app.state.store.read() as c:
        assert {
            s for (s,) in c.execute("SELECT state FROM jobs WHERE message_id IN (?,?)", (origin["id"], follow["id"]))
        } == {"queued"}
    assert claim(api, r) is None  # a run that failed at once makes the bot pause (backend/run_failures.py)
    post(api, "bots/ops/release", {})
    second = claim(api, r)
    post(api, f"attempts/{second['id']}/started", {"thread_id": "thread-2"}, r["token"])
    with api.app.state.store.read() as c:
        started_for = c.execute("SELECT message_id FROM jobs WHERE id=?", (second["job_id"],)).fetchone()[0]
    other = follow["id"] if started_for == origin["id"] else origin["id"]
    # The requeued message reaches the new run once, and acknowledging it there ends delivery.
    assert [m["id"] for m in post(api, f"attempts/{second['id']}/inputs", {}, r["token"])["messages"]] == [other]
    assert [m["id"] for m in post(api, f"attempts/{second['id']}/inputs", {}, r["token"])["messages"]] == [other]
    post(api, f"attempts/{second['id']}/inputs/{other}/ack", {}, r["token"])
    assert post(api, f"attempts/{second['id']}/inputs", {}, r["token"])["messages"] == []
    with api.app.state.store.read() as c:
        assert c.execute(
            "SELECT attempt_id,acked_at IS NOT NULL FROM attempt_inputs WHERE message_id=?", (other,)
        ).fetchone()[:] == (second["id"], 1)
        assert c.execute("SELECT state,attempt_id FROM jobs WHERE message_id=?", (other,)).fetchone()[:] == (
            "input",
            second["id"],
        )


def two_bots(api):
    r = runner(api)
    for bot in ("ops", "finance"):
        assign(api, r, bot)
    ready(api, r, ["ops", "finance"], capabilities=RUNNER_CAPABILITIES)
    return r


def ask_ops(api, r, task_id, text):
    post(api, "chat/finance", {"text": "Ask ops about the packet"})
    finance = claim(api, r, "finance")
    return post(
        api,
        "messages",
        {"to": "ops", "kind": "say", "needs_action": True, "text": text, "wait_s": 60, "refs": {"task": task_id}},
        finance["token"],
    )


def test_deferred_input_moves_to_the_next_run_and_the_first_run_keeps_its_task(api):
    from backend import task_privacy
    from backend.store import H
    from backend.tests.helpers.task_privacy_reads import sql

    r = two_bots(api)
    from backend.tests.helpers.api import unrelated_task_managers

    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
    with api.app.state.store.transaction() as c:
        packet = H.task_create(c, "bot:finance", "Packet", "Figures.", "bot:ops", private=False, lint=False)
        c.execute("UPDATE jobs SET state='canceled' WHERE state='queued'")
    # About the packet: the run is in the packet's lane, the only lane its question is delivered in.
    post(
        api,
        "messages",
        {"to": "ops", "kind": "say", "text": "Check the public numbers", "refs": {"task": packet["id"]}},
    )
    first = claim(api, r, "ops")
    post(api, f"attempts/{first['id']}/started", {"thread_id": "thread"}, r["token"])
    ask = ask_ops(api, r, packet["id"], "Are the packet figures final?")
    assert [m["id"] for m in post(api, f"attempts/{first['id']}/inputs", {}, r["token"])["messages"]] == [ask["id"]]
    post(api, f"attempts/{first['id']}/inputs/{ask['id']}/ack", {}, r["token"])
    # The run ends without answering or touching the packet task, so its question waits for a later run.
    post(
        api,
        f"attempts/{first['id']}/complete",
        {"outcome": "failed", "text": "", "last_seq": 0, "retryable": True},
        r["token"],
    )
    with api.app.state.store.read() as c:
        # Queued again, still on the first run's row until a later run in the packet's lane takes it.
        assert c.execute("SELECT state,attempt_id FROM jobs WHERE message_id=?", (ask["id"],)).fetchone()[:] == (
            "queued",
            first["id"],
        )
    # About the packet: its run is in the packet's lane, the lane the question waits in, so the question folds into it.
    post(api, "messages", {"to": "ops", "kind": "say", "text": "One more check", "refs": {"task": packet["id"]}})
    second = claim(api, r, "ops")
    post(api, f"attempts/{second['id']}/started", {"thread_id": "thread-2"}, r["token"])
    taken = [m["id"] for m in post(api, f"attempts/{second['id']}/inputs", {}, r["token"])["messages"]]
    assert ask["id"] in taken
    for message_id in taken:
        post(api, f"attempts/{second['id']}/inputs/{message_id}/ack", {}, r["token"])
    assert post(api, f"attempts/{second['id']}/inputs", {}, r["token"])["messages"] == []
    get(api, f"turns/{first['id']}/steps")
    # The first run read the packet question. If the packet later turns private, that run must
    # close to people outside it even though the input row now belongs to the second run.
    with api.app.state.store.transaction() as c:
        assert (
            c.execute("SELECT attempt_id FROM attempt_inputs WHERE message_id=?", (ask["id"],)).fetchone()[0]
            == second["id"]
        )
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (packet["id"],))
    get(api, f"turns/{first['id']}/steps", expected=404)
    assert not sql(api, f"SELECT id FROM attempts WHERE id='{first['id']}'")
    with api.app.state.store.read() as c:
        assert packet["id"] in task_privacy.attempt_tasks(c, first["id"])
        assert task_privacy.attempt_readable(c, "bot:ops", first["id"])
        assert c.execute(
            "SELECT 1 FROM events WHERE action='attempt.input.moved' AND target=?", (first["id"],)
        ).fetchone()
    assert not sql(api, f"SELECT id FROM events WHERE action='attempt.input.moved' AND target='{first['id']}'")


def test_a_deferred_input_moves_to_the_next_run_after_the_history_sweep_indexed_the_first(api):
    """The move's event and the input's own row both mark what read the first run as changed, in one write; once the
    sweep has indexed that run, the second run must still get the input instead of an error."""
    from backend import read_deps
    from backend.store import H
    from backend.tests.helpers.api import unrelated_task_managers

    r = two_bots(api)
    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
    with api.app.state.store.transaction() as c:
        packet = H.task_create(c, "bot:finance", "Packet", "Figures.", "bot:ops", private=False, lint=False)
        c.execute("UPDATE jobs SET state='canceled' WHERE state='queued'")
    # About the packet: the run is in the packet's lane, the only lane its question is delivered in.
    post(
        api,
        "messages",
        {"to": "ops", "kind": "say", "text": "Check the public numbers", "refs": {"task": packet["id"]}},
    )
    first = claim(api, r, "ops")
    post(api, f"attempts/{first['id']}/started", {"thread_id": "thread"}, r["token"])
    ask = ask_ops(api, r, packet["id"], "Are the packet figures final?")
    assert [m["id"] for m in post(api, f"attempts/{first['id']}/inputs", {}, r["token"])["messages"]] == [ask["id"]]
    post(api, f"attempts/{first['id']}/inputs/{ask['id']}/ack", {}, r["token"])
    post(
        api,
        f"attempts/{first['id']}/complete",
        {"outcome": "failed", "text": "", "last_seq": 0, "retryable": True},
        r["token"],
    )
    with api.app.state.store.read() as conn:
        read_deps.sweep(conn)
    # About the packet: its run is in the packet's lane, the lane the question waits in, so the question folds into it.
    post(api, "messages", {"to": "ops", "kind": "say", "text": "One more check", "refs": {"task": packet["id"]}})
    second = claim(api, r, "ops")
    post(api, f"attempts/{second['id']}/started", {"thread_id": "thread-2"}, r["token"])
    assert ask["id"] in [m["id"] for m in post(api, f"attempts/{second['id']}/inputs", {}, r["token"])["messages"]]


def test_private_task_input_is_not_folded_into_another_tasks_run_and_runs_on_its_own(api):
    from backend.store import H

    r = two_bots(api)
    with api.app.state.store.transaction() as c:
        private = H.task_create(
            c, "bot:finance", "Private packet", "Confidential figures.", "bot:ops", private=True, lint=False
        )
        public = H.task_create(
            c, "human:ana", "Public review", "Review the public numbers.", "bot:ops", private=False, lint=False
        )
        c.execute(
            "UPDATE jobs SET state='canceled' WHERE state='queued' AND message_id NOT IN "
            "(SELECT m.id FROM messages m JOIN conversations cv ON cv.id=m.conversation_id WHERE cv.task_id=?)",
            (public["id"],),
        )
    first = claim(api, r, "ops")
    post(api, f"attempts/{first['id']}/started", {"thread_id": "thread"}, r["token"])
    with api.app.state.store.read() as c:
        origin = H.message(c, c.execute("SELECT message_id FROM jobs WHERE id=?", (first["job_id"],)).fetchone()[0])
        assert H.message_task_id(origin, H.conversation(c, origin["conversation_id"])) == public["id"]
    ask = ask_ops(api, r, private["id"], "Are the private figures final?")
    assert post(api, f"attempts/{first['id']}/inputs", {}, r["token"])["messages"] == []
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE message_id=?", (ask["id"],)).fetchone()[0] == "queued"
        assert not c.execute("SELECT 1 FROM attempt_inputs WHERE message_id=?", (ask["id"],)).fetchone()
    post(
        api, f"attempts/{first['id']}/complete", {"outcome": "completed", "text": "Reviewed", "last_seq": 0}, r["token"]
    )
    get(api, f"turns/{first['id']}/steps")  # the person who started the public run keeps it
    second = claim(api, r, "ops")
    with api.app.state.store.read() as c:
        assert c.execute("SELECT message_id FROM jobs WHERE id=?", (second["job_id"],)).fetchone()[0] == ask["id"]


@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_an_input_the_runtime_never_got_goes_back_to_the_queue_whatever_the_outcome(api, outcome):
    # The runner polled it, but the turn ended before the steer (then a goal control settled the run
    # "completed", or the turn failed): settled with the run it would read as answered, or uncertain.
    r, _, first = setup_attempt(api)
    post(api, f"attempts/{first['id']}/started", {"thread_id": "thread"}, r["token"])
    lost = post(api, "chat/ops", {"text": "Also include the weekly numbers"})
    applied = post(api, "chat/ops", {"text": "And the monthly ones"})
    assert {m["id"] for m in post(api, f"attempts/{first['id']}/inputs", {}, r["token"])["messages"]} == {
        lost["id"],
        applied["id"],
    }
    post(api, f"attempts/{first['id']}/inputs/{applied['id']}/ack", {}, r["token"])
    # The bot spoke, so a failure is a person's review ("uncertain"), not a turn that never ran.
    post(
        api,
        f"attempts/{first['id']}/events",
        {"events": [{"seq": 1, "kind": "message", "payload": {"text": "Working on it"}}]},
        r["token"],
    )
    # Only this run's own unacknowledged inputs come back: the acknowledged one reached the runtime.
    post(
        api,
        f"attempts/{first['id']}/complete",
        {
            "outcome": outcome,
            "text": "Here is the summary.",
            "last_seq": 1,
            "undelivered": [lost["id"], applied["id"], "msg-of-someone-else"],
        },
        r["token"],
    )
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state,attempt_id FROM jobs WHERE message_id=?", (lost["id"],)).fetchone()[:] == (
            "queued",
            None,
        )
        # The acknowledged one is settled with the run as before and stays this run's input.
        assert c.execute("SELECT state FROM jobs WHERE message_id=?", (applied["id"],)).fetchone()[0] == (
            "completed" if outcome == "completed" else "uncertain"
        )
        assert (
            c.execute("SELECT attempt_id FROM attempt_inputs WHERE message_id=?", (applied["id"],)).fetchone()[0]
            == first["id"]
        )
        assert not c.execute("SELECT 1 FROM attempt_inputs WHERE message_id=?", (lost["id"],)).fetchone()
        if outcome == "completed":
            answers = c.execute(
                "SELECT json_extract(refs,'$.answers') FROM messages WHERE sender_id='bot:ops' "
                "AND body='Here is the summary.'"
            ).fetchone()[0]
            assert lost["id"] not in answers and applied["id"] in answers
    if outcome == "completed":
        second = claim(api, r)
        with api.app.state.store.read() as c:
            assert c.execute("SELECT message_id FROM jobs WHERE id=?", (second["job_id"],)).fetchone()[0] == lost["id"]


def test_a_comment_in_the_room_a_task_moved_to_steers_the_turn_still_running_from_the_old_chat(api):
    from backend.store import H

    r = runner(api)
    assign(api, r, "ops")
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "test", "capabilities": ["task_lanes_v2"], "readiness": {"ops": True}},
        token=r["token"],
    )
    room = post(api, "chat/ops", {"text": "Hello"})["conversation_id"]
    with api.app.state.store.transaction() as c:  # filed into the chat before task rooms
        c.execute("UPDATE jobs SET state='completed' WHERE bot_id='ops'")
        task = H.task_create(
            c, "human:ana", "Recheck the cash warning", "Today.", "bot:ops", conversation_id=room, own_room=False
        )
    active = claim(api, r)
    post(api, f"attempts/{active['id']}/started", {"thread_id": "thread"}, r["token"])
    with api.app.state.store.transaction() as c:
        moved = H.task(c, task["id"])
        assert moved["conversation_id"] != room
        comment = H.task_comment(c, "human:ana", task["id"], "Use the new numbers.", session="bot:ops")
    assert [m["id"] for m in post(api, f"attempts/{active['id']}/inputs", {}, r["token"])["messages"]] == [
        comment["id"]
    ]


def test_a_task_agent_ops_files_from_a_persons_chat_lends_their_rights_to_its_own_run(api, agent_ops):
    """A customer, Oct 15: Agent Ops filed "Build a bot" citing `turn`; the task stored the literal and its own run, which starts
    from the task notice, was refused bot registration."""
    from backend.tests.helpers.member_bots import register

    active = turn(api, agent_ops, person="ana-test", text="Add a Software Engineer bot in engineering")
    task = post(
        api,
        "tasks",
        {"owner": "botops", "title": "Build a bot: Software Engineer", "body": "Build it.", "request_id": "turn"},
        active["token"],
    )
    with api.app.state.store.read() as c:
        origin = c.execute(
            "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (active["id"],)
        ).fetchone()[0]
        assert c.execute("SELECT request_id FROM tasks WHERE id=?", (task["id"],)).fetchone()[0] == origin
    finish(api, agent_ops, active)
    made = register(api, claim(api, agent_ops, "botops"), "software-engineer")
    assert made.status_code == 200, made.text


def test_a_persons_follow_up_in_their_agent_ops_chat_joins_the_running_reply(api, agent_ops):
    active = turn(api, agent_ops, person="ana-test", text="Add a Software Engineer bot")
    post(api, f"attempts/{active['id']}/started", {"thread_id": "thread"}, agent_ops["token"])
    with api.app.state.store.transaction() as c:
        BS.update(c, 'botops', {'harness': 'claude'})
    follow = post(api, "chat/botops", {"text": "Use Claude Opus 5.5, medium effort"}, token="ana-test")
    snapshot = get(api, f"conversations/{follow['conversation_id']}/snapshot", "ana-test")
    assert [m["id"] for m in post(api, f"attempts/{active['id']}/inputs", {}, agent_ops["token"])["messages"]] == [
        follow["id"]
    ]
    # Until the run takes it, it says so, never "waiting for a free turn" on a computer with turns free.
    assert snapshot["execution"]["label"] == "Saved — steering this turn"


def test_a_message_says_whether_it_steers_the_running_turn_and_stop_and_redirect_starts_the_next_with_it(api):
    from backend.store import H

    r, origin, active = setup_attempt(api)
    post(api, f"attempts/{active['id']}/started", {"thread_id": "thread"}, r["token"])
    with api.app.state.store.transaction() as c:
        BS.update(c, 'ops', {'harness': 'gemini', 'runtime': 'gemini'})
    earlier = post(api, "chat/ops", {"text": "And the March numbers"})
    redirect = post(api, "chat/ops", {"text": "Stop that; do the April numbers instead"})
    page = get(api, f"conversations/{origin['conversation_id']}/snapshot")
    delivery = {m["id"]: m.get("delivery") for m in page["messages"]}
    assert delivery[redirect["id"]] == {"run_id": active["id"], "mode": "next_turn"}
    assert page["execution"]["label"] == "Saved — queued for the next turn"
    # Only the sender's own queued message redirects.
    post(api, "bots/ops/stop", {"run_id": active["id"], "redirect": redirect["id"]}, token="ben-test", expected=404)
    stopped = post(api, "bots/ops/stop", {"run_id": active["id"], "redirect": redirect["id"]})
    assert stopped == {"run_id": active["id"], "stopping": True, "redirect": redirect["id"]}
    page = get(api, f"conversations/{origin['conversation_id']}/snapshot")
    assert {m["id"]: m.get("delivery") for m in page["messages"]}[redirect["id"]]["mode"] == "redirect"
    # A steering host never folds the redirect into the turn it replaces.
    with api.app.state.store.transaction() as c:
        BS.update(c, 'ops', {'harness': 'claude', 'runtime': 'claude'})
    assert [m["id"] for m in post(api, f"attempts/{active['id']}/inputs", {}, r["token"])["messages"]] == [
        earlier["id"]
    ]
    post(api, f"attempts/{active['id']}/complete", {"outcome": "interrupted", "text": "", "last_seq": 0}, r["token"])
    nxt = claim(api, r)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT message_id FROM jobs WHERE id=?", (nxt["job_id"],)).fetchone()[0] == redirect["id"]
        assert H.message(c, redirect["id"])["conversation_id"] == origin["conversation_id"]


def test_a_persons_home_message_carried_by_its_notice_is_redirected_by_that_person_only(api):
    from backend import threads

    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"], capabilities=RUNNER_CAPABILITIES)
    with api.app.state.store.transaction() as c:
        home = threads.home(c, "bot:ops", create=True)["id"]
    # The turn runs in Home, so its first message is a carrier too and the redirect shares its conversation.
    first = api.post(
        f"/api/v2/threads/{home}/messages", json={"text": "Count the April numbers"}, headers=headers("ana-test")
    )
    assert first.status_code == 200, first.text
    active = claim(api, r)
    post(api, f"attempts/{active['id']}/started", {"thread_id": "thread"}, r["token"])
    response = api.post(
        f"/api/v2/threads/{home}/messages",
        json={"text": "Stop that; do the April numbers instead"},
        headers=headers("ana-test"),
    )
    assert response.status_code == 200, response.text
    sent = response.json()
    # The bot hears the Home message through its Tico carrier: the queued job is the carrier, not the person's message.
    with api.app.state.store.read() as c:
        carrier = c.execute(
            "SELECT j.id,j.state FROM jobs j JOIN messages m ON m.id=j.message_id WHERE m.sender_id='keeper' "
            "AND json_extract(m.refs,'$.carries')=?",
            (sent["id"],),
        ).fetchone()
    assert carrier["state"] == "queued"
    post(api, "bots/ops/stop", {"run_id": active["id"], "redirect": sent["id"]}, token="ben-test", expected=404)
    stopped = post(api, "bots/ops/stop", {"run_id": active["id"], "redirect": sent["id"]})
    assert stopped == {"run_id": active["id"], "stopping": True, "redirect": sent["id"]}
    with api.app.state.store.read() as c:
        assert c.execute("SELECT redirect FROM jobs WHERE id=?", (carrier["id"],)).fetchone()[0] == 1


def test_stop_and_redirect_reads_its_job_by_the_unique_message_id_and_scans_no_jobs(api):
    from backend.execution import REDIRECT_CARRIER_JOB, REDIRECT_CARRIERS, REDIRECT_OWN_JOB

    # Each lookup runs with its placeholders bound: the caller's own job, the carrier's job, and the carrier's delivery.
    queries = {
        REDIRECT_OWN_JOB: ("m1", "ops", "human:ana", "a1", "a1"),
        REDIRECT_CARRIER_JOB: ("c1", "ops", "m1", "human:ana", "a1", "a1"),
        REDIRECT_CARRIERS: ("m1", "bot:ops"),
    }
    with api.app.state.store.read() as c:
        for sql, params in queries.items():
            plan = [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + sql, params)]
            assert not [d for d in plan if d.startswith(("SCAN j", "SCAN m"))], plan
            assert any("INDEX" in d for d in plan), plan


def test_a_requester_bot_steers_its_delegated_tasks_running_turn(api):
    from backend.store import H

    r = two_bots(api)
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "bot:finance", "Close the books", "March.", "bot:ops", private=False, lint=False)
        c.execute("UPDATE jobs SET state='canceled' WHERE state='queued' AND bot_id<>'ops'")
    active = claim(api, r, "ops")
    post(api, f"attempts/{active['id']}/started", {"thread_id": "thread"}, r["token"])
    post(api, "chat/finance", {"text": "Tell ops to use the new ledger"})
    finance = claim(api, r, "finance")
    steer = post(
        api,
        "messages",
        {"to": "ops", "kind": "steer", "text": "Use the new ledger", "refs": {"task": task["id"]}},
        finance["token"],
    )
    assert [m["id"] for m in post(api, f"attempts/{active['id']}/inputs", {}, r["token"])["messages"]] == [steer["id"]]
    # Only the task's requester steers it this way.
    with api.app.state.store.transaction() as c:
        other = H.task_create(c, "human:ana", "Pay the rent", "April.", "bot:ops", private=False, lint=False)
    post(
        api,
        "messages",
        {"to": "ops", "kind": "steer", "text": "Skip it", "refs": {"task": other["id"]}},
        finance["token"],
        expected=422,
    )


@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_a_comment_taken_back_while_the_turn_read_it_does_not_break_the_turns_finish(api, outcome):
    # Dev 194: a comment the run had taken in was deleted before it finished. The input loop read it through
    # H.message, which leaves deleted rows out, so every retry of the finish raised a TypeError (a 500 each).
    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"], capabilities=RUNNER_CAPABILITIES)
    task = post(api, "tasks", {"owner": "ops", "title": "Review the report", "body": "Please review."})
    first = claim(api, r, "ops")
    post(api, f"attempts/{first['id']}/started", {"thread_id": "thread"}, r["token"])
    path = f"tasks/{task['id']}/comments"
    kept = post(api, path, {"text": "Also check the totals", "to": "bot:ops"})["comment"]
    gone = post(api, path, {"text": "And the appendix", "to": "bot:ops"})["comment"]
    assert {m["id"] for m in post(api, f"attempts/{first['id']}/inputs", {}, r["token"])["messages"]} == {
        kept["id"],
        gone["id"],
    }
    for m in (kept, gone):
        post(api, f"attempts/{first['id']}/inputs/{m['id']}/ack", {}, r["token"])
    post(
        api,
        f"attempts/{first['id']}/events",
        {"events": [{"seq": 1, "kind": "message", "payload": {"text": "Working on it"}}]},
        r["token"],
    )
    post(api, f"{path}/{gone['id']}/delete", {})
    finished = post(
        api, f"attempts/{first['id']}/complete", {"outcome": outcome, "text": "Reviewed.", "last_seq": 1}, r["token"]
    )
    assert finished["outcome"] == outcome
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM attempts WHERE id=?", (first["id"],)).fetchone()[0] == outcome
        assert c.execute("SELECT exit FROM attempts WHERE id=?", (first["id"],)).fetchone()[0] == outcome
        # The comment still there settles with the run as before; the one taken back is never held or retried.
        assert c.execute("SELECT state FROM jobs WHERE message_id=?", (kept["id"],)).fetchone()[0] == (
            "completed" if outcome == "completed" else "uncertain"
        )
        assert c.execute("SELECT state FROM jobs WHERE message_id=?", (gone["id"],)).fetchone()[0] == (
            "completed" if outcome == "completed" else "canceled"
        )


@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_a_comment_taken_back_before_the_runtime_got_it_is_canceled_not_requeued(api, outcome):
    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"], capabilities=RUNNER_CAPABILITIES)
    task = post(api, "tasks", {"owner": "ops", "title": "Review the report", "body": "Please review."})
    first = claim(api, r, "ops")
    post(api, f"attempts/{first['id']}/started", {"thread_id": "thread"}, r["token"])
    path = f"tasks/{task['id']}/comments"
    kept = post(api, path, {"text": "Also check the totals", "to": "bot:ops"})["comment"]
    gone = post(api, path, {"text": "And the appendix", "to": "bot:ops"})["comment"]
    assert {m["id"] for m in post(api, f"attempts/{first['id']}/inputs", {}, r["token"])["messages"]} == {
        kept["id"],
        gone["id"],
    }
    post(api, f"{path}/{gone['id']}/delete", {})
    post(
        api,
        f"attempts/{first['id']}/complete",
        {"outcome": outcome, "text": "Reviewed.", "last_seq": 0, "undelivered": [kept["id"], gone["id"]]},
        r["token"],
    )
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state,attempt_id FROM jobs WHERE message_id=?", (kept["id"],)).fetchone()[:] == (
            "queued",
            None,
        )
        assert c.execute("SELECT state FROM jobs WHERE message_id=?", (gone["id"],)).fetchone()[0] == "canceled"
        assert not c.execute(
            "SELECT 1 FROM attempt_inputs WHERE message_id IN (?,?)", (kept["id"], gone["id"])
        ).fetchone()


def _a_turn_started_by_a_comment(api, bot="ops", r=None):
    if r is None:
        r = runner(api)
        assign(api, r, bot)
        ready(api, r, [bot], capabilities=RUNNER_CAPABILITIES)
    task = post(api, "tasks", {"owner": bot, "title": "Review the report", "body": "Please review."})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE state='queued'")
    path = f"tasks/{task['id']}/comments"
    said = post(api, path, {"text": "Please look at the totals", "to": "bot:" + bot})["comment"]
    attempt = claim(api, r, bot)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT message_id FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()[0] == said["id"]
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "thread"}, r["token"])
    return r, path, said, attempt


@pytest.mark.parametrize("bot", ["ops", "botops"])
def test_a_turn_whose_own_comment_was_taken_back_keeps_polling_and_posts_no_reply_under_it(api, request, bot):
    # #879/#880: the steering poll read the turn's own comment the way a room does, which leaves a deleted one
    # out, so every poll after the author took it back raised a TypeError (a 500) until the turn ended.
    # Agent Ops reads it a second time for each follow-up it weighs.
    machine = request.getfixturevalue("agent_ops") if bot == "botops" else None
    r, path, said, attempt = _a_turn_started_by_a_comment(api, bot, machine)
    post(api, f"{path}/{said['id']}/delete", {})
    later = post(api, path, {"text": "Also the appendix", "to": "bot:" + bot})["comment"]
    polled = post(api, f"attempts/{attempt['id']}/inputs", {}, r["token"])["messages"]
    assert said["id"] not in [m["id"] for m in polled]
    for m in polled:
        post(api, f"attempts/{attempt['id']}/inputs/{m['id']}/ack", {}, r["token"])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "text": "Totals checked.", "last_seq": 0},
        r["token"],
    )
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0] == "completed"
        # #885's shipped settlement for the turn's own job stays as it is.
        assert c.execute("SELECT state FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()[0] == "completed"
        # Nothing stands under the comment that was taken back, and its words are not kept on it.
        assert not c.execute("SELECT 1 FROM messages WHERE in_reply_to=?", (said["id"],)).fetchone()
        assert c.execute("SELECT body FROM messages WHERE id=?", (said["id"],)).fetchone()[0] == ""
        if bot == "ops":
            assert [m["id"] for m in polled] == [later["id"]]


def test_a_reply_does_not_list_a_comment_taken_back_mid_turn_among_those_it_answered(api):
    r, path, said, attempt = _a_turn_started_by_a_comment(api)
    kept = post(api, path, {"text": "Also check the totals", "to": "bot:ops"})["comment"]
    gone = post(api, path, {"text": "And the appendix", "to": "bot:ops"})["comment"]
    assert {m["id"] for m in post(api, f"attempts/{attempt['id']}/inputs", {}, r["token"])["messages"]} == {
        kept["id"],
        gone["id"],
    }
    for m in (kept, gone):
        post(api, f"attempts/{attempt['id']}/inputs/{m['id']}/ack", {}, r["token"])
    post(api, f"{path}/{gone['id']}/delete", {})
    done = post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "text": "Reviewed.", "last_seq": 0},
        r["token"],
    )
    with api.app.state.store.read() as c:
        reply = c.execute(
            "SELECT refs FROM messages WHERE in_reply_to=? AND sender_id='bot:ops'", (said["id"],)
        ).fetchone()
        assert reply, done
        assert json.loads(reply[0])["answers"] == [said["id"], kept["id"]]


def test_background_commands_a_finished_turn_kept_wake_the_bot_once(api):
    r, origin, a = setup_attempt(api)
    post(api, f"attempts/{a['id']}/started", {"thread_id": "thread"}, r["token"])
    post(
        api,
        f"attempts/{a['id']}/complete",
        {"outcome": "completed", "text": "Suite running.", "last_seq": 0},
        r["token"],
    )
    done = {
        "commands": [
            {"description": "Run the full suite", "exit": 1, "tail": "2 failed, 3788 passed"},
            {"description": "Watch PR checks", "killed": True, "ci_watch": {"pr": 958}},
        ]
    }
    assert post(api, f"attempts/{a['id']}/background-done", done, r["token"]) == {"woke": True}
    # The runner retries a report it is not sure landed: the bot is woken once.
    assert post(api, f"attempts/{a['id']}/background-done", done, r["token"]) == {"woke": False}
    with api.app.state.store.read() as c:
        rows = c.execute(
            "SELECT body,refs,conversation_id FROM messages WHERE recipient_id='bot:ops' AND kind='notice'"
        ).fetchall()
        assert (
            c.execute(
                "SELECT state FROM jobs WHERE message_id IN (SELECT id FROM messages WHERE recipient_id='bot:ops' "
                "AND kind='notice')"
            ).fetchone()[0]
            == "queued"
        )
    assert len(rows) == 1 and rows[0]["conversation_id"] == origin["conversation_id"]
    assert json.loads(rows[0]["refs"])["trigger"] == "background_done"
    assert "exit 1" in rows[0]["body"] and "2 failed, 3788 passed" in rows[0]["body"] and "ran over" in rows[0]["body"]


@pytest.mark.parametrize("room_reads", [False, True])
def test_background_commands_keep_what_a_private_task_their_turn_read_out_of_a_room_that_cannot_read_it(
    api, room_reads
):
    import json

    from backend import hubdb as H
    from backend.tests.helpers.api import unrelated_task_managers

    r, origin, a = setup_attempt(api)
    post(api, f"attempts/{a['id']}/started", {"thread_id": "thread"}, r["token"])
    post(api, f"attempts/{a['id']}/complete", {"outcome": "completed", "text": "Checking.", "last_seq": 0}, r["token"])
    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
        packet = H.task_create(
            c, "bot:finance", "Private packet", "Confidential figures.", "bot:ops", private=True, lint=False
        )
        # The turn carried the private packet's text (privacy.RUN_TASK_EVENTS_SQL), so its commands may print it.
        H.event(c, H.TICO_ACTOR, "task.next-run.carried", a["id"], {"task": packet["id"]})
        if room_reads:  # everyone in the room is a reader of the packet: the notice keeps its full output
            room = H.conversation(c, origin["conversation_id"])
            readers = json.dumps(list(room["participants"]))
            c.execute("UPDATE tasks SET readers=? WHERE id=?", (readers, packet["id"]))
    done = {
        "commands": [
            {"description": "Sum the packet's figures", "exit": 0, "tail": "Total: 4.2M"},
            {"description": "Watch PR checks", "killed": True, "ci_watch": {"pr": 958}},
        ]
    }
    assert post(api, f"attempts/{a['id']}/background-done", done, r["token"]) == {"woke": True}
    with api.app.state.store.read() as c:
        rows = c.execute(
            "SELECT body FROM messages WHERE recipient_id='bot:ops' AND kind='notice' "
            "AND body LIKE 'The background commands%'"
        ).fetchall()
    assert len(rows) == 1
    body = rows[0]["body"]
    if room_reads:
        assert "4.2M" in body and "packet" in body and "958" in body
    else:
        assert "4.2M" not in body and "packet" not in body and "958" not in body
    # The bot always learns how each command ended, which carries nothing the turn read.
    assert "exit 0" in body and "ran over" in body


def test_a_wake_restored_after_a_runner_restart_stores_only_what_the_runner_sent(api):
    # The runner's restart payload (afterwatch.rs, `report` without the turn's redactor): the description was stored
    # scrubbed and the output is withheld. The notice is built from that payload alone, so no granted value is stored.
    r, origin, a = setup_attempt(api)
    post(api, f"attempts/{a['id']}/started", {"thread_id": "thread"}, r["token"])
    post(
        api,
        f"attempts/{a['id']}/complete",
        {"outcome": "completed", "text": "Deploy running.", "last_seq": 0},
        r["token"],
    )
    withheld = (
        "[output withheld: the runner restarted while this command ran, and no longer holds the run's secrets "
        "to redact it]"
    )
    done = {"commands": [{"description": "Deploy with ••••", "exit": 0, "tail": withheld}]}
    assert post(api, f"attempts/{a['id']}/background-done", done, r["token"]) == {"woke": True}
    assert post(api, f"attempts/{a['id']}/background-done", done, r["token"]) == {"woke": False}
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT body FROM messages WHERE recipient_id='bot:ops' AND kind='notice'").fetchall()
        logged = c.execute("SELECT detail FROM events WHERE action='attempt.background-done'").fetchall()
    assert len(rows) == 1 and withheld in rows[0]["body"] and "Deploy with ••••: exit 0" in rows[0]["body"]
    assert "SYNTH_SECRET" not in rows[0]["body"] and all("SYNTH_SECRET" not in e[0] for e in logged)


def test_a_reply_antigravity_gives_after_its_turn_ended_wakes_the_bot_once_in_the_same_thread(api):
    r, origin, a = setup_attempt(api)
    post(api, f"attempts/{a['id']}/started", {"thread_id": "thread"}, r["token"])
    post(
        api,
        f"attempts/{a['id']}/complete",
        {"outcome": "completed", "text": "Tests running.", "last_seq": 0},
        r["token"],
    )
    late = {"text": "Tests passed: 12 of 12.", "asked": ["Push the branch"]}
    assert post(api, f"attempts/{a['id']}/late-reply", late, r["token"]) == {"woke": True}
    # The runner retries a report it is not sure landed: the bot is woken once.
    assert post(api, f"attempts/{a['id']}/late-reply", late, r["token"]) == {"woke": False}
    with api.app.state.store.read() as c:
        rows = c.execute(
            "SELECT id,body,refs,conversation_id FROM messages WHERE recipient_id='bot:ops' AND kind='notice'"
        ).fetchall()
        assert len(rows) == 1
        job = c.execute("SELECT state FROM jobs WHERE message_id=?", (rows[0]["id"],)).fetchone()
        logged = c.execute("SELECT detail FROM events WHERE action='attempt.late-reply'").fetchall()
    assert job["state"] == "queued"
    assert rows[0]["conversation_id"] == origin["conversation_id"]
    refs = json.loads(rows[0]["refs"])
    # Woken as for its other background work (rules.WAKE_ALIASES), so every profile hears it (rules.OWN_WORK).
    assert refs["trigger"] == "background_done" and refs["wake"] == "late-reply"
    assert "Tests passed: 12 of 12." in rows[0]["body"] and "Push the branch" in rows[0]["body"]
    assert len(logged) == 1 and "Tests passed" not in logged[0][0]


def test_a_late_reply_needs_its_text_or_what_it_asks(api):
    r, _, a = setup_attempt(api)
    post(api, f"attempts/{a['id']}/started", {"thread_id": "thread"}, r["token"])
    post(api, f"attempts/{a['id']}/late-reply", {"text": " ", "asked": []}, r["token"], expected=422)


def test_a_late_reply_on_a_task_already_done_wakes_no_one_so_the_runner_refuses_what_it_held(api):
    # The claim cancels a Tico notice on a finished task (obsolete_notices_sql): saying the bot woke would leave the
    # runner holding agy's permission for a turn that never comes.
    from backend import hubdb as H

    r, t, a = setup_attempt(api, bot="assistant")
    post(api, f"attempts/{a['id']}/started", {"thread_id": "thread"}, r["token"])
    post(api, f"attempts/{a['id']}/complete", {"outcome": "completed", "text": "Pushing.", "last_seq": 0}, r["token"])
    with api.app.state.store.transaction() as c:
        H.task_done(c, "human:ana", t["id"], "Done.")
        assert H.task(c, t["id"])["status"] == "done"
    late = {"text": "", "asked": ["Push the branch"]}
    assert post(api, f"attempts/{a['id']}/late-reply", late, r["token"]) == {"woke": False}
    with api.app.state.store.read() as c:
        assert not c.execute(
            "SELECT 1 FROM messages WHERE recipient_id='bot:assistant' AND kind='notice' AND body LIKE '%Push the branch%'"
        ).fetchone()


def test_a_late_reply_on_a_done_task_its_message_names_only_by_its_room_wakes_no_one(api):
    # The claim finds a notice's task through its conversation too (obsolete_notices_sql), so the wake must as well.
    from backend import hubdb as H

    r, t, a = setup_attempt(api, bot="assistant")
    post(api, f"attempts/{a['id']}/started", {"thread_id": "thread"}, r["token"])
    post(api, f"attempts/{a['id']}/complete", {"outcome": "completed", "text": "Pushing.", "last_seq": 0}, r["token"])
    with api.app.state.store.transaction() as c:
        job = c.execute("SELECT message_id FROM jobs WHERE id=(SELECT job_id FROM attempts WHERE id=?)", (a["id"],))
        origin = H.message(c, job.fetchone()[0])
        c.execute("UPDATE messages SET refs='{}' WHERE id=?", (origin["id"],))
        assert H.conversation(c, origin["conversation_id"])["task_id"] == t["id"]
        H.task_done(c, "human:ana", t["id"], "Done.")
    late = {"text": "", "asked": ["Push the branch"]}
    assert post(api, f"attempts/{a['id']}/late-reply", late, r["token"]) == {"woke": False}


def test_a_late_reply_keeps_what_a_private_task_its_turn_read_out_of_a_room_that_cannot_read_it(api):
    from backend import hubdb as H
    from backend.tests.helpers.api import unrelated_task_managers

    r, origin, a = setup_attempt(api)
    post(api, f"attempts/{a['id']}/started", {"thread_id": "thread"}, r["token"])
    post(api, f"attempts/{a['id']}/complete", {"outcome": "completed", "text": "Checking.", "last_seq": 0}, r["token"])
    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
        packet = H.task_create(
            c, "bot:finance", "Private packet", "Confidential figures.", "bot:ops", private=True, lint=False
        )
        # The turn carried the private packet's text (privacy.RUN_TASK_EVENTS_SQL), so its words may hold it.
        H.event(c, H.TICO_ACTOR, "task.next-run.carried", a["id"], {"task": packet["id"]})
    late = {"text": "The packet's figures are 4.2M.", "asked": ["Send the figures"]}
    assert post(api, f"attempts/{a['id']}/late-reply", late, r["token"]) == {"woke": True}
    with api.app.state.store.read() as c:
        rows = c.execute(
            "SELECT body FROM messages WHERE recipient_id='bot:ops' AND kind='notice' AND body LIKE 'Antigravity went on%'"
        ).fetchall()
    assert len(rows) == 1
    assert "4.2M" not in rows[0]["body"] and "Send the figures" not in rows[0]["body"]


def test_a_follow_up_another_run_claimed_after_the_poll_read_it_is_left_to_that_run(api, monkeypatch):
    # FV-9 (formal/ExecutionSteerAndClaim.tla, NoLiveJobClobber): the poll reads queued follow-ups, then writes each
    # one's job into its own run. A job some other run claimed in between belongs to that run and is never rewritten.
    from backend import threads

    r, _, active = setup_attempt(api)
    post(api, f"attempts/{active['id']}/started", {"thread_id": "thread"}, r["token"])
    follow_up = post(api, "chat/ops", {"text": "And the March numbers"})
    addressed, reads = threads.still_addressed, []

    def claimed_meanwhile(c, message, who):
        reads.append(message["id"])
        if len(reads) == 2:  # the first read is the poll's idle check, which writes nothing; the second is its write
            c.execute("UPDATE jobs SET state='running',attempt_id='other-run' WHERE message_id=?", (follow_up["id"],))
        return addressed(c, message, who)

    monkeypatch.setattr(threads, "still_addressed", claimed_meanwhile)
    assert post(api, f"attempts/{active['id']}/inputs", {}, r["token"])["messages"] == []
    assert reads == [follow_up["id"], follow_up["id"]]
    with api.app.state.store.read() as c:
        job = c.execute("SELECT state,attempt_id FROM jobs WHERE message_id=?", (follow_up["id"],)).fetchone()
        assert tuple(job) == ("running", "other-run")
        assert not c.execute(
            "SELECT 1 FROM attempt_inputs WHERE attempt_id=? AND message_id=?", (active["id"], follow_up["id"])
        ).fetchone()
