"""scripts/install.sh --local and --recommended: the quick start, its computer and its switches, run for real against a local
release with docker, curl and the host checks stubbed (the `box` of test_install_runner.py)."""

import os
import pty
import re
import stat
import subprocess
import sys
import time

import pytest

from setup.tests.helpers.install_runner import box, install  # noqa: F401  (box is a fixture)

# on_a_terminal forks with pty.fork() while pytest-xdist's threads run. The child only execs sh, so the stdlib's
# forkpty warning about locks held by other threads does not apply to these tests.
pytestmark = pytest.mark.filterwarnings("ignore:This process .* is multi-threaded, use of forkpty:DeprecationWarning")

TOKEN = "owner-token-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
CODE = "enroll_code-1234567890"
INVITE = "inv_SECRET-0123456789"
DOCKER = """#!/bin/sh
echo "docker $*" >> "$STUB_LOG"
case "$*" in
  "compose version --short") echo 2.29.7 ;;
  "version --format"*) echo 27.0.0 ;;
  "container inspect -f {{range .Config.Cmd}}"*) [ -n "${STUB_RUNNER_URL:-}" ] || exit 1; printf 'join\\n--url\\n%s\\n--label\\nbox\\n' "$STUB_RUNNER_URL" ;;
  "volume inspect tico-runner"|"container inspect"*) exit 1 ;;
  "compose exec -T server cat /data/local-owner.token") echo "$STUB_TOKEN" ;;
  "network inspect tico_default") [ -z "${STUB_NO_NETWORK:-}" ] || exit 1 ;;
esac
exit 0
"""
# The health check answers; the enrollment call records how it was asked (its argv and its --config on stdin) and
# answers like the server: a code, or the 422 it gives a write without an Idempotency-Key (always, with STUB_REFUSE);
# every other call (the release download, file://) is the real curl.
CURL = """#!/bin/sh
case "$*" in
  *healthz*) echo ok ;;
  *enrollments*) echo "curl $*" >> "$STUB_LOG"; cat > "$STUB_CURL_CONFIG"
    case "$*" in
      *"Idempotency-Key: "?*) [ -n "${STUB_REFUSE:-}" ] || [ -n "${STUB_NO_CODE:-}" ] || printf '{"code": "%s", "expires_at": "2026-10-18T23:00:00Z", "operator": null}\\n' "$STUB_CODE" ;;
      *) STUB_REFUSE=1 ;;
    esac
    [ -z "${STUB_REFUSE:-}" ] || printf '{"error":{"code":"idempotency_key","detail":"Provide an Idempotency-Key of 1–200 characters"}}\\n' ;;
  *) exec /usr/bin/curl "$@" ;;
esac
"""


@pytest.fixture
def server(box):  # noqa: F811
    for name, text in (("docker", DOCKER), ("curl", CURL)):
        (box["stubs"] / name).write_text(text)
        (box["stubs"] / name).chmod(0o755)
    box["config"] = box["tmp"] / "curl-config"
    box["env"] = {"STUB_TOKEN": TOKEN, "STUB_CODE": CODE, "STUB_CURL_CONFIG": str(box["config"])}
    box["computer"] = box["dir"].parent / (box["dir"].name + "-runner")
    return box


def run(box, *args, **env):
    return install(box, *args, **box["env"], **env)


OFFLINE = {"TICO_SUPPORT": "off", "TICO_TELEMETRY": "off", "TICO_UPDATE_CHECK": "off"}


def show_exported(box, *names):
    """Each docker line in the log ends with what these variables were in its environment, which Compose reads before
    .env."""
    values = " ".join(f"${{{name}-unset}}" for name in names)
    (box["stubs"] / "docker").write_text(DOCKER.replace('"docker $*"', f'"docker $* [{values}]"'))


def env_of(path):
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if line and not line.startswith("#"))


def test_recommended_writes_the_choices_and_the_invite_and_never_shows_the_invite(server):
    r = run(server, "--recommended", "--owner-email", "ana@example.com", TICO_GATEWAY_INVITE=INVITE)
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(server["dir"] / ".env")
    assert {
        k: env.get(k)
        for k in (
            "TICO_INSTALL_PRESET",
            "TICO_MODELS_PRESET",
            "TICO_SUPPORT",
            "TICO_GATEWAY_INVITE",
            "TICO_TEAM_NAME",
            "TICO_OWNER_EMAIL",
        )
    } == {
        "TICO_INSTALL_PRESET": "recommended",
        "TICO_MODELS_PRESET": "subscriptions",
        "TICO_SUPPORT": "on",
        "TICO_GATEWAY_INVITE": INVITE,
        "TICO_TEAM_NAME": '"My Team"',
        "TICO_OWNER_EMAIL": "ana@example.com",
    }
    # Quick-start sign-in: no domain, no sign-in proxy, no OAuth client, and no hosted mark on a self-hosted install.
    assert not {"TICO_DOMAIN", "TICO_AUTH_PROXY", "TICO_OIDC_CLIENT_ID", "TICO_HOSTED"} & set(env)
    assert stat.S_IMODE((server["dir"] / ".env").stat().st_mode) == 0o600
    # The invite is in .env only: never in what the install prints, nor on any command line it ran.
    assert INVITE not in r.stdout + r.stderr and INVITE not in server["log"].read_text()
    # Dev 210 enrolls on the first start, so the install says it will connect, not that it has.
    assert "Tico Agent Tools: it connects on the first start, from the invite this install was given." in r.stdout
    assert f"/api/v2/local-signin?token={TOKEN}" in r.stdout
    assert "One step is left:" in r.stdout and "no computer to run bots" not in r.stdout


@pytest.mark.parametrize("mode", ["--local", "--recommended"])
def test_the_quick_start_adds_a_docker_computer_on_the_server_network_without_the_owner_token_on_a_command_line(
    server, mode
):
    r = run(server, mode, "--owner-email", "ana@example.com")
    assert r.returncode == 0, r.stdout + r.stderr
    computer = server["computer"]
    assert env_of(computer / ".env") == {
        "TICO_URL": "http://server:8765",
        "TICO_CODE": CODE,
        "TICO_RUNNER_LABEL": '"Server computer"',
        "TICO_TAG": "v0.6.452",
        "TICO_UPDATER_TAG": "v0.6.452",
        "TICO_SCREEN": "1",
    }
    assert "name: tico_default" in (computer / "runner.override.yaml").read_text()
    log = server["log"].read_text()
    assert "docker compose -f runner.compose.yaml -f runner.override.yaml up -d" in log  # the Docker runner, isolated
    assert "/api/v2/enrollments" in log and TOKEN not in log  # the token went on stdin
    assert server["config"].read_text() == f'header = "Authorization: Bearer {TOKEN}"\n'
    # The server refuses an enrollment without an Idempotency-Key (the stub answers 422 then, as the server does).
    key = re.search(r"Idempotency-Key: (\S+)", log).group(1)
    assert 1 <= len(key) <= 200
    assert not (server["dir"] / "runner.compose.yaml").exists()  # the server's directory is its own


@pytest.mark.parametrize(
    "trouble, env", [("no code", {"STUB_NO_CODE": "1"}), ("no Docker network", {"STUB_NO_NETWORK": "1"})]
)
def test_a_server_computer_that_cannot_start_leaves_the_install_running_and_says_how_to_add_it(server, trouble, env):
    r = run(server, "--recommended", "--owner-email", "ana@example.com", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Add it later: Settings > Computers > Add computer" in r.stderr, trouble
    assert env_of(server["dir"] / ".env")["TICO_INSTALL_PRESET"] == "recommended"
    assert "Tico is running on this computer only." in r.stdout
    assert "This install has no computer to run bots on yet" in r.stdout and "One step is left" not in r.stdout


@pytest.mark.parametrize("found_in", ["its .env", "its container"])
def test_a_runner_that_already_serves_another_tico_server_is_never_taken_over(server, found_in):
    """The server's own computer shares the default runner's directory, project and container."""
    other, env, saved = "https://tico.acme.example", {}, ""
    if found_in == "its .env":
        saved = f"TICO_URL={other}\nTICO_CODE=spent\n"
        server["computer"].mkdir(parents=True)
        (server["computer"] / ".env").write_text(saved)
    else:
        env = {"STUB_RUNNER_URL": other}
    r = run(server, "--local", "--owner-email", "ana@example.com", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"already runs bots for {other}" in r.stderr and "--name local" in r.stderr
    kept = server["computer"] / ".env"
    assert (kept.read_text() if kept.exists() else "") == saved
    log = server["log"].read_text()
    assert "enrollments" not in log and "runner.compose.yaml" not in log and "docker rm" not in log


def test_a_runner_left_from_this_server_joins_the_new_install_again(server):
    server["computer"].mkdir(parents=True)
    (server["computer"] / ".env").write_text("TICO_URL=http://server:8765\nTICO_CODE=spent\nTICO_SCREEN=0\n")
    r = run(server, "--local", "--owner-email", "ana@example.com", STUB_RUNNER_URL="http://server:8765")
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(server["computer"] / ".env")
    assert env["TICO_CODE"] == CODE and env["TICO_SCREEN"] == "0" and "One step is left" in r.stdout


def test_a_refused_enrollment_puts_the_servers_short_reason_in_the_warning_and_never_the_token(server):
    r = run(server, "--recommended", "--owner-email", "ana@example.com", STUB_REFUSE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    warning = [line for line in r.stderr.splitlines() if "did not give a computer code" in line]
    assert len(warning) == 1 and "(Provide an Idempotency-Key of 1–200 characters)" in warning[0]
    assert TOKEN not in r.stderr and CODE not in r.stderr and "Add it later" in warning[0]


def test_recommended_without_an_invite_installs_and_promises_no_gateway(server):
    r = run(server, "--recommended", "--owner-email", "ana@example.com")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "TICO_GATEWAY_INVITE" not in (server["dir"] / ".env").read_text()
    assert "Agent Tools" not in r.stdout


def test_an_invite_that_is_not_one_stops_before_anything_is_installed_and_is_not_shown(server):
    bad = "inv secret;$(id)"
    r = run(server, "--recommended", "--owner-email", "ana@example.com", TICO_GATEWAY_INVITE=bad)
    assert r.returncode == 2 and "TICO_GATEWAY_INVITE is not an invite code" in r.stderr
    assert bad not in r.stdout + r.stderr and not (server["dir"] / ".env").exists()


@pytest.mark.parametrize(
    "bad",
    [
        "inv_ok-12345678\nTICO_SIGN_IN=open",  # a valid first line, then a line of its own for .env
        "TICO_SIGN_IN=open\ninv_ok-12345678",  # the valid line last
        "inv_ok-12345678\r",  # a carriage return on the end
        "inv_ok-12345678\n",  # a trailing newline alone
        "x" * 201,
        "inv_ok-",  # one short of 8
    ],
)
def test_an_invite_is_checked_whole_so_another_line_never_reaches_the_env_file(server, bad):
    r = run(server, "--recommended", "--owner-email", "ana@example.com", TICO_GATEWAY_INVITE=bad)
    assert r.returncode == 2 and "TICO_GATEWAY_INVITE is not an invite code" in r.stderr, r.stdout + r.stderr
    assert not (server["dir"] / ".env").exists()
    shown = r.stdout + r.stderr
    assert all(part not in shown for part in bad.split() if part)


def test_local_has_support_on_and_takes_no_preset_and_no_invite(server):
    show_exported(server, "TICO_SUPPORT", "TICO_GATEWAY_INVITE")
    r = run(server, "--local", "--owner-email", "ana@example.com", TICO_GATEWAY_INVITE=INVITE, TICO_SUPPORT="")
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(server["dir"] / ".env")
    assert env["TICO_SUPPORT"] == "on" and "Tico Support is on" in r.stdout
    assert env["TICO_MODELS_PRESET"] == "own-keys"
    assert "docker compose up -d [on unset]" in server["log"].read_text()
    assert not {
        "TICO_TELEMETRY",
        "TICO_UPDATE_CHECK",
        "TICO_INSTALL_PRESET",
        "TICO_GATEWAY_INVITE",
        "TICO_HOSTED",
    } & set(env)


@pytest.mark.parametrize("mode", ["--local", "--recommended"])
@pytest.mark.parametrize("args, env", [(("--support", "off"), {}), ((), {"TICO_SUPPORT": "off"})])
def test_support_off_as_an_option_or_in_the_environment_is_written_for_the_server(server, mode, args, env):
    r = run(server, mode, *args, "--owner-email", "ana@example.com", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    written = env_of(server["dir"] / ".env")
    assert written["TICO_SUPPORT"] == "off" and "TICO_TELEMETRY" not in written


@pytest.mark.parametrize("mode", ["--local", "--recommended"])
def test_no_runner_installs_the_server_alone_and_says_how_to_add_a_computer(server, mode):
    r = run(server, mode, "--no-runner", "--owner-email", "ana@example.com")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not server["computer"].exists() and "enrollments" not in server["log"].read_text()
    assert env_of(server["dir"] / ".env")["TICO_SUPPORT"] == "on"
    assert "Settings > Computers > Add computer" in r.stdout and "One step is left" not in r.stdout


@pytest.mark.parametrize("mode", ["--local", "--recommended"])
def test_offline_turns_support_the_install_count_and_the_update_check_off_and_keeps_the_computer(server, mode):
    show_exported(server, *OFFLINE)
    r = run(server, mode, "--offline", "--owner-email", "ana@example.com", **dict.fromkeys(OFFLINE, "on"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert OFFLINE.items() <= env_of(server["dir"] / ".env").items()
    assert "docker compose up -d [off off off]" in server["log"].read_text()
    assert "Tico counts installs" not in r.stdout
    assert env_of(server["computer"] / ".env")["TICO_URL"] == "http://server:8765"


def test_offline_given_again_on_an_installed_tico_is_saved_and_nothing_else_changes(server):
    show_exported(server, *OFFLINE)
    r = run(server, "--local", "--owner-email", "ana@example.com")
    assert r.returncode == 0, r.stdout + r.stderr
    before = env_of(server["dir"] / ".env")
    for _ in range(2):
        server["log"].write_text("")
        r = run(server, "--local", "--offline", **dict.fromkeys(OFFLINE, "on"))
        assert r.returncode == 0, r.stdout + r.stderr
        assert env_of(server["dir"] / ".env") == {**before, **OFFLINE}
        assert "docker compose up -d [off off off]" in server["log"].read_text()
    saved = (server["dir"] / ".env").read_text()
    assert [saved.count(name + "=") for name in OFFLINE] == [1, 1, 1]


def test_support_given_wins_over_an_exported_value_and_the_default_never_over_a_saved_off(server):
    show_exported(server, "TICO_SUPPORT")

    def started_with(*args, **env):
        server["log"].write_text("")
        r = run(server, "--local", *args, **env)
        assert r.returncode == 0, r.stdout + r.stderr
        return re.search(r"docker compose up -d \[(.*)\]", server["log"].read_text()).group(1)

    assert started_with("--support", "on", "--owner-email", "ana@example.com", TICO_SUPPORT="off") == "on"
    assert started_with("--support", "off", TICO_SUPPORT="on") == "off"
    assert started_with("--support", "on", TICO_SUPPORT="off") == "on"
    assert started_with("--support", "off") == "off"
    # Nothing given or exported: Compose reads the saved off, so nothing may be exported over it.
    assert started_with() == "unset" and env_of(server["dir"] / ".env")["TICO_SUPPORT"] == "off"


def test_support_given_again_on_an_installed_tico_is_saved_and_nothing_else_changes(server):
    r = run(server, "--recommended", "--owner-email", "ana@example.com", TICO_GATEWAY_INVITE=INVITE)
    assert r.returncode == 0, r.stdout + r.stderr
    env_file = server["dir"] / ".env"
    before = env_of(env_file)
    assert before["TICO_SUPPORT"] == "on"
    for switch in ("off", "on", "off"):
        r = run(server, "--local", "--support", switch)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "repairing and restarting; your .env is kept" in r.stdout and f"Tico Support is now {switch}" in r.stdout
        assert env_of(env_file) == {**before, "TICO_SUPPORT": switch}
        assert env_file.read_text().count("TICO_SUPPORT=") == 1 and stat.S_IMODE(env_file.stat().st_mode) == 0o600
    # Not given, the saved switch stays, though a new install's default is on.
    for args in (("--local",), ("--recommended",)):
        r = run(server, *args)
        assert r.returncode == 0 and env_of(env_file)["TICO_SUPPORT"] == "off" and "Tico Support is now" not in r.stdout
    assert INVITE not in r.stdout + r.stderr


@pytest.mark.parametrize(
    "args, wanted",
    [
        (("--recommended", "--support", "maybe"), "--support is on or off"),
        (("--support", "off"), "--support goes with --local or --recommended"),
        (("--recommended", "--tunnel"), "--local cannot be combined"),
        (("--no-runner",), "--no-runner goes with --local or --recommended"),
        (("--offline", "--docker-only"), "--offline goes with a server install"),
        (("--offline", "--runner"), "--offline goes with a server install"),
        (("--local", "--offline", "--support", "on"), "cannot be combined with --support on"),
    ],
)
def test_quick_start_flags_refuse_what_does_not_go_together(server, args, wanted):
    r = run(server, *args)
    assert r.returncode == 2 and wanted in r.stderr, r.stderr


@pytest.mark.parametrize(
    "args",
    [
        ("--local", "--offline", "--owner-email", "ana@example.com"),
        ("--recommended", "--offline", "--owner-email", "ana@example.com"),
        ("--offline",),
        ("--", "--offline"),
    ],
)
def test_offline_refuses_a_gateway_invite_which_would_connect_to_tico(server, args):
    r = run(server, *args, TICO_GATEWAY_INVITE=INVITE)
    assert r.returncode == 2 and "--offline cannot be combined" in r.stderr and INVITE not in r.stdout + r.stderr
    assert not (server["dir"] / ".env").exists()


def test_a_quick_start_saves_the_opt_outs_the_environment_holds_and_an_existing_env_is_left_alone(server):
    r = run(server, "--local", "--owner-email", "ana@example.com", TICO_TELEMETRY="OFF", DO_NOT_TRACK="true")
    assert r.returncode == 0, r.stdout + r.stderr
    env_file = server["dir"] / ".env"
    before = env_file.read_text()
    env = env_of(env_file)
    assert (env["TICO_TELEMETRY"], env["DO_NOT_TRACK"]) == ("off", "1") and "TICO_UPDATE_CHECK" not in env
    r = run(server, "--local", TICO_UPDATE_CHECK="off", DO_NOT_TRACK="0")
    assert r.returncode == 0 and env_file.read_text() == before, r.stdout + r.stderr


TEAM = (
    *(
        "--non-interactive",
        "--domain",
        "tico.example.com",
        "--auth",
        "google",
        "--client-id",
        "cid",
        "--company",
        "Acme",
    ),
    *("--owner-email", "ana@example.com", "--server-ip", "203.0.113.7", "--dns-timeout", "0"),
)


def team_install(server, *args, **env):
    """The team install with the real wizard, as far as it goes with no DNS for its domain: the settings are saved
    before anything starts. Returns what it printed and the .env it saved."""
    (server["stubs"] / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (server["stubs"] / "python3").chmod(0o755)
    r = run(server, "--yes", *args, *([] if "--" in args else ["--"]), *TEAM, TICO_OIDC_CLIENT_SECRET="s3cret", **env)
    saved = server["dir"] / ".setup" / "tico.example.com" / "env"
    assert saved.exists(), r.stdout + r.stderr
    return r.stdout, env_of(saved)


@pytest.mark.parametrize("args", [("--offline",), ("--", "--offline")])
def test_offline_on_a_team_install_reaches_the_env_the_wizard_writes(server, args):
    out, env = team_install(server, *args, **dict.fromkeys(OFFLINE, "on"))
    assert OFFLINE.items() <= env.items()
    assert "Tico counts installs" not in out


def test_a_team_install_saves_the_opt_outs_the_environment_holds_and_nothing_more(server):
    _, env = team_install(server, DO_NOT_TRACK="1", TICO_UPDATE_CHECK="off")
    assert (env["DO_NOT_TRACK"], env["TICO_UPDATE_CHECK"]) == ("1", "off")
    assert not {"TICO_TELEMETRY", "TICO_SUPPORT"} & set(env)


def on_a_terminal(box, answer: str, *args, stop_at: bytes = b"") -> tuple[int, str]:
    """install.sh with a controlling terminal, typing `answer` at the first question; stopped once `stop_at` shows.
    The directory comes from TICO_INSTALL_DIR, so with no `args` the install has no arguments at all."""
    variables = {
        "PATH": f"{box['stubs']}:/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin",
        "HOME": str(box["tmp"]),
        "STUB_LOG": str(box["log"]),
        "TICO_INSTALL_RELEASES_URL": "file://" + str(box["rel"]),
        "TICO_INSTALL_MEMINFO": str(box["tmp"] / "meminfo"),
        "TICO_INSTALL_DIR": str(box["dir"]),
        **box["env"],
    }
    script = box["rel"] / "download" / "v0.6.452" / "install.sh"
    pid, fd = pty.fork()
    if pid == 0:
        os.execve("/bin/sh", ["sh", str(script), *args], variables)
    out, sent, deadline = b"", False, time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        out += chunk
        if stop_at and stop_at in out:
            os.kill(pid, 9)
            break
        if not sent and b"Choose [1]:" in out:
            os.write(fd, answer.encode() + b"\n")
            sent = True
        if sent and b"(you are the owner):" in out and not out.endswith(b"\n"):
            os.write(fd, b"ana@example.com\n")
    else:
        os.kill(pid, 9)
    _, status = os.waitpid(pid, 0)
    os.close(fd)
    return os.waitstatus_to_exitcode(status), out.decode(errors="replace")


@pytest.mark.parametrize("answer", ["", "1"])
def test_on_a_terminal_with_nothing_chosen_the_install_asks_and_the_quick_start_is_the_default(server, answer):
    code, out = on_a_terminal(server, answer)
    assert code == 0, out
    env = env_of(server["dir"] / ".env")
    assert env["TICO_SUPPORT"] == "on" and "TICO_INSTALL_PRESET" not in env
    assert (server["computer"] / ".env").exists()


def test_the_second_choice_on_a_terminal_is_the_team_install(server):
    _, out = on_a_terminal(server, "2", stop_at=b"Setting up your team")
    assert "Setting up your team" in out
    assert not (server["dir"] / ".env").exists() and "enrollments" not in server["log"].read_text()


def test_with_nothing_chosen_and_no_terminal_nothing_is_asked_and_the_wizard_runs_on_flags_as_before(server):
    # A fresh install, no mode and no --yes: only the missing terminal keeps the question away. Its own session has none.
    # This one runs the wizard, which needs Python 3.10+: pin python3 to the test's interpreter, not the host's /usr/bin one.
    (server["stubs"] / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (server["stubs"] / "python3").chmod(0o755)
    variables = {
        "PATH": f"{server['stubs']}:/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin",
        "HOME": str(server["tmp"]),
        "STUB_LOG": str(server["log"]),
        "TICO_INSTALL_RELEASES_URL": "file://" + str(server["rel"]),
        "TICO_INSTALL_MEMINFO": str(server["tmp"] / "meminfo"),
        "TICO_INSTALL_DIR": str(server["dir"]),
        **server["env"],
    }
    script = server["rel"] / "download" / "v0.6.452" / "install.sh"
    r = subprocess.run(
        ["sh", str(script)],
        env=variables,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        start_new_session=True,
    )
    assert "How should Tico be set up?" not in r.stdout and "Choose [1]" not in r.stdout
    assert "Setting up your team" in r.stdout
    assert "No terminal to ask questions on; the wizard runs with flags only" in r.stderr
    env = server["dir"] / ".env"
    assert not env.exists() or "TICO_INSTALL_PRESET" not in env.read_text()
    assert "enrollments" not in server["log"].read_text()


def test_the_question_is_not_asked_with_a_mode_with_yes_or_on_an_existing_install(server):
    r = run(server, "--local", "--owner-email", "ana@example.com")
    assert r.returncode == 0 and "How should Tico be set up?" not in r.stdout
    code, out = on_a_terminal(server, "1")  # an existing .env: the upgrade path, as before
    assert (
        code == 0
        and "How should Tico be set up?" not in out
        and "TICO_INSTALL_PRESET" not in (server["dir"] / ".env").read_text()
    )
    (server["dir"] / ".env").unlink()
    code, out = on_a_terminal(
        server, "1", "--yes", stop_at=b"Setting up your team"
    )  # --yes: the team install, as before
    assert "Setting up your team" in out and "How should Tico be set up?" not in out


@pytest.mark.parametrize(
    "given, shown",
    [
        (["--dir", "<dir>"], "Setting up your team"),
        (["--version", "v0.6.452"], "Setting up your team"),
        (["--owner-email", "ana@example.com"], "--owner-email, --owner-name and --team-name go with --local"),
    ],
)
def test_on_a_terminal_any_argument_at_all_keeps_the_question_away(server, given, shown):
    # Options that choose no setup still make it a scripted install: it does what it did before, with no question.
    args = [str(server["dir"]) if a == "<dir>" else a for a in given]
    code, out = on_a_terminal(server, "1", *args, stop_at=b"Setting up your team")
    assert shown in out and "How should Tico be set up?" not in out and "Choose [1]" not in out
