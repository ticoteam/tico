"""The Update step (backend/maintenance_steps/update.py) and the update shape it asks for: every due author is asked,
work or not, in one update request each; the taskless main-lane request,
private tasks kept out of the request, deepest-first order among the due bots, the wake limiter (a refused bot stays
queued), any plain update posting with only empty or huge ones refused, one kind every day, and what a turn reports
back."""

import importlib.util
import io
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from backend import execution, maintenance, maintenance_limits, updates
from backend import models as M
from backend import run_triggers as RT
from backend.maintenance_steps import update as step
from backend.scheduler import Scheduler
from backend.store import H
from clients.judge import gateway_writer, llm_writer
from backend.tests.helpers.api import post  # noqa: F401
from backend.tests.helpers.bot_contact import bot

TUESDAY = datetime(2026, 9, 29, 13, 0, tzinfo=timezone.utc)  # Tuesday 06:00 Pacific
DAY = "2026-09-29"


def ctx(api, now):
    """PR1's ctx: `settings` is the step's own row, the app's settings are on the store, and `now` is an H.now() string."""
    stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    return {
        "run_id": "run-test",
        "window_start": "",
        "window_end": "",
        "now": stamp,
        "cap": 0.0,
        "settings": {"key": "update", "enabled": 1, "frequency": "day"},
        "store": api.app.state.store,
        "auth": None,
    }


def run_step(api, now=TUESDAY):
    """PR1's runner holds a read connection around the step, and the step writes on its own transaction: so no
    transaction is open when this runs."""
    with api.app.state.store.read() as c:
        return step.run(c, ctx(api, now))


def bid(c, slug):
    return H.resolve_bot(c, slug)["id"]


def states(c, day=DAY):
    return {r["bot"]: r["state"] for r in c.execute("SELECT bot, state FROM update_queue WHERE day=?", (day,))}


def turn(c, bot_id, writes=1, at=None, state="completed"):
    """A bot's settled turn (an `attempts` row), settled the way turn_finish settles one: did_nothing comes from its writes."""
    turn_id = H.new_id()
    c.execute(
        "INSERT INTO attempts(id,bot_id,created_at,state,writes) VALUES(?,?,?,?,?)",
        (turn_id, bot_id, at or H.now(), state, writes),
    )
    c.execute(f"UPDATE attempts SET settled_at=?,exit='ok',{RT.SETTLE_SQL} WHERE id=?", (H.now(), turn_id))
    return turn_id


def test_the_scheduler_only_pumps_maintenances_cycle_and_completes_its_original_step(api, monkeypatch):
    store = api.app.state.store
    now = ctx(api, TUESDAY)["now"]
    monkeypatch.setattr(H, "now", lambda: now)
    monkeypatch.setattr(updates, "writer_for", lambda *args: None)
    with store.transaction() as c:
        maintenance.save_settings(c, "human:ana", paused=True)
        ops = bid(c, "ops")
        turn(c, ops)
    scheduler = Scheduler(store, api.app.state.execution)
    assert not scheduler.tick(TUESDAY)["failures"]
    with store.read() as c:
        assert not c.execute("SELECT 1 FROM update_queue").fetchone(), "05:00 no longer starts a cycle on its own"
    run, started = maintenance.run_now(store, api.app.state.auth, "human:ana", step="update", wait=True)
    assert started and run["steps"][0]["status"] == "pending", run
    with store.transaction() as c:
        assert states(c)[ops] == "queued", "the step builds; the scheduler sends"
        c.execute("UPDATE update_queue SET state='skipped' WHERE day=? AND bot<>?", (DAY, ops))  # only ops goes out
        assert c.execute("SELECT cursor_at FROM maintenance_steps WHERE key='update'").fetchone()[0] is None
        queued = c.execute("SELECT count(*) FROM update_queue").fetchone()[0]
    assert not scheduler.tick(TUESDAY)["failures"]
    with store.transaction() as c:
        assert states(c)[ops] == "sent"
        assert (
            c.execute("SELECT status FROM maintenance_run_steps WHERE maintenance_run_id=?", (run["id"],)).fetchone()[0]
            == "pending"
        )
        updates.post(c, ops, "- Shipped the pricing page", day=DAY)
    assert not scheduler.tick(TUESDAY)["failures"]
    done = maintenance.get_run(store, run["id"])
    assert done["steps"][0]["status"] == "ran" and done["steps"][0]["finished_at"], done
    assert done["steps"][0]["details"]["open"] == 0 and done["steps"][0]["found"] >= 1
    assert not scheduler.tick(TUESDAY)["failures"]
    with store.read() as c:
        assert c.execute("SELECT cursor_at FROM maintenance_steps WHERE key='update'").fetchone()[0] == now
        assert c.execute("SELECT count(*) FROM update_queue").fetchone()[0] == queued, (
            "the pump never rebuilds the cycle"
        )
        assert (
            c.execute(
                "SELECT count(*) FROM events WHERE action=? AND target=?", (maintenance_limits.BOT_ACTION, ops)
            ).fetchone()[0]
            == 1
        )


def test_the_end_of_run_completes_a_cycle_that_drained_after_the_step_returned(api, monkeypatch):
    store = api.app.state.store
    now = ctx(api, TUESDAY)["now"]
    monkeypatch.setattr(H, "now", lambda: now)
    monkeypatch.setattr(updates, "writer_for", lambda *args: None)
    with store.transaction() as c:
        turn(c, bid(c, "ops"))

    def drained(c, context):
        result = step.run(c, context)
        assert result["status"] == "pending"
        with store.transaction() as tx:
            tx.execute("UPDATE update_queue SET state='missed', done_at=? WHERE day=? AND state='queued'", (now, DAY))
        return result

    monkeypatch.setitem(maintenance.LIVE, "update", drained)
    run, _ = maintenance.run_now(store, api.app.state.auth, "human:ana", step="update", wait=True)
    assert run["steps"][0]["status"] == "ran" and run["steps"][0]["details"]["open"] == 0, run
    with store.read() as c:
        assert c.execute("SELECT cursor_at FROM maintenance_steps WHERE key='update'").fetchone()[0] == now


def test_an_ask_that_completes_without_an_update_is_asked_again(api):
    store = api.app.state.store
    with store.transaction() as c:
        turn(c, bid(c, "ops"))
    run_step(api)
    with store.transaction() as c:
        ops = bid(c, "ops")
        row = c.execute("SELECT * FROM update_queue WHERE bot=? AND day=?", (ops, DAY)).fetchone()
        assert row["delivery_only"] == 0
        message = updates.send_request(c, row)
        c.execute(
            "INSERT OR REPLACE INTO jobs(id,message_id,bot_id,state,created_at) VALUES(?,?,?,'completed',?)",
            (H.new_id(), message["id"], ops, H.now()),
        )
        sent = c.execute("SELECT * FROM update_queue WHERE id=?", (row["id"],)).fetchone()
        assert updates.settle_sent(c, dict(sent)) is False
        assert (
            c.execute("SELECT state FROM update_queue WHERE id=?", (row["id"],)).fetchone()["state"]
            != "delivered_without_update"
        )


def test_private_tasks_stay_out_of_the_request_and_shared_ones_go_in(api):
    post(api, "tasks", {"owner": "bot:ops", "title": "Ship the pricing page", "body": "x"})
    post(api, "tasks", {"owner": "bot:ops", "title": "Secret raise plan", "body": "x", "private": True})
    store = api.app.state.store
    with store.transaction() as c:
        text = updates.request_text(c, bid(c, "ops"), DAY)
    assert "Ship the pricing page" in text
    assert "Secret raise plan" not in text


def test_a_bot_the_limiter_refuses_stays_queued_for_the_next_pass_and_each_request_is_recorded_once(api, monkeypatch):
    bot(api, "held", "Held")
    store = api.app.state.store
    with store.transaction() as c:
        turn(c, bid(c, "held"))
        turn(c, bid(c, "ops"))
    run_step(api)
    refused, recorded = set(), []
    monkeypatch.setattr(maintenance_limits, "allow", lambda c, bot_id, task_id=None: bot_id not in refused)
    monkeypatch.setattr(maintenance_limits, "record", lambda c, bot_id, task_ids=(): recorded.append(bot_id))
    with store.transaction() as c:
        held, ops = bid(c, "held"), bid(c, "ops")
        c.execute("UPDATE update_queue SET state='skipped' WHERE day=? AND bot NOT IN (?,?)", (DAY, held, ops))
        refused.add(held)
        assert updates.dispatch(c, TUESDAY, build=False) == ops, "the refused bot is passed over on this pass"
        assert states(c)[held] == "queued", "a refused request is not missed: it stays queued"
        assert recorded == [ops], "one update request is one wake"
        c.execute("UPDATE update_queue SET state='posted' WHERE bot=? AND day=?", (ops, DAY))
        refused.clear()
        assert updates.dispatch(c, TUESDAY, build=False) == held, "the next pass asks the held bot"
        assert recorded == [ops, held]


@pytest.mark.parametrize("limit", ["bot", "fleet"])
def test_update_honors_the_shared_wake_ledger_and_records_the_request(api, monkeypatch, limit):
    store = api.app.state.store
    now = ctx(api, TUESDAY)["now"]
    monkeypatch.setattr(H, "now", lambda: now)
    with store.transaction() as c:
        ops = bid(c, "ops")
        turn(c, ops)
    run_step(api)
    with store.transaction() as c:
        c.execute("UPDATE update_queue SET state='skipped' WHERE day=? AND bot<>?", (DAY, ops))  # only ops goes out
        for bot_id in [ops] if limit == "bot" else [f"fleet-{n}" for n in range(maintenance_limits.WAKES_PER_HOUR)]:
            maintenance_limits.record(c, bot_id)
        assert updates.dispatch(c, TUESDAY, build=False) is None
        assert states(c)[ops] == "queued", "a capped wake is left for the next pass"
    monkeypatch.setattr(H, "now", lambda: H.shift(now, minutes=61))
    with store.transaction() as c:
        assert updates.dispatch(c, TUESDAY, build=False) == ops
        assert (
            c.execute(
                "SELECT count(*) FROM events WHERE action=? AND target=? AND created_at>?",
                (maintenance_limits.BOT_ACTION, ops, now),
            ).fetchone()[0]
            == 1
        )
        assert not maintenance_limits.allow(c, ops), "the request consumed its shared wake allowance"


def test_an_update_in_any_plain_shape_posts_and_only_an_empty_or_huge_one_is_refused(api):
    """The three-bullet shape is asked for in the request, never refused at the door: five bullets, a heading, a line
    that is not a bullet and a hash all post, with no warning. An empty post or one past MAX_CHARS is refused."""
    store = api.app.state.store
    with store.transaction() as c:
        ops = bid(c, "ops")
        body = "Done:\n- one\n- two\n- three\n- four\n- five\nPushed a7cf7af to the release branch."
        posted = updates.post(c, ops, body)
        assert posted["body"] == body and "warning" not in posted
        for bad in ("  \n ", "- " + "x" * updates.MAX_CHARS):
            with pytest.raises(H.Refused) as refused:
                updates.post(c, ops, bad)
            assert refused.value.rule == "lint"


def test_the_api_model_bounds_what_a_turn_reports(api):
    ok = M.UpdatePost(body="- a", learnings_saved=15, suggestions_seen=["x"], delivery_batch_id="batch-1")
    assert ok.learnings_saved == 15
    with pytest.raises(Exception):
        M.UpdatePost(body="- a", learnings_saved=16)


def test_the_step_is_pending_while_a_request_is_queued_or_out_and_ran_once_the_cycle_is_done(api):
    store = api.app.state.store
    with store.transaction() as c:
        ops = bid(c, "ops")
        turn(c, ops)
    assert run_step(api)["status"] == "pending"
    with store.transaction() as c:
        assert states(c)[ops] == "queued" and not updates.cycle_done(c, DAY)
        c.execute("UPDATE update_queue SET state='sent', sent_at=? WHERE day=? AND bot=?", (H.now(), DAY, ops))
        assert not updates.cycle_done(c, DAY), "a request that is out is not done"
    assert run_step(api)["status"] == "pending"
    with store.transaction() as c:
        # Each request was answered: a bot asked is fresh again for its cadence, so the next pass queues none of them.
        now = H.now()
        c.execute(
            "UPDATE update_queue SET state='posted', sent_at=coalesce(sent_at,?), done_at=? WHERE day=?",
            (now, now, DAY),
        )
        assert updates.cycle_done(c, DAY)
    result = run_step(api)
    assert result["status"] == "ran" and result["details"]["open"] == 0
    with store.read() as c:
        assert {r["run_id"] for r in c.execute("SELECT run_id FROM update_queue WHERE day=?", (DAY,))} == {"run-test"}


def fake_answer(body, seen):
    """An opener that records each request and answers with `body`, the JSON a provider sends."""

    def opener(request, timeout=None):
        seen.append(request)
        return io.BytesIO(json.dumps(body).encode())

    return opener


WRITER_ANSWERS = {
    "openai": {
        "choices": [{"message": {"content": '{"body": "- Shipped"}'}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    },
    "anthropic": {
        "content": [{"type": "text", "text": '{"body": "- Shipped"}'}],
        "usage": {"input_tokens": 10, "output_tokens": 5},
    },
    "google": {
        "candidates": [{"content": {"parts": [{"text": '{"body": "- Shipped"}'}]}}],
        "usageMetadata": {"promptTokenCount": 10},
    },
}
OUTPUT_CAP = {
    "openai": lambda b: b["max_completion_tokens"],
    "anthropic": lambda b: b["max_tokens"],
    "google": lambda b: b["generationConfig"]["maxOutputTokens"],
}


@pytest.mark.parametrize("provider", sorted(WRITER_ANSWERS))
def test_every_provider_writer_caps_the_answer_at_the_output_limit(provider):
    seen = []
    write = llm_writer(provider, "key", "acme-model", opener=fake_answer(WRITER_ANSWERS[provider], seen))
    assert write("system", "user") == {"body": "- Shipped"}
    assert OUTPUT_CAP[provider](json.loads(seen[0].data)) == 4096
