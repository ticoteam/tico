"""Wave 39E: a webhook event about a task reads that task once and never its tags, and a round of recover or replay reads
its tasks and its owner together and writes its rows together. Who hears of what stays the same."""

import contextlib
import json

import pytest

from backend import hubdb as H
from backend import webhooks as W
from backend.auth import Identity
from backend.tests.helpers.tasks_board import api, get  # noqa: F401
from backend.tests.helpers.webhooks import make, net, run, sends  # noqa: F401

PRIYA = Identity("human:priya", "human", "priya@acme.example")
TAG_READ = H.TASK_TAGS_SQL.partition("%s")[0]
TASK_READS = (H.TASK_SQL.partition("=")[0], H.TASK_ROW_SQL.partition("=")[0])  # one task, or several with IN


def count(seen, *starts):
    return sum(sql.startswith(starts) for sql in seen)


def task_reads(seen):
    """(statements that read whole tasks, statements that read tags)"""
    return count(seen, *TASK_READS), count(seen, TAG_READ)


@contextlib.contextmanager
def watched(opened):
    """The connection `opened` lends and the statements run on it in the block."""
    seen = []
    with opened as c:
        c.set_trace_callback(seen.append)
        try:
            yield c, seen
        finally:
            c.set_trace_callback(None)


@pytest.fixture
def world(api, net):
    """Three tasks Priya reads and three private ones she may not, alternating, then her endpoint: it hears of none of
    them being made."""
    with api.app.state.store.transaction() as c:
        tasks = [
            H.task_create(c, "human:ben", f"Plan launch {n}", "Details.", "bot:cpo", private=bool(n % 2), lint=False)
            for n in range(6)
        ]
    hook = make(api, events=["task.*", "custom.*"], token="priya-test", filter={"bots": ["cpo"]})
    return api.app.state.store, hook["id"], [t["id"] for t in tasks]


@pytest.mark.parametrize("name", ["task.created", "custom.note"])
def test_an_event_about_a_task_reads_it_once_without_tags_and_reaches_only_its_readers(world, name):
    store, _, tasks = world
    data = {"n": 1}
    for task_id, readable in ((tasks[0], True), (tasks[1], False)):
        with watched(store.transaction()) as (c, seen):
            assert W.view_for(c, PRIYA.actor, name, task_id, data, {}) == (data if readable else None)
            assert task_reads(seen) == (1, 0)
        with watched(store.read()) as (c, seen):  # as a delivery checks it, outside a transaction
            assert W.view_for(c, PRIYA.actor, name, task_id, data, {}) == (data if readable else None)
            assert task_reads(seen)[1] == 0 and c.in_transaction
        with watched(store.transaction()) as (c, seen):  # the endpoint's filter and its owner's view share the read
            assert W.publish(c, name, task_id, data, H.TICO_ACTOR) == int(readable)
            assert task_reads(seen) == (1, 0)
    with store.transaction() as c:
        assert W.view_for(c, PRIYA.actor, name, "no-such-task", data, {}) == (None if name == "task.created" else data)


def test_a_filters_facts_come_from_the_subject_or_the_item_without_tags(world):
    store, _, tasks = world
    with watched(store.transaction()) as (c, seen):
        by_subject = W._facts(c, "task.created", tasks[0], None, "human:ana")
        by_item = W._facts(c, "custom.note", "s1", {"item": {"task": tasks[0]}}, "bot:ops")
        assert W._facts(c, "custom.note", "s1", {"item": "a note"}, "human:ana") == {}
        assert W._facts(c, "bot.updated", "ops", {}, "human:ana") == {"bots": {"bot:ops"}}
        assert task_reads(seen)[1] == 0
        about = {"owner_id": "bot:cpo", "pipeline": H.task(c, tasks[0])["pipeline_id"]}
    assert by_subject == {"bots": {"bot:cpo"}, **about}
    assert by_item == {"bots": {"bot:cpo", "bot:ops"}, **about}


def test_recover_settles_a_round_in_one_write_per_outcome_and_sends_in_order(api, net, world):
    store, hook_id, tasks = world
    with store.transaction() as c:
        hook = c.execute("SELECT * FROM webhooks WHERE id=?", (hook_id,)).fetchone()
        for n, task_id in enumerate(tasks):
            W._queue(c, hook, f"we_{n}", "custom.note", task_id, {"n": n})
        c.execute("UPDATE webhook_sends SET state='failed', attempts=8, last_error='HTTP 500'")
        ids = {r["subject"]: r["id"] for r in c.execute("SELECT id, subject FROM webhook_sends")}
    with watched(store.transaction()) as (c, seen):
        done = W.recover_failed(c, PRIYA, hook_id, "2020-01-01")
        # Each text once: the trace repeats a statement for every row its table's state trigger checks.
        assert len({sql for sql in seen if sql.startswith("UPDATE webhook_sends")}) == 2
        assert count(seen, "SELECT * FROM humans WHERE id=") == 1
        assert task_reads(seen) == (1, 0)
    assert (done["recovered"], done["more"]) == (3, False)
    rows = sends(api, hook_id)
    assert {r["subject"]: r["id"] for r in rows} == ids
    assert {r["subject"]: (r["state"], r["attempts"], r["last_error"]) for r in rows} == {
        task_id: ("canceled", 8, W.GONE) if n % 2 else ("ready", 0, "") for n, task_id in enumerate(tasks)
    }
    assert run(api, net) == 3
    assert [json.loads(r.content)["data"]["n"] for r in net.seen] == [0, 2, 4]


def test_replay_reads_a_rounds_tasks_together_and_queues_what_the_owner_may_read(api, world):
    store, hook_id, tasks = world
    with store.transaction() as c:
        for n, task_id in enumerate(tasks):
            W._event_row(c, f"we_{n}", "custom.note", task_id, {"n": n}, H.TICO_ACTOR)
        W._event_row(c, "we_item", "custom.note", "s1", {"item": {"task": tasks[0]}}, H.TICO_ACTOR)
    with watched(store.transaction()) as (c, seen):
        done = W.replay_missing(c, PRIYA, hook_id, "2020-01-01")
        assert count(seen, "SELECT * FROM humans WHERE id=") == 1
        assert task_reads(seen) == (1, 0)
    assert (done["checked"], done["queued"], done["more"]) == (7, 4, False)
    assert {r["event_id"]: (r["subject"], r["state"], json.loads(r["body"])["data"]) for r in sends(api, hook_id)} == {
        **{f"we_{n}": (tasks[n], "ready", {"n": n}) for n in (0, 2, 4)},
        "we_item": ("s1", "ready", {"item": {"task": tasks[0]}}),
    }


def test_each_read_of_an_endpoint_and_its_log_is_one_snapshot(api, world, monkeypatch):
    store, hook_id, tasks = world
    with store.transaction() as c:
        W.publish(c, "custom.note", tasks[0], {"n": 0}, H.TICO_ACTOR)
    send_id = sends(api, hook_id)[0]["id"]
    snapshot, seen = store.read_transaction, []

    @contextlib.contextmanager
    def read_transaction():
        with watched(snapshot()) as (c, ran):
            yield c
        seen.extend(ran)

    monkeypatch.setattr(store, "read_transaction", read_transaction)

    def read(path):
        seen.clear()
        answer = get(api, "webhooks" + path, token="priya-test")
        assert any("FROM webhooks" in sql for sql in seen)
        return answer

    [listed] = read("")["items"]
    assert (listed["id"], listed["last_7_days"]["pending"]) == (hook_id, 1)
    shown = read(f"/{hook_id}")
    assert shown["webhook"] == listed and shown["recent_attempts"] == []
    assert [s["id"] for s in read(f"/{hook_id}/sends")["items"]] == [send_id]
    one = read(f"/{hook_id}/sends/{send_id}")["send"]
    assert (one["id"], one["attempt_log"]) == (send_id, [])
