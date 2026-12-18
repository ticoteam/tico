"""The typed refs keys a message is routed, queued and fenced by (`message_refs`, migration 0051)."""

from backend.enqueue import _sql_zero
from backend.store import H


def _typed(api, refs):
    with api.app.state.store.transaction() as c:
        mid = H.new_id()
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at) "
            "VALUES(?,NULL,'human:ana','human:ben','say','words',?,?)",
            (mid, refs, H.now()),
        )
        row = c.execute(
            "SELECT ref_task_id, ref_wake, ref_quiet, ref_command, ref_live_kind FROM message_refs WHERE id=?", (mid,)
        ).fetchone()
        assert c.execute("SELECT count(*) FROM message_refs WHERE id=?", (mid,)).fetchone()[0] == 1
    return tuple(row)


TYPED_KEYS = [
    (None, (None, None, 0, 0, None)),
    ("{}", (None, None, 0, 0, None)),
    ('{"task":"t1","wake":"status_check"}', ("t1", "status_check", 0, 0, None)),
    ('{"task":["t2","t3"]}', ("t2", None, 0, 0, None)),  # a list names its first task, as _task_ref
    ('{"task_id":"t4"}', (None, None, 0, 0, None)),  # only `task` is the message's own task key
    ('{"command":true,"live":{"kind":"transcript"}}', (None, None, 0, 1, "transcript")),
    ('{"quiet":true}', (None, None, 1, 0, None)),
    ("[1,2]", (None, None, 0, 0, None)),
    ('{"task":"t5","depth":Infinity}', ("t5", None, 0, 0, None)),  # JSON5 json_extract reads (Python writes Infinity)
]
QUIET_SPELLINGS = ["true", "false", "0", "0.0", "1", '""', '"no"', "[]", "{}", "null", "NaN", "Infinity", "-Infinity"]


def test_message_refs_types_the_routing_keys_and_ref_quiet_is_the_queue_s_own_rule(api):
    import json

    for refs, want in TYPED_KEYS:
        assert _typed(api, refs) == want, refs
    for quiet in QUIET_SPELLINGS:
        assert _typed(api, '{"quiet":' + quiet + "}")[2] == (0 if _sql_zero(json.loads(quiet)) else 1), quiet


def test_ref_task_id_sql_finds_the_rows_ref_task_id_names_through_the_task_index(api):
    """H.ref_task_id_sql is `ref_task_id = :task` read through messages_refs_task: a string ref, a list whose first
    element is the task (however it was spaced), and never a list naming it later or a task whose id starts the same."""
    spellings = [refs for refs, _ in TYPED_KEYS] + [
        '{"task":["t1"]}',
        '{"task": [ "t1" , "t2" ]}',
        '{"task":["t10","t1"]}',
        '{"task":"t10"}',
        '{"task":"t1\\"x"}',
    ]
    for refs in spellings:
        _typed(api, refs)
    with api.app.state.store.read() as c:
        for task in ("t1", "t2", "t3", "t5", "t10", 't1"x', "t"):
            want = {r[0] for r in c.execute("SELECT id FROM message_refs WHERE ref_task_id=?", (task,))}
            got = {
                r[0] for r in c.execute(f"SELECT id FROM message_refs m WHERE {H.ref_task_id_sql()}", {"task": task})
            }
            assert got == want, task
        plan = " ".join(
            r[3]
            for r in c.execute(
                f"EXPLAIN QUERY PLAN SELECT id FROM message_refs m WHERE {H.ref_task_id_sql()}", {"task": "t1"}
            )
        )
        assert "messages_refs_task" in plan and "SCAN" not in plan, plan
