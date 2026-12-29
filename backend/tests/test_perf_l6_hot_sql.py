"""The hot reads and writes of run history, the bot list, rule checks and automations each keep to an index, a kept
answer or one statement for many rows, and what each reader is shown stays what the plain form shows. Fictional company
only."""

import json
import re
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest

from backend import automations as AU
from backend import (
    agents,
    bot_rows,
    dream,
    org_rule_check,
    read_cache,
    read_deps,
    run_view,
    task_merge,
    task_models,
    turns,
)
from backend import bot_settings as BS
from backend import task_privacy as privacy
from backend.auth import Identity
from backend.org_routes import bots as list_bots
from backend.store import H, encode
from backend.tests.helpers import engine as X
from backend.tests.helpers import statement_scope
from backend.tests.helpers.api import get, post, restrict
from backend.tests.helpers.check_models import company
from backend.tests.helpers.task_privacy_reads import traced

ANA = Identity("human:ana", "owner", "ana@acme.example")
BEN = Identity("human:ben", "human", "ben@acme.example")
AT, END = "2026-01-05T10:00:00.000Z", "2026-01-05T10:05:00.000Z"
WORK = ({"name": "Build", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},)
HAIKU = {"harness": "claude", "model": "claude-haiku-5-5", "reasoning_effort": "low", "runtime": "claude"}
KEPT_READ = "SELECT key,dep FROM read_deps"


@contextmanager
def statements(c):
    """The statements `c` runs, each with its values written in."""
    seen = []
    c.set_trace_callback(statement_scope.recorder(seen))
    try:
        with statement_scope.measuring(seen):
            yield seen
    finally:
        c.set_trace_callback(None)


def plan(c, sql):
    return " | ".join(row[3] for row in c.execute("EXPLAIN QUERY PLAN " + sql))


def only(seen, *parts):
    found = [sql for sql in seen if all(part in sql for part in parts)]
    assert len(found) == 1, found
    return found[0]


def run_row(c, aid, mid=None, state="completed", ended=END, task=None):
    if mid is None:
        mid = "asked-" + aid
        c.execute(
            "INSERT INTO messages(id,sender_id,recipient_id,kind,body,created_at) "
            "VALUES(?,'human:ana','bot:ops','say','Synthetic',?)",
            (mid, AT),
        )
    c.execute(
        "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES(?,?,'ops','completed',?,?)",
        ("job-" + aid, mid, AT, aid),
    )
    c.execute(
        "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,"
        "started_at,finished_at,task_id) VALUES(?,?,'ops','rn',0,?,?,?,?,?,?,?)",
        (aid, "job-" + aid, aid, state, AT, AT, AT, ended, task),
    )


def step(c, aid, item, **extra):
    seq = c.execute("SELECT count(*)+1 FROM attempt_events WHERE attempt_id=?", (aid,)).fetchone()[0]
    payload = {"tool": "Bash", "item_id": item, "status": "started", **extra}
    c.execute(
        "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES(?,?,'tool',?,?)",
        (aid, seq, encode(payload), AT),
    )


def named_task(c, tid, private=0, owner=BEN.actor):
    c.execute(
        "INSERT INTO tasks(id,title,private,requester_id,owner_id,created_at,updated_at) VALUES(?,'Hiring',?,?,?,?,?)",
        (tid, private, owner, owner, AT, AT),
    )


@pytest.fixture
def store(api):
    store = api.app.state.store
    with store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"everyone": True}, write={"people": ["ana"]})
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('rn','Mac','ana','th',?)", (H.now(),)
        )
    return store


# ---- read dependencies


def dirty(c):
    return {key for (key,) in c.execute("SELECT key FROM read_dirty")}


def nodes(c, key):
    return {dep for (dep,) in c.execute("SELECT dep FROM read_deps WHERE key=?", (key,))}


def test_a_runs_state_unsettles_nothing_and_its_task_does(store):
    with store.transaction() as c:
        named_task(c, "t-old")
        named_task(c, "t-new")
        run_row(c, "moves", state="running", ended=None, task="t-old")
    with store.read() as c:
        read_deps.sweep(c)
        assert "t:t-old" in nodes(c, "a:moves") and not dirty(c)
    with store.transaction() as c:
        c.execute("UPDATE attempts SET state='completed', finished_at=? WHERE id='moves'", (END,))
        assert not dirty(c)
        assert c.execute("SELECT 1 FROM read_index WHERE key='a:moves'").fetchone()
        c.execute("UPDATE attempts SET task_id='t-new' WHERE id='moves'")
        assert "a:moves" in dirty(c)
        assert not c.execute("SELECT 1 FROM read_index WHERE key='a:moves'").fetchone()
    with store.read() as c:
        read_deps.sweep(c)
        assert "t:t-new" in nodes(c, "a:moves") and "t:t-old" not in nodes(c, "a:moves")


def test_rows_no_pass_walked_are_written_without_reading_what_they_had(store):
    with store.transaction() as c:
        for n in range(3):
            run_row(c, f"old-{n}")
    with store.read() as c:
        read_deps.sweep(c)
        expected = {f"a:old-{n}": nodes(c, f"a:old-{n}") for n in range(3)}
    with store.transaction() as c:
        for table in ("read_deps", "read_index", "read_dirty"):
            c.execute(f"DELETE FROM {table} WHERE key LIKE 'a:old-%'")
    with store.read() as c, statements(c) as seen:
        assert read_deps.sweep(c) == 3
    assert not [sql for sql in seen if KEPT_READ in sql]
    with store.read() as c:
        assert {key: nodes(c, key) for key in expected} == expected and all(expected.values())


def test_queued_rows_are_read_before_the_write_lock_and_compared_under_it(store, monkeypatch):
    with store.transaction() as c:
        named_task(c, "t-old")
        run_row(c, "queued", task="t-old")
    with store.read() as c:
        read_deps.sweep(c)
    with store.transaction() as c:
        c.execute("INSERT OR IGNORE INTO read_dirty(key) VALUES('a:queued')")
    warm = read_deps._warm

    def changed_after(conn, keys):
        assert not conn.in_transaction
        warm(conn, keys)
        with store.transaction() as other:  # lands between the read ahead and the write lock
            other.execute("INSERT INTO read_deps(dep,key) VALUES('t:stray','a:queued')")

    monkeypatch.setattr(read_deps, "_warm", changed_after)
    with store.read() as c, statements(c) as seen:
        read_deps.sweep(c)
    first = next(n for n, sql in enumerate(seen) if "read_deps_key" in sql)
    locked = next(n for n, sql in enumerate(seen) if sql.startswith("BEGIN IMMEDIATE"))
    compared = next(n for n, sql in enumerate(seen) if KEPT_READ in sql)
    assert first < locked < compared
    with store.read() as c:
        assert "t:stray" not in nodes(c, "a:queued") and "t:t-old" in nodes(c, "a:queued")
        assert "USING COVERING INDEX read_deps_key" in plan(c, seen[first])


# ---- the four partial indexes


def test_an_automations_unfinished_runs_are_found_by_their_index(store):
    with store.transaction() as c:
        c.execute(
            "INSERT INTO automations(id,name,owner_id,trigger_type,enabled,flow,version,created_at,created_by_id,"
            "updated_at) VALUES('au','Triage','ana','schedule',1,?,1,?,'human:ana',?)",
            (json.dumps({"trigger": {"type": "schedule"}, "steps": []}), AT, AT),
        )
        for n, (ref, state) in enumerate([("sweep:1", "ok"), ("due:1", "running"), ("sweep:2", "waiting")]):
            c.execute(
                "INSERT INTO automation_runs(id,automation_id,version,trigger_ref,started_at,status) "
                "VALUES(?,'au',1,?,?,?)",
                (f"r{n}", ref, AT, state),
            )
        row = c.execute("SELECT * FROM automations WHERE id='au'").fetchone()
        with statements(c) as seen:
            assert AU._queue(c, row, {}, "sweep:3") is None, "one sweep at a time"
        sweeps = only(seen, "FROM automation_runs", "sweep:%")
        assert "USING COVERING INDEX automation_runs_unfinished (automation_id=? AND status=?)" in plan(c, sweeps)
        unfinished = sweeps.replace("AND trigger_ref LIKE 'sweep:%' ", "")
        assert "COVERING INDEX automation_runs_unfinished" in plan(c, unfinished)


def test_who_asked_for_an_ok_is_read_from_its_index(store):
    with store.transaction() as c:
        X.pipeline(c, "eng", "Engineering", WORK, manager=X.ANA)
        task = X.new_task(c, X.ANA, "Work", "eng", assignee="bot:ops")
        X.ok_ask(c, task["id"], "bot:ops", X.ANA, "OK the note", shows=X.shown(c, bot="ops"))
        with statements(c) as seen:
            assert task_models.ok_askers(c, ["ops", "finance"]) == {"ops"}
            assert task_models.stakes(c, store.settings, "ops")
        reads = [sql for sql in seen if "FROM requirements" in sql and "added_by_id" in sql]
        assert len(reads) == 2
        for sql in reads:
            assert "COVERING INDEX requirements_ok_added_by (added_by_id=?)" in plan(c, sql)


@pytest.mark.parametrize("stats", ["", "400000 90 1"])
def test_the_run_panel_reads_only_the_subagent_and_background_events(api, store, stats):
    with store.transaction() as c:
        tid = H.task_create(c, ANA.actor, "Release", "Checklist", "bot:ops", lint=False)["id"]
        asked = H.task_comment(c, ANA.actor, tid, "Please ship", wake=False, extra_refs={"task": tid})["id"]
        run_row(c, "shown", asked, task=tid)
        for n in range(4):
            step(c, "shown", f"plain-{n}")
        step(c, "shown", "sub", subagent={"id": "a1", "type": "helper", "description": "count"})
        step(c, "shown", "shell", background=True)
        step(c, "shown", "late", status="backgrounded")
        c.execute(  # a payload that is not JSON neither fails the write nor the read
            "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES('shown',99,'tool','{cut',?)",
            (AT,),
        )
        if stats:
            c.execute("ANALYZE")
            c.execute("DELETE FROM sqlite_stat1 WHERE tbl='attempt_events'")
            c.executemany(
                "INSERT INTO sqlite_stat1 VALUES('attempt_events',?,?)",
                [("attempt_events_steps", "5000 2 1"), ("attempt_events_tool_async", stats)],
            )
            c.execute("ANALYZE sqlite_schema")
    with store.read_transaction() as c, statements(c) as seen:
        found = run_view.run_view(c, api.app.state.auth, ANA, tid)
    [run] = found["runs"]
    assert [sub["type"] for sub in run["subagents"]] == ["helper"] and len(run["background"]) >= 1
    with store.read() as c:
        sql = only(seen, "FROM attempt_events", "$.subagent")
        assert "USING INDEX attempt_events_tool_async (attempt_id=?)" in plan(c, sql)
        assert [json.loads(row["payload"])["item_id"] for row in c.execute(sql)] == ["sub", "shell", "late"]


# ---- what the people's rule checks cost


def judged(c, cost, people=True, target="rule-check@1", actor=H.TICO_ACTOR, at=None, action="judge.call"):
    eid = H.new_id()
    detail = {"cost_usd": cost, **({"people": True} if people else {})}
    c.execute(
        "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,?,?,?,?)",
        (eid, at or H.now(), actor, action, target, json.dumps(detail)),
    )
    return eid


def spent(store):
    """(what stats gives, the statements that added up costs)"""
    with store.read() as c, statements(c) as seen:
        usd = org_rule_check.stats(c, store.settings)["people_usd"]
    return usd, [sql for sql in seen if "$.people" in sql]


def test_the_peoples_cost_is_summed_once_and_then_only_the_new_rows(store, monkeypatch):
    with store.transaction() as c:
        judged(c, 1.25)
        judged(c, 0.5)
        judged(c, 9, people=False)
        judged(c, 9, target="triage@1")
        judged(c, 9, actor="human:ana")
        judged(c, 9, action="other")
        judged(c, 9, at="2020-01-01T00:00:00.000Z")
    usd, seen = spent(store)
    assert usd == 1.75
    with store.read() as c:
        assert "COVERING INDEX events_judge_call_cost_people (actor=? AND created_at>?)" in plan(c, only(seen, ""))
    with store.transaction() as c:
        judged(c, 9, people=False)
        judged(c, 2)
    usd, seen = spent(store)
    assert usd == 3.75
    with store.read() as c:
        assert "USING INTEGER PRIMARY KEY (rowid>? AND rowid<?)" in plan(c, only(seen, ""))
    assert spent(store)[0] == 3.75, "nothing new adds nothing"

    # More rows than one call reads by rowid: the month is summed from its index again.
    monkeypatch.setattr(org_rule_check, "PEOPLE_SPEND_ROWS", 1)
    with store.transaction() as c:
        judged(c, 1)
        judged(c, 1)
    usd, seen = spent(store)
    assert usd == 5.75 and "events_judge_call_cost_people" in only(seen, "")


def test_a_deleted_last_row_makes_the_cost_be_summed_again(store):
    with store.transaction() as c:
        judged(c, 1)
        last = judged(c, 0, action="other")
    assert spent(store)[0] == 1
    with store.transaction() as c:
        c.execute("DELETE FROM events WHERE id=?", (last,))
        judged(c, 2)  # takes the deleted row's rowid
    usd, seen = spent(store)
    assert usd == 3 and "events_judge_call_cost_people" in only(seen, "")


def test_a_write_that_rolls_back_leaves_the_kept_cost_as_it_was(store):
    with store.transaction() as c:
        judged(c, 1)
    assert spent(store)[0] == 1
    with pytest.raises(RuntimeError), store.transaction() as c:
        lost = judged(c, 5)
        assert org_rule_check.people_spend(c) == 6, "the write counts its own rows"
        raise RuntimeError("rolled back")
    with store.transaction() as c:
        # The same rowid and the same id as the row that was rolled back: only never keeping its cost tells them apart.
        c.execute("UPDATE events SET id=? WHERE id=?", (lost, judged(c, 2)))
    assert spent(store)[0] == 3


def test_a_reader_on_an_older_snapshot_and_a_newer_one_each_get_their_own_cost(store):
    with store.transaction() as c:
        judged(c, 1)
    with store.read_transaction() as old:
        assert org_rule_check.people_spend(old) == 1
        with store.transaction() as c:
            judged(c, 2)
        assert spent(store)[0] == 3
        assert org_rule_check.people_spend(old) == 1
    assert spent(store)[0] == 3


def test_databases_with_no_file_share_no_cost(store):
    def memory(cost):
        c = sqlite3.connect(":memory:")
        with store.read() as real:
            for (sql,) in real.execute("SELECT sql FROM sqlite_master WHERE tbl_name='events' AND type!='trigger'"):
                if sql:
                    c.execute(sql)
        c.execute(
            "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES('same',?,?,'judge.call',?,?)",
            (H.now(), H.TICO_ACTOR, "rule-check@1", json.dumps({"cost_usd": cost, "people": True})),
        )
        # As a borrowed connection that has written nothing.
        return SimpleNamespace(execute=c.execute, total_changes=0, provenance_changes=0, close=c.close)

    for cost in (1, 2):
        c = memory(cost)
        assert org_rule_check.people_spend(c) == cost
        c.close()


# ---- a finished run's step counts


@pytest.fixture
def counted(api, store):
    """(the store, `count(who)`: ({run: (steps, tool calls)}, how many reads of the steps it took))"""

    def count(who=ANA):
        with store.read_transaction() as c:
            rows = {r["id"]: dict(r) for r in c.execute("SELECT * FROM attempts WHERE runner_id='rn'")}
            with statements(c) as seen:
                found = turns._step_counts(c, privacy.actor(who), rows)
        return found, sum("FROM attempt_events" in sql for sql in seen)

    return store, count


def test_a_new_task_or_room_keeps_the_step_counts(counted):
    store, count = counted
    with store.transaction() as c:
        run_row(c, "two")
        step(c, "two", "call-1")
        step(c, "two", "call-2")
    assert count() == ({"two": (2, 2)}, 1)
    with store.transaction() as c:
        before = c.execute("SELECT value FROM row_clock WHERE name='refs'").fetchone()
        named_task(c, "unrelated", private=1)
        c.execute("INSERT INTO conversations(id,kind,participants,created_at) VALUES('new-room','chat','[]',?)", (AT,))
        assert c.execute("SELECT value FROM row_clock WHERE name='refs'").fetchone()[0] > (before or [0])[0]
    assert count() == ({"two": (2, 2)}, 0)
    assert count(BEN) == ({"two": (2, 2)}, 0)


def test_kept_step_counts_follow_the_tasks_the_steps_name(counted):
    store, count = counted
    with store.transaction() as c:
        named_task(c, "t-open")
        run_row(c, "named")
        for item in ("call-1", "t-open", "t-later"):
            step(c, "named", item)
    assert count() == ({"named": (3, 3)}, 1)
    with store.transaction() as c:
        named_task(c, "unrelated")
    assert count() == ({"named": (3, 3)}, 0)
    with store.transaction() as c:  # a private task takes a name that was no task's
        named_task(c, "t-later", private=1)
    assert count(BEN) == ({"named": (3, 3)}, 0)
    assert count(ANA) == ({"named": (2, 2)}, 1)
    with store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id='t-open'")
    assert count(ANA) == ({"named": (1, 1)}, 1)
    with store.transaction() as c:
        c.execute("DELETE FROM tasks WHERE id='t-later'")
    assert count(BEN)[0] == {"named": (3, 3)} and count(ANA)[0] == {"named": (2, 2)}


def test_a_reader_on_an_older_snapshot_does_not_take_a_later_lookup_back(counted):
    store, count = counted
    with store.transaction() as c:
        run_row(c, "named")
        step(c, "named", "t-later")
    assert count()[1] == 1
    with store.read_transaction() as old:
        rows = {r["id"]: dict(r) for r in old.execute("SELECT * FROM attempts WHERE runner_id='rn'")}
        with store.transaction() as c:
            named_task(c, "t-later", private=1)
        assert count(BEN) == ({"named": (1, 1)}, 0)
        assert turns._step_counts(old, privacy.actor(ANA), rows) == {"named": (1, 1)}, "no such task in its snapshot"
    assert count(ANA) == ({"named": (0, 0)}, 1)


def test_a_count_on_an_older_snapshot_does_not_replace_a_later_one(counted, monkeypatch):
    store, count = counted
    monkeypatch.setattr(turns, "STEP_NAMES_LONGEST", 0)  # no names kept, so each `refs` has the steps read
    with store.transaction() as c:
        run_row(c, "two")
        step(c, "two", "call-1")
    with store.read_transaction() as old:
        rows = {r["id"]: dict(r) for r in old.execute("SELECT * FROM attempts WHERE runner_id='rn'")}
        with store.transaction() as c:
            named_task(c, "unrelated")
        assert count() == ({"two": (1, 1)}, 1)
        assert turns._step_counts(old, privacy.actor(ANA), rows) == {"two": (1, 1)}
    assert count() == ({"two": (1, 1)}, 0)


def test_rewritten_steps_and_an_expired_run_are_read_again(counted):
    store, count = counted
    with store.transaction() as c:
        run_row(c, "two")
        run_row(c, "gone", state="expired")
        step(c, "two", "call-1")
        step(c, "gone", "call-1")
    assert count() == ({"two": (1, 1), "gone": (1, 1)}, 1)
    with store.transaction() as c:
        step(c, "gone", "late")
        c.execute("DELETE FROM attempt_events WHERE attempt_id='two'")
        turns.forget_step_counts(c)
    assert count() == ({"two": (0, 0), "gone": (2, 2)}, 1)


def test_the_kept_names_are_bounded(counted, monkeypatch):
    store, count = counted
    with store.transaction() as c:
        for aid in ("one", "two"):
            run_row(c, aid)
            step(c, aid, "call-" + aid)
    monkeypatch.setattr(turns, "STEP_NAMES_LONGEST", 4)
    assert count()[1] == 1 and count()[1] == 0
    with store.transaction() as c:
        named_task(c, "unrelated")
    assert count()[1] == 1, "with no names kept, a new task has the steps read again"
    monkeypatch.setattr(turns, "STEP_NAMES_LONGEST", 1000)
    monkeypatch.setattr(turns, "STEP_NAMES_BYTES", 1)
    with store.transaction() as c:
        named_task(c, "another")
    count()
    with store.read() as c:
        assert not c.row_cache.values["step_counts"]


# ---- comments counted and the last one read


def test_a_merges_comment_count_is_what_the_comments_list_holds(store):
    with store.transaction() as c:
        tid = H.task_create(c, ANA.actor, "Annual refunds", "Broken.", "bot:ops", lint=False)["id"]
        other = H.task_create(c, ANA.actor, "Refund copy", "Words.", "bot:ops", lint=False)["id"]
        for n in range(3):
            H.task_comment(c, ANA.actor, tid, f"Note {n}", wake=False)
        room = H.task(c, tid)["conversation_id"]
        refs = [
            None,
            "[]",
            json.dumps({"task": tid}),
            json.dumps({"task": f"\t {tid}\n"}),
            json.dumps({"task": ["", 7, tid, other]}),
            json.dumps({"task": [other, tid]}),
            json.dumps({"task": " ", "task_id": tid}),
            json.dumps({"task": 7, "task_id": [tid]}),
            json.dumps({"task": other, "task_id": tid}),
            json.dumps({"task": {"id": tid}}),
        ]
        for n, ref in enumerate(refs):
            for kind, deleted in (("say", None), ("ask", None), ("say", AT)):
                c.execute(
                    "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at,refs,deleted_at) "
                    "VALUES(?,?,'human:ana',?,'Synthetic',?,?,?)",
                    (f"m-{n}-{kind}-{bool(deleted)}", room, kind, AT, ref, deleted),
                )
    with store.read() as c:
        for task in (tid, other):
            request = H.task_request(c, task)
            listed = [
                m for m in H.task_comments(c, task) if m["kind"] == "say" and m["id"] != (request or {}).get("id")
            ]
            with statements(c) as seen:
                assert task_merge._comments(c, task) == len(listed)
            assert not [sql for sql in seen if sql.startswith("SELECT * FROM messages")]
        assert task_merge._comments(c, tid) >= 7 and task_merge._comments(c, "no-such-task") == 0


def test_the_comments_of_a_tasks_own_room_are_counted_too(store):
    with store.transaction() as c:
        tid = H.task_create(c, ANA.actor, "Own room", "Words.", "bot:ops", lint=False)["id"]
        c.execute(
            "INSERT INTO conversations(id,kind,participants,created_at,task_id) VALUES('own','task','[]',?,?)",
            (AT, tid),
        )
        c.execute("UPDATE tasks SET conversation_id='own' WHERE id=?", (tid,))
        for n, ref in enumerate(["{}", None, json.dumps({"task": "elsewhere"})]):
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at,refs) "
                "VALUES(?,'own','human:ana','say','Synthetic',?,?)",
                (f"own-{n}", AT, ref),
            )
    with store.read() as c:
        assert task_merge._comments(c, tid) == len(H.task_comments(c, tid)) == 2


def test_a_tasks_page_reads_its_own_rooms_messages_once(api, store):
    with store.transaction() as c:
        tid = H.task_create(c, ANA.actor, "Own room", "Words.", "bot:ops", lint=False)["id"]
        secret = H.task_create(c, BEN.actor, "Hiring", "Private.", BEN.actor, private=True, lint=False)["id"]
        c.execute(
            "INSERT INTO conversations(id,kind,participants,created_at,task_id) VALUES('own','task','[]',?,?)",
            (AT, tid),
        )
        c.execute("UPDATE tasks SET conversation_id='own' WHERE id=?", (tid,))
        later = "2026-01-05T11:00:00.000Z"
        for n, (at, seq, ref, deleted) in enumerate(
            [
                (later, 1, None, None),  # written first, dated last
                (AT, 2, {"task": tid}, None),
                (AT, 3, None, None),  # the same time as the one before
                (AT, 4, None, AT),
                (AT, None, None, None),  # Tico's notice to the bot: no place on a person's timeline
                (AT, 5, {"task": secret}, None),
                (AT, 6, {"related_task": secret}, None),
            ]
        ):
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at,refs,seq,deleted_at) "
                "VALUES(?,'own','human:ana','say','Synthetic',?,?,?,?)",
                (f"own-{n}", at, encode(ref) if ref else None, seq, deleted),
            )
        c.execute("UPDATE messages SET seq=NULL WHERE id='own-4'")  # the insert numbers every row
    auth, bot = api.app.state.auth, Identity("bot:ops", "bot", "")
    with store.read_transaction() as c:
        room = [
            dict(r) for r in c.execute("SELECT rowid,* FROM messages WHERE conversation_id='own' ORDER BY rowid DESC")
        ]
        given = json.dumps(room)
        for who in (ANA, BEN, bot):
            plain = H.task_comments(c, tid, actor=privacy.actor(who))
            assert H.task_comments(c, tid, actor=privacy.actor(who), room=room) == plain and plain
            asked = {"actor": privacy.actor(who), "limit": 2}
            assert H.task_comments(c, tid, **asked, room=room) == H.task_comments(c, tid, **asked)
            pages = [
                privacy.page(c, who, "own", task_id=tid, auth=auth, room=rows, **more)
                for more in ({}, {"limit": 2}, {"before": "own-2"})
                for rows in (None, room)
            ]
            assert pages[::2] == pages[1::2] and pages[0]["messages"]
        assert json.dumps(room) == given, "neither changes the rows it is given"

    shown, seen = traced(api, lambda: get(api, f"tasks/{tid}"))
    assert [m["id"] for m in shown["comments"]] == ["own-1", "own-2", "own-4", "own-0"]
    assert shown["own_thread"] and "own-4" not in [m["id"] for m in shown["messages"]]
    whole = [sql for sql in seen if re.search(r"SELECT (rowid,)?\* FROM messages WHERE \(?conversation_id='own'", sql)]
    assert len(whole) == 1, whole


def test_an_old_dreams_summary_is_its_bots_last_words_without_the_whole_task(store):
    with store.transaction() as c:
        tid = H.task_create(c, ANA.actor, "Dream", "Look back.", "bot:ops", lint=False)["id"]
        for n in range(30):
            H.task_comment(c, "bot:ops", tid, f"Learned {n}", wake=False)
        row = H.task(c, tid)

    def last(who=ANA):
        with store.read_transaction() as c, statements(c) as seen:
            said = dream._last_said(c, who, row)
        return said, [sql for sql in seen if sql.startswith("SELECT * FROM messages WHERE (")]

    said, reads = last()
    assert said == "Learned 29" and len(reads) == 1 and "LIMIT" in reads[0]
    with store.transaction() as c:
        for n in range(80):
            H.task_comment(c, ANA.actor, tid, f"Thanks {n}", wake=False)
    assert last()[0] == "Learned 29", "past every bounded read, the whole task is read"
    with store.transaction() as c:
        c.execute("UPDATE messages SET deleted_at=? WHERE sender_id='bot:ops'", (AT,))
    assert last()[0] == ""


def test_a_dream_nobody_spoke_on_has_no_summary(store):
    with store.transaction() as c:
        tid = H.task_create(c, ANA.actor, "Dream", "Look back.", "bot:ops", lint=False)["id"]
        row = {**H.task(c, tid), "status": "done", "note": ""}
    with store.read_transaction() as c:
        assert dream.view(c, ANA, row)["dream"]["summary"] is None


# ---- the bot list


def cheaper(c, prefix, count):
    """`count` bots on Sonnet whose tasks run on Haiku, each with a repository; every third one has asked for an OK."""
    names = [f"{prefix}{n}" for n in range(count)]
    if not c.execute("SELECT 1 FROM pipelines WHERE id='eng'").fetchone():
        X.pipeline(c, "eng", "Engineering", WORK, manager=X.ANA)
    for n, slug in enumerate(names):
        X.bot(c, slug)
        own = {"name": slug, "status": "active", "runtime": "claude", "harness": "claude"}
        BS.write(c, slug, {**own, "model": "claude-sonnet-5-5", "task_model": HAIKU})
        c.execute("UPDATE bot_config SET repo=? WHERE bot=?", (f"acme/{slug}" if n % 2 else "", slug))
        if n % 3 == 0:
            task = X.new_task(c, X.ANA, "Work of " + slug, "eng", assignee="bot:" + slug)
            X.ok_ask(c, task["id"], "bot:" + slug, X.ANA, "OK the note", shows=X.shown(c, bot=slug))
    return names


def listed(api, who=ANA):
    """GET /api/v2/bots as the route answers it, by slug, and the statements its read transaction ran."""
    store, state, seen = api.app.state.store, api.app.state, []

    @contextmanager
    def traced():
        with store.read_transaction() as c, statements(c) as ran:
            yield c
            seen.extend(ran)

    deps = SimpleNamespace(store=SimpleNamespace(read_transaction=traced), auth=state.auth, settings=store.settings)
    request = SimpleNamespace(state=SimpleNamespace(identity=who), app=api.app)
    rows = cast("Any", list_bots(cast("Any", request), cast("Any", deps), None, None, None))
    return {row["slug"]: row for row in rows if row.get("slug")}, seen


def shapes(seen):
    """How often each statement ran, whatever its values."""
    out = {}
    for sql in seen:
        shape = re.sub(r"'(?:[^']|'')*'", "?", sql)
        out[shape] = out.get(shape, 0) + 1
    return out


def test_more_cheap_model_bots_cost_the_list_no_more_reads(api):
    company(api, "anthropic")
    store = api.app.state.store
    with store.transaction() as c:
        cheaper(c, "few", 3)
    listed(api)  # what the process keeps between requests is read once
    few = listed(api)[1]
    with store.transaction() as c:
        cheaper(c, "more", 9)
    listed(api)
    rows, many = listed(api)
    assert not [sql for sql in many if sql.startswith("SELECT repo FROM bot_config")]
    grew = {
        shape: (count, shapes(few).get(shape, 0))
        for shape, count in shapes(many).items()
        if count >= shapes(few).get(shape, 0) + 9
    }
    assert not grew, "read once more for each bot"
    owned = [sql for sql in many if "FROM tasks WHERE owner_id IN" in sql and "status='open'" in sql]
    assert len(owned) == 1, owned

    # Each warning is what that bot's own page works out alone.
    settings = store.settings
    with store.read_transaction() as c:
        for slug in [f"few{n}" for n in range(3)] + [f"more{n}" for n in range(9)]:
            config = BS.read(c, slug)
            alone = task_models.warning(c, settings, slug, config, task_models.of(config))
            assert rows[slug]["task_model_warning"] == alone, slug
        assert rows["few0"]["task_model_warning"]


def test_a_grant_beyond_the_bots_repository_still_warns_in_the_list(api, monkeypatch):
    from backend import bot_tools

    company(api, "anthropic")
    with api.app.state.store.transaction() as c:
        cheaper(c, "cheap", 3)
    real = bot_tools.listing

    def listing(c, settings, bot, **more):
        held = real(c, settings, bot, **more)
        own = {"id": "github", "service": "github", "identity": "acme/cheap1", "scope": {"repo": "acme/cheap1"}}
        extra = [{**own, "can": ["read", "write"]}] if bot in ("cheap1", "cheap2") else []
        return {**held, "tools": [*held["tools"], *extra]}

    monkeypatch.setattr(bot_tools, "listing", listing)
    rows = listed(api)[0]
    assert "can change acme/cheap1" in rows["cheap2"]["task_model_warning"]
    assert "acme/cheap1" not in rows["cheap1"]["task_model_warning"], "its own repository is not a stake"


def test_statuses_and_task_flow_from_one_read_show_what_two_reads_show(api):
    store = api.app.state.store
    with store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"everyone": True}, write={"people": ["ana"]})

        def task(title, requester, owner, private):
            return H.task_create(c, requester, title, "Do it.", owner, private=private, lint=False)["id"]

        task("Vendor list", "human:ana", "bot:ops", False)
        secret = task("Acme offer", "human:ana", "bot:ops", True)
        task("Own notes", "bot:ops", "bot:ops", True)
        task("Look at this", "bot:ops", "human:ana", True)
        task("Between bots", "bot:finance", "bot:ops", True)
        for bot in ("ops", "finance"):
            H.status_set(c, H.TICO_ACTOR, bot, state="idle", focus="Drafting", task_id=secret if bot == "ops" else None)

    def rows(c, who, *fields):
        slugs = ["finance", "ops"]
        visible = api.app.state.auth.task_sql(c, who)
        return bot_rows.BotRows(c, who, slugs, slugs, fields=set(fields) or None, visible_sql=visible)

    for who in (ANA, BEN):
        with store.read_transaction() as c:
            both = rows(c, who)
            status, flow = rows(c, who, "status"), rows(c, who, "task_flow")
            assert set(both.status_inputs) == set(status.status_inputs) == {"ops", "finance"}
            for bot in both.status_inputs:
                order = lambda task: task["id"]
                mine = sorted(both.status_inputs[bot]["tasks"], key=order)
                plain = sorted(status.status_inputs[bot]["tasks"], key=order)
                assert [{k: t[k] for k in p} for t, p in zip(mine, plain, strict=True)] == [dict(p) for p in plain]
            assert both.task_flow == flow.task_flow


def test_the_list_shows_a_synced_bot_as_its_own_page_does_with_no_read_of_its_config(api, monkeypatch):
    bots = [{"grok_id": "grok-" + name, "name": name} for name in ("Fresh", "Stale")]
    synced = post(api, "grokbot/sync", {"bots": bots, "source": "Acme"}, token="ana-test")["bots"]
    fresh, stale = (bot["slug"] for bot in synced)
    with api.app.state.store.transaction() as c:
        ids = {slug: H.resolve_bot(c, slug)["id"] for slug in (fresh, stale)}
        config = BS.read(c, ids[stale])
        BS.write(c, ids[stale], {**config, "grok": {**config["grok"], "last_sync": AT}})
    asked, one = [], read_cache.one  # not the statements run: the shared roster answers this one without any
    with monkeypatch.context() as patch:
        patch.setattr(read_cache, "one", lambda c, sql, args=(): asked.append((sql, *args)) or one(c, sql, args))
        rows = listed(api)[0]
    assert not [sql for sql, *args in asked if sql == agents.CONFIG_SQL and args[0] in ids.values()]
    assert (rows[fresh]["online"], rows[stale]["online"]) == (True, False)
    assert (rows[fresh]["agent"]["profile"], rows[stale]["agent"]["profile"]) == ("Fresh", "Stale")
    for slug, bid in ids.items():
        page = get(api, "bots/" + slug)
        with api.app.state.store.read_transaction() as c:
            alone = agents.presence(c, bid)
        for field in ("agent", "online"):
            assert rows[slug][field] == page[field] == alone[field]
