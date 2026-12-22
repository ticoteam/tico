"""Wave 28A: a task's page and a conversation read only the runs around their messages, check each message once, read no
tags nobody shows and parse each step once, with every reader's answer unchanged."""

import copy
import json
from collections import Counter
from contextlib import contextmanager

import pytest

from backend import task_privacy as privacy
from backend import task_reads, turns
from backend.auth import Identity
from backend.store import H, Problem, encode
from backend.tests.helpers.api import get, restrict
from backend.tests.helpers.task_privacy_reads import traced

ANA = Identity("human:ana", "owner", "ana@acme.example")
BEN = Identity("human:ben", "human", "ben@acme.example")
CARA = Identity("human:cara", "human", "cara@acme.example")
DAY = "2026-01-05T"


def _runner(c):
    c.execute(
        "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('rn','Mac','ana','th',?)", (H.now(),)
    )


def _run(c, aid, mid, began, ended, state="completed", started=True):
    """Ops's run `aid` for the message `mid`."""
    c.execute(
        "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES(?,?,'ops','completed',?,?)",
        ("job-" + aid, mid, began, aid),
    )
    c.execute(
        "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,"
        "started_at,finished_at) VALUES(?,?,'ops','rn',0,?,?,?,?,?,?)",
        (aid, "job-" + aid, aid, state, began, began, began if started else None, ended),
    )


def _asked(c, room, mid, sender, at):
    c.execute(
        "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at) "
        "VALUES(?,?,?,'bot:ops','say','Hello','{}',?)",
        (mid, room, sender, at),
    )
    return mid


def _steps(c, read):
    """What `read()` gives, and how many steps SQLite took for it: work that does not depend on the computer."""
    taken = [0]

    def step():
        taken[0] += 1

    c.set_progress_handler(step, 1)
    try:
        return read(), taken[0]
    finally:
        c.set_progress_handler(None, 0)


def test_a_loose_message_finds_its_run_without_reading_the_bots_older_ones(api):
    with api.app.state.store.transaction() as c:
        _runner(c)
        room = H.open_conversation(c, "human:ana", ["human:ana", "bot:ops"], subject="Launch")["id"]
        for aid, sender, began, ended, state in (
            ("by-bot", "bot:finance", "10:00", "10:10", "completed"),
            ("by-keeper", "keeper", "11:00", "11:10", "completed"),
            ("folded", "bot:finance", "12:00", "12:10", "completed"),
            ("live", "bot:finance", "13:00", None, "running"),
            ("never-started", "human:ana", "14:00", None, "failed"),
        ):
            at = DAY + began
            _run(c, aid, _asked(c, room, "for-" + aid, sender, at), at, ended and DAY + ended, state, state != "failed")
        c.execute(
            "INSERT INTO attempt_inputs(attempt_id,message_id) VALUES('folded',?)",
            (_asked(c, room, "typed", "human:ana", DAY + "12:01"),),
        )

        def marks():
            loose = [
                {"sender_id": "bot:ops", "recipient_id": "human:ana", "kind": "say", "created_at": DAY + at}
                for at in ("09:00", "10:05", "10:10", "10:30", "11:05", "12:05", "13:05", "14:05")
            ]
            turns.mark_prompts(c, loose)
            return [m.get("prompted_by") for m in loose]

        def older(numbers):
            for n in numbers:
                at = f"2026-01-01T{n:06}"
                _run(c, f"old-{n}", _asked(c, room, f"old-message-{n}", "human:ana", at), at, at)

        older(range(20))
        found, few = _steps(c, marks)
        assert found == [None, "bot", "bot", None, "keeper", "person", "bot", "bot"]
        older(range(20, 220))
        again, many = _steps(c, marks)
        assert again == found
        assert many < few * 1.2, (few, many)


@pytest.fixture
def scene(api):
    """Ana's task for ops under a parent of hers, with her comment and ops's reply. The reply's run filed a task and
    called two tools, one naming a private task of Ben's. Everyone reads ops; only Ana writes to it."""
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"everyone": True}, write={"people": ["ana"]})
        _runner(c)
        parent = H.task_create(c, ANA.actor, "Launch", "Checklist", ANA.actor, lint=False)["id"]
        tid = H.task_create(c, ANA.actor, "Release", "Checklist", "bot:ops", parent_id=parent, lint=False)["id"]
        private = H.task_create(c, BEN.actor, "Hiring", "Private.", BEN.actor, private=True, lint=False)["id"]
        filed = H.task_create(c, "bot:ops", "Draft the post", "For the team.", "bot:ops", lint=False)["id"]
        c.execute("UPDATE tasks SET created_at=? WHERE id=?", (DAY + "10:01:00.000Z", filed))
        asked = H.task_comment(c, ANA.actor, tid, "Please ship it", wake=False)["id"]
        _run(c, "run-1", asked, DAY + "10:00:00.000Z", DAY + "10:05:00.000Z")
        c.executemany(
            "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES('run-1',?,'tool',?,?)",
            [
                (seq, encode({"tool": "Bash", "item_id": item, "status": "started"}), DAY + "10:02:00.000Z")
                for seq, item in enumerate(("call-1", private), 1)
            ],
        )
        reply = H.task_comment(c, "bot:ops", tid, "Shipped", wake=False, extra_refs={"turn_id": "run-1"})["id"]
        secret = H.task_comment(c, BEN.actor, private, "For Ben alone", wake=False)["id"]
    return {"parent": parent, "tid": tid, "private": private, "filed": filed, "reply": reply, "secret": secret}


@contextmanager
def _statements(c):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def _tag_reads(seen):
    return [statement for statement in seen if "task_tags" in statement]


def _spy_on_message_checks(monkeypatch):
    """The ids given to each privacy.readable_messages call from now on."""
    checked, check = [], privacy.readable_messages

    def spy(c, actor, messages):
        checked.append([dict(m).get("id") for m in messages])
        return check(c, actor, messages)

    monkeypatch.setattr(privacy, "readable_messages", spy)
    return checked


@pytest.mark.parametrize("who, calls", [(ANA, 1), (BEN, 2)])
def test_messages_checked_already_are_annotated_the_same_without_a_second_check(api, scene, monkeypatch, who, calls):
    auth, tid = api.app.state.auth, scene["tid"]
    checked = _spy_on_message_checks(monkeypatch)
    with api.app.state.store.read_transaction() as c, _statements(c) as seen:
        comments = H.task_comments(c, tid, actor=privacy.actor(who))
        default = turns.annotate(c, auth, who, copy.deepcopy(comments))
        assert len(checked) == 1
        checked.clear()
        seen.clear()
        filtered = turns.annotate(c, auth, who, copy.deepcopy(comments), filtered=True)
        assert (checked, _tag_reads(seen)) == ([], [])
    assert filtered == default
    reply = next(m for m in filtered if m["id"] == scene["reply"])
    assert reply["ref_tasks"][tid]["title"] == "Release"
    assert [(d["kind"], d["task_id"]) for d in reply["run"]["did"]] == [("task", scene["filed"])]
    # the call that names Ben's private task is his alone to see
    assert (reply["run"]["steps"], reply["run"]["tool_calls"], reply["run"]["took_s"]) == (calls, calls, 300)


def test_annotate_drops_what_the_reader_may_not_read_unless_told_it_was_checked(api, scene):
    with api.app.state.store.read_transaction() as c:
        messages = [H.message(c, scene["secret"]), H.message(c, scene["reply"])]
        turns.annotate(c, api.app.state.auth, CARA, messages)
    assert [m["id"] for m in messages] == [scene["reply"]]


def test_each_step_is_parsed_once(api, scene, monkeypatch):
    parsed, loads = Counter(), json.loads

    def counted(text, *args, **kwargs):
        parsed[text] += 1
        return loads(text, *args, **kwargs)

    with api.app.state.store.read_transaction() as c:
        payloads = [r[0] for r in c.execute("SELECT payload FROM attempt_events WHERE attempt_id='run-1'")]
        comments = H.task_comments(c, scene["tid"], actor=privacy.actor(BEN))
        monkeypatch.setattr(json, "loads", counted)
        turns.annotate(c, api.app.state.auth, BEN, comments, filtered=True)
        monkeypatch.undo()
    assert [parsed[payload] for payload in payloads] == [1, 1]


@pytest.mark.parametrize("who, token, may", [(ANA, "ana-test", True), (CARA, "cara-test", False)])
def test_the_task_page_checks_the_task_and_its_messages_once(api, scene, monkeypatch, who, token, may):
    store, auth, tid = api.app.state.store, api.app.state.auth, scene["tid"]
    with store.read_transaction() as c:
        try:
            task_reads.comment_rights(c, auth, who, tid)
            allowed = True
        except Problem:
            allowed = False
    assert allowed is may
    whole, bare, task = [], [], auth.task

    def told(c, reader, task_id, *, tags=True):
        (whole if tags else bare).append(task_id)
        return task(c, reader, task_id, tags=tags)

    monkeypatch.setattr(auth, "task", told)
    checked = _spy_on_message_checks(monkeypatch)
    page = get(api, f"tasks/{tid}", token)
    assert page["can_comment"] is may
    assert (page["parent"]["id"], page["parent"]["title"]) == (scene["parent"], "Launch")
    reply = next(m for m in page["comments"] if m["id"] == scene["reply"])
    assert (reply["run"]["tool_calls"], reply["ref_tasks"][tid]["title"]) == (1, "Release")
    # the composer's own check of the task's room is a bare read of the task as well, for a reader who may comment
    assert (whole, bare.count(scene["parent"])) == ([tid], 1)
    assert not [ids for ids in checked if scene["reply"] in ids]


def test_the_comments_list_reads_as_the_task_page_does(api, scene):
    tid = scene["tid"]
    listed, seen = traced(api, lambda: get(api, f"tasks/{tid}/comments", "cara-test")["comments"])
    page = get(api, f"tasks/{tid}", "cara-test")["comments"]
    assert scene["reply"] in [m["id"] for m in listed]
    assert [(m["id"], m["body"]) for m in listed] == [(m["id"], m["body"]) for m in page]
    assert len(_tag_reads(seen)) <= 1, "finding the task by what was typed reads its row whole; nothing after it does"
    for path in (f"tasks/{scene['private']}/comments", f"tasks/{scene['private']}"):
        get(api, path, "cara-test", expected=404)
