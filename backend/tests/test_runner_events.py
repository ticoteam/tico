"""A computer's event stream (backend/events.py `runner_read`, `GET /api/v2/runners/me/events`): work and
changes reach only the computer they concern, as hints with no values; a resume sends only what came
since, a client past the log is reset, and a revoked computer's stream ends."""

import json
import sqlite3

import pytest

from backend import events as E
from backend import hubdb as H
from backend.tests.helpers.api import assign, post, ready, runner  # noqa: F401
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
