"""The org-chain check on private tasks reads row_clock's shared parties rows: nothing is read again until a column it
uses changes, and a changed assignee or meeting decides the very next snapshot."""

import pytest

from backend import row_clock
from backend.auth import Identity
from backend.privacy_index import ReadIndex
from backend.store import H, encode
from backend.tests.helpers.org_chart import roster
from backend.visibility import readable

MANAGER = Identity("human:mgr", "human", "mgr@acme.example", direct_human=True)


@pytest.fixture
def store(api):
    """Cara reports to the manager; Eve, who owns the private task, does not."""
    people = [
        {"id": "ana", "name": "Ana", "email": "ana@acme.example", "reports_to": ""},
        {"id": "mgr", "name": "Morgan", "email": "mgr@acme.example", "reports_to": "ana"},
        {"id": "cara", "name": "Cara", "email": "cara@acme.example", "reports_to": "mgr"},
        {"id": "eve", "name": "Eve", "email": "eve@acme.example", "reports_to": "ana"},
    ]
    roster(api, people)
    store = api.app.state.store
    with store.transaction() as c:
        H.sync_registry(c, {}, {"people": people})
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata VALUES('access',?)",
            (encode({"admins": [], "allowed": [], "allowed_domains": []}),),
        )
        add_task(c, "secret", 1)
        c.execute(
            "INSERT INTO live_meetings(id,owner_actor,title,state,window_ms,created_at,updated_at,started_at,visibility) "
            "VALUES('lm','human:eve','Private call','ended',15000,?,?,?,'private')",
            (H.now(),) * 3,
        )
    return store


def add_task(c, tid, private):
    c.execute(
        "INSERT INTO tasks(id,title,requester_id,owner_id,status,private,created_at,updated_at) "
        "VALUES(?,'T','human:eve','human:eve','open',?,?,?)",
        (tid, private, H.now(), H.now()),
    )


def write(store, sql):
    with store.transaction() as c:
        c.execute(sql)


def snapshot(store):
    """One request: (whether the manager reads the task, its chain columns, how many reads of every private task ran)."""
    ran = []
    with store.read_transaction() as c:
        c.set_trace_callback(lambda q: ran.append(q) if "FROM tasks" in q and "WHERE private IS NOT 0" in q else None)
        try:
            reads = "secret" not in ReadIndex(c, MANAGER).denied
            assert readable.task_chain_readable(c, MANAGER, {"id": "secret"}) is reads
            meta = readable._private_task_meta(c)["secret"]
        finally:
            c.set_trace_callback(None)
    return reads, (meta["assignee_id"], meta["live_meeting_id"]), len(ran)


def test_chain_reads_share_private_rows_between_snapshots_and_follow_the_assignee_and_meeting(store):
    assert snapshot(store)[:2] == (False, (None, None))
    assert snapshot(store) == (False, (None, None), 0)

    write(store, "UPDATE tasks SET assignee_id='human:cara' WHERE id='secret'")
    assert snapshot(store) == (True, ("human:cara", None), 1)
    assert snapshot(store) == (True, ("human:cara", None), 0)

    # A private meeting the manager was not in keeps its task from them.
    write(store, "UPDATE tasks SET live_meeting_id='lm' WHERE id='secret'")
    assert snapshot(store) == (False, ("human:cara", "lm"), 1)
    assert snapshot(store) == (False, ("human:cara", "lm"), 0)

    # A writer sees its own uncommitted change, and a rolled-back one reaches no other snapshot.
    with pytest.raises(RuntimeError):
        with store.transaction() as c:
            assert readable._private_task_meta(c)["secret"]["assignee_id"] == "human:cara"
            c.execute("UPDATE tasks SET assignee_id=NULL,live_meeting_id=NULL WHERE id='secret'")
            assert readable._private_task_meta(c)["secret"]["assignee_id"] is None
            raise RuntimeError("roll back")
    assert snapshot(store) == (False, ("human:cara", "lm"), 0)


def test_parties_follow_private_tasks_coming_and_going_and_ignore_public_ones(store):
    def ids():
        with store.read_transaction() as c:
            return {r["id"] for r in row_clock.parties(c)}

    def clock():
        with store.read_transaction() as c:
            return c.execute("SELECT value FROM row_clock WHERE name='parties'").fetchone()[0]

    before = ids()
    with store.transaction() as c:
        add_task(c, "other", 1)
    assert ids() == before | {"other"}
    write(store, "UPDATE tasks SET private=0 WHERE id='other'")
    assert ids() == before
    at = clock()
    write(store, "UPDATE tasks SET assignee_id='human:cara',live_meeting_id='lm' WHERE id='other'")
    assert clock() == at, "a public task's assignee and meeting move nothing"
    write(store, "UPDATE tasks SET private=1 WHERE id='other'")
    assert ids() == before | {"other"}
    write(store, "DELETE FROM tasks WHERE id='other'")
    assert ids() == before


def test_ensure_replaces_an_older_update_trigger_that_misses_the_assignee_and_meeting(store):
    with store.transaction() as c:
        c.execute("DROP TRIGGER row_clock_parties_update")
        c.execute(
            "CREATE TRIGGER row_clock_parties_update AFTER UPDATE OF requester_id,owner_id,readers,private ON tasks WHEN "
            "(OLD.requester_id IS NOT NEW.requester_id OR OLD.owner_id IS NOT NEW.owner_id "
            "OR OLD.readers IS NOT NEW.readers OR OLD.private IS NOT NEW.private) "
            "AND (OLD.private IS NOT 0 OR NEW.private IS NOT 0) "
            "BEGIN UPDATE row_clock SET value=value+1 WHERE name='parties'; END"
        )
        row_clock.ensure(c)
    snapshot(store)
    write(store, "UPDATE tasks SET assignee_id='human:cara' WHERE id='secret'")
    assert snapshot(store)[:2] == (True, ("human:cara", None))
    write(store, "UPDATE tasks SET live_meeting_id='lm' WHERE id='secret'")
    assert snapshot(store)[:2] == (False, ("human:cara", "lm"))
