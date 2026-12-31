#!/usr/bin/env python3
"""Tico's own release train (docs/releasing.md#the-release-train). The canary (Tico Team) takes each green candidate
automatically. Stable (TIDY) takes a canary release once it is approved: by a person, or by the Release Owner when no
person is needed (docs/releasing.md#approval).

    python3 scripts/release_train.py guard              should the release job run for this event (read-only)
    python3 scripts/release_train.py step               act: promote the approved release, then ship a green candidate or
                                                        validate main
    python3 scripts/release_train.py promote            canary -> stable, when the canary's release is approved
    python3 scripts/release_train.py hotfix --reason "..." [--sha SHA] [--promote-stable true|false]
                                                [--override-hold true|false]
    python3 scripts/release_train.py status             what canary and stable run, the approvals, the next step
    python3 scripts/release_train.py notes BASE HEAD    the release notes for HEAD since BASE (read-only)

The workflows (.github/workflows/train.yml, hotfix.yml) call it. Environment:

    GITHUB_TOKEN, GITHUB_REPOSITORY        the Actions token and repository
    OPS_ISSUES_REPO, OPS_ISSUES_TOKEN      optional repository and token for ops issues (release-train,
                                           release-blocker, release-approval); default to GITHUB_REPOSITORY/TOKEN
    GITHUB_EVENT_NAME                      schedule, push, workflow_run or workflow_dispatch
    SCHEDULE                               schedule only: the cron that fired (the backstop)
    RUN_EVENT, RUN_CONCLUSION, RUN_TITLE,  workflow_run only: the Release validation run that finished
    RUN_URL
    VALIDATION_RUN                         workflow_dispatch only: the id of the Release validation run on main that
                                           just finished. ci.yml's last job dispatches the train with it, because a run
                                           the train dispatched with GITHUB_TOKEN never fires workflow_run. Such a
                                           dispatch counts as that finished run, not as a manual run
    CANARY_URL, CANARY_UPDATE_KEY          the canary install (Tico Team) and its update key (docs/service-keys.md)
    STABLE_URL, STABLE_UPDATE_KEY          the stable install and its update key
    RELEASE_HOLD                           any value holds promotion to stable (a hotfix too, unless override_hold)
    RELEASE_TRAINS                         `on` lets schedules, pushes and finished runs act; a manual run always acts
                                           (a dispatch naming VALIDATION_RUN is a finished run, not a manual one)
    RELEASE_NEEDS_PERSON                   `on`: every release waits for a person's approval. Anything else (the
                                           default): only cut-short notes need a person
    GITHUB_ACTOR                           hotfix only: who overrode a hold

Approval: the candidate on the canary has an issue, "Release vX.Y.Z: awaiting approval" (label release-approval), whose
body is its release notes. A candidate waiting for a person can reuse the previous waiting issue. A person with write
access approves by adding the `approved` label or commenting `/approve` (a bot or app never counts). With
RELEASE_NEEDS_PERSON off, a release whose notes are complete is approved automatically, High risk items included (its
notes still list them). The `hold` label keeps it from stable. Promotion takes an approved,
healthy canary release to stable and closes its issue. Superseded issues close too, with the reason in their body.

There are four daily PT cut windows (07:00, 11:00, 15:00 and 21:00 America/Los_Angeles): the first push or tick in a
fresh window validates main's head in full whenever main has moved past the newest release and no candidate is in
flight. A release is published as not latest and marked latest (the GitHub release and the images' `latest` tags) only
once stable runs it healthy (falling back to the canary only when STABLE is unconfigured), so new installs, update
checks and desktop apps only follow releases stable is running healthy. Risky releases (migrations, runner wire contract
changes, or High risk notes) dwell 15 minutes on the canary before promoting to stable. The image tags move with
`docker buildx imagetools` (the workflow logs in to ghcr.io first). Nothing is stored: every run works the state out
from GitHub. Installs are read and updated only through
the routes an update key reaches (GET and POST /api/v2/system/update, POST /api/v2/system/update/check;
backend/service_keys.py), never /healthz, which a proxy may not route. The HTTP helper is the Release Owner's
(templates/catalog/release-notes-writer/software/rollout.py). Standard library only.
"""

import argparse
import functools
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
ROLLOUT_PATH = ROOT / "templates/catalog/release-notes-writer/software/rollout.py"
NOTES_PATH = ROOT / "scripts/release_notes.py"
LOS_ANGELES = ZoneInfo("America/Los_Angeles")  # times in the log read as the team's clock
CUT_HOURS = (7, 11, 15, 21)  # 4x/day PT cut windows (America/Los_Angeles)
DAILY_FULL_CAP = 20  # ci.yml's hard backstop
DAILY_FULL_PRECHECK = 19  # pre-check below ci.yml's 20/day UTC ceiling so manual/hotfix runs keep headroom
# A backstop for a missed event (a workflow_run that does not fire, say): it takes a step like a push does, and runs the
# job for a release waiting for stable or for latest. Minutes 5, 25 and 45.
BACKSTOP_CRON = "5-59/20 * * * *"
STABLE_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
PAGE_SECURITY_MARKER = ".browser-security-release"
CLEAN_PAGES_SUFFIX = " (no previous page files)"
TITLE = re.compile(r"^Validate ([0-9a-f]{40}) as (v\S+) from (v\S+)(?: \(incremental on ([0-9a-f]{40})\))?$")
UNFINISHED = {"queued", "pending", "waiting", "requested", "in_progress"}
# A candidate that did not pass: refused, or cancelled. Main's head is not validated again until the next push (or a
# manual run), and the run is reported once.
FAILED = {"failure", "cancelled", "timed_out", "startup_failure", "action_required"}
ISSUE_LABEL = "release-train"
BLOCKER_LABEL = "release-blocker"
# ci.yml's ceiling: 20 full validations a UTC day, manual ones included. A run it stops is a hold, not a failure.
CEILING_HOLD = "Full runs: ceiling reached (20/day) · next after 00:00 UTC"
CEILING_ERROR = re.compile(r"^(?:\S+ )?##\[error\]\d+ full runs today; ceiling reached$", re.MULTILINE)
APPROVAL_LABEL = "release-approval"
APPROVED = "approved"
HOLD = "hold"
WRITE_LEVELS = ("admin", "maintain", "write")  # the repository roles that may approve
APPROVAL_TITLE = re.compile(r"^Release (v\d+\.\d+\.\d+): awaiting approval$")
# How a release is approved when no person is needed: RELEASE_NEEDS_PERSON is not `on` and the notes are complete. The
# issue says so when stable takes it.
AUTO_APPROVED = "approved automatically (RELEASE_NEEDS_PERSON is off)"
APPROVE_FOOTER = (
    "---\n"
    "Approve: a person with write access adds the `approved` label or comments `/approve`. Hold: add the `hold` label.\n"
    "With RELEASE_NEEDS_PERSON off, a release whose notes are complete is approved automatically, High risk items"
    " included. Notes that were cut short wait for a person.\n"
    "Stable (TIDY) takes an approved release at the next train run (the backstop runs every 20 minutes), unless it is"
    " held or a health check fails."
)
RELEASE_WAIT = 90 * 60
VALIDATION_WAIT = 150 * 60
DISPATCH_WAIT = 120
UPDATE_WAIT = 30 * 60  # the updater pulls, snapshots, restarts and checks health, or rolls back
UPDATE_PATH = "/api/v2/system/update"
# Reads of an install's update status before it counts as unreadable, POLL apart: on Nov 18 single reads of stable
# (TIDY) went unanswered about one train step in two while it was up, and each such miss failed the whole step.
READ_TRIES = 3
POLL = 20
# How often a wait reads again once the train has asked for something: an install's update status while it updates
# (the canary reported healthy up to 20 s before the train saw it), and GitHub, for the release it started or the
# validation run it dispatched (two reads a poll). READ_TRIES' retries of an unreadable status stay POLL apart.
UPDATE_POLL = 5
# How long stable's status is read, after an update request whose answer does not say whether it started (a 5xx or no
# answer), for that update under way before the step says it is uncertain. Nov 30: stable answered 503 busy to v0.6.422
# and was running it 47 seconds later (its hub starts the updater before it records the update).
RECONCILE_WAIT = 3 * 60
GITHUB_POLL = 5
# The speed check (backend/flight.py `update_speed`): each route's p95 since an install took a release against the day
# before. A route answering SPEED_SLOWER times slower, with SPEED_MIN requests in both windows and at least
# SPEED_FLOOR_MS more, holds stable when the canary shows it; any route over SPEED_TARGET_MS at p95 is listed. With
# under SPEED_TAIL requests in a window a p95 is its few slowest requests, so the medians are compared instead. The
# canary runs the release SPEED_AFTER seconds first, so its routes have requests to compare.
SPEED_PATH = UPDATE_PATH + "/speed"
SPEED_AFTER = 6 * 60
RISKY_DWELL = 15 * 60  # minimum canary dwell for migrations, runner wire changes or High risk notes
SPEED_MIN = 30
SPEED_TAIL = 100
SPEED_SLOWER = 2.0
SPEED_FLOOR_MS = 200
SPEED_TARGET_MS = 1000
# The flight recorder's p50 and p95 are the upper edge of a bucket 1.25x wide: a route counts as SPEED_SLOWER only when
# its bucket's lower edge is, so rounding never makes 1.96x look like 2.4x.
SPEED_BUCKET = 1.25
# Not judged: routes whose time is mostly another service's (a vendor behind the tool proxy, GitHub's token minting,
# a model provider, HQ, a live Gmail or calendar read, a fetched page), routes that wait on purpose (the inbound mail
# long poll), and pages that are not the API. The event streams are judged: the flight recorder times a streamed
# answer to its first byte, which is its setup.
SPEED_OUTSIDE = (
    "/inbound/wait",
    "/tool-proxy/",
    "/github/token",
    "/repositories/token",
    "/model-subscriptions/",
    "/runner-model-subscription-refresh",
    "/support/tickets/refresh",
    "/mail/messages",
    "/calendar/events",
)
REPUBLISH_AFTER = timedelta(minutes=30)  # a tag still unpublished this long after its Release run started
RELEASE_RUNS = 2  # the first Release run on a tag, and one more
IMAGES = ("tico", "tico-runner", "tico-updater")
REGISTRY = "ghcr.io/ticoteam"
SKEW = timedelta(seconds=60)  # GitHub's timestamps and this clock can differ a little


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    # Registered before it runs: a dataclass looks its module up in sys.modules while the module executes (Python 3.12).
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


INCREMENT_PATH = ROOT / "scripts/release_increment.py"
RED_JOB = re.compile(r"(python|browser)-\d+")  # the jobs whose logs name the tests that failed (release_increment)
# A cancelled gate part that ran this long ran into its own timeout (ci.yml gate: timeout-minutes 45), not fail fast.
FAIL_FAST_UNDER = timedelta(minutes=40)

rollout = _load("tico_rollout", ROLLOUT_PATH)
release_notes = _load("tico_release_notes", NOTES_PATH)
increment = _load("tico_release_increment", INCREMENT_PATH)
release_floor = _load("tico_release_floor", ROOT / "backend/release_floor.py")


def sleep(seconds):
    """Every wait goes through here (tests replace it)."""
    time.sleep(seconds)


class Fail(Exception):
    """A step failed: it is reported on the release-train issue. `status` is the HTTP code of a GitHub call that failed.
    `unsent`: an install update that failed before its update request reached the updater, or that the updater refused
    (update_install), so the install still runs what it ran; any other failed update may have taken."""

    def __init__(self, message, status=None, unsent=False):
        super().__init__(message)
        self.status, self.unsent = status, unsent


# ---- versions, titles and the clock ----


def parse_version(tag):
    """(major, minor, patch) for a stable vX.Y.Z tag; None for anything else (prereleases included)."""
    match = STABLE_TAG.match(str(tag or ""))
    return tuple(int(part) for part in match.groups()) if match else None


def newest_stable(tags):
    stable = [tag for tag in tags if parse_version(tag)]
    return max(stable, key=parse_version) if stable else None


def next_patch(tag):
    major, minor, patch = parse_version(tag)
    return "v%d.%d.%d" % (major, minor, patch + 1)


# The release line main is on: loaded from the leaf release_baselines module via _load() so running
# `python3 scripts/release_train.py ...` without PYTHONPATH works in sparse GitHub Actions checkouts, and contract
# checks can read LINE without importing release_train (and transitively pr_checks).
LINE = _load("tico_release_baselines", ROOT / "scripts/release_baselines.py").LINE


def off_line(newest):
    """Why the train cuts nothing after `newest`: main is on a newer line than it (LINE), or None."""
    if parse_version(newest)[:2] >= LINE:
        return None
    return "main is on %d.%d and the newest release is %s: tag v%d.%d.0 by hand (docs/releasing.md#a-new-line)" % (
        *LINE,
        newest,
        *LINE,
    )


def title(sha, version, previous, anchor=None, *, omit_previous_page_assets=False):
    """Release validation's run-name identifies its candidate, upgrade base and page asset mode."""
    label = "Validate %s as %s from %s" % (sha, version, previous)
    if anchor:
        label += " (incremental on %s)" % anchor
    return label + CLEAN_PAGES_SUFFIX if omit_previous_page_assets else label


def clean_pages(text):
    return str(text or "").endswith(CLEAN_PAGES_SUFFIX)


def parse_title(text):
    match = TITLE.fullmatch(str(text or "").removesuffix(CLEAN_PAGES_SUFFIX))
    return match.group(1, 2, 3) if match else None


def parse_anchor(text):
    """The anchor commit an incremental validation builds on, or None for a full one (or a title that is not one)."""
    match = TITLE.fullmatch(str(text or "").removesuffix(CLEAN_PAGES_SUFFIX))
    return match.group(4) if match else None


def as_tag(release):
    plain = rollout.plain(release)
    return "v" + plain if plain else ""


def parse_time(text):
    try:
        parsed = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def parse_since(value):
    """A release-history `since` timestamp: epoch seconds (as backend/releases.py writes) or ISO-8601 string."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    return parse_time(value)


def current_cut_window(now):
    """Start of the active PT cut window (07:00, 11:00, 15:00, 21:00 America/Los_Angeles), falling back to yesterday's
    21:00 before 07:00. Constructs wall-clock times directly in LOS_ANGELES (far outside DST transition hours)."""
    local = now.astimezone(LOS_ANGELES)
    eligible = [hour for hour in CUT_HOURS if hour <= local.hour]
    if eligible:
        return datetime(local.year, local.month, local.day, eligible[-1], tzinfo=LOS_ANGELES)
    prev = (local - timedelta(days=1)).date()
    return datetime(prev.year, prev.month, prev.day, CUT_HOURS[-1], tzinfo=LOS_ANGELES)


def canary_since(status, version):
    """When the canary started running `version`, from GET /api/v2/system/update `history`, or None."""
    want = rollout.plain(version)
    for entry in reversed(status.get("history") or []):
        if isinstance(entry, dict) and rollout.plain(entry.get("version")) == want:
            parsed = parse_since(entry.get("since"))
            if parsed is not None:
                return parsed
    return None


def changed_between(have, want, gh=None, root=ROOT):
    """Changed file paths between two refs (tags or SHAs), or None when the diff cannot be read."""
    done = subprocess.run(
        ["git", "diff", "--name-only", have, want], cwd=root, capture_output=True, text=True, check=False
    )
    if done.returncode == 0:
        return [line for line in done.stdout.splitlines() if line]
    if gh is not None:
        # A tag created via GitHub API in this same step is not in local refs yet, though its commit is.
        have_ref = gh.tag_commit(have) or have
        want_ref = gh.tag_commit(want) or want
        if (have_ref, want_ref) != (have, want):
            done = subprocess.run(
                ["git", "diff", "--name-only", have_ref, want_ref],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            if done.returncode == 0:
                return [line for line in done.stdout.splitlines() if line]
    return None


def is_backstop(env):
    return env.get("GITHUB_EVENT_NAME") == "schedule" and env.get("SCHEDULE") == BACKSTOP_CRON


def hhmm(when):
    """A time as the Los Angeles clock shows it, such as 07:30 PST."""
    return when.astimezone(LOS_ANGELES).strftime("%H:%M %Z")


def reason_ok(reason):
    """A hotfix says why in a sentence: at least 15 characters and 3 words."""
    text = " ".join(str(reason or "").split())
    return len(text) >= 15 and len(text.split()) >= 3


# ---- GitHub ----


def fail_fast_cancelled(job):
    """Whether a cancelled gate part was cut short by fail fast rather than stopped by its own 45-minute timeout, which
    GitHub also reports as cancelled: a part that ran out its time hung, a failure nobody can name, and stays one."""
    # The web journeys are outside the gate's matrix (and their own never fails fast): fail fast never cancels them, so
    # their cancel is their own.
    if job.get("conclusion") != "cancelled" or increment.WEB_JOB.fullmatch(job.get("name") or ""):
        return False
    started, completed = parse_time(job.get("started_at")), parse_time(job.get("completed_at"))
    return started is None or completed is None or completed - started < FAIL_FAST_UNDER


def validation_record(run):
    """A Release validation run as the incremental decisions read it (release_increment.anchor_of and red_since)."""
    parsed = parse_title(run.get("display_title"))
    run_id = run.get("id") if run.get("id") is not None else run.get("html_url")
    return {
        "id": run_id,
        "sha": parsed[0] if parsed else "",
        "previous": parsed[2] if parsed else "",
        "status": run.get("status"),
        "conclusion": run.get("conclusion"),
        "finished": parse_time(run.get("updated_at")),
        "url": run.get("html_url") or "",
        "incremental": parse_anchor(run.get("display_title")) is not None,
    }


def full_validations_on(runs, day):
    # ci.yml's ceiling excludes any dispatch title with this marker, even if its anchor is invalid.
    return sum(
        1
        for run in runs
        if (run.get("created_at") or "").startswith(day) and " (incremental on " not in (run.get("display_title") or "")
    )


def ceiling_stops(gh, runs, now):
    """The day's validation runs that ci.yml's ceiling stopped: failed runs created on this UTC day whose ceiling job said
    so. The count only grows until 00:00 UTC, so one stopped today means the day's ceiling is reached. The ceiling counts
    and stops full validations only, so an incremental run's jobs are never read (each read is a few seconds, and most
    of a day's runs are incremental)."""
    day = now.astimezone(timezone.utc).strftime("%Y-%m-%d")
    return [
        run
        for run in runs
        if (run.get("created_at") or "").startswith(day)
        and run.get("conclusion") == "failure"
        and ceiling_held(gh, run)
    ]


def ceiling_held(gh, run):
    """Whether ci.yml's ceiling stopped this full validation before any part ran: a hold until 00:00 UTC, not a failed
    validation. Only the ceiling job's own message counts (GitHub.ceiling_stopped); an error, a skipped check or a run
    that cannot be read is no hold. The ceiling never stops an incremental run, so its jobs are not read."""
    return parse_anchor(run.get("display_title")) is None and gh.ceiling_stopped(run)


def receipt_from_zip(data):
    """run.json from a release-validation report artifact's zip: {} when it has none, None when it cannot be read."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if "run.json" not in archive.namelist():
                return {}
            receipt = json.loads(archive.read("run.json"))
    except (zipfile.BadZipFile, ValueError, KeyError):
        return None
    return receipt if isinstance(receipt, dict) else None


class GitHub:
    """The few REST calls the release jobs make, with the Actions token."""

    def __init__(self, repo, token, api="https://api.github.com", issues_repo=None, issues_token=None):
        self.repo, self.token, self.api = repo, token, api.rstrip("/")
        self.issues_repo = (issues_repo or "").strip() or repo
        self.issues_token = ((issues_token or "").strip() or token) if self.issues_repo != repo else token

    @classmethod
    def from_env(cls, env, default_repo="ticoteam/tico"):
        return cls(
            env.get("GITHUB_REPOSITORY") or default_repo,
            env.get("GITHUB_TOKEN") or env.get("GH_TOKEN") or "",
            issues_repo=env.get("OPS_ISSUES_REPO") or "",
            issues_token=env.get("OPS_ISSUES_TOKEN") or "",
        )

    def _issues_client(self):
        if self.issues_repo == self.repo and self.issues_token == self.token:
            return self
        return GitHub(self.issues_repo, self.issues_token, api=self.api)

    def call(self, method, path, body=None, token=None):
        url = path if path.startswith("http") else "%s/repos/%s/%s" % (self.api, self.repo, path.lstrip("/"))
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "tico-release-train",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token or self.token:
            headers["Authorization"] = "Bearer " + (token or self.token)
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    raw = response.read()
                    return response.status, (json.loads(raw) if raw else {}), response.headers.get("Link", "")
            except urllib.error.HTTPError as exc:
                with exc:
                    raw = exc.read()
                    if exc.code >= 500 and attempt < 2:
                        sleep(5 * (attempt + 1))
                        continue
                    try:
                        return exc.code, json.loads(raw or b"{}"), ""
                    except ValueError:
                        return exc.code, {"message": raw[:300].decode("utf-8", "replace")}, ""
            # A reply cut short (IncompleteRead) is as passing as a 502, so it is retried too.
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                if attempt < 2:
                    sleep(5 * (attempt + 1))
                    continue
                raise Fail("GitHub %s %s: %s" % (method, path.split("?")[0], exc)) from exc
        raise Fail("GitHub %s %s did not answer" % (method, path))

    def get(self, path):
        code, data, _ = self.call("GET", path)
        if code != 200:
            raise Fail("GitHub GET %s: %s %s" % (path.split("?")[0], code, data.get("message", "")), status=code)
        return data

    def pages(self, path, key=None, limit=10):
        """Up to `limit` pages of a list, following Link: next."""
        return list(self.page_items(path, key, limit))

    def page_items(self, path, key=None, limit=None):
        url, count = path, 0
        while limit is None or count < limit:
            code, data, link = self.call("GET", url)
            if code != 200:
                raise Fail("GitHub GET %s: %s %s" % (path.split("?")[0], code, data.get("message", "")))
            yield from data[key] if key else data
            found = re.search(r'<([^>]+)>;\s*rel="next"', link or "")
            if not found:
                break
            url = found.group(1)
            count += 1

    def tags(self):
        """Every v* tag name."""
        refs = self.pages("git/matching-refs/tags/v?per_page=100")
        return {ref["ref"].removeprefix("refs/tags/") for ref in refs}

    def head(self, ref="main"):
        return self.get("commits/" + urllib.parse.quote(ref, safe=""))["sha"]

    def browser_security_marker(self, ref):
        """Read the marker object from a commit or tag, including in the read-only guard's shallow checkout."""
        tree = self.get("git/trees/" + urllib.parse.quote(ref, safe=""))["tree"]
        return next((entry["sha"] for entry in tree if entry["path"] == PAGE_SECURITY_MARKER), None)

    def compare(self, base, head):
        """GitHub's status of head against base: ahead, behind, identical or diverged."""
        return self.get("compare/%s...%s" % (base, head))["status"]

    def contains(self, ref, sha):
        """Whether `ref` (main) has `sha` in its history."""
        return self.compare(sha, ref) in ("ahead", "identical")

    def workflow_run(self, run_id):
        """One Actions run, by id."""
        return self.get("actions/runs/%d" % int(run_id))

    def validation_runs(self):
        """Release validation runs dispatched on main, newest first (only these count as candidates)."""
        return self.get("actions/workflows/ci.yml/runs?branch=main&event=workflow_dispatch&per_page=100")[
            "workflow_runs"
        ]

    def daily_validation_runs(self, day):
        """Validation dispatches on all refs, as counted by the ceiling in ci.yml."""
        return self.page_items(
            "actions/workflows/ci.yml/runs?event=workflow_dispatch&created=%s&per_page=100" % day,
            key="workflow_runs",
        )

    def ceiling_stopped(self, run):
        """Whether ci.yml's ceiling job stopped this validation run: that job failed on the ceiling's message (an API
        error would fail it too, so the message is what counts). A GitHub error reading one run's jobs (e.g. a
        persistent 502 on an older run) is logged and skipped so it never blocks the whole day's train."""
        try:
            entries = self.pages("actions/runs/%d/jobs?per_page=100" % run["id"], key="jobs")
        except Fail as exc:
            print("ceiling_stopped: skipping run %s (%s)" % (run.get("id"), exc), file=sys.stderr)
            return False
        for entry in entries:
            if entry.get("name") == "ceiling" and entry.get("conclusion") == "failure":
                # The shell source also includes "ceiling reached". Match only the emitted Actions error.
                return CEILING_ERROR.search(self.job_log(entry["id"])) is not None
        return False

    def recent_runs(self, workflow):
        """A workflow's newest runs on any branch: whether one is still queued or running."""
        return self.get("actions/workflows/%s/runs?per_page=30" % workflow)["workflow_runs"]

    def workflow_runs(self, workflow, branch):
        query = urllib.parse.urlencode({"branch": branch, "per_page": 30})
        return self.get("actions/workflows/%s/runs?%s" % (workflow, query))["workflow_runs"]

    def dispatch(self, workflow, ref, inputs):
        code, data, _ = self.call("POST", "actions/workflows/%s/dispatches" % workflow, {"ref": ref, "inputs": inputs})
        if code not in (200, 204):
            raise Fail("dispatching %s on %s: %s %s" % (workflow, ref, code, data.get("message", "")))

    def job_log(self, job_id):
        """A job's log text, its last 2 MB (gh follows GitHub's redirect to the log file); "" when it cannot be read."""
        argv = ["gh", "api", "repos/%s/actions/jobs/%d/logs" % (self.repo, job_id)]
        # Newer gh refuses colored logs even when stdout is a pipe. Opt in only on that diagnostic and keep
        # the log in the subprocess pipe for parsing.
        for flags in ([], ["--allow-escape-sequences"]):
            try:
                result = run_gh(
                    [*argv, *flags],
                    capture_output=True,
                    text=True,
                    env={**os.environ, "GH_TOKEN": self.token or ""},
                    timeout=180,
                )
            except subprocess.TimeoutExpired:
                print("job_log: could not read job %d (gh timed out)" % job_id, file=sys.stderr)
                return ""
            if result.returncode == 0:
                return result.stdout[-2 * 1024**2 :]
            if "the response contains terminal escape sequences" not in result.stderr:
                break
        print("job_log: could not read job %d (gh exit %d)" % (job_id, result.returncode), file=sys.stderr)
        return ""

    def failed_tokens(self, run_id):
        """The tests a red validation's failed jobs name (release_increment.failed_tokens); None when a failure cannot be
        named, so any later commit could be the fix."""
        failed = self.failed_parts(run_id)
        # An incremental validation stops at its first failed part (ci.yml's gate: fail-fast), cancelling the others:
        # those failed nothing, so the run's failures are the parts that did fail (and cut_short keeps it from anchoring).
        if any(entry.get("conclusion") != "cancelled" for entry in failed):
            failed = [entry for entry in failed if not fail_fast_cancelled(entry)]
        pairs = []
        for entry in failed:
            name = entry.get("name") or ""
            pairs.append((name, self.job_log(entry["id"]) if RED_JOB.fullmatch(name) else ""))
        return increment.failed_tokens(pairs)

    def cut_short(self, run_id):
        """Whether fail fast cancelled parts of this red run beside a part that failed: it ran only part of its suite."""
        failed = self.failed_parts(run_id)
        return any(fail_fast_cancelled(entry) for entry in failed) and any(
            entry.get("conclusion") != "cancelled" for entry in failed
        )

    def annotations(self, job_id):
        """A job's annotation messages (its check run's): where GitHub and RunsOn say a machine was lost or a pull refused,
        which the job's log often lacks (a Spot VM's log ends when AWS takes it)."""
        return [item.get("message") or "" for item in self.pages("check-runs/%d/annotations?per_page=50" % job_id)]

    def infrastructure_red(self, run_id):
        """release_increment.infrastructure_red for a red validation: its failed parts, fail fast's cancellations left
        out as failed_tokens leaves them, with their annotations."""
        failed = self.failed_parts(run_id)
        if any(entry.get("conclusion") != "cancelled" for entry in failed):
            failed = [entry for entry in failed if not fail_fast_cancelled(entry)]
        return increment.infrastructure_red(
            [
                (
                    entry.get("name") or "",
                    self.annotations(entry["id"]),
                    self.gate_receipt(run_id, entry.get("name") or "")
                    if increment.GATE_JOB.fullmatch(entry.get("name") or "")
                    else None,
                )
                for entry in failed
            ]
        )

    def gate_receipt(self, run_id, name, attempt=1):
        """A gate part's receipt (run.json in its release-validation report artifact): whether its gate finished, and
        how. {} when the report has no receipt (the gate never started), None when the report cannot be read."""
        artifact = "release-validation-%d-%d-%s" % (int(run_id), attempt, name)
        found = self.get("actions/runs/%d/artifacts?name=%s" % (int(run_id), urllib.parse.quote(artifact)))
        listed = [
            item for item in found.get("artifacts", []) if item.get("name") == artifact and not item.get("expired")
        ]
        if not listed:
            return None
        result = subprocess.run(
            ["gh", "api", "repos/%s/actions/artifacts/%d/zip" % (self.repo, listed[0]["id"])],
            capture_output=True,
            check=False,
            env={**os.environ, "GH_TOKEN": self.token or ""},
            timeout=180,
        )
        if result.returncode != 0:
            return None
        return receipt_from_zip(result.stdout)

    def rerun_failed(self, run_id):
        """Run a finished run's failed jobs again, and the jobs that need them, as a new attempt of the same run."""
        code, data, _ = self.call("POST", "actions/runs/%d/rerun-failed-jobs" % int(run_id), {})
        if code not in (200, 201, 204):
            raise Fail("running the failed jobs of %s again: %s %s" % (run_id, code, data.get("message", "")))

    def failed_parts(self, run_id):
        """A validation run's jobs that did not pass, other than its consequences (IGNORED_JOBS); read once per run."""
        cache = self.__dict__.setdefault("_failed_parts", {})
        if run_id not in cache:
            jobs = self.pages("actions/runs/%d/jobs?per_page=100" % run_id, key="jobs")
            cache[run_id] = [
                entry
                for entry in jobs
                if entry.get("conclusion") in FAILED and (entry.get("name") or "") not in increment.IGNORED_JOBS
            ]
        return cache[run_id]

    def tag_commit(self, name):
        """The commit refs/tags/<name> points at (through an annotated tag), or None when there is no such tag."""
        code, data, _ = self.call("GET", "git/ref/tags/" + urllib.parse.quote(name, safe=""))
        if code == 404:
            return None
        if code != 200:
            raise Fail("GitHub GET git/ref/tags/%s: %s %s" % (name, code, data.get("message", "")))
        target = data.get("object") or {}
        if target.get("type") == "tag":
            target = self.get("git/tags/" + target.get("sha", "")).get("object") or {}
        return target.get("sha")

    def create_tag(self, name, sha):
        """refs/tags/<name> at sha. An existing tag at that commit is fine; at another commit it fails."""
        code, data, _ = self.call("POST", "git/refs", {"ref": "refs/tags/" + name, "sha": sha})
        if code == 201:
            return True
        if code == 422:
            existing = self.tag_commit(name)
            if existing == sha:
                return False
            if existing:
                raise Fail("%s already exists at another commit (%s)" % (name, existing[:12]))
        raise Fail("creating tag %s: %s %s" % (name, code, data.get("message", "")))

    def release(self, tag):
        code, data, _ = self.call("GET", "releases/tags/" + urllib.parse.quote(tag, safe=""))
        if code == 404:
            return None
        if code != 200:
            raise Fail("GitHub GET releases/tags/%s: %s %s" % (tag, code, data.get("message", "")))
        return data

    def latest_tag(self):
        """The tag of GitHub's latest release, or "" when there is none."""
        code, data, _ = self.call("GET", "releases/latest")
        if code == 404:
            return ""
        if code != 200:
            raise Fail("GitHub GET releases/latest: %s %s" % (code, data.get("message", "")))
        return data.get("tag_name") or ""

    def make_latest(self, release):
        code, data, _ = self.call("PATCH", "releases/%s" % release["id"], {"make_latest": "true"})
        if code != 200:
            raise Fail("marking %s latest: %s %s" % (release.get("tag_name"), code, data.get("message", "")))

    def issues(self, label, state="open"):
        query = urllib.parse.urlencode({"labels": label, "state": state, "per_page": 20})
        return [issue for issue in self._issues_client().get("issues?" + query) if "pull_request" not in issue]

    def approval_issues(self, state="open"):
        query = urllib.parse.urlencode(
            {"labels": APPROVAL_LABEL, "state": state, "per_page": 100, "sort": "created", "direction": "desc"}
        )
        return (
            issue
            for issue in self._issues_client().page_items("issues?" + query, limit=3)
            if "pull_request" not in issue
        )

    def issue(self, number):
        return self._issues_client().get("issues/%d" % number)

    def issue_events(self, number):
        return self._issues_client().pages("issues/%d/events?per_page=100" % number)

    def issue_comments(self, number):
        return self._issues_client().pages("issues/%d/comments?per_page=100" % number)

    def ensure_label(self, name, color, description):
        self._issues_client().call(
            "POST", "labels", {"name": name, "color": color, "description": description}
        )  # 422: exists

    def create_issue(self, title_, body, labels):
        code, data, _ = self._issues_client().call("POST", "issues", {"title": title_, "body": body, "labels": labels})
        if code != 201:
            raise Fail("opening the %s issue: %s %s" % (labels[0], code, data.get("message", "")))
        return data

    def edit(self, number, body, state=None, *, title=None):
        fields = {"body": body}
        if state:
            fields["state"] = state
        if state == "closed":
            fields["state_reason"] = "completed"
        if title:
            fields["title"] = title
        code, data, _ = self._issues_client().call("PATCH", "issues/%d" % number, fields)
        if code != 200:
            raise Fail("updating #%d: %s %s" % (number, code, data.get("message", "")))
        return data

    def last_text(self, issue):
        """The issue's last comment, or its body when it has none."""
        count = int(issue.get("comments") or 0)
        if not count:
            return issue.get("body") or ""
        last = self._issues_client().get("issues/%d/comments?per_page=1&page=%d" % (issue["number"], count))
        return (last[-1].get("body") or "") if last else ""

    def comment(self, number, body):
        code, data, _ = self._issues_client().call("POST", "issues/%d/comments" % number, {"body": body})
        if code != 201:
            raise Fail("commenting on #%d: %s %s" % (number, code, data.get("message", "")))

    def close(self, number):
        self._issues_client().call("PATCH", "issues/%d" % number, {"state": "closed", "state_reason": "completed"})

    def permission(self, login):
        """The repository role of a login, as the write levels it counts for: whether it may approve a release."""
        code, data, _ = self.call("GET", "collaborators/%s/permission" % urllib.parse.quote(login, safe=""))
        if code != 200:
            return False
        return data.get("permission") in WRITE_LEVELS or data.get("role_name") in WRITE_LEVELS


# ---- the record: job summary and the log the issue quotes ----

LOG = []


def note(message):
    """One line for the log, the job summary and the release-train issue."""
    LOG.append(message)
    print(message, file=sys.stderr, flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as handle:
            handle.write("- " + message + "\n")


def output(**values):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as handle:
            for key, value in values.items():
                handle.write("%s=%s\n" % (key, value))


def run_url():
    return "%s/%s/actions/runs/%s" % (
        os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
        os.environ.get("GITHUB_REPOSITORY", ""),
        os.environ.get("GITHUB_RUN_ID", ""),
    )


# ---- installs ----


def install(role, env):
    """{"name", "url", "key_env"} for CANARY or STABLE, or None when its URL or update key is not set yet."""
    url = (env.get(role + "_URL") or "").strip()
    key_env = role + "_UPDATE_KEY"
    if not url or not (env.get(key_env) or "").strip():
        return None
    return {"name": role.lower(), "url": url, "key_env": key_env, "canary": False}


def missing(role):
    return "%s install not configured (environment `release`: variable %s_URL, secret %s_UPDATE_KEY)" % (
        role.lower(),
        role,
        role,
    )


# What an install's request gate answers with 402 while its Tico Cloud company is locked (backend/cloud_access.py `gate`):
# {"error": {"code": "locked", ..., "cloud": {"access", "reason", ...}}}. Only these words are ever repeated on the
# release-train issue; anything else in the answer (its billing link, its detail) is not.
CLOUD_LOCK_CODES = ("locked",)
CLOUD_LOCK_REASONS = ("unpaid", "out_of_credit")  # backend/cloud_access.py REASONS


def unread(code, body):
    """Why a status read did not answer: its HTTP code (no answer: none), and for a 402 the Tico Cloud lock it names,
    in allowlisted words only, or that it is not a recognized lock."""
    if not code:
        return "no answer"
    if code != 402:
        return "HTTP %s" % code
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict) or error.get("code") not in CLOUD_LOCK_CODES:
        return "HTTP 402, not a recognized Tico Cloud lock"
    lock = error["code"]
    cloud = error.get("cloud")
    reason = cloud.get("reason") if isinstance(cloud, dict) else None
    if reason is None:
        return "HTTP 402, Tico Cloud lock (%s, no reason given)" % lock
    if reason not in CLOUD_LOCK_REASONS:
        return "HTTP 402, Tico Cloud lock (%s, reason not recognized)" % lock
    return "HTTP 402, Tico Cloud lock (%s, reason %s)" % (lock, reason)


def status_answer(target):
    """One GET /api/v2/system/update with the install's update key: (its status, "") on a 200, else (None, why: unread).
    It is the only read an update key may make (backend/service_keys.py)."""
    try:
        code, status = rollout.call(target, "GET", UPDATE_PATH)
    except rollout.Stop as exc:
        raise Fail(str(exc.args[0])) from exc
    if code == 200 and isinstance(status, dict):
        return status, ""
    return None, unread(code, status)


def update_status(target):
    """GET /api/v2/system/update with the install's update key: the release it runs (`running`), the last update's
    `state` and its release `history`. An answer means the server is up behind its proxy; None when it does not answer
    200."""
    return status_answer(target)[0]


def read_status(target):
    """update_status for a step that cannot go on without it: read up to READ_TRIES times, POLL apart, so one unanswered
    read (a proxy blip, an answer slower than the 30-second timeout) is not an unreadable install. Fail names the last
    answer's HTTP code (no answer: none), and on a 402 the Tico Cloud lock it names (unread)."""
    code, status = 0, {}
    for attempt in range(READ_TRIES):
        if attempt:
            sleep(POLL)
        try:
            code, status = rollout.call(target, "GET", UPDATE_PATH)
        except rollout.Stop as exc:
            raise Fail(str(exc.args[0])) from exc
        if code == 200 and isinstance(status, dict) and rollout.plain(status.get("running")):
            return status
    raise Fail(
        "%s: its update status cannot be read (GET %s with the update key: %s, %d tries)"
        % (target["name"], UPDATE_PATH, unread(code, status), READ_TRIES)
    )


def running(target):
    return rollout.plain(read_status(target).get("running"))


BUSY = ("pulling", "restarting", "uncertain")


def update_install(target, version, timeout=UPDATE_WAIT, *, reconcile=False):
    """Update to the version through the install's updater and wait until it reports healthy on it (30 minutes); a
    rollback or failure fails the step. Only the update key's routes are used, never /healthz.

    A rollback or failure counts only once this update is seen under way (the updater answers the request with
    `pulling`, then restarts the server; or its state, target or message is no longer what it said before the request):
    an earlier update's outcome, even one to the same version, is never judged.

    `reconcile` (stable): when the update request gets a 5xx or no answer, the update may still have started. Its status
    is read for up to RECONCILE_WAIT for this target under way, healthy, or freshly rolled back or failed; the request is
    never sent again. Seen under way, it is followed as above; not seen, the step fails as uncertain, naming the answer."""
    want, name = rollout.plain(version), target["name"]
    why = release_floor.refused(want)
    if why:
        raise Fail("%s: not updated to %s: %s" % (name, version, why), unsent=True)
    try:
        snapshot = read_status(target)
    except Fail as exc:
        raise Fail("%s: rollout to v%s not started: %s" % (name, want, exc), unsent=True) from exc
    before = rollout.plain(snapshot.get("running"))
    why = release_floor.refused(before)
    if why:
        raise Fail("%s runs %s, which the train does not update: %s" % (name, before, why), unsent=True)
    if before == want:
        note("%s already runs v%s" % (name, want))
        return
    try:
        rollout.call(target, "POST", UPDATE_PATH + "/check")  # 429 within a minute of another check is fine
        code, started = rollout.call(target, "POST", UPDATE_PATH, {"version": want})
    except rollout.Stop as exc:  # the update key is not granted: nothing was sent
        raise Fail(str(exc.args[0]), unsent=True) from exc
    window = None  # while set and the update not seen under way: when its answer is judged uncertain
    if code != 200:
        # A 4xx is the updater's refusal; no answer, or a 5xx from its proxy, leaves unknown whether it started.
        refused, said = 400 <= code < 500, unread(code, started) if code == 402 else json.dumps(started)[:300]
        if refused or not reconcile:
            raise Fail("%s refused the update to v%s (%s): %s" % (name, want, code, said), unsent=refused)
        answer = "%s %s" % ("HTTP %s" % code if code else "no answer", said)
        note(
            "%s: the update to v%s answered %s; reading its status for up to %d seconds, without sending it again"
            % (name, want, answer, RECONCILE_WAIT)
        )
        started, window = False, time.monotonic() + RECONCILE_WAIT
    else:
        note("%s updating v%s -> v%s" % (name, before, want))
        started = (
            isinstance(started, dict) and started.get("state") in BUSY and rollout.plain(started.get("to")) == want
        )
    deadline, state, last = time.monotonic() + timeout, "", "none read"
    while time.monotonic() < deadline:
        if window is not None and not started and time.monotonic() >= window:
            raise Fail(
                "%s: the update to v%s is uncertain: its request answered %s, and %d seconds of status reads did not"
                " show it under way (last status: %s)" % (name, want, answer, RECONCILE_WAIT, last)
            )
        sleep(UPDATE_POLL)
        status, why = status_answer(target)
        if status is None:
            last = why
            if window is None:
                started = True  # the server is restarting
            continue
        state = status.get("state") or ""
        to = rollout.plain(status.get("to"))
        last = "%s, to %s, running %s" % (
            state or "unknown",
            to or "none",
            rollout.plain(status.get("running")) or "none",
        )
        fresh = any(status.get(field) != snapshot.get(field) for field in ("state", "to", "message"))
        # After an uncertain answer only this target counts: another change is not this request's.
        if (to == want and state in BUSY) or (fresh and (window is None or to == want)):
            started = True  # not what the updater said before the request
        if started and rollout.plain(status.get("to")) == want and state in ("rolled_back", "failed"):
            raise Fail("%s: update to v%s %s (%s)" % (name, want, state, status.get("message") or ""))
        if (
            state == "healthy"
            and rollout.plain(status.get("to")) == want
            and rollout.plain(status.get("running")) == want
        ):
            note("%s updated v%s -> v%s, healthy" % (name, before, want))
            return
    raise Fail(
        "%s did not report v%s healthy within %d minutes (last state %s)"
        % (name, want, timeout // 60, state or "unknown")
    )


def run_gh(argv, **kwargs):
    """subprocess.run for a gh read that never raises on its exit code (tests replace this, not subprocess.run)."""
    return subprocess.run(argv, check=False, **kwargs)


def run_command(argv, timeout=180):
    """(exit code, output) of a command (tests replace it)."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return done.returncode, (done.stderr or done.stdout or "").strip()


def mark_latest(gh, version):
    """Once stable runs `version` healthy (or the canary when STABLE is unconfigured): point the images' `latest` tags
    at it and then (only when all three moved) make it the latest GitHub release, which is what new installs, update
    checks and desktop apps follow. Safe to run again. Returns False, and changes nothing, when a newer release is
    already latest (a tag pushed meanwhile)."""
    current = gh.latest_tag()
    if parse_version(current) and parse_version(current) > parse_version(version):
        note("Not marking %s latest: %s, a newer release, already is" % (version, current))
        return False
    for image in IMAGES:
        source, latest = "%s/%s:%s" % (REGISTRY, image, version), "%s/%s:latest" % (REGISTRY, image)
        for attempt in range(4):
            code, out = run_command(["docker", "buildx", "imagetools", "create", "-t", latest, source])
            if code == 0:
                break
            sleep(5 * (attempt + 1))
        else:
            raise Fail("pointing %s at %s: %s" % (latest, version, out[-300:]))
    found = gh.release(version)
    if not found or found.get("draft"):
        raise Fail("marking %s latest: no published release" % version)
    gh.make_latest(found)
    note("Marked %s latest (the GitHub release and the images' latest tags)" % version)
    return True


def lagging_latest(gh):
    """The newest vX.Y.Z when it is published but GitHub's latest release is an older one (a mark_latest that failed or
    did not finish), else None."""
    newest = newest_stable(gh.tags())
    found = gh.release(newest) if newest else None
    if not found or found.get("draft") or not found.get("published_at"):
        return None
    current = gh.latest_tag()
    if parse_version(current) and parse_version(current) >= parse_version(newest):
        return None
    return newest


def catch_up_latest(gh, env):
    """Mark stable's running release latest if an earlier step promoted it healthy and mark_latest failed or did not
    finish (falls back to the canary only when STABLE is unconfigured)."""
    stable = install("STABLE", env)
    target = stable or install("CANARY", env)
    if not target:
        return
    status, why = status_answer(target)
    if not status:
        if why.startswith("HTTP 402"):
            note("Latest: not checked, %s's update status cannot be read (%s)" % (target["name"], why))
        return
    version = as_tag(status.get("running"))
    if not parse_version(version):
        return
    current = gh.latest_tag()
    if parse_version(current) and parse_version(current) >= parse_version(version):
        return
    found = gh.release(version)
    if not found or found.get("draft") or not found.get("published_at"):
        return
    if status.get("state") not in ("healthy", "idle"):
        note(
            "%s is published and on %s but not latest; %s state is %s, so it stays that way"
            % (version, target["name"], target["name"], status.get("state") or "unknown")
        )
        return
    note("%s is published and healthy on %s but not latest: marking it again" % (version, target["name"]))
    mark_latest(gh, version)


# ---- the train: what to do now ----


def manual_run(env):
    """A person's run of the train: a workflow_dispatch that does not hand over a finished validation run."""
    return env.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and not env.get("VALIDATION_RUN", "").strip()


def event_run(env, gh=None):
    """The Release validation run that just finished, as {conclusion, title, url}: a workflow_run's, or the one ci.yml's
    last job handed over in VALIDATION_RUN (read from GitHub; train.yml waited for it to complete)."""
    handed = env.get("VALIDATION_RUN", "").strip()
    if env.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and handed and gh is not None:
        found = gh.workflow_run(handed)
        if found.get("status") != "completed":
            return None
        return {
            "conclusion": found.get("conclusion") or "",
            "title": found.get("display_title") or "",
            "url": found.get("html_url") or "",
        }
    if env.get("GITHUB_EVENT_NAME") != "workflow_run" or env.get("RUN_EVENT") != "workflow_dispatch":
        return None
    return {
        "conclusion": env.get("RUN_CONCLUSION", ""),
        "title": env.get("RUN_TITLE", ""),
        "url": env.get("RUN_URL", ""),
    }


def unpublished(gh, now, tag, plan):
    """The newest tag has no published release: its Release workflow is running, or it failed. One that failed is run
    again once, 30 minutes after the first started (the train job ships it as if it were new: Release workflow, canary,
    latest); after two runs it is reported for a person (docs/releasing.md#a-release-that-did-not-publish)."""
    runs = gh.workflow_runs("release.yml", tag)
    busy = next((run for run in runs if run.get("status") != "completed"), None)
    if busy:
        plan["why"] = "%s is tagged and its Release workflow is running: %s" % (tag, busy.get("html_url"))
        return plan
    links = ", ".join(run.get("html_url") or "" for run in runs) or "no Release run"
    if len(runs) >= RELEASE_RUNS:
        plan["stuck"] = (
            "%s is tagged but its release did not publish after %d Release runs (%s); publish it by hand: "
            "docs/releasing.md#a-release-that-did-not-publish" % (tag, len(runs), links)
        )
        plan["why"] = plan["stuck"]
        return plan
    started = [when for when in (parse_time(run.get("created_at")) for run in runs) if when]
    if started and now - min(started) < REPUBLISH_AFTER:
        plan["why"] = "%s is tagged but not published (%s); its Release workflow runs again at %s" % (
            tag,
            links,
            hhmm(min(started) + REPUBLISH_AFTER),
        )
        return plan
    sha = gh.tag_commit(tag)
    if not sha:
        raise Fail("%s: the tag is gone" % tag)
    earlier = [name for name in gh.tags() if parse_version(name) and parse_version(name) < parse_version(tag)]
    plan.update(
        action="ship",
        version=tag,
        sha=sha,
        previous=newest_stable(earlier) or "",
        republish=True,
        why=("%s is tagged at %s but not published (%s): starting its Release workflow again" % (tag, sha[:12], links)),
    )
    return plan


def plan_step(gh, now, finished=None, manual=False, checkout=None, rerun_infrastructure=False):
    """What the train does next, worked out from GitHub alone. Four daily PT cut windows (07:00, 11:00, 15:00 and 21:00
    America/Los_Angeles): whenever the newest release is published and main has moved past it, the first green candidate
    ships, or main's head gets a full Release validation in a fresh cut window when no validation is running. Returns
    {"action": "none" | "wait" | "ship" | "dispatch" | "rerun", "why", ...}: "red" is a candidate of the next release
    that did not pass, "stuck" a tag whose release did not publish, and "held" an off-line release line. A manual run
    dispatches a full validation even outside a fresh window or after a red/cancelled run. With rerun_infrastructure
    (the train job's step: the guard cannot read annotations), a finished red candidate that only its infrastructure
    failed is "rerun": its failed jobs run again, once."""
    tags = gh.tags()
    newest = newest_stable(tags)
    if not newest:
        raise Fail("no vX.Y.Z tag to release after")
    # previous: the release a candidate is compared with (the newest tag, unless the candidate is a tag being published again)
    plan = {
        "action": "none",
        "newest": newest,
        "previous": newest,
        "red": None,
        "held": None,
        "stuck": None,
    }
    published = gh.release(newest)
    if not published or published.get("draft"):
        return unpublished(gh, now, newest, plan)
    version = next_patch(newest)
    plan["version"] = version
    held = off_line(newest)
    if held:
        plan.update(action="wait", held=held, why=held)
        return plan
    runs = gh.validation_runs()
    base_marker = gh.browser_security_marker(newest)

    @functools.cache
    def needs_clean_pages(sha):
        return gh.browser_security_marker(sha) != base_marker

    # A run the ceiling stopped ran no suite: it is no red candidate and does not consume a cut window.
    stopped = ceiling_stops(gh, runs, now)
    stopped_urls = {run.get("html_url") for run in stopped}
    day = now.astimezone(timezone.utc).strftime("%Y-%m-%d")
    ceiling_checked_urls = {
        run.get("html_url")
        for run in runs
        if (run.get("created_at") or "").startswith(day)
        and run.get("conclusion") == "failure"
        and parse_anchor(run.get("display_title")) is None
    }
    finished_red = None  # the finished red candidate, as the runs list has it (its id and run_attempt)
    if finished and finished["conclusion"] in FAILED and finished["url"] not in stopped_urls:
        parsed = parse_title(finished["title"])
        if (
            parsed
            and parsed[1:] == (version, newest)
            and clean_pages(finished["title"]) == needs_clean_pages(parsed[0])
        ):
            url = finished["url"]
            run = next((run for run in runs if run.get("html_url") == url), None)
            # A delayed finish can reach the train after the UTC reset. Check it before reporting a red.
            if (
                run is not None
                and finished["conclusion"] == "failure"
                and parse_anchor(finished["title"]) is None
                and url not in ceiling_checked_urls
            ):
                ceiling_checked_urls.add(url)
                if gh.ceiling_stopped(run):
                    stopped_urls.add(url)
            if url not in stopped_urls:
                plan["red"] = {"sha": parsed[0], "conclusion": finished["conclusion"], "url": url}
                finished_red = run
    head = gh.head("main")
    plan["sha"] = head
    if gh.compare(newest, head) != "ahead":
        plan["why"] = "main is at %s, nothing new" % newest
        return plan
    omit_previous_page_assets = needs_clean_pages(head)
    head_failed = None
    for run in runs:
        parsed = parse_title(run.get("display_title"))
        if not parsed or run.get("html_url") in stopped_urls:
            continue
        if parsed[1:] != (version, newest) or run.get("status") != "completed":
            continue
        sha = parsed[0]
        if clean_pages(run.get("display_title")) != needs_clean_pages(sha):
            continue
        if run.get("conclusion") == "success":
            # The newest green candidate of the next release ships: it was validated after the newest release.
            if gh.compare(newest, sha) == "ahead" and gh.contains("main", sha):
                plan.update(
                    action="ship",
                    sha=sha,
                    run=run,
                    why="%s at %s is green: %s" % (version, sha[:12], run.get("html_url")),
                )
                return plan
        elif sha == head and head_failed is None and run.get("conclusion") in FAILED:
            # A ceiling stop from an earlier UTC day was not checked above; check only this one head_failed run.
            if (
                run.get("conclusion") == "failure"
                and parse_anchor(run.get("display_title")) is None
                and run.get("html_url") not in ceiling_checked_urls
            ):
                ceiling_checked_urls.add(run.get("html_url"))
                if gh.ceiling_stopped(run):
                    stopped_urls.add(run.get("html_url"))
                    continue
            head_failed = run
    if head_failed and not manual and not plan["red"]:
        plan["red"] = {"sha": head, "conclusion": head_failed.get("conclusion"), "url": head_failed.get("html_url")}
    if finished_red is not None and rerun_infrastructure:
        # A red that only its infrastructure failed (a Spot VM taken back, a registry that refused a pull, a runner
        # lost) runs its failed jobs again, once: on its own finish, at attempt 1.
        if finished_red.get("run_attempt", 1) == 1:
            causes = gh.infrastructure_red(finished_red["id"])
            if causes:
                plan.update(
                    action="rerun",
                    rerun={"id": finished_red["id"], "url": finished_red.get("html_url"), "causes": causes},
                    why="%s at %s failed on its infrastructure, not its code: running its failed jobs again once"
                    % (version, plan["red"]["sha"][:12]),
                )
                return plan
    if stopped:
        # The ceiling holds full validations until 00:00 UTC; a real red above is still reported, a stop is only a hold.
        plan.update(action="wait", why=CEILING_HOLD)
        return plan
    # 1. Busy: one validation at a time (manual runs included).
    busy = next((run for run in gh.recent_runs("ci.yml") if run.get("status") in UNFINISHED), None)
    if busy:
        plan.update(action="wait", why="waiting for %s" % busy.get("html_url"))
        return plan
    window_start = current_cut_window(now)
    if not manual:
        # 2. Window already cut: any non-ceiling validation run created in the active PT cut window.
        window_run = None
        for run in runs:
            if not parse_title(run.get("display_title")) or run.get("html_url") in stopped_urls:
                continue
            created = parse_time(run.get("created_at"))
            if created is None or created < window_start:
                continue
            if (
                run.get("conclusion") == "failure"
                and parse_anchor(run.get("display_title")) is None
                and run.get("html_url") not in ceiling_checked_urls
            ):
                ceiling_checked_urls.add(run.get("html_url"))
                if gh.ceiling_stopped(run):
                    stopped_urls.add(run.get("html_url"))
                    continue
            window_run = run
            break
        if window_run is not None:
            plan.update(
                action="wait",
                why="cut window %s already ran (%s); waiting for the next window"
                % (hhmm(window_start), window_run.get("html_url")),
            )
            return plan
        # 3. Head failed: wait for a new commit or a manual run.
        if head_failed is not None:
            plan.update(
                action="wait",
                why="main's head %s ended %s (%s): the next push to main validates it again"
                % (head[:12], head_failed.get("conclusion"), head_failed.get("html_url")),
            )
            return plan
        # 4. Ceiling pre-check: stay below ci.yml's 20/day UTC cap so manual/hotfix runs keep headroom.
        full_today = full_validations_on(runs, day)
        if full_today >= DAILY_FULL_PRECHECK:
            plan.update(
                action="wait",
                why="Full runs: %d already started today UTC (pre-check limit %d/20); waiting for 00:00 UTC"
                % (full_today, DAILY_FULL_PRECHECK),
            )
            return plan
    # 5. Full validation (both automatic window cuts and manual runs).
    plan.update(
        action="dispatch",
        mode="full",
        omit_previous_page_assets=omit_previous_page_assets,
        anchor=None,
        carried=None,
        why="validate %s as %s from %s: full validation (%s)"
        % (head[:12], version, newest, "manual run" if manual else "cut window %s" % hhmm(window_start)),
    )
    return plan


def problems(plan):
    """The lines a plan reports on the release-train issue: the same text for the same problem, so it is posted once."""
    lines = []
    red = plan.get("red")
    if red:
        lines.append(
            "Candidate %s at %s ended %s: %s" % (plan["version"], red["sha"][:12], red["conclusion"], red["url"])
        )
    rerun = plan.get("rerun")
    if rerun:
        # One line per case, with a fixed start, so the release-train issue shows how often it happens.
        lines.append(
            "Infrastructure rerun: %s (%s) failed on %s; its failed jobs run again once"
            % (
                rerun["url"],
                plan["version"],
                "; ".join('%s: %s ("%s")' % (job, cause, message) for job, cause, message in rerun["causes"]),
            )
        )
    if plan.get("held"):
        lines.append(plan["held"])
    if plan.get("stuck"):
        lines.append(plan["stuck"])
    return lines


def hotfix_busy(gh):
    return next((run for run in gh.recent_runs("hotfix.yml") if run.get("status") in UNFINISHED), None)


def cmd_guard(gh, env, now):
    """Read-only, outside the release concurrency group: decides whether the release job runs at all, so a push that
    finds nothing to do never enters the `release` environment or queues behind (or displaces) a hotfix."""
    manual = manual_run(env)
    go = False
    if not manual and env.get("RELEASE_TRAINS", "").strip() != "on":
        note("The release train is off (repository variable RELEASE_TRAINS is not `on`)")
    else:
        busy = hotfix_busy(gh)
        if busy:
            note("A hotfix is running (%s); it reports itself, and the next event acts after it" % busy.get("html_url"))
        elif manual:
            go = True
            note("Train step: manual run")
        else:
            plan = plan_step(gh, now, event_run(env, gh))
            lines = problems(plan)
            go = plan["action"] in ("ship", "dispatch") or bool(lines and not reported(gh, lines))
            note("Train step: %s" % plan["why"])
            # The guard cannot read the installs (no environment), so on every event where go is false it checks a
            # lagging latest and an approved release waiting for stable: pushes, handovers and backstop ticks alike
            # wake the train job so risky dwell, approvals and latest catch-up never stall behind dropped cron ticks.
            # While RELEASE_HOLD or a release-blocker holds stable, an approved release does not run the job.
            if not go:
                held = bool(holds(env.get("RELEASE_HOLD", ""), gh.issues(BLOCKER_LABEL)))
                if not held:
                    lagging = lagging_latest(gh)
                    # Between canary ship and stable promotion an open approval record is normal, so only wake on
                    # lagging_latest once that record is retired (already promoted, mark_latest still needs catch-up).
                    if lagging and find_approval(gh, lagging) is not None:
                        lagging = None
                    pending = None if lagging else pending_approval(gh, env)
                    if lagging or pending:
                        go = True
                        note(
                            "Train step: %s"
                            % (
                                "%s is published but not latest" % lagging
                                if lagging
                                else "%s is approved for stable" % pending
                            )
                        )
    output(go=str(go).lower())
    return 0


# ---- publishing ----


def publish(gh, sha, version):
    """Tag the validated commit, start release.yml on the tag and wait for the GitHub release (not marked latest: that
    waits for stable, mark_latest)."""
    since = datetime.now(timezone.utc)
    created = gh.create_tag(version, sha)
    note("Tagged %s at %s" % (version, sha[:12]) if created else "%s was already tagged at %s" % (version, sha[:12]))
    running = any(run.get("status") != "completed" for run in gh.workflow_runs("release.yml", version))
    if gh.release(version) is None and not running:
        # A tag made with the Actions token starts no workflow, so release.yml runs from the tag by dispatch: the same
        # ref, commit and validation lookup as a tag push. desktop=false keeps its build-only-if-changed rule, and
        # latest=false leaves the latest release and image tags where they are until stable is healthy.
        gh.dispatch("release.yml", version, {"desktop": "false", "latest": "false"})
        note("Started the Release workflow on %s" % version)
    return wait_release(gh, version, since - SKEW)


def wait_release(gh, version, since, timeout=RELEASE_WAIT):
    deadline = time.monotonic() + timeout
    while True:
        found = gh.release(version)
        if found and not found.get("draft"):
            note("Published %s: %s" % (version, found.get("html_url")))
            return found
        for run in gh.workflow_runs("release.yml", version):
            started = parse_time(run.get("created_at"))
            if run.get("status") == "completed" and run.get("conclusion") in FAILED and started and started >= since:
                raise Fail(
                    "the Release workflow for %s ended %s: %s" % (version, run.get("conclusion"), run.get("html_url"))
                )
        if time.monotonic() >= deadline:
            raise Fail("no GitHub release for %s after %d minutes" % (version, timeout // 60))
        sleep(GITHUB_POLL)


def dispatch_candidate(
    gh,
    sha,
    version,
    previous,
    timeout=DISPATCH_WAIT,
    anchor=None,
    carried=None,
    anchor_previous="",
    *,
    omit_previous_page_assets=False,
):
    """Dispatch Release validation and wait until GitHub lists the run, so the next release job (which runs after
    this one, in the same concurrency group) sees it running and does not dispatch it again. An incremental one names
    the anchor it builds on, the failed tests it carries (`carried`) and the release the anchor validated against; it
    makes its own plan from its checkout, so the dispatch stays small. A full one carries no extra inputs."""
    inputs = {"candidate_sha": sha, "previous_release": previous, "version": version}
    if omit_previous_page_assets:
        inputs["omit_previous_page_assets"] = "true"
    if anchor is not None:
        inputs.update(
            anchor=anchor,
            carried=json.dumps(sorted(carried or [])),
            anchor_previous=anchor_previous or "",
        )
    want, since = (
        title(sha, version, previous, anchor, omit_previous_page_assets=omit_previous_page_assets),
        datetime.now(timezone.utc) - SKEW,
    )
    gh.dispatch("ci.yml", "main", inputs)
    note("Dispatched Release validation: " + want)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for run in gh.validation_runs():
            started = parse_time(run.get("created_at"))
            if run.get("display_title") == want and started and started >= since:
                note("Validation run: %s" % run.get("html_url"))
                return run
        sleep(GITHUB_POLL)
    note("The dispatched validation was not listed within %d s; the next event finds it" % timeout)
    return None


# ---- approval: stable takes a canary release only once someone approves its notes ----


def approval_title(version):
    return "Release %s: awaiting approval" % version


def find_approval(gh, version, state="open"):
    """The approval record of a version (open unless state says otherwise), or None."""
    want = approval_title(version)
    return next((issue for issue in gh.approval_issues(state) if issue.get("title") == want), None)


def open_approvals(gh):
    """The open approval records, oldest version first, as (version, issue)."""
    found = []
    for issue in gh.approval_issues():
        match = APPROVAL_TITLE.match(str(issue.get("title") or ""))
        if match:
            found.append((match.group(1), issue))
    return sorted(found, key=lambda item: parse_version(item[0]) or (0, 0, 0))


def approver_of(gh, account):
    """The login of an account that may approve: a person (a GitHub user, not a bot or an app) with write access.
    "" for anything else, so a bot or app with write access cannot approve a release."""
    login = str(account.get("login") or "")
    if account.get("type") != "User" or not login or login.endswith("[bot]"):
        return ""
    return login if gh.permission(login) else ""


def person_approval(gh, issue):
    """(who approved, held). The approver is the approver_of the account that added the `approved` label, or of the
    account that commented `/approve` (the newest such comment that counts); "" when neither did. `held` is the hold label."""
    names = {str(label.get("name") or "") for label in issue.get("labels") or []}
    number = issue["number"]
    approver = ""
    if APPROVED in names:
        for event in reversed(gh.issue_events(number)):
            if event.get("event") == "labeled" and (event.get("label") or {}).get("name") == APPROVED:
                approver = approver_of(gh, event.get("actor") or {})
                break
    if not approver:
        for comment in reversed(gh.issue_comments(number)):
            lines = str(comment.get("body") or "").strip().splitlines()
            if lines and lines[0].strip().lower() == "/approve":
                approver = approver_of(gh, comment.get("user") or {})
                if approver:
                    break
    return approver, HOLD in names


def needs_person(env):
    """Whether the repository variable RELEASE_NEEDS_PERSON is `on`: every release then waits for a person."""
    return (env.get("RELEASE_NEEDS_PERSON") or "").strip().lower() == "on"


def automatic_approval(body, env):
    """How the release was approved automatically, or why it needs a person. With RELEASE_NEEDS_PERSON off, complete
    notes are enough, High risk items included: the notes still list them."""
    if needs_person(env):
        return "", "RELEASE_NEEDS_PERSON is on"
    if release_notes.cut_short(body):
        return "", "its notes were cut short, so a High risk item may be missing"
    return AUTO_APPROVED, ""


def approval_state(gh, issue, env):
    """(approval, held, why a person is needed). `approval` says how the release was approved: "approved by @login" for
    a person, the automatic approval reason, or "" while it waits."""
    approver, held = person_approval(gh, issue)
    if approver:
        return "approved by @" + approver, held, ""
    approval, why = automatic_approval(issue.get("body") or "", env)
    return approval, held, why


def pending_approval(gh, env):
    """The oldest open approval record that is approved and not held, or None: stable may take it."""
    for version, issue in open_approvals(gh):
        approval, held, _ = approval_state(gh, issue, env)
        if approval and not held:
            return version
    return None


def quiet_mentions(text):
    # GitHub resolves Markdown-escaped mentions too. The word joiner keeps handles readable without a notification.
    return re.sub(r"(?<![\w/@])@(?=[a-zA-Z0-9])", "@\u2060", text)


def approval_body(version, sha, notes, validated):
    head = "Candidate %s at %s (validated: %s)" % (version, sha[:12], validated or "not recorded")
    return "\n".join([head, "", quiet_mentions(notes.rstrip()), "", APPROVE_FOOTER]) + "\n"


def open_approval(gh, env, version, sha, notes, validated=""):
    """Open the candidate's record. Return the issue and its previous contents if it was retitled."""
    gh.ensure_label(APPROVAL_LABEL, "0e8a16", "A release waits for someone to approve its notes")
    gh.ensure_label(APPROVED, "0e8a16", "Stable (TIDY) may take this release")
    gh.ensure_label(HOLD, "b60205", "Holds this release from stable (TIDY)")
    body = approval_body(version, sha, notes, validated)
    found = find_approval(gh, version, state="all")
    if found:
        if person_approval(gh, found)[0]:
            body = found.get("body") or ""  # The notes are the record of what the person approved.
        return gh.edit(found["number"], body, "open"), None
    if automatic_approval(notes, env)[1]:
        for old, issue in reversed(open_approvals(gh)):
            if parse_version(old) >= parse_version(version):
                continue
            approval, held, _ = approval_state(gh, issue, env)
            if not approval and not held:
                previous = issue.copy()
                return gh.edit(issue["number"], body, "open", title=approval_title(version)), previous
    return gh.create_issue(approval_title(version), body, [APPROVAL_LABEL]), None


def retire_approvals(gh, version, text, *, inclusive):
    """Close older approval records, and `version`'s own when inclusive, with the reason in their bodies."""
    for old, issue in open_approvals(gh):
        older = parse_version(old) < parse_version(version)
        if older or (inclusive and old == version):
            close_approval(gh, issue, text)
            note("Closed the approval for %s: %s" % (old, " ".join(text.split())))


def close_approval(gh, issue, reason):
    body = quiet_mentions(" ".join(reason.split())) + "\n\n" + (issue.get("body") or "")
    gh.edit(issue["number"], body, "closed")


def drop_approval(gh, issue, reason):
    """Closes the approval record of a candidate the canary did not reach: there is nothing to approve."""
    close_approval(gh, issue, "Not on the canary, so there is nothing to approve: %s" % reason)


def ship_canary(gh, env, canary, version, sha, notes, validated):
    # Open the record before rollout so a person can review the candidate while the canary updates.
    issue, previous = open_approval(gh, env, version, sha, notes, validated)
    try:
        update_install(canary, version)
    except Exception as exc:
        if previous:
            # After a failed rollout the old candidate still needs a record. Approval or hold added during the rollout
            # belongs to the new candidate, so keep that record if somebody acted on it.
            issue = gh.issue(issue["number"])
            if not any(person_approval(gh, issue)):
                gh.edit(issue["number"], previous.get("body") or "", "open", title=previous["title"])
                raise
            gh.create_issue(
                previous["title"], previous.get("body") or "", [label["name"] for label in previous["labels"]]
            )
        drop_approval(gh, issue, str(exc))
        raise
    return issue


def release_base(env, previous):
    """What a candidate is compared with: the release stable (TIDY) runs now, which is what its approver reads the changes
    since. The previous tag when stable's release cannot be read or stable is not configured."""
    stable = install("STABLE", env)
    if not stable:
        return previous
    try:
        release = as_tag(running(stable))
    except Fail as exc:
        note("Base: stable's release cannot be read (%s); compared with %s" % (exc, previous))
        return previous
    return release if parse_version(release) else previous


def release_notes_for(gh, env, head, previous):
    """The notes for head since release_base, so an approver sees everything stable would take."""
    return release_notes.build(gh, release_base(env, previous), head)


def approval_waits(issue, approval, held, why=""):
    """Why the canary's release may not go to stable yet, from its approval record (None when there is none)."""
    if issue is None:
        return ["no open approval for this release"]
    number = issue.get("number")
    if held:
        return ["#%s is on hold" % number]
    if not approval:
        return ["#%s is not approved yet%s" % (number, " (a person must approve: %s)" % why if why else "")]
    return []


# ---- the speed check: each route's p95 since the release, against the day before ----


def judged(route):
    method, _, path = str(route).partition(" ")
    return path.startswith("/api/") and not any(part in path for part in SPEED_OUTSIDE)


def speed_check(target, version, base):
    """(lines, regressions) for an install that runs `version`: waits until it has run it SPEED_AFTER, then compares each
    judged route's p95 since then (its p50 under SPEED_TAIL requests) with the day before the install left `base`
    (SPEED_SLOWER with SPEED_MIN requests in each window and SPEED_FLOOR_MS more), and lists the routes over
    SPEED_TARGET_MS. An answer it cannot read is one line and no regression: an older release has no speed route, and
    the check never holds stable on a read that failed."""
    want, name, base = rollout.plain(version), target["name"], rollout.plain(base)
    path = SPEED_PATH + "?" + urllib.parse.urlencode({"base": base})

    def read():
        try:
            code, data = rollout.call(target, "GET", path)
        except Exception:  # noqa: BLE001 - a truncated or refused answer is "not checked", never a crash or a hold
            return None
        if code != 200 or not isinstance(data, dict) or not isinstance(data.get("routes"), list):
            return None
        if rollout.plain(data.get("release")) != want or data.get("base") != base:
            return None
        if not all(isinstance(data.get(k), int) for k in ("since", "now")) or data["now"] < data["since"]:
            return None
        return data

    data = read()
    if data and data["now"] - data["since"] < SPEED_AFTER:
        left = SPEED_AFTER - (data["now"] - data["since"])
        note("Speed: waiting %d s for %s to run v%s %d minutes" % (left, name, want, SPEED_AFTER // 60))
        sleep(left)
        data = read()
    if not data:
        return ["Speed: %s's speed on v%s against v%s cannot be read; not checked" % (name, want, base)], []
    regressions, over, judged_routes, compared = [], [], 0, 0
    for r in data["routes"]:
        route = r.get("route") if isinstance(r, dict) else ""
        before, after = (r.get("before") or {}, r.get("after") or {}) if isinstance(r, dict) else ({}, {})
        try:
            nb, na = int(before.get("n") or 0), int(after.get("n") or 0)
            # An install on an older release sends no p50.
            mark = "p50" if min(nb, na) < SPEED_TAIL and "p50" in before and "p50" in after else "p95"
            b, a, tail = (float(x or 0) for x in (before.get(mark), after.get(mark), after.get("p95")))
        except (TypeError, ValueError):
            continue
        if not judged(route) or na < SPEED_MIN:
            continue
        judged_routes += 1
        compared += nb >= SPEED_MIN
        if tail > SPEED_TARGET_MS:
            over.append("%s %.0f ms (%d requests)" % (route, tail, na))
        if nb >= SPEED_MIN and b and a / SPEED_BUCKET >= SPEED_SLOWER * b and a - b >= SPEED_FLOOR_MS:
            regressions.append(
                "%s %s %.0f ms, was %.0f ms on v%s (%d and %d requests)" % (route, mark, a, b, base, na, nb)
            )
    window = "%d minutes on v%s against v%s" % ((data["now"] - data["since"]) // 60, want, base)
    recorder = data.get("flight_db")  # "missing" or "unreadable": the install's recorder file, not its traffic
    if not judged_routes:
        why = "its flight recorder file is %s" % recorder if recorder else "no route had %d requests" % SPEED_MIN
        return ["Speed: %s, %s: %s; not checked" % (name, window, why)], []
    # No judged route has enough requests from the hour the install last ran `base` (none recorded at all, or only on
    # routes not judged): the routes were measured, not compared.
    if data.get("baseline") == "empty" or not compared:
        verdict = "no v%s baseline recorded; comparison not checked" % base
    else:
        verdict = "none twice as slow"
    lines = [
        "Speed: %s, %s, %d routes: %s"
        % (name, window, judged_routes, "; ".join("SLOWER " + x for x in regressions) or verdict)
    ]
    if over:
        lines.append("Speed: %s routes over %d ms at p95: %s" % (name, SPEED_TARGET_MS, "; ".join(over)))
    return lines, regressions


# ---- promote: canary -> stable ----


def promotion_gate(*, version, canary_status, approval_waits, hold, blockers):
    """Whether stable may take what the canary runs. Returns (waits, faults): waits hold the promotion quietly (no
    approval yet, the approval is on hold, RELEASE_HOLD, a release-blocker issue); faults hold it and are reported.
    Anything this cannot tell (no answer, an unknown state) is a fault, never a pass."""
    waits, faults = list(approval_waits), []
    if not canary_status:
        faults.append("the canary's update status cannot be read")
    else:
        state = canary_status.get("state") or ""
        if rollout.plain(canary_status.get("running")) != rollout.plain(version):
            faults.append(
                "the canary's update status says it runs %s, not %s"
                % (rollout.plain(canary_status.get("running")) or "nothing", rollout.plain(version))
            )
        elif state not in ("healthy", "idle"):
            faults.append(
                "the canary's last update is %s: %s" % (state or "unknown", canary_status.get("message") or "")
            )
    return waits + holds(hold, blockers), faults


def holds(hold, blockers):
    """What holds stable where it is: the RELEASE_HOLD variable and open release-blocker issues."""
    found = ["RELEASE_HOLD is set: %s" % hold.strip()] if (hold or "").strip() else []
    return found + ["release-blocker #%s is open: %s" % (issue.get("number"), issue.get("title")) for issue in blockers]


def _speed_dwell(target, version, base):
    """Elapsed seconds `target` has run `version`, from /api/v2/system/update/speed as a fallback when `history.since`
    is absent, or None when unreadable."""
    want, base_plain = rollout.plain(version), rollout.plain(base)
    path = SPEED_PATH + "?" + urllib.parse.urlencode({"base": base_plain})
    try:
        code, data = rollout.call(target, "GET", path)
    except Exception:  # noqa: BLE001 - unreadable speed fallback fails closed as a wait for risky releases
        return None
    if code != 200 or not isinstance(data, dict):
        return None
    if rollout.plain(data.get("release")) != want:
        return None
    if not all(isinstance(data.get(k), int) for k in ("since", "now")) or data["now"] < data["since"]:
        return None
    return data["now"] - data["since"]


def promote(gh, env, now=None):
    """Canary -> stable, when the canary runs a stable release ahead of stable's, that release is approved (by a person,
    or automatically: approval_state) and not held, past RISKY_DWELL when risky (migrations, runner wire changes or High
    risk notes), healthy and no route answers twice as slowly on the canary (speed_check). Stable's update closes the
    release's approval record, and older ones, saying how it was approved, then marks the release latest. Returns
    (the release stable took, the one it ran before), ("wait", "risky-dwell") when waiting on risky dwell, else None."""
    now = now or datetime.now(timezone.utc)
    canary, stable = install("CANARY", env), install("STABLE", env)
    if not canary or not stable:
        note("Promote: skipped, " + missing("CANARY" if not canary else "STABLE"))
        return None
    try:
        status = read_status(canary)
        stable_release = running(stable)
    except Fail as exc:
        raise Fail("promote: holding, %s" % exc) from exc
    canary_release = rollout.plain(status.get("running"))
    want, have = as_tag(canary_release), as_tag(stable_release)
    if want == have:
        note("Promote: stable already runs %s" % want)
        retire_approvals(gh, want, "Stable (TIDY) already runs %s." % want, inclusive=True)
        return None
    if not parse_version(want) or not parse_version(have) or parse_version(want) <= parse_version(have):
        note("Promote: skipped, the canary's %s is not a stable release ahead of stable's %s" % (want, have))
        return None
    issue = find_approval(gh, want)
    approval, held, why = approval_state(gh, issue, env) if issue else ("", False, "")
    waits, faults = promotion_gate(
        version=want,
        canary_status=status,
        approval_waits=approval_waits(issue, approval, held, why),
        hold=env.get("RELEASE_HOLD", ""),
        blockers=gh.issues(BLOCKER_LABEL),
    )
    if faults:
        raise Fail("promote %s: holding, %s" % (want, "; ".join(faults)))
    if waits:
        note("Promote: holding %s on the canary, %s" % (want, "; ".join(waits)))
        return None
    changed = changed_between(have, want, gh=gh)
    risky = (changed is None or increment.risky_diff(changed)) or (
        release_notes.HIGH_RISK_HEADING in (issue.get("body") or "")
    )
    if risky:
        since = canary_since(status, want)
        elapsed = (now - since).total_seconds() if since is not None else _speed_dwell(canary, want, have)
        if elapsed is None:
            note("Promote: holding %s on the canary, risky release dwell cannot be read" % want)
            return ("wait", "risky-dwell")
        if elapsed < RISKY_DWELL:
            left = int(RISKY_DWELL - elapsed)
            note(
                "Promote: holding %s on the canary, risky release needs %d s more dwell (%d/%d min)"
                % (want, left, int(max(elapsed, 0)) // 60, RISKY_DWELL // 60)
            )
            return ("wait", "risky-dwell")
    # Against the release stable runs, so a slower release held here is never the baseline of the next one.
    lines, slower = speed_check(canary, want, have)
    for line in lines:
        note(line)
    if slower and (env.get("RELEASE_SPEED_HOLD") or "on").strip().lower() != "off":
        raise Fail(
            "promote %s: holding, the canary answers %d route(s) at least %gx slower than on %s (RELEASE_SPEED_HOLD=off "
            "promotes anyway): %s" % (want, len(slower), SPEED_SLOWER, have, "; ".join(slower))
        )
    # The check may have waited minutes: the canary, the approval and the holds are read again before stable moves.
    try:
        status = read_status(canary)
    except Fail as exc:
        raise Fail("promote: holding, %s" % exc) from exc
    issue = find_approval(gh, want)  # a fresh read: a hold added, or the record closed, during the check counts
    approval, held, why = approval_state(gh, issue, env) if issue else ("", False, "")
    waits, faults = promotion_gate(
        version=want,
        canary_status=status,
        approval_waits=approval_waits(issue, approval, held, why),
        hold=env.get("RELEASE_HOLD", ""),
        blockers=gh.issues(BLOCKER_LABEL),
    )
    if faults:
        raise Fail("promote %s: holding, %s" % (want, "; ".join(faults)))
    if waits:
        note("Promote: holding %s on the canary, %s" % (want, "; ".join(waits)))
        return None
    note("Promote: stable %s -> %s (%s)" % (have, want, approval))
    update_install(stable, want, reconcile=True)
    retire_approvals(gh, want, "Promoted to stable (TIDY), %s." % approval, inclusive=True)
    mark_latest(gh, want)
    return want, have


# ---- the release-train issue ----


def marker(key):
    """A hidden line naming the problem, so the same failure is not posted twice in a row."""
    return "<!-- release-train %s -->" % hashlib.sha256("\n".join(key).encode()).hexdigest()[:16]


def reported(gh, key):
    """Whether the open release-train issue's last word is already this problem."""
    found = gh.issues(ISSUE_LABEL)
    return bool(found) and marker(key) in gh.last_text(found[0])


def report(gh, ok, lines, *, key=None, title_="Release train failing", close_title=None, extra=""):
    """Failure: comment on the open release-train issue, or open one; not again when its last comment is the same
    problem (`key`, the failure lines; default `lines`). Success: close the open one. With close_title and nothing open,
    a success files a closed record (hotfixes, a republished release). `extra` is more text under the lines."""
    gh.ensure_label(ISSUE_LABEL, "d93f0b", "The release train and hotfixes: open means a release step failed")
    gh.ensure_label(BLOCKER_LABEL, "b60205", "Holds promotion of the canary release to stable")
    body = "\n".join(["Run: " + run_url(), ""] + ["- " + line for line in lines])
    if extra:
        body += "\n\n" + extra
    found = gh.issues(ISSUE_LABEL)
    if not ok:
        mark = marker(lines if key is None else key)
        body += "\n\n" + mark
        if found and mark in gh.last_text(found[0]):
            print("#%d already reports this; not posted again" % found[0]["number"], file=sys.stderr)
        elif found:
            gh.comment(found[0]["number"], body)
        else:
            gh.create_issue(title_, body, [ISSUE_LABEL])
        return
    for issue in found:
        gh.comment(issue["number"], "Resolved: this run shipped with every step green.\n\n" + body)
        gh.close(issue["number"])
    if close_title and not found:
        issue = gh.create_issue(close_title, body, [ISSUE_LABEL])
        gh.close(issue["number"])


def cmd_step(gh, env, now=None):
    """The train job, on any event: promote the approved canary release first, then ship the first green candidate, or
    validate main's head. Reports a failure, or a shipped release, on the release-train issue."""
    now = now or datetime.now(timezone.utc)
    failures, shipment = [], None

    def step(name, action):
        try:
            action()
        except Fail as exc:
            failures.append(str(exc))
            note("FAILED %s: %s" % (name, exc))
        except Exception as exc:  # noqa: BLE001 - a crash still reaches the issue
            failures.append("%s crashed: %s: %s" % (name, type(exc).__name__, exc))
            note("FAILED %s: %s: %s" % (name, type(exc).__name__, exc))

    record = None
    promoted = []
    step("latest", lambda: catch_up_latest(gh, env))
    # Stable takes the canary's approved release before the canary moves on.
    step("promote", lambda: promoted.append(promote(gh, env, now=now)))
    waiting_risky_dwell = any(v == ("wait", "risky-dwell") for v in promoted)
    plan = {}
    manual = manual_run(env)

    def validate(chosen):
        dispatch_candidate(
            gh,
            chosen["sha"],
            chosen["version"],
            chosen["newest"],
            anchor=chosen.get("anchor"),
            carried=chosen.get("carried"),
            anchor_previous=chosen.get("anchor_previous"),
            omit_previous_page_assets=chosen.get("omit_previous_page_assets", False),
        )

    step(
        "plan",
        lambda: plan.update(
            plan_step(
                gh,
                now,
                event_run(env, gh),
                manual=manual,
                checkout=increment.Checkout(ROOT),
                rerun_infrastructure=True,
            )
        ),
    )
    if plan:
        note("Train: " + plan["why"])
        for line in problems(plan):
            failures.append(line)
            note("REPORTED " + line)
        if plan["action"] == "ship":
            if waiting_risky_dwell:
                # Anti-starvation: do not overwrite a risky canary release while it is still completing its dwell.
                note("Train: deferring ship of %s while the canary completes its risky dwell" % plan["version"])
            else:
                published = {}

                def tag():
                    canary = install("CANARY", env)
                    if not canary:
                        raise Fail("ship: %s; nothing tagged" % missing("CANARY"))
                    base = release_base(env, plan["previous"])
                    notes = release_notes.build(gh, base, plan["sha"])
                    publish(gh, plan["sha"], plan["version"])
                    published.update(canary=canary, base=base, notes=notes)

                def ship():
                    nonlocal shipment, record
                    canary, base, notes = published["canary"], published["base"], published["notes"]
                    try:
                        approval = ship_canary(
                            gh,
                            env,
                            canary,
                            plan["version"],
                            plan["sha"],
                            notes,
                            plan.get("run", {}).get("html_url", ""),
                        )
                    except Fail as exc:
                        state = (
                            "published but not deployed" if exc.unsent else "published; its deployment is unconfirmed"
                        )
                        raise Fail("%s is %s: %s" % (plan["version"], state, exc)) from exc
                    shipment = {"version": plan["version"], "sha": plan["sha"], "base": base}
                    retire_approvals(
                        gh,
                        plan["version"],
                        "Superseded by %s, which is on the canary: %s" % (plan["version"], approval.get("html_url")),
                        inclusive=False,
                    )
                    # With STABLE configured, mark_latest runs after promote() confirms stable healthy.
                    if not install("STABLE", env):
                        if not mark_latest(gh, plan["version"]):
                            record = "Release %s shipped, not marked latest (a newer release is)" % plan["version"]

                step("ship", tag)
                if published:
                    # If the active PT cut window has not run yet and main moved past the candidate, start full
                    # validation as soon as the release is published while the canary updates.
                    after = {}
                    step(
                        "plan the next candidate",
                        lambda: after.update(plan_step(gh, now, checkout=increment.Checkout(ROOT))),
                    )
                    if after.get("action") == "dispatch":
                        note("Train: " + after["why"])
                        step("validate", lambda: validate(after))
                    step("ship", ship)
                if shipment:
                    # Promote the candidate to stable in the same step when approved and not waiting on risky dwell;
                    # promote() marks latest once stable confirms healthy.
                    step("promote", lambda: promoted.append(promote(gh, env, now=now)))
                    if (
                        any(v and v[0] == plan["version"] for v in promoted)
                        and parse_version(gh.latest_tag())
                        and parse_version(gh.latest_tag()) > parse_version(plan["version"])
                    ):
                        record = "Release %s shipped, not marked latest (a newer release is)" % plan["version"]
        elif plan["action"] == "dispatch":
            step("validate", lambda: validate(plan))
        elif plan["action"] == "rerun":
            step("rerun", lambda: gh.rerun_failed(plan["rerun"]["id"]))
    shipped_to_stable = [v for v in promoted if v and v[0] != "wait"]
    if shipped_to_stable:
        # Last, so its wait holds up nothing else: stable's speed on the release it just took against the one before,
        # listed and never held.
        def stable_speed():
            want, had = shipped_to_stable[-1]
            for line in speed_check(install("STABLE", env), want, had)[0]:
                note(line)

        step("speed", stable_speed)
    if failures:
        report(gh, False, list(LOG), key=failures)
    elif shipment:
        report(
            gh,
            True,
            list(LOG),
            close_title=record or ("Release %s republished" % plan["version"] if plan.get("republish") else None),
        )
    output(reported="true")
    return 1 if failures else 0


# ---- hotfix ----


def wait_validation(gh, want, since, timeout=VALIDATION_WAIT):
    deadline = time.monotonic() + timeout
    while True:
        for run in gh.validation_runs():
            started = parse_time(run.get("created_at"))
            if run.get("display_title") != want or not started or started < since:
                continue
            if run.get("status") == "completed":
                if run.get("conclusion") == "success":
                    note("Validation green: %s" % run.get("html_url"))
                    return run
                raise Fail("Release validation ended %s: %s" % (run.get("conclusion"), run.get("html_url")))
            break
        if time.monotonic() >= deadline:
            raise Fail("Release validation for %s did not finish in %d minutes" % (want, timeout // 60))
        sleep(POLL)


def hotfix(gh, env, sha, reason, promote_stable, override_hold=False, record=None):
    """Ships a hotfix to the canary, and to stable when promote_stable and nothing holds it (override_hold passes a hold).
    Its approval record is opened before the canary moves and closed once stable runs it; without stable, it waits for
    approval like any canary release. Its notes go to `record` (a list), for the hotfix's issue."""
    if not reason_ok(reason):
        raise Fail("a hotfix needs a reason of at least a short sentence (15 characters, 3 words)")
    note("Hotfix reason: " + " ".join(reason.split()))
    tags = gh.tags()
    newest = newest_stable(tags)
    if not newest:
        raise Fail("no vX.Y.Z tag to release after")
    sha = gh.head(sha.strip() or "main")
    if not gh.contains("main", sha):
        raise Fail("%s is not on main: land the fix on main first" % sha[:12])
    if gh.compare(newest, sha) != "ahead":
        raise Fail("%s does not come after %s" % (sha[:12], newest))
    if off_line(newest):
        raise Fail(off_line(newest))
    version = next_patch(newest)
    omit_previous_page_assets = gh.browser_security_marker(sha) != gh.browser_security_marker(newest)
    want = title(sha, version, newest, omit_previous_page_assets=omit_previous_page_assets)
    since = datetime.now(timezone.utc)
    existing = next(
        (
            run
            for run in gh.validation_runs()
            if run.get("display_title") == want
            and (run.get("conclusion") == "success" or run.get("status") in UNFINISHED)
        ),
        None,
    )
    if existing and existing.get("conclusion") == "success":
        note("Validation already green: %s" % existing.get("html_url"))
        green = existing
    else:
        if existing:
            since = parse_time(existing.get("created_at")) or since
            note("Waiting for the running validation: %s" % existing.get("html_url"))
        else:
            day = datetime.now(timezone.utc).date().isoformat()
            if full_validations_on(gh.daily_validation_runs(day), day) >= DAILY_FULL_CAP:
                raise Fail(CEILING_HOLD)
            inputs = {"candidate_sha": sha, "previous_release": newest, "version": version}
            if omit_previous_page_assets:
                inputs["omit_previous_page_assets"] = "true"
            gh.dispatch("ci.yml", "main", inputs)
            note("Dispatched Release validation: " + want)
        green = wait_validation(gh, want, since - SKEW)
    notes = release_notes_for(gh, env, sha, newest)
    if record is not None:
        record.append(notes)
    publish(gh, sha, version)
    canary = install("CANARY", env)
    if not canary:
        note("Canary: skipped, %s; stable not touched" % missing("CANARY"))
        mark_latest(gh, version)
        return version
    approval = ship_canary(gh, env, canary, version, sha, notes, green.get("html_url", ""))
    retire_approvals(
        gh,
        version,
        "Superseded by hotfix %s, which is on the canary: %s" % (version, approval.get("html_url")),
        inclusive=False,
    )
    if not promote_stable:
        note("Stable: not promoted (promote_stable is off); the approval for %s decides" % version)
        return version
    stable = install("STABLE", env)
    if not stable:
        note("Stable: skipped, " + missing("STABLE"))
        mark_latest(gh, version)
        return version
    held = holds(env.get("RELEASE_HOLD", ""), gh.issues(BLOCKER_LABEL))
    if held and not override_hold:
        note(
            "Stable: held, %s. The approval for %s waits; or run the hotfix again with override_hold"
            % ("; ".join(held), version)
        )
        return version
    if held:
        note(
            "Stable: HOLD OVERRIDDEN by %s (override_hold): %s"
            % (env.get("GITHUB_ACTOR") or "unknown", "; ".join(held))
        )
    update_install(stable, version, reconcile=True)
    retire_approvals(gh, version, "Promoted to stable (TIDY) by hotfix %s." % version, inclusive=True)
    mark_latest(gh, version)
    return version


def cmd_hotfix(gh, env, sha, reason, promote_stable, override_hold=False):
    version, failure, record = "", None, []
    try:
        version = hotfix(gh, env, sha, reason, promote_stable, override_hold, record=record)
    except Fail as exc:
        failure = str(exc)
        note("FAILED hotfix: %s" % exc)
    except Exception as exc:  # noqa: BLE001 - a crash still reaches the issue
        failure = "%s: %s" % (type(exc).__name__, exc)
        note("FAILED hotfix: %s" % failure)
    short = " ".join(str(reason or "").split())[:80]
    report(
        gh,
        failure is None,
        list(LOG),
        key=[run_url(), short, failure or ""],
        title_="Hotfix failing: " + short,
        close_title="Hotfix %s: %s" % (version, short),
        extra="\n".join(record),
    )
    output(reported="true")
    return 1 if failure else 0


# ---- status ----


def cmd_status(gh, env, now):
    plan = plan_step(gh, now)
    out = {
        "newest_tag": plan["newest"],
        "next": plan["action"],
        "why": plan["why"],
        "hold": env.get("RELEASE_HOLD", ""),
        "needs_person": needs_person(env),
        "blockers": [issue["number"] for issue in gh.issues(BLOCKER_LABEL)],
        "approvals": [],
    }
    for version, issue in open_approvals(gh):
        approval, held, why = approval_state(gh, issue, env)
        out["approvals"].append(
            {"version": version, "number": issue["number"], "approval": approval, "held": held, "needs_person": why}
        )
    for role in ("CANARY", "STABLE"):
        target = install(role, env)
        status = update_status(target) if target else None
        out[role.lower()] = {
            "configured": bool(target),
            "running": (status or {}).get("running"),
            "state": (status or {}).get("state"),
        }
    print(json.dumps(out, indent=2))
    return 0


def cmd_ceiling_held(gh, run_id):
    """ci.yml's hand-off: `held=true` when the ceiling stopped this validation run (its other jobs are done by then),
    so a hold is not handed to the Release Owner as a red validation. A run that cannot be read raises Fail and sets no
    output: the Release Owner is told, as for any red run."""
    held = ceiling_held(gh, gh.workflow_run(run_id))
    print(CEILING_HOLD if held else "not a ceiling stop: a red validation")
    output(held=str(held).lower())
    return 0


def cmd_notes(gh, base, head):
    """The release notes for head since base, on stdout (read-only)."""
    print(release_notes.build(gh, base, head))
    return 0


def need_ops_issues(gh, env):
    """Stop before anything is tagged, published or installed when the ops issues cannot be read: they hold the release
    blockers and the approvals. GitHub answers 401 for an expired token, and 404 for a private repository without one."""
    if gh.issues_repo == gh.repo:
        return
    why = "is missing"
    if (env.get("OPS_ISSUES_TOKEN") or "").strip():
        try:
            gh.issues(BLOCKER_LABEL)
            return
        except Fail as exc:
            why = "does not work (%s)" % exc
    raise Fail(
        "the secret OPS_ISSUES_TOKEN %s, so %s's release blockers and approvals cannot be read. Nothing was released."
        " Renew the secret, or clear the variable OPS_ISSUES_REPO" % (why, gh.issues_repo)
    )


def main(argv=None, env=None, now=None):
    env = dict(os.environ if env is None else env)
    now = now or datetime.now(timezone.utc)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["guard", "step", "promote", "hotfix", "status", "notes", "ceiling-held"])
    parser.add_argument("refs", nargs="*", help="notes: BASE HEAD")
    parser.add_argument("--run", type=int, help="ceiling-held: the validation run id")
    parser.add_argument("--sha", default="")
    parser.add_argument("--reason", default="")
    parser.add_argument("--promote-stable", default="true")
    parser.add_argument("--override-hold", default="false")
    args = parser.parse_args(argv)
    gh = GitHub.from_env(env)
    try:
        if args.command == "guard":
            return cmd_guard(gh, env, now)
        if args.command in ("step", "promote", "hotfix"):
            need_ops_issues(gh, env)
        if args.command == "step":
            return cmd_step(gh, env, now)
        if args.command == "hotfix":
            return cmd_hotfix(
                gh,
                env,
                args.sha,
                args.reason,
                args.promote_stable.strip().lower() == "true",
                args.override_hold.strip().lower() == "true",
            )
        if args.command == "status":
            return cmd_status(gh, env, now)
        if args.command == "ceiling-held":
            if args.run is None:
                print("usage: release_train.py ceiling-held --run RUN_ID", file=sys.stderr)
                return 2
            return cmd_ceiling_held(gh, args.run)
        if args.command == "notes":
            if len(args.refs) != 2:
                print("usage: release_train.py notes BASE HEAD", file=sys.stderr)
                return 2
            return cmd_notes(gh, args.refs[0], args.refs[1])
        promote(gh, env)
        return 0
    except Fail as exc:
        note("FAILED %s: %s" % (args.command, exc))
        if args.command == "guard":
            output(go="false")
        return 1


if __name__ == "__main__":
    sys.exit(main())
