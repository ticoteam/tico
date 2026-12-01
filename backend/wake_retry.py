# pyright: strict
"""A wake whose run stopped before replying, and a person's Retry of it (docs/dev/threads-contract.md §4.10).

A wake is a person's message that woke a bot (a `message_deliveries` row: its id is the wake's `wake_id`). When the run
that took it stops without completing (failed, stopped or lost) and its job is left stopped (`failed`, `canceled`,
`uncertain`), the chat's status row says `stopped` and keeps saying it, not for a minute but until one of three things:

- it is retried: its job is queued again, so the row is `up_next`, then the new run's own state;
- it is superseded: a newer wake by a person to that bot in that root, or a later completed turn of the bot on the
  same task (execution_review._covered: it worked the task with this request in its room);
- its task ends (done or closed).

Nothing else clears it, and nobody dismisses it. The row carries `retry_id`, the stopped run's id: a replacement run that
stops too is a new run, with its own id. `retryable` is true only when running it again repeats nothing
(`replay_safe`: it never started, or execution_retry_facts.retry_facts judges it safe, the rule auto_reconcile resumes
by) and its job ended `failed` or `canceled`. An `uncertain` job is never retryable here: it stays with its existing
recovery (auto_reconcile, the operator's review), whose choice moves it on.

    POST /api/v2/wakes/{wake_id}/retry  {retry_id}   queue the stopped run's job again, once

The claim is one write transaction: the caller may still wake the bot here, the wake still stands as the same stopped
run, nothing newer supersedes it, its bot is not paused, quarantined or out of budget (a refusal for those claims
nothing, so it can be retried once they lift), then `wake_retries` gets the run's row (its primary key is the claim) and
the job is queued. A second click, whatever its Idempotency-Key, finds the row and answers the saved outcome, queuing
nothing.
"""

import json
from typing import Any

from fastapi import Request
from pydantic import Field

from . import api_routing
from .api_contract import api_v2, error
from .deps import Injected
from .models import Contract
from .store import H as _hubdb, Problem

# hubdb is untyped: its functions are Any here, as in backend/task_wakes.py.
H: Any = _hubdb

STOPPED_JOBS = ("failed", "canceled", "uncertain")
RETRYABLE_JOBS = ("failed", "canceled")
OPEN = ("pending", "delivered", "capped")
RUNNING = ("leased", "running")
NOT_YOURS = "Only a person who may wake this agent in this chat can retry it"

# The partial index message_deliveries_root_bot_wakes, word for word.
_WAKE_ROWS = "recipient LIKE 'bot:%' AND mode IN ('queue','steer') AND cause='human' AND revision>=0"
# Each bot's newest wake by a person in root ?1, whatever became of it: one index step to find each next bot, one to
# read its newest wake (in the index's own order, so two of the same instant give the one written last), so the read
# never walks the root's history.
NEWEST_SQL = (
    "WITH RECURSIVE bots(r) AS ("
    "SELECT (SELECT min(recipient) FROM message_deliveries INDEXED BY message_deliveries_root_bot_wakes "
    f"WHERE root_id=?1 AND {_WAKE_ROWS}) "
    "UNION ALL SELECT (SELECT min(recipient) FROM message_deliveries INDEXED BY message_deliveries_root_bot_wakes "
    f"WHERE root_id=?1 AND {_WAKE_ROWS} AND recipient>bots.r) FROM bots WHERE bots.r IS NOT NULL LIMIT 200) "
    "SELECT r, (SELECT id FROM message_deliveries INDEXED BY message_deliveries_root_bot_wakes "
    f"WHERE root_id=?1 AND {_WAKE_ROWS} AND recipient=bots.r ORDER BY created_at DESC LIMIT 1) "
    "FROM bots WHERE r IS NOT NULL"
)
# Wakes with the run that took each (its job's run, else the running turn it went into as an input) and that run's
# own job, joined as thread_bot_status._WAKES_SQL joins them.
WAKE_SQL = (
    "SELECT d.id AS wake_id, d.recipient, d.state, d.message_id, d.root_id, d.mode, d.cause, a.id AS run, "
    "a.state AS run_state, a.started_at, a.finished_at, rj.id AS run_job, rj.state AS run_job_state, "
    "rj.attempt_id AS run_job_attempt FROM message_deliveries d "
    "LEFT JOIN jobs j ON j.message_id=COALESCE(d.carrier_id, d.message_id) AND 'bot:'||j.bot_id=d.recipient "
    "LEFT JOIN attempts a ON a.id=COALESCE(j.attempt_id, "
    "(SELECT i.attempt_id FROM attempt_inputs i WHERE i.message_id=d.message_id)) AND 'bot:'||a.bot_id=d.recipient "
    "LEFT JOIN jobs rj ON rj.id=a.job_id WHERE d.id IN (SELECT value FROM json_each(?))"
)


def newest(c: Any, root_id: str) -> dict[str, str]:
    """{bot actor: the id of its newest wake by a person in this root}."""
    return {bot: wake for bot, wake in c.execute(NEWEST_SQL, (root_id,)) if wake}


def stopped_newest(c: Any, root_id: str) -> tuple[dict[str, str], dict[str, str]]:
    """(`newest` of the root, the part of it whose run stopped (`stopped_run`)): two statements, however many bots."""
    found = newest(c, root_id)
    rows = c.execute(WAKE_SQL, (json.dumps(sorted(found.values())),)).fetchall() if found else []
    return found, {r["recipient"]: r["wake_id"] for r in rows if stopped_run(dict(r))}


def stopped_run(wake: dict[str, Any]) -> bool:
    """Whether the wake's run ended without completing and its own job still stands stopped on that run."""
    return bool(
        wake.get("run")
        and wake.get("finished_at")
        and wake.get("run_state") not in RUNNING
        and wake.get("run_state") != "completed"
        and wake.get("run_job_state") in STOPPED_JOBS
        and wake.get("run_job_attempt") == wake["run"]
    )


def _task_of(c: Any, message_id: str) -> dict[str, Any] | None:
    from . import execution

    run: Any = execution
    message = H.message(c, message_id)
    if not message:
        return None
    task_id = run.work_task_id(message, H.conversation(c, message["conversation_id"]))
    return H.task(c, task_id) if task_id else None


def moved_on(c: Any, wake: dict[str, Any], newest_ids: dict[str, str] | None = None) -> str | None:
    """Why this stopped wake no longer stands (`not_stopped`, `superseded`, `task_ended`), or None while it does.
    `newest_ids` is `newest` of its root when the caller read it already."""
    if wake.get("state") not in OPEN or not stopped_run(wake):
        return "not_stopped"
    found = newest(c, wake["root_id"]) if newest_ids is None else newest_ids
    if found.get(wake["recipient"]) != wake["wake_id"]:
        return "superseded"  # a person's newer message to the bot here replaced it
    task = _task_of(c, wake["message_id"])
    if task and task.get("status") in ("done", "closed"):
        return "task_ended"
    if (
        task
        and c.execute(
            "SELECT 1 FROM attempts WHERE bot_id=? AND task_id=? AND state='completed' AND started_at>? LIMIT 1",
            (H.actor_id(wake["recipient"]), task["id"], wake["finished_at"]),
        ).fetchone()
    ):
        return "superseded"  # a later turn of the bot on the task completed (execution_review._covered)
    return None


def replay_safe(c: Any, wake: dict[str, Any]) -> bool:
    """Whether running the stopped run's job again repeats nothing: it never started (no event at all), or the rule
    auto_reconcile resumes by finds it safe (retry_facts: its host reports its tools, it called none that can change
    things, used no OK, and no fallback's unknown work). An `uncertain` job stays with its recovery."""
    if wake.get("run_job_state") not in RETRYABLE_JOBS:
        return False
    if (
        not wake.get("started_at")
        and not c.execute("SELECT 1 FROM attempt_events WHERE attempt_id=? LIMIT 1", (wake["run"],)).fetchone()
    ):
        return True
    from .execution import retry_facts

    job = c.execute("SELECT * FROM jobs WHERE id=?", (wake["run_job"],)).fetchone()
    if not job:
        return False
    return bool(retry_facts(c, dict(job), wake.get("started_at"), wake.get("finished_at"))["safe"])


def may_wake(c: Any, v: Any, root: Any, actor: str) -> bool:
    """Whether viewer `v`, a person, may wake `actor` in this root now: they may post here, the bot is in its
    audience, and their @mention of it would wake it (thread_record._writable: Write on it), the one gate both use."""
    from . import thread_record, threads

    who = getattr(v, "who", v)
    if not H.is_human(getattr(who, "actor", "")) or getattr(who, "support", "") or getattr(who, "view", ""):
        return False
    if not threads.can_post(c, v, root) or not threads.audience_has(c, root, actor):
        return False
    return bool(thread_record._writable(c, who.actor, [(actor, "mention")]))


def held(c: Any, bot_id: str) -> tuple[str, str] | None:
    """(code, words) when the bot may take no new work now (paused, quarantined, draining, out of budget), else None.
    A Retry refused for one of these claims nothing."""
    from . import usage_limits

    limits: Any = usage_limits
    bot: dict[str, Any] = H.bot(c, bot_id) or {}
    if bot.get("state") == "quarantined":
        return "quarantined", "This agent is quarantined: retry once it is released"
    if (
        bot.get("state") != "active"
        or c.execute("SELECT 1 FROM bot_control WHERE bot=? AND draining=1", (bot_id,)).fetchone()
    ):
        return "paused", "This agent is paused: retry once it is resumed"
    if limits.blocked(c, bot_id):
        return "out_of_budget", "This agent is out of budget: retry once its budget allows"
    return None


def _saved(c: Any, retry_id: str, wake_id: str) -> dict[str, Any] | None:
    row = c.execute("SELECT outcome FROM wake_retries WHERE attempt_id=? AND wake_id=?", (retry_id, wake_id)).fetchone()
    return {**json.loads(row[0]), "replayed": True} if row else None


def retry(c: Any, auth: Any, who: Any, wake_id: str, retry_id: str) -> dict[str, Any]:
    """Queue the stopped run's job again, once: the claim described above, in the caller's write transaction."""
    from . import threads

    v = threads.viewer(auth, who)
    row = c.execute(WAKE_SQL, (json.dumps([wake_id]),)).fetchone()
    wake = dict(row) if row else None
    if not wake or not str(wake["recipient"]).startswith("bot:") or wake["cause"] != "human" or not wake["root_id"]:
        raise Problem("not_found", "Wake not found", 404)
    message = H.message(c, wake["message_id"])
    if not message or not threads.message_readable(c, v, message):
        raise Problem("not_found", "Wake not found", 404)
    root = threads.thread_row(c, wake["root_id"])
    if root is None or not may_wake(c, v, root, wake["recipient"]):
        raise Problem("forbidden", NOT_YOURS, 403)
    saved = _saved(c, retry_id, wake_id)
    if saved:
        return saved
    if wake["run"] != retry_id:
        raise Problem("moved_on", "This wake has moved on since that run stopped. Refresh to see it.", 409)
    why = moved_on(c, wake)
    if why == "superseded":
        raise Problem("superseded", "A newer message or a later turn has replaced this one", 409)
    if why == "task_ended":  # not `task_*`: that prefix is the task engine's flat refusal (app.py)
        raise Problem("ended", "Its task has ended", 409)
    if why:
        raise Problem("not_stopped", "This run is not stopped any more. Refresh to see it.", 409)
    if not replay_safe(c, wake):
        raise Problem(
            "not_retryable", "This run may have done something outside Tico: it waits for its recovery review", 409
        )
    bot_id = H.actor_id(wake["recipient"])
    gate = held(c, bot_id)
    if gate:
        raise Problem(gate[0], gate[1], 409)
    now = H.now()
    outcome = {"wake_id": wake_id, "retry_id": retry_id, "job_id": wake["run_job"], "state": "queued", "at": now}
    claimed = c.execute(
        "INSERT INTO wake_retries(attempt_id, wake_id, job_id, bot_id, actor, outcome, created_at) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(attempt_id) DO NOTHING",
        (retry_id, wake_id, wake["run_job"], bot_id, who.actor, json.dumps(outcome), now),
    ).rowcount
    if not claimed:
        raise Problem("moved_on", "This run was already retried. Refresh to see it.", 409)
    queued = c.execute(
        "UPDATE jobs SET state='queued', held=0, hold_until=NULL WHERE id=? AND attempt_id=? "
        f"AND state IN ({','.join('?' * len(RETRYABLE_JOBS))})",
        (wake["run_job"], retry_id, *RETRYABLE_JOBS),
    ).rowcount
    if queued != 1:  # the checks above read the job in this same transaction: this never happens
        raise Problem("not_stopped", "This run is not stopped any more. Refresh to see it.", 409)
    H.event(c, who.actor, "wake.retry", wake["run_job"], {"wake": wake_id, "attempt": retry_id, "bot": bot_id})
    return outcome


class WakeRetry(Contract):
    retry_id: str = Field(min_length=1, max_length=200)


router = api_routing.router()


@router.post(
    "/api/v2/wakes/{wake_id}/retry",
    **api_v2(
        "Threads",
        "retryWake",
        "Retry a wake whose run stopped before replying (`retry_id`: the stopped status row's), once: its job is queued again. Only while the row is `retryable`; a second click answers the first's outcome and queues nothing",
        "WakeRetried",
        parameters={"wake_id": "The stopped status row's `wake_id`"},
        responses={
            "403": error("Only a person who may wake this agent in this chat"),
            "409": error(
                "The wake moved on (retried, superseded, task ended), may have done something outside Tico, or its agent is paused, quarantined or out of budget"
            ),
        },
    ),
)
def retry_wake(request: Request, wake_id: str, body: WakeRetry, deps: Injected) -> dict[str, Any]:
    """Queue a stopped wake's job again, once (the claim in this module's docstring)."""
    auth: Any = deps.auth
    who = request.state.identity

    def run(c: Any) -> dict[str, Any]:
        return retry(c, auth, who, wake_id, body.retry_id)

    return deps.mutate(request, body, run)
