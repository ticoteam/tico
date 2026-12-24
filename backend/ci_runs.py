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
from typing import TYPE_CHECKING, Any, cast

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
SETTLE_SECONDS = 10.0  # a permit request reads GitHub no longer than this (remote.py waits 30 s for its answer)
SETTLE_PAGES = 10  # GitHub lists a search's newest 1,000 runs and no more
SWEEP_FAILURES = 3  # after this many failed job reads GitHub is in trouble: the rest wait for the next pass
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
        if "runner_id" in job and not job["runner_id"]:
            continue  # cancelled while it queued: no machine ran it, whatever times GitHub gives it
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
    requested minutes. Refused runs count nothing."""
    row = c.execute(
        "SELECT COALESCE(SUM(CASE WHEN seen_at != '' THEN minutes ELSE requested_minutes END), 0) AS used "
        "FROM ci_runs WHERE task_id=? AND kind='builder' AND status='permitted'",
        (task_id,),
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
def _no_room(c: sqlite3.Connection, task: dict[str, Any], reserve: int, cap: int, at: str) -> str:
    """Why a run holding `reserve` cents may not start on this ticket now; "" when it may."""
    if ticket_used(c, task["id"]) >= cap:
        return f"ticket {task['number'] or task['id']} has used its {cap} VM-minutes"
    found, share = area_hooks.finance().ci_day_share(c, at)
    book = area_hooks.finance().ci_book(c)
    if share is not None and found is not None and book is not None:
        if area_hooks.finance().ci_day_spent(c, book, found, at) + reserve > share:
            return f"today's CI share (${share / 100:,.2f}) has no room for this run"
    return ""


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


def permit(
    c: sqlite3.Connection, who: str, body: Permit, rate: float, minutes_per_ticket: int, at: str
) -> dict[str, Any]:
    """Whether a builder's remote run may start. `allowed` with the ticket's cap, or a refusal with one line of why. The
    run is recorded either way; an allowed run holds its estimate on the CI budget until its jobs post."""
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
    used = ticket_used(c, body.task_id)
    if why := _no_room(c, task, reserve, cap, at):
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


def _outstanding(c: sqlite3.Connection, task_id: str, at: str) -> set[str]:
    """The remote ids of the ticket's permitted runs that no sweep has priced yet, while their reserve still holds."""
    rows = c.execute(
        "SELECT remote_id FROM ci_runs WHERE task_id=? AND kind='builder' AND status='permitted' AND seen_at='' "
        "AND created_at >= ?",
        (task_id, _shift(at, hours=-RESERVE_HOURS)),
    ).fetchall()
    return {str(row["remote_id"]) for row in rows}


def settle_fetch(
    github_app: "GitHubApp | None",
    repo: str,
    at: str,
    waiting: set[str],
    clock: Callable[[], float] = time.monotonic,
) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """The runs of `waiting` (remote ids) that GitHub says have finished, with their jobs. The list is read newest first,
    until every one of them is found: other tickets' runs can fill any number of its pages. Each run is read by itself,
    since the list can lag behind a run that has just ended. Outside any write."""
    if not repo or github_app is None or not waiting:
        return []
    begun = clock()
    token = cast(str, cast(Any, github_app).mint([repo], {"actions": "read"})[0])
    headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}
    since = _shift(at, hours=-RESERVE_HOURS)[:19] + "Z"
    left = set(waiting)
    read: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for page in range(1, SETTLE_PAGES + 1):
        status, body = _github_get(
            github_app,
            f"/repos/{repo}/actions/workflows/remote-run.yml/runs",
            headers,
            {"created": ">=" + since, "per_page": 100, "page": page},
        )
        if status != 200:
            raise RuntimeError(f"GitHub would not list the remote runs ({status})")
        listed: list[dict[str, Any]] = body.get("workflow_runs") or []
        for row in listed:
            found = REMOTE_TITLE.search(str(row.get("display_title") or ""))
            if not found or found.group(1) not in left:
                continue
            if clock() - begun > SETTLE_SECONDS:
                return read
            left.remove(found.group(1))
            status, run = _github_get(github_app, f"/repos/{repo}/actions/runs/{row['id']}", headers, {})
            if status == 200 and run.get("status") == "completed":
                read.append((run, _jobs(github_app, repo, row["id"], headers)))
        if not left or len(listed) < 100 or clock() - begun > SETTLE_SECONDS:
            break
    return read


def settle_ticket(
    store: "Store", github_app: "GitHubApp | None", repo: str, body: Permit, rate: float, minutes: int, at: str
) -> None:
    """Before a permit is refused for want of room, the ticket's finished runs that the sweep has not reached count what
    they really used: a run cancelled in the queue frees its whole estimate. scripts/remote.py asks again seconds after
    it cancels a run, minutes ahead of the sweep. GitHub's word is what counts, never the builder's, and when GitHub
    does not answer the estimates stand."""
    with _read(store) as c:
        task = _task(c, body.task_id)
        if task is None or not _no_room(
            c, task, cents_for(body.minutes, body.cpus, rate), ticket_cap(c, body.task_id, minutes), at
        ):
            return
        waiting = _outstanding(c, body.task_id, at)
    try:
        fetched = settle_fetch(github_app, repo, at, waiting)
    except (Problem, RuntimeError, ValueError):  # unreachable, refused, or not JSON
        return
    if fetched:
        with _write(store) as c:
            sweep_record(c, fetched, rate, at)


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

    with _read(deps.store) as c:
        asker(c)  # before GitHub is read for this ticket
    settle_ticket(
        deps.store,
        request.app.state.github_app,
        settings.release_repo,
        body,
        settings.ci_rate_per_job_minute,
        settings.ci_minutes_per_ticket,
        _now(),
    )

    def work(c: sqlite3.Connection) -> dict[str, Any]:
        return permit(c, who.actor, body, settings.ci_rate_per_job_minute, settings.ci_minutes_per_ticket, _now())

    return mutate(request, body, work, check=asker)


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
