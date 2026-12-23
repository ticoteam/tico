"""A checkpoint asks only its own relations' tasks what changed during the turn, and a history-read sweep reads and
writes a batch of rows once, not once per row; what each decides and leaves behind stays the same. Synthetic rows only."""

import types

import pytest

from backend import read_deps, wake_rules
from backend import task_privacy as privacy
from backend.store import H, encode
from backend.tests.helpers.api import setup_attempt

BEFORE, STARTED, DURING = "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z", "2026-01-01T02:00:00Z"
ROOM = "w41b-room"


def traced(c, call):
    """(what `call` answers, the statements it ran)"""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        return call(), seen
    finally:
        c.set_trace_callback(None)


def ran(seen, text):
    return sum(text in s for s in seen)


# The state stored with a checkpoint


@pytest.fixture
def c(api):
    with api.app.state.store.transaction() as conn:
        for tid in ("mine", "after-mine", "before-mine", "unrelated"):
            conn.execute(
                "INSERT INTO tasks(id,title,requester_id,owner_id,created_at,updated_at) "
                "VALUES(?,'Synthetic','human:ana','bot:ops',?,?)",
                (tid, BEFORE, BEFORE),
            )
        yield conn


def relate(c, from_task, to_task):
    c.execute(
        "INSERT INTO task_relations(from_task,to_task,kind,created_at) VALUES(?,?,'follow_up',?)",
        (from_task, to_task, BEFORE),
    )


def changed(c, tid, actor, at):
    c.execute(
        "INSERT INTO history_events(id,subject_type,subject_id,actor_id,kind,created_at) VALUES(?,'task',?,?,'edit',?)",
        (H.new_id(), tid, actor, at),
    )


def settled_state(c):
    return wake_rules.settled_state(c, H.task(c, "mine"), "ops", STARTED, "this-run")


def test_a_task_with_no_relations_asks_no_other_tasks_history(c):
    changed(c, "unrelated", "human:ana", DURING)
    state, seen = traced(c, lambda: settled_state(c))
    assert state and state == wake_rules.state_of(c, H.task(c, "mine"))
    assert ran(seen, "SELECT 1 FROM history_events") == 1, seen


@pytest.mark.parametrize("other", ["after-mine", "before-mine"])
def test_someone_elses_change_to_a_related_task_during_the_turn_leaves_no_state(c, other):
    relate(c, "mine", "after-mine")
    relate(c, "before-mine", "mine")
    changed(c, other, "bot:ops", DURING)  # the bot's own write: it knows
    changed(c, other, "human:ana", BEFORE)
    changed(c, other, "human:ana", STARTED)
    changed(c, "unrelated", "human:ana", DURING)
    state, seen = traced(c, lambda: settled_state(c))
    assert state and state == wake_rules.state_of(c, H.task(c, "mine"))
    assert ran(seen, "SELECT 1 FROM history_events") == 2, seen  # its own, and both sides' together
    changed(c, other, "human:ana", DURING)
    assert settled_state(c) is None


@pytest.mark.parametrize(
    "state, finished, kept",
    [
        ("completed", BEFORE, True),
        ("completed", DURING, False),
        ("completed", STARTED, False),
        ("running", None, False),
    ],
)
def test_another_run_of_the_bot_leaves_no_state_only_when_it_overlapped(c, state, finished, kept):
    add = "INSERT INTO attempts(id,lane,bot_id,state,finished_at,created_at) VALUES(?1,?1,'ops',?2,?3,?4)"
    c.execute(add, ("this-run", "running", None, STARTED))  # the run itself never counts
    c.execute(add, ("other-run", state, finished, BEFORE))
    assert bool(settled_state(c)) is kept


def test_the_overlap_check_never_reads_all_of_the_bots_runs(c):
    _, seen = traced(c, lambda: settled_state(c))
    sql = next(s for s in seen if "FROM attempts" in s)
    plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql)]
    searches = [step for step in plan if "attempts" in step]
    assert len(searches) == 2 and all(("state=" in s or "lane" in s or "finished_at>" in s) for s in searches), plan


# The history-read sweep


def say(c, mid, refs=None, reply=None):
    c.execute(
        "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,created_at,refs,in_reply_to) "
        "VALUES(?,?,'human:ana','bot:ops','say','Synthetic',?,?,?)",
        (mid, ROOM, H.now(), encode(refs or {}), reply),
    )


@pytest.fixture
def queued(api):
    """(store, keys): settled rows queued again, some since changed or deleted, and a row never walked."""
    _, _, attempt = setup_attempt(api)
    store, aid = api.app.state.store, attempt["id"]
    with store.transaction() as c:
        c.execute(
            "INSERT INTO conversations(id,kind,participants,created_at) VALUES(?,'chat',?,?)",
            (ROOM, encode(["human:ana", "bot:ops"]), H.now()),
        )
        c.execute("INSERT INTO attempts(id,bot_id,created_at) VALUES('gone-run','ops',?)", (H.now(),))
        say(c, "plain")
        say(c, "reply", {"turn_id": aid})
        say(c, "names-file", {sorted(privacy.PAGE_MESSAGE_KEYS)[0]: "synthetic-file"})
        say(c, "gone")
    with store.read() as c:
        read_deps.sweep(c)
    keys = ["m:plain", "a:" + aid, "m:gone", "m:reply", "m:plain", "a:gone-run", "m:names-file", "m:new"]
    with store.transaction() as c:
        c.execute("UPDATE messages SET in_reply_to='names-file' WHERE id='plain'")
        c.execute("DELETE FROM messages WHERE id='gone'")
        c.execute("DELETE FROM attempts WHERE id='gone-run'")
        say(c, "new", {"task": "no-such-task"}, "reply")
        # As if no trigger had cleaned up after the deleted rows, so the write has to.
        for key in ("m:gone", "a:gone-run"):
            c.execute("INSERT OR IGNORE INTO read_index VALUES(?)", (key,))
            c.execute("INSERT OR IGNORE INTO read_deps VALUES('c:left-over',?)", (key,))
        c.executemany("INSERT OR IGNORE INTO read_dirty VALUES(?)", [(key,) for key in keys])
    return store, keys


def left(c, keys):
    """What the three tables hold of `keys`."""
    marks = ",".join("?" * len(keys))
    return {
        table: {tuple(r) for r in c.execute(f"SELECT {columns} FROM {table} WHERE key IN ({marks})", keys)}
        for table, columns in (("read_deps", "key,dep"), ("read_index", "key"), ("read_dirty", "key"))
    }


def one_by_one(store, keys):
    """What settling each key in a write of its own leaves, undone again."""
    with store.read() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            for key in keys:
                read_deps.settle(c, [key])
            return left(c, keys)
        finally:
            c.execute("ROLLBACK")


def test_a_batch_is_read_and_written_once_and_leaves_what_settling_each_row_does(queued, monkeypatch):
    store, keys = queued
    monkeypatch.setattr(read_deps, "HOLD_MS", 60_000)
    expected = one_by_one(store, keys)
    with store.read() as c:
        count, seen = traced(c, lambda: read_deps._settle_some(c, keys))
        found = left(c, keys)
    assert count == len(keys)  # places in `keys`, the repeated one included
    assert found == expected
    assert found["read_dirty"] == set()
    kept = {key for key, _ in found["read_deps"]}
    assert not kept & {"m:gone", "a:gone-run"} and {"m:plain", "m:new", keys[1]} <= kept
    assert ("m:reply",) in found["read_index"] and ("m:plain",) not in found["read_index"]
    for once in (
        "SELECT id,conversation_id,refs,in_reply_to FROM messages WHERE id IN",
        "SELECT id FROM attempts WHERE id IN",
        "SELECT key,dep FROM read_deps WHERE key IN",
        "DELETE FROM read_index WHERE key IN",
        "DELETE FROM read_dirty WHERE key IN",
    ):
        assert ran(seen, once) == 1, (once, seen)


def test_a_write_cut_short_records_only_the_rows_it_walked(queued, monkeypatch):
    """Each row walked takes 150 ms of a 200 ms budget, and a deleted row none: the third place, the second row
    walked, is the last."""
    store, keys = queued
    keys = ["m:reply", "m:gone", "m:plain", "m:names-file", "m:new"]
    clock, message = [0.0], read_deps.Walk.message

    def slow(self, row):
        clock[0] += 0.15
        return message(self, row)

    expected = one_by_one(store, keys[:3])
    monkeypatch.setattr(read_deps, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(read_deps, "HOLD_MS", 200)
    monkeypatch.setattr(read_deps.Walk, "message", slow)
    with store.read() as c:
        before = left(c, keys[3:])
        assert read_deps._settle_some(c, keys) == 3
        assert left(c, keys[:3]) == expected
        assert left(c, keys[3:]) == before and before["read_dirty"] == {(key,) for key in keys[3:]}


def test_no_keys_write_nothing(queued):
    store, keys = queued
    with store.read() as c:
        before = left(c, keys)
        count, seen = traced(c, lambda: read_deps._settle_some(c, []))
        read_deps.settle(c, [])
        assert count == 0 and left(c, keys) == before
    assert not [s for s in seen if s.startswith(("INSERT", "DELETE", "UPDATE"))], seen
