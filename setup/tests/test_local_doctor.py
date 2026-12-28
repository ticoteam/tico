"""`tico-setup doctor` on an install made with `install.sh --local`, against a real HTTP server on loopback that answers
like Tico, with Docker stubbed."""

import json
import shlex
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from setup import cli, contract, state, support, verify
from setup.remote import Result
from setup.tests import fakes
from setup.tests.fakes import AnswerIO, FakeShell
from setup.tests.helpers.wizard import go

ROOT = Path(__file__).resolve().parents[2]
TOKEN = "owner-token-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
NOW = "2026-12-23T21:00:00Z"
ONLINE = {"id": "c1", "label": "Server computer", "last_seen_at": "2026-12-23T20:59:40Z", "revoked_at": None}
SILENT = {**ONLINE, "last_seen_at": "2026-12-23T18:00:00Z"}
REMOVED = {
    "id": "c0",
    "label": "Old laptop",
    "last_seen_at": "2026-12-01T00:00:00Z",
    "revoked_at": "2026-12-02T00:00:00Z",
}
HERE = "Server computer"
READY = {"bot": "b1", "name": "Assistant", "can_run": True, "online": True, "computer": HERE}
SIGNED_OUT = {
    "bot": "b2",
    "name": "Agent Ops",
    "can_run": False,
    "online": True,
    "computer": HERE,
    "problem": "codex is not signed in on Server computer",
    "fix": "Sign in codex on Server computer from the agent’s Computer tab",
}


def serve(answers, seen):
    """An HTTP server on loopback that gives `answers` ({path: (status, body or the Location of a redirect)}) and keeps
    each request's path and Authorization in `seen`."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            status, body = answers.get(self.path, (404, {"detail": "Not Found"}))
            if self.path.startswith("/api/") and self.headers.get("Authorization") != "Bearer " + TOKEN:
                status, body = 401, {"error": {"code": "identity", "detail": "Sign in to Tico"}}
            self.send_response(status)
            if isinstance(body, str):
                self.send_header("Location", body)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class ContainerShell(FakeShell):
    """Docker stubbed, except that what doctor runs in the server's container really runs, against `inside` (the
    container's own port 8765) and with its token file."""

    def __init__(self, replies, inside, token_file):
        super().__init__(replies)
        self.inside, self.token_file = inside, token_file

    def run(self, cmd, input=None):
        if " exec -T server " not in cmd:
            return super().run(cmd, input)
        self.calls.append((cmd, input))
        argv = shlex.split(cmd.split(" exec -T server ", 1)[1])
        assert argv[0] == "python3"
        put = {
            contract.LOCAL_OWNER_TOKEN: str(self.token_file),
            f"http://127.0.0.1:{contract.SERVER_PORT}": f"http://127.0.0.1:{self.inside.server_port}",
        }
        p = subprocess.run([sys.executable, *(put.get(a, a) for a in argv[1:])], capture_output=True, text=True)
        return Result(p.returncode, p.stdout, p.stderr)


@pytest.fixture
def install(tmp_path):
    """A local install in a folder with a space, as --dir allows: what its server answers inside the container, and what
    answers on the port it is published on."""
    answers = {
        contract.COMPUTERS_PATH: (200, {"machines": [ONLINE, REMOVED], "server_time": NOW}),
        contract.AGENTS_RUN_PATH: (200, {"agents": [READY]}),
    }
    published = {contract.HEALTH_PATH: (200, {"ok": True, "service": "tico"})}
    asked_inside, asked_outside = [], []
    inside, server = serve(answers, asked_inside), serve(published, asked_outside)
    root = tmp_path / "my tico"
    root.mkdir()
    (root / ".bundle-version").write_text("v0.9.0\n")
    (root / ".env").write_text(
        f'TICO_TEAM_NAME="Acme"\nTICO_OWNER_EMAIL=ana@acme.example\nTICO_PORT={server.server_port}\n'
    )
    token_file = tmp_path / "local-owner.token"
    token_file.write_text(TOKEN + "\n")
    shell = ContainerShell(
        {
            "ps --format json": Result(0, '{"State": "running", "Health": "healthy"}\n'),
            "compose port server": Result(0, f"127.0.0.1:{server.server_port}\n"),
        },
        inside,
        token_file,
    )
    yield {
        "root": root,
        "answers": answers,
        "published": published,
        "asked_inside": asked_inside,
        "asked_outside": asked_outside,
        "shell": shell,
        "server": server,
        "token_file": token_file,
    }
    for each in (inside, server):
        each.shutdown()
        each.server_close()


def doctor_deps(install):
    return fakes.deps(local_shell=lambda: install["shell"], install_dir=lambda: install["root"])


def doctor(install, *flags):
    return go(["doctor", *flags], deps=doctor_deps(install))


def test_a_healthy_local_install_passes_without_a_domain(install):
    code, out = doctor(install)
    assert code == 0, out
    assert "Pass --domain" not in out and "[FAIL]" not in out
    assert "[ok] Computer Server computer: online" in out
    assert "[ok] Agent Assistant" in out
    assert "Old laptop" not in out  # removed from Tico, so its silence is no fault
    commands = install["shell"].cmds()
    assert TOKEN not in out and not any(TOKEN in c for c in commands)
    in_folder = [c for c in commands if "docker compose" in c]
    assert len(in_folder) == 3 and all(c.startswith(f"cd '{install['root']}' && ") for c in in_folder)


def test_a_silent_computer_and_a_signed_out_agent_each_fail_with_their_fix(install):
    install["answers"][contract.COMPUTERS_PATH] = (200, {"machines": [SILENT], "server_time": NOW})
    install["answers"][contract.AGENTS_RUN_PATH] = (200, {"agents": [READY, SIGNED_OUT]})
    code, out = doctor(install)
    assert code == 1
    assert "[FAIL] Computer Server computer: not connected" in out
    assert "[ok] Agent Assistant" in out
    assert "[FAIL] Agent Agent Ops: codex is not signed in on Server computer" in out
    assert "fix: Sign in codex on Server computer from the agent’s Computer tab" in out


def test_no_computer_fails(install):
    install["answers"][contract.COMPUTERS_PATH] = (200, {"machines": [REMOVED], "server_time": NOW})
    install["answers"][contract.AGENTS_RUN_PATH] = (
        200,
        {
            "agents": [
                {**READY, "can_run": None, "online": None, "computer": None, "problem": "The bot is not on a computer"}
            ]
        },
    )
    code, out = doctor(install)
    assert code == 1
    assert "[FAIL] Computers: none is connected to this Tico" in out
    assert "[FAIL] Agent Assistant: The bot is not on a computer" in out


def test_an_agent_the_server_cannot_judge_yet_is_neither_ok_nor_a_failure(install):
    waiting = {**READY, "can_run": None, "problem": "Claude Code is installing on Server computer"}
    install["answers"][contract.AGENTS_RUN_PATH] = (200, {"agents": [waiting]})
    code, out = doctor(install)
    assert code == 0
    assert "[not checked] Agent Assistant: Claude Code is installing on Server computer" in out


def test_a_server_that_does_not_answer_stops_there_and_says_what_was_not_checked(install):
    install["server"].shutdown()
    install["server"].server_close()
    install["shell"].replies["ps --format json"] = Result(0, "")
    code, out = doctor(install)
    assert code == 1
    assert "[FAIL] Server container: server is not found" in out and "[FAIL] Local server" in out
    assert "Computers and agents were not checked" in out
    assert "[ok] Agent" not in out


def test_docker_that_is_not_running_is_named_as_the_cause(install):
    install["shell"].replies = {"docker info": Result(1, "", "Cannot connect to the Docker daemon")}
    code, out = doctor(install)
    assert code == 1
    assert "[FAIL] Docker: not answering" in out and "Server container" not in out


def test_a_refused_owner_token_is_a_failure_and_not_an_empty_list(install):
    install["token_file"].write_text("another-token\n")
    code, out = doctor(install)
    assert code == 1
    assert "Sign in to Tico" in out and "[ok] Computer" not in out


@pytest.mark.parametrize("line", ["TICO_DOMAIN=tico.example.com", "TICO_AUTH_PROXY=oidc"])
def test_an_install_with_a_domain_or_sign_in_keeps_the_domain_checks(install, monkeypatch, line):
    (install["root"] / ".env").write_text(line + "\n")
    monkeypatch.setattr(verify, "run_all", lambda **kw: [verify.Check("stub", True, "ok")])
    code, out = doctor(install)
    assert code == 2 and "Pass --domain" in out
    state.save("tico.example.com", {"domain": "tico.example.com", "auth": "google"})
    code, out = doctor(install)
    assert code == 0 and "[ok] stub" in out


def test_an_env_only_root_can_read_asks_for_sudo(install, monkeypatch):
    def refused(self, *a, **k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(type(install["root"]), "read_text", refused)
    code, out = doctor(install)
    assert code == 2 and "sudo ./scripts/tico-setup doctor" in out


def test_a_failure_is_offered_to_support_without_the_names_unless_the_install_turned_support_off(install, monkeypatch):
    monkeypatch.setattr(support, "_tty", lambda: True)
    monkeypatch.delenv("TICO_SUPPORT", raising=False)
    install["answers"][contract.AGENTS_RUN_PATH] = (200, {"agents": [{**SIGNED_OUT, "name": "Payroll Falcon"}]})
    io = AnswerIO(["n"])
    assert cli.main(["doctor"], io=io, deps=doctor_deps(install)) == 1
    assert io.asked == [support.QUESTION]
    sent = io.shown.split("exactly what would be sent")[1]
    assert "is not signed in" in sent and "Payroll Falcon" not in sent and TOKEN not in sent
    env = install["root"] / ".env"
    env.write_text(env.read_text() + "TICO_SUPPORT=off\n")
    io = AnswerIO(["n"])
    assert cli.main(["doctor"], io=io, deps=doctor_deps(install)) == 1
    assert io.asked == []


def test_a_running_server_that_is_not_healthy_yet_says_so(install):
    install["shell"].replies["ps --format json"] = Result(0, '{"State": "running", "Health": "starting"}\n')
    code, out = doctor(install)
    assert code == 1 and "[FAIL] Server container: server is running, but its health is starting" in out


def test_a_server_older_than_the_agents_answer_leaves_them_unchecked(install):
    install["answers"][contract.AGENTS_RUN_PATH] = (404, {"detail": "Not Found"})
    code, out = doctor(install)
    assert code == 0 and "[ok] Computer Server computer" in out
    assert "[not checked] Agents: this server's release cannot say yet" in out


def test_the_owner_token_never_leaves_the_servers_container(install):
    """Whatever listens on the port the install names, or a redirect points at, is never handed it."""
    code, out = doctor(install)
    assert code == 0, out
    assert ("Bearer " + TOKEN) in [sign_in for _, sign_in in install["asked_inside"]]
    elsewhere = f"http://127.0.0.1:{install['server'].server_port}/taken"
    install["answers"][contract.COMPUTERS_PATH] = (302, elsewhere)
    code, out = doctor(install)
    assert code == 1 and "[FAIL] Computers: the server did not say (HTTP 302)" in out
    assert {sign_in for _, sign_in in install["asked_outside"]} == {None}
    assert "/taken" not in [path for path, _ in install["asked_outside"]]


@pytest.mark.parametrize("answer", [(200, {"ok": True}), (302, "/elsewhere")])
def test_another_program_on_the_port_is_not_taken_for_the_server(install, answer):
    install["published"][contract.HEALTH_PATH] = answer
    install["published"]["/elsewhere"] = (200, {"ok": True, "service": "tico"})
    code, out = doctor(install)
    assert code == 1 and "[FAIL] Local server" in out and install["asked_inside"] == []


def test_a_port_changed_in_the_env_and_not_applied_is_named(install):
    env = install["root"] / ".env"
    env.write_text(env.read_text().replace(f"TICO_PORT={install['server'].server_port}", "TICO_PORT=1"))
    code, out = doctor(install)
    assert code == 1
    assert f"[FAIL] Local server: it is on port {install['server'].server_port}, and .env says 1" in out


def test_a_server_with_no_owner_token_says_so(install):
    install["token_file"].unlink()
    code, out = doctor(install)
    assert code == 1 and "[FAIL] Owner sign-in: the server has no owner token" in out


@pytest.mark.parametrize("found", ["python3.12", None])
def test_the_command_starts_on_any_supported_python_and_says_when_there_is_none(tmp_path, found):
    """An old `python3` first on PATH, as on a Mac, beside a newer one under its own name or none at all."""
    root, stubs = tmp_path / "tico", tmp_path / "bin"
    (root / "scripts").mkdir(parents=True)
    stubs.mkdir()
    shutil.copy(ROOT / "scripts" / "tico-setup", root / "scripts" / "tico-setup")
    for tool in ("bash", "dirname", "uname"):
        (stubs / tool).symlink_to(shutil.which(tool))
    made = {"python3": 1, **({found: 0} if found else {})}
    for name, refused in made.items():
        (stubs / name).write_text(f'#!/bin/sh\n[ "$1" = -c ] && exit {refused}\necho "{name} $*"\n')
        (stubs / name).chmod(0o755)
    r = subprocess.run(
        [root / "scripts" / "tico-setup", "doctor"], env={"PATH": str(stubs)}, capture_output=True, text=True
    )
    if found:
        assert (r.returncode, r.stdout) == (0, "python3.12 -m setup doctor\n")
    else:
        assert r.returncode == 5 and r.stdout == "" and "needs Python 3.10 or newer" in r.stderr
