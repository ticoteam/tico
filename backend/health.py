"""The Health page: what needs attention right now, computed from real state on every read.

Nothing here is stored but one note the owner still has to read (backend/access.py). A check is `ok`, `warn`, `bad`, `info` or `unknown`; `unknown` means the thing
that would tell us is not reporting, which is not the same as fine, and `info` is an optional thing
that is not set up (neither fine nor a problem). Each check may carry fixes,
which the page turns into one-click links. Task diagnostics name only tasks the viewer can read. A bot also sees
which computers are up and the day's failed runs, so it can check the team's health itself.
"""

import json
import posixpath
import re
import os as os  # read by the moved checks (health_server) through health
import shlex as shlex  # read by the moved checks (health_fleet, health_github) through health
import sqlite3
from datetime import datetime, timezone
import typing as _typing

from fastapi import Request

from . import (
    access,
    api_routing,
    billing_check,
    blob_s3 as blob_s3,
    gateway_connection,
    hook_relay,
    hosted_updates,
    inbox_isolation,
    login_holds,
    model_login as model_login,
    models_preset,
    providers,
    read_cache,
    releases,
    replication as replication,
    roster_clock,
    runner_versions,
    runs,
    setup_stuck,
    sleep_idle,
    usage_limits,
    watchers,
)
from .batch_work import report as report, storage_error as storage_error
from .getting_started import _person, _wanted_runtimes, own_bots as own_bots
from . import runner_online


def _harness_name(runtime):
    """A runtime as people know it: `claude` is Claude Code (backend/bot_tools.py HARNESS_NAMES)."""
    from .bot_tools import HARNESS_NAMES

    return HARNESS_NAMES.get(runtime) or str(runtime).title()


from .plain_time import counted as _plural
from .plain_time import day_time, minutes_words
from .store import H, Problem
from .views import ops_health_reader, roster, team_services
from . import bot_settings as BS
from .api_contract import api_v2, error as answer_error
from .deps import Injected
from . import models as M
from . import health_compute
from . import wait_reasons
from .wait_reasons import BILLING as BILLING, BOT_SETTINGS, COMPUTERS, RUNS
from .health_fleet import (
    _login_dependencies as _login_dependencies,
    _gateway_covered as _gateway_covered,
    _login_problem as _login_problem,
    runner_route_latency as runner_route_latency,
    SESSION_WORKTREES_MAX as SESSION_WORKTREES_MAX,
    SESSION_WORKTREES_DISK_SHARE as SESSION_WORKTREES_DISK_SHARE,
    _session_worktrees as _session_worktrees,
    _disk_row as _disk_row,
    _computers as _computers,
    _hosted_warnings as _hosted_warnings,
    _reported as _reported,
    _rejected as _rejected,
    _needs_sign_in as _needs_sign_in,
    _plans_held as _plans_held,
    _subscription_runtimes as _subscription_runtimes,
    _has_working_subscription as _has_working_subscription,
    _rejected_summary as _rejected_summary,
    _computer_login_fixes as _computer_login_fixes,
    _rejected_fixes as _rejected_fixes,
    SILENT_MINUTES as SILENT_MINUTES,
    silent_computers as silent_computers,
    quiet_minutes as quiet_minutes,
    _bot_computers as _bot_computers,
    _queue_items as _queue_items,
    _queue_words as _queue_words,
    _silent_words as _silent_words,
    _fenced_queue_reason as _fenced_queue_reason,
    _claimable as _claimable,
    queue_counts as queue_counts,
    _waiting as _waiting,
    _limit as _limit,
    refused_queues as refused_queues,
    _movable as _movable,
    runtime_choice as runtime_choice,
    TURNS_ON_PURPOSE as TURNS_ON_PURPOSE,
    turns_late as turns_late,
    _stuck as _stuck,
    holding_turns as holding_turns,
    visible_turns as visible_turns,
    _turn_words as _turn_words,
    OUTSIDE_WAIT as OUTSIDE_WAIT,
    updating_words as updating_words,
    _can as _can,
)
from .health_github import (
    PUBLISH_WARNING as PUBLISH_WARNING,
    _unpublished as _unpublished,
    _withheld as _withheld,
    _history_check as _history_check,
    missing_repositories as missing_repositories,
    failed_repository_copies as failed_repository_copies,
    repository_fix as repository_fix,
    GITHUB_HEALTH as GITHUB_HEALTH,
    token_failure as token_failure,
    _github as _github,
    _github_repo_create as _github_repo_create,
    _github_workflows as _github_workflows,
    _app_lacks as _app_lacks,
    _github_release_cut as _github_release_cut,
    _github_merge_ok as _github_merge_ok,
    _github_workflow_edits as _github_workflow_edits,
    note_github_token as note_github_token,
    DENIES_WARNING as DENIES_WARNING,
    GITHUB_WRITES as GITHUB_WRITES,
    WRITE_VERBS as WRITE_VERBS,
    harness_denies as harness_denies,
    _harness_denies_checks as _harness_denies_checks,
    _harness_denies_check as _harness_denies_check,
)
from .health_server import (
    BACKUP_UNSENT_FILES as BACKUP_UNSENT_FILES,
    PROXIES as PROXIES,
    _age_status as _age_status,
    _unsent_limit as _unsent_limit,
    _backups as _backups,
    _key_files_words as _key_files_words,
    SEALED_FIX as SEALED_FIX,
    _sealed_secrets as _sealed_secrets,
    KEY_LOST as KEY_LOST,
    _signin as _signin,
    _server_settings as _server_settings,
    storage_settings as storage_settings,
    storage_view as storage_view,
)

# How the runner's restore names a folder it found at a checkout's path and kept (restore_source): the kept path
# runs to the time `move_aside` writes (and the number a second move in that second takes), whatever the folder's name
# holds before it, `;` included.
KEPT_BY_RESTORE = re.compile(r'Kept earlier files in (\.left-behind/.+?-[0-9]{8}T[0-9]{6}Z(?:-[0-9]+)?)(?:;|$)')
QUEUE_MINUTES = 15  # work that has waited this long on a computer that is up is stuck
PERSON_QUEUE_MINUTES = 2  # a person's own message, sooner: someone is sitting there waiting for the reply
QUEUE_WAITS = (
    "updating",
    "restarting",
    "draining",
    "moving",
    "maintaining",
    "lane_held",
    "cooling_off",
    "task_wait",
    "verify_wait",
    "task_turn_out",
    "draft_wait",
    "draft_needs_plan",
    "needs_plan",
    "handed_back",
    "claim_held",
    "rate_limited",
    "scoped",
    "task_quarantine",
    "company_limit",
    "backoff",
    "bot_limit",
)
# Keep the stuck threshold compatible with older runners' twenty-minute claim window and fourteen-minute stop.
# New runners hand unstarted work back immediately and cap active turns at five minutes by default.
RESTART_STUCK_MINUTES = 34
NEEDS_YOU_MINUTES = 30  # this quiet, its owner is asked to bring it back
RECENT_HOURS = 24
FAILED_RUNS = "#/settings/history?view=runs&failed=1"


class IssueItem(_typing.TypedDict):
    """One row of a check's `items` as the issue list (GET /api/v2/health/issues) sorts and shows it: every row names
    its bot (or "") and itself, so a row without a name fails the type check instead of the read."""

    bot: str
    name: str
    text: str
    fixes: list[dict[str, _typing.Any]]


def _fix(label, href="", tab="", click=""):
    return {"label": label, "href": href, "tab": tab, "click": click}


def _listing(names):
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _credit_fixes(c, kind):
    """Add credit, to the billing page HQ names (the credit strip's link, ui/app/cloud-access.ts); owners pay."""
    from . import cloud_access

    if kind != "owner":
        return []
    found = cloud_access.state(c) or {}
    return [_fix("Add credit", found.get("billing_url") or "https://app.tico.dev/billing")]


def _check(key, label, status, summary, fixes=(), items=()):
    return {
        "id": key,
        "label": label,
        "status": status,
        "summary": summary,
        "fixes": list(fixes),
        **({"items": list(items)} if items else {}),
    }


DIAGNOSTIC_LIMIT = 50


def _diagnostic_summary(summary, items):
    lines = "; ".join(item["text"] for item in items[:5])
    return summary + (" " + lines if lines else "") + (f"; and {len(items) - 5} more." if len(items) > 5 else "")


# Each active, placed bot's computer and configuration: the login and gateway checks both read it, once a snapshot.
ACTIVE_CONFIGS_SQL = (
    f"SELECT a.runner_id,a.bot,{BS.CONFIG} AS config FROM assignments a JOIN bots b ON b.id=a.bot "
    f"AND b.state='active' LEFT JOIN bot_config bc ON bc.bot=a.bot {BS.JOIN}"
)
ACTIVE_BOTS_SQL = "SELECT a.runner_id,a.bot FROM assignments a JOIN bots b ON b.id=a.bot AND b.state='active'"


def active_configs(c):
    """ACTIVE_CONFIGS_SQL's rows, with each declaration from the roster's shared map where the connection has it."""
    configs = roster_clock.configs(c)
    if configs is None:
        return read_cache.rows(c, ACTIVE_CONFIGS_SQL)
    # A bot with no bot_config row reads as an empty declaration, as the LEFT JOIN answers.
    return [{**dict(row), "config": configs.get(row["bot"], "{}")} for row in read_cache.rows(c, ACTIVE_BOTS_SQL)]


RUNNER_READINESS_SQL = "SELECT readiness FROM runners_with_state WHERE id=?"


def prime_runner_documents(c, runner_ids):
    """Read each uncached computer's readiness in one batched query into the snapshot's cache so Health stays O(1)
    statements across any number of computers."""
    values = read_cache.cache(c)
    if values is None:
        return
    wanted = [
        rid
        for rid in dict.fromkeys(str(r) for r in runner_ids if r)
        if ("one", RUNNER_READINESS_SQL, (rid,)) not in values
    ]
    if not wanted:
        return
    found = {(rid,): None for rid in wanted}
    for start in range(0, len(wanted), 500):
        part = wanted[start : start + 500]
        marks = ",".join("?" for _ in part)
        for row in c.execute(f"SELECT id,readiness FROM runners_with_state WHERE id IN ({marks})", part):
            found[(str(row["id"]),)] = read_cache.one_col("readiness", row["readiness"])
    read_cache.prime(c, RUNNER_READINESS_SQL, found)


def runner_document(c, runner_id):
    """Computer `runner_id`'s readiness document, read and parsed once a snapshot and shared, so the caller must not
    change it ({} for no such computer). Health asks for it per assigned bot: selecting the document beside each
    assignment copied one computer's whole document once per bot it hosts."""
    row = read_cache.one(c, RUNNER_READINESS_SQL, (runner_id,))
    return read_cache.readiness(c, runner_id, row["readiness"]) if row else {}


def _mail_key_exposed(c):
    """Labels of the computers that report holding the mail key where their bots can read it."""
    return [
        r["label"]
        for r in c.execute("SELECT id,label,readiness FROM runners_with_state WHERE revoked_at IS NULL ORDER BY label")
        if read_cache.readiness(c, r["id"], r["readiness"]).get("mail_key") == "exposed"
    ]


DENIED_WARNING = "Claude Code denies what AGENTS.md asks for: "  # runner-rs/src/readiness_extra.rs
OLD_DENIED_WARNING = "Claude Code denies what AGENT.md asks for: "  # a computer on a runner from before AGENTS.md


def _missing_tool_credentials(c, online_ids):
    """Tool and Computer names only, for online assignments with effective credentials missing."""
    from .bot_tools import granted, service_name
    from .credentials import prime_granted

    out = set()
    online = [
        row
        for row in c.execute(
            "SELECT a.bot,r.id,r.label FROM assignments a JOIN runners_with_state r ON r.id=a.runner_id "
            "JOIN bots b ON b.id=a.bot WHERE b.state<>'archived' AND r.revoked_at IS NULL"
        )
        if row["id"] in online_ids
    ]
    prime_granted(c, ["bot:" + row["bot"] for row in online])  # every bot's grants in one read, not one each
    prime_runner_documents(c, (row["id"] for row in online))
    for row in online:
        report = (runner_document(c, row["id"]).get("bots") or {}).get(row["bot"]) or {}
        for tool in granted(c, row["bot"], report.get("tools") or []):
            if tool.get("credential") == "missing":
                out.add((service_name(tool.get("service")), row["label"]))
    return sorted(out)


def reserved_credentials(c, who=None, admins=(), auth=None):
    """(credential name, variable, bot) for each credential a bot holds under a name Tico reserves. The runner leaves
    such a credential out of the bot's turns, so the bot runs without it until someone renames the variable. Given
    `who`, never a key of a tool they may not see (backend/api_tools.py `visible`)."""
    from clients.access_entry import RESERVED_ENV, RESERVED_PREFIXES
    from .credentials import effective_grant

    hidden = set()
    if who is not None:
        from .api_tools import hidden_keys

        hidden = hidden_keys(c, who, admins, auth)
    out = []
    for row in c.execute(
        "SELECT DISTINCT v.id,v.name,v.env,g.subject FROM credentials v JOIN credential_grants g "
        "ON g.credential_id=v.id WHERE g.subject LIKE 'bot:%' AND g.revoked_at IS NULL "
        "AND v.ciphertext IS NOT NULL AND v.env<>'' ORDER BY v.name"
    ):
        if (
            (row["env"] in RESERVED_ENV or row["env"].startswith(RESERVED_PREFIXES))
            and row["id"] not in hidden
            and effective_grant(c, row["id"], row["subject"])
        ):
            out.append((row["name"], row["env"], H.actor_id(row["subject"])))
    return out


def _listening(c, settings):
    """A listening that is on with a source whose last read was blocked, limited or failed, or with posts waiting
    unscored (decisions are off, or a spend cap is reached). Nothing listening, or all of it well: no check."""
    from . import listening

    trouble, waiting = listening.trouble(c), listening.stalled(c)
    if not trouble and not waiting:
        return None
    words = {"blocked": "was blocked", "rate_limited": "was rate limited", "error": "failed"}
    lines = [
        f"{row['name']}: {listening.site_label(row) or row['key']} {words[row['status']]}"
        + (f" ({row['last_error']})" if row["last_error"] else "")
        for row in trouble
    ]
    lines += [f"{name}: posts are waiting to be scored" for name in waiting]
    summary = "; ".join(lines[:5])
    if len(lines) > 5:
        summary += f"; and {len(lines) - 5} more"
    return _check("listening", "Listening", "warn", summary, [_fix("Listening", "#/listening")])


WELCOME = "#/welcome"
SETUP_HOLD_MINUTES = 60  # a bot still onboarding holds its work; this long and nobody is finishing it


def unfinished_setup(c):
    """Active bots still onboarding whose held work is older than SETUP_HOLD_MINUTES: [(id, name, count, what, oldest)].
    An onboarding bot takes no task and no notice until a person marks its onboarding complete, so its watchers' tasks
    pile up out of sight."""
    from .statuses import PARKED_SQL

    parked = c.execute(
        "SELECT b.id,b.slug,b.display_name FROM bot_config bc JOIN bots b ON b.id=bc.bot "
        f"WHERE bc.onboarding_state IN {PARKED_SQL} AND b.state='active' ORDER BY b.slug"
    ).fetchall()
    cutoff, out = H.shift(H.now(), minutes=-SETUP_HOLD_MINUTES), []
    for row in parked:  # few bots are ever parked; each is two indexed reads
        tasks = c.execute(
            "SELECT count(*) n, min(created_at) oldest FROM tasks WHERE owner_id=? AND status='open'",
            ("bot:" + row["id"],),
        ).fetchone()
        notices = c.execute(
            "SELECT count(*) n, min(created_at) oldest FROM jobs WHERE bot_id=? AND state='queued'", (row["id"],)
        ).fetchone()
        count, what, oldest = (
            (tasks["n"], "task", tasks["oldest"]) if tasks["n"] else (notices["n"], "notice", notices["oldest"])
        )
        if count and oldest < cutoff:
            out.append((row["id"], row["display_name"] or row["slug"], count, what, oldest))
    return out


# Why the claim holds an idle bot's queued work on purpose (execution.claim_refusal, job_refusal): what Health says, and
# where the fix is, from the one list in backend/wait_reasons.py. A reason not there shows its code and logs an error.
HELD = {code: (reason.words, reason.fix) for code, reason in wait_reasons.REASONS.items()}


from .start_places import LATE_MINUTES

TURNS_WAIT_MINUTES = LATE_MINUTES  # one number for both


TOKEN_CACHE_SECONDS = 300
_TOKEN_CACHE = {}  # (database, threshold) -> (monotonic time, answer)


def _token_heavy(c, threshold):
    """(bot, tokens) for bots whose uncached input tokens passed `threshold` in the last day. A run records
    `input_tokens` without its cache reads (runner-rs/src/execute.rs), so cache reads, which are cheap, do not count;
    cache writes (`cache_write_tokens`, apart from input since they were counted apart) do.
    It reads the measured segments (usage_facts, indexed on `started_at`); the sum still visits every segment of the day,
    so one answer serves every tab's Health poll for five minutes."""
    if not threshold or threshold <= 0:
        return []
    import time

    key = (next((r[2] for r in c.execute("PRAGMA database_list") if r[1] == "main"), ""), threshold)
    hit = _TOKEN_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < TOKEN_CACHE_SECONDS:
        return hit[1]
    since = H.shift(H.now(), hours=-RECENT_HOURS)
    answer = [
        (r["bot"], r["n"])
        for r in c.execute(
            "SELECT bot_id AS bot, sum(input_tokens + coalesce(cache_write_tokens, 0)) AS n FROM usage_facts "
            "WHERE source='estimate' AND started_at>=? GROUP BY bot_id HAVING n>? ORDER BY n DESC",
            (since, threshold),
        )
    ]
    _TOKEN_CACHE.clear()
    _TOKEN_CACHE[key] = (time.monotonic(), answer)
    return answer


# A bot removed since its record was written: a person reads this, never the bot's id.
DELETED_BOT = "Deleted agent"


def _bot_name(c, bot, missing=None):
    """Its display name or slug; for a bot with no row, `missing`, else the id as given."""
    row = c.execute("SELECT display_name,slug FROM bots WHERE id=?", (bot,)).fetchone()
    return (row["display_name"] or row["slug"]) if row else bot if missing is None else missing


def _bot_names(c, bots):
    """_bot_name for many bots, {bot: name}, in one read per 500 bots."""
    ids = sorted(set(bots))
    found = {}
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        found.update(
            (row["id"], row["display_name"] or row["slug"])
            for row in c.execute(
                f"SELECT id,display_name,slug FROM bots WHERE id IN ({','.join('?' * len(part))})", part
            )
        )
    return {bot: found.get(bot, bot) for bot in bots}


def _clock(at):
    """A stored time as Health's rows say one: "07:52 UTC" today, "Nov 11 07:52 UTC" on an earlier day, never the
    ISO stamp. Text that is not a stamp is returned as it is."""
    try:
        when = datetime.fromisoformat(str(at).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return str(at or "")
    day = "" if when.date() == datetime.now(timezone.utc).date() else f"{when:%b} {when.day} "
    return f"{day}{when:%H:%M} UTC"


def _tokens_words(n):
    return f"{n / 1e9:.1f}B" if n >= 1e9 else f"{n / 1e6:.0f}M" if n >= 1e6 else f"{n:,}"


def _slack(c):
    """Only once the owner has pasted tokens: the gateway reports its own state (backend/modules/channels/slack/slack_app.py)."""
    from . import channel_hooks

    state = channel_hooks.slack().status(c)
    if not state["configured"]:
        return None
    fix = _fix("Open Slack settings", "#/settings", "cloud")
    if state["state"] == "connected":
        # The service rewrites this line every few minutes while it is up: an older one means it stopped saying so.
        at, now = H.parse_ts(state["last_succeeded_at"] or ""), H.parse_ts(H.now())
        if at is None or now is None or (now - at).total_seconds() > channel_hooks.slack().silent_seconds:
            return _check(
                "slack",
                "Slack",
                "unknown",
                f"The Slack service has not reported since {_clock(state['last_succeeded_at'])}. Is it running?",
                [fix],
            )
        return _check("slack", "Slack", "ok", "Connected.")
    if state["state"] == "waiting":
        return _check(
            "slack",
            "Slack",
            "warn",
            "Tokens saved; the Slack service has not connected yet. Is the slack profile on in COMPOSE_PROFILES?",
            [fix],
        )
    return _check(
        "slack", "Slack", "bad", "Slack is disconnected" + (": " + state["message"] if state["message"] else "."), [fix]
    )


def _failed(c):
    """How many jobs failed in the last day and the newest five of them (runs.failed): a retry that went back in the
    queue is not one. Each says why, read for all five at once (_failed_why)."""
    total, rows = runs.failed(c, H.shift(H.now(), hours=-runs.FAILED_HOURS), limit=5)
    ids = [r["id"] for r in rows]
    found = (
        {
            r["id"]: r
            for r in c.execute(
                "SELECT a.id,a.state,a.started_at,a.result,a.final_text,r.label AS computer,d.end_reason,"
                # The tries on the computer the line names, so "after N tries" is true of that computer.
                "(SELECT count(*) FROM attempts t WHERE t.job_id=a.job_id AND t.runner_id=a.runner_id "
                "AND t.started_at IS NULL) AS unstarted "
                "FROM attempts a LEFT JOIN runners r ON r.id=a.runner_id "
                "LEFT JOIN attempt_diagnostics d ON d.attempt_id=a.id "
                f"WHERE a.id IN ({','.join('?' * len(ids))})",
                ids,
            )
        }
        if ids
        else {}
    )
    return total, [
        {"bot": r["bot_id"], "state": r["state"], "at": r["finished_at"], "why": _failed_why(found.get(r["id"]))}
        for r in rows
    ]


def _failed_why(row):
    """Why one failed job failed, in one line: a job its computer never started "couldn't start on <computer> after N
    tries" (execution.settle_unstarted failed it), else the error its run stored, as Runs words it
    (views.attempt_details: the limit it hit, else run_diagnostics' end_reason). A job the claim refused because its bot
    may not read its task never reached a computer, so it says that (execution.REFUSED_RUN), not that a computer failed.
    Unlike Runs, no `result.error`/`reason`/`message`: Completion forbids fields it does not know, so a runner never
    sends them."""
    from .execution import REFUSED_RUN

    if not row:
        return "Attempt failed before completion"
    if not row["started_at"] and row["final_text"] == REFUSED_RUN:
        return REFUSED_RUN
    if not row["started_at"]:
        where = row["computer"] or "its computer"
        return f"couldn't start on {where} after {_plural(max(row['unstarted'], 1), 'try', 'tries')}"
    try:
        result = json.loads(row["result"] or "{}")
    except (ValueError, TypeError):
        result = {}
    reason = str(
        login_holds.failure_line(result)
        or row["end_reason"]
        or ("Lease expired before completion" if row["state"] == "expired" else "Attempt failed before completion")
    )
    return (reason.strip().splitlines() or ["Attempt failed before completion"])[0][:300]


def _fallbacks(c, settings, loads=None):
    """(on fallback, limited, carrying): bots whose latest run in the last day ran on something other than what the bot
    is set to, with that harness, the model that did the work, the runtime it is set to when the claim moved it to the
    Gateway because that runtime is not signed in on its computer (`waiting_for_sign_in`, backend/models_preset.py),
    and when the unbroken run of such turns began; bots a usage limit still holds; and the bots with any turn in the
    last day that carries `waiting_for_sign_in` (a turn recorded before the field existed says nothing either way)."""
    from .execution import cooling_off

    since, latest, carrying = H.shift(H.now(), hours=-RECENT_HOURS), {}, set()
    for r in c.execute(
        # Read from the index of exactly these fields (migration 20261119231532_recent_runs_fallbacks), never the
        # turns' result documents; a result that is not JSON has neither field. Two turns that finished at the same
        # moment are taken newest-written first.
        "SELECT bot_id,coalesce(started_at,created_at) AS began,"
        "CASE WHEN json_valid(result) THEN json_extract(result,'$.fallback') END AS hop,"
        "CASE WHEN json_valid(result) THEN json_extract(result,'$.waiting_for_sign_in') END AS unsigned,usage_model "
        "FROM attempts INDEXED BY attempts_recent_runs WHERE state IN ('completed','failed','interrupted') "
        "AND finished_at>? ORDER BY bot_id,finished_at DESC,rowid DESC",
        (since,),
    ):
        if r["unsigned"]:
            carrying.add(r["bot_id"])
        # The runner's own hop names its harness; a turn the claim moved to the Gateway ran on the Gateway's.
        harness = r["hop"] or (models_preset.GATEWAY_RUNTIME if r["unsigned"] else None)
        row = latest.setdefault(
            r["bot_id"],
            {
                "bot": r["bot_id"],
                "harness": harness,
                "model": r["usage_model"] or None,
                "waiting_for_sign_in": (r["unsigned"] or None) if not r["hop"] else None,
                "changed_at": r["began"],
                "open": bool(harness),
            },
        )
        if row["open"] and harness:
            row["changed_at"] = r["began"]
        else:
            row["open"] = False
    on = sorted(
        ({k: v for k, v in row.items() if k != "open"} for row in latest.values() if row["harness"]),
        key=lambda row: (row["changed_at"] or "", row["bot"]),
    )
    limited = [
        {"bot": r["bot"], "changed_at": r["changed_at"]}
        for r in c.execute("SELECT bot,changed_at FROM bot_status WHERE state='limited' ORDER BY changed_at,bot")
        if cooling_off(c, settings, r["bot"], loads)
    ]
    return on, limited, carrying


# What a person calls the subscription a runtime signs in with, in Health's line about what bots run on.
SUBSCRIPTION_NAMES = {"claude": "Claude", "codex": "Codex"}


def _model_words(runtime, model):
    """`Codex (gpt-6-luna)`, or `Tico Medium` for a Tico model."""
    from . import gateway_tiers

    found = gateway_tiers.resolve(model)
    if found:
        return "Tico " + found["label"]
    return _harness_name(runtime) + (f" ({model})" if model else "") if runtime else str(model or "")


def _ran_on_words(row):
    """What a row of `_fallbacks` ran on: the model the runner counted, else the Gateway for a turn the claim moved
    there, else the fallback's harness."""
    if not row.get("model") and row.get("waiting_for_sign_in"):
        return "the Tico AI Gateway"
    return _model_words(row["harness"], row.get("model"))


def _named_lines(lines, most=5):
    """The first `most` lines, then how many bots the rest are, in words a person reads."""
    more = len(lines) - most
    tail = [f"And {more} more agent{'s' if more != 1 else ''}."] if more > 0 else []
    return " ".join(lines[:most] + tail)


def _fallback_lines(c, settings, on, carrying):
    """One plain line per bot in `on` (from `_fallbacks`) saying what it is set to and what it runs on instead, set on
    each row as `line`; and the summary for Health: those lines, or one line when every bot whose turns carry
    `waiting_for_sign_in` ran on the Gateway because its subscription is not signed in on its computer, naming those
    bots (at most five), with a line for any other bot in `on`."""
    from .shared_bots import follow

    if not on:
        return ""
    record, bots = providers.load(c, settings), [row["bot"] for row in on]
    configs = {r["bot"]: r["config"] for r in read_cache.configs(c, bots)}
    for row in on:
        runtime, model = providers.bot_choice(
            c, settings, follow(c, row["bot"], H._json(configs.get(row["bot"]), {}) or {}), record
        )
        row["set_to"] = {"runtime": runtime, "model": model}
        ran_on = _ran_on_words(row)
        name = _bot_name(c, row["bot"])
        if row.get("waiting_for_sign_in"):
            unsigned = row["waiting_for_sign_in"]
            row["line"] = (
                f"{name} is set to {_model_words(runtime or unsigned, model)} and runs on {ran_on}: its computer "
                f"has no {SUBSCRIPTION_NAMES.get(unsigned, _harness_name(unsigned))} subscription."
            )
        else:
            row["line"] = (
                f"{name} is set to {_model_words(runtime, model)} and runs on its fallback, {ran_on}: "
                f"what it is set to was not available."
            )
    signed = {row["bot"] for row in on if row.get("waiting_for_sign_in")}
    if len(carrying) > 1 and signed == carrying:
        group = [row for row in on if row["bot"] in carrying]
        models = sorted({_ran_on_words(row) for row in group})
        unsigned = sorted({row["waiting_for_sign_in"] for row in group})
        names = " or ".join(SUBSCRIPTION_NAMES.get(r, _harness_name(r)) for r in unsigned)
        # Name the bots counted: a bot whose turns ran on what it is set to carries no `waiting_for_sign_in`, so the
        # group is not every bot on the team.
        who, more = [_bot_name(c, row["bot"]) for row in group[:5]], len(group) - 5
        who = (
            ", ".join(who[:-1]) + " and " + who[-1]
            if more <= 0
            else ", ".join(who) + f" and {more} more agent{'s' if more != 1 else ''}"
        )
        summary = (
            f"{who} run on {' or '.join(models)}, not the models they are set to: their computers have no {names} "
            "subscription."
        )
        rest = _named_lines([row["line"] for row in on if row["bot"] not in carrying])
        return f"{summary} {rest}" if rest else summary
    return _named_lines([row["line"] for row in on])


def _v(version):
    """A release as people write it, `v0.2.3`, whichever way the source spelled it."""
    version = str(version or "")
    return "v" + version if version[:1].isdigit() else version


def _aged_pr_checks(c, who, auth, full, kind):
    """Name visible bot PRs waiting over twelve hours, without contacting GitHub."""
    if not full and kind != "bot":
        return []
    from .github import health_wait_reason

    # Resolve task_sql's unqualified columns inside the task query, before joining link columns.
    rows = c.execute(
        "SELECT l.*,tasks.title task_title,tasks.owner_id,tasks.number ticket,tasks.status "
        "FROM task_links l "
        f"JOIN (SELECT id,title,owner_id,number,status FROM {H.TASKS} tasks "
        f"WHERE owner_id LIKE 'bot:%' AND coalesce(private,1)=0 AND ({auth.task_sql(c, who)})) tasks "
        "ON tasks.id=l.task_id WHERE l.kind='pr' AND l.state IN ('open','draft') ORDER BY l.created_at,l.id"
    )
    waits, seen = [], set()
    for row in rows:
        link = dict(row)
        detail = H._json(link["detail"], {}) or {}
        wait = detail.get("health_wait") or {}
        reason = health_wait_reason(link, detail)
        if not reason or wait.get("reason") != reason or not H.parse_ts(wait.get("since")):
            continue
        minutes = quiet_minutes(wait["since"])
        if H.parse_ts(wait["since"]) >= H.parse_ts(H.shift(H.now(), hours=-12)) or link["url"] in seen:
            continue
        seen.add(link["url"])
        waits.append((link, reason, wait, minutes))
        if len(waits) >= DIAGNOSTIC_LIMIT:
            break
    items = []
    for link, reason, wait, minutes in waits:
        # The move is the task's owner's: it has the task's work (waiting_on), the pull request with it.
        actor = link["owner_id"]
        action = (
            f"{H.actor_name(c, actor)}: resolve the conflict on PR #{link['number']}"
            if reason == "conflict"
            else f"{H.actor_name(c, actor)}: merge PR #{link['number']} or say why it waits"
        )
        task_name = f"#{link['ticket']} " if link["ticket"] else ""
        items.append(
            {
                "bot": H.actor_id(link["owner_id"]),
                "name": f"PR #{link['number']}",
                "pr": link["url"],
                "task": link["task_id"],
                "reason": reason,
                "since": wait["since"],
                "age_minutes": minutes,
                "whose_move": actor,
                "text": f"PR #{link['number']} ({task_name}{link['task_title'][:200]}): "
                f"{'conflicting' if reason == 'conflict' else 'green and mergeable'} for {minutes // 60} h; {action}",
                "fix": action + "; tico task show " + link["task_id"],
                "fixes": [_fix("Open PR", link["url"]), _fix("Open task", "#/tasks/" + link["task_id"])],
            }
        )
    return (
        [
            _check(
                "aged_prs",
                "Pull requests not progressing",
                "warn",
                _diagnostic_summary("Agent pull requests waiting over 12 hours.", items),
                items=items,
                fixes=[_fix("Open tasks", "#/tasks")],
            )
        ]
        if items
        else []
    )


def _unreviewed_runs(c, who, auth):
    """Bots with a stopped run held two hours or more with no decision (execution.unreviewed), as `who` may read them:
    Agent Ops's review of it did not happen, so a person sees it here and in the operator's Needs you (Dev 543)."""
    from . import task_privacy as privacy
    from .execution import HELD_UNREVIEWED

    # One narrow read of every held run (ids and times, never the messages' text), kept only for the bots `who` may
    # read; then the same per-run visibility check unreviewed does for one bot, primed once for them all.
    held = {}
    for row in c.execute(
        "SELECT j.bot_id,j.message_id,j.attempt_id,coalesce(a.finished_at,j.created_at) AS since FROM jobs j "
        "JOIN messages m ON m.id=j.message_id LEFT JOIN attempts a ON a.id=j.attempt_id "
        "WHERE j.state='uncertain' AND coalesce(a.finished_at,j.created_at)<=? "
        "AND NOT EXISTS(SELECT 1 FROM job_recovery r WHERE r.job_id=j.id AND r.attempt_id=j.attempt_id) "
        "ORDER BY since",
        (H.shift(H.now(), seconds=-HELD_UNREVIEWED),),
    ):
        held.setdefault(row["bot_id"], []).append(row)
    readable = auth.bot_accesses(c, who, sorted(held)) if held else {}
    slugs = [slug for slug in sorted(held) if readable.get(slug, auth.FULL)["read"]]
    rows = [row for slug in slugs for row in held[slug]]
    reader = privacy.actor(who)
    shown = {m["id"] for m in privacy.readable_messages(c, reader, [{"id": row["message_id"]} for row in rows])}
    privacy.prime_attempts(c, [row["attempt_id"] for row in rows if row["message_id"] in shown and row["attempt_id"]])
    names = _bot_names(c, slugs) if slugs else {}
    items = []
    for slug in slugs:
        count, oldest, seen = 0, None, set()
        for row in held[slug]:
            if row["message_id"] not in shown or (
                row["attempt_id"] and not privacy.attempt_readable(c, reader, row["attempt_id"])
            ):
                continue
            # Per stopped run: requests folded into one run share its attempt.
            key = row["attempt_id"] or row["message_id"]
            if key in seen:
                continue
            seen.add(key)
            count += 1
            oldest = oldest or row["since"]
        hours = int((H.parse_ts(H.now()) - H.parse_ts(oldest)).total_seconds() // 3600) if oldest else 0
        if count:
            text = f"{names[slug]}: {count} stopped run{'' if count == 1 else 's'} waiting {hours} h"
            items.append(
                {
                    "bot": slug,
                    "name": names[slug],
                    "count": count,
                    "hours": hours,
                    "text": text,
                    "fixes": [_fix("Review stopped runs", f"#/bot/{slug}/more")],
                }
            )
    return (
        _check(
            "stopped_runs",
            "Stopped runs nobody decided",
            "warn",
            _diagnostic_summary("Held for a check two hours or more; choose Try again or Don't retry.", items),
            [_fix("Open agents", "#/settings", "bots")],
            items=items,
        )
        if items
        else None
    )


NEVER_STUCK_COUNTS = ("waiting_on_nothing", "retry", "manager", "person", "cant_run", "idle_bot", "no_one", "broken")
# registry_metadata: the hourly never-stuck reading (record_never_stuck). Its numbers sit under NEVER_STUCK_KEY, which an
# Admin's SQL reads; which tasks each counts, and the breaks' words, sit under NEVER_STUCK_TASKS_KEY, which no SQL reads
# (backend/sql.py), since they name tasks the Admin may not read.
NEVER_STUCK_KEY = "health:never_stuck"
NEVER_STUCK_TASKS_KEY = "health:never_stuck:tasks"
NEVER_STUCK_FRESH_MINUTES = 10  # an older reading says when it was read
NEVER_STUCK_STALE_MINUTES = 3 * 60  # an older one (two missed hourly runs) cannot tell


def never_stuck_reading(c):
    """What the never-stuck check finds over every open task: the seven rules' breaks (never_stuck.rules_hold) and
    where the ladder has the tasks (S15): waiting on nothing, on a retry, with a manager, at the ladder's end (it rests
    there, with its bot), can't run.
    `tasks` keeps which tasks each number counts, and `broken_tasks` the tasks each break is about (never_stuck.Break,
    tied when it was found), so someone who reads only some tasks is shown only those. A private task no person who
    reads it can move counts under `no_one`. Idle bot turns are reported even after their original wake ran.
    The reading runs hourly (record_never_stuck), so page loads do not have to read every open task."""
    from . import never_stuck, task_depends, task_wakes, waiting_on

    found = never_stuck.rules_hold(c)
    breaks = [line for line in found if not getattr(line, "held", False)]
    tasks = {key: [] for key in NEVER_STUCK_COUNTS}
    tasks["no_one"] = [tid for line in found if getattr(line, "held", False) for tid in getattr(line, "tasks", ())]
    for task_id, level in c.execute(
        "SELECT t.id, CASE WHEN v.level='owner' AND v.tries>0 THEN 'retry' ELSE v.level END "
        "FROM visits v JOIN tasks t ON t.id=v.task_id WHERE v.left_at IS NULL AND t.status='open' "
        "AND NOT EXISTS (SELECT 1 FROM snoozes s WHERE s.task_id=t.id AND s.ended_at IS NULL) "
        f"AND NOT {task_depends.BLOCKED % 't'}"
    ):
        if level in ("retry", "manager", "person"):
            tasks[level].append(task_id)
    busy = task_wakes.live_bots(c) | {
        bot for (bot,) in c.execute("SELECT DISTINCT bot_id FROM jobs INDEXED BY jobs_queued WHERE state='queued'")
    }
    ids = [row[0] for row in c.execute("SELECT id FROM tasks WHERE status='open'")]
    for part in H.chunks(ids):
        for tid, waits in waiting_on.waiting_on_many(c, part).items():
            if not waits:
                continue
            turn = waits[0]
            if turn.state == waiting_on.PAUSED:
                tasks["cant_run"].append(tid)
            elif turn.state == waiting_on.BOT and H.actor_id(turn.who) not in busy:
                tasks["idle_bot"].append(tid)
    about = [list(getattr(line, "tasks", ())) for line in breaks]
    for line, ids in zip(breaks, about, strict=True):
        if line.startswith("1:"):
            tasks["waiting_on_nothing"] += ids
    return {
        "at": H.now(),
        "breaks": breaks,
        "broken": len(breaks),
        "waiting_on_nothing": sum(1 for line in breaks if line.startswith("1:")),
        "retry": len(tasks["retry"]),
        "manager": len(tasks["manager"]),
        "person": len(tasks["person"]),
        "cant_run": len(tasks["cant_run"]),
        "idle_bot": len(tasks["idle_bot"]),
        "no_one": len(set(tasks["no_one"])),
        "tasks": {key: sorted(set(found)) for key, found in tasks.items() if key != "broken"},
        "broken_tasks": about,
    }


NEVER_STUCK_TASKS_FIELDS = ("breaks", "tasks", "broken_tasks")


def record_never_stuck(store):
    """The hourly reading (backend/scheduler.py), kept for Health to show: its numbers under NEVER_STUCK_KEY, what
    names a task under NEVER_STUCK_TASKS_KEY."""
    with store.read_transaction() as c:
        reading = never_stuck_reading(c)
    numbers = {k: v for k, v in reading.items() if k not in NEVER_STUCK_TASKS_FIELDS}
    named = {k: reading[k] for k in NEVER_STUCK_TASKS_FIELDS}
    with store.transaction() as c:
        for key, value in ((NEVER_STUCK_KEY, numbers), (NEVER_STUCK_TASKS_KEY, named)):
            c.execute(
                "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )
    return reading


def _never_stuck_check(c, task_sql, *, full, filing):
    """Company counts for admins, task details only for readers of every task named by the finding."""

    def stored(key):
        row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    reading = stored(NEVER_STUCK_KEY)
    named = stored(NEVER_STUCK_TASKS_KEY)
    if not reading or (not full and not (named and "broken_tasks" in named)):
        return _check("never_stuck", "Tasks", "unknown", "The hourly never-stuck reading has not run yet.")
    items = []
    if named and "broken_tasks" in named:
        # A task done after the reading no longer counts as waiting. A broken rule may still concern a done task.
        listed, breaks = named["tasks"], named["broken_tasks"]
        ids = {tid for found in listed.values() for tid in found} | {tid for found in breaks for tid in found}
        readable, still_open = {}, set()
        if ids:
            for tid, number, is_open, can_read in c.execute(
                f"SELECT id, number, status='open', ({task_sql}) FROM tasks "
                "WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(ids)),),
            ):
                if can_read:
                    readable[tid] = number
                if is_open and (full or can_read):
                    still_open.add(tid)
        counts = {key: len(still_open.intersection(listed.get(key, []))) for key in NEVER_STUCK_COUNTS}
        counts["broken"] = (
            int(reading.get("broken") or 0)
            if full
            else sum(1 for found in breaks if found and all(tid in readable for tid in found))
        )
        if not filing:
            # Older readings capped the sentences but kept every break's task IDs for counting.
            for line, found in zip(named.get("breaks", []), breaks, strict=False):
                if (found or full) and all(tid in readable for tid in found):
                    rule, _, words = line.partition(": ")
                    items.append(
                        {
                            "kind": "rule_break",
                            "name": f"Rule {rule}",
                            "bot": "",
                            "rule": int(rule),
                            "tasks": found,
                            "text": f"Rule {rule}: {words}",
                            "fixes": [_fix("Open task", "#/tasks/" + tid) for tid in found],
                        }
                    )
            for key, reason in (
                ("no_one", "has no reader who can move it"),
                ("idle_bot", "waits for an agent with no active run or queued work"),
            ):
                for tid in listed.get(key, []):
                    if tid in still_open and tid in readable:
                        label = f"#{readable[tid]}" if readable[tid] else tid
                        items.append(
                            {
                                "kind": key,
                                "name": f"Task {label}",
                                "bot": "",
                                "task": tid,
                                "text": f"Task {label} {reason}.",
                                "fixes": [_fix("Open task", "#/tasks/" + tid)],
                            }
                        )
    else:
        counts = {key: int(reading.get(key) or 0) for key in NEVER_STUCK_COUNTS}
    summary = (
        f"{counts['waiting_on_nothing']} waiting on nothing, {counts['retry']} on a retry, "
        f"{counts['manager']} with a manager, {counts['person']} at the ladder's end, {counts['cant_run']} can't run."
    )
    at = str(reading.get("at") or "")
    # Two hourly runs missed: its numbers say nothing about now, so it cannot tell.
    stale = bool(at) and at < H.shift(H.now(), minutes=-NEVER_STUCK_STALE_MINUTES)
    if stale:
        summary = f"The hourly reading last ran {day_time(at)}. " + summary
    elif at and at < H.shift(H.now(), minutes=-NEVER_STUCK_FRESH_MINUTES):
        summary += f" Read on {day_time(at)}; tasks closed since are left out."
    if counts["idle_bot"]:
        summary += f" {_plural(counts['idle_bot'], 'task waits', 'tasks wait')} for an idle agent with no queued work."
    if counts["no_one"]:
        them = "it" if counts["no_one"] == 1 else "them"
        summary += f" {_plural(counts['no_one'], 'private task has', 'private tasks have')} no one to move {them}."
    if counts["broken"]:
        summary += f" {_plural(counts['broken'], 'rule break')}."
    status = "bad" if counts["broken"] else "warn" if counts["no_one"] or counts["idle_bot"] else "ok"
    if stale and status == "ok":  # a break or a stranded task it saw still shows as it was
        status = "unknown"
    check = _check("never_stuck", "Tasks", status, _diagnostic_summary(summary, items), items=items[:DIAGNOSTIC_LIMIT])
    # The same numbers as fields, so a screen reads them rather than the sentence.
    check["counts"] = counts
    check["at"] = reading.get("at")
    return check


# How many reports to Tico support are OK'd and not sent, and how many OK'd this week could not be sent: (waiting,
# refused), counted by Support (backend/modules/support/registration.py). Without Support nothing waits.
CLAIMED_REPORTS = []  # one counter, fn(c) -> (waiting, refused)


def register_claimed_reports(count):
    """Support's counter of its OK'd reports (backend/modules/support/registration.py); a second call replaces it."""
    CLAIMED_REPORTS[:] = [count]


def _claimed_oks_check(c):
    """How many reports to Tico support a person's OK click claimed (support.ok_given) and Maintenance has not
    delivered yet (support.claimed): a number only, for the owner and Admins. Finance actions commit in the click's own
    transaction, so none of them ever waits here."""
    try:
        waiting, refused = CLAIMED_REPORTS[0](c) if CLAIMED_REPORTS else (0, 0)
    except sqlite3.DatabaseError as exc:  # OperationalError included; a corrupt file raises DatabaseError itself
        if not isinstance(exc, sqlite3.OperationalError) or "no such table" not in str(
            exc
        ):  # a locked or failing database: nothing read, so nothing to say is fine
            return _check("claimed_oks", "OK'd sends", "unknown", f"Could not read OK'd sends ({type(exc).__name__}).")
        waiting = refused = 0  # an install that never made the tables: nothing was claimed
    said = []
    if waiting:
        said.append(
            f"{_plural(waiting, 'report')} to Tico support OK'd and not sent yet; Maintenance tries again each run."
        )
    if refused:
        said.append(f"{_plural(refused, 'report')} OK'd this week could not be sent; its task says why.")
    if not said:
        check = _check("claimed_oks", "OK'd sends", "ok", "Nothing OK'd waits to be sent.")
    else:
        check = _check("claimed_oks", "OK'd sends", "warn", " ".join(said))
    check["counts"] = {"claimed_not_delivered": waiting, "claimed_refused": refused}
    return check


def _page_approvers_check(c):
    """A page approval whose approvers have all gone (waiting_on.unanswerable_pages) is asked of the owner or an Admin
    instead: one line for the owner and Admins, until someone names who approves it now. None when there is none."""
    from . import waiting_on

    gone = waiting_on.unanswerable_pages(c)
    if not gone:
        return None
    fallback = waiting_on.admin_person(c)
    whom = H.actor_name(c, fallback) if fallback else "nobody"
    names = _listing([str(r.get("line") or "A page") for r in gone[:5]])
    return _check(
        "page_approvers",
        "Page approvers",
        "warn",
        f"{names}: nobody named can approve, so {whom} is asked. Name who approves in the pipeline's stage.",
    )


def _prime_claims(c, settings=None):
    """What the claim check reads (execution._claim_refusal) for every bot and every computer the page checks, read once
    in set queries (claim_loads.read) and handed to each check the page makes, so the page makes a few statements
    however many bots it checks. Inside a snapshot the bots' own rows and the computers' rows are also primed for the
    readers that take them from the snapshot (prime_bot_rows, RUNNER_SQL)."""
    from . import claim_loads
    from .events import prime_bot_rows
    from .execution import RUNNER_SQL
    from .read_cache import cache, prime

    slugs = [row[0] for row in c.execute("SELECT id FROM bots")]
    runners = {row["id"]: row for row in c.execute("SELECT * FROM runners_with_state")}
    if cache(c) is not None:
        prime_bot_rows(c, slugs)
        prime(c, RUNNER_SQL, {(rid,): row for rid, row in runners.items()})
        versions = {row["runner_id"]: row for row in c.execute(runner_versions.VERSION_ROWS)}
        prime(c, runner_versions.VERSION_SQL, {(rid,): versions.get(rid) for rid in runners})
    return claim_loads.read(c, settings, runners, slugs)


def _payer_waits(c, who, auth, loads, settings):
    from . import agent_subscriptions
    from .execution import waiting_payers
    from .shared_bots import follow

    configs = roster_clock.configs(c)
    declared, join = (BS.CONFIG, BS.JOIN) if configs is None else ("NULL", "")
    rows = c.execute(
        f"SELECT DISTINCT b.id,b.slug,b.display_name,a.runner_id,{declared} AS config "
        f"FROM bots b JOIN bot_config bc ON bc.bot=b.id {join} JOIN assignments a ON a.bot=b.id "
        "WHERE b.state='active' AND EXISTS (SELECT 1 FROM agent_subscriptions p WHERE p.bot=b.id) "
        "AND EXISTS (SELECT 1 FROM jobs j WHERE j.bot_id=b.id AND j.state='queued' AND j.held=0) "
        "ORDER BY b.slug"
    ).fetchall()
    if configs is not None:
        rows = [{**dict(r), "config": configs[r["id"]]} for r in rows if r["id"] in configs]
    access = auth.bot_accesses(c, who, [r["id"] for r in rows]) if rows else {}
    items: list[IssueItem] = []
    for r in rows:
        if not access[r["id"]]["read"] or not (runner := loads.runner_of(c, r["runner_id"], live=True)):
            continue
        config = follow(c, r["id"], H._json(r["config"], {}) or {})
        picks = agent_subscriptions.loaded_picks(c, r["id"], loads)
        for runtime, payment in waiting_payers(c, settings, runner, r["id"], config, loads):
            fixer = agent_subscriptions.wait_fixer(c, runner, picks[runtime], payment)
            fix = (
                _fix("Open Computers", "#/settings", "devices")
                if payment.update or payment.exit_computer
                else _fix("Open Providers", "#/settings/providers")
            )
            name = r["display_name"] or r["slug"]
            text = f"{name}: {payment.wait_text(auth, who)}. {fixer} can help."
            items.append({"bot": r["id"], "name": name, "text": text, "fixes": [fix]})
            if len(items) == DIAGNOSTIC_LIMIT:
                return _check("paid_by_wait", "Waiting for Paid by", "warn", "", items=items)
    return _check("paid_by_wait", "Waiting for Paid by", "warn", "", items=items) if items else None


def _plans_needing_connection(c, who, full):
    from .agent_subscriptions import POOL_KINDS_SQL

    plans = c.execute(
        "SELECT s.name FROM model_subscriptions s LEFT JOIN credentials v ON v.id=s.credential_id "
        f"WHERE s.status='needs_reconnect' AND s.kind IN ({POOL_KINDS_SQL}) AND (? OR s.owner_id=?) "
        "AND (v.source IS NULL OR v.source NOT LIKE 'computer:%') ORDER BY s.name,s.id LIMIT 6",
        (full, who.actor),
    ).fetchall()
    if not plans:
        return None
    names = [row["name"] for row in plans[:5]]
    if len(plans) > 5:
        names.append("more plans")
    return _check(
        "plans_need_connection",
        "Needs connection",
        "warn",
        _listing(names),
        [_fix("Open Providers", "#/settings/providers")],
    )


def _lost_payers(c, who, auth):
    """Only unresolved removals on active agents. An explicit clear supersedes an older removal."""
    from .model_subscriptions import RUNTIME_LABELS

    cursor = c.execute(
        "WITH removed AS ("
        "SELECT target AS bot, json_extract(detail,'$.runtime') AS runtime, max(rowid) AS seq "
        "FROM events WHERE action IN ('agent_subscription.provider_removed','agent_subscription.owner_left',"
        "'agent_subscription.cleared_on_move') GROUP BY target,runtime) "
        "SELECT r.bot,r.runtime,b.slug,b.display_name FROM removed r JOIN bots b ON b.id=r.bot AND b.state='active' "
        "WHERE NOT EXISTS (SELECT 1 FROM agent_subscriptions s WHERE s.bot=r.bot AND s.runtime=r.runtime) "
        "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.action='agent_subscription.cleared' "
        "AND e.target=r.bot AND e.rowid>r.seq AND json_extract(e.detail,'$.runtime')=r.runtime) "
        "ORDER BY r.seq DESC"
    )
    items: list[IssueItem] = []
    while len(items) < DIAGNOSTIC_LIMIT and (rows := cursor.fetchmany(DIAGNOSTIC_LIMIT)):
        access = auth.bot_accesses(c, who, sorted({row["bot"] for row in rows}))
        items.extend(
            {
                "bot": row["bot"],
                "name": row["display_name"] or row["slug"],
                "text": f"{row['display_name'] or row['slug']} · {RUNTIME_LABELS.get(row['runtime'], row['runtime'])}",
                "fixes": [_fix("Open agent settings", "#/bot/" + row["slug"] + "/settings")],
            }
            for row in rows
            if access[row["bot"]]["read"]
        )
    items = items[:DIAGNOSTIC_LIMIT]
    if items:
        return _check("paid_by_unset", "Paid by unset", "warn", "An admin can assign a provider.", items=items)
    return None


def agent_ops(who):
    """Agent Ops on its own run: it fixes what Health finds, so it reads the page as an admin does (versions, models,
    every computer). Never a secret: those reads stay refused to every bot (backend/app_view.py API_READS_REFUSED)."""
    return who.role == "bot" and who.actor == H.bot_actor(H.FLEET_MAINTAINER)


def view(c, who, settings, auth, github, config, filing=False, updates_stuck=frozenset(), include_storage=True):
    # `filing` is Check health's read (maintenance_steps/check_health.py `_page_findings`). Its two offline checks, computers and
    # waiting, then describe only the computers no silent-computer finding reports: computer_silent files the silent ones.
    # `updates_stuck` (that read's runner_versions.stuck): computers whose update has its own finding (update_stuck). The
    # checks it covers (computers, waiting, queue, version, cloud) read the fleet without them, counts included; the
    # others (a full disk, say) still see them.
    # `include_storage=False` is for a caller that reads only `checks`: the owner's storage totals sum every stored file.
    if who.role != "bot":
        _person(who)
    kind = "owner" if who.role == "owner" else "admin" if auth.bot_admin(who) or ops_health_reader(who) else who.role
    full = kind in ("owner", "admin")
    online = runner_online.online_rows(c)
    online_ids = {r["id"] for r in online}
    loads = _prime_claims(c, settings)
    limits = usage_limits.company(c)  # one, so the spend of every period is summed once for all the bots
    computers = _computers(c, online, settings, limits)
    waiting, slow, stuck_rows = _waiting(c, online_ids, settings, limits, loads, skip=updates_stuck)
    # A bot onboarding for a day is stuck too, unless something else already holds it (backend/setup_stuck.py).
    listed = {row["bot"] for row in stuck_rows}
    stuck_rows += [row for row in setup_stuck.stuck(c) if row["bot"] not in listed]
    if not full and stuck_rows:  # someone who is not an administrator hears only about the bots they may read
        readable = auth.bot_accesses(c, who, [row["bot"] for row in stuck_rows])
        stuck_rows = [row for row in stuck_rows if readable.get(row["bot"], auth.FULL)["read"]]
    blocked = _stuck(c, stuck_rows, online_ids, who, full, auth, loads=loads)
    on_fallback, limited, carrying = _fallbacks(c, settings, loads) if kind != "bot" else ([], [], set())
    if not full and (on_fallback or limited):  # the same rule as `stuck`: only bots the caller may read
        readable = auth.bot_accesses(c, who, sorted({row["bot"] for row in on_fallback + limited}))
        on_fallback = [row for row in on_fallback if readable.get(row["bot"], auth.FULL)["read"]]
        limited = [row for row in limited if readable.get(row["bot"], auth.FULL)["read"]]
    failed, failures = _failed(c)
    checks = []
    if wait := _payer_waits(c, who, auth, loads, settings):
        checks.append(wait)
    if not filing and not who.support and who.role in ("owner", "human"):
        if plans := _plans_needing_connection(c, who, full):
            checks.append(plans)
    if full and not who.support and (lost := _lost_payers(c, who, auth)):
        checks.append(lost)
    # What bots run on when it is not what they are set to: two reviewers set to different models that both run on
    # the Gateway are not independent, and a person reads that here.
    if running_on := _fallback_lines(c, settings, on_fallback, carrying):
        checks.append(
            _check(
                "on_fallback",
                "What agents run on",
                "info",
                running_on,
                [_fix("Open Providers", "#/settings/providers")],
            )
        )
    from . import task_privacy

    refused, queued = [], refused_queues(c, settings, loads)
    # One access check for every refused bot, and one query a chunk of jobs for their oldest queued messages.
    readable = auth.bot_accesses(c, who, sorted({row['bot'] for row in queued})) if queued else {}
    queued = [row for row in queued if readable.get(row['bot'], auth.FULL)['read']]
    found = {}
    for part in H.chunks(sorted({row['job'] for row in queued})):
        for job in c.execute(
            # The message's id alone: readable_messages checks each stored message by it, not the copy given.
            "SELECT j.id AS job_id, j.bot_id AS job_bot, m.id FROM jobs j JOIN messages m ON m.id=j.message_id "
            f"WHERE j.id IN ({','.join('?' * len(part))}) AND j.state='queued' AND j.held=0",
            part,
        ):
            found[(job['job_id'], job['job_bot'])] = job
    msgs = [found[(row['job'], row['bot'])] for row in queued if (row['job'], row['bot']) in found]
    shown = {m['id'] for m in task_privacy.readable_messages(c, who.actor, msgs)} if msgs else set()
    for row in queued:
        msg = found.get((row['job'], row['bot']))
        if msg is None or msg['id'] not in shown:
            continue
        refused.append(
            {
                **row,
                'text': f"{row['name']}: oldest queued job refused for over 12 hours; {row['reason']}.",
                'fixes': [_fix(*RUNS)],
            }
        )
    if refused:
        checks.append(
            _check(
                'queue_refused',
                'Queued work refused over 12 hours',
                'warn',
                _diagnostic_summary('Queued jobs need attention.', refused),
                items=refused,
            )
        )
    if (full or kind == "bot") and (latency := runner_route_latency(c)):
        checks.append(latency)
    if full:
        from . import org_turns

        incident = org_turns.saved(c, org_turns.INCIDENT)
        if incident.get('opened_at'):
            # in_use / warning / stop come from admission. The fixer's saved finding already holds the detailed
            # queue classification; rebuilding a fleet snapshot on every Health poll is not needed here.
            value = org_turns.admission(c)
            # The turn fixer's finding (backend/turn_fixer.py) once it has run: one per incident, rewritten in place.
            found = (incident.get('finding') or {}) if incident.get('active') else {}
            text = (
                (
                    found.get('text')
                    or f"{value['in_use']} company turns in use; warning {value['warning']}, stop {value['stop']}."
                )
                + ' '
                + (
                    'Incident opened ' + _clock(incident['opened_at'])
                    if incident.get('active')
                    else 'Incident resolved ' + _clock(incident.get('resolved_at', ''))
                )
            )
            fixes = [_fix(*COMPUTERS)]
            # Items share the shape of every other check's (bot, name, text, fixes) so issue lists can sort and
            # show them; a resolved incident is an ok summary with no items, like any other clear check.
            items = (
                [
                    {
                        "bot": "",
                        "name": "Company turns",
                        "text": text,
                        "incident": incident['id'],
                        "opened_at": incident['opened_at'],
                        "at_stop": bool(incident.get('at_stop')),
                        "in_use": value['in_use'],
                        "warning": value['warning'],
                        "stop": value['stop'],
                        "finding": found or None,
                        "task_id": incident.get('task_id'),
                        "fixes": fixes,
                    }
                ]
                if incident.get('active')
                else []
            )
            checks.append(
                _check(
                    'company_turns',
                    'Company turns',
                    'warn' if incident.get('active') else 'ok',
                    text,
                    fixes,
                    items=items,
                )
            )
    if full and (listening := _listening(c, settings)):
        checks.append(listening)
    storage = storage_settings(c, settings)
    if full and storage.blob_bucket:
        health = c.execute("SELECT * FROM service_health WHERE service='blob-copy'").fetchone()
        detail = json.loads(health["detail"] or "{}") if health else {}
        write_health = c.execute("SELECT detail FROM service_health WHERE service='blob-s3'").fetchone()
        write_detail = json.loads(write_health["detail"] or "{}") if write_health else {}
        location = storage.blob_bucket + ("/" + storage.blob_prefix if storage.blob_prefix else "")
        if write_detail.get("error") and write_detail.get("location") == location:
            checks.append(
                _check(
                    "blob_storage",
                    "File storage",
                    "warn",
                    write_detail["error"],
                    [_fix("Storage", "https://github.com/ticoteam/tico/blob/main/docs/files.md#storage")],
                )
            )
        elif detail.get("running") or detail.get("error"):
            summary = f"Moving files to S3: {detail.get('done', 0)} of {detail.get('total', 0)}"
            if detail.get("error"):
                summary += ". " + detail["error"]
            checks.append(_check("blob_storage", "File storage", "bad" if detail.get("error") else "info", summary))
    if full and not storage.blob_bucket and not settings.loopback and not settings.demo and not settings.rehearsal:
        checks.append(
            _check(
                "blob_storage",
                "File storage",
                "info",
                "Files are on this computer's disk. A file store (S3) is recommended.",
                [_fix("Storage", "https://github.com/ticoteam/tico/blob/main/docs/files.md#storage")],
            )
        )
    # Connection health belongs to the person; only the Team owner may see another person's.
    for row in c.execute("SELECT actor,metadata FROM granola_connections"):
        meta = json.loads(row["metadata"])
        if meta.get("needs_signin") and (row["actor"] == who.actor or who.role == "owner"):
            checks.append(
                _check(
                    "granola:" + row["actor"],
                    "Granola",
                    "warn",
                    "Granola needs sign-in again",
                    [_fix("Open Meetings", "#/meetings")],
                )
            )

    if full:
        notice = config.get("update") or {}
        if notice.get("scheduled"):  # Tico support's update of this hosted server (backend/hosted_updates.py)
            checks.append(
                _check(
                    "version",
                    "Version",
                    "info",
                    f"Tico will update this server to {_v(notice['scheduled'])} when idle.",
                    [_fix("What is new", "#/changelog")],
                )
            )
        elif notice.get("available") and notice.get("managed"):  # Tico runs this server's updates (TICO_UPDATES)
            checks.append(
                _check(
                    "version",
                    "Version",
                    "info",
                    f"{_v(notice.get('latest'))} is out. You are on {_v(releases.version())}. "
                    "Tico updates this server.",
                    [_fix("What is new", "#/changelog")],
                )
            )
        elif notice.get("available"):
            checks.append(
                _check(
                    "version",
                    "Version",
                    "warn",
                    f"{_v(notice.get('latest'))} is available. You are on {_v(releases.version())}.",
                    [_fix("Update", click="#new-version"), _fix("What is new", "#/changelog")],
                )
            )
        else:
            checks.append(
                _check(
                    "version",
                    "Version",
                    "ok",
                    f"Running {_v(releases.version())}, the latest we know of."
                    if notice.get("latest")
                    else f"Running {_v(releases.version())}.",
                )
            )
        # The image this server started from was not built from its release's tag (backend/flight.py).
        from .flight import last_start

        start = last_start(c)
        state = (start or {}).get("provenance")
        if state in ("mismatch", "modified") and start.get("version") == releases.version():
            checks.append(
                _check(
                    "image",
                    "Release image",
                    "warn",
                    f"This server's code differs from the published {_v(start['version'])} image."
                    if state == "modified"
                    else f"This image says {_v(start['version'])} but was built from commit "
                    f"{str(start.get('commit'))[:7]}, not the published release.",
                )
            )

    notice = access.bot_access_notice(c) if kind == "owner" else None
    if notice:
        # Stays until the owner dismisses it or saves any bot's access: the change reset every bot to Open.
        checks.append(
            _check(
                "bot_access",
                "Agent access",
                "info",
                str(notice.get("message") or ""),
                [_fix("Open agents", "#/settings", "bots")],
            )
        )

    # A go-live waiting for its computer to get the repository finishes by itself (backend/go_live.py); until then
    # the bot is placed but not on. Seen by the owner and admins, and by a person who manages that bot.
    from .go_live import EXPIRY_DAYS, waiting as waiting_go_lives

    pending = waiting_go_lives(c, who, auth, full)
    if pending:
        checks.append(
            _check(
                "go_live_waiting",
                "Going live",
                "info",
                "; ".join(
                    f"{_bot_name(c, bot)} is waiting for {computer} to get its repository (since {since})"
                    for bot, computer, since in pending[:3]
                )
                + ("" if len(pending) <= 3 else f"; and {len(pending) - 3} more")
                + f". Tico turns each on when its computer has the repository; after {EXPIRY_DAYS} days "
                "it stops and tells the person who asked.",
                [_fix("Open agents", "#/settings", "bots")],
            )
        )
    withheld = _withheld(c, settings) if full else {}
    if withheld:
        checks.append(_history_check(c, withheld))
    unpublished = _unpublished(c, withheld) if full else []
    if unpublished:
        checks.append(
            _check(
                "publish",
                "Agent history",
                "warn",
                "Some agents' history is not on GitHub yet: "
                + "; ".join(f"{_bot_name(c, bot)} ({why})" for bot, why in unpublished[:3])
                + ("." if len(unpublished) <= 3 else f"; and {len(unpublished) - 3} more."),
                [_fix("Open agents", "#/settings", "bots")],
            )
        )
    denied = (_reported(c, DENIED_WARNING) + _reported(c, OLD_DENIED_WARNING)) if full else []
    if denied:
        checks.append(
            _check(
                "claude_denies",
                "Claude Code permissions",
                "warn",
                "; ".join(f"{_bot_name(c, bot)}: {DENIED_WARNING}{rest}" for bot, rest in denied[:3])
                + ("." if len(denied) <= 3 else f"; and {len(denied) - 3} more."),
                [_fix("Open agents", "#/settings", "bots")],
            )
        )
    if full:
        from . import webhooks

        hooks = webhooks.health_summary(c)
        said = []
        if hooks["failed"]:
            said.append(
                "gave up on events for "
                + ", ".join(hooks["failed"][:3])
                + (f" and {len(hooks['failed']) - 3} more" if len(hooks["failed"]) > 3 else "")
            )
        if hooks["flaky"]:
            said.append("more than half of the attempts to " + ", ".join(hooks["flaky"][:3]) + " failed")
        if hooks["disabled"]:
            said.append("turned off " + ", ".join(hooks["disabled"][:3]) + " after five days of failed attempts")
        if hooks["skipped"]:
            said.append(
                f"{hooks['skipped']} events skipped endpoints past the limit of {webhooks.MAX_PER_EVENT} per event"
            )
        if said:
            checks.append(
                _check(
                    "webhooks",
                    "Outgoing webhooks",
                    "warn",
                    "In the last 24 hours Tico " + "; ".join(said) + ".",
                    [_fix("Open webhooks", "#/tools/webhooks")],
                )
            )
    if full:
        checks.extend(_harness_denies_checks(c, settings))
    if full:
        from .worktrees import current_error, finished_and_retired, statuses

        usage, failing, kept = {}, [], []
        for row in statuses(
            c,
            c.execute(
                "SELECT t.owner_id,t.status AS task_status,l.* FROM task_links l JOIN tasks t ON t.id=l.task_id "
                "WHERE l.kind='worktree' AND l.state<>'removed'"
            ),
        ):
            detail = json.loads(row['detail'] or '{}')
            bot = H.actor_id(row['owner_id'])
            usage[bot] = usage.get(bot, 0) + (0 if row['state'] == 'retired' else detail.get('size_mb', 0))
            if not finished_and_retired(row) and (error := current_error(row['state'], detail)):
                failing.append((bot, error))
            elif row['state'] == 'present' and detail.get('backup_error'):
                failing.append((bot, str(detail['backup_error'])))  # still usable, but only on this disk
            # A restore that found a folder at the checkout's path moved it beside it (runner-rs move_aside).
            if found := KEPT_BY_RESTORE.match(str(detail.get('restore_source') or '')):
                kept.append((bot, posixpath.join(posixpath.dirname(row['path'] or ''), found[1])))
        names = _bot_names(c, [bot for bot, _ in failing + kept])  # one read for the bots named, not one a worktree
        errors = [names[bot] + ': ' + error for bot, error in failing]
        notes = [f'{names[bot]}: kept earlier files of a task in {where}' for bot, where in kept]
        if usage:
            checks.append(
                _check(
                    'worktrees',
                    'Task worktrees',
                    'warn' if errors else 'ok',
                    '; '.join(errors[:3])
                    if errors
                    else '; '.join(
                        [f'{_bot_name(c, bot)}: {size:g} MB' for bot, size in sorted(usage.items())] + notes[:3]
                    ),
                    [_fix('Open tasks', '#/tasks')],
                )
            )
        # A task waiting for room for a worktree is waiting, not failing (backend/worktree_waits.py). Named by bot
        # and repository only: a private task's title is not everyone's.
        from .worktree_waits import waiting as worktree_waiting

        if waits := worktree_waiting(c):

            def age(since):
                now = datetime.now(timezone.utc)
                minutes = int(max(0, (now - (H.parse_ts(since) or now)).total_seconds()) // 60)
                return minutes_words(minutes)

            checks.append(
                _check(
                    'worktree_waits',
                    'Waiting for a worktree',
                    'info',
                    '; '.join(
                        f"{H.actor_name(c, w['owner'])}: {w['repo']}, {'setting up' if w['state'] == 'reserved' else 'no room'} "
                        f"for {age(w['created_at'])} ({w['reason']})"
                        for w in waits[:3]
                    )
                    + ('.' if len(waits) <= 3 else f'; and {len(waits) - 3} more.'),
                    [_fix('Open tasks', '#/tasks')],
                )
            )
        # What freed a place lately, and why (backend/worktrees.py released_event): finished work releasing its
        # tree is the normal way room comes back, so it is said, not warned about.
        since = H.shift(H.now(), hours=-24)
        reasons = {}
        for (reason,) in c.execute(
            "SELECT json_extract(detail,'$.reason') FROM events WHERE action='worktree.released' AND created_at>=?",
            (since,),
        ):
            reasons[reason or 'cleanup'] = reasons.get(reason or 'cleanup', 0) + 1
        if reasons:
            checks.append(
                _check(
                    'worktrees_released',
                    'Worktrees released (24 h)',
                    'info',
                    '; '.join(f'worktree released: {reason} ({n})' for reason, n in sorted(reasons.items())) + '.',
                    [_fix('Open tasks', '#/tasks')],
                )
            )
    if full and (missing_tools := _missing_tool_credentials(c, online_ids)):
        checks.append(
            _check(
                "tool_credentials",
                "Tool credentials",
                "warn",
                "Missing Credential: "
                + "; ".join(f"{tool} on {label}" for tool, label in missing_tools[:5])
                + ("." if len(missing_tools) <= 5 else f"; and {len(missing_tools) - 5} more."),
                [_fix("Open Keys", "#/tools/keys?show=credentials"), _fix("Open Computers", "#/settings", "devices")],
            )
        )
    if full and (reserved := reserved_credentials(c, who, tuple(settings.credential_admins or ()), auth)):
        checks.append(
            _check(
                "reserved_credentials",
                "Credential names",
                "warn",
                "Agents run without these credentials, because Tico keeps their variable names for itself: "
                + "; ".join(f"{name} ({env}) for {_bot_name(c, bot)}" for name, env, bot in reserved[:5])
                + ("." if len(reserved) <= 5 else f"; and {len(reserved) - 5} more.")
                + " Give each a variable name that does not start with TICO_, DYLD_ or LD_.",
                [_fix("Open Keys", "#/tools/keys?show=credentials")],
            )
        )
    lacking = missing_repositories(c, online_ids) if full else []
    if lacking:
        checks.append(
            _check(
                "repositories",
                "Agent repositories",
                "bad",
                "Agents cannot run because their computer has no repository for them: "
                + "; ".join(
                    f"{_bot_name(c, bot)} on {label}: {why}. {repository_fix(c, bot, label, settings.github_owner, why)[1]}"
                    for bot, label, why in lacking[:3]
                )
                + ("." if len(lacking) <= 3 else f"; and {len(lacking) - 3} more."),
                [_fix("Open agents", "#/settings", "bots")],
            )
        )
    copies = failed_repository_copies(c, online_ids) if full else []
    if copies:
        checks.append(
            _check(
                "repository_copies",
                "Repository copies",
                "warn",
                "A computer could not copy a repository its agents work in: "
                + "; ".join(f"{repository} on {label}: {why}" for label, repository, why in copies[:3])
                + ("" if len(copies) <= 3 else f"; and {len(copies) - 3} more")
                + ". Restart that computer's runner to retry now.",
                [_fix("Open Computers", "#/settings", "devices")],
            )
        )
    if unreviewed := _unreviewed_runs(c, who, auth):
        checks.append(unreviewed)
    fixes = [_fix("Add a computer", "#/settings", "devices")] if full else []
    # Cloud machines Tico stopped for credit are not offline: the company is out of credit (task #423).
    from .cloud_machines import credit_stopped

    credit = credit_stopped(c)
    # The bots waiting behind them: offline ones (waiting) and cloud ones whose machine has the problem (stuck_rows).
    credit_bots = {row["bot"] for row in waiting + stuck_rows if row.get("runner_id") in credit}
    # A machine stopped for credit did not drop on its own: no silent-computer finding or restart advice names it.
    silent = (
        [x for x in silent_computers(c) if x["id"] not in credit and x["id"] not in updates_stuck]
        if waiting or filing
        else []
    )
    reported = {x["id"] for x in silent} if filing else set()  # the silent computers' own finding names their outage
    counted = [x for x in computers if x["id"] not in reported and x["id"] not in updates_stuck]
    fleet_online = [r for r in online if r["id"] not in updates_stuck]  # the computers check counts its fleet alone
    named_computers = []  # the computers this check says are offline (what a filed finding describes)
    held = [x for x in counted if not x["online"] and x["id"] in credit]
    if not computers:
        checks.append(_check("computers", "Computers", "bad", "No computer is set up. Agents need one to run.", fixes))
    elif held:
        off = [x for x in counted if not x["online"] and not x["resting"] and x["id"] not in credit]
        named_computers = [x["id"] for x in off + held]  # its text names both: a stuck one among them clears it
        down = [x["label"] for x in off]
        # Computer names are shown to everyone who reads this check, as the offline line on main always did.
        stopped_names = [x["label"] for x in held]
        summary = (
            "Stopped: out of credit."
            if not fleet_online and not down
            else f"{len(fleet_online)} of {len(counted)} online."
            + (" Offline: " + ", ".join(down) + "." if down else "")
            + " Stopped, out of credit: "
            + ", ".join(stopped_names)
            + "."
        )
        more = (
            f"Tico stopped {_listing(stopped_names)} because the "
            f"company is out of credit. {_plural(len(credit_bots), 'agent')} waiting. Add credit and they start again; "
            "restarting them does not help."
        )
        computer_fixes = [_fix("Open Computers", "#/settings", "devices")] if full and down else []
        # Agents read one cloud_credit item with the whole cause (fleet check), the person one short line.
        items = [
            {"bot": "", "name": "Out of credit", "text": more, "fixes": _credit_fixes(c, kind), "kind": "cloud_credit"}
        ]
        if down:
            items.append({"bot": "", "name": "Computers", "text": summary, "fixes": computer_fixes})
        checks.append(_check("computers", "Computers", "bad", summary, computer_fixes + _credit_fixes(c, kind), items))
    elif not counted:
        pass  # filing only: every computer that is offline is silent, and its own finding files the outage
    elif not fleet_online and not any(x["resting"] for x in counted) and not reported:
        named_computers = [x["id"] for x in counted]
        checks.append(
            _check(
                "computers",
                "Computers",
                "bad",
                "Every computer is offline.",
                [_fix("Open Computers", "#/settings", "devices")] if full else [],
            )
        )
    elif off := [x for x in counted if not x["online"] and not x["resting"]]:
        named_computers = [x["id"] for x in off]
        checks.append(
            _check(
                "computers",
                "Computers",
                "warn",
                f"{len(fleet_online)} of {len(counted)} online. Offline: " + ", ".join(x["label"] for x in off) + ".",
                [_fix("Open Computers", "#/settings", "devices")] if full else [],
            )
        )
    else:
        asleep = sum(1 for x in computers if x["resting"])
        checks.append(
            _check(
                "computers",
                "Computers",
                "ok",
                " ".join(
                    ([f"{_plural(len(fleet_online), 'computer')} online."] if fleet_online else [])
                    + ([f"{_plural(asleep, 'cloud machine')} stopped until work comes."] if asleep else [])
                ),
            )
        )

    from .performance import load_statuses, recent_overloads
    from .start_places import MEMORY_HOLD, NOT_REPORTING, computer_hold, hold_rows
    from .cloud_machines import resting as resting_machines

    resting_ids = resting_machines(c)
    computer_loads = load_statuses(c, [computer["id"] for computer in computers])  # one read for every computer
    rows = hold_rows(c, [computer["id"] for computer in computers])  # and their runner rows, once
    for computer in computers:
        # A stuck updater already has a finding with this queue and the specific recovery.
        if (full or kind == "bot") and computer["id"] not in updates_stuck:
            # A wait over TURNS_WAIT_MINUTES is a look, not Fine (#3967), with its oldest wait's own fix.
            late = turns_late(computer["turn_counts"])
            where = wait_reasons.say(late["code"])[1] if late and late.get("code") else COMPUTERS
            if late and late.get("home") and late.get("code") in wait_reasons.HOME_CODES:
                # One computer holds the checkouts or saved sessions: the fix opens it.
                found = c.execute("SELECT label FROM runners WHERE id=?", (late["home"],)).fetchone()
                where = wait_reasons.open_computer(late["home"], found["label"]) if found else where
            checks.append(
                _check(
                    "turns:" + computer["id"],
                    "Turns",
                    "warn" if late else "ok",
                    computer["label"] + ": " + computer["turn_summary"],
                    # An agent reading its own Health gets the same fix as an administrator (AC-9).
                    [_fix(*where)],
                )
            )
        # Its last boot's load cannot hold a machine that is asleep on purpose.
        hold = None
        if computer["id"] not in resting_ids:
            hold = computer_hold(c, computer["id"], status=computer_loads[computer["id"]], row=rows.get(computer["id"]))
            if not hold:
                # Runner-local memory admission still reports a wait when diagnostics are off.
                local_memory = next(
                    (w['reason'] for w in computer['turn_counts']['waits'] if w['reason'].startswith(MEMORY_HOLD)), None
                )
                if local_memory:
                    hold = local_memory, local_memory
        if hold:
            words = (
                "overloaded now (CPU or memory above 90% for five minutes)."
                if hold[0] == "computer busy"
                else "not reporting: its last sample is over two minutes old."
                if hold[0] == NOT_REPORTING
                else f"{hold[1]}: new starts wait until pressure is below 5%."
                if "pressure" in hold[1]
                else f"{hold[1]}: new starts wait until it is below 80%."
            )
            checks.append(
                _check(
                    "runner_load:" + computer["id"],
                    "Load",
                    "warn",
                    f"{computer['label']}: {words}",
                    [_fix("Open Computers", "#/settings", "devices")],
                )
            )

    if full:
        from .start_places import over_limits

        # A bot running more turns than its "Turns at once": the claim and the start place both refuse at the limit, so
        # this is a lowered limit its running turns still exceed, or a start that got past the check.
        over = over_limits(c)
        names = _bot_names(c, [bot for bot, _, _ in over])
        for bot, count, limit in over:
            checks.append(
                _check(
                    "turn_limit:" + bot,
                    "Turn limit",
                    "warn",
                    f"{names[bot]} has {count} turns at once, over its limit of {limit}. Most often the limit was "
                    "lowered while these turns ran: no new turn of it starts, and this clears as they end. If it stays "
                    "after they have ended, the limit is not holding.",
                    [_fix(*BOT_SETTINGS)],
                )
            )
        overloads = recent_overloads(c, [computer["id"] for computer in computers])
        from .cloud_machines import disk_words

        cloud_disks = disk_words(c)  # a cloud machine grows to a bigger size instead
        awake = {x["id"] for x in computers if x["online"] and x["id"] not in resting_ids}
        falls, sweeps = health_compute.disk_falls(c, awake), health_compute.empty_sweeps(c, awake)
        if row := health_compute.pool_membership(c):
            checks.append(row)
        for computer in computers:
            disk = computer.get("disk") or {}
            cloud = cloud_disks.get(computer["id"])
            if cloud is not None:
                # A cloud machine's own reading since it last started; none when it rests or has not read since.
                disk = {**disk, **cloud["disk"]} if cloud["disk"] and computer["id"] not in resting_ids else {}
            total, free = disk.get("total_bytes"), disk.get("free_bytes")
            sessions = (computer.get("disk") or {}).get("session_worktrees") or []
            for row in sessions:
                share = row["bytes"] / total if isinstance(total, int) and total > 0 else 0
                if row["count"] <= SESSION_WORKTREES_MAX and share <= SESSION_WORKTREES_DISK_SHARE:
                    continue
                of_disk = f", {100 * share:.0f}% of its disk" if share else ""
                checks.append(
                    _check(
                        f"session_worktrees:{computer['id']}:{row['bot']}",
                        "Session worktrees",
                        "warn",
                        f"{computer['label']}: {row['name']} has {row['count']} session worktrees taking "
                        f"{row['bytes'] / 1024**3:.1f} GB{of_disk}. An agent is meant to hold at most "
                        f"{SESSION_WORKTREES_MAX}; each is a full checkout of its repository. Finished tasks' worktrees "
                        "go by themselves; if the count keeps growing, the agent's open tasks are piling up there.",
                        [_fix("Open Computers", "#/settings", "devices")],
                    )
                )
            if isinstance(total, int) and total > 0 and isinstance(free, int) and 1 - free / total > 0.85:
                cleanup = disk.get("cleanup") or {}
                done = (
                    f" Its own clean-up at {cleanup.get('at', '')[11:16]} UTC freed "
                    f"{(cleanup.get('freed_bytes') or 0) / 1024**3:.1f} GB; what is left is not safe for it to remove."
                    if cleanup.get("still_low")
                    else ""
                )
                if done and cleanup.get("blocked"):
                    kept = cleanup["blocked"][0]
                    done += (
                        f" The most it kept: {kept['count']} {kept['kind'].replace('_', ' ')} "
                        f"({kept['cause'].replace('_', ' ')}, {kept['bytes'] / 1024**3:.1f} GB)."
                    )
                if sessions:
                    top = sessions[0]
                    done += (
                        f" {top['name']}'s {top['count']} session worktrees take {top['bytes'] / 1024**3:.1f} GB of it."
                    )
                advice = (cloud or {}).get("advice") or (
                    "Free space on this computer; for Docker, run `docker image prune -a` to remove unused images. "
                    "The update retries when space frees."
                )
                checks.append(
                    _check(
                        "disk:" + computer["id"],
                        "Disk space",
                        "warn",
                        f"{computer['label']}: disk is {100 * (1 - free / total):.0f}% full "
                        f"({free / 1024**3:.1f} GB free).{done} " + advice,
                        [_fix("Open Computers", "#/settings", "devices")],
                    )
                )
            if computer["id"] in awake and (
                row := health_compute.disk_headroom(
                    computer, disk, falls.get(computer["id"]), sweeps.get(computer["id"], 0)
                )
            ):
                checks.append(row)
            # Diagnostics only: an overload is shown here and on the computer's Performance page; nothing acts on it.
            from .performance import describe

            overload = overloads[computer["id"]]
            if overload:
                checks.append(
                    _check(
                        "performance:" + computer["id"],
                        "Load",
                        "warn",
                        f"{computer['label']}: {'overloaded now' if not overload['ended_at'] else 'was overloaded'}"
                        f" ({describe(overload, lambda bot: _bot_name(c, bot, DELETED_BOT))}).",
                        [_fix("Open Performance", "#/computers/" + computer["id"] + "/performance")],
                    )
                )
            container = computer.get("container_exec") or {}
            if computer["online"] and container.get("ok") is False:
                checks.append(
                    _check(
                        "container_exec:" + computer["id"],
                        "Containers",
                        "warn",
                        f"{computer['label']} ({computer['owner_id']}): containers do not start "
                        f"({container.get('error') or 'failed'}). Restart Docker there; agent container work stalls until then.",
                        [_fix("Open Computers", "#/settings", "devices")],
                    )
                )
            left = (computer.get("compute") or {}).get("residue") or 0
            if computer["online"] and left:
                checks.append(
                    _check(
                        "compute_residue:" + computer["id"],
                        "Docker jobs",
                        "warn",
                        f"{computer['label']}: a Docker job left {left} container{'s' if left != 1 else ''}, volumes or "
                        "networks behind without its label, so no Docker job runs there. Remove them on that computer "
                        "and it takes Docker jobs again by itself.",
                        [_fix("Open Computers", "#/settings", "devices")],
                    )
                )
            engine = computer.get("engine") or {}
            if computer["online"] and engine.get("name") == "python":
                checks.append(
                    _check(
                        "engine:" + computer["id"],
                        "Runner",
                        "warn",
                        f"{computer['label']} runs the Python runner, which Tico no longer ships. "
                        "Update this computer.",
                        [_fix("Open Computers", "#/settings", "devices")],
                    )
                )
            if computer["online"] and (computer.get("github_auth") or {}).get("ok") is False:
                checks.append(
                    _check(
                        "github_auth:" + computer["id"],
                        "GitHub sign-in",
                        "warn",
                        f"{computer['label']}: GitHub sign-in failed ({computer['github_auth'].get('error') or 'HTTP 401'}). "
                        "Agents there cannot open pull requests. Check the GitHub connection.",
                        [
                            _fix("Open GitHub settings", "#/tools/github"),
                            _fix("Open Computers", "#/settings", "devices"),
                        ],
                    )
                )
            if computer["online"] and (computer.get("browser_launch") or {}).get("ok") is False:
                checks.append(
                    _check(
                        "browser_launch:" + computer["id"],
                        "Browser",
                        "warn",
                        f"{computer['label']}: browser does not start ({computer['browser_launch'].get('error') or 'failed'}). "
                        "Agents there cannot run browser checks. Update the computer, or install the browser's system libraries.",
                        [_fix("Open Computers", "#/settings", "devices")],
                    )
                )
        wanted = _wanted_runtimes(providers.load(c, settings))
        held_plans = _plans_held(computers)
        # Signed in by the computer's own login or by the company's plan given to it (`ready` on each runtime row).
        signed = next(
            (r["name"] for x in computers if x["online"] for r in x["runtimes"] if r["name"] in wanted and r["ready"]),
            "",
        )
        gateway_runs = next(
            (r["name"] for x in computers if x["online"] for r in x["runtimes"] if r["gateway_covered"]),
            "",
        )
        # Covered by agent subscriptions: every active bot that would need a computer login for a wanted
        # runtime has an agent_subscriptions row instead, and the runtime is installed on an online computer.
        sub_ok = _subscription_runtimes(c, computers, wanted, settings) if not signed else ""
        rejected = _rejected(computers)
        if not wanted:
            checks.append(
                _check(
                    "models",
                    "Models",
                    "warn",
                    "No AI provider is chosen yet.",
                    [_fix("Open Providers", "#/settings/providers")],
                )
            )
        elif online and not signed and sub_ok and _has_working_subscription(c, sub_ok, loads):
            checks.append(
                _check(
                    "models",
                    "Models",
                    "ok",
                    f"{_harness_name(sub_ok)} runs on your AI subscriptions.",
                )
            )
        elif online and not signed and sub_ok:
            checks.append(
                _check(
                    "models",
                    "Models",
                    "bad",
                    f"Your {_harness_name(sub_ok)} subscription needs to be reconnected.",
                    [_fix("Open Providers", "#/settings/providers")],
                )
            )
        elif online and not signed and rejected:
            checks.append(
                _check(
                    "models",
                    "Models",
                    "bad",
                    _rejected_summary(rejected),
                    _rejected_fixes(c, settings, rejected),
                )
            )
        elif online and not signed and held_plans:
            # Its plans are there but at their limit: Computer plans at their limit says which and what to give it.
            checks.append(
                _check(
                    "models",
                    "Models",
                    "bad",
                    "No online computer can run your model now: the plans it is given are at their usage limit.",
                    [_fix("Open Providers", "#/settings/providers")],
                )
            )
        elif online and not signed and gateway_runs:
            # Its bots' turns run on the Tico AI Gateway until the subscription is signed in (models_preset.gateway_line).
            checks.append(
                _check(
                    "models",
                    "Models",
                    "ok",
                    f"Agents run on Tico AI Gateway until {_harness_name(gateway_runs)} is signed in.",
                )
            )
        elif online and not signed:
            checks.append(
                _check(
                    "models",
                    "Models",
                    "bad",
                    "No online computer is signed in to your model.",
                    [_fix("Open Computers", "#/settings", "devices")],
                )
            )
        elif signed and rejected:
            checks.append(
                _check(
                    "models",
                    "Models",
                    "warn",
                    f"{_harness_name(signed)} is signed in on another computer. " + _rejected_summary(rejected),
                    _rejected_fixes(c, settings, rejected),
                )
            )
        elif signed:
            checks.append(_check("models", "Models", "ok", f"{_harness_name(signed)} is signed in."))
        else:
            checks.append(_check("models", "Models", "unknown", "Nothing to check until a computer is online."))

    if (held := _plans_held(computers)) and not full:
        # This company-wide check gives members a count; it does not tie saved plans to other people's computers.
        checks.append(
            _check(
                "computer_plan_held",
                "Computer plans at their limit",
                "bad",
                f"{_plural(len(held), 'computer waits', 'computers wait')} for a model plan at its usage limit. "
                "Ask an owner or admin to check Settings > Providers.",
                [_fix("Open Providers", "#/settings/providers")],
            )
        )
    elif held:
        # Every plan a computer is given is at its usage limit: name the plan, the limit and its reset, and the one
        # change that runs its turns now. It needs no sign-in, so it is not in Computer sign-in below.
        checks.append(
            _check(
                "computer_plan_held",
                "Computer plans at their limit",
                "bad",
                "; ".join(f"{problem}. {fix}." for problem, fix in held[:5])
                + ("" if len(held) <= 5 else f" And {len(held) - 5} more."),
                [_fix("Open Providers", "#/settings/providers")],
            )
        )
    if full and (unsigned := _needs_sign_in(computers)):
        checks.append(
            _check(
                "computer_signin",
                "Computer sign-in",
                "warn",
                "; ".join(
                    f"{label}: sign in to {providers.RUNTIME_LABELS.get(runtime, runtime)}"
                    for label, runtime, _ in unsigned[:5]
                )
                + ("." if len(unsigned) <= 5 else f"; and {len(unsigned) - 5} more.")
                + " Sign in on an agent’s Computer tab (Agent Ops can start it). To use a saved key, add or replace "
                "it in Settings > Providers and select it under Paid by on the agent.",
                [*_computer_login_fixes(c, settings, unsigned), _fix("Open Providers", "#/settings/providers")],
            )
        )
    # A signed-in API key can be paid and usable, but it never spends a subscription's allowance. Keep this visible
    # before an upgrade moves bots to the computer login, even when none of those bots has queued work yet.
    logins = [
        (computer, runtime)
        for computer in computers
        if computer["online"]
        for runtime in computer["runtimes"]
        if runtime["login_warning"] or runtime["login_unavailable"]
    ]
    if logins:
        unavailable = any(runtime["login_unavailable"] for _, runtime in logins)
        summary = (
            "; ".join(
                f"{computer['label']} / {_harness_name(runtime['name'])}: "
                + (
                    "agents depend on an unavailable computer login. "
                    + (
                        runtime['login_problem'] + ". Check this tool on an agent’s Computer tab"
                        if runtime['login_problem']
                        else "Sign in or switch account on an agent’s Computer tab"
                    )
                    if runtime["login_unavailable"]
                    else runtime["login_warning"]
                )
                for computer, runtime in logins[:5]
            )
            + (f"; and {len(logins) - 5} more." if len(logins) > 5 else "")
            if full
            else f"{_plural(len(logins), 'computer login')} used by agents {'needs' if len(logins) == 1 else 'need'} attention. Ask a computer operator to check an agent’s Computer tab."
        )
        checks.append(
            _check(
                "computer_logins",
                "Computer logins used by agents",
                "bad" if unavailable else "warn",
                summary,
                _computer_login_fixes(
                    c, settings, ((computer["label"], runtime["name"], computer["id"]) for computer, runtime in logins)
                )
                if full
                else [],
            )
        )
    # The Tico AI Gateway's word on the company's key, for the owner who manages the connection: 80% of the month's cap
    # used, the cap reached, or the key revoked (backend/gateway_connection.py).
    from .queue_refusals import gateway_credit_hold
    from clients.gateway import PAUSED_MESSAGE

    if kind == "owner" and gateway_credit_hold(c):
        checks.append(_check("gateway", "Tico AI Gateway", "bad", PAUSED_MESSAGE, _credit_fixes(c, kind)))
    elif kind == "owner" and (gateway := gateway_connection.health(c, settings)):
        checks.append(
            _check(
                "gateway",
                "Tico AI Gateway",
                gateway["status"],
                gateway["summary"],
                [_fix("Open Providers", "#/settings/providers")],
            )
        )
    # Webhooks waiting at Tico Gateway that this server is not collecting (backend/hook_relay.py).
    if kind == "owner" and (relay := hook_relay.health(c, settings)):
        checks.append(
            _check(
                "hook_relay",
                "Webhooks through Tico Gateway",
                relay["status"],
                relay["summary"],
                [_fix("Open Providers", "#/settings/providers")],
            )
        )
    # Sleep when idle is on but Tico could not be asked to stop this server (backend/sleep_idle.py).
    if kind == "owner" and (sleep := sleep_idle.health(c, settings)):
        checks.append(
            _check(
                "sleep_idle",
                "Sleep when idle",
                sleep["status"],
                sleep["summary"],
                [_fix("Open Computers", "#/settings", "devices")],
            )
        )
    # Tico HQ's nightly billing check, on the Tico team's own install only (the one server holding HQ's read-only staff
    # key): each mismatch, and a check that missed a night or cannot be read, red (backend/billing_check.py).
    if kind == "owner":
        checks.extend(billing_check.health(c, settings))
    if full and (versions := runner_versions.health_check([x for x in computers if x["id"] not in updates_stuck])):
        checks.append(versions)
    from .cloud_machines import health as cloud_health

    cloud = cloud_health(c, settings, skip=updates_stuck) if full else None
    # Cloud bots whose machine has the problem are in stuck_rows, not waiting; a bot that is not on its own cloud
    # machine (one on the shared machine) is in waiting, so both are counted in credit_bots and left out here.
    waiting_here = [w for w in waiting if w.get("runner_id") not in reported and w.get("runner_id") not in credit]
    named_waiting = sorted({w["runner_id"] for w in waiting_here if w.get("reason") == "computer_offline"})
    silent_here = [x for x in silent if x["id"] not in reported]
    waiting_status, waiting_reasons = "ok", []
    if credit_bots:
        waiting_status = "bad"
        waiting_reasons.append(f"{_plural(len(credit_bots), 'agent')} waiting: out of credit.")
    if waiting_here:
        names = ", ".join(w["name"] for w in waiting_here[:5])
        # Work piling up behind a computer that stopped checking in is an outage even while another computer is up.
        stopped = "".join(
            f" {x['label'] if full else 'A computer'} has not checked in for {minutes_words(x['minutes'])} "
            f"with {_silent_words(x)}."
            for x in silent_here[:3]
        )
        waiting_status = "bad" if silent_here or not online or credit_bots else "warn"
        waiting_reasons.append(
            f"{_plural(len(waiting_here), 'agent')} cannot run because {'its' if len(waiting_here) == 1 else 'their'} "
            "computer is offline" + (f": {names}." if full else ".") + stopped
        )
    if cloud:
        waiting_status = "bad" if "bad" in (waiting_status, cloud["status"]) else cloud["status"]
        waiting_reasons.append(cloud["summary"])
    checks.append(
        _check(
            "waiting",
            "Agents waiting",
            waiting_status,
            " ".join(waiting_reasons) if waiting_reasons else "Every active agent has a computer that is up.",
            ([_fix("Open Computers", "#/settings", "devices")] if full and (waiting_here or cloud) else [])
            + (_credit_fixes(c, kind) if credit_bots else []),
        )
    )
    # An offline computer (or none) is "Bots waiting"; this check is everything else, so one cause is one item.
    held = {w["bot"] for w in waiting}
    # A bot stuck in onboarding has its own check below ("Onboarding not finished"). A quarantined bot is Agent Ops's to
    # review, so it has its own check (after this one): Settings > Status > Health lists it, the person's status dot does not.
    quarantined = [s for s in blocked if s["bot"] not in held and s["reason"] == "quarantined"]
    blocking = [s for s in blocked if s["bot"] not in held and s["reason"] not in ("setup", "quarantined")]
    busy = [row for row in slow if row["reason"] == "busy"]
    resting = [row for row in slow if row.get("resting")]
    readable = (
        auth.bot_accesses(c, who, [row["bot"] for row in busy + resting]) if (busy or resting) and not full else {}
    )
    busy_rows = _stuck(
        c,
        [
            {**row, "reason": row["wait_reason"], "runtime": ""}
            for row in busy
            if full or readable.get(row["bot"], auth.FULL)["read"]
        ],
        online_ids,
        who,
        full,
        auth,
        loads=loads,
    )
    resting_rows = _stuck(
        c,
        [row for row in resting if full or readable.get(row["bot"], auth.FULL)["read"]],
        online_ids,
        who,
        full,
        auth,
        loads=loads,
    )
    if blocking:
        items = _queue_items(blocking + busy_rows + resting_rows, full, kind == "bot") if full or kind == "bot" else []
        bad = any(s["reason"] not in ("slow", *QUEUE_WAITS) for s in blocking)
        checks.append(
            _check(
                "queue",
                "Stuck agents",
                "bad" if bad else "warn",
                _diagnostic_summary(f"{_plural(len(blocking), 'agent')} with work that is not starting.", items),
                [_fix("Open Runs", "#/settings", "runs")] if full else [],
                items=items,
            )
        )
    elif resting:
        items = _queue_items(resting_rows + busy_rows, full, kind == "bot") if full or kind == "bot" else []
        checks.append(
            _check(
                "queue",
                "Work queueing",
                "info",
                _diagnostic_summary("Work is waiting on purpose.", items),
                [_fix("Open Runs", "#/settings", "runs")] if full else [],
                items=items,
            )
        )
    elif slow and len(busy) == len(slow):
        items = _queue_items(busy_rows, full, kind == "bot") if full or kind == "bot" else []
        checks.append(
            _check(
                "queue",
                "Work queueing",
                "info",
                _diagnostic_summary("Queued behind other work.", items),
                [_fix("Open Runs", "#/settings", "runs")] if full else [],
                items=items,
            )
        )
    elif slow:
        checks.append(
            _check(
                "queue",
                "Work queueing",
                "warn",
                f"{_plural(len(slow), 'agent')} with work waiting more than {QUEUE_MINUTES} minutes"
                + (": " + ", ".join(s["name"] for s in slow[:5]) + "." if full else "."),
                [_fix("Open Runs", "#/settings", "runs")] if full else [],
            )
        )
    else:
        checks.append(_check("queue", "Work queueing", "ok", "No work is waiting long."))
    if quarantined:
        items = _queue_items(quarantined, full, kind == "bot") if full or kind == "bot" else []
        checks.append(
            _check(
                "quarantine",
                "Quarantined agents",
                "bad",
                _diagnostic_summary(
                    f"{_plural(len(quarantined), 'agent')} quarantined; queued work waits until the quarantine clears.",
                    items,
                ),
                [_fix("Open Runs", "#/settings", "runs")] if full else [],
                items=items,
            )
        )
    for slug, name, count, what, oldest in unfinished_setup(c) if full else ():
        checks.append(
            _check(
                "setup:" + slug,
                "Onboarding not finished",
                "warn",
                f"{name} is still onboarding; {_plural(count, what)} waiting since {day_time(oldest)}.",
                [_fix("Open its page", "#/bot/" + slug)],
            )
        )
    if full and (heavy := _token_heavy(c, settings.token_alert_input)):
        checks.append(
            _check(
                "tokens",
                "Token use",
                "warn",
                "; ".join(
                    f"{name}: {_tokens_words(n)} uncached input tokens in 24 h"
                    for name, n in ((_bot_name(c, bot, DELETED_BOT), n) for bot, n in heavy[:5])
                )
                + ("." if len(heavy) <= 5 else f"; and {len(heavy) - 5} more."),
                [_fix("Open Usage", "#/usage")],
            )
        )

    checks.append(
        _never_stuck_check(c, auth.task_sql(c, who) if not (full and filing) else "0", full=full, filing=filing)
    )
    if full:
        checks.append(_claimed_oks_check(c))
        if page_approvers := _page_approvers_check(c):
            checks.append(page_approvers)

    checks.extend(_aged_pr_checks(c, who, auth, full, kind))

    if full and (stuck := watchers.problems(c, online_ids)):
        checks.append(
            _check(
                "watchers",
                "Watchers",
                "warn",
                "; ".join(f"{_bot_name(c, bot)}/{name} {why}" for bot, name, why in stuck[:3])
                + ("." if len(stuck) <= 3 else f"; and {len(stuck) - 3} more."),
                [_fix("Open Runs", "#/settings", "runs")],
            )
        )
    if full and (mixed := inbox_isolation.violations(c, roster(c))):
        checks.append(
            _check(
                "inbox",
                "Inbox agents",
                "warn",
                "A computer kept for inbox agents also runs "
                + "; ".join(f"{v['label']}: {', '.join(v['others'])}" for v in mixed[:3])
                + ". The inbox agents' mail key can open every mailbox, so those agents could read it. "
                "Move them to another computer.",
                [_fix("Open Computers", "#/settings", "devices")],
            )
        )
    from . import browser_commands

    if full and (browser := browser_commands.health_problem(c)):
        checks.append(
            _check("browser_host", "Browser host", "warn", browser, [_fix("Open Computers", "#/settings", "devices")])
        )
    exposed = _mail_key_exposed(c) if full else []
    if exposed:
        checks.append(
            _check(
                "mail_key",
                "Mail key",
                "warn",
                "The company's Google mail key can be read by every agent on "
                + ", ".join(exposed[:3])
                + ". An agent talked into it could read every mailbox. Use a Linux Docker runner with the "
                "current runner.compose.yaml, where the runner keeps the key to itself (docs/mail.md).",
                [_fix("Open Computers", "#/settings", "devices")],
            )
        )
    if full:
        checks.append(_github(c, github, settings))
        if repo_create := _github_repo_create(c, github):
            checks.append(repo_create)
        if workflows := _github_workflows(c, github):
            checks.append(workflows)
        if release_cut := _github_release_cut(c, github):
            checks.append(release_cut)
        if merge_ok := _github_merge_ok(c, github):
            checks.append(merge_ok)
        if edits := _github_workflow_edits(c, github):
            checks.append(edits)
        slack = _slack(c)
        if slack:
            checks.append(slack)
        if sealed := _sealed_secrets(c, settings, github):
            checks.append(sealed)
        checks.append(
            _check("backups", "Backups", "ok", "Demo data: there is nothing to back up.")
            if settings.demo
            else _check("backups", "Backups", "ok", "Rehearsal: backups are off on purpose.")
            if settings.rehearsal
            else _backups(config, settings)
        )
        checks.append(_signin(settings))
        checks.extend(_server_settings(c, settings))
    if full:
        from . import invariants

        checks.extend(invariants.health_checks(c))
    from . import run_diagnostics

    stalled_runs = run_diagnostics.stalled_runs(c, who, auth)
    checks.append(
        _check(
            "stalled_runs",
            "Stalled runs",
            "warn" if stalled_runs else "ok",
            f"{len(stalled_runs)} runs have no heartbeat or event for {run_diagnostics.STALL_MINUTES} minutes."
            if stalled_runs
            else "No stalled runs.",
            [_fix("Open Runs", "#/settings", "runs")] if stalled_runs else [],
        )
    )
    checks.append(
        _check(
            "failed",
            "Failed runs",
            "warn" if failed else "ok",
            f"{_plural(failed, 'run')} failed in the last day." if failed else "No failed runs in the last day.",
            # Runs showing only these failures (backend/views.py runs), so none is lost among the day's other runs.
            [_fix("Open failed runs", FAILED_RUNS)] if failed and full else [],
        )
    )
    return {
        **({"storage": storage_view(c, settings)} if include_storage and kind == "owner" else {}),
        "audience": kind,
        "checks": checks,
        "attention": sum(1 for x in checks if x["status"] in ("warn", "bad")),
        # Checks that could not read what they check: apart from attention, so an agent tells the two apart.
        "unknown": sum(1 for x in checks if x["status"] == "unknown"),
        "offline": {
            "silent": sorted(x["id"] for x in silent),
            "computers": named_computers,
            "waiting": named_waiting,
        },
        "computers": computers if full else _bot_computers(computers) if kind == "bot" else [],
        "waiting": waiting if full else [],
        "slow": slow if full else [],
        "stuck": blocked,
        "on_fallback": on_fallback,
        "limited": limited,
        # Why each one failed is for administrators, who may read every bot's runs; a bot hears which and when.
        "failures": failures
        if full
        else [{k: v for k, v in f.items() if k != "why"} for f in failures]
        if kind == "bot"
        else [],
        "stalled_runs": stalled_runs,
        # To the minute, so an unchanged answer keeps its ETag (backend/json_response.py) between polls.
        "checked": H.now()[:17] + "00.000000Z",
        # The sidebar's notice reads the same fresh answer, so the two never disagree.
        "update": config.get("update") or {},
    }


def _instant(value):
    """A stored or asked-for ISO time as an aware UTC datetime, or None when it is not one. A time without a zone is UTC."""
    try:
        at = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _whole_second(value):
    """A stored time as Health's release history lists it: whole-second UTC, "2026-11-17T08:03:11Z". A value that
    can't be read is passed on as stored."""
    at = _instant(value)
    if at is None:
        return str(value or "")
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def release_history(c, since=None):
    """The releases this server ran and when it first started on each (backend/releases.py `record_start`), oldest
    first, as Health shows them to bots and people: only version and since, whatever else an entry may carry. Each
    since is given to the whole second in UTC ("2026-11-17T08:03:11Z") so the 500-entry history stays within its 30 KB
    guard; the stored record keeps its microseconds. Versions are never shortened. `since` (an ISO time) keeps the
    entries that started at or after it, compared at the stored precision so a fractional cutoff never hides a later
    start in the same second; a malformed one is refused with a 400."""
    stored = releases.history(c)
    if since is not None:
        start = _instant(since)
        if start is None:
            raise Problem("invalid_since", "since must be an ISO time, like 2026-11-17T00:00:00Z", 400)
        stored = [r for r in stored if (at := _instant(r.get("since"))) is not None and at >= start]
    return [{"version": str(r.get("version") or ""), "since": _whole_second(r.get("since"))} for r in stored]


router = api_routing.router()


@router.post("/api/v2/health/bot-access/dismiss")
def dismiss_bot_access(request: Request, body: M.Empty, deps: Injected):
    """The owner has read the note about the retired private/routing lists."""
    store = deps.store
    who = request.state.identity

    def work(c):
        if who.role != "owner":
            raise Problem("forbidden", "Only the owner reads this note", 403)
        access.clear_bot_access_notice(c)
        return {"dismissed": True}

    result = store.mutate(who, request.url.path, request.headers.get("idempotency-key"), body.model_dump(), work)
    return result


@router.get(
    "/api/v2/health",
    **api_v2(
        "Health",
        "getHealth",
        "Checks, computers, services and failures (Agent Ops and Health Monitor see team diagnostics)",
        "Health",
        parameters={
            "since": "An ISO time (2026-11-17T00:00:00Z; no zone means UTC): update.history keeps only the "
            "releases this server started on at or after it. A malformed one is refused with a 400"
        },
        responses={"400": answer_error("invalid_since: since is not an ISO time")},
    ),
)
def read(request: Request, deps: Injected, since: str | None = None):
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    who = request.state.identity
    if who.role != "bot":
        _person(who)
    github = getattr(request.app.state, "github_app", None)
    with store.read_transaction() as c:
        # The release history is checked first, so a malformed `since` costs no health read.
        ran = release_history(c, since)
        # Health reads only these two parts of the config; building all of it cost a changelog parse per poll.
        response = view(
            c,
            who,
            settings,
            auth,
            github,
            {"update": {**hosted_updates.notice(c, settings), "history": ran}, "backup": replication.status()},
        )
        return {**response, "services": team_services(c, who, auth)}


@router.get(
    "/api/v2/health/agents",
    **api_v2(
        "Health",
        "listAgentsRunnable",
        "Whether each active agent the caller may read has a computer and a signed-in model to run on",
        "AgentsRunnable",
    ),
)
def agents_runnable(request: Request, deps: Injected):
    from .readiness import agents

    who = request.state.identity
    _person(who)
    with deps.store.read_transaction() as c:
        access_to = deps.auth.bot_accesses(c, who)
        return {"agents": agents(c, deps.settings, lambda bot: access_to.get(bot, {}).get("read", False))}
