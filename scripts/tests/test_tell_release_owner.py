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


def _serve(status=200, issues=(), runs=None):
    """A fake Tico hook and GitHub API: the open main-red issues, and `runs` ({path prefix: JSON}) for the run reads."""
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(({k.lower(): v for k, v in self.headers.items()}, self.path))
            found = [v for k, v in (runs or {}).items() if self.path.startswith(k)]
            if not found and "/issues?" not in self.path:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(found[0] if found else list(issues)).encode()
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
    base = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GITHUB_", "TICO_RELEASE_OWNER", "OPS_ISSUES_")) and k != "GH_TOKEN"
    }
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
    asked = [path for _, path in calls if isinstance(path, str)]
    [(_, red), (_, other)] = [call for call in calls if isinstance(call[1], bytes)]
    assert asked[0].startswith("/repos/ticoteam/tico/issues?labels=main-red&state=open")
    assert all("/repos/ticoteam/tico/" in path for path in asked)  # every lookup is for the validation only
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


GREEN = "https://github.com/ticoteam/tico/actions/runs/"


def test_a_red_validation_names_the_last_green_run_before_it_even_before_its_alarm_exists():
    """The break's first failure has no alarm yet (main-red.yml opens it after the run), so the hand-off also names the
    newest green validation of the same workflow and branch created before this run: every red run of one break names
    the same green run, and the first red run after main recovers names the run that recovered it."""
    workflow_runs = [
        {"id": 50, "created_at": "2026-11-30T22:20:00Z", "html_url": GREEN + "50"},  # after this run: not before it
        {"id": 42, "created_at": "2026-11-30T21:41:05Z", "html_url": GREEN + "42"},
        {
            "id": 41,
            "created_at": "2026-11-30T21:00:00Z",
            "updated_at": "2026-11-30T21:14:00Z",
            "html_url": GREEN + "41",
        },
        {"id": 30, "created_at": "2026-11-30T19:00:00Z", "html_url": GREEN + "30"},
    ]
    runs = {
        "/repos/ticoteam/tico/actions/runs/42": {"id": 42, "workflow_id": 7, "created_at": "2026-11-30T21:41:05Z"},
        "/repos/ticoteam/tico/actions/workflows/7/runs?": {"workflow_runs": workflow_runs},
    }
    server, calls = _serve(runs=runs)
    port = server.server_port
    env = dict(
        TICO_RELEASE_OWNER_HOOK="http://127.0.0.1:%d/hook" % port,
        TICO_RELEASE_OWNER_HOOK_SECRET="s",
        GITHUB_API_URL="http://127.0.0.1:%d" % port,
        GITHUB_SERVER_URL="https://github.com",
        GITHUB_REPOSITORY="ticoteam/tico",
        GITHUB_REF="refs/heads/main",
        GITHUB_RUN_ID="42",
    )
    try:
        result = _run("validation-red", "Validate %s as v0.6.426 from v0.6.425" % ("a" * 40), **env)
        flaky = _run("queue-flaky", "backend/tests/test_a.py::test_b", **env)
    finally:
        server.shutdown()
    assert result.returncode == 0 and flaky.returncode == 0, result.stderr + flaky.stderr
    [red, other] = [json.loads(body) for _, body in calls if isinstance(body, bytes)]
    assert red["alarm"] == "" and red["green"] == GREEN + "41" and red["green_at"] == "2026-11-30T21:14:00Z"
    [listed] = [path for _, path in calls if isinstance(path, str) and "/workflows/" in path]
    assert "branch=main" in listed and "status=success" in listed
    assert "created=%3C2026-11-30T21:41:05Z" in listed  # pages from before this run: newer green runs cannot fill it
    assert other["green"] == ""  # only a validation of main names a break


def test_without_the_run_lookup_the_alarm_and_release_still_name_the_break():
    server, calls = _serve(issues=[{"number": 5721}])  # the run reads answer 404
    port = server.server_port
    try:
        result = _run(
            "validation-red",
            "Validate %s as v0.6.426 from v0.6.425" % ("a" * 40),
            TICO_RELEASE_OWNER_HOOK="http://127.0.0.1:%d/hook" % port,
            TICO_RELEASE_OWNER_HOOK_SECRET="s",
            GITHUB_API_URL="http://127.0.0.1:%d" % port,
            GITHUB_REPOSITORY="ticoteam/tico",
            GITHUB_REF="refs/heads/main",
            GITHUB_RUN_ID="42",
        )
    finally:
        server.shutdown()
    assert result.returncode == 0, result.stderr
    [sent] = [json.loads(body) for _, body in calls if isinstance(body, bytes)]
    assert sent["green"] == "" and sent["alarm"] == "5721"
    assert sent["release"] == "ticoteam/tico@refs/heads/main@v0.6.426"


def test_an_alarm_opened_before_the_last_green_run_ended_is_the_last_breaks_and_is_not_sent():
    """main-red.yml closes the alarm in its own job after the green run, later or not at all, so the first red run of the
    next break can still read it open."""
    runs = {
        "/repos/ticoteam/tico/actions/runs/42": {"id": 42, "workflow_id": 7, "created_at": "2026-11-30T23:00:00Z"},
        "/repos/ticoteam/tico/actions/workflows/7/runs?": {
            "workflow_runs": [
                {
                    "id": 41,
                    "created_at": "2026-11-30T22:12:00Z",
                    "updated_at": "2026-11-30T22:26:00Z",
                    "html_url": "g41",
                }
            ]
        },
    }
    sent = {}
    for opened in ("2026-11-30T21:33:51Z", "2026-11-30T23:15:00Z"):  # before the green run ended; after it
        server, calls = _serve(issues=[{"number": 5721, "created_at": opened}], runs=runs)
        port = server.server_port
        try:
            result = _run(
                "validation-red",
                "Validate %s as v0.6.426 from v0.6.425" % ("a" * 40),
                TICO_RELEASE_OWNER_HOOK="http://127.0.0.1:%d/hook" % port,
                TICO_RELEASE_OWNER_HOOK_SECRET="s",
                GITHUB_API_URL="http://127.0.0.1:%d" % port,
                GITHUB_REPOSITORY="ticoteam/tico",
                GITHUB_REF="refs/heads/main",
                GITHUB_RUN_ID="42",
            )
        finally:
            server.shutdown()
        assert result.returncode == 0, result.stderr
        [sent[opened]] = [json.loads(body) for _, body in calls if isinstance(body, bytes)]
    assert sent["2026-11-30T21:33:51Z"]["alarm"] == "" and sent["2026-11-30T21:33:51Z"]["green"] == "g41"
    assert sent["2026-11-30T23:15:00Z"]["alarm"] == "5721"


def test_ops_issues_repo_routes_open_alarm_only_and_keeps_run_lookups_on_code_repo():
    runs = {
        "/repos/ticoteam/tico/actions/runs/42": {"id": 42, "workflow_id": 7, "created_at": "2026-11-30T23:00:00Z"},
        "/repos/ticoteam/tico/actions/workflows/7/runs?": {
            "workflow_runs": [
                {
                    "id": 41,
                    "created_at": "2026-11-30T22:12:00Z",
                    "updated_at": "2026-11-30T22:26:00Z",
                    "html_url": GREEN + "41",
                }
            ]
        },
    }
    server, calls = _serve(issues=[{"number": 5115, "created_at": "2026-11-30T23:15:00Z"}], runs=runs)
    port = server.server_port
    try:
        result = _run(
            "validation-red",
            "Validate %s as v0.6.426 from v0.6.425" % ("a" * 40),
            TICO_RELEASE_OWNER_HOOK="http://127.0.0.1:%d/hook" % port,
            TICO_RELEASE_OWNER_HOOK_SECRET="s",
            GITHUB_API_URL="http://127.0.0.1:%d" % port,
            GITHUB_REPOSITORY="ticoteam/tico",
            GITHUB_REF="refs/heads/main",
            GITHUB_RUN_ID="42",
            GH_TOKEN="code_tok",
            OPS_ISSUES_REPO="ticoteam/tico-internal",
            OPS_ISSUES_TOKEN="ops_tok",
        )
    finally:
        server.shutdown()
    assert result.returncode == 0, result.stderr
    gets = [(headers.get("authorization"), path) for headers, path in calls if isinstance(path, str)]
    [sent] = [json.loads(body) for _, body in calls if isinstance(body, bytes)]
    assert gets[0][0] == "Bearer ops_tok"
    assert gets[0][1].startswith("/repos/ticoteam/tico-internal/issues?labels=main-red&state=open")
    assert len(gets) == 3
    assert all(
        auth == "Bearer code_tok" and path.startswith("/repos/ticoteam/tico/actions/") for auth, path in gets[1:]
    )
    assert sent["alarm"] == "5115" and sent["green"] == GREEN + "41"
    assert sent["release"] == "ticoteam/tico@refs/heads/main@v0.6.426"


def test_ops_issues_token_is_ignored_when_ops_issues_repo_is_blank_or_same_and_whitespace_is_trimmed():
    for ops_repo, want_repo, want_auth in (
        ("  ", "ticoteam/tico", "Bearer code_tok"),
        ("ticoteam/tico", "ticoteam/tico", "Bearer code_tok"),
        ("  ticoteam/tico-internal  ", "ticoteam/tico-internal", "Bearer ops_tok"),
    ):
        server, calls = _serve(issues=[{"number": 5115, "created_at": "2026-11-30T23:15:00Z"}])
        port = server.server_port
        try:
            result = _run(
                "validation-red",
                "Validate %s as v0.6.426 from v0.6.425" % ("a" * 40),
                TICO_RELEASE_OWNER_HOOK="http://127.0.0.1:%d/hook" % port,
                TICO_RELEASE_OWNER_HOOK_SECRET="s",
                GITHUB_API_URL="http://127.0.0.1:%d" % port,
                GITHUB_REPOSITORY="ticoteam/tico",
                GITHUB_REF="refs/heads/main",
                GH_TOKEN="code_tok",
                OPS_ISSUES_REPO=ops_repo,
                OPS_ISSUES_TOKEN="  ops_tok  ",
            )
        finally:
            server.shutdown()
        assert result.returncode == 0, result.stderr
        [(auth, path)] = [(headers.get("authorization"), p) for headers, p in calls if isinstance(p, str)]
        assert auth == want_auth and path.startswith(f"/repos/{want_repo}/issues?labels=main-red&state=open")
