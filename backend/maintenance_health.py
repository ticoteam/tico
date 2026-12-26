"""Check health: what is wrong with this install right now, found by plain code (no bot, no model).

The Maintenance run's step (backend/maintenance_steps/check_health.py) reads these checks, plus the production invariants
and the Health page's own checks, and files each problem as a finding: one Agent Ops task per problem, a count on repeats,
and the task closed when it passes (docs/health-monitor.md). This module holds the checks themselves, the record of
busy processes a runner reports, and the Tico bug report path: `health_findings` -> `health_reports` dedupe -> a support
ticket to the Tico team, or a support approval a person reads first when the team rule `health_monitor_reports` is off.

Each finding has a key (what and where, on this install: one per computer for a computer's problem) and a signature (what,
without where: the same on every install for the same problem). The signature groups the Agent Ops task and the ticket.
"""

import calendar
import hashlib
import json
import logging
import re
import time
from datetime import timezone
from types import SimpleNamespace

from fastapi import Request
from pydantic import Field

from . import (
    api_routing,
    diagnostics,
    limits,
    login_holds,
    models_preset,
    providers,
    runner_online,
    runner_versions,
    start_places,
    team_rules,
)
from . import models as M
from .models import Contract
from .plain_time import counted, day_time, minutes_words
from .store import H, Problem
from . import bot_settings as BS
from .api_contract import api_v2
from .deps import Injected

log = logging.getLogger("tico.maintenance_health")

AGENT_OPS = (
    "botops"  # the bot that takes every setup finding (a task per signature), and asks a person on it with an @mention
)
RULE = "health_monitor_reports"
SETUP, BUG = "setup", "tico-bug"
# A finding's severity, lowest first. `bad` where the Health page says bad for the same thing; a rise wakes the bot.
WARN, BAD = "warn", "bad"
SEVERITY = (WARN, BAD)
REPORT_LIMIT = "health.report"  # the one limit on new Health tickets (limits.CEILINGS), on REPORT_SCOPE
REPORT_SCOPE = "system:health"
SERVER_CPU = 40.0  # the server's average CPU over an hour, in percent, while hardly anyone used it
QUIET_REQUESTS = 600  # requests in that hour below which the server counts as idle
REPEATED = 3  # a runner error line seen this often in its last 50 is a pattern, not a blip
CHECK_HELD_HOURS = 12  # a check subtask whose every turn this long stopped on its model's usage limit
LOGIN_LIMITS = 2  # turns in a row on a computer's default login that stopped on a usage limit: out of quota
AUTOMATION_FAILS = 2  # terminal runs in a row that failed on an enabled automation's current version
# A server start (a deploy, an update, a restart) ends every runner's event stream: a drop from this long before a start
# to this long after it is the restart, not the stream. The span allows for the old server stopping first and for clocks.
RESTART_BEFORE, RESTART_AFTER = 300, 120
# A drop the runner says was back this soon cost nothing: it polled for those seconds and caught up on reconnect. A proxy
# in between (a tunnel's edge) resets a long-lived stream now and then; only a drop that stays down is the stream's fault.
BRIEF_DROP_S = 30
BACK = re.compile(r"event stream back after (\d+) s", re.I)
STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?)Z")
# Error lines a runner reports (runner_support/outage.py RECENT, sent as `recent_errors`) that point at a known problem.
LOG_PATTERNS = (
    (
        "worktree_fallback",
        BUG,
        re.compile(r"runs in the bot's checkout \(.*permission denied", re.I),
        1,
        "A task's turn ran in the agent's main checkout because its worktree could not be made (Permission denied)",
        "Tico bug: the runner could not make a task worktree it owns.",
    ),
    (
        "push_stuck",
        SETUP,
        re.compile(r"unpushed commits and push failed", re.I),
        1,
        "An agent's checkout has commits it cannot push (the branch has diverged)",
        "Agent Ops: the runner's own rebase already kept both sides of memory notes, so a real conflict is left (the "
        "error names its files). On that computer, fetch the agent's repository, rebase its unpushed commits onto the "
        "remote branch keeping both sides' facts (or save them on a new branch) and push, so the runner can pull again.",
    ),
    (
        "cannot_fetch",
        SETUP,
        re.compile(r"cannot fetch \S+ onto this computer", re.I),
        REPEATED,
        "A computer keeps failing to fetch an agent's repository",
        "Agent Ops: check the agent's repository exists and the GitHub App or credential that computer uses can read it.",
    ),
    # One drop logs "lost" and then, once per runner process, "unavailable" as the reconnect fails: count the drops.
    (
        "event_stream",
        BUG,
        re.compile(r"event stream lost", re.I),
        REPEATED,
        "A runner keeps losing its event stream to the server and falls back to polling",
        "Tico bug: the event stream should stay up between deploys.",
    ),
    (
        "readiness_403",
        BUG,
        re.compile(r"(readiness|heartbeat).{0,120}\b403\b", re.I),
        REPEATED,
        "A runner's readiness report is refused (403)",
        "Tico bug: the server refuses the readiness report of a computer it lists.",
    ),
)
# What each check means in words that hold on every install: a report says this, never a bot's, computer's or person's name.
MEANING = {
    "runner_outdated": "A computer runs an older Tico release than its server, or failed to update.",
    "update_stuck": "A computer has held new work for an update for 45 minutes, or its update made no progress for "
    "15 minutes.",
    "limited_no_fallback": "An agent's turns stopped on a usage limit and it has no fallback model.",
    "runner_restarting": "A computer has been restarting for over 34 minutes since a person pressed Restart.",
    "default_login_limited": "A computer's default AI login (no subscription) keeps stopping on a usage limit that has "
    "no reset time or has not reset yet.",
    "stuck_setup": "An agent has been in setup for over an hour while work waits for it.",
    "computer_silent": "A computer has not checked in for 10 minutes or more while work is queued for its agents.",
    "queue_idle": "Work a claim would hand out stayed queued 15 minutes or more (a person's message: 2) on an online "
    "computer with room and no limit.",
    "worktree_error": "A task worktree failed on its computer.",
    "flight_recorder": "The server's performance recording (its flight recorder file) is there but cannot be read, so "
    "its speed and idle-CPU checks measure nothing.",
    "server_cpu": f"The server averaged {SERVER_CPU:g}% CPU or more for an hour with under {QUIET_REQUESTS} requests.",
    "local_busy": "A process or container on a computer running Tico was busy in two hourly checks in a row while idle.",
    "run_hold": "Tico stopped an agent after five runs in a row failed within a minute of starting.",
    "new_sessions": "An agent started more than 2 new sessions in a day because its old one was lost or would not continue.",
    "turn_budget": "Tico stopped an agent that started more runs in an hour or a day than its budget allows.",
    "reviewer_holds_tasks": "An agent with the Reviewer profile owns open tasks that are not review or QA requests.",
    "responder_has_tasks": "An agent with the Responder profile, which takes no tasks, has open tasks.",
    "doer_idle": "A Doer's runs for a week all did nothing: its profile may not fit what it is asked to do.",
    "org_rules_unchecked": "A fifth or more of today's agent outputs that rules apply to went out without a rule check.",
    "automation_failing": "An enabled automation has failed on its last two runs without a successful run or edit since.",
    "check_limited": "A check subtask's turns have stopped on its model's usage limit on every try for hours.",
    "queue_refused": "An agent's oldest queued job has been refused by its execution gate for over 12 hours.",
    "claim_failed": "Tico could not start an agent's queued runs: an error happened while it prepared each one.",
    "claim_check": "Tico's claim check for an agent's queued runs keeps failing, so the claim passes the agent over.",
    "runner_route_latency": "Runner requests to the server wait too long.",
    **{p[0]: p[4] + "." for p in LOG_PATTERNS},
}
# What a Tico bug report says the fix is: one constant per tico-bug check, never a finding's own text.
BUG_FIX = {
    "queue_idle": "Tico bug: queued work should start within a minute while its computer has room.",
    "server_cpu": "Tico bug: a background loop is working while nobody uses the server.",
    "flight_recorder": "Tico bug: the server replaces a flight recorder file it cannot read at its next minute.",
    "local_busy": "Tico bug: a Tico process or container should be quiet while no turn runs.",
    **{p[0]: p[5] for p in LOG_PATTERNS if p[1] == BUG},
}
# Names a report may carry for a busy process or container: Tico's own. Anything else (a container named after a
# company or project, another app) goes out as "a process" or "a Tico container".
TICO_PROCESSES = {"python", "python3", "uvicorn", "node", "git", "docker", "caddy", "cloudflared", "tico"}
TICO_SERVICES = {
    "server",
    "slack",
    "caddy",
    "cloudflared",
    "updater",
    "runner",
}  # compose.yaml, docker/runner.compose.yaml


def public_process(process):
    """`process:<name>` or `container:<name>` as a report may name it: a known Tico name, never a local one."""
    what, name = process.split(":", 1)
    if what == "process":
        return f"process {name}" if name in TICO_PROCESSES else "a process"
    parts = [p for p in name.lower().split("-") if not p.isdigit()]  # compose: <project>-<service>-<n>
    return f"the Tico {parts[-1]} container" if parts and parts[-1] in TICO_SERVICES else "a Tico container"


def signature(check_id, subject=""):
    """The same on every install for the same problem: what it is, never where."""
    return "hm-" + hashlib.sha256((check_id + "\n" + subject).encode()).hexdigest()[:12]


def _finding(key, check_id, kind, title, detail, fix, subject="", severity=WARN):
    return {
        "key": key,
        "signature": signature(check_id, subject),
        "check_id": check_id,
        "kind": kind,
        "title": title[:200],
        "detail": detail[:1500],
        "fix": fix[:600],
        "severity": severity,
    }


def _rank(severity):
    return SEVERITY.index(severity) if severity in SEVERITY else 0


def _holding_fix(label):
    """A computer that only waits for its running turns to end updates by itself: nothing to update by hand, and
    nothing to watch. A turn that watches it (or any other computer's update) holds its own computer's update."""
    return (
        f"Nothing to update by hand: {label} updates by itself once its running turns end. Do not watch it from "
        f"a turn: read its update once, record the wait on your task and end the turn. A turn that only waits on "
        f"something elsewhere can do the same. Stopping a running turn is a person's choice (Runs), never automatic."
    )


def _names(c, bots):
    """The agents' names, in order, for a list of their ids (or the ids joined with commas)."""
    ids = bots.split(",") if isinstance(bots, str) else bots
    return ", ".join(sorted(H.actor_name(c, H.bot_actor(bot)) for bot in ids))


def _update_stuck(c, machine, found, live):
    """The one finding for a computer whose update holds new work too long or stopped moving (runner_versions.stuck):
    what it observed, the queued work assigned to it, and the way out for its kind of computer."""
    label, update = machine["label"], machine["update"]
    quiet = found["quiet"] >= runner_versions.NO_PROGRESS_MINUTES
    quiet_words = f"{found['quiet']} min" if found["exact"] else f"at least {found['quiet']} min"
    queued, bots = c.execute(
        "SELECT count(j.id),group_concat(DISTINCT a.bot) FROM assignments a JOIN jobs j ON j.bot_id=a.bot "
        "AND j.state='queued' AND j.held=0 WHERE a.runner_id=?",
        (machine["id"],),
    ).fetchone()
    waits = (
        f" {counted(queued, 'queued job is', 'queued jobs are')} assigned to this computer ({_names(c, bots)})."
        if queued
        else " No queued work is assigned to this computer."
    )
    progress = runner_versions.drain_progress(c, machine["id"])
    # What the runner says runs; the server's live count only when it does not say (an older runner).
    running = update["running"] if update.get("running") is not None else live.get(machine["id"], 0)
    # The way out, as a key Check health compares (a changed one is said on the same task): never its words.
    docker = machine["update"].get("kind") == "docker"
    action = ("wait" if not quiet else "stalled") if running else "docker" if docker else "checkout"
    return _finding(
        "update_stuck:" + machine["id"],
        "update_stuck",
        SETUP,
        f"{label}'s update has made no progress for {quiet_words}"
        if quiet
        else f"{label} has held new work for {found['held']} min to update",
        f"Computer {label} has taken no new work for {found['held']} min to update"
        + (f" to Tico {update['target']}" if update.get("target") else "")
        + f"; its update ({update['update_state'] or 'unknown'}) has not moved for {quiet_words}."
        + (
            f" Its drain: {progress}."
            if progress
            else f" {counted(running, 'turn still runs', 'turns still run')} there."
            if running
            else ""
        )
        + waits,
        f"Nothing to do by hand while turns still run on {label}: its update starts when they end. "
        "Stopping one is a person's choice (Runs)."
        if action == "wait"
        else f"Agent Ops: turns still run on {label} but nothing has moved: look at them in Runs and ask a person to stop "
        "a stalled one; its update starts when they end."
        if action == "stalled"
        else f"Agent Ops: read the updater beside {label}: in its install directory, `docker compose -f runner.compose.yaml "
        "logs updater` (add `-f runner.override.yaml` when that file is there). If it lost its status, end the hold by "
        "hand as docs/updates.md says (A Docker runner)."
        if action == "docker"
        else f"Agent Ops: read the update on {label} (`tico-computer status` and its update.log there); "
        "`tico-computer restart` starts its runner again.",
        subject=machine["id"],  # one Agent Ops task per computer
        severity=BAD if quiet else WARN,
    ) | {"action": action}


# ---------------------------------------------------------------------------------------------------- the checks
def _runner_checks(c, settings, stuck=None):
    from . import health
    from .store import readiness_document

    out = []
    # A computer whose update holds work too long or stopped moving is its update_stuck finding's alone: every other
    # check here reads the fleet without it.
    stuck = runner_versions.stuck(c) if stuck is None else stuck
    online = runner_online.online_rows(c)
    computers = health._computers(c, online, settings)
    live = start_places.live_totals(c) if stuck else {}
    out += [_update_stuck(c, x, stuck[x["id"]], live) for x in computers if x["id"] in stuck]
    computers = [x for x in computers if x["id"] not in stuck]
    online = [r for r in online if r["id"] not in stuck]
    # Work a computer holds while it waits to update or restart is said here, never as a queue_idle Tico bug.
    held, restarting = {}, {}
    for row in health._waiting(c, {r["id"] for r in online}, settings, skip=frozenset(stuck))[2]:
        if row["reason"] in ("updating", "restarting"):
            (held if row["reason"] == "updating" else restarting).setdefault(row["runner_id"], []).append(row)
    for machine in computers:
        update = machine["update"]
        rows = held.get(machine["id"], [])
        holds = (
            (
                f" {health.updating_words(rows[0], advise=False)}; it holds "
                f"{counted(sum(r['queued'] for r in rows), 'queued job')} for "
                + ", ".join(r["name"] for r in rows)
                + "."
            )
            if rows
            else ""
        )
        if rows and (since := runner_versions.holding_since(c, machine["id"])):
            minutes = max(0, int((H.parse_ts(H.now()) - H.parse_ts(since)).total_seconds() // 60))
            holds += f" It has taken no new work since {day_time(since)} ({minutes_words(minutes)}), waiting to update."
        if machine["online"] and (update["state"] in ("needs_update", "incompatible") or update["error"] or rows):
            out.append(
                _finding(
                    "runner_outdated:" + machine["id"],
                    "runner_outdated",
                    SETUP,
                    f"{machine['label']} runs an older Tico release ({update['release'] or 'unknown'})",
                    f"Computer {machine['label']} reports release {update['release'] or 'unknown'}, state "
                    f"{update['state']}"
                    + (f"; last update error: {update['error']}" if update["error"] else "")
                    + "."
                    + holds,
                    update["error"]
                    if update["error"].startswith("the checkout is on branch ")
                    else "Tico repairs these links on the next update. No local work needs a decision."
                    if runner_versions.only_flattened_links(update)
                    else _holding_fix(machine["label"])
                    if rows and rows[0]["running"] and update["state"] != "incompatible" and not update["error"]
                    else f"Agent Ops: update the runner on {machine['label']} (Settings > Computers, or "
                    "`scripts/tico-computer install` once on that computer so it updates itself).",
                    # Its bots are paused until it updates: bad, as Health says (runner_versions.health_check).
                    severity=BAD if update["state"] == "incompatible" else WARN,
                )
            )
    cutoff = H.shift(H.now(), minutes=-health.RESTART_STUCK_MINUTES)
    for r in c.execute(
        "SELECT id,label,restart_since FROM runners_with_state WHERE revoked_at IS NULL AND restart_since<? "
        "ORDER BY label",
        (cutoff,),
    ).fetchall():
        if r["id"] not in {x["id"] for x in online}:
            continue  # a computer that stopped checking in is computer_silent
        rows = restarting.get(r["id"], [])
        running = c.execute(
            "SELECT count(*) FROM attempts WHERE runner_id=? AND state IN ('leased','running')", (r["id"],)
        ).fetchone()[0]
        since = day_time(r["restart_since"])
        holds = (
            f"; it holds {counted(sum(x['queued'] for x in rows), 'queued job')} for "
            + ", ".join(x["name"] for x in rows)
            if rows
            else ""
        )
        out.append(
            _finding(
                "runner_restarting:" + r["id"],
                "runner_restarting",
                SETUP,
                f"{r['label']} has been restarting since {since}",
                f"Computer {r['label']} has said since {since} that it is restarting, which takes at most "
                f"{health.RESTART_STUCK_MINUTES} minutes; {counted(running, 'turn still runs', 'turns still run')} there{holds}.",
                f"Agent Ops: look at the turns still running on {r['label']} (Runs); stopping one is a person's "
                f"choice. If none runs, restart Tico on {r['label']} by hand (`tico-computer restart`).",
            )
        )
    for x in health.silent_computers(c):
        if x["id"] in stuck:
            continue  # its update_stuck finding
        # Its Pool already moved what it could: these wait for a person, or for the computer.
        stuck_here = f" ({x['blocked']} of them can't move: pinned, or saved only there)" if x["blocked"] else ""
        left = f" {counted(x['moved'], 'job', 'jobs')} already moved to other computers." if x["moved"] else ""
        out.append(
            _finding(
                "computer_silent:" + x["id"],
                "computer_silent",
                SETUP,
                f"{x['label']} has not checked in for {minutes_words(x['minutes'])}",
                f"Computer {x['label']} was last heard from on {day_time(x['last_seen_at'])}; "
                f"{counted(x['queued'] + x['dead'] + x['quarantine_held'], 'job waits', 'jobs wait')} "
                f"for {_names(c, x['bots'])}{stuck_here}.{left}",
                f"Ask the person who runs {x['label']} to wake it and check Tico there "
                "(`tico-computer status`; `tico-computer restart` starts it again), or move its agents to an online computer.",
            )
        )
    starts = None
    for r in c.execute(
        "SELECT id,label,readiness,gateway_fallback FROM runners_with_state WHERE revoked_at IS NULL"
    ).fetchall():
        lines = [str(x) for x in (readiness_document(r["readiness"]).get("recent_errors") or [])]
        for check_id, kind, pattern, least, title, fix in LOG_PATTERNS:
            hits = [line for line in lines if pattern.search(line)]
            if check_id == "event_stream" and hits:
                starts = _server_starts(c) if starts is None else starts
                brief = _brief_drops(lines)
                hits = [
                    line
                    for i, line in enumerate(lines)
                    if pattern.search(line) and i not in brief and not _near_start(line, starts)
                ]
            if len(hits) >= least:
                out.append(
                    _finding(
                        f"{check_id}:{r['id']}",
                        check_id,
                        kind,
                        f"{title} ({r['label']})",
                        f"{len(hits)} of the last {len(lines)} error lines from {r['label']} match. "
                        "Latest: " + hits[-1][:280],
                        fix,
                    )
                )
    return out


def _login(c, settings, bot, result, configs):
    """(runtime, harness) of the login that ended a finished turn: the fallback's when the turn hopped (its usage names
    only the segments that spent tokens, so a hop refused at once is not in it), the check model's on a check, else
    what its usage or the bot's config names. An empty harness means the runtime's own CLI."""
    from .harnesses import resolve_harness, runtime_of

    if result.get("fallback"):
        return runtime_of(str(result["fallback"])), str(result["fallback"])
    if result.get("check"):
        return str(result["check"]), ""
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    if usage.get("runtime"):
        return str(usage["runtime"]), str(usage.get("harness") or "")
    if bot not in configs:
        row = BS.one(c, bot)
        configs[bot] = json.loads(row[0] or "{}") if row else {}
    return providers.bot_choice(c, settings, configs[bot])[0], resolve_harness(configs[bot])


def _computer_login(runtime, harness):
    """Whether a turn with no subscription profile ran on the computer's own sign-in. A harness whose key each bot
    holds (`api_keys = "bot"`) signs in with the bot's own Credential instead: one bot's quota is not the computer's."""
    from .harnesses import harness_caps

    return bool(runtime) and harness_caps(harness, runtime).get("api_keys") != "bot"


def out_of_quota_logins(c, settings=None, expired=False):
    """Each computer's default login (a turn with no subscription profile, on a harness the computer signs in rather
    than each bot's own key) whose latest turns in the last day, on one runtime, stopped on a usage limit LOGIN_LIMITS
    times or more with no turn there completing since, and whose provider gave no reset time or one still ahead. A turn
    that failed for another reason says nothing either way. `expired` keeps a login whose reset has passed too: Health
    keeps reporting it, no longer as a wait, until a turn there completes. [{runner_id, runtime, limits, since,
    resets_at, outlived}]"""
    now = H.now()
    seen, configs, out = {}, {}, []
    for r in c.execute(
        "SELECT bot_id,runner_id,state,finished_at,result FROM attempts WHERE finished_at>? "
        "AND state IN ('completed','failed','interrupted') AND result IS NOT NULL "
        "AND json_extract(result,'$.profile_used') IS NULL ORDER BY finished_at DESC",
        (H.shift(now, hours=-24),),
    ):
        result = json.loads(r["result"])
        runtime, harness = _login(c, settings, r["bot_id"], result, configs)
        if not _computer_login(runtime, harness):
            continue
        login = seen.setdefault(
            (r["runner_id"], runtime),
            {
                "runner_id": r["runner_id"],
                "runtime": runtime,
                "limits": 0,
                "since": "",
                "resets_at": None,
                "open": True,
                "hits": [],
            },
        )
        if not login["open"]:
            continue
        if result.get("limited") and (result.get("limit_source") or {}).get("kind") == login_holds.CAPACITY_KIND:
            continue  # the provider was busy: nothing of quota
        if result.get("limited") and r["state"] != "completed":
            if not login["limits"]:
                login["resets_at"] = result.get("limit_resets_at")  # the latest limit's reset is the one that counts
            login["limits"] += 1
            login["since"] = r["finished_at"]
            login["hits"].append((r["finished_at"], result.get("limit_resets_at")))
        elif r["state"] == "completed":
            login["open"] = False  # it worked after its last limit
    for login in seen.values():
        reset = H.parse_ts(login["resets_at"])  # a reset Tico cannot read counts as none
        reset = reset.replace(tzinfo=timezone.utc) if reset and not reset.tzinfo else reset
        if login["limits"] >= LOGIN_LIMITS and (expired or reset is None or reset > H.parse_ts(now)):
            out.append(
                {
                    **{k: login[k] for k in ("runner_id", "runtime", "limits", "since")},
                    "resets_at": reset.strftime("%Y-%m-%dT%H:%M:%SZ") if reset else None,
                    "outlived": _outlived(login["hits"]),
                }
            )
    return out


def _outlived(hits):
    """How many of a login's usage-limit stops came after an earlier stop's reset had passed: the limit outlived the
    time its provider gave, so waiting for the next reset is no plan. `hits`: (finished_at, resets_at), newest first."""
    earliest, count = None, 0
    for finished, resets in reversed(hits):
        at = H.parse_ts(finished)
        if earliest is not None and at is not None and at > earliest:
            count += 1
        reset = H.parse_ts(resets) if resets else None
        if reset is not None:
            reset = reset.replace(tzinfo=timezone.utc) if not reset.tzinfo else reset
            earliest = reset if earliest is None else min(earliest, reset)
    return count


def _login_checks(c, settings):
    from .store import readiness_document

    runners = {
        r["id"]: r
        for r in c.execute(
            "SELECT id,label,readiness,gateway_fallback FROM runners_with_state WHERE revoked_at IS NULL"
        )
    }
    labels = {rid: r["label"] for rid, r in runners.items()}
    record = providers.load(c, settings)
    now = H.now()
    out = []
    for x in out_of_quota_logins(c, settings, expired=True):
        label = labels.get(x["runner_id"])
        if not label:
            continue  # a removed computer runs nothing more
        login = models_preset.LOGIN_NAMES.get(x["runtime"])
        if (
            login
            and models_preset.fallback_row(record)
            and record.get("auto_fallback")
            and runners[x["runner_id"]]["gateway_fallback"]
            and models_preset.runs_gateway(readiness_document(runners[x["runner_id"]]["readiness"]))
        ):
            # Under the two Gateway choices, on a computer that falls back to it, the bots there finish on Tico
            # Gateway, last: one plain line.
            out.append(
                _finding(
                    f"default_login_limited:{x['runner_id']}:{x['runtime']}",
                    "default_login_limited",
                    SETUP,
                    f"{label}'s {login} login is used up",
                    f"{label}'s {login} login is used up. Agents are on Tico Gateway until it resets.",
                    f"Sign in another {login} login on {label} in Settings > Computers, or wait for it to reset.",
                )
                | _rest(x)
            )
            continue
        name = providers.RUNTIME_LABELS.get(x["runtime"], x["runtime"])
        reset = (
            "; the provider gave no reset time"
            if not x["resets_at"]
            else f"; the provider's reset on {day_time(x['resets_at'])} has passed"
            if x["resets_at"] <= now
            else f"; the provider says it resets on {day_time(x['resets_at'])}"
        )
        out.append(
            _finding(
                f"default_login_limited:{x['runner_id']}:{x['runtime']}",
                "default_login_limited",
                SETUP,
                f"{label}'s default {name} login is out of quota",
                f"{label}'s default {name} login is out of quota: {x['limits']} turns on it since "
                f"{day_time(x['since'])} stopped on a usage limit and none has completed "
                f"since{reset}. Agents on {label} "
                f"without a subscription that run on {name}, or fall back to it, will fail there.",
                f"Agent Ops: on {label}, sign the default {name} login in to an account with quota, or top up "
                "its plan or billing; or give the agents there a subscription with quota (Settings > "
                "Providers).",
            )
            | _rest(x)
        )
    return out


def _rest(login):
    """A usage-limit finding's wait, for the Health Monitor's resting rule (health_monitor.resting): the provider's
    reset, and how many stops outlived an earlier reset. None of it is stored or reported."""
    return {"until_at": login["resets_at"], "outlived": login["outlived"]} if login.get("resets_at") else {}


def _bot_wait(hits):
    """A bot's usage-limit stops (created_at, provider reset or None), newest first, as `_rest` reads a login: the
    newest stop's provider reset and how many stops outlived an earlier one."""
    return {"resets_at": hits[0][1] if hits else None, "outlived": _outlived(hits)}


def _check_hold_checks(c):
    """A check subtask whose queued turn has stopped on its model's usage limit on every try for CHECK_HELD_HOURS: the
    claim hands it out again after each reset (check_models.hold) and nothing else tells anyone. A turn on it that
    ends any other way, the turn completing, or the task leaving the board clears it. One finding per check task."""
    from . import check_models

    now = H.now()
    out = []
    limited = "(coalesce(json_extract(result,'$.limited'),0) AND state<>'completed')"
    for t in c.execute(
        "SELECT t.id,t.title,t.private,t.owner_id FROM registry_metadata r "
        "JOIN tasks t ON t.id=substr(r.key,15) WHERE r.key>='check-limited:' AND r.key<'check-limited;' "
        f"AND t.status IN ({','.join('?' * len(H.ACTIVE_STATUSES))}) AND t.owner_id LIKE 'bot:%'",
        H.ACTIVE_STATUSES,
    ).fetchall():
        bot = H.actor_id(t["owner_id"])
        check = check_models.of(c, t["id"], bot)
        if not check:
            continue
        # The limits on its queued jobs since the last turn on any of them that ended another way. One pool, not the
        # oldest job: the claim hands out a person's message before an older notice, and one turn takes several.
        queued = (
            "SELECT j.id FROM jobs j CROSS JOIN messages m JOIN conversations cv ON cv.id=m.conversation_id "
            f"WHERE j.bot_id=? AND j.state='queued' AND m.id=j.message_id AND {H.MESSAGE_TASK_SQL}=?"
        )
        since, tries = c.execute(
            f"WITH a AS (SELECT finished_at,{limited} AS hit FROM attempts WHERE job_id IN ({queued}) "
            "AND finished_at IS NOT NULL) SELECT min(finished_at),count(*) FROM a WHERE hit "
            "AND finished_at>coalesce((SELECT max(finished_at) FROM a WHERE NOT hit),'')",
            (bot, t["id"]),
        ).fetchone()
        if not tries or since > H.shift(now, hours=-CHECK_HELD_HOURS):
            continue
        hours = int((H.parse_ts(now) - H.parse_ts(since)).total_seconds() // 3600)
        row = H.bot(c, bot) or {}
        name = row.get("display_name") or row.get("slug") or bot
        model = providers.RUNTIME_LABELS.get(check["runtime"], check["runtime"]) + (
            f" ({check['model']})" if check.get("model") else ""
        )
        title = "a private task" if t["private"] else t["title"]
        out.append(
            _finding(
                "check_limited:" + t["id"],
                "check_limited",
                SETUP,
                f"{name}'s check on {model} is held by its usage limit",
                f"{name}'s check on {model} has been held by its usage limit for {hours} h (since "
                f"{day_time(since)}); {title}. Every turn on it since then ({tries}) "
                "stopped on the limit, and Tico retries it after every reset.",
                f"Agent Ops: wait for {model}'s limit to reset; or switch the check model: {name} declines "
                "this check and files it again on another model (tico task child --check-model); or drop "
                f"the check: {name} declines it. A declined check's queued turn is let go.",
            )
        )
    return out


def _brief_drops(lines):
    """Where the "lost" lines are whose next word on the stream, before another drop, is that it was back within
    BRIEF_DROP_S."""
    brief, open_drop = set(), None
    for i, line in enumerate(lines):
        if "event stream lost" in line.lower():
            open_drop = i
        elif open_drop is not None and (m := BACK.search(line)):
            if int(m.group(1)) <= BRIEF_DROP_S:
                brief.add(open_drop)
            open_drop = None
    return brief


def _server_starts(c):
    """When this server started, as epoch seconds: the flight recorder's start events, and this process."""
    from . import flight

    return flight.start_times(c) + [calendar.timegm(time.strptime(diagnostics.RING.started, "%Y-%m-%dT%H:%M:%SZ"))]


def _near_start(line, starts):
    """Whether a runner's error line was logged while the server was restarting. A line without a valid time is not."""
    m = STAMP.match(line)
    if not m:
        return False
    stamp = m.group(1)
    try:
        at = calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%S" if stamp.count(":") == 2 else "%Y-%m-%dT%H:%M"))
    except ValueError:  # a runner's line is its own text: a bad date must not stop the scan
        return False
    return any(start - RESTART_BEFORE <= at <= start + RESTART_AFTER for start in starts)


def _company_fallback(c, settings, declared, company):
    """Whether a bot that names no fallback of its own still has the company's (Settings > Computers, *Fall back
    when a plan runs out*): automatic fallback is on and lists a model on another runtime than the bot's. The runner
    picks from the same rows (runner-rs/src/fallback.rs default_choice); a bot that turned fallback off, or names a
    harness without a model, gets none."""
    own = declared.get("fallback")
    if isinstance(own, dict) and (own.get("off") or own.get("harness")):
        return False
    runtime = providers.bot_choice(c, settings, declared)[0]
    return any(row["runtime"] and row["model"] and row["runtime"] != runtime for row in company)


def _bot_checks(c, settings=None):
    from . import health
    from .harnesses import normalize_fallback

    out = []
    since = H.shift(H.now(), hours=-24)
    limited, hits = {}, {}
    for r in c.execute(
        "SELECT detail,created_at FROM events WHERE action='attempt.limited' AND created_at>? ORDER BY created_at DESC",
        (since,),
    ):
        detail = json.loads(r["detail"] or "{}")
        if (detail.get("source") or {}).get("kind") == login_holds.CAPACITY_KIND:
            continue  # a busy model for two minutes, not a spent subscription or spend limit
        if detail.get("bot"):
            limited[detail["bot"]] = limited.get(detail["bot"], 0) + 1
            # Only a provider's own reset is a wait with an end; Tico's own retry time is a guess.
            reset = detail.get("retry_after") if detail.get("provider_reset") else None
            hits.setdefault(detail["bot"], []).append((r["created_at"], reset))
    record = providers.load(c, settings)
    company = providers.default_fallbacks(record)
    for bot, n in sorted(limited.items()):
        label = (H.bot(c, bot) or {}).get("slug", bot)
        config = BS.one(c, bot)
        declared = json.loads(config["config"] or "{}") if config and config["config"] else {}
        # The Gateway row counts only where the bot's computer can run it (a Mac skips it: runner-rs/src/fallback.rs).
        computer = models_preset.computer_of(c, bot)
        here = models_preset.runnable_fallbacks(record, computer, company)
        if normalize_fallback(declared.get("fallback")) or _company_fallback(c, settings, declared, here):
            continue
        login = models_preset.LOGIN_NAMES.get(providers.bot_choice(c, settings, declared)[0])
        if (
            login
            and models_preset.fallback_row(record)
            and record.get("auto_fallback")
            and not models_preset.runs_gateway(computer)
        ):
            out.append(
                _finding(
                    "limited_no_fallback:" + bot,
                    "limited_no_fallback",
                    SETUP,
                    f"{label} stopped: its {login} login is used up",
                    f"{label} stopped: its {login} login is used up, and no computer here can run Tico "
                    f"Gateway work. {counted(n, 'turn')} stopped in the last 24 hours.",
                    f"Sign in another {login} login, or add a Docker runner.",
                )
                | _rest(_bot_wait(hits[bot]))
            )
        else:
            out.append(
                _finding(
                    "limited_no_fallback:" + bot,
                    "limited_no_fallback",
                    SETUP,
                    f"{label} stopped on a usage limit and has no fallback model",
                    f"{counted(n, 'turn')} of {label} stopped on a subscription or spend limit in the last 24 hours, "
                    "and the agent has no fallback model to finish them on.",
                    f"Agent Ops: give {label} a fallback model on another provider (Fallback, "
                    "in its Settings), or raise its limit if the team chose one.",
                )
                | _rest(_bot_wait(hits[bot]))
            )
    for slug, name, count, what, oldest in health.unfinished_setup(c):
        out.append(
            _finding(
                "stuck_setup:" + slug,
                "stuck_setup",
                SETUP,
                f"{name} has been stuck in setup since {day_time(oldest)}",
                f"{name} is still in setup and holds {counted(count, what)}, the oldest from {day_time(oldest)}.",
                f"Agent Ops: finish {name}'s setup with the person it serves, or pause it so its work is not held.",
            )
        )
    online_ids = {r["id"] for r in runner_online.online_rows(c)}
    for row in health.refused_queues(c, settings):
        out.append(
            _finding(
                'queue_refused:' + row['bot'],
                'queue_refused',
                SETUP,
                f"{row['name']}'s oldest queued job has been refused for over 12 hours",
                f"Queued since {day_time(row['oldest'])}; refusal reason: {row['reason']}.",
                'Agent Ops: inspect the refusal in Health and resolve its execution gate.',
            )
        )
    for row in health._waiting(c, online_ids, settings)[2]:
        # Only work the claim has no reason to hold (execution.bot_refusal) is a Tico bug; a held bot's row on Health
        # names its reason instead.
        if row["reason"] == "slow":
            out.append(
                _finding(
                    "queue_idle:" + row["bot"],
                    "queue_idle",
                    BUG,
                    f"{row['name']}'s work is queued but no turn starts",
                    f"{counted(row['queued'], 'job')} for {row['name']} queued since {day_time(row['oldest'])} on "
                    f"{row['computer']}, which is online, not full and not limited. The claim's own checks "
                    "(draining, worktree maintenance, a lapsed lease still running, interrupted work, usage "
                    "limit, readiness, sign-in, subscription profile, check model, lane) hold none of it.",
                    BUG_FIX["queue_idle"],
                )
            )
    from .worktrees import current_error, finished_and_retired, statuses

    failing = {}  # one finding per bot and error, naming every task it holds (spec #7027 AC-5)
    for r in statuses(
        c,
        c.execute(
            "SELECT t.owner_id,t.status AS task_status,t.number AS task_number,l.* FROM task_links l "
            "JOIN tasks t ON t.id=l.task_id WHERE l.kind='worktree' AND l.state<>'removed'"
        ),
    ):
        if finished_and_retired(r):
            continue
        detail = json.loads(r["detail"] or "{}")
        error = current_error(r["state"], detail)
        if error:
            bot = H.actor_id(r["owner_id"])
            digest = hashlib.sha256(error.encode()).hexdigest()[:8]
            seen = failing.setdefault(f"worktree_error:{bot}:{digest}", (bot, error, r, detail, []))
            seen[4].append(f"#{r['task_number']}" if r["task_number"] else r["task_id"])
    for key, (bot, error, r, detail, tasks) in failing.items():
        label = (H.bot(c, bot) or {}).get("slug", bot)
        which = f"task{'s' if len(tasks) > 1 else ''} {', '.join(tasks[:20])}"
        out.append(
            _finding(
                key,
                "worktree_error",
                SETUP,
                f"A task worktree of {label} failed",
                f"{label}, {which}: {error[:400]}",
                (
                    f"Run `tico task worktree add {r['repo']} --task {r['task_id']}` on the owner's current computer. "
                    "Unpushed work stayed on the retired computer."
                    if r['state'] == 'retired'
                    else f"{label} was archived and this computer could not save {which} to GitHub, so it keeps the "
                    "checkout. Fix the error above (repository access, network, disk); the computer tries again by itself."
                    if detail.get('left_behind') == 'archived'
                    else f"{label} was moved to another computer and this one could not save {which} to GitHub, so "
                    "it keeps the checkout and the task's turn waits. Fix the error above (repository access, network, "
                    "disk); the computer tries again by itself."
                    if detail.get('left_behind')
                    else "Agent Ops: save any unique work in that worktree on a branch, then remove its link so "
                    "the computer can make it again (docs/worktrees.md)."
                ),
            )
        )
    out.extend(_stop_checks(c))
    out.extend(_session_checks(c))
    out.extend(_profile_checks(c))
    return out


def _profile_checks(c):
    """Profiles that do not fit the work a bot has (backend/profiles.py mismatches): one finding per bot."""
    from . import profiles

    say = {
        "reviewer_holds_tasks": (
            lambda name, n: (
                f"{name} is a Reviewer but owns {n} open task{'s' if n != 1 else ''} that {'are' if n != 1 else 'is'} not review or QA requests",
                "A Reviewer takes review and QA requests only and does not pull other open tasks by itself, so "
                "these wait for a person to start them.",
                f"Agent Ops: give those tasks to an agent that does the work, or change {name}'s profile to Doer.",
            )
        ),
        "responder_has_tasks": (
            lambda name, n: (
                f"{name} is a Responder but has {n} open task{'s' if n != 1 else ''}",
                "A Responder wakes for people in chat only and never starts a task, so these sit untouched.",
                f"Agent Ops: give those tasks to an agent that does the work, or change {name}'s profile to Doer.",
            )
        ),
        "doer_idle": (
            lambda name, n: (
                f"{name} did nothing in all {n} of its runs this week",
                f"Every run {name} had in the last week ended without writing anything to Tico.",
                f"Agent Ops: ask {name}'s owner what it should be doing; a Responder, Monitor or Lead profile may fit better.",
            )
        ),
    }
    out = []
    for kind, bot, count in profiles.mismatches(c):
        row = H.bot(c, bot) or {}
        name = row.get("display_name") or row.get("slug") or bot
        title, detail, fix = say[kind](name, count)
        out.append(_finding(f"{kind}:{bot}", kind, SETUP, title, detail, fix))
    return out


def _stop_checks(c):
    """A bot Tico stopped for failed runs or for running away (backend/bot_stops.py): one finding per bot until it is
    released. The signature carries the error class or the window, never the bot."""
    from . import bot_stops, run_failures, turn_budgets

    out = []
    words = run_failures.CLASS_WORDS
    for hold in run_failures.held(c):
        bot, kind, details = (
            hold["holdable_id"],
            hold["details"].get("error_class") or run_failures.OTHER,
            hold["details"],
        )
        row = H.bot(c, bot) or {}
        name = row.get("display_name") or row.get("slug") or bot
        out.append(
            _finding(
                f"run_hold:{bot}",
                "run_hold",
                SETUP,
                f"{name} was stopped after {hold['streak']} failed runs in a row",
                f"{name}'s last {hold['streak']} runs each failed within a minute of starting, with "
                f"{words.get(kind, words[run_failures.OTHER])}. Held "
                f"since {day_time(details.get('held_at'))}. Last error: {details.get('error') or 'none reported'}.",
                f"Agent Ops: read {name}'s last runs, fix the cause, then release it (tico bot release {row.get('slug', bot)}). "
                "Tico also tries one run on its own at growing intervals and releases it when one completes. "
                "Its queued work is kept.",
                subject=kind,
                severity=BAD,
            )
        )
    for hold in turn_budgets.held(c):
        bot = hold["bot"]
        row = H.bot(c, bot) or {}
        name = row.get("display_name") or row.get("slug") or bot
        out.append(
            _finding(
                f"turn_budget:{bot}",
                "turn_budget",
                SETUP,
                f"{name} was stopped: {hold['runs']} runs in the last {hold['window']}",
                f"{name} started {hold['runs']} runs in the last {hold['window']}, over its budget of "
                f"{hold['budget']}. Held since {day_time(hold['held_at'])}. This looks like a runaway "
                "loop, not normal work.",
                f"Agent Ops: read {name}'s last runs for what keeps waking it, then release it "
                f"(tico bot release {row.get('slug', bot)}) or raise its budget (tico bot budget {row.get('slug', bot)} --{hold['window']} N).",
                subject=hold["window"],
                severity=BAD,
            )
        )
    claims, checks = bot_stops.claim_holds(c)
    for hold in claims:
        bot = hold["bot_id"]
        row = H.bot(c, bot) or {}
        name = row.get("display_name") or row.get("slug") or bot
        out.append(
            _finding(
                f"claim_failed:{bot}",
                "claim_failed",
                SETUP,
                f"Tico could not start {hold['jobs']} queued run{'s' if hold['jobs'] != 1 else ''} for {name}",
                f"{name} has {hold['jobs']} queued run{'s' if hold['jobs'] != 1 else ''} held, "
                f"held since {day_time(hold['since'])}: an error happened while Tico prepared each "
                "one to start. "
                "Each waits, then Tico tries it again on its own; the wait doubles with each failed try, "
                "up to an hour. The server log has the traceback.",
                f"Agent Ops: read the server log for the traceback and fix its cause. To retry the held runs "
                f"now, release {name} (tico bot release {row.get('slug', bot)}); one that fails again is held with a longer "
                "wait.",
                severity=BAD,
            )
        )
    for failure in checks:
        bot, error = failure["bot"], failure["error"]
        row = H.bot(c, bot) or {}
        name = row.get("display_name") or row.get("slug") or bot
        out.append(
            _finding(
                f"claim_check:{bot}",
                "claim_check",
                SETUP,
                f"{name}'s claim check is failing: {error}",
                f"Tico could not check {name}'s queued runs for a claim: the check raised {error} on "
                f"{day_time(failure['failed_at'])}. The claim passes {name} over, so its runs wait "
                "while the other agents' runs are unaffected. The server log has the traceback.",
                f"Fix the cause in the server log. This finding clears when one of {name}'s runs starts.",
                subject=error,
                severity=BAD,
            )
        )
    return out


NEW_SESSIONS = 2  # new sessions in a day, for a lost or failed old one, above which a bot is a finding


def _session_checks(c):
    """A bot whose old session keeps being lost (backend/run_triggers.py SESSION_LOST): more than NEW_SESSIONS runs in
    the last 24 h started a new one because the old was not found, would not resume or compact, was interrupted, or was
    too large to send even after compacting. A first run, a person's Clear and a topic change do not count. One grouped
    read of the last day's runs (`attempts.created_at` is indexed)."""
    from .run_triggers import SESSION_LOST

    since = H.shift(H.now(), hours=-24)
    marks = ",".join("?" * len(SESSION_LOST))
    out = []
    for r in c.execute(
        f"SELECT bot_id AS bot, count(*) AS n, group_concat(DISTINCT session_why) AS why FROM attempts "
        f"WHERE created_at>=? AND session_kind='new' AND session_why IN ({marks}) "
        f"GROUP BY bot_id HAVING count(*)>? ORDER BY n DESC, bot",
        (since, *SESSION_LOST, NEW_SESSIONS),
    ):
        bot = r["bot"]
        row = H.bot(c, bot) or {}
        name = row.get("display_name") or row.get("slug") or bot
        out.append(
            _finding(
                f"new_sessions:{bot}",
                "new_sessions",
                SETUP,
                f"{name} keeps losing its session: {r['n']} new ones in a day",
                f"{name} started {r['n']} new sessions in the last 24 hours because its old one could not be "
                f"continued ({r['why']}), so each run began without the last one's context.",
                f"Agent Ops: read {name}'s last runs for why its session is lost (the computer it runs on may have "
                "changed, its session files may be cleared, or its runs may be cut short).",
            )
        )
    return out


def _server_checks(c):
    from . import flight
    from .health import runner_route_latency

    latency = runner_route_latency(c)
    out = (
        [
            _finding(
                "runner_route_latency",
                "runner_route_latency",
                BUG,
                "Runner requests are waiting too long",
                latency["summary"],
                "Inspect the flight recorder's route wait/work times and write-lock holders; shorten the longest transactions.",
            )
        ]
        if latency
        else []
    )
    seen = flight.view(c, minutes=60, sections=("requests", "process", "sql"))
    if seen.get("flight_db") == "unreadable":
        # Not "no finding": the checks below read nothing. A missing file is a new server's or a recorder turned off.
        return out + [
            _finding(
                "flight_recorder",
                "flight_recorder",
                BUG,
                "The server's performance recording cannot be read",
                "The flight recorder file beside the server's database is there but cannot be read, so the idle-CPU "
                "check and the release speed comparison measure nothing until it is replaced.",
                BUG_FIX["flight_recorder"],
            )
        ]
    cpu, requests = (seen.get("process") or {}).get("cpu_avg"), (seen.get("requests") or {}).get("n") or 0
    if cpu is None or cpu < SERVER_CPU or requests >= QUIET_REQUESTS:
        return out
    top = [q["sql"][:120] for q in (seen.get("sql") or {}).get("queries", [])[:3]]
    return out + [
        _finding(
            "server_cpu",
            "server_cpu",
            BUG,
            f"The server used {cpu:g}% CPU for an hour while idle",
            f"Average CPU {cpu:g}% over the last hour with {requests} requests. Busiest SQL: "
            + ("; ".join(top) or "none recorded")
            + ".",
            BUG_FIX["server_cpu"],
        )
    ]


def _org_rule_checks(c, settings):
    """Rule checks that keep going unchecked (backend/org_rule_check.py): the rules are not being enforced."""
    from .org_rule_check import health_findings

    return [
        _finding(f["key"], f["check_id"], SETUP, f["title"], f["detail"], f["fix"])
        for f in health_findings(c, settings)
    ]


def _failed_step_id(saved_state):
    """Allowlisted step id from the newest failed run's saved state, never error text or payloads."""
    try:
        steps = (json.loads(saved_state or "{}") or {}).get("steps") or []
    except (TypeError, ValueError):
        return ""
    for step in reversed(steps):
        if isinstance(step, dict) and step.get("status") == "failed":
            sid = str(step.get("id") or "")
            if re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", sid):
                return sid
    return ""


def _automation_checks(c):
    """Enabled automations whose last AUTOMATION_FAILS terminal runs on the current version all failed."""
    from . import cloud_access

    if cloud_access.routines_paused(c):
        return []
    rows = c.execute(
        "SELECT id, name, owner_id, version, updated_at FROM automations "
        "WHERE deleted_at IS NULL AND enabled=1 ORDER BY id"
    ).fetchall()
    out = []
    for row in rows:
        aid = row["id"]
        if c.execute(
            "SELECT 1 FROM holds WHERE kind='runaway' AND holdable_type='automation' "
            "AND holdable_id=? AND coalesce(bot_id,'')='' AND released_at IS NULL LIMIT 1",
            (aid,),
        ).fetchone():
            continue
        runs = c.execute(
            "SELECT status, saved_state FROM automation_runs "
            "WHERE automation_id=? AND version=? AND started_at>=? AND status IN ('ok', 'failed') "
            "ORDER BY started_at DESC, rowid DESC LIMIT ?",
            (aid, row["version"], row["updated_at"], AUTOMATION_FAILS),
        ).fetchall()
        if len(runs) < AUTOMATION_FAILS or any(r["status"] != "failed" for r in runs):
            continue
        step = _failed_step_id(runs[0]["saved_state"])
        at_step = f" at step {step}" if step else ""
        out.append(
            _finding(
                f"automation_failing:{aid}",
                "automation_failing",
                SETUP,
                f"Automation {row['name']} keeps failing",
                f"Automation {aid} ({row['name']}, owner {row['owner_id']}, v{row['version']}) "
                f"failed on its last {AUTOMATION_FAILS} runs{at_step}.",
                "Open Automations, inspect the failed runs, and fix or disable the automation.",
            )
        )
    return out


def findings(c, settings, stuck=None):
    """Everything wrong right now, each once by key. `stuck`: the Health pass's runner_versions.stuck, else read here."""
    out = {}
    for part in (
        _runner_checks(c, settings, stuck),
        _login_checks(c, settings),
        _check_hold_checks(c),
        _bot_checks(c, settings),
        _server_checks(c),
        _org_rule_checks(c, settings),
        _automation_checks(c),
    ):
        for item in part:
            out.setdefault(item["key"], item)
    return list(out.values())


# ---------------------------------------------------------------------------------------------------- the runner's idle load
IDLE_MAX = 50  # busy names one computer's hourly sample lists; the runner keeps the busiest
IDLE_STALE_HOURS = 2  # a busy name not sampled this long clears: its runner stopped sampling


class IdleEntry(Contract):
    """One name busy in two hourly samples in a row on a computer (runner-rs idle sampler): a name and two numbers."""

    name: str = Field(pattern=r"^(process|container):[A-Za-z0-9._-]{1,40}$")
    cpu: float = Field(ge=0, le=100000)
    mb: float = Field(ge=0, le=10000000)


class IdleLoad(Contract):
    """A computer's hourly busy list. An empty list is how the runner says nothing is busy (it clears earlier names)."""

    sampled_at: str = Field(max_length=40)
    busy: list[IdleEntry] = Field(default_factory=list, max_length=IDLE_MAX)


def record_idle(c, runner_id, body):
    """Records one computer's hourly busy list. Each name in it is a local finding for that computer, seen now; a name
    the list no longer has clears. Returns the keys busy now. An old runner never sends this, so nothing is recorded."""
    now, busy = H.now(), {}
    for entry in body.busy:
        what, name = entry.name.split(":", 1)
        key = f"local_busy:{runner_id}:{entry.name}"
        item = _finding(
            key,
            "local_busy",
            BUG,
            f"{what.capitalize()} {name} is busy while idle",
            f"{what.capitalize()} {name} used {entry.cpu:.0f}% CPU and {entry.mb:.0f} MB of memory in two hourly "
            "checks in a row on a computer running Tico.",
            BUG_FIX["local_busy"],
            subject=public_process(entry.name),
        )
        busy[key] = item
        c.execute(
            "INSERT INTO health_findings(key,signature,check_id,kind,title,detail,fix,first_seen_at,last_seen_at,"
            "present,occurrences,severity,pending) VALUES(?,?,?,?,?,?,?,?,?,1,1,?,0) ON CONFLICT(key) DO UPDATE SET "
            "title=excluded.title,detail=excluded.detail,last_seen_at=excluded.last_seen_at,present=1,pending=0",
            (
                key,
                item["signature"],
                item["check_id"],
                item["kind"],
                item["title"],
                item["detail"],
                item["fix"],
                now,
                now,
                item["severity"],
            ),
        )
    # This computer's rows only: the keys between "local_busy:<runner>:" and the same prefix with ";" (the next character).
    for row in c.execute(
        "SELECT key FROM health_findings WHERE present=1 AND check_id='local_busy' AND key>=? AND key<?",
        (f"local_busy:{runner_id}:", f"local_busy:{runner_id};"),
    ).fetchall():
        if row["key"] not in busy:
            c.execute("UPDATE health_findings SET present=0, pending=0 WHERE key=?", (row["key"],))
    return sorted(busy)


# ---------------------------------------------------------------------------------------------------- reporting
def _where(c, row):
    """`bot-N on runner-M` for a queue_idle finding: the labels of the diagnostics bundle sent with it
    (diagnostics.bot_label, runner_label), so the Tico team can find the bot and computer in it without their names."""
    if row["check_id"] != "queue_idle":
        return ""
    bot_id = row["key"].split(":", 1)[1]
    bot = diagnostics.bot_label(c, bot_id)
    place = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot_id,)).fetchone()
    computer = diagnostics.runner_label(c, place["runner_id"]) if place else None
    return f"{bot} on {computer}" if bot and computer else bot or ""


def report_message(c, row):
    """The ticket text, written here from the check alone: no finding text (it names bots and computers), task, message
    or person's words go in it."""
    from . import releases

    seen = c.execute(
        "SELECT count(*) n, sum(occurrences) times FROM health_findings WHERE signature=?", (row["signature"],)
    ).fetchone()
    process = public_process(row["key"].split(":", 2)[2]) if row["check_id"] == "local_busy" else ""
    where = _where(c, row)
    return (
        f"[Health Monitor] {row['check_id']}: {MEANING.get(row['check_id'], row['check_id'])}\n\n"
        + (f"Process: {process}\n" if process else "")
        + (f"Where: {where}\n" if where else "")
        + f"Signature: {row['signature']}\nKind: {row['kind']}\nTico: {releases.version()}\n"
        f"First seen: {day_time(row['first_seen_at'])}; seen {counted(seen['times'] or 1, 'time')} in {counted(seen['n'], 'place')}.\n\n"
        "What it means: "
        + BUG_FIX.get(row["check_id"], "Tico bug.")
        + "\n\nThe redacted diagnostics bundle is attached."
    )


def report(c_factory, support, auth, settings, who, key):
    """File the finding `key` as a Tico bug: a ticket, a message on its ticket, or an OK asked of the owner. `c_factory` is the
    store; HQ is called outside any transaction."""
    from . import task_asks

    store = c_factory
    if H.is_bot(who.actor) and support.from_source():
        # Reports from a source copy require a person unless it names an HQ URL.
        raise Problem(
            support.SOURCE_COPY, "A copy run from source sends no automatic report; set TICO_HQ_URL to send them.", 409
        )
    with store.read() as c:
        row = c.execute(
            "SELECT * FROM health_findings WHERE key=? OR signature=? ORDER BY present DESC LIMIT 1", (key, key)
        ).fetchone()
        if not row:
            raise Problem("not_found", "No such finding", 404)
        row = dict(row)
        if row["kind"] != BUG:
            # A setup finding is this install's to fix (Agent Ops), and its text names local bots and computers: it never
            # goes to HQ, not even as an approval a person could send.
            raise Problem(
                "not_a_tico_bug", "Only a Tico bug is reported to Tico support; Agent Ops fixes a setup finding.", 409
            )
        filed = c.execute("SELECT * FROM health_reports WHERE signature=?", (row["signature"],)).fetchone()
        filed = dict(filed) if filed else None
        cleared = None
        allowed = team_rules.load(c)[RULE]
        owner = auth.owner_identity(c)
        message = report_message(c, row)
        if filed and not filed["ticket_id"] and filed["approval_id"]:
            # `approval_id` holds the OK the owner was asked for (backend/task_asks.py: its requirement id).
            done = c.execute(
                "SELECT id FROM support_tickets WHERE request_key=?", ("approval:" + filed["approval_id"],)
            ).fetchone()
            if done:
                filed["ticket_id"] = done["id"]
            elif task_asks.standing(c, filed["approval_id"]) in ("sent_back", "withdrawn"):
                cleared = filed["approval_id"]  # sent back or withdrawn: the signature can be reported again
    if cleared:
        with store.transaction() as c:
            c.execute(
                "DELETE FROM health_reports WHERE signature=? AND approval_id=? AND ticket_id IS NULL",
                (row["signature"], cleared),
            )
        filed = None
    if filed and filed["ticket_id"]:
        if row["occurrences"] <= filed["reported_occurrences"]:
            return {"signature": row["signature"], "ticket": filed["ticket_id"], "again": True}
        # HQ hears it with the ticket's own secret, whoever filed it: the owner, or the person who approved it
        # (Support.file_approved). The person's chat does not list such a ticket (support.OWN): this line is the team's.
        with store.read() as c:
            kept_ticket = c.execute("SELECT * FROM support_tickets WHERE id=?", (filed["ticket_id"],)).fetchone()
        if kept_ticket:
            support.note(
                kept_ticket,
                f"[Health Monitor] Seen again ({row['occurrences']} times), last on "
                f"{day_time(row['last_seen_at'])}. Signature {row['signature']}.",
            )
        with store.transaction() as c:
            c.execute(
                "UPDATE health_reports SET reported_occurrences=?, reported_at=? WHERE signature=?",
                (row["occurrences"], H.now(), row["signature"]),
            )
            H.event(c, who.actor, "health_monitor.reported_again", row["signature"], {"ticket": filed["ticket_id"]})
        return {"signature": row["signature"], "ticket": filed["ticket_id"], "comment": True}
    if filed and filed["approval_id"]:
        return {"signature": row["signature"], "approval": filed["approval_id"], "again": True}
    if not allowed:
        # The owner reads the report first: an OK bound to exactly this message (support.ask_report), on a task.
        text = message.strip()
        payload = {
            "message": text,
            "content_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "include_ids": True,
        }
        now = H.now()
        with store.transaction() as c:
            asked = support.ask_report(c, who.actor, payload, person=owner.actor)
            approval_id = asked["requirement_id"]
            c.execute(
                "INSERT INTO health_reports(signature,approval_id,created_at,reported_occurrences,reported_at) "
                "VALUES(?,?,?,?,?)",
                (row["signature"], approval_id, now, row["occurrences"], now),
            )
        return {"signature": row["signature"], "approval": approval_id}
    # A new ticket takes the `health.report` limit, the one cap on new Health tickets; a person's own report always
    # passes and still counts. A ticket that is not sent gives its room back.
    action_id = f"health.report:{row['signature']}:{H.new_id()}"
    with store.transaction() as c:
        taken = limits.take(c, action_id, {REPORT_SCOPE: REPORT_LIMIT}, person=H.is_human(who.actor))
    if isinstance(taken, limits.Limited):
        raise Problem(
            "support_busy", f"The Health Monitor's new reports for the day are used up: room at {taken.until}.", 429
        )
    from . import rule_links

    try:
        bundle = diagnostics.build(store, settings, auth, owner, support.census)
        attachment = support.previews.keep(owner.actor, bundle)
        ticket = support.file(
            owner,
            support.ticket(message=message, include_ids=True, diagnostics=attachment),
            "health:" + row["signature"],
            source="health_monitor",
            asker=rule_links.agent_of(
                store, who
            ),  # Agent Ops's own report: checked on the support link at its delivery
        )
    except BaseException:
        with store.transaction() as c:
            limits.release_action(c, action_id)
        raise
    now = H.now()
    with store.transaction() as c:
        c.execute(
            "INSERT INTO health_reports(signature,ticket_id,created_at,reported_occurrences,reported_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(signature) DO UPDATE SET ticket_id=excluded.ticket_id, reported_at=excluded.reported_at",
            (row["signature"], ticket["id"], now, row["occurrences"], now),
        )
        H.event(c, who.actor, "health_monitor.reported", row["signature"], {"ticket": ticket["id"]})
    return {"signature": row["signature"], "ticket": ticket["id"]}


def file_reports(store, auth, settings, support, signatures):
    """HQ calls for the Tico bugs the step found, outside any transaction, as Agent Ops: the OKs it asks are Agent Ops's. The
    same report path as the route (`report`): a ticket once, a comment when it comes back worse, an OK asked of the owner
    when the team rule is off, and new tickets within the `health.report` limit (the rest wait for the next run). First the reports a person
    approved since the last run are sent (`_send_approved`). With support off (TICO_SUPPORT, a demo or a rehearsal copy)
    nothing leaves for HQ and nothing is asked. A copy run from source (support.from_source) sends nothing either, and
    says so in a `health_monitor.not_reported` event. Returns {signature: answer}."""
    if support is None:
        return {}
    try:
        support.require_on(settings)
    except Problem:
        return {signature: {"signature": signature, "deferred": "support_off"} for signature in signatures}
    if support.from_source():
        if signatures:
            log.info("Health reports not sent: this copy runs from source and sets no TICO_HQ_URL")
            with store.transaction() as c:
                H.event(
                    c,
                    "bot:" + AGENT_OPS,
                    "health_monitor.not_reported",
                    support.SOURCE_COPY,
                    {"reason": support.SOURCE_COPY, "signatures": list(signatures)[:20]},
                )
        return {signature: {"signature": signature, "deferred": support.SOURCE_COPY} for signature in signatures}
    answers = _send_approved(store, support)
    for signature in signatures:
        if signature in answers:
            continue
        try:
            answers[signature] = report(
                store, support, auth, settings, SimpleNamespace(actor="bot:" + AGENT_OPS), signature
            )
        except Problem as exc:
            answers[signature] = {"signature": signature, "deferred": exc.code if hasattr(exc, "code") else str(exc)}
    return answers


def _send_approved(store, support):
    """Deliver the reports a person's click claimed (support.claimed: the click used the OK and so queued the report;
    nothing here ever claims one). Each goes as whoever asked (support.file_approved, which rechecks the giver's
    authority before the first send), under the Idempotency-Key of its OK, so a failed or over-cap send goes again and
    HQ answers a retry with the first ticket. A Health Monitor report takes its room on `health.report` in
    file_approved itself (`reserve_report`), so it waits (`support_busy`) when the day has none however it is sent. It
    keeps its ticket and current occurrence baseline on its health report. Returns {signature or OK id: answer}."""
    from . import task_asks

    with store.read() as c:
        reports, unrecorded = {}, []
        for r in c.execute(
            "SELECT signature, approval_id, ticket_id FROM health_reports WHERE approval_id IS NOT NULL"
        ):
            reports[r["approval_id"]] = r["signature"]
            if r["ticket_id"] is None:
                unrecorded.append(r["approval_id"])
        waiting = support.claimed(c)
        queued = {row["requirement_id"] for row in waiting}
        # A Health Monitor report whose ticket was kept but not yet recorded on it (a crash in between): file_approved
        # answers with the kept ticket, and it is recorded below.
        for rid in unrecorded:
            kept = c.execute("SELECT 1 FROM support_tickets WHERE request_key=?", ("approval:" + rid,)).fetchone()
            if rid not in queued and kept and task_asks.standing(c, rid) == task_asks.USED:
                waiting.append({"requirement_id": rid, "asked_by_id": (task_asks.grant(c, rid) or {})["asked_by_id"]})
    sent = {}
    for row in waiting:
        rid = row["requirement_id"]
        name = reports.get(rid) or rid
        try:
            answer = support.file_approved(SimpleNamespace(actor=row["asked_by_id"]), rid)
        except Exception as exc:  # noqa: BLE001 - a report that cannot be sent waits for the next run
            log.warning("Report %s could not be sent yet", name, exc_info=True)
            sent[name] = {"signature": name, "deferred": getattr(exc, "code", None) or type(exc).__name__}
            continue
        ticket = answer["ticket"]["id"]
        with store.transaction() as c:
            if rid in reports:
                c.execute(
                    "UPDATE health_reports SET ticket_id=?, reported_at=?, reported_occurrences="
                    "(SELECT coalesce(max(occurrences),0) FROM health_findings WHERE signature=?) "
                    "WHERE signature=? AND approval_id=?",
                    (ticket, H.now(), name, name, rid),
                )
                H.event(c, row["asked_by_id"], "health_monitor.reported", name, {"ticket": ticket})
        sent[name] = {"signature": name, "ticket": ticket, "approval": rid}
    return sent


def report_action(rid):
    """The `health.report` action id of an OK'd Health report: one per OK, so a retry is never charged twice."""
    return f"health.report:approval:{rid}"


def reserve_report(c, rid):
    """In the caller's write transaction, right before an OK'd Health report is sent (support.file_approved, whoever
    sends it): its room on `health.report` under its OK's own action id. A room taken more than a day ago is taken
    again, so an old reservation never passes a full day. Returns None when admitted, else the Limited answer."""
    at = limits.clock_ms()
    action_id = report_action(rid)
    c.execute("DELETE FROM limit_hits WHERE action_id=? AND at<=?", (action_id, at - limits.WINDOWS["day"] * 1000))
    taken = limits.take(c, action_id, {REPORT_SCOPE: REPORT_LIMIT}, now_ms=at)
    return taken if isinstance(taken, limits.Limited) else None


def release_report(c, rid):
    """A reserved Health report that was not sent gives its room back."""
    limits.release_action(c, report_action(rid))


def check(store, auth, settings, support=None):
    """An explicit diagnostic pass through Check health, with reports filed outside its write transaction.
    Scheduled checks run only through Maintenance. A rehearsal or demo copy checks nothing."""
    from .maintenance_steps import check_health

    if settings.rehearsal or settings.demo:
        return {"status": "skipped", "reason": "rehearsal or demo copy"}
    result = check_health.run_once(store, auth, settings)
    support = support or getattr(store, "report_support", None)  # support.py sets it on the app's store
    file_reports(store, auth, settings, support, result["details"].get("reports_due", []))
    return result


# ---------------------------------------------------------------------------------------------------- the routes
def findings_view(c):
    """Open findings, for the Health page (Settings > Status > Health): a finding waiting on its confirmation run is not listed."""
    from . import health_monitor
    from .maintenance_steps import check_health

    rows = [
        dict(r)
        for r in c.execute(
            "SELECT f.key,f.signature,f.check_id,f.kind,f.title,f.detail,f.fix,f.severity,f.first_seen_at,f.last_seen_at,"
            "f.occurrences,r.ticket_id,r.approval_id FROM health_findings f LEFT JOIN health_reports r ON r.signature=f.signature "
            "WHERE f.present=1 AND f.pending=0 ORDER BY f.last_seen_at DESC LIMIT 50"
        )
    ]
    for row in rows:
        row["tag"] = health_monitor.tag_of(row["check_id"])
        row["task_id"] = check_health.task_of(c, row["signature"])
    agent_ops = (H.bot(c, AGENT_OPS) or {}).get("state") == "active"
    return {"findings": rows, "botops": agent_ops, "reports_without_asking": team_rules.load(c)[RULE]}


router = api_routing.router()


@router.get(
    "/api/v2/health/findings",
    **api_v2(
        "Health",
        "getHealthFindings",
        "What Check health found on this install: each open problem with its count, last seen time and Tico-bug report, plus `botops` (whether Agent Ops is there to take findings) and reports_without_asking (the team rule)",
    ),
)
def health_findings(request: Request, deps: Injected):
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    from . import views

    if not (auth.bot_admin(who) or views.ops_health_reader(who)):
        raise Problem("forbidden", "Owners, admins, Agent Ops and Health Monitor read the health findings", 403)
    with store.read() as c:
        return findings_view(c)


@router.post(
    "/api/v2/health/findings/{key}/report",
    **api_v2(
        "Health",
        "reportHealthFinding",
        "Owners, admins, Agent Ops and Health Monitor can report a finding (key or signature) as a Tico bug: one ticket per problem with the redacted diagnostics, a message on it when it comes back, or a support approval when the team rule is off",
    ),
)
def report_finding(request: Request, key: str, body: M.Empty, deps: Injected):
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    who = request.state.identity
    from . import views

    if not (auth.bot_admin(who) or views.ops_health_reader(who)):
        raise Problem("forbidden", "Owners, admins, Agent Ops and Health Monitor can report a finding", 403)
    support = getattr(request.app.state, "support", None)
    if support is None:
        raise Problem("support_off", "Contact support is not available here.", 409)
    support.require_on(settings)
    return report(store, support, auth, settings, who, key)


@router.post("/api/v2/runners/idle-load")
def idle_load(request: Request, body: IdleLoad, deps: Injected):
    """The runner's hourly busy list (runner-rs idle sampler). Optional: an old server has no such route, and an old
    runner never calls it. Off the heartbeat path, so a failed post never holds a heartbeat or a claim."""
    mutate = deps.mutate
    who = request.state.identity
    if who.role != "runner" or not getattr(who, "runner_id", None):
        raise Problem("forbidden", "Only a computer running Tico reports its busy processes", 403)
    return mutate(request, body, lambda c: {"busy": record_idle(c, who.runner_id, body)})
