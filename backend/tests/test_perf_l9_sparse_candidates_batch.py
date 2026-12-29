"""Cost and parity of sparse Catch up reads, heartbeat writes and the scheduler's outage probe."""

from contextlib import contextmanager

import pytest

from backend import models, read_cache, scheduler, source_outages, thread_rail, thread_reads, threads
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import assign, runner
from backend.tests.helpers.start_places import overload
from backend.tests.helpers.statement_scope import measuring, recorder
from backend.tests.helpers.thread_seed import members_thread
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 - the assignments use bot slugs

READER = "human:ben"
NOISE = 2600


@contextmanager
def measure(c):
    sql = []
    steps = 0

    def tick():
        nonlocal steps
        steps += 100

    c.set_trace_callback(recorder(sql))
    c.set_progress_handler(tick, 100)
    try:
        with measuring(sql):
            yield sql, lambda: steps
    finally:
        c.set_progress_handler(None, 0)
        c.set_trace_callback(None)


def posts(c, tid, ids, sender="bot:ops"):
    c.executemany(
        "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at) VALUES (?,?,?,'say','Update',?)",
        [(mid, tid, sender, H.now()) for mid in ids],
    )


def deliver(c, mid, copied_thread=None):
    c.execute(
        "INSERT INTO message_deliveries(id,message_id,recipient,thread_id,mode,reason,state,created_at,updated_at) "
        "VALUES(?,?,?,?,'none','mention','pending',?,?)",
        (mid, mid, READER, copied_thread, H.now(), H.now()),
    )


def oracle(c, tid, after, limit):
    return [
        list(r)
        for r in c.execute(
            f"SELECT m.id,m.seq FROM messages m WHERE m.conversation_id=? AND m.seq>? AND {threads.unread_message_sql()} "
            "ORDER BY m.seq LIMIT ?",
            (tid, after, READER, READER, limit),
        )
    ]


@pytest.mark.parametrize("analyzed", [False, True])
def test_sparse_seek_checks_delivery_before_reading_message_rows(api, analyzed):
    tid = members_thread(api, (READER,))
    other = members_thread(api, (READER,))
    with api.app.state.store.transaction() as c:
        posts(c, other, (f"old-{i}" for i in range(threads.MANY_DELIVERIES + 1)))
        c.execute(
            "INSERT INTO message_deliveries(id,message_id,recipient,thread_id,mode,reason,state,created_at,updated_at) "
            "SELECT id,id,?,conversation_id,'none','mention','read',created_at,created_at FROM messages "
            "WHERE conversation_id=?",
            (READER, other),
        )
        posts(c, tid, (f"log-{i}" for i in range(NOISE)))
        posts(c, tid, ["missing-copy", "deleted"])
        posts(c, tid, ["person"], "human:ana")
        posts(c, tid, ["stale-copy", "withdrawn"])
        deliver(c, "stale-copy", other)
        for mid in ("missing-copy", "deleted", "withdrawn"):
            deliver(c, mid)
        c.execute("UPDATE messages SET withdrawn_at=? WHERE id='withdrawn'", (H.now(),))
        c.execute("UPDATE messages SET deleted_at=? WHERE id='deleted'", (H.now(),))
        if analyzed:
            c.execute("ANALYZE")
        elif c.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_stat1'").fetchone():
            c.execute("DELETE FROM sqlite_stat1")
            c.execute("ANALYZE sqlite_schema")
        batch = thread_rail._NewMessages(c, threads.actor_viewer(c, READER), [])
        assert threads._many_deliveries(c, batch.v)
        want = oracle(c, tid, 0, batch.per)
        assert [mid for mid, _ in want] == ["missing-copy", "person", "stale-copy"]
        with measure(c) as (sql, steps):
            got = dict(batch._sparse_candidates({tid: (0, [])}))[tid]
        assert got == want
        plan = [r[3] for q in sql for r in c.execute("EXPLAIN QUERY PLAN " + q)]
        print(f"analyzed={analyzed} SQL={len(sql)} steps~{steps()} candidates={got} plan={plan}")
        searches = [p for p in plan if p.startswith("SEARCH ")]
        sequence = [i for i, p in enumerate(searches) if "COVERING INDEX messages_thread_seq" in p and "seq>?" in p]
        delivery = [
            i
            for i, p in enumerate(searches)
            if "COVERING INDEX message_deliveries_recipient" in p and "message_id=?" in p
        ]
        message = [i for i, p in enumerate(searches) if "USING INTEGER PRIMARY KEY (rowid=?)" in p]
        assert sequence and delivery and message and sequence[0] < delivery[0] < message[0], plan
        assert steps() < 14 * NOISE


def test_sparse_refills_reuse_only_this_snapshots_unread_deliveries(api):
    tid = members_thread(api, (READER,))
    other = members_thread(api, (READER,))
    with api.app.state.store.transaction() as c:
        posts(c, tid, ["seen", "prefix", "later", "deleted", "withdrawn", "history"])
        posts(c, tid, ["person"], "human:ana")
        posts(c, tid, ["own"], READER)
        posts(c, tid, ["earlier-id", "tail", "new"])
        posts(c, other, ["elsewhere"])
        for mid in ("tail", "earlier-id", "history", "withdrawn", "deleted", "prefix", "seen", "elsewhere"):
            deliver(c, mid)
        deliver(c, "later", other)
        c.execute("UPDATE messages SET deleted_at=? WHERE id='deleted'", (H.now(),))
        c.execute("UPDATE messages SET withdrawn_at=? WHERE id='withdrawn'", (H.now(),))
        c.execute("UPDATE messages SET refs=? WHERE id='history'", ('{"import":true}',))
        c.execute("UPDATE conversations SET last_unread_seq=last_seq WHERE id IN (?,?)", (tid, other))
        seen, prefix = c.execute("SELECT seq FROM messages WHERE id IN ('seen','prefix') ORDER BY seq").fetchall()
        c.execute("UPDATE thread_followers SET last_read_seq=? WHERE actor=? AND thread_id=?", (seen[0], READER, tid))
        v = threads.actor_viewer(c, READER)
        batch = thread_rail._NewMessages(c, v, [])
        batch.per = 3

        def page(after, head):
            return dict(batch._sparse_candidates({tid: (after, head)}))[tid]

        want = oracle(c, tid, seen[0], batch.per)
        assert [mid for mid, _ in want] == ["prefix", "later", "person"]
        rest = oracle(c, tid, want[-1][1], batch.per)
        assert [mid for mid, _ in rest] == ["earlier-id", "tail"]
        with measure(c) as (sql, steps):
            thread_reads.unread_candidates(c, v, [tid])
            key = ("thread_reads.delivered_unread", READER)
            assert key in read_cache.cache(c)
            sql.clear()
            start = steps()
            assert page(prefix[0], [["prefix", prefix[0]]]) == want
            assert page(want[-1][1], []) == rest
            walks = sum("FROM message_deliveries d " in q for q in sql)
            print(f"two cached reads SQL={len(sql)} delivery walks={walks} steps~{steps() - start}")
            assert walks == 0 and len(sql) == 2
            deliver(c, "new")
            assert key not in read_cache.cache(c)
            sql.clear()
            fresh = page(rest[-1][1], [])
            assert fresh == oracle(c, tid, rest[-1][1], batch.per) and fresh[0][0] == "new"
            assert any("FROM message_deliveries d " in q for q in sql)


@pytest.mark.parametrize(
    "change", ["closed_at='closed'", "archived_at='archived'", "root_id=NULL", "last_unread_seq=0"]
)
def test_sparse_attention_thread_absent_from_unread_walk_still_gets_its_delivery(api, change):
    tid = members_thread(api, (READER,))
    with api.app.state.store.transaction() as c:
        posts(c, tid, ["attention"])
        deliver(c, "attention")
        c.execute("UPDATE conversations SET last_unread_seq=last_seq WHERE id=?", (tid,))
        c.execute(f"UPDATE conversations SET {change} WHERE id=?", (tid,))
        v = threads.actor_viewer(c, READER)
        batch = thread_rail._NewMessages(c, v, [])
        thread_reads.unread_candidates(c, v, [tid])
        got = dict(batch._sparse_candidates({tid: (0, [])}))[tid]
        assert got == oracle(c, tid, 0, batch.per) and got


def test_heartbeat_batches_assigned_instructions_and_preserves_unchanged_timestamp(api):
    machine = runner(api)
    rid = machine["runner_id"]
    who = Identity(f"runner:{rid}", "runner", runner_id=rid)
    for bot in ("ops", "finance"):
        assign(api, machine, bot)
    with api.app.state.store.transaction() as c:
        # A SQLite trace records a statement for every row even when the driver takes one batch.
        class RecordWrites:
            def __getattr__(self, name):
                return getattr(c, name)

            def execute(self, sql, parameters=()):
                if "INSERT INTO bot_agent_instructions" in sql:
                    singles.append(parameters)
                return c.execute(sql, parameters)

            def executemany(self, sql, parameters):
                if "INSERT INTO bot_agent_instructions" in sql:
                    batches.append(parameters)
                return c.executemany(sql, parameters)

        singles, batches = [], []

        def beat(instructions):
            singles.clear()
            batches.clear()
            body = models.Heartbeat(version="test", platform="test", agent_instructions=instructions)
            api.app.state.execution.heartbeat(RecordWrites(), who, body)
            print(f"instructions execute={len(singles)} executemany={len(batches)}")
            assert not singles
            return batches

        def stored():
            return [
                tuple(r)
                for r in c.execute("SELECT bot,content,runner_id,updated_at FROM bot_agent_instructions ORDER BY bot")
            ]

        (rows,) = beat({"ops": "first", "away": "unassigned", "finance": "second"})
        now = rows[0][3]
        assert rows == [("ops", "first", rid, now), ("finance", "second", rid, now)]
        assert stored() == sorted(rows)
        c.execute("UPDATE bot_agent_instructions SET updated_at='old'")
        (changed,) = beat({"ops": "first", "finance": "revised"})
        assert stored() == [("finance", "revised", rid, changed[1][3]), ("ops", "first", rid, "old")]
        assert beat({"ops": "x" * 100_001, "away": "unassigned"}) == []
        assert stored()[1] == ("ops", "first", rid, "old")


def test_outage_probe_skips_revoked_runners_but_still_finishes_their_incidents(api):
    revoked = runner(api, label="Retired")["runner_id"]
    active = runner(api, label="Active")
    store = api.app.state.store
    with store.transaction() as c:
        source_outages.observe(c, "computer:" + revoked, "Computer capacity")
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), revoked))
        with measure(c) as (sql, _):
            assert scheduler._source_outages_due(c)
        probes = [q for q in sql if "SELECT id,performance FROM runners" in q]
        print(f"outage probes={len(probes)}")
        assert len(probes) == 1 and active["runner_id"] in probes[0] and revoked not in probes[0]
        source_outages.sync(c, store.settings)
        assert not scheduler._source_outages_due(c)
    overload(api, active)
    with store.read() as c:
        assert scheduler._source_outages_due(c)
