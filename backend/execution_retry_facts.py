# pyright: strict
"""What a run did and why it stopped: its stop status, the cuts by updates, harness deaths and run limits, the
tools it used outside the hub, the retry facts the sweep and completion read, and what a finished turn wrote.
execution.py re-exports every name here, and the code reaches execution's own helpers through `_E()` at call time,
so a test that patches `execution.<name>` still reaches it.
"""

import json
import re
from typing import Any, cast


# What execution re-exports: the private ones too, which execution itself and its callers use.
__all__ = [
    "oks_used",
    "positive_effect",
    "only_a_notice",
    "stopper",
    "settle_status",
    "LAST_STOP",
    "STOP_ATTEMPT_SQL",
    "STOP_JOB_SQL",
    "HELD_SQL",
    "HELD_RUN_SQL",
    "HELD_ATTEMPT_SQL",
    "NOT_STARTED",
    "last_stop",
    "reports_tools",
    "OUTSIDE_ACTIONS",
    "OUTSIDE_TOOLS",
    "OUTSIDE_LABELS",
    "LEGACY_OUTSIDE_PROGRAMS",
    "restart_reported",
    "UPDATE_MARGIN_S",
    "UPDATE_CUT",
    "UPDATE_RESUMES",
    "UPDATE_STALE_S",
    "HELD_REVIEW_HOURS",
    "flag_cut",
    "cut_by_update",
    "restart_cause",
    "run_limit_minutes",
    "harness_died",
    "harness_deaths",
    "run_limit_cuts",
    "outside_actions",
    "retry_facts",
    "READ_ONLY_TOOLS",
    "SHELL_CALLS",
    "read_only_shells",
    "recorded_tools",
    "hop_failed",
    "RUNNER_NOTICE",
    "split_runner_notices",
    "clear_stop_status",
    "failed_starts",
    "YIELD_EVENT_SQL",
    "EXCUSED_YIELD_SQL",
    "NOT_EXCUSED_SQL",
    "planned_yield_available",
    "retry_attempts",
    "reported_planned_drain",
    "computer_missed",
    "wait_unstarted",
    "quiet_recheck",
    "waiting_recheck",
    "turn_wrote",
    "check_unanswered",
    "told_only",
]


def _E() -> Any:
    from . import execution

    return cast(Any, execution)


def oks_used(c: Any, bot: Any, since: Any, until: Any = None) -> Any:
    """The OKs a person gave that this bot used (backend/task_asks.py `use`) between `since` and `until` (now): their
    subjects, such as "email_send:<id>". A run that used one acted outside the company: running it again would act
    again. None before the OK table exists (backend/task_asks.py makes it)."""
    E = _E()
    if not E.H._has_table(c, "ok_grants"):
        return []
    return [
        row[0]
        for row in c.execute(
            "SELECT subject FROM ok_grants WHERE used_by_id=? AND used_at IS NOT NULL AND used_at>=? AND used_at<=?",
            (bot, since, until or E.H.now()),
        )
    ]


def positive_effect(c: Any, aid: Any, body: Any):
    """Evidence the turn did real work even when its event stream looks empty (sparse host telemetry).

    Stream-kind silence alone used to requeue such a run as `attempt.no_effect_retry` despite recorded hub writes,
    usage, partial text, pushes or used OKs. Those mean a blind retry is unsafe; hold for review instead.
    """
    E = _E()
    if (getattr(body, "text", None) or "").strip():
        return True
    if getattr(body, "pushes", None):
        return True
    # Output only: input tokens prove the prompt was sent, which a provider bills before erroring too.
    if getattr(body, "tokens_out", None):
        return True
    usage = getattr(body, "usage", None)
    if usage is not None:
        parts = [usage, *list(getattr(usage, "segments", None) or cast("list[Any]", []))]
        if any(getattr(part, "output_tokens", 0) for part in parts):
            return True
    if c.execute("SELECT 1 FROM attempts WHERE id=? AND coalesce(writes,0)>0", (aid,)).fetchone():
        return True
    row = c.execute("SELECT bot_id,coalesce(started_at,created_at) began FROM attempts WHERE id=?", (aid,)).fetchone()
    return bool(row and E.oks_used(c, "bot:" + row["bot_id"], row["began"]))


def only_a_notice(c: Any, aid: Any, row: Any, body: Any):
    """Whether a stopped turn did nothing but report why it stopped, so nothing of it needs its session continued.
    Claude Code writes a limit or a refused request as an assistant message of its own, the same line as the turn's
    error, so "a message came back" is no evidence of work. Missing token counts are never proof here (a host may not
    report them). The proof is what the host promised and streamed: it reports every tool call and none came, no text
    streamed, each message is word for word a line the turn ended on, and no write, push, output or used OK shows.
    An older runner or a harness that makes no such promise never passes."""
    E = _E()
    stopped_on = {error.strip() for error in E.limit_errors(c, aid) if error.strip()}
    for event in c.execute("SELECT kind,payload FROM attempt_events WHERE attempt_id=? ORDER BY seq", (aid,)):
        payload = json.loads(event["payload"] or "{}") or cast("dict[Any, Any]", {})
        if event["kind"] == "tokens":
            usage = (
                cast("dict[Any, Any]", payload.get("usage"))
                if isinstance(payload.get("usage"), dict)
                else cast("dict[Any, Any]", {})
            )
            if payload.get("output") or usage.get("output"):
                return False
        elif event["kind"] == "message":
            if str(payload.get("text") or "").strip() not in stopped_on:
                return False
        elif event["kind"] not in E.SILENT_KINDS:
            return False
    text = E.split_runner_notices(body.text or "")[0].strip()
    if (
        (text and text not in stopped_on)
        or body.yielded
        or E.positive_effect(c, aid, body.model_copy(update={"text": ""}))
    ):
        return False
    job = c.execute("SELECT * FROM jobs WHERE id=?", (row["job_id"],)).fetchone()
    facts = E.retry_facts(c, job, row["started_at"], E.H.now())
    return bool(facts["reported"] and not facts["calls"] and not facts["consumed"] and not facts["fallback_unknown"])


def stopper(c: Any, person: Any):
    """The name of the person who pressed Stop, as the "Stopped by" line shows it."""
    E = _E()
    return (E.H.human(c, E.H.actor_id(person)) or cast("dict[Any, Any]", {})).get("name") or E.H.actor_id(person)


def settle_status(c: Any, bot: Any, state: Any, focus: Any, claimed: Any = None, task_id: Any = None, stop: Any = None):
    """The status a finished or lapsed turn leaves its bot in. While another of its turns is still out,
    the bot is still at work, so an idle or crashed turn does not mark the whole bot idle or crashed;
    the held run keeps its own item in Health. A usage limit is the subscription's, so one lane's limit
    holds for the whole bot until its cooldown passes, even when a previously claimed turn starts or
    restores its lease afterwards. A turn claimed after it (a person's message, Try now) that settles
    shows the limit has lifted. `claimed` is when the turn was leased, None when unknown. `stop` is the run that
    ended without finishing, which the status line then explains (`last_stop`); any other settled status forgets it."""
    E = _E()
    if state in ("idle", "crashed", "running"):
        status = E.H.status(c, bot) or cast("dict[Any, Any]", {})
        if (
            status.get("state") == "limited"
            and status.get("changed_at")
            and E.limit_until(c, bot, status["changed_at"]) > E.H.now()
            and (state == "running" or claimed is None or claimed < status["changed_at"])
        ):
            return
    if state in ("idle", "crashed"):
        if c.execute(
            "SELECT 1 FROM attempts WHERE bot_id=? AND state IN ('leased','running') LIMIT 1", (bot,)
        ).fetchone():
            # No count and no task: the other turns may be on private tasks this status's readers cannot see.
            E.H.status_set(c, E.H.TICO_ACTOR, bot, state="running", focus="Working on other tasks", task_id="")
            return
    if stop:
        from .repositories import save_metadata  # pyright: ignore[reportUnknownVariableType] - untyped module

        cast(Any, save_metadata)(c, E.LAST_STOP + bot, {"attempt_id": stop, "at": E.H.now()})
    else:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (E.LAST_STOP + bot,))
    E.H.status_set(
        c, E.H.TICO_ACTOR, bot, state=state, focus=focus, **({"task_id": task_id} if task_id is not None else {})
    )


# The run a bot's status line explains (last_stop) until the bot's next run settles.
LAST_STOP = "last-stop:"


# What last_stop reads of that run, its job and a crashed bot's held run; events.prime_status_lines reads them for
# many bots at once.
STOP_ATTEMPT_SQL = "SELECT id,job_id,state,started_at,finished_at,final_text,stop_requested_at FROM attempts WHERE id=?"


STOP_JOB_SQL = "SELECT state FROM jobs WHERE id=?"


# Of jobs held at the same instant the last written wins (rowid), so the batched read picks the same one.
HELD_SQL = (
    "SELECT id,attempt_id FROM jobs WHERE bot_id=? AND state='uncertain' ORDER BY created_at DESC,rowid DESC LIMIT 1"
)


HELD_RUN_SQL = (
    "SELECT id,attempt_id FROM jobs WHERE bot_id=? AND state='uncertain' AND attempt_id=? "
    "ORDER BY created_at DESC,rowid DESC LIMIT 1"
)


HELD_ATTEMPT_SQL = "SELECT state,started_at,finished_at FROM attempts WHERE id=?"


NOT_STARTED = "Last run didn't start in time. Nothing was lost; nothing is needed."


def last_stop(c: Any, bot: Any, status: Any):
    """Why a bot's last run ended without finishing, for its page header: one plain line, whether a person must act
    (`needs_person`, shown red) or not (`soft`, shown grey), the one action that exists (`review`: retry or dismiss a
    run that stopped partway) and the reason in plain words. None when its last run finished, or when the run that
    did not start is no longer waiting (its work was covered elsewhere, or it was withdrawn): nothing to say."""
    E = _E()
    state = (status or cast("dict[Any, Any]", {})).get("state")
    if state not in ("idle", "crashed"):
        return None
    from .repositories import metadata  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .read_cache import one

    mark = cast(Any, metadata)(c, E.LAST_STOP + bot)
    attempt = cast(Any, one)(c, E.STOP_ATTEMPT_SQL, (mark["attempt_id"],)) if mark.get("attempt_id") else None
    at = (attempt["finished_at"] if attempt else None) or status.get("changed_at")
    # An older held task must not replace the run that produced the current status.
    held = (
        (
            cast(Any, one)(c, E.HELD_RUN_SQL, (bot, mark["attempt_id"]))
            if mark.get("attempt_id")
            else cast(Any, one)(c, E.HELD_SQL, (bot,))
        )
        if state == "crashed"
        else None
    )
    if held:
        run = cast(Any, one)(c, E.HELD_ATTEMPT_SQL, (held["attempt_id"],)) if held["attempt_id"] else None
        unstarted = run is not None and not run["started_at"]
        focus = (status.get("focus") or "").rstrip(".")
        reason = (
            "Its computer refused the run before it started."
            if unstarted
            else "Its computer stopped answering while the run was going, so the run's lease ran out."
            if run and run["state"] == "expired"
            else "The run ended with an error before it finished."
            if run and run["state"] == "failed"
            else "The run was interrupted before it finished."
        )
        if focus:
            reason += " " + focus + "."
        reason += (
            " Nothing ran. Review the saved run after fixing the cause."
            if unstarted
            else " Tico kept it rather than run it again, in case it had already changed something."
        )
        return {
            "kind": "never_started" if unstarted else "stopped",
            "tone": "alert",
            "needs_person": True,
            "action": "review",
            "at": (run["finished_at"] if run else None) or at,
            "attempt_id": held["attempt_id"],
            "reason": reason,
            "text": (
                "Last run never started. Check the reason, then retry it or dismiss it."
                if unstarted
                else "Last run stopped partway. Retry it or dismiss it."
            ),
        }
    if attempt and not attempt["started_at"] and attempt["state"] == "failed":
        said = str(attempt["final_text"] or "")
        if said.endswith(E.RD.OLD_HAS_IT):  # saved before the rename: read under the current name
            said = said[: -len(E.RD.OLD_HAS_IT)] + E.RD.AGENT_OPS_HAS_IT
        if said.endswith(E.RD.AGENT_OPS_HAS_IT):
            # Handed back for the same reason RD.SAME times, or taken and dropped in silence that many times
            # in a row: Agent Ops has it, so it is no person's to fix.
            return {
                "kind": "never_started",
                "tone": "soft",
                "needs_person": False,
                "action": None,
                "at": at,
                "attempt_id": attempt["id"],
                "reason": (
                    f"Its computer took this run {E.RD.SAME} times and never started it."
                    if E.RD.LAPSED_WHY in str(attempt["final_text"])
                    else f"Its computer took this run {E.PRE_START_TRIES} times and never started it."
                    if E.RD.MISSED_WHY in str(attempt["final_text"])
                    else f"Its computer handed this run back {E.RD.SAME} times for the same reason."
                ),
                "text": said,
            }
        # RD.SAME silent lapses in a row (LAPSED_WHY in its text), or PRE_START_TRIES missed starts: the
        # text names the computer and what to do about it (expire()).
        tries = E.RD.SAME if E.RD.LAPSED_WHY in str(attempt["final_text"]) else E.PRE_START_TRIES
        return {
            "kind": "never_started",
            "tone": "alert",
            "needs_person": True,
            "action": None,
            "at": at,
            "attempt_id": attempt["id"],
            "reason": f"Its computer took this run {tries} times and never started it.",
            "text": (attempt["final_text"] or "Last run couldn't start on its computer").rstrip(".") + ".",
        }
    if attempt and not attempt["started_at"] and attempt["state"] == "expired":
        job = cast(Any, one)(c, E.STOP_JOB_SQL, (attempt["job_id"],))
        if not job or job["state"] != "queued":  # taken again, or no longer waiting: nothing to explain
            return None
        returned = (attempt["final_text"] or "").startswith(E.HANDED_BACK)
        if attempt["stop_requested_at"]:
            return {
                "kind": "not_started",
                "tone": "soft",
                "needs_person": False,
                "action": None,
                "at": at,
                "attempt_id": attempt["id"],
                "text": "Last run was stopped before it started. Nothing ran.",
                "reason": "It was stopped before its computer started it, so nothing ran.",
            }
        return {
            "kind": "not_started",
            "tone": "soft",
            "needs_person": False,
            "action": None,
            "at": at,
            "attempt_id": attempt["id"],
            "text": E.NOT_STARTED,
            "reason": (
                f"{attempt['final_text']} "
                if returned
                else "Its computer took the run but didn't start it before its lease ran out. "
            )
            + "It is back in the queue and runs again shortly.",
        }
    if state == "crashed":
        focus = (status.get("focus") or "").rstrip(".")
        return {
            "kind": "stopped",
            "tone": "alert",
            "needs_person": True,
            "action": None,
            "at": at,
            "attempt_id": attempt["id"] if attempt else None,
            "reason": (focus + ".") if focus else "",
            "text": "Last run stopped"
            + (f": {focus}." if focus else ".")
            + " Ask a person who manages this bot to check its Computer before sending a new message.",
        }
    return None


def reports_tools(c: Any, attempt_id: Any, config: Any):
    """True when an attempt's silence about tools proves it called none: its harness always reports tool calls,
    or the run itself said it does (a `status` event with `tool_events`, sent by Claude and Codex runners that
    report each call; an older runner of the same harness does not, and its silence proves nothing). The latest
    such event counts, ahead of the harness: a turn that falls back to another host sends `tool_events: false`
    when it hops."""
    E = _E()
    row = c.execute(
        "SELECT json_extract(payload,'$.tool_events') AS said FROM attempt_events "
        "WHERE attempt_id=? AND kind='status' AND json_extract(payload,'$.tool_events') IS NOT NULL "
        "ORDER BY seq DESC LIMIT 1",
        (attempt_id,),
    ).fetchone()
    if row:
        return bool(row['said'])
    return E.reports_tool_calls(config, config.get('runtime'))


# Match operations Tico can name, rather than treating every shell or file edit as an outside action.
OUTSIDE_ACTIONS = tuple(
    (label, re.compile(pattern, re.I))
    for label, pattern in (
        ('merge pull request', r"\bgh\s+pr\s+merge\b"),
        ('merge pull request', r"\bgh\s+api\b[^\n]*\bmerg(e|ed|ing)\b"),
        ('publish release', r"\bgh\s+release\s+create\b"),
        ('publish package', r"\bnpm\s+publish\b"),
        ('publish package', r"\bcargo\s+publish\b"),
        ('publish package', r"\btwine\s+upload\b"),
        ('publish package', r"\bdocker\s+(?:image\s+)?push\b"),
        # `tico` is the teamwork CLI; `hub` is its old name, read for good.
        ('publish release', r"\b(?:hub|tico)\s+release\s+now\b"),
        ('send support report', r"\b(?:hub|tico)\s+support\s+send\b"),
        ('consume approval', r"\b(?:(?:hub|tico)\s+)?approval\s+consume\b"),
        ('send email', r"\b(?:(?:hub|tico)\s+)?(?:mail|email)\s+send\b"),
        ('send email', r"\bsendmail\b"),
        ('send webhook', r"\b(?:(?:hub|tico)\s+)?webhook\s+send\b"),
        ('make payment', r"\bstripe\s+(?:payments|payment_intents)\s+(?:create|confirm)\b"),
    )
)


# Runner tool names that name the same operations, including the hub MCP tools with their runner prefix
# (`mcp__tico__tico_webhook_send` arrives here as `tico_webhook_send`). Internal hub writes (tasks, messages,
# comments) stay out on purpose: they are reversible teamwork, not outside effects.
OUTSIDE_TOOLS = {
    'send_email': 'send email',
    'send_mail': 'send email',
    'merge_pull_request': 'merge pull request',
    'publish_release': 'publish release',
    'make_payment': 'make payment',
    'tico_release_now': 'publish release',
    'tico_webhook_send': 'send webhook',
    'tico_webhook_retry': 'send webhook',
    'tico_webhook_recover': 'send webhook',
    'tico_support_send': 'send support report',
}


OUTSIDE_LABELS = frozenset(label for label, _ in OUTSIDE_ACTIONS) | frozenset(OUTSIDE_TOOLS.values())


# Older computers stored only the program. Do not mistake absent arguments for a harmless invocation.
LEGACY_OUTSIDE_PROGRAMS = {
    'gh': 'possible pull request merge or release (older computer omitted command details)',
    'npm': 'possible package publish (older computer omitted command details)',
    'cargo': 'possible package publish (older computer omitted command details)',
    'twine': 'possible package publish (older computer omitted command details)',
    'docker': 'possible image publish (older computer omitted command details)',
    'hub': 'possible approval, publish or send (older computer omitted command details)',
    'tico': 'possible approval, publish or send (older computer omitted command details)',
    'stripe': 'possible payment (older computer omitted command details)',
    'sendmail': 'send email',
}


def restart_reported(c: Any, attempt_id: Any):
    """Only the computer's own report that it stopped the turn relaxes generic tool uncertainty; a lost lease does not.
    A restart is its completion text (RESTART_TEXT). A clean stop is only its saved diagnostic (`clean_stop_reported`):
    the completion text is the model's reply, so it never counts; the diagnostic still counts when the completion never
    reached the hub."""
    E = _E()
    row = c.execute("SELECT state,result FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if not row or row['state'] not in ('interrupted', 'expired'):
        return False
    result = json.loads(row['result'] or '{}')
    if result.get('outcome') == 'interrupted' and result.get('text') == E.RESTART_TEXT:
        return True
    return E.clean_stop_reported(c, attempt_id) is not None


# Tico's update, or any restart of the hub, cuts the runs live then, mostly with no report from their computer, so each
# lapses. Updates must not wait for runs, so each such run is flagged at the cut (`flag_cut`): when an update starts,
# and when the hub starts for the runs its last process still held. A flagged run that ends without an answer within
# the lease plus UPDATE_MARGIN_S of the hub coming back (the update's snapshot, image switch and health check take
# minutes, docs/updates.md) was cut, and resumes on the next sweep with no Needs you (auto_reconcile). A run the flags
# miss (one begun just after the update, before the updater restarted its runner) is judged by the same window.
UPDATE_MARGIN_S = 15 * 60


UPDATE_CUT = 'attempt.update_cut'


UPDATE_RESUMES = 3  # update cuts one request resumes from; the next one ends it quietly


UPDATE_STALE_S = 24 * 3600  # an older cut is dismissed, not resumed: its work is stale by now


# A held run (one that may have acted, so it waits for review) that nobody reviews this long after its attempt ended is
# resumed once on its own (`_held_choice`); if that try is held and unreviewed the same long, it ends quietly. A hold never
# waits forever: the queued work fenced behind it waits too (unfenced_sql).
HELD_REVIEW_HOURS = 4


def flag_cut(c: Any, cause: Any, update: Any = None):
    """Flag every live run (leased or running) as cut by `cause`: 'update' as Tico's update starts (`update` its
    target), 'restart' as the hub starts on the runs its last process held. How many it flagged now. A run has one flag
    per cause, so a hub that starts again while the run is still live (its computer carried on) writes nothing new."""
    E = _E()
    live = c.execute("SELECT id,bot_id,job_id,created_at FROM attempts WHERE state IN ('leased','running')").fetchall()
    if not live:
        return 0
    # A run's flags come after its creation, so the read starts at the oldest live run (events_ts), not the table's start.
    flagged = {
        target
        for target, detail in c.execute(
            "SELECT target,detail FROM events WHERE action=? AND created_at>=?",
            (E.UPDATE_CUT, min(row['created_at'] for row in live)),
        )
        if (json.loads(detail or '{}') or cast("dict[Any, Any]", {})).get('cause') == cause
    }
    fresh = [row for row in live if row['id'] not in flagged]
    for row in fresh:
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            E.UPDATE_CUT,
            row['id'],
            {'bot': row['bot_id'], 'job_id': row['job_id'], 'cause': cause, **({'update': update} if update else {})},
        )
    return len(fresh)


def cut_by_update(c: Any, attempt_id: Any):
    """How Tico's update or a hub restart cut this run, {'cause': 'update' or 'restart', 'at': when}, else None. Only a
    lapsed or interrupted run counts: never one that reported its own end, a Stop (a person's or a quarantine's) or a
    usage limit, which keep their own rules. The updater restarts the runners after it reports its finish, so an
    unflagged run that began just after the update counts too. A flag counts only for a run already started when it
    was written: a lease claimed before the cut and started after it ran on the new hub, so its lapse is an ordinary
    one."""
    E = _E()
    row = (
        c.execute(
            "SELECT state,started_at,finished_at,stop_requested_at,result FROM attempts WHERE id=?", (attempt_id,)
        ).fetchone()
        if attempt_id
        else None
    )
    if (
        not row
        or row['state'] not in ('interrupted', 'expired')
        or not row['started_at']
        or not row['finished_at']
        or row['stop_requested_at']
    ):
        return None
    result = json.loads(row['result'] or '{}') or cast("dict[Any, Any]", {})
    if result.get('limited') or result.get('limit_source'):
        return None
    window = E.Settings.lease_seconds + E.UPDATE_MARGIN_S
    flagged = c.execute(
        "SELECT created_at,detail FROM events WHERE action=? AND target=? ORDER BY created_at",
        (E.UPDATE_CUT, attempt_id),
    ).fetchall()
    flags = [f for f in flagged if row['started_at'] <= f['created_at']]
    if flagged and not flags:
        return None
    if flags:
        # The hub is back at its start (the last flag) or once the update finished, whichever is later.
        ended = c.execute(
            "SELECT created_at FROM events WHERE action='system.update.finished' AND created_at>=? ORDER BY created_at LIMIT 1",
            (flags[-1]['created_at'],),
        ).fetchone()
        base = ended['created_at'] if ended and ended['created_at'] <= row['finished_at'] else flags[-1]['created_at']
        if row['finished_at'] <= E.H.shift(base, seconds=window):
            update = any(
                (json.loads(f['detail'] or '{}') or cast("dict[Any, Any]", {})).get('cause') == 'update' for f in flags
            )
            return {'cause': 'update' if update else 'restart', 'at': flags[0]['created_at']}
    began = c.execute(
        "SELECT created_at FROM events WHERE action='system.update.started' AND created_at<=? ORDER BY created_at DESC LIMIT 1",
        (row['finished_at'],),
    ).fetchone()
    if not began:
        return None
    ended = c.execute(
        "SELECT created_at FROM events WHERE action='system.update.finished' AND created_at>=? ORDER BY created_at LIMIT 1",
        (began['created_at'],),
    ).fetchone()
    base = ended['created_at'] if ended and ended['created_at'] <= row['finished_at'] else began['created_at']
    return (
        {'cause': 'update', 'at': row['finished_at']} if row['finished_at'] <= E.H.shift(base, seconds=window) else None
    )


def restart_cause(facts: Any):
    """How a review card names the restart that ended a run: Tico's own update, or the computer's report of one."""
    return "The computer reported a restart" + (" during Tico's update" if facts['update'] else "")


def run_limit_minutes(c: Any, attempt_id: Any):
    """Recognize the runner's terminal run-budget cut, never a provider quota or Gateway limit."""
    E = _E()
    row = c.execute("SELECT state,stop_requested_at,result FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if not row or row['state'] != 'interrupted' or row['stop_requested_at']:
        return None
    result = json.loads(row['result'] or '{}')
    if result.get('outcome') != 'interrupted' or E.restart_reported(c, attempt_id):
        return None
    # Recovery reads the terminal report, never the display reason: a pause may explain the run without making
    # its outside actions safe to repeat. As in diagnostics, the newest terminal cause wins over earlier failures.
    events = c.execute(
        "SELECT payload FROM attempt_events WHERE attempt_id=? "
        "AND kind IN ('error','diagnostic') ORDER BY seq DESC LIMIT 50",
        (attempt_id,),
    )
    for event in events:
        cause = json.loads(event['payload']).get('end_reason')
        if cause:
            match = re.fullmatch(r'Timeout: max_run_minutes \(([0-9]+(?:\.[0-9]+)?) minutes\)', str(cause))
            return match[1] if match and float(match[1]) > 0 else None
    return None


def harness_died(c: Any, attempt_id: Any):
    """How the run's harness process ended under it ('Process exited (exit code 0)', killed, crashed or out of memory),
    as its computer reported (a `process_exit` event, runner-rs execute.rs), else None. Never a Stop, a restart or clean
    stop of the computer, or a time limit: those keep their own rules. As in diagnostics, the newest terminal cause wins."""
    E = _E()
    row = c.execute("SELECT state,stop_requested_at FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if not row or row['state'] not in ('interrupted', 'failed') or row['stop_requested_at']:
        return None
    if E.restart_reported(c, attempt_id):
        return None
    for event in c.execute(
        "SELECT payload FROM attempt_events WHERE attempt_id=? "
        "AND kind IN ('error','diagnostic') ORDER BY seq DESC LIMIT 50",
        (attempt_id,),
    ):
        p = json.loads(event['payload'])
        if p.get('end_reason'):
            return None
        if p.get('runner_error'):
            continue
        if p.get('process_exit') and isinstance(p.get('exit_code'), int):
            code = p['exit_code']
            if p.get('oom_killed') is True:
                return 'it ran out of memory'
            return f'its process stopped (signal {-code})' if code < 0 else f'its process exited (code {code})'
    return None


def harness_deaths(c: Any, job: Any):
    """Count consecutive started attempts of this job, including folded inputs, whose harness died, up to 2."""
    E = _E()
    deaths = 0
    for row in c.execute(
        "SELECT id FROM attempts WHERE started_at IS NOT NULL AND (job_id=? OR id IN "
        "(SELECT attempt_id FROM attempt_inputs WHERE message_id=?)) "
        "ORDER BY started_at DESC,created_at DESC,rowid DESC LIMIT 2",
        (job['id'], job['message_id']),
    ):
        if E.harness_died(c, row['id']) is None:
            break
        deaths += 1
    return deaths


def run_limit_cuts(c: Any, job: Any):
    """Count consecutive started attempts of this job, including folded inputs, up to the hold cap."""
    E = _E()
    cuts = 0
    rows = c.execute(
        "SELECT id FROM attempts WHERE started_at IS NOT NULL AND (job_id=? OR id IN "
        "(SELECT attempt_id FROM attempt_inputs WHERE message_id=?)) "
        "ORDER BY started_at DESC,created_at DESC,rowid DESC LIMIT 2",
        (job['id'], job['message_id']),
    )
    for row in rows:
        if E.run_limit_minutes(c, row['id']) is None:
            break
        cuts += 1
    return cuts


def tool_events(c: Any, attempt_id: Any, memo: Any = None) -> list[tuple[Any, Any]]:
    """(seq, decoded payload) of each tool event an attempt reported, in order: read and decoded once for every reader of
    a run's tool evidence (`recorded_tools`, `read_only_shells`, `outside_actions`). `memo` ({attempt_id: events}) keeps
    them for one pass under one transaction, so the deliveries folded into one attempt decode its events once."""
    if memo is not None and attempt_id in memo:
        return memo[attempt_id]
    events = [
        (row['seq'], json.loads(row['payload'] or '{}') or cast("dict[Any, Any]", {}))
        for row in c.execute(
            "SELECT seq,payload FROM attempt_events WHERE attempt_id=? AND kind='tool' ORDER BY seq", (attempt_id,)
        )
    ]
    if memo is not None:
        memo[attempt_id] = events
    return events


def outside_actions(c: Any, job: Any, started: Any, finished: Any, events: Any = None):
    E = _E()
    actions: set[Any] = set()
    # Tool output may mention a command without executing it. Prefer the invocation's start summary and
    # keep only operation labels: arguments and output must never enter widely visible hold reasons.
    evidence: dict[Any, Any] = {}
    for seq, call in tool_events(c, job['attempt_id']) if events is None else events:
        key = call.get('item_id') or f"seq:{seq}"
        first = evidence.get(key)
        is_start = call.get('status', call.get('state')) in ('started', 'running', 'in_progress')
        if first is None or is_start:
            evidence[key] = call
    for call in evidence.values():
        name = str(call.get('tool') or call.get('name') or '').split('__')[-1]
        if name in E.OUTSIDE_TOOLS:
            actions.add(E.OUTSIDE_TOOLS[name])
        labels = call.get('outside_actions')
        classified = isinstance(labels, list) and all(
            isinstance(label, str) and label in E.OUTSIDE_LABELS for label in cast("list[Any]", labels)
        )
        if classified:
            # Only canonical labels may reach review reasons; never trust arbitrary event text as a label.
            actions.update(cast("list[Any]", labels))
        summary = str(call.get('summary') or '')
        if not classified and name in ('Bash', 'bash', 'shell', 'exec_command'):
            program = summary.strip().rsplit('/', 1)[-1].lower()
            if program in E.LEGACY_OUTSIDE_PROGRAMS:
                actions.add(E.LEGACY_OUTSIDE_PROGRAMS[program])
        # Compatibility with older command-bearing events. Output never overrides invocation evidence.
        actions.update(label for label, pattern in E.OUTSIDE_ACTIONS if pattern.search(summary))
    return sorted(actions)


CREDIT_REFUSAL_SQL = (
    "CASE WHEN json_valid(a.result) THEN COALESCE(json_extract(a.result,'$.credit_refused_before_work'),0) ELSE 0 END"
)


def retry_facts(c: Any, job: Any, started: Any, finished: Any, memo: Any = None) -> Any:
    """What a held run did, judged once for both the sweep that retries a safe one by itself (`auto_reconcile`) and
    the review card that recommends a person's choice (`review_jobs`), so the two can never disagree: its recorded
    calls, the ones that can change things, the OKs it used, whether its host's silence proves anything, how
    many times it has started, and named outside actions that can hold a computer-reported restart. `memo`: a pass's
    decoded tool events by attempt (`tool_events`), shared by its deliveries of one attempt."""
    E = _E()
    config = E.BS.one(c, job['bot_id'])
    declared = json.loads(config[0]) if config else cast("dict[Any, Any]", {})
    events = tool_events(c, job['attempt_id'], memo)  # one read and decode for the three readers below
    calls = E.recorded_tools(c, job['attempt_id'], events)
    reads = E.READ_ONLY_TOOLS | (E.SHELL_CALLS if E.read_only_shells(c, job['attempt_id'], events) else frozenset())
    acted = sorted({call['tool'] for call in calls if call['tool'] not in reads})
    window = (started or job['created_at'], finished or E.H.now())
    # An OK the bot used while this run was going holds it: another lane's use in the same window holds it too, which
    # only asks a person more often, never less.
    used = E.oks_used(c, 'bot:' + job['bot_id'], *window)
    consumed = len(used)
    reported = E.reports_tools(c, job['attempt_id'], declared)
    # A message folded into another job's run counts that run as one of its own starts.
    # Credit refusals before work are never evidence that the same work stopped twice, nor is a turn an update paused.
    starts = c.execute(
        f"SELECT count(*) FROM attempts a WHERE a.started_at IS NOT NULL AND NOT ({CREDIT_REFUSAL_SQL}) "
        "AND NOT (a.state='interrupted' AND json_valid(a.result) AND coalesce(json_extract(a.result,'$.yielded'),0)) "
        "AND (a.job_id=? OR a.id IN "
        "(SELECT attempt_id FROM attempt_inputs WHERE message_id=?))",
        (job['id'], job['message_id']),
    ).fetchone()[0]
    timeout = E.run_limit_minutes(c, job['attempt_id'])
    # A run its own time limit cut was not cut by the update, whenever it ended.
    update = None if timeout else E.cut_by_update(c, job['attempt_id'])
    restart = E.restart_reported(c, job['attempt_id'])
    # Its harness process died under it (killed or crashed): not the bot's choice, so it resumes once (auto_reconcile).
    died = None if timeout or update else E.harness_died(c, job['attempt_id'])
    attempt = c.execute('SELECT state,thread_id,runner_id FROM attempts WHERE id=?', (job['attempt_id'],)).fetchone()
    # Only a negotiated strict continuation may bypass the legacy late-result grace. Unknown tools and
    # an already-final answer still need their original safety/settlement path.
    final = c.execute(
        "SELECT 1 FROM attempt_events WHERE attempt_id=? AND kind='message' "
        "AND json_extract(payload,'$.final')=1 LIMIT 1",
        (job['attempt_id'],),
    ).fetchone()
    lease_lost = bool(
        attempt
        and attempt['state'] == 'expired'
        and started
        and attempt['thread_id']
        and reported
        and not acted
        and not final
    )
    # Ordinary lease expiry holds on a recorded outside action too (any non-read call): its resume note must name it.
    outside = (
        E.outside_actions(c, job, started, finished, events)
        if restart or lease_lost or timeout or update or acted
        else cast("list[Any]", [])
    )
    result = c.execute("SELECT result FROM attempts WHERE id=?", (job['attempt_id'],)).fetchone()
    result = json.loads(result[0] or '{}') if result else cast("dict[Any, Any]", {})
    pending_source = result.get('source_pending') and not result.get('source_running')
    lease_lost = lease_lost and not pending_source
    source_bound = bool(
        result.get('source_running')
        and result.get('source_continuation')
        and result['source_continuation'].get('thread_id') == attempt['thread_id']
    )
    fallback_unknown = pending_source or (
        result.get('outcome') == 'interrupted'
        and result.get('primary_held')
        and result.get('fallback')
        and not result.get('source_pause')
        and not source_bound
    )
    return {
        'calls': calls,
        'acted': acted,
        'consumed': consumed,
        'reported': reported,
        'starts': starts,
        'restart': restart,
        'update': update,
        'lease_lost': lease_lost,
        'timeout': timeout,
        'limit_cuts': E.run_limit_cuts(c, job) if timeout else 0,
        'died': died,
        'deaths': E.harness_deaths(c, job) if died else 0,
        'outside': outside,
        'ok_kinds': sorted({str(subject).split(':', 1)[0] for subject in used}),
        # Explicit restart/time-limit policy holds only named irreversible effects or used OKs. A silent
        # host alone is not such an effect; the continuation must check prior work before proceeding.
        'fallback_unknown': bool(fallback_unknown),
        'safe': not fallback_unknown
        and not consumed
        and (not outside if restart or timeout or lease_lost else reported and not acted),
    }


# Tool calls that only read: a run that made nothing else repeats nothing when it runs again. Claude's and Codex's
# own names. A subagent's launch is listed because its own calls are reported and judged one by one. A shell command
# never counts, whatever its program: `cat` can be piped into anything. Only a lapsed lease with no hub write, no named
# outside action and the runner's word that each whole line only read lets a shell call through (read_only_shells).
READ_ONLY_TOOLS = frozenset(
    {
        "Read",
        "Grep",
        "Glob",
        "LS",
        "NotebookRead",
        "WebFetch",
        "WebSearch",
        "TodoWrite",
        "ToolSearch",
        "Agent",
        "Task",
        "web_search",
        "view_image",
        "spawnAgent",
        "subagent",
    }
)


# Shell tools, by Claude's and Codex's names.
SHELL_CALLS = frozenset({"Bash", "bash", "shell", "exec_command"})


def read_only_shells(c: Any, attempt_id: Any, events: Any = None):
    """Whether every shell call of a run whose lease lapsed only read, so the lost turn repeats nothing when it runs
    again. A lapsed lease is what a computer that dropped mid-reply looks like: a turn that had only run `tico needs-you
    show` and `tico task list` would otherwise sit held for review for hours while its person hears nothing. Only for a
    run with no hub write recorded (`writes`: every hub write counts there) and only for calls the runner scanned whole
    and found no named outside action in (`outside_actions`, runner-rs shell_outside_actions: a merge, publish, send or
    payment anywhere in the line) and judged read-only as a whole (`reads_only`, runner-rs shell_reads_only: every run of
    the line is setup, a reading program or a hub read, with no redirection to a file, expansion or heredoc). The
    summary is never judged: it names one program of a line that may hold more (`curl -X POST ... && tico task list`
    summarizes as `tico task list`). An older runner's call carries no `reads_only` and stays held. The resumed turn's
    note still says to check what already happened first."""
    E = _E()
    row = c.execute("SELECT state,coalesce(writes,0) AS writes FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if not row or row['state'] != 'expired' or row['writes']:
        return False
    evidence: dict[Any, Any] = {}
    for seq, call in tool_events(c, attempt_id) if events is None else events:
        if str(call.get('tool') or call.get('name') or '') not in E.SHELL_CALLS:
            continue
        key = call.get('item_id') or f"seq:{seq}"
        if key not in evidence or call.get('status', call.get('state')) in ('started', 'running', 'in_progress'):
            evidence[key] = call
    return bool(evidence) and all(
        call.get('outside_actions') == [] and call.get('reads_only') is True for call in evidence.values()
    )


def recorded_tools(c: Any, attempt_id: Any, events: Any = None):
    """Each tool call an attempt reported, in order, with its latest status: what a person reviewing the stopped
    run sees, and what decides whether it may run again on its own."""
    calls: dict[Any, Any] = {}
    for seq, p in tool_events(c, attempt_id) if events is None else events:
        key = p.get("item_id") or f"seq:{seq}"
        call = calls.setdefault(
            key,
            {
                "tool": str(p.get("tool") or p.get("name") or "tool"),
                "summary": "",
                "status": "",
                "nested": bool(p.get("parent_id")),
            },
        )
        call["summary"] = str(p.get("summary") or call["summary"])[:120]
        call["status"] = str(p.get("status") or p.get("state") or call["status"])
    return list(calls.values())


def hop_failed(c: Any, attempt_id: Any, result: Any, began: Any, ended: Any):
    """Whether a turn ended on a usage limit its fallback could not take over: the bot's own runtime hit its limit
    (`primary_limited`), the runner moved the turn to a fallback, and the fallback failed before it did anything
    (after the hop only errors, notes and status, and soon: Claude and Codex never report their tool calls, so
    silence counts only with speed, as for `silent`). Nothing ran on either, so it is the limit's to wait out, not a
    stopped run for a person: on Oct 21 27 of Reviewer 2's turns hopped to a fallback that could not start and each
    was held until a person dismissed it."""
    E = _E()
    field = E.login_holds.field
    if not (
        field(result, "primary_limited")
        and field(result, "fallback")
        and not field(result, "limited")
        and field(result, "outcome") == "failed"
        and field(result, "auth_rejected") is None
    ):
        return False
    window = (began, ended)
    began, ended = E.H.parse_ts(began), E.H.parse_ts(ended)
    if not began or not ended or (ended - began).total_seconds() > E.NO_EFFECT_WITHIN:
        return False
    # A harness that never reports its tool calls can still have used an OK a person gave: running the turn again
    # would repeat that action, so such a turn is a person's to review, as in auto_reconcile.
    bot = (c.execute("SELECT bot_id FROM attempts WHERE id=?", (attempt_id,)).fetchone() or [None])[0]
    if E.oks_used(c, "bot:" + str(bot), *window):
        return False
    hop, after = None, cast("set[Any]", set())
    for row in c.execute("SELECT seq,kind,payload FROM attempt_events WHERE attempt_id=? ORDER BY seq", (attempt_id,)):
        if hop is not None:
            after.add(row["kind"])
        elif row["kind"] == "diagnostic" and (
            (p := json.loads(row["payload"] or "{}") or cast("dict[Any, Any]", {})).get("fallback")
            or E.login_holds.HOP_RE.search(str(p.get("text") or ""))
        ):
            hop = row["seq"]
        elif row["kind"] == "tool":
            return False
    return hop is not None and after <= E.SILENT_KINDS


# The runner appends these after the bot's own words when it holds back a commit (runner-rs/src/execute.rs).
# They are the runner's, not the bot's, so chat shows them as a warning beside the reply.
RUNNER_NOTICE = re.compile(
    r"(not pushed: (?:a commit made this turn|an earlier commit) contains a secret"
    r"|not pushed: what a turn that was cut off committed is not checked for secrets yet"
    r"|left out of the commit: .+ \((?:contains a secret|too large to commit)\))"
)


def split_runner_notices(text: Any) -> Any:
    """The reply without the runner's trailing notices, and those notices. A reply that is only
    notices keeps them as its text so the person still hears about them."""
    E = _E()
    parts, notices = text.split("\n\n"), cast("list[Any]", [])
    while len(parts) > 1 and E.RUNNER_NOTICE.fullmatch(parts[-1].strip()):
        notices.insert(0, parts.pop().strip())
    return "\n\n".join(parts), notices


def clear_stop_status(c: Any, job: Any):
    """A canceled job's idle bot no longer shows the status its run's end left: a stop's, or a pause's "queued to
    continue" for a turn that yielded and was the bot's last (Dev 684)."""
    E = _E()
    from .repositories import metadata  # pyright: ignore[reportUnknownVariableType] - untyped module

    bot = job["bot_id"]
    try:
        aid = job["attempt_id"]
    except (KeyError, IndexError):  # a claim's candidate row carries no attempt: read the job's own
        found = c.execute("SELECT attempt_id FROM jobs WHERE id=?", (job["id"],)).fetchone()
        aid = found[0] if found else None
    if not aid or (E.H.status(c, bot) or cast("dict[Any, Any]", {})).get("state") != "idle":
        return
    stopped = cast(Any, metadata)(c, E.LAST_STOP + bot).get("attempt_id") == aid
    yielded = c.execute(
        "SELECT 1 FROM attempts a WHERE a.id=? AND a.state='interrupted' AND json_extract(a.result,'$.yielded') "
        "AND NOT EXISTS (SELECT 1 FROM attempts b WHERE b.bot_id=a.bot_id AND b.created_at>a.created_at)",
        (aid,),
    ).fetchone()
    if stopped or yielded:
        # Clearing the status also publishes the new header to already-open pages.
        E.settle_status(c, bot, "idle", "")


def failed_starts(c: Any, job_id: Any):
    """Recent missed starts caused by the computer, excluding hub cuts and planned hand-backs.

    flag_cut records leased attempts too; cut_by_update requires a started run because it decides resumption.
    A drain's pause event can arrive before its completion, so expiry can record it as a planned yield."""
    E = _E()
    return c.execute(
        "SELECT count(*) FROM attempts a WHERE a.job_id=? AND a.started_at IS NULL "
        "AND a.state='expired' AND a.finished_at>=? AND " + E.NOT_EXCUSED_SQL,
        (job_id, E.H.shift(E.H.now(), hours=-E.PRE_START_WINDOW_HOURS), E.UPDATE_CUT),
    ).fetchone()[0]


# A missed start of attempt `a` that its computer caused: not a hub cut (UPDATE_CUT, bound as the one parameter) and
# not a planned yield. Shared by failed_starts and the expiry's silent-lapse label, so a Tico update is never logged
# as the computer's fault.
YIELD_EVENT_SQL = (
    "SELECT 1 FROM attempt_events e WHERE e.attempt_id={aid} AND e.kind='status' "
    "AND json_type(e.payload,'$.yielded')='text' AND trim(json_extract(e.payload,'$.yielded'))!=''"
)


EXCUSED_YIELD_SQL = (
    "coalesce(json_extract(a.result,'$.planned_hand_back'), "
    f"(coalesce(json_extract(a.result,'$.yielded'),0) OR EXISTS({YIELD_EVENT_SQL.format(aid='a.id')})))"
)


NOT_EXCUSED_SQL = "NOT EXISTS(SELECT 1 FROM events e WHERE e.target=a.id AND e.action=?) AND NOT " + EXCUSED_YIELD_SQL


def planned_yield_available(c: Any, row: Any):
    """Only unstarted turns spend a job's three planned hand-backs, including ones settled on lease expiry."""
    return (
        len(
            c.execute(
                "SELECT 1 FROM attempts WHERE job_id=? AND id<>? AND started_at IS NULL "
                "AND json_extract(result,'$.planned_hand_back')=1 LIMIT 3",
                (row["job_id"], row["id"]),
            ).fetchall()
        )
        < 3
    )


def retry_attempts(c: Any, job_id: Any):
    return c.execute(
        "SELECT count(*) FROM attempts WHERE job_id=? AND coalesce(json_extract(result,'$.planned_hand_back'),0)<>1",
        (job_id,),
    ).fetchone()[0]


def reported_planned_drain(c: Any, aid: Any):
    E = _E()
    return c.execute(
        E.YIELD_EVENT_SQL.format(aid="?") + " AND json_type(e.payload,'$.planned_drain')='true' LIMIT 1", (aid,)
    ).fetchone()


def computer_missed(c: Any, aid: Any):
    """Whether run `aid` missed its start through its computer, by the same rule failed_starts counts."""
    E = _E()
    return bool(
        c.execute("SELECT 1 FROM attempts a WHERE a.id=? AND " + E.NOT_EXCUSED_SQL, (aid, E.UPDATE_CUT)).fetchone()
    )


def wait_unstarted(c: Any, job_id: Any, bot: Any, attempt_id: Any):
    """A job its computer handed back (Execution.hand_back), or took and went silent on (LAPSED), goes back in the queue
    and waits (a `cant_start` hold on it, holds.HANDED_BACK): 15 seconds, doubled for each such run, up to five
    minutes (holds.KINDS). A runner claims every quarter second, so without it a step that fails fast before every
    start would spend all PRE_START_TRIES in seconds and fail a run over a short hiccup; with it, ten take about half an
    hour. On Nov 12 a computer that lapsed every run was handed the job again at once, ten times, for every wake. The
    hold stays open with its count until the job ends."""
    E = _E()
    was = c.execute(E.holds.OPEN_SQL, (E.holds.CANT_START, "job", job_id, bot)).fetchone()
    streak = (was["streak"] if was else 0) + 1
    E.holds.put(
        c,
        E.holds.CANT_START,
        "job",
        job_id,
        actor=E.H.TICO_ACTOR,
        bot_id=bot,
        reason="Its computer did not start its last run",
        details={"attempt": attempt_id},
        streak=streak,
        until_at=E.H.shift(E.H.now(), seconds=E.holds.wait(E.holds.CANT_START, streak)),
    )


def quiet_recheck(c: Any, aid: Any, body: Any, task: Any, msg: Any):
    """Whether turn `aid` only looked again at `task`, finished (done or closed) before the turn started, and changed
    nothing Tico counts: no hub write with its token and no push reported with it. Never when a person is owed the
    answer: a task finished during the turn (its answer is the last word in its room), a wake on the always-wake
    list (an approval decided, an answer, a steer, Tico's notice of a person's own act: wake_rules.ALWAYS_WAKE), or a
    person's message, or a notice of their act, folded into the turn (Execution.inputs)."""
    finished = min([t for t in (task.get("done_at"), task.get("closed_at")) if t] or [""])
    return (
        task["status"] in ("done", "closed")
        and bool(finished)
        and _no_change_unprompted(c, aid, body, msg, finished_before=finished)
    )


def waiting_recheck(c: Any, aid: Any, body: Any, task: Any, msg: Any, text: Any, conv: Any, actor: Any):
    """Whether turn `aid`, woken by Tico on an open `task`, changed nothing Tico counts (as `quiet_recheck` reads it)
    and its `text` @mentions only people the task already asks (person_asks.open_asked): "@ana hasn't answered yet"
    is no news, and her ask is in her Inbox already. A mention of anyone else is a new question and goes. Tico's own
    task wake counts as unprompted unless a person's act is behind it or it hands the task over (refs.news
    "assignment"). Never when a person is owed the answer (`_no_change_unprompted`). A reply naming no one is
    `told_only`'s."""
    if task["status"] != "open" or "@" not in str(text or ""):
        return False
    from . import person_asks, threads

    asked = person_asks.open_asked(c, str(task["id"]))
    if not asked or not _no_change_unprompted(c, aid, body, msg, task_turn=True):
        return False
    thread = cast(Any, threads).thread_row(c, conv["id"])
    named = {a for a, _ in cast(Any, threads).mentions(c, thread, text, author=actor)} if thread else set()
    return bool(named) and named <= asked


def _no_change_unprompted(c: Any, aid: Any, body: Any, msg: Any, finished_before: str = "", task_turn: bool = False):
    """Whether turn `aid` wrote nothing (no hub write with its token, no push reported with it), started after
    `finished_before` when given, and nobody is owed its answer: not woken by an always-wake (wake_rules.ALWAYS_WAKE;
    with `task_turn`, Tico's own task wake is let by when no person caused it and it is not the hand-over) and no
    person's message, or notice of their act, folded into it (Execution.inputs)."""
    E = _E()
    row = c.execute(
        "SELECT coalesce(writes,0),started_at FROM attempts WHERE id=? AND (job_id IS NULL OR trigger IS NOT NULL)",
        (aid,),
    ).fetchone()
    if not (row and row[1] and not row[0] and not body.pushes and finished_before < row[1]):
        return False
    from . import wake_rules

    refs = msg.get("refs") or cast("dict[Any, Any]", {})
    cause = str(refs.get(cast(Any, wake_rules).CAUSED_BY) or "")
    key = cast(Any, wake_rules).always_wakes(
        c,
        msg["sender_id"],
        msg["recipient_id"],
        msg["kind"],
        refs,
        msg["body"],
        cause=cause,
        in_reply_to=msg.get("in_reply_to"),
    )
    if key and not (
        task_turn and key == "task_turn" and not cause.startswith("human:") and refs.get("news") != "assignment"
    ):
        return False
    return (
        c.execute(
            "SELECT 1 FROM attempt_inputs i JOIN messages m ON m.id=i.message_id WHERE i.attempt_id=? "
            f"AND m.deleted_at IS NULL AND ({E.H.in_person_name_sql()} "
            f"OR json_extract(m.refs,'$.{cast(Any, wake_rules).CAUSED_BY}') LIKE 'human:%') LIMIT 1",
            (aid,),
        ).fetchone()
        is None
    )


def turn_wrote(c: Any, aid: Any, conversation_id: Any, actor: Any, done_note: Any = True):
    """Whether this attempt explicitly posted in the check's room, optionally excluding its done note."""
    note = "" if done_note else " AND substr(coalesce(wake_key,''), -length(?)) IS NOT ?"
    note_key = () if done_note else (":done:" + actor,) * 2
    return (
        c.execute(
            "SELECT 1 FROM messages WHERE conversation_id=? AND sender_id=? AND deleted_at IS NULL "
            "AND hidden_at IS NULL AND kind IN ('say','steer','ask') "
            "AND created_at >= (SELECT created_at FROM attempts WHERE id=?) "
            "AND json_extract(refs,'$.by_run')=? AND json_extract(refs,'$.turn_post')=1" + note + " LIMIT 1",
            (conversation_id, actor, aid, aid, *note_key),
        ).fetchone()
        is not None
    )


def check_unanswered(c: Any, aid: Any, actor: Any, task_id: Any, check: Any, body: Any, reply: Any):
    """A check (backend/check_models.py) that its turn ended, done or closed, with nothing of the turn's in its room
    (no reply posted, no comment): a quiet Tico line there says why, so the parent's turn reading the room finds the
    reason rather than an empty room. Its findings, if any, stay on the run. Its done note is not a reply: a note such as
    "Findings are in the review reply." with no reply is the empty room this line explains."""
    E = _E()
    task = E.H.task(c, task_id) if task_id else None
    if reply is not None or not task or task["owner_id"] != actor or task["status"] not in ("done", "closed"):
        return None
    started = c.execute("SELECT coalesce(started_at, created_at) FROM attempts WHERE id=?", (aid,)).fetchone()
    ended = max(task.get("done_at") or "", task.get("closed_at") or "")
    if not started or ended < str(started[0] or ""):
        return None
    if E.turn_wrote(c, aid, task["conversation_id"], actor, done_note=False):
        return None
    # A done note can carry the findings itself. A bare pointer to an undelivered reply still needs the notice.
    done_key = ":done:" + actor
    done = c.execute(
        "SELECT body FROM messages WHERE conversation_id=? AND sender_id=? AND deleted_at IS NULL "
        "AND json_extract(refs,'$.by_run')=? AND json_extract(refs,'$.turn_post')=1 "
        "AND hidden_at IS NULL AND substr(coalesce(wake_key,''), -length(?))=? "
        "ORDER BY created_at DESC LIMIT 1",
        (task["conversation_id"], actor, aid, done_key, done_key),
    ).fetchone()
    if done and not re.fullmatch(
        r"(?:the )?(?:review )?(?:findings|results) (?:are|were) (?:in|on) (?:the |my )?(?:review )?(?:reply|run)[.!]?",
        str(done[0]).strip(),
        re.IGNORECASE,
    ):
        return None
    model = f"{check['runtime']}:{check['model']}"
    said = (
        f"The check on {model} ended its task without a reply: its run returned no final message, so it left no "
        "findings here."
        if not str(body.text or "").strip()
        else f"The check on {model} ended its task, but its reply was not posted here. It is kept on run {aid[:8]}."
    )
    return E.H.say(
        c,
        E.H.TICO_ACTOR,
        actor,
        said,
        conversation_id=task["conversation_id"],
        kind="notice",
        refs={"quiet": True, "task": task["id"], "turn_id": aid, "check_unanswered": True},
    )


def told_only(c: Any, aid: Any, msg: Any, text: Any, task: Any, conv: Any, actor: Any):
    """Whether turn `aid`, woken by Tico's notice `msg` on `task` (H.run_notice), ends with words for nobody: the notice
    is not the task's request (its first wake, refs.news "assignment", whose answer is the requester's), no person's act
    is behind it, no person's message was folded into the turn, the turn did not finish the task, and the text names
    no one. Its text is then the bot's own account of its turn, kept on the run (attempts.final_text), not a message in
    the room: the chat is for people and bots talking."""
    E = _E()
    from . import threads, wake_rules

    refs = (
        msg.get("refs")
        if isinstance(msg.get("refs"), dict)
        else E.H._json(msg.get("refs"), {}) or cast("dict[Any, Any]", {})
    )
    if refs.get("news") == "assignment" or str(refs.get(cast(Any, wake_rules).CAUSED_BY) or "").startswith("human:"):
        return False
    if c.execute(
        "SELECT 1 FROM attempt_inputs i JOIN messages m ON m.id=i.message_id WHERE i.attempt_id=? "
        f"AND m.deleted_at IS NULL AND ({E.H.in_person_name_sql()} "
        f"OR json_extract(m.refs,'$.{cast(Any, wake_rules).CAUSED_BY}') LIKE 'human:%') LIMIT 1",
        (aid,),
    ).fetchone():
        return False
    started = c.execute("SELECT coalesce(started_at, created_at) FROM attempts WHERE id=?", (aid,)).fetchone()
    finished = max(task.get("done_at") or "", task.get("closed_at") or "")
    if task["status"] in ("done", "closed") and started and finished >= str(started[0] or ""):
        return False  # its last word on the task: what it did
    thread = cast(Any, threads).thread_row(c, conv["id"]) if "@" in str(text or "") else None
    return not (thread and cast(Any, threads).mentions(c, thread, text, author=actor))
