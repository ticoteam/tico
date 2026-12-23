"""An update request for a bot that waits out a usage limit or its Paid by plan (backend/updates.py): it stays queued
and is asked once the bot can run, the queue moves on meanwhile, its manager is asked without it, and the day's end and
the chat's "Saved" label name the wait."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from backend import holds, queue_refusals, updates, views, wait_reasons
from backend.store import H
from backend.tests.helpers.api import assign, post, ready, runner, setup_attempt

MORNING = datetime(2026, 9, 29, 13, 0, tzinfo=timezone.utc)  # Tuesday 06:00 Pacific
NEXT_MORNING = datetime(2026, 9, 30, 13, 0, tzinfo=timezone.utc)
COOLING = wait_reasons.say("cooling_off")[0]


def cooling(monkeypatch, *bots):
    """The login these bots sign in with waits out its usage limit (the claim's cooling_off)."""
    real = holds.why

    def why(c, bot, **kw):
        if bot in bots and tuple(kw.get("kinds") or ()) == (holds.USAGE_LIMIT,):
            return holds.USAGE_LIMIT
        return real(c, bot, **kw)

    monkeypatch.setattr(holds, "why", why)


def observed(c, bot, reason, payer=None, job=None):
    """The claim's last look at this bot's queued work (queue_refusals), as the scheduler writes it: `job` is the queued
    job it refused."""
    value = {"bot": bot, "reason": reason, "job": job, **({"payer": payer} if payer else {})}
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (queue_refusals.KEY + bot, json.dumps(value)),
    )


def row(c, bot):
    return c.execute("SELECT * FROM update_queue WHERE bot=?", (bot,)).fetchone()


def test_a_bot_waiting_out_a_usage_limit_is_passed_over_kept_queued_and_its_wait_named_at_days_end(api, monkeypatch):
    store = api.app.state.store
    with store.transaction() as c:
        updates.build_queue(c, "2026-09-29")
        waiting = c.execute("SELECT bot FROM update_queue ORDER BY rank LIMIT 1").fetchone()["bot"]
    cooling(monkeypatch, waiting)
    with store.transaction() as c:
        asked = updates.dispatch(c, MORNING)
        assert asked and asked != waiting, "the queue asks the next bot"
        kept = row(c, waiting)
        assert kept["state"] == "queued" and kept["sent_at"] is None and kept["message_id"] is None
        assert kept["reason"] == updates.WAIT_PREFIX + COOLING
        assert not c.execute("SELECT 1 FROM jobs WHERE bot_id=?", (waiting,)).fetchone(), (
            "nothing sent, nothing canceled"
        )
        c.execute("UPDATE update_queue SET state='posted' WHERE state='sent'")
        c.execute("UPDATE update_queue SET state='skipped' WHERE state='queued' AND bot<>?", (waiting,))
        # The day ends with the limit still on: missed, with the wait as its reason, not "busy all day".
        updates.dispatch(c, NEXT_MORNING, build=False)
        assert row(c, waiting)["state"] == "missed" and row(c, waiting)["reason"] == updates.WAIT_PREFIX + COOLING


def test_a_bot_whose_limit_cleared_is_asked_and_loses_its_wait_reason(api, monkeypatch):
    store = api.app.state.store
    with store.transaction() as c:
        updates.build_queue(c, "2026-09-29")
        first = c.execute("SELECT bot FROM update_queue ORDER BY rank LIMIT 1").fetchone()["bot"]
        c.execute("UPDATE update_queue SET state='skipped' WHERE bot<>?", (first,))
        c.execute("UPDATE update_queue SET reason=? WHERE bot=?", (updates.WAIT_PREFIX + COOLING, first))
        assert updates.dispatch(c, MORNING, build=False) == first
        assert row(c, first)["state"] == "sent" and row(c, first)["reason"] is None


@pytest.mark.parametrize("reason", ["payer_wait", "cooling_off"])
def test_a_released_request_refused_for_its_plan_does_not_hold_the_queue(api, reason):
    store = api.app.state.store
    with store.transaction() as c:
        first = updates.dispatch(c, MORNING)
        job = c.execute("SELECT id FROM jobs WHERE bot_id=? ORDER BY rowid DESC LIMIT 1", (first,)).fetchone()[0]
        c.execute(
            "UPDATE jobs SET held=0,released=? WHERE id=?",
            (json.dumps({"warm": True, "waited": 0, "at": H.now()}), job),
        )
        assert updates.dispatch(c, MORNING) is None, "released and not refused: it is out and holds the queue"
        observed(c, first, reason, {"plan": "Claude", "until": "2026-09-29T18:00:00Z"}, job="another-job")
        assert updates.dispatch(c, MORNING) is None, "another of its jobs refused says nothing of this one"
        observed(c, first, reason, {"plan": "Claude", "until": "2026-09-29T18:00:00Z"}, job=job)
        second = updates.dispatch(c, MORNING)
        assert second and second != first, "refused for its plan: the queue asks the next bot meanwhile"
        assert row(c, first)["state"] == "sent", "it is still out, and posts when its plan frees up"
        # Even past the 20-minute pickup limit, a plan-refused job stays sent instead of being marked missed.
        stale = H.shift(H.now(), seconds=-(updates.PICKUP_LIMIT_S + 120))
        c.execute("UPDATE jobs SET released=? WHERE id=?", (json.dumps({"warm": True, "waited": 0, "at": stale}), job))
        assert not updates.settle_sent(c, row(c, first))
        assert row(c, first)["state"] == "sent", "refused job must not time out at PICKUP_LIMIT_S"


def test_a_busy_reason_replaces_a_usage_limit_that_cleared(api):
    setup_attempt(api, "ops")
    with api.app.state.store.transaction() as c:
        updates.requeue(c, "ops", updates.today(MORNING), 0, updates.WAIT_PREFIX + COOLING)
        assert updates.dispatch(c, MORNING, build=False) is None
        assert row(c, "ops")["state"] == "queued" and row(c, "ops")["reason"] == updates.BUSY_WAIT


def test_a_cleared_blocker_is_not_reported_when_a_request_expires_behind_another(api):
    _, _, attempt = setup_attempt(api, "ops")
    midnight = datetime(2026, 9, 30, 7, 0, tzinfo=timezone.utc)
    before_midnight = midnight - timedelta(minutes=5)
    with api.app.state.store.transaction() as c:
        day = updates.today(before_midnight)
        updates.requeue(c, "ops", day, 0, None)
        updates.requeue(c, "inbox", day, 1, None)
        assert updates.dispatch(c, before_midnight, build=False) == "inbox"
        assert row(c, "ops")["reason"] == updates.BUSY_WAIT

        c.execute("UPDATE jobs SET held=0 WHERE message_id=?", (row(c, "inbox")["message_id"],))
        c.execute("UPDATE jobs SET state='completed' WHERE attempt_id=?", (attempt["id"],))
        assert updates.dispatch(c, before_midnight, build=False) is None
        assert row(c, "ops")["state"] == "queued"
        assert updates.dispatch(c, midnight, build=False) is None
        assert row(c, "inbox")["state"] == "sent"
        missed = row(c, "ops")
        assert missed["state"] == "missed" and missed["message_id"] is None
        assert missed["reason"] == updates.QUEUE_EXPIRED


def test_a_miss_names_the_assigned_computer_going_offline_with_work_still_queued(api):
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    message = post(api, "chat/ops", {"text": "Please sort the invoices."})
    with api.app.state.store.transaction() as c:
        updates.requeue(c, "ops", updates.today(MORNING), 0, None)
        assert updates.dispatch(c, MORNING, build=False) is None
        assert row(c, "ops")["state"] == "queued"
        assert row(c, "ops")["reason"] == updates.QUEUED_WORK_WAIT
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), minutes=-10), machine["runner_id"]),
        )
        updates.dispatch(c, NEXT_MORNING, build=False)

        missed = row(c, "ops")
        assert missed["state"] == "missed" and missed["message_id"] is None
        assert missed["reason"] == "its assigned computer was offline"
        assert c.execute("SELECT state FROM jobs WHERE message_id=?", (message["id"],)).fetchone()[0] == "queued"


def test_a_manager_is_asked_without_a_report_waiting_out_its_plan(api, monkeypatch):
    from backend.tests.helpers.bot_contact import bot

    bot(api, "boss", "Manager", reports_to="human:ana")
    bot(api, "analyst", "Analyst", reports_to="boss")
    store = api.app.state.store
    with store.transaction() as c:
        analyst, boss = H.resolve_bot(c, "analyst")["id"], H.resolve_bot(c, "boss")["id"]
        updates.build_queue(c, "2026-09-29")
        c.execute("UPDATE update_queue SET state='skipped' WHERE bot NOT IN (?,?)", (analyst, boss))
        assert row(c, analyst)["rank"] < row(c, boss)["rank"], "the deeper report is asked first"
    cooling(monkeypatch, analyst)
    with store.transaction() as c:
        assert updates.dispatch(c, MORNING, build=False) == boss, "never stalled: it writes with what is in"
        assert row(c, analyst)["state"] == "queued"


def test_a_manager_does_not_wait_on_a_report_whose_sent_request_waits_out_its_plan(api):
    store = api.app.state.store
    analyst, boss = "ops", "cpo"
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to=? WHERE bot=?", (boss, analyst))
    with store.transaction() as c:
        updates.build_queue(c, "2026-09-29")
        c.execute("UPDATE update_queue SET state='skipped' WHERE bot NOT IN (?,?)", (analyst, boss))
        assert updates.dispatch(c, MORNING, build=False) == analyst, "the report is asked first"
        job = c.execute("SELECT id FROM jobs WHERE bot_id=? ORDER BY rowid DESC LIMIT 1", (analyst,)).fetchone()[0]
        c.execute(
            "UPDATE jobs SET held=0,released=? WHERE id=?",
            (json.dumps({"warm": True, "waited": 0, "at": H.now()}), job),
        )
        assert updates.dispatch(c, MORNING, build=False) is None, "a request out and running holds the queue"
        observed(c, analyst, "payer_wait", {"plan": "Claude", "until": "2026-09-29T18:00:00Z"}, job=job)
        assert updates.dispatch(c, MORNING, build=False) == boss, "its plan's wait may last all day: the manager writes"
        assert row(c, analyst)["state"] == "sent"


def test_saved_label_names_a_usage_limit_or_a_paid_by_wait(api, monkeypatch):
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    settings = api.app.state.store.settings
    own, other = {"id": "j-own"}, {"id": "j-other"}
    generic = "Saved — waiting: " + wait_reasons.say("payer_wait")[0]
    with api.app.state.store.transaction() as c:
        label, _ = views.queued_label(c, "ops", views.machine(c, "ops"), settings)
        assert label == "Saved — queued"
        observed(c, "ops", "payer_wait", {"plan": "Claude", "until": "2026-09-29T18:00:00Z"}, job="j-own")
        label, _ = views.queued_label(c, "ops", views.machine(c, "ops"), settings, job=own)
        assert label.startswith("Saved — waiting: It hit its Claude usage limit (resets "), label
        # The refused job can be other, private work of the same bot: its plan and reset stay on its own label. A queued
        # job nothing holds never takes that wait as its own; new work, with no job to ask about, may meet it.
        for job, said in ((other, "Saved — queued"), (None, generic)):
            label, _ = views.queued_label(c, "ops", views.machine(c, "ops"), settings, job=job)
            assert label == said and "Claude" not in label, label
        observed(c, "ops", "payer_wait", job="j-own")
        label, _ = views.queued_label(c, "ops", views.machine(c, "ops"), settings, job=own)
        assert label == generic
        c.execute("DELETE FROM registry_metadata WHERE key=?", (queue_refusals.KEY + "ops",))
    cooling(monkeypatch, "ops")
    with api.app.state.store.read() as c:
        label, _ = views.queued_label(c, "ops", views.machine(c, "ops"), settings)
        assert label == "Saved — waiting: " + COOLING


def test_a_post_before_its_waiting_request_runs_calls_that_wake_off(api):
    """A request waiting for a warm session, and the bot posts on its own meanwhile: the request settles as posted and
    its job is canceled, so a stale wake cannot ask for the update again."""
    store = api.app.state.store
    with store.transaction() as c:
        first = updates.dispatch(c, MORNING)
        job = c.execute("SELECT id, state FROM jobs WHERE bot_id=? ORDER BY rowid DESC LIMIT 1", (first,)).fetchone()
        assert job["state"] == "queued"
        updates.post(c, first, "- Posted from another run", day=row(c, first)["day"])
        updates.dispatch(c, MORNING, build=False)
        assert row(c, first)["state"] == "posted"
        assert c.execute("SELECT state FROM jobs WHERE id=?", (job["id"],)).fetchone()[0] == "canceled"


def test_asking_again_calls_off_the_earlier_requests_waiting_wake(api):
    store = api.app.state.store
    with store.transaction() as c:
        first = updates.dispatch(c, MORNING)
        job = c.execute("SELECT id FROM jobs WHERE bot_id=? ORDER BY rowid DESC LIMIT 1", (first,)).fetchone()[0]
        updates.redo(c, updates.today(MORNING), [first])
        assert c.execute("SELECT state FROM jobs WHERE id=?", (job,)).fetchone()[0] == "canceled"
