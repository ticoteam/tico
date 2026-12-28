"""A newer run of the same GitHub Actions workflow at the same commit is the one that counts (task 8942, PR 7478): both
in the metadata Checks pass reads and in the state a task's pull request link shows."""

import itertools
import json

import pytest

from backend import github as G
from backend import task_engine as E
from backend import task_requirements as R
from backend.item_sources import github as F
from backend.item_sources import github_runs as RUNS
from backend.store import H, Problem
from backend.tests.helpers import engine as X
from backend.tests.helpers.github_facts_merge_queue import REPO, B, engineering, new

HEAD = "a" * 40
FAILED = (R.NOT_MET, B, "Checks failed on acme/app#1: plan, checks")
RUNNING = (R.WAITING, "github", "Checks running")
PASSED = (R.MET, None, "Checks pass")


class Actions:
    """GitHub's answers for one commit, through the App's client: each workflow run is one check suite, and check runs
    are listed newest first."""

    def __init__(self, store=None):
        self.store, self.runs, self.jobs, self.asked = store, [], [], []
        self.refuse, self.status = False, 200
        self.statuses = []
        self.attempts = {}  # (run id, attempt): the jobs of that attempt
        self.before_runs = lambda: None  # what happens on GitHub just before it lists the workflow runs

    def workflow(self, suite, conclusion, jobs, workflow=1, event="pull_request", started=None, attempt=1):
        """One workflow run (`conclusion` None: still going) and its jobs {name: conclusion}. A run
        started again (`attempt`) keeps its id and its suite, and its new jobs take the place of the old ones."""
        self.runs = [r for r in self.runs if r["check_suite_id"] != suite]
        self.jobs = [j for j in self.jobs if j["check_suite"]["id"] != suite]
        status = "completed" if conclusion else "in_progress"
        self.runs.append(
            {
                "id": suite * 10,
                "name": "PR checks",
                "workflow_id": workflow,
                "check_suite_id": suite,
                "event": event,
                "head_branch": "fix",
                "status": status,
                "conclusion": conclusion,
                "run_attempt": attempt,
                "run_started_at": started or f"2026-12-28T13:{suite:02d}:00Z",
            }
        )
        self.attempts[suite * 10, attempt] = mine = []
        for at, (name, result) in enumerate(jobs.items()):
            mine.append(
                {
                    "id": suite * 1000 + attempt * 100 + at,
                    "name": name,
                    "status": "completed" if result else "in_progress",
                    "conclusion": result,
                    "app": {"slug": "github-actions"},
                    "check_suite": {"id": suite},
                }
            )
        self.jobs.extend(mine)

    def row(self, c=None):
        return {"slug": "tico-app", "org": "acme"}

    def mint(self, repos, permissions):
        if self.refuse and "actions" in permissions:
            raise Problem("github_app_permissions", "Actions is not accepted", 403)
        return "token", None

    def _call(self, method, path, headers=None, params=None):
        self.asked.append(path)
        if path.endswith("/actions/runs"):
            assert params["head_sha"] == HEAD
            self.before_runs()
            return Answer({"workflow_runs": self.runs}, self.status)
        if path.endswith("/jobs"):
            *_, run, _, attempt, _ = path.split("/")
            return Answer({"jobs": self.attempts.get((int(run), int(attempt)), [])})
        if path.endswith("/check-runs"):
            return Answer({"check_runs": sorted(self.jobs, key=lambda j: -j["id"])})
        if path.endswith("/check-suites"):
            app = {"slug": "github-actions"}
            return Answer({"check_suites": [{**r, "id": r["check_suite_id"], "app": app} for r in self.runs]})
        return Answer({"statuses": self.statuses})


class Answer:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body


STALLED = {"plan": "failure", "checks": "failure", "web build": "skipped"}
GREEN = {"plan": "success", "checks": "success", "web build": "success"}


def stalled_then(suite=2, conclusion="success", jobs=GREEN, **kw):
    gh = Actions()
    gh.workflow(1, "failure", STALLED)
    gh.workflow(suite, conclusion, jobs, **kw)
    return gh


def also_failed(gh, conclusion="failure"):
    gh.workflow(9, conclusion, {"docs": "failure"}, workflow=9)
    return gh


CASES = {
    "a newer run passed": (stalled_then(), PASSED, "passing"),
    "a newer run is going, and all its jobs so far passed": (
        stalled_then(conclusion=None, jobs={"plan": "success"}),
        RUNNING,
        "pending",
    ),
    "a newer run is going, and one of its jobs failed": (
        stalled_then(conclusion=None, jobs={"plan": "success", "lint": "failure", "integration": None}),
        RUNNING,
        "pending",
    ),
    "a newer run is going with a failed job, and another workflow failed": (
        also_failed(stalled_then(conclusion=None, jobs={"plan": "success", "lint": "failure"})),
        (R.NOT_MET, B, "Checks failed on acme/app#1: docs"),
        "failing",
    ),
    "a first run is going, and one of its jobs failed": (
        also_failed(Actions(), None),
        (R.NOT_MET, B, "Checks failed on acme/app#1: docs"),
        "failing",
    ),
    "a newer run failed elsewhere": (
        stalled_then(conclusion="failure", jobs={"plan": "success", "lint": "failure"}),
        (R.NOT_MET, B, "Checks failed on acme/app#1: lint"),
        "failing",
    ),
    "another workflow with the same job names passed": (stalled_then(workflow=2), FAILED, "failing"),
    "the same workflow passed for a push": (stalled_then(event="push"), FAILED, "failing"),
    "a newer run was cancelled": (stalled_then(conclusion="cancelled", jobs={"plan": "cancelled"}), FAILED, "failing"),
    "a newer run skipped every job, as on a draft": (
        stalled_then(conclusion="skipped", jobs=dict.fromkeys(STALLED, "skipped")),
        FAILED,
        "failing",
    ),
    "a newer run is queued with no job yet": (stalled_then(conclusion=None, jobs={}), RUNNING, "pending"),
    "a newer run never started": (stalled_then(conclusion="startup_failure", jobs={}), FAILED, "failing"),
    "the red run was started again after the green one": (
        stalled_then(started="2026-12-28T12:00:00Z"),
        FAILED,
        "failing",
    ),
}


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        yield conn


def checks_line(c, task_id):
    s = next(s for s in R.standings(c, E.task(c, task_id)) if s.requirement["condition"] == "checks_pass")
    return (s.state, s.on, s.line)


def save(c, gh):
    checks = G.AppGitHub(gh).read_checks(REPO, HEAD)
    F.save_pr(c, REPO, 1, {"state": "open", "head_sha": HEAD, "checks": checks}, F.version_now())


@pytest.mark.parametrize("case", CASES)
def test_the_newest_run_of_each_workflow_decides_checks_pass_and_the_link(c, case):
    gh, line, state = CASES[case]
    engineering(c)
    task_id = new(c, 1)
    save(c, gh)
    got = checks_line(c, task_id)
    if line == FAILED:  # which names come first is GitHub's order
        assert got[:2] == FAILED[:2] and "plan" in got[2] and "checks" in got[2]
    else:
        assert got == line
    read = G.read_checks(gh, {}, REPO, HEAD)
    assert G._overall(read, read.suite_runs) == state
    if state == "passing":
        assert {read[name] for name in GREEN} == {"passing"}  # never the replaced run's results by name


def test_without_leave_to_read_workflow_runs_every_run_counts_and_an_outage_changes_nothing(c):
    gh = stalled_then()
    for gh.refuse, gh.status in ((True, 200), (False, 403)):
        assert F._checks_state(G.AppGitHub(gh).read_checks(REPO, HEAD)) == "failure"
        link = G.read_checks(gh, {}, REPO, HEAD)
        assert G._overall(link, link.suite_runs) == "failing"
    gh.status = 502
    for read in (lambda: G.AppGitHub(gh).read_checks(REPO, HEAD), lambda: G.read_checks(gh, {}, REPO, HEAD)):
        with pytest.raises(G.GitHubRefused):  # the caller keeps what it had
            read()


def test_workflow_runs_are_read_only_when_an_actions_run_is_red():
    gh = Actions()
    gh.workflow(1, "success", GREEN)
    gh.workflow(2, "skipped", dict.fromkeys(GREEN, "skipped"))
    G.AppGitHub(gh).read_checks(REPO, HEAD)
    G.read_checks(gh, {}, REPO, HEAD)
    assert not [path for path in gh.asked if path.endswith("/actions/runs")]


def save_red_only(c):
    """The metadata as it was before the newer run: the first run's red checks alone."""
    gh = Actions()
    gh.workflow(1, "failure", STALLED)
    save(c, gh)


def test_webhooks_of_a_newer_run_ask_for_the_read_that_clears_the_older_one(c):
    engineering(c)
    task_id = new(c, 1)
    gh = Actions()
    gh.workflow(1, "failure", STALLED)
    save(c, gh)

    def due():
        return F.due_reads(c, H.now()) == [(REPO, 1)]

    def hook(event, body):
        F.webhook(c, event, {event: {"head_sha": HEAD, **body}, "repository": {"full_name": REPO}}, "tico-app")

    hook("workflow_run", {"check_suite_id": 1})
    assert not due()  # one run, red: a read would say the same
    gh.workflow(2, None, {})
    hook("workflow_run", {"check_suite_id": 2})  # queued, before its first job
    assert due()
    save(c, gh)
    assert checks_line(c, task_id) == RUNNING and not due()
    save_red_only(c)
    gh.workflow(2, None, {"plan": None})
    hook("check_run", next(j for j in gh.jobs if j["check_suite"]["id"] == 2))  # its first job, the run's news missed
    assert due()
    save(c, gh)
    assert checks_line(c, task_id) == RUNNING and not due()
    gh.workflow(2, "success", GREEN)
    for job in gh.jobs:
        if job["check_suite"]["id"] == 2:
            hook("check_run", job)
    assert checks_line(c, task_id) == RUNNING and not due()  # the run itself has not finished
    hook("workflow_run", {"check_suite_id": 2})
    assert due()
    save(c, gh)
    assert checks_line(c, task_id) == PASSED


def test_a_job_that_fails_in_a_newer_run_waits_for_that_run_to_finish(c):
    """The webhook of the failed job comes after the read that saw the newer run going."""
    engineering(c)
    task_id = new(c, 1)
    gh = stalled_then(conclusion=None, jobs={"plan": "success", "integration": None})
    save(c, gh)
    gh.workflow(2, None, {"plan": "success", "integration": None, "lint": "failure"})
    F.webhook(c, "check_run", {"check_run": {**gh.jobs[-1], "head_sha": HEAD}, "repository": {"full_name": REPO}})
    assert checks_line(c, task_id) == RUNNING
    gh.workflow(2, "failure", {"plan": "success", "integration": "success", "lint": "failure"})
    save(c, gh)
    assert checks_line(c, task_id) == (R.NOT_MET, B, "Checks failed on acme/app#1: lint")


CANCELLED = {"checks": "cancelled"}


@pytest.mark.parametrize(
    ("workflow", "refuse", "line", "state"),
    [
        (1, False, PASSED, "passing"),  # the concurrency group's duplicate
        (2, False, (R.NOT_MET, B), "cancelled"),  # another workflow: the cancelled one never ran
        # No leave to read workflows: every run counts, also where the name says it was replaced.
        (2, True, (R.NOT_MET, B), "cancelled"),
        (1, True, (R.NOT_MET, B), "cancelled"),
    ],
)
def test_a_cancelled_run_is_replaced_by_its_workflow_not_by_a_job_name(c, workflow, refuse, line, state):
    engineering(c)
    task_id = new(c, 1)
    gh = Actions()
    gh.workflow(1, "cancelled", CANCELLED)
    save(c, gh)
    gh.workflow(2, "success", {"checks": "success"}, workflow=workflow)
    gh.refuse = refuse
    F.webhook(c, "check_run", {"check_run": {**gh.jobs[-1], "head_sha": HEAD}, "repository": {"full_name": REPO}})
    assert checks_line(c, task_id) == RUNNING  # not passed, and not cancelled: the read says which
    assert F.due_reads(c, H.now()) == [(REPO, 1)]
    save(c, gh)
    assert checks_line(c, task_id)[: len(line)] == line
    read = G.read_checks(gh, {}, REPO, HEAD)
    assert G._overall(read, read.suite_runs) == state


def test_a_draft_s_skipped_run_replaces_the_run_it_cancelled_but_never_a_failed_one():
    gh = Actions()
    gh.workflow(2, "cancelled", CANCELLED)
    gh.workflow(3, "skipped", {"checks": "skipped"})
    assert F._checks_state(G.AppGitHub(gh).read_checks(REPO, HEAD)) == "skipped"
    gh.workflow(1, "failure", STALLED)
    assert F._checks_state(G.AppGitHub(gh).read_checks(REPO, HEAD)) == "failure"


@pytest.mark.parametrize(
    ("conclusion", "metadata", "link"), [("failure", "failure", "failing"), ("success",) * 2 + ("passing",)]
)
def test_a_newer_run_that_ends_while_the_checks_are_read_still_counts(conclusion, metadata, link):
    """The checks listed first do not have the newer run; the workflow runs listed next do, finished."""

    def reader():
        gh = also_failed(Actions(), "success")
        gh.jobs[-1]["conclusion"] = "success"
        gh.workflow(10, "failure", {"lint": "failure"})
        gh.before_runs = lambda: gh.workflow(11, conclusion, {"lint": conclusion})
        return gh

    assert F._checks_state(G.AppGitHub(reader()).read_checks(REPO, HEAD)) == metadata
    read = G.read_checks(reader(), {}, REPO, HEAD)
    assert G._overall(read, read.suite_runs) == link


@pytest.mark.parametrize("ends", ["cancelled", "skipped"])
@pytest.mark.parametrize("asked", [2, 3])
def test_a_newer_run_that_is_cancelled_while_the_checks_are_read_clears_no_failure(ends, asked):
    """GitHub's workflow runs say the newer run is going, then, while the checks are listed, it ends without a result."""

    def reader():
        gh = also_failed(Actions(), "success")
        gh.jobs[-1]["conclusion"] = "success"
        gh.workflow(10, "failure", {"plan": "failure"})
        gh.workflow(11, None, {})
        listed, calls = gh._call, []

        def call(method, path, **kw):
            runs = path.endswith("/actions/runs")
            calls.extend([path] if not runs and "/actions/runs" in str(calls) else [])
            if len(calls) == asked:
                gh.workflow(11, ends, {"plan": ends})
            answer = listed(method, path, **kw)
            if runs:
                calls.append(path)
                answer.body = {"workflow_runs": list(gh.runs)}
            return answer

        gh._call = call
        return gh

    assert F._checks_state(G.AppGitHub(reader()).read_checks(REPO, HEAD)) == "failure"
    read = G.read_checks(reader(), {}, REPO, HEAD)
    assert G._overall(read, read.suite_runs) == "failing"


AGAIN = {  # how attempt 2 of a run can stand: its conclusion and its jobs
    "queued": (None, {}),
    "between two jobs": (None, {"plan": "success"}),
    "one job failed": (None, {"plan": "success", "lint": "failure"}),
    "cancelled": ("cancelled", {"plan": "success", "lint": "cancelled"}),
    "cancelled before a job": ("cancelled", {}),
    "skipped": ("skipped", {"plan": "skipped", "lint": "skipped"}),
    "passed": ("success", {"plan": "success", "lint": "success"}),
}
ENDED = ("cancelled", "cancelled before a job", "skipped")


def started_again(moves, before, late=0, first="failure"):
    """Run 10 failed, then run 11 failed too (or ended as `first`), and 11 is started again while Tico reads: `moves` are the states its
    attempt 2 goes through, each just before GitHub's answer number `before[i]` (from 0). The list of workflow runs is
    `late` states behind the checks."""
    worlds = []
    for state in (None, *moves):
        gh = Actions()
        gh.workflow(9, "success", {"docs": "success"}, workflow=9)
        gh.workflow(10, "failure", {"plan": "success", "lint": "failure"})
        if state is None:
            gh.workflow(11, first, {"plan": "success", "lint": first})
        else:
            gh.workflow(11, *AGAIN[state], started="2026-12-28T13:30:00Z", attempt=2)
            gh.attempts = {**worlds[0].attempts, **gh.attempts}
        worlds.append(gh)
    client, asked = Actions(), itertools.count()

    def call(method, path, **kw):
        n = next(asked)
        at = sum(b <= n for b in before)
        return worlds[max(0, at - late) if path.endswith("/actions/runs") else at]._call(method, path, **kw)

    client._call = call
    return client


def gate(gh):
    return F._checks_state(G.AppGitHub(gh).read_checks(REPO, HEAD))


def link(gh):
    read = G.read_checks(gh, {}, REPO, HEAD)
    return G._overall(read, read.suite_runs)


@pytest.mark.parametrize("late", [0, 1, 2])
@pytest.mark.parametrize("read", [gate, link])
def test_a_finished_newer_run_started_again_during_a_read_never_lets_the_failure_pass(read, late):
    """Every order of a re-run's start and end against GitHub's answers in one read. No moment here has passed."""
    going = [state for state, (conclusion, _) in AGAIN.items() if conclusion is None]
    moves = [(state,) for state in going] + list(itertools.product(going, ENDED))
    passed = []
    for states in moves:
        for before in itertools.combinations_with_replacement(range(10), len(states)):
            try:
                said = read(started_again(states, before, late))
            except G.GitHubRefused:
                continue  # it kept changing: the caller keeps what it had
            if said not in ("failure", "failing", "cancelled", "pending"):
                passed.append((states, before, said))
    assert not passed


@pytest.mark.parametrize(
    ("moves", "line", "state"),
    [
        (("queued",), RUNNING, "pending"),
        (("queued", "cancelled"), (R.NOT_MET, B, "Checks failed on acme/app#1: lint"), "failing"),
        (("queued", "skipped"), (R.NOT_MET, B, "Checks failed on acme/app#1: lint"), "failing"),
        (("queued", "passed"), PASSED, "passing"),
    ],
)
def test_checks_pass_and_the_link_follow_a_newer_run_started_again_during_the_read(c, moves, line, state):
    engineering(c)
    task_id = new(c, 1)
    # The gate asks for check runs, statuses, workflow runs; the link asks for the suites first.
    save(c, started_again(moves, (3,) * len(moves)))
    assert checks_line(c, task_id) == line
    assert link(started_again(moves, (4,) * len(moves))) == state


def test_a_newer_run_that_passed_and_was_started_again_during_the_read_is_running():
    """Its first job of attempt 2 has passed, and the result of attempt 1 no longer stands."""
    assert gate(started_again(("between two jobs",), (3,), first="success")) == "pending"
    assert link(started_again(("between two jobs",), (4,), first="success")) == "pending"


def test_a_newer_run_that_passes_on_attempt_two_after_the_checks_were_listed_is_read_again():
    """The checks still hold attempt 1's failure when the workflow runs, listed after them, say attempt 2 passed."""
    assert gate(started_again(("passed",), (5,))) == "success"
    assert link(started_again(("passed",), (7,))) == "passing"


@pytest.mark.parametrize("late", [1, 2])
@pytest.mark.parametrize("read", [gate, link])
def test_a_newer_pass_started_again_clears_nothing_while_the_list_of_runs_still_shows_the_first_attempt(read, late):
    """Run 10 failed and run 11 passed; attempt 2 of 11 is what the checks show (the docs workflow passed too), and both
    lists of workflow runs still say attempt 1 passed. The failure of run 10 stays until a pass is there to see."""
    for state in ("queued", "between two jobs", *ENDED):
        for before in range(3):
            said = read(started_again((state,), (before,), late, first="success"))
            assert said in ("failure", "failing", "cancelled", "pending"), (state, before)
    assert read(started_again((), (), late, first="success")) in ("success", "passing")  # a pass there to see clears it


def test_a_newer_run_said_to_have_failed_replaces_nothing_until_its_failure_is_listed():
    gh = started_again((), ())
    checks = [c for c in G.AppGitHub(gh).read_checks(REPO, HEAD) if c["suite"] == 11]
    run = gh._call("GET", "/actions/runs", params={"head_sha": HEAD}).json()["workflow_runs"][-1]
    jobs = gh._call("GET", "/actions/runs/110/attempts/1/jobs").json()["jobs"]
    assert RUNS.proven(run, jobs, checks)
    assert not RUNS.proven(run, jobs, [c for c in checks if c["state"] == "success"])
    assert not RUNS.proven(run, jobs, [{**c, "state": "success"} for c in checks])
    assert not RUNS.proven(run, jobs, [])
    assert not RUNS.proven(run, [], checks)


def test_a_newer_run_that_ends_right_after_the_runs_are_listed_gives_the_link_its_result():
    gh = stalled_then(conclusion=None, jobs={"plan": "success"})
    listed = gh._call

    def call(method, path, **kw):
        answer = listed(method, path, **kw)
        if path.endswith("/actions/runs"):
            answer.body = {"workflow_runs": list(gh.runs)}
            gh.workflow(2, "failure", {"plan": "success", "lint": "failure"})
        return answer

    gh._call = call
    read = G.read_checks(gh, {}, REPO, HEAD)
    assert G._overall(read, read.suite_runs) == "failing" and read["lint"] == "failing"


def test_a_failed_status_with_the_name_of_a_job_in_an_unfinished_newer_run_still_fails():
    gh = stalled_then(conclusion=None, jobs={"plan": "success", "lint": "failure"})
    gh.statuses = [{"context": "lint", "state": "failure", "id": 5}]
    assert F._checks_state(G.AppGitHub(gh).read_checks(REPO, HEAD)) == "failure"
    read = G.read_checks(gh, {}, REPO, HEAD)
    assert G._overall(read, read.suite_runs) == "failing"


def test_a_fresh_read_keeps_a_job_named_like_a_status_key_apart_from_that_status():
    gh = Actions()
    gh.workflow(1, "success", {"status:lint": "success"})
    gh.statuses = [{"context": "lint", "state": "failure"}]
    read = G.read_checks(gh, {}, REPO, HEAD)
    assert (read["status:lint"], read["job:status:lint"]) == ("failing", "passing")
    assert G._overall(read, read.suite_runs) == "failing"


def test_a_run_queued_for_long_with_no_job_still_holds_the_link(c):
    """GitHub's suite with no check run for ten minutes reads as never started, but this one replaced a failed run."""
    gh = stalled_then(conclusion=None, jobs={})
    for run in gh.runs:
        run["created_at"] = H.shift(H.now(), hours=-1)
    gh.workflow(3, "success", {"lint": "success"}, workflow=2)
    read = G.read_checks(gh, {}, REPO, HEAD)
    assert G._overall(read, read.suite_runs) == "pending"


SUITES = {"suite:github-actions#1": "failing", "suite:github-actions#2": "passing"}


@pytest.mark.parametrize(
    ("state", "checks"),
    [
        ("failing", {**SUITES, "plan": "failing"}),
        ("failing", {"suite:github-actions#1": "failing", "plan": "failing"}),  # every webhook of suite 2 was missed
        # The replaced run's end, delivered after the read that dropped it.
        ("failing", {"suite:github-actions#2": "passing", "workflow:PR checks": "failing"}),
        # The replaced suite is gone, but not the name of a job only it had.
        ("cancelled", {"suite:github-actions#2": "passing", "full-tests": "cancelled"}),
    ],
)
def test_the_background_read_clears_a_red_link_a_newer_run_answered(company, state, checks):
    """PR 7478's link: suite 1 failing beside suite 2 passing, no check pending, so it was never read again."""
    gh = stalled_then()
    gh.store = company
    with company.transaction() as c:
        X.bot(c, "builder")
        task_id = X.new_task(c, "bot:builder", "Fix it")["id"]
        c.execute("INSERT INTO repositories(id,full_name,enabled,reachable) VALUES(?,?,1,1)", (H.new_id(), REPO))
        c.execute(
            "INSERT INTO task_links (id, task_id, kind, url, repo, number, state, checks, source, item_type, item_key, "
            "detail, created_at, updated_at) VALUES (?,?,'pr','https://github.com/acme/app/pull/1','acme/app',1,'open',"
            "?,'github','pr','acme/app#1',?,?,?)",
            (
                H.new_id(),
                task_id,
                state,
                json.dumps({"head_sha": HEAD, "checks": checks}),
                H.now(),
                H.shift(H.now(), hours=-1),
            ),
        )
    G._pending_reads.clear()
    G.refresh_pending_checks(gh)
    with company.transaction() as c:
        state, detail = c.execute("SELECT checks,detail FROM task_links WHERE task_id=?", (task_id,)).fetchone()
    assert state == "passing"
    assert "suite:github-actions#1" not in json.loads(detail)["checks"]
    assert f"{HEAD}:pass" in json.loads(detail)["checks_done"]
