"""Every call a runner makes about a turn passes Execution.attempt under the single write lock, an event batch the most
often. It pays for a quarantine, an ownership check or a write only when one can matter, and refuses all it did."""

from backend import provenance_clock, task_privacy
from backend import task_quarantine as Q
from backend.hubdb_identity import writer_refusal
from backend.store import H
from backend.tests.helpers.api import post, setup_attempt
from backend.tests.helpers.claim_statements import traced
from backend.tests.helpers.task_lanes import new_task, task_bot
from backend.tests.helpers.task_quarantine import started

JOB_MESSAGE = "SELECT message_id FROM jobs WHERE id="
PROVENANCE = ("meeting_attempt", "attempt_tasks", "attempt_pages")
REFUSAL = {"rule": "identity"}


def ran(statements, prefix):
    return [s for s in statements if s.startswith(prefix)]


def text(seq):
    return {"seq": seq, "kind": "message", "payload": {"text": "Synthetic output."}}


def running(api):
    machine, _, attempt = setup_attempt(api)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "synthetic-thread"}, machine["token"])
    return machine["token"], attempt


def send(api, attempt, token, events, expected=200):
    return post(api, f"attempts/{attempt['id']}/events", {"events": events}, token, expected=expected)


def last_event(api, aid):
    with api.app.state.store.read() as c:
        stored = c.execute("SELECT max(seq) FROM attempt_events WHERE attempt_id=?", (aid,)).fetchone()[0]
        return stored, c.execute("SELECT last_seq FROM attempts WHERE id=?", (aid,)).fetchone()[0]


def warm(api, aid):
    with api.app.state.store.read_transaction() as c:
        return all(provenance_clock.known(c, (kind, aid)) for kind in PROVENANCE)


def found(api, aid):
    """The hold on this attempt's work (type, id), and the statements that looked for it."""
    seen = []
    with api.app.state.store.read() as c:
        c.set_trace_callback(seen.append)
        try:
            hold = Q.for_attempt(c, {"id": aid})
        finally:
            c.set_trace_callback(None)
    return hold and (hold["holdable_type"], hold["holdable_id"]), seen


def calls_of(monkeypatch, target, name):
    """The keyword arguments of each call of `target.name`, which still runs."""
    calls, original = [], getattr(target, name)

    def recorded(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, recorded)
    return calls


def input_naming_a_task(api, attempt):
    """A company task the run read: a notice in its room that names it is one of its inputs."""
    with api.app.state.store.transaction() as c:
        plan = H.task_create(c, "human:ana", "Launch plan", "Dates for the launch.", "human:ben", lint=False)
        room = c.execute(
            "SELECT m.conversation_id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.id=?",
            (attempt["job_id"],),
        ).fetchone()[0]
        refs = {"task": plan["id"], "quiet": True}
        note = H._write_message(
            c, H.TICO_ACTOR, "bot:ops", "Plan notes", H.conversation(c, room), "notice", refs, None, None
        )
        c.execute("INSERT INTO attempt_inputs(attempt_id,message_id) VALUES(?,?)", (attempt["id"], note["id"]))
    return plan["id"]


def test_a_bot_with_no_hold_costs_one_probe_and_a_held_task_is_still_found(api):
    machine = task_bot(api, lanes=True)
    task = new_task(api, "Check the export")
    bad = started(api, machine)
    new_task(api, "Check the archive")
    good = started(api, machine)
    hold, seen = found(api, bad["id"])
    assert hold is None and len(seen) == 1 and seen[0].startswith("SELECT 1 FROM holds"), seen
    with api.app.state.store.transaction() as c:
        Q.hold(c, "ops", "task:" + task["id"], "Repeated refusals", REFUSAL)
    assert found(api, bad["id"])[0] == ("task", task["id"])
    assert found(api, good["id"])[0] is None, "the bot's other task is not held"
    with api.app.state.store.read() as c:  # this caller names the attempt alone
        assert writer_refusal(c, "bot:ops", attempt_id=bad["id"])[0] == "quarantined"
        assert writer_refusal(c, "bot:ops", attempt_id=good["id"]) is None
    assert post(api, f"attempts/{bad['id']}/renew", {}, machine["token"])["stop"]
    assert not post(api, f"attempts/{good['id']}/renew", {}, machine["token"]).get("stop")
    with api.app.state.store.transaction() as c:
        assert Q.release(c, "human:ana", "ops") == ["ops"]
    hold, seen = found(api, bad["id"])
    assert hold is None and len(seen) == 1, seen


def test_a_held_chat_still_stops_its_turn_at_the_next_event_batch(api):
    token, attempt = running(api)
    aid = attempt["id"]
    with api.app.state.store.transaction() as c:
        room = c.execute(
            "SELECT m.conversation_id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.id=?",
            (attempt["job_id"],),
        ).fetchone()[0]
        Q.hold(c, "ops", "chat:" + room, "Repeated refusals", REFUSAL)
    assert found(api, aid)[0] == ("conversation", room)
    send(api, attempt, token, [text(1)])
    with api.app.state.store.read() as c:
        stop = c.execute("SELECT stop_requested_at FROM attempts WHERE id=?", (aid,)).fetchone()[0]
    assert stop == H.TICO_ACTOR


def test_only_a_call_that_needs_the_lease_asks_who_owns_the_work(api, monkeypatch):
    token, attempt = running(api)
    aid, path = attempt["id"], f"attempts/{attempt['id']}/"
    owner = calls_of(monkeypatch, api.app.state.execution, "current_owner")
    with traced(api) as seen:
        send(api, attempt, token, [text(1)])
    assert owner == [] and not ran(seen, JOB_MESSAGE), seen
    near = H.shift(H.now(), seconds=10)  # so the renewal is written under the lock
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (near, aid))
    assert post(api, path + "renew", {}, token)["lease_until"] > near
    assert owner, "a renewal checks it"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (near, aid))
        c.execute("UPDATE assignments SET generation=generation+1 WHERE bot='ops'")
    assert post(api, path + "renew", {}, token, expected=409)["error"]["code"] == "stale_lease"
    assert send(api, attempt, token, [text(2)])["ack_seq"] == 2, "late output is still archived"


def test_a_warm_batch_is_checked_once_and_still_refused_when_the_run_loses_its_task(api, monkeypatch):
    token, attempt = running(api)
    aid = attempt["id"]
    plan = input_naming_a_task(api, attempt)
    checks = calls_of(monkeypatch, api.app.state.execution, "attempt")
    payloads = calls_of(monkeypatch, task_privacy, "require_payload")
    assert not warm(api, aid)
    assert send(api, attempt, token, [text(1)]) == {"ack_seq": 1, "historical": False}
    assert [bool(call.get("reading")) for call in checks] == [True, False]
    checks.clear()
    assert warm(api, aid)
    assert send(api, attempt, token, [text(2)]) == {"ack_seq": 2, "historical": False}
    assert [bool(call.get("reading")) for call in checks] == [False] and payloads == []
    checks.clear()
    # Privacy is not provenance: the shared graph stays warm, and the check under the write lock refuses.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (plan,))
    assert warm(api, aid)
    assert send(api, attempt, token, [text(3)], expected=409)["error"]["code"] == "stale_lease"
    assert [bool(call.get("reading")) for call in checks] == [False]
    assert last_event(api, aid) == (2, 2)


def test_a_new_input_makes_the_next_batch_warm_the_run_again(api, monkeypatch):
    token, attempt = running(api)
    send(api, attempt, token, [text(1)])
    checks = calls_of(monkeypatch, api.app.state.execution, "attempt")
    plan = input_naming_a_task(api, attempt)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (plan,))
    assert not warm(api, attempt["id"])
    assert send(api, attempt, token, [text(2)], expected=409)["error"]["code"] == "stale_lease"
    assert [bool(call.get("reading")) for call in checks] == [True], "refused before the write lock"
    assert last_event(api, attempt["id"]) == (1, 1)


def test_a_batch_sent_again_writes_no_event_and_no_sequence(api):
    token, attempt = running(api)
    first = send(api, attempt, token, [text(1), text(2)])
    with traced(api) as seen:
        assert send(api, attempt, token, [text(1), text(2)]) == first == {"ack_seq": 2, "historical": False}
    for write in ("INSERT INTO attempt_events", "INSERT OR REPLACE INTO attempt_event_briefs"):
        assert not ran(seen, write), seen
    assert not ran(seen, "UPDATE attempts SET last_seq"), seen
    with traced(api) as seen:
        assert send(api, attempt, token, [text(2), text(3)])["ack_seq"] == 3  # part stored, part new
    assert ran(seen, "INSERT INTO attempt_events") and ran(seen, "UPDATE attempts SET last_seq"), seen
    assert last_event(api, attempt["id"]) == (3, 3)
