"""Completion delivers new input answers without repeating this attempt's tool sends."""

import json
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import threads
from backend import execution, execution_complete, execution_held
from backend.execution import Execution
from backend.store import H, encode
from backend.tests.helpers.api import setup_attempt, post, get, ready, claim, runner, assign, headers
from backend import bot_settings as BS


def start(api, runner, attempt):
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "fixture-thread"}, runner["token"])


def finish(api, runner, attempt, text="No matching items."):
    body = {"outcome": "completed", "last_seq": 0, "text": text}
    path = f"attempts/{attempt['id']}/complete"
    done = post(api, path, body, runner["token"], key="completion")
    assert post(api, path, body, runner["token"], key="completion") == done
    return done["message"]


@pytest.mark.parametrize("kind", ["task", "folded"])
def test_equal_answers_to_distinct_inputs_are_delivered_once(api, kind):
    runner, first, attempt = setup_attempt(api)
    start(api, runner, attempt)
    assert finish(api, runner, attempt)["in_reply_to"] == first["id"]
    ready(api, runner, ["ops"])
    if kind == "task":
        task = post(api, "tasks", {"owner": "ops", "title": "Check the second folder", "body": "Check its contents"})
        with api.app.state.store.read() as c:
            second = H.message(
                c, c.execute("SELECT message_id FROM jobs WHERE state='queued' AND bot_id='ops'").fetchone()[0]
            )
    else:
        second = post(
            api,
            "messages",
            {
                "to": "ops",
                "kind": "say",
                "text": "Check the second folder",
                "conversation_id": first["conversation_id"],
            },
        )
    attempt = claim(api, runner)
    start(api, runner, attempt)
    if kind == "task":
        post(api, f"tasks/{task['id']}/done", {"version": attempt["task"]["version"]}, attempt["token"])
    if kind == "folded":
        folded = post(api, "chat/ops", {"text": "Include the archive"})
        inputs = post(api, f"attempts/{attempt['id']}/inputs", {}, runner["token"])["messages"]
        assert [m["id"] for m in inputs] == [folded["id"]]
        post(api, f"attempts/{attempt['id']}/inputs/{folded['id']}/ack", {}, runner["token"])
    reply = finish(api, runner, attempt)
    assert reply and reply["in_reply_to"] == second["id"]
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM messages WHERE sender_id='bot:ops' AND in_reply_to=?", (second["id"],)
            ).fetchone()[0]
            == 1
        )
        if kind == "folded":
            assert H.message(c, reply["id"])["refs"]["answers"] == [second["id"], folded["id"]]


@pytest.mark.parametrize(
    "why",
    [
        "a commit made this turn contains a secret",
        "an earlier commit contains a secret",
        "what a turn that was cut off committed is not checked for secrets yet",
    ],
)
def test_runner_notices_leave_the_reply_text(api, why):
    runner, origin, attempt = setup_attempt(api)
    start(api, runner, attempt)
    reply = finish(api, runner, attempt, f"Done.\n\nnot pushed: {why}")
    with api.app.state.store.read() as c:
        row = H.message(c, reply["id"])
    assert row["body"] == "Done."
    assert row["refs"]["warnings"] == [f"not pushed: {why}"]


def test_server_card_written_as_the_bot_does_not_replace_its_reply(api):
    machine, origin, attempt = setup_attempt(api)
    start(api, machine, attempt)
    with api.app.state.store.transaction() as c:
        run = H.RUN.set(attempt["id"])
        try:
            card = H._write_message(
                c,
                "bot:ops",
                "human:ana",
                "Connect your account",
                H.conversation(c, origin["conversation_id"]),
                "say",
                {"credential_request": "card", "turn_post": True},
                None,
                None,
            )
        finally:
            H.RUN.reset(run)
        assert card["refs"]["by_run"] == attempt["id"]
        assert "turn_post" not in card["refs"]
    assert finish(api, machine, attempt, "The report is ready.")["body"] == "The report is ready."


@pytest.mark.parametrize("text", ["", "I pushed the update.\n\n"])
def test_runner_warning_is_delivered_after_an_explicit_post(api, text):
    machine, origin, attempt = setup_attempt(api)
    start(api, machine, attempt)
    post(
        api,
        f"conversations/{origin['conversation_id']}/messages",
        {"text": "The update is ready."},
        attempt["token"],
    )
    warning = "not pushed: a commit made this turn contains a secret"
    assert finish(api, machine, attempt, text + warning) is None
    rows = get(api, f"conversations/{origin['conversation_id']}/messages")
    assert [row["body"] for row in rows if row["sender_id"] == "bot:ops"] == ["The update is ready."]
    assert [row["kind"] for row in rows if row["body"] == warning] == ["notice"]


@pytest.mark.parametrize("route", ["linked", "messages", "conversation"])
def test_current_attempt_tool_reply_is_not_duplicated(api, route):
    runner, origin, attempt = setup_attempt(api)
    start(api, runner, attempt)
    body = {"text": "Tool answer"}
    if route == "conversation":
        sent = post(api, f"conversations/{origin['conversation_id']}/messages", body, attempt["token"])["message"]
    else:
        body.update(to="human:ana", conversation_id=origin["conversation_id"])
        if route == "linked":
            body["in_reply_to"] = origin["id"]
        sent = post(api, "messages", body, attempt["token"])
    assert finish(api, runner, attempt, "A paraphrase of the tool answer") is None
    rows = get(api, f"conversations/{origin['conversation_id']}/messages")
    assert [m["id"] for m in rows if m["sender_id"] == "bot:ops"] == [sent["id"]]
    ready(api, runner, ["ops"])
    second = post(api, "chat/ops", {"text": "Check again"})
    attempt = claim(api, runner)
    start(api, runner, attempt)
    assert finish(api, runner, attempt, "Tool answer")["in_reply_to"] == second["id"]


@pytest.mark.parametrize("write", ["comment", "done", "other-task"])
def test_only_this_runs_task_post_in_the_trigger_conversation_suppresses_the_reply(api, write):
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    task = post(api, "tasks", {"owner": "ops", "title": "Check the packet", "body": "Anything missing?"})
    other = post(api, "tasks", {"owner": "ops", "title": "Check the archive", "body": "Anything missing?"})
    attempt = claim(api, machine)
    assert attempt["task"]["id"] == task["id"]
    start(api, machine, attempt)
    if write != "other-task":
        done_body = {"version": attempt["task"]["version"]}
        if write == "done":
            done_body["note"] = "The packet is complete."
        post(api, f"tasks/{task['id']}/done", done_body, attempt["token"])
    if write != "done":
        destination = other if write == "other-task" else task
        post(
            api,
            f"tasks/{destination['id']}/comments",
            {"text": "The packet is complete."},
            attempt["token"],
        )
    final_text = "All required documents are present."
    reply = finish(api, machine, attempt, final_text)
    assert bool(reply) == (write == "other-task")
    with api.app.state.store.read() as c:
        assert c.execute("SELECT final_text FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0] == final_text
        rows = c.execute(
            "SELECT body FROM messages WHERE sender_id='bot:ops' AND conversation_id=?", (task["conversation_id"],)
        )
        assert [r[0] for r in rows] == [final_text if write == "other-task" else "The packet is complete."]


def test_untrusted_attempt_reference_cannot_suppress_a_new_answer(api):
    runner, origin, attempt = setup_attempt(api)
    start(api, runner, attempt)
    old = finish(api, runner, attempt)
    ready(api, runner, ["ops"])
    second = post(api, "chat/ops", {"text": "Check again"})
    attempt = claim(api, runner)
    # Even an old bot message naming the new attempt is not trusted provenance.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET refs=? WHERE id=?", (encode({"turn_id": attempt["id"]}), old["id"]))
    start(api, runner, attempt)
    assert finish(api, runner, attempt)["in_reply_to"] == second["id"]


@pytest.mark.parametrize("revocation", ["generation", "private-task"])
def test_task_completion_replay_requires_current_runner_ownership_and_private_access(api, revocation):
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    task = post(
        api, "tasks", {"owner": "ops", "title": "Check the packet", "body": "Check the fixture packet", "private": True}
    )
    attempt = claim(api, machine)
    start(api, machine, attempt)
    task = post(api, f"tasks/{task['id']}/done", {"version": attempt["task"]["version"]}, attempt["token"])
    reply = finish(api, machine, attempt, "Fixture task result")
    assert reply and reply["refs"]["task"] == task["id"]
    # A replay identity is only for reading this receipt; the runner gains no domain credentials.
    get(api, "tasks/" + task["id"], machine["token"], expected=403)
    if revocation in ("assignment", "generation"):
        destination = runner(api, label="Other fixture Mac") if revocation == "assignment" else machine
        assign(api, destination, "ops", generation=attempt["generation"])
    elif revocation == "runner":
        post(api, f"computers/{machine['runner_id']}/revoke", {"confirm_assigned": True})
    elif revocation == "private-task":
        # Assignment keeps the former owner's reader grant, so revoke that grant after reassignment.
        task = post(
            api, f"tasks/{task['id']}/move", {"version": task["version"], "to": "reopen", "why": "Finance takes it"}
        )
        task = post(api, f"tasks/{task['id']}/owner", {"version": task["version"], "owner": "finance"})
        assert "bot:ops" in task["readers"]
        readers = post(api, f"tasks/{task['id']}/readers", {"remove": ["bot:ops"]})
        assert "bot:ops" not in readers["readers"]
    else:
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE bots SET state='paused' WHERE slug='ops'")
    result = api.post(
        f"/api/v2/attempts/{attempt['id']}/complete",
        json={"outcome": "completed", "last_seq": 0, "text": "Fixture task result"},
        headers=headers(machine["token"], "completion"),
    )
    assert result.status_code in (401, 403, 404), result.text
    assert "Fixture task result" not in result.text
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM messages WHERE sender_id='bot:ops' AND body='Fixture task result'"
            ).fetchone()[0]
            == 1
        )


@pytest.mark.parametrize("notice", ["current", "listed-private"])
def test_routine_reply_in_a_personal_room_is_not_lost_to_an_unrelated_private_task(api, notice):
    # A routine's task lands in the person's room with the bot while the bot holds a private
    # task from Tico (nightly learnings). The new-task notice used to list that private
    # task as related work, which made the whole run private and refused its reply.
    runner, origin, attempt = setup_attempt(api)
    start(api, runner, attempt)
    finish(api, runner, attempt)
    from backend.tests.helpers.api import unrelated_task_managers

    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
    with api.app.state.store.transaction() as c:
        hidden = H.task_create(c, H.TICO_ACTOR, "Nightly learnings", "Read the day's runs", "bot:ops", private=True)
        c.execute("UPDATE jobs SET state='completed' WHERE state='queued'")
        task = H.task_create(
            c,
            H.TICO_ACTOR,
            "Refresh the map of the docs",
            "Refresh it",
            "bot:ops",
            deduplicate=False,
            conversation_id=origin["conversation_id"],
        )
        wake = c.execute(
            "SELECT m.* FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.state='queued'"
        ).fetchone()
        assert hidden["id"] not in (wake["refs"] or "")
        if notice == "listed-private":
            # What the server wrote before: the private task listed in the room's notice.
            refs = {**H._json(wake["refs"], {}), "reconcile": {"active": [{"id": hidden["id"]}]}}
            c.execute("UPDATE messages SET refs=? WHERE id=?", (encode(refs), wake["id"]))
    ready(api, runner, ["ops"])
    attempt = claim(api, runner)
    start(api, runner, attempt)
    reply = finish(api, runner, attempt, "Map refreshed.")
    with api.app.state.store.read() as c:
        assert tuple(c.execute("SELECT state,final_text FROM attempts WHERE id=?", (attempt["id"],)).fetchone()) == (
            "completed",
            "Map refreshed.",
        )
        room = H.task(c, task["id"])["conversation_id"]
    # The task has its own room; the person's room got only the "Started task" line.
    started = [
        m
        for m in get(api, f"conversations/{origin['conversation_id']}/messages")
        if m["created_at"] > task["created_at"]
    ]
    assert [(m["refs"] or {}).get("task_started") for m in started] == [True]
    shown = get(api, f"conversations/{room}/messages")
    if notice == "current":
        assert reply and reply["recipient_id"] == "human:ana" and reply["body"] == "Map refreshed."
    else:
        # The reply stays off the room; the person is told, and nothing of the private task is shown.
        assert reply is None
        told = [m for m in shown if m["sender_id"] == H.TICO_ACTOR and (m.get("refs") or {}).get("withheld")]
        assert len(told) == 1 and told[0]["recipient_id"] == "human:ana"
        assert not any("Map refreshed." in m["body"] or "Nightly" in m["body"] for m in shown)


def test_a_task_session_becomes_the_tasks_one_primary_session_and_a_shared_thread_does_not(api):
    r = runner(api, "ana")
    assign(api, r, "ops")

    def turn(task, thread):
        post(
            api,
            "runners/heartbeat",
            {"version": "test", "platform": "test", "readiness": {"ops": True}, "capabilities": ["task_lanes_v2"]},
            token=r["token"],
        )
        attempt = claim(api, r)
        post(api, f"attempts/{attempt['id']}/started", {"thread_id": thread}, r["token"])
        finish(api, r, attempt)
        with api.app.state.store.read() as c:
            return {
                link["url"]: json.loads(link["detail"])["primary"]
                for link in H.task_links(c, task["id"])
                if link["kind"] == "session"
            }

    # A bot set to one shared thread carries its other conversations there too: no task's session.
    with api.app.state.store.transaction() as c:
        config = BS.read(c, 'ops')
        BS.write(c, 'ops', {**config, 'session': 'bot'})
    shared = post(api, "tasks", {"owner": "ops", "title": "Check the shared folder", "body": "Check it"})
    assert turn(shared, "shared-thread") == {}
    with api.app.state.store.transaction() as c:
        config = BS.read(c, 'ops')
        BS.write(c, 'ops', {**config, 'session': 'task'})
    task = post(api, "tasks", {"owner": "ops", "title": "Check the task folder", "body": "Check it"})
    assert turn(task, "old") == {"session:ops/old": True}
    # Someone linked the next thread before it ran: it becomes the one primary, the old one an alternate.
    post(api, f"tasks/{task['id']}/links", {"url": "ops/new", "kind": "session"})
    post(api, f"tasks/{task['id']}/comments", {"text": "Check it again", "to": "bot:ops"})
    assert turn(task, "new") == {"session:ops/old": False, "session:ops/new": True}


def test_a_runs_confirmed_thread_replaces_the_one_it_started_on_and_only_while_it_runs(api):
    # A run that left a large thread starts on the task's old one and names the new one once its session is up
    # (runner-rs execute.rs Fresh): the run, the bot's session and the task's primary session all move to it.
    r = runner(api, "ana")
    assign(api, r, "ops")
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "test", "readiness": {"ops": True}, "capabilities": ["task_lanes_v2"]},
        token=r["token"],
    )
    task = post(api, "tasks", {"owner": "ops", "title": "Watch the Acme release", "body": "Watch build 41"})
    attempt = claim(api, r)
    path = f"attempts/{attempt['id']}/"
    post(api, path + "started", {"thread_id": "old-thread"}, r["token"])

    def threads():
        with api.app.state.store.read() as c:
            links = {
                link["url"]: json.loads(link["detail"])["primary"]
                for link in H.task_links(c, task["id"])
                if link["kind"] == "session"
            }
            ran = (
                c.execute("SELECT thread_id FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0],
                H.turn(c, attempt["id"])["thread_id"],
            )
            session = c.execute("SELECT thread_id FROM bot_sessions WHERE bot='ops'").fetchone()
            return links, tuple(ran), session[0]

    assert threads() == ({"session:ops/old-thread": True}, ("old-thread", "old-thread"), "old-thread")
    assert post(api, path + "thread", {"thread_id": "new-thread"}, r["token"], key="thread") == {
        "thread_id": "new-thread"
    }
    assert threads() == ({"session:ops/new-thread": True}, ("new-thread", "new-thread"), "new-thread")
    # Another computer cannot move it, and a finished run keeps the thread it ended on.
    other = runner(api, "ana", label="Other Mac")
    post(api, path + "thread", {"thread_id": "stray-thread"}, other["token"], expected=403)
    finish(api, r, attempt)
    post(api, path + "thread", {"thread_id": "late-thread"}, r["token"], expected=409)
    assert threads()[1] == ("new-thread", "new-thread")


def test_a_reply_under_a_named_parent_lands_in_its_sub_thread_and_the_parent_row_shows_it(api):
    # The runner names the message its reply answers. The reply goes under that message in the attempt's own thread,
    # and the main thread's row for it links to the sub-thread.
    r = runner(api, "ana")
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    with api.app.state.store.transaction() as c:
        root = threads.create(c, "human:ana", title="Launch", audience="members", members=["bot:ops"])
        parent = threads.post(c, "human:ana", root["id"], "Which date for the launch?")
        threads.post(c, "human:ana", root["id"], "Pick the date", to_actor="bot:ops")
    attempt = claim(api, r)
    start(api, r, attempt)
    done = post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Oct 20.", "parent_message_id": parent["id"]},
        r["token"],
        key="completion",
    )
    reply = done["message"]
    with api.app.state.store.read() as c:
        sub = H.conversation(c, reply["conversation_id"])
        assert sub["parent_message_id"] == parent["id"] and sub["root_id"] == root["id"]
        timeline = threads.timeline(c, threads.actor_viewer(c, "human:ana"), root["id"])["messages"]
    row = next(m for m in timeline if m["id"] == parent["id"])
    assert row["sub_thread"]["id"] == sub["id"]


@pytest.mark.parametrize("parent", ["other-thread", "unknown"])
def test_a_parent_the_attempt_cannot_reach_leaves_the_reply_in_its_thread(api, parent):
    # The completion's parent is client-supplied. Only a message in the attempt's own thread that the bot can read
    # moves the reply; anything else keeps it where the message was.
    r = runner(api, "ana")
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    with api.app.state.store.transaction() as c:
        root = threads.create(c, "human:ana", title="Launch", audience="members", members=["bot:ops"])
        other = threads.create(c, "human:ana", title="Finance", audience="members", members=[])
        outside = threads.post(c, "human:ana", other["id"], "Budget numbers")
        threads.post(c, "human:ana", root["id"], "Pick the date", to_actor="bot:ops")
    attempt = claim(api, r)
    start(api, r, attempt)
    named = outside["id"] if parent == "other-thread" else "unknown-message"
    done = post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Oct 20.", "parent_message_id": named},
        r["token"],
        key="completion",
    )
    assert done["message"]["conversation_id"] == root["id"]
    with api.app.state.store.read() as c:
        timeline = threads.timeline(c, threads.actor_viewer(c, "human:ana"), root["id"])["messages"]
    assert not any(m.get("sub_thread") for m in timeline)


def test_a_patch_of_execution_time_reaches_the_claim_freshness(monkeypatch):
    # test_claim_refusals swaps execution.time to stand a new computer inside the freshness window.
    monkeypatch.setitem(execution.CLAIMED_BUSY, "runner-x", (frozenset({"ops"}), ["ops|task:t-1"], 100.0))
    monkeypatch.setattr(execution, "time", SimpleNamespace(monotonic=lambda: 100.0 + execution.CLAIMED_FRESH / 2))
    assert execution.claiming("runner-x")
    assert execution.claimed_busy("runner-x") == (frozenset({"ops"}), frozenset({("ops", "task:t-1")}))
    monkeypatch.setattr(execution, "time", SimpleNamespace(monotonic=lambda: 100.0 + execution.CLAIMED_FRESH + 1))
    assert not execution.claiming("runner-x")
    assert execution.claimed_busy("runner-x") == (frozenset(), frozenset())


def test_a_patch_of_execution_claimed_busy_reaches_the_readers(monkeypatch):
    monkeypatch.setattr(execution, "CLAIMED_BUSY", {"runner-y": (frozenset({"cmo"}), [], 5.0)})
    monkeypatch.setattr(execution, "time", SimpleNamespace(monotonic=lambda: 5.0))
    assert execution.claimed_busy("runner-y")[0] == frozenset({"cmo"})


def test_claimed_busy_prunes_stale_entries_and_caps_size(monkeypatch):
    from backend import execution_claims

    clock = {"t": 100.0}
    monkeypatch.setattr(execution, "CLAIMED_BUSY", {})
    monkeypatch.setattr(execution, "time", SimpleNamespace(monotonic=lambda: clock["t"]))
    monkeypatch.setattr(execution_claims, "CLAIMED_BUSY_MAX", 2)
    body = SimpleNamespace(busy_bots=["ops"], busy_lanes=[])
    execution.note_claim("r-1", body)
    clock["t"] += 1
    execution.note_claim("r-2", body)
    clock["t"] += 1
    execution.note_claim("r-3", body)
    assert list(execution.CLAIMED_BUSY) == ["r-2", "r-3"]
    # Past CLAIMED_WAITING_FRESH, reading or noting a claim drops stale entries.
    clock["t"] += execution.CLAIMED_WAITING_FRESH + 10
    assert not execution.claiming("r-2")
    assert "r-2" not in execution.CLAIMED_BUSY
    assert execution.claimed_busy("r-3") == (frozenset(), frozenset())
    assert "r-3" not in execution.CLAIMED_BUSY


def test_a_patch_of_execution_reaches_a_caller_in_another_domain(monkeypatch):
    # outage_only (limits) and only_a_notice (retry facts) read limit_errors through execution, not their own module.
    monkeypatch.setattr(execution, "limit_errors", lambda c, attempt_id: ["<title>502 Bad Gateway</title>"])
    monkeypatch.setattr(execution.gateway, "edge_outage", lambda error: "502" in error)
    assert execution.outage_only(None, "a-1")
    monkeypatch.setattr(execution, "limit_errors", lambda c, attempt_id: ["usage limit reached"])
    assert not execution.outage_only(None, "a-1")


def test_a_patch_of_execution_retry_facts_reaches_the_held_runs_module(monkeypatch):
    # quiet_source_wait (held runs) reads retry_facts (retry facts) through execution at call time.
    job = {"id": "j-1", "attempt_id": "a-2"}
    preloads = {"started_counts": {"j-1": 2}, "attempt_times": {"a-2": {"started_at": "t0", "finished_at": "t1"}}}
    monkeypatch.setattr(execution, "retry_facts", lambda c, job, started, finished: {"safe": True, "lease_lost": True})
    assert execution_held.quiet_source_wait(None, job, **preloads)
    monkeypatch.setattr(execution, "retry_facts", lambda c, job, started, finished: {"safe": False, "lease_lost": True})
    assert not execution_held.quiet_source_wait(None, job, **preloads)


def test_execution_pure_helpers_answer():
    reply = "Done.\n\nnot pushed: a commit made this turn contains a secret"
    assert execution.split_runner_notices(reply) == (
        "Done.",
        ["not pushed: a commit made this turn contains a secret"],
    )
    assert execution.split_runner_notices("Just a reply.") == ("Just a reply.", [])
    assert execution.OUTSIDE_LABELS >= {"merge pull request", "send email", "make payment"}


def test_a_patch_of_execution_reaches_the_machine_checks(monkeypatch):
    # awake reads AWAKE_SETTLE and stamp_due CONTACT_EVERY through execution at call time.
    since, now = "2026-11-30T10:00:00.000000Z", "2026-11-30T10:05:00.000000Z"
    assert Execution.awake(since, now, "darwin")
    monkeypatch.setattr(execution, "AWAKE_SETTLE", 600)
    assert not Execution.awake(since, now, "darwin")
    assert Execution.awake(since, now, "linux")
    runner = {"awake_since": since, "last_seen_at": "2026-11-30T10:04:55.000000Z"}
    machine = object.__new__(Execution)
    assert not machine.stamp_due(runner, now)
    monkeypatch.setattr(execution, "CONTACT_EVERY", 1)
    assert machine.stamp_due(runner, now)


def test_a_patch_of_the_class_and_of_execution_reaches_the_claim_upkeep(monkeypatch):
    # maintain calls self.expire, which stays on Execution, with execution's CLAIM_MAINTENANCE.
    calls = []
    monkeypatch.setattr(Execution, "expire", lambda self, c, *, limit: calls.append((c, limit)))
    monkeypatch.setattr(execution, "CLAIM_MAINTENANCE", 3)
    object.__new__(Execution).maintain("conn")
    assert calls == [("conn", 3)]


def test_a_patch_of_execution_reaches_the_input_reply(monkeypatch):
    # input_reply builds the runner's message list with execution's runner_wire and names the bot as execution's Identity.
    class NoRows:
        def execute(self, sql, args):
            assert args == ("a-1",)
            return SimpleNamespace(fetchall=lambda: [])

    monkeypatch.setattr(execution, "runner_wire", SimpleNamespace(messages=lambda c, views, who: (views, who.actor)))
    assert Execution.input_reply(NoRows(), {"id": "a-1", "bot_id": "acme-ops"}) == {
        "attempt_id": "a-1",
        "messages": ([], "bot:acme-ops"),
    }


def test_a_patch_of_execution_reaches_the_review_note(monkeypatch):
    # The cut-off note reads the time from execution's H when the attempt has no finish time.
    monkeypatch.setattr(execution, "H", SimpleNamespace(now=lambda: "2026-11-30T10:30:00.000000Z"))
    facts = {"outside": ["merge pull request"], "ok_kinds": [], "consumed": False}
    note = Execution._cut_off_note({"finished_at": None}, facts, by="Ada")
    assert note.startswith("Your last turn was cut off at 10:30 UTC. Ada pressed Run now to run it again. ")
    assert note.endswith("it recorded merge pull request: verify whether that already took effect first.")


def test_a_deploy_drain_record_is_dropped_only_when_every_entry_is_stamped_before_the_cutoff():
    # release_deploy_drains drops a deploy's drain record once every entry in it has an `at` older than
    # DEPLOY_DRAIN_MAX, so a retry of that release drains afresh; an entry with no stamp, or a recent one, keeps it.
    import sqlite3

    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(
        "CREATE TABLE bots(id TEXT, slug TEXT, state TEXT);"
        "CREATE TABLE bot_control(bot TEXT, draining INTEGER);"
        "CREATE TABLE registry_metadata(key TEXT PRIMARY KEY, value TEXT);"
    )
    now = execution.H.now()
    old = execution.H.shift(now, seconds=-(execution.DEPLOY_DRAIN_MAX + 60))
    older = execution.H.shift(now, seconds=-(execution.DEPLOY_DRAIN_MAX + 3600))
    records = {
        "deployment-drain:all-old": [{"bot": "a", "at": older}, {"bot": "b", "at": old}, "not a record"],
        "deployment-drain:one-unstamped": [{"bot": "a", "at": old}, {"bot": "b"}],
        "deployment-drain:one-recent": [{"bot": "a", "at": old}, {"bot": "b", "at": now}],
        "deployment-drain:empty": [],
    }
    for key, value in records.items():
        c.execute("INSERT INTO registry_metadata VALUES(?,?)", (key, json.dumps(value)))
    assert Execution.release_deploy_drains(object.__new__(Execution), c) == []
    left = {row["key"] for row in c.execute("SELECT key FROM registry_metadata")}
    assert left == {"deployment-drain:one-unstamped", "deployment-drain:one-recent", "deployment-drain:empty"}


def test_a_patch_of_execution_reaches_the_usage_pricing(monkeypatch):
    # run_usage prices each part with execution's providers and asks execution's gateway_connection whether it ran on
    # the Gateway, at call time, so a patch of either reaches the domain module.
    priced = []

    def estimate(model, prompt, cached, output, requests, *, cache_writes):
        priced.append((model, prompt, cached, output, cache_writes))
        return 0.25, True

    monkeypatch.setattr(
        execution,
        "providers",
        SimpleNamespace(MODEL_BY_ID={}, runtime_provider=lambda runtime: f"via-{runtime}", estimate=estimate),
    )
    monkeypatch.setattr(execution, "gateway_connection", SimpleNamespace(is_tico=lambda model: False))
    part = SimpleNamespace(
        segments=None,
        model="m-1",
        runtime="claude",
        billing="subscription",
        input_tokens=10,
        cached_tokens=2,
        cache_write_tokens=4,
        cache_write_1h_tokens=None,
        output_tokens=5,
        requests=None,
        harness=None,
        effort=None,
        profile_used=None,
    )
    usage = Execution.run_usage(object.__new__(Execution), None, {}, SimpleNamespace(usage=part))
    assert priced == [("m-1", 14, 2, 5, (0, 4))]
    assert (usage["provider"], usage["est_cost_usd"], usage["est_cost_low"]) == ("via-claude", 0.25, 1)
    assert usage["billing"] == "subscription" and usage["prompt_tokens"] is None


def test_a_patch_of_the_class_reaches_the_payer_return(monkeypatch):
    # return_payer_claim hands a leased payer claim back through self.hand_back (still Execution's attribute), and
    # expires a stopped one through self.expire, so a patch of the class reaches the domain module.
    handed, expired = [], []
    monkeypatch.setattr(Execution, "hand_back", lambda self, c, row, body, **kw: handed.append((row["id"], kw)))
    monkeypatch.setattr(Execution, "expire", lambda self, c, **kw: expired.append(kw))

    class Leased:
        def execute(self, sql, args):
            if sql.startswith("UPDATE holds"):  # the probes the claim took go back (FV-15)
                return None
            assert args == ("a-1", "runner-1") and "stop_requested_at IS NULL" in sql
            return SimpleNamespace(fetchone=lambda: {"id": "a-1", "stop_requested_at": None, "job_id": "j-1"})

    assert Execution.return_payer_claim(object.__new__(Execution), Leased(), "runner-1", "a-1") is True
    assert handed == [("a-1", {"payer": True, "why": None})] and expired == []


def test_complete_imports_the_org_rule_check_only_when_the_run_has_one():
    # complete() imports backend.org_rule_check (whose load registers its replay handlers) only under
    # `if rule_check and not refused:`, so a run with no rule check never loads it.
    fn = next(
        n
        for n in ast.walk(ast.parse(Path(execution_complete.__file__).read_text()))
        if isinstance(n, ast.FunctionDef) and n.name == "complete"
    )
    guards = []

    def visit(node, under):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ImportFrom) and any(a.name == "org_rule_check" for a in child.names):
                guards.append(under)
            visit(child, under + [ast.unparse(child.test)] if isinstance(child, ast.If) else under)

    visit(fn, [])
    assert guards and all(g and g[-1] == "rule_check and (not refused)" for g in guards), guards
