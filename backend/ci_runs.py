# pyright: strict
"""CI build time (Chris, Nov 7): how many VM-minutes of remote test runs a dev ticket's builder may start, and what the
repository's workflow runs cost the company, in Finance.

The heartbeat's sweep (`sweep`) records every recent workflow run of the repository in ci_runs. Once a run's jobs have
finished it is priced (job-minutes x rate x vCPUs / 4; hosted runners cost 0) and posted to Finance account 6150 "CI"
against Accrued expenses (2100), so the day's CI spend counts in the CI budget as it happens. Money is cents.

Only a builder's remote run is ever refused, and only by the permit scripts/remote.py asks before it dispatches: when
its ticket has used its minutes (`ci_minutes_per_ticket`, plus the one extension a manager grants at half of it), or
when today's share of the CI budget has no room for its estimate. A refusal of the ticket's minutes wakes the ticket's
manager (the nudge in backend/stranded_resume.py). Release, PR, queue and other runs are never refused. A remote run
dispatched without a permit is recorded as unpermitted and counted, not blocked.

A bot's token cannot start a workflow, so Tico starts its permitted run (`ci_start`): remote-run.yml on main and nothing
else, once per permit, at the size and time limit the permit was given, for a bot that may write to the repository. A
start GitHub clearly refused costs the ticket nothing.

A run GitHub has no runner for moves to the CI pool (`ci_move`). Its bigger replacement is reserved before anything is
cancelled, and may start only once the first run is known to be cancelled. Until then the pair counts once, and the same
ask can be repeated: each repeat reads where the move stands, so a lost answer never leaves the bot without a run.

Today's share is the CI budget's amount in the window of today (Finance's in_window); no amount means no daily gate.
Its spend is what posted to 6150 today plus the holds placed on it (source "ci") that have not posted yet.
"""

import math
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import quote

from fastapi import Request
from pydantic import Field

from . import api_routing, area_hooks, hubdb, task_caps
from .models import Contract
from .deps import Injected
from .store import Problem

if TYPE_CHECKING:
    from fastapi import FastAPI

    from .deps import Deps
    from .config import Settings
    from .github_app import GitHubApp
    from .store import Store

CPU_BASE = 4  # the vCPUs the rate is quoted for
CPUS = (4, 8)  # the runner sizes remote.py offers (scripts/remote.py --cpus)
MINUTES_MAX = 60  # remote.py's --minutes limit
EXTENSION_PERCENT = 50  # one extension of this share of the ticket's minutes
RESERVE_HOURS = 12  # a permit's reserve frees itself when its run never reports back
SWEEP_HOURS = 6  # the runs created this far back are listed each sweep
PAGES = 5  # 100 runs a page
SWEEP_SECONDS = 30.0  # a pass reads jobs no longer than this; the rest wait for the next pass
SWEEP_FAILURES = 3  # after this many failed job reads GitHub is in trouble: the rest wait for the next pass
WORKFLOW = "remote-run.yml"  # the one workflow Tico starts for a bot; it holds no secrets
STARTED = "started by Tico"  # the reason of a permitted run Tico has started, so one permit starts one run
MOVING = "moving from "  # the reason of a reserved run, with the id of the one it replaces: it may not start yet
CANCEL_SENT = ", cancel sent"  # and GitHub was asked to cancel that one, so it may be gone
WAITING = ("queued", "waiting", "pending", "requested")  # a run no runner has picked up yet
REMOTE_TITLE = re.compile(r"Remote run ([0-9a-f]{12})")
REMOTE_ID = re.compile(r"[0-9a-f]{12}")
CPU_LABEL = re.compile(r"(\d+)cpu")
HOSTED_IMAGES = ("ubuntu-", "macos-", "windows-")  # GitHub-hosted runner images: no RunsOn cost
WORKFLOW_KINDS = {
    "ci.yml": "ci",
    "pr-checks.yml": "pr",
    "remote-run.yml": "remote",
    "train.yml": "release",
    "release.yml": "release",
    "hotfix.yml": "release",
}
# The rate and cap the Rules page quotes: install() sets them from the running settings (backend/config.py).
ACTIVE: dict[str, Any] = {"minutes": 120, "rate": 0.0016}


class Permit(Contract):
    """A builder's remote run asking to start: its ticket, the run's id (remote.py's), runner size and time limit."""

    task_id: str = Field(min_length=1, max_length=200)
    remote_id: str
    cpus: int
    minutes: int


class Start(Contract):
    """A permitted run to start: the pushed commit, the command, and what the VM installs first. Its size and time limit
    are the permit's."""

    remote_id: str
    ref: str = Field(pattern=r"^[0-9a-f]{40}$")
    command: str = Field(min_length=1, max_length=20_000)
    setup: Literal["python", "browser", "rust", "all"]


class Move(Contract):
    """A started run that still waits for a runner (remote.py's id and GitHub's, which must name the same run), and the id
    of the run on the CI pool that replaces it."""

    remote_id: str
    github_run_id: int = Field(gt=0)
    next_id: str


class Extension(Contract):
    task_id: str = Field(min_length=1, max_length=200)


# hubdb and task_caps are untyped modules: H is typed Any (as backend/stranded_resume.py does), and these wrappers name the
# signatures used here. Each looks the function up at call time, so a test that patches H.now (the factory sim's clock)
# still applies.
H: Any = hubdb


def _now() -> str:
    return cast(Callable[[], str], H.now)()


def _parse_ts(ts: str) -> datetime | None:
    return cast(Callable[[str], datetime | None], H.parse_ts)(ts)


def _shift(ts: str, **kw: int) -> str:
    return cast(Callable[..., str], H.shift)(ts, **kw)


def _actor_id(actor: str) -> str:
    return cast(Callable[[str], str], H.actor_id)(actor)


def _is_bot(actor: str) -> bool:
    return cast(Callable[[str], bool], H.is_bot)(actor)


def _task(c: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    return cast(Callable[[sqlite3.Connection, str], dict[str, Any] | None], H.task)(c, task_id)


def _above(c: sqlite3.Connection, who: str) -> list[str]:
    return cast(Callable[[sqlite3.Connection, str], list[str]], task_caps.above)(c, who)


# ---------------------------------------------------------------------------------------------------- pricing
def cents_for(minutes: float, cpus: int, rate: float) -> int:
    """Cents for `minutes` job-minutes on a runner of `cpus` vCPUs, at `rate` USD per job-minute on 4 vCPUs."""
    if minutes <= 0 or rate <= 0:
        return 0
    return round(minutes * rate * 100 * max(cpus, 1) / CPU_BASE)


def _runner(labels: list[str]) -> tuple[int, bool]:
    """(vCPUs, hosted) of a job from its runner labels: a RunsOn runner names its size (`4cpu-linux-x64`); a GitHub-hosted
    runner (an `ubuntu-`, `macos-` or `windows-` image) has no size in its label and costs Tico nothing. Anything else is
    taken as a 4-vCPU runner."""
    for label in labels:
        found = CPU_LABEL.search(str(label))
        if found:
            return int(found.group(1)), False
    if any(str(label).startswith(HOSTED_IMAGES) for label in labels):
        return CPU_BASE, True
    return CPU_BASE, False


def price(jobs: list[dict[str, Any]], rate: float) -> tuple[int, int]:
    """(job-minutes, cents) of a finished run's jobs. Each job bills whole minutes, as GitHub does."""
    minutes, cents = 0, 0
    for job in jobs:
        start, end = _parse_ts(job.get("started_at") or ""), _parse_ts(job.get("completed_at") or "")
        if start is None or end is None or end <= start:
            continue
        spent = math.ceil((end - start).total_seconds() / 60)
        cpus, hosted = _runner(job.get("labels") or [])
        minutes += spent
        cents += 0 if hosted else cents_for(spent, cpus, rate)
    return minutes, cents


def kind_of(run: dict[str, Any]) -> str:
    """The run's kind: a merge-queue check, a workflow's kind by its file, or `other`."""
    if run.get("event") == "merge_group":
        return "queue"
    return WORKFLOW_KINDS.get(str(run.get("path") or "").rsplit("/", 1)[-1], "other")


# ---------------------------------------------------------------------------------------------------- the ticket cap
def extension_minutes(minutes_per_ticket: int) -> int:
    return math.ceil(minutes_per_ticket * EXTENSION_PERCENT / 100)


def ticket_cap(c: sqlite3.Connection, task_id: str, minutes_per_ticket: int) -> int:
    row = c.execute("SELECT minutes FROM ci_run_extensions WHERE task_id=?", (task_id,)).fetchone()
    return minutes_per_ticket + (int(row["minutes"]) if row else 0)


def ticket_used(c: sqlite3.Connection, task_id: str) -> int:
    """The VM-minutes a ticket's builder runs count: a run that has finished its real minutes, one still out its
    requested minutes. Refused runs count nothing, and nor does a replacement while the run it replaces still counts."""
    row = c.execute(
        "SELECT COALESCE(SUM(CASE WHEN seen_at != '' THEN minutes ELSE requested_minutes END), 0) AS used "
        "FROM ci_runs WHERE task_id=? AND kind='builder' AND status='permitted' AND reason NOT LIKE ?",
        (task_id, MOVING + "%"),
    ).fetchone()
    return int(row["used"])


# ---------------------------------------------------------------------------------------------------- the daily share
def digest_line(c: sqlite3.Connection, at: str | None = None) -> str | None:
    """The one line of CI build time in a manager's update request (updates.request_text), for today: what CI has cost
    or reserved against today's share, and the builder runs refused today. None when there is nothing to say."""
    at = at or _now()
    book = area_hooks.finance().ci_book(c)
    found = area_hooks.finance().ci_budget(c, book) if book is not None else None
    refused = c.execute(
        "SELECT COUNT(*) AS n FROM ci_runs WHERE status = 'refused' AND created_at LIKE ?", (at[:10] + "%",)
    ).fetchone()["n"]
    spent = area_hooks.finance().ci_day_spent(c, book, found, at) if book is not None and found is not None else 0
    if not spent and not refused:
        return None
    _, share = area_hooks.finance().ci_day_share(c, at)
    line = f"CI today: ${spent / 100:,.2f}"
    if share is not None:
        line += f" of a ${share / 100:,.2f} share"
    if refused:
        line += f"; {refused} builder run{'' if refused == 1 else 's'} refused"
    return line + "."


# ---------------------------------------------------------------------------------------------------- the permit
def _refusal(
    c: sqlite3.Connection,
    who: str,
    task: dict[str, Any],
    remote_id: str,
    cpus: int,
    minutes: int,
    reserve: int,
    why: str,
    at: str,
    cap: int,
) -> dict[str, Any]:
    # The manager hears once per cap: the first ticket refusal since the ticket's last extension (or ever).
    ticket = why.startswith("ticket ")
    first = (
        ticket
        and not c.execute(
            "SELECT 1 FROM ci_runs WHERE task_id=? AND status='refused' AND reason LIKE 'ticket %' AND created_at >= ? LIMIT 1",
            (task["id"], _granted_at(c, task["id"])),
        ).fetchone()
    )
    c.execute(
        "INSERT INTO ci_runs(kind, status, remote_id, task_id, bot, cpus, requested_minutes, reserve_cents, reason, "
        "created_at, seen_at) VALUES('builder','refused',?,?,?,?,?,?,?,?,?)",
        (remote_id, task["id"], who, cpus, minutes, reserve, why, at, at),
    )
    if first:
        _nudge(c, task, who, cap, at)
    return {"allowed": False, "message": f"Remote run refused: {why}.", "cap": cap}


def _granted_at(c: sqlite3.Connection, task_id: str) -> str:
    row = c.execute("SELECT created_at FROM ci_run_extensions WHERE task_id=?", (task_id,)).fetchone()
    return row["created_at"] if row else ""


def _nudge(c: sqlite3.Connection, task: dict[str, Any], who: str, cap: int, at: str) -> None:
    """The ticket's manager gets one ticket to act on: the builder used its minutes, and one extension is its to grant.
    As the stalled-task nudge does (backend/stranded_resume.py), only a bot manager is woken; a person reads it in the
    ticket."""
    managers = _above(c, who)
    if not managers or not _is_bot(managers[0]):
        return
    told = managers[0]
    slug = _actor_id(who)
    # A private ticket's title stays with its readers: the nudge is a company task, so it names the ticket only.
    private = cast(Callable[[sqlite3.Connection, Any], bool], H.task_private)(c, task)
    title = "A private ticket" if private else task["title"]
    label = f"Ticket {task['number']}" if task["number"] else title
    body = (
        f"{title}\n\n{slug} has used its {cap} VM-minutes of remote test runs on this ticket, so its next run is "
        f"refused. You may grant one extension of {extension_minutes(ACTIVE['minutes'])} more (POST /api/v2/ci/extensions "
        "with the task id), or close or reassign the ticket."
    )
    made = cast(Callable[..., dict[str, Any]], H.task_create)(
        c,
        H.TICO_ACTOR,
        f"{label}: remote test runs reached {cap} VM-minutes"[:150],
        body,
        told,
        deduplicate=False,
        lint=False,
    )
    refs: dict[str, Any] = {"wake": "nudge", "task": task["id"], "needs_action": True}
    cast(Callable[..., object], H._wake)(c, _task(c, made["id"]), told, body, refs, trigger="stall_check")


def may_ask(c: sqlite3.Connection, who: Any, auth: Any, task: dict[str, Any]) -> None:
    """Who may ask for a permit on `task`: a person who can read it, or a bot working it (its owner, or a run that carries
    it, as task_privacy.attempt_tasks reads a run's work). Any other bot is refused, so it can neither spend the ticket's
    minutes nor become the builder whose manager grants the ticket's one extension."""
    if who.role != "bot":
        auth.task(c, who, task["id"])  # not_found when the person cannot read it
        return
    owner = str(task.get("owner_id") or "")
    if owner and who.actor == (owner if ":" in owner else "bot:" + owner):
        return
    from . import task_privacy

    carried = cast(Callable[[sqlite3.Connection, str], set[str]], task_privacy.attempt_tasks)
    if who.attempt_id and task["id"] in carried(c, who.attempt_id):
        return
    raise Problem(
        "forbidden", "Only a bot working this ticket, or a person who can read it, asks for its CI permit", 403
    )


def over_share(c: sqlite3.Connection, cents: int, at: str) -> int | None:
    """Today's CI share when `cents` more would pass it; None when they fit, or there is no daily gate."""
    found, share = area_hooks.finance().ci_day_share(c, at)
    book = area_hooks.finance().ci_book(c)
    if share is None or found is None or book is None:
        return None
    return share if area_hooks.finance().ci_day_spent(c, book, found, at) + cents > share else None


def permit(
    c: sqlite3.Connection,
    who: str,
    body: Permit,
    rate: float,
    minutes_per_ticket: int,
    at: str,
    replaces: int = 0,
) -> dict[str, Any]:
    """Whether a builder's remote run may start. `allowed` with the ticket's cap, or a refusal with one line of why. The
    run is recorded either way; an allowed run holds its estimate on the CI budget until its jobs post. `replaces`: the
    minutes the ticket is already charged for the run this one takes over from."""
    if not REMOTE_ID.fullmatch(body.remote_id):
        raise Problem("validation", "remote_id is 12 lowercase hex characters", 422)
    if body.cpus not in CPUS:
        raise Problem("validation", f"cpus is one of {', '.join(map(str, CPUS))}", 422)
    if not 1 <= body.minutes <= MINUTES_MAX:
        raise Problem("validation", f"minutes is 1 to {MINUTES_MAX}", 422)
    task = _task(c, body.task_id)
    if task is None:
        raise Problem("not_found", "No such ticket for this run", 404)
    seen = c.execute("SELECT status, reason, task_id, bot FROM ci_runs WHERE remote_id=?", (body.remote_id,)).fetchone()
    if seen is not None and (seen["task_id"] != body.task_id or seen["bot"] != who):
        # A run id is one run on one ticket by one asker: another ticket's or asker's answer is never handed back.
        raise Problem("conflict", "This run id was already asked for on another ticket or by another asker", 409)
    if seen is not None:  # a retried permit gets the answer it had
        ok = seen["status"] == "permitted"
        return {"allowed": ok, "message": "" if ok else f"Remote run refused: {seen['reason']}."}
    reserve = cents_for(body.minutes, body.cpus, rate)
    cap = ticket_cap(c, body.task_id, minutes_per_ticket)
    used = ticket_used(c, body.task_id) - replaces
    if used >= cap:
        why = f"ticket {task['number'] or task['id']} has used its {cap} VM-minutes"
        return _refusal(c, who, task, body.remote_id, body.cpus, body.minutes, reserve, why, at, cap)
    full = over_share(c, reserve, at)
    if full is not None:
        why = f"today's CI share (${full / 100:,.2f}) has no room for this run"
        return _refusal(c, who, task, body.remote_id, body.cpus, body.minutes, reserve, why, at, cap)
    found, share = area_hooks.finance().ci_day_share(c, at)
    book = area_hooks.finance().ci_book(c)
    hold_id = ""
    if share is not None and found is not None and book is not None and reserve > 0:
        allowed, hold_id = area_hooks.finance().ci_reserve(
            c, found, book, body.remote_id, reserve, at, _shift(at, hours=RESERVE_HOURS)
        )
        if not allowed:
            why = "the CI budget will not hold this run"
            return _refusal(c, who, task, body.remote_id, body.cpus, body.minutes, reserve, why, at, cap)
    c.execute(
        "INSERT INTO ci_runs(kind, status, remote_id, task_id, bot, cpus, requested_minutes, reserve_cents, hold_id, "
        "created_at) VALUES('builder','permitted',?,?,?,?,?,?,?,?)",
        (body.remote_id, body.task_id, who, body.cpus, body.minutes, reserve, hold_id, at),
    )
    return {"allowed": True, "message": "", "cap": cap, "used": used + body.minutes}


def claim(c: sqlite3.Connection, who: str, remote_id: str, at: str) -> tuple[int, int]:
    """Take the asker's permit to start its run: (vCPUs, minutes). A permit starts one run, while its reserve holds."""
    row = c.execute("SELECT * FROM ci_runs WHERE remote_id=? AND kind='builder'", (remote_id,)).fetchone()
    if row is None or row["bot"] != who or row["status"] != "permitted":
        raise Problem("ci_permit", "You have no permit for this run id", 409)
    if row["reason"].startswith(MOVING):
        raise Problem("ci_permit", "The run this one replaces is not known to be cancelled yet", 409)
    if row["reason"] == STARTED or row["seen_at"]:
        raise Problem("ci_permit", "This permit has already been used", 409)
    if row["created_at"] < _shift(at, hours=-RESERVE_HOURS):
        raise Problem("ci_permit", "This permit has expired; ask for a new one", 409)
    c.execute("UPDATE ci_runs SET reason=? WHERE id=?", (STARTED, row["id"]))
    return int(row["cpus"]), int(row["requested_minutes"])


def give_back(c: sqlite3.Connection, remote_id: str, at: str) -> None:
    """A run that never ran frees its ticket's minutes and its estimate. Its permit stays spent, and a run that shows up
    after all is still priced by the sweep."""
    row = c.execute(
        "SELECT id, hold_id FROM ci_runs WHERE remote_id=? AND kind='builder' AND seen_at=''", (remote_id,)
    ).fetchone()
    if row is None:
        return
    c.execute("UPDATE ci_runs SET requested_minutes=0 WHERE id=?", (row["id"],))
    if row["hold_id"]:
        area_hooks.finance().ci_release(c, str(row["hold_id"]), at)


def reserve_move(
    c: sqlite3.Connection, who: str, body: Move, rate: float, minutes_per_ticket: int, at: str
) -> dict[str, Any]:
    """Reserve the CI pool's machine that takes over the asker's own waiting run. A refusal undoes this whole write, so a
    free run that has no room there keeps its place in GitHub's queue."""
    run = c.execute("SELECT * FROM ci_runs WHERE remote_id=? AND kind='builder'", (body.remote_id,)).fetchone()
    if (
        run is None
        or (run["bot"], run["status"], run["cpus"], run["seen_at"]) != (who, "permitted", CPUS[0], "")
        or not run["requested_minutes"]
    ):
        raise Problem("ci_permit", "You have no waiting run with this id", 409)
    open_move = (MOVING + body.remote_id, MOVING + body.remote_id + CANCEL_SENT)
    for row in c.execute("SELECT remote_id FROM ci_runs WHERE reason IN (?,?)", open_move):
        if row["remote_id"] != body.next_id:
            raise Problem("conflict", "This run is already moving under another id", 409)
        return {"reserved": True}  # the same move, asked again under another key
    if c.execute("SELECT 1 FROM ci_runs WHERE remote_id=?", (body.next_id,)).fetchone():
        raise Problem("conflict", "The next run's id was already asked for", 409)
    minutes = int(run["requested_minutes"])
    ask = Permit(task_id=run["task_id"], remote_id=body.next_id, cpus=CPUS[-1], minutes=minutes)
    answer = permit(c, who, ask, rate, minutes_per_ticket, at, replaces=minutes)
    if not answer["allowed"]:
        raise Problem("ci_no_room", answer["message"], 409)
    c.execute("UPDATE ci_runs SET reason=? WHERE remote_id=?", (open_move[0], body.next_id))
    return {"reserved": True}


def moved(c: sqlite3.Connection, who: str, body: Move) -> bool:
    """Whether the replacement may start. A move that was called off has no replacement any more: a definite no."""
    row = c.execute("SELECT bot, reason FROM ci_runs WHERE remote_id=? AND kind='builder'", (body.next_id,)).fetchone()
    if row is None or row["bot"] != who:
        raise _stays()
    return not row["reason"].startswith(MOVING)


def mark_cancel(c: sqlite3.Connection, body: Move) -> bool:
    """Record that GitHub is about to be asked to cancel the run: whether it may have been asked before."""
    asked = MOVING + body.remote_id
    first = c.execute(
        "UPDATE ci_runs SET reason=? WHERE remote_id=? AND reason=?", (asked + CANCEL_SENT, body.next_id, asked)
    )
    return first.rowcount == 0


def finish_move(c: sqlite3.Connection, body: Move, at: str) -> None:
    """The first run is cancelled: it costs nothing, and the replacement counts and may start."""
    done = c.execute(
        "UPDATE ci_runs SET reason='' WHERE remote_id=? AND reason LIKE ?",
        (body.next_id, MOVING + body.remote_id + "%"),
    )
    if done.rowcount:
        give_back(c, body.remote_id, at)


def drop_move(c: sqlite3.Connection, body: Move, at: str) -> None:
    """The first run stays: free what was reserved to replace it."""
    row = c.execute(
        "SELECT id, hold_id FROM ci_runs WHERE remote_id=? AND reason LIKE ?",
        (body.next_id, MOVING + body.remote_id + "%"),
    ).fetchone()
    if row is None:
        return
    if row["hold_id"]:
        area_hooks.finance().ci_release(c, str(row["hold_id"]), at)
    c.execute("DELETE FROM ci_runs WHERE id=?", (row["id"],))


def may_write(c: sqlite3.Connection, settings: "Settings", github_app: "GitHubApp", who: Any, repo: str) -> bool:
    """Whether the asker is a bot whose own GitHub token could write to `repo` this turn."""
    from . import github_app as G

    row = cast(Any, github_app).row(c)
    if who.role != "bot" or not row:
        return False
    grants = cast(Any, G).writes_with_token(c, settings, _actor_id(who.actor), row["org"], who.attempt_id) or {}
    return grants.get(repo.lower()) == "write"


def start_token(github_app: "GitHubApp", repo: str) -> str:
    """A token that may start and cancel workflow runs on `repo`. It stays on the server: the asker never gets it."""
    try:
        return cast(str, cast(Any, github_app).mint([repo], {"actions": "write", "metadata": "read"})[0])
    except Problem as problem:
        raise _unavailable() from problem


def _stays() -> Problem:
    return Problem("ci_run_stays", "GitHub did not cancel this run, or it is no longer waiting for a runner", 409)


def _unavailable() -> Problem:
    return Problem("ci_start_unavailable", "Tico cannot start this bot's test runs on this repository", 409)


def dispatch(github_app: "GitHubApp", repo: str, token: str, body: Start, cpus: int, minutes: int) -> int:
    """Ask GitHub to start the run: its HTTP status. The workflow comes from main, so a branch can't change what a remote run may do."""
    inputs = {"id": body.remote_id, "ref": body.ref, "command": body.command, "setup": body.setup}
    response = cast(Any, github_app)._call(
        "POST",
        f"/repos/{quote(repo, safe='/')}/actions/workflows/{WORKFLOW}/dispatches",
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"},
        json={"ref": "main", "inputs": {**inputs, "cpus": str(cpus), "minutes": str(minutes)}},
    )
    return int(response.status_code)


Fate = Literal["waiting", "cancelled", "stays", "unsure"]


def _run_call(github_app: "GitHubApp", method: str, repo: str, token: str, tail: str) -> Any:
    """GitHub's answer about one workflow run; None when there is none, so what it did is not known."""
    path = f"/repos/{quote(repo, safe='/')}/actions/runs/{tail}"
    headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}
    try:
        return cast(Any, github_app)._call(method, path, headers=headers)
    except Problem:
        return None


def fate(github_app: "GitHubApp", repo: str, token: str, body: Move, cancel_sent: bool) -> Fate:
    """What became of the run being replaced, once GitHub says it is this very remote run. `cancel_sent`: Tico may have
    cancelled it already, so a run that has started may still end that way."""
    found = _run_call(github_app, "GET", repo, token, str(body.github_run_id))
    if found is None or found.status_code != 200:
        return "unsure"
    run: dict[str, Any] = found.json()
    title = REMOTE_TITLE.fullmatch(str(run.get("display_title") or ""))
    if kind_of(run) != "remote" or title is None or title.group(1) != body.remote_id:
        return "stays"
    if run.get("status") in WAITING:
        return "waiting"
    if not cancel_sent:
        return "stays"
    if run.get("status") != "completed":
        return "unsure"
    return "cancelled" if run.get("conclusion") == "cancelled" else "stays"


def cancel(github_app: "GitHubApp", repo: str, token: str, body: Move, cancel_sent: bool) -> Fate:
    """Cancel the waiting run. GitHub cannot cancel only a run that still waits: one a runner takes in this instant is
    cancelled too, and starts again on the pool like any other. A clear no means it stays, unless an earlier ask may have
    got through; a 409 says it is ending or has ended, which the next look tells apart."""
    answer = _run_call(github_app, "POST", repo, token, f"{body.github_run_id}/cancel")
    status = 0 if answer is None else int(answer.status_code)
    if status == 202:
        return "cancelled"
    return "stays" if 400 <= status < 500 and status not in (408, 409) and not cancel_sent else "unsure"


def extend(c: sqlite3.Connection, who: str, task_id: str, minutes_per_ticket: int, at: str) -> dict[str, Any]:
    """One extension of the ticket's minutes, granted by a manager above the builder that ran the ticket."""
    task = _task(c, task_id)
    if task is None:
        raise Problem("not_found", "No such ticket", 404)
    last = c.execute(
        "SELECT bot FROM ci_runs WHERE task_id=? AND kind='builder' ORDER BY id DESC LIMIT 1", (task_id,)
    ).fetchone()
    builder: str = last["bot"] if last else "bot:" + _actor_id(task["owner_id"])
    if who not in _above(c, builder):
        raise Problem("forbidden", "Only a manager above the ticket's builder can grant its extension", 403)
    if c.execute("SELECT 1 FROM ci_run_extensions WHERE task_id=?", (task_id,)).fetchone():
        raise Problem("conflict", "This ticket already has its extension", 409)
    minutes = extension_minutes(minutes_per_ticket)
    c.execute(
        "INSERT INTO ci_run_extensions(task_id, minutes, granted_by, created_at) VALUES(?,?,?,?)",
        (task_id, minutes, who, at),
    )
    return {"task_id": task_id, "extension": minutes, "cap": minutes_per_ticket + minutes}


# ---------------------------------------------------------------------------------------------------- the sweep
def _github_get(github_app: "GitHubApp", path: str, headers: dict[str, str], params: dict[str, Any]) -> tuple[int, Any]:
    """The status and JSON body of one GET to the GitHub API, through the app's own client."""
    r = cast(Any, github_app)._call("GET", path, headers=headers, params=params)
    return int(r.status_code), r.json()


def _list_runs(github_app: "GitHubApp", repo: str, since: str, headers: dict[str, str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for page in range(1, PAGES + 1):
        status, body = _github_get(
            github_app,
            f"/repos/{repo}/actions/runs",
            headers,
            {"created": ">=" + since, "per_page": 100, "page": page},
        )
        if status != 200:
            raise RuntimeError(f"GitHub would not list the workflow runs ({status})")
        got: list[dict[str, Any]] = body.get("workflow_runs") or []
        rows.extend(got)
        if len(got) < 100:
            break
    return rows


def _jobs(github_app: "GitHubApp", repo: str, run_id: int, headers: dict[str, str]) -> list[dict[str, Any]]:
    status, body = _github_get(github_app, f"/repos/{repo}/actions/runs/{run_id}/jobs", headers, {"per_page": 100})
    if status != 200:
        raise RuntimeError(f"GitHub would not list the jobs of run {run_id} ({status})")
    return body.get("jobs") or []


def _record(c: sqlite3.Connection, run: dict[str, Any], jobs: list[dict[str, Any]], rate: float, at: str) -> None:
    gh_id = str(run["id"])
    kind = kind_of(run)
    found = REMOTE_TITLE.search(str(run.get("display_title") or ""))
    remote_id = found.group(1) if kind == "remote" and found else ""
    row = None
    if remote_id:
        row = c.execute("SELECT * FROM ci_runs WHERE remote_id=?", (remote_id,)).fetchone()
    if row is None:
        row = c.execute("SELECT * FROM ci_runs WHERE github_run_id=?", (gh_id,)).fetchone()
    if row is None:
        c.execute(
            "INSERT INTO ci_runs(kind, status, remote_id, github_run_id, created_at) VALUES(?,?,?,?,?)",
            (kind, "unpermitted" if kind == "remote" else "recorded", remote_id, gh_id, at),
        )
        row = c.execute("SELECT * FROM ci_runs WHERE github_run_id=?", (gh_id,)).fetchone()
    if row["seen_at"] or row["status"] == "refused":
        return
    minutes, cents = price(jobs, rate)
    c.execute(
        "UPDATE ci_runs SET github_run_id=?, minutes=?, cost_cents=?, seen_at=? WHERE id=?",
        (gh_id, minutes, cents, at, row["id"]),
    )
    if not cents and row["hold_id"]:
        area_hooks.finance().ci_release(c, str(row["hold_id"]), at)  # a run that cost nothing frees its estimate now


def _unposted(c: sqlite3.Connection) -> list[sqlite3.Row]:
    return c.execute(
        "SELECT * FROM ci_runs WHERE seen_at != '' AND entry_id = '' AND cost_cents > 0 AND github_run_id != '' "
        "ORDER BY id LIMIT 500"
    ).fetchall()


def post_unposted(c: sqlite3.Connection, at: str) -> int:
    """Post every priced run that has no entry yet (a run priced before Finance was set up posts once it is). Each run's
    cost goes to CI (6150) against Accrued expenses (2100) in Finance, absorbing its permit's hold."""
    book = area_hooks.finance().ci_book(c)
    if book is None:
        return 0
    posted = 0
    for row in _unposted(c):
        entry_id = area_hooks.finance().ci_post_run(
            c,
            book,
            at,
            github_run_id=str(row["github_run_id"]),
            kind=str(row["kind"]),
            cost_cents=int(row["cost_cents"]),
            hold_id=str(row["hold_id"] or ""),
        )
        if entry_id:
            c.execute("UPDATE ci_runs SET entry_id=? WHERE id=?", (entry_id, row["id"]))
            posted += 1
    return posted


def sweep_fetch(
    github_app: "GitHubApp | None",
    repo: str,
    at: str,
    known: set[str],
    clock: Callable[[], float] = time.monotonic,
) -> tuple[list[tuple[dict[str, Any], list[dict[str, Any]]]], list[Exception]]:
    """The finished runs of the repository in the window that are not priced yet, with their jobs, newest first, and the
    failures of the runs whose jobs could not be read. One run GitHub will not answer for never costs the others their
    price; it and what the pass had no time for are asked again on the next one. Outside any write."""
    stamp_at = _parse_ts(at)
    if not repo or github_app is None or stamp_at is None:
        return [], []
    begun = clock()
    since = (stamp_at - timedelta(hours=SWEEP_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    token = cast(str, cast(Any, github_app).mint([repo], {"actions": "read"})[0])
    headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}
    read: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    failed: list[Exception] = []
    for run in _list_runs(github_app, repo, since, headers):
        if run.get("status") != "completed" or str(run.get("id")) in known:
            continue
        if len(failed) >= SWEEP_FAILURES or clock() - begun > SWEEP_SECONDS:
            break
        try:
            read.append((run, _jobs(github_app, repo, run["id"], headers)))
        except (Problem, RuntimeError, ValueError) as exc:  # unreachable, refused, or not JSON
            failed.append(exc)
    return read, failed


def sweep_known(c: sqlite3.Connection) -> set[str]:
    return {str(r["github_run_id"]) for r in c.execute("SELECT github_run_id FROM ci_runs WHERE seen_at != ''")}


def sweep_record(
    c: sqlite3.Connection, fetched: list[tuple[dict[str, Any], list[dict[str, Any]]]], rate: float, at: str
) -> dict[str, int]:
    """Record the fetched runs, then post what is priced and unposted. Runs in the caller's transaction."""
    for run, jobs in fetched:
        _record(c, run, jobs, rate, at)
    posted = post_unposted(c, at)
    return {"recorded": len(fetched), "posted": posted}


def _read(store: "Store") -> AbstractContextManager[sqlite3.Connection]:
    return cast(AbstractContextManager[sqlite3.Connection], store.read())


def _write(store: "Store") -> AbstractContextManager[sqlite3.Connection]:
    return cast(AbstractContextManager[sqlite3.Connection], store.transaction())


def sweep(store: "Store", github_app: "GitHubApp | None", repo: str, rate: float, at: str) -> tuple[str, bool]:
    """One heartbeat pass: list and price the repository's recent runs (outside the write lock), then record and post in
    one short transaction, or none when there is nothing to write. Returns (words, quiet) for the heartbeat."""
    if not repo or github_app is None:
        return "No repository to sweep", True
    with _read(store) as c:
        known = sweep_known(c)
    fetched, failed = sweep_fetch(github_app, repo, at, known)
    with _read(store) as c:
        waiting = bool(_unposted(c))
    done = {"recorded": 0, "posted": 0}
    if fetched or waiting:
        with _write(store) as c:
            done = sweep_record(c, fetched, rate, at)
    if failed and not fetched:
        raise failed[-1]
    if not any(done.values()):
        return "Nothing new", True
    unread = f", {len(failed)} could not be read" if failed else ""
    return f"{done['recorded']} recorded, {done['posted']} posted{unread}", False


# ---------------------------------------------------------------------------------------------------- Rules
def sentences(c: sqlite3.Connection) -> list[dict[str, Any]]:
    """The CI caps as Rules sentences (org_rules.settings_for): the ticket's minutes with their dollars, and today's share
    of the CI budget, or that there is no daily limit."""
    minutes, rate = ACTIVE["minutes"], ACTIVE["rate"]
    cap_cents = cents_for(minutes, CPU_BASE, rate)
    out: list[dict[str, Any]] = [
        {
            "text": f"Remote test runs: up to {minutes} VM-minutes (${cap_cents / 100:,.2f}) per ticket, "
            f"plus one extension of {extension_minutes(minutes)} a manager may grant",
            "source": "ci_runs",
            "edit": None,
        }
    ]
    _, share = area_hooks.finance().ci_day_share(c, _now())
    if share is None:
        text = "No daily CI limit set"
    else:
        text = f"CI spend up to ${share / 100:,.2f} a day (Finance budget CI)"
    out.append({"text": text, "source": "ci_runs", "edit": {"page": "finance", "anchor": "budgets"}})
    return out


# ---------------------------------------------------------------------------------------------------- the routes
def _current_settings(store: "Store") -> "Settings":
    return store.settings


def wire(app: "FastAPI") -> None:
    """The CI rates the server runs with, set once per app where the old install call stood."""
    deps: "Deps" = app.state.deps
    store = deps.store
    ACTIVE["minutes"] = _current_settings(store).ci_minutes_per_ticket
    ACTIVE["rate"] = _current_settings(store).ci_rate_per_job_minute


router = api_routing.router()


@router.post("/api/v2/ci/permits")
def ci_permit(request: Request, body: Permit, deps: Injected) -> Any:
    """A builder's remote run asks to start (scripts/remote.py). Refused with one line when its ticket has used its
    minutes or today's CI share has no room; the answer is `allowed` either way. Only a bot working the ticket or a
    person who can read it may ask (may_ask)."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    cast(Any, auth).domain(who)
    settings = _current_settings(deps.store)

    def asker(c: sqlite3.Connection) -> None:
        # Checked before a replayed Idempotency-Key's answer too: access is current on every retry.
        task = _task(c, body.task_id)
        if task is not None:
            may_ask(c, who, auth, task)

    def work(c: sqlite3.Connection) -> dict[str, Any]:
        return permit(c, who.actor, body, settings.ci_rate_per_job_minute, settings.ci_minutes_per_ticket, _now())

    return mutate(request, body, work, check=asker)


def _may_run(request: Request, deps: "Deps") -> tuple["GitHubApp", str]:
    """The GitHub App and the repository, for a bot that may have Tico start or move its test runs there."""
    who = request.state.identity
    cast(Any, deps.auth).domain(who)
    github_app = request.app.state.github_app
    settings = _current_settings(deps.store)
    repo = settings.release_repo
    with _read(deps.store) as c:
        if not repo or github_app is None or not may_write(c, settings, github_app, who, repo):
            raise _unavailable()
    return github_app, repo


@router.post("/api/v2/ci/runs")
def ci_start(request: Request, body: Start, deps: Injected) -> Any:
    """Start a permitted remote run for its asker (scripts/remote.py), so no bot needs a token that can start workflows."""
    who = request.state.identity
    github_app, repo = _may_run(request, deps)
    token = start_token(github_app, repo)
    claimed: list[tuple[int, int]] = []

    def work(c: sqlite3.Connection) -> dict[str, Any]:
        claimed[:] = [claim(c, who.actor, body.remote_id, _now())]
        return {"claimed": True}

    deps.mutate(request, body, work)
    if not claimed:  # a replayed key: whether its run started is not known here, and it starts no second one
        raise Problem("ci_permit", "This permit has already been used", 409)
    status = dispatch(github_app, repo, token, body, *claimed[0])
    if status in (200, 204):
        return {"started": True}
    if 400 <= status < 500 and status != 408:  # a clear no; after anything else the run may have started
        with _write(deps.store) as c:
            give_back(c, body.remote_id, _now())
    raise Problem("ci_start_failed", f"GitHub did not start the run (HTTP {status})", 502)


@router.post("/api/v2/ci/runs/move")
def ci_move(request: Request, body: Move, deps: Injected) -> Any:
    """Move the asker's own test run that GitHub has no runner for to the CI pool: reserve its replacement, cancel it, and
    let the replacement start (scripts/remote.py). `ci_move_unsure` means ask again: the run may be cancelled already."""
    who = request.state.identity
    github_app, repo = _may_run(request, deps)
    token = start_token(github_app, repo)
    settings = _current_settings(deps.store)

    def work(c: sqlite3.Connection) -> dict[str, Any]:
        rate, minutes = settings.ci_rate_per_job_minute, settings.ci_minutes_per_ticket
        return reserve_move(c, who.actor, body, rate, minutes, _now())

    deps.mutate(request, body, work)
    # From here on a repeated ask does the same as a first one: where the move stands is read, not remembered.
    with _read(deps.store) as c:
        if moved(c, who.actor, body):
            return {"moved": True}
        row = c.execute("SELECT reason FROM ci_runs WHERE remote_id=?", (body.next_id,)).fetchone()
    found = fate(github_app, repo, token, body, row["reason"].endswith(CANCEL_SENT))
    if found == "waiting":
        with _write(deps.store) as c:
            cancel_sent = mark_cancel(c, body)
        found = cancel(github_app, repo, token, body, cancel_sent)
    if found == "unsure":
        raise Problem("ci_move_unsure", "GitHub has not said yet whether the run is cancelled; ask again", 503)
    with _write(deps.store) as c:
        if found == "cancelled":
            finish_move(c, body, _now())
        else:
            drop_move(c, body, _now())
        moved(c, who.actor, body)
    return {"moved": True}


@router.post("/api/v2/ci/extensions")
def ci_extension(request: Request, body: Extension, deps: Injected) -> Any:
    """A manager above a ticket's builder grants the ticket one extension of its CI minutes."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    cast(Any, auth).domain(who)
    settings = _current_settings(deps.store)

    def work(c: sqlite3.Connection) -> dict[str, Any]:
        return extend(c, who.actor, body.task_id, settings.ci_minutes_per_ticket, _now())

    return mutate(request, body, work)
