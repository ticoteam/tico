"""A computer's event stream (backend/events.py `runner_read`, `GET /api/v2/runners/me/events`): work and
changes reach only the computer they concern, as hints with no values; a resume sends only what came
since, a client past the log is reset, and a revoked computer's stream ends."""

import json
import sqlite3

import pytest

from backend import events as E
from backend import execution, quarantine_stops
from backend import hubdb as H
from backend.tests.helpers.api import assign, post, ready, runner, setup_attempt  # noqa: F401
from backend.tests.helpers.credential_sharing import JIRA, jira, local
from backend.tests.helpers.events import live, topic  # noqa: F401


def told(api, computer, after):
    with api.app.state.store.read() as c:
        return E.runner_read(c, computer["runner_id"], "runner:" + computer["runner_id"], after)


def newest(api):
    with api.app.state.store.read() as c:
        return E.latest(c)


def test_work_and_credentials_reach_only_the_computer_they_concern_without_values(api):
    local(api)
    a, b = runner(api, label="A"), runner(api, label="B")
    assign(api, a, "ops")
    ready(api, a, ["ops"]), ready(api, b, [])
    start = newest(api)
    post(api, "chat/ops", {"text": "Please summarize the current work."})
    sent, cursor, reset, _ = told(api, a, start)
    assert [data["kind"] for _, data in sent] == ["work"] and sent[0][1]["bots"] == ["ops"] and not reset
    assert told(api, b, start)[0] == []
    # A credential and its grant: every computer re-reads the names it may use, and is sent no value.
    row = jira(api)
    post(api, f"credentials/{row['id']}/grants", {"subject": "bot:ops"})
    for computer in (a, b):
        sent = told(api, computer, cursor)[0]
        assert [data["kind"] for _, data in sent] == ["credentials"]
        assert JIRA not in json.dumps(sent) and set(sent[0][1]) == {"seq", "kind", "bots"}


def test_dropping_a_bots_subscription_choice_refreshes_only_its_computer_without_values(api):
    a, b = runner(api, label="A"), runner(api, label="B")
    assign(api, a, "ops")
    assign(api, b, "cpo")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO subscription_assignments VALUES(?,?,?,?,?)",
            ("bot", "ops", "private-first", H.now(), "human:ana"),
        )
    cursor = newest(api)
    # One login per AI tool per computer (#1259): the bot's choice goes, and its computer moves it to its own login.
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM subscription_assignments WHERE scope='bot'")
    sent, after, reset, _ = told(api, a, cursor)
    assert [data["kind"] for _, data in sent] == ["assignments", "work"]
    assert not reset and all(data["bots"] == ["ops"] for _, data in sent)
    assert all(set(data) == {"seq", "kind", "bots"} for _, data in sent)
    assert "private-" not in json.dumps(sent)
    assert told(api, b, cursor)[0] == []
    cursor = after
    # Retired group choices remain stored for compatibility, but no longer select a connection.
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO subscription_assignments VALUES(?,?,?,?,?)",
            ("group", "ops", "private-retired", H.now(), "human:ana"),
        )
    assert told(api, a, cursor)[0] == told(api, b, cursor)[0] == []


def test_resume_sends_only_what_came_since_and_a_client_past_the_log_is_reset(api):
    a = runner(api)
    assign(api, a, "ops")
    post(api, "chat/ops", {"text": "First."})
    cursor = newest(api)
    post(api, "chat/ops", {"text": "Second."})
    sent, _, reset, _ = told(api, a, cursor)
    assert len(sent) == 1 and sent[0][0] > cursor and not reset
    assert E.sweep(api.app.state.store, H.shift(H.now(), hours=E.KEEP_HOURS + 1)) > 0
    post(api, "chat/ops", {"text": "Third."})
    assert told(api, a, 1)[2] and told(api, a, 10**9)[2]


def test_a_quiet_stream_keeps_sending_keepalives_while_the_database_is_busy(api, live):
    # The contact write behind a keepalive waits for the write lock; the keepalive does not.
    computer = runner(api, label="A")
    stream = live(computer["token"], path="/api/v2/runners/me/events")
    stream.until(topic("ready"))
    holder = sqlite3.connect(str(api.app.state.store.settings.db_path), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        for _ in range(3):
            stream.until(topic("keepalive"), timeout=5)
    finally:
        holder.rollback()
        holder.close()


def test_a_stream_opens_while_the_database_is_busy_and_writes_its_contact_beside_it(api, live, monkeypatch):
    # Opening reads the computer's row; a due contact stamp waits for the write lock beside the stream, not before it.
    # Keepalives (which stamp too) are later than the wait below, so the opening's own stamp is the one seen.
    from backend.tests.helpers.wait import wait_for

    monkeypatch.setattr(E, "KEEPALIVE_SECONDS", 5)
    computer = runner(api, label="A")
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE runner_states SET last_seen_at=NULL WHERE runner_id=?", (computer["runner_id"],))
    holder = sqlite3.connect(str(store.settings.db_path), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        stream = live(computer["token"], path="/api/v2/runners/me/events")
        stream.until(topic("ready"), timeout=3)
    finally:
        holder.rollback()
        holder.close()

    def stamped():
        with store.read() as c:
            row = c.execute("SELECT last_seen_at FROM runner_states WHERE runner_id=?", (computer["runner_id"],))
            return (row.fetchone() or [None])[0]

    wait_for(stamped, "the opening contact stamp once the lock was free", seconds=3)


def test_keepalives_go_out_while_other_computers_changes_keep_ringing_the_bell(api, live, monkeypatch):
    # Every wait ends with a ring for a change this computer is not sent: only keepalives hold its stream open.
    computer = runner(api, label="A")
    bell = E.runner_bell(api.app.state.store)

    async def rings(generation, timeout):
        return True  # rung at once, every time: no wait ever times out

    stream = live(computer["token"], path="/api/v2/runners/me/events")
    stream.until(topic("ready"))
    monkeypatch.setattr(bell, "wait", rings)
    for _ in range(3):
        stream.until(topic("keepalive"), timeout=5)


def test_every_chat_goal_change_tells_only_the_bots_computer_by_bot_id(api):
    """A running turn reads its goal again on this notice instead of asking every second (runner-rs/src/drive.rs):
    a person's control, which queues the bot's `/goal` turn, and a change that queues nothing, like a goal its
    harness reported met."""
    from backend.tests.helpers.api import claim
    from backend.tests.helpers.chat_goals import action, goal_event, setup

    machine, cid = setup(api)
    other = runner(api, label="B")
    ready(api, other, [])

    def queued():
        with api.app.state.store.read() as c:
            return c.execute("SELECT count(*) FROM jobs WHERE state='queued'").fetchone()[0]

    def change(step):
        start, before = newest(api), queued()
        step()
        sent = told(api, machine, start)[0]
        assert [(data["kind"], data["bots"]) for _, data in sent] == [("work", ["ops"])]
        assert "Acme" not in json.dumps(sent) and told(api, other, start)[0] == []
        return queued() - before

    action(api, cid, objective="Write the Acme renewal summary")
    for step in (("pause",), ("resume",), ("edit", "Write a shorter Acme summary")):
        change(lambda: action(api, cid, *step))
    attempt = claim(api, machine)
    assert change(lambda: goal_event(api, machine, attempt, "met", "The Acme summary is done.")) == 0


def test_an_importer_moved_tells_the_computers_it_left_and_joined_that_take_relay_hints(api):
    old, new, plain = runner(api, label="Old"), runner(api, label="New"), runner(api, label="Plain")
    for computer in (old, new):
        ready(api, computer, [], capabilities=[E.RELAY_HINTS])
    ready(api, plain, [])
    start = newest(api)
    assert post(api, "meeting-importers/granola", {"enabled": True, "runner_id": old["runner_id"]}) == {"ok": True}
    kinds = lambda computer, after: [data["kind"] for _, data in told(api, computer, after)[0]]  # noqa: E731
    assert kinds(old, start) == ["importers"] and kinds(new, start) == []
    moved = newest(api)
    assert post(api, "meeting-importers/granola", {"enabled": True, "runner_id": new["runner_id"]}) == {"ok": True}
    assert kinds(old, moved) == kinds(new, moved) == ["importers"]
    # A computer that did not say it takes the hint is told nothing: it would read every endpoint again for a kind it
    # does not know, and it asks every minute on its own.
    off = newest(api)
    assert post(api, "meeting-importers/granola", {"enabled": True, "runner_id": plain["runner_id"]}) == {"ok": True}
    assert kinds(plain, start) == [] and kinds(new, off) == ["importers"]
    # A save that moves nothing tells no one; turning it off tells the computer it ran on.
    same = newest(api)
    assert post(api, "meeting-importers/granola", {"enabled": True, "runner_id": new["runner_id"]}) == {"ok": True}
    again = newest(api)
    assert post(api, "meeting-importers/granola", {"enabled": True, "runner_id": new["runner_id"]}) == {"ok": True}
    assert kinds(new, again) == []
    assert post(api, "meeting-importers/granola", {"enabled": False, "runner_id": new["runner_id"]}) == {"ok": True}
    assert kinds(new, again) == ["importers"] and kinds(new, same) == ["importers"]


@pytest.mark.parametrize("cause", ["stop", "quarantine", "restart"])
def test_a_stop_for_a_running_turn_asks_its_computer_to_renew_now_if_it_takes_the_hint(api, cause):
    machine, _, attempt = setup_attempt(api)
    idle = runner(api, label="Idle")
    ready(api, idle, [], capabilities=[E.RENEW_HINTS])

    def record(c):
        if cause == "stop":
            execution.request_stop(c, "human:ana", attempt["id"], "ops", {})
        elif cause == "quarantine":
            H.quarantine(c, "ops", "10 repeated refusals today")
        else:
            row = c.execute("SELECT * FROM attempts WHERE id=?", (attempt["id"],)).fetchone()
            quarantine_stops.restart(c, row, "The computer was restarted")

    def hinted(computer, keep):
        """The `renew` events a computer gets for the stop, which the computer's own request may have caused."""
        with api.app.state.store.transaction() as c:
            since = E.mark(c)
            c.execute("SAVEPOINT stopping")
            record(c)
            E.claim(c, since, "runner:" + computer["runner_id"])
            told = c.execute("SELECT subject_id,bot FROM changes WHERE seq>? AND kind='renew'", (since,)).fetchall()
            if not keep:
                c.execute("ROLLBACK TO stopping")
        return [tuple(row) for row in told]

    # A computer that did not say it takes the hint is told nothing: it would read every endpoint again.
    assert hinted(machine, keep=False) == []
    ready(api, machine, ["ops"], capabilities=[E.RENEW_HINTS])
    start = newest(api)
    assert hinted(machine, keep=True) == [(machine["runner_id"], "ops")]
    [hint] = [data for _, data in told(api, machine, start)[0] if data["kind"] == "renew"]
    assert hint == {"seq": hint["seq"], "kind": "renew", "bots": ["ops"]}
    assert not any(data["kind"] == "renew" for _, data in told(api, idle, start)[0])
    # The hint stops nothing: the answer to the renewal it asks for does.
    assert post(api, f"attempts/{attempt['id']}/renew", {}, machine["token"])["stop"] is True


def test_work_for_one_computer_rings_only_its_stream(api):
    """A write's runner rows ring the computers they name: another computer's stream neither wakes nor reads."""
    a, b = runner(api, label="A"), runner(api, label="B")
    assign(api, a, "ops")
    ready(api, a, ["ops"]), ready(api, b, [])
    bell = E.runner_bell(api.app.state.store)
    start = newest(api)
    marks = {c["runner_id"]: bell.mark(c["runner_id"]) for c in (a, b)}
    post(api, "chat/ops", {"text": "Please summarize the current work."})
    assert bell.mark(a["runner_id"]) != marks[a["runner_id"]] and bell.due(a["runner_id"], start)
    assert bell.mark(b["runner_id"]) == marks[b["runner_id"]] and not bell.due(b["runner_id"], start)
    assert [data["kind"] for _, data in told(api, a, start)[0]] == ["work"]


def test_the_runner_bell_wakes_the_named_computer_everyone_on_an_unnamed_ring_and_finds_other_writers():
    import asyncio

    bell = E.RunnerDoorbell()

    async def waits(ring):
        marks = {s: bell.mark(s) for s in ("a", "b")}
        waiting = {s: asyncio.ensure_future(bell.wait(marks[s], 0.5)) for s in marks}
        await asyncio.sleep(0)
        await asyncio.to_thread(ring)
        return {s: await waiting[s] for s in waiting}

    assert asyncio.run(waits(lambda: bell.ring_for({"a": 5}))) == {"a": True, "b": False}
    assert bell.due("a", 4) and not bell.due("b", 4) and bell.latest == 5
    assert asyncio.run(waits(lambda: bell.ring_for({"a": 5}))) == {"a": False, "b": False}, "no news, no ring"
    assert asyncio.run(waits(lambda: bell.ring_for({None: 6, "a": 6}))) == {"a": True, "b": True}
    assert bell.due("b", 5)
    assert asyncio.run(waits(lambda: bell.observe(7))) == {"a": True, "b": True}
    # Another process's write: the shared reader's look names its computer, and only that one wakes.
    c = sqlite3.connect(":memory:", check_same_thread=False)
    c.execute("CREATE TABLE changes(seq INTEGER PRIMARY KEY, topic TEXT, subject_id TEXT)")
    c.execute("CREATE INDEX changes_runner_seq ON changes(seq, subject_id) WHERE topic='runner'")
    c.executemany("INSERT INTO changes VALUES(?,?,?)", [(8, "runner", "b"), (9, "tasks", "a"), (10, "runner", "b")])
    assert asyncio.run(waits(lambda: bell._noticed(bell._news(c)))) == {"a": False, "b": True}
    assert bell.due("b", 9) and not bell.due("a", 9)
    assert bell._news(c) == {}, "the next look starts past what it has seen"


def test_runner_doorbell_bounds_idle_subjects_without_missing_wakes():
    import asyncio

    bell = E.RunnerDoorbell(subject_cap=4)

    async def run():
        mark_active = bell.mark("active")
        waiter = asyncio.ensure_future(bell.wait(mark_active, 2.0))
        await asyncio.sleep(0)
        bell.ring_for({"active": 1, "old-1": 2, "old-2": 3, "old-3": 4, "old-4": 5})
        assert await waiter is True
        # Cap exceeded: oldest idle subjects were evicted while the active waiter stayed, and _everyone lifted so
        # evicted subjects with older cursors never miss a wake.
        assert "active" in bell._subjects
        assert len(bell._subjects) <= 4
        assert bell.due("old-1", 1)
        # ABA guard: mark -> evict -> ring_for must produce a strictly newer mark so wait() returns immediately.
        bell.ring_for({"r-aba": 10})
        before = bell.mark("r-aba")
        bell.ring_for({"fill-1": 11, "fill-2": 12, "fill-3": 13, "fill-4": 14})
        assert "r-aba" not in bell._subjects
        bell.ring_for({"r-aba": 15})
        assert bell.mark("r-aba") != before
        assert await bell.wait(before, 0.05) is True
        # Dual ABA guard: absent -> mark -> ring_for -> evict must also invalidate mark so wait() returns immediately.
        before_new = bell.mark("r-new")
        bell.ring_for({"r-new": 16})
        bell.ring_for({"fill-5": 17, "fill-6": 18, "fill-7": 19, "fill-8": 20})
        assert "r-new" not in bell._subjects
        assert bell.mark("r-new") != before_new
        assert await bell.wait(before_new, 0.05) is True

    asyncio.run(run())
