"""A head where a check the base branch requires never ran is not a passed head (PR 6218, Dec 7: GitHub started no
PR checks run for two heads, the only check was CodeRabbit, and Tico said "Checks finished: passed" and met Checks
pass). Tico reads the base branch's required checks (its rulesets and branch protection) with the PR, and while one of
them has not reported on the head, Checks pass waits for it, is the owner's after 15 minutes, and no "passed" is sent.
"""

import json

import pytest

from backend import github as G
from backend import task_engine as E
from backend import task_requirements as R
from backend.item_sources import github as F
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.fake_github import FakeGitHub
from backend.tests.helpers.github import PR, _app, _burst, _suite, api, get, hook, post, pr_event  # noqa: F401
from backend.tests.helpers.github_facts_merge_queue import REPO, B, engineering, new, seen

CODERABBIT = {"name": "CodeRabbit", "app": "coderabbitai", "state": "success", "suite": 7, "id": 1}
CHECKS = {"name": "checks", "app": "github-actions", "state": "success", "suite": 8, "id": 2}


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        yield conn


def line(c, task_id):
    row = E.task(c, task_id)
    s = next(s for s in R.standings(c, row) if s.requirement["condition"] == "checks_pass")
    return (s.state, s.on, s.line)


def head_seen(c, minutes_ago):
    c.execute(
        "UPDATE item_metadata SET fields=json_set(fields, '$.head_seen_at', ?) WHERE item_key=?",
        (H.shift(H.now(), minutes=-minutes_ago), f"{REPO}#1"),
    )


def test_a_head_where_only_coderabbit_ran_waits_for_the_required_check(c):
    engineering(c)
    task_id = new(c, 1)
    gh = FakeGitHub()
    head = gh.open_pr(REPO, 1)
    gh.required[REPO] = ["checks"]
    gh.checks[(REPO, head)] = [dict(CODERABBIT)]
    seen(c, gh)
    assert F.pr(c, REPO, 1)["checks_state"] == "pending"
    assert line(c, task_id) == (R.WAITING, "github", "Waiting for the required check checks")
    assert E.task(c, task_id)["stage"]["name"] == "Build"
    head_seen(c, 16)
    assert line(c, task_id) == (R.NOT_MET, B, "Required check checks has not run on acme/app#1 after 15 minutes")
    # The required check runs and passes: Checks pass is met.
    gh.checks[(REPO, head)].append(dict(CHECKS))
    seen(c, gh)
    assert F.pr(c, REPO, 1)["checks_state"] == "success"
    assert E.task(c, task_id)["stage"]["name"] == "Merge"


def test_a_repo_that_requires_no_check_passes_as_before(c):
    engineering(c)
    task_id = new(c, 1)
    gh = FakeGitHub()
    head = gh.open_pr(REPO, 1)
    gh.checks[(REPO, head)] = [dict(CODERABBIT)]
    seen(c, gh)
    assert F.pr(c, REPO, 1)["checks_state"] == "success"
    assert E.task(c, task_id)["stage"]["name"] == "Merge"


def test_a_required_check_that_failed_is_not_missing():
    assert F._checks_state([CODERABBIT, {**CHECKS, "state": "failure"}], ["checks"]) == "failure"
    assert F._checks_state([CODERABBIT], ["checks"]) == "pending"
    assert F._checks_state([{**CODERABBIT, "state": "failure"}], ["checks"]) == "failure"
    # A commit status of the required name counts as that check, as on GitHub.
    status = {"name": "checks", "app": "status", "state": "success"}
    assert F._checks_state([CODERABBIT, status], ["checks"]) == "success"
    # Tico's own gate never stands in for a required check.
    gate = {"name": "checks", "app": "example-app", "state": "success", "tico": True}
    assert F._checks_state([CODERABBIT, gate], ["checks"]) == "pending"
    # A ruleset may require Tico's own merge gate: it is posted only at the Merge stage, so it is never missing.
    assert F._checks_state([CODERABBIT, CHECKS], ["checks", F.MERGE_OK]) == "success"
    assert G._overall({"CodeRabbit": "passing", "checks": "passing"}, required=["checks", F.MERGE_OK]) == "passing"


def test_the_app_reads_required_checks_from_rulesets_and_branch_protection():
    from backend.github import AppGitHub

    class Answer:
        def __init__(self, body, status=200):
            self.body, self.status_code = body, status

        def json(self):
            return self.body

    rules = [
        {"type": "deletion"},
        {
            "type": "required_status_checks",
            "parameters": {"required_status_checks": [{"context": "checks", "integration_id": 15368}]},
        },
    ]
    protection = {"protection": {"required_status_checks": {"enforcement_level": "everyone", "contexts": ["ci/x"]}}}
    off = {"protection": {"required_status_checks": {"enforcement_level": "off", "contexts": [], "checks": []}}}
    answers = {}

    class Service:
        def mint(self, repos, permissions):
            return "token", None

        def _call(self, method, path, headers=None, params=None):
            return answers["rules" if "/rules/branches/" in path else "branches"]

    G._required_read.clear()
    answers.update(branches=Answer(protection), rules=Answer(rules))
    assert AppGitHub(Service()).required_checks(REPO, "main") == ["checks", "ci/x"]
    G._required_read.clear()
    answers.update(branches=Answer(off), rules=Answer([]))
    assert AppGitHub(Service()).required_checks(REPO, "main") == []
    G._required_read.clear()
    answers.update(rules=Answer({"message": "Not Found"}, 404))
    with pytest.raises(G.GitHubRefused):
        AppGitHub(Service()).required_checks(REPO, "main")
    G._required_read.clear()


def _engine_required(api, names):
    """The engine's re-read of ticoteam/tico#412 saw its base branch require `names`."""
    with api.app.state.store.transaction() as c:
        F.save_pr(
            c, "ticoteam/tico", 412, {"state": "open", "head_sha": "a" * 40, "required_checks": names}, F.version_now()
        )


def _coderabbit(api):
    hook(
        api,
        "check_run",
        {
            "repository": {"full_name": "ticoteam/tico"},
            "check_run": {
                "name": "CodeRabbit",
                "status": "completed",
                "conclusion": "success",
                "head_sha": "a" * 40,
                "app": {"slug": "coderabbitai"},
                "check_suite": {"id": 7, "status": "completed"},
                "pull_requests": [{"number": 412}],
            },
        },
    )
    _suite(api, "coderabbitai", "completed", "success", id=7)


def test_a_required_check_that_was_skipped_has_not_run():
    """PR 6228, Dec 7: a late run started with a draft payload skipped every job, superseded the ready run, and left
    `checks` skipped at the head. CodeRabbit passed, and Tico said "Checks finished: passed". A skipped required
    check never ran, so the head waits for it in both places Tico judges checks."""
    assert F._checks_state([CODERABBIT, {**CHECKS, "state": "skipped"}], ["checks"]) == "pending"
    assert F.missing_required([CODERABBIT, {**CHECKS, "state": "skipped"}], ["checks"]) == ["checks"]
    assert G._overall({"CodeRabbit": "passing", "checks": "skipped"}, required=["checks"]) == "pending"
    # A skipped check nobody requires still passes beside a passed one.
    assert F._checks_state([CODERABBIT, {**CHECKS, "state": "skipped"}], []) == "success"
    assert G._overall({"CodeRabbit": "passing", "checks": "skipped"}) == "passing"


def test_only_coderabbit_finished_is_not_checks_passed(api):
    """PR 6218's head: the PR checks workflow never started and CodeRabbit passed. The link reads pending and no
    "Checks finished: passed" is sent; the required check passing later finishes the head."""
    _app(api)
    task = post(api, "tasks", {"owner": "cpo", "title": "Inbox rules", "body": "x", "links": [PR]})
    hook(api, "pull_request", pr_event("opened", head={"sha": "a" * 40}, base={"ref": "main"}))
    _engine_required(api, ["checks"])
    _coderabbit(api)
    link = get(api, "tasks/" + task["id"] + "/links")["links"][0]
    assert link["checks"] == "pending" and _burst(api, task["id"]) == []
    assert G._overall({"CodeRabbit": "passing"}, required=["checks"]) == "pending"
    assert G._overall({"CodeRabbit": "passing", "checks": "failing"}, required=["checks"]) == "failing"
    hook(
        api,
        "check_run",
        {
            "repository": {"full_name": "ticoteam/tico"},
            "check_run": {
                "name": "checks",
                "status": "in_progress",
                "conclusion": None,
                "head_sha": "a" * 40,
                "app": {"slug": "github-actions"},
                "check_suite": {"id": 8, "status": "in_progress"},
                "pull_requests": [{"number": 412}],
            },
        },
    )
    hook(
        api,
        "check_run",
        {
            "repository": {"full_name": "ticoteam/tico"},
            "check_run": {
                "name": "checks",
                "status": "completed",
                "conclusion": "success",
                "head_sha": "a" * 40,
                "app": {"slug": "github-actions"},
                "check_suite": {"id": 8, "status": "completed"},
                "pull_requests": [{"number": 412}],
            },
        },
    )
    _suite(api, "github-actions", "completed", "success", id=8)
    link = get(api, "tasks/" + task["id"] + "/links")["links"][0]
    assert link["checks"] == "passing"
    assert _burst(api, task["id"]) == [f"Checks finished on tico#412: passed {PR}/checks at {'a' * 12}"]


def test_with_no_required_check_known_coderabbit_alone_still_finishes(api):
    _app(api)
    task = post(api, "tasks", {"owner": "cpo", "title": "Inbox rules", "body": "x", "links": [PR]})
    hook(api, "pull_request", pr_event("opened", head={"sha": "a" * 40}, base={"ref": "main"}))
    _coderabbit(api)
    link = get(api, "tasks/" + task["id"] + "/links")["links"][0]
    assert link["checks"] == "passing"
    assert json.loads(link["detail"])["checks"]["CodeRabbit"] == "passing"
