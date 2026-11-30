"""Existing frontend read models over cloud records. Never import the local hub server."""

import hashlib
import json
from copy import deepcopy
import os
import re
from datetime import timezone
from math import ceil
from typing import Any, Literal

import yaml
from fastapi import Query, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response

from clients import gateway, sessions

from . import access as Access
from . import cloud_access, start_places
from . import lifecycle
from . import runner_online
from . import bot_access as A
from . import models as M
from . import changelog as CL
from . import releases
from . import visuals
from . import login_holds, needs_cache, needs_lane, providers, runner_versions, runs
from .runs import LIVE as LIVE_RUN_STATES
from . import personal_tokens, profiles, rooms, team_rules, turns, wake_presets
from . import bot_rows, holds, run_triggers

from . import read_cache, roster_clock
from .store import (
    H,
    P,
    SNAPSHOT_BACKUP_ROWS,
    Problem,
    bot_readiness,
    encode,
    message_page,
    readiness_document,
    repo_url,
)
from . import task_privacy as privacy
from .usage_records import ran_on
from . import task_relations as TR
from . import bot_settings as BS
from .api_contract import api_v2, error
from .api_answers.conversations import Snapshot


MIN_RUNNER_VERSION = (0, 2, 0)
DOC_BOT = "doc-updater"  # the documentation agent: docs questions and doc PR reviews
# the Strategy Owner (backend/strategy_bot.py SLUG): of people, only the owner chats with it
STRATEGY_BOT = "strategy-owner"


def runner_version_supported(value):
    match = re.search(r"(?:^|\s)(\d+)\.(\d+)\.(\d+)(?:\s|$)", str(value or ""))
    return bool(match and tuple(map(int, match.groups())) >= MIN_RUNNER_VERSION)


def since_time(value):
    if not value:
        return None
    match = re.fullmatch(r"(\d+)([dhm])", value)
    if match:
        return H.shift(H.now(), seconds=-int(match[1]) * {"d": 86400, "h": 3600, "m": 60}[match[2]])
    at = H.parse_ts(value)
    if not at:
        raise Problem("date", "Use an ISO date/time or a duration such as 7d", 422)
    # Stored times are UTC to the microsecond and compared as text: "19:36:14Z" sorts after "19:36:14.5Z".
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%f"
    ) + "Z"


ATTEMPT_DETAIL_SQL = "SELECT state,started_at,result,finished_at FROM attempts WHERE id=?"


def prime_attempt_details(c, ids):
    """Read the rows attempt_details asks for, one table at a time, before a page walks each turn."""
    if read_cache.cache(c) is None:
        return
    wanted = [aid for aid in dict.fromkeys(ids) if aid]
    for start in range(0, len(wanted), 250):
        chunk = wanted[start : start + 250]
        marks = ",".join("?" * len(chunk))
        attempts = {
            row["id"]: row
            for row in c.execute(
                f"SELECT id,state,started_at,result,finished_at FROM attempts WHERE id IN ({marks})", chunk
            )
        }
        read_cache.prime(c, ATTEMPT_DETAIL_SQL, {(aid,): attempts.get(aid) for aid in chunk})
        diags = {
            row["attempt_id"]: row
            for row in c.execute(
                "SELECT attempt_id,end_reason,ended_at,last_event,last_event_at,heartbeat_at,stalled_at "
                f"FROM attempt_diagnostics WHERE attempt_id IN ({marks})",
                chunk,
            )
        }
        read_cache.prime(
            c,
            "SELECT end_reason,ended_at,last_event,last_event_at,heartbeat_at,stalled_at "
            "FROM attempt_diagnostics WHERE attempt_id=?",
            {(aid,): diags.get(aid) for aid in chunk},
        )
        snaps = {
            row["attempt_id"]: row
            for row in c.execute(
                f"SELECT attempt_id,at_start,at_end FROM attempt_load_snapshots WHERE attempt_id IN ({marks})", chunk
            )
        }
        read_cache.prime(
            c,
            "SELECT at_start,at_end FROM attempt_load_snapshots WHERE attempt_id=?",
            {(aid,): snaps.get(aid) for aid in chunk},
        )


def attempt_details(c, turn):
    """What a run's attempt row adds to its turn: `state` (run.state, backend/runs.py; None for a turn with no attempt
    row), its diagnostics and load, where its time went (`timings`), and why it failed."""
    attempt = read_cache.one(c, ATTEMPT_DETAIL_SQL, (turn["id"],))
    failed = bool(attempt and attempt["state"] in ("failed", "expired"))
    from .run_diagnostics import metadata
    from .performance import attempt_snapshots, run_timings

    details = {
        "state": runs.state(attempt["state"]) if attempt else None,
        # Ended before its computer started it (a silent lapse, a hand-back): Runs reads "Didn't start".
        "didnt_start": failed and not attempt["started_at"],
        **metadata(c, turn["id"]),
        **attempt_snapshots(c, turn["id"]),
        "timings": run_timings(attempt["result"]) if attempt else None,
    }
    if failed:
        try:
            result = json.loads(attempt["result"] or "{}")
        except (ValueError, TypeError):
            result = {}
        reason = (
            login_holds.failure_line(result)
            or result.get("error")
            or result.get("reason")
            or result.get("message")
            or (
                "Lease expired before completion"
                if attempt["state"] == "expired"
                else "Attempt failed before completion"
            )
        )
        details.update(
            exit=attempt["state"],
            finished_at=attempt["finished_at"] or turn.get("finished_at"),
            failure_reason=login_holds.failure_line(result) or details["end_reason"] or str(reason),
        )
    return details


def failed_attempts(c, who, auth, bot=None, since=None, limit=200):
    readable = auth.bot_accesses(c, who)
    rows = []
    # One bot's runs as their own query text: `? IS NULL OR a.bot=?` would hide attempts_bot_state.
    found = list(
        c.execute(
            "SELECT a.id,a.bot_id,a.started_at,a.created_at,a.finished_at,a.state,a.result,j.message_id FROM attempts a "
            "JOIN jobs j ON j.id=a.job_id WHERE a.state IN ('failed','expired') "
            + ("AND a.bot_id=? " if bot is not None else "")
            + "AND (? IS NULL OR coalesce(a.finished_at,a.created_at)>=?) AND a.trigger IS NULL "
            "ORDER BY coalesce(a.finished_at,a.created_at) DESC LIMIT ?",
            ((bot,) if bot is not None else ()) + (since, since, limit),
        )
    )
    stored = H.prime_messages(c, [row["message_id"] for row in found])
    privacy.prime_messages(c, list(stored.values()))
    from . import threads

    threads.prime_members(c, who, [row["conversation_id"] for row in stored.values()])
    privacy.prime_attempts(c, [row["id"] for row in found])
    prime_attempt_details(c, [row["id"] for row in found])
    for row in found:
        if not (readable.get(row["bot_id"]) or {}).get("read"):
            continue
        message = H.message(c, row["message_id"])
        if not message:
            continue
        try:
            auth.run_conversation(c, who, row["bot_id"], message)
            privacy.require_message(c, who, message)
            privacy.require_attempt(c, who, row["id"])
        except Problem:
            continue
        try:
            result = json.loads(row["result"] or "{}")
        except (ValueError, TypeError):
            result = {}
        reason = (
            login_holds.failure_line(result)
            or result.get("error")
            or result.get("reason")
            or result.get("message")
            or ("Lease expired before completion" if row["state"] == "expired" else "Attempt failed before completion")
        )
        rows.append(
            {
                "id": row["id"],
                "bot": row["bot_id"],
                "started_at": row["started_at"] or row["created_at"],
                "finished_at": row["finished_at"],
                "exit": row["state"],
                "message_id": row["message_id"],
                "failure_reason": str(reason),
                **attempt_details(c, {"id": row["id"], "finished_at": row["finished_at"]}),
            }
        )
    return rows


def computer_details(c, row, who, auth):
    value = dict(row)
    readiness = readiness_document(value.get("readiness"))
    access = auth.bot_accesses(c, who)
    assigned = assignments_by_runner(c)[1].get(row["id"]) or set()
    readiness["bots"] = {
        bot: {k: v for k, v in report.items() if k != "tools"}
        for bot, report in readiness.get("bots", {}).items()
        if bot in assigned and (access.get(bot) or {}).get("read") and isinstance(report, dict)
    }
    from .subscriptions import may_see_accounts, without_accounts, without_usage_attempts

    without_usage_attempts(readiness.get("runtimes") or {})
    if not may_see_accounts(auth, who, value):
        without_accounts(readiness.get("runtimes") or {}, windows=True)
    update = runner_versions.view(runner_versions.load(c).get(row["id"]))
    update["wanted_release"] = runner_versions.target(runner_versions.load(c).get(row["id"]))["version"]
    from .repositories import computer_repositories

    return {
        "repositories": computer_repositories(c).get(row["id"], "unknown"),
        "version": value.get("version") or "",
        "release": update.get("release") or "",
        "last_seen_at": value.get("last_seen_at"),
        "readiness": readiness,
        "update": update,
        "fix": "Open Settings > Computers to retry the update" if update.get("error") else "Open Settings > Computers",
        "services": [],
        "services_scope": "team",
    }


def assignments_by_runner(c):
    """One pass of assignments: {runner_id: [bot, ...]} ordered, and {runner_id: {non-archived bots}}.

    Operations and Computers listing used to SELECT assignments once (or twice) per computer. Cached for the read
    snapshot (`computer_details` asks once per computer); callers only read it.
    """
    from . import read_cache

    values = read_cache.cache(c)
    if values is not None and "views.assignments_by_runner" in values:
        return values["views.assignments_by_runner"]
    ordered, active = {}, {}
    for row in c.execute(
        "SELECT a.runner_id, a.bot, b.state FROM assignments a JOIN bots b ON b.id=a.bot ORDER BY a.bot"
    ):
        ordered.setdefault(row["runner_id"], []).append(row["bot"])
        if row["state"] != "archived":
            active.setdefault(row["runner_id"], set()).add(row["bot"])
    if values is not None:
        values["views.assignments_by_runner"] = (ordered, active)
    return ordered, active


def team_services(c, who, auth):
    if who.role != "owner" and not auth.bot_admin(who):
        return []
    return [
        {
            **dict(r),
            "scope": "team",
            "name": r["service"],
            "text": f"{r['service']}: {r['last_error'] or 'No reported error'}",
            "fix": "Open Health for " + r["service"],
        }
        for r in c.execute("SELECT service,last_succeeded_at,last_error FROM service_health ORDER BY service")
    ]


def roster(c, shared=False):
    return read_cache.value(c, ("roster",), lambda: _roster(c), shared)


def _roster(c):
    row = read_cache.metadata(c, "people")
    if row:
        return P.load(json.loads(row[0]))
    return P.load({"people": H.humans(c)})


def entries(c, github_owner="", shared=False):
    # Built from bot_config alone (follow reads the branch's original's row there too), so it is shared between
    # snapshots until that table changes (backend/roster_clock.py), keyed on the GitHub owner it names repositories by.
    key = ("view_entries", github_owner)
    found = read_cache.value(
        c, key, lambda: roster_clock.shared(c, key, lambda: _entries(c, github_owner)), shared=True
    )
    # A caller that enriches its copy gets its own: read_cache hands out the shared object outside a snapshot too.
    return found if shared else deepcopy(found)


def seat_parents(c, settings, auth, who):
    """{open seat id: where it hangs on the team chart for this caller}, as GET /api/humans draws it
    (backend/lifecycle.py `chart_seats`): GET /api/v2/seats carries the same, so a client that refreshes the seats from
    there still hangs a seat under a closed seat where that seat answered to."""
    from . import strategy_bot

    r, configs = roster(c), entries(c)
    archived = {row["id"] for row in H.bots(c) if row.get("state") == "archived"}
    chart = strategy_bot.chart_entries(c, settings, r, configs, archived, hidden=strategy_bot.hidden_for(c, who))
    access = auth.bot_accesses(c, who)
    return {
        seat["id"]: seat["org_parent"]
        for seat in lifecycle.chart_seats(c, r, chart, archived, lambda slug: access.get(slug, auth.FULL)["see"])
    }


def _entries(c, github_owner=""):
    result = {}
    for row in read_cache.configs(c):
        from .shared_bots import follow

        config = follow(c, row["bot"], json.loads(row["config"]))
        if row["onboarding_state"]:
            config["onboarding_state"] = row["onboarding_state"]
        repo = config.get("repo") or row["repo"] or ("emp-" + (config.get("name") or row["bot"]))
        config.update(
            {
                "description": row["description"] or "",
                "reports_to": row["reports_to"],
                "repo": repo,
                "repo_url": repo_url(repo, github_owner),
            }
        )
        if row["thread_mode"]:
            config["thread_mode"] = row["thread_mode"]
        if row["owner_ids"] is not None:
            config["owner_ids"] = json.loads(row["owner_ids"])
        result[row["bot"]] = config
    return result


def human_only(who):
    if who.role not in ("owner", "human"):
        raise Problem("identity", "This frontend endpoint requires a person", 403)


def person_or_view(who):
    """The page's own start-up reads: a person, or a bot's read-only view of the app (backend/app_view.py), which reads
    them as that bot."""
    if not who.view:
        human_only(who)


# What a bot's read-only view is never offered in /api/me, whatever the bot may do elsewhere.
VIEW_OFF = (
    "can_create_bots",
    "can_add_people",
    "bot_admin",
    "credential_admin",
    "can_see_sql",
    "can_create_tokens",
    "has_tokens",
    "credential_access",
    "mail_access",
    "mover",
)


def may_chat(c, auth, who, bot):
    """Whether the caller may send this bot messages: Write on it (backend/bot_access.py). Who a
    bot "works for" (Can use) no longer decides it."""
    if not auth.bot_access(c, who, bot)["write"]:
        return False
    if who.role == "bot":
        return True
    # The assistant is chatted with in one place only: each person's own Assistant room, through
    # /api/v2/assistant (backend/assistant.py). It has no chat with anyone else and no shared or
    # per-bot chat, so every other route that asks "may I chat with it" says no. The Strategy Owner the
    # same: no person chats with it, their Assistant hands it work; an earlier chat with it anyone had
    # stays readable, read-only.
    return bot not in (auth.settings.assistant_bot, STRATEGY_BOT)


def require_chat(c, auth, who, bot):
    """Write on the bot, and a bot that has a chat of its own (the Assistant has only the room
    /api/v2/assistant gives each person, and no person chats with the Strategy Owner)."""
    auth.require_write(c, who, bot)
    if not may_chat(c, auth, who, bot):
        if bot == STRATEGY_BOT:
            from . import strategy_bot

            raise Problem(
                "forbidden",
                "Nobody chats with the "
                + strategy_bot.name(c)
                + " directly; ask your "
                + auth.settings.assistant_name
                + " (/api/v2/assistant), which hands it the work",
                403,
            )
        raise Problem(
            "forbidden",
            auth.settings.assistant_name + " chats only in your own Assistant "
            "(/api/v2/assistant); message one of your bots here",
            403,
        )


def direct_chat(c, actor, bot):
    """The person's open direct chat with `bot`: kind chat, no task, just the two of them. None when there is none."""
    return next(
        (
            row
            for row in H.conversations_for(c, actor)
            if row["kind"] == "chat"
            and not row.get("task_id")
            and not row["closed_at"]
            and set(row["participants"]) == {actor, "bot:" + bot}
        ),
        None,
    )


def chat_running(c, conversation_id):
    """Whether a turn on this conversation is leased or running now."""
    return bool(
        c.execute(
            "SELECT 1 FROM attempts a JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id "
            "WHERE m.conversation_id=? AND a.state IN ('leased','running') AND a.lease_until>?",
            (conversation_id, H.now()),
        ).fetchone()
    )


def clear_chat_session(c, settings, actor, bot, conversation_id, detail=None):
    """Clear a direct chat's session: a person's Clear (POST /api/employees/{bot}/session/clear) and a topic change
    (backend/topic_change.py) alike. The conversation's epoch moves, so its history starts after the clear; the next
    turn starts a fresh provider thread. The caller checks no turn is running."""
    c.execute(
        "INSERT INTO session_epochs VALUES(?,1,?) ON CONFLICT(conversation_id) DO UPDATE SET "
        "epoch=epoch+1,updated_at=excluded.updated_at",
        (conversation_id, H.now()),
    )
    # Drop the provider pointer so the next turn tries a fresh thread instead of resuming the cleared session.
    config = c.execute(BS.ONE_SQL, (bot,)).fetchone()
    cfg = json.loads(config[0] or "{}") if config else {}
    if config:
        c.execute(
            "DELETE FROM bot_sessions WHERE bot=? AND runtime=? AND model=?",
            (bot, *providers.bot_choice(c, settings, cfg)),
        )
    # This chat's turns continue the bot's thread every direct chat shares: the next turn of any of them
    # starts a new one, while each other chat keeps its own history.
    from .shared_bots import follow
    from . import threads

    room = threads.thread_row(c, conversation_id) or {}
    key = sessions.session_key(
        follow(c, bot, cfg),
        bot,
        None,
        conversation_id,
        room.get("root_id") or conversation_id,
        "private" if threads.private_task_thread(c, room) else threads.audience_class(room),
    )
    if key in (sessions.BOT_THREAD, sessions.PUBLIC_THREAD):
        from .execution import bump_bot_session_epoch  # local: keeps execution out of the selector's fan-in

        bump_bot_session_epoch(c, bot)
    H.event(c, actor, "session.clear", conversation_id, detail)
    # A new session is said in the task's history: a task room's own, or the task of the run that failed (run_triggers).
    reason = (detail or {}).get("reason") or "person_clear"
    task_id = (detail or {}).get("task")
    if not task_id:
        room = c.execute("SELECT task_id FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        task_id = room[0] if room else None
    run_triggers.new_session(c, task_id, reason, actor)


def default_bot(c, settings, agent_ops="botops"):
    """Where work nobody was named for goes: the assistant when the company has set one up,
    else Agent Ops. The assistant is optional (the wizard's "Pick your bots"), and a planned or
    archived one cannot take work, so it must not be the answer then."""
    for slug in (settings.assistant_bot, agent_ops):
        row = H.bot(c, slug)
        if row and row.get("state") not in ("planned", "archived"):
            return slug
    return settings.assistant_bot


def docs_room(conv, who):
    """A person's own "Ask the Librarian" room. Its follow-ups reach the documentation agent
    whether or not the person is one of that bot's assigned users, as the first question did."""
    return (
        conv.get("scope") == rooms.PERSONAL
        and conv.get("owner_id") == who.actor
        and str(conv.get("room_key") or "").startswith("docs:")
        and "bot:" + DOC_BOT in conv["participants"]
    )


def bot_owner_rows(c, registry, slug, people, configs, archived):
    """The people listed as a bot's owners: the creator and co-owners, and its operator. Whoever it reports
    up to and the Admins own it too, without being listed."""
    ids = list(
        dict.fromkeys(
            [
                *A.owner_ids(registry["bot_owners"] if registry else None),
                *([registry["owner_id"]] if registry and registry["owner_id"] else []),
            ]
        )
    )
    return [{"id": i, "name": (P.person(i, people) or {}).get("name") or i} for i in ids]


_VISIBLE_TASK_SQL = f"SELECT * FROM {H.TASKS} tasks WHERE id=? AND (%s)"


def _prime_person_origins(c, visible_sql, ids):
    """The rows person_origin reads, each task as `visible_sql` lets this reader see it or None, checked in one query
    per 500 with that same rule rather than one query per card and ancestor. Returns the ids the rule lets this
    reader see, so the caller needs no second check of them.

    The check answers one row, the readable ids as JSON, and the rows are the snapshot's task rows (H.prime_tasks; Needs
    you has read them all just before). Reading `SELECT *, (rule)` here stepped every row again, each step the GIL given
    up and taken back: on a busy server that waits up to the 5 ms switch interval a row, and a 2 ms read took 50 ms to
    1.4 s on Tico Team."""
    readable = set()
    for part in H.chunks(sorted({tid for tid in ids if tid})):
        found = json.loads(
            c.execute(
                "SELECT json_group_array(id) FROM tasks WHERE id IN (%s) AND (%s)"
                % (",".join("?" * len(part)), visible_sql),
                part,
            ).fetchone()[0]
        )
        readable.update(found)
        if read_cache.cache(c) is not None:
            H.prime_tasks(c, found, with_tags=False)
            # The row `SELECT * FROM tasks WHERE id=? AND (rule)` answers: the task's row as stored, or None.
            rows = {tid: read_cache.one(c, H.TASK_SQL, (tid,)) for tid in found}
            read_cache.prime(
                c, _VISIBLE_TASK_SQL % visible_sql, {(tid,): dict(rows[tid]) if rows.get(tid) else None for tid in part}
            )
    return readable


def prime_list_origins(c, visible_sql, rows):
    """Before person_origin runs for each row of a task list: the list's rows were read under `visible_sql` in this
    snapshot, so they stand for that rule's answer as they are; their ancestry is read a level at a time and the
    ancestors off the page are read under the same rule, so a long list walks no chain one query at a time."""
    if read_cache.cache(c) is None or not rows:
        return
    read_cache.prime(c, _VISIBLE_TASK_SQL % visible_sql, {(row["id"],): row for row in rows})
    TR.prime_ancestry(c, [row["id"] for row in rows])
    # Only rows whose requester is not a person walk their ancestors (person_origin).
    chain = {tid for row in rows if not H.is_human(row.get("requester_id")) for tid in TR.ancestors(c, row["id"])}
    _prime_person_origins(c, visible_sql, chain - {row["id"] for row in rows})


def person_origin(c, row, visible_sql, me=None):
    """The person a task traces back to: its requester when that is a person, else the nearest ancestor's.
    `visible_sql` is the reader's task rule (Auth.task_sql), so the walk stops at a task they may not open and
    the order never says what it holds. `me`'s own to-do (they asked themselves) does not count: it would lift
    their whole list over every bot. None for work bots made for themselves or each other."""

    def readable(tid):
        return read_cache.one(c, _VISIBLE_TASK_SQL % visible_sql, (tid,))

    if not row or not readable(row["id"]):
        return None
    if me and row.get("requester_id") == row.get("owner_id") == me:
        return None
    if H.is_human(row.get("requester_id")):
        return row["requester_id"]
    from .task_relations import ancestors

    for tid in ancestors(c, row["id"]):
        parent = readable(tid)
        if not parent:
            return None
        if H.is_human(parent["requester_id"]):
            return parent["requester_id"]
    return None


def fleet_snapshot(c, auth, identity, task_view):
    """One live, actor-scoped control-plane snapshot for Tico's private room."""
    privacy.snapshot(c)
    principal = auth.tico_principal(c, identity)
    access = auth.bot_accesses(c, principal)
    bot_list = H.bots(c)
    allowed = {row["id"] for row in bot_list if access.get(row["id"], auth.FULL)["write"]}
    task_rows = [
        dict(t) for t in c.execute(f"SELECT {privacy.STATUS_TASK_SELECT} FROM tasks WHERE {privacy.STATUS_TASKS_SQL}")
    ]
    bot_tasks = {}
    for task in task_rows:
        for actor in {task["owner_id"], task["requester_id"]}:
            if H.is_bot(actor):
                bot_tasks.setdefault(H.actor_id(actor), []).append(task)
    statuses = {s["bot"]: dict(s) for s in c.execute("SELECT * FROM bot_status")}
    queued = {}
    from .privacy_index import ReadIndex

    index = ReadIndex(c, principal)
    for m in c.execute(
        "SELECT m.*,j.bot_id,j.attempt_id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.state='queued'"
    ):
        if (
            not dict(m).get("deleted_at")
            and not dict(m).get("deleted")
            and index.message(m["id"], m["conversation_id"], m["refs"], m["in_reply_to"])
            and (not m["attempt_id"] or index.attempt(m["attempt_id"]))
        ):
            queued[m["bot_id"]] = queued.get(m["bot_id"], 0) + 1
    # One pass for every live attempt: the per-bot SELECT below used to pay once per writable bot.
    now = H.now()
    live_by_bot = {}
    for row in c.execute(
        "SELECT id,bot_id,state,started_at,lease_until,created_at FROM attempts "
        "WHERE state IN ('leased','running') AND lease_until>? ORDER BY created_at DESC",
        (now,),
    ):
        live_by_bot.setdefault(row["bot_id"], []).append(row)
    # machine() / presence used to re-SELECT assignment+agent rows once per readable bot; Health already primes.
    shown = [row["id"] for row in bot_list if row["id"] in allowed and access.get(row["id"], auth.FULL)["read"]]
    prime_machines(c, shown)
    bots = []
    for row in bot_list:
        slug = row["id"]
        if slug not in allowed:
            continue
        if not access.get(slug, auth.FULL)["read"]:
            # A bot the person may only send requests to: its name and that it exists, not its work.
            bots.append(
                {
                    "id": slug,
                    "slug": row["slug"],
                    "name": row["display_name"],
                    "state": row["state"],
                    "focus": "",
                    "task_id": None,
                    "online": None,
                    "ready": None,
                    "queued": None,
                    "active_run": None,
                    "active_runs": 0,
                }
            )
            continue
        # Fleet only exposes focus/task identity, so counters/approval scans are unnecessary.
        source = {k: v for k, v in statuses.get(slug, {}).items() if k not in ("open_tasks", "needs_human")}
        status = privacy.status(c, principal, source, tasks=bot_tasks.get(slug, [])) or {}
        location = machine(c, slug)
        # A bot with task lanes can have several turns out; the newest is the one shown, beside the count.
        active = [a for a in live_by_bot.get(slug, ()) if index.attempt(a["id"])]
        attempt = active[0] if active else None
        bots.append(
            {
                "id": slug,
                "slug": row["slug"],
                "name": row["display_name"],
                "state": status.get("state") or row["state"],
                "focus": status.get("focus") or "",
                "task_id": status.get("task_id"),
                "online": location["online"],
                "ready": location["ready"],
                "queued": queued.get(slug, 0),
                "active_run": {
                    "id": attempt["id"],
                    "state": runs.state(attempt["state"]),
                    "started_at": attempt["started_at"],
                    "lease_until": attempt["lease_until"],
                }
                if attempt
                else None,
                "active_runs": len(active),
            }
        )
    tasks = []
    for row in H.tasks(c, status=H.ACTIVE_STATUSES, visible=auth.task_sql(c, principal)):
        actors = (row["owner_id"], row["requester_id"])
        relevant = principal.actor in actors or any(
            str(actor).startswith("bot:") and H.actor_id(actor) in allowed for actor in actors
        )
        if not relevant:
            continue
        tasks.append(
            {
                k: row.get(k)
                for k in ("id", "title", "owner_id", "requester_id", "status", "due_at", "note", "updated_at")
            }
        )
    items = needs_shown(c, auth, principal, task_view)
    return {
        "actor": principal.actor,
        "as_of": H.now(),
        "bots": bots,
        "tasks": tasks,
        "needs_you": items,
    }


def install_views(app, store, auth, mutate, task_view):
    def visible_turns(c, who, bot=None, limit=200, failed_since=None):
        """The runs `who` may read, newest first; with `failed_since`, only each job's failed try since then
        (runs.failed), the list Health's Failed runs opens."""
        auth.domain(who)
        readable = None
        if bot:
            if not H.bot(c, bot):
                raise Problem("not_found", "Bot not found", 404)
            auth.require_read(c, who, bot)
        else:
            readable = {slug for slug, level in auth.bot_accesses(c, who).items() if level["read"]}
        rows, failed = [], None
        if failed_since is None:
            turns = H.turns(c, bot, limit=limit)
        else:
            failed = {r["id"] for r in runs.failed(c, failed_since, limit=limit)[1]}
            turns = [turn for turn in (H.turn(c, aid) for aid in failed) if turn and bot in (None, turn["bot"])]
        for turn in turns:
            if readable is not None and turn["bot"] not in readable:
                continue
            message = H.message(c, turn["message_id"])
            if not message:
                continue
            try:
                auth.conversation(c, who, message["conversation_id"])
                privacy.require_message(c, who, message)
                privacy.require_attempt(c, who, turn["id"])
            except Problem:
                continue
            rows.append((turn, message))
        for attempt in failed_attempts(c, who, auth, bot, since=failed_since, limit=limit):
            if failed is None or attempt["id"] in failed:
                rows.append((attempt, H.message(c, attempt["message_id"])))
        rows.sort(key=lambda item: item[0].get("started_at") or "", reverse=True)
        return rows[:limit]

    def run_view(turn, c=None, made=None):
        turn = {**turn, **attempt_details(c, turn)} if c else turn
        started, finished = H.parse_ts(turn.get("started_at")), H.parse_ts(turn.get("finished_at"))
        duration = max(0, round((finished - started).total_seconds())) if started and finished else None
        success = turn.get("exit") == "completed"
        # A live run (runs.LIVE) has no result yet: no exit code and no finished time, not a failure ending at its start.
        live = turn.get("state") in LIVE_RUN_STATES
        if made is None and c is not None:
            made = ran_on(c, [turn["id"]])[turn["id"]]
        return {
            "id": turn["id"],
            "bot": turn["bot"],
            "employee": turn["bot"],
            "issue": None,
            "state": turn.get("state"),
            "outcome": turn.get("exit"),
            "failure_reason": turn.get("failure_reason") or "",
            "didnt_start": bool(turn.get("didnt_start")),
            **{
                k: turn.get(k)
                for k in ("end_reason", "ended_at", "last_event", "last_event_at", "stalled", "stalled_at")
            },
            "finished_at": None if live else turn.get("finished_at") or turn.get("started_at"),
            "exit": None if live else 0 if success else 1,
            "duration_s": duration,
            "output_tokens": turn.get("output_tokens"),
            "cost_usd": turn.get("est_cost_usd"),
            "resumed": False,
            "fallback": made["fallback"] if made else None,
            "ran_on": made,
            "load_start": turn.get("load_start"),
            "load_end": turn.get("load_end"),
        }

    def employee_rows(c, who):
        people, configs = roster(c), entries(c, store.settings.github_owner)
        bots = H.bots(c)
        archived = {row["id"] for row in bots if row.get("state") == "archived"}
        registries = {r["bot"]: r for r in read_cache.configs(c)}
        from .browser_exit import bot_exits

        exits = bot_exits(c)  # the computer each bot browses through, when one is set
        goals = {}
        for bot, conversation in c.execute("SELECT bot,conversation_id FROM chat_goals WHERE status='active'"):
            goals.setdefault(bot, []).append(conversation)
        company = providers.load(c, store.settings)
        from . import cloud_machines

        # Each bot's cloud machine, own or shared, Tico Cloud only (backend/cloud_machines.py): one read for every bot.
        cloud_rows = cloud_machines.visible_rows(c) if cloud_machines.offered(c, store.settings) else None
        # Each bot's last finished run, one attempts_bot_settled seek per bot rather than a sort of every run there is.
        latest_run = {
            slug: tid
            for slug, tid in c.execute(
                "SELECT b.id,(SELECT t.id FROM attempts t WHERE t.bot_id=b.id AND t.settled_at IS NOT NULL "
                "ORDER BY t.settled_at DESC,t.id DESC LIMIT 1) FROM bots b"
            )
            if tid
        }
        from .usage_records import ran_on

        run_views = ran_on(c, list(latest_run.values()))
        latest_models = {}
        for slug, turn_id in latest_run.items():
            segments = run_views[turn_id].get("segments") or []
            families = {part["family"] for part in segments if part.get("family")}
            family = (
                next(iter(families)) if len(families) == 1 and all(part.get("family") for part in segments) else None
            )
            models = list(dict.fromkeys(part.get("model") for part in segments if part.get("model")))
            latest_models[slug] = (
                family,
                ", ".join((providers.MODEL_BY_ID.exact(model) or {}).get("label") or model for model in models),
            )
        rows = []
        access = auth.bot_accesses(c, who)
        # The viewer's own access to each bot, {see, read, write, manage}, from the teammate rules in one pass (the
        # `my_access` a row shows). The gates below still read `access`, which applies the same rules.
        from . import teammate_access

        mine = teammate_access.levels_many(c, who, ["bot:" + bot["id"] for bot in bots], auth=auth)
        # What the loop reads per bot, read for every bot at once: its computer and its declared configuration from
        # the rows above.
        shown = [
            bot["id"] for bot in bots if bot.get("state") != "archived" and access.get(bot["id"], auth.FULL)["see"]
        ]
        prime_machines(c, [slug for slug in shown if access.get(slug, auth.FULL)["read"]])
        from .shared_bots import _json as config_of

        def declared(slug):
            row = registries.get(slug)
            return config_of(row["config"]) if row else {}

        from .report_order import positions

        places = positions(c)  # its place among its manager's reports on the chart, when someone set one
        # The Material Symbol a bot's avatar wears: its own, else its template's. A bot made from a `kind: helper` card
        # serves a person, and the UI shows it with the built-ins, apart from the org chart.
        from .onboarding import helper_templates, template_icons

        icons, helpers = template_icons(store.settings), helper_templates(store.settings)
        # Where each bot hangs on the chart; the Strategy Owner switch moves it there and nowhere else
        # (backend/strategy_bot.py). A person who hid the Strategy Owner from their chart sees nothing moved, and its row
        # says so (`chart_hidden`).
        from . import strategy_bot

        hide_strategy = strategy_bot.hidden_for(c, who)
        chart = strategy_bot.chart_entries(c, store.settings, people, configs, archived, hidden=hide_strategy)
        bare = True  # a bot's bare person id in reports_to is that person (backend/people.py)

        def icon_of(config):
            return str(config.get("icon") or "") or icons.get(str(config.get("template") or ""), "")

        def helper(config):
            return str(config.get("template") or "") in helpers

        from .chat_goals import readable_active

        for bot in bots:
            slug = bot["id"]
            level = access.get(slug, auth.FULL)
            mine_level = mine.get("bot:" + slug) or {**level, "manage": False}
            if bot.get("state") == "archived" or not level["see"]:
                continue
            registry = registries.get(slug)
            # Who may manage the bot (`Auth.bot_manager`), with the audiences and its owners when they may.
            pid = H.actor_id(who.actor)
            manager = who.role == "owner" or (
                who.role == "human"
                and (
                    auth.bot_admin(who)
                    or (registry and (registry["owner_id"] == pid or pid in A.owner_ids(registry["bot_owners"])))
                    or P.manages(pid, "bot", slug, people, configs, archived, bare)
                )
            )
            policy = {"can_manage": manager, "bot_owners": bot_owner_rows(c, registry, slug, people, configs, archived)}
            if manager:
                policy["access_policy"] = A.document(registry["access"] if registry else None)
            if not level["read"]:
                # Seen, not read: the name, role, who runs it, who it reports to. Its
                # configuration, routines, machine and goals are its activity.
                reports = (configs.get(slug, {}) or {}).get("reports_to") or ""
                if reports and not str(reports).startswith("human:") and not access.get(reports, auth.FULL)["see"]:
                    reports = ""
                rows.append(
                    {
                        "id": bot["id"],
                        "slug": bot["slug"],
                        "name": bot["slug"],
                        "display_name": bot["display_name"],
                        "state": bot["state"],
                        "status": bot["state"],
                        "description": (configs.get(slug, {}) or {}).get("description") or "",
                        "reports_to": reports,
                        "my_access": mine_level,
                        **policy,
                        "private_tasks_default": H.private_tasks_default(c, "bot:" + slug, declared),
                        "team": P.team_of(slug, configs, people),
                        "org_parent": P.org_parent("bot", slug, people, chart, archived, bare),
                        **strategy_bot.chart_hidden_row(slug, hide_strategy),
                        "report_position": places.get("bot:" + slug),
                        "owner_id": registry["owner_id"] if registry else None,
                        "is_branch": bool((configs.get(slug) or {}).get("shared_from")),
                        "users": [P.brief(p) for p in P.primary_users(slug, people, configs)],
                        "icon": icon_of(configs.get(slug, {}) or {}),
                        "helper": helper(configs.get(slug, {}) or {}),
                        "can_chat": level["write"] and slug not in (auth.settings.assistant_bot, STRATEGY_BOT),
                    }
                )
                continue
            config = configs.get(slug, {})
            # Configuration contains connector requirements, never connector credentials.
            config = {k: v for k, v in config.items() if k not in ("cwd", "env", "token", "secrets")}
            location = machine(c, slug)
            # Read-only, for the quiet runtime label beside a bot's name; empty when nothing resolves.
            try:
                resolved_runtime, resolved_model = providers.resolve(company, config)
            except providers.ProviderError:
                resolved_runtime = resolved_model = ""
            resolved_provider = (providers.MODEL_BY_ID.get(resolved_model or "") or {}).get("provider", "")
            resolved_provider_label = providers.PROVIDER_BY_ID.get(resolved_provider, {}).get("label", "")
            resolved_model_label = (providers.MODEL_BY_ID.get(resolved_model or "") or {}).get(
                "label"
            ) or resolved_model
            latest_family, latest_model = latest_models.get(slug, (None, ""))
            show_latest = bool(latest_model) and (not latest_family or latest_family != resolved_provider)
            own = bool(providers._named(config.get("runtime")) or providers._named(config.get("model")))
            # The effort it runs at, said beside the model on hover; empty when the bot has none.
            resolved_effort = (
                str(config.get("reasoning_effort") or config.get("effort") or bot.get("effort") or "")
                if resolved_runtime
                else ""
            )
            rows.append(
                {
                    **config,
                    "resolved_runtime": resolved_runtime,
                    "resolved_model": resolved_model,
                    "resolved_model_label": resolved_model_label,
                    "resolved_provider": resolved_provider_label,
                    "resolved_effort": resolved_effort,
                    "latest_runtime_model": latest_model if show_latest else "",
                    "latest_runtime_provider": providers.PROVIDER_BY_ID.get(latest_family, {}).get("label")
                    if show_latest and latest_family
                    else "Unknown provider"
                    if show_latest
                    else "",
                    "model_source": "" if not resolved_runtime else "bot" if own else "company",
                    "id": bot["id"],
                    "slug": bot["slug"],
                    "name": bot["slug"],
                    "display_name": bot["display_name"],
                    "state": bot["state"],
                    "status": bot["state"],
                    "private_tasks_default": H.private_tasks_default(c, "bot:" + slug, declared),
                    "host": "keeper",
                    "tasks": "hub",
                    "has_repo": location["ready"],
                    "turns_at_once": start_places.bot_limit(config),
                    "team": P.team_of(slug, configs, people),
                    "org_parent": P.org_parent("bot", slug, people, chart, archived, bare),
                    **strategy_bot.chart_hidden_row(slug, hide_strategy),
                    "report_position": places.get("bot:" + slug),
                    "owner_id": registry["owner_id"] if registry else None,
                    "revision": registry["revision"] if registry else None,
                    "goals": (registry["goals"] if registry else "") or "",
                    "goal_active": readable_active(c, auth, who, slug, goals.get(slug, [])),
                    **location,
                    "browser_exit": exits.get(slug),
                    "users": [P.brief(p) for p in P.primary_users(slug, people, configs)],
                    "icon": icon_of(config),
                    "helper": helper(config),
                    # What Settings and the branch editor show and pick from (backend/wake_presets.py).
                    "wake": wake_presets.waits(config),
                    "profile": profiles.effective(config),
                    "my_access": mine_level,
                    **policy,
                    "can_chat": level["write"] and slug not in (auth.settings.assistant_bot, STRATEGY_BOT),
                    # Onboarding or Active, and whether this person may mark onboarding complete (backend/lifecycle.py).
                    "stage": lifecycle.stage(config.get("onboarding_state")),
                    "can_complete_onboarding": (
                        lifecycle.stage(config.get("onboarding_state")) == lifecycle.ONBOARDING
                        and lifecycle.may_complete(auth, c, who, slug)
                    ),
                    "cloud_machine": None
                    if cloud_rows is None or location.get("agent")
                    else cloud_machines.shown(
                        slug, cloud_rows.get(slug), bool(location.get("machine")), cloud_rows.get(cloud_machines.SHARED)
                    ),
                }
            )
        return rows

    @app.get("/api/me")
    def me(request: Request):
        who = request.state.identity
        person_or_view(who)
        with store.read() as c:
            r = roster(c)
            person = P.person(H.actor_id(who.actor), r) or {}
            # Sign-in needs chat choices, not every bot's routines, machine and setup state.
            access = auth.bot_accesses(c, who)
            bots = [
                row["id"]
                for row in H.bots(c)
                if row["state"] != "archived"
                and row["id"] not in (store.settings.assistant_bot, STRATEGY_BOT)
                and access.get(row["id"], auth.FULL)["see"]
                and access.get(row["id"], auth.FULL)["write"]
            ]
            from .credentials import administrator, can_open, has_removable_loose_key
            from .onboarding import client_features, config_view
            from . import channel_hooks

            admins = store.settings.credential_admins
            credential_access = can_open(c, who, admins)
            role = auth.company_role(who)
            domains_ = Access.company_domains(c, store.settings, auth.owner_email)
            return {
                **person,
                "id": H.actor_id(who.actor),
                "email": who.email or person.get("email"),
                "company_role": role,
                "can_create_bots": Access.can_create_bots(person, role),
                "can_add_people": Access.can_add_people(person, role, domains_),
                "company_domains": domains_,
                "member_bot_limit": Access.load_access(c, store.settings)["member_bot_limit"],
                "role": "owner" if who.role == "owner" else "viewer",
                "registered": True,
                "chat_bots": bots,
                "developer": P.is_developer(H.actor_id(who.actor), r),
                "bot_admin": auth.bot_admin(who),
                "owner_id": auth.owner_id(c),
                "config": {**config_view(c, store.settings, who), "features": client_features(request.app)},
                "credential_admin": administrator(c, who, admins),
                # The SQL page: the owner's, and the Admins' unless the owner's rule says otherwise.
                "can_see_sql": who.role == "owner" or (auth.bot_admin(who) and team_rules.load(c)["admin_sql"]),
                "can_create_tokens": personal_tokens.can_create(c, auth, who),
                "has_tokens": personal_tokens.has_live(c, who),
                "proxy_session": who.via_proxy,
                "sign_in_name": auth.sign_in_name(request.headers) if who.via_proxy else "",
                "credential_access": credential_access,
                "credential_remove_access": not credential_access and has_removable_loose_key(c, who),
                "mail_access": channel_hooks.mail().can_access(c, who),
                # may move any task on the board
                "mover": who.role == "owner" or H.can_move(c, who.actor),
            } | (
                {key: False for key in VIEW_OFF} | {"read_only_view": True, "name": H.actor_name(c, who.actor)}
                if who.view
                else {}
            )

    @app.get("/api/employees")
    def employees(request: Request):
        person_or_view(request.state.identity)
        # One snapshot from the start, so read_cache serves the roster, configs and access rows once.
        with store.read_transaction() as c:
            from . import teammate_access

            # The people and groups this caller may not see are not named on a bot either.
            return teammate_access.redact_bots(
                c, request.state.identity, employee_rows(c, request.state.identity), auth
            )

    @app.get("/api/humans")
    @app.get("/api/people", deprecated=True)  # rc.1 Letters list (ui/app/inboxes-letters.ts)
    def people(request: Request):
        who = request.state.identity
        person_or_view(who)
        with store.read() as c:
            r, configs = roster(c), entries(c)
            from . import people_photos

            archived = {row["id"] for row in H.bots(c) if row.get("state") == "archived"}
            bare = True  # a bot's bare person id in reports_to is that person (backend/people.py)
            view = P.org_view(r, configs, archived, bare_people=bare)
            # The Strategy Owner switch hangs the Heads' groups under it on the chart (backend/strategy_bot.py).
            from . import strategy_bot

            # this person hid it from their chart: nothing moves
            hide_strategy = strategy_bot.hidden_for(c, who)
            chart = strategy_bot.chart_entries(c, store.settings, r, configs, archived, hidden=hide_strategy)
            view["org_groups"] = strategy_bot.chart_groups(
                r, configs, chart, view["org_groups"], archived, hidden=hide_strategy
            )
            access = auth.bot_accesses(c, who)
            from .report_order import positions

            places = positions(c)
            from . import lifecycle

            seats = lifecycle.chart_seats(c, r, chart, archived, lambda slug: access.get(slug, auth.FULL)["see"])
            out = {
                **r,
                "by_team": P.by_team(r),
                "org_groups": view["org_groups"],
                "seats": seats,
                "people": [
                    {
                        **p,
                        "org_parent": P.org_parent("person", p["id"], r, configs, archived, bare),
                        "report_position": places.get("human:" + p["id"]),
                        **(
                            {"photo_url": "/api/humans/" + p["id"] + "/photo"}
                            if people_photos.may_have(store.settings, p.get("email"), p.get("photo"))
                            else {}
                        ),
                        "bots": [
                            b
                            for b in P.bots_of(p["id"], r, configs)
                            if access.get(b, auth.FULL)["see"] and b not in archived
                        ],
                    }
                    for p in r["people"]
                ],
            }
            # The people and groups this caller may not see are not on the roster, the chart or the @mention picker.
            from . import teammate_access

            # The caller's own access to each, from the teammate rules in one pass, as a bot's row has it: what a page
            # offers (edit a profile, add to a thread), which the server checks again.
            mine = teammate_access.levels_many(
                c,
                who,
                ["human:" + p["id"] for p in out["people"]] + ["group:" + g["id"] for g in out["org_groups"]],
                auth=auth,
            )
            out["people"] = [{**p, "my_access": mine["human:" + p["id"]]} for p in out["people"]]
            out["org_groups"] = [{**g, "my_access": mine["group:" + g["id"]]} for g in out["org_groups"]]
            people_hidden, groups_hidden = teammate_access.unseen(c, who, auth)
            if people_hidden or groups_hidden:
                out = teammate_access.redact_chart(out, r, people_hidden, groups_hidden)
                out["by_team"] = {
                    gid: [pid for pid in ids if pid not in people_hidden]
                    for gid, ids in out["by_team"].items()
                    if gid not in groups_hidden
                }
                out["developers"] = [pid for pid in out.get("developers") or [] if pid not in people_hidden]
            return out

    @app.get("/api/humans/{pid}/photo")
    def person_photo(request: Request, pid: str):
        who = request.state.identity
        human_only(who)
        with store.read() as c:
            r = roster(c)
            row = P.person(pid, r)
            from . import teammate_access

            if not row or row.get("hidden") or not teammate_access.can(c, who, "see", "human:" + pid, auth):
                raise Problem("not_found", "Person not found", 404)
            from . import people_photos

            fetched = people_photos.load(store.settings, row.get("email"), subject=store.settings.owner_email)
            if fetched:
                data, mime = fetched
                # A Workspace photo keeps for a week (the server's copy does too).
                return Response(content=data, media_type=mime, headers={"Cache-Control": "private, max-age=604800"})
            kept = people_photos.remote_photo(store.settings, row.get("photo")) if row.get("photo") else None
            if kept:
                return Response(
                    content=kept[0], media_type=kept[1], headers={"Cache-Control": "private, max-age=604800"}
                )
            if row.get("photo"):
                return RedirectResponse(
                    row["photo"], status_code=302, headers={"Cache-Control": "private, max-age=86400"}
                )
            raise Problem("not_found", "No photo", 404)

    @app.get("/api/issues")
    def legacy_issues(request: Request):
        human_only(request.state.identity)
        # The local app already retired GitHub Issues; shared tasks are at /api/v2/tasks.
        return []

    @app.get("/api/v2/operations")
    def operations(request: Request):
        who = request.state.identity
        human_only(who)
        with store.read_transaction() as c:
            machines, fleet, entries = [], runner_versions.load(c), runner_versions.entries(c)
            _, assigned = providers.runtimes_needed(c, store.settings)
            default = {providers.default_runtime(providers.load(c, store.settings))} - {""}
            run_on = providers.runtimes_run_on(c, store.settings)
            from . import subscriptions, inbox_isolation
            from .model_subscriptions import key_listing

            subscription_context = subscriptions.context(c, store.settings)
            # One pass for every computer's bot_connections (not assignment+config+identity per bot per runner).
            connections_map = subscriptions.connections_by_runner(c, store.settings, subscription_context)
            # One pass for every computer's subscription profiles (not per-runner SELECTs + metadata).
            profiles_map = subscriptions.profiles_by_runner(c)
            kept_for_inbox = inbox_isolation.inbox_only(c, roster(c))
            # One pass for every computer's keys (backend/model_subscriptions.py key_listing), not one per computer.
            keys_by_runner = key_listing(c)
            # A company key's name and preview are a credential administrator's to read, as in Credentials; a
            # computer's operator reads its own key's.
            from .credentials import administrator

            key_admin = administrator(c, who, store.settings.credential_admins)
            access = auth.bot_accesses(c, who)
            # The bots a member may not even see (an admin sees them all): left off another person's computer.
            unseen = set() if auth.bot_admin(who) else {bot for bot, a in access.items() if not a["see"]}
            from .harness_actions import choices_by_runner, recent_by_runner

            # One pass each for every computer's harness choices and owner action history (not once per runner).
            harness_choice = choices_by_runner(c)
            harness_recent = recent_by_runner(c) if who.role == "owner" else {}
            # One pass for every computer's assignments (not two SELECTs per runner).
            placed, active_placed = assignments_by_runner(c)
            from .model_login import cleared_by_runner, key_cleared_by_runner

            # One pass each for signed-out logins and cleared keys (not two SELECTs per computer).
            signed_out, key_cleared = cleared_by_runner(c), key_cleared_by_runner(c)
            from .repositories import computer_repositories

            # One pass for every computer's repository status (not one registry_metadata lookup per runner).
            repo_status = computer_repositories(c)
            from . import cloud_machines

            # {runner: {bot, shared, size, state}} for computers that are a cloud machine: a bot's own (`bot`), or the
            # company's shared one (`shared`, bot None).
            cloud_of = {
                r["runner_id"]: {
                    "bot": None if r["bot"] == cloud_machines.SHARED else r["bot"],
                    "shared": r["bot"] == cloud_machines.SHARED,
                    "size": r["machine_size"] or r["size"],
                    "state": r["state"],
                }
                for r in cloud_machines.visible_rows(c).values()
                if r["runner_id"]
            }
            from . import browser_exit
            from . import browser_commands

            # One pass each for every computer's internet sharing and today's bytes through it.
            exit_policies, exit_used = browser_exit.policies(c), browser_exit.used_today_all(c)
            runners = list(
                c.execute(
                    "SELECT id,label,owner_id,last_seen_at,revoked_at,platform,version,capacity,readiness,"
                    "accepts_member_bots,turns_at_once,screen,performance,capabilities,gateway_fallback,"
                    "restart_since,"
                    "readiness_at FROM runners_with_state ORDER BY created_at"
                )
            )
            from . import usage_limits
            from .start_places import describe, summaries, turn_limit

            # One company Default for every computer's queue classify: without it each summary rebuilds
            # pools/groups/spend for every queued bot (same waste Health's snapshot already dropped).
            limits = usage_limits.company(c)
            # One pass for every computer's turn counts (not one start_places.summary per runner).
            turn_counts = summaries(c, [row["id"] for row in runners], store.settings, limits)
            for row in runners:
                # Every person sees every working computer; only an admin or its operator may change it, and only
                # they read its signed-in accounts, own login's usage and key previews (#610, as in /v2/computers).
                # Another member gets the bots they may see on it.
                manage = auth.bot_admin(who) or who.actor == "human:" + row["owner_id"]
                if not manage and row["revoked_at"]:
                    continue
                hidden = set() if manage else unseen
                bots = [bot for bot in placed.get(row["id"]) or [] if bot not in hidden]
                value = dict(row)
                # Online is decided here (backend/runner_online.py); the UI reads this flag, not its own clock.
                value["online"] = bool(not row["revoked_at"] and runner_online.is_online(row["last_seen_at"]))
                value["turn_counts"] = turn_counts[row["id"]]
                value["turn_summary"] = describe(value["turn_counts"])
                value["release"] = runner_versions.view(fleet.get(row["id"])).get("release") or ""
                value["accepts_member_bots"] = bool(row["accepts_member_bots"])
                # Its own "Fall back to Tico Gateway": everyone reads it, an admin changes it (models_preset).
                value["gateway_fallback"] = bool(row["gateway_fallback"])
                # What the computer may run at once now: its setting, or its capacity (start_places.turn_limit).
                value["turn_limit"] = turn_limit(row)
                # Since when it says it is restarting after a person pressed Restart; null when it is not.
                value["restarting"] = value.pop("restart_since")
                from .screen import listing as screen_listing
                from .performance import listing as performance_listing

                value.update(screen_listing(value))
                value.update(performance_listing(value))
                value.pop("capabilities")
                value["readiness"] = readiness_document(value.pop("readiness"))
                subscriptions.without_usage_attempts(value["readiness"].get("runtimes") or {})
                value["repositories"] = repo_status.get(row["id"], "unknown")
                assigned_here = active_placed.get(row["id"]) or set()
                value["readiness"]["bots"] = {
                    bot: report
                    for bot, report in value["readiness"].get("bots", {}).items()
                    if bot in assigned_here and bot not in hidden
                }
                for report in value["readiness"].get("bots", {}).values():
                    report.pop("tools", None)
                # A computer installs only what its bots run on, so only those are its business; with no bot yet,
                # the company's one default, which it installs for its first sign-in (config_view default_runtime).
                # `bot_runtimes` adds the bots' fallbacks: what it installs for them, so their on/off stays locked.
                # Each named subscription it still reports from before one login per computer (unused, for one
                # release), with its sign-in and usage windows; its account only for whoever may change the computer
                # (`may_manage`).
                # `bot_connections`: the connection each of its bots actually runs on. `signed_out`:
                # {runtime: [profile, ...]} a person signed out here ('' is its own login); they stay signed out.
                # `key_cleared`: [runtime, ...] of those, the computer's own login whose key a person cleared.
                # Copy per computer so stripping accounts for non-operators does not mutate the shared batch map.
                profiles = [
                    {
                        **p,
                        "runtimes": {
                            k: dict(v) if isinstance(v, dict) else v for k, v in (p.get("runtimes") or {}).items()
                        },
                    }
                    for p in (profiles_map.get(row["id"]) or [])
                ]
                # Copy per computer so stripping previews for non-operators does not mutate the shared batch map.
                given = keys_by_runner.get(row["id"]) or {}
                keys = {runtime: dict(info) for runtime, info in (given.get("keys") or {}).items()}
                # `shared_keys`: {runtime: {env, preview}} of the shared key given to it; `shared_with`: the one it
                # runs on, its name and every computer it serves.
                shared = {runtime: dict(info) for runtime, info in (given.get("shared_keys") or {}).items()}
                shared_with = {
                    runtime: {**key, "computers": [dict(m) for m in key["computers"]]}
                    for runtime, key in (given.get("shared_with") or {}).items()
                }
                if not manage:
                    for profile in profiles:
                        subscriptions.without_accounts(profile["runtimes"])
                    subscriptions.without_accounts(value["readiness"].get("runtimes") or {}, windows=True)
                    for key in keys.values():
                        key.pop("preview", None)
                if not key_admin:
                    for key in shared.values():
                        key.pop("preview", None)
                    for key in shared_with.values():
                        key.pop("name", None)
                        key.pop("id", None)
                machines.append(
                    {
                        **value,
                        "bots": bots,
                        "needed_runtimes": sorted(assigned.get(row["id"]) or default),
                        "may_manage": manage,
                        "profiles": profiles,
                        "bot_connections": [
                            link for link in (connections_map.get(row["id"]) or []) if link["bot"] not in hidden
                        ],
                        "signed_out": signed_out.get(row["id"]) or {},
                        "key_cleared": key_cleared.get(row["id"]) or [],
                        "inbox_only": row["id"] in kept_for_inbox,
                        # The company's browser host (backend/browser_commands.py): where website tools run.
                        "browser_host": row["id"] == browser_commands.host_id(c),
                        # Its internet shared with bots (backend/browser_exit.py): the owner alone changes it.
                        "browser_exit": browser_exit.listing(
                            exit_policies.get(row["id"]),
                            manage,
                            browser_exit.is_owner(who, row),
                            hidden,
                            exit_used.get(row["id"], 0),
                        ),
                        # {runtime: {env, preview}}: its own keys stored from here, and the company's shared
                        # ones, for the rows a key signs in (backend/model_subscriptions.py key_listing). Never a
                        # value, and a preview only for whoever may change the computer.
                        "keys": keys,
                        "shared_keys": shared,
                        "shared_with": shared_with,
                        "bot_runtimes": sorted(run_on.get(row["id"], ())),
                        # How its runner starts, as /v2/computers says it (R-2 waits on it).
                        "update": runner_versions.view(fleet.get(row["id"]))
                        | runner_versions.starts(entries.get(row["id"]), value["online"]),
                        "harness_actions": harness_recent.get(row["id"]) or [],
                        "harness_choices": harness_choice.get(row["id"]) or {},
                        "cloud_machine": cloud_of.get(row["id"]),
                    }
                )
            health = [
                {**dict(r), "name": r["service"]}
                for r in c.execute("SELECT service,last_succeeded_at,last_error FROM service_health")
            ]
            from .agents import listing as agent_listing

            # `machines` is the older name of `computers`, kept for older clients.
            return {
                "computers": machines,
                "machines": machines,
                # Cloud machines not enrolled yet (being made, starting, failed): listed before they are computers.
                "cloud_coming": [
                    row
                    for row in (cloud_machines.coming_rows(c) if cloud_machines.offered(c, store.settings) else [])
                    if row["bot"] not in unseen
                ],
                "runnable": runnable_choices(c, who, auth, store.settings),
                "agents": agent_listing(c, who, auth),
                "services": health,
                "issues": operation_issues(c, who, auth),
                "server_time": H.now(),
                "scheduler_enabled": store.settings.scheduler_enabled,
            }

    @app.get("/api/status")
    def status(request: Request):
        who = request.state.identity
        person_or_view(who)
        # One snapshot from the start, so the roster and access rows are read once (read_cache), not again
        # after the first privacy check opens a transaction.
        with store.read_transaction() as c:
            # The loop is alive by its last beat or pass, whichever is fresher, within one interval and a minute
            # (backend/heartbeat.py `liveness`): a 60 s beat does not read as stopped between beats.
            from . import heartbeat

            tick, age, alive = heartbeat.liveness(c)
            active, queued = [], []
            # Canceled and uncertain jobs are not "up next": uncertain work already
            # surfaces as a health issue, canceled work is history.
            readable = auth.bot_accesses(c, who)
            jobs = [
                row
                for row in c.execute(
                    "SELECT j.*,a.started_at,t.title AS task_title,m.sender_id FROM jobs j "
                    "LEFT JOIN attempts a ON a.id=j.attempt_id JOIN messages m ON m.id=j.message_id "
                    f"JOIN conversations cv ON cv.id=m.conversation_id LEFT JOIN tasks t ON t.id={H.MESSAGE_TASK_SQL} "
                    "WHERE j.state IN ('queued','leased','running','input') ORDER BY j.created_at"
                )
                if readable.get(row["bot_id"], auth.FULL)["read"]
            ]
            # Every job's message and run are read and checked together, not a few queries per job. A deleted
            # message is not readable, as H.message (which leaves it out) made it.
            shown = {
                m["id"]
                for m in privacy.readable_messages(c, privacy.actor(who), [{"id": row["message_id"]} for row in jobs])
            }
            privacy.prime_attempts(c, [row["attempt_id"] for row in jobs if row["message_id"] in shown])
            for row in jobs:
                if row["message_id"] not in shown:
                    continue
                if row["attempt_id"] and not privacy.attempt_readable(c, privacy.actor(who), row["attempt_id"]):
                    continue
                # Never the message text: a shared bot's private chats belong to their people.
                title = row["task_title"] or "Message from " + H.actor_id(row["sender_id"])
                item = {
                    "employee": row["bot_id"],
                    "bot_id": row["bot_id"],
                    "id": row["id"],
                    "started_at": row["started_at"],
                    "state": row["state"],
                    "created_at": row["created_at"],
                    "title": title if len(title) <= 80 else title[:79].rstrip() + "\u2026",
                }
                (queued if row["state"] == "queued" else active).append(item)
            # The desktop app (app/src/hub.rs) and the account dot (ui/app/heartbeat.ts) read `cloud` here, so it stays.
            return {
                "cloud": True,
                "last_tick": tick,
                "active": active,
                "queued": queued,
                "recent_runs": [],
                "keeper_alive": alive,
                "dispatcher_alive": False,
                "tick_age_s": age,
                "server_time": H.now(),
                "health_issues": operation_issues(c, who, auth),
                # A Tico Cloud company's access, for the banner and Pay to continue (backend/cloud_access.py).
                "cloud_access": cloud_access.shown(c, cloud_access.current(store)),
            }

    @app.get("/api/runs")
    def runs_list(request: Request, bot: str | None = None, failed: bool = False):
        """The newest runs a person may read, or one bot's (`bot`, its id or slug). A bot page asks for its own: the
        newest 200 of the whole company left a quiet bot's failed starts off its Runs card (Nov 12). `failed`: only
        the day's failed runs, as Health counts them."""
        human_only(request.state.identity)
        since = H.shift(H.now(), hours=-runs.FAILED_HOURS) if failed else None
        with store.read() as c:
            if bot:
                bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
            rows = [turn for turn, _ in visible_turns(c, request.state.identity, bot, failed_since=since)]
            made = ran_on(c, [turn["id"] for turn in rows])
            return [run_view(turn, c, made[turn["id"]]) for turn in rows]

    @app.get("/api/runs/{run_id}/log", response_class=PlainTextResponse)
    def run_log(request: Request, run_id: str):
        who = request.state.identity
        human_only(who)
        with store.read() as c:
            turn = H.turn(c, run_id)
            if not turn:
                turn = next((r for r in failed_attempts(c, who, auth) if r["id"] == run_id), None)
            if not turn:
                raise Problem("not_found", "Run not found", 404)
            rows = visible_turns(c, who, turn["bot"])
            message = next((message for allowed, message in rows if allowed["id"] == run_id), None)
            if not message:
                raise Problem("not_found", "Run not found or unavailable to this account", 404)
            attempt = c.execute("SELECT * FROM attempts WHERE id=?", (run_id,)).fetchone()
            events = c.execute(
                "SELECT seq,kind,payload,created_at FROM attempt_events WHERE attempt_id=? ORDER BY seq", (run_id,)
            ).fetchall()
            # A live run of a bot org rules apply to keeps its reply out until it is checked and delivered.
            from .org_rule_check import hides_run

            if hides_run(c, attempt):
                events = [e for e in events if e["kind"] not in ("delta", "message")]
            lines = [
                store.settings.app_name + " cloud run " + run_id,
                "Bot: " + turn["bot"],
                "Started: " + str(turn["started_at"]),
                "Finished: " + str(turn["finished_at"]),
                "Outcome: " + str(turn["exit"]),
            ]
            result = json.loads(attempt["result"]) if attempt and attempt["result"] else {}
            if result.get("fallback"):
                lines.append(
                    "Fallback: "
                    + str(result["fallback"])
                    + " (primary harness unavailable; the turn ran on the fallback)"
                )
            if result.get("limited"):
                from . import login_holds

                lines.append("Limit: " + login_holds.label(login_holds.recorded(c, run_id, result, "")))
            lines += ["", "Request:", message["body"]]
            if events:
                lines.extend(["", "Persisted runtime events:"])
                lines.extend(encode(dict(row)) for row in events)
            if attempt and attempt["final_text"]:
                lines.extend(["", "Final reply:", attempt["final_text"]])
            return "\n".join(lines) + "\n"

    @app.get("/api/changelog")
    @app.get(
        "/api/v2/changelog",
        **api_v2(
            "Changelog",
            "listChangelog",
            "Product updates and agent activity, with your read state; kind=product|activity|all (default all), unread=true, q search, and limit/offset paging. unread_count counts all unread product entries, independently of filters; reading does not acknowledge them.",
            "ChangelogList",
            responses={
                "403": error("identity: a person reads the changelog"),
            },
        ),
    )
    def changelog(
        request: Request,
        kind: Literal["product", "activity", "all"] = "all",
        unread: bool = False,
        q: str = "",
        limit: int = Query(250, ge=1, le=250),
        offset: int = Query(0, ge=0),
    ):
        who = request.state.identity
        human_only(who)
        with store.read() as c:
            read = CL.read_ids(c, who.actor)
            products = [{**row, "unread": row["id"] not in read} for row in CL.products(c, store.settings)]
            entries = []
            # Newest readable bot-owned done tasks with a long enough note: what the owner said when it said done (its
            # standing answer to the stage's "owner says done"), else the task's last note. Filter with task_sql in
            # one pass (not auth.task per candidate); 120 is the activity cap beside product updates.
            said = (
                "COALESCE((SELECT a.notes FROM answers a JOIN visits v ON v.id=a.visit_id "
                "JOIN requirements r ON r.id=a.requirement_id WHERE v.task_id=tasks.id AND r.kind='owner_done' "
                "AND a.answer='done' AND a.undone_at IS NULL AND length(a.notes)>=20 "
                "ORDER BY a.created_at DESC LIMIT 1), note)"
            )
            activity = (
                [
                    dict(r)
                    for r in c.execute(
                        f"SELECT id,title,owner_id,{said} AS note,done_at,updated_at FROM tasks WHERE status='done' "
                        f"AND substr(owner_id,1,4)='bot:' AND length({said})>=20 AND ({auth.task_sql(c, who)}) "
                        "ORDER BY COALESCE(NULLIF(done_at,''),updated_at) DESC LIMIT 120"
                    )
                ]
                if kind != "product" and not unread
                else []
            )
            for task in activity:
                if len((task.get("note") or "").strip()) < 20:
                    continue
                note = re.sub(r"\s+", " ", task["note"]).strip()
                entries.append(
                    {
                        "id": "activity-" + task["id"],
                        "title": task["title"],
                        "bullets": [note[:280]],
                        "area": "Agent activity",
                        "kind": "activity",
                        "shipped_at": task.get("done_at") or task["updated_at"],
                        "task_id": task["id"],
                    }
                )
            entries.sort(key=lambda row: row["shipped_at"] or "", reverse=True)
            # Busy bot activity cannot push product updates out of the product view.
            entries = products + entries
            entries.sort(key=lambda row: row["shipped_at"] or "", reverse=True)
            if kind != "all":
                entries = [row for row in entries if row["kind"] == kind]
            if unread:
                entries = [row for row in entries if row.get("unread")]
            if q.strip():
                words = q.lower().split()
                entries = [
                    row
                    for row in entries
                    if all(word in (row["title"] + " " + " ".join(row["bullets"])).lower() for word in words)
                ]
            next_offset = offset + limit if offset + limit < len(entries) else None
            return {
                "entries": entries[offset : offset + limit],
                "next_offset": next_offset,
                "unread_count": sum(row["unread"] for row in products),
                "current_version": releases.version(),
                "drafts": [],
                "can_review": False,
                "can_add": who.role == "owner",
            }

    @app.post("/api/changelog/read")
    @app.post(
        "/api/v2/changelog/read",
        **api_v2(
            "Changelog",
            "markChangelogRead",
            "Acknowledge only supplied product entry ids for the signed-in person. Other people's read state and unseen entries stay unchanged.",
            "ChangelogReadResult",
            responses={
                "403": error("identity: a person marks the changelog read"),
            },
        ),
    )
    def read_changelog(request: Request, body: M.ChangelogRead):
        who = request.state.identity
        human_only(who)
        return mutate(request, body, lambda c: CL.mark_read(c, store.settings, who.actor, body.ids))

    @app.post("/api/changelog")
    def add_product_update(request: Request, body: M.ChangelogPost):
        who = request.state.identity
        human_only(who)
        if who.role != "owner":
            raise Problem("forbidden", "Only the owner can publish a product update", 403)
        bullets = [item.strip() for item in body.bullets if item.strip()]
        if not bullets:
            raise Problem("changelog", "A product update needs at least one bullet", 422)

        def work(c):
            extra = CL.stored_products(c)
            extra.insert(
                0,
                {
                    "id": "product-" + H.now().replace(":", "").replace("-", ""),
                    "title": body.title.strip(),
                    "bullets": bullets,
                    "shipped_at": H.now(),
                },
            )
            c.execute("INSERT OR REPLACE INTO registry_metadata VALUES('product_updates',?)", (encode(extra[:80]),))
            return {"ok": True}

        return mutate(request, body, work)

    @app.get(
        "/api/v2/bots/{bot}/instructions",
        **api_v2(
            "Bots",
            "getBotInstructions",
            "Latest Instructions snapshot published by the Computer; requires Read, published is false until content arrives",
            "BotInstructions",
        ),
    )
    def bot_instructions(request: Request, bot: str):
        who = request.state.identity
        with store.read() as c:
            bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
            if not H.bot(c, bot):
                raise Problem("not_found", "Bot not found", 404)
            auth.require_read(c, who, bot)
            row = c.execute("SELECT content,updated_at FROM bot_agent_instructions WHERE bot=?", (bot,)).fetchone()
            if not row:
                row = c.execute("SELECT content,updated_at FROM mail_agent_instructions WHERE bot=?", (bot,)).fetchone()
            return {
                "bot": bot,
                "content": row["content"] if row else "",
                "published": bool(row and row["content"].strip()),
                "updated_at": row["updated_at"] if row else None,
                "source": "Computer snapshot" if row else "Not published yet",
            }

    @app.get("/api/employees/{bot}/files")
    def bot_files(request: Request, bot: str):
        who = request.state.identity
        human_only(who)
        with store.read() as c:
            bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
            if not H.bot(c, bot):
                raise Problem("not_found", "Bot not found", 404)
            auth.require_read(c, who, bot)
            row = c.execute(BS.ONE_SQL, (bot,)).fetchone()
            config = json.loads(row[0]) if row else {}
            safe = {k: v for k, v in config.items() if k not in ("cwd", "env", "token", "secrets", "secrets_file")}
            instruction = c.execute("SELECT content FROM bot_agent_instructions WHERE bot=?", (bot,)).fetchone()
            if not instruction:
                instruction = c.execute("SELECT content FROM mail_agent_instructions WHERE bot=?", (bot,)).fetchone()
            instructions = instruction["content"] if instruction and instruction["content"].strip() else ""
            from .memory_history import documents

            memory = documents(c, bot, auth.settings.assistant_bot)
            return {
                "AGENTS.md": instructions,
                "memory/learnings.md": memory.get("memory/learnings.md", ""),
                "memory/decisions.md": memory.get("memory/decisions.md", ""),
                "bot.yaml": yaml.safe_dump(safe, sort_keys=False, allow_unicode=True),
                "employee.yaml": yaml.safe_dump(safe, sort_keys=False, allow_unicode=True),
                "playbooks": {},
                "source": "cloud registry snapshot",
            }

    @app.get("/api/employees/{bot}/session")
    def bot_session(request: Request, bot: str):
        who = request.state.identity
        human_only(who)
        with store.read() as c:
            bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
            rows = list(reversed(visible_turns(c, who, bot, limit=100)))
            turns = []
            for turn, message in rows:
                turns.append({"role": "user", "text": message["body"], "ts": turn["started_at"]})
                attempt = c.execute("SELECT final_text FROM attempts WHERE id=?", (turn["id"],)).fetchone()
                if attempt and attempt[0]:
                    turns.append(
                        {"role": "assistant", "text": attempt[0], "ts": turn["finished_at"] or turn["started_at"]}
                    )
            config = c.execute(BS.ONE_SQL, (bot,)).fetchone()
            cfg = json.loads(config[0]) if config else {}
            runtime, model = providers.bot_choice(c, auth.settings, cfg)
            runtime = runtime or "local"
            session = (
                c.execute(
                    "SELECT * FROM bot_sessions WHERE bot=? AND runtime=? AND model=?", (bot, str(runtime), model)
                ).fetchone()
                if runtime
                else None
            )
            if session and any(
                not privacy.attempt_readable(c, privacy.actor(who), r[0])
                for r in c.execute(
                    "SELECT id FROM attempts WHERE bot_id=? AND thread_id=?", (bot, session["thread_id"])
                )
            ):
                session = None
            return {
                "current": True,
                "runtime": runtime,
                "model": model,
                "session_id": (
                    session["thread_id"] if session else (rows[-1][0].get("thread_id") if rows else "cloud")
                ),
                "provider_session": dict(session) if session else None,
                "first_ts": turns[0]["ts"] if turns else None,
                "last_ts": turns[-1]["ts"] if turns else None,
                "turn_count": len(turns),
                "shown": len(turns),
                "skipped": 0,
                "path": "canonical cloud history",
                "note": (
                    "Provider session files stay on the assigned Mac; the hub keeps the "
                    "conversation, which the bot reads with `tico conversation show`."
                ),
                "runs": [{"run": turn["id"], "issue": None} for turn, _ in rows],
                "turns": turns,
            }

    @app.get("/api/v2/me/recent", **api_v2("Bots", "listRecentBots", "Bots the caller worked with lately", "Recent"))
    def my_recent(request: Request, days: int = 7, limit: int = 10):
        """The bots I have been working with lately, most recent first, each with
        its live status, the last thing I said and the last thing it said, the conversation to read
        on (`tico_conversation_show`), our open tasks and what it needs from me. `tico_bot_recent` over MCP, so an
        agent of mine (a Grok bot) can carry on where I left off."""
        who = request.state.identity
        human_only(who)
        days, limit = max(1, min(int(days), 90)), max(1, min(int(limit), 30))
        since = H.shift(H.now(), days=-days)
        with store.read() as c:
            return {
                "actor": who.actor,
                "since": since,
                "bots": recent_bots(c, auth, who, since, limit, needs_shown(c, auth, who, task_view)),
            }

    @app.get(
        "/api/v2/needs-you",
        **api_v2(
            "Needs you",
            "getNeedsYou",
            "What waits on the caller (kind task, ask, paused or question), in Tico's order for them (`sorting` while Tico sorts it in the background; a `needs` event follows), with its `version` and `count`; count=true for the counts alone (`count` for all items and `flow_count` for distinct Flow task rows plus requests), version=<held> answers `unchanged` without items while it holds, ids=<comma list> only those items and their `positions`, limit=<n> (at most 200) a page with `next` to pass as cursor=<next> for the one after it (cut from the build that gave the first page while it is held, about 30 s; a cursor from an older version starts again from the top, with `restart`); without limit or cursor, the whole list",
            "NeedsYou",
        ),
    )
    async def needs(
        request: Request,
        count: bool = False,
        ids: str | None = None,
        version: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ):
        """Needs you (needs_items): every OK and question asked of the person, a private task they must let someone
        see, every Paused cause they can fix and every @ of them by a person until they reply; a task that only is
        theirs is in Tasks. `count` is the length of the list,
        the one number on the Tasks badge. The list's `version` changes whenever an item or its place does:
        `version=<the one held>` answers `unchanged` with no items when it still holds, and `ids=a,b` sends only those
        items, with each one's place in the whole list (`positions`), to mend a held copy after a live `needs` event.
        `limit` (at most NEEDS_PAGE_MAX) sends a page, with `next` to pass as `cursor` for the one after it and `bots`,
        each bot's count over the whole list. A next page is cut from the build that gave the first while that build is
        held (backend/needs_cache.py, needs_cache.TTL); a cursor from an older version starts again from the top
        (`restart`). The list is in Tico's order for the person (backend/needs_order.py); `sorting` says Tico sorts it
        now, until `sorting_until`."""
        who = request.state.identity
        person_or_view(who)
        return await needs_lane.run(request.app, needs_answer, who, count, ids, version, limit, cursor)

    def needs_answer(who, count, ids, version, limit, cursor):
        from . import ask_snoozes, needs_order

        held = needs_cache.of(app)
        viewer = needs_cache.viewer(who)
        if cursor and not count and ids is None:
            # A next page of a list built in the last few seconds is cut from that build (backend/needs_cache.py), once
            # the caller is seen still to read every task the list names; when one is gone, the list is built again.
            built = held.get(viewer, cursor.partition(".")[0])
            if built is not None:
                with store.read_transaction() as c:
                    out = needs_paged(who, built.items, built.version, limit, cursor, built.snoozed_until, built.counts)
                    if (
                        needs_still_readable(c, auth, who, built.task_ids)
                        and needs_still_shown(c, auth, who, out["items"])
                        and needs_requests_still(c, auth, who, built.items)
                    ):
                        return out
                held.drop(viewer, built)
        began = needs_cache.begin()
        with store.read_transaction() as c:
            if count:
                # Both reads treat a snooze as active only until its deadline. Sample before either
                # read so a deadline reached during the count still leaves time to refresh it.
                at = H.parse_ts(H.now())
                end = H.parse_ts(ask_snoozes.next_end(c, who))
                items = needs_items(c, auth, who, count_only=True)
                return {
                    "actor": who.actor,
                    "count": len(items),
                    "flow_count": flow_count(items),
                    "snooze_refresh_in_ms": max(1, ceil((end - at).total_seconds() * 1000)) if end and at else None,
                }
            order = needs_order.saved(c, who)
            items = needs_shown(c, auth, who, order=order)
            current = needs_marks(items)[1]
            # When an ask this person snoozed comes back: the page reads the list again then (backend/ask_snoozes.py).
            woken: dict[str, Any] = {"snoozed_until": ask_snoozes.next_end(c, who), **needs_order.state(order)}
        counts = {}  # the page counts, worked out by the first page, kept for the next ones
        held.keep(viewer, current, items, woken["snoozed_until"], began, counts)
        if version and version == current and not cursor:
            return {"actor": who.actor, "count": len(items), "version": current, "unchanged": True, **woken}
        if ids is not None:
            wanted = {part.strip() for part in ids.split(",") if part.strip()}
            if len(wanted) > NEEDS_IDS_MAX:
                raise Problem("validation", f"At most {NEEDS_IDS_MAX} ids", 422)
            positions = {str(x["id"]): n for n, x in enumerate(items) if str(x["id"]) in wanted}
            return {
                "actor": who.actor,
                "count": len(items),
                "version": current,
                "positions": positions,
                "items": [x for x in items if str(x["id"]) in positions],
                **woken,
            }
        if limit is not None or cursor:
            return {**needs_paged(who, items, current, limit, cursor, woken["snoozed_until"], counts), **woken}
        return {
            "actor": who.actor,
            "count": len(items),
            "by_kind": needs_kinds(items),
            "items": items,
            "version": current,
            "next": None,
            **woken,
        }

    def needs_paged(who, items, current, limit, cursor, snoozed_until, counts):
        page, after, restarted = needs_page(items, current, limit, cursor)
        if not counts:  # over the whole list: once a build, however many of its pages are read
            counts.update(by_kind=needs_kinds(items), bots=needs_bots(items, who.actor), stages=needs_stages(items))
        out = {
            "actor": who.actor,
            "count": len(items),
            "by_kind": counts["by_kind"],
            "items": page,
            "version": current,
            "next": after,
            "snoozed_until": snoozed_until,
            "bots": counts["bots"],
            "stages": counts["stages"],
        }
        if restarted:
            out["restart"] = True
        return out

    @app.get(
        "/api/v2/needs-you/summary",
        **api_v2(
            "Needs you",
            "getNeedsYouSummary",
            "The Needs you count split by kind and by the bot that put each item there, with this week's and older counts; the same query as the board, so the numbers match it (`limit` caps the list of bots)",
            "NeedsSummary",
        ),
    )
    async def needs_summary_route(request: Request, limit: int = NEEDS_SUMMARY_ITEMS):
        """What the Needs you list holds: the total, per kind and per bot, with each bot's newest `limit` items (at
        most 10). `tico needs-you show` over MCP. A person only: the list is theirs."""
        who = request.state.identity
        human_only(who)
        return await needs_lane.run(request.app, summary_answer, who, max(0, min(int(limit), NEEDS_SUMMARY_ITEMS)))

    def summary_answer(who, limit):
        with store.read_transaction() as c:
            return needs_summary(c, auth, who, task_view, limit)

    @app.post("/api/employees/{bot}/session/clear")
    def clear_session(request: Request, bot: str, body: M.Empty):
        who = request.state.identity
        human_only(who)

        def work(c):
            bot_id = (H.resolve_bot(c, bot) or {}).get("id", bot)
            require_chat(c, auth, who, bot_id)
            conv = direct_chat(c, who.actor, bot_id)
            if not conv:
                return {"cleared": True}
            if chat_running(c, conv["id"]):
                raise Problem("busy", "Wait for this conversation's current turn to finish", 409)
            clear_chat_session(c, auth.settings, who.actor, bot_id, conv["id"])
            return {"cleared": True, "conversation_id": conv["id"]}

        return mutate(request, body, work)

    @app.get(
        "/api/v2/conversations/{cid}/snapshot",
        **api_v2(
            "Conversations",
            "getConversationSnapshot",
            "The newest messages and the bot's current run (its newest 40 reply pieces), in one read; limit= and max_bytes= as for the messages",
            Snapshot,
        ),
    )
    def snapshot(request: Request, cid: str, limit: int | None = None, max_bytes: int | None = None):
        # One snapshot from the start: the room check, the page, its run and the per-message checks share read_cache's
        # rows (a plain read only began caching once the first read check opened a transaction).
        with store.read_transaction() as c:
            room = auth.conversation(c, request.state.identity, cid)
            snap = conversation_snapshot(
                c, cid, request.state.identity, auth.settings, page_options(limit, max_bytes), auth=auth, room=room
            )
            turns.annotate(c, auth, request.state.identity, snap["messages"])
            visuals.for_reader(app, auth.settings, c, request.state.identity, snap["messages"])
            return snap


def runnable_choices(c, who, auth, settings):
    """{bot: {harness: answer}} for the harnesses the model picker offers that the bot's computer cannot run, for the bots
    this person manages (backend/readiness.py `can_run`, via health.runtime_choice). A harness not listed is not refused."""
    from . import agent_subscriptions
    from .harnesses import HARNESS_BY_ID
    from .health import _movable, runtime_choice
    from .model_subscriptions import _may_manage

    manages = _may_manage(auth, who)
    enabled = providers.load(c, settings)["enabled"]
    harnesses = sorted(
        {
            h
            for model in providers.MODEL_CATALOG
            if not model.get("deprecated")
            and (not enabled or not model.get("provider") or model["provider"] in enabled)
            for h in model.get("harnesses") or ()
            if not (HARNESS_BY_ID.get(h) or {}).get("external")
        }
    )
    computers = _movable(c, who, {r["id"] for r in runner_online.online_rows(c)})
    tico = {
        model["id"]
        for model in providers.MODEL_CATALOG
        if model.get("provider") == "tico" and not model.get("deprecated") and (not enabled or "tico" in enabled)
    }
    out = {}
    from .harnesses import resolve_harness
    from . import read_cache
    from .readiness import CONFIG_SQL, PLACED_SQL, RUNNER_SQL

    # `can_run` judges a bot once per harness and per computer it may move to: each bot's computer (one row per
    # computer, shared by its bots) and each bot's config are read once here, not once per check.
    for row in c.execute("SELECT bot,runner_id FROM assignments").fetchall():
        read_cache.prime(c, PLACED_SQL, {(row["bot"],): read_cache.one(c, RUNNER_SQL, (row["runner_id"],))})
    rows = c.execute(
        f"SELECT a.bot,{BS.CONFIG} AS config,bc.bot AS configured FROM assignments a JOIN bots b ON b.id=a.bot "
        f"LEFT JOIN bot_config bc ON bc.bot=a.bot {BS.JOIN} WHERE b.state<>'archived' ORDER BY a.bot"
    ).fetchall()
    agent_subscriptions.prime(c, [row["bot"] for row in rows])
    # A bot with no bot_config row has no config, as CONFIG_SQL answers for it alone (None, not the JOIN's "{}").
    read_cache.prime(c, CONFIG_SQL, {(row["bot"],): row if row["configured"] else None for row in rows})
    for row in rows:
        bot = row["bot"]
        if not auth.bot_manager(c, who, bot):
            continue
        # The bot's own harness too: the picker keeps it shown when its provider is no longer offered.
        own = resolve_harness(H._json(row["config"], {}) or {}, None)
        for harness in sorted(
            set(harnesses) | ({own} if own in HARNESS_BY_ID and not HARNESS_BY_ID[own].get("external") else set())
        ):
            runtime = HARNESS_BY_ID[harness]["runtime"]
            answer = runtime_choice(c, bot, runtime, who, computers, harness=harness, manages=manages)
            if answer.get("can_run") is False:
                out.setdefault(bot, {})[harness] = answer
        # A Tico model on a computer that cannot run Gateway work, under its model id: the picker marks it "not on this
        # computer" while the harness itself (pi on the bot's own key) stays offered.
        if tico:
            answer = runtime_choice(c, bot, "pi", who, computers, harness="pi", model=sorted(tico)[0], manages=manages)
            if answer.get("can_run") is False:
                # `tico`: any pick of the Gateway's lineup, which the picker cannot list one by one.
                out.setdefault(bot, {}).update({model: answer for model in tico} | {"tico": answer})
    return out


# Split out by task 5133 (M-8a). The modules import nothing from views at load and read its names at call
# time (`V.<name>`, `V` typed as this module), so a patch of `views.<name>` reaches them too.
from .views_machines import (
    ASSIGNED_COLUMNS as ASSIGNED_COLUMNS,
    ASSIGNED_SQL as ASSIGNED_SQL,
    RUNNER_FIELDS as RUNNER_FIELDS,
    RUNNER_COLUMNS as RUNNER_COLUMNS,
    prime_machines as prime_machines,
    _assigned_rows as _assigned_rows,
    machine as machine,
    _lapsed_plan as _lapsed_plan,
    deploy_draining as deploy_draining,
    updating as updating,
    operation_issues as operation_issues,
    own_sign_in as own_sign_in,
    free_turn as free_turn,
    cloud_machine_wait as cloud_machine_wait,
    queued_label as queued_label,
    TASK_WAIT_SQL as TASK_WAIT_SQL,
    task_wait as task_wait,
    CHECKOUT_BEHIND_HOURS as CHECKOUT_BEHIND_HOURS,
    runner_busy as runner_busy,
    runner_busy_many as runner_busy_many,
    restart_issue as restart_issue,
    checkout_issue as checkout_issue,
)
from .views_conversations import (
    LIVE_PARTS_MAX as LIVE_PARTS_MAX,
    LIVE_PART_CHARS as LIVE_PART_CHARS,
    page_options as page_options,
    live_parts as live_parts,
    conversation_snapshot as conversation_snapshot,
    conversation_execution as conversation_execution,
)
from .views_needs import (
    _clip as _clip,
    recent_bots as recent_bots,
    _readable_task_ids as _readable_task_ids,
    BRIEF_FIELDS as BRIEF_FIELDS,
    _briefs as _briefs,
    _hide_help_links as _hide_help_links,
    needs_items as needs_items,
    _needs_items as _needs_items,
    REQUEST_KINDS as REQUEST_KINDS,
    request_items as request_items,
    _asked_page as _asked_page,
    needs_lines as needs_lines,
    needs_shown as needs_shown,
    needs_still_shown as needs_still_shown,
    needs_requests_still as needs_requests_still,
    _rows_of as _rows_of,
    needs_key as needs_key,
    needs_marks as needs_marks,
    NEEDS_IDS_MAX as NEEDS_IDS_MAX,
    NEEDS_PAGE as NEEDS_PAGE,
    NEEDS_PAGE_MAX as NEEDS_PAGE_MAX,
    needs_cursor as needs_cursor,
    needs_page as needs_page,
    needs_still_readable as needs_still_readable,
    needs_bots as needs_bots,
    NEEDS_STAGE_KINDS as NEEDS_STAGE_KINDS,
    needs_stage as needs_stage,
    needs_stages as needs_stages,
    needs_kinds as needs_kinds,
    flow_count as flow_count,
    needs_actor as needs_actor,
    NEEDS_SUMMARY_ITEMS as NEEDS_SUMMARY_ITEMS,
    NEEDS_SUMMARY_BOTS as NEEDS_SUMMARY_BOTS,
    needs_summary as needs_summary,
    age_days as age_days,
)
