# pyright: strict
"""Held and stopped runs as people review them: which held runs a reader may see, why each stopped, the rows Health
lists, and the runs held back behind them. execution.py re-exports every name here, and the code reaches execution's
own helpers through `_E()` at call time, so a test that patches `execution.<name>` still reaches it.
"""

import json
from typing import Any, cast


# What execution re-exports: the private ones too, which execution itself and its callers use.
__all__ = [
    "owner_name",
    "quiet_source_wait",
    "_held_key",
    "_readable_held",
    "prime_readable_held",
    "_readable_held_for",
    "tico_chosen",
    "_tico_chosen_for",
    "held_runs",
    "STOP_WHY",
    "ROUTINE_STOPS",
    "stop_cause",
    "stopped_rows",
    "isolation_refused",
    "held_back",
    "unreviewed",
    "left_by_tico",
]


def _E() -> Any:
    from . import execution

    return cast(Any, execution)


def owner_name(c: Any, actor: Any):
    """The name a person knows a task's owner by: the bot's display name or the person's name."""
    E = _E()
    if not actor:
        return ""
    row = (E.H.bot(c, E.H.actor_id(actor)) if E.H.is_bot(actor) else E.H.human(c, E.H.actor_id(actor))) or cast(
        "dict[Any, Any]", {}
    )
    return row.get("display_name") or row.get("name") or E.H.actor_id(actor)


def quiet_source_wait(c: Any, job: Any, facts: Any = None, *, started_counts: Any = None, attempt_times: Any = None):
    """A proven safe second computer loss needs source recovery, not a person's effects review.

    `started_counts` / `attempt_times` are optional preloads from `_readable_held` so a status/operations
    pass does not SELECT count/attempt once per uncertain job.
    """
    E = _E()
    if not job['attempt_id']:
        return False
    started = (started_counts or cast("dict[Any, Any]", {})).get(job['id'])
    if started is None:
        started = c.execute(
            "SELECT count(*) FROM attempts WHERE job_id=? AND started_at IS NOT NULL", (job['id'],)
        ).fetchone()[0]
    if started < 2:
        return False
    attempt = (attempt_times or cast("dict[Any, Any]", {})).get(job['attempt_id'])
    if attempt is None:
        attempt = c.execute('SELECT started_at,finished_at FROM attempts WHERE id=?', (job['attempt_id'],)).fetchone()
    facts = facts or E.retry_facts(c, job, attempt['started_at'], attempt['finished_at'])
    return facts['safe'] and facts['lease_lost']


def _held_key(who: Any, actor: Any, bot: Any):
    # task_sql's fence depends on the role as well as the actor.
    return ("readable_held", repr(actor), who.role, bot)  # repr: a run's principal keys its own reads


def _readable_held(c: Any, who: Any, auth: Any, bot: Any):
    """The bot's runs saved for later that `who` may read, oldest first, each with its task when `who` may read that
    under the same rule as reading it (`auth.task_sql`), else None. A run on a task `who` may not read comes with
    task None and readable False, so it is counted without its title.

    Operations / status call held_runs, isolation_refused and stopped_rows for the same bot; cache the list for the
    read snapshot and batch message/attempt privacy once instead of message_readable per uncertain job per caller.
    `prime_readable_held` fills it for every uncertain bot at once.
    """
    E = _E()
    from . import read_cache

    actor = E.privacy.actor(who)
    values = cast(Any, read_cache).cache(c)
    key = E._held_key(who, actor, bot)
    if values is not None and key in values:
        return iter(values[key])
    out = E._readable_held_for(c, who, auth, [bot])[bot]
    if values is not None:
        values[key] = out
    return iter(out)


def prime_readable_held(c: Any, who: Any, auth: Any, bots: Any):
    """`_readable_held` for many bots in one set of reads, kept for this snapshot (a status or operations page
    checks every stopped run of every bot): the queries scale with the runs, not with the bots."""
    E = _E()
    from . import read_cache

    values = cast(Any, read_cache).cache(c)
    if values is None:
        return
    actor = E.privacy.actor(who)
    todo = [bot for bot in dict.fromkeys(bots) if E._held_key(who, actor, bot) not in values]
    if not todo:
        return
    found = E._readable_held_for(c, who, auth, todo)
    chosen = E._tico_chosen_for(c, who, todo)
    for bot in todo:
        values[E._held_key(who, actor, bot)] = found[bot]
        values[("tico_chosen", repr(actor), bot)] = chosen[bot]


def _readable_held_for(c: Any, who: Any, auth: Any, bots: Any) -> Any:
    """{bot: [(row, task or None, readable)]} for the stopped runs of `bots`, each bot's list oldest first."""
    E = _E()
    actor = E.privacy.actor(who)
    fence = auth.task_sql(c, who)
    marks = ",".join("?" * len(bots))
    # A run Tico itself chose for (an update cut waiting for its lane, auto_reconcile) is nobody's to review.
    rows = list(
        c.execute(
            "SELECT m.*,j.attempt_id,j.id AS job_id,j.bot_id AS held_bot FROM jobs j JOIN messages m ON m.id=j.message_id "
            f"WHERE j.bot_id IN ({marks}) AND j.state='uncertain' AND NOT EXISTS(SELECT 1 FROM job_recovery r "
            "WHERE r.job_id=j.id AND r.attempt_id=j.attempt_id AND r.actor=?) ORDER BY j.created_at",
            [*bots, E.H.TICO_ACTOR],
        )
    )
    shown = {m["id"] for m in E.privacy.readable_messages(c, actor, rows)}
    E.privacy.prime_attempts(c, [r["attempt_id"] for r in rows if r["id"] in shown and r["attempt_id"]])
    kept = [
        r
        for r in rows
        if r["id"] in shown and (not r["attempt_id"] or E.privacy.attempt_readable(c, actor, r["attempt_id"]))
    ]
    job_ids = [r["job_id"] for r in kept]
    jobs: dict[Any, Any] = {}
    for part in E.H.chunks(job_ids):
        marks = ",".join("?" * len(part))
        jobs.update({j["id"]: j for j in c.execute(f"SELECT * FROM jobs WHERE id IN ({marks})", part)})
    # A job with no started attempt counts 0 here, so quiet_source_wait never falls back to its own SELECT.
    started_counts, attempt_times = dict.fromkeys(job_ids, 0), {}
    if job_ids:
        for part in E.H.chunks(job_ids):
            marks = ",".join("?" * len(part))
            for r in c.execute(
                f"SELECT job_id, count(*) n FROM attempts WHERE job_id IN ({marks}) "
                "AND started_at IS NOT NULL GROUP BY job_id",
                part,
            ):
                started_counts[r["job_id"]] = r["n"]
        aids = [r["attempt_id"] for r in kept if r["attempt_id"]]
        for part in E.H.chunks(aids):
            marks = ",".join("?" * len(part))
            for a in c.execute(f"SELECT id, started_at, finished_at FROM attempts WHERE id IN ({marks})", part):
                attempt_times[a["id"]] = a
    named: list[Any] = []
    for row in kept:
        job = jobs.get(row["job_id"])
        if not job or E.quiet_source_wait(c, job, started_counts=started_counts, attempt_times=attempt_times):
            continue
        message = E.H.message(c, row["id"])  # parsed refs: a comment or notice names its task there
        if not message:
            named.append((row, None))
            continue
        named.append((row, E.H.message_task_id(message, E.H.conversation(c, message["conversation_id"]))))
    # The tasks the runs name, read together (with their tags, as H.task reads one), and which of them `who` may
    # read: three statements however many runs.
    tasks, fenced = cast("dict[Any, Any]", {}), cast("set[Any]", set())
    ids = sorted({str(task_id) for _row, task_id in named if task_id})
    for part in E.H.chunks(ids):
        marks = ",".join("?" * len(part))
        found = [dict(r) for r in c.execute(f"SELECT * FROM tasks tasks WHERE id IN ({marks})", part)]
        E.H.hydrate_task_tags(c, found)
        tasks.update({r["id"]: r for r in found})
    private_ok = [task_id for task_id, task in tasks.items() if E.H.task_private_readable(c, actor, task)]
    for part in E.H.chunks(private_ok):
        marks = ",".join("?" * len(part))
        fenced.update(r[0] for r in c.execute(f"SELECT id FROM tasks WHERE id IN ({marks}) AND {fence}", part))
    out = {bot: cast("list[Any]", []) for bot in bots}
    for row, task_id in named:
        task = tasks.get(str(task_id)) if task_id else None
        readable = bool(task and task["id"] in fenced)
        if task and not readable:
            out[row["held_bot"]].append((row, None, False))
        else:
            out[row["held_bot"]].append((row, task, True))
    return out


def tico_chosen(c: Any, who: Any, bot: Any):
    """How many of the bot's runs saved for later that `who` may read wait only for Tico's own choice to apply (an
    update cut behind live work in its lane, auto_reconcile): nobody's to review, so no line counts them. Read for
    every bot at once by prime_readable_held, so a status page pays no statement per bot for it."""
    E = _E()
    from . import read_cache

    values, key = cast(Any, read_cache).cache(c), ("tico_chosen", repr(E.privacy.actor(who)), bot)
    if values is not None and key in values:
        return values[key]
    return E._tico_chosen_for(c, who, [bot])[bot]


def _tico_chosen_for(c: Any, who: Any, bots: Any):
    E = _E()
    actor, out = E.privacy.actor(who), dict.fromkeys(bots, 0)
    rows: list[Any] = []
    for part in E.H.chunks(list(bots)):
        rows.extend(
            c.execute(
                "SELECT m.*,j.attempt_id,j.bot_id AS held_bot FROM jobs j JOIN messages m ON m.id=j.message_id "
                "JOIN job_recovery r ON r.job_id=j.id AND r.attempt_id=j.attempt_id "
                f"WHERE j.bot_id IN ({','.join('?' * len(part))}) AND j.state='uncertain' AND r.actor=?",
                (*part, E.H.TICO_ACTOR),
            )
        )
    shown = {m["id"] for m in E.privacy.readable_messages(c, actor, rows)} if rows else cast("set[Any]", set())
    for r in rows:
        if r["id"] in shown and (not r["attempt_id"] or E.privacy.attempt_readable(c, actor, r["attempt_id"])):
            out[r["held_bot"]] += 1
    return out


def held_runs(c: Any, who: Any, auth: Any, bot: Any, limit: Any = 3) -> Any:
    """The tasks of a bot's stopped runs held for review that `who` may read, oldest first: title and owner.
    A task counts only under the same rule as reading it (`auth.task_sql`), so a company task involving a bot
    the reader may not read stays unnamed."""
    E = _E()
    held, seen = cast("list[Any]", []), cast("set[Any]", set())
    for row, task, _ in E._readable_held(c, who, auth, bot):
        # A request folded into a run shares the run's row: one title per run, however many jobs it settles.
        key = row["attempt_id"] or row["job_id"]
        if key in seen:
            continue
        seen.add(key)
        if task:
            held.append(
                {"title": task["title"], "owner_id": task["owner_id"], "owner_name": E.owner_name(c, task["owner_id"])}
            )
        if len(held) >= limit:
            break
    return held


# Why a held run stopped, in the words of one Needs you row (stopped_rows). Only a person's Stop and a plain stop are
# not `routine`: an interruption (a restart, update or drain), a usage limit, a busy AI service or a computer that
# stopped answering is the computer's or the provider's, so the person is told it is not a bug (Chris, Oct 26).
STOP_WHY = {
    "update": "Stopped during Tico's update",
    "interrupted": "Interrupted on its computer",
    "quota": "Usage limit",
    "capacity": "AI service busy",
    "timeout": "Computer stopped answering",
    "stopped": "Stopped by a person",
    "partway": "Stopped partway",
}


ROUTINE_STOPS = frozenset({"update", "interrupted", "quota", "capacity", "timeout"})


def stop_cause(attempt: Any, update: Any = False):
    """One STOP_WHY key for a held run's attempt, from what the run recorded, never from the bot's own text: a Billing
    task's answer that says "quota" is not a usage limit. `update` is cut_by_update's answer for the run."""
    if not attempt:
        return "partway"
    if attempt["stop_requested_at"]:
        return "stopped"
    try:
        result = json.loads(attempt["result"] or "{}")
    except (TypeError, ValueError):
        result = cast("dict[Any, Any]", {})
    result = cast("dict[Any, Any]", result) if isinstance(result, dict) else cast("dict[Any, Any]", {})
    source = (
        cast("dict[Any, Any]", result.get("limit_source"))
        if isinstance(result.get("limit_source"), dict)
        else cast("dict[Any, Any]", {})
    )
    if source.get("kind") == "capacity":
        return "capacity"
    # `primary_limited` alone means the run fell back to another model and carried on, so its state says why it stopped.
    if source or result.get("limited"):
        return "quota"
    if update:
        return "update"
    # A runner reports `interrupted` when its computer restarts or drains under a run, or the harness ends the turn
    # early, so the row says interrupted, not restarted; a lapsed lease is a computer that stopped reporting (asleep,
    # offline or too busy).
    return {"interrupted": "interrupted", "expired": "timeout"}.get(attempt["state"], "partway")


def stopped_rows(c: Any, who: Any, auth: Any, bot: Any, limit: Any = 5) -> Any:
    """The bot's stopped runs that `who` may read, one row per run (a message folded into a run rides on its row),
    oldest first, for Needs you: (rows, runs). A row has the task title ("A chat request" outside a task, None for
    a task `who` may not read), why it stopped, whether that is `routine`, whether Try again is the safe pick
    (`retry`, by the same rule as the review card, retry_facts), when it stopped, and the jobs a decision settles.
    A choice saved while the bot's lane was busy (reconcile_job, deferred) keeps its job held: that job carries it as
    `decided`, and a row whose every job has one carries it too ("mixed" when they differ), so a refreshed card shows the outcome instead of
    offering a second choice that would be refused. `runs` counts every readable run; rows stop at `limit`."""
    E = _E()
    held = list(E._readable_held(c, who, auth, bot))
    job_ids = [row["job_id"] for row, _, _ in held]
    jobs, attempts, recoveries = cast("dict[Any, Any]", {}), cast("dict[Any, Any]", {}), cast("dict[Any, Any]", {})
    for part in E.H.chunks(job_ids):
        marks = ",".join("?" * len(part))
        jobs.update({j["id"]: j for j in c.execute(f"SELECT * FROM jobs WHERE id IN ({marks})", part)})
        for r in c.execute(f"SELECT job_id, attempt_id, decision FROM job_recovery WHERE job_id IN ({marks})", part):
            recoveries[(r["job_id"], r["attempt_id"])] = r["decision"]
    aids = [row["attempt_id"] for row, _, _ in held if row["attempt_id"]]
    for part in E.H.chunks(aids):
        marks = ",".join("?" * len(part))
        for a in c.execute(
            f"SELECT id, state, result, stop_requested_at, started_at, finished_at FROM attempts WHERE id IN ({marks})",
            part,
        ):
            attempts[a["id"]] = a
    rows, by_run = cast("list[Any]", []), cast("dict[Any, Any]", {})

    def judged(job: Any, attempt: Any):
        # Each request folded into a run is judged on its own facts (its starts, the OKs it used), and
        # the run's line is only as safe as its least safe request, since one choice settles them all.
        facts = E.retry_facts(
            c, job, attempt["started_at"] if attempt else None, attempt["finished_at"] if attempt else None
        )
        return facts, {"retry": bool(facts["safe"] and facts["starts"] <= 1)}

    def handle(job: Any) -> Any:
        key = (job["id"], job["attempt_id"])
        return {
            "id": job["id"],
            "attempt_id": job["attempt_id"],
            **({"decided": recoveries[key]} if key in recoveries else cast("dict[Any, Any]", {})),
        }

    for row, task, seen in held:
        key = row["attempt_id"] or row["id"]
        job = jobs.get(row["job_id"])
        if not job:
            continue
        if key in by_run:
            if by_run[key] is not None:
                by_run[key]["jobs"].append(handle(job))
                _, flags = judged(job, attempts.get(row["attempt_id"]) if row["attempt_id"] else None)
                by_run[key].update({k: by_run[key][k] and v for k, v in flags.items()})
            continue
        if len(rows) >= limit:
            by_run[key] = None
            continue
        attempt = attempts.get(row["attempt_id"]) if row["attempt_id"] else None
        facts, flags = judged(job, attempt)
        cause = E.stop_cause(attempt, update=facts["update"])
        by_run[key] = {
            "title": task["title"] if task else "A chat request" if seen else None,
            "cause": cause,
            "why": E.STOP_WHY[cause],
            "routine": cause in E.ROUTINE_STOPS,
            **flags,
            "at": attempt["finished_at"] if attempt else None,
            "jobs": [handle(job)],
        }
        rows.append(by_run[key])
    for row in rows:
        # The Details card decides each folded request on its own, so they can differ.
        saved = {job.get("decided") for job in row["jobs"]}
        row["decided"] = None if None in saved else saved.pop() if len(saved) == 1 else "mixed"
    return rows, len(by_run)


def isolation_refused(c: Any, who: Any, auth: Any, bot: Any):
    """Whether one of the bot's runs saved for later that `who` may read, task and all, is a Tico turn its runner
    refused for want of isolation (clients/gateway.py NOT_ISOLATED): held until a person moves the bot or changes
    its model."""
    E = _E()
    return any(
        seen
        and row["attempt_id"]
        and any(E.gateway.run_code(error) == E.gateway.NOT_ISOLATED for error in E.limit_errors(c, row["attempt_id"]))
        for row, _, seen in E._readable_held(c, who, auth, bot)
    )


def held_back(c: Any, who: Any, auth: Any, bot: Any, limit: Any = 3) -> Any:
    """The bot's queued work the claim's interrupted-work fence (unfenced_sql) passes over, as `who` may read it:
    (count, titles of up to `limit` tasks it is on). A saved recovery choice is already a review, so its lane wait
    must not be turned into another choice prompt; count jobs only when an unresolved stopped run still blocks them."""
    E = _E()
    actor = E.privacy.actor(who)
    fence, count, titles = auth.task_sql(c, who), 0, cast("list[Any]", [])
    task_sql = E.queued_task_sql()
    held_task_sql = task_sql.replace("m.", "um.").replace("cv.", "uc.")
    rows = list(
        c.execute(
            f"SELECT m.*,j.attempt_id FROM jobs j JOIN messages m ON m.id=j.message_id "
            "JOIN conversations cv ON cv.id=m.conversation_id "
            f"WHERE j.bot_id=? AND j.state='queued' AND j.held=0 AND NOT {E.unfenced_sql()} "
            "AND EXISTS(SELECT 1 FROM jobs u JOIN messages um ON um.id=u.message_id "
            "JOIN conversations uc ON uc.id=um.conversation_id WHERE u.bot_id=j.bot_id "
            "AND u.state='uncertain' AND NOT EXISTS(SELECT 1 FROM job_recovery r "
            "WHERE r.job_id=u.id AND r.attempt_id=u.attempt_id) AND (("
            f"{held_task_sql} IS NOT NULL AND {held_task_sql}={task_sql}) OR "
            f"({held_task_sql} IS NULL AND cv.kind='chat' AND um.conversation_id=m.conversation_id))) "
            "ORDER BY j.created_at",
            (bot,),
        )
    )
    shown = {m["id"] for m in E.privacy.readable_messages(c, actor, rows)}
    E.privacy.prime_attempts(c, [r["attempt_id"] for r in rows if r["id"] in shown and r["attempt_id"]])
    for row in rows:
        if row["id"] not in shown:
            continue
        if row["attempt_id"] and not E.privacy.attempt_readable(c, actor, row["attempt_id"]):
            continue
        count += 1
        message = E.H.message(c, row["id"])
        task_id = E.H.message_task_id(message, E.H.conversation(c, message["conversation_id"]))
        task = E.H.task(c, task_id) if task_id else None
        if (
            task
            and task["title"] not in titles
            and len(titles) < limit
            and E.H.task_private_readable(c, actor, task)
            and c.execute(f"SELECT 1 FROM tasks WHERE id=? AND {fence}", (task["id"],)).fetchone()
        ):
            titles.append(task["title"])
    return count, titles


def unreviewed(c: Any, who: Any, bot: Any):
    """The bot's held runs `who` may read that have waited HELD_UNREVIEWED or longer with no saved decision:
    (count, whole hours the oldest has waited). Counted per run, not per request: a run that settles several folded
    requests is one stopped run. A run waits from when it stopped (the job's creation when it never started); a saved
    decision that waits for its lane is a review already."""
    E = _E()
    actor = E.privacy.actor(who)
    cutoff = E.H.shift(E.H.now(), seconds=-E.HELD_UNREVIEWED)
    count, oldest, seen = 0, None, cast("set[Any]", set())
    rows = list(
        c.execute(
            "SELECT m.*,j.attempt_id,coalesce(a.finished_at,j.created_at) AS since FROM jobs j "
            "JOIN messages m ON m.id=j.message_id LEFT JOIN attempts a ON a.id=j.attempt_id "
            "WHERE j.bot_id=? AND j.state='uncertain' AND coalesce(a.finished_at,j.created_at)<=? "
            "AND NOT EXISTS(SELECT 1 FROM job_recovery r WHERE r.job_id=j.id AND r.attempt_id=j.attempt_id) "
            "ORDER BY since",
            (bot, cutoff),
        )
    )
    shown = {m["id"] for m in E.privacy.readable_messages(c, actor, rows)}
    E.privacy.prime_attempts(c, [r["attempt_id"] for r in rows if r["id"] in shown and r["attempt_id"]])
    for row in rows:
        if row["id"] not in shown:
            continue
        if row["attempt_id"] and not E.privacy.attempt_readable(c, actor, row["attempt_id"]):
            continue
        key = row["attempt_id"] or row["id"]
        if key in seen:
            continue
        seen.add(key)
        count += 1
        oldest = oldest or row["since"]
    hours = int((E.H.parse_ts(E.H.now()) - E.H.parse_ts(oldest)).total_seconds() // 3600) if oldest else 0
    return count, hours


def left_by_tico(c: Any, who: Any, bot: Any):
    """How many of the bot's runs saved for later that `who` may read rode on a stopped run whose own request the
    Tico already settled (auto_reconcile): it decided that one and could not decide these safely, so nobody else
    was going to look at them."""
    E = _E()
    actor = E.privacy.actor(who)
    rows = list(
        c.execute(
            "SELECT m.*,j.attempt_id FROM jobs j JOIN messages m ON m.id=j.message_id "
            "JOIN attempts a ON a.id=j.attempt_id "
            "JOIN job_recovery r ON r.job_id=a.job_id AND r.attempt_id=a.id "
            "WHERE j.bot_id=? AND j.state='uncertain' AND j.id<>a.job_id AND r.actor=? "
            # One Tico chose for itself too (an update cut behind live work) waits for nobody.
            "AND NOT EXISTS(SELECT 1 FROM job_recovery o WHERE o.job_id=j.id AND o.attempt_id=j.attempt_id AND o.actor=?)",
            (bot, E.H.TICO_ACTOR, E.H.TICO_ACTOR),
        )
    )
    # One privacy prime (status/operations used to call message_readable per row here).
    shown = {m["id"] for m in E.privacy.readable_messages(c, actor, rows)}
    E.privacy.prime_attempts(c, [r["attempt_id"] for r in rows if r["id"] in shown and r["attempt_id"]])
    # Counted per run: requests folded into one stopped run share its attempt.
    runs = {r["attempt_id"] for r in rows if r["id"] in shown and E.privacy.attempt_readable(c, actor, r["attempt_id"])}
    return len(runs)
