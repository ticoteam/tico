"""GitHub App token helpers the runner's Python side shares: hub_token asks the hub for a token and holds the answer
briefly, environment (clients/repo_clone.py, with the clone `tico bot copy` makes) puts a token into git's config,
token_problem says in plain words why there is none, and the history and placement helpers in this module use them.

The turn's git credential helper and its gh wrapper are the Rust runner's (runner-rs/src/gitcred.rs); nothing here
runs as a credential helper.
"""

import json
import re
import subprocess
import threading
import time
from concurrent.futures import Future
from datetime import datetime

from clients.repo_clone import KEY, STATIC_HELPER, environment  # noqa: F401 (safe_git, catalog_job)

from . import isolation, safe_git

# The bot's repository (`owner/name`) as the hub resolved it, for the turn's publish step.
REPOSITORY_KEY = "TICO_GITHUB_REPOSITORY"
# The hub's own margins (backend/github_app.py): a held token is reused while it has this long left.
GIT_MARGIN, TURN_MARGIN = 10 * 60, 45 * 60
# A held hub answer is asked for again after this long, so a changed grant or placement applies within minutes.
HOLD_S = 300
_flights_lock = threading.Lock()


def _expiry(*values):
    """The earliest of `expires_at` values as epoch seconds; 0 when any is missing (an older server)."""
    try:
        return min(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() for value in values)
    except (TypeError, ValueError):
        return 0


def hub_token(client, body):
    """POST github/token, reusing the answer this process already holds while every token in it has the
    purpose's margin left (at most HOLD_S). Concurrent asks for the same body share one request."""
    try:
        held, flights = client.__dict__.setdefault("github_tokens", ({}, {}))
    except AttributeError:
        return client.post("github/token", body)
    key = json.dumps(body, sort_keys=True)
    margin = GIT_MARGIN if body.get("purpose") == "git" else TURN_MARGIN
    with _flights_lock:
        hit = held.get(key)
        if hit and hit[0] > time.time():
            return hit[1]
        flight, leader = flights.get(key), False
        if flight is None:
            flight, leader = flights.setdefault(key, Future()), True
    if not leader:
        return flight.result()
    try:
        granted = client.post("github/token", body)
        flight.set_result(granted)
    except BaseException as exc:
        flight.set_exception(exc)
        raise
    finally:
        with _flights_lock:
            flights.pop(key, None)
    tokens = granted.get("tokens") if isinstance(granted, dict) else None
    until = (
        _expiry(granted.get("expires_at"), *(group.get("expires_at") for group in tokens or ()))
        if isinstance(granted, dict) and granted.get("token")
        else 0
    )
    # Agent Ops' answer depends on the runs live when it was asked; the hub says so with hold=false (older hubs: by name).
    holdable = isinstance(granted, dict) and granted.get("hold", body.get("bot") != "botops") is not False
    if holdable and until - margin > time.time():
        with _flights_lock:
            held[key] = (min(until - margin, time.time() + HOLD_S), granted)
    return granted


def token_problem(exc, repository=""):
    """Why Tico could not get a GitHub token, in plain words, from the hub's refusal (`/github/token`,
    `runners/me/repositories/token`): with the App connected, git cannot reach GitHub without one, so this is
    the reason a clone fails, not git's "could not read Username"."""
    what = f"for {repository}" if repository else "for this bot's repositories"
    status, code = getattr(exc, "status", 0), str(getattr(exc, "code", "") or "")
    detail = " ".join(str(getattr(exc, "detail", "") or "").split())[:200]
    if code == "github_repo_not_accessible" or status == 409 and "not reachable" in detail:
        why = (
            "the GitHub App is not installed on it or cannot reach it; add it to the App's repository access "
            "on GitHub, then check Settings > Tools > GitHub"
        )
    elif status == 403 and "organization" in detail:
        why = f"it is outside the connected GitHub organization ({detail})"
    elif status:
        why = detail or f"the server answered {status} ({code or 'no detail'})"
    else:
        why = f"the server did not answer ({type(exc).__name__})"
    from .redact import scrub_credentials

    return scrub_credentials(f"Tico could not get a GitHub token {what}: {why}")


def _same_repository(url, repository):
    """Whether a remote URL names `owner/name` on github.com, however it is spelled."""
    text = str(url or "").strip().lower().removesuffix("/").removesuffix(".git")
    return text.endswith("github.com/" + repository.lower()) or text.endswith("github.com:" + repository.lower())


def remote_history(repository, env=None, url=None, timeout=30):
    """Whether GitHub already holds history for a bot's repository: (`present` | `empty` | `unknown`, detail).

    A bot set up from a catalog template is materialized only when its repository has nothing in it yet; one that
    does is cloned instead, so a moved bot never runs on a fresh template copy. `unknown` (unreachable, no access)
    says why in `detail`."""
    env = safe_git.environment(env)
    wanted = url or f"https://github.com/{repository}.git"
    try:
        done = isolation.run(
            [*safe_git.PREFIX, "ls-remote", "--heads", wanted],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return "unknown", "timed out"
    except (OSError, subprocess.SubprocessError) as exc:
        return "unknown", type(exc).__name__
    if done.returncode != 0:
        lines = (done.stderr or done.stdout or "").strip().splitlines()
        return "unknown", (lines[-1] if lines else f"exit {done.returncode}")[:200]
    return ("present" if done.stdout.strip() else "empty"), ""


def repository_name(value):
    """Normalize a Git credential path, GitHub URL or owner/repo argument."""
    value = str(value or "").strip()
    value = re.sub(r"^(?:https?://github\.com/|git@github\.com:)", "", value, flags=re.I)
    parts = value.strip("/").split("/")
    if len(parts) < 2:
        return None
    name = parts[1].removesuffix(".git")
    return parts[0] + "/" + name if re.fullmatch(r"[\w.-]+", parts[0]) and re.fullmatch(r"[\w.-]+", name) else None
