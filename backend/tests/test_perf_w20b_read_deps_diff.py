"""Settling a history row again writes only the read dependencies that changed (backend/read_deps.py): a run's state
change queues no row naming it, and a row queued again with the same nodes is not rewritten under the write lock."""

import pytest

from backend import read_deps
from backend import task_privacy as privacy
from backend.auth import Identity
from backend.privacy_index import ReadIndex
from backend.store import H, encode
from backend.tests.helpers.api import setup_attempt

DROP_DEPS, ADD_DEPS = "DELETE FROM read_deps", "INSERT OR IGNORE INTO read_deps"
DROP_INDEX, ADD_INDEX = "DELETE FROM read_index", "INSERT OR IGNORE INTO read_index"
RUN_EVENTS = "FROM events WHERE action"
ROOM, TASK, OTHER = "w20b-room", "w20b-task", "w20b-other"


def say(c, mid, refs=None, reply=None):
    c.execute(
        "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,created_at,refs,in_reply_to) "
        "VALUES(?,?,'human:ana','bot:ops','say','Synthetic',?,?,?)",
        (mid, ROOM, H.now(), encode(refs or {}), reply),
    )


@pytest.fixture
def run(api):
    """(store, run id): a real claimed run, a reply naming it, and a plain message, all settled."""
    _, _, attempt = setup_attempt(api)
    store, aid = api.app.state.store, attempt["id"]
    with store.transaction() as c:
        c.execute(
            "INSERT INTO conversations(id,kind,participants,created_at) VALUES(?,'chat',?,?)",
            (ROOM, encode(["human:ana", "bot:ops"]), H.now()),
        )
        for tid in (TASK, OTHER):
            c.execute(
                "INSERT INTO tasks(id,title,requester_id,owner_id,created_at,updated_at) "
                "VALUES(?,'Synthetic','human:ana','bot:ops',?,?)",
                (tid, H.now(), H.now()),
            )
        say(c, "plain")
        say(c, "reply", {"turn_id": aid})
        say(c, "names-file", {sorted(privacy.PAGE_MESSAGE_KEYS)[0]: "synthetic-file"})
    with store.read() as c:
        read_deps.sweep(c)
    return store, aid


def rows(c, key):
    """(what the row depends on, whether it is settled)"""
    deps = {dep for (dep,) in c.execute("SELECT dep FROM read_deps WHERE key=?", (key,))}
    return deps, c.execute("SELECT 1 FROM read_index WHERE key=?", (key,)).fetchone() is not None


def settle(store, *keys):
    """Settle `keys` and return the statements it ran. The rows left are the ones a settle from nothing writes."""
    seen = []
    with store.transaction() as c:
        c.set_trace_callback(seen.append)
        try:
            read_deps.settle(c, keys)
        finally:
            c.set_trace_callback(None)
        left = [rows(c, key) for key in keys]
        assert not [k for k in keys if c.execute("SELECT 1 FROM read_dirty WHERE key=?", (k,)).fetchone()]
        for table in ("read_deps", "read_index"):
            c.executemany(f"DELETE FROM {table} WHERE key=?", [(key,) for key in keys])
        read_deps.settle(c, keys)
        assert left == [rows(c, key) for key in keys]
    return seen


def ran(seen, text):
    return sum(text in s for s in seen)


def write(store, sql, args=()):
    with store.transaction() as c:
        c.execute(sql, args)


def test_a_runs_state_changes_write_no_read_dependency_again(run):
    store, aid = run
    keys = ("a:" + aid, "m:reply")
    with store.read() as c:
        before = [rows(c, key) for key in keys]
    assert all("a:" + aid in deps and settled for deps, settled in before)
    for state in ("running", "completed"):  # claimed as `leased`
        write(store, "UPDATE attempts SET state=? WHERE id=?", (state, aid))
        with store.read() as c:
            assert not c.execute("SELECT 1 FROM read_dirty").fetchone()
            assert [rows(c, key) for key in keys] == before
        with store.transaction() as c:  # queued again, as by a source row whose change leaves the nodes as they were
            for key in keys:
                c.execute("INSERT INTO read_dirty(key) VALUES(?)", (key,))
                c.execute("DELETE FROM read_index WHERE key=?", (key,))
        with store.read() as c:
            assert not any(rows(c, key)[1] for key in keys)
        seen = settle(store, *keys)
        assert ran(seen, DROP_DEPS) == ran(seen, ADD_DEPS) == ran(seen, DROP_INDEX) == 0, seen
        assert ran(seen, ADD_INDEX) == 2
        with store.read() as c:
            assert [rows(c, key) for key in keys] == before


def test_a_new_row_is_written_without_a_delete(run):
    store, aid = run
    with store.transaction() as c:
        say(c, "new", {"task": TASK}, "plain")
        # A run with no job, as an automation's step has: it touches itself alone.
        c.execute("INSERT INTO attempts(id,bot_id,created_at) VALUES('new-run','ops',?)", (H.now(),))
    seen = settle(store, "m:new", "a:new-run")
    assert ran(seen, DROP_DEPS) == ran(seen, DROP_INDEX) == 0, seen
    with store.read() as c:
        deps, settled = rows(c, "m:new")
        assert {"m:new", "m:plain", "c:" + ROOM, "t:" + TASK} <= deps and settled
        assert rows(c, "a:new-run") == ({"a:new-run"}, True)
        assert ran(seen, ADD_DEPS) == len(deps) + 1


def test_an_edit_writes_only_the_dependencies_it_changed(run):
    store, _ = run
    with store.transaction() as c:
        say(c, "edited")
    settle(store, "m:edited")

    def edit(refs, reply):
        with store.read() as c:
            old = rows(c, "m:edited")[0]
        write(store, "UPDATE messages SET refs=?,in_reply_to=? WHERE id='edited'", (encode(refs), reply))
        seen = settle(store, "m:edited")
        with store.read() as c:
            new, settled = rows(c, "m:edited")
        assert (ran(seen, DROP_DEPS), ran(seen, ADD_DEPS)) == (len(old - new), len(new - old)), seen
        return new - old, old - new, settled

    assert edit({}, "plain") == ({"m:plain"}, set(), True)
    added, removed, settled = edit({"task": TASK}, None)
    assert "t:" + TASK in added and removed == {"m:plain"} and settled
    added, removed, settled = edit({"task": OTHER}, None)
    assert "t:" + OTHER in added and "t:" + TASK in removed and settled
    # A reply to a message naming a file is not settled: it inherits that file's refusal, worked out per reader.
    added, removed, settled = edit({"task": OTHER}, "names-file")
    assert "m:names-file" in added and not removed and not settled
    added, removed, settled = edit({"task": OTHER}, None)
    assert not added and "m:names-file" in removed and settled


def test_a_row_no_longer_settled_leaves_the_index_even_when_no_trigger_took_it_out(run):
    store, _ = run
    write(store, "UPDATE messages SET in_reply_to='names-file' WHERE id='plain'")
    write(store, "INSERT OR IGNORE INTO read_index VALUES('m:plain')")
    seen = settle(store, "m:plain")
    assert ran(seen, DROP_INDEX) == 1 and ran(seen, ADD_INDEX) == 0
    with store.read() as c:
        assert rows(c, "m:plain")[1] is False


def test_a_deleted_row_leaves_nothing_behind(run):
    store, _ = run
    write(store, "INSERT INTO attempts(id,bot_id,created_at) VALUES('gone-run','ops',?)", (H.now(),))
    settle(store, "a:gone-run")
    with store.transaction() as c:
        c.execute("DELETE FROM messages WHERE id='plain'")
        c.execute("DELETE FROM attempts WHERE id='gone-run'")
        c.executemany("INSERT OR IGNORE INTO read_index VALUES(?)", [("m:plain",), ("a:gone-run",)])
    seen = settle(store, "m:plain", "a:gone-run")
    assert ran(seen, DROP_DEPS) and not ran(seen, ADD_DEPS) and not ran(seen, ADD_INDEX)
    with store.read() as c:
        assert rows(c, "m:plain") == rows(c, "a:gone-run") == (set(), False)


def test_a_run_is_read_once_and_keeps_its_task_and_its_moved_input(run):
    store, aid = run
    with store.transaction() as c:
        say(c, "moved", {"task": OTHER}, "plain")
        c.execute("UPDATE attempts SET task_id=? WHERE id=?", (TASK, aid))
        # Only the moved message itself names OTHER, so it is reached by walking that message.
        for target in (aid, "no-such-run"):
            H.event(c, H.TICO_ACTOR, privacy.INPUT_MOVED, target, {"message_id": "moved"})
    seen = settle(store, "a:" + aid)
    walked = [s for s in seen if s.startswith("SELECT") and "FROM attempts" in s and "task_id" in s]
    assert len(walked) == 1 and "JOIN jobs" in walked[0], walked
    # One read for the walk and one for the meeting check, which keeps its own.
    assert ran(seen, RUN_EVENTS) == 2, seen
    with store.transaction() as c:
        say(c, "cites-missing", {"turn_id": "no-such-run"})
    settle(store, "m:cites-missing")
    with store.read() as c:
        assert {"t:" + TASK, "t:" + OTHER, "m:moved", "m:plain"} <= rows(c, "a:" + aid)[0]
        # A run that has no row still depends on the input moved off it.
        assert {"a:no-such-run", "t:" + OTHER, "m:moved", "m:plain"} <= rows(c, "m:cites-missing")[0]
        index = ReadIndex(c, Identity("human:ana", "human"))
        index.private = {TASK: {}}
        assert index._attempt_sources(aid) == {TASK}
        index.private = {}
        assert index._attempt_sources(aid) == set()
