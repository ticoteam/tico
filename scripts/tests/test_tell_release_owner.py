"""scripts/ci/tell_release_owner.sh: CI hands a failed queue group, a retry-only pass or a red validation of main to the
Release Owner bot through an incoming webhook, signed the way Tico's own `hmac` preset checks."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import threading

from backend import trigger_presets
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci/tell_release_owner.sh"


def _serve(status=200, issues=()):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # GitHub's issues list, for the open main-red alarm
            calls.append(({k.lower(): v for k, v in self.headers.items()}, self.path))
            body = json.dumps(list(issues)).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            calls.append(({k.lower(): v for k, v in self.headers.items()}, body))
            self.send_response(status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, calls


def _run(*args, **env):
    base = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "TICO_RELEASE_OWNER"))}
    base["GITHUB_API_URL"] = "http://127.0.0.1:1"  # never GitHub itself: a test that names no API finds no alarm
    return subprocess.run(["bash", str(SCRIPT), *args], env={**base, **env}, capture_output=True, text=True, timeout=60)


def test_a_hand_off_is_signed_so_tico_accepts_it_and_names_the_run():
    server, calls = _serve()
    try:
        result = _run(
            "queue-flaky",
            "backend/tests/test_a.py::test_b",
            TICO_RELEASE_OWNER_HOOK="http://127.0.0.1:%d/api/v2/hooks/release/x" % server.server_port,
            TICO_RELEASE_OWNER_HOOK_SECRET="s3cret",
            GITHUB_SERVER_URL="https://github.com",
            GITHUB_REPOSITORY="ticoteam/tico",
            GITHUB_RUN_ID="42",
            GITHUB_RUN_ATTEMPT="2",
            GITHUB_SHA="abc",
            GITHUB_EVENT_NAME="merge_group",
        )
    finally:
        server.shutdown()
    assert result.returncode == 0, result.stderr
    [(headers, body)] = calls
    ok, why = trigger_presets._hmac(headers, body, "s3cret", 0)  # the check an `hmac` trigger runs on each call
    assert ok, why
    assert headers["idempotency-key"] == "42-2-queue-flaky"  # a resent call is the same delivery to Tico
    sent = json.loads(body)
    assert sent["kind"] == "queue-flaky" and sent["run"] == "https://github.com/ticoteam/tico/actions/runs/42"
    assert sent["detail"] == "backend/tests/test_a.py::test_b" and sent["event"] == "merge_group"


def test_without_the_hook_or_when_tico_refuses_it_never_fails_its_job():
    assert "nothing sent" in _run("queue-failed").stdout
    server, calls = _serve(status=500)
    try:
        result = _run(
            "validation-red",
            TICO_RELEASE_OWNER_HOOK="http://127.0.0.1:%d/" % server.server_port,
            TICO_RELEASE_OWNER_HOOK_SECRET="s",
        )
    finally:
        server.shutdown()
    assert result.returncode == 0 and "Release Owner not told" in result.stdout
    assert calls  # it tried


def test_queue_groups_and_red_validations_of_main_call_it_with_the_hook_secrets():
    checks = yaml.safe_load((ROOT / ".github/workflows/pr-checks.yml").read_text())["jobs"]
    owner = checks["release-owner"]
    assert owner["needs"] == ["checks", "timings"] and "merge_group" in owner["if"]
    assert checks["checks"]["outputs"]["failed"] == "${{ steps.verdict.outputs.failed }}"
    assert checks["timings"]["outputs"]["flaky"] == "${{ steps.flaky.outputs.tests }}"
    assert "release-owner" not in checks["checks"]["needs"]  # never part of the required check
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    runs = [
        step["run"]
        for step in owner["steps"] + ci["main-red"]["steps"]
        if "tell_release_owner.sh" in step.get("run", "")
    ]
    assert [run.split()[1] for run in runs] == ["queue-failed", "queue-flaky", "validation-red"]
    for step in owner["steps"] + ci["main-red"]["steps"]:
        if "tell_release_owner.sh" in step.get("run", ""):
            assert step["env"]["TICO_RELEASE_OWNER_HOOK"] == "${{ secrets.TICO_RELEASE_OWNER_HOOK }}"


def test_a_red_validation_names_its_break_so_tico_keeps_one_task_for_it():
    issues = [{"number": 5120}, {"number": 5115}, {"number": 4000, "pull_request": {}}]
    server, calls = _serve(issues=issues)
    port = server.server_port
    env = dict(
        TICO_RELEASE_OWNER_HOOK="http://127.0.0.1:%d/hook" % port,
        TICO_RELEASE_OWNER_HOOK_SECRET="s",
        GITHUB_API_URL="http://127.0.0.1:%d" % port,
        GITHUB_REPOSITORY="ticoteam/tico",
        GITHUB_REF="refs/heads/main",
        GITHUB_RUN_ID="42",
        GITHUB_RUN_ATTEMPT="2",
    )
    try:
        result = _run("validation-red", "Validate %s as v0.6.254 from v0.6.253" % ("a" * 40), **env)
        flaky = _run("queue-flaky", "backend/tests/test_a.py::test_b", **env)
    finally:
        server.shutdown()
    assert result.returncode == 0 and flaky.returncode == 0, result.stderr + flaky.stderr
    [(_, asked), (_, red), (_, other)] = calls  # one alarm lookup, for the validation only
    assert asked.startswith("/repos/ticoteam/tico/issues?labels=main-red&state=open")
    sent = json.loads(red)
    assert sent["alarm"] == "5115"  # the oldest open issue, as scripts/main_red.py edits; a pull request is no alarm
    assert sent["release"] == "ticoteam/tico@refs/heads/main@v0.6.254" and sent["version"] == "v0.6.254"
    assert sent["attempt"] == "https://github.com/ticoteam/tico/actions/runs/42/attempts/2"
    assert {k: json.loads(other)[k] for k in ("alarm", "release", "version")} == {
        "alarm": "",
        "release": "",
        "version": "",
    }


def test_without_an_alarm_lookup_the_release_still_names_the_break():
    server, calls = _serve()
    try:
        result = _run(
            "validation-red",
            "Validate %s as v0.6.254 from v0.6.253" % ("a" * 40),
            TICO_RELEASE_OWNER_HOOK="http://127.0.0.1:%d/hook" % server.server_port,
            TICO_RELEASE_OWNER_HOOK_SECRET="s",
            GITHUB_API_URL="http://127.0.0.1:1",  # nothing listens: the lookup fails
            GITHUB_REPOSITORY="ticoteam/tico",
            GITHUB_REF="refs/heads/main",
        )
    finally:
        server.shutdown()
    assert result.returncode == 0, result.stderr
    [(_, body)] = calls
    sent = json.loads(body)
    assert sent["alarm"] == "" and sent["release"] == "ticoteam/tico@refs/heads/main@v0.6.254"
