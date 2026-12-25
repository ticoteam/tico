"""Resolving a task id, a walk up a task's parents, a reader check, a run's session key, a page's container and a file's
activity log read the task's row and never its tags, with the answer each reader gets unchanged."""

import json
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from backend import execution as E
from backend import page_access, reach, reconnects
from backend import task_privacy as privacy
from backend import task_relations as TR
from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.helpers.api import claim, headers, post
from backend.tests.helpers.run_triggers import machine, start
from backend.tests.helpers.task_privacy_reads import traced

ANA = Identity("human:ana", "owner", "ana@acme.example")
BEN = Identity("human:ben", "human", "ben@acme.example")
CARA = Identity("human:cara", "human", "cara@acme.example")
OPS = Identity("bot:ops", "bot")
LONG_AGO, FAR_OFF = "2020-01-01T00:00:00Z", "2999-01-01T00:00:00Z"


@contextmanager
def statements(c):
    """What `c` runs. Setting a trace starts the read cache again, so each test primes and reads inside one."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def tag_reads(seen):
    return [s for s in seen if "task_tags" in s]


def message(c, mid, cid, sender=BEN.actor, at=LONG_AGO):
    c.execute(
        "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at) "
        "VALUES(?,?,?,'bot:ops','say','Hello','{}',?)",
        (mid, cid, sender, at),
    )


def job(c, mid, state="queued"):
    c.execute(
        "INSERT INTO jobs(id,message_id,bot_id,state,created_at) VALUES(?,?,'ops',?,?)",
        ("job-" + mid, mid, state, LONG_AGO),
    )


@pytest.fixture
def store(api):
    return api.app.state.store


@pytest.fixture
def tasks(store):
    """{title: task}, each tagged: an open and a private one of Ben's, and an open one Ops owns."""
    made = {}
    with store.transaction() as c:
        for title, owner, private in (("open", BEN.actor, 0), ("private", BEN.actor, 1), ("bot", OPS.actor, 0)):
            made[title] = H.task_create(c, BEN.actor, title, "Body", owner, private=bool(private), lint=False)
            c.execute(
                "INSERT INTO tags(id,key,label,created_at,updated_at) VALUES(?,?,?,?,?)",
                ("tag-" + title, "tag-" + title, title, H.now(), H.now()),
            )
            c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES(?,?)", (made[title]["id"], "tag-" + title))
    return made


def tag_readers(monkeypatch):
    """(file, function) of every caller of H.task from here on: each one asks for the task's tags."""
    asked, original = set(), H.hydrate_task_tags

    def hydrate(conn, rows):
        caller = sys._getframe(2).f_code  # who called H.task
        asked.add((Path(caller.co_filename).name, caller.co_name))
        return original(conn, rows)

    monkeypatch.setattr(H, "hydrate_task_tags", hydrate)
    return asked


def test_a_task_id_resolves_without_its_tags(api, store, tasks):
    auth, row = api.app.state.auth, tasks["open"]
    with store.read_transaction() as c, statements(c) as seen:
        assert auth.resolve_task(c, CARA, row["id"]) == row["id"]
        # Whether the caller may read it is auth.task's to decide, so the id alone still resolves.
        assert auth.resolve_task(c, CARA, tasks["private"]["id"]) == tasks["private"]["id"]
        assert seen and not tag_reads(seen)
        number = c.execute("SELECT number FROM tasks WHERE id=?", (row["id"],)).fetchone()[0]
        for typed in (row["id"][:-3], f"#{number}", str(number)):
            assert auth.resolve_task(c, CARA, typed) == row["id"]
        assert [t["key"] for t in H.task(c, row["id"])["tags"]] == ["tag-open"]


def test_a_tasks_comments_are_the_same_by_id_prefix_and_number(api, store, tasks, monkeypatch):
    row = tasks["open"]
    with store.transaction() as c:
        message(c, "hello", row["conversation_id"])
        number = c.execute("SELECT number FROM tasks WHERE id=?", (row["id"],)).fetchone()[0]
    asked = tag_readers(monkeypatch)

    def comments(ident, expected=200):
        r = api.get(f"/api/v2/tasks/{ident}/comments", headers=headers("cara-test"))
        assert r.status_code == expected, r.text
        return r.json().get("comments")

    found = comments(row["id"])
    assert "hello" in {m["id"] for m in found}
    assert comments(row["id"][:-3]) == comments(f"%23{number}") == comments(number) == found
    comments(tasks["private"]["id"], expected=404)
    assert ("auth.py", "resolve_task") not in asked


def test_a_number_names_a_task_only_to_who_may_read_it_and_only_when_it_cannot_be_an_ids_start(api, store, tasks):
    auth = api.app.state.auth
    with store.transaction() as c:
        c.execute("UPDATE tasks SET number=7654321 WHERE id=?", (tasks["private"]["id"],))
        c.execute("UPDATE tasks SET number=87654321 WHERE id=?", (tasks["open"]["id"],))
    with store.read_transaction() as c:
        for typed in ("7654321", "#7654321"):
            with pytest.raises(Problem, match=f"No task {typed}"):
                auth.resolve_task(c, CARA, typed)
        assert auth.resolve_task(c, CARA, "#87654321") == tasks["open"]["id"]
        with pytest.raises(Problem, match="Task not found"):  # eight digits can be the start of an id
            auth.resolve_task(c, CARA, "87654321")


def test_a_walk_up_a_tasks_parents_reads_no_tags(store, tasks):
    with store.transaction() as c:
        middle = H.task_create(c, ANA.actor, "middle", "Body", ANA.actor, lint=False)["id"]
        child = H.task_create(c, ANA.actor, "child", "Body", ANA.actor, lint=False)["id"]
        TR._insert(c, H.TICO_ACTOR, child, middle, "parent", H.now())
        TR._insert(c, H.TICO_ACTOR, middle, tasks["open"]["id"], "parent", H.now())
    with store.read_transaction() as c, statements(c) as seen:
        row = H.task_untagged(c, child)
        assert H.task_ancestor_party(c, BEN.actor, row) is True  # two levels up
        assert H.task_ancestor_party(c, CARA.actor, row) is False
        assert not tag_reads(seen)


def test_queued_messages_prime_their_tasks_tags_in_one_read(store, tasks):
    """The claim asks verify_waits of each queued job's task, which reads the whole task and none of its tags, so
    neither priming the queue nor the checks after it read any."""
    pair = [tasks["open"], tasks["private"]]
    with store.transaction() as c:
        for row, failed_at in zip(pair, (LONG_AGO, FAR_OFF), strict=True):
            message(c, "to-" + row["title"], row["conversation_id"], at="2021-01-01T00:00:00Z")
            c.execute(
                "INSERT INTO task_reconnects(task_id,key,bot,owner,service,label,person,fix,created_at) "
                "VALUES(?,'verify:rn:codex:_default','ops',?,'codex','Codex',?,?,?)",
                (row["id"], BEN.actor, BEN.actor, json.dumps({"failed_at": failed_at}), LONG_AGO),
            )
    with store.read_transaction() as c, statements(c) as seen:
        queued = c.execute("SELECT * FROM messages WHERE id IN ('to-open','to-private') ORDER BY id").fetchall()
        privacy.prime_queued(c, queued)
        # Ben wrote on the open task after its refusal, so only the private one still waits.
        assert [reconnects.verify_waits(c, row["id"]) for row in pair] == [False, True]
        for reader, reads in ((BEN, [True, True]), (CARA, [True, False])):
            assert [privacy.message_readable(c, reader.actor, m) for m in queued] == reads
        assert seen and not tag_reads(seen)


def test_a_bot_adds_readers_to_its_own_task_only_and_no_tag_is_read(api, store, tasks):
    r = api.put("/api/v2/reach/settings/*", json={"mode": "closed"}, headers=headers())
    assert r.status_code == 200, r.text
    with store.read_transaction() as c, statements(c) as seen:
        own, other = tasks["bot"]["id"], tasks["open"]["id"]
        privacy.require_readers(c, OPS, own, ["human:eve"], own)
        with pytest.raises(reach.Refused):
            privacy.require_readers(c, OPS, other, ["human:eve"], other)
        assert seen and not tag_reads(seen)


def test_a_runs_session_key_is_its_tasks_without_its_tags(store, tasks, monkeypatch):
    config = {"session": "bot"}

    def run(title, mid=None):
        return {"computer_session_key": None, "lane": "main", "message_id": mid, "task_id": tasks[title]["id"]}

    keys = {"open": "bot", "private": "task:" + tasks["private"]["id"]}
    with store.transaction() as c:
        for title in keys:
            message(c, "to-" + title, tasks[title]["conversation_id"])
    with store.read_transaction() as c, statements(c) as seen:
        assert {title: E.run_session_key(c, "ops", config, run(title)) for title in keys} == keys
        assert seen and not tag_reads(seen)
    # A run whose message still stands also asks what its thread is, which reads the task for itself.
    asked = tag_readers(monkeypatch)
    with store.read_transaction() as c:
        assert {title: E.run_session_key(c, "ops", config, run(title, "to-" + title)) for title in keys} == keys
    assert ("execution_claims.py", "run_session_key") not in asked


def test_a_turn_its_task_ended_before_is_told_without_the_tasks_tags(api, store, tasks):
    post(api, f"tasks/{tasks['bot']['id']}/move", {"to": "closed", "why": "Not needed"}, token="ben-test")
    cases = {
        "before-close": ("bot", H.TICO_ACTOR, LONG_AGO, True),
        "after-close": ("bot", H.TICO_ACTOR, FAR_OFF, False),
        "from-ben": ("bot", BEN.actor, LONG_AGO, False),
        "still-open": ("open", H.TICO_ACTOR, LONG_AGO, False),
    }
    with store.transaction() as c:
        for mid, (title, sender, at, _) in cases.items():
            message(c, mid, tasks[title]["conversation_id"], sender, at)
            job(c, mid, "leased")
    with store.read_transaction() as c, statements(c) as seen:
        for mid, (_, _, _, ended) in cases.items():
            assert E.finished_before_start(c, {"state": "leased", "job_id": "job-" + mid}) is ended, mid
        assert seen and not tag_reads(seen)


def test_a_bots_held_work_names_only_the_tasks_its_reader_reads(api, store, tasks):
    with store.transaction() as c:
        for title in ("open", "private"):
            for state in ("uncertain", "queued"):
                message(c, f"{state}-{title}", tasks[title]["conversation_id"], H.TICO_ACTOR)
                job(c, f"{state}-{title}", state)
    with store.read_transaction() as c, statements(c) as seen:
        count, titles = E.held_back(c, BEN, api.app.state.auth, "ops")
        assert (count, set(titles)) == (2, {"open", "private"})
        assert E.held_back(c, CARA, api.app.state.auth, "ops") == (1, ["open"])
        assert seen and not tag_reads(seen)


def test_a_pages_container_is_its_tasks_title_without_its_tags(store, tasks):
    private, open_ = tasks["private"]["id"], tasks["open"]["id"]
    rows = [
        {"scope": "task:" + private, "task_id": None, "bot_id": "ops"},
        {"scope": "", "task_id": open_, "bot_id": "ops"},
        {"scope": "task:gone", "task_id": None, "bot_id": "ops"},
    ]
    expected = [
        {"kind": "task", "id": private, "label": "private"},
        {"kind": "task", "id": open_, "label": "open"},
        {"kind": "task", "id": "gone", "label": "Task"},
    ]
    with store.read_transaction() as c, statements(c) as seen:
        assert [page_access.container_info(c, row) for row in rows] == expected
        assert seen and not tag_reads(seen)
    with store.read_transaction() as c, statements(c) as seen:
        page_access.prime_containers(c, rows)
        primed = len(seen)
        assert [page_access.container_info(c, row) for row in rows] == expected
        assert len(seen) == primed and not tag_reads(seen)


def test_a_files_activity_shows_each_reader_their_tasks_without_the_tags(api, store, tasks):
    with store.transaction() as c:
        c.execute(
            "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) "
            "VALUES('blob','bot:ops','blob',1,'note.txt','text/plain',?)",
            (H.now(),),
        )
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,current_version,"
            "first_activity_at,last_activity_at) "
            "VALUES('note','ops','bot','note','note','file','text/plain','tico_blob',1,?,?)",
            (H.now(), H.now()),
        )
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at) "
            "VALUES('note',1,'blob','blob',1,'note.txt','text/plain','bot:ops',?)",
            (H.now(),),
        )
        for title in ("open", "private"):
            c.execute(
                "INSERT INTO bot_file_activity(file_id,actor,action,task_id,created_at) "
                "VALUES('note','bot:ops','read',?,?)",
                (tasks[title]["id"], H.now()),
            )
    for who, titles in ((BEN, ["private", "open"]), (CARA, ["open"])):
        log, seen = traced(api, lambda who=who: api.app.state.files.activity_log(who, "note"))
        assert [r["task_id"] for r in log["activity"]] == [tasks[title]["id"] for title in titles]
        assert seen and not tag_reads(seen)


def test_a_private_runs_status_focus_names_its_task_without_reading_tags(api, monkeypatch):
    r = machine(api)
    private = post(api, "tasks", {"owner": "ops", "title": "Private audit", "body": "Quiet.", "private": True})
    attempt = claim(api, r)
    start(api, r, attempt)
    asked = tag_readers(monkeypatch)
    status = post(api, "bots/ops/status", {"state": "running", "focus": "Reviewing"}, attempt["token"])
    assert status["task_id"] == private["id"]
    assert ("bot_status_routes.py", "work") not in asked
    assert not asked
