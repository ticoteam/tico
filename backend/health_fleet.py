# pyright: strict
"""Health's computers and the work waiting on them: each computer's card (sign-in, Gateway, disk, session worktrees, route latency), the readiness warnings computers report for their bots, rejected and silent computers, queued work that waits and why, refused claims, and stuck turns.

health.py re-exports every name here, and the code reaches health's own helpers and imports through `_HE()` at call time, so a test that patches `health.<name>` still reaches it.
"""

from functools import cache
from typing import Any, cast

from .plain_time import minutes_words


# What health re-exports: the private ones too, which health itself and its callers use.
__all__ = [
    "_login_dependencies",
    "_gateway_covered",
    "_login_problem",
    "runner_route_latency",
    "SESSION_WORKTREES_MAX",
    "SESSION_WORKTREES_DISK_SHARE",
    "_session_worktrees",
    "_disk_row",
    "_computers",
    "_hosted_warnings",
    "_reported",
    "_rejected",
    "_needs_sign_in",
    "_plans_held",
    "_subscription_runtimes",
    "_has_working_subscription",
    "_rejected_summary",
    "_computer_login_fixes",
    "_rejected_fixes",
    "SILENT_MINUTES",
    "silent_computers",
    "quiet_minutes",
    "_bot_computers",
    "_queue_items",
    "_queue_words",
    "_silent_words",
    "_fenced_queue_reason",
    "_claimable",
    "queue_counts",
    "_waiting",
    "_limit",
    "refused_queues",
    "_movable",
    "runtime_choice",
    "TURNS_ON_PURPOSE",
    "turns_late",
    "_stuck",
    "holding_turns",
    "visible_turns",
    "_turn_words",
    "OUTSIDE_WAIT",
    "updating_words",
    "_can",
]


def _HE() -> Any:
    from . import health

    return cast(Any, health)


SILENT_MINUTES = 10  # a computer this quiet while work is queued for it has stopped, not blinked


def _queue_items(rows: Any, full: Any, bot_reader: Any):
    HE = _HE()
    items: list[Any] = []
    for row in rows[: HE.DIAGNOSTIC_LIMIT]:
        if bot_reader and row['reason'] == 'no_slot':
            continue  # Capacity is an explained queue, never a "no more slots" alert to a bot.
        oldest = row.get("oldest_queued", row["oldest"])
        minutes = max(0, HE.quiet_minutes(oldest))
        command = "tico run list " + HE.shlex.quote(row["slug"])
        fixes = [row["fix"]] if full and row.get("fix") else []
        if bot_reader:
            fixes = [HE._fix(command, "#/bot/" + row["bot"])]
        # Check summaries enter support reports; private refusal context stays on the bot's display row.
        why = (
            "Quarantined: queued work waits for the quarantine to clear."
            if row["reason"] == "quarantined"
            else row["why"]
        )
        items.append(
            {
                "bot": row["bot"],
                "name": row["name"],
                "queued": row["queued"],
                "dead": row.get("dead", 0),
                "quarantine_held": row.get("quarantine_held", 0),
                "held": row.get("held", 0),
                "oldest": oldest,
                "oldest_minutes": minutes,
                "reason": row["reason"],
                # `reason` is the row's main cause and `queued` its whole queue: count by reason from these groups.
                **(
                    {
                        "queue_reasons": [
                            {key: group[key] for key in ("reason", "queued", "oldest")}
                            for group in row["queue_reasons"]
                        ]
                    }
                    if row.get("queue_reasons")
                    else {}
                ),
                "text": f"{row['name'][:120]} ({row['slug']}): {HE._queue_words(row, minutes)}; {why}",
                "fixes": fixes,
                "fix": command if bot_reader else (row.get("fix") or cast("dict[Any, Any]", {})).get("label", ""),
            }
        )
    return items


def _queue_words(row: Any, minutes: Any):
    """A bot's queue in one phrase, split as Pipeline splits it: jobs that can start, jobs an interrupted run fences,
    jobs held on purpose, and refusal-count holds. The age is the oldest job named first."""
    HE = _HE()
    words: list[Any] = []
    if row["queued"]:
        words.append(f"{HE._plural(row['queued'], 'job')} queued, oldest {minutes_words(minutes)}")
    if row.get("dead"):
        age = "" if row["queued"] else f", oldest {minutes_words(minutes)}"
        words.append(f"{HE._plural(row['dead'], 'job')} behind an interrupted run awaiting review{age}")
    if row.get("held"):
        words.append(f"{row['held']} held on purpose")
    if row.get("quarantine_held"):
        words.append(
            f"{HE._plural(row['quarantine_held'], 'job')} held after repeated refusals; resumes after cooldown"
        )
    return "; ".join(words) or "nothing queued"


def _silent_words(computer: Any):
    """The work waiting behind a silent computer, split as Pipeline splits it."""
    HE = _HE()
    words = [f"{HE._plural(computer['queued'], 'job')} queued"] if computer["queued"] else []
    if computer["dead"]:
        words.append(f"{HE._plural(computer['dead'], 'job')} behind an interrupted run awaiting review")
    if computer.get("quarantine_held"):
        words.append(
            f"{HE._plural(computer['quarantine_held'], 'job')} held after repeated refusals; resumes after cooldown"
        )
    if computer.get("blocked"):
        words.append(f"{computer['blocked']} of them can't move (pinned, or saved only there)")
    if computer.get("moved"):
        words.append(f"{HE._plural(computer['moved'], 'job')} moved to other computers")
    return " and ".join(words)


def _login_dependencies(c: Any, settings: Any) -> Any:
    """Active bots by computer and runtime for the tools that use a computer login.

    Returns ``(run_on, subscription_runtimes)``: *run_on* is
    ``{runner_id: {runtime: set(bots)}}``, *subscription_runtimes* is the
    frozenset of runtimes where every active bot that would need a computer
    login has an ``agent_subscriptions`` row instead (at least one bot does).

    One Health page asks up to three times, so a snapshot computes it once and shares it: callers must not change it.
    """
    return _HE().read_cache.value(
        c,
        ("health.login_dependencies", id(settings)),
        lambda: _read_login_dependencies(c, settings),
        shared=True,
    )


def _read_login_dependencies(c: Any, settings: Any) -> Any:
    HE = _HE()
    from .harnesses import harness_caps, normalize_fallback, resolve_harness  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

    record, found = HE.providers.load(c, settings), cast("dict[Any, Any]", {})
    paid = {
        (row["bot"], row["runtime"]) for row in HE.read_cache.rows(c, "SELECT bot,runtime FROM agent_subscriptions")
    }
    login_needed: set[Any] = set()
    paid_active: set[Any] = set()
    for row in HE.active_configs(c):
        config = HE.providers.fill(
            record, cast(Any, follow)(c, row['bot'], HE.H._json(row['config'], {}) or cast("dict[Any, Any]", {}))
        )
        fallback = cast(Any, normalize_fallback)(config.get('fallback')) or cast("dict[Any, Any]", {})
        for choice in (config, fallback):
            runtime = choice.get('runtime')
            caps = cast(Any, harness_caps)(cast(Any, resolve_harness)(choice, runtime), runtime)
            if (
                not runtime
                or HE.gateway_connection.is_tico(choice.get('model'))
                or caps.get('readiness') is False
                or caps.get('api_keys') == 'bot'
            ):
                continue
            if (row["bot"], runtime) in paid:
                paid_active.add(runtime)
            else:
                found.setdefault(row['runner_id'], cast("dict[Any, Any]", {})).setdefault(
                    runtime, cast("set[Any]", set())
                ).add(row['bot'])
                login_needed.add(runtime)
    return found, frozenset(paid_active - login_needed)


def _gateway_covered(c: Any, settings: Any, documents: Any) -> Any:
    """{runner_id: {runtime}}: the runtimes whose active bots' turns the Tico AI Gateway runs on each computer while its
    subscription is not signed in there. `documents` is each computer's readiness document; the rule is
    models_preset.gateway_line's, the claim's own."""
    HE = _HE()
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

    record, covered = HE.providers.load(c, settings), cast("dict[Any, Any]", {})
    for row in HE.active_configs(c):
        config = HE.providers.fill(
            record, cast(Any, follow)(c, row['bot'], HE.H._json(row['config'], {}) or cast("dict[Any, Any]", {}))
        )
        if HE.models_preset.gateway_line(c, row['bot'], documents.get(row['runner_id'], {}), settings, config=config):
            covered.setdefault(row['runner_id'], cast("set[Any]", set())).add(config.get('runtime'))
    return covered


def _login_problem(state: Any):
    # A missing/rejected login's detail still needs the sign-in action; failed can mean a folder problem.
    return str(
        state.get("data_problem") or (state.get("detail") if state.get("authenticated") == "failed" else "") or ""
    )[:200]


def runner_route_latency(c: Any, now: Any = None):
    """Merge the last fifteen minutes' histograms; averaging minute percentiles hides stalls."""
    HE = _HE()
    import time
    from .flight import _merge, quantile, route_minutes  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType] - untyped module

    routes = {
        f"POST /api/v2/attempts/{{aid}}/{name}": cast("dict[Any, Any]", {}) for name in ("inputs", "renew", "events")
    }
    rows = cast(Any, route_minutes)(c, int(now or time.time()) - 15 * 60, tuple(routes))
    if rows is None:
        return None
    for row in rows:
        cast(Any, _merge)(routes[row[0]], HE.json.loads(row[1] or "{}"))
    slow = {
        route.rsplit("/", 1)[-1]: cast(Any, quantile)(hist, 0.95)
        for route, hist in routes.items()
        if cast(Any, quantile)(hist, 0.95) > 1000
    }
    if slow:
        return HE._check(
            "runner_route_latency",
            "Runner request latency",
            "warn",
            "Runner requests exceed 1 s at p95 over the last 15 minutes: "
            + ", ".join(f"{name} {ms / 1000:.2f} s" for name, ms in slow.items()),
        )
    return None


# A bot's session worktrees on one computer that Health warns about: more than docs/sessions.md allows a bot, or more
# than this share of the computer's disk (one QA bot filled a disk with 68 of them, 102 GB).
SESSION_WORKTREES_MAX = 30


SESSION_WORKTREES_DISK_SHARE = 0.25


def _session_worktrees(document: Any, names: Any) -> Any:
    """Each bot's session worktrees on a computer (readiness `session_worktrees`, runner-rs/src/session_sizes.rs),
    largest first, each with its bot's name; [] when the computer does not report them."""
    report = document.get("session_worktrees")
    bots = cast(Any, report).get("bots") if isinstance(report, dict) else None
    if not isinstance(bots, dict):
        return cast("list[Any]", [])
    from .models import SESSION_WORKTREE_BYTES_MOST, SESSION_WORKTREES_MOST

    def fits(value: Any, most: Any):
        return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= most

    # A stored report the model would refuse today (an older server took it) is left out, never divided by.
    rows = [
        {"bot": bot, "name": names.get(bot, bot), "count": cast(Any, row)["count"], "bytes": cast(Any, row)["bytes"]}
        for bot, row in cast(Any, bots).items()
        if isinstance(row, dict)
        and fits(cast(Any, row).get("count"), SESSION_WORKTREES_MOST)
        and fits(cast(Any, row).get("bytes"), SESSION_WORKTREE_BYTES_MOST)
    ]
    return sorted(rows, key=lambda row: (-row["bytes"], -row["count"], row["bot"]))


def _disk_row(fresh: Any, document: Any, names: Any = None) -> Any:
    """A computer's disk for Health: its newest one-minute sample (`fresh`) when there is one, else its readiness disk,
    with the last clean-up the computer ran by itself (readiness `disk_cleanup`) and each bot's session worktrees on
    it."""
    HE = _HE()
    disk = {k: fresh[k] for k in ("total_bytes", "free_bytes")} if fresh else document.get("disk")
    if isinstance(disk, dict) and isinstance(document.get("disk_cleanup"), dict):
        disk = {**disk, "cleanup": document["disk_cleanup"]}
    sessions = HE._session_worktrees(document, names or cast("dict[Any, Any]", {}))
    if sessions:
        disk = {**(disk if isinstance(disk, dict) else {}), "session_worktrees": sessions}
    return cast(Any, disk)


def _computers(c: Any, runners_online: Any, settings: Any, limits: Any = None) -> Any:
    HE = _HE()
    from .readiness import computer_login, login_warning, SIGNED_OUT  # pyright: ignore[reportUnknownVariableType] - untyped module

    since = {r["id"] for r in runners_online}
    rows, fleet = cast("list[Any]", []), HE.runner_versions.load(c)
    _, assigned = HE.providers.runtimes_needed(c, settings)
    run_on, _ = HE._login_dependencies(c, settings)
    # The one default a computer installs for its first sign-in (providers.default_runtime), not every provider's
    # runtime while the company has no default model: the runner installs only that one.
    default = HE.providers.default_runtime(HE.providers.load(c, settings))
    wanted = {default} - {""}
    from .cloud_machines import resting as resting_machines  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .performance import latest_disks  # pyright: ignore[reportUnknownVariableType] - untyped module

    resting = cast(Any, resting_machines)(c)
    found = c.execute(
        "SELECT r.id,r.label,r.last_seen_at,r.platform,r.readiness,r.capabilities,"
        "coalesce(nullif(h.name,''),r.owner_id) AS owner_id FROM runners_with_state r "
        "LEFT JOIN humans h ON h.id=r.owner_id WHERE r.revoked_at IS NULL ORDER BY r.label"
    ).fetchall()
    # The disk as of its last minute's sample: readiness sends the disk again only when something else changed.
    disks = cast(Any, latest_disks)(c, [r["id"] for r in found])
    # Runtimes whose bots the Gateway runs meanwhile, since their subscription is not signed in (models_preset).
    covered = HE._gateway_covered(
        c, settings, {r["id"]: HE.read_cache.readiness(c, r["id"], r["readiness"]) for r in found}
    )
    # Each bot with session worktrees on a computer, named in one read.
    names = HE._bot_names(
        c,
        [
            bot
            for r in found
            for bot in (
                (
                    HE.read_cache.readiness(c, r["id"], r["readiness"]).get("session_worktrees")
                    or cast("dict[Any, Any]", {})
                ).get("bots")
                or cast("dict[Any, Any]", {})
            )
        ],
    )
    for r in found:
        document = HE.read_cache.readiness(c, r["id"], r["readiness"])
        runtimes = document.get("runtimes") or cast("dict[Any, Any]", {})
        rows.append(
            {
                "id": r["id"],
                "label": r["label"],
                "online": r["id"] in since,
                "last_seen_at": r["last_seen_at"],
                "resting": r["id"] in resting and r["id"] not in since,
                "platform": r["platform"] or "",
                "update": HE.runner_versions.view(fleet.get(r["id"])),
                # The disk as of its last minute's sample, else its readiness. The last clean-up the computer
                # ran by itself rides on its disk row (runner-rs/src/disk_clean.rs).
                "disk": HE._disk_row(disks.get(r["id"]), document, names),
                "owner_id": r["owner_id"],
                "container_exec": document.get("container_exec"),
                "compute": document.get("compute"),
                "github_auth": document.get("github_auth"),
                "browser_launch": document.get("browser_launch"),
                "engine": document.get("engine"),
                # Only what the company or an assigned bot uses, or what is installed anyway: the
                # other harnesses are not this computer's business, so they are not listed.
                "runtimes": [
                    {
                        "name": n,
                        "installed": bool(v.get("installed")),
                        "needed": n in wanted or n in assigned.get(r["id"], ()),
                        "ready": bool(v.get("installed")) and (v.get("authenticated") == "ready"),
                        "rejected": v.get("authenticated") == "rejected",
                        "plan": "",
                        "rejected_at": v.get("rejected_at") or "" if v.get("authenticated") == "rejected" else "",
                        "rejected_reason": v.get("rejected_reason") or ""
                        if v.get("authenticated") == "rejected"
                        else "",
                        "credential_source": v.get("credential_source") or "",
                        "login_warning": cast(Any, login_warning)(document, n) if n in run_on.get(r["id"], ()) else "",
                        "login_unavailable": (
                            n in run_on.get(r["id"], ())
                            and n not in covered.get(r["id"], ())
                            and cast(Any, computer_login)(document, n).get("authenticated") in SIGNED_OUT
                        ),
                        "gateway_covered": n in covered.get(r["id"], ()),
                        "plan_held": None,
                        "login_problem": HE._login_problem(cast(Any, computer_login)(document, n)),
                        "signable": bool(v.get("installed"))
                        and v.get("authenticated") != "ready"
                        and n in HE.model_login.RUNTIMES,
                        # Ask for local sign-in on a primary tool that needs it, or the default on an empty computer.
                        "sign_in": bool(v.get("installed"))
                        and v.get("authenticated") == "missing"
                        and n in HE.model_login.RUNTIMES
                        and n in assigned.get(r["id"], {default})
                        and (r["id"] not in assigned or n in run_on.get(r["id"], ())),
                    }
                    for n, v in sorted(runtimes.items())
                    if v.get("installed")
                    or n in wanted
                    or n in assigned.get(r["id"], ())
                    or n in run_on.get(r["id"], ())
                ],
            }
        )
    from . import org_turns
    from .start_places import summaries, describe  # pyright: ignore[reportUnknownVariableType] - untyped module

    # Below warning, Health's stuck and queue checks already say why a bot is not starting: the Turns line skips
    # claim_refusal per queued bot. At warning it names quota and readiness waits again.
    classify = cast(Any, org_turns).admission(c)['at_warning']
    counts = cast(Any, summaries)(
        c, [row["id"] for row in rows], settings, limits, classify=classify
    )  # one pass, not per computer
    for row in rows:
        row["turn_counts"] = counts[row["id"]]
        row["turn_summary"] = cast(Any, describe)(row["turn_counts"])
    return rows


def _hosted_warnings(c: Any):
    """(bot, warning) for each readiness warning a computer reports for a bot it hosts, read once a snapshot: Health
    asks for four kinds of them, and each ask read both tables and parsed every computer's readiness again."""
    HE = _HE()

    def build():
        hosting = {
            (a["bot"], a["runner_id"])
            for a in c.execute(
                "SELECT a.bot,a.runner_id FROM assignments a JOIN bots b ON b.id=a.bot WHERE b.state<>'archived'"
            )
        }
        found: list[Any] = []
        for r in c.execute("SELECT id,readiness FROM runners_with_state WHERE revoked_at IS NULL"):
            for bot, row in (
                (HE.read_cache.readiness(c, r["id"], r["readiness"]).get("bots")) or cast("dict[Any, Any]", {})
            ).items():
                if (bot, r["id"]) not in hosting:
                    continue  # a computer that no longer hosts the bot has nothing to publish for it
                found += [
                    (bot, str(warning))
                    for warning in (row or cast("dict[Any, Any]", {})).get("warnings") or cast("list[Any]", [])
                ]
        return tuple(found)

    return HE.read_cache.value(c, ("health_hosted_warnings",), build, shared=True)


def _reported(c: Any, prefix: Any, limit: Any = 200):
    """(bot, the rest of the line) for each readiness warning starting with `prefix` from the computer hosting the bot."""
    HE = _HE()
    return sorted(
        {(bot, warning[len(prefix) :][:limit]) for bot, warning in HE._hosted_warnings(c) if warning.startswith(prefix)}
    )


def _rejected(computers: Any):
    """Online computers whose wanted harness refused its key or login."""
    return [
        (x["label"], r["name"], r["rejected_at"], r["rejected_reason"], r["credential_source"], x["id"])
        for x in computers
        if x["online"]
        for r in x["runtimes"]
        if r["rejected"] and r["needed"]
    ]


def _needs_sign_in(computers: Any):
    """(label, runtime, runner) for online computers that have to be signed in to a model they run, by hand or Agent Ops.
    A model whose bots the Tico AI Gateway runs meanwhile (`gateway_covered`) is not one of them."""
    return [
        (x["label"], r["name"], x["id"])
        for x in computers
        if x["online"]
        for r in x["runtimes"]
        if r["sign_in"] and not r["gateway_covered"]
    ]


def _plans_held(computers: Any):
    """(problem, fix) for each online computer whose turns on a model wait because every plan it is given
    for it is at its usage limit (`plan_held`, model_subscriptions.plan_hold)."""
    from .model_subscriptions import hold_words  # pyright: ignore[reportUnknownVariableType] - untyped module

    out: list[Any] = []
    for x in computers:
        for r in x["runtimes"] if x["online"] else ():
            if held := r.get("plan_held"):
                problem, fix = cast(Any, hold_words)(held, x["label"], r["name"], manages=True)
                out.append((problem[0].upper() + problem[1:], fix))
    return out


def _subscription_runtimes(c: Any, computers: Any, wanted: Any, settings: Any) -> str:
    """The first wanted runtime that runs on agent subscriptions on an online computer where it is
    installed, or ``""`` when none does.  Calls ``_login_dependencies`` (cached inside a read_cache
    snapshot, safe outside one too)."""
    HE = _HE()
    _, sub_managed = HE._login_dependencies(c, settings)
    if not sub_managed:
        return ""
    return next(
        (
            r["name"]
            for x in computers
            if x["online"]
            for r in x["runtimes"]
            if r["name"] in wanted and r["installed"] and r["name"] in sub_managed
        ),
        "",
    )


def _has_working_subscription(c: Any, runtime: str, loads: Any) -> bool:
    """Whether an active bot has a working plan or key among its Paid by candidates."""
    from .model_subscriptions import KINDS

    return any(
        candidate["status"] == "working" and KINDS[candidate["kind"]]["runtime"] == runtime
        for (bot,) in c.execute(
            "SELECT p.bot FROM agent_subscriptions p JOIN bots b ON b.id=p.bot AND b.state='active' WHERE p.runtime=?",
            (runtime,),
        )
        for candidate in loads.payers.candidates.get((bot, runtime), ())
    )


def _rejected_summary(rows: Any):
    """What to do about it; the reason is the harness's own sanitized words, never the key."""
    HE = _HE()
    first = ", ".join(sorted({f"{name} on {label}" for label, name, *_ in rows}))
    when, why = rows[0][2], rows[0][3]
    sources = {row[4] for row in rows}
    fixes: list[Any] = []
    if "credentials" in sources or "" in sources:
        fixes.append("For a key stored in Library > Apps, replace it there")
    if "computer" in sources or "" in sources:
        fixes.append("Update the computer-local key or sign in again on an agent's Computer tab")
    if "" in sources:
        fixes.append("Ask an owner or admin to check saved plans and keys in Settings > Providers")
    return (
        f"Sign-in rejected for {first}"
        + (f" at {HE._clock(when)}" if when else "")
        + (f": {why}" if why else ".")
        + (" " + ". ".join(fixes) + "." if fixes else "")
        + " It takes no work that needs it until then."
    )


def _computer_login_fixes(c: Any, settings: Any, rows: Any):
    HE = _HE()
    from urllib.parse import quote

    logins, _ = HE._login_dependencies(c, settings)
    fixes: dict[Any, Any] = {}
    for label, runtime, runner in rows:
        if runner not in fixes and len(fixes) == 5:
            continue
        agents = logins.get(runner, {}).get(runtime, ())
        if agents:
            fixes[runner] = HE._fix(f"Open Computer on {label}", f"#/bot/{quote(min(agents), safe='')}/computer")
        else:
            fixes.setdefault(runner, HE._fix(f"Open {label}", f"#/computers/{quote(runner, safe='')}"))
    return list(fixes.values())


def _rejected_fixes(c: Any, settings: Any, rows: Any):
    HE = _HE()
    sources = {row[4] for row in rows}
    fixes: list[Any] = []
    if "credentials" in sources or "" in sources:
        fixes.append(HE._fix("Open Keys", "#/tools/keys?show=credentials"))
    if "computer" in sources or "" in sources:
        fixes += HE._computer_login_fixes(
            c,
            settings,
            ((label, runtime, runner) for label, runtime, _, _, source, runner in rows if source in ("", "computer")),
        )
    if "" in sources:
        fixes.append(HE._fix("Open Providers", "#/settings/providers"))
    return fixes


def silent_computers(c: Any, minutes: Any = SILENT_MINUTES) -> list[dict[str, Any]]:
    """Computers that have not checked in for `minutes` while work is queued for their active bots, longest silence
    first: [{id, label, owner_id, last_seen_at, minutes, queued, dead, quarantine_held, moved, blocked, bots}]. `queued`
    can start, `dead` waits behind an interrupted run nobody reviewed, and `quarantine_held` waits for refusal cooldown,
    as Pipeline splits them. `blocked` is how many of those three a computer's Pool never moves by itself: their bot is
    pinned there, or its checkout was never published. Outside a Pool nothing moves by itself, so it is 0. `moved` is
    the work its Pool gave other computers since it went silent. A computer that never checked in is setup, not this. A
    cloud machine stopped when idle is not silent: it starts when its work can run (cloud_machines.resting)."""
    HE = _HE()
    from .cloud_machines import resting as resting_machines  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .cloud_machines import BASE_ROW
    from .execution import queued_task_sql, unfenced_sql
    from .store import bot_readiness  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .task_quarantine import free_sql  # pyright: ignore[reportUnknownVariableType] - untyped module

    resting = cast(Any, resting_machines)(c)
    quarantine_free = cast(Any, free_sql)(queued_task_sql())
    rows = c.execute(
        f"SELECT r.id, r.label, r.owner_id, r.last_seen_at, "
        f"sum(CASE WHEN ({quarantine_free}) AND NOT ({unfenced_sql()}) THEN 1 ELSE 0 END) dead, "
        f"sum(CASE WHEN NOT ({quarantine_free}) THEN 1 ELSE 0 END) quarantine_held, "
        "count(j.id) n, a.bot, r.readiness, EXISTS(SELECT 1 FROM assignment_pins p WHERE p.bot=a.bot) pinned, "
        "EXISTS(SELECT 1 FROM bot_pools p JOIN compute_pool_members x ON x.pool_id=p.pool_id "
        "WHERE p.bot=a.bot AND x.runner_id=r.id) pooled, "
        f"(SELECT m.bot FROM cloud_machines m WHERE m.runner_id=r.id AND {BASE_ROW}) base "
        "FROM runners_with_state r JOIN assignments a ON a.runner_id=r.id JOIN bots b ON b.id=a.bot AND b.state='active' "
        "JOIN jobs j ON j.bot_id=a.bot AND j.state='queued' AND j.held=0 "
        "LEFT JOIN messages m ON m.id=j.message_id LEFT JOIN conversations cv ON cv.id=m.conversation_id "
        "WHERE r.revoked_at IS NULL AND r.last_seen_at < ? GROUP BY r.id, a.bot ORDER BY r.last_seen_at, r.id, a.bot",
        (HE.H.shift(HE.H.now(), minutes=-minutes),),
    ).fetchall()
    found: dict[Any, dict[str, Any]] = {}
    sources: dict[Any, dict[str, Any]] = {}  # by the key a move names it with: a shared Base's own, else the runner id
    for r in rows:
        if r["id"] in resting:
            continue
        computer = found.setdefault(
            r["id"],
            {
                "id": r["id"],
                "label": r["label"],
                "owner_id": r["owner_id"],
                "last_seen_at": r["last_seen_at"],
                "minutes": HE.quiet_minutes(r["last_seen_at"]),
                "queued": 0,
                "dead": 0,
                "quarantine_held": 0,
                "moved": 0,
                "blocked": 0,
                "bots": [],
            },
        )
        sources[r["base"] or r["id"]] = computer
        computer["queued"] += r["n"] - r["dead"] - r["quarantine_held"]
        computer["dead"] += r["dead"]
        computer["quarantine_held"] += r["quarantine_held"]
        report = HE.read_cache.readiness(c, r["id"], r["readiness"])
        if r["pooled"] and (r["pinned"] or cast(Any, bot_readiness)(report, r["bot"]).get("published") is not True):
            computer["blocked"] += r["n"]
        computer["bots"].append(r["bot"])
    if found:
        # pool_scheduler.transfer records each move with the queued work it took.
        for move in c.execute(
            "SELECT json_extract(detail,'$.from') source,created_at,json_extract(detail,'$.jobs') jobs "
            "FROM events INDEXED BY events_base_moved "
            "WHERE actor=? AND action='cloud_machine.base_moved' AND created_at>=?",
            (HE.H.TICO_ACTOR, min(x["last_seen_at"] for x in found.values())),
        ):
            computer = sources.get(move["source"])
            if computer and move["created_at"] >= computer["last_seen_at"]:
                computer["moved"] += move["jobs"] or 0
    return list(found.values())


def quiet_minutes(last_seen: Any):
    """Whole minutes since `last_seen_at`; 0 when it cannot be read."""
    HE = _HE()
    seen = HE.H.parse_ts(last_seen)
    return int((HE.datetime.now(HE.timezone.utc) - seen).total_seconds() // 60) if seen else 0


def _fenced_queue_reason(row: Any, refused: Any, first: Any, person: Any):
    """Name the interrupted-run fence when it is the only reason this queue cannot start."""
    if not row["queued"] and row["dead"] and refused in (None, 'lane_held'):
        return "uncertain", None, False
    return refused, first, person


def _claimable(c: Any, settings: Any, runner_id: Any, slug: Any, limits: Any, **kw: Any):
    """execution.bot_claimable, or None when a check of the claim raised. The claim passes such a bot over or holds the
    job, and Health names it (bot_stops.claim_holds, the held job's item), so the bot is not explained here and
    the page still renders. A storage error still fails the read."""
    HE = _HE()
    from .execution import bot_claimable

    try:
        return bot_claimable(c, settings, runner_id, slug, limits, **kw)
    except Exception as exc:
        if HE.storage_error(exc):
            raise
        HE.report("health claim check", slug, exc, logger="tico.health")
        return None


def queue_counts(c: Any, bots: Any, now: Any = None):
    """Each bot's queue split over every job (backend/bot_rows.py `job_queues` for a reader), with the oldest queued,
    dead and quarantine-held job's time, so the queued count Health shows a bot is the one its page shows an operator
    who may read all of that bot's jobs."""
    from .bot_rows import queue_job_rows, tally_queues  # pyright: ignore[reportUnknownVariableType] - untyped module

    return cast(Any, tally_queues)(bots, cast(Any, queue_job_rows)(c, bots), now, None)


def _waiting(
    c: Any, online_ids: Any, settings: Any = None, limits: Any = None, loads: Any = None, skip: Any = frozenset()
) -> Any:
    """Active bots whose computer is offline (or that have none while work is queued), with the
    work stuck behind them, and bots whose queued work is old even though their computer is up.
    The third list is every bot with queued work that is not starting, with the computer's own
    reason (`_stuck`). An idle bot's reason is the claim's own (execution.bot_refusal); only work the
    claim has no reason to hold is "slow", a Tico bug, and only once the job the claim would take is old: an old held job
    beside a young free one is neither. Work assigned to a computer in `skip` (Check health's stuck updates) is left out."""
    HE = _HE()
    from . import agent_subscriptions, providers
    from .execution import prime_claimables, queued_reasons
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

    cutoff = HE.H.shift(HE.H.now(), minutes=-HE.QUEUE_MINUTES)
    person_cutoff = HE.H.shift(HE.H.now(), minutes=-HE.PERSON_QUEUE_MINUTES)
    # Each bot's queue is split as its page splits it (queue_counts), so the counts match the bot's page:
    # `queued` can start, `dead` waits behind an interrupted run nobody reviewed, `quarantine_held` waits for refusal
    # cooldown, and `held` waits on purpose
    # (backend/wake_presets.py). Which bots are looked at is every job the claim reads, held ones never: a held job
    # behind an interrupted run counts as dead, and work held on purpose is not stuck.
    split = HE.queue_counts(c, [r["id"] for r in HE.H.bots(c)])
    queued = {
        r["bot_id"]: (r["n"], r["oldest"])
        for r in c.execute(
            "SELECT bot_id, count(*) n, min(created_at) oldest FROM jobs WHERE state='queued' AND held=0 GROUP BY bot_id"
        )
    }
    asked = {
        r["bot_id"]: r["oldest"]
        for r in c.execute(
            "SELECT j.bot_id, min(j.created_at) oldest FROM jobs j JOIN messages m ON m.id=j.message_id "
            f"WHERE j.state='queued' AND {HE.H.in_person_name_sql()} GROUP BY j.bot_id"
        )
    }
    assigned = {
        r["bot"]: (r["runner_id"], r["label"])
        for r in c.execute(
            "SELECT a.bot, a.runner_id, r.label FROM assignments a JOIN runners_with_state r ON r.id=a.runner_id "
            "WHERE r.revoked_at IS NULL"
        )
    }
    if skip:
        queued = {bot: v for bot, v in queued.items() if assigned.get(bot, ("",))[0] not in skip}
    # A starter bot still waiting for its first setup holds its work on purpose: not slow (`unfinished_setup` warns
    # once the hold is old).
    configs = {r["bot"]: r for r in HE.read_cache.configs(c)}
    parked = {bot for bot, r in configs.items() if r["onboarding_state"] == "needs_setup"}
    # A bot in the middle of a turn has its next message waiting behind it: busy, not stuck (partial index).
    from . import org_turns

    # Admission is enough for the company-stop gate: a full snapshot classifies every queued bot and held the
    # writer for seconds on a live install. Detailed wait counts stay on the company-turns check below.
    company_stopped = settings and cast(Any, org_turns).admission(c)['at_stop']
    busy, running, turns = cast("set[Any]", set()), cast("dict[Any, Any]", {}), cast("dict[Any, Any]", {})
    for r in c.execute(
        "SELECT id,bot_id,runner_id,task_id,coalesce(started_at,created_at) since FROM attempts "
        "WHERE state IN ('leased','running') ORDER BY since"
    ):
        busy.add(r["bot_id"])
        running[r["runner_id"]] = running.get(r["runner_id"], 0) + 1
        turns.setdefault(r["runner_id"], cast("list[Any]", [])).append(r)
    # A computer whose places are all in use, or that holds as many claimed turns as it may lease, holds the rest back on
    # purpose: queued, not stuck.
    from . import start_places

    held_now, live_now = cast(Any, start_places).held_totals(c), cast(Any, start_places).live_totals(c)
    live_runners = list(c.execute("SELECT * FROM runners_with_state WHERE revoked_at IS NULL"))
    HE.read_cache.prime(
        c,
        HE.RUNNER_READINESS_SQL,
        {(str(r["id"]),): HE.read_cache.one_col("readiness", r["readiness"]) for r in live_runners},
    )
    # Routine work also stops one place short of that, the place kept for a person's message.
    full = {
        r["id"]
        for r in live_runners
        if held_now.get(r["id"], 0) >= cast(Any, start_places).routine_limit(r)
        or live_now.get(r["id"], 0) >= cast(Any, start_places).routine_live_limit(r)
    }
    full_for_people = {
        r["id"]
        for r in live_runners
        if held_now.get(r["id"], 0) >= cast(Any, start_places).turn_limit(r)
        or live_now.get(r["id"], 0) >= cast(Any, start_places).live_limit(r)
    }
    # A computer due an update keeps claiming for a while, then claims nothing until its running turns end and it
    # updates (runner-rs follow.rs blocks_claims): its queued work waits on that, not on a Tico bug.
    updating = {
        r["runner_id"]: r["update_target"]
        for r in c.execute(
            "SELECT runner_id,update_target FROM runner_versions WHERE update_state IN ('waiting','updating')"
        )
    }
    # A requested Restart holds new work while running turns finish or reach the drain cap; older runners first
    # keep claiming for a while. Every heartbeat names the restart until it happens.
    restarting = {r["id"] for r in live_runners if r["restart_since"] is not None}

    def plan_signs_in(slug: Any, document: Any, report: Any) -> bool:
        """Whether a plan signs in each turn on the bot's own tool, so that only its checkout, its settings or a tool
        its computer lacks can make it not ready there. A plan for another tool does not: the claim asks the computer
        for this one's sign-in (agent_subscriptions.for_runner)."""
        if report.get("repository_present") is not True or report.get("configuration_valid") is not True:
            return False
        picks = agent_subscriptions.loaded_picks(c, slug, loads)
        if slug not in configs or not picks:
            return False
        config = cast(Any, follow)(c, slug, HE.H._json(configs[slug]["config"], {}) or {}, configs.get)
        record = loads.record if loads is not None else cast(Any, providers).load(c, settings)
        runtime = cast(Any, providers).bot_choice(c, settings, config, record)[0]
        return runtime in picks and bool(((document.get("runtimes") or {}).get(runtime) or {}).get("installed"))

    def report_for(slug: Any, where: Any) -> Any:
        if not where:
            return cast("dict[Any, Any]", {})
        # One read and parse per computer a snapshot, and only for bots with queued work: Health is polled by every tab.
        document = HE.runner_document(c, where[0])
        report = (document.get("bots") or cast("dict[Any, Any]", {})).get(slug)
        if not isinstance(report, dict):
            return cast("dict[Any, Any]", {})
        # A sign-in the Tico AI Gateway or the bot's Paid by covers does not hold the turn (the claim's rule,
        # models_preset.waiting and execution_claims.job_refusal): the report reads ready, so an old queue is named with
        # the claim's own reason below, not "login required".
        row = cast(Any, report)
        if row.get("ready") is False:
            row = HE.models_preset.as_served(c, slug, document, row, settings)
        if row.get("ready") is False and plan_signs_in(slug, document, row):
            return {**row, "ready": True, "problems": []}
        return row

    holding: dict[Any, Any] = {}

    def held(runner_id: Any):  # one read per computer, however many of its bots wait on its update
        if runner_id not in holding:
            holding[runner_id] = HE.holding_turns(c, turns.get(runner_id, cast("list[Any]", [])))
        return holding[runner_id]

    waiting, slow, stuck = cast("list[Any]", []), cast("list[Any]", []), cast("list[Any]", [])
    # The whole queue, not the next three jobs: queued_reasons reads every queued message. Only the bots the loop below
    # asks the claim about: one on a computer, not waiting for setup, whose oldest queued job is old (or a person's
    # message has waited). A young queue is asked nothing, so its messages are not read.
    aged_bots = [
        slug
        for slug, (_, oldest) in queued.items()
        if slug in assigned
        and slug not in parked
        and ((oldest and oldest < cutoff) or (asked.get(slug) and asked[slug] < person_cutoff))
    ]
    prime_claimables(c, aged_bots, first=None, loads=loads)
    # Bots on a cloud machine (backend/cloud_machines.py): one stopped for want of work is not offline.
    from .cloud_machines import GOING, STALE, homes, problem_words  # pyright: ignore[reportUnknownVariableType] - untyped module

    @cache
    def full_disks() -> dict[Any, Any]:  # one read for every computer, and only when a queue has no other reason
        return cast(Any, start_places).full_disks(c, online_ids)

    on_cloud = cast(Any, homes)(c)

    def queue_reasons(runner_id: Any, slug: Any, ignore_refusals: Any = ()) -> Any:
        groups, worktree_waits = cast("dict[Any, Any]", {}), cast("dict[Any, Any]", {})
        for job, why in queued_reasons(
            c,
            settings,
            runner_id,
            slug,
            limits,
            loads=loads,
            ignore_refusals=ignore_refusals,
            worktree_waits=worktree_waits,
        ):
            key = why or "slow"
            group = groups.setdefault(key, {"reason": key, "queued": 0, "oldest": job["created_at"]})
            group["queued"] += 1
            group["oldest"] = min(group["oldest"], job["created_at"])
            if homes := worktree_waits.get(job["id"] if "id" in job.keys() else None):
                known = group.setdefault("worktree_homes", cast("list[Any]", []))
                known.extend(sorted(homes.difference(known)))
        return list(groups.values())

    for bot in c.execute(
        "SELECT id,slug,display_name,state FROM bots WHERE state IN ('active','paused','quarantined') ORDER BY slug"
    ):
        slug = bot["id"]
        count, oldest = queued.get(slug, (0, None))
        where = assigned.get(slug)
        if where and where[0] in skip:
            continue
        shown = split.get(slug, {})
        row = {
            "bot": slug,
            "slug": bot["slug"],
            "name": bot["display_name"] or bot["slug"],
            "queued": shown.get("queued", 0),
            "dead": shown.get("dead", 0),
            "held": shown.get("held", 0),
            "quarantine_held": shown.get("quarantine_held", 0),
            "oldest": shown.get("oldest_queued_at") or shown.get("oldest_dead_at") or shown.get("oldest_quarantine_at"),
            "computer": where[1] if where else "",
        }
        if bot["state"] != "active":
            if count:
                stuck.append({**row, "reason": bot["state"], "runner_id": where[0] if where else "", "runtime": ""})
            continue
        report = report_for(slug, where) if count else cast("dict[Any, Any]", {})
        cloud = on_cloud.get(slug)
        if cloud and (not where or where[0] not in online_ids or cloud["state"] in GOING):
            if count and cloud["problem"]:
                stuck.append(
                    {
                        **row,
                        "reason": "cloud_machine",
                        "runner_id": where[0] if where else "",
                        "runtime": "",
                        "problem": cast(Any, problem_words)(cloud["problem"]),
                    }
                )
            elif count and oldest and oldest < cutoff and slug not in parked:
                # An onboarding bot's queue waits on purpose (unfinished_setup says so), not on the machine.
                if where and cloud["state"] in GOING:
                    claimable = (
                        ('company_limit', None, False)
                        if company_stopped
                        else HE._claimable(c, settings, where[0], slug, limits, loads=loads, ignore_refusals=STALE)
                    )
                    if claimable is None:
                        continue
                    refused, first, person = HE._fenced_queue_reason(row, *claimable)
                    if refused:
                        row["queue_reasons"] = queue_reasons(where[0], slug, ignore_refusals=STALE)
                        # Ready jobs ("slow") and intentional waits must not hide a refusal that needs a fix.
                        refused = next(
                            (
                                group["reason"]
                                for group in row["queue_reasons"]
                                if group["reason"] not in ("slow", *HE.QUEUE_WAITS)
                            ),
                            refused,
                        )
                        held_row = {**row, "reason": refused, "runner_id": where[0], "runtime": ""}
                        if refused in HE.QUEUE_WAITS:
                            slow.append({**held_row, "resting": True})
                        else:
                            stuck.append(held_row)
                        continue
                    if not (first and first < (person_cutoff if person else cutoff)):
                        continue  # the next claimable job is young; older held jobs do not age its wake
                    row["oldest_queued"], row["oldest"] = row["oldest"], first
                problem = (
                    "Starting"
                    if cloud["state"] == "starting"
                    else f"Not started after {HE.QUEUE_MINUTES} min"
                    if cloud["state"] in GOING
                    else f"Not connected after {HE.QUEUE_MINUTES} min"
                )
                stuck.append(
                    {
                        **row,
                        "reason": "cloud_machine",
                        "runner_id": where[0] if where else "",
                        "runtime": "",
                        "problem": problem,
                    }
                )
            continue
        if where and where[0] not in online_ids:
            waiting.append({**row, "reason": "computer_offline", "runner_id": where[0]})
            if count:
                stuck.append(
                    {**row, "reason": "computer_offline", "runner_id": where[0], "runtime": report.get("runtime") or ""}
                )
        elif not where and count and (not online_ids or (oldest and oldest < cutoff and slug not in parked)):
            if not online_ids:
                waiting.append({**row, "reason": "no_computer"})
            stuck.append({**row, "reason": "no_computer", "runner_id": "", "runtime": ""})
        elif where and count and report.get("ready") is False and slug not in parked:
            # The computer says this bot cannot start (no sign-in, no repository, ...): stuck now, not in 15 minutes.
            stuck.append(
                {
                    **row,
                    "reason": "not_ready",
                    "runner_id": where[0],
                    "runtime": report.get("runtime") or "",
                    "problem": str((report.get("problems") or ["Not ready"])[0])[:200],
                }
            )
            if oldest and oldest < cutoff:
                slow.append({**row, "reason": "slow"})
        elif (
            where
            and count
            and slug not in parked
            and ((oldest and oldest < cutoff) or (asked.get(slug) and asked[slug] < person_cutoff))
        ):
            # A bot the claim holds on purpose (a spend limit, a usage-limit cooldown, a lapsed lease whose worker still
            # runs, interrupted work awaiting review, ...) is said with that reason, not "slow".
            claimable = (
                ('company_limit', None, False)
                if company_stopped
                else HE._claimable(c, settings, where[0], slug, limits, loads=loads)
            )
            if claimable is None:
                continue  # the claim's check for this bot raised: Health names that check instead
            refused, first, person = claimable[:3]
            if slug in busy and (refused == 'lane_held' or (refused is None and not person)):
                # Keep claim priority for age checks; only use oldest-job diagnostics when
                # that free-lane job is actually refused. A person's message the claim would take is never masked by
                # older work it passes over (a bot's person lane passes its background work at its limit).
                diagnostic = HE._claimable(c, settings, where[0], slug, limits, oldest=True, loads=loads)
                if diagnostic and diagnostic[0] and diagnostic[0] != "lane_held":
                    refused, first, person = diagnostic[:3]
            # Only fenced work is left: the interrupted run holds it, not the running turn, so that is the reason.
            refused, first, person = HE._fenced_queue_reason(row, refused, first, person)
            # A running turn only explains this queue when it holds the queued lane. Free task
            # lanes still get the claim's actual refusal, even while another lane runs.
            no_slot = where[0] in (full_for_people if person else full)
            idle = not no_slot and not (refused == 'lane_held' and slug in busy)
            if idle and not refused:
                if not (first and first < (person_cutoff if person else cutoff)):
                    continue  # the job the claim would take is young: the older ones wait behind it or are held
                row["oldest_queued"], row["oldest"] = row["oldest"], first
            # Counts belong to the individual job's task, not the representative oldest job.
            row["queue_reasons"] = queue_reasons(where[0], slug)
            reason = (
                "limit"
                if refused == "limit"
                else "updating"
                if where[0] in updating
                else "restarting"
                if where[0] in restarting
                else refused or ("disk_full" if idle and where[0] in full_disks() else "slow")
            )
            if reason == "disk_full":
                row["disk_hold"] = full_disks()[where[0]]
                for group in row["queue_reasons"]:
                    group["reason"] = "disk_full" if group["reason"] == "slow" else group["reason"]
            # A job its task's snooze holds waits on purpose: it starts when the snooze ends (Run now and Wake end it).
            # It is Work queueing, as on a sleeping cloud machine, never a stuck bot. So is one a setup draft holds
            # until its person's Send (backend/setup_drafts.py).
            resting = idle and reason in ("task_wait", "draft_wait")
            slow.append(
                {**row, "reason": reason if idle else "busy", "wait_reason": "no_slot" if no_slot else "busy"}
                | (
                    {"resting": True, "runner_id": where[0], "runtime": report.get("runtime") or ""}
                    if resting
                    else cast("dict[Any, Any]", {})
                )
            )
            if idle and not resting:
                stuck.append(
                    {**row, "reason": reason, "runner_id": where[0], "runtime": report.get("runtime") or ""}
                    | HE._limit(c, settings, where[0], slug, reason, loads)
                    | (
                        {
                            "target": updating[where[0]],
                            "running": running.get(where[0], 0),
                            "turns": held(where[0]),
                            "drain_progress": HE.runner_versions.drain_progress(c, where[0]),
                        }
                        if reason == "updating"
                        else cast("dict[Any, Any]", {})
                    )
                )
    return waiting, slow, stuck


def _limit(c: Any, settings: Any, runner_id: Any, bot: Any, reason: Any, loads: Any = None) -> Any:
    """{'payer': ...} when the bot waits out a plan's usage limit or max_live_turns (its Paid by, or its own login),
    so its row names the plan (and its reset, if any, #3967); else {}."""
    from . import queue_refusals

    if reason == "payer_wait":
        payer = cast(Any, queue_refusals).payer_wait(c, settings, runner_id, bot, loads)
    elif reason == "cooling_off":
        payer = cast(Any, queue_refusals).login_limit(c, settings, runner_id, bot)
    else:
        return cast("dict[Any, Any]", {})
    return (
        {"payer": payer}
        if ((payer.get("plan") or payer.get("cause")) and payer.get("until")) or payer.get("busy")
        else {}
    )


def refused_queues(c: Any, settings: Any, loads: Any = None):
    from .queue_refusals import aged  # pyright: ignore[reportUnknownVariableType] - untyped module

    return list(cast(Any, aged)(c, settings, loads))


def _movable(c: Any, who: Any, online_ids: Any):
    """(id, label) of the online computers `who` may move a bot to: any for the owner, their own for a Bot administrator."""
    HE = _HE()
    me = HE.H.actor_id(who.actor)
    return [
        (r["id"], r["label"])
        for r in c.execute("SELECT id,label,owner_id FROM runners WHERE revoked_at IS NULL ORDER BY label")
        if r["id"] in online_ids and (who.role == "owner" or r["owner_id"] == me)
    ]


def runtime_choice(
    c: Any,
    bot: Any,
    runtime: Any,
    who: Any,
    computers: Any,
    harness: Any = "",
    model: Any = "",
    *,
    manages: Any = False,
    loads: Any = None,
):
    """What Settings and Health show for running `runtime` on this bot's computer, from the one rule
    (backend/readiness.py `can_run`): the answer, a short label, and at most one way out: sign in there (a computer's
    shared sign-in for a runtime that signs in from the browser) or a computer `who` may move it to that can run it."""
    HE = _HE()
    from .readiness import can_run  # pyright: ignore[reportUnknownVariableType] - untyped module

    answer = cast(Any, can_run)(c, bot, runtime, harness=harness, model=model, manages=manages, loads=loads)
    view = {key: answer.get(key) for key in ("can_run", "problem", "fix", "link")}
    if answer.get("warning"):
        view["warning"] = answer["warning"]
    view["computer"] = answer.get("computer")
    if answer.get("can_run") is not False:
        return view
    problem = str(answer.get("problem") or "")
    here = answer.get("computer") or cast("dict[Any, Any]", {})
    if here.get("label") and here["label"] not in problem and answer.get("link") != "#/tools/keys?show=credentials":
        view["problem"] = f"{problem} on {here['label']}"  # the runner's own words name no computer
    view["short"] = (
        "not installed"
        if "not installed" in problem
        else "no key"
        if answer.get("link") == "#/tools/keys?show=credentials"
        else "provider unavailable"
        if answer.get("link") == "#/settings/providers"
        else "not on this computer"
        if "Tico Gateway work" in problem
        else "sign in"
    )
    if runtime in HE.model_login.RUNTIMES and str(answer.get("fix") or "").startswith(f"Sign in {runtime} "):
        view["sign_in"] = {"runner_id": here.get("id"), "runtime": runtime, "computer": here.get("label")}
    view["move"] = next(
        (
            {"id": rid, "label": label}
            for rid, label in computers
            if rid != here.get("id")
            and cast(Any, can_run)(c, bot, runtime, runner=rid, harness=harness, model=model, loads=loads)["can_run"]
            is True
        ),
        None,
    )
    return view


# Waits a person or a date ends on purpose: never a look however long they last (start_places, queue_refusals).
TURNS_ON_PURPOSE = ("paused", "draining", "company_paused", "task_wait", "on_ice", "draft_wait", "scoped")


def turns_late(counts: Any):
    """The oldest wait on a computer's Turns line older than TURNS_WAIT_MINUTES, or None. A held release and waits
    kept on purpose are not late; a stopped machine still asleep with work queued that long is (#3967)."""
    HE = _HE()
    from .start_places import HELD_WAIT

    cutoff = HE.H.shift(HE.H.now(), minutes=-HE.TURNS_WAIT_MINUTES)
    late = [
        wait
        for wait in counts.get("waits") or ()
        if wait["oldest"]
        and wait["oldest"] < cutoff
        and wait["reason"] not in (HELD_WAIT, "bot paused")
        and wait.get("code") not in HE.TURNS_ON_PURPOSE
    ]
    return min(late, key=lambda wait: wait["oldest"]) if late else None


def _stuck(c: Any, rows: Any, online_ids: Any, who: Any, full: Any, auth: Any = None, loads: Any = None) -> Any:
    """Each stuck bot with a reason in plain words and one fix: sign in, move to a computer that can run it,
    or the settings page that can. Only administrators get fixes; a Bot administrator moves only to their own computers.
    A bot stuck in onboarding is the exception: whoever may manage it gets "Finish with defaults"."""
    HE = _HE()
    from . import readiness
    from .readiness import own_harness  # pyright: ignore[reportUnknownVariableType] - untyped module

    if not rows:
        return cast("list[Any]", [])
    from .read_cache import one

    def worktree_wait(group: Any, destination: Any):
        names: list[Any] = []
        for rid in sorted(group.get("worktree_homes", ()))[:3]:
            if home := cast(Any, one)(c, "SELECT label,owner_id FROM runners WHERE id=?", (rid,)):
                owner = f" ({HE.H.person_name(c, home['owner_id'])})" if home["owner_id"] else ""
                names.append(home["label"] + owner)
        if group["reason"] == "worktree_conflict":
            where = f" across {', '.join(names)}" if names else " across multiple computers"
            return (
                f"Task worktrees are split{where}. "
                "Their owners can keep the required worktrees on one computer, or retire a computer that is gone."
            )
        home = ", ".join(names) or "another computer"
        target = destination or "the agent's assigned computer"
        step = (
            "Check the task's worktree for a save error if the move stalls."
            if any(rid in online_ids for rid in group.get("worktree_homes", ()))
            else "Start the previous computer so it can save the checkout."
        )
        return f"Waiting for the task worktree to move from {home} to {target}. {step}"

    def saved_homes(row: Any, reason: Any) -> Any:
        """[(runner id, label)] of the computers that saved the bot's queued turns' sessions, for continuation_home:
        only those other than the computer it waits on, which are what refuse it there (oldest job first)."""
        if reason != "continuation_home":
            return cast("list[Any]", [])
        from .execution import continuation_run

        found: dict[Any, Any] = {}
        for job in c.execute(
            "SELECT id FROM jobs WHERE bot_id=? AND state='queued' ORDER BY created_at,id", (row["bot"],)
        ):
            saved = continuation_run(c, job["id"])
            rid = saved["runner_id"] if saved else None
            if rid and rid != row.get("runner_id") and rid not in found:
                if home := cast(Any, one)(c, "SELECT label FROM runners WHERE id=?", (rid,)):
                    found[rid] = home["label"]
        return list(found.items())[:3]

    def disk_words(row: Any) -> str:
        disk = row["disk_hold"]
        return HE.wait_reasons.low_disk(row["computer"] or "", disk["free_bytes"], disk["total_bytes"])

    def home_fix(homes: Any):
        """Open <computer> when one computer holds the work, else Settings > Computers."""
        if len(homes) == 1:
            rid, label = homes[0]
            return HE._fix(*HE.wait_reasons.open_computer(rid, label))
        return HE._fix(*HE.COMPUTERS)

    computers = HE._movable(c, who, online_ids) if full else cast("list[Any]", [])
    # Each stuck bot's runtime as its config declares it (filled below with the config it reads).
    configured: dict[Any, Any] = {}
    # Each offline computer's last check-in, read once for every bot waiting on one (not one read per bot).
    offline = sorted({row["runner_id"] for row in rows if row["reason"] == "computer_offline"})
    seen_at = (
        {
            r["id"]: r["last_seen_at"]
            for r in c.execute(
                f"SELECT id,last_seen_at FROM runners_with_state WHERE id IN ({','.join('?' * len(offline))})", offline
            )
        }
        if offline
        else {}
    )
    # Each online computer's row and each not-ready bot's computer, read together for the can_run checks below
    # (readiness.prime_runners, prime_placed), not one read per bot per computer.
    cast(Any, readiness).prime_runners(c, online_ids)
    cast(Any, readiness).prime_placed(c, [row["bot"] for row in rows if row["reason"] == "not_ready"])
    # Every quarantined bot's hold, read together for its explanation (hubdb.quarantine_words).
    from . import holds

    holds.prime(c, holds.QUARANTINE, "bot", [row["bot"] for row in rows if row["reason"] == "quarantined"])
    # Every stuck bot's configuration and operator, read together for its harness check and quarantine
    # explanation (readiness._config and auth.operator read them per bot otherwise).
    from .read_cache import prime
    from .auth import OPERATOR_SQL

    stuck = {row["bot"] for row in rows}
    found = {r["bot"]: r for r in HE.read_cache.configs(c) if r["bot"] in stuck}
    cast(Any, prime)(
        c,
        cast(Any, readiness).CONFIG_SQL,
        {(s,): HE.BS.OneRow((found[s]["config"],)) if s in found else None for s in stuck},
    )
    cast(Any, prime)(
        c,
        OPERATOR_SQL,
        {(s,): HE.read_cache.one_col("owner_id", found[s]["owner_id"]) if s in found else None for s in stuck},
    )
    configured.update(
        {
            bot: (HE.H._json(r["config"], {}) or cast("dict[Any, Any]", {})).get("runtime") or ""
            for bot, r in found.items()
        }
    )
    out: list[Any] = []
    for row in rows:
        label, reason = row["computer"], row["reason"]
        if reason == "setup":
            manages = auth is not None and auth.bot_manager(c, who, row["bot"])
            out.append(
                {key: row[key] for key in ("bot", "name", "queued", "oldest", "computer", "reason", "since")}
                | {
                    "why": f"Stuck in onboarding for {HE.setup_stuck.held_for(row['since'])}",
                    "fix": {**HE._fix("Finish with defaults"), "finish": {"bot": row["bot"]}} if manages else None,
                }
            )
            continue
        runtime = row["runtime"] or configured.get(row["bot"], "")
        harness = cast(Any, own_harness)(c, row["bot"], runtime)  # an Antigravity bot is not judged as Gemini CLI
        fix, move = None, None
        if reason == "no_computer":
            text = "No computer"
            fix = HE._fix("Choose a computer", "#/settings", "bots")
        elif reason == "computer_offline":
            quiet = HE.quiet_minutes(seen_at.get(row["runner_id"]))
            text = (
                f"{label} has not checked in for {quiet} minutes"
                if quiet >= HE.SILENT_MINUTES
                else f"{label} is offline"
            )
            fix = HE._fix("Open Computers", "#/settings", "devices")
            if full and runtime:
                move = next(
                    (
                        {"id": rid, "label": name}
                        for rid, name in computers
                        if rid != row["runner_id"] and HE._can(c, row["bot"], runtime, rid, harness, loads=loads)
                    ),
                    None,
                )
        elif reason == "not_ready":
            choice = (
                HE.runtime_choice(
                    c,
                    row["bot"],
                    runtime,
                    who,
                    computers,
                    harness=harness,
                    manages=full and not who.support,
                    loads=loads,
                )
                if runtime
                else cast("dict[Any, Any]", {})
            )
            problem = row.get("problem") or "Not ready"
            problem = str(choice.get("problem") or problem) if choice.get("can_run") is False else problem
            text = problem if label and label in problem else f"{problem} on {label}"
            if choice.get("can_run") is False:
                # Signing in where it is beats moving it; otherwise a computer that can run it, else where the fix is.
                if choice.get("sign_in"):
                    login = choice["sign_in"]
                    fix = {
                        **HE._fix("Sign in"),
                        "login": {"runner_id": login["runner_id"], "runtime": runtime, "computer": label},
                    }
                else:
                    move = choice.get("move")
                    link = choice.get("link")
                    if link == "#/tools/keys?show=credentials":
                        fix = HE._fix("Open Keys", link)
                    elif link == "#/settings/providers":
                        fix = HE._fix("Open Providers", link)
                    else:
                        fix = HE._fix("Open Computers", "#/settings", "devices")
            else:
                fix = HE._fix("Open agent settings", "#/settings", "bots")
        elif reason == "cloud_machine":
            text = "Cloud machine: " + (row.get("problem") or "Starting")
            fix = HE._fix(*(HE.BILLING if row.get("problem") == "Out of credit" else HE.BOT_SETTINGS))
        elif reason == "limit":
            text = "Over its spending limit"
            fix = HE._fix("Raise limit", "#/usage")
        elif reason == "updating":
            text = HE.updating_words(
                {**row, "turns": HE.visible_turns(c, row.get("turns") or cast("list[Any]", []), who, auth)}
            )
            fix = HE._fix("Open Computers", "#/settings", "devices")
        elif reason == "quarantined":
            manages = auth is not None and (auth.operator(c, who, row["bot"]) or auth.bot_manager(c, who, row["bot"]))
            text = HE.H.quarantine_words(c, row["bot"], manages)
            fix = HE._fix(*HE.BOT_SETTINGS)
        elif reason in ("worktree_home", "worktree_conflict"):
            group = next((g for g in row.get("queue_reasons") or () if g["reason"] == reason), {"reason": reason})
            text = worktree_wait(group, label)
            homes = list(group.get("worktree_homes") or ())
            found = cast(Any, one)(c, "SELECT label FROM runners WHERE id=?", (homes[0],)) if len(homes) == 1 else None
            fix = home_fix([(homes[0], found["label"])]) if found else HE._fix(*HE.COMPUTERS)
        elif reason == "disk_full":
            text = disk_words(row)
            fix = HE._fix(*HE.COMPUTERS)
        elif reason == "slow" or not reason:
            text = f"Not started after {HE.QUEUE_MINUTES} min"
            fix = HE._fix(*HE.RUNS)
        else:
            # Every claim reason has its words (backend/wait_reasons.py); one without them shows its code.
            saved = saved_homes(row, reason)
            text, where = HE.wait_reasons.say(reason, computer=label or "", home=", ".join(name for _, name in saved))
            if row.get("payer"):
                from .queue_refusals import limit_words  # pyright: ignore[reportUnknownVariableType] - untyped module

                text = cast(Any, limit_words)(row["payer"]) or text
            fix = home_fix(saved) if saved else HE._fix(*where)
        queue_reasons = row.get("queue_reasons") or cast("list[Any]", [])
        if len(queue_reasons) > 1 and reason not in ("no_slot", "busy", "updating", "restarting"):
            # Keep one bot row, but never describe all its jobs with the oldest job's hold.
            words = {
                "task_wait": "waiting for a snooze to end",
                "slow": "ready to start",
                **({"disk_full": disk_words(row)} if row.get("disk_hold") else {}),
            }
            text = "; ".join(
                HE._plural(item["queued"], "job")
                + ": "
                + str(
                    worktree_wait(item, label)
                    if item.get("worktree_homes")
                    else words.get(item["reason"])
                    or HE.wait_reasons.say(
                        item["reason"],
                        computer=label or "",
                        home=", ".join(name for _, name in saved_homes(row, item["reason"])),
                    )[0]
                )
                # The disk first: the row's button is about it, and `why` is clipped below.
                for item in sorted(queue_reasons, key=lambda item: item["reason"] != "disk_full")
            )
        if move:
            fix = {
                **HE._fix(f"Move to {move['label']}"),
                "move": {"bot": row["bot"], "runner_id": move["id"], "computer": move["label"]},
            }
        out.append(
            {key: row[key] for key in ("bot", "slug", "name", "queued", "oldest", "computer", "reason")}
            | {
                "dead": row.get("dead", 0),
                "held": row.get("held", 0),
                "quarantine_held": row.get("quarantine_held", 0),
                "why": text if reason == "quarantined" else text[:320],
                "fix": fix if full else None,
                **({"queue_reasons": queue_reasons} if queue_reasons else {}),
                **({"oldest_queued": row["oldest_queued"]} if "oldest_queued" in row else {}),
            }
        )
    return out


def holding_turns(c: Any, attempts: Any):
    """The running turns a computer due an update waits for, oldest first: which bot, since when and, unless private,
    which task, so a person can tell a real job from a turn that only waits on something elsewhere (TK-SHNKOY4E)."""
    HE = _HE()
    from .task_privacy import attempt_tasks, prime_attempts  # pyright: ignore[reportUnknownVariableType] - untyped module

    out: list[Any] = []
    if not attempts:
        return out
    names = {r["id"]: r["display_name"] or r["slug"] for r in HE.H.bots(c)}
    own = {a["id"]: a["task_id"] for a in attempts if "task_id" in a.keys()}
    for part in HE.H.chunks([a["id"] for a in attempts if a["id"] not in own]):
        marks = ",".join("?" * len(part))
        own.update(
            {r["id"]: r["task_id"] for r in c.execute(f"SELECT id,task_id FROM attempts WHERE id IN ({marks})", part)}
        )
    cast(Any, prime_attempts)(c, [a["id"] for a in attempts])
    # Each run's own task, then what it read.
    carried = {
        a["id"]: sorted(cast(Any, attempt_tasks)(c, a["id"]) | ({own[a["id"]]} if own.get(a["id"]) else set()))
        for a in attempts
    }
    tasks: dict[Any, Any] = {}
    for part in HE.H.chunks(sorted({tid for ids in carried.values() for tid in ids})):
        marks = ",".join("?" * len(part))
        for r in c.execute(f"SELECT id,title,updated_at FROM tasks WHERE id IN ({marks}) AND NOT private", part):
            tasks[r["id"]] = r
    for a in attempts:
        # `ORDER BY updated_at DESC LIMIT 1` over the ids in order: no time sorts last, and a tie keeps the first id.
        task = max(
            (tasks[tid] for tid in carried[a["id"]] if tid in tasks),
            key=lambda r: (r["updated_at"] is not None, r["updated_at"] or ""),
            default=None,
        )
        out.append(
            {
                "run": a["id"],
                "bot": a["bot_id"],
                "name": names.get(a["bot_id"], a["bot_id"]),
                "since": a["since"],
                "task": task["id"] if task else "",
                "task_title": task["title"] if task else "",
            }
        )
    return out


def visible_turns(c: Any, turns: Any, who: Any, auth: Any):
    """`turns` as this caller may see them: a bot whose activity they may not read is "another bot", and a task they
    may not read (private, or hidden by a bot's activity controls: auth.task_sql) is not named. Without `auth`,
    neither is named."""
    HE = _HE()
    hidden = auth.unreadable_bots(c, who) if auth is not None else None
    asked = {turn["task"] for turn in turns if hidden is not None and turn["bot"] not in hidden and turn["task"]}
    allowed: set[Any] = set()
    if auth is not None and asked:
        task_sql = auth.task_sql(c, who)
        for part in HE.H.chunks(sorted(asked)):
            marks = ",".join("?" * len(part))
            allowed.update(
                r["id"] for r in c.execute(f"SELECT id FROM tasks WHERE id IN ({marks}) AND ({task_sql})", part)
            )
    out: list[Any] = []
    for turn in turns:
        named = hidden is not None and turn["bot"] not in hidden
        readable = named and turn["task"] in allowed
        out.append(
            {**turn, "name": turn["name"] if named else "", **({} if readable else {"task": "", "task_title": ""})}
        )
    return out


def _turn_words(turn: Any, titled: Any = True):
    title = turn["task_title"] if titled else ""
    on = f" on \u201c{title[:47] + '...' if len(title) > 50 else title}\u201d" if title else ""
    whose = f"{turn['name']}'s turn" if turn["name"] else "another agent's turn"
    return f"{whose}{on} (running since {(turn['since'] or '')[11:16]} UTC)"


# A turn that only watches something elsewhere holds this computer's update for nothing. Stopping it stays a person's
# choice (Runs): Tico never stops it for them.
OUTSIDE_WAIT = "A turn only waiting on something elsewhere can note the wait and end, and pick it up next run."


def updating_words(row: Any, advise: Any = True):
    """Why work waits on a computer that is updating: the update, and the running turns it waits for, by bot, task
    and start. `advise` adds what a turn that only watches something elsewhere should do."""
    HE = _HE()
    to = f" to Tico {row['target']}" if row.get("target") else ""
    if row.get("drain_progress"):
        return f"{row['computer']} is holding new work to update{to}: {row['drain_progress']}"
    if row.get("running"):
        held = row.get("turns") or cast("list[Any]", [])
        if len(held) == 1:
            turns = HE._turn_words(held[0]) + " ends"
        elif held:
            more = f" and {len(held) - 2} more" if len(held) > 2 else ""
            turns = (
                f"{len(held)} running turns end: " + "; ".join(HE._turn_words(t, titled=False) for t in held[:2]) + more
            )
        else:
            turns = "running turn finishes" if row["running"] == 1 else f"{row['running']} running turns finish"
            turns = "its " + turns
        return f"{row['computer']} is holding new work to update{to}: it starts once {turns}" + (
            f". {HE.OUTSIDE_WAIT}" if advise else ""
        )
    return f"{row['computer']} is updating{to}"


def _can(c: Any, bot: Any, runtime: Any, runner: Any, harness: Any = "", *, loads: Any = None):
    from .readiness import can_run  # pyright: ignore[reportUnknownVariableType] - untyped module

    return cast(Any, can_run)(c, bot, runtime, runner=runner, harness=harness, loads=loads)["can_run"] is True


def _bot_computers(computers: Any) -> Any:
    """A bot checking the team's health sees which computers are up, their release and disk, never who operates
    them, their sign-in, container and browser errors, or what each other bot keeps on their disk."""
    keep = ("id", "label", "online", "resting", "last_seen_at", "platform", "disk", "turn_counts", "turn_summary")

    def disk(row: Any) -> Any:
        return {k: v for k, v in cast(Any, row).items() if k != "session_worktrees"} if isinstance(row, dict) else row

    return [
        {
            **{k: x.get(k) for k in keep},
            "disk": disk(x.get("disk")),
            "update": {k: x["update"].get(k) for k in ("release", "state", "label")},
        }
        for x in computers
    ]
