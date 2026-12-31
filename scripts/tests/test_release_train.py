"""The release train: which candidate ships and when, when stable may take the canary's approved release (by a person, or
automatically when no person is needed), and that a failure reaches the release-train issue (scripts/release_train.py)."""

import copy
from datetime import datetime, timedelta, timezone
import io
import json
import re
import subprocess
import sys
from types import SimpleNamespace
import zipfile
from zoneinfo import ZoneInfo

import pytest
import time_machine
import yaml

from scripts import release_train as rt

PACIFIC = ZoneInfo("America/Los_Angeles")


def pt(*when):
    """A Los Angeles wall-clock time as UTC: pt(2026, 11, 6, 20, 30) is 04:30 UTC on the 7th (PST)."""
    return datetime(*when, tzinfo=PACIFIC).astimezone(timezone.utc)


A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
NOW = datetime(2026, 11, 5, 15, 30, tzinfo=timezone.utc)  # Thursday 07:30 PST
MORNING = pt(2026, 11, 5, 7, 0)  # half an hour before NOW


def run(
    sha,
    version="v0.7.501",
    previous="v0.7.500",
    *,
    status="completed",
    conclusion="success",
    at=NOW,
    id=1,
    anchor=None,
    omit_previous_page_assets=False,
):
    return {
        "id": id,
        "display_title": rt.title(sha, version, previous, anchor, omit_previous_page_assets=omit_previous_page_assets),
        "status": status,
        "conclusion": conclusion,
        "html_url": "https://github.example/run/%d" % id,
        "created_at": at.isoformat(),
        "updated_at": at.isoformat(),
    }


class FakeGitHub:
    """main is A <- B <- C (C is the head); v0.7.500 is tagged at A and was published six hours before MORNING."""

    def __init__(self, runs=(), tags=None, head=C, published=MORNING - timedelta(hours=6)):
        self.tags_ = dict(tags if tags is not None else {"v0.7.499": "0" * 40, "v0.7.500": A, "v0.7.0-rc.1": B})
        self.order = [A, B, C]
        self.browser_security_markers = {}
        self.head_ = head
        self.runs = list(runs)
        self.others = {"ci.yml": [], "hotfix.yml": []}  # runs on other branches/events (recent_runs only)
        self.release_runs = []
        self.releases = (
            {"v0.7.500": dict(released("v0.7.500"), published_at=published.isoformat())} if published else {}
        )
        self.dispatched, self.tagged = [], []
        self.comments, self.closed = [], []  # (number, body) of the comments this run posted; the numbers it closed
        self.issue_list, self.created = [], []  # every issue, and the ones this run filed
        self.events, self.user_comments = {}, {}  # per issue number: its timeline events, and people's comments
        self.ceiling_ids = set()  # the run ids ci.yml's ceiling job stopped
        self.blockers = []
        self.writers = {"chris"}  # the logins with write access
        self.latest = []
        self.latest_ = "v0.7.500"  # GitHub's latest release before this run
        self.on_dispatch = None
        self.numbers = iter(range(100, 100000))
        self.failed = {}  # per run id: the tests its failed jobs name (None: a failure nobody can name)
        self.cut = set()  # the red run ids that fail fast cut short (some parts cancelled beside a failed one)
        self.infra = {}  # per run id: what infrastructure_red says ([(job, cause, message)], or None)
        self.reran = []  # the run ids whose failed jobs this run started again

    def _sha(self, ref):
        return self.tags_.get(ref) or (self.head_ if ref == "main" else ref)

    def tags(self):
        return set(self.tags_)

    def head(self, ref="main"):
        return self._sha(ref)

    def browser_security_marker(self, ref):
        return self.browser_security_markers.get(self._sha(ref))

    def compare(self, base, head):
        base, head = self._sha(base), self._sha(head)
        if base == head:
            return "identical"
        if base not in self.order or head not in self.order:
            return "diverged"
        return "ahead" if self.order.index(head) > self.order.index(base) else "behind"

    def contains(self, ref, sha):
        return self.compare(sha, ref) in ("ahead", "identical")

    def validation_runs(self):
        return list(self.runs)

    def daily_validation_runs(self, day):
        return [item for item in self.recent_runs("ci.yml") if item["created_at"].startswith(day)]

    def workflow_run(self, run_id):
        return next(item for item in self.runs if str(item["id"]) == str(run_id))

    def failed_tokens(self, run_id):
        return self.failed.get(run_id)

    def cut_short(self, run_id):
        return run_id in self.cut

    def infrastructure_red(self, run_id):
        return self.infra.get(run_id)

    def rerun_failed(self, run_id):
        self.reran.append(run_id)

    def ceiling_stopped(self, run):
        return run.get("id") in self.ceiling_ids

    def recent_runs(self, workflow):
        return (list(self.runs) if workflow == "ci.yml" else []) + self.others[workflow]

    def workflow_runs(self, workflow, branch):
        return list(self.release_runs)

    def dispatch(self, workflow, ref, inputs):
        self.dispatched.append((workflow, ref, inputs))
        if self.on_dispatch:
            self.on_dispatch(workflow, ref, inputs)

    def create_tag(self, name, sha):
        if name in self.tags_:
            if self.tags_[name] != sha:
                raise rt.Fail("%s already exists at another commit" % name)
            return False
        self.tags_[name] = sha
        self.tagged.append((name, sha))
        return True

    def tag_commit(self, name):
        return self.tags_.get(name)

    def release(self, tag):
        return self.releases.get(tag)

    def latest_tag(self):
        return self.latest[-1] if self.latest else self.latest_

    def make_latest(self, release):
        self.latest.append(release["tag_name"])

    def find(self, number):
        return next(issue for issue in self.issue_list if issue["number"] == number)

    def get(self, path):
        return self.find(int(path.removeprefix("issues/")))

    def issue(self, number):
        return self.find(number)

    def issue_events(self, number):
        return list(self.events.get(number, []))

    def issue_comments(self, number):
        return list(self.user_comments.get(number, []))

    def add_issue(self, title, *, labels=(), body="", state="open", number=None):
        number = number if number is not None else next(self.numbers)
        issue = {
            "number": number,
            "title": title,
            "body": body,
            "state": state,
            "labels": [{"name": name} for name in labels],
            "html_url": "https://github.example/issues/%d" % number,
        }
        self.issue_list.append(issue)
        return issue

    def issues(self, label, state="open"):
        if label == rt.BLOCKER_LABEL:
            return list(self.blockers)
        names = lambda issue: [item["name"] for item in issue["labels"]]  # noqa: E731
        return [i for i in self.issue_list if label in names(i) and state in ("all", i["state"])]

    def approval_issues(self, state="open"):
        return iter(self.issues(rt.APPROVAL_LABEL, state))

    def pages(self, path, key=None, limit=10):
        found = re.match(r"issues/(\d+)/(events|comments)", path)
        number = int(found.group(1))
        if found.group(2) == "events":
            return list(self.events.get(number, []))
        return list(self.user_comments.get(number, []))

    def permission(self, login):
        return login in self.writers

    def ensure_label(self, *args):
        pass

    def create_issue(self, title, body, labels):
        issue = self.add_issue(title, labels=labels, body=body)
        self.created.append(issue)
        return issue

    def edit(self, number, body, state=None, *, title=None):
        issue = self.find(number)
        issue["body"] = body
        if title:
            issue["title"] = title
        if state == "closed":
            self.close(number)
        elif state:
            issue["state"] = state
        return issue

    def last_text(self, issue):
        said = [body for number, body in self.comments if number == issue["number"]]
        return said[-1] if said else issue.get("body") or ""

    def comment(self, number, body):
        self.comments.append((number, body))

    def close(self, number):
        self.closed.append(number)
        self.find(number)["state"] = "closed"


def filed(gh, label=rt.ISSUE_LABEL):
    """The issues this run filed under a label (the release-train issue by default), oldest first."""
    return [issue for issue in gh.created if label in [item["name"] for item in issue["labels"]]]


def open_issues(gh, label=None):
    return [
        issue
        for issue in gh.issue_list
        if issue["state"] == "open" and (label is None or label in [item["name"] for item in issue["labels"]])
    ]


def approval_of(gh, version):
    return next(issue for issue in gh.issue_list if issue["title"] == rt.approval_title(version))


# An approval body whose notes list a High risk item, as scripts/release_notes.py writes them.
HIGH_RISK_NOTES = (
    "Changes since v0.7.499: 0 user-facing, 1 high risk, 0 backend, 0 internal\n\n"
    "## High risk\n\n### #9 Rewrite the task store\n- Risk: high — moves every task row\n"
)


def approval_for(gh, version, *, approved_by=None, held=False, comment_by=None, account_type="User", body=None):
    """An open approval record for version: approved by a login's `approved` label, held, or with a `/approve` comment.
    The approving account is a person (type User) unless account_type says otherwise. Its notes list no High risk item
    unless `body` says otherwise."""
    labels = [rt.APPROVAL_LABEL] + ([rt.APPROVED] if approved_by else []) + ([rt.HOLD] if held else [])
    issue = gh.add_issue(rt.approval_title(version), labels=labels, body=body or "notes for %s" % version)
    if approved_by:
        gh.events[issue["number"]] = [
            {
                "event": "labeled",
                "label": {"name": rt.APPROVED},
                "actor": {"login": approved_by, "type": account_type},
            }
        ]
    if comment_by:
        gh.user_comments[issue["number"]] = [{"body": "/approve", "user": {"login": comment_by, "type": account_type}}]
    return issue


def released(tag):
    return {
        "id": 1,
        "tag_name": tag,
        "draft": False,
        "published_at": NOW.isoformat(),
        "html_url": "https://github.example/r",
    }


def publishes(gh):
    """release.yml, dispatched on the tag, publishes the release at once."""

    def on_dispatch(workflow, ref, inputs):
        if workflow == "release.yml":
            gh.releases[ref] = released(ref)
        elif workflow == "ci.yml":
            gh.runs.insert(
                0,
                run(
                    inputs["candidate_sha"],
                    inputs["version"],
                    inputs["previous_release"],
                    status="queued",
                    conclusion=None,
                    at=datetime.now(timezone.utc),
                    id=50,
                    anchor=inputs.get("anchor"),
                ),
            )

    gh.on_dispatch = on_dispatch
    return gh


COMMANDS = []
REAL_CHANGED_BETWEEN = rt.changed_between


@pytest.fixture(autouse=True)
def clean_log(monkeypatch):
    monkeypatch.setattr(rt, "LOG", [])
    monkeypatch.setattr(rt, "sleep", lambda seconds: None)
    COMMANDS.clear()
    monkeypatch.setattr(rt, "run_command", lambda argv, timeout=180: COMMANDS.append(argv) or (0, ""))
    # The notes module is tested on its own (test_release_notes.py); here they are a marker naming the range.
    monkeypatch.setattr(rt.release_notes, "build", lambda api, base, head: "NOTES %s..%s" % (base, head))
    # Default to a non-risky diff so unit tests do not depend on real repository tags; risky dwell tests override it.
    monkeypatch.setattr(rt, "changed_between", lambda have, want, gh=None, root=rt.ROOT: [])
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)


ENV = {
    "CANARY_URL": "https://canary.acme.example",
    "CANARY_UPDATE_KEY": "k1",
    "STABLE_URL": "https://stable.acme.example",
    "STABLE_UPDATE_KEY": "k2",
    "RELEASE_TRAINS": "on",
    # Most tests are about a person's approval; AUTO turns it off (the default when the variable is not set).
    "RELEASE_NEEDS_PERSON": "on",
}
AUTO = {key: value for key, value in ENV.items() if key != "RELEASE_NEEDS_PERSON"}


# ---- loading the scripts' modules ----


# ---- versions and the clock ----


def test_versions_order_numerically_and_skip_prereleases():
    tags = {"v0.6.9", "v0.6.10", "v0.6.0-rc.1", "latest", "v1.0"}
    assert rt.newest_stable(tags) == "v0.6.10"
    assert rt.next_patch("v0.6.10") == "v0.6.11"
    assert rt.newest_stable({"v0.6.0-rc.1"}) is None


def test_automatic_cut_waits_for_clean_pages_on_the_marked_commit():
    normal = run(C, id=1, at=MORNING)
    gh = FakeGitHub([normal])
    gh.browser_security_markers[C] = "browser security fix"
    assert plan(gh, now=MORNING)["action"] == "wait"

    selected = plan(gh, now=MORNING + timedelta(hours=5))
    assert selected["action"] == "dispatch"
    assert selected["omit_previous_page_assets"] is True

    clean = run(C, id=2, at=MORNING, omit_previous_page_assets=True)
    gh.runs.append(clean)  # The ordinary validation is still first in the list.
    selected = plan(gh, now=MORNING)
    assert selected["action"] == "ship"
    assert selected["run"] == clean

    gh.browser_security_markers[A] = gh.browser_security_markers[C]
    selected = plan(gh, now=MORNING)
    assert selected["run"] == normal


def test_validation_title_round_trips_for_release_yml():
    assert rt.parse_title(rt.title(C, "v0.7.501", "v0.7.500")) == (C, "v0.7.501", "v0.7.500")
    assert rt.parse_title("Release train check") is None


# ---- what the train does ----


def plan(gh, now=NOW, finished=None, manual=False):
    return rt.plan_step(gh, now, finished, manual)


@pytest.mark.parametrize(
    "now, expected",
    [
        (pt(2026, 11, 5, 6, 59), pt(2026, 11, 4, 21, 0)),
        (pt(2026, 11, 5, 7, 0), pt(2026, 11, 5, 7, 0)),
        (pt(2026, 11, 5, 10, 59), pt(2026, 11, 5, 7, 0)),
        (pt(2026, 11, 5, 11, 0), pt(2026, 11, 5, 11, 0)),
        (pt(2026, 11, 5, 15, 0), pt(2026, 11, 5, 15, 0)),
        (pt(2026, 11, 5, 21, 0), pt(2026, 11, 5, 21, 0)),
        (pt(2026, 11, 6, 0, 15), pt(2026, 11, 5, 21, 0)),
        # Across DST spring-forward (2026-03-08) and fall-back (2026-11-01):
        (pt(2026, 3, 8, 6, 30), pt(2026, 3, 7, 21, 0)),
        (pt(2026, 3, 8, 7, 15), pt(2026, 3, 8, 7, 0)),
        (pt(2026, 11, 1, 6, 30), pt(2026, 10, 31, 21, 0)),
        (pt(2026, 11, 1, 7, 15), pt(2026, 11, 1, 7, 0)),
    ],
)
def test_current_cut_window_picks_active_pt_boundary_and_falls_back_before_7am(now, expected):
    assert rt.current_cut_window(now) == expected


@pytest.mark.parametrize(
    "now", [NOW, pt(2026, 11, 6, 3, 0), pt(2026, 11, 7, 23, 30)], ids=["morning", "3am", "late-saturday"]
)
def test_a_green_candidate_ships_at_any_hour_and_a_fresh_window_dispatches_full(now):
    # A green candidate ships at once whatever the hour.
    gh = FakeGitHub([run(C, at=now)], published=now - timedelta(minutes=1))
    assert plan(gh, now=now)["action"] == "ship"
    # Main's head with no validation in the active PT window dispatches a full validation.
    picked = plan(FakeGitHub(published=now - timedelta(minutes=1)), now=now)
    assert (picked["action"], picked["mode"], picked["anchor"], picked["carried"]) == ("dispatch", "full", None, None)


def release_run(status="completed", conclusion="failure", at=NOW - timedelta(minutes=40), id=70):
    return {
        "status": status,
        "conclusion": conclusion,
        "html_url": "https://github.example/release/%d" % id,
        "created_at": at.isoformat(),
    }


def test_an_unpublished_tag_waits_for_its_release_run_then_runs_it_once_more_then_asks_for_a_person():
    gh = FakeGitHub([run(C)])
    gh.tags_["v0.7.501"] = B
    gh.release_runs = [release_run(status="in_progress", conclusion=None)]
    assert plan(gh)["action"] == "none" and "running" in plan(gh)["why"]
    gh.release_runs = [release_run(at=NOW - timedelta(minutes=10))]
    assert plan(gh)["action"] == "none" and "runs again at 07:50 PST" in plan(gh)["why"]
    gh.release_runs = [release_run()]
    again = plan(gh)
    assert (again["action"], again["sha"], again["version"], again["republish"]) == ("ship", B, "v0.7.501", True)
    gh.release_runs = [release_run(id=71), release_run()]
    stuck = plan(gh)
    assert stuck["action"] == "none" and rt.problems(stuck) == [stuck["stuck"]] and "release/71" in stuck["stuck"]


def test_nothing_to_do_when_main_has_not_moved():
    assert plan(FakeGitHub(head=A))["action"] == "none"


def test_the_first_green_candidate_of_the_next_release_ships():
    picked = plan(FakeGitHub([run(B, id=2, at=MORNING + timedelta(minutes=20))]))
    assert (picked["action"], picked["sha"], picked["version"]) == ("ship", B, "v0.7.501")
    # However long ago it went green: an older commit ships too, and the next push validates main's head.
    assert plan(FakeGitHub([run(C, at=MORNING - timedelta(hours=2))]))["action"] == "ship"
    assert plan(FakeGitHub([run(B, at=MORNING - timedelta(hours=2))]))["sha"] == B
    # A green run of another release (validated from an older one) ships nothing.
    assert plan(FakeGitHub([run(C, "v0.7.500", "v0.7.499", at=MORNING)]))["action"] != "ship"


@pytest.mark.parametrize(
    "runs, action, mode",
    [
        ([run(D, at=MORNING + timedelta(minutes=5))], "wait", None),  # current window already cut
        ([run(C, "v0.7.501", "v0.7.499", at=MORNING)], "wait", None),  # hotfix/other run at boundary consumes window
        ([run(C, "v0.7.502", "v0.7.501", at=MORNING - timedelta(minutes=5))], "dispatch", "full"),  # prior window
        ([run(B, conclusion="cancelled", at=MORNING + timedelta(minutes=1))], "wait", None),  # cancelled in window
        ([run(B, conclusion="cancelled", at=MORNING - timedelta(hours=1))], "dispatch", "full"),  # prior window
    ],
    ids=[
        "in-window-off-main",
        "in-window-boundary",
        "prior-window-other-version",
        "in-window-cancelled",
        "prior-window-cancelled",
    ],
)
def test_a_non_ceiling_run_in_the_current_window_waits_and_a_prior_window_cuts_full(runs, action, mode):
    picked = plan(FakeGitHub(runs))
    assert (picked["action"], picked.get("mode")) == (action, mode)


def test_one_validation_at_a_time():
    assert plan(FakeGitHub([run(C, status="in_progress", conclusion=None)]))["action"] == "wait"
    gh = FakeGitHub()
    gh.others["ci.yml"] = [{"status": "queued", "html_url": "hotfix-validation"}]
    assert "hotfix-validation" in plan(gh)["why"]


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_a_red_or_cancelled_head_waits_for_a_push_is_reported_and_a_manual_run_validates_it_again(conclusion):
    waiting = plan(FakeGitHub([run(C, conclusion=conclusion, id=4)]))
    assert waiting["action"] == "wait"
    assert rt.problems(waiting) == [
        "Candidate v0.7.501 at %s ended %s: https://github.example/run/4" % (C[:12], conclusion)
    ]
    forced = plan(FakeGitHub([run(C, conclusion=conclusion, id=4)]), manual=True)
    assert forced["action"] == "dispatch" and rt.problems(forced) == []


def test_a_red_head_waits_for_a_push_and_a_red_older_commit_in_a_fresh_window_dispatches_full():
    assert plan(FakeGitHub([run(C, conclusion="failure", at=MORNING - timedelta(hours=1))]))["action"] == "wait"
    # An older commit failed in the current window: wait for the next window; manual run dispatches full immediately.
    in_window = plan(FakeGitHub([run(B, conclusion="failure", at=MORNING + timedelta(minutes=5))]))
    assert in_window["action"] == "wait" and "cut window" in in_window["why"]
    forced = plan(FakeGitHub([run(B, conclusion="failure", at=MORNING + timedelta(minutes=5))]), manual=True)
    assert (forced["action"], forced["mode"], forced["anchor"], forced["carried"]) == ("dispatch", "full", None, None)
    # An older commit failed in a prior window and main moved to C: fresh window dispatches full validation for C.
    fresh = plan(FakeGitHub([run(B, conclusion="failure", at=MORNING - timedelta(hours=1))]))
    assert (fresh["action"], fresh["mode"], fresh["anchor"], fresh["carried"]) == ("dispatch", "full", None, None)
    # Hours later (next window), a red head still waits for a push: the same head is not validated again.
    later = pt(2026, 11, 5, 14, 5)
    assert plan(FakeGitHub([run(C, conclusion="failure", at=MORNING)]), now=later)["action"] == "wait"


def test_a_finished_red_candidate_of_the_next_release_is_reported():
    finished = {"conclusion": "failure", "title": rt.title(B, "v0.7.501", "v0.7.500"), "url": "red-url"}
    assert plan(FakeGitHub([run(B, conclusion="failure")]), finished=finished)["red"]["sha"] == B
    stale = dict(finished, title=rt.title(B, "v0.7.500", "v0.7.499"))
    assert plan(FakeGitHub(), finished=stale)["red"] is None
    assert plan(FakeGitHub(), finished=dict(finished, conclusion="cancelled"))["red"]["conclusion"] == "cancelled"
    assert plan(FakeGitHub(), finished=dict(finished, conclusion="success"))["red"] is None


CEILING_HOLD = "Full runs: ceiling reached (20/day) · next after 00:00 UTC"


def test_a_run_the_ceiling_stopped_holds_the_train_and_is_never_a_failure():
    stopped = run(C, conclusion="failure", id=9, at=NOW - timedelta(minutes=5))
    gh = FakeGitHub([stopped])
    gh.ceiling_ids = {9}
    for manual in (False, True):
        held = plan(gh, manual=manual)
        assert held["action"] == "wait" and held["why"].endswith(CEILING_HOLD)
        assert (held["red"], held["held"], rt.problems(held)) == (None, None, [])
    # Its failed finish, handed to the train job by the workflow_run event, is no red candidate either.
    finished = {"conclusion": "failure", "title": rt.title(C, "v0.7.501", "v0.7.500"), "url": stopped["html_url"]}
    assert plan(gh, finished=finished)["red"] is None


def test_a_real_red_on_main_is_still_reported_beside_the_ceiling_hold():
    gh = FakeGitHub(
        [run(C, conclusion="failure", id=4, at=NOW - timedelta(minutes=20)), run(C, conclusion="failure", id=9)]
    )
    gh.ceiling_ids = {9}
    red = plan(gh)
    assert red["action"] == "wait" and red["why"].endswith(CEILING_HOLD)
    assert rt.problems(red) == ["Candidate v0.7.501 at %s ended failure: https://github.example/run/4" % C[:12]]


def test_only_a_run_the_ceiling_stopped_on_this_utc_day_is_a_stop():
    today, earlier = run(C, conclusion="failure", id=9), run(C, conclusion="failure", id=8, at=NOW - timedelta(days=1))
    gh = FakeGitHub([today, earlier])
    gh.ceiling_ids = {8, 9}
    assert [item["id"] for item in rt.ceiling_stops(gh, [today, earlier], NOW)] == [9]


def test_the_ceiling_never_reads_an_incremental_runs_jobs():
    # ci.yml's ceiling counts and stops full validations only; reading each red incremental's jobs cost the train about
    # 30 seconds a step.
    incremental = dict(run(C, conclusion="failure", id=9), display_title=rt.title(C, "v0.7.501", "v0.7.500", B))
    gh = FakeGitHub([incremental])
    read = []
    gh.ceiling_stopped = lambda item: read.append(item["id"]) or True
    assert rt.ceiling_stops(gh, [incremental], NOW) == [] and read == []


def test_the_ceiling_job_counts_as_a_stop_only_on_its_own_message(monkeypatch):
    gh = rt.GitHub("ticoteam/tico", "token")
    jobs = [{"id": 5, "name": "ceiling", "conclusion": "failure"}]
    monkeypatch.setattr(gh, "pages", lambda path, key=None, limit=10: jobs)
    monkeypatch.setattr(gh, "job_log", lambda job_id: "##[error]10 full runs today; ceiling reached")
    assert gh.ceiling_stopped({"id": 9})
    monkeypatch.setattr(gh, "job_log", lambda job_id: "##[error]gh api: HTTP 502")
    assert not gh.ceiling_stopped({"id": 9})
    jobs[0]["conclusion"] = "skipped"
    assert not gh.ceiling_stopped({"id": 9})

    def fail_502(path, key=None, limit=10):
        raise rt.Fail("GitHub GET actions/runs/9/jobs: 502 Server Error")

    monkeypatch.setattr(gh, "pages", fail_502)
    assert not gh.ceiling_stopped({"id": 9})


@pytest.mark.parametrize("cap_reached", [True, False])
def test_train_classifies_a_ceiling_failure_when_gh_guards_the_job_log(monkeypatch, cap_reached):
    cut = pt(2026, 11, 5, 15, 5)
    validation = run(C, id=9, conclusion="failure", at=cut)
    gh = FakeGitHub([validation])
    github = rt.GitHub("acme/tico", "token")
    monkeypatch.setattr(
        github, "pages", lambda *args, **kwargs: [{"id": 5, "name": "ceiling", "conclusion": "failure"}]
    )
    monkeypatch.setattr(gh, "ceiling_stopped", github.ceiling_stopped)
    # Actions prints the shell source too, even on a failure before the cap check.
    log = (
        '\x1b[36;1mif [ "$count" -ge "$CAP" ]; then echo "::error::$CAP full runs today; ceiling reached"; exit 1; fi'
        "\x1b[0m\n"
    )
    if cap_reached:
        log += "2026-11-05T23:05:00Z ##[error]10 full runs today; ceiling reached\n"
    else:
        log += "2026-11-05T23:05:00Z gh: HTTP 502\n"

    def read_log(argv, **kwargs):
        assert argv[:3] == ["gh", "api", "repos/acme/tico/actions/jobs/5/logs"]
        assert kwargs["capture_output"]
        if "--allow-escape-sequences" in argv:
            return SimpleNamespace(returncode=0, stdout=log, stderr="")
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="the response contains terminal escape sequences; pass --allow-escape-sequences to output it anyway",
        )

    monkeypatch.setattr(rt, "run_gh", read_log)
    finished = {"conclusion": "failure", "title": validation["display_title"], "url": validation["html_url"]}
    before_reset = rt.plan_step(gh, cut + timedelta(minutes=5), finished=finished)
    after_reset = rt.plan_step(gh, pt(2026, 11, 5, 17, 0), finished=finished)

    if cap_reached:
        assert (before_reset["action"], before_reset["why"], rt.problems(before_reset)) == ("wait", CEILING_HOLD, [])
        assert (after_reset["action"], after_reset["mode"], rt.problems(after_reset)) == ("dispatch", "full", [])
    else:
        for picked in (before_reset, after_reset):
            assert picked["action"] == "wait" and "cut window 15:00 PST already ran" in picked["why"]
            assert rt.problems(picked) == [
                "Candidate v0.7.501 at %s ended failure: %s" % (C[:12], validation["html_url"])
            ]


def test_job_log_reads_as_empty_when_the_escape_sequence_retry_times_out(monkeypatch):
    """A hung second read is an unreadable log, not a crash in planning."""
    github = rt.GitHub("acme/tico", "token")

    def read_log(argv, **kwargs):
        if "--allow-escape-sequences" in argv:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="the response contains terminal escape sequences; pass --allow-escape-sequences to output it anyway",
        )

    monkeypatch.setattr(rt, "run_gh", read_log)
    assert github.job_log(5) == ""


class FakeCheckout:
    """The checkout's answers: the tokens a range selects (None when its diff cannot be read) and the plan it makes."""

    def __init__(self, since=None, plan=None):
        self.since_, self.plan_text = since, plan
        self.calls = []
        self.previous_changed = None  # the flag the last plan was asked for

    def tokens_since(self, base, head):
        self.calls.append(("tokens_since", base, head))
        return self.since_

    def plan(self, base, head, carried, previous_changed=False):
        self.calls.append(("plan", base, head, set(carried)))
        if self.plan_text is None:
            raise RuntimeError("the anchor is not in the checkout")
        self.previous_changed = previous_changed
        return self.plan_text


PLAN_TEXT = '{"jobs":[{"name":"python-1","part":"python","files":["backend/tests/test_b.py"]}]}'


def out(sha, **fields):
    """A validation of the release that is out (v0.7.500, from v0.7.499). A green validation of the next release ships
    at once, so the green anchors the next candidates build on are the release's that went out before them."""
    return run(sha, "v0.7.500", "v0.7.499", **fields)


def red_then_anchor(anchor_at=MORNING - timedelta(hours=1), red_at=NOW - timedelta(hours=1)):
    """main is A <- B <- C <- D and D is the head. B was green earlier, as the release now out (the anchor); C went red
    after it. Newest first, as GitHub lists them."""
    gh = FakeGitHub([run(C, id=3, conclusion="failure", at=red_at), out(B, id=2, at=anchor_at)], head=D)
    gh.order = [A, B, C, D]
    return gh


def test_plan_step_early_return_order_and_ceiling_precheck_and_full_dispatch():
    # 1. busy beats everything else (including manual runs).
    busy_gh = FakeGitHub([run(C, status="in_progress", conclusion=None, at=MORNING + timedelta(minutes=5))])
    assert rt.plan_step(busy_gh, NOW)["why"].startswith("waiting for")
    assert rt.plan_step(busy_gh, NOW, manual=True)["why"].startswith("waiting for")

    # 2. window already cut beats head_failed and ceiling precheck.
    in_window = FakeGitHub(
        [
            run(B, id=2, at=MORNING + timedelta(minutes=5), version="v0.7.500", previous="v0.7.499"),
            run(C, id=1, conclusion="failure", at=MORNING - timedelta(hours=1)),
        ]
    )
    picked = rt.plan_step(in_window, NOW)
    assert picked["action"] == "wait" and "cut window" in picked["why"]

    # 3. head_failed from a prior window waits; a ceiling-stopped run from yesterday UTC is checked once on that
    #    head_failed run only and does not block today's fresh window.
    yesterday = NOW - timedelta(days=1)
    gh = FakeGitHub(
        [
            run(C, id=10, conclusion="failure", at=yesterday),
            run(B, id=9, conclusion="failure", at=yesterday - timedelta(hours=1)),
        ]
    )
    checked = []
    gh.ceiling_ids = {10}
    gh.ceiling_stopped = lambda item: checked.append(item["id"]) or (item["id"] in gh.ceiling_ids)
    picked = rt.plan_step(gh, NOW)
    assert checked == [10], "ceiling_stopped must only be called on the single head_failed run"
    assert (picked["action"], picked["mode"], picked["anchor"], picked["carried"]) == ("dispatch", "full", None, None)

    # 4. ceiling pre-check: >= 19 non-incremental runs today UTC holds automatic cuts; 18 allows; manual still dispatches.
    prior_today = NOW.replace(hour=1, minute=0)  # same UTC day, before 07:00 PT (15:00 UTC)
    under_runs = [out(B, id=i, at=prior_today + timedelta(minutes=i)) for i in range(1, rt.DAILY_FULL_PRECHECK)]
    # An incremental run today does not count toward the full-run pre-check.
    inc = dict(
        out(B, id=99, at=prior_today + timedelta(minutes=20)), display_title=rt.title(B, "v0.7.500", "v0.7.499", A)
    )
    assert rt.plan_step(FakeGitHub([*under_runs, inc]), NOW)["action"] == "dispatch"
    at_runs = [*under_runs, out(B, id=rt.DAILY_FULL_PRECHECK, at=prior_today + timedelta(minutes=30))]
    held = rt.plan_step(FakeGitHub(at_runs), NOW)
    assert held["action"] == "wait" and "pre-check" in held["why"]
    forced = rt.plan_step(FakeGitHub(at_runs), NOW, manual=True)
    assert (forced["action"], forced["mode"], forced["anchor"], forced["carried"]) == ("dispatch", "full", None, None)

    # 5. Fresh window dispatches mode="full" without ever calling failed_tokens or cut_short.
    gh = red_then_anchor()
    gh.failed_tokens = lambda run_id: pytest.fail("plan_step should not read failed_tokens")
    gh.cut_short = lambda run_id: pytest.fail("plan_step should not read cut_short")
    picked = rt.plan_step(gh, NOW, checkout=FakeCheckout(since=set(), plan=None))
    assert (picked["action"], picked["mode"], picked["anchor"], picked["carried"]) == ("dispatch", "full", None, None)


def test_a_cut_short_run_names_the_parts_that_failed_not_the_ones_fail_fast_cancelled(monkeypatch):
    gh = rt.GitHub("ticoteam/tico", "token")
    jobs = [
        {"id": 1, "name": "python-3", "conclusion": "failure"},
        {"id": 2, "name": "python-4", "conclusion": "cancelled"},
        {"id": 3, "name": "contracts-1", "conclusion": "cancelled"},
        {"id": 4, "name": "release-check", "conclusion": "failure"},
        {"id": 5, "name": "python-5", "conclusion": "success"},
    ]
    reads = []
    monkeypatch.setattr(gh, "pages", lambda path, key=None, limit=10: reads.append(path) or jobs)
    logs = {1: "FAILED backend/tests/test_a.py::test_x - AssertionError", 2: "", 3: ""}
    monkeypatch.setattr(gh, "job_log", lambda job_id: logs[job_id])
    assert gh.failed_tokens(9) == {"backend/tests/test_a.py"} and gh.cut_short(9)
    assert len(reads) == 1, "a run's jobs are read once"
    # A run cancelled from outside (every part cancelled) is not cut short: it names nothing, as before.
    for entry in jobs:
        entry["conclusion"] = "cancelled" if entry["id"] in (1, 2) else "success"
    assert gh.failed_tokens(10) is None and not gh.cut_short(10)
    # A red run that ran every part is complete.
    jobs[0]["conclusion"], jobs[1]["conclusion"] = "failure", "success"
    assert gh.failed_tokens(11) == {"backend/tests/test_a.py"} and not gh.cut_short(11)
    # A part that ran into its 45-minute timeout is cancelled too, but it hung: a failure nobody can name, whatever
    # failed beside it, and the run is not cut short by it.
    jobs[1].update(conclusion="cancelled", started_at="2026-11-18T08:00:00Z", completed_at="2026-11-18T08:45:03Z")
    assert gh.failed_tokens(12) is None and not gh.cut_short(12)


SPOT = "AWS interrupted the EC2 Spot instance running this job. RunsOn can retry it after the workflow run finishes."
SPOT_CAUSES = [("product", "Spot interrupted", SPOT)]


def spot_red(attempt=1):
    """C (main's head) validated incrementally on B, red at the given attempt because AWS took its product VM."""
    gh = FakeGitHub([dict(run(C, conclusion="failure", id=7, anchor=B), run_attempt=attempt), out(B, id=2, at=MORNING)])
    gh.failed, gh.infra = {7: {"product"}}, {7: SPOT_CAUSES}
    finished = {"conclusion": "failure", "title": rt.title(C, "v0.7.501", "v0.7.500", B), "url": run_url(7)}
    return gh, finished


def run_url(number):
    return "https://github.example/run/%d" % number


def test_a_red_only_its_infrastructure_failed_runs_its_failed_jobs_again_once_whatever_its_diff_selects():
    # v0.6.89: the train waited for a commit selecting "product" after AWS took the product part's Spot VM.
    gh, finished = spot_red()
    picked = rt.plan_step(gh, NOW, finished, checkout=FakeCheckout(since=set()), rerun_infrastructure=True)
    assert picked["action"] == "rerun" and picked["rerun"]["id"] == 7
    assert "failed on its infrastructure" in picked["why"]
    assert rt.problems(picked)[1] == (
        'Infrastructure rerun: %s (v0.7.501) failed on product: Spot interrupted ("%s"); its failed jobs run again once'
        % (run_url(7), SPOT)
    )
    # Its second attempt is not run again, whatever stopped it: the red waits as any red does.
    gh, finished = spot_red(attempt=2)
    picked = rt.plan_step(gh, NOW, finished, checkout=FakeCheckout(since=set()), rerun_infrastructure=True)
    assert picked["action"] == "wait" and gh.reran == []
    # Nor is a red the rule cannot call infrastructure (a test failed), nor one read again by a later event or the
    # guard (no finished run, or no annotations to read).
    gh, finished = spot_red()
    gh.infra = {7: None}
    assert (
        rt.plan_step(gh, NOW, finished, checkout=FakeCheckout(since=set()), rerun_infrastructure=True)["action"]
        == "wait"
    )
    gh, finished = spot_red()
    assert rt.plan_step(gh, NOW, checkout=FakeCheckout(since=set()), rerun_infrastructure=True)["action"] == "wait"
    assert rt.plan_step(gh, NOW, finished, checkout=FakeCheckout(since=set()))["action"] == "wait"


def test_the_train_job_runs_the_failed_jobs_again_and_records_the_case_on_the_issue(installs, tmp_path, monkeypatch):
    gh, finished = spot_red()
    gh = publishes(gh)
    monkeypatch.setattr(rt.increment, "Checkout", lambda root: FakeCheckout(since=set()))
    handed = dict(ENV, GITHUB_EVENT_NAME="workflow_dispatch", VALIDATION_RUN="7")
    # The guard cannot read annotations, but the new red is unreported, so the train job runs and decides.
    assert guard(gh, handed, tmp_path, monkeypatch)["go"] == "true" and gh.reran == []
    assert rt.cmd_step(gh, handed, NOW) == 1
    assert gh.reran == [7] and gh.dispatched == [] and gh.tagged == []
    body = gh.created[0]["body"]
    assert "Candidate v0.7.501 at %s ended failure" % C[:12] in body and "Infrastructure rerun: %s" % run_url(7) in body


def test_infrastructure_is_read_from_the_annotations_of_the_parts_that_failed(monkeypatch):
    gh = rt.GitHub("ticoteam/tico", "token")
    jobs = [
        {"id": 1, "name": "product", "conclusion": "failure"},
        {"id": 2, "name": "contracts-1", "conclusion": "cancelled"},  # fail fast's: not read
        {"id": 3, "name": "release-check", "conclusion": "failure"},
    ]
    notes = {1: [{"message": "Process completed with exit code 137."}, {"message": SPOT}]}
    reads = []

    def pages(path, key=None, limit=10):
        reads.append(path)
        return jobs if "/jobs" in path else notes[int(path.split("/")[1])]

    monkeypatch.setattr(gh, "pages", pages)
    receipts = {"product": {"gate_state": "running"}}
    asked = []
    monkeypatch.setattr(gh, "gate_receipt", lambda run_id, name: asked.append((run_id, name)) or receipts.get(name))
    assert gh.infrastructure_red(44490064278) == SPOT_CAUSES
    assert reads == ["actions/runs/44490064278/jobs?per_page=100", "check-runs/1/annotations?per_page=50"]
    assert asked == [(44490064278, "product")]
    # The same annotations on a gate that finished with a failing exit are a test failure the runner was lost after.
    gh.__dict__.pop("_failed_parts")
    receipts["product"] = {"gate_state": "finished", "gate_exit": 1}
    assert gh.infrastructure_red(44490064278) is None


def test_a_gate_receipt_is_read_from_its_report_artifact(monkeypatch):
    def archive(**files):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as handle:
            for name, text in files.items():
                handle.writestr(name.replace("_", "."), text)
        return buffer.getvalue()

    assert rt.receipt_from_zip(archive(run_json='{"gate_state": "running"}')) == {"gate_state": "running"}
    assert rt.receipt_from_zip(archive(prepare_json="{}")) == {}  # the gate never started
    assert rt.receipt_from_zip(b"not a zip") is None and rt.receipt_from_zip(archive(run_json="[1]")) is None
    gh = rt.GitHub("ticoteam/tico", "token")
    listed = {"artifacts": [{"id": 5, "name": "release-validation-9-1-product", "expired": False}]}
    monkeypatch.setattr(gh, "get", lambda path: listed)
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=archive(run_json='{"gate_state": "finished", "gate_exit": 1}'))

    monkeypatch.setattr(rt.subprocess, "run", fake_run)
    assert gh.gate_receipt(9, "product") == {"gate_state": "finished", "gate_exit": 1}
    assert calls[0][:3] == ["gh", "api", "repos/ticoteam/tico/actions/artifacts/5/zip"]
    listed["artifacts"] = []  # no report (expired, or the machine went before the upload): unreadable
    assert gh.gate_receipt(9, "product") is None


def test_a_manual_run_dispatches_full_even_when_current_window_ran_or_head_failed():
    gh = FakeGitHub([run(C, id=3, conclusion="cancelled", at=MORNING + timedelta(minutes=5))], head=D)
    gh.order = [A, B, C, D]
    assert rt.plan_step(gh, NOW)["action"] == "wait"
    forced = rt.plan_step(gh, NOW, manual=True)
    assert (forced["action"], forced["mode"], forced["anchor"], forced["carried"]) == ("dispatch", "full", None, None)


def test_a_ceiling_stopped_run_across_utc_midnight_does_not_consume_the_15pm_pt_window():
    # 15:05 PST on Nov 5 is 23:05 UTC (Nov 5); 17:00 PST on Nov 5 is 01:00 UTC (Nov 6). Yesterday's UTC ceiling stop
    # inside the 15:00 PT window must not block the fresh UTC day's cut in that window.
    stopped_yesterday_utc = run(B, id=11, conclusion="failure", at=pt(2026, 11, 5, 15, 5))
    gh = FakeGitHub([stopped_yesterday_utc])
    gh.ceiling_ids = {11}
    picked = rt.plan_step(gh, pt(2026, 11, 5, 17, 0))
    assert (picked["action"], picked["mode"]) == ("dispatch", "full")


def test_an_incremental_validation_names_its_anchor_and_plan_and_a_full_one_names_neither():
    gh = FakeGitHub()
    rt.dispatch_candidate(gh, C, "v0.7.501", "v0.7.500", timeout=0)
    rt.dispatch_candidate(
        gh,
        C,
        "v0.7.501",
        "v0.7.500",
        timeout=0,
        anchor=B,
        carried={"backend/tests/test_b.py"},
        anchor_previous="v0.7.499",
    )
    assert gh.dispatched[0][2] == {"candidate_sha": C, "previous_release": "v0.7.500", "version": "v0.7.501"}
    assert gh.dispatched[1][2] == {
        "candidate_sha": C,
        "previous_release": "v0.7.500",
        "version": "v0.7.501",
        "anchor": B,
        "carried": '["backend/tests/test_b.py"]',
        "anchor_previous": "v0.7.499",
    }
    assert any("(incremental on %s)" % B in line for line in rt.LOG)


def test_an_incremental_title_keeps_the_prefix_release_yml_finds_and_names_its_anchor():
    text = rt.title(C, "v0.7.501", "v0.7.500", anchor=B)
    assert text == "Validate %s as v0.7.501 from v0.7.500 (incremental on %s)" % (C, B)
    assert text.startswith("Validate %s as v0.7.501 from " % C)
    assert rt.parse_title(text) == (C, "v0.7.501", "v0.7.500")
    assert rt.parse_anchor(text) == B
    assert rt.parse_anchor(rt.title(C, "v0.7.501", "v0.7.500")) is None


def test_validation_records_say_which_runs_are_incremental_and_only_full_green_ones_anchor():
    full = rt.validation_record(run(B, id=2))
    incremental = rt.validation_record(dict(run(C, id=3), display_title=rt.title(C, "v0.7.501", "v0.7.500", anchor=B)))
    assert (full["incremental"], full["sha"], full["id"]) == (False, B, 2)
    assert (incremental["incremental"], incremental["sha"], incremental["id"]) == (True, C, 3)
    assert full["previous"] == incremental["previous"] == "v0.7.500"


# ---- the guard ----


def guard(gh, env, tmp_path, monkeypatch, now=NOW):
    out = tmp_path / "out"
    out.write_text("")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    rt.cmd_guard(gh, env, now)
    return dict(line.split("=", 1) for line in out.read_text().split())


def test_guard_runs_the_train_job_only_when_it_has_work(tmp_path, monkeypatch):
    on = {"RELEASE_TRAINS": "on"}
    push = dict(on, GITHUB_EVENT_NAME="push")
    backstop = dict(on, GITHUB_EVENT_NAME="schedule", SCHEDULE=rt.BACKSTOP_CRON)
    # Main moved past the newest release: a push and the backstop both run the job, at any hour.
    for now in (NOW, pt(2026, 11, 6, 2, 0)):
        assert guard(FakeGitHub(), push, tmp_path, monkeypatch, now=now) == {"go": "true"}
        assert guard(FakeGitHub(), backstop, tmp_path, monkeypatch, now=now) == {"go": "true"}
    # Nothing new on main: the backstop idles.
    assert guard(FakeGitHub(head=A), backstop, tmp_path, monkeypatch) == {"go": "false"}
    busy = FakeGitHub([run(C, status="in_progress", conclusion=None)])
    assert guard(busy, push, tmp_path, monkeypatch)["go"] == "false"
    red = {
        "GITHUB_EVENT_NAME": "workflow_run",
        "RUN_EVENT": "workflow_dispatch",
        "RUN_CONCLUSION": "failure",
        "RUN_TITLE": rt.title(C, "v0.7.501", "v0.7.500"),
        "RUN_URL": "u",
    }
    assert guard(FakeGitHub([run(C, conclusion="failure")]), dict(on, **red), tmp_path, monkeypatch)["go"] == "true"


def test_the_backstop_runs_the_job_for_an_approved_release_that_stable_does_not_run_yet(tmp_path, monkeypatch):
    backstop = {
        "RELEASE_TRAINS": "on",
        "RELEASE_NEEDS_PERSON": "on",
        "GITHUB_EVENT_NAME": "schedule",
        "SCHEDULE": rt.BACKSTOP_CRON,
    }

    def idle():  # main has not moved: nothing to ship, only the approval can call the job
        return FakeGitHub([run(C)], head=A)

    assert guard(idle(), backstop, tmp_path, monkeypatch) == {"go": "false"}, "no approval record"
    labelled = idle()
    approval_for(labelled, "v0.7.500", approved_by="mallory")  # approved by someone without write access
    assert guard(labelled, backstop, tmp_path, monkeypatch) == {"go": "false"}
    approved = idle()
    approval_for(approved, "v0.7.500", approved_by="chris")
    assert guard(approved, backstop, tmp_path, monkeypatch) == {"go": "true"}
    held = idle()
    approval_for(held, "v0.7.500", approved_by="chris", held=True)
    assert guard(held, backstop, tmp_path, monkeypatch) == {"go": "false"}
    # With RELEASE_NEEDS_PERSON off (or unset), a release with complete notes is approved automatically, High risk too.
    auto = {key: value for key, value in backstop.items() if key != "RELEASE_NEEDS_PERSON"}
    assert guard(labelled, auto, tmp_path, monkeypatch) == {"go": "true"}
    risky = idle()
    approval_for(risky, "v0.7.500", body=HIGH_RISK_NOTES)
    assert guard(risky, auto, tmp_path, monkeypatch) == {"go": "true"}
    cut = idle()
    approval_for(cut, "v0.7.500", body="notes\n" + rt.release_notes.CUT_SHORT)
    assert guard(cut, auto, tmp_path, monkeypatch) == {"go": "false"}
    # While RELEASE_HOLD or a release-blocker holds stable, an approved release does not run the job.
    assert guard(labelled, dict(auto, RELEASE_HOLD="billing fix first"), tmp_path, monkeypatch) == {"go": "false"}
    labelled.blockers = [{"number": 7, "title": "Tasks vanish"}]
    assert guard(labelled, auto, tmp_path, monkeypatch) == {"go": "false"}
    # Every event (push, handover, workflow_run, schedule) checks pending_approval and lagging_latest when go is false.
    for event in (
        {"GITHUB_EVENT_NAME": "push"},
        {"GITHUB_EVENT_NAME": "workflow_dispatch", "VALIDATION_RUN": "1"},
        {"GITHUB_EVENT_NAME": "workflow_run", "RUN_EVENT": "workflow_dispatch"},
    ):
        assert guard(approved, dict(event, RELEASE_TRAINS="on", RELEASE_NEEDS_PERSON="on"), tmp_path, monkeypatch) == {
            "go": "true"
        }


def test_guard_reports_a_red_head_from_any_event_once(installs, tmp_path, monkeypatch):
    gh = FakeGitHub([run(C, conclusion="cancelled", id=4)])
    for event in ({"GITHUB_EVENT_NAME": "push"}, {"GITHUB_EVENT_NAME": "schedule", "SCHEDULE": rt.BACKSTOP_CRON}):
        assert guard(gh, dict(event, RELEASE_TRAINS="on"), tmp_path, monkeypatch)["go"] == "true"
    assert rt.cmd_step(gh, dict(ENV, GITHUB_EVENT_NAME="push"), NOW) == 1
    assert len(gh.created) == 1 and "ended cancelled" in gh.created[0]["body"]
    # Reported: the next push and the backstop stay quiet, and a train job that runs anyway does not post it again.
    assert guard(gh, {"GITHUB_EVENT_NAME": "push", "RELEASE_TRAINS": "on"}, tmp_path, monkeypatch)["go"] == "false"
    rt.cmd_step(gh, dict(ENV, GITHUB_EVENT_NAME="push"), NOW)
    assert len(gh.created) == 1 and gh.comments == []


def test_a_validation_ci_hands_over_counts_as_a_finished_run_not_a_manual_one(tmp_path, monkeypatch):
    # ci.yml's last job dispatches the train with its own run id: a run the train started with GITHUB_TOKEN never fires
    # workflow_run, so without it a green candidate waited for the next push or a backstop GitHub often drops.
    handed = {"GITHUB_EVENT_NAME": "workflow_dispatch", "VALIDATION_RUN": "1"}
    assert not rt.manual_run(handed) and rt.manual_run({"GITHUB_EVENT_NAME": "workflow_dispatch"})
    # The switch applies to it as to any finished run; with the train on, a green candidate runs the job.
    assert guard(FakeGitHub([run(C)]), handed, tmp_path, monkeypatch)["go"] == "false"
    on = dict(handed, RELEASE_TRAINS="on")
    assert guard(FakeGitHub([run(C)]), on, tmp_path, monkeypatch)["go"] == "true"
    # A red one is read from GitHub and reported like a workflow_run's.
    gh = FakeGitHub([run(C, conclusion="failure")])
    assert rt.event_run(on, gh) == {
        "conclusion": "failure",
        "title": rt.title(C, "v0.7.501", "v0.7.500"),
        "url": "https://github.example/run/1",
    }
    assert rt.plan_step(gh, NOW, rt.event_run(on, gh))["red"]["sha"] == C
    # Not finished yet (train.yml waits for it, so only if that wait was skipped): no finished run to report.
    assert rt.event_run(on, FakeGitHub([run(C, status="in_progress", conclusion=None)])) is None


def test_guard_respects_the_switch_and_a_running_hotfix(tmp_path, monkeypatch):
    for event in ("schedule", "push", "workflow_run"):
        assert guard(FakeGitHub(), {"GITHUB_EVENT_NAME": event}, tmp_path, monkeypatch)["go"] == "false"
    assert guard(FakeGitHub(), {"GITHUB_EVENT_NAME": "workflow_dispatch"}, tmp_path, monkeypatch)["go"] == "true"
    gh = FakeGitHub()
    gh.others["hotfix.yml"] = [{"status": "pending", "html_url": "hotfix"}]
    # Entering the lane now would cancel the hotfix waiting there.
    assert guard(gh, {"GITHUB_EVENT_NAME": "workflow_dispatch"}, tmp_path, monkeypatch)["go"] == "false"


# ---- installs, through the update key's routes only ----


@pytest.fixture
def installs(monkeypatch):
    """Two fake installs answering GET/POST /api/v2/system/update; an update finishes healthy at once."""
    state = {
        "canary": {
            "state": "healthy",
            "running": "0.7.500",
            "to": "0.7.500",
            "history": [{"version": "0.7.500", "since": (NOW - timedelta(hours=5)).isoformat()}],
        },
        "stable": {
            "state": "healthy",
            "running": "0.7.499",
            "to": "0.7.499",
            "history": [{"version": "0.7.499", "since": (NOW - timedelta(days=1)).isoformat()}],
        },
        "updated": [],
        "paths": [],
        "outcome": "healthy",
        "down": set(),
        "misses": {},  # install -> how many more of its reads go unanswered (502) before it answers again
        "refused": {},  # install -> the (code, body) every read of its update status answers instead
        "after_update": {},  # install -> (its update request's answer, the answer every read after it gets)
    }

    def call(target, method, path, body=None, key=True):
        name = target["name"]
        state["paths"].append((name, method, path, key))
        if name in state["down"]:
            return 0, {"error": "URLError"}
        if method == "GET" and state["misses"].get(name):
            state["misses"][name] -= 1
            return 502, {}
        if method == "GET" and name in state["refused"]:
            return state["refused"][name]
        if (method, path) == ("POST", rt.UPDATE_PATH) and name in state["after_update"]:
            state["updated"].append((name, body["version"]))
            answer, state["refused"][name] = state["after_update"][name]
            return answer
        if (method, path) == ("POST", rt.UPDATE_PATH):
            version = body["version"]
            state["updated"].append((name, version))
            ok = state["outcome"] == "healthy"
            state[name] = dict(
                state[name],
                to=version,
                state=state["outcome"],
                running=version if ok else state[name]["running"],
                history=state[name]["history"] + ([{"version": version, "since": NOW.isoformat()}] if ok else []),
            )
            return 200, {"state": "pulling", "to": version, "running": state[name]["running"]}
        return 200, dict(state[name])

    monkeypatch.setattr(rt.rollout, "call", call)
    return state


def test_updates_use_only_the_update_key_routes(installs):
    rt.update_install(rt.install("CANARY", ENV), "v0.7.501")
    assert installs["updated"] == [("canary", "0.7.501")]
    assert {path for _, _, path, _ in installs["paths"]} <= {rt.UPDATE_PATH, rt.UPDATE_PATH + "/check"}
    assert all(key for *_, key in installs["paths"])


def test_the_train_never_updates_from_or_to_a_release_before_v0_6_0(installs):
    for version in ("v0.5.216", "v0.6.0-rc.1", "main"):
        with pytest.raises(rt.Fail, match="not updated to"):
            rt.update_install(rt.install("CANARY", ENV), version)
    installs["stable"]["running"] = "0.5.216"
    with pytest.raises(rt.Fail, match="older than v0.6.450"):
        rt.update_install(rt.install("STABLE", ENV), "v0.7.501")
    assert installs["updated"] == []
    rt.update_install(rt.install("CANARY", ENV), "v0.6.559-rc.1")  # a prerelease above the floor is fine
    assert installs["updated"] == [("canary", "0.6.559-rc.1")]


def test_a_rolled_back_or_unreadable_update_fails(installs):
    installs["outcome"] = "rolled_back"
    with pytest.raises(rt.Fail, match="rolled_back"):
        rt.update_install(rt.install("CANARY", ENV), "v0.7.501")
    installs["down"].add("stable")
    with pytest.raises(rt.Fail, match="cannot be read"):
        rt.update_install(rt.install("STABLE", ENV), "v0.7.501")


def test_a_status_read_that_goes_unanswered_is_read_again_before_the_step_fails(installs, monkeypatch):
    # Nov 18: single reads of stable went unanswered about one train step in two while it was up; each failed the step.
    stable = rt.install("STABLE", ENV)
    installs["misses"]["stable"] = rt.READ_TRIES - 1
    assert rt.running(stable) == "0.7.499"
    installs["misses"]["stable"] = rt.READ_TRIES
    with pytest.raises(rt.Fail, match=r"stable: its update status cannot be read \(.*HTTP 502, 3 tries\)"):
        rt.running(stable)
    installs["down"].add("stable")
    with pytest.raises(rt.Fail, match="no answer"):
        rt.running(stable)
    # Promotion holds, naming why, rather than reading stable once.
    installs["canary"].update(running="0.7.500")
    with pytest.raises(rt.Fail, match="promote: holding, stable: its update status cannot be read"):
        rt.promote(FakeGitHub([]), ENV)


def cloud_lock(code="locked", reason="unpaid"):
    """The body an install's request gate answers with 402 while its Tico Cloud company is locked (backend/cloud_access.py)."""
    cloud = {"access": "locked", "reason": reason, "plan": "team", "billing_url": "https://pay.example/acme-secret"}
    return 402, {"error": {"code": code, "detail": "Pay to continue", "retryable": False, "cloud": cloud}}


def test_a_cloud_lock_names_the_install_its_reason_and_what_it_stopped(installs):
    # Nov 25 (canary) and later (stable): the train said only HTTP 402 and dropped the answer that said why.
    installs["refused"]["stable"] = cloud_lock(reason="unpaid")
    with pytest.raises(rt.Fail) as held:
        rt.promote(FakeGitHub([]), ENV)
    assert re.search(
        r"promote: holding, stable: .*HTTP 402, Tico Cloud lock \(locked, reason unpaid\)", str(held.value)
    )
    installs["refused"]["canary"] = cloud_lock(reason="out_of_credit")
    with pytest.raises(rt.Fail) as blocked:
        rt.update_install(rt.install("CANARY", ENV), "v0.7.501")
    assert re.search(
        r"canary: rollout to v0\.7\.501 not started: .*HTTP 402, Tico Cloud lock \(locked, reason out_of_credit\)",
        str(blocked.value),
    )
    assert installs["updated"] == []
    # Only the allowlisted words: never the billing link or any other text of the answer.
    assert "pay.example" not in str(held.value) + str(blocked.value)


@pytest.mark.parametrize(
    "answer, said",
    [
        ((402, {}), "HTTP 402, not a recognized Tico Cloud lock"),  # not JSON (rollout.call answers {})
        ((402, {"error": {"code": "<b>gone</b>", "cloud": {"reason": "unpaid"}}}), "not a recognized Tico Cloud lock"),
        ((402, {"error": "locked"}), "not a recognized Tico Cloud lock"),
        (cloud_lock(reason="<b>ransom</b>"), "Tico Cloud lock (locked, reason not recognized)"),
        (cloud_lock(reason=None), "Tico Cloud lock (locked, no reason given)"),
        ((403, cloud_lock()[1]), "HTTP 403, 3 tries"),  # a lock body on any other code is not read
    ],
)
def test_an_unrecognized_402_answer_falls_back_to_a_generic_line(installs, answer, said):
    installs["refused"]["stable"] = answer
    with pytest.raises(rt.Fail) as failed:
        rt.running(rt.install("STABLE", ENV))
    assert said in str(failed.value)
    assert "<b>" not in str(failed.value) and "pay.example" not in str(failed.value)


def test_a_published_candidate_the_locked_canary_did_not_take_says_so(installs, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    gh = publishes(FakeGitHub([run(C)]))
    installs["refused"]["canary"] = cloud_lock()
    assert rt.cmd_step(gh, ENV, NOW) == 1
    assert gh.tagged == [("v0.7.501", C)] and installs["updated"] == []
    body = filed(gh)[-1]["body"]
    assert "FAILED promote: promote: holding, canary: " in body
    assert re.search(
        r"FAILED ship: v0\.7\.501 is published but not deployed: canary: rollout to v0\.7\.501 not started: .*"
        r"Tico Cloud lock \(locked, reason unpaid\)",
        body,
    )
    # The catch-up of latest reads stable: locked too, it says why latest was not checked rather than nothing.
    installs["refused"]["stable"] = cloud_lock(reason="out_of_credit")
    rt.LOG.clear()
    rt.catch_up_latest(gh, ENV)
    assert rt.LOG == [
        "Latest: not checked, stable's update status cannot be read (HTTP 402, Tico Cloud lock (locked, reason "
        "out_of_credit))"
    ]


@pytest.mark.parametrize(
    "answer",
    [
        # The update request's answer was lost: the updater may have started it.
        ((0, {"error": "URLError"}), (200, {"state": "healthy", "running": "0.7.500", "to": "0.7.500"})),
        # The updater took it, then every status read is refused until the wait ends.
        ((200, {"state": "pulling", "to": "0.7.501", "running": "0.7.500"}), cloud_lock()),
    ],
)
def test_a_candidate_whose_update_was_sent_is_unconfirmed_not_undeployed(installs, tmp_path, monkeypatch, answer):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    clock = iter(range(0, 10 * rt.UPDATE_WAIT, rt.POLL))
    monkeypatch.setattr(rt, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda seconds: None))
    gh = publishes(FakeGitHub([run(C)]))
    installs["after_update"]["canary"] = answer
    assert rt.cmd_step(gh, ENV, NOW) == 1
    assert ("canary", "0.7.501") in installs["updated"]
    body = filed(gh)[-1]["body"]
    assert "FAILED ship: v0.7.501 is published; its deployment is unconfirmed: canary " in body
    assert "not deployed" not in body


def test_an_update_refused_with_a_cloud_lock_is_not_deployed_and_names_only_the_reason(installs):
    installs["after_update"]["canary"] = (cloud_lock(), cloud_lock())
    with pytest.raises(rt.Fail) as refused:
        rt.update_install(rt.install("CANARY", ENV), "v0.7.501")
    assert refused.value.unsent and "Tico Cloud lock (locked, reason unpaid)" in str(refused.value)
    assert "pay.example" not in str(refused.value)


def test_a_near_instant_failure_is_judged_at_once(monkeypatch):
    polls = []
    answers = iter(
        [
            {"state": "healthy", "running": "0.7.500", "to": "0.7.500", "message": ""},
            {"state": "failed", "running": "0.7.500", "to": "0.7.501", "message": "pull: manifest unknown"},
        ]
    )

    def call(target, method, path, body=None):
        if method == "POST":
            return 200, {"ok": True}
        polls.append(path)
        return 200, next(answers)

    monkeypatch.setattr(rt.rollout, "call", call)
    with pytest.raises(rt.Fail, match="manifest unknown"):
        rt.update_install(rt.install("CANARY", ENV), "v0.7.501")
    assert len(polls) == 2  # the snapshot, then the first poll


def test_an_earlier_updates_outcome_is_not_judged(monkeypatch):
    """A rollback to the same version left from before this request, still shown until the updater picks it up."""
    stale = {"state": "rolled_back", "running": "0.7.500", "to": "0.7.501", "message": "earlier"}
    answers = iter(
        [
            stale,
            stale,
            {"state": "pulling", "running": "0.7.500", "to": "0.7.501"},
            None,
            {"state": "healthy", "running": "0.7.501", "to": "0.7.501"},
        ]
    )

    def call(target, method, path, body=None):
        if method == "POST":
            return 200, {"ok": True}  # a hub that does not echo the updater's status
        answer = next(answers)
        return (200, answer) if answer else (502, {})

    monkeypatch.setattr(rt.rollout, "call", call)
    rt.update_install(rt.install("CANARY", ENV), "v0.7.501")
    assert any("healthy" in line for line in rt.LOG)
    # Once this update is seen under way, a rollback fails it.
    answers = iter([stale, {"state": "restarting", "running": "0.7.500", "to": "0.7.501"}, stale])
    with pytest.raises(rt.Fail, match="rolled_back"):
        rt.update_install(rt.install("CANARY", ENV), "v0.7.501")


# ---- stable: an update request whose answer does not say whether it started ----

BUSY_503 = (503, {"error": {"code": "busy", "detail": "database is busy", "retryable": True}})


def uncertain_stable(monkeypatch, installs, post, reads, snapshot=None):
    """Stable answers its update request with `post`, then each status read after it with the next of `reads` (the last
    repeats); a clock that only the train's own waits move. Returns the update requests sent and the reads made."""
    clock, sent, done = [0.0], [], []
    monkeypatch.setattr(rt, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(rt, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    if snapshot:
        installs["stable"].update(snapshot)
    fake = rt.rollout.call
    answers = list(reads)

    def call(target, method, path, body=None, key=True):
        if target["name"] != "stable" or path != rt.UPDATE_PATH:
            return fake(target, method, path, body, key)
        if method == "POST":
            sent.append(body["version"])
            return post
        if not sent:
            return fake(target, method, path, body, key)
        done.append(clock[0])
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(rt.rollout, "call", call)
    return sent, done


def status(state, to="0.7.500", running="0.7.499", message=""):
    return 200, {"state": state, "to": to, "running": running, "message": message}


@pytest.mark.parametrize("post", [BUSY_503, (0, {"error": "URLError"})], ids=["busy-503", "answer-lost"])
def test_stable_healthy_on_the_target_after_an_uncertain_update_answer_is_promoted(installs, monkeypatch, post):
    # Nov 30: stable answered 503 busy to v0.6.422 and was running it 47 seconds later; the train had said "refused".
    gh = FakeGitHub()
    record = approval_for(gh, "v0.7.500", approved_by="chris")
    sent, _ = uncertain_stable(
        monkeypatch,
        installs,
        post,
        [(502, {}), status("pulling"), status("restarting"), status("healthy", running="0.7.500")],
    )
    rt.promote(gh, ENV)
    assert sent == ["0.7.500"]  # the update request is sent once, never again
    assert record["state"] == "closed" and gh.latest == ["v0.7.500"]
    assert any("stable updated v0.7.499 -> v0.7.500, healthy" in line for line in rt.LOG)
    assert not any("refused" in line for line in rt.LOG)


def test_stable_seen_updating_to_the_target_is_followed_under_the_rollout_timeout(installs, monkeypatch):
    gh = FakeGitHub()
    record = approval_for(gh, "v0.7.500", approved_by="chris")
    steps = rt.RECONCILE_WAIT // rt.UPDATE_POLL
    sent, _ = uncertain_stable(
        monkeypatch,
        installs,
        BUSY_503,
        [status("pulling")] * (3 * steps) + [status("healthy", running="0.7.500")],
    )
    rt.promote(gh, ENV)  # past the reconciliation window: it was seen under way, so the rollout wait applies
    assert sent == ["0.7.500"] and record["state"] == "closed" and gh.latest == ["v0.7.500"]


def test_stable_under_way_after_an_uncertain_answer_but_never_healthy_fails_at_the_rollout_timeout(
    installs, monkeypatch
):
    gh = FakeGitHub()
    record = approval_for(gh, "v0.7.500", approved_by="chris")
    sent, _ = uncertain_stable(monkeypatch, installs, BUSY_503, [status("restarting")])
    with pytest.raises(rt.Fail, match="did not report v0.7.500 healthy within 30 minutes"):
        rt.promote(gh, ENV)
    assert sent == ["0.7.500"] and record["state"] == "open" and gh.latest == []


def test_a_stale_rollback_after_an_uncertain_answer_is_uncertain_not_judged(installs, monkeypatch):
    gh = FakeGitHub()
    record = approval_for(gh, "v0.7.500", approved_by="chris")
    stale = {"state": "rolled_back", "to": "0.7.500", "running": "0.7.499", "message": "earlier"}
    sent, reads = uncertain_stable(monkeypatch, installs, BUSY_503, [(200, dict(stale))], snapshot=stale)
    with pytest.raises(rt.Fail) as failed:
        rt.promote(gh, ENV)
    text = str(failed.value)
    assert "uncertain" in text and "rolled_back" not in text.split("last status")[0]
    assert '"busy"' in text and "503" in text  # the original answer is kept
    assert not failed.value.unsent
    assert sent == ["0.7.500"] and record["state"] == "open" and gh.latest == []
    assert reads and max(reads) <= rt.RECONCILE_WAIT + rt.UPDATE_POLL  # bounded


def test_a_fresh_rollback_after_an_uncertain_answer_fails_at_once(installs, monkeypatch):
    gh = FakeGitHub()
    record = approval_for(gh, "v0.7.500", approved_by="chris")
    sent, reads = uncertain_stable(
        monkeypatch,
        installs,
        BUSY_503,
        [status("pulling"), status("rolled_back", message="health check failed"), status("healthy")],
    )
    with pytest.raises(rt.Fail, match=r"stable: update to v0.7.500 rolled_back \(health check failed\)"):
        rt.promote(gh, ENV)
    assert sent == ["0.7.500"] and len(reads) == 2 and record["state"] == "open" and gh.latest == []


def test_a_refused_stable_update_is_not_reconciled(installs, monkeypatch):
    gh = FakeGitHub()
    record = approval_for(gh, "v0.7.500", approved_by="chris")
    sent, reads = uncertain_stable(
        monkeypatch, installs, (409, {"error": {"code": "conflict"}}), [status("healthy", running="0.7.500")]
    )
    with pytest.raises(rt.Fail, match=r"stable refused the update to v0.7.500 \(409\)") as failed:
        rt.promote(gh, ENV)
    assert failed.value.unsent and sent == ["0.7.500"] and reads == []
    assert record["state"] == "open" and gh.latest == []


@pytest.mark.parametrize("reads", [[(502, {})], [(0, {"error": "URLError"})], [status("healthy", "0.7.499")]])
def test_stable_unreadable_or_unchanged_after_an_uncertain_answer_stays_uncertain(installs, monkeypatch, reads):
    gh = FakeGitHub()
    record = approval_for(gh, "v0.7.500", approved_by="chris")
    sent, done = uncertain_stable(monkeypatch, installs, BUSY_503, reads)
    with pytest.raises(rt.Fail) as failed:
        rt.promote(gh, ENV)
    text = str(failed.value)
    assert text.startswith("stable: the update to v0.7.500 is uncertain") and "refused" not in text
    assert "503" in text and "database is busy" in text
    assert not failed.value.unsent
    assert sent == ["0.7.500"] and record["state"] == "open" and gh.latest == []
    assert len(done) > 1 and max(done) <= rt.RECONCILE_WAIT + rt.UPDATE_POLL


# ---- the promotion gate ----


def gate(**overrides):
    args = dict(
        version="0.7.501",
        canary_status={"state": "healthy", "running": "0.7.501", "history": []},
        approval_waits=[],
        hold="",
        blockers=[],
    )
    args.update(overrides)
    return rt.promotion_gate(**args)


@pytest.mark.parametrize(
    "status, why",
    [
        (None, "cannot be read"),
        ({"state": "rolled_back", "running": "0.7.501", "message": "health check"}, "rolled_back"),
        ({"state": "", "running": "0.7.501"}, "unknown"),
        ({"state": "healthy", "running": "0.7.500"}, "runs 0.7.500"),
    ],
)
def test_promotion_gate_faults_on_what_it_cannot_tell(status, why):
    _, faults = gate(canary_status=status)
    assert any(why in f for f in faults)


# ---- promote: the canary's approved release to stable ----


@pytest.mark.parametrize(
    "setup, why",
    [
        (lambda gh: None, "no open approval"),
        (lambda gh: approval_for(gh, "v0.7.500"), "not approved yet"),
        (lambda gh: approval_for(gh, "v0.7.500", approved_by="mallory"), "not approved yet"),
        (lambda gh: approval_for(gh, "v0.7.500", comment_by="mallory"), "not approved yet"),
        (lambda gh: approval_for(gh, "v0.7.500", approved_by="chris", held=True), "on hold"),
    ],
    ids=["no-record", "unapproved", "label-by-non-writer", "comment-by-non-writer", "held"],
)
def test_promote_waits_unless_someone_with_write_access_approved_and_nothing_holds_it(installs, setup, why):
    gh = FakeGitHub()
    setup(gh)
    rt.promote(gh, ENV)
    assert installs["updated"] == [] and any(why in line for line in rt.LOG)


def test_promote_updates_stable_to_the_approved_canary_release_and_closes_its_approval(installs):
    gh = FakeGitHub()
    record = approval_for(gh, "v0.7.500", approved_by="chris")
    rt.promote(gh, ENV)
    assert installs["updated"] == [("stable", "0.7.500")]
    assert record["state"] == "closed" and record["number"] in gh.closed
    assert any("approved by @chris" in line for line in rt.LOG)
    assert record["body"].startswith("Promoted to stable (TIDY), approved by @\u2060chris.\n\n")
    assert gh.comments == []


def test_a_comment_approve_by_someone_with_write_access_counts(installs):
    gh = FakeGitHub()
    approval_for(gh, "v0.7.500", comment_by="chris")
    rt.promote(gh, ENV)
    assert installs["updated"] == [("stable", "0.7.500")]


@pytest.mark.parametrize(
    "login, account_type",
    [("release-app", "Bot"), ("helper[bot]", "User")],
    ids=["bot-typed-account", "bot-login"],
)
@pytest.mark.parametrize("how", ["label", "comment"])
def test_a_bot_or_app_with_write_access_never_approves(installs, login, account_type, how):
    gh = FakeGitHub()
    gh.writers.add(login)  # write access does not make an account a person
    if how == "label":
        approval_for(gh, "v0.7.500", approved_by=login, account_type=account_type)
    else:
        approval_for(gh, "v0.7.500", comment_by=login, account_type=account_type)
    rt.promote(gh, ENV)
    assert installs["updated"] == [] and any("not approved yet" in line for line in rt.LOG)


def test_a_bots_newer_approve_comment_does_not_hide_a_persons_earlier_one(installs):
    gh = FakeGitHub()
    gh.writers.add("release-app")
    record = approval_for(gh, "v0.7.500", comment_by="chris")
    gh.user_comments[record["number"]].append({"body": "/approve", "user": {"login": "release-app", "type": "Bot"}})
    rt.promote(gh, ENV)
    assert installs["updated"] == [("stable", "0.7.500")]


def test_promote_holds_on_release_hold_blockers_and_faults_on_unknowns(installs):
    gh = FakeGitHub()
    approval_for(gh, "v0.7.500", approved_by="chris")
    rt.promote(gh, dict(ENV, RELEASE_HOLD="yes"))
    assert installs["updated"] == []
    gh.blockers = [{"number": 7, "title": "Tasks vanish"}]
    rt.promote(gh, ENV)
    assert installs["updated"] == [] and any("release-blocker #7" in line for line in rt.LOG)
    gh.blockers = []
    installs["down"].add("stable")
    with pytest.raises(rt.Fail, match="holding"):
        rt.promote(gh, ENV)
    installs["down"].clear()
    installs["canary"].update(state="rolled_back", message="health check")
    with pytest.raises(rt.Fail, match="rolled_back"):
        rt.promote(gh, ENV)
    assert installs["updated"] == []


def test_promote_never_moves_stable_backwards(installs):
    gh = FakeGitHub()
    approval_for(gh, "v0.7.498", approved_by="chris")
    installs["canary"]["running"] = "0.7.498"
    rt.promote(gh, ENV)
    assert installs["updated"] == []


def test_promote_skips_without_keys(installs):
    rt.promote(FakeGitHub(), dict(ENV, STABLE_UPDATE_KEY=" "))
    assert installs["updated"] == [] and any("STABLE_UPDATE_KEY" in line for line in rt.LOG)


# ---- a new line: main's first release of a line is tagged by hand ----


def test_a_new_line_is_never_cut_as_a_patch_of_the_old_one_and_resumes_once_tagged(monkeypatch):
    monkeypatch.setattr(rt, "LINE", (0, 7))
    green = run(C, "v0.6.501", "v0.6.500", at=MORNING - timedelta(hours=1))
    gh = FakeGitHub([green], tags={"v0.6.500": A})
    gh.latest_ = "v0.6.500"
    gh.releases = {"v0.6.500": released("v0.6.500")}
    held = plan(gh)
    assert held["newest"] == "v0.6.500"
    assert held["action"] == "wait" and "tag v0.7.0 by hand" in held["held"]
    assert rt.problems(held) == [held["held"]]  # reported once on the release-train issue
    gh.tags_["v0.7.0"] = B
    gh.releases["v0.7.0"] = released("v0.7.0")
    resumed = plan(gh)
    assert resumed["version"] == "v0.7.1" and resumed["action"] == "dispatch"


# ---- approved automatically: no person needed (RELEASE_NEEDS_PERSON off, complete notes) ----


def test_a_release_with_no_high_risk_item_is_approved_automatically_and_its_issue_says_so(installs):
    gh = FakeGitHub()
    record = approval_for(gh, "v0.7.500")  # nobody approved it
    rt.promote(gh, AUTO)
    assert installs["updated"] == [("stable", "0.7.500")]
    assert record["state"] == "closed"
    assert record["body"].startswith("Promoted to stable (TIDY), %s.\n\n" % rt.AUTO_APPROVED)
    assert gh.comments == []
    assert any(rt.AUTO_APPROVED in line for line in rt.LOG)


def test_a_high_risk_release_is_approved_automatically_and_its_notes_still_list_the_item(installs):
    # Chris, 2026-11-27: with RELEASE_NEEDS_PERSON off, releases roll out without waiting for a person.
    gh = FakeGitHub()
    record = approval_for(gh, "v0.7.500", body=HIGH_RISK_NOTES)  # nobody approved it, and no earlier issue covers it
    assert rt.pending_approval(gh, AUTO) == "v0.7.500"
    rt.promote(gh, AUTO)
    assert installs["updated"] == [("stable", "0.7.500")]
    assert record["state"] == "closed"
    assert record["body"].startswith("Promoted to stable (TIDY), %s.\n\n" % rt.AUTO_APPROVED)
    assert "## High risk\n\n### #9 Rewrite the task store" in record["body"]
    assert gh.comments == []


@pytest.mark.parametrize(
    "body, env, why",
    [
        ("notes\n" + rt.release_notes.CUT_SHORT, AUTO, "its notes were cut short"),
        (rt.release_notes.CUT_SHORT + "\n\n" + HIGH_RISK_NOTES, AUTO, "its notes were cut short"),
        (None, dict(AUTO, RELEASE_NEEDS_PERSON="on"), "RELEASE_NEEDS_PERSON is on"),
        (HIGH_RISK_NOTES, ENV, "RELEASE_NEEDS_PERSON is on"),
    ],
    ids=["cut-short", "cut-short-high-risk", "needs-person-on", "needs-person-on-high-risk"],
)
def test_cut_short_notes_or_needs_person_on_still_wait_for_a_person(installs, body, env, why):
    gh = FakeGitHub()
    record = approval_for(gh, "v0.7.500", body=body)
    rt.promote(gh, env)
    assert installs["updated"] == [] and record["state"] == "open"
    assert any("not approved yet (a person must approve: %s" % why in line for line in rt.LOG)
    # A person's approval takes it, and the issue names them.
    gh.events[record["number"]] = [
        {"event": "labeled", "label": {"name": rt.APPROVED}, "actor": {"login": "chris", "type": "User"}}
    ]
    record["labels"].append({"name": rt.APPROVED})
    rt.promote(gh, env)
    assert installs["updated"] == [("stable", "0.7.500")]
    assert record["body"].startswith("Promoted to stable (TIDY), approved by @\u2060chris.\n\n")
    assert gh.comments == []


def test_approval_history_never_fetches_a_fourth_page(monkeypatch):
    gh = rt.GitHub("o/r", "token")
    first = "issues?labels=release-approval&state=all&per_page=100&sort=created&direction=desc"
    page_urls = [first] + ["https://github.example/approvals?page=%d" % page for page in (2, 3, 4)]
    fetched = []

    def call(method, path):
        assert method == "GET" and path in page_urls[:3]
        fetched.append(path)
        page = page_urls.index(path)
        return 200, [{"number": page + 1}], '<%s>; rel="next"' % page_urls[page + 1]

    monkeypatch.setattr(gh, "call", call)
    assert list(gh.approval_issues("all")) == [{"number": number} for number in (1, 2, 3)]
    assert fetched == page_urls[:3]


def test_the_hold_label_release_hold_and_blockers_still_stop_an_automatic_approval(installs):
    gh = FakeGitHub()
    record = approval_for(gh, "v0.7.500", held=True)
    rt.promote(gh, AUTO)
    assert installs["updated"] == [] and any("on hold" in line for line in rt.LOG)
    record["labels"] = [{"name": rt.APPROVAL_LABEL}]
    rt.promote(gh, dict(AUTO, RELEASE_HOLD="billing fix first"))
    gh.blockers = [{"number": 7, "title": "Tasks vanish"}]
    rt.promote(gh, AUTO)
    assert installs["updated"] == [] and record["state"] == "open"
    gh.blockers = []
    installs["canary"].update(state="rolled_back", message="health check")
    with pytest.raises(rt.Fail, match="rolled_back"):
        rt.promote(gh, AUTO)
    assert installs["updated"] == []


@pytest.mark.parametrize("late", ["hold", "closed"])
def test_a_hold_or_close_during_the_speed_check_stops_an_automatic_approval(installs, monkeypatch, late):
    # GitHub answers each read with a fresh copy: the record read before the wait does not see a later hold.
    gh = FakeGitHub()
    record = approval_for(gh, "v0.7.500", body=HIGH_RISK_NOTES)

    def speed_check(target, version, base):
        fresh = copy.deepcopy(record)
        if late == "hold":
            fresh["labels"].append({"name": rt.HOLD})
        else:
            fresh["state"] = "closed"
        gh.issue_list[gh.issue_list.index(record)] = fresh
        return [], []

    monkeypatch.setattr(rt, "speed_check", speed_check)
    rt.promote(gh, AUTO)
    assert installs["updated"] == []
    want = "on hold" if late == "hold" else "no open approval for this release"
    assert any("Promote: holding v0.7.500" in line and want in line for line in rt.LOG)


def test_with_no_person_needed_releases_flow_canary_then_stable_with_no_one_in_the_loop(installs):
    # v0.7.500 is on the canary and nobody approved it; C is green as v0.7.501.
    gh = publishes(FakeGitHub([run(C)]))
    older = approval_for(gh, "v0.7.500")
    assert rt.cmd_step(gh, dict(AUTO, GITHUB_EVENT_NAME="push"), NOW) == 0
    # Continuous: the same step takes v0.7.501 to stable as soon as the canary runs it healthy, not at the next event.
    assert installs["updated"] == [("stable", "0.7.500"), ("canary", "0.7.501"), ("stable", "0.7.501")]
    assert older["state"] == "closed"
    newer = approval_of(gh, "v0.7.501")
    assert newer["state"] == "closed" and "approved automatically" in newer["body"]
    assert newer["body"].startswith("Promoted to stable (TIDY), %s.\n\n" % rt.AUTO_APPROVED)
    assert gh.comments == []


def test_a_canary_that_rolls_back_never_reaches_stable_in_the_same_step(installs):
    gh = publishes(FakeGitHub([run(C)]))
    installs["outcome"] = "rolled_back"
    assert rt.cmd_step(gh, dict(AUTO, GITHUB_EVENT_NAME="push"), NOW) == 1
    assert ("stable", "0.7.501") not in installs["updated"]


# ---- the train job ----


def test_a_step_promotes_then_ships_the_green_candidate_and_closes_the_issues(installs, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    gh = publishes(FakeGitHub([run(C)]))
    older = approval_for(gh, "v0.7.500", approved_by="chris")
    gh.add_issue("Release train failing", labels=[rt.ISSUE_LABEL], number=7)
    assert rt.cmd_step(gh, ENV, NOW) == 0
    assert installs["updated"] == [("stable", "0.7.500"), ("canary", "0.7.501")]
    assert gh.tagged == [("v0.7.501", C)]
    assert gh.dispatched == [("release.yml", "v0.7.501", {"desktop": "false", "latest": "false"})]
    # Latest moves only after stable promotes: v0.7.500 promoted to stable (marked latest), while v0.7.501 is still
    # awaiting approval on canary so it is NOT marked latest yet.
    assert gh.latest == ["v0.7.500"]
    assert COMMANDS == [
        [
            "docker",
            "buildx",
            "imagetools",
            "create",
            "-t",
            "ghcr.io/ticoteam/%s:latest" % image,
            "ghcr.io/ticoteam/%s:v0.7.500" % image,
        ]
        for image in rt.IMAGES
    ]
    # The promoted release's approval closes, the train's failure issue closes, and the new release awaits approval.
    assert gh.closed == [older["number"], 7]
    assert [issue["title"] for issue in open_issues(gh, rt.APPROVAL_LABEL)] == [rt.approval_title("v0.7.501")]
    # Published, and main has nothing newer: the next event does nothing.
    assert rt.plan_step(gh, NOW + timedelta(minutes=5))["action"] == "none"


def test_a_shipped_candidate_behind_main_has_main_validated_in_the_same_step_when_window_is_fresh(
    installs, tmp_path, monkeypatch
):
    # B went green in a prior window (before 07:00 PT) and main moved on to C: the step ships B, then starts full
    # validation of C as v0.7.502 in the fresh 07:00 PT window.
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    gh = publishes(FakeGitHub([run(B, at=MORNING - timedelta(minutes=10))]))
    assert rt.cmd_step(gh, ENV, NOW) == 0
    assert gh.tagged == [("v0.7.501", B)] and installs["updated"][-1] == ("canary", "0.7.501")
    (validation,) = [inputs for workflow, _, inputs in gh.dispatched if workflow == "ci.yml"]
    assert validation["candidate_sha"] == C and validation["version"] == "v0.7.502"
    assert validation["previous_release"] == "v0.7.501"
    assert "anchor" not in validation


def test_the_next_validation_starts_once_the_release_is_published_before_the_canary_updates(
    installs, tmp_path, monkeypatch
):
    # When the active cut window is fresh, the next validation starts as soon as the release is published, before the
    # canary updates.
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    gh = publishes(FakeGitHub([run(B, at=MORNING - timedelta(minutes=10))]))
    order, listed = [], gh.on_dispatch

    def dispatched(workflow, ref, inputs):
        order.append(workflow)
        if listed:
            listed(workflow, ref, inputs)

    gh.on_dispatch = dispatched
    original = rt.update_install

    def updating(target, version, **kwargs):
        order.append(target["name"])
        return original(target, version, **kwargs)

    monkeypatch.setattr(rt, "update_install", updating)
    assert rt.cmd_step(gh, ENV, NOW) == 0
    assert order.index("ci.yml") < order.index("canary")


def test_without_an_approval_stable_waits_and_the_canary_still_ships(installs):
    gh = publishes(FakeGitHub([run(C)]))
    assert rt.cmd_step(gh, ENV, NOW) == 0
    assert installs["updated"] == [("canary", "0.7.501")]
    assert any("no open approval" in line for line in rt.LOG)
    assert [issue["title"] for issue in open_issues(gh, rt.APPROVAL_LABEL)] == [rt.approval_title("v0.7.501")]


@pytest.mark.parametrize("event", ["push", "backstop", "workflow_run"])
def test_every_step_promotes_an_approved_release_even_with_nothing_to_ship(installs, event):
    gh = FakeGitHub([run(C)], head=A)  # main has not moved: nothing to ship
    record = approval_for(gh, "v0.7.500", approved_by="chris")
    env = dict(ENV, GITHUB_EVENT_NAME="schedule" if event == "backstop" else event, SCHEDULE=rt.BACKSTOP_CRON)
    assert rt.cmd_step(gh, env, NOW) == 0
    assert installs["updated"] == [("stable", "0.7.500")] and record["state"] == "closed"


@pytest.mark.parametrize("protection", [{"held": True}, {"comment_by": "chris"}], ids=["held", "approved"])
def test_a_newer_canary_release_keeps_a_protected_records_title_and_closes_it_silently(installs, protection):
    gh = publishes(FakeGitHub([run(C)]))
    older = approval_for(gh, "v0.7.500", **protection)
    assert rt.cmd_step(gh, dict(ENV, RELEASE_HOLD="billing fix first"), NOW) == 0
    newer = approval_of(gh, "v0.7.501")
    assert older["state"] == "closed" and older["title"] == rt.approval_title("v0.7.500")
    assert older["body"].startswith("Superseded by v0.7.501, which is on the canary: %s\n\n" % newer["html_url"])
    assert gh.comments == []
    # The new release's notes start at the last stable release (the one stable runs), and the record says how to decide.
    assert newer["body"].startswith("Candidate v0.7.501 at %s" % C[:12])
    assert "NOTES v0.7.499..%s" % C in newer["body"] and "/approve" in newer["body"]


def test_waiting_candidates_share_one_approval_record(installs, monkeypatch):
    # With RELEASE_NEEDS_PERSON on, each candidate waits for a person; a newer one takes over the waiting record.
    gh = publishes(FakeGitHub())
    monkeypatch.setattr(rt.release_notes, "build", lambda api, base, head: HIGH_RISK_NOTES + "\n@octocat\n")
    for patch, sha, previous in [(501, B, "v0.7.500"), (502, C, "v0.7.501"), (503, D, "v0.7.502")]:
        version = "v0.7.%d" % patch
        if sha not in gh.order:
            gh.order.append(sha)
        gh.head_ = sha
        gh.runs = [run(sha, version, previous)]
        assert rt.cmd_step(gh, ENV, NOW) == 0
        (issue,) = filed(gh, rt.APPROVAL_LABEL)
        assert rt.open_approvals(gh) == [(version, issue)]
        assert rt.find_approval(gh, previous, state="all") is None
        assert rt.pending_approval(gh, ENV) is None
        assert issue["body"].startswith("Candidate %s at %s" % (version, sha[:12]))
        assert "@octocat" not in issue["body"]
        if patch == 501:
            issue["labels"].append({"name": "release-owner"})
        else:
            assert {label["name"] for label in issue["labels"]} == {rt.APPROVAL_LABEL, "release-owner"}
        assert any("Promote: holding %s" % version in line and "not approved yet" in line for line in rt.LOG)
    assert installs["updated"] == [("canary", "0.7.%d" % patch) for patch in (501, 502, 503)]
    assert gh.comments == []
    gh.user_comments[issue["number"]] = [{"body": "/approve", "user": {"login": "chris", "type": "User"}}]
    assert rt.pending_approval(gh, ENV) == "v0.7.503"
    rt.promote(gh, ENV)
    assert installs["updated"][-1] == ("stable", "0.7.503")
    assert issue["state"] == "closed" and gh.comments == []


@pytest.mark.parametrize("held", [False, True], ids=["reused-record", "separate-record"])
def test_a_canary_that_rolls_back_leaves_the_old_canarys_approval_intact(installs, held):
    installs["outcome"] = "rolled_back"
    gh = publishes(FakeGitHub([run(C)]))
    older = approval_for(gh, "v0.7.500", held=held)
    old_body = older["body"]
    assert rt.cmd_step(gh, ENV, NOW) == 1
    assert "v0.7.501" in gh.releases and gh.latest == [] and COMMANDS == []
    assert "rolled_back" in filed(gh)[0]["body"]
    refused = rt.find_approval(gh, "v0.7.501", state="all")
    if held:
        assert refused["state"] == "closed" and refused["body"].startswith("Not on the canary")
    else:
        assert refused is None
    assert older["state"] == "open" and older["body"] == old_body
    assert rt.find_approval(gh, "v0.7.500") is older
    assert gh.comments == []


def test_a_hold_added_during_a_failed_rollout_stays_with_the_candidate(installs, monkeypatch):
    gh = publishes(FakeGitHub([run(C)]))
    older = approval_for(gh, "v0.7.500")
    old_body = older["body"]

    def fail(target, version):
        assert target["name"] == "canary"
        assert rt.find_approval(gh, version) is older
        older["labels"] = [*older["labels"], {"name": rt.HOLD}]
        raise rt.Fail("rolled back")

    monkeypatch.setattr(rt, "update_install", fail)
    assert rt.cmd_step(gh, ENV, NOW) == 1
    assert older["state"] == "closed" and older["title"] == rt.approval_title("v0.7.501")
    restored = rt.find_approval(gh, "v0.7.500")
    assert restored["body"] == old_body and restored["labels"] == [{"name": rt.APPROVAL_LABEL}]
    assert gh.comments == []


def test_a_failed_image_move_is_reported_and_the_release_stays_not_latest(installs, monkeypatch):
    monkeypatch.setattr(rt, "run_command", lambda argv, timeout=180: (1, "denied: permission_denied"))
    gh = publishes(FakeGitHub([run(C)]))
    assert rt.cmd_step(gh, AUTO, NOW) == 1
    assert gh.latest == [] and "permission_denied" in filed(gh)[0]["body"]


def test_latest_never_moves_backwards(installs):
    gh = publishes(FakeGitHub([run(C)]))
    gh.latest_ = "v0.7.502"  # pushed by a person while the release was rolling out
    assert rt.mark_latest(gh, "v0.7.501") is False and COMMANDS == [] and gh.latest == []
    assert rt.cmd_step(gh, AUTO, NOW) == 0
    assert ("stable", "0.7.501") in installs["updated"] and gh.latest == [] and COMMANDS == []
    assert filed(gh)[0]["title"] == "Release v0.7.501 shipped, not marked latest (a newer release is)"
    assert "v0.7.502, a newer release" in filed(gh)[0]["body"]
    # Without STABLE configured, ship() falls back to marking latest after canary healthy.
    no_stable = {key: value for key, value in ENV.items() if not key.startswith("STABLE")}
    installs["canary"]["running"] = "0.7.500"
    gh2 = publishes(FakeGitHub([run(C)]))
    assert rt.cmd_step(gh2, no_stable, NOW) == 0
    assert installs["updated"][-1] == ("canary", "0.7.501") and gh2.latest == ["v0.7.501"]


def test_the_github_release_is_marked_only_after_every_image_moved(installs, monkeypatch):
    monkeypatch.setattr(
        rt,
        "run_command",
        lambda argv, timeout=180: (
            COMMANDS.append(argv) or ((1, "manifest blob unknown") if "tico-runner" in argv[-1] else (0, ""))
        ),
    )
    with pytest.raises(rt.Fail, match="tico-runner"):
        rt.mark_latest(publishes(FakeGitHub()), "v0.7.500")
    assert not any("tico-updater" in argv[-1] for argv in COMMANDS)


def lagging():
    """v0.7.501 was published, but marking it latest did not finish."""
    gh = FakeGitHub([run(C)], tags={"v0.7.500": A, "v0.7.501": C}, head=C)
    gh.releases["v0.7.501"] = released("v0.7.501")
    return gh


def test_a_missed_latest_is_caught_up_from_stable_running_healthy(installs, tmp_path, monkeypatch):
    gh = lagging()
    assert rt.lagging_latest(gh) == "v0.7.501"
    # Every event wakes the train job when lagging_latest sees a retired-approval release ahead of latest,
    # but NOT while RELEASE_HOLD / a blocker holds stable, and NOT while an open unapproved approval record waits.
    on = {"RELEASE_TRAINS": "on"}
    assert (
        guard(gh, dict(on, GITHUB_EVENT_NAME="schedule", SCHEDULE=rt.BACKSTOP_CRON), tmp_path, monkeypatch)["go"]
        == "true"
    )
    assert guard(gh, dict(on, GITHUB_EVENT_NAME="push"), tmp_path, monkeypatch)["go"] == "true"
    assert (
        guard(gh, dict(on, GITHUB_EVENT_NAME="push", RELEASE_HOLD="billing fix"), tmp_path, monkeypatch)["go"]
        == "false"
    )
    gh_waiting = lagging()
    approval_for(gh_waiting, "v0.7.501")
    assert (
        guard(gh_waiting, dict(on, GITHUB_EVENT_NAME="push", RELEASE_NEEDS_PERSON="on"), tmp_path, monkeypatch)["go"]
        == "false"
    )
    assert (
        guard(
            gh_waiting,
            dict(on, GITHUB_EVENT_NAME="schedule", SCHEDULE=rt.BACKSTOP_CRON, RELEASE_NEEDS_PERSON="on"),
            tmp_path,
            monkeypatch,
        )["go"]
        == "false"
    )
    # Canary runs v0.7.501, but stable still runs v0.7.499: latest does NOT advance until stable runs it healthy.
    installs["canary"].update(running="0.7.501", state="healthy")
    assert rt.cmd_step(gh, ENV, NOW) == 0 and gh.latest == [] and filed(gh) == []
    # Stable runs v0.7.501 rolled_back: stays not latest.
    installs["stable"].update(running="0.7.501", state="rolled_back")
    assert rt.cmd_step(gh, ENV, NOW) == 0 and gh.latest == []
    # Once stable runs v0.7.501 healthy, catch_up_latest marks v0.7.501 latest.
    installs["stable"].update(running="0.7.501", state="healthy")
    assert rt.cmd_step(gh, ENV, NOW) == 0 and gh.latest == ["v0.7.501"] and len(COMMANDS) == 3
    assert rt.lagging_latest(gh) is None
    # When stable runs v0.7.500 healthy, latest is v0.7.499, and canary runs v0.7.501: catch-up marks v0.7.500 only.
    gh2 = lagging()
    gh2.latest_ = "v0.7.499"
    installs["stable"].update(running="0.7.500", state="healthy")
    installs["canary"].update(running="0.7.501", state="healthy")
    rt.catch_up_latest(gh2, ENV)
    assert gh2.latest == ["v0.7.500"]


def test_an_unpublished_tag_is_released_again_once_and_recorded(installs):
    gh = publishes(FakeGitHub([run(C)]))
    gh.tags_["v0.7.501"] = B
    gh.release_runs = [release_run()]
    assert rt.cmd_step(gh, dict(AUTO, GITHUB_EVENT_NAME="schedule", SCHEDULE=rt.BACKSTOP_CRON), NOW) == 0
    assert gh.dispatched == [("release.yml", "v0.7.501", {"desktop": "false", "latest": "false"})]
    assert gh.tagged == [] and ("stable", "0.7.501") in installs["updated"] and gh.latest == ["v0.7.501"]
    record = filed(gh)[0]
    assert record["title"] == "Release v0.7.501 republished" and record["state"] == "closed"
    assert record["number"] in gh.closed and "release/70" in record["body"]


def test_a_step_validates_main_and_waits_until_the_run_is_listed(installs):
    gh = publishes(FakeGitHub())
    assert rt.cmd_step(gh, ENV, NOW) == 0
    assert gh.dispatched == [
        ("ci.yml", "main", {"candidate_sha": C, "previous_release": "v0.7.500", "version": "v0.7.501"})
    ]
    assert any("run/50" in line for line in rt.LOG)
    assert gh.tagged == [] and installs["updated"] == [] and gh.created == []
    # The next event sees the run and waits.
    assert rt.plan_step(gh, NOW)["action"] == "wait"


def test_a_red_candidate_goes_on_the_issue_and_waits_for_next_window_until_a_person_validates_it(installs):
    gh = publishes(FakeGitHub([run(B, conclusion="failure", at=MORNING + timedelta(minutes=5))]))
    env = dict(
        ENV,
        GITHUB_EVENT_NAME="workflow_run",
        RUN_EVENT="workflow_dispatch",
        RUN_CONCLUSION="failure",
        RUN_TITLE=rt.title(B, "v0.7.501", "v0.7.500"),
        RUN_URL="https://github.example/run/red",
    )
    assert rt.cmd_step(gh, env, NOW) == 1
    assert len(gh.created) == 1 and "run/red" in gh.created[0]["body"]
    # The active PT cut window already ran: main's head waits for the next window automatically.
    assert "cut window" in gh.created[0]["body"]
    assert gh.dispatched == [] and gh.tagged == []
    # A person runs Release train by hand: main's head gets a full validation immediately.
    assert rt.cmd_step(gh, dict(ENV, GITHUB_EVENT_NAME="workflow_dispatch"), NOW) == 0
    assert [d[0] for d in gh.dispatched] == ["ci.yml"] and gh.tagged == []


def test_missing_canary_key_fails_without_tagging(installs):
    gh = publishes(FakeGitHub([run(C)]))
    assert rt.cmd_step(gh, dict(ENV, CANARY_UPDATE_KEY=""), NOW) == 1
    assert gh.tagged == [] and gh.created and "CANARY_UPDATE_KEY" in gh.created[0]["body"]


def test_a_failed_release_workflow_is_reported(installs):
    gh = FakeGitHub([run(C)])
    gh.release_runs = [
        {
            "status": "completed",
            "conclusion": "failure",
            "html_url": "release-run",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    ]
    assert rt.cmd_step(gh, ENV, NOW) == 1
    assert "release-run" in gh.created[0]["body"] and ("canary", "0.7.501") not in installs["updated"]


def test_wait_release_fails_on_this_release_run_only():
    gh = FakeGitHub()
    gh.release_runs = [
        {
            "status": "completed",
            "conclusion": "failure",
            "html_url": "old",
            "created_at": (NOW - timedelta(hours=1)).isoformat(),
        }
    ]
    with pytest.raises(rt.Fail, match="no GitHub release"):
        rt.wait_release(gh, "v0.7.501", NOW, timeout=0)


# ---- the release-train issue ----


def test_the_same_failure_is_posted_once_and_a_new_one_again():
    gh = FakeGitHub()
    rt.report(gh, False, ["Run log", "Train: waiting", "promote: holding"], key=["promote: holding"])
    rt.report(gh, False, ["Run log", "Train: something else", "promote: holding"], key=["promote: holding"])
    assert len(gh.created) == 1 and gh.comments == []
    rt.report(gh, False, ["ship: canary rolled back"])
    rt.report(gh, False, ["promote: holding"], key=["promote: holding"])
    assert len(gh.comments) == 2


def test_failures_share_one_issue_and_a_shipped_release_closes_it():
    gh = FakeGitHub()
    rt.report(gh, False, ["ship: canary rolled back"])
    rt.report(gh, False, ["promote: stable failed"])
    assert len(gh.created) == 1 and gh.comments[0][0] == gh.created[0]["number"]
    rt.report(gh, True, ["shipped"])
    assert gh.closed == [gh.created[0]["number"]] and open_issues(gh) == []
    rt.report(gh, True, ["shipped again"])
    assert len(gh.created) == 1


def test_an_existing_tag_at_another_commit_or_a_refused_tag_says_so():
    def call(self, method, path, body=None, token=None):
        if method == "POST":
            return 422, {"message": "Reference already exists"}, ""
        if path == "git/ref/tags/v0.7.501":
            return 200, {"object": {"type": "commit", "sha": B}}, ""
        if path == "git/ref/tags/v0.7.502":
            return 200, {"object": {"type": "tag", "sha": "t" * 40}}, ""
        if path == "git/tags/" + "t" * 40:
            return 200, {"object": {"type": "commit", "sha": C}}, ""
        return 404, {"message": "Not Found"}, ""

    gh = rt.GitHub("acme/tico", "token")
    gh.call = call.__get__(gh)
    assert gh.create_tag("v0.7.501", B) is False
    assert gh.create_tag("v0.7.502", C) is False  # annotated, at the same commit
    with pytest.raises(rt.Fail, match="already exists at another commit"):
        gh.create_tag("v0.7.501", C)
    with pytest.raises(rt.Fail, match="creating tag v0.7.503: 422 Reference already exists"):
        gh.create_tag("v0.7.503", C)


# ---- hotfix ----


def test_release_jobs_share_a_queue_that_keeps_pending_hotfixes():
    for change in ("train", "hotfix"):
        workflow = yaml.safe_load((rt.ROOT / ".github" / "workflows" / f"{change}.yml").read_text())
        concurrency = workflow["jobs"][change]["concurrency"]
        assert concurrency["group"] == "release-train"
        assert concurrency["queue"] == "max"
        assert concurrency.get("cancel-in-progress", False) is False


def hotfix_github():
    gh = FakeGitHub()

    def on_dispatch(workflow, ref, inputs):
        if workflow == "ci.yml":
            gh.runs.insert(
                0,
                run(
                    inputs["candidate_sha"],
                    inputs["version"],
                    inputs["previous_release"],
                    at=datetime.now(timezone.utc),
                    id=9,
                ),
            )
        else:
            gh.releases[ref] = released(ref)

    gh.on_dispatch = on_dispatch
    return gh


def test_hotfix_needs_a_real_reason_and_a_commit_on_main(installs):
    gh = FakeGitHub()
    with pytest.raises(rt.Fail, match="reason"):
        rt.hotfix(gh, ENV, "", "fix", True)
    with pytest.raises(rt.Fail, match="not on main"):
        rt.hotfix(gh, ENV, D, "Tasks vanish from the board after an update", True)
    assert gh.dispatched == [] and gh.tagged == []


def test_hotfix_with_a_spent_full_validation_budget_stops_before_dispatch(installs):
    gh = hotfix_github()
    gh.others["ci.yml"] = [run(B, id=i, at=NOW) for i in range(10, 10 + rt.DAILY_FULL_CAP)]

    with time_machine.travel(NOW, tick=False), pytest.raises(rt.Fail, match="20/day.*00:00 UTC"):
        rt.hotfix(gh, ENV, "", "Tasks vanish from the board after an update", True)

    assert gh.dispatched == []
    assert gh.tagged == []
    assert installs["updated"] == []


def test_hotfix_can_use_the_last_slot_ignoring_incremental_runs_and_yesterday(installs):
    gh = hotfix_github()
    gh.runs = [run(B, id=i, at=NOW) for i in range(10, 10 + rt.DAILY_FULL_CAP - 1)]
    malformed = run(B, id=52, at=NOW)
    malformed["display_title"] += " (incremental on invalid-anchor)"
    gh.runs.extend([run(B, id=50, at=NOW, anchor=A), run(B, id=51, at=NOW - timedelta(days=1)), malformed])

    with time_machine.travel(NOW, tick=False):
        assert rt.hotfix(gh, ENV, "", "Tasks vanish from the board after an update", True) == "v0.7.501"

    assert gh.dispatched[0][0] == "ci.yml"


def test_hotfix_uses_the_new_budget_if_reuse_lookup_crosses_utc_midnight(installs):
    gh = hotfix_github()
    midnight = NOW.replace(hour=0, minute=0) + timedelta(days=1)
    gh.runs = [run(B, id=i, at=NOW) for i in range(10, 10 + rt.DAILY_FULL_CAP)]
    validation_runs = gh.validation_runs

    with time_machine.travel(midnight - timedelta(seconds=1), tick=False) as clock:

        def lookup():
            clock.move_to(midnight)
            return validation_runs()

        gh.validation_runs = lookup
        assert rt.hotfix(gh, ENV, "", "Tasks vanish from the board after an update", True) == "v0.7.501"

    assert gh.dispatched[0][0] == "ci.yml"


def test_hotfix_can_reuse_green_validation_with_a_spent_budget(installs):
    gh = hotfix_github()
    gh.runs = [run(C, at=NOW), *(run(B, id=i, at=NOW) for i in range(10, 10 + rt.DAILY_FULL_CAP - 1))]

    with time_machine.travel(NOW, tick=False):
        assert rt.hotfix(gh, ENV, "", "Tasks vanish from the board after an update", True) == "v0.7.501"

    assert all(workflow != "ci.yml" for workflow, _, _ in gh.dispatched)
    assert gh.tagged == [("v0.7.501", C)]


def test_hotfix_validates_publishes_and_updates_canary_then_stable(installs):
    gh = hotfix_github()
    assert rt.hotfix(gh, ENV, "", "Tasks vanish from the board after an update", True) == "v0.7.501"
    assert gh.dispatched[0] == (
        "ci.yml",
        "main",
        {"candidate_sha": C, "previous_release": "v0.7.500", "version": "v0.7.501"},
    )
    assert gh.tagged == [("v0.7.501", C)]
    assert installs["updated"] == [("canary", "0.7.501"), ("stable", "0.7.501")]
    assert gh.latest == ["v0.7.501"]
    # Stable took the hotfix at once, so its approval record is closed.
    assert approval_of(gh, "v0.7.501")["state"] == "closed"


@pytest.mark.parametrize("hold, blockers", [("billing fix first", []), ("", [{"number": 7, "title": "Tasks vanish"}])])
def test_hotfix_respects_holds_on_stable_unless_overridden(installs, tmp_path, monkeypatch, hold, blockers):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    gh = hotfix_github()
    gh.blockers = blockers
    env = dict(ENV, RELEASE_HOLD=hold, GITHUB_ACTOR="chris")
    assert rt.cmd_hotfix(gh, env, "", "Tasks vanish from the board after an update", True) == 0
    assert installs["updated"] == [("canary", "0.7.501")] and "Stable: held" in filed(gh)[0]["body"]
    assert gh.latest == [], "held hotfix leaves latest to promote()"
    assert approval_of(gh, "v0.7.501")["state"] == "open", "a held hotfix waits for an approval"
    gh = hotfix_github()
    gh.blockers = blockers
    installs["updated"].clear()
    monkeypatch.setattr(rt, "LOG", [])
    assert rt.cmd_hotfix(gh, env, "", "Tasks vanish from the board after an update", True, True) == 0
    assert installs["updated"] == [("stable", "0.7.501")] and gh.latest == ["v0.7.501"]
    assert "HOLD OVERRIDDEN by chris" in filed(gh)[0]["body"]


def test_hotfix_without_promote_leaves_stable_and_latest_and_records_the_reason(installs, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    gh = hotfix_github()
    assert rt.cmd_hotfix(gh, ENV, B, "Tasks vanish from the board after an update", False) == 0
    assert installs["updated"] == [("canary", "0.7.501")] and gh.latest == []
    record = filed(gh)[0]
    assert record["title"].startswith("Hotfix v0.7.501: Tasks vanish") and gh.closed == [record["number"]]
    assert "NOTES v0.7.499..%s" % B in record["body"], "the hotfix's notes are on its issue"
    assert approval_of(gh, "v0.7.501")["state"] == "open", "the approval decides stable"


def test_hotfix_waiting_for_a_person_reuses_the_canarys_waiting_record(installs, monkeypatch):
    gh = hotfix_github()
    older = approval_for(gh, "v0.7.500", body=HIGH_RISK_NOTES)
    monkeypatch.setattr(rt.release_notes, "build", lambda api, base, head: HIGH_RISK_NOTES)
    assert rt.hotfix(gh, ENV, "", "Tasks vanish from the board after an update", False) == "v0.7.501"
    assert rt.find_approval(gh, "v0.7.500", state="all") is None
    assert rt.find_approval(gh, "v0.7.501") is older
    rt.promote(gh, ENV)
    assert installs["updated"] == [("canary", "0.7.501")]
    assert any("#%d is not approved yet" % older["number"] in line for line in rt.LOG)
    assert len(gh.issue_list) == 1 and gh.comments == []


def test_each_failed_hotfix_run_gets_its_own_comment(installs, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    gh = FakeGitHub()
    for run_id in ("1", "2"):
        monkeypatch.setenv("GITHUB_RUN_ID", run_id)
        rt.cmd_hotfix(gh, ENV, D, "Tasks vanish from the board after an update", True)
    assert len(gh.created) == 1 and len(gh.comments) == 1


def test_failed_hotfix_validation_stops_before_tagging(installs, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    gh = FakeGitHub()
    gh.on_dispatch = lambda workflow, ref, inputs: gh.runs.insert(
        0, run(inputs["candidate_sha"], inputs["version"], conclusion="failure", at=datetime.now(timezone.utc))
    )
    assert rt.cmd_hotfix(gh, ENV, "", "Tasks vanish from the board after an update", True) == 1
    assert gh.tagged == [] and installs["updated"] == []
    assert open_issues(gh) and "Release validation ended failure" in filed(gh)[0]["body"]


# ---- release base and step completion output ----


def step_outputs(path):
    lines = path.read_text().splitlines()
    keys = [line.split("=", 1)[0] for line in lines]
    assert len(keys) == len(set(keys)), "a key written twice, GitHub keeps only the last: %s" % lines
    return dict(line.split("=", 1) for line in lines)


def test_step_marks_reported_on_completion_and_leaves_it_unset_if_report_crashes(installs, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    gh = publishes(FakeGitHub([run(C)]))
    assert rt.cmd_step(gh, ENV, NOW) == 0
    assert step_outputs(tmp_path / "out") == {"reported": "true"}

    (tmp_path / "out").write_text("")

    def dies(*args, **kwargs):
        raise RuntimeError("the runner went away")

    monkeypatch.setattr(rt, "report", dies)
    with pytest.raises(RuntimeError, match="runner went away"):
        rt.cmd_step(publishes(FakeGitHub([run(C)])), ENV, NOW)
    assert step_outputs(tmp_path / "out") == {}


def test_the_base_is_stables_release_and_an_unreachable_stable_falls_back_to_the_previous_tag(installs):
    assert rt.release_base(ENV, "v0.7.500") == "v0.7.499"
    installs["down"] = {"stable"}
    assert rt.release_base(ENV, "v0.7.500") == "v0.7.500"


def test_a_stable_that_cannot_be_read_is_noted_and_the_previous_tag_stands(installs, monkeypatch):
    def unreadable(target):
        raise rt.Fail("stable is down")

    monkeypatch.setattr(rt, "running", unreadable)
    assert rt.release_base(ENV, "v0.7.500") == "v0.7.500"
    assert any("stable's release cannot be read (stable is down)" in line for line in rt.LOG)


# ---- risky dwell and anti-starvation ----


@pytest.mark.parametrize(
    "changed, body",
    [
        (["backend/migrations/20261201000000_x.sql"], "notes"),
        (["contracts/runner/schema.json"], "notes"),
        (["backend/runner_wire.py"], "notes"),
        (["runner-rs/src/wire.rs"], "notes"),
        ([], HIGH_RISK_NOTES),
    ],
    ids=["migration", "runner-contract", "runner-wire-py", "runner-wire-rs", "high-risk-heading"],
)
def test_risky_release_waits_15_minutes_without_sleeping_then_promotes_and_marks_latest(
    installs, monkeypatch, changed, body
):
    monkeypatch.setattr(rt, "changed_between", lambda have, want, gh=None, root=rt.ROOT: changed)
    monkeypatch.setattr(rt, "sleep", lambda seconds: pytest.fail("risky dwell must not sleep inside the lock"))
    gh = FakeGitHub()
    approval_for(gh, "v0.7.500", body=body)
    # 5 minutes elapsed (integer epoch seconds as backend/releases.py writes) -> wait without sleeping.
    installs["canary"]["history"] = [{"version": "0.7.500", "since": int((NOW - timedelta(minutes=5)).timestamp())}]
    assert rt.promote(gh, AUTO, now=NOW) == ("wait", "risky-dwell")
    assert installs["updated"] == [] and gh.latest == []
    # 15 minutes elapsed -> promotes to stable and marks latest.
    monkeypatch.setattr(rt, "sleep", lambda seconds: None)
    installs["canary"]["history"] = [{"version": "0.7.500", "since": int((NOW - timedelta(minutes=15)).timestamp())}]
    assert rt.promote(gh, AUTO, now=NOW) == ("v0.7.500", "v0.7.499")
    assert installs["updated"] == [("stable", "0.7.500")] and gh.latest == ["v0.7.500"]


def test_risky_dwell_falls_back_to_speed_since_and_fails_closed_when_unreadable(installs, monkeypatch):
    monkeypatch.setattr(rt, "changed_between", lambda have, want, gh=None, root=rt.ROOT: ["backend/runner_wire.py"])
    gh = FakeGitHub()
    approval_for(gh, "v0.7.500")
    installs["canary"]["history"] = []  # no history.since -> falls back to speed endpoint; unreadable -> fail closed
    assert rt.promote(gh, AUTO, now=NOW) == ("wait", "risky-dwell")
    assert installs["updated"] == []
    # Provide speed fallback with 16 minutes elapsed -> promotes.
    orig_call = rt.rollout.call

    def with_speed(target, method, path, body=None, key=True):
        if method == "GET" and path.startswith(rt.SPEED_PATH):
            return 200, {"release": "0.7.500", "base": "0.7.499", "since": 1000, "now": 1000 + 16 * 60, "routes": []}
        return orig_call(target, method, path, body, key)

    monkeypatch.setattr(rt.rollout, "call", with_speed)
    assert rt.promote(gh, AUTO, now=NOW) == ("v0.7.500", "v0.7.499")
    assert installs["updated"] == [("stable", "0.7.500")]


def test_risky_dwell_defers_entire_ship_action_while_still_allowing_dispatch(installs, monkeypatch):
    monkeypatch.setattr(rt, "changed_between", lambda have, want, gh=None, root=rt.ROOT: ["backend/migrations/x.sql"])
    # Canary just received risky v0.7.500 (2 minutes ago); green candidate v0.7.501 is ready to ship.
    installs["canary"]["history"] = [{"version": "0.7.500", "since": (NOW - timedelta(minutes=2)).isoformat()}]
    gh = publishes(FakeGitHub([run(C)]))
    approval_for(gh, "v0.7.500")
    assert rt.cmd_step(gh, AUTO, NOW) == 0
    # Anti-starvation: ship is completely deferred (no tag, no release dispatch, no canary overwrite).
    assert gh.tagged == [] and gh.dispatched == [] and installs["updated"] == []
    assert any("deferring ship of v0.7.501" in line for line in rt.LOG)
    # Meanwhile, if main needs a new validation (dispatch, not ship), dispatch STILL runs!
    gh2 = publishes(FakeGitHub())
    approval_for(gh2, "v0.7.500")
    assert rt.cmd_step(gh2, AUTO, NOW) == 0
    assert [w for w, _, _ in gh2.dispatched] == ["ci.yml"] and gh2.tagged == [] and installs["updated"] == []


def test_changed_between_reads_real_git_diff_and_falls_back_to_tag_commits(tmp_path):
    import subprocess

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "dev@acme.example")
    git("config", "user.name", "Acme Dev")
    (tmp_path / "a.txt").write_text("1\n")
    git("add", "a.txt")
    git("commit", "-qm", "first")
    git("tag", "v0.7.499")
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend/runner_wire.py").write_text("v = 2\n")
    git("add", "backend/runner_wire.py")
    git("commit", "-qm", "second")
    sha2 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert REAL_CHANGED_BETWEEN("v0.7.499", sha2, root=tmp_path) == ["backend/runner_wire.py"]
    # Tag created on GitHub only (not in local git refs yet) resolves via gh.tag_commit().
    gh = FakeGitHub(tags={"v0.7.499": "v0.7.499", "v0.7.500": sha2})
    assert REAL_CHANGED_BETWEEN("v0.7.499", "v0.7.500", gh=gh, root=tmp_path) == ["backend/runner_wire.py"]
    assert REAL_CHANGED_BETWEEN("v0.7.499", "v0.7.999", root=tmp_path) is None


def test_a_github_reply_cut_short_is_retried(monkeypatch):
    import http.client

    class Reply:
        status, headers = 200, {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"ok": true}'

    calls = []

    def urlopen(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise http.client.IncompleteRead(b"x" * 10, 5)
        return Reply()

    monkeypatch.setattr(rt.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(rt, "sleep", lambda seconds: None)
    assert rt.GitHub("o/r", "t").get("actions/runs/1/jobs") == {"ok": True}
    assert len(calls) == 2


# ---- the speed check ----


def speeds(monkeypatch, installs, **by_install):
    """Each named install answers GET SPEED_PATH with {release, since, now, routes}; the rest go to `installs`."""
    plain = rt.rollout.call

    def call(target, method, path, body=None, key=True):
        if method == "GET" and path.startswith(rt.SPEED_PATH + "?") and target["name"] in by_install:
            assert path.endswith("?base=0.7.499"), path  # against the release stable runs
            answers = by_install[target["name"]]
            return 200, answers.pop(0) if len(answers) > 1 else answers[0]
        return plain(target, method, path, body, key)

    monkeypatch.setattr(rt.rollout, "call", call)


def route(name, before, after, n_before=100, n_after=100):
    return {"route": name, "before": {"n": n_before, "p95": before}, "after": {"n": n_after, "p95": after}}


ROUTES = [
    route("GET /api/v2/threads/rail", 300, 900),  # three times slower: a regression
    route("GET /api/v2/needs-you", 1200, 1300),  # over the target, not slower
    route("GET /api/v2/tasks", 10, 30),  # three times slower, but 20 ms: noise
    route("GET /api/v2/bots", 301, 735),  # buckets 1.25x wide: 735 is anything above 588, maybe 1.96x
    route("POST /api/v2/inbound/wait", 100, 20000),  # waits for mail on purpose
    route("GET /api/v2/health", 100, 5000, n_after=10),  # too few requests to judge
    route("GET /api/v2/tool-proxy/{tool_id}/{path:path}", 100, 8000),  # a vendor's time
    route("GET /", 10, 2000),  # not the API
]


def test_a_route_twice_as_slow_on_the_canary_holds_stable_and_routes_over_1s_are_listed(installs, monkeypatch):
    gh = FakeGitHub()
    approval_for(gh, "v0.7.500", approved_by="chris")
    speeds(
        monkeypatch,
        installs,
        canary=[{"release": "0.7.500", "base": "0.7.499", "since": 1000, "now": 1600, "routes": ROUTES}],
    )
    with pytest.raises(rt.Fail, match=r"holding, the canary answers 1 route\(s\).*rail p95 900 ms, was 300 ms"):
        rt.promote(gh, ENV)
    assert installs["updated"] == []
    over = next(line for line in rt.LOG if "over 1000 ms" in line)
    assert "rail 900" not in over and "needs-you 1300 ms (100 requests)" in over
    assert "health" not in over and "tool-proxy" not in over and "GET / " not in over and "inbound" not in over
    assert not any("bots p95" in line for line in rt.LOG)
    # A person can let it through once, with the repository variable.
    assert rt.promote(gh, dict(ENV, RELEASE_SPEED_HOLD="off")) == ("v0.7.500", "v0.7.499")
    assert installs["updated"] == [("stable", "0.7.500")]


def test_two_slow_requests_of_a_few_never_hold_stable_and_a_slower_median_does(installs, monkeypatch):
    """Under 100 requests a p95 is the few slowest ones: the medians are compared. An install that sends none still
    has its p95 compared."""
    gh = FakeGitHub()
    approval_for(gh, "v0.7.500", approved_by="chris")
    answer = {"release": "0.7.500", "base": "0.7.499", "since": 1000, "now": 1600}

    def few(p50, p95, n=36):
        return {
            "route": "GET /api/v2/tasks",
            "before": {"n": 1400, "p50": 40, "p95": 301},
            "after": {"n": n, "p50": p50, "p95": p95},
        }

    for slower, said in ((few(400, 1100), "p50 400 ms, was 40 ms"), (few(30, 1100, n=100), "p95 1100 ms, was 301 ms")):
        speeds(monkeypatch, installs, canary=[dict(answer, routes=[slower])])
        with pytest.raises(rt.Fail, match=said):
            rt.promote(gh, ENV)
    assert installs["updated"] == []
    speeds(monkeypatch, installs, canary=[dict(answer, routes=[few(30, 1100)])])
    assert rt.promote(gh, ENV) == ("v0.7.500", "v0.7.499")
    assert any("over 1000 ms at p95: GET /api/v2/tasks 1100 ms (36 requests)" in line for line in rt.LOG)


def test_the_check_waits_until_the_canary_has_run_the_release_a_few_minutes(installs, monkeypatch):
    gh = FakeGitHub()
    approval_for(gh, "v0.7.500", approved_by="chris")
    slept = []
    monkeypatch.setattr(rt, "sleep", slept.append)
    early = {"release": "0.7.500", "base": "0.7.499", "since": 1000, "now": 1060, "routes": []}
    later = dict(early, now=1000 + rt.SPEED_AFTER, routes=ROUTES[1:])
    speeds(monkeypatch, installs, canary=[early, later])
    assert rt.promote(gh, ENV) == ("v0.7.500", "v0.7.499")
    assert slept[0] == rt.SPEED_AFTER - 60 and installs["updated"] == [("stable", "0.7.500")]  # then update polls
    assert any(
        "canary, 6 minutes on v0.7.500 against v0.7.499, 3 routes: none twice as slow" in line for line in rt.LOG
    )


def test_an_empty_baseline_is_reported_as_not_compared_never_as_none_slower(installs, monkeypatch):
    """The canary kept no requests from the hour it last ran the base release (its flight recorder file was new):
    the routes can be measured, not compared, and the log says so."""
    gh = FakeGitHub()
    approval_for(gh, "v0.7.500", approved_by="chris")
    unseen = [dict(r, before={"n": 0, "p95": None}) for r in ROUTES[1:]]
    answer = {
        "release": "0.7.500",
        "base": "0.7.499",
        "since": 1000,
        "now": 1600,
        "routes": unseen,
        "baseline": "empty",
    }
    speeds(monkeypatch, installs, canary=[answer])
    assert rt.promote(gh, ENV) == ("v0.7.500", "v0.7.499")
    line = next(line for line in rt.LOG if line.startswith("Speed: canary,"))
    assert line.endswith("3 routes: no v0.7.499 baseline recorded; comparison not checked") and "none twice" not in line


@pytest.mark.parametrize(
    "routes, extra, ending",
    [
        # Only a route not judged (it waits on purpose) has requests from before: nothing judged was compared.
        ([dict(r, before={"n": 0, "p95": None}) for r in ROUTES[1:4]] + [ROUTES[4]], {}, "comparison not checked"),
        ([], {"flight_db": "unreadable"}, "its flight recorder file is unreadable; not checked"),
    ],
    ids=["no-judged-baseline", "recorder-unreadable"],
)
def test_a_speed_answer_with_nothing_to_compare_says_not_checked(installs, monkeypatch, routes, extra, ending):
    gh = FakeGitHub()
    approval_for(gh, "v0.7.500", approved_by="chris")
    answer = {"release": "0.7.500", "base": "0.7.499", "since": 1000, "now": 1600, "routes": routes, **extra}
    speeds(monkeypatch, installs, canary=[answer])
    assert rt.promote(gh, ENV) == ("v0.7.500", "v0.7.499")
    line = next(line for line in rt.LOG if line.startswith("Speed: canary,"))
    assert line.endswith(ending) and "none twice" not in line, line


def test_a_hold_put_on_while_the_check_waits_still_holds_stable(installs, monkeypatch):
    gh = FakeGitHub()
    approval_for(gh, "v0.7.500", approved_by="chris")
    early = {"release": "0.7.500", "base": "0.7.499", "since": 1000, "now": 1060, "routes": []}
    speeds(monkeypatch, installs, canary=[early, dict(early, now=2000, routes=ROUTES[1:])])
    monkeypatch.setattr(rt, "sleep", lambda seconds: installs["canary"].update(state="rolled_back"))
    with pytest.raises(rt.Fail, match="the canary's last update is rolled_back"):
        rt.promote(gh, ENV)
    assert installs["updated"] == []


@pytest.mark.parametrize(
    "answer",
    [{"release": "0.7.500", "base": "0.7.499", "since": 1000, "routes": []}, {"release": "0.7.500", "routes": "x"}],
    ids=["no-clock", "not-a-list"],
)
def test_a_malformed_speed_answer_is_not_checked_and_never_waits(installs, monkeypatch, answer):
    gh = FakeGitHub()
    approval_for(gh, "v0.7.500", approved_by="chris")
    slept = []
    monkeypatch.setattr(rt, "sleep", slept.append)
    speeds(monkeypatch, installs, canary=[answer])
    assert rt.promote(gh, ENV) == ("v0.7.500", "v0.7.499")
    assert rt.SPEED_AFTER - 60 not in slept and any("cannot be read; not checked" in line for line in rt.LOG)


def test_a_speed_answer_that_cannot_be_read_never_holds_stable(installs):
    # The fake installs answer the speed route with their update status: no routes, as a release without the route.
    gh = FakeGitHub()
    approval_for(gh, "v0.7.500", approved_by="chris")
    assert rt.promote(gh, ENV) == ("v0.7.500", "v0.7.499")
    assert any("canary's speed on v0.7.500 against v0.7.499 cannot be read; not checked" in line for line in rt.LOG)


def test_a_cancelled_web_journeys_job_is_its_own_failure_never_fail_fast():
    """Fail fast cancels only the gate's matrix; the web journeys run beside it, so a cancel there (its own timeout, a
    lost VM) is a failure the run names, never one fail fast left out."""
    quick = {"conclusion": "cancelled", "started_at": "2026-11-25T10:00:00Z", "completed_at": "2026-11-25T10:05:00Z"}
    assert rt.fail_fast_cancelled({**quick, "name": "python-3"})
    assert not rt.fail_fast_cancelled({**quick, "name": "web-journeys"})
    assert not rt.fail_fast_cancelled({**quick, "name": "web-journeys-2"})


def test_ops_issues_repo_routes_issue_calls_and_keeps_code_and_permission_calls_on_main_repo(monkeypatch):
    seen = []

    class Reply:
        def __init__(self, status, data, link=""):
            self.status, self._raw, self.headers = status, json.dumps(data).encode(), {"Link": link}

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def urlopen(request, timeout=30):
        seen.append((request.get_method(), request.full_url, request.get_header("Authorization")))
        url = request.full_url
        if request.get_method() == "POST" and url.endswith("/issues"):
            return Reply(201, {"number": 88})
        if request.get_method() == "POST" and url.endswith("/comments"):
            return Reply(201, {"id": 1})
        if "labels=release-approval" in url and "&page=2" not in url:
            return Reply(
                200,
                [{"number": 1}],
                '<https://api.github.example/repos/ticoteam/tico-internal/issues?labels=release-approval&page=2>; rel="next"',
            )
        if "&page=2" in url:
            return Reply(200, [{"number": 2}])
        if url.endswith("/commits/main"):
            return Reply(200, {"sha": C})
        if "/collaborators/" in url:
            return Reply(200, {"permission": "write"})
        if url.endswith("/issues/88"):
            return Reply(200, {"number": 88, "body": "ok"})
        if "/comments" in url:
            return Reply(200, [{"body": "last"}])
        return Reply(200, [])

    monkeypatch.setattr(rt.urllib.request, "urlopen", urlopen)
    gh = rt.GitHub.from_env(
        {
            "GITHUB_REPOSITORY": "ticoteam/tico",
            "GITHUB_TOKEN": "code_tok",
            "OPS_ISSUES_REPO": "ticoteam/tico-internal",
            "OPS_ISSUES_TOKEN": "ops_tok",
        }
    )
    gh.api = "https://api.github.example"

    assert gh.head("main") == C
    assert gh.permission("chris") is True
    assert gh.issues(rt.ISSUE_LABEL) == []
    assert [i["number"] for i in gh.approval_issues()] == [1, 2]
    assert gh.issue(88)["number"] == 88
    assert gh.issue_events(88) == []
    assert gh.issue_comments(88) == [{"body": "last"}]
    gh.ensure_label(rt.ISSUE_LABEL, "d93f0b", "desc")
    assert gh.create_issue("t", "b", [rt.ISSUE_LABEL]) == {"number": 88}
    assert gh.edit(88, "b2") == {"number": 88, "body": "ok"}
    assert gh.last_text({"number": 88, "comments": 1}) == "last"
    gh.comment(88, "hi")
    gh.close(88)

    code_calls = [(m, u, a) for m, u, a in seen if "/repos/ticoteam/tico/" in u]
    ops_calls = [(m, u, a) for m, u, a in seen if "/repos/ticoteam/tico-internal/" in u]
    assert len(code_calls) == 2 and all(a == "Bearer code_tok" for _, _, a in code_calls)
    assert len(ops_calls) == 12 and all(a == "Bearer ops_tok" for _, _, a in ops_calls)


def test_ops_issues_defaults_to_github_repository_and_token_when_unset():
    for ops_repo in ("", "  ", "ticoteam/tico"):
        gh = rt.GitHub.from_env(
            {
                "GITHUB_REPOSITORY": "ticoteam/tico",
                "GITHUB_TOKEN": "code_tok",
                "OPS_ISSUES_REPO": ops_repo,
                "OPS_ISSUES_TOKEN": "ops_tok",
            }
        )
        assert gh.repo == "ticoteam/tico" and gh.issues_repo == "ticoteam/tico"
        assert gh.token == "code_tok" and gh.issues_token == "code_tok"
        assert gh._issues_client() is gh


@pytest.mark.parametrize("command", ["step", "promote", "hotfix"])
def test_nothing_is_released_without_the_ops_issues_token(command, monkeypatch, capsys):
    """Dec 30: v0.7.2 was tagged and published, and then its blockers could not be read."""
    asked = []
    monkeypatch.setattr(rt.GitHub, "call", lambda self, method, path, *a, **k: asked.append((method, path)))
    env = {
        "GITHUB_REPOSITORY": "ticoteam/tico",
        "GITHUB_TOKEN": "code_tok",
        "OPS_ISSUES_REPO": "ticoteam/tico-internal",
    }
    for token in ({}, {"OPS_ISSUES_TOKEN": " "}):
        assert rt.main([command, "--reason", "r"], env={**env, **token}) == 1
    assert asked == []
    assert "OPS_ISSUES_TOKEN is missing" in "".join(capsys.readouterr())

    def expired(self, method, path, *a, **k):
        asked.append((self.repo, method, path.split("?")[0]))
        return 401, {"message": "Bad credentials"}, ""

    monkeypatch.setattr(rt.GitHub, "call", expired)
    assert rt.main([command, "--reason", "r"], env={**env, "OPS_ISSUES_TOKEN": "old"}) == 1
    assert asked == [("ticoteam/tico-internal", "GET", "issues")]
    assert "OPS_ISSUES_TOKEN does not work" in "".join(capsys.readouterr())


def test_workflows_pass_ops_issues_env_and_use_from_env_in_fallbacks():
    train = yaml.safe_load((rt.ROOT / ".github/workflows/train.yml").read_text())
    guard_step = next(s for s in train["jobs"]["guard"]["steps"] if s.get("id") == "guard")
    for env in (guard_step["env"], train["jobs"]["train"]["env"]):
        assert env["OPS_ISSUES_REPO"] == "${{ vars.OPS_ISSUES_REPO }}"
        assert env["OPS_ISSUES_TOKEN"] == "${{ secrets.OPS_ISSUES_TOKEN }}"
    fallback = next(
        s for s in train["jobs"]["train"]["steps"] if s.get("name") == "Report a train step that did not finish"
    )
    assert "GitHub.from_env" in fallback["run"]

    hotfix = yaml.safe_load((rt.ROOT / ".github/workflows/hotfix.yml").read_text())
    assert hotfix["jobs"]["hotfix"]["env"]["OPS_ISSUES_REPO"] == "${{ vars.OPS_ISSUES_REPO }}"
    assert hotfix["jobs"]["hotfix"]["env"]["OPS_ISSUES_TOKEN"] == "${{ secrets.OPS_ISSUES_TOKEN }}"
    hf_fallback = next(
        s for s in hotfix["jobs"]["hotfix"]["steps"] if s.get("name") == "Report a hotfix that did not finish"
    )
    assert "GitHub.from_env" in hf_fallback["run"]

    main_red = yaml.safe_load((rt.ROOT / ".github/workflows/main-red.yml").read_text())
    for job_name in ("alarm", "bisect"):
        step = next(s for s in main_red["jobs"][job_name]["steps"] if "main_red.py" in str(s.get("run", "")))
        assert step["env"]["OPS_ISSUES_REPO"] == "${{ vars.OPS_ISSUES_REPO }}"
        assert step["env"]["OPS_ISSUES_TOKEN"] == "${{ secrets.OPS_ISSUES_TOKEN }}"

    release = yaml.safe_load((rt.ROOT / ".github/workflows/release.yml").read_text())
    report = next(
        s for s in release["jobs"]["electron-assets"]["steps"] if s.get("name") == "Report desktop asset upload failure"
    )
    assert report["env"]["OPS_ISSUES_REPO"] == "${{ vars.OPS_ISSUES_REPO }}"
    assert report["env"]["OPS_ISSUES_TOKEN"] == "${{ secrets.OPS_ISSUES_TOKEN }}"
    assert 'if [ -n "$ops_repo" ] && [ "$ops_repo" != "$GITHUB_REPOSITORY" ]; then' in report["run"]

    ci = yaml.safe_load((rt.ROOT / ".github/workflows/ci.yml").read_text())
    owner_step = next(s for s in ci["jobs"]["main-red"]["steps"] if "tell_release_owner.sh" in str(s.get("run", "")))
    assert owner_step["env"]["OPS_ISSUES_REPO"] == "${{ vars.OPS_ISSUES_REPO }}"
    assert owner_step["env"]["OPS_ISSUES_TOKEN"] == "${{ secrets.OPS_ISSUES_TOKEN }}"


CEILING_LOG = "2026-12-07T22:32:42.2096662Z ##[error]12 full runs today; ceiling reached\n"


@pytest.mark.parametrize(
    "case, ceiling, log, incremental, held",
    [
        ("v0.6.471 ceiling stop", "failure", CEILING_LOG, False, "true"),
        (
            "ceiling job error",
            "failure",
            "gh: Server Error (HTTP 502)\n##[error]Process completed with exit code 1.\n",
            False,
            "false",
        ),
        ("validation failed", "success", "", False, "false"),
        ("incremental", "failure", CEILING_LOG, True, "false"),
    ],
)
def test_ceiling_held_tells_ci_yml_a_hold_only_on_the_ceilings_own_message(
    monkeypatch, tmp_path, case, ceiling, log, incremental, held
):
    """ci.yml's main-red job skips the Release Owner hand-off only on `held=true` (run 47935159264, v0.6.471)."""
    gh = rt.GitHub("ticoteam/tico", "token")
    title = rt.title(C, "v0.6.471", "v0.6.470", B if incremental else None)
    monkeypatch.setattr(gh, "get", lambda path: {"id": 47935159264, "display_title": title, "conclusion": None})
    monkeypatch.setattr(
        gh, "pages", lambda path, key=None, limit=10: [{"id": 5, "name": "ceiling", "conclusion": ceiling}]
    )
    monkeypatch.setattr(gh, "job_log", lambda job_id: log)
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert rt.cmd_ceiling_held(gh, 47935159264) == 0
    assert out.read_text() == "held=%s\n" % held, case


def test_ceiling_held_sets_no_output_when_the_run_cannot_be_read(monkeypatch, tmp_path):
    """Only positive evidence holds: a read error fails the step (continue-on-error), and the Release Owner is told."""
    gh = rt.GitHub("ticoteam/tico", "token")

    def fail(path):
        raise rt.Fail("GitHub GET actions/runs/9: 502 Server Error")

    monkeypatch.setattr(gh, "get", fail)
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    with pytest.raises(rt.Fail):
        rt.cmd_ceiling_held(gh, 9)
    assert not out.exists()


def test_release_train_runs_directly_without_pythonpath():
    """GitHub Actions invokes `python3 scripts/release_train.py guard` with no PYTHONPATH in sparse checkouts."""
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, str(rt.ROOT / "scripts/release_train.py"), "--help"],
        cwd=str(rt.ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
