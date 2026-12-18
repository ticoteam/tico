# pyright: strict
"""A wake whose run stopped before replying, and a person's Retry of it (docs/dev/threads-contract.md §4.10).

A wake is a person's message that woke a bot (a `message_deliveries` row: its id is the wake's `wake_id`). When the run
that took it stops without completing (failed, stopped or lost) and that run's job is left stopped (`failed`,
`canceled`, `uncertain`), the chat's status row says `stopped` and keeps saying it, not for a minute but until it moves
on (`moved_on`):

- it is retried: its job is queued again, so the row is `up_next`, then the new run's own state;
- it is superseded: a newer wake by a person to that bot in that root (one dropped as moot never reached it), or a later
  completed turn of the bot on the same task (execution_review._covered: it worked the task with this request in its
  room);
- it was answered: the run posted in the root after it (`answered`, whoever may read the post);
- its task ends (done or closed).

Nothing else clears it, and nobody dismisses it. `retryable` is true only while it stands and nothing refuses a Retry
(`refusal`, shared by the status row and the route): the wake's own job is the stopped run's (a message steered into
another chat's run retries nothing here), that job ended `failed` or `canceled` (an `uncertain` one stays with its
recovery: auto_reconcile, the operator's review), its recovery review did not dismiss it, running it again repeats
nothing (`replay_safe`), and its bot may take work now (`held`). The row's `retry_id` is the stopped run's id: a
replacement run that stops too is a new run, with its own id.

    POST /api/v2/wakes/{wake_id}/retry  {retry_id}   queue the stopped run's job again, once

The claim is one write transaction. Who may retry is checked before the Idempotency-Key's saved answer is read
(`authorized`, the route's `check`), so a key used before cannot replay past a right since lost: the caller reads the
message and may wake the bot in its thread. Then the wake must still stand as the same stopped run with no refusal (a
bot paused, quarantined or out of budget claims nothing, so it can be retried once that lifts), `wake_retries` gets the
run's row (its primary key is the claim) and the job is queued. A second click, whatever its Idempotency-Key, finds the
row and answers the saved outcome, queuing nothing.
"""

import json
from typing import Any

from fastapi import Request
from pydantic import Field

from . import api_routing
from .api_contract import api_v2, error
from .api_answers.threads import WakeRetried
from .deps import Injected
from .models import Contract
from .store import H as _hubdb, Problem

# hubdb is untyped: its functions are Any here, as in backend/task_wakes.py.
H: Any = _hubdb

STOPPED_JOBS = ("failed", "canceled", "uncertain")
RETRYABLE_JOBS = ("failed", "canceled")
OPEN = ("pending", "delivered", "capped")
RUNNING = ("leased", "running")
# Why a stopped wake no longer stands that also clears it within its first minute (thread_bot_status.candidates).
GONE = ("superseded", "answered", "task_ended")
NOT_YOURS = "Only a person who may wake this agent in this chat can retry it"

# The partial index message_deliveries_root_bot_wakes, word for word.
_WAKE_ROWS = "recipient LIKE 'bot:%' AND mode IN ('queue','steer') AND cause='human' AND state<>'moot' AND revision>=0"
# Each bot's newest wake by a person in root ?1, whatever became of it but a drop: one index step to find each next
# bot, one to read its newest wake (in the index's own order, so two of the same instant give the one written last),
# so the read never walks the root's history.
NEWEST_SQL = (
    "WITH RECURSIVE bots(r) AS ("
    "SELECT (SELECT min(recipient) FROM message_deliveries INDEXED BY message_deliveries_root_bot_wakes "
    f"WHERE root_id=?1 AND {_WAKE_ROWS}) "
    "UNION ALL SELECT (SELECT min(recipient) FROM message_deliveries INDEXED BY message_deliveries_root_bot_wakes "
    f"WHERE root_id=?1 AND {_WAKE_ROWS} AND recipient>bots.r) FROM bots WHERE bots.r IS NOT NULL) "
    "SELECT r, (SELECT id FROM message_deliveries INDEXED BY message_deliveries_root_bot_wakes "
    f"WHERE root_id=?1 AND {_WAKE_ROWS} AND recipient=bots.r ORDER BY created_at DESC LIMIT 1) "
    "FROM bots WHERE r IS NOT NULL"
)
NEWEST_ONE_SQL = (
    "SELECT id FROM message_deliveries INDEXED BY message_deliveries_root_bot_wakes "
    f"WHERE root_id=?1 AND {_WAKE_ROWS} AND recipient=?2 ORDER BY created_at DESC LIMIT 1"
)
# What each wake row carries for these rules, joined as thread_bot_status._WAKES_SQL joins them: its own job (`own_job`),
# the run that took it (its job's run, else the running turn it went into as an input) with that run's own job, and
# its message's seq and thread.
WAKE_COLUMNS = (
    "d.id AS wake_id, d.recipient, d.state, d.message_id, d.root_id, d.created_at, j.id AS own_job, j.state AS job, "
    "a.id AS run, a.state AS run_state, COALESCE(a.started_at, a.created_at) AS started, a.started_at, "
    "a.finished_at, a.writes AS run_writes, rj.id AS run_job, rj.state AS run_job_state, "
    "rj.attempt_id AS run_job_attempt, wm.seq AS message_seq, wm.conversation_id AS message_thread"
)
WAKE_JOINS = (
    "LEFT JOIN jobs j ON j.message_id=COALESCE(d.carrier_id, d.message_id) AND 'bot:'||j.bot_id=d.recipient "
    "LEFT JOIN attempts a ON a.id=COALESCE(j.attempt_id, "
    "(SELECT i.attempt_id FROM attempt_inputs i WHERE i.message_id=d.message_id)) AND 'bot:'||a.bot_id=d.recipient "
    "LEFT JOIN jobs rj ON rj.id=a.job_id LEFT JOIN messages wm ON wm.id=d.message_id"
)
WAKE_SQL = (
    f"SELECT {WAKE_COLUMNS}, d.mode, d.cause FROM message_deliveries d {WAKE_JOINS} "
    "WHERE d.id IN (SELECT value FROM json_each(?))"
)
# Each post in root ?1 after seq ?2 by the run's own bot that answers for one of the runs ?3: its reply or a tool post
# it made. The run a run-token post names is its own (`by_run`, which the server stamps), whatever `turn_id` its caller
# wrote; another bot's post naming the run is not its answer. Read from the partial index messages_reply_run (its
# expression and terms word for word), from the runs, never from the chat's history.
_RUN_REF = "COALESCE(json_extract(m.refs,'$.by_run'), json_extract(m.refs,'$.turn_id'))"
REPLIES_SQL = (
    "SELECT p.value AS run, m.id, m.seq FROM json_each(?3) p CROSS JOIN messages m INDEXED BY messages_reply_run "
    f"ON {_RUN_REF}=p.value WHERE m.sender_id LIKE 'bot:%' AND m.deleted_at IS NULL AND {_RUN_REF} IS NOT NULL "
    "AND m.seq>?2 AND m.conversation_id IN (SELECT id FROM conversations WHERE id=?1 OR root_id=?1) "
    "AND m.sender_id=(SELECT 'bot:'||bot_id FROM attempts WHERE id=p.value)"
)


def newest(c: Any, root_id: str) -> dict[str, str]:
    """{bot actor: the id of its newest wake by a person in this root, a dropped one aside}."""
    return {bot: wake for bot, wake in c.execute(NEWEST_SQL, (root_id,)) if wake}


def stopped_newest(c: Any, root_id: str) -> tuple[dict[str, str], dict[str, str]]:
    """(`newest` of the root, the part of it whose run stopped (`stopped_run`)): two statements, however many bots."""
    found, wakes = stopped_wakes(c, root_id)
    return found, {w["recipient"]: w["wake_id"] for w in wakes}


def stopped_wakes(c: Any, root_id: str) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """(`newest` of the root, the WAKE_SQL rows of those wakes whose run stopped)."""
    found = newest(c, root_id)
    rows: list[Any] = c.execute(WAKE_SQL, (json.dumps(sorted(found.values())),)).fetchall() if found else []
    return found, [w for w in (dict(r) for r in rows) if stopped_run(w)]


def stopped_run(wake: dict[str, Any]) -> bool:
    """Whether the wake's run ended without completing and that run's own job still stands stopped on it."""
    return bool(
        wake.get("run")
        and wake.get("finished_at")
        and wake.get("run_state") not in RUNNING
        and wake.get("run_state") != "completed"
        and wake.get("run_job_state") in STOPPED_JOBS
        and wake.get("run_job_attempt") == wake["run"]
    )


def answered(c: Any, wake: dict[str, Any]) -> bool:
    """Whether the wake's run posted in its root after it, whoever may read the post."""
    found = c.execute(REPLIES_SQL, (wake["root_id"], wake.get("message_seq") or 0, json.dumps([wake["run"]])))
    return found.fetchone() is not None


def _task_of(c: Any, message_id: str) -> dict[str, Any] | None:
    from . import execution

    run: Any = execution
    message = H.message(c, message_id)
    if not message:
        return None
    task_id = run.work_task_id(message, H.conversation(c, message["conversation_id"]))
    return H.task(c, task_id) if task_id else None


def moved_on(
    c: Any,
    wake: dict[str, Any],
    newest_ids: dict[str, str] | None = None,
    *,
    ending: str | None = None,
    turn: str | None = None,
) -> str | None:
    """Why this stopped wake no longer stands (`not_stopped`, `superseded`, `answered`, `task_ended`), or None while it
    does. `newest_ids` is `newest` of its root when the caller read it already; a bot it does not name is read alone.
    It asks as of just before one event already written: `ending` (a task's id) leaves out that task's end, and `turn`
    (an attempt's id) that completed turn."""
    if wake.get("state") not in OPEN or not stopped_run(wake):
        return "not_stopped"
    found = (newest_ids or {}).get(wake["recipient"])
    if found is None:
        row = c.execute(NEWEST_ONE_SQL, (wake["root_id"], wake["recipient"])).fetchone()
        found = row[0] if row else None
    if found != wake["wake_id"]:
        return "superseded"  # a person's newer message to the bot here replaced it
    if answered(c, wake):
        return "answered"
    task = _task_of(c, wake["message_id"])
    if task and task.get("status") in ("done", "closed") and task["id"] != ending:
        return "task_ended"
    if (
        task
        and c.execute(
            "SELECT 1 FROM attempts WHERE task_id=? AND bot_id=? AND state='completed' AND started_at>? "
            "AND id IS NOT ? LIMIT 1",
            (task["id"], H.actor_id(wake["recipient"]), wake["finished_at"], turn),
        ).fetchone()
    ):
        return "superseded"  # a later turn of the bot on the task completed (execution_review._covered)
    return None


def replay_safe(c: Any, wake: dict[str, Any]) -> bool:
    """Whether running the stopped run's job again repeats nothing: it wrote nothing to Tico (`attempts.writes`), and it
    never started (no event at all) or the rule auto_reconcile resumes by finds it safe (retry_facts: its host reports
    its tools, it called none that can change things, used no OK, and no fallback's unknown work)."""
    if wake.get("run_writes"):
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


def held(c: Any, bot_id: str) -> tuple[str, str] | None:
    """(code, words) when the bot may take no new work now (paused, quarantined, draining, out of budget), else None.
    It reads and writes nothing else (usage_limits.state, not `blocked`, which logs). A Retry refused for one of these
    claims nothing."""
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
    if limits.state(c, bot_id)["blocked"]:
        return "out_of_budget", "This agent is out of budget: retry once its budget allows"
    return None


def refusal(c: Any, wake: dict[str, Any]) -> tuple[str, str] | None:
    """(code, words) when a Retry of this standing stopped wake is refused, else None: the one check the status row's
    `retryable` and the route both make."""
    if not wake.get("own_job") or wake["own_job"] != wake.get("run_job"):
        return "not_retryable", "This message went into a run started elsewhere: ask again here"
    if wake.get("run_job_state") not in RETRYABLE_JOBS:
        return "not_retryable", "This run may have done something outside Tico: it waits for its recovery review"
    if c.execute(
        "SELECT 1 FROM job_recovery WHERE job_id=? AND attempt_id=? AND decision='dismiss'",
        (wake["run_job"], wake["run"]),
    ).fetchone():
        return "dismissed", "Its recovery review dismissed this run"
    if not replay_safe(c, wake):
        return "not_retryable", "This run may have done something outside Tico: it waits for its recovery review"
    return held(c, H.actor_id(wake["recipient"]))


def may_wake(c: Any, v: Any, thread: Any, actor: str) -> bool:
    """Whether viewer `v`, a person, may wake `actor` by a message in `thread` (the wake's own thread, so an archived
    sub-thread refuses whatever its root allows): they may post there, the bot is in its audience, and their @mention
    of it would wake it (thread_record._writable: Write on it), the one gate both use."""
    from . import thread_record, threads

    who = getattr(v, "who", v)
    if not H.is_human(getattr(who, "actor", "")) or getattr(who, "support", "") or getattr(who, "view", ""):
        return False
    if thread is None or not threads.can_post(c, v, thread) or not threads.audience_has(c, thread, actor):
        return False
    return bool(thread_record._writable(c, who.actor, [(actor, "mention")]))


def authorized(c: Any, auth: Any, who: Any, wake_id: str) -> dict[str, Any]:
    """The wake, when the caller reads its message and may wake its bot in its thread: 404 for a wake they cannot read,
    403 when they may not wake the bot there. The route makes it before an Idempotency-Key's saved answer is read."""
    from . import threads

    v = threads.viewer(auth, who)
    row = c.execute(WAKE_SQL, (json.dumps([wake_id]),)).fetchone()
    wake = dict(row) if row else None
    if not wake or not str(wake["recipient"]).startswith("bot:") or wake["cause"] != "human" or not wake["root_id"]:
        raise Problem("not_found", "Wake not found", 404)
    message = H.message(c, wake["message_id"])
    if not message or not threads.message_readable(c, v, message):
        raise Problem("not_found", "Wake not found", 404)
    if not may_wake(c, v, threads.thread_row(c, message["conversation_id"]), wake["recipient"]):
        raise Problem("forbidden", NOT_YOURS, 403)
    return wake


def _saved(c: Any, retry_id: str, wake_id: str) -> dict[str, Any] | None:
    row = c.execute("SELECT outcome FROM wake_retries WHERE attempt_id=? AND wake_id=?", (retry_id, wake_id)).fetchone()
    return {**json.loads(row[0]), "replayed": True} if row else None


_MOVED = {
    "superseded": ("superseded", "A newer message or a later turn has replaced this one"),
    "answered": ("answered", "Its run already replied"),
    # not `task_*`: that prefix is the task engine's flat refusal (app.py)
    "task_ended": ("ended", "Its task has ended"),
}


def retry(c: Any, auth: Any, who: Any, wake_id: str, retry_id: str) -> dict[str, Any]:
    """Queue the stopped run's job again, once: the claim described above, in the caller's write transaction."""
    wake = authorized(c, auth, who, wake_id)
    saved = _saved(c, retry_id, wake_id)
    if saved:
        return saved
    if wake["run"] != retry_id:
        raise Problem("moved_on", "This wake has moved on since that run stopped. Refresh to see it.", 409)
    why = moved_on(c, wake)
    if why:
        code, words = _MOVED.get(why, ("not_stopped", "This run is not stopped any more. Refresh to see it."))
        raise Problem(code, words, 409)
    refused = refusal(c, wake)
    if refused:
        raise Problem(refused[0], refused[1], 409)
    bot_id = H.actor_id(wake["recipient"])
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
        WakeRetried,
        parameters={"wake_id": "The stopped status row's `wake_id`"},
        responses={
            "404": error("Wake not found, or its message is not yours to read"),
            "403": error("Only a person who may wake this agent in this chat"),
            "409": error(
                "The wake moved on (retried, superseded, answered, task ended), went into a run started elsewhere, may have done something outside Tico, was dismissed by its recovery review, or its agent is paused, quarantined or out of budget"
            ),
        },
    ),
)
def retry_wake(request: Request, wake_id: str, body: WakeRetry, deps: Injected) -> dict[str, Any]:
    """Queue a stopped wake's job again, once (the claim in this module's docstring)."""
    auth: Any = deps.auth
    who = request.state.identity

    def check(c: Any) -> None:
        # Made before a reused Idempotency-Key's saved answer is read: that answer never outlives the right to retry.
        authorized(c, auth, who, wake_id)

    def run(c: Any) -> dict[str, Any]:
        return retry(c, auth, who, wake_id, body.retry_id)

    return deps.mutate(request, body, run, check=check)
