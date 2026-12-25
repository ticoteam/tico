"""The Decide readout reads one Monitor's calls from an index of their own and adds the spend rows up in SQL, with the
answer the rows gave when each was read; a bot's asks are read once unless one of them was refused."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from backend import ask_quality
from backend.config import Settings
from backend.decide_readout import OTHER_LABELS, readout
from backend.store import H, Store
from backend.tests.helpers import engine as X
from backend.tests.helpers.tasks_board import api  # noqa: F401

NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)
STEP = 10  # SQLite calls the progress handler once every this many virtual machine steps


def stamp(t):
    return t.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


@pytest.fixture
def store(tmp_path):
    s = Store(Settings(db_path=tmp_path / "hub.sqlite"))
    s.initialize()
    return s


def add(store, rows, days_ago=1):
    """(action, target, detail as stored) audit rows, `days_ago` before NOW."""
    with store.transaction() as c:
        c.executemany(
            "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,'system:tico',?,?,?)",
            [(H.new_id(), stamp(NOW - timedelta(days=days_ago)), *row) for row in rows],
        )


def call(monitor=None, **extra):
    detail = {"label": "support-triage@1", "model": "jev-1.14", "cost_usd": 0.5, **extra}
    return "judge.call", "support-triage@1", json.dumps({**detail, "monitor_id": monitor} if monitor else detail)


def read(store, monitor_id=None):
    """(the readout, the virtual machine steps it took)."""
    ticks = []
    with store.read() as c:
        c.set_progress_handler(lambda: ticks.append(1), STEP)
        try:
            return readout(c, store.settings, at=NOW, monitor_id=monitor_id), len(ticks) * STEP
        finally:
            c.set_progress_handler(None, 0)


def test_one_monitors_readout_counts_its_calls_alone_for_work_the_others_do_not_add_to(store):
    add(store, [call("mine"), call("mine", error="unavailable"), call("mine", preview=True), call("other"), call()])
    add(store, [call("mine")], days_ago=8)
    before, steps = read(store, "mine")
    assert before["monitors"] == [{"monitor_id": "mine", "calls": 3, "failed": 1, "previews": 1, "cost_usd": 1.5}]
    [row] = before["sets"]
    assert (row["set"], row["calls"], row["jev"], row["failed"]) == ("support-triage", 3, 2, {"unavailable": 1})
    assert row["cost_usd"] == 1.5
    assert read(store, "nobody")[0]["sets"] == []

    spend = ("judge.spend", "support-triage@1", json.dumps({"label": "support-triage@1", "cost_usd": 0.5}))
    add(store, [call("other"), call(), spend] * 500)
    read(store, "mine")  # takes the new spend into the month's running total, once (judge.spent_this_month)
    after, more = read(store, "mine")
    assert (after["sets"], after["monitors"]) == (before["sets"], before["monitors"])
    assert more < steps + 1500, "fewer steps than rows added: none of them is read"


def test_spend_added_up_in_sql_keeps_each_rows_label_and_cost(store):
    def spend(detail, action="judge.spend", target="support-triage@1"):
        return action, target, detail if detail is None or isinstance(detail, str) else json.dumps(detail)

    add(
        store,
        [
            spend({"label": "support-triage@1", "cost_usd": 1}),
            spend({"label": "support-triage@2", "cost_usd": 0.25, "price": "ceiling"}, target="elsewhere"),
            spend({"label": "", "cost_usd": 0.5}),  # no label of its own: the target's
            spend({"label": None, "cost_usd": 0.125, "price": "listed"}),
            spend({"cost_usd": 2}, action="rules.spend"),
            spend({"cost_usd": True, "price": "ceiling"}),  # not a number: counted, no cost
            spend({"cost_usd": "9"}),
            spend([{"cost_usd": 9}]),
            spend(None),
            spend("{not json", action="rules.spend"),
            spend({"label": "Dana's papers", "cost_usd": 4}),
            spend({"label": 7, "cost_usd": 8}),
        ],
    )
    add(store, [spend({"cost_usd": 100})], days_ago=8)
    add(store, [spend({"cost_usd": 100})], days_ago=0)  # the window ends before its `to`
    out, _ = read(store)
    assert [(r["set"], r["calls"], r["cost_usd"], r["ceiling_priced"]) for r in out["sets"]] == [
        ("support-triage", 0, 3.875, 2),
        (OTHER_LABELS, 0, 12.0, 0),
    ]


def test_a_bots_asks_are_read_again_past_the_window_only_after_a_refusal(api):  # noqa: F811
    start, end = NOW - timedelta(days=7), NOW

    def ask(c, n, at):
        task = H.task_create(c, "bot:ops", f"Pricing step {n}", "", "bot:ops", lint=False)["id"]
        shows = X.shown(c, f"Pricing step {n}", bot="ops")
        asked = X.ok_ask(c, task, "bot:ops", "human:ben", f"OK the pricing page for step {n}?", shows=shows)
        c.execute("UPDATE requirements SET created_at=? WHERE id=?", (stamp(at), asked["requirement_id"]))

    def quality():
        seen = []
        with api.app.state.store.read() as c:
            c.set_trace_callback(seen.append)
            try:
                [row] = ask_quality.per_bot(c, stamp(start), stamp(end))
            finally:
                c.set_trace_callback(None)
        return (row["asks"], row["refused"], row["stuck"]), sum("SELECT added_by_id" in sql for sql in seen)

    with api.app.state.store.transaction() as c:
        ask(c, 1, end - timedelta(days=3))
        ask(c, 2, end)  # outside the window, a day after the refusal below
    assert quality() == ((1, 0, 0), 1)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO refusals(id,actor,rule,created_at) VALUES(?,'bot:ops','task_rule',?)",
            (H.new_id(), stamp(end - timedelta(days=1))),
        )
    assert quality() == ((1, 1, 0), 2)
