"""`tico-setup doctor` on an install made with `install.sh --local`: a server on this computer only, so there is no
domain, certificate or sign-in redirect to check. It checks Docker, the server, each computer's connection and whether
each agent has something to run on, which the server itself answers (GET /api/v2/health/agents)."""

from __future__ import annotations

import json
import os
import shlex
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import contract, envfile
from .remote import Shell
from .ui import MissingInput
from .verify import Check, check_service, is_online, when


@dataclass(frozen=True)
class Install:
    root: Path
    port: int
    team: str
    owner_email: str
    support: bool  # False: the install was made with --support off or --offline, so nothing is offered to be sent

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def _sudo() -> str:
    """What a person types before docker here: whoever ran this through sudo needs it there too."""
    return "sudo " if os.environ.get("SUDO_USER") else ""


def find(root: Path) -> Install | None:
    """The local install in `root`, or None: scripts/install.sh made the folder (.bundle-version) and its .env names no
    domain and no sign-in, the same rule as docker/entrypoint.sh."""
    if not (root / ".bundle-version").exists():
        return None
    try:
        env = envfile.parse((root / ".env").read_text())
    except FileNotFoundError:
        return None
    except PermissionError:
        raise MissingInput(
            f"Only an administrator can read {root}/.env. Run: cd {shlex.quote(str(root))} && "
            "sudo ./scripts/tico-setup doctor"
        ) from None
    if env.get("TICO_DOMAIN") or env.get("TICO_AUTH_PROXY", "") not in ("", "none"):
        return None
    port = env.get("TICO_PORT", "").strip("'")
    return Install(
        root=root,
        port=int(port) if port.isdecimal() else contract.SERVER_PORT,
        team=env.get("TICO_TEAM_NAME", ""),
        owner_email=env.get("TICO_OWNER_EMAIL", ""),
        support=env.get("TICO_SUPPORT", "").strip().lower() not in contract.OFF_WORDS,
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# What runs in the server's container, so the owner's token is read and used only there: whatever else listens on this
# computer, or a redirect points at, is never handed it. Arguments: the token file, the server, then each path to read.
# Prints {} without a token, else {path: [status, body]}.
ASK = """
import json, sys, urllib.error, urllib.request
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a): return None
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
try: token = open(sys.argv[1]).read().strip()
except FileNotFoundError: token = ""
out = {}
for path in sys.argv[3:] if token else []:
    request = urllib.request.Request(sys.argv[2] + path, headers={"Authorization": "Bearer " + token})
    try:
        with opener.open(request, timeout=30) as r: status, raw = r.status, r.read()
    except urllib.error.HTTPError as e: status, raw = e.code, e.read()
    except OSError as e: status, raw = 0, json.dumps({"error": {"detail": str(e)}})
    try: body = json.loads(raw)
    except ValueError: body = {}
    out[path] = [status, body if isinstance(body, dict) else {}]
print(json.dumps(out))
"""


def _ask(install: Install, shell: Shell, *paths: str) -> dict[str, tuple[int, dict[str, Any]]] | None:
    """{path: (status, JSON object)} as the owner, {} when the server has no owner token, None when nothing came back."""
    inside = f"http://127.0.0.1:{contract.SERVER_PORT}"
    argv = ["python3", "-c", ASK, contract.LOCAL_OWNER_TOKEN, inside, *paths]
    ran = shell.run(
        f"cd {shlex.quote(str(install.root))} && docker compose exec -T {contract.SERVICE_SERVER} {shlex.join(argv)}"
    )
    try:
        return {path: (status, body) for path, (status, body) in json.loads(ran.stdout).items()}
    except ValueError:
        return None


def _said(status: int, body: dict[str, Any]) -> str:
    error = body.get("error")
    detail = error.get("detail") if isinstance(error, dict) else ""
    return f"HTTP {status}" + (f": {detail}" if detail else "")


def check_docker(shell: Shell) -> Check:
    if shell.run("docker info").returncode == 0:
        return Check("Docker", True, "running")
    return Check(
        "Docker",
        False,
        "not answering",
        "Start it (Docker Desktop on a Mac, `sudo systemctl start docker` on Linux), then run this again.",
    )


def check_server(install: Install, shell: Shell) -> Check:
    """Whether this install's own server answers on the port Docker publishes for it."""
    name, folder = "Local server", shlex.quote(str(install.root))
    up = f"cd {folder} && {_sudo()}docker compose up -d"
    logs = f"cd {folder} && {_sudo()}docker compose logs --tail 50 server"
    published = shell.run(
        f"cd {folder} && docker compose port {contract.SERVICE_SERVER} {contract.SERVER_PORT}"
    ).stdout.strip()
    port = published.rpartition(":")[2]
    if not port.isdecimal() or port == "0":
        return Check(name, False, "Docker publishes no port for it", f"{up}; `{logs}` says why it stopped.")
    if int(port) != install.port:
        return Check(name, False, f"it is on port {port}, and .env says {install.port}", f"`{up}` applies .env.")
    url = install.url + contract.HEALTH_PATH
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(url, timeout=30) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as e:
        with e:
            status, raw = e.code, b""
    except OSError as e:
        why = f"nothing answers on {url} ({getattr(e, 'reason', e)})"
        return Check(name, False, why, f"{up}; `{logs}` says why it stopped.")
    try:
        body = json.loads(raw)
    except ValueError:
        body = {}
    if status == 200 and isinstance(body, dict) and body.get("service") == "tico":
        return Check(name, True, f"answers on {install.url}")
    if status == 200:
        return Check(name, False, f"what answers on {url} is not Tico", f"Free port {port}, then {up}")
    return Check(name, False, f"HTTP {status} from {url}", logs)


def _runner_hint(install: Install) -> str:
    """How to bring a silent computer back: the one install.sh added runs from its own folder beside the server's."""
    folder = install.root.with_name(install.root.name + "-runner")
    if not (folder / "runner.compose.yaml").exists():
        return "Turn that computer on, or remove it in Settings > Computers."
    files = "-f runner.compose.yaml"
    if (folder / "runner.override.yaml").exists():
        files += " -f runner.override.yaml"
    return (
        f"If it is the one on this computer: cd {shlex.quote(str(folder))} && {_sudo()}docker compose {files} up -d; "
        f"`{_sudo()}docker logs --tail 50 {contract.RUNNER_CONTAINER}` says why it stopped. Otherwise turn it on."
    )


def check_computers(install: Install, body: dict[str, Any]) -> list[Check]:
    now = when(body.get("server_time")) or datetime.now(timezone.utc)
    computers = [c for c in body.get("machines") or [] if not c.get("revoked_at")]
    if not computers:
        return [
            Check(
                "Computers",
                False,
                "none is connected to this Tico, and agents need one to run",
                "In the app: Settings > Computers > Add computer.",
            )
        ]
    out: list[Check] = []
    for c in computers:
        name = f"Computer {c.get('label') or 'without a name'}"
        if is_online(c, now):
            out.append(Check(name, True, "online"))
            continue
        seen = when(c.get("last_seen_at"))
        since = f"last heard from {seen:%Y-%m-%d %H:%M} UTC" if seen else "never heard from"
        out.append(Check(name, False, f"not connected, {since}", _runner_hint(install)))
    return out


def check_agents(body: dict[str, Any]) -> list[Check]:
    agents = body.get("agents") or []
    if not agents:
        return [Check("Agents", True, "none is active yet")]
    out: list[Check] = []
    for a in agents:
        name, problem = f"Agent {a.get('name') or a.get('bot')}", str(a.get("problem") or "")
        if a.get("can_run") is True:
            out.append(Check(name, True, "has something to run on"))
        elif a.get("can_run") is None and a.get("computer") and a.get("online"):
            # Its computer is there and has not said yet (a tool is installing, a sign-in is unread): no failure to fix.
            out.append(Check(name, True, problem, checked=False))
        else:
            fix = str(a.get("fix") or "") or "Bring its computer back first, or move the agent to one that is online."
            out.append(Check(name, False, problem, fix))
    return out


def run_all(install: Install, shell: Shell) -> list[Check]:
    """The checks in order. One whose answer needs an earlier one that failed is not listed."""
    docker = check_docker(shell)
    if not docker.ok:
        return [docker]
    out = [
        docker,
        check_service(shell, contract.SERVICE_SERVER, "Server container", str(install.root)),
        check_server(install, shell),
    ]
    if not out[-1].ok:
        return out
    folder = shlex.quote(str(install.root))
    logs = f"cd {folder} && {_sudo()}docker compose logs --tail 50 server"
    said = _ask(install, shell, contract.COMPUTERS_PATH, contract.AGENTS_RUN_PATH)
    if said is None:
        return [*out, Check("Computers and agents", False, "the server's container did not answer", logs)]
    if not said:
        hint = f"cd {folder} && {_sudo()}docker compose restart server (it writes the token when it starts)"
        return [*out, Check("Owner sign-in", False, "the server has no owner token", hint)]
    for name, path, judge in (
        ("Computers", contract.COMPUTERS_PATH, lambda body: check_computers(install, body)),
        ("Agents", contract.AGENTS_RUN_PATH, check_agents),
    ):
        status, body = said[path]
        if status == 200:
            out += judge(body)
        elif status == 404 and path == contract.AGENTS_RUN_PATH:
            old = "this server's release cannot say yet; update Tico, or open each agent's page"
            out.append(Check(name, True, old, checked=False))
        else:
            out.append(Check(name, False, f"the server did not say ({_said(status, body)})", logs))
    return out
