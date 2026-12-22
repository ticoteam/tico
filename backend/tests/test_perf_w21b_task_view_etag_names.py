"""Wave 21B: the names tag is shared between snapshots until a name changes, and a task's own read asks for its parent,
its mover and its (absent) sub-tasks no more than once. Each answer is compared with the plain query it replaces."""

import contextlib
import dataclasses
import hashlib
import json
import re

import pytest

from backend import task_reads
from backend import task_relations as TR
from backend.store import H, Problem
from backend.tests.helpers.api import as_member, headers

NAMES = "SELECT 'human:'||id, name FROM humans UNION ALL"
SUMMARY_KEYS = {"total", "open", "done", "prs_total", "prs_merged", "direct_total", "direct_done"}


def plain_names(c):
    """The tag as one uncached read of both tables gives it."""
    rows = c.execute(NAMES + " SELECT 'bot:'||id, display_name FROM bots ORDER BY 1")
    return hashlib.sha256("".join(f"{r[0]}={r[1]}\n" for r in rows).encode()).hexdigest()[:12]


def names(store):
    """(the tag in a new snapshot, how many times its query ran), after checking it against the plain read."""
    ran = []
    with store.read_transaction() as c:
        c.set_trace_callback(lambda sql: ran.append(sql) if sql.startswith(NAMES) else None)
        try:
            tag = task_reads.names(c)
            assert task_reads.names(c) == tag
        finally:
            c.set_trace_callback(None)
        assert tag == plain_names(c)
    return tag, len(ran)


def write(store, sql, *args):
    with store.transaction() as c:
        c.execute(sql, args)


def test_the_names_tag_is_read_once_until_a_name_changes(api):
    store = api.app.state.store
    names(store)
    seen = [names(store)]
    assert len(seen[0][0]) == 12 and seen[0][1] == 0
    for sql in (
        "UPDATE humans SET name='Cara Lee' WHERE id='cara'",
        "UPDATE bots SET display_name='Operations' WHERE slug='ops'",
        "INSERT INTO humans(id,name) VALUES('dee','Dee')",
        "DELETE FROM humans WHERE id='dee'",
        "INSERT INTO bots(id,slug,display_name) VALUES('new-bot','new-bot','New')",
        "DELETE FROM bots WHERE id='new-bot'",
    ):
        write(store, sql)
        changed = names(store)
        assert changed[0] != seen[-1][0] and changed[1] == 1, sql
        assert names(store) == (changed[0], 0), sql
        seen.append(changed)
    assert seen[4][0] == seen[2][0] == seen[6][0]  # what was added and taken away again leaves the tag as it was


def test_a_rename_reaches_other_readers_only_once_it_is_saved(api):
    """A rolled-back write leaves the count where it was, and the next write reaches the count it had."""
    store = api.app.state.store
    names(store)
    before = names(store)[0]
    with pytest.raises(RuntimeError):
        with store.transaction() as c:
            c.execute("UPDATE humans SET name='Never saved' WHERE id='cara'")
            unsaved = task_reads.names(c)
            assert unsaved == plain_names(c) != before
            assert names(store) == (before, 0)
            raise RuntimeError("roll back")
    assert names(store) == (before, 0)
    with store.read_transaction() as old:
        assert plain_names(old) == before  # the snapshot starts here
        write(store, "UPDATE humans SET name='Saved' WHERE id='cara'")
        saved, ran = names(store)
        assert ran == 1 and saved not in (before, unsaved)
        assert task_reads.names(old) == before
    assert names(store) == (saved, 0)


def test_the_labels_etag_moves_with_a_rename(api):
    first = api.get("/api/v2/tasks/labels", headers=headers())
    held = {**headers(), "If-None-Match": first.headers["ETag"]}
    assert api.get("/api/v2/tasks/labels", headers=held).status_code == 304
    write(api.app.state.store, "UPDATE humans SET name='Cara Lee' WHERE id='cara'")
    again = api.get("/api/v2/tasks/labels", headers=held)
    assert again.status_code == 200 and again.headers["ETag"] != first.headers["ETag"]


def make(api, title, *, private=False, parent=None, owner="human:ana", **fields):
    with api.app.state.store.transaction() as c:
        return H.task_create(
            c, "human:ana", title, "Details.", owner, parent_id=parent, private=private, lint=False, **fields
        )["id"]


def read_task(api, monkeypatch, tid, token="ana-test"):
    """(GET /api/v2/tasks/{tid}, the SQL its snapshot ran, how many times it asked who may move tasks)."""
    store, state, seen, asked = api.app.state.store, api.app.state, [], []
    services = state.task_actions_routes_services
    real = store.read_transaction

    @contextlib.contextmanager
    def traced():
        with real() as c:
            c.set_trace_callback(seen.append)
            try:
                yield c
            finally:
                c.set_trace_callback(None)

    def mover(c, who):
        asked.append(who.actor)
        return services.mover(c, who)

    # Put back by hand: monkeypatch's undo deletes an attribute of Starlette's State instead of restoring it.
    state.task_actions_routes_services = dataclasses.replace(services, mover=mover)
    try:
        with monkeypatch.context() as patched:
            patched.setattr(store, "read_transaction", traced)
            answer = api.get(f"/api/v2/tasks/{tid}", headers=headers(token))
    finally:
        state.task_actions_routes_services = services
    assert answer.status_code == 200, answer.text
    return answer.json(), seen, len(asked)


def repeated(seen, tid):
    """The reads a task's own view repeats, counted in the SQL it ran."""
    parent = TR.PARENT_SQL.replace("?", f"'{tid}'")
    return {
        "parent_of": sum(sql == parent for sql in seen),
        "parent_readable": sum(bool(re.match(r"SELECT 1 FROM tasks WHERE id='[^']+' AND \(", sql)) for sql in seen),
        "below": sum(sql.startswith("WITH RECURSIVE edges(parent,child)") for sql in seen),
        "relations": sum(sql.startswith("SELECT r.from_task AS here") for sql in seen),
    }


def test_a_task_alone_asks_for_no_parent_and_no_sub_tasks(api, monkeypatch):
    tid = make(api, "Plan the offsite")
    answer, seen, asked = read_task(api, monkeypatch, tid)
    assert (repeated(seen, tid), asked) == ({"parent_of": 0, "parent_readable": 0, "below": 0, "relations": 1}, 1)
    task = answer["task"]
    assert (task["parent_id"], answer["parent"], answer["children"]) == (None, None, [])
    assert task["children_summary"] == dict.fromkeys(SUMMARY_KEYS, 0) and task["parts"] == {"total": 0, "done": 0}
    assert answer["mover"] is True and answer["can_close"] is True
    # A caller that does not know whether there are sub-tasks reads them, and gets the same counts in the same order.
    with api.app.state.store.read_transaction() as c:
        assert list(H.children_summary(c, tid).items()) == list(task["children_summary"].items())


def test_a_parent_is_named_only_to_who_reads_it(api, monkeypatch):
    as_member(api, "ben@acme.example")
    shared, secret = make(api, "Plan the launch"), make(api, "Reorganize the team", private=True)
    under_shared = make(api, "Book the room", parent=shared)
    under_secret = make(api, "Order the chairs", parent=secret)
    hidden_below = make(api, "Draft the letter", parent=secret, private=True, readers=["human:cara"])
    for token in ("ana-test", "cara-test"):
        answer, seen, _ = read_task(api, monkeypatch, under_shared, token)
        # The engine's own view asks twice about who filed the task (task_calls._readable); the relations ask for the rest.
        assert repeated(seen, under_shared)["parent_readable"] <= 2
        assert answer["task"]["parent_id"] == answer["parent"]["id"] == shared
        assert answer["parent"]["title"] == answer["task"]["relations"]["parent"][0]["title"] == "Plan the launch"
    counts = repeated(read_task(api, monkeypatch, under_shared)[1], under_shared)
    assert (counts["parent_of"], counts["below"], counts["relations"]) == (0, 0, 1)

    for child in (under_secret, hidden_below):
        answer = read_task(api, monkeypatch, child)[0]
        assert answer["task"]["parent_id"] == answer["parent"]["id"] == secret
        assert answer["parent"]["title"] == "Reorganize the team"
        answer = read_task(api, monkeypatch, child, "cara-test")[0]
        assert answer["task"]["parent_id"] is None and answer["parent"] is None
        above = answer["task"]["relations"].get("parent")
        # Of a company task the reader is told there is a private one above; of a private task, nothing.
        assert (above and (above[0]["id"], above[0]["title"])) == (
            (None, TR.PRIVATE_PARENT) if child == under_secret else None
        )
        text = json.dumps(answer)
        assert secret not in text and "Reorganize the team" not in text


def test_the_parents_title_still_passes_its_own_read_check(api, monkeypatch):
    parent = make(api, "Plan the launch")
    child = make(api, "Book the room", parent=parent)
    auth, real = api.app.state.auth, api.app.state.auth.task

    def task(c, who, task_id, **more):
        if task_id == parent:
            raise Problem("not_found", "Task not found", 404)
        return real(c, who, task_id, **more)

    monkeypatch.setattr(auth, "task", task)
    assert read_task(api, monkeypatch, child)[0]["parent"] is None


def test_sub_tasks_are_counted_for_who_reads_them(api, monkeypatch):
    parent = make(api, "Plan the launch")
    shown = make(api, "Book the room", parent=parent)
    make(api, "Agree the budget", parent=parent, private=True)
    make(api, "Send the deposit", parent=shown)
    for token, children, total in (("ana-test", 2, 3), ("cara-test", 1, 2)):
        answer, seen, asked = read_task(api, monkeypatch, parent, token)
        assert repeated(seen, parent)["below"] == 1 and asked == 1
        summary = answer["task"]["children_summary"]
        assert set(summary) == SUMMARY_KEYS and (summary["total"], summary["direct_total"]) == (total, children)
        assert len(answer["children"]) == answer["task"]["parts"]["total"] == children
        assert ("Agree the budget" in json.dumps(answer)) is (token == "ana-test")
