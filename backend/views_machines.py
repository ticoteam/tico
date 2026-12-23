# pyright: strict
"""A bot's computer and what holds its work: the assigned computer as `machine` reads it (and `prime_machines` for many
bots at once), a lapsed plan, a draining deploy, every operation issue Health and the bot page list
(`operation_issues`), a computer's busy count and its restart and checkout issues, and the label a queued run shows
while it waits (`queued_label`, `task_wait`).

Split out of views.py, which re-exports every name here, so `views.machine` and `from .views import ...` callers are
unchanged. This module imports nothing from views at load, so views can import it; it reaches views' names (its own
moved ones too) through `_V()` when it runs, typed as the views module itself, so a test that patches `views.machine`
patches every caller.
"""

import json
import os
from clients import gateway
from collections.abc import Mapping
from datetime import datetime
from functools import cache
from typing import Any, cast

from . import (
    bot_rows,
    bot_settings as BS,
    holds,
    providers,
    read_cache,
    runner_online,
    runner_versions,
    start_places,
    task_privacy as privacy,
)
from .thread_narrow import got
from .store import H, P, SNAPSHOT_BACKUP_ROWS, bot_readiness  # pyright: ignore[reportUnknownVariableType] - store is partly untyped: H, P, SNAPSHOT_BACKUP_ROWS, bot_readiness

# What views re-exports: the private ones too, which views itself and its callers use.
__all__ = [
    "ASSIGNED_COLUMNS",
    "ASSIGNED_SQL",
    "RUNNER_FIELDS",
    "RUNNER_COLUMNS",
    "prime_machines",
    "_assigned_rows",
    "machine",
    "_lapsed_plan",
    "deploy_draining",
    "updating",
    "operation_issues",
    "own_sign_in",
    "free_turn",
    "cloud_machine_wait",
    "queued_label",
    "SHORT_QUEUE",
    "queue_is_long",
    "TASK_WAIT_SQL",
    "TASK_WAIT_LONG_QUEUE_SQL",
    "task_wait",
    "CHECKOUT_BEHIND_HOURS",
    "runner_busy",
    "runner_busy_many",
    "restart_issue",
    "checkout_issue",
]


def _V():  # typed by inference as the views module itself, so moved code is checked against it
    from . import views

    return views


# A bot's computer, as machine() reads it; prime_machines reads it for many bots at once.
ASSIGNED_COLUMNS = (
    "SELECT a.runner_id,a.generation,r.label,r.owner_id,r.last_seen_at,r.revoked_at,r.readiness,"
    "r.platform,r.version,r.awake_since,r.screen,r.capabilities"
)
ASSIGNED_SQL = ASSIGNED_COLUMNS + " FROM assignments a JOIN runners_with_state r ON r.id=a.runner_id WHERE a.bot=?"
# The computer's part of ASSIGNED_COLUMNS, in its order.
RUNNER_FIELDS = (
    "label",
    "owner_id",
    "last_seen_at",
    "revoked_at",
    "readiness",
    "platform",
    "version",
    "awake_since",
    "screen",
    "capabilities",
)
RUNNER_COLUMNS = "r.id AS runner_id," + ",".join("r." + k for k in RUNNER_FIELDS)


def prime_machines(c: Any, slugs: Any):
    """Read what machine() and H.status read for each of these bots one table at a time (one query per 500 bots
    each), so Health's pass over every bot reads none of them again per bot. Outside a snapshot nothing is kept."""
    V = _V()
    from .agents import CONFIG_SQL, ROW_SQL
    from .auth import OPERATOR_SQL
    from . import agent_subscriptions
    from .execution import signed_in_by_lapsed_plan

    if read_cache.cache(c) is None:
        return
    all_configs = {row["bot"]: row for row in read_cache.configs(c)}
    for part in H.chunks(sorted(set(slugs))):
        marks = ",".join("?" * len(part))
        declared = {
            row["bot_id"]: row for row in c.execute(f"SELECT * FROM bot_settings WHERE bot_id IN ({marks})", part)
        }
        read_cache.prime(c, BS.ROW_SQL_ONE, {(s,): declared.get(s) for s in part})
        read_cache.prime(
            c,
            CONFIG_SQL,
            {(s,): BS.OneRow((all_configs[s]["config"],)) if s in all_configs else None for s in part},
        )
        read_cache.prime(
            c,
            OPERATOR_SQL,
            {
                (s,): read_cache.one_col("owner_id", all_configs[s]["owner_id"]) if s in all_configs else None
                for s in part
            },
        )
        for statement, query in (
            (ROW_SQL, f"SELECT * FROM agents WHERE bot IN ({marks})"),
            ("SELECT * FROM bot_status WHERE bot=?", f"SELECT * FROM bot_status WHERE bot IN ({marks})"),
        ):
            found = {row["bot"]: row for row in c.execute(query, part)}
            read_cache.prime(c, statement, {(s,): found.get(s) for s in part})
    assigned = V._assigned_rows(c, sorted(set(slugs)))  # pyright: ignore[reportPrivateUsage] - views' own _assigned_rows, read through V so a patch of views reaches it
    read_cache.prime(c, V.ASSIGNED_SQL, assigned)
    signed_in: list[Any] = []
    for (bot,), row in assigned.items():
        if not row or row["revoked_at"]:
            continue
        document = read_cache.readiness(c, row["runner_id"], row["readiness"])
        detail = cast("dict[str, Any]", bot_readiness(document, bot))
        if detail.get("ready") is True and signed_in_by_lapsed_plan(document, detail, {}):
            signed_in.append(bot)
    if signed_in:
        agent_subscriptions.prime(c, signed_in)


def _assigned_rows(c: Any, slugs: Any) -> dict[tuple[Any], dict[str, Any] | None]:
    """{(bot,): ASSIGNED_SQL's row or None} for these bots. Each computer's row (its readiness report, which names
    every bot on it, its screen and capabilities) is read once for all of its bots, not once per bot; a bot whose
    computer has no row has none, as the join gives."""
    V = _V()
    assigned: list[Any] = []
    for part in H.chunks(slugs):
        marks = ",".join("?" * len(part))
        assigned += c.execute(f"SELECT bot,runner_id,generation FROM assignments WHERE bot IN ({marks})", part)
    computers: dict[Any, Any] = {}
    for part in H.chunks(sorted({row["runner_id"] for row in assigned})):
        computers.update(
            (row["runner_id"], row)
            for row in c.execute(
                f"SELECT {V.RUNNER_COLUMNS} FROM runners_with_state r WHERE r.id IN ({','.join('?' * len(part))})",
                part,
            )
        )
    found: dict[Any, dict[str, Any]] = {}
    for row in assigned:
        computer = computers.get(row["runner_id"])
        if computer is not None:
            found[row["bot"]] = {
                "runner_id": row["runner_id"],
                "generation": row["generation"],
                **{k: computer[k] for k in V.RUNNER_FIELDS},
            }
    return {(s,): found.get(s) for s in slugs}


def machine(c: Any, bot: Any) -> dict[str, Any]:
    V = _V()
    from .agents import presence  # pyright: ignore[reportUnknownVariableType] - agents is partly untyped: presence
    from .execution import Execution  # local: keeps execution out of the selector's fan-in
    from .screen import listing as screen_listing  # pyright: ignore[reportUnknownVariableType] - screen is partly untyped: listing as screen_listing

    external = cast("dict[str, Any] | None", presence(c, bot))
    if external:
        return external
    row = read_cache.one(c, V.ASSIGNED_SQL, (bot,))
    if not row:
        return {"online": False, "awake": False, "ready": False, "machine": None}
    now = H.now()
    online = bool(not row["revoked_at"] and runner_online.is_online(row["last_seen_at"]))
    # Online is contact; awake is contact that has lasted. A machine waking for a few seconds
    # is online and takes no work, so say which of the two a queued request is waiting for.
    awake = online and Execution.awake(row["awake_since"], now, row["platform"])
    # The declared access has its own route, behind the bot's visibility (backend/bot_tools.py), and its slash
    # commands are the chat's (backend/chat_goals.py). A missing
    # subscription sign-in the Gateway covers meanwhile is no problem (backend/models_preset.py as_served).
    from .models_preset import as_served  # pyright: ignore[reportUnknownVariableType] - models_preset is partly untyped: as_served

    # /api/employees and Health check each bot against the same report for its computer.
    document = read_cache.readiness(c, row["runner_id"], row["readiness"])
    detail: dict[str, Any] = {
        k: v for k, v in cast("dict[str, Any]", bot_readiness(document, bot)).items() if k not in ("tools", "commands")
    }
    detail = cast("dict[str, Any]", as_served(c, bot, document, V._lapsed_plan(c, bot, row, document, detail)))  # pyright: ignore[reportPrivateUsage] - views' own _lapsed_plan, read through V so a patch of views reaches it
    return {
        "online": online,
        "awake": awake,
        "ready": online and detail.get("ready") is True,
        "readiness": detail,
        "machine": {
            **{
                k: row[k]
                for k in ("runner_id", "generation", "label", "owner_id", "last_seen_at", "platform", "version")
            },
            **screen_listing(row),
        },
    }


def _lapsed_plan(c: Any, bot: Any, runner: Any, document: Any, detail: Any) -> dict[str, Any]:
    """The bot's readiness row, not ready when its computer read a plan's sign-in as ready and no plan signs it in
    now (execution.signed_in_by_lapsed_plan, which the claim refuses on): the cheap check first, so the plans are
    read only for a row that looks that way."""
    from .execution import signed_in_by_lapsed_plan

    if detail.get("ready") is not True or not signed_in_by_lapsed_plan(document, detail, {}):
        return detail
    from . import model_subscriptions, providers

    filled = cast("dict[str, Any]", providers.fill(providers.load(c), BS.read_in_snapshot(c, bot)))  # pyright: ignore[reportUnknownMemberType] - untyped providers.fill, providers.load
    place = {key: runner[key] for key in ("label", "capabilities", "readiness")}
    place["id"] = runner["runner_id"]
    if not signed_in_by_lapsed_plan(
        document,
        detail,
        model_subscriptions.covered_runtimes(c, place, filled, bot=bot),  # pyright: ignore[reportUnknownMemberType] - untyped model_subscriptions.covered_runtimes
    ):
        return detail
    from .models_preset import LOGIN_NAMES

    runtime = str(detail.get("runtime") or "")
    name = LOGIN_NAMES.get(runtime) or runtime.title()
    return {
        **detail,
        "ready": False,
        "sign_in": "missing",
        "problems": [*(detail.get("problems") or []), f"{name} sign-in needed"],
    }


def deploy_draining(c: Any, bot: Any):
    """When the deploy drained this bot (its latest drain was the deploy's, within the hour a
    deploy may hold it), else None. A drain a person set is theirs, not an update."""
    row = c.execute(
        "SELECT actor, created_at FROM events WHERE action IN ('bot.drain','bot.pause','bot.resume') "
        "AND target=? ORDER BY created_at DESC LIMIT 1",
        (bot,),
    ).fetchone()
    if not row or row["actor"] != "system:deploy" or row["created_at"] < H.shift(H.now(), seconds=-3600):  # pyright: ignore[reportUnknownMemberType] - untyped H.shift, H.now
        return None
    return row["created_at"]


def updating(c: Any):
    """Tico updating itself right now: the bots a deploy is holding, and since when."""
    V = _V()
    held = [r[0] for r in c.execute("SELECT bot FROM bot_control WHERE draining=1")]
    stamps = [ts for ts in (V.deploy_draining(c, bot) for bot in held) if ts]
    return {"since": min(stamps), "bots": len(stamps)} if stamps else None


def operation_issues(c: Any, who: Any, auth: Any) -> list[dict[str, Any]]:
    """Human-facing failures derived from durable state; no external alarm service.

    Every issue says whether a person has to act (`needs_person`); only those light the account's status dot.
    Stopped runs and quarantined bots are Agent Ops's to review, so they say no, and Settings > Status > Health lists them.
    """
    V = _V()
    from . import cloud_machines
    from .agents import still_reporting  # pyright: ignore[reportUnknownVariableType] - agents is partly untyped: still_reporting

    issues: list[dict[str, Any]]
    seen: set[tuple[Any, ...]]
    issues, seen = [], set()

    def add(
        kind: str,
        title: str,
        detail: str,
        *,
        bot: str | None = None,
        machine: str | None = None,
        severity: str = "error",
        since: str | None = None,
        needs_person: bool = True,
        action: str | None = None,
        **extra: Any,
    ) -> None:
        key = (kind, bot, machine, detail)
        if key not in seen:
            seen.add(key)
            issues.append(
                {
                    "kind": kind,
                    "title": title,
                    "detail": detail,
                    "bot": bot,
                    "machine": machine,
                    "severity": severity,
                    "since": since,
                    "needs_person": needs_person,
                    "action": action,
                    **extra,
                }
            )

    offline: dict[str, dict[str, Any]] = {}  # runner_id -> {label, since, bots: [display names], queued}
    readable = auth.bot_accesses(c, who)
    bots = H.bots(c)
    shown = [b["id"] for b in bots if readable.get(b["id"], auth.FULL)["read"]]
    status_inputs = cast("dict[str, dict[str, Any]]", privacy.status_inputs(c, shown))  # pyright: ignore[reportUnknownMemberType] - untyped privacy.status_inputs
    # Each bot's computer, status and queue read together, not a few queries per bot.
    V.prime_machines(c, shown)
    from .agents import ROW_SQL as AGENT_ROW_SQL, external_harness  # pyright: ignore[reportUnknownVariableType] - agents is partly untyped: ROW_SQL as AGENT_ROW_SQL, external_harness

    # The cloud machine each active bot with no computer may wait for (cloud_machines.coming, below), read together:
    # TIDY had 18 such bots, each read alone on every status poll (Nov 19).
    unplaced = (
        [
            b["id"]
            for b in bots
            if b["id"] in status_inputs
            and b["state"] == "active"
            and not read_cache.one(c, V.ASSIGNED_SQL, (b["id"],))
            # An external agent never asks after a cloud machine (machine() answers its presence first).
            and not read_cache.one(c, AGENT_ROW_SQL, (b["id"],))
            and not external_harness(c, b["id"])
        ]
        if read_cache.cache(c) is not None
        else []
    )
    if len(unplaced) > 1:
        cloud_machines.prime_rows(c, unplaced)  # pyright: ignore[reportUnknownMemberType] - untyped cloud_machines.prime_rows
    queues = cast(
        "dict[str, dict[str, Any]]",
        bot_rows.job_queues(c, who, [b["id"] for b in bots if b["id"] in status_inputs and b["state"] != "archived"]),  # pyright: ignore[reportUnknownMemberType] - untyped bot_rows.job_queues
    )
    # Every stopped run of every bot that has one, read together: its checks below read each bot's runs from here.
    from .execution import prime_readable_held

    prime_readable_held(c, who, auth, [slug for slug, found in queues.items() if found["uncertain"]])
    for bot in bots:
        slug = bot["id"]
        if not readable.get(slug, auth.FULL)["read"]:
            continue
        if bot["state"] == "archived":
            # An archived bot whose agent still holds a working credential goes on reporting in to nobody; it fails
            # quietly on its own box, so Health says it.
            reporting = still_reporting(c, slug)
            if reporting:
                add(
                    "agent",
                    bot["display_name"]
                    + "'s "
                    + ("OpenClaw" if reporting["harness"] == "openclaw" else "Hermes")
                    + " agent is still reporting in, but the bot is archived",
                    "Restore it, or revoke its credential.",
                    bot=slug,
                    severity="warning",
                    needs_person=bool(auth.bot_manager(c, who, slug)),
                    action="Restore it, or revoke its credential, in Settings → Agents.",
                )
            continue
        location = V.machine(c, slug)
        mac_offline = bool(location.get("machine") and not location.get("online") and not location.get("agent"))
        status = cast("dict[str, Any]", privacy.status(c, who, H.status(c, slug), **status_inputs[slug]) or {})  # pyright: ignore[reportUnknownMemberType] - untyped privacy.status, H.status
        # A quarantine is repeated refusals (backend/hubdb.py rule 8); Agent Ops gets the refused-writes review for it.
        if bot["state"] == "quarantined" or status.get("state") == "quarantined":
            add(
                "bot",
                bot["display_name"] + " needs attention",
                status.get("focus") or "The bot is " + (status.get("state") or bot["state"]),
                bot=slug,
                needs_person=False,
                action="Review the refused action and interrupted work, then resume the bot on its page.",
            )
        elif status.get("state") == "crashed" and not mac_offline:
            add(
                "bot",
                bot["display_name"] + " needs attention",
                status.get("focus") or "The bot is crashed",
                bot=slug,
                needs_person=False,
            )
        elif status.get("state") == "limited":
            # A usage limit retries on its own; only a fresh one is worth a glance, an
            # old row is a leftover nobody cleared. Three in a row is the subscription
            # window spent; Settings still shows the retry time without interrupting chat.
            # An API key's quota or billing refusal is not a subscription window; the person checks billing.
            from .execution import (
                LIMIT_COOLDOWN_LONG,
                LIMIT_STRIKES,
                billing_limit,
                last_limit,
                limit_cooldown,
                limit_streak,
                provider_reset,
            )

            since = H.parse_ts(status.get("changed_at"))  # pyright: ignore[reportUnknownMemberType] - untyped H.parse_ts
            cooldown = limit_cooldown(c, slug)
            if since and since > got(H.parse_ts(H.shift(H.now(), seconds=-max(3600, cooldown)))):  # pyright: ignore[reportUnknownMemberType] - untyped H.parse_ts, H.shift, H.now
                from .agents import CONFIG_SQL

                config = read_cache.one(c, CONFIG_SQL, (slug,))  # prime_machines read it with every bot's
                runtime = (
                    cast(
                        "str | None",
                        providers.bot_choice(  # pyright: ignore[reportUnknownMemberType] - untyped providers.bot_choice
                            c,
                            auth.settings,
                            H._json(config["config"], {}) or {} if config else {},  # pyright: ignore[reportUnknownMemberType, reportPrivateUsage] - hubdb's _json, as views.py read it
                        )[0],
                    )
                    or "your"
                )
                # The login the limit held (backend/login_holds.py) says whose limit it was: a fallback's quota text
                # is not the bot's own provider's billing.
                from . import login_holds
                from .execution import BILLING_LIMIT_RE

                last = last_limit(c, slug)
                hold: dict[str, Any] = cast("dict[str, Any]", login_holds.for_attempt(c, last["id"])) if last else {}  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.for_attempt
                billing = bool(BILLING_LIMIT_RE.search(hold.get("error") or "")) if hold else billing_limit(c, slug)
                own = runtime
                if hold:
                    runtime = hold["runtime"] + (f" (the {hold['profile']} login)" if hold.get("profile") else "")
                if last:
                    # Named from what the turn kept when it finished, not the bot's runtime or the login's hold now:
                    # a fallback's quota must not read as the primary's, nor a past limit as a newly chosen provider's.
                    result = json.loads(
                        (c.execute("SELECT result FROM attempts WHERE id=?", (last["id"],)).fetchone() or ["{}"])[0]
                        or "{}"
                    )
                    src = cast("dict[str, Any]", login_holds.recorded(c, last["id"], result, own))  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.recorded
                    runtime, billing = login_holds.label(src), src["billing"]  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.label
                streak = hold.get("streak", 0) if hold else limit_streak(c, slug)
                reset = (
                    hold.get("reset") if hold else bool(last and provider_reset(last, H.parse_ts(last["finished_at"])))  # pyright: ignore[reportUnknownMemberType] - untyped H.parse_ts
                )
                resume = login_holds.fallback_resume_reason(c, last['id']) if last else None  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.fallback_resume_reason
                if resume:
                    add(
                        "bot",
                        bot["display_name"] + " needs attention",
                        f"{runtime}; {resume}",
                        bot=slug,
                        severity="warning",
                        needs_person=False,
                    )
                elif billing:
                    retry = H.shift(status["changed_at"], seconds=cooldown)  # pyright: ignore[reportUnknownMemberType] - untyped H.shift
                    add(
                        "bot",
                        bot["display_name"] + " needs attention",
                        f"{runtime}; queued work waits until {retry[:10]} {retry[11:16]} UTC, "
                        "check the API key's plan and billing",
                        bot=slug,
                        needs_person=False,
                        **({} if streak >= LIMIT_STRIKES else {"severity": "warning"}),
                        action="Check the API key's plan and billing, or set a fallback harness in Settings → Agents.",
                    )
                elif cooldown > LIMIT_COOLDOWN_LONG:
                    retry = H.shift(status["changed_at"], seconds=cooldown)  # pyright: ignore[reportUnknownMemberType] - untyped H.shift
                    add(
                        "bot",
                        bot["display_name"] + " needs attention",
                        f"{runtime}: subscription quota exhausted; queued work waits until {retry[:10]} "
                        f"{retry[11:16]} UTC",
                        bot=slug,
                        severity="warning",
                        needs_person=False,
                        action="Wait for the subscription reset, or set a fallback harness in Settings → Agents.",
                    )
                # A reported reset says when the limit lifts, so a streak is no reason to check the subscription.
                elif streak >= LIMIT_STRIKES and not reset:
                    retry = H.shift(status["changed_at"], seconds=cooldown)  # pyright: ignore[reportUnknownMemberType] - untyped H.shift
                    add(
                        "bot",
                        bot["display_name"] + " needs attention",
                        f"{runtime}, three times in a row; queued work waits until {retry[11:16]} UTC, "
                        "check the subscription or the API-key fallback on its Mac",
                        bot=slug,
                        needs_person=False,
                        action="Check the subscription or set a fallback harness in Settings → Agents.",
                    )
                else:
                    retry = H.shift(status["changed_at"], seconds=cooldown)  # pyright: ignore[reportUnknownMemberType] - untyped H.shift
                    add(
                        "bot",
                        bot["display_name"] + " needs attention",
                        f"{runtime}; resumes at {retry[11:16]} UTC",
                        bot=slug,
                        severity="warning",
                        needs_person=False,
                    )
        jobs = queues[slug]
        queued = jobs["queued"]
        if location.get("agent"):
            # A synced agent is handed its messages at a sync, which marks them delivered; it never reads them in Tico.
            # Batch the privacy check (readable_messages primes once); a per-row message_readable re-fetched each
            # message and scaled with the agent's unread inbox on every /status and /operations poll.
            unread = "delivered_at IS NULL" if location["agent"].get("synced") else "read_at IS NULL"
            waiting = [
                {"id": row["id"]}
                for row in c.execute(
                    "SELECT id FROM messages WHERE recipient_id=? AND " + unread + " "
                    "AND (expires_at IS NULL OR expires_at > ?) AND deleted_at IS NULL",
                    ("bot:" + slug, H.now()),
                )
            ]
            queued = len(privacy.readable_messages(c, privacy.actor(who), waiting))  # pyright: ignore[reportUnknownMemberType] - untyped privacy.readable_messages, privacy.actor
        uncertain = jobs["uncertain"]
        if uncertain:
            from .execution import tico_chosen

            uncertain -= tico_chosen(c, who, slug)
        if uncertain and not mac_offline:
            noun = "run" if uncertain == 1 else "runs"
            queued_note = (
                f" {queued} other request{' is' if queued == 1 else 's are'} still queued."
                if queued
                else " Other work can continue."
            )
            # A stopped run is held so an automatic retry cannot repeat an outside action. It is
            # useful in Settings, but age alone never turns it into an interruption for a person.
            from .execution import held_back, held_runs, isolation_refused, left_by_tico, stopped_rows, unreviewed

            runs = held_runs(c, who, auth, slug)
            named = "; ".join(f"\"{h['title']}\" (owner {h['owner_name']})" for h in runs)
            held_note = f" Held: {named}." if named else ""
            waiting, waiting_on = held_back(c, who, auth, slug)
            left = left_by_tico(c, who, slug)
            if isolation_refused(c, who, auth, slug):
                # Not a possible outside action: the bot's model can't run on its computer, and its later work waits
                # behind the held run until a person acts.
                add(
                    "uncertain_work",
                    f"{bot['display_name']} can't run on its computer",
                    gateway.run_status(gateway.NOT_ISOLATED) + f".{held_note} Its other work waits behind this run.",  # pyright: ignore[reportUnknownMemberType] - untyped gateway.run_status
                    bot=slug,
                    action="Pick another model in Settings → Agents, or move the bot to a computer with "
                    "Tico's Docker runner, then review its stopped run.",
                )
            elif waiting or left:
                # Work is stuck behind it (the claim's own fence), or Tico settled the rest of its run and left
                # it: only a review lets it go. Agent Ops holds that review (its held-run task), so the person's status
                # dot stays out of it and Health lists it. One short line per run, with its own Try again / Don't
                # retry: the detail says only why they stopped and what waits; the rows name them.
                rows, run_count = stopped_rows(c, who, auth, slug)
                count = run_count or uncertain
                can_review = who.actor == "bot:botops" or auth.operator(c, who, slug)
                if not can_review:
                    # Only the operator or Agent Ops may decide (reconcile_job): nobody else is handed the handles.
                    rows = [{k: v for k, v in row.items() if k != "jobs"} for row in rows]
                noun = "run" if count == 1 else "runs"
                behind = (
                    f"{waiting} queued request{' waits' if waiting == 1 else 's wait'} until you decide."
                    if waiting
                    else "Tico can't safely decide it on its own."
                )
                causes = {row["cause"] for row in rows}
                why = ""
                # Only when every run is listed: a run past the first few may have stopped for another reason.
                if rows and len(rows) == count and len(causes) == 1 and rows[0]["routine"]:
                    cause, these = causes.pop(), "this run" if count == 1 else "these runs"
                    found = [H.parse_ts(row["at"]) for row in rows if row["at"]]  # pyright: ignore[reportUnknownMemberType] - untyped H.parse_ts
                    read = [t for t in found if t is not None]
                    # Every stamp read: sort and compare datetimes. One unreadable (parse_ts gave None): sort the raw
                    # values as main did, so its sort or subtraction raises main's own TypeError, or no time is named.
                    stamps = sorted(read) if len(read) == len(found) else sorted(cast("list[datetime]", found))
                    # One restart names its time; stops spread over a while (a busy evening) do not share one.
                    at = (
                        stamps[0].strftime("%H:%M")
                        if stamps and len(stamps) == len(rows) and (stamps[-1] - stamps[0]).total_seconds() <= 600
                        else None
                    )
                    when = f" at {at} UTC" if at else ""
                    why = {
                        "update": f"{these.capitalize()} stopped during Tico's update{when}",
                        "interrupted": f"Its computer interrupted {these}{when}, usually for a restart",
                        "quota": f"{these.capitalize()} stopped at a usage limit",
                        "capacity": f"{these.capitalize()} stopped because the AI service was busy",
                        "timeout": f"Its computer stopped answering during {these}",
                    }[cause]
                    why += ", not a bug. "
                add(
                    "uncertain_work",
                    f"{bot['display_name']} has {count} stopped {noun} holding up work",
                    why + behind,
                    bot=slug,
                    needs_person=False,
                    action="review",
                    held_back=waiting,
                    held_tasks=waiting_on,
                    runs=rows,
                    more_runs=max(0, count - len(rows)),
                    can_review=can_review,
                )
            elif (late := unreviewed(c, who, slug))[0]:
                # Two hours with no decision: Health lists it for whoever may read the bot, and Agent Ops's held-run review
                # decides it. Nobody is interrupted for it, so only the operator's severity differs.
                count, hours = late
                them = "it" if count == 1 else "them"
                newer = uncertain - count
                more = f" {newer} more stopped since." if newer > 0 else ""
                operator = auth.operator(c, who, slug)
                # The same rows as the card above, so Try again / Don't retry act on each run here too.
                rows, run_count = stopped_rows(c, who, auth, slug)
                can_review = who.actor == "bot:botops" or operator
                if not can_review:
                    rows = [{k: v for k, v in row.items() if k != "jobs"} for row in rows]
                add(
                    "uncertain_work",
                    f"{bot['display_name']} has {count} stopped run{'' if count == 1 else 's'} waiting {hours} h",
                    f"Nobody has decided {them} yet.{more}{queued_note} Choose Try again or Don't retry.",
                    bot=slug,
                    severity="error" if operator else "warning",
                    needs_person=False,
                    action="review",
                    waiting_hours=hours,
                    runs=rows,
                    more_runs=max(0, run_count - len(rows)),
                    can_review=can_review,
                )
            else:
                add(
                    "uncertain_work",
                    f"{bot['display_name']} saved {uncertain} stopped {noun} for later",
                    "The bot stopped before returning an answer. Tico paused only that request so it "
                    f"will not repeat a possible outside action.{held_note}{queued_note} Review it whenever useful.",
                    bot=slug,
                    severity="warning",
                    needs_person=False,
                    action="review",
                )
        agent = location.get("agent")
        if agent and bot["state"] == "active" and not agent["credential"]:
            add(
                "agent",
                bot["display_name"] + " has no agent credential",
                "Create one in Settings → Agents and install it in the " + agent["harness"] + " profile.",
                bot=slug,
                needs_person=False,
            )
        elif agent and bot["state"] == "active" and not location["online"] and agent.get("synced"):
            detail = (
                "Last sync " + agent["last_seen_at"] + "." if agent["last_seen_at"] else "No history has synced yet."
            )
            if queued:
                detail += (
                    f" {queued} message{'s' if queued != 1 else ''} wait{'s' if queued == 1 else ''} for the next sync."
                )
            add(
                "agent",
                bot["display_name"] + "'s history has not synced lately",
                detail,
                bot=slug,
                since=agent["last_seen_at"],
                severity="warning",
                needs_person=False,
                action="Run the Tico sync in " + (agent.get("label") or "the agent") + " to refresh this copy.",
            )
        elif agent and bot["state"] == "active" and not location["online"]:
            detail = (
                "Last heartbeat " + agent["last_seen_at"] + "."
                if agent["last_seen_at"]
                else "No heartbeat yet: install the credential and the heartbeat timer on its box."
            )
            if queued:
                detail += f" {queued} unread message{'s' if queued != 1 else ''} waiting in its inbox."
            add(
                "agent",
                bot["display_name"] + "'s " + agent["harness"] + " agent has not reported in",
                detail,
                bot=slug,
                since=agent["last_seen_at"],
                needs_person=False,
            )
        elif agent:
            pass  # an external agent that reported in lately: no computer to check
        elif bot["state"] == "active" and not location["machine"] and (cloud := cloud_machines.coming(c, slug)):
            # A Tico Cloud bot goes on its cloud machine's computer once it enrolls: nothing to assign. Only a
            # machine that failed needs a person; out of credit is the company's strip.
            failed = cloud["status"] == "failed"
            add(
                "machine",
                f"{bot['display_name']} is waiting for {cloud['label']} to start",
                cloud["words"] + (f". {queued} saved request{'s' if queued != 1 else ''} waiting." if queued else "."),
                bot=slug,
                needs_person=failed,
                severity="error" if failed else "warning",
                action="Replace it in Settings → Computers." if failed else None,
            )
        elif bot["state"] == "active" and not location["machine"]:
            # Nothing waiting means nothing urgent: a bot nobody has placed yet is setup, not a fault.
            add(
                "machine",
                bot["display_name"] + " has no computer",
                f"{queued} saved request{'s are' if queued != 1 else ' is'} waiting."
                if queued
                else "Assign a registered computer before new work arrives.",
                bot=slug,
                needs_person=False,
                severity="error" if queued else "warning",
                action="Assign a registered computer in Settings → Agents." if queued else None,
            )
        elif bot["state"] == "active" and location["machine"] and not location["online"]:
            # One issue per machine, not one per bot: the person can only do one thing about it.
            entry = offline.setdefault(
                location["machine"]["runner_id"],
                {
                    "label": location["machine"]["label"],
                    "since": location["machine"]["last_seen_at"],
                    "owner_id": location["machine"]["owner_id"],
                    "bots": [],
                    "slugs": [],
                    "queued": 0,
                },
            )
            entry["bots"].append(bot["display_name"])
            entry["slugs"].append(slug)
            entry["queued"] += queued
        elif bot["state"] == "active" and location["online"] and not location["ready"]:
            problems = location.get("readiness", {}).get("problems") or ["Local setup is incomplete."]
            add(
                "readiness",
                bot["display_name"] + " is not ready",
                problems[0],
                bot=slug,
                machine=location["machine"]["runner_id"],
                needs_person=False,
            )
    from .health import NEEDS_YOU_MINUTES, quiet_minutes, silent_computers

    # Whether a computer has stopped is the shared rule over all its queued work, not only what this viewer may read.
    silent: set[Any] = {x["id"] for x in silent_computers(c)} if offline else set()
    # Machines Tico stopped because the company is out of credit are one account-wide cause with one fix, Add credit:
    # one card for all of them, never restart advice that cannot help (task #423).
    frozen: set[Any] = cast("set[Any]", cloud_machines.credit_stopped(c)) & set(offline) if offline else set()  # pyright: ignore[reportUnknownMemberType] - untyped cloud_machines.credit_stopped
    if frozen:
        stopped = [offline[r] for r in offline if r in frozen]
        labels = [x["label"] for x in stopped]
        named = labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]
        waiting_bots = sum(len(x["bots"]) for x in stopped)
        queued_total = sum(x["queued"] for x in stopped)
        add(
            "cloud_credit",
            "Out of credit",
            f"{len(stopped)} cloud machine{'s' if len(stopped) != 1 else ''} stopped · "
            f"{waiting_bots} bot{'s' if waiting_bots != 1 else ''} waiting",
            needs_person=who.role == "owner",
            more=f"Tico stopped {named} because the company is out of credit."
            + (
                f" {queued_total} saved request{'s are' if queued_total != 1 else ' is'} waiting."
                if queued_total
                else ""
            )
            + " Add credit and they start again; restarting them does not help.",
            machines=sorted(frozen),
            action="Add credit.",
        )
        issues[-1]["bots"] = [slug for x in stopped for slug in x["slugs"]]
    for runner_id, entry in offline.items():
        if runner_id in frozen:
            continue
        names = entry["bots"]
        listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        cannot = "cannot run until it reconnects"
        waiting = (
            f" {entry['queued']} saved request{'s are' if entry['queued'] != 1 else ' is'} waiting."
            if entry["queued"]
            else ""
        )
        quiet = quiet_minutes(entry["since"])
        if runner_id in silent:
            # Work piling up behind a computer that stopped checking in is an outage, not a blip. Its owner is the one
            # who can bring it back (the company owner when no current person enrolled it), so after a while it is
            # theirs to handle; the title stays the same as the minutes pass, so it opens for them once.
            operator = entry["owner_id"] or ""
            person = cast("dict[str, Any] | None", P.person(operator, V.roster(c))) if operator else None  # pyright: ignore[reportUnknownMemberType] - untyped P.person
            mine = who.actor == "human:" + operator or (
                who.role == "owner" and (not person or bool(person.get("hidden")))
            )
            count = len(names)
            action = (
                f"Wake {entry['label']} and check that {auth.settings.app_name} runs there: "
                "`tico-computer status` says what stopped, `tico-computer restart` starts it again."
            )
            # One line on the card; the bots, the requests and the restart steps are its tooltip (`more`).
            add(
                "machine",
                entry["label"] + " offline",
                f"{count} bot{'s' if count != 1 else ''} waiting · {quiet} min",
                machine=runner_id,
                since=entry["since"],
                needs_person=mine and quiet >= NEEDS_YOU_MINUTES,
                action=action,
                more=f"No word from it for {quiet} minutes. {listed} {cannot}.{waiting} {action}",
            )
        else:
            # A computer offline for a moment (asleep, a restart) clears itself when it reconnects.
            add(
                "machine",
                entry["label"] + " is offline",
                f"{listed} {cannot}.{waiting}",
                machine=runner_id,
                since=entry["since"],
                severity="warning",
                needs_person=False,
            )
        issues[-1]["bots"] = entry["slugs"]  # the bot pages find their machine's issue by this
    if who.role == "owner":
        # Container backups report through replication; imported VM timer history stays historical.
        managed_backups = bool(os.environ.get("TICO_BACKUP_MODE"))
        runners = c.execute(
            "SELECT id,label,owner_id,last_seen_at,revoked_at,version,checkout,restart_requested_at "
            "FROM runners_with_state WHERE revoked_at IS NULL"
        ).fetchall()
        busy = V.runner_busy_many(c, [row["id"] for row in runners])  # every computer's running turns in one read
        for row in runners:
            online = runner_online.is_online(row["last_seen_at"])
            if online and not V.runner_version_supported(row["version"]):
                add(
                    "runner_version",
                    row["label"] + " needs a runner update",
                    "Install the current " + auth.settings.app_name + " runner before assigning new work.",
                    machine=row["id"],
                    action="Update this runner in Settings → Computers.",
                )
            if online:
                V.checkout_issue(add, row, busy[row["id"]])
        for row in c.execute("SELECT service,last_error,detail FROM service_health WHERE last_error IS NOT NULL"):
            if managed_backups and row["service"] in SNAPSHOT_BACKUP_ROWS:
                continue
            detail = json.loads(row["detail"] or "{}")
            if row["service"] == "github:token":
                # Only the App itself failing is a system problem, and only while it is recent and unrecovered.
                from . import health

                failure = health.token_failure(c)
                if failure:
                    add(
                        "service",
                        "GitHub needs attention",
                        failure["message"] or "GitHub would not issue a token.",
                        needs_person=False,
                        action=failure["action"],
                    )
                continue
            add(
                "service",
                row["service"] + " needs attention",
                row["last_error"] or "The last check failed.",
                needs_person=bool(detail.get("needs_person")),
                action=detail.get("action"),
            )
        # Google connections: the Workspace key that stopped working (backend/google_workspace.py).
        from . import google_workspace

        key: dict[str, Any] | None = google_workspace.active(c)  # pyright: ignore[reportUnknownMemberType] - untyped google_workspace.active
        if key and key["status"] == "failing":
            add(
                "google_workspace",
                "The Google Workspace key is failing",
                key["last_error"] or "Google has refused the Workspace key for too long.",
                needs_person=True,
                action="Check the key in Library > Apps > More > Email settings.",
            )
        # A backup that stops running never writes an error, so age is checked here with
        # the same limits as the CloudWatch alarms; the hub is the notification channel.
        # Both run daily after 03:00 UTC and the restore check retries hourly, so 36 hours
        # means the retries are failing too.
        if managed_backups:
            from . import health, replication

            check = health._backups({"backup": replication.status()}, auth.settings)  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType] - health's _backups, as views.py read it; untyped replication.status
            if check["status"] in ("warn", "bad"):
                add(
                    "service",
                    "Backups need attention",
                    check["summary"],
                    severity="error" if check["status"] == "bad" else "warning",
                    action="Review Backups in Settings → Status → Health.",
                )
        for service, label, limit in (
            ()
            if managed_backups
            else (("backup", "verified backup", 36), ("restore-check", "isolated restore check", 36))
        ):
            row = c.execute("SELECT last_succeeded_at FROM service_health WHERE service=?", (service,)).fetchone()
            last = H.parse_ts(row["last_succeeded_at"]) if row and row["last_succeeded_at"] else None  # pyright: ignore[reportUnknownMemberType] - untyped H.parse_ts
            if last and last < got(H.parse_ts(H.shift(H.now(), hours=-limit))):  # pyright: ignore[reportUnknownMemberType] - untyped H.parse_ts, H.shift, H.now
                hours = int((got(H.parse_ts(H.now())) - last).total_seconds() // 3600)  # pyright: ignore[reportUnknownMemberType] - untyped H.parse_ts, H.now
                add(
                    "service",
                    service + " needs attention",
                    "The last "
                    + label
                    + " succeeded "
                    + str(hours)
                    + " hours ago; check backup.log and the timers on the server.",
                    action="Check backup.log and the server timers.",
                )
    return issues


def own_sign_in(c: Any, bot: Any, settings: Any = None) -> str:
    """Why this bot's model is not signed in on its own computer (backend/readiness.py, the rule Health's stuck
    check and the model picker use), or '' when its computer is signed in or it waits on something else."""
    from .readiness import can_run, own_harness  # pyright: ignore[reportUnknownVariableType] - readiness is partly untyped: can_run, own_harness

    config = BS.one(c, bot)
    runtime = cast("str | None", providers.bot_choice(c, settings, json.loads(config[0] or "{}") if config else {})[0])  # pyright: ignore[reportUnknownMemberType] - untyped providers.bot_choice
    verdict: dict[str, Any] = (
        cast("dict[str, Any]", can_run(c, bot, runtime, harness=own_harness(c, bot, runtime))) if runtime else {}
    )
    return (verdict.get("problem") or "its model is not signed in") if verdict.get("sign_in") else ""


def free_turn(c: Any, bot: Any, location: Any, human: Any = False) -> str:
    """The computer where no turn can start now, or '': its start places are all taken by running and starting turns
    (start_places.held), or it already holds as many claimed turns as it may lease (start_places.live_limit). Work no
    person asked for (not `human`) finds it full one place sooner (start_places.routine_limit)."""
    machine: dict[str, Any] = location.get("machine") or {}
    row = c.execute("SELECT * FROM runners_with_state WHERE id=?", (machine.get("runner_id"),)).fetchone()
    if not row:
        return ""
    from .start_places import held, live, live_limit, routine_full, turn_limit  # pyright: ignore[reportUnknownVariableType] - start_places is partly untyped: held, live, live_limit, routine_full, turn_limit

    rid = machine["runner_id"]
    if not human:
        return (machine.get("label") or "its computer") if routine_full(c, row) else ""
    full = sum(cast("Mapping[Any, int]", held(c, rid)).values()) >= cast("int", turn_limit(row)) or sum(
        cast("Mapping[Any, int]", live(c, rid)).values()
    ) >= cast("int", live_limit(row))
    return (machine.get("label") or "its computer") if full else ""


def cloud_machine_wait(c: Any, bot: Any):
    from .cloud_machines import waiting

    return waiting(c, bot)


def queued_label(
    c: Any,
    bot: Any,
    location: Any,
    settings: Any = None,
    human: Any = False,
    behind: Any = False,
    queued: Any = False,
    job: Any = None,
    message: Any = None,
) -> tuple[str, str]:
    """(label, readiness_reason) for a bot's queued work: what it is waiting for, in a person's words. `human`: a
    person's message; `behind`: the bot is still answering earlier work in this same conversation; `queued`: it was
    sent with queue, so it waits for that turn to end rather than steering into it (backend/delivery.py); `job`: the
    queued run's row, when the label is its own (a hold on that run alone, backend/holds.py), and `message` its
    message when read already (else holds reads the job's own when a hold needs it)."""
    V = _V()
    from .start_places import computer_hold  # pyright: ignore[reportUnknownVariableType] - start_places is partly untyped: computer_hold
    from .cloud_machines import resting  # pyright: ignore[reportUnknownVariableType] - cloud_machines is partly untyped: resting
    from . import org_turns, queue_refusals, wait_reasons

    asleep = cast("dict[str, Any]", location.get("machine") or {}).get("runner_id") in resting(c)
    bot_state = H.bot(c, bot)["state"]
    label, readiness_reason = "Saved — queued", ""
    asks = job is not None and settings is not None  # else the label is about new work, not one queued run

    @cache
    def seen() -> dict[str, Any]:
        return cast("dict[str, Any]", queue_refusals.state(c, bot))

    @cache
    def own_reason(login_held: bool) -> str:
        """Why the claim passes over this very run, '' when it does not. `seen` is about the bot's oldest held run and
        `login_held` about its default model's login, and this run can wait for neither: the claim is asked when one of
        the two could be mistaken for its own reason."""
        found = seen()
        if asks and found.get("job") != job["id"] and (found or login_held):
            found = cast("dict[str, Any]", queue_refusals.ask_job(c, settings, bot, job["id"], found))
        return str(found.get("reason") or "")

    draining = c.execute("SELECT 1 FROM bot_control WHERE bot=? AND draining=1", (bot,)).fetchone()
    from . import company_pause

    company = company_pause.record(c)
    # A drain is either Tico updating itself (the deploy finishes each
    # bot's current run, then holds new ones until it is back) or a person pausing it.
    if company is not None:
        label = "Saved — waiting: " + company_pause.waiting_words(company)
    elif draining and V.deploy_draining(c, bot):
        label = "Saved — Tico is updating; this starts when the update finishes"
    elif draining:
        label = "Saved — this bot is paused; this starts when it's resumed"
    elif bot_state != "active":
        label = "Saved — bot " + bot_state
    elif stop := holds.queued_reason(c, bot, human, job, message):
        # Tico stopped the bot (failed runs, run budget), holds this run (its claim failed), or it waits out a failed
        # run: the words say why (backend/holds.py).
        label = "Saved — " + stop
    elif (not location["online"] or asleep) and (cloud := V.cloud_machine_wait(c, bot)):
        # Its own cloud machine is stopped or starting (backend/cloud_machines.py): the words say which, or why not.
        label = "Saved — " + cloud
    elif not location["online"]:
        label = "Saved — waiting for " + (
            cast("dict[str, Any]", location["machine"] or {}).get("label") or "a registered computer"
        )
    elif not location["awake"]:
        label = (
            "Saved — waiting for "
            + (cast("dict[str, Any]", location["machine"] or {}).get("label") or "a registered computer")
            + " to stay awake"
        )
    elif (kind := holds.why(c, bot, kinds=(holds.USAGE_LIMIT,))) and (not asks or own_reason(True) == kind):
        # Its login waits out a usage limit (the claim's cooling_off), which holds.SAVED leaves out.
        label = "Saved — waiting: " + holds.words(c, bot, kind, job)
    elif own_reason(bool(kind)) == "payer_wait":
        # Its Paid by plan can't take this very turn now. The claim's last look (`seen`) can be about other, private
        # work of this bot: its plan, reset and turns are said only on that job's own label.
        own = job is not None and seen().get("job") == job["id"]
        label = "Saved — waiting: " + (
            (own and str(queue_refusals.limit_words(seen().get("payer")))) or wait_reasons.say("payer_wait")[0]  # pyright: ignore[reportUnknownMemberType] - untyped queue_refusals.limit_words
        )
    elif settings and org_turns.admission(c)['at_stop']:  # pyright: ignore[reportUnknownMemberType] - untyped org_turns.admission
        # Admission only: queued labels must not classify every bot's readiness and spend on each chat/status poll.
        label = 'Saved — ' + org_turns.REASON
    elif c.execute(
        "SELECT 1 FROM runners WHERE id=? AND turns_at_once=0",
        (cast("dict[str, Any]", location.get("machine") or {}).get("runner_id"),),
    ).fetchone():
        computer = cast("dict[str, Any]", location["machine"] or {}).get("label") or "its computer"
        label = f"Saved — {computer} is paused; this starts when it's resumed"
    elif cast("dict[str, Any]", location.get("machine") or {}).get("runner_id") and (
        hold := computer_hold(c, location["machine"]["runner_id"], person=human)
    ):
        # On Linux, a person's priority cannot make memory available for another process.
        label = "Saved — waiting: " + hold[1]
    elif start_places.disk_full(c, cast("dict[str, Any]", location["machine"] or {}).get("runner_id")):  # pyright: ignore[reportUnknownMemberType] - untyped start_places.disk_full
        computer = cast("dict[str, Any]", location["machine"] or {}).get("label") or ""
        label = "Saved — " + wait_reasons.say("disk_full", computer=computer)[0]
    elif not location["ready"]:
        problems: list[Any] = cast("dict[str, Any]", location.get("readiness") or {}).get("problems") or []
        if any(str(p).startswith("No AI provider is chosen") for p in problems):
            readiness_reason = "missing_provider"
            label = "Saved — no AI provider is chosen"
        elif verdict := V.own_sign_in(c, bot, settings):
            # Only this bot's own model, on its own computer: a bot that waits on anything else keeps its own reason.
            readiness_reason = "model_sign_in"
            label = "Saved — " + verdict
        else:
            label = "Saved — " + str(problems[0]) if problems else "Saved — waiting for computer setup"
    elif behind:
        # Whether the running turn takes it (`steer`) or it waits for the next one; chat offers Stop and redirect.
        from .harnesses import steers  # pyright: ignore[reportUnknownVariableType] - harnesses is partly untyped: steers

        config = BS.one(c, bot)
        config = json.loads(config[0]) if config else cast("dict[str, Any]", {})
        label = (
            "Saved — steering this turn"
            if not queued and steers(config, config.get("runtime"))
            else "Saved — queued for the next turn"
        )
    elif runner_versions.holding_since(c, cast("dict[str, Any]", location.get("machine") or {}).get("runner_id")):  # pyright: ignore[reportUnknownMemberType] - untyped runner_versions.holding_since
        # Its computer takes no new work until its running turns end and it updates (docs/updates.md).
        progress = runner_versions.drain_progress(  # pyright: ignore[reportUnknownMemberType] - untyped runner_versions.drain_progress
            c, cast("dict[str, Any]", location.get("machine") or {}).get("runner_id")
        )
        label = "Saved — waiting for the computer to update" + (f": {progress}" if progress else "")
    elif start_places.at_turn_limit(c, bot, person=human):  # pyright: ignore[reportUnknownMemberType] - untyped start_places.at_turn_limit
        label = "Saved — at its turn limit"
    elif computer := V.free_turn(c, bot, location, human):
        label = "Saved — waiting for a free turn on " + computer
    return label, readiness_reason


# Up to this many waiting jobs, a read that wants one task's checks each of them; past it, it starts from the task's own
# messages. Either way neither a long queue nor a long thread alone makes a task slow to open.
SHORT_QUEUE = 64


def queue_is_long(c: Any) -> bool:
    """Whether more than SHORT_QUEUE jobs wait on this server, reading at most one past that many index entries."""
    sql = f"SELECT 1 FROM jobs INDEXED BY jobs_queued WHERE state='queued' LIMIT 1 OFFSET {SHORT_QUEUE}"
    return c.execute(sql).fetchone() is not None


_WAIT_COLUMNS = f"SELECT j.id,j.bot_id,j.message_id,j.state,{H.in_person_name_sql()} AS person_sent "
# The queued job of a task, read from the queue. INDEXED BY jobs_queued: the expression on the message cannot use an
# index, and with a stale sqlite_stat1 row for messages the planner scans all of them.
TASK_WAIT_SQL = (
    _WAIT_COLUMNS + "FROM jobs j INDEXED BY jobs_queued "
    "JOIN messages m ON m.id=j.message_id "
    "JOIN conversations cv ON cv.id=m.conversation_id "
    f"WHERE j.state='queued' AND {H.MESSAGE_TASK_SQL}=?1 ORDER BY j.created_at, j.id LIMIT 1"
)
_REF_TASK_ID = (
    "CASE WHEN json_valid(refs,6) THEN CASE WHEN json_type(refs,'$.task_id')='array' "
    "THEN json_extract(refs,'$.task_id[0]') ELSE json_extract(refs,'$.task_id') END END"
)
# The same job when the queue is long, found from the messages that can be the task's: those whose refs name it
# (`$.task`, or `$.task_id`) and those in its own room, each once (UNION: a wake there is both). Each one's job is read
# by its message (UNIQUE), then MESSAGE_TASK_SQL decides as everywhere. CROSS JOIN, and the `+` that keeps jobs_queued
# out, hold that order whatever sqlite_stat1 says.
TASK_WAIT_LONG_QUEUE_SQL = (
    "WITH near(id) AS (SELECT id FROM message_refs WHERE ref_task_id=?1 "
    f"UNION SELECT id FROM messages INDEXED BY messages_ref_task_id_key WHERE {_REF_TASK_ID}=?1 "
    "UNION SELECT r.id FROM conversations room CROSS JOIN messages r ON r.conversation_id=room.id "
    "WHERE room.task_id=?1) " + _WAIT_COLUMNS + "FROM near CROSS JOIN jobs j ON j.message_id=near.id "
    "CROSS JOIN messages m ON m.id=j.message_id "
    "CROSS JOIN conversations cv ON cv.id=m.conversation_id "
    f"WHERE +j.state='queued' AND {H.MESSAGE_TASK_SQL}=?1 ORDER BY j.created_at, j.id LIMIT 1"
)


def task_wait(c: Any, task_id: Any, settings: Any = None) -> str:
    """What this task's queued run waits for ("Waiting for a free turn on Studio Mac"), or '' when none is queued."""
    V = _V()
    sql = V.TASK_WAIT_LONG_QUEUE_SQL if V.queue_is_long(c) else V.TASK_WAIT_SQL
    job = c.execute(sql, (task_id,)).fetchone()
    if not job:
        return ""
    label = V.queued_label(
        c, job["bot_id"], V.machine(c, job["bot_id"]), settings, human=bool(job["person_sent"]), job=job
    )[0]
    reason = label.removeprefix("Saved — ")
    return "Queued" if reason == "queued" else reason[:1].upper() + reason[1:]


CHECKOUT_BEHIND_HOURS = 1


def runner_busy(c: Any, runner_id: Any):
    """Turns running on a computer now: what a restart would wait for."""
    return c.execute(
        "SELECT count(*) FROM attempts WHERE runner_id=? AND state IN ('leased','running') AND lease_until>?",
        (runner_id, H.now()),
    ).fetchone()[0]


def runner_busy_many(c: Any, runner_ids: Any) -> dict[Any, int]:
    """runner_busy for many computers, {runner: turns}, in one read per 500 computers."""
    found: dict[Any, int]
    now, found = H.now(), {}
    ids = sorted(set(runner_ids))
    for part in H.chunks(ids):
        found.update(
            c.execute(
                "SELECT runner_id,count(*) FROM attempts WHERE runner_id IN (%s) "
                "AND state IN ('leased','running') AND lease_until>? GROUP BY runner_id" % ",".join("?" * len(part)),
                (*part, now),
            ).fetchall()
        )
    return {rid: found.get(rid, 0) for rid in runner_ids}


def restart_issue(add: Any, row: Any, busy: Any, since: Any = None):
    """Behind main, or pulled but not restarted: one plain line and a Restart button The runner also does this by itself; the button is for now."""
    if row["restart_requested_at"]:
        detail = "Restarting" + (
            f" after {busy} running turn{'s' if busy != 1 else ''} finish{'es' if busy == 1 else ''}."
            if busy
            else " now. Nothing is running, so nothing will be interrupted."
        )
    elif busy:
        detail = f"{busy} turn{'s are' if busy != 1 else ' is'} running; a restart waits for {'them' if busy != 1 else 'it'} to finish."
    else:
        detail = "Nothing is running, so nothing will be interrupted."
    add(
        "runner_checkout",
        row["label"] + " has a Tico update",
        detail,
        machine=row["id"],
        since=since,
        severity="warning",
        restart=not row["restart_requested_at"],
    )
    return True


def checkout_issue(add: Any, row: Any, busy: Any = 0):
    """A runner whose checkout is not what main says (#492): the production runner ran 28 commits
    behind for a day because a bot committed in it. Local commits never fast-forward, so they are
    said at once; being behind is said once it has lasted an hour (a pull is on its way before)."""
    V = _V()
    checkout: dict[str, Any] = H._json(row["checkout"], {}) or {}  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType] - hubdb's _json, as views.py read it
    if not checkout:
        return
    ahead, behind = int(checkout.get("ahead") or 0), int(checkout.get("behind") or 0)
    if ahead:
        add(
            "runner_checkout",
            row["label"] + "'s checkout has commits that are not on main",
            f"{ahead} local commit{'s' if ahead != 1 else ''}"
            + (f" and {behind} behind main" if behind else "")
            + ": it cannot fast-forward, so it will not pick up new code until someone sorts it out.",
            machine=row["id"],
            since=checkout.get("checked_at"),
            action="On that computer: push the commits through a pull request, or reset the checkout to main.",
        )
    elif behind and checkout.get("blocked"):
        # It cannot update itself (uncommitted changes, another branch, a dependency change):
        # a restart would not help, so say what is in the way at once.
        add(
            "runner_checkout",
            row["label"] + " can't update itself",
            f"{behind} commit{'s' if behind != 1 else ''} behind main: {checkout['blocked']}.",
            machine=row["id"],
            since=checkout.get("checked_at"),
            severity="warning",
            action="Tico repairs these links on the next update. No local work needs a decision."
            if str(checkout["blocked"]).startswith("only flattened Tico links:")
            else "On that computer: commit or stash the changes (or run pip install and scripts/tico-computer update "
            "for a dependency change); the runner then updates itself.",
        )
    elif behind:
        stamp = checkout.get("behind_since") or checkout.get("checked_at") or ""
        if stamp and stamp <= H.shift(H.now(), seconds=-V.CHECKOUT_BEHIND_HOURS * 3600):  # pyright: ignore[reportUnknownMemberType] - untyped H.shift, H.now
            V.restart_issue(add, row, busy, since=stamp)
    elif checkout.get("running") and checkout.get("head") and checkout["running"] != checkout["head"]:
        V.restart_issue(add, row, busy)
