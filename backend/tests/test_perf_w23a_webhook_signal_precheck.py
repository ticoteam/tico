"""A check, status or review webhook about nothing Tico keeps is answered from a read; one about a linked or tracked pull
request still takes the write transaction, whichever way it matches."""

import hashlib
import hmac
import json
import threading

import pytest

from backend import github as G
from backend.item_sources import github as GS
from backend.store import H
from backend.tests.helpers.github import SECRET
from backend.tests.helpers.github import api as hook_api  # noqa: F401 - a fixture: an app with the webhook secret

REPO = "acme/app"
HEAD, OTHER = "a" * 40, "b" * 40


@pytest.fixture
def hooks(hook_api, monkeypatch):  # noqa: F811 - the fixture
    """`send(event, payload, delivery)` answers (JSON, write transactions the handler opened, writer gate waits)."""
    store = hook_api.app.state.store
    handling, opened, waited = set(), [], []
    handle, transaction, acquire = G._handle, store.transaction, store.writer.acquire

    def handled(*args):
        # Only the webhook's own thread is counted: a background worker may write meanwhile.
        handling.add(threading.get_ident())
        try:
            return handle(*args)
        finally:
            handling.discard(threading.get_ident())

    def counted(calls, real):
        def call(*args, **kwargs):
            if threading.get_ident() in handling:
                calls.append(1)
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(G, "_handle", handled)
    monkeypatch.setattr(store, "transaction", counted(opened, transaction))
    monkeypatch.setattr(store.writer, "acquire", counted(waited, acquire))

    def send(event, payload, delivery="d-1", repo=REPO):
        opened.clear()
        waited.clear()
        body = json.dumps({"repository": {"full_name": repo}, **payload}).encode()
        sig = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        headers = {"X-Hub-Signature-256": sig, "X-GitHub-Event": event, "X-GitHub-Delivery": delivery}
        r = hook_api.post(G.PATH, content=body, headers=headers)
        assert r.status_code == 200, r.text
        return r.json(), len(opened), len(waited)

    send.store = store
    return send


def link(store, number=7, repo=REPO, head=HEAD, state="open"):
    """A task's typed link to a pull request."""
    with store.transaction() as c:
        task = H.task_create(c, "human:ana", f"Ship {number}", "", "bot:cpo", lint=False)["id"]
        H.task_link(c, "human:ana", task, f"https://github.com/{repo}/pull/{number}")
        c.execute(
            "UPDATE task_links SET state=?,detail=?,source='github',item_type='pr',item_key=? WHERE task_id=?",
            (state, json.dumps({"head_sha": head} if head else {}), f"{repo}#{number}", task),
        )
    return task


def track(store, number=7, head=HEAD, state="open"):
    """The saved metadata of a pull request."""
    with store.transaction() as c:
        assert GS.save_pr(c, REPO, number, {"state": state, "head_sha": head}, GS.version_now())


def checks(store, task):
    with store.read() as c:
        row = c.execute("SELECT detail FROM task_links WHERE task_id=?", (task,)).fetchone()
    return json.loads(row["detail"]).get("checks") or {}


def metadata(store, number=7):
    with store.read() as c:
        return GS.pr(c, REPO, number)


def deliveries(store):
    with store.read() as c:
        return {row["id"] for row in c.execute("SELECT id FROM github_deliveries")}


def check_run(head=HEAD, numbers=(), **more):
    run = {"name": "unit", "status": "completed", "conclusion": "success", "head_sha": head, "app": {"slug": "ci"}}
    return {"action": "completed", "check_run": {**run, "pull_requests": [{"number": n} for n in numbers], **more}}


def suite(head=HEAD, numbers=()):
    found = {"id": 3, "status": "completed", "conclusion": "success", "head_sha": head, "app": {"slug": "ci"}}
    return {"action": "completed", "check_suite": {**found, "pull_requests": [{"number": n} for n in numbers]}}


def workflow(head=HEAD, numbers=()):
    run = {"id": 5, "name": "CI", "status": "completed", "conclusion": "success", "head_sha": head}
    return {"action": "completed", "workflow_run": {**run, "pull_requests": [{"number": n} for n in numbers]}}


def status(head=HEAD):
    return {"sha": head, "context": "ci/lint", "state": "success"}


def review(number):
    said = {"id": 1, "state": "approved", "user": {"login": "ben", "type": "User"}}
    return {"action": "submitted", "review": said, "pull_request": {"number": number, "head": {"sha": HEAD}}}


def comment(number):
    said = {"id": 2, "body": "Why?", "user": {"login": "ben", "type": "User"}}
    return {"action": "created", "comment": said, "pull_request": {"number": number, "head": {"sha": HEAD}}}


def test_a_signal_about_nothing_kept_opens_no_write_transaction(hooks):
    # Near misses: another number and head, a merged PR's head, and the same number and head in another repository.
    link(hooks.store, 7)
    link(hooks.store, 8, head=OTHER, state="merged")
    link(hooks.store, 9, repo="acme/web", head="c" * 40)
    track(hooks.store, 8, head=OTHER, state="merged")
    unknown = "d" * 40
    queued = {"check_suite": {"id": 4, "status": "completed", "head_branch": "gh-readonly-queue/main/pr-9-abc"}}
    before = deliveries(hooks.store)
    for n, (event, payload) in enumerate(
        [
            ("check_run", check_run(unknown, **queued)),
            ("check_run", check_run(unknown, [9])),
            ("check_run", check_run("c" * 40)),
            ("check_suite", suite(unknown)),
            ("check_suite", suite(unknown, [9])),
            ("status", status(unknown)),
            ("workflow_run", workflow(unknown)),
            ("workflow_run", workflow(OTHER)),  # a push to main at a merged PR's head
            ("pull_request_review", review(9)),
            ("pull_request_review_comment", comment(9)),
        ]
    ):
        assert hooks(event, payload, f"unlinked-{n}") == ({"ok": True, "tasks": 0}, 0, 0), (event, n)
    assert deliveries(hooks.store) == before


@pytest.mark.parametrize(
    "event, payload, name",
    [
        ("check_run", check_run(OTHER, [7]), "unit"),
        ("check_run", check_run(), "unit"),
        ("check_suite", suite(), None),
        ("workflow_run", workflow(), "workflow:CI"),
        ("status", status(), "ci/lint"),
    ],
    ids=["run-number", "run-head", "suite-head", "workflow-head", "status-head"],
)
def test_a_check_on_a_linked_pull_request_is_saved_once(hooks, event, payload, name):
    # The link knows no head for the match by number, so only the number can find it.
    task = link(hooks.store, head=None if payload.get("check_run", {}).get("pull_requests") else HEAD)
    assert hooks(event, payload) == ({"ok": True, "tasks": 1}, 1, 1)
    saved = checks(hooks.store, task)
    assert list(saved.values()) == ["passing"] and (name is None or name in saved)
    assert hooks(event, payload) == ({"ok": True, "repeat": True}, 1, 1)


def test_a_repository_matches_whatever_its_case(hooks):
    task = link(hooks.store, repo="Acme/App")
    for n, (event, payload) in enumerate([("check_run", check_run(numbers=[7])), ("status", status())]):
        answer, opened, _ = hooks(event, payload, f"case-{n}", repo="acme/APP")
        assert (answer["tasks"], opened) == (1, 1)
    assert set(checks(hooks.store, task)) == {"unit", "ci/lint"}


def test_a_check_on_a_tracked_pull_request_no_link_matches_is_saved(hooks):
    track(hooks.store)
    for n, (event, payload) in enumerate([("check_run", check_run()), ("status", status())]):
        answer, opened, _ = hooks(event, payload, f"tracked-{n}")
        assert (answer["tasks"], answer["metadata"], opened) == (0, ["acme/app#7"], 1)
    assert {check["name"] for check in metadata(hooks.store)["checks"]} == {"unit", "ci/lint"}


def test_a_check_on_a_head_not_seen_yet_marks_the_tracked_pull_request_due(hooks):
    track(hooks.store, head=OTHER)
    assert metadata(hooks.store)["due_at"] is None
    assert hooks("check_run", check_run(numbers=[7])) == ({"ok": True, "tasks": 0}, 1, 1)
    assert metadata(hooks.store)["due_at"] is not None


def test_a_review_and_a_comment_reach_the_linked_pull_request(hooks):
    task = link(hooks.store)
    track(hooks.store)
    assert hooks("pull_request_review", review(7), "review") == ({"ok": True, "tasks": 1}, 1, 1)
    assert metadata(hooks.store)["due_at"] is not None
    assert hooks("pull_request_review_comment", comment(7), "comment") == ({"ok": True, "tasks": 1}, 1, 1)
    with hooks.store.read() as c:
        row = c.execute("SELECT review_state,pending_comments FROM task_links WHERE task_id=?", (task,)).fetchone()
    assert (row["review_state"], row["pending_comments"]) == ("approved", 1)


def test_a_delivery_answered_before_its_pull_request_was_linked_counts_when_sent_again(hooks):
    assert hooks("status", status(), "again") == ({"ok": True, "tasks": 0}, 0, 0)
    task = link(hooks.store)
    assert hooks("status", status(), "again") == ({"ok": True, "tasks": 1}, 1, 1)
    assert checks(hooks.store, task) == {"ci/lint": "passing"}


def test_a_run_started_again_reaches_the_metadata_and_not_the_link(hooks):
    task = link(hooks.store)
    track(hooks.store)
    going = {"id": 5, "check_suite_id": 2, "status": "in_progress", "head_sha": HEAD}
    first = {"action": "in_progress", "workflow_run": {**going, "run_attempt": 1}}
    assert hooks("workflow_run", first, "first")[:2] == ({"ok": True, "tasks": 0}, 0)  # nothing it could replace
    again = {"action": "in_progress", "workflow_run": {**going, "run_attempt": 2}}
    answer, opened, _ = hooks("workflow_run", again, "again")
    assert (answer["tasks"], opened) == (0, 1)
    assert metadata(hooks.store)["checks_state"] == "pending"
    assert checks(hooks.store, task) == {}
