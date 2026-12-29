"""A newer run of the same GitHub Actions workflow at the same commit is the one that counts for Checks pass (task 8942,
PR 7478)."""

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
from backend.tests.helpers.github_facts_merge_queue import REPO, B, engineering, new, stage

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
            jobs = self.attempts.get((int(run), int(attempt)), [])
            return Answer({"jobs": jobs}, self.status)
        if path.endswith("/check-runs"):
            return Answer({"check_runs": sorted(self.jobs, key=lambda j: -j["id"])})
        if path.endswith("/check-suites"):
            app = {"slug": "github-actions"}
            return Answer({"check_suites": [{**r, "id": r["check_suite_id"], "app": app} for r in self.runs]})
        return Answer({"statuses": self.statuses})


class Answer:
    """A list says how many rows GitHub has (`total`: more than it gives here)."""

    def __init__(self, body, status=200, total=None):
        self.body, self.status_code, self.total = body, status, total

    def json(self):
        rows = next((v for v in self.body.values() if isinstance(v, list)), [])
        return {"total_count": len(rows) if self.total is None else self.total, **self.body}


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


def also_going(gh, suite):
    gh.workflow(suite, None, {"plan": "success"})
    return gh


CASES = {
    "a newer run passed": (stalled_then(), PASSED),
    "a newer run is going, and all its jobs so far passed": (
        stalled_then(conclusion=None, jobs={"plan": "success"}),
        RUNNING,
    ),
    "a newer run is going, and one of its jobs failed": (
        stalled_then(conclusion=None, jobs={"plan": "success", "lint": "failure", "integration": None}),
        RUNNING,
    ),
    "a newer run is going with a failed job, and another workflow failed": (
        also_failed(stalled_then(conclusion=None, jobs={"plan": "success", "lint": "failure"})),
        (R.NOT_MET, B, "Checks failed on acme/app#1: docs"),
    ),
    "a first run is going, and one of its jobs failed": (
        also_failed(Actions(), None),
        (R.NOT_MET, B, "Checks failed on acme/app#1: docs"),
    ),
    "a newer run passed while the older one is still going": (
        also_going(stalled_then(suite=3), 2),
        PASSED,
    ),
    "a newer run failed elsewhere": (
        stalled_then(conclusion="failure", jobs={"plan": "success", "lint": "failure"}),
        (R.NOT_MET, B, "Checks failed on acme/app#1: lint"),
    ),
    "another workflow with the same job names passed": (stalled_then(workflow=2), FAILED),
    "the same workflow passed for a push": (stalled_then(event="push"), FAILED),
    "a newer run was cancelled": (stalled_then(conclusion="cancelled", jobs={"plan": "cancelled"}), FAILED),
    "a newer run skipped every job, as on a draft": (
        stalled_then(conclusion="skipped", jobs=dict.fromkeys(STALLED, "skipped")),
        FAILED,
    ),
    "a newer run is queued with no job yet": (stalled_then(conclusion=None, jobs={}), RUNNING),
    "a newer run never started": (stalled_then(conclusion="startup_failure", jobs={}), FAILED),
    "the red run was started again after the green one": (
        stalled_then(started="2026-12-28T12:00:00Z"),
        FAILED,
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
    checks = G.AppGitHub(gh).read_gate_checks(REPO, HEAD)
    F.save_pr(c, REPO, 1, {"state": "open", "head_sha": HEAD, "checks": checks}, F.version_now())


@pytest.mark.parametrize("case", CASES)
def test_the_newest_run_of_each_workflow_decides_checks_pass(c, case):
    gh, line = CASES[case]
    engineering(c)
    task_id = new(c, 1)
    save(c, gh)
    got = checks_line(c, task_id)
    if line == FAILED:  # which names come first is GitHub's order
        assert got[:2] == FAILED[:2] and "plan" in got[2] and "checks" in got[2]
    else:
        assert got == line


def test_without_leave_to_read_workflow_runs_every_run_counts_and_an_outage_clears_nothing(c):
    gh = stalled_then()
    for gh.refuse, gh.status in ((True, 200), (False, 403)):
        assert F._checks_state(G.AppGitHub(gh).read_gate_checks(REPO, HEAD)) == "failure"
    known = G.AppGitHub(gh).read_gate_checks(REPO, HEAD)
    gh.status = 502
    kept = G.AppGitHub(gh).read_gate_checks(REPO, HEAD, known)
    assert kept[:-1] == known and kept[-1]["app"] == "github-read" and F._checks_state(kept) == "failure"
    assert G.AppGitHub(gh).read_gate_checks(REPO, HEAD, kept) == kept  # one row, however long the outage
    seen = G.AppGitHub(gh).read_gate_checks(REPO, HEAD)  # it had nothing: what was seen waits for the next read
    assert F._checks_state(seen) == "pending" and "failure" in {c.get("was") for c in seen}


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

    hook("workflow_run", {"check_suite_id": 1, "status": "completed"})
    assert not due()  # one run, red: a read would say the same
    gh.workflow(2, None, {})
    hook("workflow_run", gh.runs[-1])  # queued, before its first job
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
    hook("workflow_run", gh.runs[-1])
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
    ("workflow", "refuse", "line"),
    [
        (1, False, PASSED),  # the concurrency group's duplicate
        (2, False, (R.NOT_MET, B)),  # another workflow: the cancelled one never ran
        # No leave to read workflows: every run counts, also where the name says it was replaced.
        (2, True, (R.NOT_MET, B)),
        (1, True, (R.NOT_MET, B)),
    ],
)
def test_a_cancelled_run_is_replaced_by_its_workflow_not_by_a_job_name(c, workflow, refuse, line):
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


def test_a_draft_s_skipped_run_replaces_the_run_it_cancelled_but_never_a_failed_one():
    gh = Actions()
    gh.workflow(2, "cancelled", CANCELLED)
    gh.workflow(3, "skipped", {"checks": "skipped"})
    assert F._checks_state(G.AppGitHub(gh).read_gate_checks(REPO, HEAD)) == "skipped"
    gh.workflow(1, "failure", STALLED)
    assert F._checks_state(G.AppGitHub(gh).read_gate_checks(REPO, HEAD)) == "failure"


@pytest.mark.parametrize("conclusion", ["failure", "success"])
def test_a_newer_run_that_ends_while_the_checks_are_read_still_counts(conclusion):
    """The checks listed first do not have the newer run; the workflow runs listed next do, finished."""

    def reader():
        gh = also_failed(Actions(), "success")
        gh.jobs[-1]["conclusion"] = "success"
        gh.workflow(10, "failure", {"lint": "failure"})
        gh.before_runs = lambda: gh.workflow(11, conclusion, {"lint": conclusion})
        return gh

    assert F._checks_state(G.AppGitHub(reader()).read_gate_checks(REPO, HEAD)) == conclusion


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

    assert F._checks_state(G.AppGitHub(reader()).read_gate_checks(REPO, HEAD)) == "failure"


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
    """Run 10 failed, then run 11 failed too (or ended as `first`), and 11 is started again while Tico reads: `moves` are the states
    its attempt 2 goes through, each just before GitHub's answer number `before[i]` (from 0). The list of workflow runs is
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
    return F._checks_state(G.AppGitHub(gh).read_gate_checks(REPO, HEAD))


@pytest.mark.parametrize("late", [0, 1, 2])
def test_a_finished_newer_run_started_again_during_a_read_never_lets_the_failure_pass(late):
    """Every order of a re-run's start and end against GitHub's answers in one read. No moment here has passed."""
    going = [state for state, (conclusion, _) in AGAIN.items() if conclusion is None]
    moves = [(state,) for state in going] + list(itertools.product(going, ENDED))
    passed = []
    for states in moves:
        for before in itertools.combinations_with_replacement(range(10), len(states)):
            try:
                said = gate(started_again(states, before, late))
            except G.GitHubRefused:
                continue  # it kept changing: the caller keeps what it had
            if said not in ("failure", "cancelled", "pending"):
                passed.append((states, before, said))
    assert not passed


@pytest.mark.parametrize(
    ("moves", "line"),
    [
        (("queued",), RUNNING),
        (("queued", "cancelled"), (R.NOT_MET, B, "Checks failed on acme/app#1: lint")),
        (("queued", "skipped"), (R.NOT_MET, B, "Checks failed on acme/app#1: lint")),
        (("queued", "passed"), PASSED),
    ],
)
def test_checks_pass_follows_a_newer_run_started_again_during_the_read(c, moves, line):
    engineering(c)
    task_id = new(c, 1)
    # It asks for check runs, then statuses, then workflow runs.
    save(c, started_again(moves, (3,) * len(moves)))
    assert checks_line(c, task_id) == line


def test_a_newer_run_that_passed_and_was_started_again_during_the_read_is_running():
    """Its first job of attempt 2 has passed, and the result of attempt 1 no longer stands."""
    assert gate(started_again(("between two jobs",), (3,), first="success")) == "pending"


def test_a_newer_run_that_passes_on_attempt_two_after_the_checks_were_listed_is_read_again():
    """The checks still hold attempt 1's failure when the workflow runs, listed after them, say attempt 2 passed."""
    assert gate(started_again(("passed",), (5,))) == "success"


@pytest.mark.parametrize("late", [1, 2])
def test_a_newer_pass_started_again_clears_nothing_while_the_list_of_runs_still_shows_the_first_attempt(late):
    """Run 10 failed and run 11 passed; attempt 2 of 11 is what the checks show (the docs workflow passed too), and both
    lists of workflow runs still say attempt 1 passed. The failure of run 10 stays until a pass is there to see."""
    for state in ("queued", "between two jobs", *ENDED):
        for before in range(3):
            said = gate(started_again((state,), (before,), late, first="success"))
            assert said in ("failure", "cancelled", "pending"), (state, before)
    assert gate(started_again((), (), late, first="success")) == "success"  # a pass there to see clears it


def test_a_newer_run_said_to_have_failed_replaces_nothing_until_its_failure_is_listed():
    gh = started_again((), ())
    checks = [c for c in G.AppGitHub(gh).read_gate_checks(REPO, HEAD) if c["suite"] == 11]
    run = gh._call("GET", "/actions/runs", params={"head_sha": HEAD}).json()["workflow_runs"][-1]
    jobs = gh._call("GET", "/actions/runs/110/attempts/1/jobs").json()["jobs"]
    assert RUNS.proven(run, jobs, checks)
    assert not RUNS.proven(run, jobs, [c for c in checks if c["state"] == "success"])
    assert not RUNS.proven(run, jobs, [{**c, "state": "success"} for c in checks])
    earlier = {**checks[0], "id": 1, "name": "shard 3", "state": "failure"}  # an attempt before had this job
    assert not RUNS.proven(run, jobs, [earlier, *({**c, "state": "success"} for c in checks)])
    assert not RUNS.proven(run, jobs, [])
    assert not RUNS.proven(run, [], checks)


def test_a_failed_status_with_the_name_of_a_job_in_an_unfinished_newer_run_still_fails():
    gh = stalled_then(conclusion=None, jobs={"plan": "success", "lint": "failure"})
    gh.statuses = [{"context": "lint", "state": "failure", "id": 5}]
    assert F._checks_state(G.AppGitHub(gh).read_gate_checks(REPO, HEAD)) == "failure"


class App(G.AppGitHub):
    """The App's real reading of checks, on a pull request that is open at `HEAD`."""

    def read_pr(self, repo, number):
        return {"state": "open", "draft": False, "head_sha": HEAD, "queue_state": "none"}


class Gate:
    """One Engineering task in Build whose pull request is read by the real pass (`refresh`) and real webhooks."""

    def __init__(self, store, gh):
        self.store, self.gh = store, gh
        with store.transaction() as c:
            engineering(c)
            self.task = new(c, 1)

    def read(self, now=None):
        F.refresh(self.store, App(self.gh), now)

    def run_news(self, run):
        with self.store.transaction() as c:
            body = {"workflow_run": {**run, "head_sha": HEAD}, "repository": {"full_name": REPO}}
            F.webhook(c, "workflow_run", body, "tico-app")

    def line(self):
        with self.store.transaction() as c:
            return checks_line(c, self.task)

    def state(self):
        with self.store.transaction() as c:
            return F.pr(c, REPO, 1)["checks_state"]

    def checks(self):
        with self.store.transaction() as c:
            return F.pr(c, REPO, 1)["checks"]

    def stage(self):
        with self.store.transaction() as c:
            return stage(c, self.task)

    def link(self):
        """What the link shows and what it has told or will tell."""
        with self.store.transaction() as c:
            row = c.execute(
                "SELECT checks, detail, updated_at FROM task_links WHERE task_id=?", (self.task,)
            ).fetchone()
            waiting = c.execute("SELECT value FROM registry_metadata WHERE key LIKE 'github-task-wake:%'").fetchall()
        return tuple(row), [tuple(w) for w in waiting]


def queued_again(gh, suite=2):
    """The run of `suite` is started again and has no job yet: GitHub still lists the jobs of the attempt before."""
    run = next(r for r in gh.runs if r["check_suite_id"] == suite)
    run.update(status="queued", conclusion=None, run_attempt=2, run_started_at="2026-12-28T14:00:00Z")
    return run


@pytest.mark.parametrize("older", [True, False], ids=["it replaced a failure", "it is the only run"])
def test_a_passed_run_queued_again_is_running_from_its_webhook_until_it_ends(company, older):
    gh = stalled_then() if older else Actions()
    if not older:
        gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    assert gate.state() == "success"
    before = [dict(r) for r in gh.runs]
    gate.run_news(queued_again(gh))
    assert gate.line() == RUNNING  # at once: nobody has read GitHub yet
    now, gh.runs = gh.runs, before
    gate.read()
    assert gate.line() == RUNNING  # GitHub's list of runs is behind the webhook
    gh.runs = now
    gate.read()
    assert gate.line() == RUNNING and gate.stage() == "Build"
    gh.workflow(2, "success", GREEN, attempt=2)
    gate.run_news(gh.runs[-1])
    assert gate.line() == RUNNING
    gate.read()
    assert gate.state() == "success" and gate.stage() == "Merge"


@pytest.mark.parametrize("again", [True, False], ids=["started again", "a second run"])
def test_a_read_finds_a_passed_workflow_going_again_that_no_webhook_named(company, again):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    if again:
        queued_again(gh)
    else:
        gh.workflow(3, None, {})
    gate = Gate(company, gh)
    gate.read()
    assert gate.line() == RUNNING


def test_a_second_run_of_a_passed_workflow_holds_the_commit_from_its_webhook(company):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    gh.workflow(3, None, {})
    gate.run_news(gh.runs[-1])
    assert gate.line() == RUNNING
    gate.read()
    assert gate.line() == RUNNING


def test_a_run_that_github_no_longer_has_holds_its_commit_and_not_the_next_one(company):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    gate.run_news({**gh.runs[-1], "id": 77, "check_suite_id": 7, "status": "queued", "conclusion": None})
    for minutes in (0, 60 * 24):
        gate.read(H.shift(H.now(), minutes=minutes))
        assert gate.line() == RUNNING
    with company.transaction() as c:
        F.save_pr(c, REPO, 1, {"head_sha": "b" * 40}, F.version_now())
    gate.read(H.shift(H.now(), minutes=60 * 48))  # the pull request is at `HEAD` again, with nothing saved for it
    assert gate.state() == "success"


def listing(gh, *worlds):
    """GitHub's answers number 1, 2, ... to "which check runs" come from `worlds` (the last one from then on)."""
    listed, asked = gh._call, itertools.count()

    def call(method, path, **kw):
        answer = listed(method, path, **kw)
        if path.endswith("/check-runs"):
            suites = worlds[min(next(asked), len(worlds) - 1)]
            answer.body = {"check_runs": [j for j in gh.jobs if j["check_suite"]["id"] in suites]}
        return answer

    gh._call = call
    return gh


@pytest.mark.parametrize("worlds", [[(1, 9), (9,)], [(9,)]], ids=["gone from the second list", "never listed"])
@pytest.mark.parametrize("newer", ["success", None, "cancelled"])
def test_a_failed_run_whose_jobs_are_missing_from_githubs_list_still_counts(company, worlds, newer):
    gh = Actions()
    gh.workflow(1, "failure", STALLED)
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)  # unrelated, and what the branch requires
    if newer:
        gh.workflow(2, newer, dict.fromkeys(GREEN, newer))
    gate = Gate(company, listing(gh, *worlds))
    gate.read()
    assert gate.state() == "failure" and gate.stage() == "Build"
    gh.workflow(2, "success", GREEN)
    listing(gh, (1, 2, 9))
    gate.read(H.shift(H.now(), minutes=6))
    assert gate.state() == "success" and gate.stage() == "Merge"


def test_a_failed_check_of_another_app_that_leaves_the_second_list_still_counts(company):
    gh = stalled_then()
    circle = {"id": 5, "name": "e2e", "status": "completed", "conclusion": "failure", "app": {"slug": "circleci"}}
    gh.jobs.append({**circle, "check_suite": {"id": 50}})
    gate = Gate(company, listing(gh, (1, 2, 50), (1, 2)))
    gate.read()
    assert gate.line() == (R.NOT_MET, B, "Checks failed on acme/app#1: e2e")


def test_a_failed_job_hidden_by_a_passed_namesake_in_its_run_still_counts(company):
    """GitHub lists the newest check run of each name in a suite, and one run can have two jobs of one name."""
    gh = Actions()
    gh.workflow(1, "failure", {"test": "success"})
    gh.attempts[10, 1].append({**gh.jobs[0], "id": 900, "conclusion": "failure"})
    gate = Gate(company, gh)
    gate.read()
    assert gate.line() == (R.NOT_MET, B, "Checks failed on acme/app#1: test")
    without_jobs(gh, "empty")
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("failure", "Build")


def test_a_failed_run_that_passes_when_started_again_during_the_read_passes(company):
    """The checks are listed with the first attempt's failure, and the runs after them already say attempt 2 passed."""
    gh = Actions()
    gh.workflow(1, "failure", STALLED)
    gh.before_runs = lambda: gh.workflow(1, "success", GREEN, attempt=2)
    gate = Gate(company, gh)
    gate.read()
    assert gate.state() == "success" and gate.stage() == "Merge"


def test_newer_checks_of_a_run_the_list_still_calls_failed_read_as_running(company):
    gh = Actions()
    gh.workflow(1, "failure", STALLED)
    runs, jobs = gh.runs, gh.attempts[10, 1]
    gh.workflow(1, None, {"plan": "success"}, attempt=2)
    gh.runs, gh.attempts[10, 1] = runs, jobs
    gate = Gate(company, gh)
    gate.read()
    assert gate.line() == RUNNING


def test_the_gate_recovers_while_the_link_still_shows_the_failure_and_says_nothing_new(company):
    """PR 7478: the first run failed, a second one passed. The link has its own reader, which this leaves alone."""
    gh = Actions()
    gh.workflow(1, "failure", STALLED)
    gate = Gate(company, gh)
    with company.transaction() as c:
        detail = {"head_sha": HEAD, "checks": {"suite:github-actions#1": "failing", "plan": "failing"}}
        c.execute("UPDATE task_links SET checks='failing', detail=?", (json.dumps(detail),))
    gate.read()
    assert gate.state() == "failure" and gate.stage() == "Build"
    link = gate.link()
    assert link[0][0] == "failing"
    gh.workflow(2, "success", GREEN)
    gate.run_news(gh.runs[-1])
    gate.read()
    assert gate.state() == "success" and gate.stage() == "Merge"
    assert gate.link() == link


def without_jobs(gh, how, runs=None):
    """GitHub gives no jobs of a run's attempt (of `runs` only): an empty list, or a refusal."""
    listed = gh._call

    def call(method, path, **kw):
        if path.endswith("/jobs") and (runs is None or int(path.split("/")[-4]) in runs):
            return Answer({"jobs": []}, 200 if how == "empty" else 403)
        return listed(method, path, **kw)

    gh._call = call
    return listed


@pytest.mark.parametrize("jobs", ["empty", "refused"])
def test_a_failure_seen_in_the_first_list_stays_when_the_second_drops_it_and_no_jobs_are_given(company, jobs):
    gh = Actions()
    gh.workflow(1, "failure", STALLED)
    gh.workflow(2, "success", GREEN)
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    inner = gh._call
    without_jobs(listing(gh, (1, 9), (9,)), jobs)
    gate = Gate(company, gh)
    gate.read()
    assert (gate.state(), gate.stage()) == ("failure", "Build")
    gate.read(H.shift(H.now(), minutes=6))  # and in the next read, which never lists it
    assert (gate.state(), gate.stage()) == ("failure", "Build")
    gh._call = inner  # the newer run's own jobs are there to see: it did pass
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def test_a_failure_waiting_on_a_newer_run_counts_again_when_that_run_judged_nothing(company):
    """The newer run was going at the read before, and ended with every job skipped. GitHub lists the failure no more."""
    gh = stalled_then(conclusion=None, jobs={})
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    gate = Gate(company, gh)
    gate.read()
    assert gate.line() == RUNNING
    gh.workflow(2, "skipped", dict.fromkeys(STALLED, "skipped"))
    without_jobs(listing(gh, (2, 9)), "empty", {10})
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("failure", "Build")


def denied(gh, how):
    gh.refuse, gh.status = how == "not accepted", 403 if how == "403" else 200


@pytest.mark.parametrize("how", ["not accepted", "403"])
def test_a_queued_retry_holds_the_commit_while_github_denies_its_runs(company, how):
    """GitHub still lists the passed checks of the attempt before."""
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    first = dict(gh.runs[-1])
    gate.run_news(queued_again(gh))
    denied(gh, how)

    clock = itertools.count(step=11)  # minutes: each read comes after the one before

    def reads(said):
        for _ in range(3):
            gate.read(H.shift(H.now(), minutes=next(clock)))
            assert (gate.state(), gate.stage()) == said

    reads(("pending", "Build"))
    gate.run_news(first)  # the end of the attempt before, delivered late, says nothing of this one
    reads(("pending", "Build"))
    finished = {**queued_again(gh), "status": "completed", "conclusion": "success"}
    gate.run_news(finished)
    gate.run_news({**finished, "status": "in_progress", "conclusion": None})  # delivered late
    reads(("pending", "Build"))  # the passed checks listed are still the first attempt's
    gh.workflow(2, "success", GREEN, attempt=2)
    reads(("pending", "Build"))  # new checks do not say which attempt they are of
    gh.refuse, gh.status = False, 200
    reads(("success", "Merge"))


@pytest.mark.parametrize("ends", ["failure", "cancelled"])
def test_a_retry_that_did_not_pass_counts_from_its_webhook_while_github_denies_its_runs(company, ends):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    gate.run_news(queued_again(gh))
    denied(gh, "403")
    gate.run_news({**gh.runs[-1], "status": "completed", "conclusion": ends})
    gate.read()
    assert (gate.state(), gate.stage()) == (ends, "Build")


def test_a_failed_retry_whose_start_was_never_delivered_counts_while_the_old_pass_is_listed(company):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    denied(gh, "403")
    gate.run_news({**queued_again(gh), "status": "completed", "conclusion": "failure"})
    gate.read()
    assert (gate.state(), gate.stage()) == ("failure", "Build")


@pytest.mark.parametrize("jobs", ["given", "empty"])
def test_an_older_failed_run_started_again_is_not_answered_by_the_pass_between(company, jobs):
    """Run 1 failed, run 2 passed, and run 1 is started again. First its webhook alone says so, then its new check."""
    gh = stalled_then()
    gate = Gate(company, gh)
    gate.read()
    assert gate.state() == "success"
    before = [dict(r) for r in gh.runs]
    gate.run_news(queued_again(gh, 1))
    gh.runs = before
    gate.read(H.shift(H.now(), minutes=6))
    assert gate.state() == "pending"
    attempts = dict(gh.attempts)
    gh.workflow(1, "failure", {"plan": "failure"}, attempt=2)
    gh.jobs[-1]["id"] = 5000  # GitHub's ids only grow
    gh.runs, gh.attempts = before, attempts
    if jobs == "empty":
        without_jobs(gh, "empty", {10})
    # With run 1's jobs, its new check is known to be of an attempt still going.
    said = {"given": "pending", "empty": "failure"}[jobs]
    assert F._checks_state(App(gh).read_gate_checks(REPO, HEAD)) == said


def test_a_saved_failure_stays_when_github_lists_it_no_more_and_denies_the_runs(company):
    gh = also_failed(Actions())
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    gate.read()
    assert gate.state() == "failure"
    denied(listing(gh, (2,)), "403")
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("failure", "Build")


def test_a_failed_job_that_a_passed_retry_no_longer_has_is_accounted_for(company):
    gh = Actions()
    gh.workflow(1, "failure", {"plan": "success", "shard 3": "failure"})
    gate = Gate(company, gh)
    gate.read()
    assert gate.state() == "failure"
    gh.workflow(1, "success", {"plan": "success"}, attempt=2)
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def test_a_third_attempt_is_not_verified_by_the_checks_of_the_second(company):
    """The second attempt's webhook was the last one delivered, and GitHub refuses the third one's jobs."""
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    gate.run_news(queued_again(gh))
    gh.workflow(2, "success", GREEN, attempt=2)
    gh.runs[-1]["run_attempt"] = 3
    without_jobs(gh, "refused")
    gate.read()
    assert (gate.state(), gate.stage()) == ("pending", "Build")


SKIPS = {  # a retry that skips the failed `lint`: how its run ended, and its jobs
    "one job skipped": ("success", {"plan": "success", "lint": "skipped"}),
    "every job skipped": ("skipped", {"plan": "skipped", "lint": "skipped"}),
}


def lint_failed(company):
    """`lint` failed in run 1, and the required `docs` of another workflow passed."""
    gh = Actions()
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    gh.workflow(1, "failure", {"plan": "success", "lint": "failure"})
    gate = Gate(company, gh)
    gate.read()
    assert (gate.state(), gate.stage()) == ("failure", "Build")
    return gh, gate


@pytest.mark.parametrize("how", SKIPS)
@pytest.mark.parametrize("access", ["given", "403"])
@pytest.mark.parametrize("second", [False, True], ids=["same run", "second run"])
def test_a_retry_that_skips_the_failed_job_keeps_its_failure(company, how, access, second):
    gh, gate = lint_failed(company)
    gh.workflow(2 if second else 1, *SKIPS[how], attempt=1 if second else 2)
    denied(gh, access)
    for minutes in (6, 12):
        gate.read(H.shift(H.now(), minutes=minutes))
        assert (gate.state(), gate.stage()) == ("failure", "Build")
    denied(gh, "given")
    gh.workflow(3, "success", {"plan": "success", "lint": "success"})
    gate.read(H.shift(H.now(), minutes=18))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


@pytest.mark.parametrize("order", [1, -1], ids=["oldest first", "newest first"])
def test_a_failure_a_newer_run_answered_stays_answered_when_a_third_run_skips_the_job(company, order):
    gh, gate = lint_failed(company)
    gh.workflow(2, "success", {"plan": "success", "lint": "success"})
    gh.workflow(3, *SKIPS["one job skipped"])
    gh.runs = gh.runs[::order]
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def test_a_run_whose_jobs_github_does_not_give_answers_no_failure(company):
    gh, gate = lint_failed(company)
    gh.workflow(2, "success", {"plan": "success", "lint": "success"})
    gh.workflow(3, *SKIPS["one job skipped"])
    without_jobs(gh, "empty", {20})
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("failure", "Build")


def test_a_failure_waits_while_newer_checks_say_its_run_was_started_again(company):
    """GitHub's list of runs still says that the first attempt failed."""
    gh, gate = lint_failed(company)
    before, attempts = [dict(r) for r in gh.runs], dict(gh.attempts)
    gh.workflow(1, None, {"plan": "success", "lint": "success"}, attempt=2)
    gh.runs, gh.attempts = before, attempts
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("pending", "Build")


def test_a_failed_check_of_an_attempt_github_does_not_list_yet_holds_until_that_attempt_ends(company):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
        job = {**gh.jobs[0], "id": 2203, "name": "shard 2", "conclusion": "failure", "head_sha": HEAD}
        F.webhook(c, "check_run", {"check_run": job, "repository": {"full_name": REPO}}, "tico-app")
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh.workflow(2, "failure", {**GREEN, "shard 2": "failure"}, attempt=2)
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("failure", "Build")


def test_a_cancelled_check_held_by_a_webhook_is_answered_by_the_skipped_run(company):
    """As on a draft: the skipped run cancelled it, and GitHub lists the cancelled check no more."""
    gh = Actions()
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    gh.workflow(1, "cancelled", CANCELLED)
    gate = Gate(company, gh)
    gate.read()
    assert gate.state() == "cancelled"
    gh.workflow(2, "skipped", {"checks": "skipped"})
    with company.transaction() as c:
        body = {"check_run": {**gh.jobs[-1], "head_sha": HEAD}, "repository": {"full_name": REPO}}
        F.webhook(c, "check_run", body, "tico-app")
    assert gate.state() == "pending"
    given = gh._call
    without_jobs(listing(gh, (2, 9)), "empty", {10})
    gate.read()
    assert (gate.state(), gate.stage()) == ("cancelled", "Build")  # nothing says which attempt it is of
    gh._call = given
    listing(gh, (2, 9))
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


@pytest.mark.parametrize("by", ["webhook", "read"])
def test_a_later_check_of_another_app_answers_its_failed_one(company, by):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    circle = {"name": "e2e", "status": "completed", "app": {"slug": "circleci"}, "check_suite": {"id": 50}}
    gh.jobs.append({**circle, "id": 5, "conclusion": "failure"})
    gate = Gate(company, gh)
    gate.read()
    assert gate.state() == "failure"
    gh.jobs[-1] = {**circle, "id": 6, "conclusion": "success"}
    if by == "read":
        gate.read(H.shift(H.now(), minutes=6))
    else:
        with company.transaction() as c:
            body = {"check_run": {**gh.jobs[-1], "head_sha": HEAD}, "repository": {"full_name": REPO}}
            F.webhook(c, "check_run", body, "tico-app")
    assert (gate.state(), gate.stage()) == ("success", "Merge")


@pytest.mark.parametrize("result", ["skipped", "success"])
def test_a_retried_check_s_webhook_waits_for_the_read_that_verifies_it(company, result):
    gh, gate = lint_failed(company)
    gh.workflow(1, result, {"plan": result, "lint": result}, attempt=2)
    for job in gh.jobs:
        if job["check_suite"]["id"] == 1:
            with company.transaction() as c:
                body = {"check_run": {**job, "head_sha": HEAD}, "repository": {"full_name": REPO}}
                F.webhook(c, "check_run", body, "tico-app")
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gate.read()  # at once: the webhook asked for it
    assert (gate.state(), gate.stage()) == (("success", "Merge") if result == "success" else ("failure", "Build"))


@pytest.mark.parametrize("how", ["not accepted", "403"])
def test_the_first_checks_of_a_later_attempt_are_not_the_result_of_a_finished_retry(company, how):
    """Attempt 2 finished, and attempt 3 has started with no webhook: only its first job is listed, and it passed."""
    gh = Actions()
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    gh.workflow(2, "success", {"lint": "success"})
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    gate.run_news(queued_again(gh))
    denied(gh, how)
    gate.run_news({**gh.runs[-1], "status": "completed", "conclusion": "success"})
    gate.read()
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh.workflow(2, None, {"lint": "success"}, attempt=3)
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("pending", "Build")


def test_a_failure_is_not_settled_by_a_later_check_of_its_name_while_github_denies_the_runs(company):
    """Two jobs of one run can share a name, so the later check can be the other job's."""
    gh, gate = lint_failed(company)
    gh.workflow(1, "failure", {"plan": "success", "lint": "success"}, attempt=2)
    denied(gh, "403")
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("failure", "Build")


def test_the_queue_preflight_reads_no_workflow_run():
    """An outage of GitHub's list of workflow runs, with its checks and statuses answering, stops no approved merge."""
    gh, said = Actions(), []
    gh.workflow(2, "success", GREEN)
    gh.status = 502

    class Queue(App):
        def ready(self, *args, **kw):
            said.append("ready")

        def post_check(self, *args, **kw):
            said.append("post_check")

        def enqueue(self, *args, **kw):
            said.append("enqueue")
            return {"ok": True}

    effect = {"action": "x", "kind": F.SA.ACT, "pinned": HEAD, "item_key": f"{REPO}#1", "source": "github", "id": "e"}
    F.carry_out(Queue(gh), effect)
    assert said == ["ready", "post_check", "enqueue"]
    assert not [path for path in gh.asked if "/actions/" in path]


def check_news(gate, job):
    with gate.store.transaction() as c:
        body = {"check_run": {**job, "head_sha": HEAD}, "repository": {"full_name": REPO}}
        F.webhook(c, "check_run", body, "tico-app")


@pytest.mark.parametrize("order", ["failure first", "failure delivered last"])
@pytest.mark.parametrize("listed", ["neither", "the newer one, skipped"])
def test_a_failure_and_its_retry_s_check_are_both_kept_while_github_denies_the_runs(company, order, listed):
    """The retry's own webhook is never delivered, and GitHub lists the required `docs` alone, or `lint` as skipped."""
    gh = Actions()
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    gh.workflow(1, None, {"lint": None})
    gate = Gate(company, gh)
    gate.read()
    failed = {**gh.jobs[-1], "status": "completed", "conclusion": "failure"}
    gh.workflow(1, None, {"lint": None}, attempt=2)
    news = [failed, gh.jobs[-1]]
    for job in news if order == "failure first" else reversed(news):
        check_news(gate, job)
    assert gate.state() == "pending"
    denied(gh, "403")
    gh.workflow(1, "success", {"lint": "skipped"}, attempt=2)
    inner = gh._call
    listing(gh, (9,) if listed == "neither" else (1, 9))
    for minutes in (0, 6, 12):
        gate.read(H.shift(H.now(), minutes=minutes))
        assert (gate.state(), gate.stage()) == ("failure", "Build")
    gh._call = inner
    denied(gh, "given")
    gh.workflow(2, "success", {"lint": "success"})
    gate.read(H.shift(H.now(), minutes=18))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def next_attempt_starts(gh, suite, finished):
    """GitHub's list of runs still says how the attempt before ended; `plan` of the next one has passed already."""
    runs, jobs = [dict(r) for r in gh.runs], [j for j in gh.jobs if j["check_suite"]["id"] == suite]
    gh.workflow(suite, None, {"plan": "success"}, attempt=finished + 1)
    gh.jobs += [j for j in jobs if j["name"] != "plan"]
    gh.runs = runs


@pytest.mark.parametrize("told", [True, False], ids=["attempt 2 announced", "no webhook at all"])
def test_a_finished_retry_is_not_the_result_beside_a_check_of_a_later_attempt(company, told):
    """Every job of attempt 2 is listed and passed, and so is a job of attempt 3 in the same suite."""
    gh = Actions()
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    gh.workflow(2, "success", {"plan": "success", "lint": "success"})
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    if told:
        gate.run_news(queued_again(gh))
    gh.workflow(2, "success", {"lint": "success"}, attempt=2)
    next_attempt_starts(gh, 2, 2)
    later = gh.jobs
    for minutes in (6, 12):
        gate.read(H.shift(H.now(), minutes=minutes))
        assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh.jobs = [j for j in later if j["name"] != "plan"]  # a list without that check does not take it back
    gate.read(H.shift(H.now(), minutes=18))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh.workflow(2, "success", {"plan": "success", "lint": "success"}, attempt=3)
    gate.read(H.shift(H.now(), minutes=24))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def test_a_replaced_run_started_again_holds_the_commit_from_its_first_passed_check(company):
    gh = stalled_then()
    gate = Gate(company, gh)
    next_attempt_starts(gh, 1, 1)
    gate.read()
    assert (gate.state(), gate.stage()) == ("pending", "Build")


@pytest.mark.parametrize("jobs", ["given", "refused"])
def test_a_check_of_an_earlier_attempt_counts_as_such_only_by_that_attempt_s_jobs(company, jobs):
    """Attempt 2 has no `shard 3`, so GitHub still lists the one of attempt 1. Its lower id alone proves nothing."""
    gh = Actions()
    gh.workflow(1, "failure", {"plan": "failure", "shard 3": "success"})
    gate = Gate(company, gh)
    gate.read()
    old = gh.jobs[-1]
    gh.workflow(1, "success", {"plan": "success"}, attempt=2)
    gh.jobs.append(old)
    if jobs == "refused":
        inner = gh._call

        def call(method, path, **kw):
            return Answer({}, 403) if path.endswith("/attempts/1/jobs") else inner(method, path, **kw)

        gh._call = call
    gate.read(H.shift(H.now(), minutes=6))
    assert gate.state() == ("success" if jobs == "given" else "pending")


def test_a_retry_with_a_check_of_unknown_attempt_takes_no_older_failure_off(company):
    """The retry holds the commit itself; the older run's failure has to be there still when it no longer does."""
    gh, gate = lint_failed(company)
    gh.workflow(2, "failure", {"plan": "failure", "shard 3": "success"})
    old = gh.jobs[-1]
    gh.workflow(2, "success", {"plan": "success", "lint": "success"}, attempt=2)
    gh.jobs.append(old)
    inner = gh._call

    def call(method, path, **kw):
        return Answer({}, 403) if path.endswith("/20/attempts/1/jobs") else inner(method, path, **kw)

    gh._call = call
    gate.read(H.shift(H.now(), minutes=6))
    assert gate.state() == "failure"
    with company.transaction() as c:
        saved = F.pr(c, REPO, 1)["checks"]
    assert [x["name"] for x in saved if x["state"] == "failure"] == ["lint"]
    gh._call = inner
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def test_an_announced_run_is_not_the_result_beside_a_check_of_its_next_attempt(company):
    """The run's own start was delivered, not that it was started again after it passed."""
    gh = Actions()
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    gh.workflow(2, None, {})
    gate.run_news(gh.runs[-1])
    assert gate.state() == "pending"
    gh.workflow(2, "success", {"lint": "success"})
    next_attempt_starts(gh, 2, 1)
    gate.read()
    assert (gate.state(), gate.stage()) == ("pending", "Build")


@pytest.mark.parametrize("newer", [False, True])
def test_a_failed_run_with_no_check_listed_and_no_jobs_given_counts(company, newer):
    gh = Actions()
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    gh.workflow(1, "failure", {"lint": "failure"})
    if newer:
        gh.workflow(2, "cancelled", {})
    without_jobs(listing(gh, (9,)), "refused")
    gate = Gate(company, gh)
    gate.read()
    assert (gate.state(), gate.stage()) == ("failure", "Build")


def test_a_failure_delivered_after_its_verified_retry_is_settled_by_the_read_it_asks_for(company):
    gh, gate = lint_failed(company)
    failed = gh.jobs[-1]
    gh.workflow(1, "success", {"plan": "success", "lint": "success"}, attempt=2)
    gate.read(H.shift(H.now(), minutes=6))
    assert gate.state() == "success"
    check_news(gate, failed)
    assert gate.state() == "pending"
    gate.read()
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def in_order(gh, end, *changes):
    """GitHub's answers number 1, 2, ... to the request whose path ends in `end` go through `changes` (the last one
    from then on; None changes nothing). A change gets the answer and gives the one GitHub sends."""
    inner, asked = gh._call, itertools.count()

    def call(method, path, **kw):
        answer = inner(method, path, **kw)
        if not path.endswith(end):
            return answer
        change = changes[min(next(asked), len(changes) - 1)]
        return change(answer) if change else answer

    gh._call = call
    return inner


def refused(status):
    return lambda answer: Answer({}, status)


def without(field, gone, total=None):
    return lambda answer: Answer({field: [x for x in answer.body[field] if not gone(x)]}, 200, total)


@pytest.mark.parametrize("then", ["listed no more", "GitHub down, then listed no more"])
@pytest.mark.parametrize("known", ["an announced retry", "a failure"])
def test_a_later_attempt_s_passed_check_counts_when_only_the_first_list_has_it(company, known, then):
    """`plan` of attempt 3 leaves GitHub's list again, and both lists of runs say that attempt 2 passed."""
    gh = Actions()
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    if known == "a failure":
        gh.workflow(2, "failure", {"plan": "success", "lint": "failure"})
    else:
        gh.workflow(2, "success", {"plan": "success", "lint": "success"})
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    if known != "a failure":
        gate.run_news(queued_again(gh))
    gh.workflow(2, "success", {"lint": "success"}, attempt=2)
    next_attempt_starts(gh, 2, 2)
    drop = without("check_runs", lambda x: x["name"] == "plan")
    inner = in_order(gh, "/check-runs", None, drop)
    if then != "listed no more":
        in_order(gh, "/actions/runs", refused(502), None)
    for minutes in (6, 12, 18):
        gate.read(H.shift(H.now(), minutes=minutes))
        assert gate.state() in ("pending", "failure") and gate.stage() == "Build"
    gh._call = inner
    gh.workflow(2, "success", {"plan": "success", "lint": "success"}, attempt=3)
    gate.read(H.shift(H.now(), minutes=24))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


@pytest.mark.parametrize("then", ["403", "502", "a list without it", "part of the list"])
@pytest.mark.parametrize("saved", [True, False], ids=["the older pass was read before", "nothing was read before"])
def test_a_queued_run_seen_once_holds_the_commit_when_the_next_list_lacks_it(company, then, saved):
    """The newer run has no job yet, and its webhook is never delivered."""
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    if saved:
        with company.transaction() as c:
            save(c, gh)
        assert gate.state() == "success"
    gh.workflow(3, None, {})
    lacks = {
        "403": refused(403),
        "502": refused(502),
        "a list without it": without("workflow_runs", lambda x: x["check_suite_id"] == 3),
        "part of the list": without("workflow_runs", lambda x: x["check_suite_id"] == 3, total=2),
    }[then]
    inner = in_order(gh, "/actions/runs", None, lacks)
    for minutes in (6, 12):
        gate.read(H.shift(H.now(), minutes=minutes))
        assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh._call = inner
    gh.workflow(3, "success", GREEN)
    gate.read(H.shift(H.now(), minutes=18))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


@pytest.mark.parametrize("end", ["/status", "/check-runs"], ids=["the statuses fail", "the second page fails"])
def test_a_failure_listed_before_the_read_broke_off_counts(company, end):
    """The retry skipped the failed `lint`; only the read that broke off had listed the failure."""
    gh = Actions()
    gate = Gate(company, gh)
    gh.workflow(1, "failure", {"plan": "success", "lint": "failure"})
    inner = gh._call

    def call(method, path, params=None, **kw):
        if path.endswith(end) and (end == "/status" or params["page"] == 2):
            return Answer({}, 502)
        answer = inner(method, path, params=params, **kw)
        more = [{**gh.jobs[0], "id": n, "name": f"shard {n}", "app": {"slug": "other"}} for n in range(1, 99)]
        return Answer({"check_runs": gh.jobs + more}, 200, 101) if path.endswith("/check-runs") else answer

    gh._call = call
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh._call = inner
    gh.workflow(1, *SKIPS["one job skipped"], attempt=2)
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("failure", "Build")


def test_a_passed_check_of_a_new_attempt_counts_beside_a_pass_that_was_read(company):
    """The read that lists it breaks off, no webhook comes, and the next lists are of the attempt before."""
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    gh.jobs.append({**gh.jobs[0], "id": 99999})
    inner = in_order(gh, "/actions/runs", refused(502))
    gate.read(H.shift(H.now(), minutes=6))
    gh._call = inner
    gh.jobs.pop()
    gate.read(H.shift(H.now(), minutes=12))
    assert gate.state() == "pending"


def test_a_queued_run_holds_the_commit_when_it_is_all_that_a_list_of_two_gives(company):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    gh.workflow(3, None, {})
    old, new = (without("workflow_runs", lambda x, n=n: x["check_suite_id"] == n, total=t) for n, t in ((3, 1), (2, 2)))
    in_order(gh, "/actions/runs", new, old)
    for minutes in (6, 12):
        gate.read(H.shift(H.now(), minutes=minutes))
        assert (gate.state(), gate.stage()) == ("pending", "Build")


@pytest.mark.parametrize("second", [False, True], ids=["same run", "second run"])
def test_a_job_missing_from_part_of_a_list_was_not_removed(company, second):
    """The retry skipped the failed `lint`. GitHub gives one of its two jobs, and no check of `lint`."""
    gh, gate = lint_failed(company)
    gh.workflow(2 if second else 1, *SKIPS["one job skipped"], attempt=1 if second else 2)
    end = "/20/attempts/1/jobs" if second else "/10/attempts/2/jobs"
    lint = lambda x: x["name"] == "lint"  # noqa: E731 - one word for the job both lists lack
    inner = in_order(gh, end, without("jobs", lint, total=2))
    in_order(gh, "/check-runs", without("check_runs", lint))
    for minutes in (6, 12):
        gate.read(H.shift(H.now(), minutes=minutes))
        assert gate.state() in ("failure", "pending") and gate.stage() == "Build"
        assert [x["state"] for x in gate.checks() if x["name"] == "lint"] == ["failure"]
    gh._call = inner
    in_order(gh, "/check-runs", without("check_runs", lint))
    in_order(gh, end, without("jobs", lint))  # all of its jobs: `lint` is gone from the workflow
    gate.read(H.shift(H.now(), minutes=18))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def test_a_passed_check_of_a_later_attempt_is_kept_while_its_attempt_is_unknown(company):
    """GitHub lists the check once, and gives only part of the jobs; another read finds only the attempt before."""
    gh, gate = lint_failed(company)
    gh.workflow(2, "success", GREEN)
    later = {**next(j for j in gh.jobs if j["check_suite"]["id"] == 2 and j["name"] == "plan"), "id": 99999}
    gh.jobs.append(later)
    lacks = without("check_runs", lambda x: x["id"] == later["id"])
    inner = in_order(gh, "/check-runs", None, lacks)
    in_order(gh, "/20/attempts/1/jobs", without("jobs", lambda x: x["name"] == "checks", total=3))
    for minutes in (6, 12):
        gate.read(H.shift(H.now(), minutes=minutes))
        assert gate.state() != "success"
    gh._call = inner
    in_order(gh, "/check-runs", lacks)
    gate.read(H.shift(H.now(), minutes=18))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh._call = inner
    gh.workflow(2, "success", GREEN, attempt=2)
    gh.attempts[20, 2].append(later)
    gate.read(H.shift(H.now(), minutes=24))
    assert (gate.state(), gate.stage()) == ("success", "Merge")
    assert not [x for x in gate.checks() if x.get("kept") or x.get("held")]


def test_a_list_of_runs_with_none_of_its_rows_is_not_a_commit_without_runs(company):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    gh.workflow(3, None, {})
    inner = in_order(gh, "/actions/runs", without("workflow_runs", lambda x: True, total=2))
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh._call = inner
    gh.workflow(3, "success", GREEN)
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def test_a_retry_listed_once_is_not_taken_back_by_an_older_view_of_its_run(company):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    before = [dict(run) for run in gh.runs]
    queued_again(gh)
    in_order(gh, "/actions/runs", None, lambda answer: Answer({"workflow_runs": before}))
    for minutes in (6, 12):
        gate.read(H.shift(H.now(), minutes=minutes))
        assert (gate.state(), gate.stage()) == ("pending", "Build")


def test_a_failed_run_seen_once_counts_before_its_checks_are_listed(company):
    """The read breaks off, no webhook comes, and the next lists are of before the run."""
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    gh.workflow(3, "failure", {"plan": "failure"})
    inner = in_order(gh, "/check-runs", without("check_runs", lambda x: x["check_suite"]["id"] == 3))
    in_order(gh, "/actions/runs", None, refused(502), without("workflow_runs", lambda x: x["check_suite_id"] == 3))
    for minutes in (6, 12):
        gate.read(H.shift(H.now(), minutes=minutes))
        assert (gate.state(), gate.stage()) == ("failure", "Build")
    gh._call = inner
    gh.workflow(4, "success", GREEN)
    gate.read(H.shift(H.now(), minutes=18))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


@pytest.mark.parametrize("retry", ["passed", "failed"])
@pytest.mark.parametrize("read_before", [True, False], ids=["a pass was saved", "nothing was saved"])
def test_a_green_job_of_a_run_that_is_not_listed_holds_the_commit(company, read_before, retry):
    """The required check passed in the older run, nothing has failed, and no webhook of the second run comes."""
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    if read_before:
        with company.transaction() as c:
            save(c, gh)
        assert gate.state() == "success"
    gh.workflow(3, None, {"plan": "success"})
    inner = in_order(gh, "/actions/runs", without("workflow_runs", lambda x: x["check_suite_id"] == 3))
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    in_order(gh, "/check-runs", without("check_runs", lambda x: x["check_suite"]["id"] == 3))
    gate.read(H.shift(H.now(), minutes=12))  # the job is listed no more
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh._call = inner
    gate.read(H.shift(H.now(), minutes=18))  # the run is listed, still going
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh.workflow(
        3,
        "success" if retry == "passed" else "failure",
        {**GREEN, "checks": "success" if retry == "passed" else "failure"},
    )
    gate.read(H.shift(H.now(), minutes=24))
    assert (gate.state(), gate.stage()) == (("success", "Merge") if retry == "passed" else ("failure", "Build"))


def test_a_green_job_of_a_new_attempt_holds_a_first_read_that_lists_the_finished_one(company):
    """Nothing has failed or was saved, no webhook comes, and the list of runs still says that attempt 1 passed."""
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    before = [dict(run) for run in gh.runs]
    queued_again(gh)
    gh.jobs[0] = {**gh.jobs[0], "id": 99999}  # `plan` of attempt 2 takes the place of attempt 1's
    inner = in_order(gh, "/actions/runs", lambda answer: Answer({"workflow_runs": before}))
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh._call = inner
    gh.workflow(2, "success", GREEN, attempt=2)
    gh.attempts[20, 2].append({**gh.jobs[0], "id": 99999})
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


@pytest.mark.parametrize("jobs", [{}, {"plan": "success"}], ids=["before its first job", "between two jobs"])
def test_a_first_run_still_going_holds_the_commit(company, jobs):
    gh = Actions()
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    gh.workflow(2, None, jobs)
    gate = Gate(company, gh)
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh.workflow(2, "success", GREEN)
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def test_a_finished_run_is_asked_for_its_jobs_once(company):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    known = G.AppGitHub(gh).read_gate_checks(REPO, HEAD)
    G.AppGitHub(gh).read_gate_checks(REPO, HEAD, known)
    assert len([path for path in gh.asked if path.endswith("/jobs")]) == 1


def test_a_green_check_told_by_webhook_holds_the_commit_until_its_run_is_listed(company):
    """Neither list of the next read has anything of the second run."""
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    gh.workflow(3, None, {"plan": "success"})
    with company.transaction() as c:
        body = {"check_run": {**gh.jobs[-1], "head_sha": HEAD}, "repository": {"full_name": REPO}}
        F.webhook(c, "check_run", body, "tico-app")
    in_order(gh, "/check-runs", without("check_runs", lambda x: x["check_suite"]["id"] == 3))
    in_order(gh, "/actions/runs", without("workflow_runs", lambda x: x["check_suite_id"] == 3))
    gate.read(H.shift(H.now(), minutes=6))
    assert gate.state() == "pending"


@pytest.mark.parametrize("end", ["/actions/runs", "/check-runs"])
@pytest.mark.parametrize("answer", ["part of the list", "502"])
def test_a_saved_pass_does_not_count_while_the_read_is_not_complete(company, end, answer):
    """The retry is in no list and no webhook of it comes, so the read has nothing new to save."""
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    assert gate.state() == "success"
    field = "workflow_runs" if end == "/actions/runs" else "check_runs"
    total = len(GREEN) + 1 if field == "check_runs" else 2
    inner = in_order(gh, end, refused(502) if answer == "502" else without(field, lambda x: False, total=total))
    for minutes in (6, 12):
        gate.read(H.shift(H.now(), minutes=minutes))
        assert (gate.state(), gate.stage()) == ("pending", "Build")
        assert [x["state"] for x in gate.checks() if x["app"] == "github-actions"] == ["success"] * 3
    gh._call = inner
    gate.read(H.shift(H.now(), minutes=18))
    assert (gate.state(), gate.stage()) == ("success", "Merge")
    assert {x["app"] for x in gate.checks()} == {"github-actions"}


def test_the_end_of_a_run_asks_for_a_read_after_one_that_was_not_complete(c):
    engineering(c)
    new(c, 1)
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    body = {"workflow_run": {"head_sha": HEAD, **gh.runs[0]}, "repository": {"full_name": REPO}}
    save(c, gh)
    F.webhook(c, "workflow_run", body, "tico-app")
    assert F.due_reads(c, H.now()) == []
    known = F.pr(c, REPO, 1)["checks"]
    in_order(gh, "/actions/runs", refused(502))
    checks = G.AppGitHub(gh).read_gate_checks(REPO, HEAD, known)
    F.save_pr(c, REPO, 1, {"state": "open", "head_sha": HEAD, "checks": checks}, F.version_now())
    F.webhook(c, "workflow_run", body, "tico-app")
    assert F.due_reads(c, H.now()) == [(REPO, 1)]


def test_a_failure_stays_failed_while_the_read_is_not_complete(company):
    gh, gate = lint_failed(company)
    in_order(gh, "/actions/runs", without("workflow_runs", lambda x: False, total=3))
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("failure", "Build")


def test_a_failed_job_of_a_run_that_is_not_listed_stays_failed(company):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    gh.workflow(3, None, {"plan": "failure", "lint": "success"})
    in_order(gh, "/actions/runs", without("workflow_runs", lambda x: x["check_suite_id"] == 3))
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("failure", "Build")


def test_a_newer_pass_that_leaves_the_list_of_runs_clears_nothing(company):
    gh, gate = lint_failed(company)
    gh.workflow(2, "success", {"plan": "success", "lint": "success"})
    inner = in_order(gh, "/actions/runs", None, without("workflow_runs", lambda x: x["check_suite_id"] == 2))
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("failure", "Build")
    gh._call = inner
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def test_a_read_that_breaks_off_does_not_take_an_announced_retry_back(company):
    """Its list of runs still says that the attempt before failed."""
    gh, gate = lint_failed(company)
    gh.workflow(2, "failure", {"plan": "success", "lint": "failure"})
    gate.read(H.shift(H.now(), minutes=3))
    gate.run_news({**queued_again(gh)})
    gh.runs[-1].update(status="completed", conclusion="failure", run_attempt=1)
    gh.jobs.append({**gh.jobs[-1], "id": 99999, "name": "new", "conclusion": "success"})
    in_order(gh, "/actions/runs", None, refused(502))
    gate.read(H.shift(H.now(), minutes=6))
    assert [x["attempt"] for x in gate.checks() if x["app"] == "workflow-run"] == [2]


def test_a_job_on_the_second_page_of_a_long_list_is_read(company):
    gh, gate = lint_failed(company)
    gh.workflow(1, "success", {**{f"shard {n}": "success" for n in range(45)}, "lint": "skipped"}, attempt=2)
    inner = gh._call

    def paged(method, path, params=None, **kw):
        answer = inner(method, path, params=params, **kw)
        if path.endswith("/jobs"):
            jobs, start = answer.body["jobs"], (params["page"] - 1) * params["per_page"]
            return Answer({"jobs": jobs[start : start + params["per_page"]]}, 200, len(jobs))
        return answer

    gh._call = paged
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("failure", "Build")
    gh.workflow(1, "success", {**{f"shard {n}": "success" for n in range(45)}, "lint": "success"}, attempt=3)
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def test_part_of_the_checks_clears_nothing(company):
    """GitHub says it has more checks than it gives; the one left out failed."""
    gh, gate = lint_failed(company)
    gh.workflow(2, "success", {"plan": "success", "lint": "success"})
    circle = {"id": 5, "name": "e2e", "status": "completed", "conclusion": "failure", "app": {"slug": "circleci"}}
    gh.jobs.append({**circle, "check_suite": {"id": 50}})
    inner = in_order(gh, "/check-runs", without("check_runs", lambda x: x["id"] == 5, total=6))
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("failure", "Build")
    gh._call = inner
    gate.read(H.shift(H.now(), minutes=12))
    assert gate.line() == (R.NOT_MET, B, "Checks failed on acme/app#1: e2e")


def test_no_failure_is_cleared_while_a_listed_check_is_of_a_run_the_list_lacks(company):
    """Run 3's first job has passed, and GitHub's list of runs does not have run 3 yet."""
    gh, gate = lint_failed(company)
    gh.workflow(2, "success", {"plan": "success", "lint": "success"})
    gh.workflow(3, None, {"plan": "success"})
    inner = in_order(gh, "/actions/runs", without("workflow_runs", lambda x: x["check_suite_id"] == 3))
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("failure", "Build")
    gh._call = inner
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("pending", "Build")


def lists(gh, *seen):
    """What GitHub lists from now on: (the run of a check or None, the check) pairs of `workflow`."""
    gh.runs, gh.jobs = [run for run, _ in seen if run], [job for _, job in seen if job]


@pytest.mark.parametrize("cut", [False, True], ids=["a whole read", "a read cut short"])
@pytest.mark.parametrize("then", ["listed no more", "403", "not accepted"])
def test_an_unlisted_green_job_is_accounted_for_by_its_id(company, then, cut):
    """Attempt 2's passed check is seen once, without its run. After a read that has neither, or that GitHub refuses,
    the lists show only the finished attempt 1."""
    gh = Actions()
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    docs = gh.runs[-1], gh.jobs[-1]
    gh.workflow(2, "success", {"plan": "success"})
    first = gh.runs[-1], gh.jobs[-1]
    gh.workflow(2, None, {"plan": "success"}, attempt=2)
    second = gh.jobs[-1]
    gate = Gate(company, gh)
    lists(gh, docs, (None, second))
    inner = in_order(gh, "/actions/runs", refused(502) if cut else None)
    gate.read(H.shift(H.now(), minutes=6))
    gh._call = inner
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    lists(gh, docs)
    denied(gh, then)
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    assert second["id"] in {c["id"] for c in gate.checks()}
    lists(gh, docs, first)
    denied(gh, "given")
    gate.read(H.shift(H.now(), minutes=18))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh.workflow(2, "success", {"plan": "success"}, attempt=2)
    gate.read(H.shift(H.now(), minutes=24))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def test_an_unlisted_green_job_is_accounted_for_beside_a_failure_of_its_run(company):
    """`lint` failed in attempt 1 and `plan` passed in attempt 3; then GitHub shows only attempt 2, which passed."""
    gh = Actions()
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    docs = gh.runs[-1], gh.jobs[-1]
    both = {"plan": "success", "lint": "success"}
    gh.workflow(2, "failure", {"plan": "success", "lint": "failure"})
    red = gh.jobs[-1]
    gh.workflow(2, "success", both, attempt=2)
    second = gh.runs[-1], gh.jobs[-2], gh.jobs[-1]
    gh.workflow(2, None, {"plan": "success"}, attempt=3)
    third = gh.jobs[-1]
    gate = Gate(company, gh)
    for at, seen in enumerate(([(None, red), (None, third)], [(None, red)]), 1):
        lists(gh, docs, *seen)
        gate.read(H.shift(H.now(), minutes=6 * at))
        assert (gate.state(), gate.stage()) == ("failure", "Build")
    lists(gh, docs, second[:2], (None, second[2]))
    gate.read(H.shift(H.now(), minutes=18))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh.workflow(2, "success", both, attempt=3)
    gate.read(H.shift(H.now(), minutes=24))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


@pytest.mark.parametrize(
    ("first", "how"),
    [
        ("part of the list", "403"),
        ("part of the list", "not accepted"),
        ("502", "not accepted"),
        ("no checks", "403"),
        ("part of the list, then no checks", "not accepted"),
    ],
)
def test_a_refusal_does_not_end_the_hold_of_a_read_that_was_not_complete(company, first, how):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    inner = gh._call
    if first != "no checks":
        short = without("workflow_runs", lambda x: False, total=2)
        in_order(gh, "/actions/runs", refused(502) if first == "502" else short)
        gate.read(H.shift(H.now(), minutes=6))
    if first.endswith("no checks"):
        in_order(gh, "/check-runs", refused(502))
        gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh._call = inner
    denied(gh, how)
    for minutes in (18, 24):
        gate.read(H.shift(H.now(), minutes=minutes))
        assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh.workflow(9, "failure", {"docs": "failure"}, workflow=9)
    gate.read(H.shift(H.now(), minutes=30))
    assert (gate.state(), gate.stage()) == ("failure", "Build")
    gh.workflow(9, "success", {"docs": "success"}, workflow=9, attempt=2)
    denied(gh, "given")
    gate.read(H.shift(H.now(), minutes=36))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def test_without_leave_a_passed_retry_takes_the_place_of_the_checks_before_it(company):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    denied(gh, "not accepted")
    gate = Gate(company, gh)
    with company.transaction() as c:
        save(c, gh)
    gh.workflow(2, "success", GREEN, attempt=2)
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


def test_an_outage_holds_an_installation_without_leave_only_until_the_checks_are_read(company):
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    denied(gh, "not accepted")
    gate = Gate(company, gh)
    inner = in_order(gh, "/check-runs", refused(502))
    gate.read(H.shift(H.now(), minutes=6))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    gh._call = inner
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


@pytest.mark.parametrize("stale", ["finished", "still going", "still going all along"])
def test_a_check_of_a_later_attempt_outlives_every_older_attempt_that_is_listed(company, stale):
    """`plan` of attempt 3 is seen once, without its run or beside attempt 1. Then GitHub shows attempt 1, attempt 2 and
    at last attempt 3."""
    gh = Actions()
    gh.workflow(9, "success", {"docs": "success"}, workflow=9)
    docs = gh.runs[-1], gh.jobs[-1]
    attempts = {}
    for number, end in ((1, "success"), (2, "success"), (3, None)):
        gh.workflow(2, end, {"plan": "success"}, attempt=number)
        attempts[number] = gh.runs[-1], gh.jobs[-1]
    gate = Gate(company, gh)
    first = attempts[1]
    if stale != "finished":
        first = {**first[0], "status": "in_progress", "conclusion": None}, first[1]
        lint = {**first[1], "id": 2101, "name": "lint", "status": "in_progress", "conclusion": None}
        gh.attempts[20, 1].append(lint)
        going = [first, (None, lint)]
    else:
        going = [first]
    third, along = (None, attempts[3][1]), going if stale == "still going all along" else []
    steps = [*along, third], along, going, [attempts[2]], [attempts[2]]
    for at, seen in enumerate(steps, 1):
        lists(gh, docs, *seen)
        if at == 4:
            gate.run_news(attempts[2][0])
        gate.read(H.shift(H.now(), minutes=6 * at))
        assert (at, gate.state(), gate.stage()) == (at, "pending", "Build")
    gh.workflow(2, "success", {"plan": "success"}, attempt=3)
    gate.read(H.shift(H.now(), minutes=36))
    assert (gate.state(), gate.stage()) == ("success", "Merge")
    assert not any(c.get("held") for c in gate.checks())


@pytest.mark.parametrize("end", ["/actions/runs", "/check-runs"])
@pytest.mark.parametrize("held", [True, False], ids=["a held commit", "nothing saved"])
def test_a_list_whose_total_changes_between_its_pages_is_not_complete(company, end, held):
    """Page one is full and says 101 rows. Before page two a row goes, so row 101, still going, moves up to page one:
    page two is empty and says 100."""
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    runs = end == "/actions/runs"
    for suite in range(100, 199 if runs else 197):
        gh.workflow(suite, "success", {"docs": "success"}, workflow=suite)
    if runs:
        gh.workflow(3, None, {})  # last in the list, and no job shows it
    else:
        other = {"id": 1, "name": "scan", "app": {"slug": "other-ci"}, "check_suite": {"id": 7}}
        gh.jobs.append({**other, "status": "in_progress", "conclusion": None})
    gate = Gate(company, gh)
    inner, moving = gh._call, True

    def call(method, path, headers=None, params=None):
        answer = inner(method, path, headers=headers, params=params)
        if not path.endswith(("/actions/runs", "/check-runs")):
            return answer
        [(name, rows)] = answer.body.items()
        page = params["page"]
        if moving and path.endswith(end):
            assert len(rows) == 101
            return Answer({name: rows[:100] if page == 1 else []}, 200, 102 - page)
        return Answer({name: rows[(page - 1) * 100 : page * 100]}, 200, len(rows))

    if held:
        gh._call = call
        in_order(gh, end, refused(502))
        gate.read(H.shift(H.now(), minutes=6))
        assert gate.state() == "pending"
    gh._call = call
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    moving = False
    gate.read(H.shift(H.now(), minutes=18))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    if runs:
        gh.workflow(3, "success", GREEN)
    else:
        gh.jobs[-1].update(status="completed", conclusion="success")
    gate.read(H.shift(H.now(), minutes=24))
    assert (gate.state(), gate.stage()) == ("success", "Merge")


@pytest.mark.parametrize("held", [True, False], ids=["a held commit", "nothing saved"])
def test_a_run_that_starts_between_two_pages_of_the_list_is_not_missed(company, held):
    """Page one is full and says 100 rows. Then a run starts, first in the list: page two has the row that was last on
    page one once more, and says 101."""
    gh = Actions()
    gh.workflow(2, "success", GREEN)
    for suite in range(100, 199):
        gh.workflow(suite, "success", {"docs": "success"}, workflow=suite)
    gate = Gate(company, gh)
    inner, starts = gh._call, True

    def call(method, path, headers=None, params=None):
        answer = inner(method, path, headers=headers, params=params)
        if not path.endswith(("/actions/runs", "/check-runs")):
            return answer
        [(name, rows)] = answer.body.items()
        page = params["page"]
        if starts and name == "workflow_runs":
            return Answer({name: rows if page == 1 else rows[-1:]}, 200, 99 + page)
        return Answer({name: rows[(page - 1) * 100 : page * 100]}, 200, len(rows))

    if held:
        gh._call = call
        in_order(gh, "/actions/runs", refused(502))
        gate.read(H.shift(H.now(), minutes=6))
    gh._call = call
    gate.read(H.shift(H.now(), minutes=12))
    assert (gate.state(), gate.stage()) == ("pending", "Build")
    starts = False
    gh.workflow(3, "success", GREEN)
    gate.read(H.shift(H.now(), minutes=18))
    assert (gate.state(), gate.stage()) == ("success", "Merge")
