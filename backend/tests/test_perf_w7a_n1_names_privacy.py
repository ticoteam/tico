"""Names, run provenance and a chat's newest run are read at most once per change, with the answers unchanged."""

import json
import sqlite3

import pytest

from backend import names, page_access, provenance_clock, task_privacy
from backend.live_privacy import ATTEMPT_MESSAGES_SQL
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner
from backend.tests.helpers.files import turn
from backend.tests.helpers.org_rules import org
from backend.tests.helpers.pages import page
from backend.tests.helpers.task_privacy_reads import traced
from backend.views_conversations import conversation_execution

RUN_READ = ATTEMPT_MESSAGES_SQL.split("(", 1)[0]


def run_reads(statements):
    return sum(s.startswith(RUN_READ) for s in statements)


def write(store, *statements):
    with store.transaction() as c:
        for sql, args in statements:
            c.execute(sql, args)


# Names


def named(store, *ids):
    """names.lookup in a fresh snapshot, and how many statements read `humans`."""
    ran = []
    with store.read_transaction() as c:
        c.set_trace_callback(lambda sql: ran.append(sql) if "FROM humans" in sql else None)
        try:
            return names.lookup(c, ids), len(ran)
        finally:
            c.set_trace_callback(None)


def roster_count(store):
    with store.read() as c:
        return c.execute("SELECT value FROM roster_clock").fetchone()[0]


def test_people_names_are_read_once_until_a_person_is_added_renamed_or_removed(api):
    store = api.app.state.store
    write(store, ("INSERT INTO humans(id,name) VALUES('dee-lee','  ')", ()))
    first, _ = named(store, "human:ana", "human:dee-lee", "human:nobody", "bot:ops")
    assert (
        first["human:dee-lee"] == "Dee Lee" and "human:nobody" not in first and first["human:ana"] and first["bot:ops"]
    )
    assert named(store, "human:ana", "human:dee-lee", "human:nobody", "bot:ops") == (first, 0)

    write(store, ("UPDATE humans SET name='Dee L' WHERE id='dee-lee'", ()))
    assert named(store, "human:dee-lee") == ({"human:dee-lee": "Dee L"}, 1)
    write(store, ("INSERT INTO humans(id,name) VALUES('eli','Eli')", ()))
    assert named(store, "human:eli")[0] == {"human:eli": "Eli"}
    write(store, ("DELETE FROM humans WHERE id='eli'", ()))
    assert named(store, "human:eli")[0] == {}


def test_only_a_changed_name_moves_the_roster_count(api):
    store = api.app.state.store
    before = roster_count(store)
    write(
        store,
        ("UPDATE humans SET availability='off', time_zone='UTC', email='new@acme.example' WHERE id='ana'", ()),
        ("UPDATE humans SET name=name, teams=teams", ()),  # what a directory sync writes back
    )
    assert roster_count(store) == before
    write(store, ("UPDATE humans SET name='Ana B' WHERE id='ana'", ()))
    assert roster_count(store) == before + 1


def test_a_rolled_back_rename_reaches_no_other_reader(api):
    store = api.app.state.store
    kept, _ = named(store, "human:ana")
    with pytest.raises(RuntimeError), store.transaction() as c:
        c.execute("UPDATE humans SET name='Never' WHERE id='ana'")
        assert names.lookup(c, ["human:ana"]) == {"human:ana": "Never"}
        raise RuntimeError
    assert named(store, "human:ana")[0] == kept
    # The next write reaches the count the rolled-back one had.
    write(store, ("UPDATE humans SET name='Kept' WHERE id='ana'", ()))
    assert named(store, "human:ana")[0] == {"human:ana": "Kept"}


# A run's messages


def test_a_running_turns_calls_read_its_messages_once_per_change(api):
    store, r = api.app.state.store, runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    task = post(api, "tasks", {"owner": "ops", "title": "Release", "body": "Ship it."})
    aid = claim(api, r)["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "t"}, r["token"])
    seq = iter(range(1, 100))

    def events():
        step = {"seq": next(seq), "kind": "delta", "payload": {"text": "x"}}
        return post(api, f"attempts/{aid}/events", {"events": [step]}, r["token"])

    for call in (
        events,
        lambda: post(api, f"attempts/{aid}/inputs", {}, r["token"]),
        lambda: post(api, f"attempts/{aid}/renew", {}, r["token"]),
        lambda: get(api, f"tasks/{task['id']}"),
    ):
        call()
        assert run_reads(traced(api, call)[1]) == 0
        write(store, ("UPDATE provenance_clock SET value=value+1", ()))
        assert run_reads(traced(api, call)[1]) <= 1


@pytest.fixture
def run(api):
    """The store, a run with the inputs in0 and in1, a page ana reads and the run's room."""
    org(api)
    _, attempt = turn(api)
    store = api.app.state.store
    task = post(
        api, "tasks", {"owner": "finance", "title": "Folio", "body": "Review", "private": False}, token="ops-test"
    )
    fid = page(api, attempt, task=task["id"], title="Folio").json()["page"]["file_id"]
    with store.transaction() as c:
        cid = c.execute("SELECT conversation_id FROM tasks WHERE id=?", (task["id"],)).fetchone()[0]
        for n in range(2):
            message(c, f"in{n}", cid)
            c.execute("INSERT INTO attempt_inputs(attempt_id,message_id) VALUES(?,?)", (attempt["id"], f"in{n}"))
    return store, attempt["id"], fid, cid


def message(c, mid, cid, refs="{}", reply=None, sender="human:ana"):
    c.execute(
        "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,in_reply_to,created_at) "
        "VALUES(?,?,?,'bot:ops','say','Hello',?,?,?)",
        (mid, cid, sender, refs, reply, H.now()),
    )


def pages_read(store, aid, actor="human:ana"):
    """Whether `actor` passes the run's page check, which must be what checking each message on its own says."""
    with store.read_transaction() as c:
        got = task_privacy.attempt_pages_readable(c, actor, aid)
    with store.read_transaction() as c:
        rows = [dict(r) for r in c.execute(ATTEMPT_MESSAGES_SQL, (aid, aid))]
        alone = all(
            task_privacy.page_message_readable(c, actor, H._json(m["refs"], {}) or {})
            and task_privacy.reply_pages_readable(c, actor, m)
            for m in rows
        )
    assert got is alone
    return got


def test_a_shared_run_still_follows_each_change_to_its_pages_and_messages(api, run):
    store, aid, fid, cid = run
    names_page = json.dumps({"target": {"file": fid}})

    def refs(mid, text):
        write(store, ("UPDATE messages SET refs=? WHERE id=?", (text, mid)))

    refs("in0", names_page)
    assert pages_read(store, aid)
    with store.read_transaction() as c:
        assert page_access._attempt_input_page_ids(c, aid) == {fid}
    # The deletion moves no provenance: what the run names is shared, whether it may be read never is.
    assert api.delete("/api/v2/files/" + fid, headers=headers()).status_code == 200
    assert not pages_read(store, aid)
    refs("in0", "{}")
    assert pages_read(store, aid)

    with store.transaction() as c:
        message(c, "parent", cid, names_page)
        message(c, "between", cid, reply="parent")
        c.execute("UPDATE messages SET in_reply_to='between' WHERE id='in1'")
    assert not pages_read(store, aid)
    write(store, ("DELETE FROM attempt_inputs WHERE message_id='in1'", ()))
    assert pages_read(store, aid)
    write(store, ("INSERT INTO attempt_inputs(attempt_id,message_id) VALUES(?,'in1')", (aid,)))
    assert not pages_read(store, aid)
    write(store, ("UPDATE messages SET in_reply_to=NULL WHERE id='between'", ()))
    assert pages_read(store, aid)

    refs("in0", "[1]")  # refs that are no object are refused to everyone
    assert not pages_read(store, aid)
    refs("in0", "null")
    assert pages_read(store, aid)


def test_a_page_named_by_a_shared_run_is_checked_for_each_reader(api, run, monkeypatch):
    store, aid, fid, _ = run
    write(store, ("UPDATE messages SET refs=? WHERE id='in0'", (json.dumps({"answer": {"page": fid}}),)))
    from backend import files

    monkeypatch.setattr(
        files, "page_ref_denials", lambda c, auth, viewer, payload: {fid} if viewer.actor == "human:cara" else set()
    )
    assert pages_read(store, aid, "human:ana")
    assert not pages_read(store, aid, "human:cara")
    assert not pages_read(store, aid, ("human:ana", "human:cara"))
    assert pages_read(store, aid, "human:ana")


@pytest.mark.parametrize(("ancestors", "read"), [(98, True), (99, True), (100, False)])
def test_a_reply_chain_past_the_limit_is_refused(run, ancestors, read):
    store, aid, _, cid = run
    with store.transaction() as c:
        for n in reversed(range(ancestors)):
            message(c, f"up{n}", cid, reply=f"up{n + 1}" if n + 1 < ancestors else None)
        c.execute("UPDATE messages SET in_reply_to='up0' WHERE id='in0'")
    assert pages_read(store, aid) is read
    write(store, ("UPDATE messages SET in_reply_to='in0' WHERE id='up3'", ()))  # a cycle ends the walk
    assert pages_read(store, aid)


def test_an_uncommitted_input_is_not_shared(run):
    store, aid, _, _ = run
    assert pages_read(store, aid)
    with pytest.raises(RuntimeError), store.transaction() as c:
        c.execute("UPDATE messages SET refs='[1]' WHERE id='in0'")
        assert not task_privacy.attempt_pages_readable(c, "human:ana", aid)
        raise RuntimeError
    assert pages_read(store, aid)


def test_a_write_during_a_check_outside_a_transaction_is_not_shared_under_the_older_count(run, monkeypatch):
    store, aid, _, _ = run
    count, pending = provenance_clock.current, [("UPDATE messages SET refs='[1]' WHERE id='in0'", ())]

    def then_written(c):
        version = count(c)
        if pending:
            write(store, pending.pop())
        return version

    with store.read() as older:
        older.execute("BEGIN")
        before = count(older)  # a reader whose snapshot stays at the count before the write
        with store.read() as c:
            assert not c.in_transaction
            monkeypatch.setattr(provenance_clock, "current", then_written)
            assert task_privacy.attempt_pages_readable(c, "human:ana", aid)
            assert c.in_transaction and not pending
        assert count(older) == before
        assert task_privacy.attempt_pages_readable(older, "human:ana", aid)
    assert not pages_read(store, aid)


def test_carried_tasks_are_shared_and_follow_a_change(api, run):
    store, aid, _, cid = run
    other = post(api, "tasks", {"owner": "human:ana", "title": "Other", "body": "x"})["id"]

    def carried():
        with store.read_transaction() as c:
            return task_privacy.carried_tasks(c, aid)

    before = carried()
    assert other not in before
    _, statements = traced(api, carried)
    assert run_reads(statements) == 0
    write(store, ("UPDATE messages SET refs=? WHERE id='in0'", (json.dumps({"reconcile": [other]}),)))
    assert carried() == before
    write(store, ("UPDATE messages SET refs=? WHERE id='in0'", (json.dumps({"task": other}),)))
    assert carried() == before | {other}


# A chat's newest run

ROOMS, DEPTH = ("busy", "quiet"), 1500


@pytest.fixture
def rooms(api):
    """A room whose every other message woke a bot and one whose third message alone did, with planner statistics."""
    store = api.app.state.store
    with store.transaction() as c:
        for table in ("messages", "jobs"):
            for (name,) in c.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (table,)
            ).fetchall():
                c.execute(f'DROP TRIGGER "{name}"')
        for room in ROOMS:
            c.execute("INSERT INTO conversations(id,kind,created_at) VALUES(?,'chat',?)", (room, H.now()))
        for n in range(DEPTH):
            for room in ROOMS:
                mid = f"{room}{n}"
                message(c, mid, room, sender="human:ana" if n % 4 else "bot:finance")
                if n % 2 if room == "busy" else n == 3:
                    job(c, mid, "ops" if n % 3 else "finance")
        c.execute("ANALYZE")
        path = c.execute("PRAGMA database_list").fetchone()[2]
    # Statistics are read when a connection opens.
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    yield store, c
    c.close()


def job(c, mid, bot, state="completed", wake=None):
    c.execute(
        "INSERT INTO jobs(id,message_id,bot_id,state,wake_class,created_at) VALUES(?,?,?,?,?,?)",
        ("j-" + mid, mid, bot, state, wake, H.now()),
    )


def newest(c, room, bot, people):
    """The newest run's message, by the rule spelled out over every job of the room."""
    for row in c.execute(
        "SELECT j.*,m.sender_id,m.refs FROM jobs j JOIN messages m ON m.id=j.message_id WHERE m.conversation_id=? "
        "ORDER BY m.rowid DESC",
        (room,),
    ):
        refs = json.loads(row["refs"] or "{}")
        person = row["sender_id"].startswith("human:") or (
            row["sender_id"] == "keeper" and refs.get("carries") and str(refs.get("from")).startswith("human:")
        )
        if refs.get("maintenance") == "checkpoint" or (row["state"], row["wake_class"]) == ("canceled", "duplicate"):
            continue
        if (not bot and not people) or (bot and row["bot_id"] == bot) or (people and person):
            return row["message_id"]
    return None


FILTERS = [(None, False), ("ops", False), ("finance", False), ("nobody", False), (None, True), ("nobody", True)]


def test_a_chats_newest_run_is_the_same_under_every_filter(rooms):
    store, _ = rooms
    with store.transaction() as c:
        for mid, refs, sender, bot, state, wake in (
            ("n1", {}, "bot:finance", "ops", "canceled", "other"),
            ("n2", {"carries": "busy1", "from": "human:ana"}, "keeper", "finance", "completed", None),
            ("n3", {}, "keeper", "finance", "completed", None),
            ("n4", {"maintenance": "checkpoint"}, "human:ana", "ops", "completed", None),
            ("n5", {}, "human:ana", "ops", "canceled", "duplicate"),
        ):
            message(c, mid, "busy", json.dumps(refs), sender=sender)
            job(c, mid, bot, state, wake)
        message(c, "n6", "busy", sender="human:ana")
    found = {}
    with store.read_transaction() as c:
        for room in (*ROOMS, "none"):
            for bot, people in FILTERS:
                shown = conversation_execution(c, room, bot=bot, people=people)
                found[room, bot, people] = shown and shown["message_id"]
                assert found[room, bot, people] == newest(c, room, bot, people), (room, bot, people)
    assert [found["busy", *f] for f in FILTERS] == ["n3", "n1", "n3", None, "n2", "n2"]


def test_a_chats_newest_run_reads_no_more_than_the_messages_after_it(rooms):
    _, c = rooms

    class Counted:
        """The connection, counting the VM steps of the first statement: the newest run's."""

        def __init__(self):
            self.steps = 0

        def execute(self, sql, args=()):
            def step():
                self.steps += 1

            c.set_progress_handler(step, 1)
            try:
                c.execute(sql, args).fetchone()
            finally:
                c.set_progress_handler(None, 0)
            return self

        def fetchone(self):
            return None

    c.execute("SELECT 1 FROM messages").fetchone()  # the schema is read with the first statement, not counted
    for bot, people in FILTERS:
        busy, quiet = Counted(), Counted()
        conversation_execution(busy, "busy", bot=bot, people=people)
        conversation_execution(quiet, "quiet", bot=bot, people=people)
        if bot != "nobody" or people:
            assert busy.steps < 400, (bot, people)
        # A room with no such run lately costs a job lookup a message, and never the other rooms' jobs or a sort.
        assert quiet.steps < 8 * DEPTH, (bot, people)


def test_a_queued_message_waits_behind_the_rooms_live_run_only(api, monkeypatch):
    from backend import views

    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    chat = post(api, "messages", {"to": "bot:ops", "text": "First"})
    with api.app.state.store.read() as c:
        cid = c.execute("SELECT conversation_id FROM messages WHERE id=?", (chat["id"],)).fetchone()[0]
    behind = []
    label = views.queued_label
    monkeypatch.setattr(views, "queued_label", lambda *a, **k: behind.append(k["behind"]) or label(*a, **k))

    def shown():
        with api.app.state.store.read_transaction() as c:
            execution = conversation_execution(c, cid)
        return execution and execution["state"]

    assert shown() == "queued"
    claim(api, r)
    post(api, "messages", {"to": "bot:ops", "text": "Second", "conversation_id": cid})
    assert shown() == "queued"
    assert behind == [False, True]
