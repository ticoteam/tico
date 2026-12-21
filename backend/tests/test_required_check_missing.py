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


def on_main(gh, draft=False):
    """A PR whose base branch is main, as every PR webhook and read names it."""
    head = gh.open_pr(REPO, 1, draft=draft)
    gh.prs[(REPO, 1)]["base_ref"] = "main"
    return head


def test_a_head_where_only_coderabbit_ran_waits_for_the_required_check(c):
    engineering(c)
    task_id = new(c, 1)
    gh = FakeGitHub()
    head = on_main(gh)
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


def test_a_ready_head_with_no_runs_waits_for_the_required_check(c):
    """Review of PR 6228: the repo's first ready PR, its rules read, no check run at all. It read "none", and with no
    other PR of the repo to say it runs checks, Checks pass was met ten minutes on as "No checks on this repo"."""
    engineering(c)
    task_id = new(c, 1)
    gh = FakeGitHub()
    on_main(gh)
    gh.required[REPO] = ["checks"]
    seen(c, gh)
    assert line(c, task_id) == (R.WAITING, "github", "Waiting for the required check checks")
    head_seen(c, 16)
    assert line(c, task_id) == (R.NOT_MET, B, "Required check checks has not run on acme/app#1 after 15 minutes")
    # A draft keeps its exception: CI that skips drafts runs nothing there.
    gh.prs[(REPO, 1)]["draft"] = True
    seen(c, gh)
    head_seen(c, 16)
    assert E.task(c, task_id)["stage"]["name"] == "Merge"


def test_unread_rules_never_pass_and_are_the_owners_after_15_minutes(c):
    """Review of PR 6228: a PR saved before its base branch's rules were read, or whose read GitHub refused, passed on
    CodeRabbit alone. Until a read names the rules for its base, its head waits; a refusal is the owner's."""
    engineering(c)
    task_id = new(c, 1)
    gh = FakeGitHub()
    head = on_main(gh)
    gh.required[REPO] = None
    gh.checks[(REPO, head)] = [dict(CODERABBIT)]
    seen(c, gh)
    assert F.pr(c, REPO, 1)["checks_state"] == "pending"
    assert line(c, task_id) == (R.WAITING, "github", "Reading the checks main requires")
    head_seen(c, 16)
    assert line(c, task_id) == (R.NOT_MET, B, "GitHub refused Tico a read of the checks main requires")
    gh.required[REPO] = []
    seen(c, gh)
    assert F.pr(c, REPO, 1)["checks_state"] == "success"
    assert E.task(c, task_id)["stage"]["name"] == "Merge"


def test_a_retarget_reads_the_new_base_branchs_rules(c):
    """Review of PR 6228: a retarget kept the old base's rules, so a CodeRabbit-only head read passed against a base
    that requires `checks`. Rules belong to the base they were read for."""
    engineering(c)
    gh = FakeGitHub()
    head = on_main(gh)
    gh.checks[(REPO, head)] = [dict(CODERABBIT)]
    seen(c, gh)
    assert F.pr(c, REPO, 1)["checks_state"] == "success"
    # The retarget webhook names the new base and no rules: unread for it.
    F.save_and_settle(c, REPO, 1, {"base_ref": "release"}, F.version_now())
    assert F.pr(c, REPO, 1)["checks_state"] == "pending" and F.required_for(F.pr(c, REPO, 1)) is None
    gh.prs[(REPO, 1)]["base_ref"] = "release"
    gh.required[REPO] = ["checks"]
    seen(c, gh)
    assert F.pr(c, REPO, 1)["checks_state"] == "pending"
    assert F.missing_required(F.pr(c, REPO, 1)["checks"], F.required_for(F.pr(c, REPO, 1))) == ["checks"]


def test_a_repo_that_requires_no_check_passes_as_before(c):
    engineering(c)
    task_id = new(c, 1)
    gh = FakeGitHub()
    head = on_main(gh)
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
    # The newest run of a required check decides: an older suite's pass does not hide a newer skip.
    rerun = [CODERABBIT, CHECKS, {**CHECKS, "state": "skipped", "suite": 9, "id": 3}]
    assert F._checks_state(rerun, ["checks"]) == "pending"
    assert F._checks_state([CODERABBIT, {**CHECKS, "id": 3}, {**CHECKS, "state": "skipped"}], ["checks"]) == "success"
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
            if "/rules/branches/" in path and (params or {}).get("page", 1) > 1:
                return answers.get("rules2", Answer([]))
            return answers["rules" if "/rules/branches/" in path else "branches"]

    G._required_read.clear()
    answers.update(branches=Answer(protection), rules=Answer(rules))
    assert AppGitHub(Service()).required_checks(REPO, "main") == ["checks", "ci/x"]
    G._required_read.clear()
    answers.update(branches=Answer(off), rules=Answer([]))
    assert AppGitHub(Service()).required_checks(REPO, "main") == []
    # GitHub pages a branch's rules: the check rule can be on a later page.
    G._required_read.clear()
    answers.update(rules=Answer([{"type": "deletion"}] * 100), rules2=Answer(rules))
    assert AppGitHub(Service()).required_checks(REPO, "main") == ["checks"]
    answers.pop("rules2")
    G._required_read.clear()
    answers.update(rules=Answer({"message": "Not Found"}, 404))
    with pytest.raises(G.GitHubRefused):
        AppGitHub(Service()).required_checks(REPO, "main")
    G._required_read.clear()


def test_required_checks_cache_evicts_expired_and_caps_size(monkeypatch):
    from backend.github import AppGitHub

    class Answer:
        def __init__(self, body):
            self.body, self.status_code = body, 200

        def json(self):
            return self.body

    class Service:
        def mint(self, repos, permissions):
            return "token", None

        def _call(self, method, path, headers=None, params=None):
            return Answer([]) if "/rules/branches/" in path else Answer({})

    clock = {"t": 100.0}
    monkeypatch.setattr(G, "_monotonic", lambda: clock["t"])
    monkeypatch.setattr(G, "REQUIRED_READ_MAX", 2)
    G._required_read.clear()
    try:
        gh = AppGitHub(Service())
        gh.required_checks("acme/r1", "main")
        clock["t"] += 1
        gh.required_checks("acme/r2", "main")
        clock["t"] += 1
        gh.required_checks("acme/r3", "main")
        assert list(G._required_read) == [("acme/r2", "main"), ("acme/r3", "main")]
        # Advance past TTL so reading an expired entry drops it and refills cleanly.
        clock["t"] += G.REQUIRED_READ_S + 10
        gh.required_checks("acme/r4", "main")
        assert list(G._required_read) == [("acme/r4", "main")]
    finally:
        G._required_read.clear()


def _engine_required(api, names):
    """The engine's re-read of ticoteam/tico#412 saw its base branch, main, require `names`."""
    read = {"state": "open", "head_sha": "a" * 40, "base_ref": "main", "required_checks": names}
    with api.app.state.store.transaction() as c:
        F.save_and_settle(c, "ticoteam/tico", 412, read, F.version_now())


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
    hook(
        api,
        "pull_request",
        pr_event("opened", number=412, head={"sha": "a" * 40}, base={"ref": "main", "sha": "b" * 40}),
    )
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


def test_coderabbit_before_the_first_rules_read_waits_for_that_read(api):
    """Review of PR 6228: the opened webhook saves a PR without its base branch's rules, and CodeRabbit can finish
    before the first full read names them. The link waits for that read, which judges it again: a base that requires
    nothing then passes, and says so once."""
    _app(api)
    task = post(api, "tasks", {"owner": "cpo", "title": "Inbox rules", "body": "x", "links": [PR]})
    hook(
        api,
        "pull_request",
        pr_event("opened", number=412, head={"sha": "a" * 40}, base={"ref": "main", "sha": "b" * 40}),
    )
    _coderabbit(api)
    link = get(api, "tasks/" + task["id"] + "/links")["links"][0]
    assert link["checks"] == "pending" and _burst(api, task["id"]) == []
    assert json.loads(link["detail"])["checks"]["CodeRabbit"] == "passing"
    with api.app.state.store.read() as c:
        assert F.pr(c, "ticoteam/tico", 412)["due_at"]  # marked for the next pass's full read
    _engine_required(api, [])
    link = get(api, "tasks/" + task["id"] + "/links")["links"][0]
    assert link["checks"] == "passing"
    assert _burst(api, task["id"]) == [f"Checks finished on tico#412: passed {PR}/checks at {'a' * 12}"]


def test_the_first_rules_read_does_not_pass_a_link_on_its_stale_copy(api):
    """CodeRabbit on PR 6228: the link held pending while rules were unread has a stored copy where `checks` passed.
    The first full read finds a newer `checks` run skipped (its webhook missed) and that `checks` is required. The link
    stays pending: the stored copy is not the read, and no "Checks finished: passed" is sent."""
    _app(api)
    task = post(api, "tasks", {"owner": "cpo", "title": "Inbox rules", "body": "x", "links": [PR]})
    hook(
        api,
        "pull_request",
        pr_event("opened", number=412, head={"sha": "a" * 40}, base={"ref": "main", "sha": "b" * 40}),
    )
    _coderabbit(api)
    run = {
        "name": "checks",
        "status": "completed",
        "conclusion": "success",
        "head_sha": "a" * 40,
        "app": {"slug": "github-actions"},
        "check_suite": {"id": 8, "status": "completed"},
        "pull_requests": [{"number": 412}],
    }
    hook(api, "check_run", {"repository": {"full_name": "ticoteam/tico"}, "check_run": run})
    _suite(api, "github-actions", "completed", "success", id=8)
    assert get(api, "tasks/" + task["id"] + "/links")["links"][0]["checks"] == "pending"
    read = {
        "state": "open",
        "head_sha": "a" * 40,
        "base_ref": "main",
        "required_checks": ["checks"],
        "checks": [
            {"name": "CodeRabbit", "app": "coderabbitai", "state": "success", "suite": 7, "id": 1},
            {"name": "checks", "app": "github-actions", "state": "skipped", "suite": 9, "id": 3},
        ],
    }
    with api.app.state.store.transaction() as c:
        F.save_and_settle(c, "ticoteam/tico", 412, read, F.version_now())
    assert get(api, "tasks/" + task["id"] + "/links")["links"][0]["checks"] == "pending"
    assert _burst(api, task["id"]) == []


def test_a_skipped_required_check_from_a_webhook_does_not_finish_the_head(api):
    _app(api)
    task = post(api, "tasks", {"owner": "cpo", "title": "Inbox rules", "body": "x", "links": [PR]})
    hook(
        api,
        "pull_request",
        pr_event("opened", number=412, head={"sha": "a" * 40}, base={"ref": "main", "sha": "b" * 40}),
    )
    _engine_required(api, ["checks"])
    _coderabbit(api)
    run = {
        "name": "checks",
        "status": "completed",
        "conclusion": "skipped",
        "head_sha": "a" * 40,
        "app": {"slug": "github-actions"},
        "check_suite": {"id": 8, "status": "completed"},
        "pull_requests": [{"number": 412}],
    }
    hook(api, "check_run", {"repository": {"full_name": "ticoteam/tico"}, "check_run": run})
    _suite(api, "github-actions", "completed", "skipped", id=8)
    link = get(api, "tasks/" + task["id"] + "/links")["links"][0]
    assert link["checks"] == "pending" and _burst(api, task["id"]) == []
