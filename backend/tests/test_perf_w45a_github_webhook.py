"""Wave 45A: a GitHub webhook reads no task tags, finds a repository's links whatever its case, and decides whether a
signal matches anything from one read snapshot."""

import contextlib
import json
import uuid

import pytest

from backend import github as G
from backend import hubdb as H
from backend import read_cache
from backend.tests.helpers.github import PR, _app, _burst, _prs, api, headers, hook, post, pr_event
from backend.tests.helpers.statement_scope import measuring, recorder

HEAD, MERGE = "a" * 40, "b" * 40


def traced_hook(api, monkeypatch, event, payload):
    """The webhook's answer, after checking that the statements it ran in its own transactions read no task's tags."""
    store, seen = api.app.state.store, []
    record = recorder(seen)

    def tracing(opened):
        @contextlib.contextmanager
        def lend(*args, **kwargs):
            with opened(*args, **kwargs) as c:
                c.set_trace_callback(record)
                try:
                    yield c
                finally:
                    c.set_trace_callback(None)

        return lend

    with monkeypatch.context() as patch, measuring(seen):
        patch.setattr(store, "transaction", tracing(store.transaction))
        patch.setattr(store, "read_transaction", tracing(store.read_transaction))
        answer = hook(api, event, payload)
    assert any("FROM tasks" in sql for sql in seen), "the trace saw the webhook read its task"
    assert [sql for sql in seen if "task_tags" in sql] == []
    return answer


def test_a_pull_request_from_opened_to_shipped_reads_no_tags_and_wakes_its_bot_the_same(api, monkeypatch):
    _app(api)
    task = post(api, "tasks", {"owner": "cpo", "title": "Pricing page", "body": "x", "links": [PR]})
    tid, repository = task["id"], {"full_name": "ticoteam/tico", "default_branch": "main"}

    assert traced_hook(api, monkeypatch, "pull_request", pr_event("opened", head={"sha": HEAD}))["tasks"] == 1
    link = _prs(api, tid)[412]
    assert (link["state"], link["checks"], link["detail"]["head_sha"]) == ("open", "pending", HEAD)

    suite = {"status": "completed", "conclusion": "failure", "head_sha": HEAD, "app": {"slug": "github-actions"}}
    checks = {
        "action": "completed",
        "repository": repository,
        "check_suite": {**suite, "pull_requests": [{"number": 412}]},
    }
    assert traced_hook(api, monkeypatch, "check_suite", checks)["tasks"] == 1
    review = {
        "action": "submitted",
        "repository": repository,
        "pull_request": {"html_url": PR, "number": 412},
        "review": {"id": 7, "state": "changes_requested", "user": {"login": "sam"}},
    }
    assert traced_hook(api, monkeypatch, "pull_request_review", review)["tasks"] == 1
    link = _prs(api, tid)[412]
    assert (link["checks"], link["review_state"]) == ("failing", "changes_requested")

    armed = api.post(f"/api/v2/tasks/{tid}/links", json={"url": PR, "wake_once": True}, headers=headers())
    assert armed.status_code == 200, armed.text
    traced_hook(api, monkeypatch, "pull_request", pr_event("closed", merged=True, merge_commit_sha=MERGE))
    assert (_prs(api, tid)[412]["state"], _prs(api, tid)[412]["pr_sha"]) == ("merged", MERGE)

    api.app.state.store.settings.release_commit = MERGE
    push = {"ref": "refs/heads/main", "repository": repository, "after": MERGE, "commits": [{"id": MERGE}]}
    pushed = traced_hook(api, monkeypatch, "push", push)
    assert (pushed["commits"], pushed["shipped"]) == (1, [tid])
    assert _prs(api, tid)[412]["state"] == "shipped"
    assert _burst(api, tid) == [
        "Review changes requested on tico#412",
        f"tico#412 merged: {PR}. Carry this task on: say it is done, or close it.",
        f"Shipped: tico#412 is in the running release {MERGE[:12]} {PR}",
        f"Checks finished on tico#412: failed (github-actions) {PR}/checks at {HEAD[:12]}",
    ]


@pytest.mark.parametrize(("stored", "sent"), [("TicoTeam/Tico", "ticoteam/tico"), ("ticoteam/tico", "TicoTeam/Tico")])
def test_a_push_finds_its_repository_s_links_whatever_the_case(api, stored, sent):
    other = "https://github.com/ticoteam/tico-services/pull/9"
    task = post(api, "tasks", {"owner": "cpo", "title": "Mixed case", "body": "x", "links": [PR, other]})
    tid, branch = task["id"], f"tico/{task['id'][:8]}-mixed-case"
    hook(api, "pull_request", pr_event("opened"))
    hook(api, "pull_request", pr_event("opened", html_url=other))
    trees = {}
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE task_links SET repo=? WHERE task_id=? AND number=412", (stored, tid))
        for repo in (stored, "ticoteam/tico-services"):
            trees[repo] = uuid.uuid4().hex
            c.execute(
                "INSERT INTO task_links(id,task_id,kind,url,title,state,added_by,created_at,repo,branch,path,"
                "updated_at,detail) VALUES(?,?,'worktree',?,?,'present','bot:cpo',?,?,?,?,?,'{}')",
                (trees[repo], tid, "worktree:" + trees[repo], repo, H.now(), repo, branch, trees[repo], H.now()),
            )

    def push(ref, sha):
        repository = {"full_name": sent, "default_branch": "main"}
        payload = {"ref": "refs/heads/" + ref, "repository": repository, "after": sha, "head_commit": {"id": sha}}
        return hook(api, "push", payload)

    push(branch, HEAD)
    with api.app.state.store.read() as c:
        details = {
            repo: json.loads(c.execute("SELECT detail FROM task_links WHERE id=?", (link,)).fetchone()[0])
            for repo, link in trees.items()
        }
    assert details[stored]["pushed"] == HEAD and "pushed" not in details["ticoteam/tico-services"]

    push("main", MERGE)
    links = _prs(api, tid)
    assert links[412]["detail"]["recheck"]["sha"] == MERGE, "its base moved: its mergeability is read again"
    assert "recheck" not in links[9]["detail"], "another repository's pull request is not"


def test_a_signal_is_matched_in_one_read_snapshot(api, monkeypatch):
    task = post(api, "tasks", {"owner": "cpo", "title": "Checks", "body": "x", "links": [PR]})
    hook(api, "pull_request", pr_event("opened", head={"sha": HEAD}))
    matches, asked = G._signal_matches, []

    def recorded(c, event, payload):
        found = matches(c, event, payload)
        asked.append((c.in_transaction, read_cache.cache(c) is not None, found))
        return found

    monkeypatch.setattr(G, "_signal_matches", recorded)

    def status(sha):
        repository = {"full_name": "ticoteam/tico"}
        return hook(api, "status", {"repository": repository, "sha": sha, "context": "ci", "state": "success"})

    assert status("c" * 40) == {"ok": True, "tasks": 0}
    assert "checks" not in _prs(api, task["id"])[412]["detail"]
    assert status(HEAD)["tasks"] == 1
    assert _prs(api, task["id"])[412]["detail"]["checks"] == {"status:ci": "passing"}
    assert asked == [(True, True, False), (True, True, True)]
