"""Durable delivery, runner enrollment, and transactionally fenced execution attempts."""

import contextvars
import json
import secrets
import sqlite3
import threading
from contextlib import contextmanager
import time as time  # the claim freshness in execution_claims reads E.time, which a test swaps
from datetime import timezone as timezone

from clients import gateway as gateway, sessions

from . import area_hooks
from . import readiness as runner_readiness
from . import (
    agent_subscriptions,
    card_slot,
    start_places,
    org_turns,
    check_models,
    claude_login as claude_login,
    credentials as credentials,
    learned,
    rooms,
    rules as wake_rule_engine,
    updates_chat,
    gateway_connection,
    inbox_isolation as inbox_isolation,
    kept_sessions,
    login_holds,
    models_preset,
    providers,
    run_triggers,
    runner_versions as runner_versions,
    screen as screen,
    task_models,
    usage_limits as usage_limits,
    wake_presets,
    wake_rules as wake_rules,
)
from . import runner_online as runner_online
from . import task_privacy as privacy
from . import relationship_runs
from . import task_text_keys as task_text_keys
from . import task_reads
from . import (
    bot_stops,
    browser_exit,
    claim_loads as claim_loads,
    cloud_access,
    cloud_machines as cloud_machines,
    compute_pool,
    model_subscriptions,
    plan_exits as plan_exits,
    quarantine_stops,
    reconnects as reconnects,
    run_failures,
    runner_states,
    runner_wire,
    runs as runs,
    step_briefs as step_briefs,
    task_quarantine,
    thread_bot_digest,
    turn_budgets,
)
from .auth import Identity
from .batch_work import isolated, report, shared_check, shared_scope, storage_error
from .harnesses import (
    bot_key as bot_key,
    bot_keyed,
    reports_tool_calls as reports_tool_calls,
    resolve_harness as resolve_harness,
)
from .run_diagnostics import (
    HANDED_BACK as HANDED_BACK,
    LAPSED as LAPSED,
    RESTART_TEXT as RESTART_TEXT,
    UNSTARTED_CATEGORIES as UNSTARTED_CATEGORIES,
    clean_stop_reported as clean_stop_reported,
)
from . import holds, limits, lifecycle as lifecycle
from . import setup_drafts
from . import run_diagnostics as RD
from .store import H, P as P, Problem, bot_readiness as bot_readiness, digest, encode, readiness_document
from .config import Settings as Settings
from . import bot_settings as BS
from . import channel_hooks as CH
from . import sources as SRC  # noqa: F401 - execution_inputs reads it as E.SRC
from .execution_retry_facts import (
    oks_used as oks_used,
    positive_effect as positive_effect,
    only_a_notice as only_a_notice,
    stopper as stopper,
    settle_status as settle_status,
    LAST_STOP as LAST_STOP,
    STOP_ATTEMPT_SQL as STOP_ATTEMPT_SQL,
    STOP_JOB_SQL as STOP_JOB_SQL,
    HELD_SQL as HELD_SQL,
    HELD_RUN_SQL as HELD_RUN_SQL,
    HELD_ATTEMPT_SQL as HELD_ATTEMPT_SQL,
    NOT_STARTED as NOT_STARTED,
    last_stop as last_stop,
    reports_tools as reports_tools,
    OUTSIDE_ACTIONS as OUTSIDE_ACTIONS,
    OUTSIDE_TOOLS as OUTSIDE_TOOLS,
    OUTSIDE_LABELS as OUTSIDE_LABELS,
    LEGACY_OUTSIDE_PROGRAMS as LEGACY_OUTSIDE_PROGRAMS,
    restart_reported as restart_reported,
    UPDATE_MARGIN_S as UPDATE_MARGIN_S,
    UPDATE_CUT as UPDATE_CUT,
    UPDATE_RESUMES as UPDATE_RESUMES,
    UPDATE_STALE_S as UPDATE_STALE_S,
    HELD_REVIEW_HOURS as HELD_REVIEW_HOURS,
    flag_cut as flag_cut,
    cut_by_update as cut_by_update,
    restart_cause as restart_cause,
    run_limit_minutes as run_limit_minutes,
    harness_died as harness_died,
    harness_deaths as harness_deaths,
    run_limit_cuts as run_limit_cuts,
    outside_actions as outside_actions,
    retry_facts as retry_facts,
    READ_ONLY_TOOLS as READ_ONLY_TOOLS,
    SHELL_CALLS as SHELL_CALLS,
    read_only_shells as read_only_shells,
    recorded_tools as recorded_tools,
    hop_failed as hop_failed,
    RUNNER_NOTICE as RUNNER_NOTICE,
    split_runner_notices as split_runner_notices,
    clear_stop_status as clear_stop_status,
    failed_starts as failed_starts,
    YIELD_EVENT_SQL as YIELD_EVENT_SQL,
    EXCUSED_YIELD_SQL as EXCUSED_YIELD_SQL,
    NOT_EXCUSED_SQL as NOT_EXCUSED_SQL,
    planned_yield_available as planned_yield_available,
    retry_attempts as retry_attempts,
    reported_planned_drain as reported_planned_drain,
    computer_missed as computer_missed,
    wait_unstarted as wait_unstarted,
    quiet_recheck as quiet_recheck,
    waiting_recheck as waiting_recheck,
    turn_wrote as turn_wrote,
    check_unanswered as check_unanswered,
    told_only as told_only,
)
from .execution_held import (
    owner_name as owner_name,
    quiet_source_wait as quiet_source_wait,
    _held_key as _held_key,
    _readable_held as _readable_held,
    prime_readable_held as prime_readable_held,
    _readable_held_for as _readable_held_for,
    tico_chosen as tico_chosen,
    _tico_chosen_for as _tico_chosen_for,
    held_runs as held_runs,
    STOP_WHY as STOP_WHY,
    ROUTINE_STOPS as ROUTINE_STOPS,
    stop_cause as stop_cause,
    stopped_rows as stopped_rows,
    isolation_refused as isolation_refused,
    held_back as held_back,
    unreviewed as unreviewed,
    left_by_tico as left_by_tico,
)
from .execution_limits import (
    LIMIT_COOLDOWN as LIMIT_COOLDOWN,
    LIMIT_COOLDOWN_LONG as LIMIT_COOLDOWN_LONG,
    LIMIT_RESET_MAX as LIMIT_RESET_MAX,
    LIMIT_STRIKES as LIMIT_STRIKES,
    BILLING_LIMIT_RE as BILLING_LIMIT_RE,
    model_changed_since as model_changed_since,
    ran_another_model as ran_another_model,
    model_choice as model_choice,
    model_change_hold as model_change_hold,
    lift_after_model_change as lift_after_model_change,
    lift_after_connection_change as lift_after_connection_change,
    relieve as relieve,
    lift_limited_on_computer as lift_limited_on_computer,
    lift_after_login_switch as lift_after_login_switch,
    limit_streak as limit_streak,
    limit_errors as limit_errors,
    outage_only as outage_only,
    CONTINUE_NOTE as CONTINUE_NOTE,
    capacity_continuation as capacity_continuation,
    CONTINUATION_SOURCE as CONTINUATION_SOURCE,
    CONTINUATION_CAPACITY as CONTINUATION_CAPACITY,
    CONTINUATION_WHERE as CONTINUATION_WHERE,
    CONTINUATION_ORDER as CONTINUATION_ORDER,
    CONTINUATION_FIELDS as CONTINUATION_FIELDS,
    CONTINUATION_FROM as CONTINUATION_FROM,
    CONTINUATION_SQL as CONTINUATION_SQL,
    continuation_run as continuation_run,
    source_continuation as source_continuation,
    continuation_thread as continuation_thread,
    LAST_LIMIT_SQL as LAST_LIMIT_SQL,
    last_limit as last_limit,
    billing_limit as billing_limit,
    provider_reset as provider_reset,
    limit_cooldown as limit_cooldown,
    reset_cooldown as reset_cooldown,
    limit_until as limit_until,
    release_limits as release_limits,
    empty_fallback_interruption as empty_fallback_interruption,
    note_reset_wait as note_reset_wait,
    fallback_mark as fallback_mark,
    limit_lifted as limit_lifted,
    person_wrote_since as person_wrote_since,
    PLACE_SQL as PLACE_SQL,
    cooling_off_loads as cooling_off_loads,
    cooling_off as cooling_off,
    gateway_admit as gateway_admit,
    gateway_waits as gateway_waits,
    gateway_wait as gateway_wait,
    _limits_login as _limits_login,
    clear_limits as clear_limits,
    own_login_hold as own_login_hold,
    signed_in_by_lapsed_plan as signed_in_by_lapsed_plan,
    login_refusal as login_refusal,
    primary_hold as primary_hold,
    login_wait as login_wait,
    fallback_uses_primary_login as fallback_uses_primary_login,
    without_unknown_fallback as without_unknown_fallback,
    restrict_fallbacks as restrict_fallbacks,
    fallback_choice as fallback_choice,
    login_key as login_key,
    verify_link as verify_link,
)
from .execution_claims import (
    turns_here as turns_here,
    CLAIMED_BUSY as CLAIMED_BUSY,
    CLAIMED_FRESH as CLAIMED_FRESH,
    CLAIMED_WAITING_FRESH as CLAIMED_WAITING_FRESH,
    note_claim as note_claim,
    claiming as claiming,
    claimed_busy as claimed_busy,
    source_idle as source_idle,
    FORK_SESSION as FORK_SESSION,
    FRESH_SESSION as FRESH_SESSION,
    runner_forks as runner_forks,
    runner_starts_fresh as runner_starts_fresh,
    capability_set as capability_set,
    session_task_id as session_task_id,
    computer_session_key as computer_session_key,
    run_session_key as run_session_key,
    SAVED_SESSION_RUN as SAVED_SESSION_RUN,
    LATEST_SESSION_RUN_SQL as LATEST_SESSION_RUN_SQL,
    latest_session_run as latest_session_run,
    session_computer as session_computer,
    claim_session_fence as claim_session_fence,
    fork_source_current as fork_source_current,
    finished_before_start as finished_before_start,
    START_REFUSED as START_REFUSED,
    start_refused as start_refused,
    refuse_start as refuse_start,
    held_before_start as held_before_start,
    queued_task_sql as queued_task_sql,
    claim_refusal as claim_refusal,
    people_only as people_only,
    relationship_readiness as relationship_readiness,
    _claim_refusal as _claim_refusal,
    unfenced_sql as unfenced_sql,
    scoped_sql as scoped_sql,
    relationship_queue_head_sql as relationship_queue_head_sql,
    claim_scope as claim_scope,
    in_scope as in_scope,
    live_tasks as live_tasks,
    live_lanes as live_lanes,
    PRIME_QUEUED as PRIME_QUEUED,
    prime_samples as prime_samples,
    OPEN_SNOOZE_SQL as OPEN_SNOOZE_SQL,
    task_snoozed as task_snoozed,
    job_message_readable as job_message_readable,
    turn_meeting as turn_meeting,
    meeting_model as meeting_model,
    job_model as job_model,
    continuation_payer as continuation_payer,
    queued_payer as queued_payer,
    waiting_payers as waiting_payers,
    job_refusal as job_refusal,
    turn_moved_on as turn_moved_on,
    QUEUE_STARVE_S as QUEUE_STARVE_S,
    FILER_HOLD_S as FILER_HOLD_S,
    filer_live as filer_live,
    bot_refusal as bot_refusal,
    RUNNER_SQL as RUNNER_SQL,
    queued_jobs_sql as queued_jobs_sql,
    prime_claimables as prime_claimables,
    prime_job_continuations as prime_job_continuations,
    prime_job_checks as prime_job_checks,
    bot_claimable as bot_claimable,
    queued_reasons as queued_reasons,
    claim_waiting as claim_waiting,
    job_reason as job_reason,
)
from . import execution_machines as _machines
from . import execution_picking as _picking
from . import execution_inputs as _inputs
from . import execution_review as _review
from . import execution_complete as _complete
from . import execution_lapses as _lapses

# How long a server that stopped answering runners is forgiven: leases that lapse meanwhile
# get grace instead of expiring, and a runner reporting in afterwards gets its attempt back.
# A backup can starve a single small API worker for minutes: 90 s leases lapsed and healthy running turns were marked interrupted for review.
STALL_MAX = 900
# How long the sweep waits for a run whose lease lapsed (its runner never said it stopped) before running it again. On
# Oct 17-18 eight finished turns reached the hub 15 to 76 minutes after their lease lapsed, while their runner was
# stalled between the model's last word and the hand-in; one sweep resumed at 15 minutes and the request ran twice.
# 90 minutes covers the slowest seen with room. It counts from the lapse, not the turn's start, so a long turn does not need more.
RESULT_GRACE = 90 * 60
# After this long with no decision a held run is a person's: Health and its operator's Needs you name it (Dev 543).
HELD_UNREVIEWED = 2 * 3600
# A failed turn whose only events are these produced nothing and touched nothing.
SILENT_KINDS = {"error", "diagnostic", "status"}
NO_EFFECT_TRIES = 3
# A run its bot may not read, failed as it is handed out (Execution.refuse_unreadable). It names no task: the bot may not
# read the task's title or content, so the reason may not carry them either.
REFUSED_RUN = "Stopped: this job's task doesn't exist or this bot can't read it. It won't be retried."
PRE_START_TRIES = 10  # lapsed leases before start: a broken computer must not retry forever
# Count missed starts across hub restarts without making old computer trouble exhaust today's retries.
PRE_START_WINDOW_HOURS = 24
NO_EFFECT_WITHIN = 120  # seconds from start; a longer silent run may have used unreported tools
CHECKPOINT_CHARS = 1500  # a task's checkpoint: the last turn's reply, enough to pick the work back up
# A deploy drains every bot while it waits for runs to finish (at most 30 minutes) and then
# activates. A drain it left behind for longer than this is a leak, not a deploy in progress.
DEPLOY_DRAIN_MAX = 3600
# A machine that wakes for a few seconds — a macOS dark wake, a laptop on battery checking
# mail — reports in once and is gone before it can finish anything. A silence longer than
# AWAKE_GAP ends a waking period; AWAKE_SETTLE of unbroken contact starts a new one. Work
# waits in the queue meanwhile, which is what an owner expects a sleeping machine to do.
AWAKE_GAP = 60
AWAKE_SETTLE = 120
# A claim arrives four times a second; contact is recorded at most this often so the rule costs
# one write a minute on an idle machine rather than four a second.
CONTACT_EVERY = 10
CLAIM_MAINTENANCE = 8  # a polling request never cleans up the whole install's backlog
CLAIM_PICKS = 5  # candidates one claim may drop under its lock (no longer eligible) before it answers none
CLAIM_HOLDS = 3  # jobs one claim may hold, for a check or a start that raised, before it picks no more


# Job `j` waits out its claim error's back-off (bot_stops.hold_job), bound to now: one seek of holds_open.
CLAIM_WAITING_SQL = (
    "EXISTS (SELECT 1 FROM holds h INDEXED BY holds_open WHERE h.kind='claim_error' AND h.holdable_type='job' "
    "AND h.holdable_id=j.id AND coalesce(h.bot_id,'')=j.bot_id AND h.released_at IS NULL AND h.until_at>?)"
)


class ClaimFaults:
    """What one claim could not check or start, kept for the whole claim. `jobs`: (job id, error name) pairs to hold.
    `bots`: the bots whose bot-wide check raised, with the error name; the claim passes each over for the rest of its
    call, so its error is logged once and none of its runs is held. `holds`: the jobs the claim has held, which
    CLAIM_HOLDS bounds, so one wide failure cannot hold a whole backlog in one claim. `open_holds`: every open hold
    the last candidate read (claim_loads), so the hand-out clears its job's and bot's claim_error with no read."""

    def __init__(self):
        self.jobs, self.bots, self.holds = [], {}, 0
        self.new_bots = []  # (bot, exception) whose failure Health has not recorded yet
        self.open_holds = {}
        self.waiters = None  # the read snapshot's plan of the company's waiters (execution_picking.company_waiter)

    def __bool__(self):
        return bool(self.jobs or self.new_bots)

    def full(self):
        return self.holds >= CLAIM_HOLDS

    def job(self, job_id, error):
        self.jobs.append((job_id, error))
        self.holds += 1

    def bot(self, bot, exc):
        if bot not in self.bots:
            self.bots[bot] = type(exc).__name__
            self.new_bots.append((bot, exc))


ENROLLED_AS = "computer-enrolled-as:"  # + runner id: the name it enrolled with, kept once a person renames it


def rename(c, runner_id, before, after):
    """Computer `runner_id` is named `after` now. The name it enrolled with is kept the first time, so the same machine
    retrying its enrollment (it still sends that name) is still recognised."""
    c.execute("INSERT OR IGNORE INTO registry_metadata VALUES(?,?)", (ENROLLED_AS + runner_id, json.dumps(before)))
    c.execute("UPDATE runners SET label=? WHERE id=?", (after, runner_id))


def enrolled_as(c, runner_id):
    """The name computer `runner_id` enrolled with, when a person has renamed it; else None."""
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (ENROLLED_AS + runner_id,)).fetchone()
    try:
        return json.loads(found[0]) if found else None
    except (ValueError, TypeError):
        return None


def reply_target(message, conversation, task):
    """Whom a turn's reply goes to: the message's sender, or for Tico's wake on a task, the personal room's
    owner, else its first person, else the task's requester. The completion posts to it; the org rule check
    (backend/org_rule_check.py) checks the reply against it before the completion's write."""
    target = message["sender_id"]
    if target == H.TICO_ACTOR and task:
        humans = [p for p in conversation.get("participants") or [] if str(p).startswith("human:")]
        target = (
            (conversation.get("owner_id") if conversation.get("scope") == "personal" else None)
            or (humans[0] if humans else None)
            or task["requester_id"]
        )
    return target


def reply_source(c, message):
    """The message a turn's reply answers. A turn woken through a carrier (a Tico notice that starts a further
    bot's run, backend/threads.py `_carrier`) answers the message it carries, which sits in the carrier's own thread;
    any other turn answers its own message. None when the carried message is gone or was moved elsewhere: there is
    nothing left to answer. Only Tico writes carriers, so a `carries` ref on anyone else's message is ignored."""
    refs = message.get("refs") if isinstance(message.get("refs"), dict) else H._json(message.get("refs"), {})
    carried = (refs or {}).get("carries")
    if not carried or message.get("sender_id") != H.TICO_ACTOR:
        return message
    found = H.message(c, str(carried), include_deleted=True)
    if not found or found["conversation_id"] != message["conversation_id"]:
        return None
    return found


def work_task_id(message, conversation=None):
    """The work attached to a turn: the message's task."""
    return H.message_task_id(message, conversation)


def stage_wake(refs):
    """A wake that hands a bot its turn on a task (task_wakes.add): the stage's work to do, not news to read."""
    return isinstance(refs, dict) and refs.get("wake") == "task_turn" and not refs.get("quiet")


def job_lane(c, bot, config, message, conversation):
    """The lane a queued message would run in (clients/sessions.py). `config` is the bot's followed config, the one
    its runner keys sessions on. A subtask's turn runs in its session root's lane, so it and its parent's turns take
    turns in one session."""
    bound = relationship_runs.queued_scope(bot, message, conversation)
    return sessions.lane(
        config,
        bot,
        session_task_id(c, bot, config, work_task_id(message, conversation)),
        conversation["id"] if conversation else None,
        entity_id=bound.entity if bound else None,
    )


def bump_bot_session_epoch(c, bot):
    """Every turn of `bot` carries this as `bot_session_epoch`; a runner drops the bot's shared thread when it moves."""
    c.execute(
        "INSERT INTO bot_session_epochs VALUES(?,1,?) ON CONFLICT(bot) DO UPDATE SET "
        "epoch=epoch+1,updated_at=excluded.updated_at",
        (bot, H.now()),
    )


def reset_bot_sessions(c, bot):
    """Keep durable history while fencing local provider sessions for one bot."""
    bump_bot_session_epoch(c, bot)
    actor = "bot:" + bot
    escaped = actor.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    ids = [
        row["id"]
        for row in c.execute(
            "SELECT id FROM conversations WHERE participants LIKE ? ESCAPE '\\' "
            "AND EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(participants) THEN participants END) "
            "WHERE value=?)",
            (f'%"{escaped}"%', actor),
        ).fetchall()
    ]
    if not ids:
        return 0
    now = H.now()
    c.executemany(
        "INSERT INTO session_epochs VALUES(?,1,?) ON CONFLICT(conversation_id) DO UPDATE SET "
        "epoch=epoch+1,updated_at=excluded.updated_at",
        [(cid, now) for cid in ids],
    )
    return len(ids)


# The room messages a claim hands its turn (the runner forwards only what arrived since the session last answered).
HISTORY_PAGE = 50


def lane_history(c, bot, config, history, conversation, lane):
    """The part of a room's page a turn in `lane` reads: the messages whose own lane (job_lane) is that
    lane, so the main session never reads task traffic and a task's session never reads the main chat or
    another task. The main chat's quiet task lines (`refs.task_started`, `refs.task_report`) are the main
    session's: how it hears that a task started and where it got to. So is the Assistant's report back on a task it
    handed off (`refs.report_back`, task_effects.report_back): the person reads it in their chat and asks about it."""
    memo = {}

    def lane_of(message):
        refs = message.get("refs") or {}
        if refs.get("task_report") or refs.get("task_started") or (refs.get("report_back") and refs.get("assistant")):
            return sessions.MAIN_LANE
        task_id = work_task_id(message, conversation)
        if task_id not in memo:
            memo[task_id] = sessions.lane(
                config,
                bot,
                session_task_id(c, bot, config, task_id),
                conversation["id"] if conversation else None,
            )
        return memo[task_id]

    return [message for message in history if lane_of(message) == lane]


def _writer_run(refs):
    """The run a message names as its writer: the run's own post (`by_run`), its reply (`run.attempt_id`), or the
    `turn_id` its caller wrote."""
    run = refs.get("run")
    for value in (refs.get("by_run"), run.get("attempt_id") if isinstance(run, dict) else None, refs.get("turn_id")):
        if isinstance(value, str) and value:
            return value
    return None


def mark_same_session(c, bot, conversation, lane, history):
    """Marks each of `bot`'s own messages in a turn's `history` `same_session`: True when a run of this session wrote
    it (the bot's run in this conversation's root and `lane`), which the session already holds; False when another
    run wrote it (a routine's morning message, posted from its own conversation) or none did (an automation's notice,
    a relay), which the session never saw and is handed (runner-rs prompt.rs in_session)."""
    own = "bot:" + bot
    mine = [m for m in history if m.get("sender_id") == own]
    runs = {m["id"]: _writer_run(m.get("refs") or {}) for m in mine}
    named = sorted({run for run in runs.values() if run})
    root = (conversation or {}).get("root_id") or (conversation or {}).get("id")
    held = set()
    for part in H.chunks(named):
        held.update(
            row[0]
            for row in c.execute(
                "SELECT a.id FROM attempts a LEFT JOIN jobs j ON j.id=a.job_id "
                "JOIN messages m ON m.id=COALESCE(a.message_id, j.message_id) "
                "JOIN conversations cv ON cv.id=m.conversation_id "
                f"WHERE a.id IN ({','.join('?' * len(part))}) AND a.bot_id=? AND a.lane=? "
                "AND COALESCE(cv.root_id, cv.id)=?",
                (*part, bot, lane, root),
            )
        )
    for m in mine:
        m["same_session"] = runs[m["id"]] in held
    return history


def task_goal(c, bot, config, task):
    """The goal a bot's task turn carries, or None. `task_goal: on` in the bot's config gives every task it
    owns one; a `goal:on` or `goal:off` label on the task overrides it. A person's task never has one."""
    if not task or task.get("owner_id") != "bot:" + bot:
        return None
    labels = set(H.task_labels(task))
    if not ("goal:on" in labels or (config or {}).get("task_goal") == "on" and "goal:off" not in labels):
        return None
    criteria = [str(item).strip() for item in (H._json(task.get("acceptance"), []) or []) if str(item).strip()]
    objective = task["title"] + (
        "\nAcceptance criteria:\n" + "\n".join("- " + item for item in criteria) if criteria else ""
    )
    return {"objective": objective[:4000]}


def current_task_goal(c, bot, task):
    """task_goal with the bot's config as its turns read it (shared_bots.follow)."""
    from .shared_bots import follow

    found = BS.one(c, bot)
    return task_goal(c, bot, follow(c, bot, json.loads(found[0] or "{}")) if found else {}, task)


def thread_payload(c, conv, msg):
    """The claim's conversation, with what keys the turn's session: its root (`root_id`) and whether the thread is
    private or public (`audience_class`, backend/threads.py). A private thread's session never serves a public one, nor
    does a public session take in what some reader of its thread may not read: a turn for a message narrower than its
    thread, or for a thread's private notes, has a private session even when the thread is public."""
    if not conv:
        return conv
    from . import threads

    # A carrier's turn is classed by the message it carries (reply_source).
    source = (reply_source(c, msg) if msg else None) or msg
    private = threads.private_task_thread(c, conv) or threads.note_wake(msg) or threads.message_narrower(c, source)
    return {
        **conv,
        "root_id": conv.get("root_id") or conv.get("id"),
        "audience_class": "private" if private else threads.audience_class(conv, source),
    }


def _github_app(c):
    try:
        return c.execute("SELECT org FROM github_app WHERE id='app'").fetchone()
    except sqlite3.OperationalError:
        return None


def bot_repository(c, settings, bot, rows=None, app=None):
    """`owner/name` of a bot's GitHub repository, resolved the way the token route resolves it, or "".
    `rows(slug)` (its bot_config row with config and repo) and `app` ((the github_app row,)) when read already."""
    return _repository_of(c, settings, bot, rows, app)[0]


def _repository_of(c, settings, bot, rows=None, app=None):
    """(bot_repository, the bot whose repository it is: a branch's original)."""
    from .github_app import repo_of
    from .shared_bots import _json, declared, source_of

    if rows is None:
        config = declared(c, bot)
    else:
        found = rows(bot)
        config = _json(found["config"]) if found else {}
    bot = source_of(config) or bot
    config = rows(bot) if rows is not None else c.execute("SELECT repo FROM bot_config WHERE bot=?", (bot,)).fetchone()
    app = app[0] if app is not None else _github_app(c)
    return repo_of(config["repo"] if config else "", (app["org"] if app else "") or settings.github_owner) or "", bot


def runner_repository(c, settings, bot, rows=None, app=None, homes=None):
    """The repository a bot's computer clones the bot from and publishes its history to (runner-rs/src/fetchrepo.rs):
    bot_repository, or "" when Tico does not use it (repositories.home): the App is installed on chosen repositories
    and not this one, or another company made it. The bot then works from its checkout on that computer, and
    nothing is fetched from or pushed to GitHub for it."""
    from .repositories import Homes

    repository, owner = _repository_of(c, settings, bot, rows, app)
    return "" if repository and (homes or Homes(c)).why(owner, repository) else repository


def _reported(c, runner_id, bot):
    row = c.execute("SELECT label,readiness FROM runners_with_state WHERE id=?", (runner_id,)).fetchone()
    report = (readiness_document(row["readiness"]).get("bots") or {}).get(bot) if row else None
    return (row["label"] if row else "a computer"), report if isinstance(report, dict) else {}


def revoked_repository(c, settings, bot):
    """The source and cloneable repository to verify before moving a bot off a revoked computer."""
    source = c.execute(
        "SELECT a.runner_id FROM assignments a JOIN runners r ON r.id=a.runner_id "
        "WHERE a.bot=? AND r.revoked_at IS NOT NULL",
        (bot,),
    ).fetchone()
    if source and _reported(c, source[0], bot)[1].get("published") is False:
        if repository := runner_repository(c, settings, bot):
            return source[0], repository
    return None


def verified_revoked_repository(store, github, auth, who, bot):
    """Check outside the assignment transaction. The write rechecks both the source and repository."""
    with store.read() as c:
        candidate = revoked_repository(c, store.settings, bot)
        if candidate and not (auth.operator(c, who, bot) or auth.bot_manager(c, who, bot)):
            return None
    if candidate and github.repository_history(candidate[1]) is True:
        return candidate
    return None


def stranded(c, settings, bot, source_id, target_id, verified_repository=None):
    """Why moving `bot` from one computer to another would leave it without its repository, or "".

    The destination gets it by cloning from GitHub. That fails when the destination holds no copy and the
    computer being left reports a checkout GitHub does not have (`published` false): its history exists
    only there. A runner that does not report `published` is given the benefit of the doubt. A `target_id` of
    None is a machine not made yet, so nothing there holds a copy and only the source's `published` decides."""
    there = {} if target_id is None else _reported(c, target_id, bot)[1]
    if there.get("repository_present") is True:
        return ""
    source, here = _reported(c, source_id, bot)
    if here.get("published") is not False or (
        verified_repository and verified_repository == revoked_repository(c, settings, bot)
    ):
        return ""
    if c.execute("SELECT 1 FROM runners WHERE id=? AND revoked_at IS NOT NULL", (source_id,)).fetchone():
        return (
            f"Tico could not verify a published copy of this bot's repository on GitHub. {source} has been removed. "
            "Publish or restore the bot's repository on GitHub, or choose a computer that already has it."
        )
    target = "a new cloud machine" if target_id is None else _reported(c, target_id, bot)[0]
    repository = bot_repository(c, settings, bot) or "its repository"
    label = (H.bot(c, bot) or {}).get("slug", bot)
    if repository != "its repository" and not runner_repository(c, settings, bot):
        return (
            f"{label}'s history exists only on {source}: Tico does not back it up to GitHub, so {target} could not "
            f"fetch it and the bot would stop running. It stays on {source}"
        )
    return (
        f"{label}'s history exists only on {source}: {repository} is not on GitHub yet, so {target} could not fetch "
        f"it and the bot would stop running. Create it as an empty private repository on GitHub "
        f"(`tico bot repo-create {label} --empty`, or by hand); {source} then publishes it, and the bot can move"
    )


def forget_report(c, runner_id, bot):
    """Drop a computer's stored report on a bot it no longer hosts, so a move never leaves the old computer
    claiming the bot is ready there until that computer's next heartbeat says what it holds now."""
    row = c.execute("SELECT readiness FROM runners_with_state WHERE id=?", (runner_id,)).fetchone()
    if not row:
        return
    document = readiness_document(row["readiness"])
    if bot in (document.get("bots") or {}):
        del document["bots"][bot]
        runner_states.save(c, runner_id, readiness=encode(document))


def checkpoint_safe(c, aid, task):
    """Whether this run's reply may be kept on `task` as its checkpoint: only when the run took in no
    other private task. Stricter than a posted reply's rule: a checkpoint keeps no record of what it
    drew on, so another task's private details in it would leak once `task` is published or
    reassigned. When it is not safe the task's earlier checkpoint stays as it was: it predates this
    run, so it holds nothing from these other tasks, and a stale starting point beats none."""
    return not any(
        other and H.task_private(c, other)
        for other in (H.task_untagged(c, tid) for tid in privacy.attempt_tasks(c, aid) if tid != task["id"])
    )


# A drained bot (a deploy finishing its running turns, or a person's pause) is given no new work: 1. Nor is a bot
# waiting for its running turns to end to move to its cloud machine's computer (cloud_machines.moving) or to one with
# the room it asked for (compute_jobs.shift): 2.
DRAINING_SQL = (
    "CASE WHEN EXISTS(SELECT 1 FROM bot_control ctl WHERE ctl.bot=a.bot AND ctl.draining=1) THEN 1 "
    "WHEN EXISTS(SELECT 1 FROM cloud_machines cmv WHERE cmv.bot=a.bot AND cmv.move_drain IS NOT NULL) THEN 2 "
    "WHEN EXISTS(SELECT 1 FROM compute_jobs mv WHERE mv.bot=a.bot AND mv.leaving=1 AND mv.state='queued') THEN 2 "
    "ELSE 0 END"
)


# What a Finance hook may raise that must not hold a bot's work: its own refusals and a bug in it.
FINANCE_FAULTS = (ValueError, LookupError, TypeError, ArithmeticError, AttributeError)


def finance_run_hold(c, bot, job_id):
    """Hold the run's likely Gateway cost on the Finance budget that covers the bot, in the claim's transaction
    (backend/modules/finance/finance/runs.py, through the Finance of the claim's store: backend/area_hooks.py). True when a budget at its
    cutoff refuses the run. A fault in Finance holds nothing and refuses nothing; a storage error fails the claim as any
    other does."""
    c.execute("SAVEPOINT finance_hold")
    try:
        refused = area_hooks.finance().run_hold(c, bot, job_id)
    except (*FINANCE_FAULTS, area_hooks.Refused) as exc:
        c.execute("ROLLBACK TO finance_hold")
        c.execute("RELEASE finance_hold")
        report("finance_hold", job_id, exc)
        return False
    c.execute("RELEASE finance_hold")
    return refused


def finance_run_ended(c, job_id, turn_id):
    """Settle the job's run hold at the run's priced Gateway cost, or release it when nothing was Gateway-billed. Stamped
    with the hub's clock, as the claim's hold is (its own `at`), not the wall clock. The hold is the job's, and a retried
    claim keeps it (finance/runs.py hold): while another attempt runs the job, an older attempt's late end leaves it."""
    if c.execute(
        "SELECT 1 FROM attempts WHERE job_id=? AND id<>? AND state IN ('leased','running') LIMIT 1", (job_id, turn_id)
    ).fetchone():
        return
    c.execute("SAVEPOINT finance_settle")
    try:
        area_hooks.finance().run_ended(c, job_id, turn_id, H.now())
    except (*FINANCE_FAULTS, area_hooks.Refused) as exc:
        c.execute("ROLLBACK TO finance_settle")
        c.execute("RELEASE finance_settle")
        report("finance_settle", turn_id, exc)
        return
    c.execute("RELEASE finance_settle")


def assignment_name(config, bot, slug):
    # Runners need a named template to start a checkout. A role from a setup plan uses only the
    # base files. Keep this out of the saved settings so it stays a custom agent.
    if config.get("materialize") is True and not config.get("template"):
        config = {**config, "template": "_base"}
    return (
        {**config, "name": slug}
        if config.get("name") in (None, "", bot) and slug and slug != config.get("name")
        else config
    )


FOLD_TEXT = 4000  # characters of each one given in the prompt; the bot reads the rest in its room


def obsolete_notices_sql(c, *, one_job=False):
    """FROM and WHERE of the Tico notices a claim cancels, for one runner (?), Tico's actor (?) and now (?): any queued
    on a task already finished (on a task off the engine, unless a person's own act caused it: H._write_message, it
    still owes that person its answer; on the engine nothing wakes a bot about a Done or Closed task, and
    task_wakes.may_start holds it, so Health and the claim say the same), a pull request's checks result for a head no open pull request on the task is at any more (a newer push
    supersedes it), and a self-filed task's "New task" notice while the task is snoozed and its filing turn has ended.
    A turn that started and yielded (a drain's time limit) is never one of them: it is the
    rest of a turn already under way, often the one that finished the task, and canceling it left the bot's status on
    "queued to continue" with nothing queued (Dev 684). The idle claim asks the same question: when it counted notices
    the claim keeps, every claim from that computer went on to the write lock for nothing. It goes from this computer's
    bots to their queued jobs (jobs_queue): left to itself SQLite starts from every Tico notice ever sent, tens of
    milliseconds on each of a runner's claims."""
    # A held job waits for its wake preset's release; the pass takes it once it is free. A job a claim error holds is
    # taken too: canceling it closes the item its hold opened (suppress_notice).
    # CROSS JOIN fixes the outer loop. A recheck starts at the selected job's primary key, even after ANALYZE.
    source = "jobs j CROSS JOIN assignments x" if one_job else "assignments x CROSS JOIN jobs j"
    # Unary + keeps the partial jobs_queued index out of the single-job plan.
    queued = "j.id=?4 AND +j.state='queued'" if one_job else "j.state='queued'"
    return (
        f"FROM {source} CROSS JOIN message_refs m "
        f"JOIN conversations cv ON cv.id=m.conversation_id JOIN tasks t ON t.id={H.MESSAGE_TASK_SQL} "
        f"WHERE x.runner_id=?1 AND j.bot_id=x.bot AND {queued} AND {H.unheld_sql()} AND m.id=j.message_id "
        "AND m.sender_id=?2 AND m.kind='notice' "
        "AND ((t.status IN ('done','closed') "
        "AND (t.pipeline_id IS NOT NULL OR coalesce(json_extract(m.refs,'$.caused_by'),'') NOT LIKE 'human:%')) "
        "OR (m.body LIKE 'New task from %' AND m.recipient_id=t.owner_id "
        "AND json_extract(m.refs,'$.filed_in') IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM snoozes sz WHERE sz.task_id=t.id AND sz.ended_at IS NULL "
        "AND (sz.until_at IS NULL OR sz.until_at>?3)) "
        "AND NOT EXISTS (SELECT 1 FROM attempts fa WHERE fa.id=json_extract(m.refs,'$.filed_in') "
        "AND fa.state IN ('leased','running'))) "
        "OR (m.ref_wake='pr_checks_done' AND json_extract(m.refs,'$.pr_head') IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM task_links l WHERE l.task_id=t.id AND l.kind='pr' AND coalesce(l.state,'')<>'closed' "
        "AND coalesce(json_extract(l.detail,'$.head_sha'),'')<>'') "
        "AND NOT EXISTS (SELECT 1 FROM task_links l WHERE l.task_id=t.id AND l.kind='pr' "
        "AND lower(json_extract(l.detail,'$.head_sha'))=lower(json_extract(m.refs,'$.pr_head'))))) "
        "AND NOT EXISTS (SELECT 1 FROM job_recovery r WHERE r.job_id=j.id "
        "AND r.attempt_id=j.attempt_id AND r.decision='resume') "
        "AND NOT EXISTS (SELECT 1 FROM attempts ya WHERE ya.id=j.attempt_id AND ya.started_at IS NOT NULL "
        "AND ya.state='interrupted' AND json_extract(ya.result,'$.yielded'))"
    )


def suppress_notice(c, job, task_id, reason):
    """Cancel one queued Tico notice nothing needs any more: its job, its claim hold, its delivery mark, the status a
    stop left on its bot, and a job.suppress event. The claim does this for obsolete_notices_sql."""
    c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (job['id'],))
    bot_stops.clear_claim(c, job['id'], "Its run is no longer needed.")
    c.execute("UPDATE messages SET delivered_at=coalesce(delivered_at,?) WHERE id=?", (H.now(), job['message_id']))
    clear_stop_status(c, job)
    H.event(c, H.TICO_ACTOR, 'job.suppress', job['id'], {'reason': reason, 'task_id': task_id})
    task = H.task(c, task_id) if task_id else None
    if task and task.get("pipeline_id"):
        from . import task_wakes

        # A notice about an engine task that came after it ended: its history says so, once a day.
        made = c.execute("SELECT created_at FROM messages WHERE id=?", (job['message_id'],)).fetchone()
        task_wakes.arrived_after_end(c, task, str(made[0]) if made else "")


def request_stop(c, actor, aid, bot, detail):
    """Record a Stop on a live attempt as a person's Stop records it (Execution.stop): the stop names who asked, the
    runner learns of it on its next renewal (Execution.renew), asked for now, and an attempt.stop event says why."""
    from . import events

    c.execute("UPDATE attempts SET stop_requested_at=? WHERE id=?", (actor, aid))
    events.ask_renewals(c, bot)
    H.event(c, actor, "attempt.stop", aid, {"bot": bot, **detail})


def end_task_work(c, actor, task_id, status):
    """Closing a task stops the work on it (task_effects.moved calls this through H.stop_ended_work). Every queued run
    whose work is this task is
    canceled as an obsolete notice is (suppress_notice), and every leased or running turn on it is asked to stop as a
    person's Stop asks (request_stop). That turn's answer is then filed, not posted (complete). The turn that makes the
    close is never stopped: its run's token made the request (H.RUN). "Its work" is the task the claim reads for a
    message (work_task_id), so a notice that is only news about a task is not work on it. What its finished turns left
    running on their computer ends too (kept_sessions.tell_closed). Returns (turns stopped, runs canceled)."""
    if not (H._has_table(c, "jobs") and H._has_table(c, "attempts")):
        return 0, 0
    turn = H.RUN.get() or ""
    reason = f"Its task was {H.TASK_ENDED[status]}."
    queued = [
        dict(row)
        for row in c.execute(
            "SELECT j.id,j.bot_id,j.attempt_id,j.message_id,m.conversation_id FROM jobs j "
            "JOIN messages m ON m.id=j.message_id JOIN conversations cv ON cv.id=m.conversation_id "
            f"WHERE j.state='queued' AND {H.MESSAGE_TASK_SQL}=? ORDER BY j.created_at, j.id",
            (task_id,),
        ).fetchall()
    ]
    canceled = 0
    for job in queued:
        if _work_of(c, job["message_id"], job["conversation_id"]) == task_id:
            suppress_notice(c, job, task_id, reason)
            canceled += 1
    running = [
        dict(row)
        for row in c.execute(
            "SELECT a.id,a.bot_id,j.message_id,m.conversation_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
            "JOIN messages m ON m.id=j.message_id JOIN conversations cv ON cv.id=m.conversation_id "
            f"WHERE a.state IN ('leased','running') AND a.stop_requested_at IS NULL AND {H.MESSAGE_TASK_SQL}=?",
            (task_id,),
        ).fetchall()
    ]
    stopped = 0
    for turn_row in running:
        if turn_row["id"] == turn or _work_of(c, turn_row["message_id"], turn_row["conversation_id"]) != task_id:
            continue
        request_stop(c, actor, turn_row["id"], turn_row["bot_id"], {"task": task_id, "ended": status})
        stopped += 1
    kept_sessions.tell_closed(c, task_id)
    return stopped, canceled


def _work_of(c, message_id, conversation_id):
    """The task a queued or running message's work is on (work_task_id), as the claim reads it."""
    return work_task_id(H.message(c, message_id, include_deleted=True), H.conversation(c, conversation_id))


def _ended_work(c, message_id):
    """(task id, status) when a message's work is on a closed task, else None: work that end_task_work
    would have canceled had it still been queued at the close."""
    msg = H.message(c, message_id, include_deleted=True)
    task_id = msg and work_task_id(msg, H.conversation(c, msg["conversation_id"]))
    row = task_id and c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
    return (task_id, row["status"]) if row and row["status"] == "closed" else None


CLAIM_CONFIG_SQL = (
    f"SELECT {BS.CONFIG} AS config,{DRAINING_SQL.replace('a.bot', 'bc.bot')} draining "
    f"FROM bot_config bc {BS.JOIN} WHERE bc.bot=?"
)


# Stop and redirect (Execution._redirect_job) reads the caller's own job in this turn's conversation. jobs.message_id is
# UNIQUE, so each lookup is one index read. A Home or thread message reaches its bot as a Tico carrier, a job of its
# own: the carrier is found through its delivery to the bot (message_deliveries.carrier_id, indexed by recipient and
# message_id), then checked: a Tico notice that carries the message and is from the caller.
REDIRECT_TURN = (
    "AND (m.conversation_id=(SELECT om.conversation_id FROM jobs oj JOIN messages om "
    "ON om.id=oj.message_id JOIN attempts oa ON oa.job_id=oj.id WHERE oa.id=?) OR m.conversation_id IN "
    "(SELECT conversation_id FROM attempt_conversations WHERE attempt_id=?))"
)
REDIRECT_OWN_JOB = (
    "SELECT j.id,j.state FROM jobs j JOIN messages m ON m.id=j.message_id "
    "WHERE j.message_id=? AND j.bot_id=? "
    "AND CASE WHEN m.sender_id='keeper' THEN json_extract(m.refs,'$.from') ELSE m.sender_id END=? " + REDIRECT_TURN
)
REDIRECT_CARRIER_JOB = (
    "SELECT j.id,j.state FROM jobs j JOIN messages m ON m.id=j.message_id "
    "WHERE j.message_id=? AND j.bot_id=? AND m.sender_id='keeper' "
    "AND json_extract(m.refs,'$.carries')=? AND json_extract(m.refs,'$.from')=? " + REDIRECT_TURN
)
REDIRECT_CARRIERS = (
    "SELECT carrier_id FROM message_deliveries WHERE message_id=? AND recipient=? AND carrier_id IS NOT NULL"
)


# Active deferred-prompt context for claim() -> start_claimed(); a direct caller of start_claimed leaves it unset.
_CLAIM_PROMPT_CTX: contextvars.ContextVar[dict[str, object] | None] = contextvars.ContextVar(
    "_claim_prompt_ctx", default=None
)


ASK_LEFT_OUT = (
    "[Tico left these words out: they link something you cannot open. Ask whoever wrote them to say it without the "
    "link, or to share what it links.]"
)


def leave_out_unreadable_ask(c, who, answer, reader):
    """A task whose opening message or standing instructions link something its agent cannot open still starts: those
    words alone are left out, and the agent is told so. Refused whole, the task's every claim would be refused for good.
    The rest of the answer is still checked whole (privacy.require_payload)."""
    from .task_wakes import INSTRUCTIONS_HEAD

    attempt = answer["attempt"]

    def readable(words):
        try:
            privacy.require_payload(c, who, {"attempt_id": attempt["id"], "words": words}, reader)
        except Problem:
            return False
        return True

    task, message = attempt.get("task") or {}, attempt.get("message") or {}
    if (asked := task.get("request")) and not readable(asked):
        task["request"] = {**asked, "text": ASK_LEFT_OUT}
    if (told := task.get("instructions")) and not readable(told):
        task["instructions"] = ASK_LEFT_OUT
    # A task's first wake carries its instructions itself. Only they go: a claim may have put more after them (what was
    # queued behind this run, a note on what a stopped run already did), so they are found as they were sent.
    if INSTRUCTIONS_HEAD in str(message.get("body") or ""):
        sent = H.message(c, message["id"], include_deleted=True) or {}
        _, head, told = str(sent.get("body") or "").partition(INSTRUCTIONS_HEAD + "\n")
        if told and not readable(told):
            message["body"] = message["body"].replace(head + told, head + ASK_LEFT_OUT, 1)


def add_task_words(c, task, instructed):
    """What a task's run is told besides the message that woke it, read for its prompt: `task` gets its `request` and
    its `instructions`, in place, and the routine it came from is returned (None for any other task). A task has no
    description: what was asked is its first message (from whoever wrote it), and a routine's or a setup's working
    instructions reach its bot through the run, never the chat. `instructed`: the waking message carries them itself."""
    from . import task_wakes

    if asked := H.task_request(c, task["id"]):
        task["request"] = {"from": asked["from"], "text": asked["text"]}
    if not instructed and (told := task_wakes.instructions(c, task["id"])):
        task["instructions"] = told
    # The routine this task came from, so the bot knows its instructions are a standing text and not a person's ask.
    saved = c.execute(
        'SELECT s.id,s.title FROM schedule_occurrences o JOIN schedules s ON s.id=o.schedule_id WHERE o.task_id=?',
        (task['id'],),
    ).fetchone()
    if saved:
        from .routines import automation_of

        # Moved to an automation: that is what a change to its text goes to.
        moved = automation_of(c, saved["id"])
        return {**dict(saved), **({"automation": moved["id"]} if moved else {})}
    if task.get("routine"):
        # Upkeep an automation files (tasks.routine) is standing work too, with no schedule row behind it.
        return {"id": task["id"], "title": task.get("title") or ""}
    return None


class Execution:
    def __init__(self, store, auth):
        self.store, self.auth = store, auth
        # Set by create_app: onboarding gives a newly enrolled machine the bots nobody placed.
        self.runner_enrolled = None
        # Set by create_app: a readiness report finishes the go-lives that were waiting for this computer to get a
        # bot's repository (backend/go_live_routes.py finish_pending_go_live).
        self.readiness_reported = None
        self.served_at = None  # when this process last answered a runner (heartbeat, claim, attempt call)
        self.stall_lock = threading.Lock()
        self.stall_graces = []
        self.stall_seen = None
        # Attempt id -> {call: (runner id, arrived)}: its runner's renewals and event batches that reached this
        # process and have not landed, either still waiting for the write lock or failed on a busy database.
        self.calls = {}

    def refuse_in_rehearsal(self, what="Runners"):
        """A rehearsal (TICO_REHEARSAL=1) is a copy of real data: a computer that connected would run bots against its
        queue, so no runner enrols, reports in or takes work there (docs/install.md, "Rehearse a migration")."""
        if getattr(self.store.settings, "rehearsal", False):
            raise Problem(
                "rehearsal", what + " are off in a rehearsal: this server is a copy of real data and runs no bots", 409
            )

    def require_runner(self, who):
        self.refuse_in_rehearsal()
        if who.role != "runner":
            raise Problem("identity", "A registered runner is required", 403)

    def runner(self, c, who):
        self.require_runner(who)
        from .read_cache import one

        return one(c, H.RUNNER_SQL, (who.runner_id,))

    # In backend/execution_machines.py since task 4997 (M-2b): the same functions, bound here.
    waking = staticmethod(_machines.waking)

    def readable(self, c, who, conv):
        """Whether this person may read the conversation, not whether they may act on it.

        A leftover Tico-and-bot thread has no person in it, so there is no one's privacy
        to protect and the operator check is the whole authority. A conversation a person
        is in stays theirs.
        """
        from . import threads

        root = threads.root_of(c, conv)
        if threads.audience_of(root) != "entity" and not any(str(p).startswith("human:") for p in conv["participants"]):
            return True
        try:
            self.auth.conversation(c, who, conv["id"])
            return True
        except Problem:
            return False

    # In backend/execution_machines.py since task 4997 (M-2b): the same functions, bound here.
    awake = staticmethod(_machines.awake)
    issue_enrollment = _machines.issue_enrollment
    enroll = _machines.enroll
    heartbeat = _machines.heartbeat
    assigned = _machines.assigned
    assign = _machines.assign

    def grace_leases(self):
        """After a restart, leases that lapsed while the API was away get one more lease
        period: the runner may well still be working, and a truly gone one expires exactly
        as before, one period later."""
        with self.store.transaction() as c:
            until = H.shift(H.now(), seconds=self.store.settings.lease_seconds)
            rows = c.execute(
                "SELECT id,bot_id,lease_until FROM attempts WHERE state IN ('leased','running') AND lease_until<?",
                (H.now(),),
            ).fetchall()
            for row in rows:
                with isolated(c, "grace_leases", row["id"]):
                    c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (until, row["id"]))
                    H.event(
                        c,
                        H.TICO_ACTOR,
                        "attempt.lease-grace",
                        row["id"],
                        {"bot": row["bot_id"], "lapsed": row["lease_until"], "lease_until": until},
                    )
            return len(rows)

    def stalled(self, now):
        """True when this server has answered no runner for more than half a lease but less
        than STALL_MAX: a lease lapsing in that window is the server's doing, not the runner's,
        which is still renewing. A longer silence is a runner that is gone."""
        if not self.served_at:
            return False
        gap = (H.parse_ts(now) - H.parse_ts(self.served_at)).total_seconds()
        return self.store.settings.lease_seconds / 2 < gap <= STALL_MAX

    def stall_recovery(self, now):
        """Keep the original cutoff and deadline while bounded sweeps drain a stalled fleet.

        Contact may resume between chunks. An attempt that already received lease grace
        cannot receive stall grace again, and an undrained cohort expires at its fixed deadline.
        """
        with self.stall_lock:
            self.stall_graces = [g for g in self.stall_graces if g[2] > now]
            if self.stalled(now) and self.served_at != self.stall_seen:
                self.stall_seen = self.served_at
                self.stall_graces.append((self.served_at, now, H.shift(now, seconds=self.store.settings.lease_seconds)))
            return tuple(self.stall_graces)

    def record_contact(self, now):
        with self.stall_lock:
            self.served_at = now

    @contextmanager
    def calling(self, who, aid):
        """A runner's renewal or event batch for this attempt, from the moment it reached the server; yields that
        time. On a slow server the call can wait for the write lock longer than the lease itself: v0.4.14 held it
        for up to a minute and ended live turns "Computer lost" (Dev 612). Until the call lands, `expire` keeps the
        lease, and `renew` judges the lease by the call's arrival. A refusal (not the runner's, or a lease really
        lost) forgets it at once; a busy database's failure stays until the lease would have run out anyway."""
        arrived = H.now()
        if who.role != "runner" or not who.runner_id:
            yield arrived
            return
        call = object()
        with self.stall_lock:
            if sum(map(len, self.calls.values())) >= 4096:
                cutoff = H.shift(arrived, seconds=-self.store.settings.lease_seconds)
                for other in list(self.calls):
                    kept = {t: x for t, x in self.calls[other].items() if x[1] > cutoff}
                    if kept:
                        self.calls[other] = kept
                    else:
                        del self.calls[other]
            self.calls.setdefault(aid, {})[call] = (who.runner_id, arrived)
        try:
            yield arrived
        except Problem as e:
            if not e.retryable:
                self._landed(aid, call)
            raise
        except sqlite3.OperationalError as e:
            if not storage_error(e) and "locked" not in str(e) and "busy" not in str(e):
                self._landed(aid, call)
            raise
        except BaseException:
            self._landed(aid, call)
            raise
        else:
            self._landed(aid, call)

    def _landed(self, aid, call):
        with self.stall_lock:
            waiting = self.calls.get(aid, {})
            waiting.pop(call, None)
            if not waiting:
                self.calls.pop(aid, None)

    def still_calling(self, row, now):
        """When the latest call from this attempt's own runner that has not landed arrived, if within one lease."""
        cutoff = H.shift(now, seconds=-self.store.settings.lease_seconds)
        with self.stall_lock:
            times = [
                at
                for runner_id, at in self.calls.get(row["id"], {}).values()
                if runner_id == row["runner_id"] and at > cutoff
            ]
        return max(times) if times else None

    # In backend/execution_lapses.py since task 5097 (M-2c): the same functions, bound here.
    expire = _lapses.expire
    tell_held = _lapses.tell_held
    settle_unstarted = _lapses.settle_unstarted
    return_payer_claim = _lapses.return_payer_claim
    hand_back = _lapses.hand_back
    restore = _lapses.restore

    @staticmethod
    def mark_rejected(c, runner_id, runtime, reason, profile=None, bot=""):
        """Record the refusal now; the runner's next heartbeat repeats it and later lifts it. On a bot-keyed runtime with
        no profile (pi) the refused key is `bot`'s own, so only that bot is marked and the runtime's row
        is left as the runner reports it."""
        record = c.execute("SELECT readiness FROM runners_with_state WHERE id=?", (runner_id,)).fetchone()
        ready = readiness_document(record[0] if record else None)
        row = (ready.get("runtimes") or {}).get(runtime)
        if not isinstance(row, dict):
            return
        own = bool(bot) and not profile and bot_keyed(runtime)
        if profile or own:
            row = {}
        row.update(
            authenticated="rejected",
            rejected_at=H.now(),
            rejected_reason=reason[:300],
            detail=("Sign-in rejected: " + reason)[:500],
        )
        for name, entry in ready.get("bots", {}).items():
            if not isinstance(entry, dict) or entry.get("runtime") != runtime:
                continue
            if own:
                if name != bot:
                    continue
            elif entry.get("profile", "") != (profile or ""):
                continue
            entry["sign_in"] = "rejected"
            entry["ready"] = False
            entry["problems"] = [row["detail"]]
        if profile:
            report = c.execute(
                "SELECT runtimes FROM computer_profiles WHERE runner_id=? AND profile=?", (runner_id, profile)
            ).fetchone()
            if report:
                runtimes = json.loads(report[0] or "{}")
                runtimes[runtime] = {"signed_in": False}
                c.execute(
                    "UPDATE computer_profiles SET runtimes=?,updated_at=? WHERE runner_id=? AND profile=?",
                    (json.dumps(runtimes), H.now(), runner_id, profile),
                )
        runner_states.save(c, runner_id, readiness=json.dumps(ready))

    # In backend/execution_picking.py since task 4997 (M-2b): the same functions, bound here.
    candidate = _picking.candidate
    _candidate = _picking._candidate
    pick = _picking.pick
    held_answer = staticmethod(_picking.held_answer)
    claim_runner_status = staticmethod(_picking.claim_runner_status)
    held_starts = _picking.held_starts
    plan_claim = _picking.plan_claim
    company_waiter = _picking.company_waiter
    empty_claim = _picking.empty_claim
    idle_claim = _picking.idle_claim
    _idle_claim = _picking._idle_claim

    # In backend/execution_machines.py since task 4997 (M-2b): the same functions, bound here.
    stamp = _machines.stamp
    stamp_due = _machines.stamp_due
    contact = _machines.contact

    # In backend/execution_picking.py since task 4997 (M-2b): the same functions, bound here.
    maintenance_due = _picking.maintenance_due
    maintain = _picking.maintain

    def claim_checked(self, c, who, body, **options):
        """`claim`, its answer checked for the computer inside the claim's own write, before its lease commits.

        Room history the run no longer reads is left out (privacy.drop_unreadable_history), so one stale link never
        stops a chat. An answer still refused (the turn's own message names what its reader may not read) commits no
        lease: the claim is rolled back, its job waits on a claim hold (bot_stops.hold_job: backing off, with the
        reason on its bot's Needs-you item) and the computer is told to wait, so it never holds a lease it was not
        given and retries nothing hot."""
        c.execute("SAVEPOINT claim_privacy")
        answer = self.claim(c, who, body, **options)
        attempt = answer.get("attempt") if isinstance(answer, dict) else None
        try:
            try:
                privacy.require_payload(c, who, answer)
            except Problem:
                privacy.require_payload(c, who, privacy.drop_unreadable_history(c, who, answer))
        except Problem as refused:
            aid = attempt.get("id") if isinstance(attempt, dict) else None
            job = c.execute("SELECT job_id FROM attempts WHERE id=?", (aid,)).fetchone()
            c.execute("ROLLBACK TO claim_privacy")
            c.execute("RELEASE claim_privacy")
            reason = "privacy: " + refused.detail
            if job:
                bot_stops.hold_job(c, self.store.settings, job["job_id"], reason)
            return {"attempt": None, "waiting": reason}
        c.execute("RELEASE claim_privacy")
        return answer

    def claim(
        self,
        c,
        who,
        body,
        selected=None,
        *,
        prepared=False,
        notices_checked=False,
        maintained=False,
        failed=None,
        finance_for=None,
        prompt_ctx=None,
        replan=None,
    ):
        """`notices_checked`: the idle read found no obsolete notices before choosing this job. A fallback plan
        prepares a job too, but may have been needed precisely because there are notices to cancel.
        `maintained`: the claim route ran `maintain` in its own write before its read snapshot chose `selected`,
        so a job that expiry requeued was there to choose, and this write rechecks only that job.
        `failed`: the read snapshot's ClaimFaults (see candidate): the jobs and bots that raised there. They are held
        first; the claim then chooses under the lock as usual.
        `finance_for`: a list that gets the reader of the handed-out turn's Finance brief. The brief reads the ledger
        and bank feeds, seconds to minutes on a big company, so the claim route works it out after this write commits
        (brief.turn_start) and the attempt's `finance` is None here.
        `replan`: a list the claim route passes while it may still plan again. A `selected` job this write finds no
        longer eligible is added to it and the claim answers none at once, so the route scans the queue in a fresh read
        snapshot instead of here, under the write lock, and calls again with the same list."""
        failed = ClaimFaults() if failed is None else failed
        self.hold_failed(c, failed)
        runner = self.runner(c, who)
        if runner:
            note_claim(runner["id"], body)
        if not maintained:
            changes = c.total_changes
            self.maintain(c)
            if c.total_changes != changes:
                # Expiry can put a lapsed job back in the queue after the read snapshot chose:
                # choose afresh under this lock so it goes out now, not one poll later.
                selected, prepared = None, False
        now = H.now()
        self.record_contact(now)
        # A claim is contact too, and on a machine waking for a few seconds it is the first
        # contact: the heartbeat behind it is up to 15 s away. Recording the waking period here
        # is what keeps a brief wake from taking work on a stale one.
        # A claim is contact, and on a machine waking for seconds it is the only contact: its
        # heartbeat runs on a fifteen-second timer that a wake this short never reaches. Until
        # this was recorded, the next wake compared itself against a heartbeat from before the
        # sleep, read the gap as one long stretch of presence, and took the work.
        awake_since = self.stamp(c, who, runner, now)
        # Any Tico notice can sit queued after its task finishes. Suppress obsolete automatic
        # wakes of every kind, while preserving people's messages and explicitly resumed jobs.
        # A Tico notice of a person's own act still owes that person its answer (H._write_message).
        # A self-filed task left parked when its filing turn ended waits for its actual trigger instead.
        # One page a claim, however often it plans again.
        obsolete = (
            []
            if replan or (prepared and notices_checked)
            else c.execute(
                "SELECT j.id,j.bot_id,j.attempt_id,j.message_id,t.id AS task_id "
                + obsolete_notices_sql(c)
                + " ORDER BY j.created_at,j.id LIMIT ?",
                (who.runner_id, H.TICO_ACTOR, now, CLAIM_MAINTENANCE),
            ).fetchall()
        )
        for old in obsolete:
            if not prepared:
                selected = None
            suppress_notice(c, old, old['task_id'], 'Task finished or acted on before Tico\'s notice was delivered')
        company = org_turns.observe(c, self.store.settings, detailed=False)
        if company['at_stop']:
            return {'attempt': None, 'waiting': org_turns.REASON}
        if cloud_access.locked(c):
            return {"attempt": None, "paused": cloud_access.LOCKED}
        # A cloud machine reserved for a stop takes no new turn: checked under this write lock, which the stop's
        # reservation also takes, so a claim either finds it or has its turn out before it (cloud_machines.reserve).
        why, machine = self.claim_runner_status(c, who.runner_id)
        if why:
            return {"attempt": None, "paused": why}
        people_only, held = self.held_starts(c, who.runner_id)
        if held:
            return held
        if people_only and not prepared:
            selected = None  # chosen before the hold, perhaps not a person's; a prepared pick is rechecked as one below
        count = sum(start_places.live(c, who.runner_id).values())
        if count >= start_places.claim_limit(runner, body):
            return {"attempt": None}
        # A machine that has only just come back cannot be trusted with a 90 s lease yet.
        # Its work keeps its place in the queue and goes out once the machine is really up.
        if not self.awake(awake_since, now, runner["platform"]):
            return {"attempt": None}
        if oldest := self.company_waiter(c, who, body, runner, failed=failed):
            if oldest[0] != who.runner_id:
                return {'attempt': None, 'waiting': org_turns.REASON}
            selected, prepared = oldest[1], True
        # Selection scans the queue on a read connection. Recheck only that job's current eligibility under the writer
        # lock. A selected job that is no longer eligible here (the obsolete-notice loop above canceled it, or its
        # recheck refuses it) is dropped, and the claim takes the next candidate in this same call, passing over the
        # jobs it dropped. A claim drops at most CLAIM_PICKS, so it never loops; then it answers none, as before.
        passed = []
        # A bot to take off Base is always rechecked: its readiness and Base's load are read again under this lock.
        off_base = selected if isinstance(selected, dict) and selected.get("burst") else None
        prepared = prepared or off_base is not None
        for _ in range(CLAIM_PICKS):
            if prepared:
                # A pool computer's guests are rechecked like any computer's bots (`machine` leaves out those sent
                # home); a bot it takes off Base is rechecked as that one job (compute_pool.offer).
                row = (
                    self.candidate(
                        c,
                        who,
                        body,
                        runner,
                        **({"burst": off_base} if off_base else {"job_id": selected["id"]}),
                        people_only=people_only,
                        failed=failed,
                        machine=machine,
                    )
                    if selected is not None
                    else None
                )
            else:
                row = (
                    selected
                    if selected is not None
                    else self.candidate(
                        c, who, body, runner, people_only=people_only, failed=failed, skip=passed, machine=machine
                    )
                )
            raised = bool(failed)
            self.hold_failed(c, failed)
            if row is not None and self.obsolete_notice(c, who, row, now):
                # The obsolete-notice page above cancels CLAIM_MAINTENANCE at a time, and an obsolete notice is never
                # handed out: the claim passes over this one and takes the next.
                passed.append(row["id"])
                if replan is not None and prepared:
                    replan.append(row["id"])
                    return {"attempt": None}
                row, selected, prepared = None, None, False
                continue
            if replan is not None and prepared and selected is not None and row is None:
                replan.append(selected["id"])
                return {"attempt": None}
            if row is None and raised:
                # The job checked here was held just now: the next candidate is taken in this same claim.
                row = self.candidate(
                    c, who, body, runner, people_only=people_only, failed=failed, skip=passed, machine=machine
                )
                self.hold_failed(c, failed)
                if row is not None and self.obsolete_notice(c, who, row, now):
                    passed.append(row["id"])
                    row, selected, prepared = None, None, False
                    continue
            if row is not None or selected is None:
                break
            passed.append(selected["id"])
            selected, prepared = None, False
        if row is None and people_only:
            return self.held_answer(c, who.runner_id)
        self.hold_failed(c, failed)
        if not row:
            return self.empty_claim(c, runner, body.bot)
        # The job's preparation runs in a savepoint of its own. An error rolls back its writes: a check of one bot
        # passes that bot over, and a job's own error holds the job. The claim takes the next candidate until
        # CLAIM_HOLDS jobs are held. A team's check and a storage error fail the claim, as they always did. A job the
        # start cancels (unreadable now, or the engine holds its wake) is passed over the same way: the work queued
        # behind it starts in this call, never a whole poll later. At most CLAIM_PICKS are dropped so.
        dropped = 0
        while True:
            c.execute("SAVEPOINT claim_start")
            token = _CLAIM_PROMPT_CTX.set(prompt_ctx) if prompt_ctx is not None else None
            try:
                if prompt_ctx is not None:
                    prompt_ctx.clear()
                answer = self.start_claimed(c, who, body, runner, row, company)
            except Exception as exc:
                scope = shared_scope(exc)
                burst = isinstance(row, dict) and row.get("burst")
                if not c.in_transaction or storage_error(exc) or (scope == "team" and not burst):
                    raise
                c.execute("ROLLBACK TO claim_start")
                c.execute("RELEASE claim_start")
                if burst:
                    report("burst", row["id"], exc)
                    passed.append(row["id"])
                    dropped += 1
                    if dropped >= CLAIM_PICKS:
                        return {"attempt": None}
                elif scope:
                    failed.bot(row["bot_id"], exc)
                else:
                    report("claim", row["id"], exc)
                    failed.job(row["id"], type(exc).__name__)
                self.hold_failed(c, failed)
                if failed.full():
                    return {"attempt": None}
                row = self.pick(
                    c, who, body, runner, now, people_only=people_only, failed=failed, passed=passed, machine=machine
                )
                if not row:
                    return {"attempt": None}
                continue
            finally:
                if token is not None:
                    _CLAIM_PROMPT_CTX.reset(token)
            payer_wait = answer.pop("payer_wait", "")
            burst_wait = answer.pop("burst_wait", False)
            finance_refused = answer.pop("finance_refused", False)
            finance_reader = answer.pop("finance_reader", None)
            limited = answer.pop("limited", None)
            if payer_wait or burst_wait:
                c.execute("ROLLBACK TO claim_start")
            elif finance_refused:
                c.execute("ROLLBACK TO claim_start")
                finance_run_hold(c, row["bot_id"], row["id"])
            elif limited:
                # A rate limit defers the run: nothing its preparation wrote stays, and the job is held behind a
                # visible `limited` hold until the window has room (limits.defer_job), never canceled.
                c.execute("ROLLBACK TO claim_start")
                limits.defer_job(c, row, limited[0], task_id=limited[1])
                H.event(
                    c, H.TICO_ACTOR, "job.deferred", row["id"], {"action": limited[0].action, "until": limited[0].until}
                )
            if payer_wait:
                answer["waiting"] = payer_wait
            c.execute("RELEASE claim_start")
            if (answer.pop("dropped", False) or payer_wait or burst_wait) and dropped < CLAIM_PICKS:
                dropped += 1
                passed.append(row["id"])
                row = self.pick(
                    c, who, body, runner, now, people_only=people_only, failed=failed, passed=passed, machine=machine
                )
                if not row:
                    return answer
                continue
            if answer.get("attempt"):
                # The run is handed out: its bot's check back-off and Health finding are cleared from what the claim read
                # (no statement when there are none). The job's own hold waits for its start (`started`): the prompt is
                # still to be built and read, and a refusal there counts on from it.
                bot = row["bot_id"]
                if failed.open_holds.get((holds.CLAIM_ERROR, "bot", bot, bot)):
                    holds.release(c, holds.CLAIM_ERROR, "bot", bot, actor=H.TICO_ACTOR, how="probe_passed")
                if finance_for is not None and finance_reader and not (payer_wait or burst_wait or finance_refused):
                    finance_for.append(finance_reader)
            return answer

    def start_claimed(self, c, who, body, runner, row, company=None):
        """The preparation of the job a claim hands out: its turn, attempt, inputs and hand-out. The claim runs it in a
        savepoint of its own (claim), so an error here rolls back only this job's writes. `company`: the company's turn
        levels as this same write observed them (org_turns.observe), before this turn."""
        msg = H.message(c, row["message_id"])
        from . import threads

        if (
            not msg
            or not job_message_readable(c, row["bot_id"], msg)
            or not threads.still_addressed(c, msg, "bot:" + row["bot_id"])
        ):
            c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (row["id"],))
            threads.moot_delivery(c, msg, "bot:" + row["bot_id"])
            threads.replace_note_wake(c, msg, "bot:" + row["bot_id"])
            H.event(c, H.TICO_ACTOR, "job.suppress", row["id"], {"reason": "unreadable"})
            return {"attempt": None, "dropped": True}
        from . import task_wakes

        if not task_wakes.may_start(c, row["message_id"]):
            # The engine canceled its wake: the bot has no turn on the task now, or the task ended or is snoozed. The
            # never-stuck check writes a lost wake again for a bot that still has a turn; how many runs a task gets is
            # the `task.auto_run` limit's, charged below.
            clear_stop_status(c, row)
            H.event(c, H.TICO_ACTOR, "job.suppress", row["id"], {"reason": "no_turn"})
            return {"attempt": None, "dropped": True}
        # The bot's budget and back-off: an error in them passes the bot over, and holds no run.
        with shared_check():
            if turn_budgets.enforce(c, self.store.settings, row, msg):
                return {"attempt": None}  # the bot is over its run budget: held now, its queue kept
            if not (H.typed_by_person(msg) and not row["attempt_id"]) and run_failures.refuses(c, row["bot_id"]):
                return {"attempt": None}  # held for failed runs and its next try is not due, or another took it
        burst = row.get("burst") if isinstance(row, dict) else None
        live_ref = turn_meeting(msg, row["bot_id"])
        if burst and live_ref:
            return {"attempt": None, "burst_wait": True}
        # A guest living on a pool computer: a turn only Base runs (a task's, a call's, a routed personal plan's, or
        # any once a placement rule forbids it there) sends the bot back to Base, where the same job is claimed. It is
        # never canceled for where the bot happens to be.
        if not burst and compute_pool.base_only(c, self.store.settings, runner, row):
            compute_pool.send_home(c, who.runner_id, row["bot_id"], "ineligible")
            return {"attempt": None, "dropped": True}
        voice_call = live_ref.get("voice_call") if live_ref else None
        caps = json.loads(runner["capabilities"] or "[]")
        if voice_call:
            standing = CH.calls().standing(c, voice_call, row["bot_id"], row["id"])
            if not standing or CH.VOICE_CAPABILITY not in caps:
                c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (row["id"],))
                if standing:
                    CH.calls().dispatch_pending(c, standing["live_meeting_id"], row["bot_id"])
                return {"attempt": None, "dropped": True}
        elif live_ref:
            meeting_claim = CH.calls().claim_turn(
                c,
                live_ref.get("meeting_id"),
                live_ref.get("turn_id"),
                row["bot_id"],
                auth=self.auth,
                job="job:" + row["id"],
            )
            if meeting_claim["status"] != "claimed":
                return {"attempt": None}
        conv = H.conversation(c, msg["conversation_id"])
        work_tid = work_task_id(msg, conv)
        task = H.task(c, work_tid) if work_tid else None
        if task and task["owner_id"] == "bot:" + row["bot_id"] and row["bot_id"] != self.store.settings.assistant_bot:
            # A bot's task filed before task rooms moves to its own room now; this turn's message stays put.
            # The Assistant's stay in the person's own room, where its turns act for that person.
            task = H.give_task_room(c, task)
        from .shared_bots import follow

        followed = follow(c, row["bot_id"], json.loads(BS.one(c, row["bot_id"])[0]))
        followed = meeting_model(c, self.store.settings, followed, row["bot_id"], who.runner_id, row["id"], live_ref)
        task_id = task["id"] if task else None
        check = check_models.of(c, task_id, row["bot_id"]) if task_id else None
        followed, model_record = job_model(
            c, self.store.settings, followed, row["bot_id"], who.runner_id, row["id"], task_id, conv["id"], check
        )
        # What really runs this turn: the task's or check's model, or the bot's own after a fallback. A change to
        # the bot's model while the turn is out is told from an effort change by these (ran_another_model).
        record = providers.load(c, self.store.settings)
        handed = providers.bot_choice(c, self.store.settings, followed, record)
        config = providers.fill(record, followed)
        bot = row["bot_id"]
        paid_tools = agent_subscriptions.picks(c, bot) if bot != relationship_runs.BOT else {}
        source = source_continuation(c, row["id"])
        # Read beside `source`, in the snapshot that already holds it: this claim's own attempt never continues itself.
        prior = continuation_run(c, row["id"])
        if paid_tools and (held := continuation_payer(c, runner, bot, source, row["id"])):
            return {"attempt": None, "payer_wait": held.reason}
        payment = (
            None
            if bot == relationship_runs.BOT
            else agent_subscriptions.for_runner(c, runner, bot, config, job=row["id"])
        )
        if burst and not compute_pool.allowed_payment(c, payment):
            return {"attempt": None, "burst_wait": True}
        subscribed = []
        if payment is not None:
            if not payment.subscription:
                return {"attempt": None, "payer_wait": payment.reason}
            config = dict(config, fallback={"off": True})
            for key in ("gateway_fallback", "automatic_fallbacks", "primary_held"):
                config.pop(key, None)
            subscribed = [agent_subscriptions.claim_entry(str(handed[0]), payment)]
        voice_reply = False
        if live_ref and CH.calls().is_voice(c, live_ref.get("meeting_id")):
            spec = CH.calls().voice_model(handed[1])
            if voice_call and spec and not CH.calls().accepts_runner(spec, caps):
                c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (row["id"],))
                CH.calls().dispatch_pending(c, live_ref["meeting_id"], row["bot_id"])
                return {"attempt": None, "dropped": True}
            voice_reply = True
            config = {
                **{
                    k: v
                    for k, v in config.items()
                    if k not in ("gateway_fallback", "automatic_fallbacks", "primary_held")
                },
                "fallback": {"off": True},
                "voice_requires_subscription": True,
            }
            if (
                not spec
                or gateway_connection.is_tico(handed[1])
                or "model_subscriptions_v1" not in caps
                or not any(
                    entry["runtime"] == handed[0]
                    and model_subscriptions.KINDS[entry["subscription"]["kind"]]["billing"] == "subscription"
                    for entry in subscribed
                )
            ):
                turn = c.execute(
                    "SELECT * FROM live_meeting_turns WHERE id=? AND meeting_id=? AND bot=?",
                    (live_ref.get("turn_id"), live_ref["meeting_id"], row["bot_id"]),
                ).fetchone()
                if turn:
                    CH.calls().drop_turn(c, turn["meeting_id"], turn, "voice_requires_subscription")
                c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (row["id"],))
                return {"attempt": None, "dropped": True}
        lane = job_lane(c, row["bot_id"], followed, msg, conv)
        relationship = relationship_runs.queued_scope(row["bot_id"], msg, conv)
        if row["bot_id"] == relationship_runs.BOT and not relationship_runs.claimable(c, self.auth, relationship):
            c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (row["id"],))
            H.event(c, H.TICO_ACTOR, "job.suppress", row["id"], {"reason": "relationship_unreadable"})
            return {"attempt": None, "dropped": True}
        # The rate limits, charged last, by the run's own id: the bot's per-minute pace and the task's automatic runs
        # (turn_budgets.charge). Over one, the claim defers the job (`limited`) and takes the next.
        aid = H.new_id()
        charge_task = task_wakes.charged_task(c, row["message_id"])
        charged = turn_budgets.charge(c, row, msg, aid, charge_task)
        if isinstance(charged, limits.Limited):
            return {"attempt": None, "dropped": True, "limited": (charged, charge_task)}
        generation = row["generation"] + int(burst is not None)
        token = secrets.token_urlsafe(32)
        until = H.shift(H.now(), seconds=self.store.settings.lease_seconds)
        woke, trigger_source = run_triggers.of_message(msg)
        # What woke the job and how the release policy let it go: starting the turn changes none of these.
        job = c.execute(
            "SELECT wake_class,hold_until,release,released,attempt_id FROM jobs WHERE id=?", (row["id"],)
        ).fetchone()
        turn = H.turn_start(
            c,
            H.TICO_ACTOR,
            row["bot_id"],
            attempt_id=aid,
            trigger="task" if task else msg["kind"],
            message_id=msg["id"],
            # The task may_start admitted the run for (task_wakes.message_task): a carrier's run is the carried
            # message's task's, even in another task's conversation, so it is counted for that task.
            task_id=task_wakes.message_task(c, msg["id"]) or (task["id"] if task else None),
            trigger_kind=woke,
            trigger_source=trigger_source,
            purpose=run_triggers.purpose_of(msg, row["bot_id"], woke),
            rule_id=wake_rule_engine.claimed_rule(msg, job),
            lease={
                "job_id": row["id"],
                "runner_id": who.runner_id,
                "generation": generation,
                "token_hash": digest(token),
                "state": "leased",
                "lease_until": until,
                "lane": lane,
            },
        )
        aid = turn["id"]
        if self.refuse_unreadable(c, row, msg, aid):
            return {"attempt": None, "dropped": True}
        # Below the warning with this turn counted too, the claim's own observation still holds: no incident opens or
        # ends, the stop (never below the warning) is not reached, and that observation left no waiter.
        roomy = company is not None and company["in_use"] + 1 < company["warning"]
        admitted = {}
        if body.start_places:
            # Decided now, under this write lock: granted a place while the computer holds fewer than its turn limit. A turn
            # past the limit is leased (it counts toward live_limit) and holds no place until one frees.
            admitted = start_places.admit(c, aid, runner, None if roomy else self.store.settings)
        if burst:
            from . import cloud_machines

            if (
                not admitted.get("reserved")
                or cloud_machines.held(c, who.runner_id)
                or not compute_pool.move(c, burst, generation)
            ):
                return {"attempt": None, "burst_wait": True}
        c.execute('DELETE FROM org_turn_waits WHERE job_id=?', (row['id'],))
        from . import run_diagnostics

        run_diagnostics.touch(c, aid, "leased")
        c.execute("UPDATE jobs SET state='leased',attempt_id=? WHERE id=?", (aid, row["id"]))
        task_reads.run_moved(c, aid)
        if not roomy:
            org_turns.observe(c, self.store.settings, detailed=False)
        # What woke this turn, the bot's profile and how the release policy let it go, for its run record
        # (backend/wake_presets.py). A job released to fork the bot's latest session names it to a runner that can.
        fresh_recovery = compute_pool.fresh_recovery(job)
        paused = wake_presets.paused(c, job)
        fork = (
            wake_presets.fork_source(c, row["id"], row["bot_id"], runner["id"])
            if not fresh_recovery and not paused and runner_forks(runner)
            else None
        )
        fork_thread = fork["thread_id"] if fork and fork_source_current(c, row["bot_id"], config, fork) else None
        fresh_session = fresh_recovery or (
            not paused
            and runner_starts_fresh(runner)
            and wake_presets.fresh_session(job, stale_fork=bool(fork and not fork_thread))
        )
        wake = wake_presets.record(c, job, msg, row["bot_id"], forked=bool(fork_thread))
        if burst:
            from . import cloud_machines

            wake["burst"] = True
            if cloud_machines.burst_managed(c, who.runner_id):
                wake["burst_readiness"] = compute_pool.checkout_readiness(runner["readiness"], row["bot_id"])
        c.execute(
            "UPDATE attempts SET wake=?,handed_runtime=?,handed_model=? WHERE id=?", (json.dumps(wake), *handed, aid)
        )
        c.execute("INSERT OR IGNORE INTO attempt_conversations VALUES(?,?)", (aid, conv["id"]))
        thread_bot_digest.grant(c, aid, msg)
        task_models.handed(c, aid, task["id"] if task else None, model_record)
        held = None
        if payment is not None:
            assert payment.subscription
            login_holds.take_probe(
                c, "", login_holds.subscription_login(payment.subscription["id"]), config["runtime"], row["id"]
            )
            if check and task:
                check_models.handed(c, aid, task["id"], check)
        elif source:
            login_holds.take_probe(
                c,
                who.runner_id,
                login_holds.canonical(c, who.runner_id, source["profile"], source["runtime"]),
                source["runtime"],
                row["id"],
            )
        elif check:
            check_models.handed(c, aid, task["id"], check)
        elif not voice_reply and primary_hold(
            c, self.store.settings, who.runner_id, row["bot_id"], followed, row["id"]
        ):
            # Its login is held and the claim let it through for its fallback (login_refusal): the runner starts the
            # turn there and never tries the held login. A fallback login whose own hold just ended gets this job as
            # its one probe.
            held = login_holds.get(c, *login_key(c, self.store.settings, who.runner_id, row["bot_id"], followed))
            moved = fallback_choice(c, self.store.settings, who.runner_id, row["bot_id"], followed, row["id"])
            if moved:
                profile, runtime = moved
                login_holds.take_probe(c, who.runner_id, profile, runtime, row["id"])
        else:
            # After a hold on the bot's login ends, the first job to start on it is the window's one probe.
            login_holds.take_probe(
                c, *login_key(c, self.store.settings, who.runner_id, row["bot_id"], followed), row["id"]
            )
        # The company's models choice: the Gateway while the bot's subscription is not signed in here, and the
        # Gateway as its last fallback, on a computer that can run it (backend/models_preset.py).
        readiness = readiness_document(runner["readiness"])
        here = runner_readiness.local_sign_ins(readiness)
        if relationship:
            here = relationship_readiness(here)
        here = model_subscriptions.covered(here, [x["runtime"] for x in subscribed])
        if "codex" in paid_tools and handed[0] != "codex" and agent_subscriptions.CAPABILITY in caps:
            shell = agent_subscriptions.resolve(c, bot, "codex", "", enforce_live_limit=False)
            if shell and shell.subscription and model_subscriptions.for_shell(c, shell.subscription, runner["id"]):
                subscribed.append({"runtime": "codex", "subscription": shell.subscription, "delivery": "shell"})
        # Its tier (Medium unless its bot.yaml `gateway:` says otherwise) is looked up only when a turn would use it.
        tier = lambda: models_preset.model_for_bot(c, self.store.settings, row["bot_id"], followed)
        # The Gateway when its plans here run out only where this computer falls back to it (its own switch).
        plans_out = False
        # First, so the paid-by and Gateway fallbacks below see only fallbacks this computer's runner can run.
        config = without_unknown_fallback(config, readiness)
        if payment is None and not voice_reply:
            config = models_preset.main_config(record, here, config, tier, plans_out)
            if paid_tools:
                config = restrict_fallbacks(config, paid_tools, caps)
            config = models_preset.with_gateway_fallback(
                record,
                here,
                config,
                tier,
                falls_back=models_preset.computer_falls_back(c, runner["id"]),
            )
        # A setup draft's work, and any agent's before the owner of a company a setup file made connects a plan, runs on
        # a connected plan or API key, never on Gateway credit: the turn as it would be handed out, with no Gateway
        # fallback; one still on the Gateway is not handed out and stays queued. The assistant runs setup itself.
        needs_plan = ""
        if setup_drafts.status(c, task_id):
            needs_plan = setup_drafts.DRAFT_NEEDS_PLAN
        elif row["bot_id"] != self.store.settings.assistant_bot and setup_drafts.plan_owed(c):
            needs_plan = setup_drafts.NEEDS_PLAN
        if needs_plan:
            config = setup_drafts.no_gateway(config)
            if setup_drafts.on_gateway(config, check):
                return {"attempt": None, "payer_wait": needs_plan}
        if config.get("waiting_for_sign_in") or check and gateway_connection.is_tico(check.get("model")):
            # Moved to the Gateway for this turn, or a check on a Tico model: after a hold on it ends, this is the
            # Gateway's one probe.
            login_holds.take_probe(c, runner["id"], login_holds.GATEWAY, login_holds.GATEWAY_RUNTIME, row["id"])
        config = gateway_admit(c, runner["id"], config, row["id"])
        if burst and not compute_pool.ready(runner, burst, config):
            return {"attempt": None, "burst_wait": True}
        if finance_run_hold(c, row["bot_id"], row["id"]):
            return {"attempt": None, "finance_refused": True}  # a Finance budget at its cutoff refuses the run
        # Past every gate that drops the job or puts it back: a held bot's one try is spent on this run, not on a job
        # the claim passed over (refuses let it through above).
        with shared_check():
            run_failures.take_probe(c, row["bot_id"], row["id"])
        config = models_preset.with_gateway_inputs(config)
        # Where it compacts: its own size, or its model's default when none is saved (providers.compact_default).
        config = providers.with_compact_default(config)
        if held:
            config = {**config, "primary_held": held.get("until") or H.now()}
        # The thread's last run failed on a prompt too large to send: this one compacts its session before it runs, once
        # (backend/run_failures.py). An older runner ignores it, fails the same way, and the next run starts anew.
        if run_failures.take_compact(c, row["bot_id"], conv["id"], aid):
            config = {**config, "compact_first": True}
        # A stateless bot (the Rules Owner): its runner starts each task fresh, reads and keeps no memory (hubdb.stateless).
        if H.stateless(followed):
            config = {**config, "stateless": True}
        if relationship:
            config = {**config, "stateless": True, "fallback": {"off": True}}
        gateway_connection.hand_out(c, aid, config)
        # The room's recent page. The runner forwards only what arrived since the bot last
        # answered; the bot reads further back itself with `tico conversation show` when it wants to. The
        # hub keeps no pointer to the bot's session and rebuilds nothing on its behalf.
        epoch = c.execute(
            "SELECT epoch,updated_at FROM session_epochs WHERE conversation_id=?", (conv["id"],)
        ).fetchone()
        bot_epoch = c.execute("SELECT epoch FROM bot_session_epochs WHERE bot=?", (row["bot_id"],)).fetchone()
        # A sub-thread's turn continues its root's session (clients/sessions.py root keys), so the epoch that clears
        # that session is the root's: a Clear on the chat starts its sub-threads' next turn anew too.
        root_id = conv.get("root_id") or conv["id"]
        session_epoch = (
            epoch
            if root_id == conv["id"]
            else c.execute("SELECT epoch FROM session_epochs WHERE conversation_id=?", (root_id,)).fetchone()
        )
        bot_who = Identity("bot:" + row["bot_id"], "bot", attempt_id=aid)
        if relationship:
            if context := relationship_runs.wake_context(c, self.auth, bot_who, relationship):
                msg = {**msg, "body": msg["body"] + "\n\n" + context}
        conversation = thread_payload(c, conv, msg)
        principal = (
            conv.get("owner_id")
            if conv.get("scope") == "personal"
            else msg["sender_id"]
            if str(msg["sender_id"]).startswith("human:")
            else None
        )
        root = None
        instructed = False
        if task:
            from . import task_wakes

            # Its request, instructions and routine are read outside this write (add_task_words, _assemble_prompt). A
            # run started by the wake that carries the instructions reads them there; any later run is given them with
            # the task. Asked here, before a resume adds other messages' words to this one's body.
            instructed = task_wakes.INSTRUCTIONS_HEAD in str(msg.get("body") or "")
            task = {k: v for k, v in task.items() if k != "body"}

            # Its related tasks the bot may open (kind, direction, title, status); one it may not
            # open is left out without a trace.
            def readable(other):
                try:
                    self.auth.task_row(c, bot_who, other)
                    return True
                except Problem:
                    return False

            if check:
                task["check"] = {k: check[k] for k in ("runtime", "model", "role")}
            goal = task_goal(c, row["bot_id"], followed, task)
            if goal:
                # Worked as a goal: the runner tells the bot to keep at it until the objective holds.
                task["goal"] = goal
            # The task whose session and worktree this turn continues (H.session_root); the runner keys on it.
            task["session_task_id"] = session_task_id(c, row["bot_id"], followed, task["id"])
            root = H.task_untagged(c, task["session_task_id"]) if task["session_task_id"] != task["id"] else None
            if root and readable(root):
                # The checkpoint lives on the root: a fresh session starts from where the root stood.
                kept = root.get("checkpoint") if not root.get("checkpoint_blocked") else None
                task.update(
                    {
                        "checkpoint": kept,
                        "checkpoint_at": root.get("checkpoint_at") if kept else None,
                        "checkpoint_by_id": root.get("checkpoint_by_id") if kept else None,
                    }
                )
            else:
                root = None
            own_room = conv and conv.get("kind") == "task" and conv.get("task_id") == task["id"]
            from .chat_goals import clear_task_goal, task_goal_row

            if own_room and not goal and task.get("owner_id") == "bot:" + row["bot_id"]:
                # goal:off, or the bot's task_goal turned off: the goal Tico set for the task ends. Only the
                # owner's turn decides that: task_goal is None for any other bot, such as the requester answering
                # in the room, and its turn says nothing about the owner's goal.
                clear_task_goal(c, conv)
            if (
                goal
                and own_room
                and lane != sessions.MAIN_LANE
                and task.get("session_task_id", task["id"]) == task["id"]
            ):
                # Its own session runs it as the harness's native goal; the runner sets it once per session.
                native = task_goal_row(c, self.auth, conv, row["bot_id"], task, goal["objective"])
                if native:
                    task["goal"] = {**goal, "goal_id": native["id"]}
        recovery = (
            c.execute(
                "SELECT * FROM job_recovery WHERE job_id=? AND attempt_id=? AND decision='resume'",
                (row['id'], row['attempt_id']),
            ).fetchone()
            if row['attempt_id']
            else None
        )
        if recovery:
            msg = {
                **msg,
                'body': msg['body']
                + '\n\nOperator recovery instructions ('
                + recovery['actor']
                + '):\n'
                + recovery['note'],
            }
        if task and recovery and not card_slot.of(row):  # a slot's run carries its own job alone
            msg = self.fold_behind(c, row, aid, msg, task["id"], followed, lane)
        # The model's capacity stopped this job's turn after it acted: the runner continues that same thread, or holds
        # the run for review when it no longer has it (runner-rs/src/execute.rs CONTINUE_LOST).
        if source:
            continue_thread = "" if payment is not None else source["thread_id"]
        else:
            continue_thread = prior["thread_id"] if prior else None
        if continue_thread:
            msg = {
                **msg,
                'body': msg['body']
                + (
                    CONTINUE_NOTE
                    if capacity_continuation(c, row['id'])
                    else '\n\nTico: continue the same saved session after the source interruption. Check prior work and finish only what remains.'
                ),
            }
        elif (
            not voice_call
            and not (msg.get("refs") or {}).get("command")  # a command reaches the harness word for word
            and wake_presets.paused_before(c, job["attempt_id"])
        ):
            msg = {
                **msg,
                'body': msg['body']
                + '\n\nTico: your last turn on this was paused partway by an update. Check what it already did and finish only what remains.',
            }
        # A bot limited to one task (scoped_sql) carries only that task's work: its waiting notes stay where they are
        # for a run after the scope is released.
        scope = claim_scope(c, row["bot_id"])
        making_page = (msg.get("refs") or {}).get("make_page")
        # Quiet notes ride along with whatever woke the bot: every note waiting for this bot, each with when it was
        # sent, so the run can tell yesterday's from this morning's.
        notes = []
        if getattr(body, "next_run", False) and not (check or scope or making_page or voice_call or relationship):
            from . import bot_to_bot
            from . import threads

            # A deferred thread note goes only while the bot still reads its source (a lost one is canceled here), and
            # only into a session inside its source's boundary: one that does not fit waits, and its own thread gets a run.
            waiting, left = threads.notes_for_run(
                c, "bot:" + row["bot_id"], conv, (conversation or {}).get("audience_class")
            )
            threads.wake_note_threads(c, "bot:" + row["bot_id"], left)
            for item in waiting:
                c.execute("UPDATE notes SET carried_by=? WHERE id=?", (aid, item["id"]))
            # A bot's message that waited for this run is read now; a backlog past one run's notes gets a run of its own.
            for item in bot_to_bot.carried(c, waiting, H.now()):
                notes.append(
                    {
                        "id": item["id"],
                        "from": item["from_actor"],
                        "sent": item["created_at"],
                        "text": item["body"],
                        **({"message": item["message_id"]} if item.get("message_id") else {}),
                    }
                )
            if waiting:
                bot_to_bot.continue_backlog(c, row["bot_id"], skip=[item["id"] for item in left])
            if notes:
                H.event(c, H.TICO_ACTOR, "note.carried", aid, {"bot": row["bot_id"], "notes": [n["id"] for n in notes]})
        # What was deferred to this turn (backend/delivery.py): the session's comments and messages, written out in the
        # prompt since the history page may not reach them, and the deferred notes above. Their deadlines are met.
        from . import delivery

        deferred_ids = set()
        deferred = (
            ""
            if making_page or voice_call or relationship
            else delivery.summary(
                delivery.carried(
                    c,
                    row["bot_id"],
                    aid,
                    [conv["id"], (task or {}).get("conversation_id")],
                    [item["id"] for item in notes],
                    job=row["id"],
                    current=msg["id"],
                    message_ids=deferred_ids,
                ),
                notes=len(notes),
            )
        )
        # The mailboxes this turn may ask its runner for mail access to (backend/modules/channels/mail/mailbox_access.py): the bot's own, or
        # for a person's own Assistant turn, exactly that person's.
        from . import channel_hooks

        # The Assistant's voice session in a call that is its person's alone, or its turn's own job on a runner with no
        # resident voice, is pinned to them first, so the whole claim (mail, Finance, its snapshot) reads as them.
        call_pinned = bool(live_ref and rooms.pin_call_lease(c, aid, row["id"]))
        acting = None
        if row["bot_id"] == self.store.settings.assistant_bot:  # no other bot's turn acts for a person
            attempt_row = c.execute("SELECT * FROM attempts WHERE id=?", (aid,)).fetchone()
            acting = self.auth.assistant_principal(c, attempt_row) if attempt_row else None
        if making_page and acting is None:
            raise Problem("forbidden", "The person can no longer run this page request", 403)
        if making_page:
            # Receipts outlive the lease and must retain the person whose rights admitted this request.
            c.execute("UPDATE attempts SET acting_person=? WHERE id=?", (acting.actor, aid))
        mail_levels = {} if relationship else channel_hooks.mail().levels_for(c, acting or ("bot:" + row["bot_id"]))
        # The kind of MCP caller the turn's token is (backend/mcp.py caller_kind, as its own requests resolve it:
        # the person a person's own Assistant turn acts for, else the bot): an agent Tico runs is listed no tools, so
        # its runner starts no Tico MCP server for the turn (`hub_mcp: false`).
        from . import mcp as hub_mcp

        hub_mcp_off = hub_mcp.packs_for_caller(hub_mcp.caller_kind(self.auth, acting or bot_who)) == []
        subscriptions = model_subscriptions.hand_out(c, aid, subscribed, who.runner_id)
        parked = c.execute("SELECT onboarding_state FROM bot_config WHERE bot=?", (row["bot_id"],)).fetchone()
        from .chat_goals import current
        from . import pipeline_notes

        make_page_task = self.auth.task(c, acting or bot_who, making_page["task"]) if making_page else None
        chat_goal = None if making_page or relationship else current(c, conv["id"])
        if chat_goal and chat_goal["bot"] != row["bot_id"]:
            # Another bot's turn in the room (the requester answering) works without the owner's goal.
            chat_goal = None
        # A command's turn is only what the person wrote (runner-rs/src/prompt.rs build), and a goal control sends the
        # harness its objective, not the prompt (runner-rs/src/execute.rs start_turn): neither is offered notes.
        said = (msg.get("refs") or {}) if msg else {}
        typed = bool(said.get("command") or said.get("goal_action"))
        learned_here = pipeline_notes.for_task(c, task) if task and not relationship and not typed else {}
        if learned_here:
            # The run's record says which lists its claim carried (backend/run_triggers.py `notes_offered`).
            c.execute(
                "INSERT INTO attempt_notes(attempt_id, offered) VALUES(?,?) "
                "ON CONFLICT(attempt_id) DO UPDATE SET offered=excluded.offered",
                (aid, ",".join(learned_here)),
            )
        wire_config = rooms.session_config(conv, row["bot_id"], config)
        session_fence = None
        moved_key = None
        moved_checkpoint_at = None
        if not (
            continue_thread
            or relationship
            or making_page
            or voice_call
            or (not task and sessions.stateless(wire_config))
        ):
            key = computer_session_key(
                wire_config, row["bot_id"], task, task["session_task_id"] if task else None, conversation
            )
            home = session_computer(c, row["bot_id"], key)
            session_fence = claim_session_fence(c, aid, row["bot_id"], key, runner["id"])
            # Only a turn landing on another computer than the session's last one starts fresh and needs the replay.
            if (
                home
                and home["runner_id"] != runner["id"]
                and not (row["bot_id"] == self.store.settings.assistant_bot and conv["scope"] == "personal")
            ):
                moved_key = key
                moved_checkpoint_at = (root or {}).get("checkpoint_at")

        attempt_body = {
            "chat_goal": chat_goal,
            "routine": None,  # with the task's other words (add_task_words)
            "id": aid,
            "deferred": deferred,
            "recovery": {
                "resume_session": not fresh_recovery
                and (
                    restart_reported(c, row["attempt_id"])
                    or bool(cut_by_update(c, row["attempt_id"]))
                    or bool(run_limit_minutes(c, row["attempt_id"]))
                    or bool(
                        c.execute(
                            "SELECT 1 FROM attempts WHERE id=? AND state='expired' AND thread_id IS NOT NULL",
                            (row["attempt_id"],),
                        ).fetchone()
                    )
                )
            }
            if recovery
            else None,
            "computer_label": runner["label"],
            "computer_logins_v1": True,
            "local_model_keys_only": True,
            # A starter bot's chat while it is `needs_setup` is its setup (runner prompt).
            "onboarding": (parked["onboarding_state"] if parked else "") or "",
            "mailbox_levels": mail_levels,
            "notes": notes,
            "job_id": row["id"],
            "bot": row["bot_id"],
            "lane": lane,
            "credential_vault": bool(subscriptions)
            or c.execute(
                "SELECT 1 FROM credential_grants WHERE subject=? AND revoked_at IS NULL LIMIT 1",
                ("bot:" + row["bot_id"],),
            ).fetchone()
            is not None,
            # The claim receipt records only the providers' ids and kinds.
            **({"subscriptions": subscriptions} if subscriptions else {}),
            **({"attempt_credential_required": True} if payment is not None and payment.delivery == "claim" else {}),
            # A run on a Tico model reaches the Gateway through its runner, which alone is handed the key
            # (runner-gateway-credentials; runner-rs/src/gateway_relay.rs).
            "gateway": gateway_connection.wanted(config),
            "generation": generation,
            **({"burst_repository": burst["repository"]} if burst else {}),
            "lease_until": until,
            **({"start_reservation_seconds": start_places.START_SECONDS} if body.start_places else {}),
            # The claim granted the turn its start place (start_places.admit): its runner keeps it without asking
            # start-place again a moment later. Omitted when not granted; an older runner ignores it.
            **({"start_reserved": True} if admitted.get("reserved") else {}),
            "lease_seconds": self.store.settings.lease_seconds,
            "token": token,
            # The thread's root and audience class key the turn's session (clients/sessions.py).
            # A message in a sub-thread names the message it hangs off: the runner sends it back
            # with the completion, and the reply lands in that sub-thread (Execution._say_reply).
            "message": ({**msg, "parent_message_id": (conv or {}).get("parent_message_id")} if msg else msg),
            "conversation": conversation,
            # The Assistant in a person's own room serves one person out of a company-wide checkout: the runner keeps
            # nothing such a turn writes in it (runner-rs/src/sessions.rs PersonalCopy).
            **(
                {"personal": True}
                if rooms.personal_run(c, self.store.settings.assistant_bot, row["bot_id"], conv, task)
                or call_pinned  # a private call's voice session or turn job, pinned to its person above
                else {}
            ),
            # Omitted for every turn whose caller is listed tools (the Rules Owner, the Assistant in a person's
            # own chat): its runner starts the server, as an older runner does for every turn.
            **({"hub_mcp": False} if hub_mcp_off else {}),
            "task": task,
            **({"continue_thread": continue_thread} if continue_thread and not relationship else {}),
            # A job the release policy let go to continue the bot's latest session (runner-rs forks it).
            **({"fork_thread": fork_thread} if fork_thread else {}),
            # A job the release policy let go to run in a session of its own (session `fresh`).
            **({"fresh_session": True} if fresh_session else {}),
            **({"source_continuation": source} if source and not relationship and payment is None else {}),
            "principal": principal,
            # What changed in Finance for this turn's reader (`finance_reader` below): the claim route fills
            # it in after this write commits (Execution.claim `finance_for`).
            "finance": None,
            # The task's pipeline and stage notes, each a text the runner sends once per session (backend/pipeline_notes.py,
            # runner-rs/src/prompt.rs): in the turn's message, never the instructions, so the cached prefix stays.
            **({"pipeline_notes": learned_here} if learned_here else {}),
            **({"make_page": {"task": make_page_task}} if making_page else {}),
            # A bot with no limit of its own gets the default spelled out, so a runner from before the default
            # changed (it fell back to 60 minutes) runs a day too.
            "config": {
                **wire_config,
                "max_run_minutes": wire_config.get("max_run_minutes") or RD.MAX_RUN_MINUTES,
            },
            **({"session_fence": session_fence} if session_fence is not None else {}),
            # Bumped by a session clear or reset (views.py clear_session, app.py reset_bot_sessions):
            # a runner that sees it change starts a fresh provider thread (runner-rs/src/execute.rs).
            "session_epoch": session_epoch["epoch"] if session_epoch else 0,
            # Moved by any clear or reset of this bot: the runner starts the bot's shared thread anew.
            "bot_session_epoch": bot_epoch[0] if bot_epoch else 0,
        }
        pctx = {
            "aid": aid,
            "row": dict(row),
            "runner_id": runner["id"],
            "bot_who": bot_who,
            "acting": acting,
            "conv": conv,
            "conversation": conversation,
            "msg": msg,
            "task": task,
            "instructed": instructed,
            "root": root,
            "followed": followed,
            "lane": lane,
            "epoch_at": epoch["updated_at"] if epoch else None,
            "relationship": bool(relationship),
            "making_page": bool(making_page),
            "make_page_task": make_page_task,
            "card_slot": bool(card_slot.of(row)),
            "moved_key": moved_key,
            "moved_checkpoint_at": moved_checkpoint_at,
            "deferred_ids": set(deferred_ids),
        }
        prompt_ctx = _CLAIM_PROMPT_CTX.get()
        if prompt_ctx is not None:
            prompt_ctx.update(pctx)
            attempt_body["_deferred"] = {
                "conv_id": conv["id"],
                "runner_id": runner["id"],
                "epoch_at": pctx["epoch_at"],
                "relationship": pctx["relationship"],
                "making_page": pctx["making_page"],
                "card_slot": pctx["card_slot"],
                "moved_key": moved_key,
                "moved_checkpoint_at": moved_checkpoint_at,
                "deferred_ids": sorted(deferred_ids),
                "root_id": (root or {}).get("id"),
                "instructed": instructed,
            }
            return {
                "attempt": attempt_body,
                "finance_reader": None if relationship else (acting or bot_who).actor,
            }
        answer = {"attempt": attempt_body}
        self._assemble_prompt(c, answer, pctx)
        return {
            "attempt": answer["attempt"],
            # Whose Finance brief the turn gets: the person in their own Assistant turn, else the bot; none for a
            # relationship run. `claim` pops it, so it never reaches the wire or the saved answer.
            "finance_reader": None if relationship else (acting or bot_who).actor,
        }

    def _assemble_prompt(self, c, answer, pctx, *, replaying=False):
        """Assemble the read-only prompt fields of a claimed attempt (the task's request, instructions and routine,
        history, relations, worktrees, moved_history, runner wire names, learned, task_context, updates, browser_exit,
        scoped_wake). Safe to run either inside a pooled read_transaction() outside WriterGate or inline for direct
        start_claimed() callers. Both check the whole answer after it (privacy.require_payload)."""
        from . import task_context, threads
        from .stage_inputs import repository
        from .task_relations import for_prompt
        from .worktrees import attached, recovery_prompt, worktree_task

        attempt = answer["attempt"]
        aid = pctx["aid"]
        row = pctx["row"]
        bot_id = row["bot_id"]
        bot_who = pctx["bot_who"]
        acting = pctx["acting"]
        conv = pctx["conv"]
        conversation = pctx["conversation"]
        msg = pctx["msg"]
        task = pctx["task"]
        root = pctx["root"]
        followed = pctx["followed"]
        lane = pctx["lane"]
        relationship = pctx["relationship"]
        making_page = pctx["making_page"]
        make_page_task = pctx["make_page_task"]

        if relationship or making_page:
            history = [msg]
        else:
            history = privacy.page(
                c,
                bot_who,
                conv["id"],
                limit=HISTORY_PAGE * 2,
                since=pctx["epoch_at"],
                session=bot_who.actor,
            )["messages"]
            history = lane_history(c, bot_id, followed, history, conv, lane)[-HISTORY_PAGE:]
        if pctx["card_slot"]:
            # The bot's own work waiting for its own run (the card's next turn, a comment) is not read in this one.
            waiting = card_slot.pending(c, bot_id, [m["id"] for m in history])
            history = [m for m in history if m["id"] not in waiting]
        if conversation and conversation.get("audience_class") == "public":
            threads.mark_narrower(c, history)

        attached_worktrees = []
        github_repository = None
        if task:

            def readable(other):
                try:
                    self.auth.task_row(c, bot_who, other)
                    return True
                except Problem:
                    return False

            task = {**task, "relations": for_prompt(c, task["id"], lambda other: bool(other) and readable(other))}
            if pctx["instructed"] is not None:
                attempt["routine"] = add_task_words(c, task, pctx["instructed"])
            # The one repository the task's work is in, for the turn's `gh` (GH_REPO, runner-rs/src/env.rs).
            github_repository = repository(c, task["id"], lambda other: readable(H.task(c, other)))
            tree_task = worktree_task(c, bot_id, task["id"], root["id"] if root else None)
            attached_worktrees = attached(c, tree_task, pctx["runner_id"], bot_id)
            if recovery_notes := recovery_prompt(c, task if tree_task == task["id"] else root, bot_id):
                task["worktree_recovery"] = recovery_notes

        # Runner wire names (backend/runner_wire.py): the stored text beside the decoded values, as runners read them.
        # On replay, store.mutate's scoped_wake may already have stripped unreadable reconcile entries from msg["refs"],
        # so serialize its in-memory refs (as_read=True) rather than reloading the raw unscoped messages.refs column.
        runner_wire.message(c, msg, as_read=replaying, who=bot_who, auth=self.auth)
        mark_same_session(c, bot_id, conv, lane, history)
        if not (relationship or making_page):
            runner_wire.messages(c, history, who=bot_who, auth=self.auth)
        runner_wire.conversation(c, conv)
        runner_wire.conversation(c, conversation)  # the claim's copy (thread_payload) was made before
        wire_task = runner_wire.task(task)

        moved_history = None
        if pctx["moved_key"] is not None:
            checkpoint_at = pctx["moved_checkpoint_at"]
            previous = (
                c.execute(
                    "SELECT runner_id,thread_id,message_id,created_at FROM attempts WHERE bot_id=? "
                    f"AND computer_session_key=? AND {SAVED_SESSION_RUN} AND created_at<=? "
                    "ORDER BY created_at DESC,rowid DESC LIMIT 1",
                    (bot_id, pctx["moved_key"], checkpoint_at),
                ).fetchone()
                if checkpoint_at
                else None
            )
            moved_history = self.moved_history(
                c, bot_who, row, msg["id"], conversation, root, followed, lane, previous, pctx["deferred_ids"]
            )

        attempt.pop("_deferred", None)
        attempt["browser_exit"] = browser_exit.for_turn(c, bot_id)
        attempt["message"] = {**msg, "parent_message_id": (conv or {}).get("parent_message_id")} if msg else msg
        attempt["conversation"] = conversation
        attempt["task"] = wire_task
        if github_repository:
            attempt["github_repository"] = github_repository
        attempt["worktrees"] = attached_worktrees
        attempt["history"] = history
        if moved_history is not None:
            attempt["moved_history"] = moved_history
        attempt["learned"] = (
            {}
            if relationship
            else learned.for_turn(c, self.store.settings, conv, bot_id, auth=self.auth, reader=acting or bot_who)
        )
        attempt["task_context"] = task_context.for_turn(c, self.auth, acting or bot_who, make_page_task or task)
        if making_page:
            attempt["make_page"] = {"task": runner_wire.task(make_page_task)}
        attempt["updates"] = updates_chat.for_turn(c, self.auth, self.store.settings, conv, bot_id, msg, aid)
        answer["attempt"] = rooms.scoped_wake(c, self.auth, attempt)

    def _pctx_from_saved(self, c, who, attempt):
        """Rebuild prompt assembly context from a replayed compact idempotency receipt."""
        meta = attempt.get("_deferred") or {}
        aid = attempt["id"]
        bot_id = attempt["bot"]
        row = dict(c.execute("SELECT * FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone())
        bot_who = Identity("bot:" + bot_id, "bot", attempt_id=aid)
        attempt_row = c.execute("SELECT * FROM attempts WHERE id=?", (aid,)).fetchone()
        acting = self.auth.assistant_principal(c, attempt_row) if attempt_row else None
        if acting is None and attempt_row and attempt_row["acting_person"]:
            acting = self.auth.runner_receipt_principal(c, who, aid)
        elif acting is None and str(attempt.get("principal") or "").startswith("human:"):
            acting = self.auth.chat_person(c, attempt["principal"], bot_id, aid, meta["runner_id"])
        from .shared_bots import follow

        conv = H.conversation(c, meta["conv_id"])
        followed = follow(c, bot_id, json.loads(BS.one(c, bot_id)[0]))
        root = H.task(c, meta["root_id"]) if meta.get("root_id") else None
        make_page_task = (attempt.get("make_page") or {}).get("task") if meta.get("making_page") else None
        raw_msg = attempt.get("message")
        msg = {k: v for k, v in raw_msg.items() if k != "parent_message_id"} if isinstance(raw_msg, dict) else None
        return {
            "aid": aid,
            "row": row,
            "runner_id": meta["runner_id"],
            "bot_who": bot_who,
            "acting": acting,
            "conv": conv,
            "conversation": dict(attempt["conversation"]) if isinstance(attempt.get("conversation"), dict) else None,
            "msg": msg,
            "task": dict(attempt["task"]) if isinstance(attempt.get("task"), dict) else None,
            # None: a receipt saved by a version whose claim wrote the task's words into it, so they are there already.
            "instructed": meta.get("instructed"),
            "root": root,
            "followed": followed,
            "lane": attempt["lane"],
            "epoch_at": meta.get("epoch_at"),
            "relationship": bool(meta.get("relationship")),
            "making_page": bool(meta.get("making_page")),
            "make_page_task": make_page_task,
            "card_slot": bool(meta.get("card_slot")),
            "moved_key": meta.get("moved_key"),
            "moved_checkpoint_at": meta.get("moved_checkpoint_at"),
            "deferred_ids": set(meta.get("deferred_ids") or ()),
        }

    def finalize_claim_prompt(self, c, who, answer, prompt_ctx=None):
        """Run deferred read-only prompt assembly and privacy checks outside WriterGate.
        Returns (answer, None) on success or (answer, Problem) on privacy refusal."""
        self.auth.sync_access(c)
        replaying = prompt_ctx is None
        pctx = prompt_ctx if not replaying else self._pctx_from_saved(c, who, answer["attempt"])
        self._assemble_prompt(c, answer, pctx, replaying=replaying)
        check_who = who
        reader = None
        if replaying:
            check_who = self.auth.runner_receipt_principal(c, who, pctx["aid"])
            reader = privacy.attempt_reader(c, check_who, pctx["aid"])
        try:
            try:
                privacy.require_payload(c, check_who, answer, reader)
            except Problem:
                privacy.drop_unreadable_history(c, check_who, answer, reader)
                leave_out_unreadable_ask(c, check_who, answer, reader)
                privacy.require_payload(c, check_who, answer, reader)
        except Problem as refused:
            return answer, refused
        if replaying:
            from .files import readable_page_refs

            answer = readable_page_refs(c, self.auth, check_who, answer)
        return answer, None

    def moved_history(self, c, who, job, current_id, conversation, root, config, lane, previous, deferred_ids):
        """A new computer recovers what arrived after the last prompt snapshot in each readable room."""
        from . import threads

        bot = job["bot_id"]
        rooms_by_id = {conversation["id"]: conversation}
        parent_id = (root or {}).get("conversation_id")
        if parent_id and parent_id not in rooms_by_id:
            try:
                parent = thread_payload(c, self.auth.conversation(c, who, parent_id), None)
                if parent["audience_class"] == conversation["audience_class"]:
                    rooms_by_id[parent_id] = parent
            except Problem:
                pass
        wake = H.message(c, previous["message_id"], include_deleted=True) if previous else None
        replay = {}
        for cid, room in rooms_by_id.items():
            since = previous["created_at"] if previous else None
            if wake and wake["conversation_id"] == cid:
                since = min(since, wake["created_at"])
            epoch = c.execute("SELECT updated_at FROM session_epochs WHERE conversation_id=?", (cid,)).fetchone()
            if epoch:
                since = max(since or "", epoch["updated_at"])
            # The same agent filter as a claim's replay: another agent's session on a task's thread stays out.
            page = privacy.page(c, who, cid, since=since, limit=HISTORY_PAGE, max_bytes=64_000, session="bot:" + bot)[
                "messages"
            ]
            page = lane_history(c, bot, config, page, room, lane)
            if card_slot.of(job):
                pending = card_slot.pending(c, bot, [m["id"] for m in page])
                page = [m for m in page if m["id"] not in pending]
            if room["audience_class"] == "public":
                threads.mark_narrower(c, page)
            replay.update(
                (m["id"], m)
                for m in page
                if m["id"] != current_id and m["id"] not in deferred_ids and not m.get("audience_limited")
            )
        history = sorted(replay.values(), key=lambda m: m["created_at"])[-HISTORY_PAGE:]
        return runner_wire.messages(c, history, who=who, auth=self.auth)

    @staticmethod
    def _attempt_read_principal(c, bot_id, msg, aid):
        principal = privacy.make_page_actor(c, "bot:" + bot_id, msg)
        refs = H._json((msg or {}).get("refs"), {}) or {}
        if (
            principal == H.assistant_actor(c)
            and isinstance(refs, dict)
            and (msg or {}).get("sender_id") == H.TICO_ACTOR
            and refs.get("wake") == "assistant_follow_up"
        ):
            return H.run_principal(principal, aid)
        return principal

    @staticmethod
    def refuse_unreadable(c, row, msg, aid):
        """The access check every call on a run makes (attempt), made once here as the run is handed out. A run its bot
        may not read (its task does not exist, or the bot cannot read it) would be refused at its first call, lapse,
        and go back to the queue to be refused again, ahead of everything queued behind it (#240: 167 refusals of one
        job). It fails now instead, once, with a reason in the bot's run history that names no task, and its job is
        never taken again: the claim takes the next job. The check itself is the same and no wider."""
        principal = Execution._attempt_read_principal(c, row["bot_id"], msg, aid)
        refs = H._json((msg or {}).get("refs"), {}) or {}
        # A run of the shared Assistant whose person may no longer sign in reads nothing (rooms.run_scope): no claim. A
        # Make page request is refused before it is handed out, by its own check (the person who asked, chat_person).
        page = isinstance(refs.get("make_page"), dict) if isinstance(refs, dict) else False
        gone = not page and "bot:" + row["bot_id"] == H.assistant_actor(c) and rooms.run_scope(c, aid)[0] == "gone"
        if not gone and privacy.attempt_readable(c, principal, aid):
            return False
        c.execute(
            "UPDATE attempts SET state='failed',finished_at=?,lease_until=?,final_text=? WHERE id=?",
            (H.now(), H.now(), REFUSED_RUN, aid),
        )
        c.execute("UPDATE jobs SET state='failed',attempt_id=? WHERE id=?", (aid, row["id"]))
        H.turn_finish(c, H.TICO_ACTOR, aid, exit_code="failed", summary=REFUSED_RUN)
        H.event(c, H.TICO_ACTOR, "attempt.refused", aid, {"bot": row["bot_id"], "job_id": row["id"]})
        return True

    @staticmethod
    def obsolete_notice(c, who, row, now):
        """Whether the queued notice should be suppressed on its assigned computer."""
        runner_id = row["burst"]["base_runner"] if isinstance(row, dict) and "burst" in row else who.runner_id
        return (
            c.execute(
                "SELECT 1 " + obsolete_notices_sql(c, one_job=True) + " LIMIT 1",
                (runner_id, H.TICO_ACTOR, now, row["id"]),
            ).fetchone()
            is not None
        )

    def hold_failed(self, c, failed):
        """Record what the claim's ClaimFaults found, and clear it: each job it could not evaluate or start waits by
        itself (bot_stops.hold_job), and each bot whose check raised is logged once, named in Health and passed over
        until its back-off ends (bot_stops.check_failed, its claim_error hold, which candidate reads)."""
        while failed.jobs:
            job_id, error = failed.jobs.pop(0)
            bot_stops.hold_job(c, self.store.settings, job_id, error)
        while failed.new_bots:
            bot, exc = failed.new_bots.pop(0)
            bot_stops.check_failed(c, bot, exc, failed.open_holds.get((holds.CLAIM_ERROR, "bot", bot, bot)))

    _ATTEMPT_SQL = (
        "SELECT a.*,x.runner_id AS assigned_runner,x.generation AS assigned_generation,"
        "j.message_id AS job_message_id,j.slot AS job_slot,b.state AS bot_state "
        "FROM attempts a JOIN assignments x ON x.bot=a.bot_id LEFT JOIN jobs j ON j.id=a.job_id "
        "LEFT JOIN bots b ON b.id=a.bot_id WHERE a.id=?"
    )

    @staticmethod
    def _attempt_row(c, aid, *, reading=False):
        if reading:
            from . import read_cache

            return read_cache.one(c, Execution._ATTEMPT_SQL, (aid,))
        return c.execute(Execution._ATTEMPT_SQL, (aid,)).fetchone()

    def attempt(
        self, c, who, aid, active=True, final=False, arrived=None, voice_control=False, reading=False, prefetched=None
    ):
        """`final` is a runner handing in the result of a turn it has finished. That result
        exists nowhere else, so a lapsed lease must not be grounds for refusing it: ownership
        still decides, the clock does not. `arrived` is when a renewal reached the server: a
        lease that was live then lapsed only while the renewal waited for the lock. `reading` is a caller on a read
        connection: a quarantine's Stop, or a lapsed lease's return, is on the row it gets and is not recorded. The
        next call that writes records it."""
        if prefetched is None:
            self.require_runner(who)
            self.record_contact(H.now())
        row = self._attempt_row(c, aid, reading=reading) if prefetched is None else prefetched
        if not row or row["runner_id"] != who.runner_id:
            raise Problem("forbidden", "This execution attempt is not yours", 403)
        if voice_control and row["stop_requested_at"] and CH.calls().closed_attempt(c, aid):
            # The call closed before this request. Only the owning runner's content-free stop handshake survives.
            return row
        if (
            final
            and row["lease_until"] <= H.now()
            and (row["state"] == "running" or row["state"] == "leased" and compute_pool.borrowed(row))
        ):
            # A started turn's lease lapsed and no sweep has caught it yet: lapse it now, as the sweep would have, so
            # its result is settled or filed below like any late one rather than refused with the lease. A turn that
            # never started has no result worth that: the sweep requeues or fails it as before.
            self.expire(c, attempt_ids=[aid], completing=True)
            row = self._attempt_row(c, aid, reading=reading)
        origin = H.message(c, row["job_message_id"])
        principal = self._attempt_read_principal(c, row["bot_id"], origin, aid)
        if not privacy.attempt_readable(c, principal, aid):
            raise Problem("stale_lease", "Task access expired; stop this attempt", 409)
        if (
            row["state"] in ("leased", "running")
            and row["lease_until"] > H.now()
            and row["assigned_runner"] == who.runner_id
            and row["assigned_generation"] == row["generation"]
            and (
                self._bot_state(c, row) == "quarantined"
                and not task_quarantine.human_turn(c, row["id"], H.quarantine_hold(c, row["bot_id"]))
                or task_quarantine.for_attempt(c, row)
            )
        ):
            # A quarantine stops this turn the way a person's Stop does, rather than refusing its runner as if the
            # computer were lost (Dev 573): the renewal answers stop, and the turn ends with the quarantine's reason.
            # Laid over the row: the Stop, like the return below, reads the attempt again without its job and bot, and
            # changes neither the job's message and slot nor the bot's state.
            row = (
                {**row, "stop_requested_at": row["stop_requested_at"] or H.TICO_ACTOR}
                if reading
                else {**row, **quarantine_stops.stop(c, row)}
            )
        current = active and self.current_owner(c, who, row)  # read only for a call that needs the lease
        if current and row["state"] == "expired":
            row = {**row, **(self.restore(c, row, reading) or {})}
        if final and row["state"] == "expired":
            return row
        if active and row["state"] == "leased":
            place = c.execute("SELECT start_until FROM start_places WHERE attempt_id=?", (aid,)).fetchone()
            if place and place[0] and place[0] <= H.now():
                raise Problem("stale_lease", "Start reservation expired; this work returns to the queue", 409)
        if active and (
            row["state"] not in ("leased", "running") or row["lease_until"] <= (arrived or H.now()) or not current
        ):
            raise Problem("stale_lease", "Execution ownership expired; stop this attempt", 409)
        return row

    @staticmethod
    def _bot_state(c, row):
        """The bot's state as `attempt` joined it, or read here for a row that came without it."""
        joined = row["bot_state"] if "bot_state" in row.keys() else None
        return joined if joined is not None else H.bot(c, row["bot_id"])["state"]

    @staticmethod
    def current_owner(c, who, row):
        """Whether this runner still owns this bot's work: the assignment names it, at the same
        generation, and the bot is active. A transfer to another Mac ends ownership, and with it
        any say over the job. A quarantined bot's runner still speaks for a turn with a Stop on it, so the turn
        ends stopped with its reason rather than lapsing (Dev 573)."""
        state = Execution._bot_state(c, row)
        return bool(
            row["assigned_runner"] == who.runner_id
            and row["assigned_generation"] == row["generation"]
            and (
                state == "active"
                or state == "quarantined"
                and (
                    row["stop_requested_at"]
                    or task_quarantine.human_turn(c, row["id"], H.quarantine_hold(c, row["bot_id"]))
                )
            )
        )

    def settleable(self, c, who, row):
        """Whether a result that arrives after the lease lapsed may still settle its job. The
        test is the one `restore` uses without the clock: this runner still owns the bot, the job
        is still uncertain and still on this attempt, no review has decided it, and no other
        attempt is running in its lane, and no person pressed Stop on it: a Stop its runner never heard, because the
        computer slept through the lease, still stands over the answer the model went on to finish. A review — a person's or `auto_reconcile`'s — always
        writes job_recovery, so a decision already taken wins even while it waits for an idle lane
        with the job still `uncertain`, and a late result can never undo one. Elapsed time is what hands a job from the runner to
        the sweep; it is not what makes settling safe, and the longest turns are exactly the ones
        most likely to outlive a lease."""
        return bool(not row["stop_requested_at"] and self.holds(c, who, row))

    def holds(self, c, who, row):
        """`settleable` before the Stop: this runner still speaks for the job its lapsed attempt left uncertain."""
        job = c.execute("SELECT state FROM jobs WHERE id=? AND attempt_id=?", (row["job_id"], row["id"])).fetchone()
        return bool(
            self.current_owner(c, who, row)
            and job
            and job["state"] == "uncertain"
            and not c.execute(
                "SELECT 1 FROM job_recovery WHERE job_id=? AND attempt_id=?", (row["job_id"], row["id"])
            ).fetchone()
            and not c.execute(
                "SELECT 1 FROM attempts WHERE bot_id=? AND lane=? AND state IN ('leased','running')",
                (row["bot_id"], row["lane"]),
            ).fetchone()
        )

    def settles_late(self, c, who, row, body):
        """Whether a finished turn whose job the sweep or a person let go meanwhile still settles it. A completed
        result is the answer the dismissal assumed would never come: the job was canceled (the task was closed, or
        nothing was left to deliver) or queued to run again, and no later attempt has taken it. It settles the job
        completed and its answer is posted where the request was made, a closed task's own room included, and the
        queued rerun never happens. Any other outcome, or a job another attempt (`attempt_id`) or another computer now
        owns, is only filed (`file_result`)."""
        if body.outcome != "completed" or not self.current_owner(c, who, row) or row["stop_requested_at"]:
            return False
        job = c.execute("SELECT state FROM jobs WHERE id=? AND attempt_id=?", (row["job_id"], row["id"])).fetchone()
        return bool(job and job["state"] in ("canceled", "queued"))

    # In backend/execution_complete.py since task 5097 (M-2c): the same functions, bound here.
    stamp_reply = _complete.stamp_reply
    file_result = _complete.file_result
    no_usage_reason = staticmethod(_complete.no_usage_reason)
    cache_write_split = staticmethod(_complete.cache_write_split)
    run_usage = _complete.run_usage
    complete = _complete.complete
    account_failure = _complete.account_failure

    @staticmethod
    def stopped(c, row, conversation_id, held=False):
        """A turn a person stopped is over: the bot is idle, told quietly who stopped it, and gives up its worktree wait.
        A turn a quarantine stopped says why, and that its run is back in the queue or, `held`, held for review
        (`quarantine_stops.requeues`)."""
        person = row["stop_requested_at"]
        benched = quarantine_stops.stopped_by(c, row)
        then = quarantine_stops.then(c, row, held)
        said = f"{benched}. {then}" if benched else f"Stopped by {stopper(c, person)}"
        settle_status(c, row["bot_id"], "idle", "", claimed=row["created_at"])
        # Quiet: the bot reads it with the room next time; it does not start a run of its own. A quarantined bot's
        # full held queue withholds only this line.
        if not CH.calls().closed_attempt(c, row["id"]):
            H.unless_queue_full(
                c,
                lambda: H.say(
                    c,
                    H.TICO_ACTOR,
                    "bot:" + row["bot_id"],
                    said,
                    conversation_id=conversation_id,
                    kind="notice",
                    refs={"quiet": True, "stopped_by": person, "turn_id": row["id"]},
                ),
            )
        reason = "restart" if benched and quarantine_stops.restarted(c, row) else "quarantine"
        H.event(
            c,
            H.TICO_ACTOR,
            "attempt.stopped",
            row["id"],
            {
                "bot": row["bot_id"],
                "job_id": row["job_id"],
                "by": person,
                **({reason: benched, "requeued": not held} if benched else {}),
            },
        )
        # A worktree this turn was waiting for is not wanted any more (backend/worktree_waits.py).
        from .worktree_waits import cancel_for_attempt

        cancel_for_attempt(c, row["id"], benched or f"Stopped by {stopper(c, person)}")

    def renew(self, c, who, aid, *, if_fresh=False, arrived=None):
        prefetched = None
        if if_fresh:
            self.require_runner(who)
            self.record_contact(H.now())
            lease = self._attempt_row(c, aid, reading=True)
            # What `attempt` refuses for good is refused here, from the read: nothing brings back a finished turn or
            # gives it to another runner, so its renewal never waits for the write lock. An expired one may come back.
            if not lease or lease["runner_id"] != who.runner_id:
                raise Problem("forbidden", "This execution attempt is not yours", 403)
            seconds = self.store.settings.lease_seconds
            if lease["stop_requested_at"] and CH.calls().closed_attempt(c, aid):
                return {"lease_until": lease["lease_until"], "lease_seconds": seconds, "stop": True}
            if lease["state"] not in ("leased", "running", "expired"):
                raise Problem("stale_lease", "Execution ownership expired; stop this attempt", 409)
            if lease["state"] == "expired" or lease["lease_until"] < H.shift(H.now(), seconds=max(20, seconds * 2 / 3)):
                return None
            prefetched = lease
        row = self.attempt(
            c,
            who,
            aid,
            active=not if_fresh,
            arrived=arrived,
            voice_control=True,
            reading=if_fresh,
            prefetched=prefetched,
        )
        if prefetched is not None and row["stop_requested_at"] != prefetched["stop_requested_at"]:
            return None  # a quarantine's Stop that is not recorded yet: the renewal that writes records it
        now = H.now()
        seconds = self.store.settings.lease_seconds
        if row["stop_requested_at"] and CH.calls().closed_attempt(c, aid):
            return {"lease_until": row["lease_until"], "lease_seconds": seconds, "stop": True}
        if if_fresh:
            remaining = (H.parse_ts(row["lease_until"]) - H.parse_ts(now)).total_seconds()
            if (
                row["state"] not in ("leased", "running")
                or not self.current_owner(c, who, row)
                or remaining < max(20, seconds * 2 / 3)
            ):
                return None
            diagnostic = c.execute(
                "SELECT heartbeat_at,last_event_at,stalled_at FROM attempt_diagnostics WHERE attempt_id=?", (aid,)
            ).fetchone()
            # Coalesce diagnostics with real lease writes; a long lease still records life at least each minute.
            last_seen = (
                max(row["created_at"], diagnostic["heartbeat_at"] or "", diagnostic["last_event_at"] or "")
                if diagnostic
                else row["created_at"]
            )
            if (diagnostic and diagnostic["stalled_at"]) or last_seen <= H.shift(now, seconds=-60):
                return None
            until, seconds = row["lease_until"], int(remaining)
        else:
            from . import run_diagnostics

            run_diagnostics.touch(c, aid)
            until = H.shift(now, seconds=seconds)
            c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (until, aid))
        # The runner renews every few seconds, and at once when a Stop is recorded (events.ask_renewals), so a person's
        # Stop rides on the answer it already reads. A turn whose
        # task ended meanwhile, or that the engine holds now, is stopped while it waits before starting; one preparing
        # or under way runs on.
        benched = quarantine_stops.stopped_by(c, row)
        return {
            "lease_until": until,
            "lease_seconds": seconds,
            **(
                {"stop": True}
                if row["stop_requested_at"]
                or row["state"] == "leased"
                and (start_refused(c, aid) or start_places.is_waiting(c, aid) and held_before_start(c, row))
                else {}
            ),
            **({"stop_reason": benched} if benched else {}),
        }

    def _redirect_job(self, c, bot, redirect, attempt_id, actor):
        """The job a Stop and redirect names, when it is the caller's own: their message's job in this turn's conversation,
        or Tico carrier of that message. The queued one first, else the message's own job; None when there is none.
        A carrier is found through its delivery to the bot, so no job is scanned."""
        direct = c.execute(REDIRECT_OWN_JOB, (redirect, bot, actor, attempt_id, attempt_id)).fetchone()
        found = [direct] if direct else []
        if not direct or direct["state"] != "queued":
            for (carrier,) in c.execute(REDIRECT_CARRIERS, (redirect, f"bot:{bot}")).fetchall():
                job = c.execute(
                    REDIRECT_CARRIER_JOB, (carrier, bot, redirect, actor, attempt_id, attempt_id)
                ).fetchone()
                if job:
                    found.append(job)
        return min(found, key=lambda job: job["state"] != "queued", default=None)

    def stop(self, c, who, bot, attempt_id=None, redirect=None):
        """A person who manages the bot asks its running turn to stop. The runner interrupts the turn
        when it next renews the lease, which it is asked to do now (events.ask_renewals), and `complete` settles it as stopped rather than held for review.
        A turn whose lease already lapsed can be stopped by its id too: its late answer is then filed, not
        posted, and its job ends stopped rather than resumed. A turn that ended but left a command running on its
        computer has that ended (backend/kept_sessions.py).

        With `redirect`, the caller's own message still queued in a conversation that turn works in is
        claimed first once it ends, so the next turn starts with it in the same session (Stop and redirect,
        for a harness that cannot take input mid-turn)."""
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        if not H.bot(c, bot):
            raise Problem("not_found", "Unknown bot", 404)
        if not (self.auth.operator(c, who, bot) or self.auth.bot_manager(c, who, bot)):
            raise Problem("forbidden", "Only a person who manages this bot can stop it", 403)
        rows = c.execute(
            "SELECT id,stop_requested_at FROM attempts WHERE bot_id=? AND state IN ('leased','running') "
            "AND (? IS NULL OR id=?) ORDER BY created_at",
            (bot, attempt_id, attempt_id),
        ).fetchall()
        if not rows and attempt_id:
            # A turn whose lease lapsed while its computer slept may still hand in the answer the model went on to
            # finish (`settleable`, `settles_late`). A Stop on that turn, by its id, is recorded all the same, so the
            # answer is filed on its run rather than posted, while its job is still on it, uncertain or let go. A
            # job already queued to run again is not this turn's to stop; a Stop without an id only finds a live
            # turn, never an older lapsed one. A run the sweep holds for review is left to that review, which asks
            # what the run did (`reconcile_job`); once it has been let go, a Stop still files its late answer.
            rows = c.execute(
                "SELECT a.id,a.stop_requested_at,j.state AS job_state FROM attempts a JOIN jobs j "
                "ON j.id=a.job_id AND j.attempt_id=a.id WHERE a.bot_id=? AND a.id=? AND a.state='expired' "
                "AND j.state IN ('uncertain','canceled')",
                (bot, attempt_id),
            ).fetchall()
            if (
                rows
                and rows[0]["job_state"] == "uncertain"
                and c.execute("SELECT 1 FROM events WHERE action='job.held' AND target=?", (attempt_id,)).fetchone()
            ):
                raise Problem("held", "This run is held for review: resume or dismiss it there", 409)
        if not rows and not redirect:
            left = kept_sessions.stop(c, who.actor, bot, attempt_id)
            if left:
                return {"attempt_id": left, "stopping": True}
        if not rows:
            raise Problem("not_running", "This bot is not running that turn", 409)
        if len(rows) > 1:
            # A bot running several tasks at once: stopping one of them takes its attempt id.
            raise Problem(
                "ambiguous",
                "This bot is running more than one turn; say which to stop",
                409,
                extra={"runs": [r["id"] for r in rows]},
            )
        row = rows[0]
        if redirect:
            # A Home or thread message reaches the bot through its Tico carrier (threads._carrier): the queued job is
            # the carrier, found through its delivery to the bot (_redirect_job).
            job = self._redirect_job(c, bot, redirect, row["id"], who.actor)
            if job is None:
                raise Problem("not_found", "Redirect with your own message to this turn's conversation", 404)
            if job["state"] != "queued":
                raise Problem("not_queued", "That message is already being answered", 409)
            c.execute("UPDATE jobs SET redirect=1 WHERE id=?", (job["id"],))
        if not row["stop_requested_at"]:
            request_stop(c, who.actor, row["id"], bot, {**({"redirect": redirect} if redirect else {})})
        return {"attempt_id": row["id"], "stopping": True, **({"redirect": redirect} if redirect else {})}

    def start_place(self, c, who, aid, body):
        row = self.attempt(c, who, aid, voice_control=True)
        if row["stop_requested_at"] and CH.calls().closed_attempt(c, aid):
            return {"reserved": False, "stop": True}
        if row["state"] != "leased":
            raise Problem("already_started", "This attempt was already started", 409)
        from .cloud_machines import burst_start_fence

        if burst_start_fence(c, row):
            return {"reserved": False}
        if body.waiting:
            start_places.reported_wait(c, aid, body.waiting, self.store.settings)
        # Check before reserve clears the wait, including when the last renewal preceded task completion.
        if start_places.is_waiting(c, aid) and finished_before_start(c, row) or held_before_start(c, row):
            return {"reserved": False, "stop": True}
        if body.waiting:
            return {"reserved": False, **({"stop": True} if row["stop_requested_at"] else {})}
        return start_places.reserve(c, row, self.store.settings, harness_allocated=body.harness_allocated)

    def started(self, c, who, aid, body):
        row = self.attempt(c, who, aid)
        if row["state"] != "leased":
            raise Problem("already_started", "This attempt was already started", 409)
        from .cloud_machines import burst_start_fence

        if code := burst_start_fence(c, row):
            return {"started": False, "refused": {"code": code, "detail": "Burst admission is closed"}}
        payer = c.execute(
            "SELECT delivery FROM attempt_subscriptions WHERE attempt_id=? AND runtime=?",
            (aid, row["handed_runtime"]),
        ).fetchone()
        if (
            not row["stop_requested_at"]
            and payer
            and (reason := model_subscriptions.payer_refusal(c, row["runner_id"], aid, payer["delivery"]))
        ):
            # A dropped exit link is said as itself, and its return starts the run at once (the claim waits on the link).
            dropped_link = reason if reason != model_subscriptions.PAYER_UNAVAILABLE else None
            self.return_payer_claim(c, row["runner_id"], aid, why=dropped_link)
            return {
                "started": False,
                "refused": {"code": "payer_wait", "detail": reason},
            }
        # Older workers did not negotiate a short start; their in-flight delivery lease stays valid.
        if start_refused(c, aid):
            return {"started": False, "refused": {"code": "start_wait", "detail": "This turn's start was refused"}}
        if start_places.is_waiting(c, aid) and finished_before_start(c, row):
            return refuse_start(c, row, "Task finished while this turn was waiting")
        if held_before_start(c, row):
            # Its computer asks for a place again, is told to stop, and reports the turn interrupted: it settles as
            # skipped (complete), its job canceled. The refusal is kept, so the answer never changes for this lease.
            return refuse_start(c, row, "The task no longer waits on this turn")
        reserved = (
            start_places.reserve(c, row, self.store.settings, harness_allocated=body.harness_allocated)
            if start_places.managed(c, aid)
            # An older worker holds no start place, but a paused computer starts none of its turns either.
            else {"reserved": False, "waiting": start_places.PAUSED}
            if start_places.paused(c.execute(RUNNER_SQL, (row["runner_id"],)).fetchone())
            else {"reserved": not row["stop_requested_at"]}
        )
        if not reserved["reserved"]:
            # A wait, not a refusal for good: no start_refused record, so a later start-place may grant it. The route
            # raises the 409 after this commits, so the wait reserve wrote and the grant it let go are kept.
            return {
                "started": False,
                "refused": {
                    "code": "start_wait",
                    "detail": reserved.get("waiting", "Start reservation expired or stopped"),
                },
            }
        if key := row["computer_session_key"]:
            c.execute(
                "INSERT INTO session_computers(bot_id,session_key,runner_id,fence) VALUES(?,?,?,0) "
                "ON CONFLICT(bot_id,session_key) DO UPDATE SET runner_id=excluded.runner_id,fence=fence+1 "
                "WHERE session_computers.runner_id<>excluded.runner_id",
                (row["bot_id"], key, row["runner_id"]),
            )
        c.execute("UPDATE attempts SET state='running',started_at=? WHERE id=?", (H.now(), aid))
        task_reads.run_moved(c, aid)
        from . import task_wakes

        task_wakes.started(c, aid)  # charged to the task's change current now, not the one it was claimed in
        from .performance import stamp_attempt

        stamp_attempt(c, aid, row["runner_id"], "start", body.load_snapshot)
        from . import run_diagnostics

        run_diagnostics.touch(c, aid, "started")
        c.execute(
            "UPDATE jobs SET state='running',release=CASE WHEN json_valid(release) "
            "THEN json_remove(release,'$.burst_fresh_session') ELSE release END WHERE id=?",
            (row["job_id"],),
        )
        if held := c.execute(holds.OPEN_SQL, (holds.CLAIM_ERROR, "job", row["job_id"], row["bot_id"])).fetchone():
            bot_stops.clear_job(c, held, "Its held run started.", how="probe_passed")
        msg = self.record_thread(c, who, row, body.thread_id)
        H.mark_delivered(c, H.TICO_ACTOR, msg)
        settle_status(
            c,
            row["bot_id"],
            "running",
            "Responding to queued work",
            claimed=row["created_at"],
            task_id=work_task_id(H.message(c, msg)) or "",
        )
        return {"started": True}

    # In backend/execution_inputs.py since task 4997 (M-2b): the same functions, bound here.
    record_thread = _inputs.record_thread
    fold_behind = staticmethod(_inputs.fold_behind)
    record_source_thread = staticmethod(_inputs.record_source_thread)
    thread = _inputs.thread
    input_reply = staticmethod(_inputs.input_reply)
    idle_inputs = _inputs.idle_inputs
    inputs = _inputs.inputs
    release_filed = _inputs.release_filed
    release_undelivered = _inputs.release_undelivered
    acknowledge_input = _inputs.acknowledge_input
    events = _inputs.events

    def background_done(self, c, who, aid, body):
        """The commands a turn left running when it ended on its wait have all ended: one wake for the bot, in the
        turn's task and conversation, with each command's exit and the end of its output. A second report of the same
        turn changes nothing."""
        row = self.attempt(c, who, aid, active=False)
        if c.execute("SELECT 1 FROM events WHERE action='attempt.background-done' AND target=?", (aid,)).fetchone():
            return {"woke": False}
        lines, ends = [], []
        for cmd in body.commands:
            ended = (
                "killed: ran over the run's time limit"
                if cmd.killed
                else "exit code unknown"
                if cmd.exit is None
                else f"exit {cmd.exit}"
            )
            what = cmd.description or "A background command"
            if cmd.ci_watch:
                what += " (CI watch: " + ", ".join(f"{k} {v}" for k, v in cmd.ci_watch.items()) + ")"
            tail = cmd.tail.strip()
            lines.append(f"- {what}: {ended}" + (f"\n  Last output:\n```\n{tail}\n```" if tail else ""))
            ends.append(f"- A background command: {ended}")
        head = (
            "The background commands your earlier turn left running have ended. The runner kept them when that "
            "turn ended on its wait (Claude may have said they did not finish; they did).\n"
        )
        text = head + "\n".join(lines)
        # Descriptions and output come from the attempt's own reading: a room that cannot read a private task the
        # attempt read is told only how each command ended (privacy.require_destination, as the turn's own reply is).
        bare = head + "\n".join(ends)
        woke = self._wake_after_turn(c, row, aid, text, "background-done", "background_done", bare=bare)
        H.event(
            c,
            H.TICO_ACTOR,
            "attempt.background-done",
            aid,
            {
                "bot": row["bot_id"],
                "task": woke["task"],
                "woke": woke["woke"],
                "commands": [{"exit": cmd.exit, "killed": cmd.killed} for cmd in body.commands],
            },
        )
        return {"woke": woke["woke"]}

    def late_reply(self, c, who, aid, body):
        """A kept Antigravity process replied, or asked for a permission, after the attempt's turn ended (a command,
        schedule or child agent it left running finished): one wake for the bot, in the turn's task and conversation,
        carrying the reply. The runner keeps the process for that turn, which goes on in the same Antigravity
        conversation and gives what it asked. A second report of the same turn changes nothing."""
        row = self.attempt(c, who, aid, active=False)
        if c.execute("SELECT 1 FROM events WHERE action='attempt.late-reply' AND target=?", (aid,)).fetchone():
            return {"woke": False}
        reply = body.text.strip()
        asked = [a.strip() for a in body.asked if a.strip()]
        text = (
            "Antigravity went on after your earlier turn had ended (a command, schedule or child agent it left running "
            "finished). The runner kept its process, so this turn goes on in the same Antigravity conversation."
        )
        # What agy said and asked comes from the attempt's own reading: a room that cannot read a private task the
        # attempt read is told only that it went on (privacy.require_destination, as the turn's own reply is).
        bare = text
        if reply:
            text += f"\nWhat it said then, which no one has seen yet:\n```\n{reply}\n```"
        if asked:
            text += (
                "\nIt asked permission for: "
                + "; ".join(asked)
                + ". This turn gives it, as a turn gives every permission."
            )
        woke = self._wake_after_turn(c, row, aid, text, "late-reply", "background_done", bare=bare)
        H.event(
            c,
            H.TICO_ACTOR,
            "attempt.late-reply",
            aid,
            {
                "bot": row["bot_id"],
                "task": woke["task"],
                "woke": woke["woke"],
                "chars": len(reply),
                "asked": len(asked),
            },
        )
        return {"woke": woke["woke"]}

    @staticmethod
    def _wake_after_turn(c, row, aid, text, wake, trigger, *, bare):
        """One notice to the bot of attempt `row` in its turn's task conversation (else the conversation its message
        came in), which wakes it under `wake`: unless the task has ended or the message is gone. The notice says only
        `bare` when its room could not read what the attempt read (a private task): every caller passes it, so none
        skips the room check. Returns `{woke, task}`."""
        from . import run_triggers
        from .watchers import defang, live

        origin = H.message(c, _inputs.job_message(c, row))
        room = H.conversation(c, origin["conversation_id"]) if origin else None
        task = H.task_untagged(c, work_task_id(origin, room) or "") if origin else None
        # As the claim decides (obsolete_notices_sql): a Tico notice on a finished task is cancelled, so no turn comes.
        woke = bool(origin) and (task is None or (live(task) and task["status"] != "done"))
        if woke:
            refs = {"task": task["id"]} if task else {}
            bot = "bot:" + row["bot_id"]
            conversation_id = task["conversation_id"] if task else (origin or {})["conversation_id"]
            try:
                who = Identity(bot, "bot", attempt_id=aid)
                privacy.require_destination(c, who, bot, conversation_id, {**refs, "turn_id": aid})
            except Problem as refusal:
                if refusal.code != "privacy":
                    raise
                text = bare
            with H.session_of(bot, H.TICO_ACTOR):  # its session's run notice on a task's thread
                message = H.say(
                    c,
                    H.TICO_ACTOR,
                    bot,
                    defang(text, c),
                    kind="notice",
                    conversation_id=conversation_id,
                    refs=run_triggers.stamp({**refs, "wake": wake}, trigger, aid),
                )
                if task and wake == "background-done" and message:
                    # Count the completion notice as a queued task wake so Heartbeat will not issue a second wake
                    # for the same in-flight change. Keep the completion's own trigger and delivery policy.
                    c.execute(
                        "UPDATE messages SET wake_key=? WHERE id=?",
                        (f"{task['id']}:background-done:{aid}", message["id"]),
                    )
        return {"woke": woke, "task": task["id"] if task else None}

    @staticmethod
    def forget_held_reply(c, row, aid, conversation_id, note):
        """A reply the org rule check held is kept nowhere but its hold: the run's live text and raw capture keep only
        the note (a later capture upload is refused: `held_reply`), and the provider thread that wrote it is never
        resumed (the run forgets it, the bot's session row goes, the conversation's and the bot's shared thread's
        epochs move, so the next turn starts fresh)."""
        c.execute("DELETE FROM attempt_events WHERE attempt_id=? AND kind='delta'", (aid,))
        c.execute(
            "UPDATE attempt_events SET payload=? WHERE attempt_id=? AND kind='message'", (encode({"text": note}), aid)
        )
        c.execute("DELETE FROM attempt_captures WHERE attempt_id=?", (aid,))
        c.execute("DELETE FROM deltas WHERE attempt_id=?", (aid,))
        thread = c.execute("SELECT thread_id FROM attempts WHERE id=?", (aid,)).fetchone()[0]
        c.execute("UPDATE attempts SET thread_id=NULL WHERE id=?", (aid,))
        if thread:
            c.execute("DELETE FROM bot_sessions WHERE bot=? AND thread_id=?", (row["bot_id"], thread))
        c.execute(
            "INSERT INTO session_epochs VALUES(?,1,?) ON CONFLICT(conversation_id) DO UPDATE SET "
            "epoch=epoch+1,updated_at=excluded.updated_at",
            (conversation_id, H.now()),
        )
        bump_bot_session_epoch(c, row["bot_id"])
        H.event(c, H.TICO_ACTOR, "reply.held", aid, {"bot": row["bot_id"]})

    def forget_late_reply(self, c, row, rule_check):
        """A late result's reply that the org rule check would hold (a Block or Escalate rule it breaks) is filed as its
        held note only: no later turn posts it, so no hold is opened, and like a held completion the run keeps none of
        its text, live stream or thread (forget_held_reply). Returns the note, or None when nothing holds it."""
        from . import org_rule_check

        if not org_rule_check.holds(rule_check):
            return None
        broken = org_rule_check.holding_rules(rule_check)
        note = org_rule_check.held_note(c, "bot:" + row["bot_id"], broken[0])
        found = c.execute(
            "SELECT m.conversation_id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.id=?", (row["job_id"],)
        ).fetchone()
        self.forget_held_reply(c, row, row["id"], found[0] if found else None, note)
        return note

    def _say_reply(self, c, actor, target, text, conv, msg, refs, parent_id, aid, carried=False):
        """The reply to the message a turn answers (`msg`; for a turn a carrier started, the message it carries,
        reply_source): in that message's thread, or under `parent_id` in its sub-thread when the runner names one. The
        parent is checked as the attempt, whose grant is its own root (threads._bot_grant): it must be a message there
        that the bot can read, in a thread the bot can post to, reaching a target who can read it too. Anything else
        keeps the reply where the message was. threads.post makes or finds the sub-thread.

        A carrier's turn always posts through the write door as the bot under its turn's grant: addressed to the sender
        when that is a person or a bot that asked, and only when they are in the thread's audience; otherwise open in
        the thread, where the wake rule and the loop guard decide whom it starts. A thread the bot may no longer read
        or post in (it was removed, the thread was archived) withholds that reply, and the run is still done."""
        from . import threads

        if target == actor:
            # A check's own room (complete `own_check`): open in its thread, since a bot sends nothing to itself.
            return threads.post(
                c,
                threads.viewer(None, Identity(actor, "bot", attempt_id=aid)),
                conv["id"],
                text,
                refs=refs,
                in_reply_to=msg["id"],
            )
        if not carried and privacy.make_page_actor(c, actor, msg) == target:
            # The Assistant's answer belongs in the initiating person's private room, as its request does.
            return H._write_message(c, actor, target, text, conv, "say", refs, msg["id"], None, delivered_at=H.now())
        to = target if not carried or H.is_human(target) or msg["kind"] == "ask" else None
        v = threads.viewer(None, Identity(actor, "bot", attempt_id=aid))
        thread, under = conv, None
        # On a task's thread a reply stays in the thread, under what it answers (in_reply_to), never a sub-thread.
        if (
            parent_id
            and text
            and str(text).strip()
            and str(target).startswith(("human:", "bot:"))
            and threads.audience_of(threads.root_of(c, conv)) != "task"
        ):
            root = threads.root_of(c, conv)
            parent = H.message(c, parent_id)
            if (
                parent
                and root
                and parent["conversation_id"] == root["id"]
                and threads.readable(c, v, parent)
                and threads.can_post(c, v, root)
                and (to is None or threads.audience_has(c, root, to))
            ):
                if not carried:
                    return threads.post(
                        c,
                        v,
                        root["id"],
                        text,
                        refs=refs,
                        parent_message_id=parent_id,
                        to_actor=to,
                        in_reply_to=msg["id"],
                    )
                thread, under = root, parent_id
        if not carried:
            return H.say(c, actor, target, text, conversation_id=conv["id"], in_reply_to=msg["id"], refs=refs)
        if to and not threads.audience_has(c, thread, to):
            to = None
        # A refusal undoes whatever the post began (a sub-thread, a mention), and leaves the finished run standing.
        c.execute("SAVEPOINT carried_reply")
        try:
            sent = threads.post(
                c, v, thread["id"], text, refs=refs, parent_message_id=under, to_actor=to, in_reply_to=msg["id"]
            )
        except Problem as refusal:
            c.execute("ROLLBACK TO carried_reply")
            c.execute("RELEASE carried_reply")
            if refusal.status not in (403, 404):
                raise
            H.event(
                c,
                H.TICO_ACTOR,
                "reply.withheld",
                aid,
                {"bot": actor.split(":", 1)[1], "to": target, "reason": refusal.code},
            )
            return None
        except BaseException:
            c.execute("RELEASE carried_reply")
            raise
        c.execute("RELEASE carried_reply")
        return sent

    def retry(self, c, who, job_id, body):
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row or not self.auth.operator(c, who, row["bot_id"]):
            raise Problem("forbidden", "Only this bot's operator can retry uncertain work", 403)
        if not body.acknowledge_uncertain_effects or row["state"] != "uncertain":
            raise Problem("uncertain", "Reconcile any external effects before retrying", 409)
        if body.fresh_session:
            if c.execute(
                "SELECT 1 FROM job_recovery WHERE job_id=? AND attempt_id=? AND actor<>?",
                (job_id, row["attempt_id"], H.TICO_ACTOR),
            ).fetchone():
                raise Problem("uncertain", "A choice is already saved for this run. Refresh to see it.", 409)
            decision = self._decide(
                c,
                row,
                row["attempt_id"],
                "resume",
                "The operator reviewed the stopped run and requested a fresh session. Check prior work before repeating it.",
                who.actor,
                cause="burst_fresh_session",
                fresh_session=True,
            )
            compute_pool.retire_session(c, job_id)
            compute_pool.ask_fresh(c, row)
            return decision
        compute_pool.check_recovery(c, row["attempt_id"])
        c.execute("UPDATE jobs SET state='queued' WHERE id=?", (job_id,))
        H.event(c, who.actor, "job.retry", job_id)
        return {"job_id": job_id, "state": "queued"}

    # In backend/execution_review.py since task 4997 (M-2b): the same functions, bound here.
    reviewer = _review.reviewer
    review_jobs = _review.review_jobs
    reconcile_job = _review.reconcile_job
    run_now_held = _review.run_now_held
    _finish_recovery_review = _review._finish_recovery_review
    _decide = _review._decide
    hold_unrunnable = _review.hold_unrunnable
    drop_unreadable = _review.drop_unreadable
    release_limits = _review.release_limits
    release_deploy_drains = _review.release_deploy_drains
    auto_reconcile = _review.auto_reconcile
    _update_choice = staticmethod(_review._update_choice)
    _held_resumed = staticmethod(_review._held_resumed)
    _held_choice = staticmethod(_review._held_choice)
    _cut_off_note = staticmethod(_review._cut_off_note)
    _covered = staticmethod(_review._covered)
    _say_settled = staticmethod(_review._say_settled)
    _hand_to_maintainer = _review._hand_to_maintainer
    _operator = _review._operator
    _hand_to_operator = _review._hand_to_operator
    _tell_maintainer = _review._tell_maintainer
