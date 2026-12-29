"""Filing a task reads each task it names once and without its tags, and takes one connection before the write, for one
snapshot of everything the create asks first. What is filed, inherited and refused stays the same."""

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from backend import routing
from backend.store import H
from backend.tests.helpers.api import post, unrelated_task_managers
from backend.tests.helpers.jira_intake import jira  # noqa: F401  (fixture)
from backend.tests.helpers.task_readers import run_on, subtask, task

ROUTES = "task_actions_routes.py"
MONDAY = datetime(2030, 1, 7, 10, 0, tzinfo=timezone.utc)  # inside the default working hours


@pytest.fixture
def row_reads(monkeypatch):
    """(function, read, task id) of each task row the create route's file reads, itself or through auth.task. `task` is
    the read that also asks for the task's tags, `task_untagged` the one that does not."""
    seen = []

    def watch(name):
        original = getattr(H, name)

        def read(conn, task_id):
            caller = sys._getframe(1)
            if (Path(caller.f_code.co_filename).name, caller.f_code.co_name) == ("auth.py", "task"):
                caller = caller.f_back
            if Path(caller.f_code.co_filename).name == ROUTES:
                seen.append((caller.f_code.co_name, name, task_id))
            return original(conn, task_id)

        monkeypatch.setattr(H, name, read)

    watch("task")
    watch("task_untagged")
    return seen


@pytest.fixture
def checkouts(api, monkeypatch):
    """The functions of the create route's file that take a pooled read connection, in order."""
    seen, store = [], api.app.state.store

    def watch(name):
        original = getattr(store, name)

        def read():
            caller = sys._getframe(1).f_code
            if Path(caller.co_filename).name == ROUTES:
                seen.append(caller.co_name)
            return original()

        monkeypatch.setattr(store, name, read)

    watch("read")
    watch("read_transaction")
    return seen


def made(answer):
    return answer.get("task") or answer


def reads_of(row_reads, task_id):
    return [(function, read) for function, read, tid in row_reads if tid == task_id]


def filed(api, title):
    """The ids of the tasks with this title."""
    with api.app.state.store.read() as c:
        return [r[0] for r in c.execute("SELECT id FROM tasks WHERE title=?", (title,))]


def related(api, task_id, kind):
    with api.app.state.store.read() as c:
        rows = c.execute(
            "SELECT from_task,to_task FROM task_relations WHERE kind=? AND ? IN (from_task,to_task)", (kind, task_id)
        )
        return [tuple(r) for r in rows]


def test_a_subtask_reads_its_parent_once_and_inherits_from_it(api, row_reads):
    parent = made(post(api, "tasks", {"owner": "ops", "title": "Plan the launch", "body": "x", "labels": ["launch"]}))
    with api.app.state.store.transaction() as c:
        said = c.execute("SELECT id FROM messages ORDER BY created_at DESC LIMIT 1").fetchone()[0]
        c.execute("UPDATE tasks SET request_id=? WHERE id=?", (said, parent["id"]))
    row_reads.clear()
    child = made(post(api, "tasks", {"owner": "ops", "title": "Price the launch", "body": "x", "parent": parent["id"]}))

    assert reads_of(row_reads, parent["id"]) == [("task_create", "task_untagged")]
    assert related(api, child["id"], "parent") == [(child["id"], parent["id"])]
    with api.app.state.store.read() as c:
        row = H.task(c, child["id"])
        assert row["request_id"] == said and not H.task_private(c, row)
        assert H.task_labels(H.task(c, parent["id"])) == ["launch"]


def test_a_subtask_of_a_task_the_filer_cannot_read_is_not_found(api, row_reads):
    secret = made(post(api, "tasks", {"owner": "ben", "title": "Salary bands", "body": "x", "private": True}))
    row_reads.clear()
    body = {"owner": "cara", "title": "Under the salary bands", "body": "x", "parent": secret["id"]}
    refused = post(api, "tasks", body, "cara-test", expected=404)
    assert (refused["error"]["code"], refused["error"]["detail"]) == ("not_found", "Task not found")
    assert reads_of(row_reads, secret["id"]) == [("task_create", "task_untagged")]
    assert filed(api, body["title"]) == []


def test_a_bots_private_hand_off_still_makes_the_person_the_parents_reader(api, row_reads):
    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
    parent = task(api, "bot:cpo", "bot:ops", "Zip triage")
    attempt = run_on(api)
    row_reads.clear()
    child = made(post(api, "tasks", subtask(parent["id"], "ben"), attempt["token"]))

    assert reads_of(row_reads, parent["id"]) == [("task_create", "task_untagged")]
    with api.app.state.store.read() as c:
        assert H.task_private(c, H.task(c, child["id"]))
        assert "human:ben" in H.task_readers(H.task(c, parent["id"]))


def test_a_related_task_is_checked_without_its_tags(api, row_reads):
    other = made(post(api, "tasks", {"owner": "ben", "title": "Write the copy", "body": "x", "labels": ["copy"]}))
    secret = made(post(api, "tasks", {"owner": "ben", "title": "Salary bands", "body": "x", "private": True}))
    row_reads.clear()

    def relate(to, title, token="ana-test", expected=200):
        body = {"owner": "cara", "title": title, "body": "x", "relations": [{"task": to["id"], "kind": "related"}]}
        return post(api, "tasks", body, token, expected=expected)

    linked = made(relate(other, "Ship the page"))
    assert reads_of(row_reads, other["id"]) == [("task_create", "task_untagged")]
    [pair] = related(api, linked["id"], "related")
    assert set(pair) == {linked["id"], other["id"]}

    assert relate(secret, "Quote the bands", "cara-test", 404)["error"]["detail"] == "Task not found"
    assert reads_of(row_reads, secret["id"]) == [("task_create", "task_untagged")]
    assert filed(api, "Quote the bands") == []


def test_routed_work_checks_its_parent_and_its_owner_without_tags(api, row_reads, monkeypatch):
    monkeypatch.setattr(routing, "now", lambda: MONDAY)
    monkeypatch.setattr(H, "now", lambda: MONDAY.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    parent = made(post(api, "tasks", {"owner": "ben", "title": "Contract review for Acme", "private": True}))
    row_reads.clear()
    body = {"title": "Acme cannot sign in", "route": True, "parent": parent["id"]}
    routed = made(post(api, "tasks", body))

    asked = reads_of(row_reads, parent["id"])
    assert {function for function, _ in asked} == {"routed_inputs", "task_create"}
    assert {read for _, read in asked} == {"task_untagged"}
    # The owner check needs no tags; the answer shows the task with them.
    assert reads_of(row_reads, routed["id"]) == [("task_create", "task_untagged"), ("task_create", "task")]
    with api.app.state.store.read() as c:
        assert H.is_human(H.task(c, routed["id"])["owner_id"])

    hidden = {**body, "title": "Acme cannot sign out"}
    assert post(api, "tasks", hidden, "cara-test", expected=404)["error"]["detail"] == "Task not found"
    assert filed(api, hidden["title"]) == []


def test_a_create_takes_one_connection_before_its_write(api, checkouts):
    body = {"owner": "ben", "title": "Write the launch note", "body": "Two lines."}
    first = made(post(api, "tasks", body, key="launch-note"))
    assert checkouts == ["create_task"]
    assert (first["title"], first["owner_id"], first["requester_id"]) == (body["title"], "human:ben", "human:ana")

    checkouts.clear()
    again = made(post(api, "tasks", body, key="launch-note"))
    assert checkouts == ["create_task"]  # the saved answer comes back, checked and filed once
    assert again["id"] == first["id"] and filed(api, body["title"]) == [first["id"]]


def test_a_create_without_a_key_looks_for_no_saved_answer_and_is_refused(api, monkeypatch):
    seen, pooled = [], api.app.state.store.pooled
    execute = pooled.execute

    def watched(self, statement, *args, **kwargs):
        seen.append(statement)
        return execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(pooled, "execute", watched)
    body = {"owner": "ben", "title": "Write the launch note", "body": "Two lines."}
    r = api.post("/api/v2/tasks", json=body, headers={"Authorization": "Bearer ana-test"})
    assert (r.status_code, r.json()["error"]["code"]) == (422, "idempotency_key")
    assert seen and not [statement for statement in seen if "FROM idempotency" in statement]
    assert filed(api, body["title"]) == []

    post(api, "tasks", body, key="launch-note")
    assert [statement for statement in seen if "FROM idempotency" in statement]  # with a key it does look


def test_a_create_that_names_an_item_still_looks_it_up(api, jira, checkouts, row_reads):  # noqa: F811
    link = f"jira:issue:PROJ-1@{jira.tools['acme.atlassian.net']}"
    body = {"owner": "ben", "title": "Fix the export", "body": "From Jira.", "primary_link": link}
    checkouts.clear()
    first = post(api, "tasks", body, key="export")
    assert "found" not in first and checkouts == ["create_task"]

    checkouts.clear()
    replay = post(api, "tasks", body, key="export")
    assert "found" not in replay and made(replay)["id"] == made(first)["id"]
    assert checkouts == ["create_task"]

    row_reads.clear()
    held = post(api, "tasks", {**body, "title": "Fix it again"})
    assert held["found"] is True and made(held)["id"] == made(first)["id"]
    looked = {read for function, read, _ in row_reads if function == "_readable_task"}
    assert looked == {"task_untagged"}

    # A private task that holds the item is never named to someone who cannot read it.
    private = {**body, "title": "Fix the payroll export", "primary_link": link.replace("PROJ-1", "PROJ-2")}
    secret = made(post(api, "tasks", {**private, "private": True}))
    refused = post(api, "tasks", {**private, "title": "Fix payroll"}, "cara-test", expected=409)
    assert refused["error"]["detail"] == "This item is already filed" and secret["id"] not in str(refused)
    assert filed(api, "Fix it again") == filed(api, "Fix payroll") == []
