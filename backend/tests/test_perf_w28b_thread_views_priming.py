"""A thread's timeline reads what its restricted messages' checks need together, and the sidebar reads no task's tags.
Each check still decides for its own reader: every answer here equals the one the checks give reading one by one."""

import json

from backend import thread_views, threads
from backend.store import H
from backend.tests.helpers.api import post
from backend.tests.helpers.health_reads import counted
from backend.tests.helpers.read_batches import privacy_parties  # noqa: F401 - fixture
from backend.tests.helpers.thread_api import new_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 - fixture

ANA, BEN = "human:ana", "human:ben"


def _cite(c, place, source, name, i):
    """A restricted message in `place`: it names its own private task, answers its own message in `source` and carries
    its own run on that task. Ben owns the even ones' tasks, so he reads those; Ana reads them all."""
    task = H.task_create(c, ANA, f"Renewal {name} {i}", "Terms.", ANA if i % 2 else BEN, private=True, lint=False)["id"]
    asked = threads.post(c, ANA, source, f"Ask {name} {i}")["id"]
    said = threads.post(c, ANA, place, f"Secret {name} {i}")["id"]
    run = f"run-{name}-{i}"
    c.execute(
        "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES(?,?,'ops','completed',?,?)",
        ("job-" + run, asked, H.now(), run),
    )
    c.execute(
        "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,trigger,"
        "task_id,exit) VALUES(?,?,'ops','rn',0,?,'completed',?,?,'task',?,'ok')",
        (run, "job-" + run, run, H.now(), H.now(), task),
    )
    c.execute("UPDATE messages SET refs=?, restricted=1 WHERE id=?", (json.dumps({"task": task}), asked))
    c.execute(
        "UPDATE messages SET refs=?, in_reply_to=?, restricted=1 WHERE id=?",
        (json.dumps({"task": task, "turn_id": run}), asked, said),
    )
    return said


def _timeline(api, monkeypatch, thread_id, token):
    """The timeline's messages and how many statements the request ran, with no run's provenance shared from before."""
    path = f"/api/v2/threads/{thread_id}/timeline"
    counted(api, monkeypatch, path, token)  # warm: the writes before it emptied the store's own caches
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE provenance_clock SET value=value+1 WHERE id=1")
    body, statements = counted(api, monkeypatch, path, token)
    return body["messages"], statements


def _both_ways(api, monkeypatch, thread_id, token):
    """The timeline's messages, the same read together or one by one, and the statements each way ran."""
    together, primed = _timeline(api, monkeypatch, thread_id, token)
    with monkeypatch.context() as patched:
        patched.setattr(thread_views, "_prime_restricted", lambda c, rows: None)
        alone, unprimed = _timeline(api, monkeypatch, thread_id, token)
    assert together == alone
    return together, primed, unprimed


def _assert_flat(counts, added):
    """`added` more restricted messages cost less than one statement each together, and at least one each alone."""
    for token, ((few, few_alone), (many, many_alone)) in counts.items():
        assert many - few < added <= many_alone - few_alone, (token, counts)


def test_restricted_messages_in_a_thread_and_its_branch_are_read_together(api, monkeypatch):
    monkeypatch.setattr(threads, "BRANCH_TAIL", 8)  # the larger branch has rows only its counts check
    source, room = new_thread(api, title="Asks")["id"], new_thread(api, title="Renewals")["id"]
    parent = say(api, room, "Parent")
    sub = new_thread(api, title="Details", parent_message_id=parent["id"])["id"]
    counts, size = {"ana-test": [], "ben-test": []}, 0
    for total in (4, 16):
        with api.app.state.store.transaction() as c:
            for i in range(size, total):
                _cite(c, room, source, "room", i)
                _cite(c, sub, source, "sub", i)
        size, older = total, max(0, total - 8)
        for token, step in (("ana-test", 1), ("ben-test", 2)):  # Ben reads every second one
            rows, *ran = _both_ways(api, monkeypatch, room, token)
            counts[token].append(ran)
            shown = {f"Secret room {i}" for i in range(0, total, step)}
            shown |= {f"Secret sub {i}" for i in range(older, total, step)}
            assert {r["body"] for r in rows if r.get("body")} == {"Parent"} | shown
            assert sum(bool(r.get("hidden")) for r in rows) == (step - 1) * (total + total - older) // 2
            branch = next(r for r in rows if r["id"] == parent["id"])["sub_thread"]
            assert (branch["count"], branch["more"]) == (total // step, older // step)
    _assert_flat(counts, added=24)


def test_quoted_restricted_messages_are_read_together(api, monkeypatch):
    source, room = new_thread(api, title="Asks")["id"], new_thread(api, title="Answers")["id"]
    counts, quoted = {"ana-test": [], "ben-test": []}, []
    for total in (2, 8):
        with api.app.state.store.transaction() as c:
            for i in range(len(quoted), total):
                quoted.append(_cite(c, source, source, "quoted", i))
                answer = threads.post(c, ANA, room, f"Answer {i}")["id"]
                # The answer itself stays unrestricted, so only its quote is checked.
                c.execute("UPDATE messages SET in_reply_to=? WHERE id=?", (quoted[i], answer))
        for token, step in (("ana-test", 1), ("ben-test", 2)):
            rows, *ran = _both_ways(api, monkeypatch, room, token)
            counts[token].append(ran)
            assert [r["body"] for r in rows] == [f"Answer {i}" for i in range(total)]
            for i, quote in enumerate(r["reply_to"] for r in rows):
                if i % step:
                    assert quote == {"id": quoted[i], "hidden": True}
                else:
                    assert (quote["id"], quote["excerpt"]) == (quoted[i], f"Secret quoted {i}")
    _assert_flat(counts, added=6)


def test_the_sidebar_reads_no_task_tags(api, monkeypatch):
    rooms = set()
    for i in range(3):
        task = post(api, "tasks", {"owner": BEN, "title": f"Contract {i}", "body": "Details."})
        say(api, task["conversation_id"], "Update")  # unread for Ben, which lists the task's thread
        rooms.add(task["conversation_id"])

    def listed():
        trace = []
        body, _ = counted(api, monkeypatch, "/api/v2/threads", "ben-test", trace=trace)
        return body, sum("task_tags" in statement for statement in trace)

    body, tag_reads = listed()
    assert rooms <= {row["id"] for row in body["threads"]} and tag_reads == 0
    prime = H.prime_tasks
    monkeypatch.setattr(H, "prime_tasks", lambda c, ids, with_tags=True: prime(c, ids))
    with_tags, tag_reads = listed()
    assert with_tags == body and tag_reads > 0
