"""The release validation's waits for this run's own jobs (ci.yml: the images wait for the Linux binaries, the gate
waits for the binaries and the amd64 images), through scripts/ci/wait_for_jobs.py.

On attempt 2 of run 48444715106 (Dec 9) GitHub answered every 100-job request for the attempt's jobs with HTTP 502,
while a 30-job page of the same attempt listed the finished ARM binary build. The ARM image retried the 100-job request
for nearly 30 minutes, past its own 12-minute bound, and was cancelled. These tests drive the wait with a fake GitHub
and a fake clock."""

import http.client
import importlib.util
from email.message import Message
import io
import json
from pathlib import Path
import urllib.error

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("wait_for_jobs", ROOT / "scripts/ci/wait_for_jobs.py")
assert spec and spec.loader
wait = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wait)

ARM = {
    "prefix": "native-linux (",
    "contains": ["linux-arm64"],
    "count": 1,
    "minutes": 12,
    "what": "release Linux binaries",
}


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds >= 0
        self.now += seconds


def _job(name, status="completed", conclusion="success"):
    return {"name": name, "status": status, "conclusion": conclusion if status == "completed" else None}


def _filler(n):
    return [_job(f"gate (python-{i})", "in_progress") for i in range(n)]


class GitHub:
    """This attempt's jobs, served the way the Actions API pages them. A request for more than `largest` jobs a page
    fails with HTTP 502 after `slow` seconds, as the 100-job request did on run 48444715106 attempt 2."""

    def __init__(self, clock, jobs, *, largest=100, slow=0.0, answer_seconds=0.0):
        self.clock, self.jobs, self.largest, self.slow = clock, jobs, largest, slow
        self.answer_seconds = answer_seconds
        self.requests, self.timeouts = [], []
        self.down = False

    def __call__(self, url, timeout):
        assert timeout > 0
        self.requests.append(url)
        self.timeouts.append((self.clock.now, timeout))
        query = dict(part.split("=") for part in url.split("?", 1)[1].split("&"))
        per_page, page = int(query["per_page"]), int(query.get("page", 1))
        if self.down or per_page > self.largest:
            self.clock.now += min(self.slow, timeout)
            raise urllib.error.HTTPError(url, 502, "Bad Gateway", Message(), io.BytesIO(b""))
        self.clock.now += self.answer_seconds
        jobs = self.jobs() if callable(self.jobs) else self.jobs
        return {"total_count": len(jobs), "jobs": jobs[(page - 1) * per_page : page * per_page]}


def _run(github, clock, capsys, **overrides):
    options = {**ARM, **overrides}
    code = wait.wait(
        fetch=github,
        url="https://api.github.com/repos/o/r/actions/runs/1/attempts/2/jobs",
        clock=clock,
        **options,
    )
    return code, capsys.readouterr().out


def test_a_retry_finds_the_finished_binary_build_while_100_job_pages_fail(capsys):
    clock = Clock()
    jobs = [*_filler(40), _job("native-linux (linux-arm64, ubuntu-24.04-arm)")]
    github = GitHub(clock, jobs, largest=30, slow=60)
    code, out = _run(github, clock, capsys)
    assert code == 0, out
    assert all("per_page=30" in url for url in github.requests)
    assert any("page=2" in url for url in github.requests), "the ARM build is on the second 30-job page"
    assert clock.now < 60


def test_a_lookup_outage_ends_at_the_deadline_with_a_lookup_error(capsys):
    clock = Clock()
    github = GitHub(clock, [_job("native-linux (linux-arm64)")], slow=60)
    github.down = True
    code, out = _run(github, clock, capsys)
    assert code == 1
    assert "::error::Could not read this run's jobs from GitHub" in out and "HTTP 502" in out
    assert "linux-arm64" in out
    # The bound is elapsed time, not a count of polls: a slow 502 cannot stretch 12 minutes into 30.
    assert 12 * 60 <= clock.now <= 12 * 60 + 1


def test_a_slow_page_cannot_carry_the_listing_past_the_deadline(capsys):
    # Review at 8ae23ec: with a six-second budget, a full first page answered at six seconds and pages 2-5 still
    # went out with a one-second floor, so the wait returned at ten seconds.
    clock = Clock()
    jobs = [*_filler(40), _job("native-linux (linux-arm64)")]
    github = GitHub(clock, jobs, answer_seconds=6)
    code, out = _run(github, clock, capsys, minutes=0.1)
    assert code == 1
    assert "::error::Could not read this run's jobs from GitHub" in out and "deadline" in out
    assert "linux-arm64" in out
    assert len(github.requests) == 1, "no page is requested at or after the deadline"
    assert clock.now <= 6


def test_each_page_gets_only_the_time_left(capsys):
    clock = Clock()
    jobs = [*_filler(40), _job("native-linux (linux-arm64)")]
    github = GitHub(clock, jobs, answer_seconds=5.5)
    code, _ = _run(github, clock, capsys, minutes=0.1)
    assert code == 1
    assert all(start + timeout <= 6 for start, timeout in github.timeouts), github.timeouts


def test_a_truncated_answer_is_a_lookup_failure_that_is_retried(monkeypatch, capsys):
    clock = Clock()
    answers = iter(["truncated", "whole"])

    class Answer(io.BytesIO):
        def __enter__(self):
            return self

        def read(self, *args):
            raise http.client.IncompleteRead(b'{"total_count": 1, "jo', 40)

    def urlopen(request, timeout):
        if next(answers) == "truncated":
            return Answer()
        return io.BytesIO(json.dumps({"total_count": 1, "jobs": [_job("native-linux (linux-arm64)")]}).encode())

    monkeypatch.setattr(wait.urllib.request, "urlopen", urlopen)
    code, out = _run(wait.github_fetch("t"), clock, capsys)
    assert code == 0, out
    assert "::warning::Reading this run's jobs failed (IncompleteRead" in out


def test_a_listing_short_of_its_total_is_a_lookup_error_not_a_missing_build(capsys):
    clock = Clock()

    def short(url, timeout):
        clock.now += 1
        return {"total_count": 85, "jobs": []}

    code, out = _run(short, clock, capsys)
    assert code == 1
    assert "was not found" not in out
    assert "::error::Could not read this run's jobs from GitHub" in out and "0 of 85" in out


def test_a_build_still_running_at_the_deadline_is_a_timeout_not_a_lookup_error(capsys):
    clock = Clock()
    github = GitHub(clock, [_job("native-linux (linux-arm64)", "in_progress")])
    code, out = _run(github, clock, capsys)
    assert code == 1
    assert "::error::The release Linux binaries were not built within 12 minutes." in out
    assert "Could not read" not in out


def test_a_missing_required_build_fails_at_once(capsys):
    clock = Clock()
    github = GitHub(clock, [_job("native-linux (linux-x86_64)")])
    code, out = _run(github, clock, capsys)
    assert code == 1
    assert "::error::The native-linux linux-arm64 build was not found." in out
    assert clock.now == 0


def test_a_failed_required_build_fails_at_once(capsys):
    clock = Clock()
    github = GitHub(clock, [_job("native-linux (linux-arm64)", conclusion="failure")])
    code, out = _run(github, clock, capsys)
    assert code == 1
    assert "::error::The release Linux binaries did not build." in out


def test_the_wait_polls_until_the_build_finishes(capsys):
    clock = Clock()
    states = iter(["queued", "in_progress", "in_progress", "completed"])
    github = GitHub(clock, lambda: [_job("native-linux (linux-arm64)", next(states))])
    code, _ = _run(github, clock, capsys)
    assert code == 0
    assert len(github.requests) == 4


def test_some_failed_polls_then_a_good_one_is_a_pass(capsys):
    clock = Clock()
    github = GitHub(clock, [_job("native-linux (linux-arm64)")], slow=30)
    answers = iter([True, True, False])
    original = github.__call__

    def flaky(url, timeout):
        github.down = next(answers, False)
        return original(url, timeout)

    code, out = _run(flaky, clock, capsys)
    assert code == 0, out
    assert out.count("::warning::") == 2


def test_the_product_wait_needs_all_three_amd64_images(capsys):
    clock = Clock()
    done = [_job(f"images ({image}, amd64)") for image in ("tico", "tico-runner")]
    states = iter(["in_progress", "completed"])
    github = GitHub(
        clock,
        lambda: [
            *done,
            _job("images (tico-updater, amd64)", next(states)),
            _job("images (tico, arm64)", "in_progress"),
        ],
    )
    code, _ = _run(github, clock, capsys, prefix="images (", contains=["amd64"], count=3, minutes=20, what="images")
    assert code == 0


def test_a_permission_error_is_not_retried(capsys):
    clock = Clock()

    def forbidden(url, timeout):
        raise urllib.error.HTTPError(
            url, 403, "Forbidden", Message(), io.BytesIO(b"Resource not accessible by integration")
        )

    code, out = _run(forbidden, clock, capsys)
    assert code == 1
    assert "::error::Could not read this run's jobs from GitHub: HTTP 403" in out
    assert clock.now == 0


def test_the_command_line_reads_the_run_from_the_environment(monkeypatch, capsys):
    seen = {}

    def fake_wait(**kwargs):
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(wait, "wait", fake_wait)
    monkeypatch.setenv("GITHUB_API_URL", "https://api.github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_RUN_ID", "48444715106")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("GH_TOKEN", "t")
    argv = [
        "--prefix",
        "native-linux (",
        "--contains",
        "linux-arm64",
        "--count",
        "1",
        "--minutes",
        "12",
        "--what",
        "release Linux binaries",
    ]
    assert wait.main(argv) == 0
    assert seen["url"] == "https://api.github.com/repos/o/r/actions/runs/48444715106/attempts/2/jobs"
    assert seen["contains"] == ["linux-arm64"] and seen["count"] == 1 and seen["minutes"] == 12.0


def test_fetch_stops_reading_a_trickling_answer_at_its_timeout(monkeypatch):
    now = [0.0]

    class Trickle:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size=-1):
            now[0] += 3
            return b" "

    monkeypatch.setattr(wait.urllib.request, "urlopen", lambda request, timeout: Trickle())
    monkeypatch.setattr(wait, "_now", lambda: now[0])
    with pytest.raises(TimeoutError):
        wait.github_fetch("t")("https://api.github.com/x?per_page=30&page=1", 7)
    assert now[0] <= 7 + 3


def test_fetch_sends_the_token_and_reads_json(monkeypatch):
    sent = {}

    def urlopen(request, timeout):
        sent["auth"] = request.get_header("Authorization")
        sent["timeout"] = timeout
        return io.BytesIO(json.dumps({"total_count": 0, "jobs": []}).encode())

    monkeypatch.setattr(wait.urllib.request, "urlopen", urlopen)
    fetch = wait.github_fetch("t")
    assert fetch("https://api.github.com/x?per_page=30&page=1", 7) == {"total_count": 0, "jobs": []}
    assert sent == {"auth": "Bearer t", "timeout": 7}
