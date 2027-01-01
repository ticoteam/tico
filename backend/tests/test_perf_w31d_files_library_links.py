"""The Library, Files, Pages and page links read a task without the tags none of them shows, decide each search result's
write right once, and check file privacy without a query per task, with every answer unchanged."""

import json
import sys
from collections import Counter
from contextlib import contextmanager
from itertools import count
from pathlib import Path

import pytest

from backend import file_library, page_links, row_clock
from backend import task_privacy as privacy
from backend.auth import Identity
from backend.blobs import register
from backend.files import Files
from backend.store import H, Problem
from backend.tests.helpers.api import get, post
from backend.tests.helpers.company import bot
from backend.tests.helpers.files import publish, turn
from backend.tests.helpers.pins import patch
from backend.tests.helpers.task_privacy_reads import traced

BEN = Identity("human:ben", "human", "ben@acme.example")


def tagged_task(c, title, owner="bot:ops", private=False):
    """A task Ben asked for that carries a tag, so a read of its tags runs a query."""
    tid = H.task_create(c, BEN.actor, title, "Body", owner, private=private, lint=False)["id"]
    now = H.now()
    c.execute(
        "INSERT INTO tags(id,key,label,created_at,updated_at) VALUES(?,?,?,?,?)", ("tag-" + tid, tid, title, now, now)
    )
    c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES(?,?)", (tid, "tag-" + tid))
    return tid


def attachment(c, tasks, name, digest="0" * 64):
    """An attachment from before versioned files: a blob on these tasks, with no file row."""
    bid = register(c, BEN, digest, 5, name, "text/plain")["id"]
    c.executemany("INSERT INTO task_assets VALUES(?,?)", [(tid, bid) for tid in tasks])
    return bid


@contextmanager
def statements(c):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def tag_reads(seen):
    assert seen, "nothing was traced"
    return [s for s in seen if "task_tags" in s]


@pytest.fixture
def shelf(api):
    """A page of ops's, the Spec of an open task and linked to a private one, and a plain file on the open task."""
    ops = bot(api, "ops")
    with api.app.state.store.transaction() as c:
        shown, hidden = tagged_task(c, "Open plan"), tagged_task(c, "Hidden plan", private=True)
        c.execute("UPDATE tasks SET number=18463,prefix='D' WHERE id=?", (shown,))
        c.execute("UPDATE tasks SET number=18464,prefix='D' WHERE id=?", (hidden,))
    body = {"name": "roadmap.html", "text": "<p>Roadmap</p>", "task": shown, "as": "Spec"}
    page = post(api, "pages", body, ops)["page"]["file_id"]
    post(api, f"pages/{page}/links", {"target": "task:" + hidden, "role": "related"}, "ben-test")
    file = post(api, "files/uploads", {"name": "roadmap.md", "text": "# Roadmap", "task": shown}, ops)["file"]["id"]
    return page, file, {"task:" + shown: "D-18463 Open plan"}, {"task:" + hidden: "D-18464 Hidden plan"}


def test_page_and_file_lists_name_their_tasks_and_read_no_tags(api, shelf):
    page, _, shown, hidden = shelf
    bot(api, "cpo")
    # Ben is on both tasks, Cara may write on the open one, and an agent on neither writes no page of theirs.
    for token, names, may_write in (
        ("ben-test", shown | hidden, True),
        ("cara-test", shown, True),
        ("cpo-test", shown, False),
    ):
        for path, rows, key in (("pages", "pages", "file_id"), ("files", "files", "id")):
            answer, seen = traced(api, lambda path=path, token=token: get(api, path, token))
            row = next(r for r in answer[rows] if r[key] == page)
            linked = {x["target"]: x["name"] for x in row["links"] if x["target"].startswith("task:")}
            assert (linked, row["may_write"]) == (names, may_write), (token, path)
            assert tag_reads(seen) == [], (token, path)


def test_a_search_decides_each_results_write_right_once(api, shelf, monkeypatch):
    page, file, shown, _ = shelf
    asked, may_write = Counter(), page_links.may_write

    def counted(c, auth, who, row):
        asked[row["id"]] += 1
        return may_write(c, auth, who, row)

    monkeypatch.setattr(page_links, "may_write", counted)
    answer, seen = traced(api, lambda: get(api, "files/search?q=roadmap", "cara-test"))
    found = {r["id"]: r for r in answer["results"]}
    assert asked == {page: 1, file: 1}
    assert {fid: r["may_write"] for fid, r in found.items()} == {page: True, file: False}
    assert {x["target"] for x in found[page]["links"]} >= shown.keys()
    assert found[page].keys() - found[file].keys() == {"links", "links_more", "writers"}
    assert tag_reads(seen) == []


def test_a_cold_file_privacy_check_reads_tasks_at_most_once_and_a_warm_one_never(api):
    store = api.app.state.store
    with store.transaction() as c:
        first, second = tagged_task(c, "First plan"), tagged_task(c, "Second plan")
        secret = tagged_task(c, "Secret plan", private=True)

    def check(tasks):
        with store.read_transaction() as c, statements(c) as seen:
            found = Files.private_source(c, "no-such-file", tasks)
        assert tag_reads(seen) == []
        return found, sum("FROM tasks" in s for s in seen)

    cases = (
        ([first, None, second], False),
        ([first, secret, second], True),
        ([first, "no-such-task"], True),  # a task nobody can find is held private
        ([None], False),
    )
    for n, (tasks, private) in enumerate(cases):
        with store.transaction() as c:
            tagged_task(c, f"Another secret {n}", private=True)  # the shared task ids and parties are now out of date
        assert check(tasks) == (private, int(any(tasks))), tasks
    warm(store)
    for tasks, private in cases:
        assert check(tasks) == (private, 0), tasks


@pytest.fixture
def written(api):
    """A file on an open task, `add` for a version by another run (the task it worked on, the task whose room it was
    sent a message in, that message's refs) and `check` for its privacy answer and how often that read tasks."""
    store = api.app.state.store
    _, attempt = turn(api)
    with store.transaction() as c:
        kept = tagged_task(c, "Kept plan")
    fid = publish(api, attempt, "numbers.md", task=kept).json()["file"]["id"]
    with store.read_transaction() as c:
        run = dict(c.execute("SELECT * FROM attempts WHERE id=?", (attempt["id"],)).fetchone())
        first = dict(c.execute("SELECT * FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone())
    numbers = count(2)

    def insert(c, table, row):
        c.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))

    def add(c, worked=None, room=None, refs=None):
        n = next(numbers)
        aid = f"run-{n}"
        insert(c, "attempts", {**run, "id": aid, "token_hash": aid, "state": "completed", "task_id": worked})
        insert(c, "bot_file_versions", {**first, "version": n, "attempt_id": aid})
        if room:
            note = H.task_comment(c, BEN.actor, room, "Use these numbers", wake=False)["id"]
            c.execute("UPDATE messages SET refs=? WHERE id=?", (json.dumps(refs or {}), note))
            c.execute("INSERT INTO attempt_inputs(attempt_id,message_id) VALUES(?,?)", (aid, note))

    def check(opens=store.read_transaction):
        with opens() as c, statements(c) as seen:
            return Files.private_source(c, fid, [kept]), sum("FROM tasks" in s for s in seen)

    return store, add, check


def warm(store):
    with store.read_transaction() as c:
        row_clock.refs(c)
        row_clock.parties(c)


def test_a_cold_privacy_check_of_a_file_many_runs_wrote_reads_tasks_once(written):
    store, add, check = written
    with store.transaction() as c:
        for n in range(3):
            add(c, tagged_task(c, f"Plan {n}"), tagged_task(c, f"Room {n}"), {"task": tagged_task(c, f"Named {n}")})
    assert check() == (False, 1)
    with store.transaction() as c:
        add(c, room=tagged_task(c, "Open room"), refs={"see": ["task:" + tagged_task(c, "Secret plan", private=True)]})
    assert check() == (True, 1)
    warm(store)
    assert check() == (True, 0)


def test_a_task_only_a_messages_room_names_is_read_with_the_others(written):
    store, add, check = written
    with store.transaction() as c:
        add(c, room=tagged_task(c, "Open room"))
    assert check() == (False, 1)
    with store.transaction() as c:
        add(c, room=tagged_task(c, "Secret room", private=True))
    assert check() == (True, 1)
    warm(store)
    assert check() == (True, 0)


@pytest.mark.parametrize("route", ["reply", "moved input"])
def test_a_private_task_a_run_reached_indirectly_holds_its_file(written, route):
    store, add, check = written
    with store.transaction() as c:
        add(c, room=tagged_task(c, "Open room"))
        run, note = c.execute("SELECT attempt_id,message_id FROM attempt_inputs WHERE attempt_id='run-2'").fetchone()
        secret = tagged_task(c, "Secret plan", private=True)
        source = H.task_comment(c, BEN.actor, secret, "The terms", wake=False)
    assert check() == (False, 1)
    with store.transaction() as c:
        if route == "reply":
            c.execute("UPDATE messages SET in_reply_to=? WHERE id=?", (source["id"], note))
        else:
            privacy.record_moved_input(c, run, "run-later", H.message(c, source["id"]))
    assert check() == (True, 1)


def test_hundreds_of_runs_and_references_still_read_tasks_once(written):
    store, add, check = written
    with store.transaction() as c:
        for n in range(501):
            add(c, tagged_task(c, f"Plan {n}"))
        # A reference that is no task says nothing about privacy.
        add(c, room=tagged_task(c, "Open room"), refs={"see": [f"not-a-task-{n}" for n in range(501)]})
    assert check() == (False, 1)
    with store.transaction() as c:
        add(c, tagged_task(c, "Secret plan", private=True))
    assert check() == (True, 1)
    assert check(store.transaction) == (True, 1)  # an edit checks under the write lock, which shares no index


def test_a_run_that_carries_a_private_task_makes_no_file_bot_wide(api):
    store, files = api.app.state.store, api.app.state.files
    _, attempt = turn(api)
    with store.transaction() as c:
        first, second = tagged_task(c, "First plan"), tagged_task(c, "Second plan")
        secret = tagged_task(c, "Secret plan", private=True)
        for tid in (first, second):
            note = H.task_comment(c, BEN.actor, tid, "Use these numbers", wake=False)["id"]
            c.execute("INSERT INTO attempt_inputs(attempt_id,message_id) VALUES(?,?)", (attempt["id"], note))
    run = Identity("bot:ops", "bot", attempt_id=attempt["id"])

    def bot_wide(tid):
        with store.read_transaction() as c, statements(c) as seen:
            try:
                return files.target(c, run, "ops", {"task": tid, "scope": "bot"})
            except Problem as exc:
                return exc.code
            finally:
                assert tag_reads(seen) == []

    made = publish(api, attempt, "numbers.md", task=first)
    assert made.status_code == 200, made.text
    fid = made.json()["file"]["id"]
    assert bot_wide(first) == ("bot", first, None, attempt["id"])
    assert bot_wide(secret) == "privacy"  # the task it names
    with store.read_transaction() as c:
        assert Files.private_source(c, fid, [first]) is False
    with store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (second,))
    assert bot_wide(first) == "privacy"  # another task the run carries
    refused = patch(api, "files/" + fid, {"promote": True}, "ben-test", expected=403)
    assert refused["error"]["code"] == "privacy"


@pytest.fixture
def tagged_reads(monkeypatch):
    """The module that asked for each task read with its tags, itself or through Auth.task."""
    seen, read = [], H.task

    def recorded(c, task_id):
        frame = sys._getframe(1)
        while frame.f_code.co_filename.endswith("/backend/auth.py"):
            frame = frame.f_back
        seen.append(Path(frame.f_code.co_filename).name)
        return read(c, task_id)

    monkeypatch.setattr(H, "task", recorded)
    return seen


def test_a_task_files_writes_and_listing_ask_for_no_tags(api, tagged_reads):
    store, files, ops = api.app.state.store, api.app.state.files, bot(api, "ops")
    with store.transaction() as c:
        tid, other = tagged_task(c, "Open plan"), tagged_task(c, "Other plan")
        api.app.state.auth.task(c, BEN, tid)
    assert Path(__file__).name in tagged_reads  # a read through Auth.task is put down to its caller

    fid = post(api, f"tasks/{tid}/files", {"name": "brief.md", "text": "Draft"})["file_id"]
    assert patch(api, f"files/{fid}/versions/1", {"note": "Read page 2"})["note"] == "Read page 2"
    assert patch(api, "files/" + fid, {"archived": True}) == {"file": {"id": fid, "archived": True}}
    for token, restores in (("ana-test", True), ("cara-test", False)):
        [listed] = get(api, f"tasks/{tid}/files?all=1", token)["files"]
        assert (listed["id"], listed["archived"], listed["can_restore"]) == (fid, True, restores)
    assert patch(api, "files/" + fid, {"archived": False}) == {"file": {"id": fid, "archived": False}}

    def link(name, token, **fields):
        body = {"url": "https://acme.example/" + name, "title": name, "task": tid, **fields}
        return post(api, "files/links", body, token)["file"]

    assert link("budget", "ben-test", bot="ops")["scope"] == "bot"  # a manager's link is the bot's
    report = link("report", ops)
    assert report["scope"] == "task"
    patch(api, "files/" + report["id"], {"task": other}, "ben-test")
    assert patch(api, "files/" + report["id"], {"promote": True}, "ben-test")["file"]["scope"] == "bot"

    digest = api.app.state.blobs.put(b"Notes")
    with store.transaction() as c:
        shared = attachment(c, [tid, other], "shared.txt", digest)
        item = register(c, BEN, digest, 5, "copy.txt", "text/plain")
        copy = files.publish_task_deliverable(c, BEN, tid, item, digest)
    assert patch(api, "files/" + shared, {"archived": True}) == {"file": {"id": shared, "archived": True}}
    page = post(api, "pages", {"name": "plan.html", "text": "<p>Plan</p>", "task": other}, ops)["page"]["file_id"]
    with store.read() as c:
        rows = c.execute("SELECT id,bot_id,task_id FROM bot_files WHERE id IN (?,?,?)", (report["id"], copy, page))
        assert {tuple(r) for r in rows} == {(report["id"], "ops", other), (copy, "ops", tid), (page, "ops", other)}
        assert c.execute("SELECT 1 FROM task_assets WHERE blob_id=?", (shared,)).fetchone() is None

    assert not {"files.py", "file_library.py", "page_links.py", "task_reads.py"} & set(tagged_reads)


def test_an_adopted_attachment_goes_to_its_tasks_agent_and_reads_no_tags(api):
    store = api.app.state.store
    with store.transaction() as c:
        for owner, private in (("ops", False), ("finance", True)):
            tid = tagged_task(c, "Quotes for " + owner, "bot:" + owner, private)
            bid = attachment(c, [tid], owner + ".txt")
            with statements(c) as seen:
                assert file_library.adopt_attachments(c, store.settings, task_id=tid) == 1
            assert tag_reads(seen) == []
            row = c.execute("SELECT bot_id,task_id,scope FROM bot_files WHERE id=?", (bid,)).fetchone()
            assert tuple(row) == (owner, tid, "task:" + tid)
