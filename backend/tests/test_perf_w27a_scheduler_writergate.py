"""The outage step (every 10 s) and the silent-run check (every minute) take the single write lock only when they have a
row to write: queued work alone, or a healthy live run, is read and left. Each thing they exist to write still gets
written, with the counts and marks it had."""

import json
import time
from datetime import timedelta

import pytest

from backend import bot_settings as BS
from backend import execution, login_holds, roster_clock, run_diagnostics, source_outages
from backend import heartbeat as HB
from backend import scheduler as S
from backend.rules import WAKE, Decision
from backend.store import H
from backend.tests.helpers.api import assign, post, ready, runner, setup_attempt
from backend.tests.helpers.model_subscriptions import add, company, machine, on, pick
from backend.tests.helpers.start_places import overload

WAITING = "SELECT j.bot_id,count(*) n"


def room(c, bot="ops"):
    """A task of the bot's with nothing queued: the room its Tico notices arrive in."""
    task = H.task_create(c, "human:ana", "Review the change", "Review it.", "bot:" + bot, lint=False)
    c.execute("UPDATE jobs SET state='completed' WHERE bot_id=?", (bot,))
    return task


def notices(c, task, count=2, bot="ops", **refs):
    for n in range(count):
        H._write_message(
            c,
            H.TICO_ACTOR,
            "bot:" + bot,
            f"Waiting update {n}",
            H.conversation(c, task["conversation_id"]),
            "notice",
            {"task": task["id"], **refs},
            None,
            None,
            decided=Decision(WAKE, "assignment"),
        )


def queued(c, bot="ops"):
    return [dict(r) for r in c.execute("SELECT * FROM jobs WHERE bot_id=? AND state='queued'", (bot,))]


def placed(api, *bots):
    computer = runner(api)
    for bot in bots:
        assign(api, computer, bot)
    ready(api, computer, list(bots))
    with api.app.state.store.transaction() as c:
        for bot in bots:
            BS.update(c, bot, {"fallback": {"off": True}})
    return computer


def held_back_with_no_login_hold(api):
    """The bot's own plan cannot run on its computer yet: it cools off, and no login hold says so."""
    company(api)
    computer = machine(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    pick(api, "ops", "claude", add(api)["id"])
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": "test", "readiness": {"ops": True}, "capabilities": ["task_lanes_v2"]},
        computer["token"],
    )


def due(api):
    with api.app.state.store.read() as c:
        return S._source_outages_due(c, api.app.state.store.settings)


def synced(api, statements=None):
    """One sync, as the housekeeping step runs it; its statements go in `statements`."""
    with api.app.state.store.transaction() as c:
        c.set_trace_callback(statements.append if statements is not None else None)
        try:
            source_outages.sync(c, api.app.state.store.settings)
        finally:
            c.set_trace_callback(None)


def incidents(api):
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT value FROM registry_metadata WHERE key LIKE ?", (source_outages.PREFIX + "%",))
        return [json.loads(r[0]) for r in rows]


def calls(monkeypatch, *names):
    """The names of the execution functions called, still answering as they do."""
    made = []
    for name in names:
        original = getattr(execution, name)

        def recorded(*args, _name=name, _original=original, **kwargs):
            made.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(execution, name, recorded)
    return made


def test_queued_work_alone_takes_no_write_lock_and_leaves_the_health_row(api):
    placed(api, "ops", "finance")
    store, scheduler = api.app.state.store, S.Scheduler(api.app.state.store, api.app.state.execution)
    first = HB.Context(scheduler)
    S.step_run_housekeeping(first)
    scheduler._record_health(first, time.monotonic())
    for owner in ("ops", "ops", "finance"):
        post(api, "tasks", {"owner": owner, "title": "Read the plan", "body": "Read it."})
    with store.transaction() as c:
        notices(c, room(c, "finance"), bot="finance")
        assert source_outages.batchable_bots(c) == ["finance"] and source_outages._batch_groups(c, "finance")
        assert len(queued(c)) == 2
        assert not execution.cooling_off(c, store.settings, "finance"), "it runs them one after another"
    assert due(api) is False
    later = HB.Context(scheduler, first.at + timedelta(seconds=10))
    S.step_run_housekeeping(later)
    assert later.holds == []
    scheduler._record_health(later, time.monotonic())
    with store.read() as c:
        saved = c.execute("SELECT last_succeeded_at FROM service_health WHERE service='scheduler'").fetchone()[0]
    assert saved == S.stamp(first.at)


def test_a_held_back_bots_digests_and_answers_to_a_person_are_left(api):
    """Two in one room pass the count, but neither kind is ever batched."""
    held_back_with_no_login_hold(api)
    with api.app.state.store.transaction() as c:
        task = room(c)
        notices(c, task, wake_digest=3)
        notices(c, task, caused_by="human:ana")
        assert execution.cooling_off(c, api.app.state.store.settings, "ops")
        assert source_outages.batchable_bots(c) == ["ops"] and len(queued(c)) == 4
    assert due(api) is False


def test_a_held_back_bots_notices_become_one_wake_with_no_login_hold(api):
    held_back_with_no_login_hold(api)
    with api.app.state.store.transaction() as c:
        notices(c, room(c))
        assert login_holds.every(c) == []
    assert due(api) is True
    statements = []
    synced(api, statements)
    assert not any(s.startswith(WAITING) for s in statements), "no outage asks how many wait"
    with api.app.state.store.read() as c:
        [carrier] = queued(c)
        assert c.execute("SELECT count(*) FROM jobs WHERE wake_carrier=?", (carrier["id"],)).fetchone()[0] == 1
    assert incidents(api) == [] and due(api) is False


def test_a_held_login_counts_who_waited_before_batching_from_the_shared_settings(api):
    computer = placed(api, "ops", "finance")
    store = api.app.state.store
    with store.transaction() as c:
        BS.update(c, "finance", {"runtime": "codex"})  # another login: its turn does not wait on this one
        login_holds.record(c, computer["runner_id"], "", "fake", H.now(), reset=H.shift(H.now(), hours=1))
    for owner in ("ops", "finance"):
        post(api, "tasks", {"owner": owner, "title": "Read the plan", "body": "Read it."})
    assert due(api) is True
    with store.read() as c:
        assert roster_clock.configs(c) is not None
    statements = []
    synced(api, statements)
    assert any(s.startswith(WAITING) for s in statements)
    assert not [s for s in statements if "json_remove" in s or "bot_settings" in s]
    [incident] = incidents(api)
    assert (incident["kind"], incident["active"], incident["waiting"]) == ("Fake subscription quota", True, 1)

    with store.transaction() as c:
        notices(c, room(c), count=3)
    synced(api)
    [incident] = incidents(api)
    with store.read() as c:
        assert incident["waiting"] == 3 and len(queued(c)) == 1


def test_a_cleared_hold_ends_its_incident_without_counting_waiters(api, monkeypatch):
    placed(api, "ops")
    post(api, "tasks", {"owner": "ops", "title": "Read the plan", "body": "Read it."})
    with api.app.state.store.transaction() as c:
        source_outages.observe(c, "synthetic-login", "Fake subscription quota", waiting=1)
    assert due(api) is True
    made, statements = calls(monkeypatch, "fallback_choice", "login_key"), []
    synced(api, statements)
    assert made == [] and not any(s.startswith(WAITING) for s in statements)
    assert [i["active"] for i in incidents(api)] == [False]
    assert due(api) is False


def test_a_busy_computer_counts_its_waiters_without_reading_their_logins(api, monkeypatch):
    computer = placed(api, "ops", "finance")
    for owner in ("ops", "ops", "finance"):
        post(api, "tasks", {"owner": owner, "title": "Read the plan", "body": "Read it."})
    assert due(api) is False
    overload(api, computer)
    assert due(api) is True
    made = calls(monkeypatch, "fallback_choice", "login_key")
    synced(api)
    [incident] = incidents(api)
    assert made == [] and (incident["kind"], incident["waiting"]) == ("Computer capacity", 3)


def live_run(api):
    """A healthy live run, and a scheduler that has listened for days."""
    computer, _, attempt = setup_attempt(api)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "synthetic-thread"}, computer["token"])
    scheduler = S.Scheduler(api.app.state.store, api.app.state.execution)
    scheduler.listening_since = H.shift(H.now(), days=-9)
    return attempt["id"], scheduler


def stall_step(scheduler):
    """Whether the read said there was something to write, and the locks the step took."""
    ctx = HB.Context(scheduler)
    with ctx.store.read() as c:
        asked = run_diagnostics.sweep_due(c, S.stamp(ctx.at), listening_since=scheduler.listening_since)
    assert S.step_stall_marks(ctx) == ("Checked", True)
    return asked, [step for _, _, step in ctx.holds]


def test_no_run_or_a_healthy_one_takes_no_write_lock(api):
    assert stall_step(S.Scheduler(api.app.state.store, api.app.state.execution)) == (False, [])
    aid, scheduler = live_run(api)
    assert stall_step(scheduler) == (False, [])
    # Past its limit but still heard from: its own computer ends it.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET started_at=?,created_at=? WHERE id=?", (*[H.shift(H.now(), days=-2)] * 2, aid))
        run_diagnostics.touch(c, aid)
    assert stall_step(scheduler) == (False, [])


def no_row(c, aid):
    c.execute("DELETE FROM attempt_diagnostics WHERE attempt_id=?", (aid,))


def silent(c, aid):
    then = H.shift(H.now(), minutes=-(run_diagnostics.STALL_MINUTES + 1))
    c.execute("UPDATE attempt_diagnostics SET heartbeat_at=?,last_event_at=? WHERE attempt_id=?", (then, then, aid))


def past_its_limit(c, aid):
    """Silent since its start and marked long ago, so the cap is all that is left to write."""
    limit = run_diagnostics.MAX_RUN_MINUTES + run_diagnostics.MAX_RUN_GRACE_MINUTES
    then = H.shift(H.now(), minutes=-(limit + 1))
    c.execute("UPDATE attempts SET started_at=?,created_at=? WHERE id=?", (then, then, aid))
    c.execute(
        "UPDATE attempt_diagnostics SET heartbeat_at=NULL,last_event_at=?,stalled_at=? WHERE attempt_id=?",
        (then, then, aid),
    )


def old_stderr(c, aid):
    c.execute(
        "UPDATE attempt_diagnostics SET stderr_tail='old',stderr_at=? WHERE attempt_id=?",
        (H.shift(H.now(), days=-8), aid),
    )


def old_failed_tools(c, aid):
    c.execute(
        "UPDATE attempt_diagnostics SET failed_tools='[]',failed_tools_at=? WHERE attempt_id=?",
        (H.shift(H.now(), days=-8), aid),
    )


DIAGNOSTICS = "SELECT count(*) FROM attempt_diagnostics WHERE attempt_id=?"


@pytest.mark.parametrize(
    ("setup", "written"),
    [
        (no_row, DIAGNOSTICS),
        (silent, DIAGNOSTICS + " AND stalled_at IS NOT NULL"),
        (
            past_its_limit,
            "SELECT count(*) FROM attempts a JOIN events e ON e.target=a.id AND e.action='attempt.max-run-cap' "
            "WHERE a.id=? AND a.lease_until<=strftime('%Y-%m-%dT%H:%M:%fZ','now','+1 second')",
        ),
        (old_stderr, DIAGNOSTICS + " AND stderr_tail IS NULL AND stderr_at IS NULL"),
        (old_failed_tools, DIAGNOSTICS + " AND failed_tools IS NULL AND failed_tools_at IS NULL"),
    ],
)
def test_each_thing_the_check_writes_still_takes_the_lock_once(api, setup, written):
    aid, scheduler = live_run(api)
    store = api.app.state.store
    with store.transaction() as c:
        setup(c, aid)
        assert c.execute(written, (aid,)).fetchone()[0] == 0
    assert stall_step(scheduler) == (True, ["stall_marks"])
    with store.read() as c:
        assert c.execute(written, (aid,)).fetchone()[0] == 1
    assert stall_step(scheduler) == (False, [])
