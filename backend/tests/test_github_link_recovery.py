"""A task's pull request link after a check failed, was cancelled or waits for approval: it shows a pass, and says
"Checks finished ... passed", only once the check that blocked it has cleared (task 9047). Every case goes through the
webhook and the background read (`refresh_pending_checks`), against a GitHub that pages, can lag and can refuse."""

import pytest

from backend import github as G
from backend import hubdb as H
from backend import pr_blockers as PB
from backend.store import Problem
from backend.tests.helpers.github import PR, _app, _burst, _prs, _status, api, hook, post, pr_event  # noqa: F401

HEAD = "a" * 40
ACTIONS = "github-actions"
CIRCLE = "circleci-checks"
PASSED = f"Checks finished on tico#412: passed {PR}/checks at {HEAD[:12]}"


def at(minute, second=0):
    return f"2026-12-28T13:{minute:02d}:{second:02d}Z"


class Answer:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body


class GitHub:
    """One commit's check suites, check runs, statuses and workflow runs."""

    def __init__(self):
        self.suites, self.jobs, self.flows, self.statuses = {}, {}, {}, []
        self.denied, self.broken, self.asked = False, None, []

    def suite(self, id, conclusion, minute, jobs, app=ACTIONS, flow=1, event="pull_request", began=None, attempt=1):
        """A suite as it stands since `minute`; `jobs` is [(check run id, name, conclusion)], None for one still going.
        An Actions suite is one run of workflow `flow`, whose finish time is the suite's own."""
        status = "completed" if conclusion else "in_progress"
        began = began if began is not None else minute - 1
        self.suites[id] = {
            "id": id,
            "app": {"slug": app},
            "status": status,
            "conclusion": conclusion,
            "created_at": at(began),
            "updated_at": at(minute),
            "latest_check_runs_count": len(jobs),
        }
        self.jobs[id] = [
            {
                "id": run,
                "name": name,
                "status": "completed" if result else "in_progress",
                "conclusion": result,
                "started_at": at(began),
                "completed_at": at(minute) if result else None,
                "app": {"slug": app},
                "check_suite": {"id": id},
            }
            for run, name, result in jobs
        ]
        if app == ACTIONS:
            self.flows[id] = {
                "id": id * 10,
                "check_suite_id": id,
                "workflow_id": flow,
                "event": event,
                "head_branch": "export",
                "status": status,
                "conclusion": conclusion,
                "run_attempt": attempt,
                "run_started_at": at(began),
                "updated_at": at(minute),
            }
        return self

    def mint(self, repos, permissions, *args, **kw):
        if self.denied and "actions" in permissions:
            raise Problem("github_app_permissions", "Actions is not accepted", 403)
        return "token", "later"

    def call(self, method, path, headers=None, params=None):
        self.asked.append(path)
        name = path.rsplit("/", 1)[1]
        if name == self.broken:
            return Answer({}, 502)
        jobs = sorted((j for rows in self.jobs.values() for j in rows), key=lambda j: -j["id"])
        rows, field = {
            "check-suites": (list(self.suites.values()), "check_suites"),
            "check-runs": (jobs, "check_runs"),
            "status": (self.statuses, "statuses"),
            "runs": (list(self.flows.values()), "workflow_runs"),
        }[name]
        start = params["per_page"] * (params["page"] - 1)
        return Answer({"total_count": len(rows), field: rows[start : start + params["per_page"]]})


class World:
    def __init__(self, api, monkeypatch):
        self.api, self.gh = api, GitHub()
        _app(api)
        self.task = post(api, "tasks", {"owner": "cpo", "title": "Wait on CI", "body": "x", "links": [PR]})
        hook(api, "pull_request", pr_event("opened", number=412, state="open", head={"sha": HEAD, "ref": "export"}))
        self.service = api.app.state.github_app
        with self.service.store.transaction() as c:
            c.execute(
                "INSERT INTO repositories(full_name,reachable,enabled,added_by,updated_at) VALUES(?,1,1,?,?)",
                ("ticoteam/tico", "human:ana", H.now()),
            )
        monkeypatch.setattr(self.service, "row", lambda c=None: {"slug": "example-app", "org": "ticoteam"})
        monkeypatch.setattr(self.service, "mint", self.gh.mint)
        monkeypatch.setattr(self.service, "_call", self.gh.call)

    def job(self, suite, run, name, conclusion, minute, app=ACTIONS, suite_status="in_progress", status=None):
        """A check run's webhook."""
        payload = {
            "id": run,
            "name": name,
            "status": status or ("completed" if conclusion else "in_progress"),
            "conclusion": conclusion,
            "started_at": at(minute),
            "completed_at": at(minute) if conclusion else None,
            "head_sha": HEAD,
            "app": {"slug": app},
            "check_suite": {"id": suite, "status": suite_status},
            "pull_requests": [{"number": 412}],
        }
        hook(self.api, "check_run", {"repository": {"full_name": "ticoteam/tico"}, "check_run": payload})

    def ended(self, suite, conclusion, minute, app=ACTIONS):
        """A check suite's webhook."""
        payload = {
            "id": suite,
            "status": "completed" if conclusion else "queued",
            "conclusion": conclusion,
            "updated_at": at(minute),
            "head_sha": HEAD,
            "app": {"slug": app},
            "pull_requests": [{"number": 412}],
        }
        hook(self.api, "check_suite", {"repository": {"full_name": "ticoteam/tico"}, "check_suite": payload})

    def read(self):
        """One background pass, long after the last webhook."""
        with self.service.store.transaction() as c:
            c.execute("UPDATE task_links SET updated_at=?", (H.shift(H.now(), minutes=-30),))
        G._pending_reads.clear()
        G.refresh_pending_checks(self.service)
        return self.shown

    @property
    def shown(self):
        return _prs(self.api, self.task["id"])[412]["checks"]

    @property
    def passes(self):
        """How many times this head was said to have passed."""
        detail = _prs(self.api, self.task["id"])[412]["detail"]
        said = _burst(self.api, self.task["id"])
        assert (PASSED in said) == (f"{HEAD}:pass" in detail.get("checks_done", []))
        return said.count(PASSED)

    def quiet(self, *states):
        assert self.shown in (states or ("cancelled", "pending", "approval", "failing")), self.shown
        assert self.passes == 0


@pytest.fixture
def w(api, monkeypatch):  # noqa: F811
    return World(api, monkeypatch)


def went_red(w, conclusion="cancelled", app=ACTIONS):
    """Suite 1's `lint` (check run 20) ends at minute 5 without passing."""
    w.job(1, 20, "lint", conclusion, 5, app=app, suite_status="completed")
    w.ended(1, conclusion, 5, app=app)
    w.gh.suite(1, conclusion, 5, [(20, "lint", conclusion)], app=app)


def passed_later(w, suite=2, run=30, minute=8, began=6, app=ACTIONS, flow=1, **kw):
    """Another suite's `lint` passes, by webhook and in GitHub's lists."""
    w.job(suite, run, "lint", None, began, app=app)
    w.job(suite, run, "lint", "success", minute, app=app)
    w.ended(suite, "success", minute, app=app)
    w.gh.suite(suite, "success", minute, [(run, "lint", "success")], app=app, flow=flow, began=began, **kw)


def confirmed(w):
    """The link passes and says so once, also after GitHub's lists are read again and a webhook is delivered twice."""
    assert (w.read(), w.passes) == ("passing", 1)
    w.ended(2, "success", 8)
    assert (w.read(), w.passes) == ("passing", 1)


@pytest.mark.parametrize("conclusion", ["failure", "cancelled"])
def test_a_newer_run_of_the_workflow_clears_a_red_one_once_github_confirms_it(w, conclusion):
    went_red(w, conclusion)
    passed_later(w)
    w.quiet("failing" if conclusion == "failure" else "cancelled")
    confirmed(w)


def test_a_run_again_in_the_same_suite_clears_it_and_needs_no_workflow_list(w):
    w.gh.denied = True
    went_red(w)
    passed_later(w, suite=1)
    w.quiet("cancelled")
    assert (w.read(), w.passes) == ("passing", 1)


def test_two_jobs_of_one_name_in_one_suite_are_not_two_attempts(w):
    w.job(1, 25, "lint", None, 1)
    w.job(1, 20, "lint", "cancelled", 5)
    w.job(1, 25, "lint", "success", 6, suite_status="completed")
    w.quiet()
    w.gh.suite(1, "success", 4, [(25, "lint", "success")])  # from before the cancellation
    w.read()
    w.quiet()
    w.gh.suite(1, "cancelled", 6, [(20, "lint", "cancelled"), (25, "lint", "success")])
    w.read()
    w.ended(1, "cancelled", 6)
    w.quiet("cancelled")
    passed_later(w)
    confirmed(w)


def test_a_cancellation_beyond_the_stored_checks_outlives_an_older_green_read(w):
    for n in range(G.CHECKS_KEPT):
        w.job(3, 1000 + n, f"t{n}", None, 1)
    w.ended(1, "cancelled", 5)
    assert w.shown == "pending"
    w.gh.suite(3, "success", 4, [(1000 + n, f"t{n}", "success") for n in range(G.CHECKS_KEPT)], flow=3)
    w.gh.suite(1, "success", 3, [(10, "lint", "success")])
    w.read()
    w.quiet("cancelled")
    w.gh.suite(1, "cancelled", 5, [(20, "lint", "cancelled")])
    passed_later(w)
    confirmed(w)


@pytest.mark.parametrize("suite", ["success", None])
def test_a_read_that_still_lists_the_cancelled_job_as_running_keeps_it(w, suite):
    went_red(w)
    passed_later(w, flow=2)
    w.gh.suite(1, suite, 3, [(20, "lint", None)])
    w.read()
    w.quiet("cancelled", "pending")
    w.ended(2, "success", 8)
    w.quiet("cancelled", "pending")
    went_red(w)
    passed_later(w)
    confirmed(w)


def test_an_older_attempts_late_pass_clears_nothing(w):
    went_red(w)
    w.job(1, 10, "lint", "success", 2, suite_status="completed")
    w.ended(1, "success", 2)
    w.quiet("cancelled")
    w.gh.suite(1, "success", 2, [(10, "lint", "success")])
    w.read()
    w.quiet("cancelled")


def test_a_job_awaiting_approval_is_not_covered_by_another_of_its_name(w):
    w.job(1, 20, "deploy", None, 1, status="waiting")
    w.job(2, 30, "deploy", None, 1, status="waiting")
    w.job(2, 30, "deploy", "success", 2)
    w.quiet("approval")
    w.job(1, 20, "deploy", None, 3)
    w.quiet("pending")  # approved: the link no longer says it waits
    w.job(1, 20, "deploy", "success", 4)
    w.ended(1, "success", 4)
    w.ended(2, "success", 4)
    assert (w.shown, w.passes) == ("passing", 1)


def test_another_app_replaces_its_cancelled_check_with_a_new_one_in_its_suite(w):
    """An App has one suite per commit: a new check joins it, and GitHub gives the suite its worst check's result."""
    w.gh.denied = True
    went_red(w, app=CIRCLE)
    passed_later(w, suite=1, app=CIRCLE)
    w.quiet("cancelled")
    assert (w.read(), w.passes) == ("passing", 1)
    w.ended(1, "success", 8, app=CIRCLE)
    assert (w.read(), w.passes) == ("passing", 1)


@pytest.mark.parametrize("suite", [1, 2])
def test_another_apps_later_job_of_the_same_name_is_no_proof_of_a_retry(w, suite):
    went_red(w, app=CIRCLE)
    passed_later(w, suite=suite, app=CIRCLE)
    if suite == 1:  # two jobs, one after the other: GitHub's result for the suite is the cancelled one's
        w.gh.suite(1, "cancelled", 8, [(20, "lint", "cancelled"), (30, "lint", "success")], app=CIRCLE)
    for _ in range(2):
        w.read()
        w.quiet("cancelled")


def test_a_newer_run_whose_jobs_have_other_names_is_confirmed_by_the_background_read(w):
    went_red(w, "failure")
    w.job(2, 30, "lint (retry)", None, 6)
    w.job(2, 30, "lint (retry)", "success", 8)
    w.ended(2, "success", 8)
    w.gh.suite(2, "success", 8, [(30, "lint (retry)", "success")], began=6)
    w.quiet("failing")
    confirmed(w)


@pytest.mark.parametrize("suite", [1, 2])
def test_a_read_older_than_the_webhooks_does_not_end_the_wait(w, suite):
    went_red(w)
    before = _burst(w.api, w.task["id"])
    passed_later(w, suite=suite)
    w.gh.suite(1, "cancelled", 5, [(20, "lint", "cancelled")])
    w.gh.suites.pop(2, None), w.gh.jobs.pop(2, None), w.gh.flows.pop(2, None)
    w.read()
    w.quiet("cancelled")
    assert _burst(w.api, w.task["id"]) == before
    w.gh.suite(suite, "success", 8, [(30, "lint", "success")], began=6)
    assert (w.read(), w.passes) == ("passing", 1)


@pytest.mark.parametrize("answer", ["denied", "workflow list down", "check list down", "cancelled run not listed yet"])
def test_a_red_link_waits_silently_while_github_cannot_confirm(w, answer):
    went_red(w)
    before = _burst(w.api, w.task["id"])
    passed_later(w)
    w.gh.denied = answer == "denied"
    w.gh.broken = {"workflow list down": "runs", "check list down": "check-runs"}.get(answer)
    flow = w.gh.flows.pop(1) if answer.startswith("cancelled") else None
    w.read()
    w.read()
    w.quiet("cancelled")
    assert _burst(w.api, w.task["id"]) == before
    w.gh.denied, w.gh.broken = False, None
    if flow:
        w.gh.flows[1] = flow
    confirmed(w)


NOT_REPLACED = {
    "another workflow": {"flow": 2},
    "another event": {"event": "push"},
    "an earlier run": {"began": 3, "minute": 6},
}


@pytest.mark.parametrize("why", NOT_REPLACED)
def test_a_pass_of_something_else_leaves_the_red_run_and_says_so_once_read(w, why):
    went_red(w)
    passed_later(w, **NOT_REPLACED[why])
    w.quiet("cancelled")
    w.read()
    w.quiet("cancelled")
    assert [said for said in _burst(w.api, w.task["id"]) if "cancelled, not failed" in said]


@pytest.mark.parametrize("conclusion", [None, "failure", "cancelled", "skipped"])
def test_a_newer_run_that_did_not_pass_replaces_nothing(w, conclusion):
    went_red(w)
    passed_later(w)
    w.gh.suite(2, conclusion, 9, [(40, "lint", conclusion)], began=8, attempt=2)
    w.read()
    w.quiet()


def test_a_confirmed_recovery_keeps_an_unrelated_blocker(w):
    went_red(w, "failure")
    w.job(4, 45, "docs", "failure", 5, suite_status="completed")
    w.ended(4, "failure", 5)
    w.gh.suite(4, "failure", 5, [(45, "docs", "failure")], flow=4)
    passed_later(w)
    w.read()
    w.quiet("failing")
    checks = _prs(w.api, w.task["id"])[412]["detail"]["checks"]
    assert (checks["docs"], checks["lint"]) == ("failing", "passing")


def test_a_failed_status_beside_a_recovery_still_blocks(w):
    went_red(w)
    _status(w.api, "ci/legacy", "failure")
    w.gh.statuses = [{"context": "ci/legacy", "state": "failure"}]
    passed_later(w)
    w.read()
    w.quiet("failing")


def test_a_red_suite_stored_before_records_were_kept_recovers(w):
    went_red(w, "failure")
    with w.service.store.transaction() as c:
        c.execute("UPDATE task_links SET detail=json_remove(detail,'$.blocked_suites')")
    passed_later(w)
    w.quiet("failing")
    confirmed(w)


def test_a_new_commit_starts_without_the_old_blockers(w):
    went_red(w)
    w.job(3, 50, "deploy", None, 5, status="waiting")
    hook(w.api, "pull_request", pr_event("synchronize", number=412, state="open", head={"sha": "b" * 40}))
    detail = _prs(w.api, w.task["id"])[412]["detail"]
    assert not {"blocked_suites", "awaiting_approval", "checks_confirm"} & set(detail)


def test_a_recovery_is_read_after_a_quiet_minute_and_an_unconfirmed_one_every_ten(w):
    def passes(quiet_s):
        with w.service.store.transaction() as c:
            c.execute("UPDATE task_links SET updated_at=?", (stamp[quiet_s],))
        w.gh.asked.clear()
        G.refresh_pending_checks(w.service)
        return bool(w.gh.asked)

    stamp = {s: H.shift(H.now(), seconds=-s) for s in (30, 90)}
    w.gh.denied = True
    G._pending_reads.clear()
    went_red(w)
    assert not passes(90)  # nothing says it recovered
    passed_later(w)
    assert not passes(30)
    assert passes(90)
    w.gh.denied = False
    assert not passes(90)


def test_a_failed_suite_running_again_shows_as_running(w):
    went_red(w, "failure")
    w.job(1, 40, "lint", None, 6)
    w.quiet("pending")


def test_a_cancelled_run_no_newer_one_replaced_is_announced_once_the_read_decides(w):
    w.job(2, 30, "lint", None, 1)
    went_red(w)
    passed_later(w, flow=2)
    assert not _burst(w.api, w.task["id"])
    for _ in range(2):
        w.read()
        w.quiet("cancelled")
        assert ["cancelled, not failed" in said for said in _burst(w.api, w.task["id"])] == [True]


RAN = f"suite:{ACTIONS}#1"
NEXT = f"suite:{ACTIONS}#2"


def listing():
    """Suite 1 was cancelled at minute 5; suite 2, the next run of its workflow, passed at minute 8."""

    def suite(state, minute):
        return {"state": state, "at": at(minute), "jobs": 1}

    def job(n, state, began, ended):
        return {
            "id": n * 10,
            "suite": f"suite:{ACTIONS}#{n}",
            "name": "lint",
            "state": state,
            "began": at(began),
            "ended": at(ended),
        }

    def flow(n, conclusion, began, ended):
        row = {"id": n, "workflow": "ci", "status": "completed", "conclusion": conclusion}
        return {**row, "began": at(began), "at": at(ended)}

    read = PB.Listing(
        {f"suite:{ACTIONS}#1": suite("cancelled", 5), f"suite:{ACTIONS}#2": suite("passing", 8)},
        [job(1, "cancelled", 4, 5), job(2, "passing", 6, 8)],
        {},
    )
    read.flows = {RAN: flow(1, "cancelled", 4, 5), NEXT: flow(2, "success", 6, 8)}
    return read


def test_a_replaced_run_is_settled_with_its_job():
    read = listing()
    assert read.settle({RAN: {"state": "cancelled", "at": at(5)}}) == ({RAN}, {}, set())
    assert read.checks({RAN}) == {NEXT: "passing", "lint": "passing"}


LAGGING = {
    "the suite list is older than the cancellation": lambda r: r.suites[RAN].update(at=at(4)),
    "the run list is older than the cancellation": lambda r: r.flows[RAN].update(at=at(4)),
    "the newer run was started again": lambda r: r.flows[NEXT].update(status="queued", conclusion=None),
    "the newer suite is still listed as running": lambda r: r.suites[NEXT].update(state="pending"),
    "a job of the newer suite is still listed as running": lambda r: r.jobs[1].update(state="pending"),
    "the newer suite lists no job": lambda r: r.jobs.pop(),
    "a job of the newer suite is listed as cancelled": lambda r: r.jobs[1].update(state="cancelled"),
    "a job of the newer suite is not listed": lambda r: r.suites[NEXT].update(jobs=2),
    "the cancelled job is still listed as running": lambda r: r.jobs[0].update(state="pending"),
    "the cancelled job is not listed": lambda r: r.jobs.pop(0),
    "GitHub does not say how many jobs the suite has": lambda r: r.suites[RAN].update(jobs=None),
}


@pytest.mark.parametrize("why", LAGGING)
def test_lists_that_disagree_prove_nothing_and_decide_nothing(why):
    read = listing()
    LAGGING[why](read)
    replaced, standing, undecided = read.settle({RAN: {"state": "cancelled", "at": at(5)}})
    assert (replaced, set(standing), undecided) == (set(), {RAN}, {RAN})


def test_a_newer_suite_past_the_stored_checks_still_puts_the_red_one_in_doubt():
    blocked = {RAN: {"state": "cancelled", "at": at(5)}}
    assert PB.in_doubt({RAN: "cancelled"}, blocked, {RAN: ["lint"], NEXT: ["lint"]}, G.SUITE_RUN_NAMES) == {RAN}
    assert not PB.in_doubt({RAN: "cancelled"}, blocked, {RAN: ["lint"], NEXT: ["docs"]}, G.SUITE_RUN_NAMES)
