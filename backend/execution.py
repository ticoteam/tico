"""Durable delivery, runner enrollment, and transactionally fenced execution attempts."""

import json
import logging
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
import time
from datetime import timezone
from types import SimpleNamespace

from clients import gateway, sessions

from . import area_hooks
from . import readiness as runner_readiness
from . import (
    agent_subscriptions,
    card_slot,
    start_places,
    org_turns,
    check_models,
    claude_login,
    credentials,
    learned,
    rooms,
    rules as wake_rule_engine,
    updates_chat,
    gateway_connection,
    inbox_isolation,
    login_holds,
    models_preset,
    providers,
    run_triggers,
    runner_versions,
    screen,
    task_models,
    usage_limits,
    wake_presets,
    wake_rules,
)
from . import runner_online
from . import task_privacy as privacy
from . import relationship_runs
from . import task_text_keys
from . import task_reads
from . import (
    bot_stops,
    browser_exit,
    claim_loads,
    cloud_access,
    cloud_machines,
    compute_pool,
    model_subscriptions,
    plan_exits,
    quarantine_stops,
    reconnects,
    run_failures,
    runner_states,
    runner_wire,
    runs,
    step_briefs,
    task_quarantine,
    thread_bot_digest,
    turn_budgets,
)
from .auth import Identity
from .batch_work import isolated, report, shared_check, shared_scope, storage_error
from .harnesses import bot_key, bot_keyed, reports_tool_calls, resolve_harness
from .run_diagnostics import HANDED_BACK, LAPSED, RESTART_TEXT, UNSTARTED_CATEGORIES, clean_stop_reported
from . import holds, lifecycle
from . import setup_drafts
from . import run_diagnostics as RD
from .store import H, P, Problem, bot_readiness, digest, encode, readiness_document
from .config import Settings
from . import bot_settings as BS
from . import channel_hooks as CH
from . import sources as SRC

# The wait after a usage limit whose provider gave no reset time; a reported reset is used instead.
LIMIT_COOLDOWN = 1800  # seconds a bot waits after its runtime reported a usage limit
LIMIT_COOLDOWN_LONG = 7200  # after the third limit in a row: the subscription window is spent, not busy
LIMIT_RESET_MAX = 8 * 86400  # a reported reset further off than a weekly window is not believed
LIMIT_STRIKES = 3
# An API key's own quota or billing refusal: the fix is the key's plan and billing, not waiting out a subscription window.
BILLING_LIMIT_RE = re.compile(
    r"quota exceeded\. check your plan|exceeded your current quota|insufficient[_ ]quota", re.I
)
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
# A run that found the Tico AI Gateway unavailable goes back in the queue (at most NO_EFFECT_TRIES - 1 times), and the
# bot first waits this long, doubled for each try: an outage is not asked again every few seconds.
GATEWAY_BACKOFF = 60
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


# A runner that advertises this starts a turn whose claim names `fork_thread` on a fork of that session
# (`claude --resume <thread> --fork-session`), leaving the original untouched (backend/wake_presets.py, session `fork`).
# Any other runner is handed no fork and starts the job on a fresh session.
FORK_SESSION = "fork_session_v1"
# A runner that advertises this starts a turn whose claim says `fresh_session` in a new session, and leaves its
# conversation's saved session as it was (backend/wake_presets.py, session `fresh`). Any other runner is not told,
# resumes as usual, and the run record then says the session was resumed.
FRESH_SESSION = "fresh_session_v1"


def oks_used(c, bot, since, until=None):
    """The OKs a person gave that this bot used (backend/task_asks.py `use`) between `since` and `until` (now): their
    subjects, such as "email_send:<id>". A run that used one acted outside the company: running it again would act
    again. None before the OK table exists (backend/task_asks.py makes it)."""
    if not H._has_table(c, "ok_grants"):
        return []
    return [
        row[0]
        for row in c.execute(
            "SELECT subject FROM ok_grants WHERE used_by_id=? AND used_at IS NOT NULL AND used_at>=? AND used_at<=?",
            (bot, since, until or H.now()),
        )
    ]


def positive_effect(c, aid, body):
    """Evidence the turn did real work even when its event stream looks empty (sparse host telemetry).

    Stream-kind silence alone used to requeue such a run as `attempt.no_effect_retry` despite recorded hub writes,
    usage, partial text, pushes or used OKs. Those mean a blind retry is unsafe; hold for review instead.
    """
    if (getattr(body, "text", None) or "").strip():
        return True
    if getattr(body, "pushes", None):
        return True
    # Output only: input tokens prove the prompt was sent, which a provider bills before erroring too.
    if getattr(body, "tokens_out", None):
        return True
    usage = getattr(body, "usage", None)
    if usage is not None:
        parts = [usage, *list(getattr(usage, "segments", None) or [])]
        if any(getattr(part, "output_tokens", 0) for part in parts):
            return True
    if c.execute("SELECT 1 FROM attempts WHERE id=? AND coalesce(writes,0)>0", (aid,)).fetchone():
        return True
    row = c.execute("SELECT bot_id,coalesce(started_at,created_at) began FROM attempts WHERE id=?", (aid,)).fetchone()
    return bool(row and oks_used(c, "bot:" + row["bot_id"], row["began"]))


def only_a_notice(c, aid, row, body):
    """Whether a stopped turn did nothing but report why it stopped, so nothing of it needs its session continued.
    Claude Code writes a limit or a refused request as an assistant message of its own, the same line as the turn's
    error, so "a message came back" is no evidence of work. Missing token counts are never proof here (a host may not
    report them). The proof is what the host promised and streamed: it reports every tool call and none came, no text
    streamed, each message is word for word a line the turn ended on, and no write, push, output or used OK shows.
    An older runner or a harness that makes no such promise never passes."""
    stopped_on = {error.strip() for error in limit_errors(c, aid) if error.strip()}
    for event in c.execute("SELECT kind,payload FROM attempt_events WHERE attempt_id=? ORDER BY seq", (aid,)):
        payload = json.loads(event["payload"] or "{}") or {}
        if event["kind"] == "tokens":
            usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
            if payload.get("output") or usage.get("output"):
                return False
        elif event["kind"] == "message":
            if str(payload.get("text") or "").strip() not in stopped_on:
                return False
        elif event["kind"] not in SILENT_KINDS:
            return False
    text = split_runner_notices(body.text or "")[0].strip()
    if (
        (text and text not in stopped_on)
        or body.yielded
        or positive_effect(c, aid, body.model_copy(update={"text": ""}))
    ):
        return False
    job = c.execute("SELECT * FROM jobs WHERE id=?", (row["job_id"],)).fetchone()
    facts = retry_facts(c, job, row["started_at"], H.now())
    return bool(facts["reported"] and not facts["calls"] and not facts["consumed"] and not facts["fallback_unknown"])


def turns_here(c, runner_id):
    """{bot: turns it holds on this computer now}."""
    return start_places.held(c, runner_id)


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


# The busy lists each runner sent with its latest claim: {runner id: (bots, lanes, monotonic time)}. Only the runner
# knows a lapsed lease whose worker still runs, or a bot whose worktrees it is maintaining: Health reads them here
# (bot_refusal). In memory: after a server restart they are empty until each runner's next claim, a second later.
CLAIMED_BUSY = {}
CLAIMED_FRESH = 120  # seconds a runner's busy lists are believed; a runner claims several times a second
# An idle runner whose event stream is up claims again only on a work event or after its backup poll (BACKUP_POLL_S,
# 300 s, in runner-rs/src/events.rs), so the company's stop-level waiter order believes its lists that long and a
# minute more: a computer still online and waiting is not mistaken for one that stopped claiming.
CLAIMED_WAITING_FRESH = 360


def note_claim(runner_id, body):
    """Keep the busy lists of every claim, before any early answer: Health and the company's stop-level waiter
    order read them, and a claim answered early (at the stop level, say) still says what the runner is running."""
    CLAIMED_BUSY[runner_id] = (
        frozenset(body.busy_bots or ()),
        frozenset(body.busy_lanes or ()),
        time.monotonic(),
        H.now(),
    )


def claiming(runner_id, fresh=CLAIMED_FRESH):
    """Whether the runner has claimed lately, so its busy lists are known. One that has stopped claiming (its own
    places are full, perhaps with a worker whose lease lapsed) takes nothing, however free the server thinks it is."""
    seen = CLAIMED_BUSY.get(runner_id)
    return bool(seen) and time.monotonic() - seen[2] <= fresh


def claimed_busy(runner_id, fresh=CLAIMED_FRESH):
    """(bots, {(bot, lane)}) the runner said were busy on its latest claim; empty when it has not claimed lately."""
    seen = CLAIMED_BUSY.get(runner_id)
    if not seen or time.monotonic() - seen[2] > fresh:
        return frozenset(), frozenset()
    return seen[0], frozenset(tuple(entry.split("|", 1)) for entry in seen[1] if "|" in entry)


def source_idle(c, runner_id, bot):
    seen = CLAIMED_BUSY.get(runner_id)
    expired = c.execute(
        "SELECT max(finished_at) FROM attempts WHERE bot_id=? AND runner_id=? AND state='expired' "
        "AND (started_at IS NOT NULL OR writes>0) AND json_extract(result,'$.outcome') IS NULL",
        (bot, runner_id),
    ).fetchone()[0]
    if expired and (not seen or seen[3] < expired):
        return False
    return not seen or (bot not in seen[0] and all(lane.partition("|")[0] != bot for lane in seen[1]))


def runner_forks(runner):
    """Whether this runner row (its `capabilities`) forks a session a claim names (FORK_SESSION)."""
    return bool(runner) and FORK_SESSION in capability_set(runner["capabilities"])


def runner_starts_fresh(runner):
    """Whether this runner row starts a claim's `fresh_session` in a session of its own (FRESH_SESSION)."""
    return bool(runner) and FRESH_SESSION in capability_set(runner["capabilities"])


def capability_set(capabilities_json):
    """A runner's capability flags as a set. Parsed each time it is asked: the claim parses its runner's row once per
    pass and passes the set to every check (candidate, _claim_refusal); Health and the flag helpers parse the row they hold."""
    return frozenset(H._json(capabilities_json, []) or [])


def session_task_id(c, bot, config, task_id):
    """The task a turn on `task_id` keys its session and lane on: its session root (H.session_root), so a subtask
    continues its parent's session."""
    return H.session_root(c, bot, task_id, config) if task_id else task_id


def computer_session_key(config, bot, task, task_root, conversation):
    return sessions.session_key(
        config,
        bot,
        task_root,
        conversation["id"],
        conversation["root_id"],
        conversation["audience_class"],
        bool(task and task.get("private")),
    )


def run_session_key(c, bot, config, run):
    """Recover the key of a run made before attempts recorded it."""
    if run["computer_session_key"]:
        return run["computer_session_key"]
    if run["lane"].startswith("task:"):
        return run["lane"]
    msg = H.message(c, run["message_id"], include_deleted=True)
    conv = H.conversation(c, msg["conversation_id"]) if msg else None
    task_id = work_task_id(msg, conv) if msg else run["task_id"]
    if not conv and not task_id:
        return None
    task = H.task(c, task_id) if task_id else None
    root = session_task_id(c, bot, config, task_id)
    if not conv:
        return sessions.session_key(config, bot, root, None, task_private=bool(task and task.get("private")))
    return computer_session_key(rooms.session_config(conv, bot, config), bot, task, root, thread_payload(c, conv, msg))


SAVED_SESSION_RUN = (
    "(started_at IS NOT NULL OR finished_at IS NOT NULL) "
    "AND runner_id IS NOT NULL AND thread_id IS NOT NULL AND thread_id<>''"
)
LATEST_SESSION_RUN_SQL = (
    "SELECT id,runner_id,thread_id,message_id,created_at,handed_runtime FROM attempts "
    f"WHERE bot_id=? AND computer_session_key=? AND {SAVED_SESSION_RUN} ORDER BY created_at DESC,rowid DESC LIMIT 1"
)


def latest_session_run(c, bot, key):
    """A point lookup also covers older saved threads whose keys were set during the upgrade."""
    return c.execute(LATEST_SESSION_RUN_SQL, (bot, key)).fetchone()


def latest_session_subscription(c, bot, key, runtime):
    """Subscription id of the latest saved session run for (bot, key, runtime), or None when none exists."""
    if not runtime:
        return None
    last = c.execute(
        "SELECT id FROM attempts "
        f"WHERE bot_id=? AND computer_session_key=? AND handed_runtime=? AND {SAVED_SESSION_RUN} "
        "ORDER BY created_at DESC,rowid DESC LIMIT 1",
        (bot, key, runtime),
    ).fetchone()
    if not last:
        return None
    given = model_subscriptions.handed(c, last["id"], runtime)
    return given["subscription_id"] if given else ""


def session_subscription_switched(c, bot, key, runtime, subscription_id):
    """Whether this turn switches the subscription paying for (bot, key, runtime) from the last saved session."""
    prev = latest_session_subscription(c, bot, key, runtime)
    return prev is not None and prev != (subscription_id or "")


def session_computer(c, bot, key):
    return c.execute(
        "SELECT runner_id,fence FROM session_computers WHERE bot_id=? AND session_key=?", (bot, key)
    ).fetchone()


def claim_session_fence(c, aid, bot, key, runner_id, switched=False):
    """Offer the next fence without advancing it for a lease handed back before start."""
    c.execute("UPDATE attempts SET computer_session_key=? WHERE id=?", (key, aid))
    previous = session_computer(c, bot, key)
    return previous["fence"] + (previous["runner_id"] != runner_id or bool(switched)) if previous else 0


def fork_source_current(c, bot, config, source, subscription_id=None, runtime=None):
    key = run_session_key(c, bot, config, source)
    if not key:
        return False
    if subscription_id is not None and session_subscription_switched(c, bot, key, runtime, subscription_id):
        return False
    home = session_computer(c, bot, key)
    if not home:
        return True
    if home["runner_id"] != source["runner_id"]:
        return False
    if not home["fence"]:
        return True
    # After a move, an earlier visit to the same computer may have left a different thread.
    latest = latest_session_run(c, bot, key)
    return bool(latest and latest["runner_id"] == source["runner_id"] and latest["thread_id"] == source["thread_id"])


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
    reset = 0
    for conversation in c.execute("SELECT id,participants FROM conversations").fetchall():
        if "bot:" + bot not in json.loads(conversation["participants"]):
            continue
        c.execute(
            "INSERT INTO session_epochs VALUES(?,1,?) ON CONFLICT(conversation_id) DO UPDATE SET "
            "epoch=epoch+1,updated_at=excluded.updated_at",
            (conversation["id"], H.now()),
        )
        reset += 1
    return reset


def model_changed_since(c, bot, since):
    """Whether a person moved the bot to another model in Settings after `since`, a turn's lease. Only for a turn
    leased before its claim recorded the model it handed out (ran_another_model)."""
    return (
        c.execute(
            "SELECT 1 FROM bot_transitions WHERE bot=? AND kind='model' AND state='applied' AND applied_at>? LIMIT 1",
            (bot, since),
        ).fetchone()
        is not None
    )


def ran_another_model(c, settings, attempt):
    """Whether the bot is now set to another runtime or model than the one its claim handed this turn. The turn runs
    on what it was handed, so what it meets (a usage limit, a provider thread) is that model's, not the bot's now
    (Dev 334: a rate-limited bot can be moved off the spent model while a turn is out). An effort change, or a move
    away and back, leaves the turn on the bot's own model, and its limit holds (Dev 353). A turn on a task model or
    a check model ran on that one, so the bot's own model moving says nothing about it."""
    if task_models.off_bot_model(c, attempt["id"]):
        return False
    from .shared_bots import follow

    row = c.execute(BS.ONE_SQL, (attempt["bot_id"],)).fetchone()
    now = providers.bot_choice(c, settings, follow(c, attempt["bot_id"], json.loads(row[0]) if row and row[0] else {}))
    handed = c.execute("SELECT handed_runtime,handed_model FROM attempts WHERE id=?", (attempt["id"],)).fetchone()
    if not handed or handed["handed_runtime"] is None:
        return model_changed_since(c, attempt["bot_id"], attempt["created_at"])
    return (handed["handed_runtime"], handed["handed_model"]) != tuple(now)


def model_choice(c, settings, bot):
    """The (runtime, model) the bot's own turns are handed now."""
    row = c.execute(BS.ONE_SQL, (bot,)).fetchone()
    return tuple(providers.bot_choice(c, settings, json.loads(row[0]) if row and row[0] else {}))


def model_change_hold(c, settings, bot):
    """Why the model a limited bot was just moved to waits too, or "": its login on the bot's computer is held
    (backend/login_holds.py), "gateway" when that login is the Tico AI Gateway's (the new model is a Tico model on the
    same company key). Only then does the bot stay Rate limited after the move (Dev 353)."""
    hold = own_login_hold(c, settings, bot)
    if (hold.get("until") or "") > H.now():
        return "gateway" if hold.get("profile") == login_holds.GATEWAY else "login"
    return ""


def lift_after_model_change(c, settings, actor, bot, was):
    """A person moved the bot from `was` (model_choice before the change) to another model: a usage limit that was the
    old model's lifts, and the new model starts on the queued work now. A turn still out on the old model keeps the bot
    at work. When the new model waits on the same spent login or Gateway key (model_change_hold), the bot stays Rate
    limited and says so. An effort-only change leaves the bot on the spent model: nothing lifts."""
    if (H.status(c, bot) or {}).get("state") != "limited" or model_choice(c, settings, bot) == tuple(was):
        return
    why = model_change_hold(c, settings, bot)
    shared = "the same Tico AI Gateway key" if why == "gateway" else "the same login"
    relieve(
        c,
        settings,
        actor,
        bot,
        "Model changed",
        held=f"Model changed; the new model uses {shared}, which is still at its usage limit",
        free="Model changed; queued work resumes",
    )


def lift_after_connection_change(c, settings, actor, bot):
    """The bot's connection changed (it moved to another computer, so another login; a computer's login was switched
    to another account): a usage limit it showed was the previous login's. Only a hold on the login it runs on now
    counts (backend/login_holds.py): with none the bot is free and its queued work starts now; with one (and no
    fallback to take the turn) it shows Rate limited and names that hold's end."""
    hold = own_login_hold(c, settings, bot)
    until = hold.get("until") or ""
    held = (
        "Connection changed; the Tico AI Gateway key is still at its usage limit"
        if hold.get("profile") == login_holds.GATEWAY
        else "Connection changed; the new login is at its usage limit"
        + (f" until {until[11:16]} UTC" if until > H.now() else "")
    )
    relieve(c, settings, actor, bot, "Connection changed", held=held, free="Connection changed; queued work resumes")


def relieve(c, settings, actor, bot, reason, held="", free=""):
    """The one way a bot's usage-limit status follows the login holds after something changed them (Try now, another
    connection or model, a hold that ran out): it shows Rate limited exactly while cooling_off says its next turn
    waits. `held` is its line while a hold still keeps it waiting (empty: its status is left as it is), `free` its line
    once none does. Returns whether it is free."""
    if cooling_off(c, settings, bot):
        if held:
            H.status_set(c, actor, bot, state="limited", focus=held, reason=reason)
        return False
    if (H.status(c, bot) or {}).get("state") == "limited":
        out = c.execute(
            "SELECT 1 FROM attempts WHERE bot_id=? AND state IN ('leased','running') LIMIT 1", (bot,)
        ).fetchone()
        until = own_login_hold(c, settings, bot).get("until") or ""
        if free and until > H.now():
            # Its own login is still held, but a fallback takes its turns (login_refusal).
            free = f"Its login is at its usage limit until {until[11:16]} UTC; queued work runs on its fallback"
        H.status_set(
            c,
            actor,
            bot,
            state="running" if out else "idle",
            focus="Working on other tasks" if out else free,
            reason=reason,
        )
    return True


def lift_limited_on_computer(c, settings, actor, runner_id, runtime):
    """Re-judge each Rate limited bot on this computer that runs `runtime`, as its primary or its named fallback
    (lift_after_connection_change). Its config is the one a claim runs (shared_bots.follow). Call it after the
    computer's sign-in for `runtime` has changed in the database: the re-judge reads the login the bot would use now."""
    from .shared_bots import follow

    record = providers.load(c, settings)
    for row in c.execute(
        "SELECT s.bot FROM bot_status s JOIN assignments a ON a.bot=s.bot "
        "WHERE s.state='limited' AND a.runner_id=? ORDER BY s.bot",
        (runner_id,),
    ).fetchall():
        config = c.execute(BS.ONE_SQL, (row[0],)).fetchone()
        filled = providers.fill(record, follow(c, row[0], json.loads(config[0]) if config and config[0] else {}))
        if runtime == filled.get("runtime") or runtime in model_subscriptions.turn_runtimes(filled):
            lift_after_connection_change(c, settings, actor, row[0])


def lift_after_login_switch(c, settings, actor, runner_id, runtime):
    """A computer's login for `runtime` was switched to another account or key: the hold on it was the old account's.
    It ends as Try now does (login_holds.try_now: one probe turn tests the new account), and every bot that was
    Rate limited on it is freed."""
    for key in {k for k in (login_holds.canonical(c, runner_id, "", runtime), "") if k is not None}:
        login_holds.try_now(c, runner_id, key, runtime)
    lift_limited_on_computer(c, settings, actor, runner_id, runtime)


# The room messages a claim hands its turn (the runner forwards only what arrived since the session last answered).
HISTORY_PAGE = 50


def lane_history(c, bot, config, history, conversation, lane):
    """The part of a room's page a turn in `lane` reads: the messages whose own lane (job_lane) is that
    lane, so the main session never reads task traffic and a task's session never reads the main chat or
    another task. The main chat's quiet task lines (`refs.task_started`, `refs.task_report`) are the main
    session's: how it hears that a task started and where it got to."""
    memo = {}

    def lane_of(message):
        refs = message.get("refs") or {}
        if refs.get("task_report") or refs.get("task_started"):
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

    found = c.execute(BS.ONE_SQL, (bot,)).fetchone()
    return task_goal(c, bot, follow(c, bot, json.loads(found[0] or "{}")) if found else {}, task)


def stopper(c, person):
    """The name of the person who pressed Stop, as the "Stopped by" line shows it."""
    return (H.human(c, H.actor_id(person)) or {}).get("name") or H.actor_id(person)


def settle_status(c, bot, state, focus, claimed=None, task_id=None, stop=None):
    """The status a finished or lapsed turn leaves its bot in. While another of its turns is still out,
    the bot is still at work, so an idle or crashed turn does not mark the whole bot idle or crashed;
    the held run keeps its own item in Health. A usage limit is the subscription's, so one lane's limit
    holds for the whole bot until its cooldown passes, even when a previously claimed turn starts or
    restores its lease afterwards. A turn claimed after it (a person's message, Try now) that settles
    shows the limit has lifted. `claimed` is when the turn was leased, None when unknown. `stop` is the run that
    ended without finishing, which the status line then explains (`last_stop`); any other settled status forgets it."""
    if state in ("idle", "crashed", "running"):
        status = H.status(c, bot) or {}
        if (
            status.get("state") == "limited"
            and status.get("changed_at")
            and limit_until(c, bot, status["changed_at"]) > H.now()
            and (state == "running" or claimed is None or claimed < status["changed_at"])
        ):
            return
    if state in ("idle", "crashed"):
        if c.execute(
            "SELECT 1 FROM attempts WHERE bot_id=? AND state IN ('leased','running') LIMIT 1", (bot,)
        ).fetchone():
            # No count and no task: the other turns may be on private tasks this status's readers cannot see.
            H.status_set(c, H.TICO_ACTOR, bot, state="running", focus="Working on other tasks", task_id="")
            return
    if stop:
        from .repositories import save_metadata

        save_metadata(c, LAST_STOP + bot, {"attempt_id": stop, "at": H.now()})
    else:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (LAST_STOP + bot,))
    H.status_set(
        c, H.TICO_ACTOR, bot, state=state, focus=focus, **({"task_id": task_id} if task_id is not None else {})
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


def last_stop(c, bot, status):
    """Why a bot's last run ended without finishing, for its page header: one plain line, whether a person must act
    (`needs_person`, shown red) or not (`soft`, shown grey), the one action that exists (`review`: retry or dismiss a
    run that stopped partway) and the reason in plain words. None when its last run finished, or when the run that
    did not start is no longer waiting (its work was covered elsewhere, or it was withdrawn): nothing to say."""
    state = (status or {}).get("state")
    if state not in ("idle", "crashed"):
        return None
    from .repositories import metadata
    from .read_cache import one

    mark = metadata(c, LAST_STOP + bot)
    attempt = one(c, STOP_ATTEMPT_SQL, (mark["attempt_id"],)) if mark.get("attempt_id") else None
    at = (attempt["finished_at"] if attempt else None) or status.get("changed_at")
    # An older held task must not replace the run that produced the current status.
    held = (
        (one(c, HELD_RUN_SQL, (bot, mark["attempt_id"])) if mark.get("attempt_id") else one(c, HELD_SQL, (bot,)))
        if state == "crashed"
        else None
    )
    if held:
        run = one(c, HELD_ATTEMPT_SQL, (held["attempt_id"],)) if held["attempt_id"] else None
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
        if said.endswith(RD.OLD_HAS_IT):  # saved before the rename: read under the current name
            said = said[: -len(RD.OLD_HAS_IT)] + RD.AGENT_OPS_HAS_IT
        if said.endswith(RD.AGENT_OPS_HAS_IT):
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
                    f"Its computer took this run {RD.SAME} times and never started it."
                    if RD.LAPSED_WHY in str(attempt["final_text"])
                    else f"Its computer took this run {PRE_START_TRIES} times and never started it."
                    if RD.MISSED_WHY in str(attempt["final_text"])
                    else f"Its computer handed this run back {RD.SAME} times for the same reason."
                ),
                "text": said,
            }
        # RD.SAME silent lapses in a row (LAPSED_WHY in its text), or PRE_START_TRIES missed starts: the
        # text names the computer and what to do about it (expire()).
        tries = RD.SAME if RD.LAPSED_WHY in str(attempt["final_text"]) else PRE_START_TRIES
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
        job = one(c, STOP_JOB_SQL, (attempt["job_id"],))
        if not job or job["state"] != "queued":  # taken again, or no longer waiting: nothing to explain
            return None
        returned = (attempt["final_text"] or "").startswith(HANDED_BACK)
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
            "text": NOT_STARTED,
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


def queued_task_sql():
    """Match message_task_id's string/list handling before testing interrupted work."""
    refs = []
    # The Unicode whitespace stripped by Python's _task_ref, including older saved refs.
    whitespace = "char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288)"
    for path in ("$.task", "$.task_id"):
        value = f"json_extract(m.refs,'{path}')"
        refs.append(
            f"CASE WHEN json_type(m.refs,'{path}')='text' THEN nullif(trim({value},{whitespace}),'') "
            f"WHEN json_type(m.refs,'{path}')='array' THEN (SELECT trim(value,{whitespace}) "
            f"FROM json_each(m.refs,'{path}') WHERE type='text' AND trim(value,{whitespace})<>'' "
            "ORDER BY key LIMIT 1) END"
        )
    return "coalesce(" + ",".join(refs) + f",nullif(trim(cv.task_id,{whitespace}),''))"


def reports_tools(c, attempt_id, config):
    """True when an attempt's silence about tools proves it called none: its harness always reports tool calls,
    or the run itself said it does (a `status` event with `tool_events`, sent by Claude and Codex runners that
    report each call; an older runner of the same harness does not, and its silence proves nothing). The latest
    such event counts, ahead of the harness: a turn that falls back to another host sends `tool_events: false`
    when it hops."""
    row = c.execute(
        "SELECT json_extract(payload,'$.tool_events') AS said FROM attempt_events "
        "WHERE attempt_id=? AND kind='status' AND json_extract(payload,'$.tool_events') IS NOT NULL "
        "ORDER BY seq DESC LIMIT 1",
        (attempt_id,),
    ).fetchone()
    if row:
        return bool(row['said'])
    return reports_tool_calls(config, config.get('runtime'))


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


def restart_reported(c, attempt_id):
    """Only the computer's own report that it stopped the turn relaxes generic tool uncertainty; a lost lease does not.
    A restart is its completion text (RESTART_TEXT). A clean stop is only its saved diagnostic (`clean_stop_reported`):
    the completion text is the model's reply, so it never counts; the diagnostic still counts when the completion never
    reached the hub."""
    row = c.execute("SELECT state,result FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if not row or row['state'] not in ('interrupted', 'expired'):
        return False
    result = json.loads(row['result'] or '{}')
    if result.get('outcome') == 'interrupted' and result.get('text') == RESTART_TEXT:
        return True
    return clean_stop_reported(c, attempt_id) is not None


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


def flag_cut(c, cause, update=None):
    """Flag every live run (leased or running) as cut by `cause`: 'update' as Tico's update starts (`update` its
    target), 'restart' as the hub starts on the runs its last process held. How many it flagged now. A run has one flag
    per cause, so a hub that starts again while the run is still live (its computer carried on) writes nothing new."""
    live = c.execute("SELECT id,bot_id,job_id,created_at FROM attempts WHERE state IN ('leased','running')").fetchall()
    if not live:
        return 0
    # A run's flags come after its creation, so the read starts at the oldest live run (events_ts), not the table's start.
    flagged = {
        target
        for target, detail in c.execute(
            "SELECT target,detail FROM events WHERE action=? AND created_at>=?",
            (UPDATE_CUT, min(row['created_at'] for row in live)),
        )
        if (json.loads(detail or '{}') or {}).get('cause') == cause
    }
    fresh = [row for row in live if row['id'] not in flagged]
    for row in fresh:
        H.event(
            c,
            H.TICO_ACTOR,
            UPDATE_CUT,
            row['id'],
            {'bot': row['bot_id'], 'job_id': row['job_id'], 'cause': cause, **({'update': update} if update else {})},
        )
    return len(fresh)


def cut_by_update(c, attempt_id):
    """How Tico's update or a hub restart cut this run, {'cause': 'update' or 'restart', 'at': when}, else None. Only a
    lapsed or interrupted run counts: never one that reported its own end, a Stop (a person's or a quarantine's) or a
    usage limit, which keep their own rules. The updater restarts the runners after it reports its finish, so an
    unflagged run that began just after the update counts too. A flag counts only for a run already started when it
    was written: a lease claimed before the cut and started after it ran on the new hub, so its lapse is an ordinary
    one."""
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
    result = json.loads(row['result'] or '{}') or {}
    if result.get('limited') or result.get('limit_source'):
        return None
    window = Settings.lease_seconds + UPDATE_MARGIN_S
    flagged = c.execute(
        "SELECT created_at,detail FROM events WHERE action=? AND target=? ORDER BY created_at", (UPDATE_CUT, attempt_id)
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
        if row['finished_at'] <= H.shift(base, seconds=window):
            update = any((json.loads(f['detail'] or '{}') or {}).get('cause') == 'update' for f in flags)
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
        {'cause': 'update', 'at': row['finished_at']} if row['finished_at'] <= H.shift(base, seconds=window) else None
    )


def restart_cause(facts):
    """How a review card names the restart that ended a run: Tico's own update, or the computer's report of one."""
    return "The computer reported a restart" + (" during Tico's update" if facts['update'] else "")


def run_limit_minutes(c, attempt_id):
    """Recognize the runner's terminal run-budget cut, never a provider quota or Gateway limit."""
    row = c.execute("SELECT state,stop_requested_at,result FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if not row or row['state'] != 'interrupted' or row['stop_requested_at']:
        return None
    result = json.loads(row['result'] or '{}')
    if result.get('outcome') != 'interrupted' or restart_reported(c, attempt_id):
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


def harness_died(c, attempt_id):
    """How the run's harness process ended under it ('Process exited (exit code 0)', killed, crashed or out of memory),
    as its computer reported (a `process_exit` event, runner-rs execute.rs), else None. Never a Stop, a restart or clean
    stop of the computer, or a time limit: those keep their own rules. As in diagnostics, the newest terminal cause wins."""
    row = c.execute("SELECT state,stop_requested_at FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if not row or row['state'] not in ('interrupted', 'failed') or row['stop_requested_at']:
        return None
    if restart_reported(c, attempt_id):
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


def harness_deaths(c, job):
    """Count consecutive started attempts of this job, including folded inputs, whose harness died, up to 2."""
    deaths = 0
    for row in c.execute(
        "SELECT id FROM attempts WHERE started_at IS NOT NULL AND (job_id=? OR id IN "
        "(SELECT attempt_id FROM attempt_inputs WHERE message_id=?)) "
        "ORDER BY started_at DESC,created_at DESC,rowid DESC LIMIT 2",
        (job['id'], job['message_id']),
    ):
        if harness_died(c, row['id']) is None:
            break
        deaths += 1
    return deaths


def run_limit_cuts(c, job):
    """Count consecutive started attempts of this job, including folded inputs, up to the hold cap."""
    cuts = 0
    rows = c.execute(
        "SELECT id FROM attempts WHERE started_at IS NOT NULL AND (job_id=? OR id IN "
        "(SELECT attempt_id FROM attempt_inputs WHERE message_id=?)) "
        "ORDER BY started_at DESC,created_at DESC,rowid DESC LIMIT 2",
        (job['id'], job['message_id']),
    )
    for row in rows:
        if run_limit_minutes(c, row['id']) is None:
            break
        cuts += 1
    return cuts


def outside_actions(c, job, started, finished):
    actions = set()
    # Tool output may mention a command without executing it. Prefer the invocation's start summary and
    # keep only operation labels: arguments and output must never enter widely visible hold reasons.
    evidence = {}
    for row in c.execute(
        "SELECT seq,payload FROM attempt_events WHERE attempt_id=? AND kind='tool' ORDER BY seq", (job['attempt_id'],)
    ):
        call = json.loads(row['payload'] or '{}')
        key = call.get('item_id') or f"seq:{row['seq']}"
        first = evidence.get(key)
        is_start = call.get('status', call.get('state')) in ('started', 'running', 'in_progress')
        if first is None or is_start:
            evidence[key] = call
    for call in evidence.values():
        name = str(call.get('tool') or call.get('name') or '').split('__')[-1]
        if name in OUTSIDE_TOOLS:
            actions.add(OUTSIDE_TOOLS[name])
        labels = call.get('outside_actions')
        classified = isinstance(labels, list) and all(
            isinstance(label, str) and label in OUTSIDE_LABELS for label in labels
        )
        if classified:
            # Only canonical labels may reach review reasons; never trust arbitrary event text as a label.
            actions.update(labels)
        summary = str(call.get('summary') or '')
        if not classified and name in ('Bash', 'bash', 'shell', 'exec_command'):
            program = summary.strip().rsplit('/', 1)[-1].lower()
            if program in LEGACY_OUTSIDE_PROGRAMS:
                actions.add(LEGACY_OUTSIDE_PROGRAMS[program])
        # Compatibility with older command-bearing events. Output never overrides invocation evidence.
        actions.update(label for label, pattern in OUTSIDE_ACTIONS if pattern.search(summary))
    return sorted(actions)


def retry_facts(c, job, started, finished):
    """What a held run did, judged once for both the sweep that retries a safe one by itself (`auto_reconcile`) and
    the review card that recommends a person's choice (`review_jobs`), so the two can never disagree: its recorded
    calls, the ones that can change things, the OKs it used, whether its host's silence proves anything, how
    many times it has started, and named outside actions that can hold a computer-reported restart."""
    config = c.execute(BS.ONE_SQL, (job['bot_id'],)).fetchone()
    declared = json.loads(config[0]) if config else {}
    calls = recorded_tools(c, job['attempt_id'])
    reads = READ_ONLY_TOOLS | (SHELL_CALLS if read_only_shells(c, job['attempt_id']) else frozenset())
    acted = sorted({call['tool'] for call in calls if call['tool'] not in reads})
    window = (started or job['created_at'], finished or H.now())
    # An OK the bot used while this run was going holds it: another lane's use in the same window holds it too, which
    # only asks a person more often, never less.
    used = oks_used(c, 'bot:' + job['bot_id'], *window)
    consumed = len(used)
    reported = reports_tools(c, job['attempt_id'], declared)
    # A message folded into another job's run counts that run as one of its own starts.
    starts = c.execute(
        "SELECT count(*) FROM attempts WHERE started_at IS NOT NULL AND (job_id=? OR id IN "
        "(SELECT attempt_id FROM attempt_inputs WHERE message_id=?))",
        (job['id'], job['message_id']),
    ).fetchone()[0]
    timeout = run_limit_minutes(c, job['attempt_id'])
    # A run its own time limit cut was not cut by the update, whenever it ended.
    update = None if timeout else cut_by_update(c, job['attempt_id'])
    restart = restart_reported(c, job['attempt_id'])
    # Its harness process died under it (killed or crashed): not the bot's choice, so it resumes once (auto_reconcile).
    died = None if timeout or update else harness_died(c, job['attempt_id'])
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
    outside = outside_actions(c, job, started, finished) if restart or lease_lost or timeout or update or acted else []
    result = c.execute("SELECT result FROM attempts WHERE id=?", (job['attempt_id'],)).fetchone()
    result = json.loads(result[0] or '{}') if result else {}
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
        'limit_cuts': run_limit_cuts(c, job) if timeout else 0,
        'died': died,
        'deaths': harness_deaths(c, job) if died else 0,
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


def read_only_shells(c, attempt_id):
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
    row = c.execute("SELECT state,coalesce(writes,0) AS writes FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if not row or row['state'] != 'expired' or row['writes']:
        return False
    evidence = {}
    for event in c.execute(
        "SELECT seq,payload FROM attempt_events WHERE attempt_id=? AND kind='tool' ORDER BY seq", (attempt_id,)
    ):
        call = json.loads(event['payload'] or '{}') or {}
        if str(call.get('tool') or call.get('name') or '') not in SHELL_CALLS:
            continue
        key = call.get('item_id') or f"seq:{event['seq']}"
        if key not in evidence or call.get('status', call.get('state')) in ('started', 'running', 'in_progress'):
            evidence[key] = call
    return bool(evidence) and all(
        call.get('outside_actions') == [] and call.get('reads_only') is True for call in evidence.values()
    )


def recorded_tools(c, attempt_id):
    """Each tool call an attempt reported, in order, with its latest status: what a person reviewing the stopped
    run sees, and what decides whether it may run again on its own."""
    calls = {}
    for row in c.execute(
        "SELECT seq,payload FROM attempt_events WHERE attempt_id=? AND kind='tool' ORDER BY seq", (attempt_id,)
    ):
        p = json.loads(row["payload"] or "{}") or {}
        key = p.get("item_id") or f"seq:{row['seq']}"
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


def owner_name(c, actor):
    """The name a person knows a task's owner by: the bot's display name or the person's name."""
    if not actor:
        return ""
    row = (H.bot(c, H.actor_id(actor)) if H.is_bot(actor) else H.human(c, H.actor_id(actor))) or {}
    return row.get("display_name") or row.get("name") or H.actor_id(actor)


def quiet_source_wait(c, job, facts=None, *, started_counts=None, attempt_times=None):
    """A proven safe second computer loss needs source recovery, not a person's effects review.

    `started_counts` / `attempt_times` are optional preloads from `_readable_held` so a status/operations
    pass does not SELECT count/attempt once per uncertain job.
    """
    if not job['attempt_id']:
        return False
    started = (started_counts or {}).get(job['id'])
    if started is None:
        started = c.execute(
            "SELECT count(*) FROM attempts WHERE job_id=? AND started_at IS NOT NULL", (job['id'],)
        ).fetchone()[0]
    if started < 2:
        return False
    attempt = (attempt_times or {}).get(job['attempt_id'])
    if attempt is None:
        attempt = c.execute('SELECT started_at,finished_at FROM attempts WHERE id=?', (job['attempt_id'],)).fetchone()
    facts = facts or retry_facts(c, job, attempt['started_at'], attempt['finished_at'])
    return facts['safe'] and facts['lease_lost']


def _held_key(who, actor, bot):
    # task_sql's fence depends on the role as well as the actor.
    return ("readable_held", repr(actor), who.role, bot)  # repr: a run's principal keys its own reads


def _readable_held(c, who, auth, bot):
    """The bot's runs saved for later that `who` may read, oldest first, each with its task when `who` may read that
    under the same rule as reading it (`auth.task_sql`), else None. A run on a task `who` may not read comes with
    task None and readable False, so it is counted without its title.

    Operations / status call held_runs, isolation_refused and stopped_rows for the same bot; cache the list for the
    read snapshot and batch message/attempt privacy once instead of message_readable per uncertain job per caller.
    `prime_readable_held` fills it for every uncertain bot at once.
    """
    from . import read_cache

    actor = privacy.actor(who)
    values = read_cache.cache(c)
    key = _held_key(who, actor, bot)
    if values is not None and key in values:
        return iter(values[key])
    out = _readable_held_for(c, who, auth, [bot])[bot]
    if values is not None:
        values[key] = out
    return iter(out)


def prime_readable_held(c, who, auth, bots):
    """`_readable_held` for many bots in one set of reads, kept for this snapshot (a status or operations page
    checks every stopped run of every bot): the queries scale with the runs, not with the bots."""
    from . import read_cache

    values = read_cache.cache(c)
    if values is None:
        return
    actor = privacy.actor(who)
    todo = [bot for bot in dict.fromkeys(bots) if _held_key(who, actor, bot) not in values]
    if not todo:
        return
    found = _readable_held_for(c, who, auth, todo)
    chosen = _tico_chosen_for(c, who, todo)
    for bot in todo:
        values[_held_key(who, actor, bot)] = found[bot]
        values[("tico_chosen", repr(actor), bot)] = chosen[bot]


def _readable_held_for(c, who, auth, bots):
    """{bot: [(row, task or None, readable)]} for the stopped runs of `bots`, each bot's list oldest first."""
    actor = privacy.actor(who)
    fence = auth.task_sql(c, who)
    marks = ",".join("?" * len(bots))
    # A run Tico itself chose for (an update cut waiting for its lane, auto_reconcile) is nobody's to review.
    rows = list(
        c.execute(
            "SELECT m.*,j.attempt_id,j.id AS job_id,j.bot_id AS held_bot FROM jobs j JOIN messages m ON m.id=j.message_id "
            f"WHERE j.bot_id IN ({marks}) AND j.state='uncertain' AND NOT EXISTS(SELECT 1 FROM job_recovery r "
            "WHERE r.job_id=j.id AND r.attempt_id=j.attempt_id AND r.actor=?) ORDER BY j.created_at",
            [*bots, H.TICO_ACTOR],
        )
    )
    shown = {m["id"] for m in privacy.readable_messages(c, actor, rows)}
    privacy.prime_attempts(c, [r["attempt_id"] for r in rows if r["id"] in shown and r["attempt_id"]])
    kept = [
        r
        for r in rows
        if r["id"] in shown and (not r["attempt_id"] or privacy.attempt_readable(c, actor, r["attempt_id"]))
    ]
    job_ids = [r["job_id"] for r in kept]
    jobs = {}
    for part in H.chunks(job_ids):
        marks = ",".join("?" * len(part))
        jobs.update({j["id"]: j for j in c.execute(f"SELECT * FROM jobs WHERE id IN ({marks})", part)})
    # A job with no started attempt counts 0 here, so quiet_source_wait never falls back to its own SELECT.
    started_counts, attempt_times = dict.fromkeys(job_ids, 0), {}
    if job_ids:
        for part in H.chunks(job_ids):
            marks = ",".join("?" * len(part))
            for r in c.execute(
                f"SELECT job_id, count(*) n FROM attempts WHERE job_id IN ({marks}) "
                "AND started_at IS NOT NULL GROUP BY job_id",
                part,
            ):
                started_counts[r["job_id"]] = r["n"]
        aids = [r["attempt_id"] for r in kept if r["attempt_id"]]
        for part in H.chunks(aids):
            marks = ",".join("?" * len(part))
            for a in c.execute(f"SELECT id, started_at, finished_at FROM attempts WHERE id IN ({marks})", part):
                attempt_times[a["id"]] = a
    named = []
    for row in kept:
        job = jobs.get(row["job_id"])
        if not job or quiet_source_wait(c, job, started_counts=started_counts, attempt_times=attempt_times):
            continue
        message = H.message(c, row["id"])  # parsed refs: a comment or notice names its task there
        if not message:
            named.append((row, None))
            continue
        named.append((row, H.message_task_id(message, H.conversation(c, message["conversation_id"]))))
    # The tasks the runs name, read together (with their tags, as H.task reads one), and which of them `who` may
    # read: three statements however many runs.
    tasks, fenced = {}, set()
    ids = sorted({str(task_id) for _row, task_id in named if task_id})
    for part in H.chunks(ids):
        marks = ",".join("?" * len(part))
        found = [dict(r) for r in c.execute(f"SELECT * FROM tasks tasks WHERE id IN ({marks})", part)]
        H.hydrate_task_tags(c, found)
        tasks.update({r["id"]: r for r in found})
    private_ok = [task_id for task_id, task in tasks.items() if H.task_private_readable(c, actor, task)]
    for part in H.chunks(private_ok):
        marks = ",".join("?" * len(part))
        fenced.update(r[0] for r in c.execute(f"SELECT id FROM tasks WHERE id IN ({marks}) AND {fence}", part))
    out = {bot: [] for bot in bots}
    for row, task_id in named:
        task = tasks.get(str(task_id)) if task_id else None
        readable = bool(task and task["id"] in fenced)
        if task and not readable:
            out[row["held_bot"]].append((row, None, False))
        else:
            out[row["held_bot"]].append((row, task, True))
    return out


def tico_chosen(c, who, bot):
    """How many of the bot's runs saved for later that `who` may read wait only for Tico's own choice to apply (an
    update cut behind live work in its lane, auto_reconcile): nobody's to review, so no line counts them. Read for
    every bot at once by prime_readable_held, so a status page pays no statement per bot for it."""
    from . import read_cache

    values, key = read_cache.cache(c), ("tico_chosen", repr(privacy.actor(who)), bot)
    if values is not None and key in values:
        return values[key]
    return _tico_chosen_for(c, who, [bot])[bot]


def _tico_chosen_for(c, who, bots):
    actor, out = privacy.actor(who), dict.fromkeys(bots, 0)
    rows = []
    for part in H.chunks(list(bots)):
        rows.extend(
            c.execute(
                "SELECT m.*,j.attempt_id,j.bot_id AS held_bot FROM jobs j JOIN messages m ON m.id=j.message_id "
                "JOIN job_recovery r ON r.job_id=j.id AND r.attempt_id=j.attempt_id "
                f"WHERE j.bot_id IN ({','.join('?' * len(part))}) AND j.state='uncertain' AND r.actor=?",
                (*part, H.TICO_ACTOR),
            )
        )
    shown = {m["id"] for m in privacy.readable_messages(c, actor, rows)} if rows else set()
    for r in rows:
        if r["id"] in shown and (not r["attempt_id"] or privacy.attempt_readable(c, actor, r["attempt_id"])):
            out[r["held_bot"]] += 1
    return out


def held_runs(c, who, auth, bot, limit=3):
    """The tasks of a bot's stopped runs held for review that `who` may read, oldest first: title and owner.
    A task counts only under the same rule as reading it (`auth.task_sql`), so a company task involving a bot
    the reader may not read stays unnamed."""
    held, seen = [], set()
    for row, task, _ in _readable_held(c, who, auth, bot):
        # A request folded into a run shares the run's row: one title per run, however many jobs it settles.
        key = row["attempt_id"] or row["job_id"]
        if key in seen:
            continue
        seen.add(key)
        if task:
            held.append(
                {"title": task["title"], "owner_id": task["owner_id"], "owner_name": owner_name(c, task["owner_id"])}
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


def stop_cause(attempt, update=False):
    """One STOP_WHY key for a held run's attempt, from what the run recorded, never from the bot's own text: a Billing
    task's answer that says "quota" is not a usage limit. `update` is cut_by_update's answer for the run."""
    if not attempt:
        return "partway"
    if attempt["stop_requested_at"]:
        return "stopped"
    try:
        result = json.loads(attempt["result"] or "{}")
    except (TypeError, ValueError):
        result = {}
    result = result if isinstance(result, dict) else {}
    source = result.get("limit_source") if isinstance(result.get("limit_source"), dict) else {}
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


def stopped_rows(c, who, auth, bot, limit=5):
    """The bot's stopped runs that `who` may read, one row per run (a message folded into a run rides on its row),
    oldest first, for Needs you: (rows, runs). A row has the task title ("A chat request" outside a task, None for
    a task `who` may not read), why it stopped, whether that is `routine`, whether Try again is the safe pick
    (`retry`, by the same rule as the review card, retry_facts), when it stopped, and the jobs a decision settles.
    A choice saved while the bot's lane was busy (reconcile_job, deferred) keeps its job held: that job carries it as
    `decided`, and a row whose every job has one carries it too ("mixed" when they differ), so a refreshed card shows the outcome instead of
    offering a second choice that would be refused. `runs` counts every readable run; rows stop at `limit`."""
    held = list(_readable_held(c, who, auth, bot))
    job_ids = [row["job_id"] for row, _, _ in held]
    jobs, attempts, recoveries = {}, {}, {}
    for part in H.chunks(job_ids):
        marks = ",".join("?" * len(part))
        jobs.update({j["id"]: j for j in c.execute(f"SELECT * FROM jobs WHERE id IN ({marks})", part)})
        for r in c.execute(f"SELECT job_id, attempt_id, decision FROM job_recovery WHERE job_id IN ({marks})", part):
            recoveries[(r["job_id"], r["attempt_id"])] = r["decision"]
    aids = [row["attempt_id"] for row, _, _ in held if row["attempt_id"]]
    for part in H.chunks(aids):
        marks = ",".join("?" * len(part))
        for a in c.execute(
            f"SELECT id, state, result, stop_requested_at, started_at, finished_at FROM attempts WHERE id IN ({marks})",
            part,
        ):
            attempts[a["id"]] = a
    rows, by_run = [], {}

    def judged(job, attempt):
        # Each request folded into a run is judged on its own facts (its starts, the OKs it used), and
        # the run's line is only as safe as its least safe request, since one choice settles them all.
        facts = retry_facts(
            c, job, attempt["started_at"] if attempt else None, attempt["finished_at"] if attempt else None
        )
        return facts, {"retry": bool(facts["safe"] and facts["starts"] <= 1)}

    def handle(job):
        key = (job["id"], job["attempt_id"])
        return {
            "id": job["id"],
            "attempt_id": job["attempt_id"],
            **({"decided": recoveries[key]} if key in recoveries else {}),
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
        cause = stop_cause(attempt, update=facts["update"])
        by_run[key] = {
            "title": task["title"] if task else "A chat request" if seen else None,
            "cause": cause,
            "why": STOP_WHY[cause],
            "routine": cause in ROUTINE_STOPS,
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


def isolation_refused(c, who, auth, bot):
    """Whether one of the bot's runs saved for later that `who` may read, task and all, is a Tico turn its runner
    refused for want of isolation (clients/gateway.py NOT_ISOLATED): held until a person moves the bot or changes
    its model."""
    return any(
        seen
        and row["attempt_id"]
        and any(gateway.run_code(error) == gateway.NOT_ISOLATED for error in limit_errors(c, row["attempt_id"]))
        for row, _, seen in _readable_held(c, who, auth, bot)
    )


def held_back(c, who, auth, bot, limit=3):
    """The bot's queued work the claim's interrupted-work fence (unfenced_sql) passes over, as `who` may read it:
    (count, titles of up to `limit` tasks it is on). A saved recovery choice is already a review, so its lane wait
    must not be turned into another choice prompt; count jobs only when an unresolved stopped run still blocks them."""
    actor = privacy.actor(who)
    fence, count, titles = auth.task_sql(c, who), 0, []
    task_sql = queued_task_sql()
    held_task_sql = task_sql.replace("m.", "um.").replace("cv.", "uc.")
    rows = list(
        c.execute(
            f"SELECT m.*,j.attempt_id FROM jobs j JOIN messages m ON m.id=j.message_id "
            "JOIN conversations cv ON cv.id=m.conversation_id "
            f"WHERE j.bot_id=? AND j.state='queued' AND j.held=0 AND NOT {unfenced_sql()} "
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
    shown = {m["id"] for m in privacy.readable_messages(c, actor, rows)}
    privacy.prime_attempts(c, [r["attempt_id"] for r in rows if r["id"] in shown and r["attempt_id"]])
    for row in rows:
        if row["id"] not in shown:
            continue
        if row["attempt_id"] and not privacy.attempt_readable(c, actor, row["attempt_id"]):
            continue
        count += 1
        message = H.message(c, row["id"])
        task_id = H.message_task_id(message, H.conversation(c, message["conversation_id"]))
        task = H.task(c, task_id) if task_id else None
        if (
            task
            and task["title"] not in titles
            and len(titles) < limit
            and H.task_private_readable(c, actor, task)
            and c.execute(f"SELECT 1 FROM tasks WHERE id=? AND {fence}", (task["id"],)).fetchone()
        ):
            titles.append(task["title"])
    return count, titles


def unreviewed(c, who, bot):
    """The bot's held runs `who` may read that have waited HELD_UNREVIEWED or longer with no saved decision:
    (count, whole hours the oldest has waited). Counted per run, not per request: a run that settles several folded
    requests is one stopped run. A run waits from when it stopped (the job's creation when it never started); a saved
    decision that waits for its lane is a review already."""
    actor = privacy.actor(who)
    cutoff = H.shift(H.now(), seconds=-HELD_UNREVIEWED)
    count, oldest, seen = 0, None, set()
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
    shown = {m["id"] for m in privacy.readable_messages(c, actor, rows)}
    privacy.prime_attempts(c, [r["attempt_id"] for r in rows if r["id"] in shown and r["attempt_id"]])
    for row in rows:
        if row["id"] not in shown:
            continue
        if row["attempt_id"] and not privacy.attempt_readable(c, actor, row["attempt_id"]):
            continue
        key = row["attempt_id"] or row["id"]
        if key in seen:
            continue
        seen.add(key)
        count += 1
        oldest = oldest or row["since"]
    hours = int((H.parse_ts(H.now()) - H.parse_ts(oldest)).total_seconds() // 3600) if oldest else 0
    return count, hours


def left_by_tico(c, who, bot):
    """How many of the bot's runs saved for later that `who` may read rode on a stopped run whose own request the
    Tico already settled (auto_reconcile): it decided that one and could not decide these safely, so nobody else
    was going to look at them."""
    actor = privacy.actor(who)
    rows = list(
        c.execute(
            "SELECT m.*,j.attempt_id FROM jobs j JOIN messages m ON m.id=j.message_id "
            "JOIN attempts a ON a.id=j.attempt_id "
            "JOIN job_recovery r ON r.job_id=a.job_id AND r.attempt_id=a.id "
            "WHERE j.bot_id=? AND j.state='uncertain' AND j.id<>a.job_id AND r.actor=? "
            # One Tico chose for itself too (an update cut behind live work) waits for nobody.
            "AND NOT EXISTS(SELECT 1 FROM job_recovery o WHERE o.job_id=j.id AND o.attempt_id=j.attempt_id AND o.actor=?)",
            (bot, H.TICO_ACTOR, H.TICO_ACTOR),
        )
    )
    # One privacy prime (status/operations used to call message_readable per row here).
    shown = {m["id"] for m in privacy.readable_messages(c, actor, rows)}
    privacy.prime_attempts(c, [r["attempt_id"] for r in rows if r["id"] in shown and r["attempt_id"]])
    # Counted per run: requests folded into one stopped run share its attempt.
    runs = {r["attempt_id"] for r in rows if r["id"] in shown and privacy.attempt_readable(c, actor, r["attempt_id"])}
    return len(runs)


def limit_streak(c, bot):
    """How many of the bot's latest finished attempts in a row ended on a usage limit (capped
    at LIMIT_STRIKES; a lapsed lease or any other outcome ends the run)."""
    streak = 0
    for row in c.execute(
        "SELECT result FROM attempts WHERE bot_id=? AND state IN ('completed','failed','interrupted') "
        "AND json_extract(result,'$.check') IS NULL ORDER BY created_at DESC LIMIT ?",
        (bot, LIMIT_STRIKES),
    ):
        if not (row[0] and json.loads(row[0]).get("limited")):
            break
        streak += 1
    return streak


# An older runner can still report this for a private-lane attempt leased before the hub upgraded.
PRIVATE_COPY_FAILURE = "private_checkout"


def private_copy_failed(c, attempt_id):
    return (
        c.execute(
            "SELECT 1 FROM attempt_events WHERE attempt_id=? AND kind='diagnostic' "
            "AND json_extract(payload,'$.code')=? LIMIT 1",
            (attempt_id, PRIVATE_COPY_FAILURE),
        ).fetchone()
        is not None
    )


def limit_errors(c, attempt_id):
    """The runtime's latest error texts on an attempt, newest first."""
    return [
        str(json.loads(row["payload"]).get("error") or "")
        for row in c.execute(
            "SELECT payload FROM attempt_events WHERE attempt_id=? AND kind='error' ORDER BY seq DESC LIMIT 8",
            (attempt_id,),
        )
    ]


def verify_link(c, attempt_id):
    """The link the runtime's latest error asks a person to verify the account at (runner-rs hosts/antigravity.rs
    `verification`, an error row's `verify_url`): "" when it asks with none, None when no error asks."""
    for row in c.execute(
        "SELECT payload FROM attempt_events WHERE attempt_id=? AND kind='error' ORDER BY seq DESC LIMIT 8",
        (attempt_id,),
    ):
        link = json.loads(row["payload"]).get("verify_url")
        if isinstance(link, str):
            return link
    return None


def outage_only(c, attempt_id):
    """Whether every error the attempt's runtime reported is a Cloudflare 5xx page (clients/gateway.py edge_outage)."""
    errors = [error for error in limit_errors(c, attempt_id) if error]
    return bool(errors) and all(gateway.edge_outage(error) for error in errors)


# Said to the turn that continues one the model's capacity stopped (capacity_continuation): its thread holds what it did.
CONTINUE_NOTE = (
    "\n\nTico: the model was at capacity and stopped your previous turn on this request partway through. "
    "This turn continues that same session once the model is free again: carry on from where it stopped, "
    "and do not repeat anything it already did."
)


def capacity_continuation(c, job_id):
    """The thread a job continues after the model's capacity stopped one of its turns once it had acted (complete
    `continues`), or None. The job continues it once: a second such stop is held for review, and none of its later
    turns starts a fresh thread or moves to a fallback, which could repeat what the stopped turn did."""
    row = c.execute(
        "SELECT thread_id FROM attempts WHERE job_id=? AND json_extract(result,'$.capacity_continue')=1 "
        "ORDER BY created_at DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    return row[0] if row else None


CONTINUATION_SOURCE = "json_extract(result,'$.source_continue')=1"
CONTINUATION_CAPACITY = "json_extract(result,'$.capacity_continue')=1"
CONTINUATION_WHERE = (
    f"({CONTINUATION_SOURCE} OR (thread_id IS NOT NULL AND thread_id<>'' AND ({CONTINUATION_CAPACITY} "
    "OR json_extract(result,'$.lease_continue')=1 OR json_extract(result,'$.quota_continue')=1)))"
)
CONTINUATION_ORDER = (
    f"ORDER BY CASE WHEN {CONTINUATION_SOURCE} THEN 0 WHEN {CONTINUATION_CAPACITY} THEN 1 ELSE 2 END,"
    "a.created_at DESC,a.rowid DESC"
)
CONTINUATION_FIELDS = (
    f"a.id,a.runner_id,a.handed_runtime,thread_id,"
    f"CASE WHEN {CONTINUATION_SOURCE} THEN result END AS source,"
    "json_extract(result,'$.quota_continue')=1 AS quota_continue,"
    "CASE WHEN a.runner_id<>'' AND r.id IS NULL THEN json_extract(a.wake,'$.burst') IS NOT TRUE ELSE 0 END AS retired"
)
CONTINUATION_FROM = "FROM attempts a LEFT JOIN runners r ON r.id=a.runner_id AND r.revoked_at IS NULL"
CONTINUATION_SQL = (
    f"SELECT {CONTINUATION_FIELDS} {CONTINUATION_FROM} WHERE job_id=? "
    f"AND {CONTINUATION_WHERE} {CONTINUATION_ORDER} LIMIT 1"
)


def continuation_run(c, job_id, loads=None):
    from .read_cache import one

    if loads is not None and job_id in loads.continuations:
        return loads.continuations[job_id]
    return one(c, CONTINUATION_SQL, (job_id,))


def source_continuation(c, job_id, loads=None):
    """The actual quota- or capacity-stopped fallback, bound to its job instead of the primary session."""
    row = continuation_run(c, job_id, loads)
    saved = json.loads(row["source"]).get('source_continuation') if row and row["source"] else None
    if not isinstance(saved, dict) or not saved.get("model"):
        return saved
    # A thread saved on a retired id (gateway_tiers.ALIASES, such as `mercury-3`) resumes on the id it is now.
    return {**saved, "model": providers.gateway_tiers.new_id(saved["model"])}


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


def continuation_thread(c, job_id, loads=None):
    """Require the saved provider session for capacity, quota or safe lease recovery."""
    source = source_continuation(c, job_id, loads)
    if source:
        return source["thread_id"]
    row = continuation_run(c, job_id, loads)
    return row["thread_id"] if row else None


LAST_LIMIT_SQL = (
    "SELECT id,finished_at,json_extract(result,'$.limit_resets_at') AS resets_at "
    "FROM attempts WHERE bot_id=? AND state IN ('failed','interrupted') "
    "AND finished_at IS NOT NULL AND json_extract(result,'$.limited')=1 "
    "AND json_extract(result,'$.check') IS NULL "
    "ORDER BY finished_at DESC LIMIT 1"
)


def last_limit(c, bot):
    """The bot's most recent attempt that ended on a usage limit. Read through the snapshot: a page asks for it several
    times per limited bot (limit_cooldown, limit_until, the status check)."""
    # Another lane begun before the limit can finish afterwards without lifting the bot's hold.
    from .read_cache import one

    return one(c, LAST_LIMIT_SQL, (bot,))


def billing_limit(c, bot=None, attempt_id=None):
    """Whether the limit (the bot's last, or this attempt's) was an API key's quota or billing."""
    if attempt_id is None:
        last = last_limit(c, bot)
        attempt_id = last["id"] if last else None
    # The Gateway's out-of-credit refusal says insufficient_quota too, but it is the company's credit, not a key's plan.
    return bool(attempt_id) and any(
        BILLING_LIMIT_RE.search(error) and not gateway.out_of_credit(error) for error in limit_errors(c, attempt_id)
    )


def provider_reset(last, finished):
    """Seconds from the limit to the reset its runner reported from the provider's own fields, or None."""
    reset = H.parse_ts(last["resets_at"])
    if not reset or not reset.tzinfo:
        return None
    wait = int((reset - finished).total_seconds()) + 1
    return wait if 0 < wait <= LIMIT_RESET_MAX else None


def limit_cooldown(c, bot):
    """Seconds held after the last limit: until the provider's reported reset when there is one, else
    the default wait, stretched to a reset the error text names."""
    cooldown = LIMIT_COOLDOWN_LONG if limit_streak(c, bot) >= LIMIT_STRIKES else LIMIT_COOLDOWN
    last = last_limit(c, bot)
    if not last:
        return cooldown
    hold = login_holds.for_attempt(c, last["id"])
    if hold and (finished := H.parse_ts(last["finished_at"])) and (until := H.parse_ts(hold.get("until"))):
        # The login's hold (backend/login_holds.py) already chose the wait: the provider's reset, or its backoff.
        return max(int((until - finished).total_seconds()), 1)
    return reset_cooldown(c, last["id"], last["finished_at"], cooldown, last["resets_at"])


def reset_cooldown(c, attempt_id, finished, cooldown, resets_at=None):
    """`cooldown`, or until the reset the runner reported from the provider, or longer to reach a reset the
    attempt's limit error names."""
    finished = H.parse_ts(finished)
    if not finished:
        return cooldown
    errors = limit_errors(c, attempt_id)
    if any(gateway.cap_reached(error) for error in errors):
        # The Tico AI Gateway's cap is the key's for the UTC month: no retry before the next one, whatever a reported
        # reset or Retry-After said.
        return max(cooldown, int((gateway.month_after(finished) - finished).total_seconds()) + 1)
    reported = provider_reset({"resets_at": resets_at}, finished)
    if any(gateway.out_of_credit(error) for error in errors):
        # The company is out of credit: the Gateway lets the next call through as soon as credit lands, so the bot
        # asks again after its Retry-After (a minute), never a login's 30-minute hold.
        return reported or gateway.OUT_OF_CREDIT_WAIT
    if errors and all(login_holds.capacity(error) for error in errors):
        # The provider was busy for the moment, not out of quota: a short retry (backend/login_holds.py CAPACITY_WAIT),
        # never a reset the runner read from the plan's usage window.
        return login_holds.CAPACITY_WAIT
    if any(gateway.rate_limited(error) for error in errors):
        # Retry-After covers both the key's minute window and an address block; older runners keep the safe default.
        return reported or max(cooldown, gateway.RETRY_AFTER)
    if reported:
        return reported
    for error in errors:
        match = re.search(r"usage window resets at (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)", error, re.I)
        reset = H.parse_ts(match[1]) if match else None
        if reset:
            cooldown = max(cooldown, int((reset - finished).total_seconds()) + 1)
    return cooldown


def finished_before_start(c, row):
    """Whether a turn that has not started (it waits before it starts: start_places) is for a task
    that was marked done or closed after the message that started it: it is skipped rather than run. A person's own
    message is never skipped: their words still get an answer."""
    if row["state"] != "leased":
        return False
    msg = H.message(
        c, c.execute("SELECT message_id FROM jobs WHERE id=?", (row["job_id"],)).fetchone()[0], include_deleted=True
    )
    if msg and H.in_person_name(msg):
        return False
    task_id = H.message_task_id(msg, H.conversation(c, msg["conversation_id"])) if msg else None
    task = H.task(c, task_id) if task_id else None
    ended = task and task["status"] in ("done", "closed") and (task.get("closed_at") or task.get("done_at"))
    return bool(ended and ended >= msg["created_at"])


START_REFUSED = "attempt.start_refused"


def start_refused(c, aid):
    """Whether this lease's `started` was refused once (refuse_start): it never starts after that, whatever the task
    does next. Read on the events index by actor, action and target."""
    return bool(
        c.execute(
            "SELECT 1 FROM events WHERE actor=? AND action=? AND target=? LIMIT 1", (H.TICO_ACTOR, START_REFUSED, aid)
        ).fetchone()
    )


def refuse_start(c, row, detail):
    """Refuse a lease's start for good, in the transaction that answers `started`: the refusal is on record and its
    place is let go. From then on `started` is refused, renew and start-place say stop, and the run its computer reports
    interrupted settles as skipped (held_before_start), even once the task wants a run again: a fresh wake, on a new
    lease, is what runs. Returns the answer the route turns into a 409 `start_wait` after the write commits."""
    if not start_refused(c, row["id"]):
        H.event(
            c, H.TICO_ACTOR, START_REFUSED, row["id"], {"bot": row["bot_id"], "job_id": row["job_id"], "why": detail}
        )
    c.execute("UPDATE start_places SET start_until=NULL WHERE attempt_id=?", (row["id"],))
    return {"started": False, "refused": {"code": "start_wait", "detail": detail}}


def held_before_start(c, row):
    """Whether a turn its computer has not started is no longer wanted: its task ended after the message that started
    it (finished_before_start), or the engine holds it now (task_wakes.may_start, the turn's own lease not counted).
    The claim asked the engine, but the task may have been snoozed, closed, handed to a person or given another owner
    since: the turn is stopped before it starts and its job canceled, not run nor queued again."""
    if row["state"] != "leased":
        return False
    if start_refused(c, row["id"]) or finished_before_start(c, row):
        return True
    from . import task_wakes

    message = c.execute("SELECT message_id FROM jobs WHERE id=?", (row["job_id"],)).fetchone()
    return bool(message) and not task_wakes.may_start(c, message[0], attempt=row["id"])


def limit_until(c, bot, since):
    """An absolute provider deadline wins over a later status refresh on another lane."""
    if agent_subscriptions.picks(c, bot):
        from .shared_bots import follow

        row = c.execute(BS.ONE_SQL, (bot,)).fetchone()
        place = c.execute(PLACE_SQL, (bot,)).fetchone()
        runner = c.execute(RUNNER_SQL, (place["runner_id"],)).fetchone() if place and place["runner_id"] else None
        if row and runner:
            filled = providers.fill(providers.load(c), follow(c, bot, json.loads(row["config"] or "{}")))
            payment = agent_subscriptions.for_runner(c, runner, bot, filled, enforce_live_limit=False)
            if payment is not None:
                if payment.subscription is not None:
                    return ""
                if payment.until is not None:
                    return login_holds._iso(payment.until)
    last = last_limit(c, bot)
    hold = login_holds.for_attempt(c, last['id']) if last else {}
    return hold.get('until') or H.shift(since, seconds=limit_cooldown(c, bot))


def release_limits(c, settings):
    """Lift each Rate limited status no hold keeps waiting any more (cooling_off): the bot shows it is back, and the
    status change tells its computer to ask for the queued work now rather than at its next backup poll."""
    for row in c.execute("SELECT bot,changed_at FROM bot_status WHERE state='limited'").fetchall():
        if relieve(
            c, settings, H.TICO_ACTOR, row["bot"], "Usage limit lifted", free="Usage limit lifted; queued work resumes"
        ):
            H.event(c, H.TICO_ACTOR, "limit.released", row["bot"], {"since": row["changed_at"]})


def hop_failed(c, attempt_id, result, began, ended):
    """Whether a turn ended on a usage limit its fallback could not take over: the bot's own runtime hit its limit
    (`primary_limited`), the runner moved the turn to a fallback, and the fallback failed before it did anything
    (after the hop only errors, notes and status, and soon: Claude and Codex never report their tool calls, so
    silence counts only with speed, as for `silent`). Nothing ran on either, so it is the limit's to wait out, not a
    stopped run for a person: on Oct 21 27 of Reviewer 2's turns hopped to a fallback that could not start and each
    was held until a person dismissed it."""
    field = login_holds.field
    if not (
        field(result, "primary_limited")
        and field(result, "fallback")
        and not field(result, "limited")
        and field(result, "outcome") == "failed"
        and field(result, "auth_rejected") is None
    ):
        return False
    window = (began, ended)
    began, ended = H.parse_ts(began), H.parse_ts(ended)
    if not began or not ended or (ended - began).total_seconds() > NO_EFFECT_WITHIN:
        return False
    # A harness that never reports its tool calls can still have used an OK a person gave: running the turn again
    # would repeat that action, so such a turn is a person's to review, as in auto_reconcile.
    bot = (c.execute("SELECT bot_id FROM attempts WHERE id=?", (attempt_id,)).fetchone() or [None])[0]
    if oks_used(c, "bot:" + str(bot), *window):
        return False
    hop, after = None, set()
    for row in c.execute("SELECT seq,kind,payload FROM attempt_events WHERE attempt_id=? ORDER BY seq", (attempt_id,)):
        if hop is not None:
            after.add(row["kind"])
        elif row["kind"] == "diagnostic" and (
            (p := json.loads(row["payload"] or "{}") or {}).get("fallback")
            or login_holds.HOP_RE.search(str(p.get("text") or ""))
        ):
            hop = row["seq"]
        elif row["kind"] == "tool":
            return False
    return hop is not None and after <= SILENT_KINDS


def empty_fallback_interruption(c, settings, row, result):
    """An acknowledged terminal interruption with complete telemetry, before any output or effects."""
    field = login_holds.field
    hold = own_login_hold(c, settings, row['bot_id'])
    if not (
        hold.get('reset')
        and field(result, 'outcome') == 'interrupted'
        and field(result, 'primary_held')
        and field(result, 'fallback')
        and not field(result, 'text')
        and (hold.get('until') or '') > H.now()
    ):
        return False
    job = c.execute("SELECT * FROM jobs WHERE id=?", (row['job_id'],)).fetchone()
    facts = retry_facts(c, job, row['started_at'], H.now())
    if facts['consumed'] or facts['calls'] or not facts['reported'] or field(result, 'pushes'):
        return False
    # Full streamed output is uploaded before complete(). A host's explicit end event establishes that
    # the stream ended; a dropped connection, lost lease or timeout cannot supply this receipt.
    terminal = False
    for event in c.execute("SELECT kind,payload FROM attempt_events WHERE attempt_id=? ORDER BY seq", (row['id'],)):
        payload = json.loads(event['payload'] or '{}')
        if event['kind'] in ('delta', 'message', 'tool'):
            return False
        if event['kind'] == 'tokens':
            output = payload.get('output', (payload.get('usage') or {}).get('output'))
            if output != 0:
                return False
        if event['kind'] == 'diagnostic' and payload.get('interruption_complete') is True:
            terminal = True
    usage = field(result, 'usage')
    spent = [usage, *(field(usage, 'segments') or [])] if usage else []
    return (
        terminal and not (field(result, 'tokens_out') or 0) and not any(field(part, 'output_tokens') for part in spent)
    )


def note_reset_wait(c, row, hold, reason):
    """Record that a requeued turn waits for its login's known reset. The login's hold is what keeps it waiting
    (login_refusal): the bot's own login with no fallback for it (`stuck`, `failed_fallback`), or the saved session's
    own login (source_continuation). The job itself is never held: one hold, one probe after it."""
    until = hold.get('until') or ''
    if not hold.get('reset') or until <= H.now():
        return
    # A claim that ran nowhere inherits the existing deadline, not another default cooldown.
    c.execute("UPDATE attempts SET result=json_set(result,'$.limit_resets_at',?) WHERE id=?", (until, row['id']))
    H.event(
        c,
        H.TICO_ACTOR,
        'job.reset_wait',
        row['job_id'],
        {'attempt_id': row['id'], 'owner': H.TICO_ACTOR, 'until': until, 'reason': reason},
    )
    return hold


def fallback_mark(config):
    """The fallback a bot names, as a hold remembers it failed (login_holds.after_turn `hopped`): naming another
    one, or none, lets the bot try again."""
    return json.dumps((config or {}).get("fallback") if isinstance(config, dict) else None, sort_keys=True)


def limit_lifted(c, settings, bot, attempt_id, finished):
    """Why a run a usage limit stopped (hop_failed) may run again now, or None: the bot was moved to another model
    since ("model"), its own limit is over ("reset": no cooldown, no hold on its login, and no reset named in the
    limit's notice still ahead), or a fallback it names is ready here and has not failed in this hold ("fallback")."""
    if model_changed_since(c, bot, finished):
        return "model"
    paid = c.execute(
        "SELECT a.handed_runtime,a.handed_model FROM attempts a JOIN attempt_subscriptions s ON s.attempt_id=a.id "
        "AND s.runtime=a.handed_runtime WHERE a.id=? AND s.delivery IN ('claim','agent','legacy')",
        (attempt_id,),
    ).fetchone()
    if (
        paid
        and (
            payment := agent_subscriptions.resolve(
                c, bot, paid["handed_runtime"], paid["handed_model"], enforce_live_limit=False
            )
        )
        is not None
    ):
        return "reset" if payment.subscription else None
    now = H.now()
    hold = own_login_hold(c, settings, bot)
    named = [login_holds.reset_from_text(error, finished) for error in limit_errors(c, attempt_id)]
    if (
        not cooling_off(c, settings, bot)
        and (hold.get("until") or "") <= now
        and not any(at and at > H.parse_ts(now) for at in named)
    ):
        return "reset"
    row = c.execute(BS.ONE_SQL, (bot,)).fetchone()
    config = json.loads(row[0] or "{}") if row else {}
    place = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()
    if (
        isinstance(config.get("fallback"), dict)
        and config["fallback"].get("harness")
        and place
        and place["runner_id"]
        and fallback_choice(c, settings, place["runner_id"], bot, config)
    ):
        return "fallback"
    return None


def person_wrote_since(c, bot, since):
    """Whether a person's message to the bot is queued from after its latest usage limit. A person
    who writes to a limited bot has often just renewed the plan, so the bot tries once now; a
    run that hits the limit again finishes after the message and the cooldown holds."""
    last = c.execute("SELECT max(finished_at) FROM attempts WHERE bot_id=?", (bot,)).fetchone()[0]
    # A carrier is a Tico notice; it counts as the person's own message, the notices a person did not send do not.
    return (
        c.execute(
            "SELECT 1 FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.bot_id=? AND j.state='queued' "
            f"AND {H.typed_by_person_sql()} AND (m.kind<>'notice' OR m.sender_id='keeper') AND m.created_at>? LIMIT 1",
            (bot, max(since, last or "")),
        ).fetchone()
        is not None
    )


PLACE_SQL = "SELECT runner_id FROM assignments WHERE bot=?"


def cooling_off_loads(c):
    """What cooling_off reads, for a page that asks it of many bots in one snapshot (holds._usage_limit): the claim's
    loads (backend/claim_loads.py: the company's providers, each bot's payer picks, every open hold and every assigned
    computer's row, read once, as Health passes them). Each bot's computer (PLACE_SQL) and configuration (BS.ONE_SQL)
    are primed in the snapshot's read cache. A row a page primed already stays. None outside a snapshot. Only computers not
    revoked are in it: a revoked one is judged without loads (holds._usage_limit), as the loads read a revoked
    computer differently in places (model_subscriptions.held_plan's live=True)."""
    from . import claim_loads
    from .read_cache import cache, prime

    if cache(c) is None:
        return None
    configs = {r["bot"]: r for r in c.execute(f"SELECT {BS.CONFIG} AS config,bc.bot FROM bot_config bc {BS.JOIN}")}
    places = {r["bot"]: r for r in c.execute("SELECT runner_id,bot FROM assignments")}
    bots = configs.keys() | places.keys()
    prime(c, BS.ONE_SQL, {(b,): configs.get(b) for b in bots})
    prime(c, PLACE_SQL, {(b,): places.get(b) for b in bots})
    runners = {
        r["id"]: r
        for r in c.execute(
            "SELECT * FROM runners_with_state WHERE id IN (SELECT runner_id FROM assignments) AND revoked_at IS NULL"
        )
    }
    return claim_loads.read(c, None, runners, bots)


def cooling_off(c, settings, bot, loads=None):
    """Whether a usage limit keeps the bot's next turn waiting: the claim's own answer (claim_refusal), from the login
    holds alone (backend/login_holds.py). The login its turn would sign in with (its own, a company subscription's, or
    the Gateway's) is held, or another job's probe turn is out on it, and no fallback is ready to take the turn; or the
    turn would run on the Gateway while its subscription is not signed in here (gateway_wait) and the Gateway is held.
    A person who has written since a hold with no named reset began gets one try (primary_hold). The bot's Rate limited
    status is this answer's display: release_limits lifts it when this turns False."""
    from .read_cache import one
    from .shared_bots import follow

    place = one(c, PLACE_SQL, (bot,))
    row = one(c, BS.ONE_SQL, (bot,))  # by name: pages prime this row with other columns too (prime_claimables)
    if not place or not place["runner_id"] or not row:
        return False
    runner = loads.runner_of(c, place["runner_id"]) if loads is not None else one(c, RUNNER_SQL, (place["runner_id"],))
    config = follow(c, bot, json.loads(row["config"] or "{}"))
    if (
        runner is not None
        and (
            payment := agent_subscriptions.for_runner(
                c,
                runner,
                bot,
                providers.fill(loads.record if loads else providers.load(c, settings), config),
                loads=loads,
                enforce_live_limit=False,
            )
        )
        is not None
    ):
        return payment.subscription is None
    if runner is not None and gateway_waits(c, settings, runner, config, loads, bot=bot):
        return bool(gateway_wait(c, runner["id"], bot, loads))
    return bool(login_refusal(c, settings, place["runner_id"], bot, config, loads=loads))


def gateway_admit(c, runner_id, config, job_id):
    """`config` with the Gateway as a fallback (`gateway_fallback`, or a Tico model the bot names as its fallback) only
    when the Gateway may take a turn: the runner hops there mid-turn with the credentials the claim hands it
    (gateway_connection.hand_out), and an older runner reads no Gateway hold, so the claim decides. While the Gateway
    is held, or another job's probe is out on it, the turn gets no Gateway fallback (a named one is turned off); after
    a hold ends, the first turn handed one is the Gateway's one probe, whether or not it hops."""
    named = config.get("fallback") if isinstance(config.get("fallback"), dict) else {}
    tico_named = bool(named.get("harness")) and not named.get("off") and gateway_connection.is_tico(named.get("model"))
    if gateway_connection.is_tico(config.get("model")) or not (config.get("gateway_fallback") or tico_named):
        return config  # on the Gateway itself (admitted by its own login), or no Gateway to hop to
    gw, rt = login_holds.GATEWAY, login_holds.GATEWAY_RUNTIME
    if login_holds.holding(c, runner_id, gw, rt, job_id):
        config = {k: v for k, v in config.items() if k != "gateway_fallback"}
        return {**config, "fallback": {"off": True}} if tico_named else config
    login_holds.take_probe(c, runner_id, gw, rt, job_id)
    return config


def gateway_waits(c, settings, runner, config, loads=None, *, bot=""):
    """Whether the claim runs the bot's next turn on the Gateway because its subscription is not signed in on `runner`
    yet (models_preset.waiting), and its plans there have not run out: _claim_refusal's `waits`."""
    record = loads.record if loads is not None else providers.load(c, settings)
    filled = providers.fill(record, config)
    if bot and filled.get("runtime") in agent_subscriptions.loaded_picks(c, bot, loads):
        return False
    ready = runner_readiness.local_sign_ins(readiness_document(runner["readiness"]))
    return models_preset.waiting(record, ready, filled)


def gateway_wait(c, runner_id, bot, loads=None, strict=False):
    """Why a turn on the Gateway waits ("held", "probing"), or None: its one login's hold (login_holds.GATEWAY), as
    primary_hold judges a bot's own login, a person's message being worth one try. `strict` (the claim, which answers
    for all of the bot's jobs at once here): a probe out on the Gateway holds every other turn, the bot's own too."""
    gw, rt = login_holds.GATEWAY, login_holds.GATEWAY_RUNTIME
    why = login_holds.holding(c, runner_id, gw, rt, loads=loads) if strict else login_wait(c, runner_id, gw, rt, bot)
    hold = login_holds.get(c, runner_id, login_holds.GATEWAY, login_holds.GATEWAY_RUNTIME, loads)
    if why == "held" and not hold.get("reset") and person_wrote_since(c, bot, hold.get("since") or ""):
        return None
    return why


def _limits_login(c, settings, runner, bot, config):
    """Login a person can retry for this agent, including a held provider selected by Paid by."""
    local = login_key(c, settings, runner, bot, config)
    runtime, model = providers.bot_choice(c, settings, config)
    payment = agent_subscriptions.resolve(c, bot, runtime, model)
    if payment is None:
        return local
    sid = payment.subscription["id"] if payment.subscription else payment.held_subscription
    return ("", login_holds.subscription_login(sid), runtime) if sid else None


def clear_limits(c, settings, actor, bot):
    """Try the selected login again, and relieve other limited agents sharing that login here."""
    bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    from .shared_bots import follow

    def config(slug):
        row = c.execute(BS.ONE_SQL, (slug,)).fetchone()
        return follow(c, slug, json.loads(row[0]) if row and row[0] else {})

    primary = config(bot)
    runtime = providers.bot_choice(c, settings, primary)[0]
    place = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()
    runner_id = place["runner_id"] if place else None
    runner = c.execute(RUNNER_SQL, (runner_id,)).fetchone() if runner_id else None
    bots = [bot]
    if runner and (login := _limits_login(c, settings, runner_id, bot, primary)):
        bots += [
            row[0]
            for row in c.execute(
                "SELECT s.bot FROM bot_status s JOIN assignments a ON a.bot=s.bot "
                "WHERE s.state='limited' AND a.runner_id=? AND s.bot<>? ORDER BY s.bot",
                (runner_id, bot),
            )
            if _limits_login(c, settings, runner_id, row[0], config(row[0])) == login
        ]
        login_holds.try_now(c, *login)
    for slug in bots:
        if runner and gateway_waits(c, settings, runner, config(slug), bot=slug):
            login_holds.try_now(c, runner_id, login_holds.GATEWAY, login_holds.GATEWAY_RUNTIME)
        relieve(c, settings, actor, slug, "Try now")
        H.event(c, actor, "limit.cleared", slug, {"from": bot, "runtime": runtime})
    return len(bots)


def own_login_hold(c, settings, bot):
    """The hold on the bot's own login on its computer (backend/login_holds.py), or {}: it can stand while the bot is
    not `limited`, its work going on on a fallback. The bot's config is the one a claim runs (shared_bots.follow)."""
    from .shared_bots import follow

    place = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()
    row = c.execute(BS.ONE_SQL, (bot,)).fetchone()
    if not place or not place["runner_id"] or not row:
        return {}
    config = follow(c, bot, json.loads(row[0] or "{}"))
    login = _limits_login(c, settings, place["runner_id"], bot, config)
    return login_holds.get(c, *login) if login else {}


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


def stranded(c, settings, bot, source_id, target_id):
    """Why moving `bot` from one computer to another would leave it without its repository, or "".

    The destination gets it by cloning from GitHub. That fails when the destination holds no copy and the
    computer being left reports a checkout GitHub does not have (`published` false): its history exists
    only there. A runner that does not report `published` is given the benefit of the doubt. A `target_id` of
    None is a machine not made yet, so nothing there holds a copy and only the source's `published` decides."""
    there = {} if target_id is None else _reported(c, target_id, bot)[1]
    if there.get("repository_present") is True:
        return ""
    source, here = _reported(c, source_id, bot)
    if here.get("published") is not False:
        return ""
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


# The runner appends these after the bot's own words when it holds back a commit (runner-rs/src/execute.rs).
# They are the runner's, not the bot's, so chat shows them as a warning beside the reply.
RUNNER_NOTICE = re.compile(
    r"(not pushed: a commit made this turn contains a secret"
    r"|left out of the commit: .+ \((?:contains a secret|too large to commit)\))"
)


def split_runner_notices(text):
    """The reply without the runner's trailing notices, and those notices. A reply that is only
    notices keeps them as its text so the person still hears about them."""
    parts, notices = text.split("\n\n"), []
    while len(parts) > 1 and RUNNER_NOTICE.fullmatch(parts[-1].strip()):
        notices.insert(0, parts.pop().strip())
    return "\n\n".join(parts), notices


def checkpoint_safe(c, aid, task):
    """Whether this run's reply may be kept on `task` as its checkpoint: only when the run took in no
    other private task. Stricter than a posted reply's rule: a checkpoint keeps no record of what it
    drew on, so another task's private details in it would leak once `task` is published or
    reassigned. When it is not safe the task's earlier checkpoint stays as it was: it predates this
    run, so it holds nothing from these other tasks, and a stale starting point beats none."""
    return not any(
        other and H.task_private(c, other)
        for other in (H.task(c, tid) for tid in privacy.attempt_tasks(c, aid) if tid != task["id"])
    )


# A drained bot (a deploy finishing its running turns, or a person's pause) is given no new work: 1. Nor is a bot
# waiting for its running turns to end to move to its cloud machine's computer (cloud_machines.moving): 2.
DRAINING_SQL = (
    "CASE WHEN EXISTS(SELECT 1 FROM bot_control ctl WHERE ctl.bot=a.bot AND ctl.draining=1) THEN 1 "
    "WHEN EXISTS(SELECT 1 FROM cloud_machines cmv WHERE cmv.bot=a.bot AND cmv.move_drain IS NOT NULL) THEN 2 "
    "ELSE 0 END"
)


# What a Finance hook may raise that must not hold a bot's work: its own refusals and a bug in it.
FINANCE_FAULTS = (ValueError, LookupError, TypeError, ArithmeticError, AttributeError)


def finance_run_hold(c, bot, job_id):
    """Hold the run's likely Gateway cost on the Finance budget that covers the bot, in the claim's transaction
    (backend/finance/runs.py). True when a budget at its cutoff refuses the run. A fault in Finance holds nothing and
    refuses nothing; a storage error fails the claim as any other does."""
    from .finance import actions as finance

    c.execute("SAVEPOINT finance_hold")
    try:
        refused = finance.run_hold(c, bot, job_id).refused
    except (*FINANCE_FAULTS, finance.FinanceError) as exc:
        c.execute("ROLLBACK TO finance_hold")
        c.execute("RELEASE finance_hold")
        report("finance_hold", job_id, exc)
        return False
    c.execute("RELEASE finance_hold")
    return refused


def finance_run_ended(c, job_id, turn_id):
    """Settle the job's run hold at the run's priced Gateway cost, or release it when nothing was Gateway-billed. Stamped
    with the hub's clock, as the claim's hold is (its own `at`), not the wall clock."""
    from .finance import actions as finance

    c.execute("SAVEPOINT finance_settle")
    try:
        finance.run_ended(c, job_id, turn_id, H.now())
    except (*FINANCE_FAULTS, finance.FinanceError) as exc:
        c.execute("ROLLBACK TO finance_settle")
        c.execute("RELEASE finance_settle")
        report("finance_settle", turn_id, exc)
        return
    c.execute("RELEASE finance_settle")


def claim_refusal(
    c,
    settings,
    runner,
    bot,
    config_json,
    draining,
    ready,
    held_bots=(),
    subscription_context=None,
    default=None,
    *,
    loads=None,
    ignore_refusals=(),
):
    """Why `runner`'s claim passes over all of `bot`'s queued work, or (None, config) when it may look at the bot's
    jobs. A bot at its own "Turns at once" holds its work on every computer ("bot_limit") once nothing else holds it.
    `loads` is the rows the checks read for the runner's bots (claim_loads.read), when the caller has them; without
    them each check reads its own rows as before.
    `ignore_refusals`: diagnostics skip last-boot predicates but still check later holds; admission never uses it."""
    why, config = _claim_refusal(
        c,
        settings,
        runner,
        bot,
        config_json,
        draining,
        ready,
        held_bots,
        subscription_context,
        default,
        loads=loads,
        ignore_refusals=ignore_refusals,
    )
    if (
        why is None
        and (limit := start_places.bot_limit(config)) is not None
        and (loads.held_of(c, bot) if loads is not None else start_places.bot_held(c, bot)) >= limit
    ):
        return "bot_limit", None
    return why, config


def relationship_readiness(ready):
    # An isolated runner still needs its turn-user pool for the Gateway relay.
    if (
        ready.get("isolated") is True
        and (ready.get("runtimes", {}).get(models_preset.GATEWAY_RUNTIME) or {}).get("turn_user") != "own"
    ):
        return {**ready, "isolated": False}
    return ready


def _claim_refusal(
    c,
    settings,
    runner,
    bot,
    config_json,
    draining,
    ready,
    held_bots=(),
    subscription_context=None,
    default=None,
    *,
    loads=None,
    ignore_refusals=(),
):
    """Why `runner`'s claim passes over all of `bot`'s queued work before it looks at any one job: (reason, None), or
    (None, config) when it may look at the bot's jobs. The claim (Execution.candidate) and Health (bot_refusal) use
    this one rule, so Health never calls work the claim holds on purpose a Tico bug. `held_bots`: bots the runner
    says are busy (a lane runner sends only the bots whose worktrees it is maintaining) and, for a runner without
    lanes, every bot with a running turn. `ready` is the computer's readiness document. `loads`: see claim_refusal."""
    ready = runner_readiness.local_sign_ins(ready)
    if draining:
        return ("moving" if draining == 2 else "draining"), None
    # The company pause, a locked Tico Cloud company, and the bot's failed runs: held, or waiting out a back-off that a
    # person's waiting message goes past (backend/holds.py).
    if why := holds.why(c, bot, kinds=holds.CLAIM_BOT, claim=True, loads=loads):
        return why, None
    if bot in held_bots and "maintaining" not in ignore_refusals:
        return "maintaining", None
    relationship = bot == relationship_runs.BOT
    if relationship:
        if ready.get("relationship_lanes") is not True:
            return "readiness_unknown", None
        ready = relationship_readiness(ready)
    try:
        config = json.loads(config_json)
    except (ValueError, TypeError):
        config = None
    if not isinstance(config, dict):
        return "config", None
    from .subscriptions import login_upgrade

    if login_upgrade(runner, ready, bot=bot):
        return "login_upgrade", None
    record = loads.record if loads is not None else providers.load(c, settings)
    filled = providers.fill(record, config)
    if not relationship and agent_subscriptions.loaded_picks(c, bot, loads):
        # Jobs can use their task or check model. Common fences run here and payer/readiness checks run per job.
        mine = loads.limit_of(c, bot) if loads is not None else None
        if usage_limits.blocked(c, bot, default=usage_limits.company(c) if default is None else default, mine=mine):
            return "limit", None
        return None, config
    covers = {}
    waits = models_preset.waiting(record, ready, filled)
    access = loads.access if loads is not None else cloud_access.access(c)
    if cloud_access.frozen(c, access) and (gateway_connection.is_tico(filled.get("model")) or waits):
        # A Tico Cloud company out of credit: no new turn that would spend it. A bot on its own subscription or keys
        # still runs; this one starts again once credit lands, with no restart.
        return "out_of_credit", None
    if gateway_connection.is_tico(filled.get("model")) and not models_preset.runs_gateway(ready):
        # A Tico model runs only where bots run as their own user, or on a cloud machine (runner-rs/src/gateway_relay.rs
        # Separation): elsewhere the runner would refuse the turn, so the work waits here instead of failing there.
        why = "not_isolated" if ready.get("isolated") is False else "isolation_unknown"
        if why not in ignore_refusals:
            return why, None
    check = bot_readiness(ready, bot)
    if relationship:
        if waits or gateway_connection.is_tico(filled.get("model")):
            if not gateway_connection.has_run_key(c, settings):
                return "gateway_disconnected", None
        elif (key := bot_key({**filled, "fallback": {}})) and not credentials.relationship_has_model_key(c, key):
            return "model_key_missing", None
        if (check.get("runtime"), check.get("harness")) != (filled.get("runtime"), resolve_harness(filled)):
            return "readiness_unknown", None
    if waits:
        # Its subscription is not signed in on this computer yet: the turn runs on the Gateway instead
        # (backend/models_preset.py), so the missing sign-in is the one problem that doesn't hold it. Its checkout,
        # its settings and the Gateway's own runtime still have to be ready.
        if bot not in (ready.get("bots") or {}) and "readiness_unknown" not in ignore_refusals:
            return "readiness_unknown", None
        if "not_ready" not in ignore_refusals and (
            (not relationship and check.get("repository_present") is not True)
            or check.get("configuration_valid") is not True
            or ((ready.get("runtimes") or {}).get(models_preset.GATEWAY_RUNTIME) or {}).get("installed") is not True
        ):
            return "not_ready", None
        mine = loads.limit_of(c, bot) if loads is not None else None
        if usage_limits.blocked(c, bot, default=usage_limits.company(c) if default is None else default, mine=mine):
            return "limit", None
        # The turn runs on the Gateway: its hold, and its one probe, decide (gateway_wait).
        return ("cooling_off", None) if gateway_wait(c, runner["id"], bot, loads, strict=True) else (None, config)
    if check.get("ready") is not True:
        reported = check.get("ready") is False and bot in (ready.get("bots") or {})
        why = "not_ready" if reported else "readiness_unknown"
        if why not in ignore_refusals:
            return why, None
    if signed_in_by_lapsed_plan(ready, check, covers):
        return "sign_in_missing", None
    if (
        (ready.get("runtimes", {}).get(check.get("runtime")) or {}).get("authenticated") == "rejected"
        and not check.get("profile")
        and check.get("sign_in") != "ready"
    ):
        return "sign_in_rejected", None
    mine = loads.limit_of(c, bot) if loads is not None else None
    if usage_limits.blocked(c, bot, default=usage_limits.company(c) if default is None else default, mine=mine):
        return "limit", None
    # A hold on the login the turn would sign in with decides (login_refusal), so a ready fallback can take the turn.
    if login_refusal(c, settings, runner["id"], bot, config, ctx=subscription_context, loads=loads):
        # Already-started fallback work continues its own login even if new fallbacks have since been disabled.
        pending = c.execute("SELECT id FROM jobs WHERE bot_id=? AND state='queued' AND held=0", (bot,))
        if not any(
            source_continuation(c, j['id'])
            and not login_refusal(c, settings, runner['id'], bot, config, j['id'], loads=loads)
            for j in pending
        ):
            return "cooling_off", None
    return None, config


def signed_in_by_lapsed_plan(ready, check, covers):
    """Whether the computer called the bot ready only because a subscription signed its runtime in, and none does now:
    the runner reads a missing sign-in as ready for a runtime its last assignments said a plan covers
    (runner-rs/src/readiness.rs `subscribed`), so between a plan lapsing (held, needs reconnecting, removed) and its
    next report, the bot reads ready with nothing signed in, and its turn would fail on the missing login. The
    computer's own login (no profile, not a per-bot key) is still missing, and the claim's own plans cover nothing."""
    runtime = str(check.get("runtime") or "")
    if not runtime or runtime in (covers or {}) or check.get("profile") or bot_keyed(runtime):
        return False
    row = (ready.get("runtimes") or {}).get(runtime) or {}
    # The bot's own login's row, as the runner's preflight reads it: the runtime row is the worst of its profiles, so
    # another profile signed out would read as this login missing.
    own = (row.get("profiles") or {}).get("")
    row = own if isinstance(own, dict) else row
    return row.get("authenticated") == "missing" and (
        check.get("sign_in") == "ready" or (row.get("key") or {}).get("source") == "shared"
    )


def login_refusal(c, settings, runner_id, bot, config, job_id=None, ctx=None, loads=None):
    """Whether a hold on the bot's own login keeps it waiting (backend/login_holds.py): before the hold ends, no bot
    on the login starts a turn; after it, only the probe job does until its turn ends. A bot with a fallback that is
    ready here and not held itself does not wait: its turn runs there (primary_hold marks the job so the runner skips
    the held login). Without `job_id` it answers for the bot: a probe of its own still lets it through, for
    job_refusal's per-job answer."""
    source = source_continuation(c, job_id, loads) if job_id else None
    if source:
        return login_wait(
            c,
            runner_id,
            login_holds.canonical(c, runner_id, source["profile"], source["runtime"]),
            source["runtime"],
            bot,
            job_id,
        )
    why = primary_hold(c, settings, runner_id, bot, config, job_id, ctx, loads)
    if why and job_id and continuation_thread(c, job_id, loads):
        return why  # only its own thread, on its own login, continues it
    return None if why and fallback_choice(c, settings, runner_id, bot, config, job_id, ctx, loads=loads) else why


def primary_hold(c, settings, runner_id, bot, config, job_id=None, ctx=None, loads=None):
    """Why the bot's own login takes no turn now ("held" or "probing"), or None."""
    _, profile, runtime = login_key(c, settings, runner_id, bot, config, ctx, loads)
    why = login_wait(c, runner_id, profile, runtime, bot, job_id, loads)
    hold = login_holds.get(c, runner_id, profile, runtime, loads)
    if why == "held" and not hold.get("reset") and person_wrote_since(c, bot, hold.get("since") or ""):
        return None  # a person who writes has often just renewed the plan: one try (cooling_off)
    return why


def login_wait(c, runner_id, profile, runtime, bot, job_id=None, loads=None):
    """login_holds.holding for one of `bot`'s jobs; without `job_id`, for the bot: a probe of its own still lets
    it through, for the per-job answer."""
    why = login_holds.holding(c, runner_id, profile, runtime, job_id, loads=loads)
    if why == "probing" and job_id is None:
        probe = login_holds.get(c, runner_id, profile, runtime, loads).get("probe_job")
        if c.execute("SELECT 1 FROM jobs WHERE id=? AND bot_id=?", (probe, bot)).fetchone():
            return None
    return why


def fallback_uses_primary_login(config, named, primary):
    from .harnesses import harness_caps, runtime_of

    return (
        named.get("harness")
        and named.get("model")
        and runtime_of(named["harness"]) == primary
        and harness_caps(config.get("harness"), primary).get("api_keys") != "bot"
        and harness_caps(named["harness"]).get("api_keys") != "bot"
    )


def without_unknown_fallback(config, readiness):
    """`config` without its named Antigravity fallback on a computer whose runner does not report the antigravity
    runtime: a runner from before Antigravity had a runtime of its own takes that harness for the Gemini CLI and would
    run Neon or Hydrogen there. Its other fallbacks stay."""
    named = config.get("fallback")
    runtimes = (readiness or {}).get("runtimes") or {}
    if isinstance(named, dict) and named.get("harness") == "antigravity" and "antigravity" not in runtimes:
        return {key: value for key, value in config.items() if key != "fallback"}
    return config


def assignment_name(config, bot, slug):
    return (
        {**config, "name": slug}
        if config.get("name") in (None, "", bot) and slug and slug != config.get("name")
        else config
    )


def restrict_fallbacks(config, paid_tools, caps):
    """Keep a turn on unset tools when it starts on an unset tool."""
    from .harnesses import runtime_of

    config = {**config, "blocked_fallback_runtimes": sorted(paid_tools)}
    fallback = config.get("fallback")
    named = fallback if isinstance(fallback, dict) else {}
    if named.get("harness") and runtime_of(named["harness"]) in paid_tools:
        config.pop("fallback")
        named = {}
    if agent_subscriptions.CAPABILITY not in caps and (
        not named.get("harness") or fallback_uses_primary_login(config, named, config.get("runtime"))
    ):
        # Older runners get automatic hops from the company config and cannot filter them per turn.
        config["fallback"] = {"off": True}
    return config


def fallback_choice(c, settings, runner_id, bot, config, job_id=None, ctx=None, *, loads=None):
    """Where a turn of `bot` held off its own login runs on this computer, as (profile, runtime), or None to wait. It
    is the runner's own choice (runner-rs/src/fallback.rs `configured`, `default_choice`): the fallback the bot names,
    else the first of the company's providers on another installed runtime signed in locally or by an effective
    computer subscription, with no hold keeping it off (the runner skips those too, from the holds its config carries).
    That login's hold having just ended, the turn is its one probe. With another job's probe out on it the bot waits
    rather than the runner picking it anyway. The Gateway counts when the turn would be handed it (models_preset.with_gateway_fallback). A fallback
    turned off, none, or one the runner already found not ready in this hold window (`stuck`) means waiting."""
    from .harnesses import runtime_of

    row = c.execute("SELECT readiness FROM runners_with_state WHERE id=?", (runner_id,)).fetchone()
    ready = readiness_document(row["readiness"]) if row else {}
    # The fallback the bot names, as `complete` remembers it failed (`failed_fallback`): taken before any filtering, so
    # one the claim drops here still matches the mark and the bot waits out the hold.
    mark = fallback_mark(config)
    # The fallbacks the claim hands this computer (without_unknown_fallback), so admission waits on the same ones.
    config = without_unknown_fallback(config, ready)
    paid_tools = agent_subscriptions.loaded_picks(c, bot, loads)
    if paid_tools:
        record = loads.record if loads is not None else providers.load(c, settings)
        runner = (
            loads.runner_of(c, runner_id, live=True)
            if loads is not None
            else c.execute(model_subscriptions.RUNNER_CAPABILITIES_SQL, (runner_id,)).fetchone()
        )
        caps = H._json(runner["capabilities"], []) if runner else []
        config = restrict_fallbacks(providers.fill(record, config), paid_tools, caps or [])
    fallback = config.get("fallback")
    named = fallback if isinstance(fallback, dict) else {}
    if named.get("off"):
        return None
    _, own, primary = login_key(c, settings, runner_id, bot, config, ctx)
    # The runner ignores a named model on this same spent login and continues through the company list.
    # Match it here, so the claim admits that next provider, or holds the job when there is none.
    if fallback_uses_primary_login(config, named, primary):
        named = {}
    hold = login_holds.get(c, runner_id, own, primary)
    if bot in hold.get("stuck", []) or (hold.get("failed_fallback") or {}).get(bot) == mark:
        return None
    if named.get("harness"):
        if not named.get("model"):
            return None
        rows = [{"runtime": runtime_of(named["harness"]), "model": named["model"]}]
    else:
        record = providers.load(c, settings)
        gateway = "gateway_fallback" in models_preset.with_gateway_fallback(
            record, ready, providers.fill(record, config), falls_back=models_preset.computer_falls_back(c, runner_id)
        )
        rows = [
            r
            for r in providers.default_fallbacks(record)
            if r["runtime"] != primary and (gateway or not providers.gateway_model(r["model"]))
        ]
    for choice in rows:
        if choice["runtime"] in paid_tools:
            continue
        if providers.gateway_model(choice["model"]):
            # Signs in with the turn's relay, on the company's Gateway login, only where bots run as their own user (a
            # company row is listed only then; one the bot names is checked here).
            if not models_preset.runs_gateway(ready):
                continue
            why = login_wait(c, runner_id, login_holds.GATEWAY, login_holds.GATEWAY_RUNTIME, bot, job_id)
            if why == "held":
                continue
            return None if why else (login_holds.GATEWAY, login_holds.GATEWAY_RUNTIME)
        signed = (ready.get("runtimes") or {}).get(choice["runtime"]) or {}
        if signed.get("installed") is not True or signed.get("authenticated") != "ready":
            continue
        login = login_holds.canonical(c, runner_id, "", choice["runtime"])
        why = login_wait(c, runner_id, login, choice["runtime"], bot, job_id)
        if why == "held":
            continue
        return None if why else (login, choice["runtime"])
    return None


def login_key(c, settings, runner_id, bot, config, ctx=None, loads=None):
    """(runner, login, runtime) of the bot's own login, as holds key it (login_holds.canonical): the Gateway's one login
    (login_holds.GATEWAY) for a bot on a Tico model, and a company plan held at its limit while the computer has no
    login of its own for the runtime (model_subscriptions.held_plan)."""
    runtime, model = providers.bot_choice(c, settings, config, record=loads.record if loads is not None else None)
    if gateway_connection.is_tico(model):
        return runner_id, login_holds.GATEWAY, login_holds.GATEWAY_RUNTIME
    login = login_holds.canonical(c, runner_id, "", runtime, loads=loads)
    return runner_id, login, runtime


def unfenced_sql():
    """SQL over a queued job's message `m` and conversation `cv`: true unless the bot's interrupted work holds it.
    Unconfirmed effects hold the interrupted task and conversation until review; other tasks and routines of the same
    bot continue, and a person's chat outside any task stays claimable so an interrupted routine cannot silence its
    owner."""
    task_sql = queued_task_sql()
    return (
        f"(({task_quarantine.free_sql(task_sql)}) AND (({H.in_person_name_sql()} AND cv.kind='chat' AND {task_sql} IS NULL) "
        "OR NOT EXISTS(SELECT 1 FROM jobs u JOIN messages um ON um.id=u.message_id "
        "JOIN conversations uc ON uc.id=um.conversation_id WHERE u.bot_id=j.bot_id AND u.state='uncertain' "
        f"AND (({task_sql} IS NOT NULL AND "
        + H.MESSAGE_TASK_SQL.replace("m.", "um.").replace("cv.", "uc.")
        + f"={task_sql}) "
        f"OR ({task_sql} IS NULL AND cv.kind='chat' AND um.conversation_id=m.conversation_id)))))"
    )


def scoped_sql():
    """SQL over a queued job `j`, its message `m` and conversation `cv`: true unless an operator limited the bot's
    claims to one task (bot_control.claim_task) and this job is about neither that task nor a direct subtask of it.
    Work outside the scope stays queued, untouched, until the scope is released; the scope only narrows what the
    other checks (pause, drain, readiness, the interrupted-work fence, privacy) already allow."""
    task_sql = queued_task_sql()
    return (
        "NOT EXISTS(SELECT 1 FROM bot_control sc WHERE sc.bot=j.bot_id AND sc.claim_task IS NOT NULL "
        f"AND coalesce({task_sql},'')<>sc.claim_task AND NOT EXISTS(SELECT 1 FROM task_relations sr "
        f"WHERE sr.from_task={task_sql} AND sr.to_task=sc.claim_task AND sr.kind='parent'))"
    )


def relationship_queue_head_sql():
    """A held or interrupted relationship wake still precedes the rest of its lane."""
    entity = f"$.{relationship_runs.REF}.entity"
    return (
        f"(j.bot_id<>'{relationship_runs.BOT}' OR NOT EXISTS("
        "SELECT 1 FROM jobs older JOIN messages om ON om.id=older.message_id "
        "WHERE older.bot_id=j.bot_id AND older.state IN ('queued','leased','running','input','uncertain') "
        # Job rowids preserve insertion order when two notices have the same time and no message sequence.
        "AND (older.created_at,coalesce(om.seq,0),older.rowid)<(j.created_at,coalesce(m.seq,0),j.rowid) "
        "AND om.sender_id=m.sender_id AND om.recipient_id=m.recipient_id "
        f"AND json_extract(om.refs,'{entity}')=json_extract(m.refs,'{entity}')))"
    )


def claim_scope(c, bot):
    """The one task `bot`'s claims are limited to, or None (scoped_sql)."""
    row = c.execute("SELECT claim_task FROM bot_control WHERE bot=?", (bot,)).fetchone()
    return row[0] if row else None


def in_scope(c, scope, task_id):
    """Whether `task_id` is `scope` or a direct subtask of it: what a scoped bot may still be given."""
    return bool(task_id) and (
        task_id == scope
        or bool(
            c.execute(
                "SELECT 1 FROM task_relations WHERE from_task=? AND to_task=? AND kind='parent'", (task_id, scope)
            ).fetchone()
        )
    )


def live_tasks(c):
    """{(bot, task)} with a turn out now. A later wake for that bot about that task waits for the turn even when its
    lane is another one: a task moved under another of the bot's tasks mid-turn keys a new lane (session_root), and
    one task never has two turns of the same bot at once.

    Cached for the read snapshot: Health `_waiting` / `queued_reasons` and claim paths asked once per slow bot.
    Frozen: callers share it.
    """
    from . import read_cache

    values = read_cache.cache(c)
    key = "execution.live_tasks"
    if values is not None and key in values:
        return values[key]
    out = frozenset(
        (r[0], r[1])
        for r in c.execute(
            "SELECT bot_id,task_id FROM attempts WHERE state IN ('leased','running') AND task_id IS NOT NULL"
        )
    )
    if values is not None:
        values[key] = out
    return out


def live_lanes(c):
    """{(bot, lane)} with a leased or running attempt. Claim fences and Health `_waiting` ask once per bot; reuse the
    set for the current read snapshot instead of re-SELECTing and rebuilding it each time. Frozen: callers share it."""
    from . import read_cache

    values = read_cache.cache(c)
    key = "execution.live_lanes"
    if values is not None and key in values:
        return values[key]
    out = frozenset(
        (r[0], r[1]) for r in c.execute("SELECT bot_id,lane FROM attempts WHERE state IN ('leased','running')")
    )
    if values is not None:
        values[key] = out
    return out


FOLD_TEXT = 4000  # characters of each one given in the prompt; the bot reads the rest in its room
PRIME_QUEUED = 50  # queued messages a claim or an input poll reads together before checking them one by one


# task_engine.task()'s read of a task's open snooze, word for word, so one snapshot read serves both.
OPEN_SNOOZE_SQL = "SELECT * FROM snoozes WHERE task_id=? AND ended_at IS NULL"


def task_snoozed(c, task_id):
    """The task has an open snooze (backend/task_engine.py writes snoozes). Read once per snapshot: a pass over many
    queued jobs reads them together first (prime_job_checks)."""
    from .read_cache import one

    return one(c, OPEN_SNOOZE_SQL, (task_id,)) is not None


def job_message_readable(c, bot, message):
    # Claiming the person's page request does not grant the shared bot later access to its private task.
    return privacy.message_readable(c, privacy.make_page_actor(c, "bot:" + bot, message), message)


def turn_meeting(msg, bot):
    ref = (msg.get("refs") or {}).get("live_meeting")
    if isinstance(ref, dict) and msg["sender_id"] == H.TICO_ACTOR and msg["recipient_id"] == "bot:" + bot:
        return ref
    return None


def meeting_model(c, settings, config, bot, runner_id, job_id, ref, *, preview=False):
    if not ref:
        return config
    return CH.calls().turn_config(
        c, settings, config, bot, ref.get("meeting_id"), runner_id, job_id, ref.get("turn_id"), preview=preview
    )


def job_model(c, settings, config, bot, runner_id, job_id, task_id, conversation_id, check, loads=None):
    config, note = task_models.pick(
        c,
        settings,
        bot,
        config,
        task_id,
        session_task_id(c, bot, config, task_id) if task_id else None,
        conversation_id,
        runner_id,
        job_id,
        check,
        loads=loads,
    )
    return check_models.apply(config, check), note


def continuation_payer(c, runner, bot, source, job, loads=None):
    if source and agent_subscriptions.for_runner(c, runner, bot, source, loads=loads, job=job) is not None:
        # The saved session names a computer sign-in, with no proof it uses the selected payer.
        tool = model_subscriptions.RUNTIME_LABELS.get(source["runtime"], source["runtime"])
        return agent_subscriptions.Payment(None, f"Paid by: clear the {tool} selection to resume its saved session")
    return None


def queued_payer(c, settings, runner, job, followed, message, conversation, task_id, check, loads=None):
    bot = job["bot_id"]
    ref = turn_meeting(message, bot)
    base = meeting_model(c, settings, followed, bot, runner["id"], job["id"], ref, preview=True)
    config, _ = job_model(c, settings, base, bot, runner["id"], job["id"], task_id, conversation["id"], check, loads)
    record = loads.record if loads is not None else providers.load(c, settings)
    config = providers.fill(record, config)
    if agent_subscriptions.loaded_picks(c, bot, loads) and (source := source_continuation(c, job["id"])):
        if held := continuation_payer(c, runner, bot, source, job["id"], loads):
            return source, held
    return config, agent_subscriptions.for_runner(c, runner, bot, config, loads=loads, job=job["id"])


def waiting_payers(c, settings, runner, bot, followed, loads=None, *, readable=None):
    """The waiting payer of each tool used by this agent's queued work."""
    tools = agent_subscriptions.loaded_picks(c, bot, loads).keys()
    if not tools:
        return
    if loads is None:
        loads = claim_loads.read(c, settings, {runner["id"]: runner}, [bot])
    found = set()
    for job in c.execute(
        "SELECT * FROM jobs WHERE bot_id=? AND state='queued' AND held=0 ORDER BY created_at,id LIMIT ?",
        (bot, PRIME_QUEUED),
    ):
        if not (message := H.message(c, job["message_id"])) or not job_message_readable(c, bot, message):
            continue
        if readable is not None and not readable(message):
            continue
        room = H.conversation(c, message["conversation_id"])
        task = work_task_id(message, room)
        check = check_models.of(c, task, bot, loads=loads)
        config, payment = queued_payer(c, settings, runner, job, followed, message, room, task, check, loads)
        runtime = config["runtime"]
        if payment and not payment.subscription and runtime not in found:
            found.add(runtime)
            yield runtime, payment
            if found == tools:
                break


def job_refusal(
    c,
    job,
    followed,
    ready,
    busy,
    live=frozenset(),
    *,
    runner=None,
    loads=None,
    settings=None,
    worktree_waits=None,
    preparing=False,
):
    """Why the claim passes over one queued job of a bot claim_refusal let through, or None when it hands it out.
    `followed` is the bot's followed config; `busy` the taken (bot, lane) pairs; `live` the (bot, task) pairs with a
    turn out (live_tasks); `runner` the computer's row, whose company subscription signs a check's runtime in; `loads`
    the claim's reads (claim_loads), whose open holds answer a job's own wait with no statement. A job waiting out its
    claim error is never asked (claim_waiting)."""
    ready = runner_readiness.local_sign_ins(ready)
    message = H.message(c, job["message_id"])
    if not message or not job_message_readable(c, job["bot_id"], message):
        return "unreadable"
    # The bot's budget and back-off are the bot's own state: an error reading them is shared_check's, and the whole
    # bot is passed over. The checks below depend on this job, so an error in them holds this job alone.
    with shared_check():
        if why := holds.why(c, job["bot_id"], kinds=holds.CLAIM_JOB, message=message, claim=True):
            return why  # over its run budget or waiting out failed runs: except for a person's message
    conversation = H.conversation(c, message["conversation_id"])
    task_id = work_task_id(message, conversation)
    if (
        task_id
        and message.get("sender_id") == H.TICO_ACTOR
        and not H.in_person_name(message)
        and task_snoozed(c, task_id)
    ):
        # Tico wakes no bot about a snoozed task (docs/dev/pipelines-v3.md, rule 7); a person still can, through the
        # Tico's carrier of their own message too (task_wakes.may_start).
        return "task_wait"
    if reconnects.verify_waits(c, task_id):
        return "verify_wait"  # a person verifies the account its login signs in with, then writes on the task
    if setup_drafts.status(c, task_id, loads) == setup_drafts.WAITING:
        return setup_drafts.DRAFT_WAIT  # a setup draft runs only after its person's Send, whoever wrote since
    refs = message.get("refs") or {}
    # Whose turn a task is the engine's to say: it writes a task's wake only for the bot whose turn it is and cancels
    # it when the turn moves on (backend/task_wakes.py), so the claim does not judge a task's waits again.
    wanted = check_models.of(c, task_id, job["bot_id"], loads=loads)
    config = check_models.apply(followed, wanted)
    if runner is not None and settings is not None:
        bot = job["bot_id"]
        choices = agent_subscriptions.loaded_picks(c, bot, loads) if bot != relationship_runs.BOT else {}
        if choices:
            config, payment = queued_payer(
                c, settings, runner, job, followed, message, conversation, task_id, wanted, loads
            )
            record = loads.record if loads is not None else providers.load(c, settings)
            machine = bot_readiness(ready, bot)
            runtime = config["runtime"]
            state = (ready.get("runtimes") or {}).get(runtime) or {}
            if payment is not None:
                if not payment.subscription:
                    return "payer_update" if payment.update else "payer_wait"
                if not preparing and bot not in (ready.get("bots") or {}):
                    return "readiness_unknown"
                if not state.get("installed") or (
                    not preparing
                    and machine.get("ready") is not True
                    and (
                        machine.get("repository_present") is not True or machine.get("configuration_valid") is not True
                    )
                ):
                    return "not_ready"
                ready = model_subscriptions.covered(ready, [runtime])
            else:
                gateway = gateway_connection.is_tico(config.get("model"))
                waits = models_preset.waiting(record, ready, config)
                if (gateway or waits) and cloud_access.frozen(c, loads.access if loads else cloud_access.access(c)):
                    return "out_of_credit"
                if gateway and not models_preset.runs_gateway(ready):
                    return "not_isolated" if ready.get("isolated") is False else "isolation_unknown"
                if not preparing and bot not in (ready.get("bots") or {}):
                    return "readiness_unknown"
                if waits:
                    if (
                        not preparing
                        and (
                            machine.get("repository_present") is not True
                            or machine.get("configuration_valid") is not True
                        )
                    ) or not ((ready.get("runtimes") or {}).get(models_preset.GATEWAY_RUNTIME) or {}).get("installed"):
                        return "not_ready"
                    if gateway_wait(c, runner["id"], bot, loads, strict=True):
                        return "cooling_off"
                else:
                    if (
                        not preparing
                        and machine.get("ready") is not True
                        and (
                            machine.get("repository_present") is not True
                            or machine.get("configuration_valid") is not True
                        )
                    ):
                        return "not_ready"
                    if (gateway or runtime != machine.get("runtime") or machine.get("ready") is not True) and (
                        not state.get("installed")
                        or (not gateway and state.get("authenticated") not in ("ready", True))
                    ):
                        return "not_ready"
                if not gateway and signed_in_by_lapsed_plan(ready, {**machine, "runtime": runtime}, {}):
                    return "sign_in_missing"
                if (
                    not gateway
                    and state.get("authenticated") == "rejected"
                    and not machine.get("profile")
                    and machine.get("sign_in") != "ready"
                ):
                    return "sign_in_rejected"
                if not waits and login_refusal(c, settings, runner["id"], bot, config, job["id"], loads=loads):
                    return "cooling_off"
        elif login_refusal(c, settings, runner["id"], bot, config, job["id"], loads=loads):
            return "cooling_off"
    if not check_models.runs_here(ready, wanted) or (wanted and check_models.held(c, task_id)):
        return "check_model"
    if wanted and not H.in_person_name(message) and check_models.dropped(c, task_id):
        return "check_model"  # hold_unrunnable cancels it on the scheduler's next tick
    if (
        wanted
        and runner is not None
        and gateway_connection.is_tico(wanted.get("model"))
        and login_holds.holding(c, runner["id"], login_holds.GATEWAY, login_holds.GATEWAY_RUNTIME, job["id"])
    ):
        return "cooling_off"  # a check on a Tico model waits on the Gateway's hold and its one probe
    lane = job_lane(c, job["bot_id"], config, message, conversation)
    # A hub upgrade leaves active meeting attempts on the lane they were leased with.
    if (
        (job["bot_id"], lane) in busy
        or (job["bot_id"], sessions.LEGACY_MEETING_LANE + message["conversation_id"]) in busy
        or (job["bot_id"], task_id) in live
        or filer_live(c, message)
    ):
        return "lane_held"
    if turn_moved_on(c, job["bot_id"], task_id, refs, live or None):
        return "task_turn_out"
    if runner is not None and job["attempt_id"]:
        if compute_pool.fresh_recovery(job) and not runner_starts_fresh(runner):
            return "continuation_home"
        saved = continuation_run(c, job["id"], loads)
        if saved and saved["runner_id"] != runner["id"] and not saved["retired"]:
            return "continuation_home"
    if task_id and runner is not None:
        from .worktrees import worktree_homes

        root = (
            lane.removeprefix("task:")
            if lane.startswith("task:")
            else session_task_id(c, job["bot_id"], config, task_id)
        )
        homes = worktree_homes(c, job["bot_id"], task_id, root, loads.worktree_links if loads is not None else None)
        if homes and homes != {runner["id"]}:
            if worktree_waits is not None:
                worktree_waits[job["id"]] = homes
            return "worktree_conflict" if len(homes) > 1 else "worktree_home"
    return holds.why(c, job["bot_id"], kinds=(holds.HANDED_BACK,), job=job, loads=loads)


def turn_moved_on(c, bot, task_id, refs, live=None):
    """Whether this job, a turn the engine gave `bot` on a task (a `task_turn` wake), waits for another bot's turn on
    the same visit that is still out though the task no longer waits on that bot: the task was given to `bot` while the
    other's run was under way. That run ends as it would have (a check it was doing still settles as the check). One
    task has one turn of its work at a time, keyed on the task and its visit, not on the bot, so two bots never build
    one task at once (#171). A bot the task still waits on (asked for an OK or an answer) has a turn of its own and
    holds nothing. `live` is the claim's live_tasks: with no other bot's turn out on the task there, nothing more is
    read."""
    visit = refs.get("visit")
    if not task_id or refs.get("wake") != "task_turn" or not visit:
        return False
    if not any(task == task_id and other != bot for other, task in (live_tasks(c) if live is None else live)):
        return False
    others = {
        str(row[0])
        for row in c.execute(
            "SELECT j.bot_id FROM attempts a JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id "
            "WHERE a.task_id=? AND a.state IN ('leased','running') AND j.bot_id<>? "
            "AND json_extract(m.refs,'$.wake')='task_turn' AND json_extract(m.refs,'$.visit')=?",
            (task_id, bot, visit),
        )
    }
    if not others:
        return False
    from . import task_engine, waiting_on

    row = task_engine.task(c, task_id)
    if not row or (row.get("visit") or {}).get("id") != visit:
        return False  # the task moved on: this wake is about a visit that ended, and the engine drops it
    turns = {str(H.actor_id(who)) for who in waiting_on.turns(c, row)}
    return any(other not in turns for other in others)


def obsolete_notices_sql(c):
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
    return (
        "FROM assignments x CROSS JOIN jobs j CROSS JOIN message_refs m "
        f"JOIN conversations cv ON cv.id=m.conversation_id JOIN tasks t ON t.id={H.MESSAGE_TASK_SQL} "
        f"WHERE x.runner_id=? AND j.bot_id=x.bot AND j.state='queued' AND {H.unheld_sql()} AND m.id=j.message_id "
        "AND m.sender_id=? AND m.kind='notice' "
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


def clear_stop_status(c, job):
    """A canceled job's idle bot no longer shows the status its run's end left: a stop's, or a pause's "queued to
    continue" for a turn that yielded and was the bot's last (Dev 684)."""
    from .repositories import metadata

    bot = job["bot_id"]
    try:
        aid = job["attempt_id"]
    except (KeyError, IndexError):  # a claim's candidate row carries no attempt: read the job's own
        found = c.execute("SELECT attempt_id FROM jobs WHERE id=?", (job["id"],)).fetchone()
        aid = found[0] if found else None
    if not aid or (H.status(c, bot) or {}).get("state") != "idle":
        return
    stopped = metadata(c, LAST_STOP + bot).get("attempt_id") == aid
    yielded = c.execute(
        "SELECT 1 FROM attempts a WHERE a.id=? AND a.state='interrupted' AND json_extract(a.result,'$.yielded') "
        "AND NOT EXISTS (SELECT 1 FROM attempts b WHERE b.bot_id=a.bot_id AND b.created_at>a.created_at)",
        (aid,),
    ).fetchone()
    if stopped or yielded:
        # Clearing the status also publishes the new header to already-open pages.
        settle_status(c, bot, "idle", "")


def request_stop(c, actor, aid, bot, detail):
    """Record a Stop on a live attempt as a person's Stop records it (Execution.stop): the stop names who asked, the
    runner learns of it on its next renewal (Execution.renew), and an attempt.stop event says why."""
    c.execute("UPDATE attempts SET stop_requested_at=? WHERE id=?", (actor, aid))
    H.event(c, actor, "attempt.stop", aid, {"bot": bot, **detail})


def end_task_work(c, actor, task_id, status):
    """Closing a task stops the work on it (task_effects.moved calls this through H.stop_ended_work). Every queued run
    whose work is this task is
    canceled as an obsolete notice is (suppress_notice), and every leased or running turn on it is asked to stop as a
    person's Stop asks (request_stop). That turn's answer is then filed, not posted (complete). The turn that makes the
    close is never stopped: its run's token made the request (H.RUN). "Its work" is the task the claim reads for a
    message (work_task_id), so a notice that is only news about a task is not work on it. Returns (turns stopped,
    runs canceled)."""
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


def failed_starts(c, job_id):
    """Recent missed starts caused by the computer, excluding hub cuts and planned hand-backs.

    flag_cut records leased attempts too; cut_by_update requires a started run because it decides resumption.
    A drain's pause event can arrive before its completion, so expiry can record it as a planned yield."""
    return c.execute(
        "SELECT count(*) FROM attempts a WHERE a.job_id=? AND a.started_at IS NULL "
        "AND a.state='expired' AND a.finished_at>=? AND " + NOT_EXCUSED_SQL,
        (job_id, H.shift(H.now(), hours=-PRE_START_WINDOW_HOURS), UPDATE_CUT),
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


def planned_yield_available(c, row):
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


def retry_attempts(c, job_id):
    return c.execute(
        "SELECT count(*) FROM attempts WHERE job_id=? AND coalesce(json_extract(result,'$.planned_hand_back'),0)<>1",
        (job_id,),
    ).fetchone()[0]


def reported_planned_drain(c, aid):
    return c.execute(
        YIELD_EVENT_SQL.format(aid="?") + " AND json_type(e.payload,'$.planned_drain')='true' LIMIT 1", (aid,)
    ).fetchone()


def computer_missed(c, aid):
    """Whether run `aid` missed its start through its computer, by the same rule failed_starts counts."""
    return bool(c.execute("SELECT 1 FROM attempts a WHERE a.id=? AND " + NOT_EXCUSED_SQL, (aid, UPDATE_CUT)).fetchone())


def wait_unstarted(c, job_id, bot, attempt_id):
    """A job its computer handed back (Execution.hand_back), or took and went silent on (LAPSED), goes back in the queue
    and waits (a `cant_start` hold on it, holds.HANDED_BACK): 15 seconds, doubled for each such run, up to five
    minutes (holds.KINDS). A runner claims every quarter second, so without it a step that fails fast before every
    start would spend all PRE_START_TRIES in seconds and fail a run over a short hiccup; with it, ten take about half an
    hour. On Nov 12 a computer that lapsed every run was handed the job again at once, ten times, for every wake. The
    hold stays open with its count until the job ends."""
    was = c.execute(holds.OPEN_SQL, (holds.CANT_START, "job", job_id, bot)).fetchone()
    streak = (was["streak"] if was else 0) + 1
    holds.put(
        c,
        holds.CANT_START,
        "job",
        job_id,
        actor=H.TICO_ACTOR,
        bot_id=bot,
        reason="Its computer did not start its last run",
        details={"attempt": attempt_id},
        streak=streak,
        until_at=H.shift(H.now(), seconds=holds.wait(holds.CANT_START, streak)),
    )


def quiet_recheck(c, aid, body, task, msg):
    """Whether turn `aid` only looked again at `task`, finished (done or closed) before the turn started, and changed
    nothing Tico counts: no hub write with its token and no push reported with it. Never when a person is owed the
    answer: a task finished during the turn (its answer is the last word in its room), a wake on the always-wake
    list (an approval decided, an answer, a steer, Tico's notice of a person's own act: wake_rules.ALWAYS_WAKE), or a
    person's message, or a notice of their act, folded into the turn (Execution.inputs)."""
    finished = min([t for t in (task.get("done_at"), task.get("closed_at")) if t] or [""])
    row = c.execute(
        "SELECT coalesce(writes,0),started_at FROM attempts WHERE id=? AND (job_id IS NULL OR trigger IS NOT NULL)",
        (aid,),
    ).fetchone()
    if not (
        task["status"] in ("done", "closed")
        and bool(finished)
        and bool(row)
        and bool(row[1])
        and finished < row[1]
        and not row[0]
        and not body.pushes
    ):
        return False
    from . import wake_rules

    refs = msg.get("refs") or {}
    if wake_rules.always_wakes(
        c,
        msg["sender_id"],
        msg["recipient_id"],
        msg["kind"],
        refs,
        msg["body"],
        cause=str(refs.get(wake_rules.CAUSED_BY) or ""),
        in_reply_to=msg.get("in_reply_to"),
    ):
        return False
    return (
        c.execute(
            "SELECT 1 FROM attempt_inputs i JOIN messages m ON m.id=i.message_id WHERE i.attempt_id=? "
            f"AND m.deleted_at IS NULL AND ({H.in_person_name_sql()} "
            f"OR json_extract(m.refs,'$.{wake_rules.CAUSED_BY}') LIKE 'human:%') LIMIT 1",
            (aid,),
        ).fetchone()
        is None
    )


def turn_wrote(c, aid, conversation_id, actor, reached=False, done_note=True):
    """Whether the bot wrote in this room during the turn (a comment, a ❓): its end-of-turn text is not posted too.
    `reached`: only a post that reached someone counts (it was delivered: written `to` an agent, a Reply, a mention,
    a ❓); a plain comment on a task reaches nobody, so it answers nobody either. `done_note=False`: the bot's done
    note (task_calls.done_note, keyed `<task>:<visit>:done:<bot>`) does not count."""
    started = c.execute("SELECT coalesce(started_at, created_at) FROM attempts WHERE id=?", (aid,)).fetchone()
    if not started or not started[0]:
        return False
    delivered = (
        " AND (EXISTS (SELECT 1 FROM message_deliveries d WHERE d.message_id=m.id AND d.recipient<>m.sender_id)"
        " OR EXISTS (SELECT 1 FROM question_marks q WHERE q.message_id=m.id))"
        if reached
        else ""
    )
    note = "" if done_note else " AND substr(coalesce(m.wake_key,''), -length(?)) IS NOT ?"
    note_key = () if done_note else (":done:" + actor,) * 2
    return (
        c.execute(
            "SELECT 1 FROM messages m WHERE m.conversation_id=? AND m.sender_id=? AND m.created_at>=? "
            "AND m.deleted_at IS NULL" + delivered + note + " LIMIT 1",
            (conversation_id, actor, started[0], *note_key),
        ).fetchone()
        is not None
    )


def check_unanswered(c, aid, actor, task_id, check, body, reply):
    """A check (backend/check_models.py) that its turn ended, done or closed, with nothing of the turn's in its room
    (no reply posted, no comment): a quiet Tico line there says why, so the parent's turn reading the room finds the
    reason rather than an empty room. Its findings, if any, stay on the run. Its done note is not a reply: a note such as
    "Findings are in the review reply." with no reply is the empty room this line explains."""
    task = H.task(c, task_id) if task_id else None
    if reply is not None or not task or task["owner_id"] != actor or task["status"] not in ("done", "closed"):
        return None
    started = c.execute("SELECT coalesce(started_at, created_at) FROM attempts WHERE id=?", (aid,)).fetchone()
    ended = max(task.get("done_at") or "", task.get("closed_at") or "")
    if not started or ended < str(started[0] or ""):
        return None
    if turn_wrote(c, aid, task["conversation_id"], actor, done_note=False):
        return None
    model = f"{check['runtime']}:{check['model']}"
    said = (
        f"The check on {model} ended its task without a reply: its run returned no final message, so it left no "
        "findings here."
        if not str(body.text or "").strip()
        else f"The check on {model} ended its task, but its reply was not posted here. It is kept on run {aid[:8]}."
    )
    return H.say(
        c,
        H.TICO_ACTOR,
        actor,
        said,
        conversation_id=task["conversation_id"],
        kind="notice",
        refs={"quiet": True, "task": task["id"], "turn_id": aid, "check_unanswered": True},
    )


def told_only(c, aid, msg, text, task, conv, actor):
    """Whether turn `aid`, woken by Tico's notice `msg` on `task` (H.run_notice), ends with words for nobody: the notice
    is not the task's request (its first wake, refs.news "assignment", whose answer is the requester's), no person's act
    is behind it, no person's message was folded into the turn, the turn did not finish the task, and the text names
    no one. Its text is then the bot's own account of its turn, kept on the run (attempts.final_text), not a message in
    the room: the chat is for people and bots talking."""
    from . import threads, wake_rules

    refs = msg.get("refs") if isinstance(msg.get("refs"), dict) else H._json(msg.get("refs"), {}) or {}
    if refs.get("news") == "assignment" or str(refs.get(wake_rules.CAUSED_BY) or "").startswith("human:"):
        return False
    if c.execute(
        "SELECT 1 FROM attempt_inputs i JOIN messages m ON m.id=i.message_id WHERE i.attempt_id=? "
        f"AND m.deleted_at IS NULL AND ({H.in_person_name_sql()} "
        f"OR json_extract(m.refs,'$.{wake_rules.CAUSED_BY}') LIKE 'human:%') LIMIT 1",
        (aid,),
    ).fetchone():
        return False
    started = c.execute("SELECT coalesce(started_at, created_at) FROM attempts WHERE id=?", (aid,)).fetchone()
    finished = max(task.get("done_at") or "", task.get("closed_at") or "")
    if task["status"] in ("done", "closed") and started and finished >= str(started[0] or ""):
        return False  # its last word on the task: what it did
    thread = threads.thread_row(c, conv["id"]) if "@" in str(text or "") else None
    return not (thread and threads.mentions(c, thread, text, author=actor))


# How long a queued job waits before it is claimed ahead of task rank, oldest first. Rank alone let a job with no
# task (a plain message to the bot) wait behind every newer task job: on Nov 13 a bot at its turns-at-once limit left
# four such messages queued 97+ minutes while task work kept arriving.
QUEUE_STARVE_S = 30 * 60

# How long a task a bot filed for itself waits for the turn that filed it. Long enough for that turn to finish or
# drop it (on Oct 22 that took 9 s); short enough that work it meant to run beside itself is not held behind a long
# build or a login wait.
FILER_HOLD_S = 300


def filer_live(c, message):
    """Whether this is the first notice of a task its bot filed for itself in a turn still out (refs.filed_in,
    H.task_create), filed under FILER_HOLD_S ago. It starts the task's turn once that turn ends or the hold passes; a
    task the filing turn finished by then is canceled by the claim's obsolete-notice check instead, so the bot never
    runs twice on one thought (Dev 359)."""
    filed_in = (message.get("refs") or {}).get("filed_in")
    return (
        bool(filed_in)
        and message["sender_id"] == H.TICO_ACTOR
        and message["created_at"] > H.shift(H.now(), seconds=-FILER_HOLD_S)
        and c.execute("SELECT 1 FROM attempts WHERE id=? AND state IN ('leased','running')", (filed_in,)).fetchone()
        is not None
    )


def bot_refusal(c, settings, runner_id, bot):
    """Why `runner_id`'s next claim would give none of `bot`'s queued work, by the claim's own rules (claim_refusal,
    the interrupted-work fence, job_refusal) and the busy lists the runner sent with its latest claim; None when it
    could take one. For Health, about a bot with no leased or running attempt: the reason of its oldest held job."""
    return bot_claimable(c, settings, runner_id, bot)[0]


RUNNER_SQL = "SELECT * FROM runners_with_state WHERE id=?"
CLAIM_CONFIG_SQL = (
    f"SELECT {BS.CONFIG} AS config,{DRAINING_SQL.replace('a.bot', 'bc.bot')} draining "
    f"FROM bot_config bc {BS.JOIN} WHERE bc.bot=?"
)


def queued_jobs_sql(bots=None, *, sampled=False):
    """A bot's queued jobs in the order its claim takes them, each with whether the interrupted-work fence and a claim
    scope let it through and whether it is first in its relationship lane. With `bots`, the same rows for all of them
    at once (prime_claimables)."""
    return (
        f"SELECT j.*,m.sender_id,{H.in_person_name_sql()} person_sent,{unfenced_sql()} free,{scoped_sql()} in_scope,"
        f"{task_quarantine.free_sql(queued_task_sql())} quarantine_free,{relationship_queue_head_sql()} lane_head "
        "FROM jobs j "
        "JOIN messages m ON m.id=j.message_id JOIN conversations cv ON cv.id=m.conversation_id "
        f"WHERE j.bot_id{'=?' if bots is None else ' IN (' + ','.join('?' * len(bots)) + ')'} "
        "AND j.state='queued' AND j.held=0 "
        # A turn refused while its full Claude login was being refreshed waits for the new token (claude_login.gap).
        f"AND NOT {claude_login.PARKED_SQL} "
        + (
            "AND j.id IN (SELECT value FROM json_each(?)) ORDER BY j.created_at,j.id"
            if sampled
            else f"ORDER BY j.redirect DESC,CASE WHEN {H.in_person_name_sql()} THEN 0 ELSE 1 END,j.created_at,lane_head DESC,j.id"
        )
    )


def prime_claimables(c, bots, first: int | None = 3, *, loads=None):
    """What bot_claimable reads for each of these bots with queued work, one table at a time: the computer's row, the
    bot's configuration, its queued jobs and (for the first few of each) their messages, rooms and tasks. `first`
    None reads every queued job's message: Health walks the whole queue (`queued_reasons`), and the first few are
    only enough for the claim's next job. Outside a snapshot nothing is kept."""
    from . import readiness
    from .read_cache import cache, prime, prime_rows

    if cache(c) is None:
        return
    bots = set(bots)
    all_jobs = []
    for part in H.chunks(sorted(bots)):
        marks = ",".join("?" * len(part))
        found = {
            r["bot"]: r
            for r in c.execute(
                f"SELECT bc.bot,{BS.CONFIG} AS config,{DRAINING_SQL.replace('a.bot', 'bc.bot')} draining FROM bot_config bc {BS.JOIN} "
                f"WHERE bc.bot IN ({marks})",
                part,
            )
        }
        prime(c, CLAIM_CONFIG_SQL, {(s,): found.get(s) for s in part})
        prime(c, readiness.CONFIG_SQL, {(s,): found.get(s) for s in part})
        jobs = {s: [] for s in part}
        for row in c.execute(queued_jobs_sql(part), part):
            jobs[row["bot_id"]].append(row)
        prime_rows(c, queued_jobs_sql(), {(s,): queue for s, queue in jobs.items()})
        privacy.snapshot(c)
        waiting = [job["message_id"] for queue in jobs.values() for job in (queue if first is None else queue[:first])]
        privacy.prime_queued(c, H.prime_messages(c, waiting).values())
        if first is None:
            all_jobs.extend(job for queue in jobs.values() for job in queue)
    if first is None:
        prime_job_checks(c, all_jobs, loads)
        if loads is not None:
            loads.queued_bots.update(bots)


def prime_job_continuations(c, jobs, loads):
    """Read exact continuations together, including whether their computer is still registered."""
    from .read_cache import prime

    if not jobs:
        return
    ids = [job["id"] for job in jobs]
    found = dict.fromkeys(ids)
    for row in c.execute(
        f"SELECT {CONTINUATION_FIELDS},job_id {CONTINUATION_FROM} "
        f"WHERE job_id IN (SELECT value FROM json_each(?)) AND {CONTINUATION_WHERE} {CONTINUATION_ORDER}",
        (json.dumps(ids),),
    ):
        if found[row["job_id"]] is None:
            found[row["job_id"]] = row
    if loads is not None:
        loads.continuations.update(found)
    prime(c, CONTINUATION_SQL, {(job_id,): row for job_id, row in found.items()})


def prime_job_checks(c, jobs, loads):
    """Batch the queued jobs' continuation, worktree, check model, session root and snooze reads."""
    from .read_cache import prime
    from .worktrees import worktree_links

    if not jobs:
        return
    prime_job_continuations(c, jobs, loads)
    pairs = set()
    for job in jobs:
        message = H.message(c, job["message_id"])
        if not message:
            continue
        pairs.add((work_task_id(message, H.conversation(c, message["conversation_id"])), job["bot_id"]))
    check_models.prime(c, pairs)
    # The session root each job's lane is keyed on (session_task_id), with every ancestor the walk reaches.
    H.prime_session_roots(c, [task_id for task_id, _ in pairs])
    tasks = {task_id for task_id, _ in pairs if task_id}
    if loads is not None:
        loads.worktree_links.update(worktree_links(c, tasks - loads.worktree_links.keys()))
    snoozed = {}
    for part in H.chunks(sorted(tasks)):
        for row in c.execute(
            "SELECT * FROM snoozes WHERE task_id IN (%s) AND ended_at IS NULL ORDER BY rowid"
            % ",".join("?" * len(part)),
            part,
        ):
            snoozed.setdefault(row["task_id"], row)
    prime(c, OPEN_SNOOZE_SQL, {(task_id,): snoozed.get(task_id) for task_id in tasks})
    reconnects.prime_verify(c, tasks)


def bot_claimable(
    c,
    settings,
    runner_id,
    bot,
    default=None,
    oldest=False,
    with_job=False,
    *,
    loads=None,
    ignore_refusals=(),
):
    """(reason, first, person) for `bot`'s queued work on `runner_id`'s next claim: `reason` as bot_refusal says it;
    otherwise None with `first`, when the job the claim would hand out next was queued, and `person`, True when a
    person sent it. The scan keeps the claim's own order (Execution.candidate: a redirect, then a person's message, then
    a builder hand-off, then the longest waiting), so Health ages the job the claim would take: an old held job beside a young free one is
    neither held nor slow, and neither is an old free job behind a young chat the claim takes first.
    `oldest` diagnoses the oldest job outside a held lane; `with_job` also returns its ID for
    observation aging and message-level authorization.
    `ignore_refusals` diagnoses work past last-boot holds on a sleeping cloud machine; admission never uses it."""

    def result(reason, first=None, person=None, job=None):
        values = (reason, first, person, job)
        return values if with_job else values[:3]

    # Diagnostics skip a held lane to explain the oldest job that could use another lane.
    from .read_cache import one, rows
    from .shared_bots import follow

    runner = one(c, RUNNER_SQL, (runner_id,))
    row = one(c, CLAIM_CONFIG_SQL, (bot,))
    if not runner:
        return result(None)
    if not row:
        return result("config")  # the claim reads only bots with a configuration
    held_bots, held_lanes = claimed_busy(runner_id)
    ready = readiness_document(runner["readiness"])
    why, config = claim_refusal(
        c,
        settings,
        runner,
        bot,
        row["config"],
        row["draining"],
        ready,
        held_bots,
        default=default,
        loads=loads,
        ignore_refusals=ignore_refusals,
    )
    if why:
        if oldest:
            first = min(rows(c, queued_jobs_sql(), (bot,)), key=lambda j: (j["created_at"], j["id"]), default=None)
            return result(why, first["created_at"] if first else None, job=first["id"] if first else None)
        return result(why)
    busy = set(live_lanes(c)) | held_lanes
    live = live_tasks(c)
    followed, refused = follow(c, bot, config), None  # refused: (created, reason) of the oldest held job
    queue = rows(c, queued_jobs_sql(), (bot,))
    for job in sorted(queue, key=lambda j: (j["created_at"], j["id"])) if oldest else queue:
        person = bool(job["person_sent"])
        why = job_reason(c, settings, runner, job, followed, ready, busy, live, loads)
        if why is None or why in ignore_refusals or (oldest and why != "lane_held"):
            return result(None if why in ignore_refusals else why, job["created_at"], person, job["id"])
        if refused is None or job["created_at"] < refused[0]:
            refused = (job["created_at"], why, person, job["id"])
    return result(refused[1], refused[0] if oldest else None, refused[2], refused[3]) if refused else result(None)


def queued_reasons(
    c,
    settings,
    runner_id,
    bot,
    default=None,
    *,
    oldest=False,
    loads=None,
    ignore_refusals=(),
    sample=None,
    worktree_waits=None,
):
    """Each queued job with its own claim reason; common bot fences are read once. `ignore_refusals`: last-boot holds
    to look past, as bot_claimable takes it."""
    from .read_cache import one, rows
    from .shared_bots import follow

    runner = one(c, RUNNER_SQL, (runner_id,))
    row = one(c, CLAIM_CONFIG_SQL, (bot,))
    if not runner:
        return
    if loads is None and agent_subscriptions.picks(c, bot):
        loads = claim_loads.read(c, settings, {runner_id: runner}, [bot])
    held_bots, held_lanes = claimed_busy(runner_id)
    ready = readiness_document(runner["readiness"])
    why, config = (
        claim_refusal(
            c,
            settings,
            runner,
            bot,
            row["config"],
            row["draining"],
            ready,
            held_bots,
            default=default,
            loads=loads,
            ignore_refusals=ignore_refusals,
        )
        if row
        else ("config", {})
    )
    queue = (
        rows(c, queued_jobs_sql(), (bot,))
        if sample is None
        else c.execute(queued_jobs_sql(sampled=True), (bot, json.dumps(sample)))
    )
    if oldest:
        queue = sorted(queue, key=lambda j: (j["created_at"], j["id"]))
    if why:
        for job in queue:
            yield job, why
        return
    busy = set(live_lanes(c)) | held_lanes
    followed = follow(c, bot, config)
    live = live_tasks(c)
    for job in queue:
        why = job_reason(c, settings, runner, job, followed, ready, busy, live, loads, worktree_waits=worktree_waits)
        yield job, None if why in ignore_refusals else why


def claim_waiting(c, job, loads=None):
    """Whether the queued `job` waits out its own claim error's back-off (bot_stops.hold_job): the claim passes it over
    before any check, as it once did held jobs in its query. With the claim's `loads`, no statement."""
    return holds.why(c, job["bot_id"], kinds=(holds.CLAIM_HELD,), job=job, loads=loads) is not None


def job_reason(c, settings, runner, job, followed, ready, busy, live, loads, *, worktree_waits=None):
    """Why the claim passes over one queued job (a queued_jobs_sql row) of a bot claim_refusal let through, or None:
    the one per-job answer bot_claimable and queued_reasons give. A claim scope, the interrupted-work fence and a
    quarantine on its task or chat come from the row; the rest is job_refusal's, then the job's own login hold."""
    if not job["in_scope"]:
        return "scoped"
    if not job["free"]:
        return "uncertain" if job["quarantine_free"] else holds.TASK_QUARANTINE
    if not job["lane_head"]:
        return "lane_held"
    if claim_waiting(c, job, loads):
        return holds.CLAIM_HELD
    return job_refusal(
        c,
        job,
        followed,
        ready,
        busy,
        live,
        runner=runner,
        loads=loads,
        settings=settings,
        worktree_waits=worktree_waits,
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

    def runner(self, c, who):
        self.refuse_in_rehearsal()
        if who.role != "runner":
            raise Problem("identity", "A registered runner is required", 403)
        from .read_cache import one

        # Once a snapshot: validate_identity reads the same row (a write's SAVEPOINT in between reads it again).
        return one(c, H.RUNNER_SQL, (who.runner_id,))

    @staticmethod
    def waking(row, now):
        """When the machine's current stretch of unbroken contact began, given its last one.

        `last_seen_at` is contact of any kind, a heartbeat or a claim, so a silence between two
        wakes is visible whichever call happens to arrive first. NULL is a machine that has
        been here all along: one enrolling now, and every machine already running when this
        column arrived. Only a real silence starts a new stretch.
        """
        if row["last_seen_at"] and row["last_seen_at"] <= H.shift(now, seconds=-AWAKE_GAP):
            return now
        return row["awake_since"]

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

    @staticmethod
    def awake(awake_since, now, platform=None):
        """Whether a machine has been reporting in long enough to be given work. The settle is for a machine that
        dark-wakes for seconds, a Mac (or one whose platform is unknown). A Linux machine back from a silence is a
        cloud machine started, or a server or runner restarted by an update: it is given work at once. Settling it
        held every turn queued meanwhile, a person's message included, two minutes more after each update."""
        return platform == "linux" or not awake_since or awake_since <= H.shift(now, seconds=-AWAKE_SETTLE)

    def issue_enrollment(self, c, who, body):
        self.refuse_in_rehearsal("Enrolments")
        if who.role not in ("owner", "human"):
            raise Problem("identity", "A person must enroll a machine", 403)
        operator = body.operator or H.actor_id(who.actor)
        if not self.auth.bot_admin(who) and operator != H.actor_id(who.actor):
            raise Problem("forbidden", "You can enroll only your own machines", 403)
        if not H.human(c, operator):
            raise Problem("not_found", "Operator is not on the roster", 404)
        code = secrets.token_urlsafe(32)
        expires = H.shift(H.now(), minutes=15)
        c.execute(
            "INSERT INTO enrollments(code_hash,owner_id,expires_at) VALUES(?,?,?)", (digest(code), operator, expires)
        )
        H.event(c, who.actor, "runner.enrollment", operator)
        return {"code": code, "expires_at": expires, "owner_id": operator}

    def enroll(self, body):
        self.refuse_in_rehearsal("Enrolments")
        with self.store.transaction() as c:
            row = c.execute("SELECT * FROM enrollments WHERE code_hash=?", (digest(body.code),)).fetchone()
            hosted = c.execute(
                "SELECT label FROM hosting_enrollments WHERE code_hash=?", (digest(body.code),)
            ).fetchone()
            if hosted and hosted['label'] != body.label:
                raise Problem("enrollment", "Enrollment is for another computer", 403)
            if not row or row["expires_at"] <= H.now():
                raise Problem("enrollment", "Enrollment code is invalid or expired", 401)
            # Deterministic credential makes a lost enrollment response safely retryable.
            token = digest("tico-runner:" + body.code)
            # A code minted for a cloud machine (backend/cloud_machines.py): the computer is named for it whatever label
            # the machine sends, and given to the bots set to run there only: a bot's own is closed to other bots, the
            # shared one takes members' bots.
            from . import cloud_machines

            cloud_bot = cloud_machines.enrolling(c, digest(body.code))
            label = cloud_machines.label_for(c, cloud_bot) if cloud_bot else body.label
            if row["consumed_at"]:
                runner = c.execute(
                    "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (row["runner_id"],)
                ).fetchone()
                # The same machine retrying sends the name it enrolled with, which a person may have renamed since.
                if not runner or (body.label not in (runner["label"], enrolled_as(c, runner["id"])) and not cloud_bot):
                    raise Problem("enrollment", "Enrollment code was already used", 409)
                return {
                    "runner_id": runner["id"],
                    "token": token,
                    "operator": row["owner_id"],
                }  # runner wire: its config keeps it
            rid = H.new_id()
            # A new computer takes members' bots, so a team gets going without asking; an admin closes it per
            # computer (Settings > Computers). Its Screen starts at Control when it first offers one
            # (backend/screen.py).
            # Computers that existed before these defaults keep what they had.
            c.execute(
                "INSERT INTO runners(id,label,owner_id,token_hash,created_at,platform,device_id,accepts_member_bots,"
                "screen_default_pending) VALUES(?,?,?,?,?,?,?,?,1)",
                (
                    rid,
                    label,
                    row["owner_id"],
                    digest(token),
                    H.now(),
                    body.platform,
                    body.device_id,
                    int(cloud_machines.opens(cloud_bot)) if cloud_bot else 1,
                ),
            )
            c.execute(
                "UPDATE enrollments SET consumed_at=?,runner_id=? WHERE code_hash=?", (H.now(), rid, digest(body.code))
            )
            H.event(c, "human:" + row["owner_id"], "runner.enrolled", rid)
            if cloud_bot:
                cloud_machines.enrolled(c, self, rid, cloud_bot)  # not onboarding's: only its own bots go on it
            elif self.runner_enrolled:
                self.runner_enrolled(c, rid, row["owner_id"])
            if not cloud_bot and not hosted:
                from .plan_exits import ensure_default

                ensure_default(c, row["owner_id"])
            return {"runner_id": rid, "token": token, "operator": row["owner_id"]}

    def heartbeat(self, c, who, body, *, live_tasks=None):
        row = self.runner(c, who)
        # An upgraded runner fills a legacy enrollment once. A missing or changed report never erases its identity.
        if body.device_id and row["device_id"] is None:
            c.execute(
                "UPDATE runners SET device_id=? WHERE id=? AND device_id IS NULL", (body.device_id, who.runner_id)
            )
        now = H.now()
        awake_since = self.waking(row, now)
        self.record_contact(now)
        offered_before = screen.available(row)
        stored = (row["version"], row["platform"], row["capacity"], row["readiness"], row["capabilities"])
        restart_since, checkout_before = row["restart_since"], row["checkout"]
        del row
        from .subscriptions import record

        readiness = readiness_document(body.readiness)
        from .repositories import save_metadata, metadata

        key = 'computer-repositories:' + who.runner_id
        previous = metadata(c, key)
        report = (
            {'repositories': [r.model_dump() for r in body.repositories]}
            if body.repositories is not None
            else previous or {'repositories': 'unknown'}
        )
        if report != previous:
            save_metadata(c, key, report)
        # Store what the runner actually reported: optional fields a runner left unset,
        # such as the per-profile rows older runners cannot produce, never enter the record.
        # Routines are the hub's own rows now; what a runner before 0.5.4 read from a
        # repository manifest is accepted and dropped.
        for row in readiness.get('bots', {}).values():
            for key in ('schedules', 'schedule_error', 'routine_revisions', 'routine_preparation_error'):
                row.pop(key, None)
            if not row.get('profile'):
                row.pop('profile', None)
            if row.get('sign_in') == 'unknown':
                row.pop('sign_in', None)
            if row.get('published') is None:
                row.pop('published', None)
            if not row.get('tools'):
                row.pop('tools', None)
            if not row.get('mail_request'):
                row.pop('mail_request', None)
        from .subscriptions import weekly_snapshot

        for row in readiness.get('runtimes', {}).values():
            if not row.get('profiles'):
                row.pop('profiles', None)
            if row.get('authenticated') != 'rejected':
                row.pop('rejected_at', None), row.pop('rejected_reason', None)
            if not row.get('credential_source'):
                row.pop('credential_source', None)
            # The own login's usage windows, checked as a named profile's are: a reset beyond the window is not its.
            for window in ('weekly', 'five_hour'):
                reading = weekly_snapshot(row.get(window), window, keep_attempt=True)
                if reading:
                    row[window] = reading
                else:
                    row.pop(window, None)
        if readiness.get('worktrees') is None:
            readiness.pop('worktrees', None)
        if not readiness.get('harnesses'):
            readiness.pop('harnesses', None)
        if not readiness.get('mail_key'):
            readiness.pop('mail_key', None)
        # The platform named at enrollment stands: backend/sql.py decides on it (a heartbeat
        # from a stolen credential must not turn a shared server into a personal Mac).
        # Most beats repeat the last report: then only the contact times move (readiness_at too: the page tells a
        # report from one before a change by it).
        reported = (
            body.version,
            stored[1] or body.platform,
            body.capacity,
            encode(readiness),
            encode(sorted(set(body.capabilities))),
        )
        # The beat's state is one upsert into runner_states (the runner's contact, the restart under way, its checkout and,
        # when the report changed, the report). Identity fields are filled only when still unknown.
        state = {"last_seen_at": now, "awake_since": awake_since, "readiness_at": now}
        # A restart under way is kept until the heartbeat that no longer carries it: the restarted runner's first. A time
        # ahead of the server's clock reads as now.
        if body.restart:
            since = H.parse_ts(body.restart.since)
            since = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ") if since and since.tzinfo else now
            state["restart_since"] = restart_since if restart_since is not None else min(since, now)
        else:
            state["restart_since"] = None
        if body.checkout:
            # How long it has been behind is the server's to remember: a runner checks every ten minutes.
            checkout = body.checkout.model_dump()
            before = H._json(checkout_before, {}) or {}
            if checkout["behind"]:
                checkout["behind_since"] = before.get("behind_since") if before.get("behind") else now
            state["checkout"] = encode(checkout)
        elif body.release:
            # A runner that reports its release and no checkout follows the server's release now, not main: an old
            # "behind main" note is stale (backend/runner_versions.py).
            state["checkout"] = None
        if reported != stored:
            state.update(version=body.version, capacity=body.capacity, readiness=reported[3], capabilities=reported[4])
        runner_states.save(c, who.runner_id, **state)
        record(c, who.runner_id, body.profiles, body.readiness)
        if encode(readiness.get("runtimes") or {}) != encode(readiness_document(stored[3]).get("runtimes") or {}):
            model_subscriptions.remember_turn_usage(c, who.runner_id, readiness.get("runtimes") or {})
        from . import cloud_machines

        cloud_machines.checked_in(c, who.runner_id)
        if reported != stored:
            if not stored[1] and body.platform:
                c.execute(
                    "UPDATE runners SET platform=? WHERE id=? AND coalesce(platform,'')=''",
                    (body.platform, who.runner_id),
                )
            # A login it now reports signed in ends the reconnect cards that waited on it (backend/reconnects.py).
            reconnects.login_report(c, who.runner_id, readiness)
        if not offered_before and screen.CAPABILITY in body.capabilities:
            screen.first_offer(c, who.runner_id)
        from . import bot_tools

        bot_tools.reconcile(c, {bot: row.get('tools') for bot, row in readiness.get('bots', {}).items()})
        if self.readiness_reported:
            self.readiness_reported(c, who.runner_id, readiness)
        if body.release:
            runner_versions.record(c, who.runner_id, body)
        else:
            runner_versions.forget_entry(c, who.runner_id)
            runner_versions.remember_kind(c, who.runner_id, body.kind)
        if body.mail_agent_instructions:
            from .views import roster

            people = roster(c)
            for bot, content in body.mail_agent_instructions.items():
                if not P.inbox_person(bot, people) or len(content) > 100_000:
                    continue
                assigned = c.execute(
                    "SELECT 1 FROM assignments WHERE bot=? AND runner_id=?", (bot, who.runner_id)
                ).fetchone()
                if assigned:
                    c.execute(
                        "INSERT INTO mail_agent_instructions(bot,content,runner_id,updated_at) "
                        "VALUES(?,?,?,?) ON CONFLICT(bot) DO UPDATE SET "
                        "content=excluded.content,runner_id=excluded.runner_id,"
                        "updated_at=excluded.updated_at WHERE "
                        "mail_agent_instructions.content<>excluded.content OR "
                        "mail_agent_instructions.runner_id<>excluded.runner_id",
                        (bot, content, who.runner_id, now),
                    )
        for bot, content in body.agent_instructions.items():
            if len(content) > 100_000:
                continue
            assigned = c.execute(
                "SELECT 1 FROM assignments WHERE bot=? AND runner_id=?", (bot, who.runner_id)
            ).fetchone()
            if assigned:
                c.execute(
                    "INSERT INTO bot_agent_instructions(bot,content,runner_id,updated_at) "
                    "VALUES(?,?,?,?) ON CONFLICT(bot) DO UPDATE SET "
                    "content=excluded.content,runner_id=excluded.runner_id,"
                    "updated_at=excluded.updated_at WHERE "
                    "bot_agent_instructions.content<>excluded.content OR "
                    "bot_agent_instructions.runner_id<>excluded.runner_id",
                    (bot, content, who.runner_id, now),
                )
        from . import worktrees

        worktree_actions = worktrees.heartbeat(
            c,
            who,
            body.worktrees,
            readiness.get('worktrees', False),
            self.store.settings.github_owner,
            live_tasks=live_tasks,
        )
        # A worktree whose task neither this computer nor its owning bot here can read is left out and counted, so one
        # such task cannot fail the whole readiness report (task_privacy.require_payload refuses the response).
        sendable = privacy.readable_worktree_actions(c, who, worktree_actions)
        skipped = len(worktree_actions) - len(sendable)
        # A Restart a person pressed goes to the runner once; it restarts when no turn is running.
        restart = c.execute(
            "SELECT restart_requested_at,performance,turns_at_once FROM runners WHERE id=?", (who.runner_id,)
        ).fetchone()
        if restart and restart["restart_requested_at"]:
            c.execute("UPDATE runners SET restart_requested_at=NULL WHERE id=?", (who.runner_id,))
        # The assignments are read after the commit (computers_routes.py heartbeat route), off the write lock.
        return {
            "server_time": H.now(),
            "start_places": True,
            "runtime_credential_source": True,
            "subscription_accounts": True,
            "subscription_usage_sources": True,
            **({"subscription_usage_attempts": True} if plan_exits.enabled(c) else {}),
            **(
                {"model_exit": True}
                if plan_exits.MODEL_CAPABILITY in body.capabilities and plan_exits.supervised(c, who.runner_id)
                else {}
            ),
            "worktree_record_stamp": True,
            "worktree_actions": sendable,
            # Whether the runner samples its performance (backend/performance.py).
            "performance": bool(restart) and restart["performance"] != "off",
            # Whether this computer's owner shares its internet with bots: the runner holds its exit link open
            # (backend/browser_exit.py).
            "browser_exit": browser_exit.sharing(c, who.runner_id),
            # The bots here with an exit set: the runner stops the proxies of the rest.
            "browser_exit_bots": browser_exit.bots_on(c, who.runner_id),
            # The owner's "Turns at once" (null: automatic, the computer's own capacity).
            "turns_at_once": restart["turns_at_once"] if restart else None,
            **({"worktree_actions_skipped": skipped} if skipped else {}),
            **({"restart": True} if restart and restart["restart_requested_at"] else {}),
        }

    def assigned(self, c, who):
        runner = self.runner(c, who)
        # The environment owner hosts any bot; every other operator hosts only their own.
        owner = self.auth.owner_id(c)
        rows = c.execute(
            f"SELECT a.*,b.state,b.slug,{BS.CONFIG} AS config,bc.owner_id,bc.onboarding_state,"
            "g.bot IS NOT NULL AS burst_guest FROM assignments a "
            f"JOIN bots b ON b.id=a.bot JOIN bot_config bc ON bc.bot=a.bot {BS.JOIN} "
            "LEFT JOIN burst_guests g ON g.bot=a.bot AND g.runner_id=a.runner_id "
            "WHERE a.runner_id=? ORDER BY a.bot",
            (who.runner_id,),
        ).fetchall()
        result = []
        from .views import roster

        people = roster(c)
        # The runner gets a concrete runtime and model; a bot that names none runs on the
        # company default, so changing the default moves it without editing the bot.
        company = providers.load(c, self.store.settings)
        from .shared_bots import _json, follow, source_of

        # Every hosted bot's configuration and its original's, read once (shared_bots.follow, bot_repository).
        configs = {}
        payers = agent_subscriptions.read(c, [row["bot"] for row in rows])

        def load(slugs):
            for part in H.chunks(slugs):
                configs.update(
                    (r["bot"], r)
                    for r in c.execute(
                        f"SELECT bot,{BS.CONFIG} AS config,repo,created_by FROM bot_config bc {BS.JOIN} WHERE bot IN (%s)"
                        % ",".join("?" * len(part)),
                        part,
                    )
                )

        load([row["bot"] for row in rows])
        load(sorted({source_of(_json(r["config"])) for r in configs.values()} - {""} - set(configs)))
        app, creators = (_github_app(c),), {}
        from .repositories import Homes

        homes = Homes(c)
        for row in rows:
            takes = runner['accepts_member_bots'] and self.auth.member_bot(
                c, row['bot'], configs.get(row['bot']), creators
            )
            if row['owner_id'] != runner['owner_id'] and runner['owner_id'] != owner and not takes:
                continue
            stored = json.loads(row['config'])
            # A runner accepts a checkout whose bot.yaml names the bot's id, its config's name or its named folder
            # (runner-rs readiness.rs configuration_valid). A bot seeded from the catalog stores no name, or its id as
            # its name (a fresh v0.6.200 install stores name botops), and its template's bot.yaml names its slug
            # (agent-ops, while its id stays botops): send the slug as the name, so its fresh checkout is ready on every
            # runner already out there. A bot.yaml naming the id still matches, as the runner also accepts the id.
            original = stored
            stored = assignment_name(stored, row["bot"], row["slug"])
            config = runner_versions.wire_template(
                providers.fill(company, follow(c, row['bot'], dict(stored), configs.get))
            )
            # Runner wire (backend/runner_wire.py): the stored text under its old name, beside the decoded `config`, with
            # the same template name.
            wired = runner_wire.assignment(row)
            sent = runner_versions.wire_template(stored)
            if stored is not original or sent is not stored:
                wired["config_json"] = json.dumps(sent)
            assignment = dict(row)
            burst_guest = assignment.pop("burst_guest")
            result.append(
                {
                    **assignment,
                    **wired,
                    **({"burst_guest": True} if burst_guest else {}),
                    'computer_label': runner['label'],
                    'computer_logins_v1': True,
                    'config': config,
                    'repository': runner_repository(c, self.store.settings, row['bot'], configs.get, app, homes),
                    'mail_agent': bool(P.inbox_person(row['bot'], people)),
                    # The runtimes its own or its team's subscription signs in: no sign-in needed here for them.
                    **(
                        model_subscriptions.assignment_fields(c, runner, config, bot=row["bot"], inputs=payers)
                        if row["bot"] != relationship_runs.BOT
                        else {}
                    ),
                }
            )
        return result

    def assign(self, c, who, bot, body):
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        from .shared_bots import check_runner

        check_runner(c, bot, body.runner_id)
        if not (self.auth.operator(c, who, bot) or self.auth.bot_manager(c, who, bot)):
            raise Problem("forbidden", "You do not manage this bot's machines", 403)
        from .agents import external_harness

        if external_harness(c, bot):
            raise Problem(
                "harness",
                "This bot is run by an external agent; it has no computer to "
                "assign. Give it an agent credential in Settings instead",
                422,
            )
        runner = c.execute(
            "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (body.runner_id,)
        ).fetchone()
        if not runner:
            raise Problem("not_found", "Computer is not registered", 404)
        operator = c.execute("SELECT owner_id FROM bot_config WHERE bot=?", (bot,)).fetchone()[0]
        member_bot = self.auth.member_bot(c, bot)
        if (
            member_bot
            and not runner["accepts_member_bots"]
            and runner["owner_id"] != operator
            and not self.auth.bot_admin(who)
        ):
            # A member's bot goes on its own operator's computer, or on one an admin has opened to members' bots:
            # never on another member's.
            raise Problem(
                "computer_closed",
                "That computer does not take bots members create. Ask an admin to place "
                "this bot, or to let the computer accept members' bots (Settings > Computers)",
                409,
            )
        # A computer hosts its operator's bots and the owner's; a member's bot may also go on a computer an
        # admin has opened to members' bots, and an admin may put a member's bot on any computer.
        if runner["owner_id"] not in (operator, self.auth.owner_id(c)) and not (
            member_bot and (runner["accepts_member_bots"] or self.auth.bot_admin(who))
        ):
            raise Problem("forbidden", "This machine's operator is not authorized to host this bot", 403)
        from . import cloud_machines

        cloud_machines.check_host(c, bot, body.runner_id)
        old = c.execute("SELECT * FROM assignments WHERE bot=?", (bot,)).fetchone()
        generation = old["generation"] if old else 0
        if body.expected_generation != generation:
            raise Problem("version_conflict", "Assignment changed; refresh before transferring", 409)
        if old and c.execute("SELECT 1 FROM burst_guests WHERE bot=?", (bot,)).fetchone():
            raise Problem("busy", "This bot's Burst turn is waiting to return to Base", 409)
        active = c.execute(
            "SELECT * FROM attempts WHERE bot_id=? AND state IN ('leased','running') AND lease_until>?", (bot, H.now())
        ).fetchone()
        if active:
            raise Problem("busy", "Drain the current run or wait for its lease to expire before transfer", 409)
        if not old or old["runner_id"] != body.runner_id:
            from .views import roster

            inbox_isolation.check(c, bot, body.runner_id, roster(c))
            from . import browser_commands

            browser_commands.check_placement(c, bot, body.runner_id)  # the browser host takes no other bots
            if clash := H.folder_clash(c, bot, body.runner_id):
                # Two bots in one folder would run in, and commit to, the same checkout.
                raise Problem(
                    "folder_taken",
                    f"{clash} already works in this bot's folder on that computer; place it on another computer",
                    409,
                )
            if old and (blocked := stranded(c, self.store.settings, bot, old["runner_id"], body.runner_id)):
                raise Problem("repository_unpublished", blocked, 409)
        self.expire(c)
        assigned = c.execute(
            "INSERT INTO assignments VALUES(?,?,?,?,?) ON CONFLICT(bot) DO UPDATE SET "
            "runner_id=excluded.runner_id,generation=assignments.generation+1,updated_at=excluded.updated_at,"
            "updated_by=excluded.updated_by RETURNING *",
            (bot, body.runner_id, generation + 1, H.now(), who.actor),
        ).fetchone()
        if not old or old["runner_id"] != body.runner_id:
            if old:
                c.execute("DELETE FROM burst_guests WHERE bot=? AND runner_id=?", (bot, old["runner_id"]))
            task_reads.status_moved(c, [bot])  # a computer now: its tasks are no longer Paused for want of one
            from .model_login import hold_removals

            hold_removals(c, self.store.settings, {bot})
            # Another computer is another login: the limit the bot showed was the old one's.
            lift_after_connection_change(c, self.store.settings, who.actor, bot)
        pinned = getattr(body, "pinned", None)
        if pinned is True:
            c.execute("INSERT OR IGNORE INTO assignment_pins(bot) VALUES(?)", (bot,))
        elif pinned is False:
            c.execute("DELETE FROM assignment_pins WHERE bot=?", (bot,))
        H.event(c, who.actor, "bot.assigned", bot, {"runner": body.runner_id, "generation": assigned["generation"]})
        from . import built_on

        built_on.forget(c, bot)  # placed: its computer reports the checkout from now on
        if old and old["runner_id"] != body.runner_id:
            forget_report(c, old["runner_id"], bot)
        cloud_machines.placed(c, bot, body.runner_id, who.actor)
        return dict(assigned)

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

    def expire(self, c, *, attempt_ids=None, limit=None, lost_runner=None):
        now = H.now()
        overdue = set(start_places.overdue(c)) if not lost_runner else set()
        # The existing indexed event is committed atomically with its extension, so rollback
        # cannot consume grace and a later contact cohort cannot extend the same attempt twice.
        from .run_diagnostics import CAP_EVENT

        rows = c.execute(
            "SELECT a.*,EXISTS(SELECT 1 FROM events e WHERE e.target=a.id "
            "AND e.action='attempt.lease-grace') AS already_graced,"
            "EXISTS(SELECT 1 FROM events e WHERE e.target=a.id AND e.action=?) AS capped "
            "FROM attempts a WHERE state IN ('leased','running') AND "
            + (
                "runner_id=?"
                if lost_runner
                else "(lease_until<=?" + (" OR id IN (" + ",".join("?" * len(overdue)) + ")" if overdue else "") + ")"
            )
            + (" AND id IN (" + ','.join('?' * len(attempt_ids)) + ")" if attempt_ids else "")
            + " ORDER BY lease_until,id"
            + (" LIMIT ?" if limit is not None else ""),
            (CAP_EVENT, lost_runner or now, *overdue, *(attempt_ids or ()), *((limit,) if limit is not None else ())),
        ).fetchall()
        # Contact alone does not enroll future work in a grace cohort: expiration must
        # first observe overdue leases, as it did before maintenance was chunked.
        graces = self.stall_recovery(now) if not lost_runner and any(row["id"] not in overdue for row in rows) else ()
        for row in rows:
            with isolated(c, "expire", row["id"]):
                # Its runner's call arrived and waits for the lock: the lease lapsed on our side, not the runner's.
                # A run the server capped is not extended by a call in flight or by stall grace (run_diagnostics.cap).
                heard = None if lost_runner or row["id"] in overdue or row["capped"] else self.still_calling(row, now)
                if heard:
                    until = H.shift(heard, seconds=self.store.settings.lease_seconds)
                    c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (until, row["id"]))
                    H.event(
                        c,
                        H.TICO_ACTOR,
                        "attempt.lease-held",
                        row["id"],
                        {"bot": row["bot_id"], "lapsed": row["lease_until"], "heard_at": heard, "lease_until": until},
                    )
                    continue
                grace = next((g for g in graces if row["lease_until"] <= g[1]), None)
                if grace and not row["already_graced"] and row["id"] not in overdue and not row["capped"]:
                    served_at, _, until = grace
                    c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (until, row["id"]))
                    H.event(
                        c,
                        H.TICO_ACTOR,
                        "attempt.lease-grace",
                        row["id"],
                        {
                            "bot": row["bot_id"],
                            "lapsed": row["lease_until"],
                            "lease_until": until,
                            "served_at": served_at,
                        },
                    )
                    continue
                # A start that reported a tool call or a push did run something: like a running turn, it may have
                # pushed, sent or paid, so it is held for a check (auto_reconcile), never put back in line blindly.
                acted = (
                    row["state"] == "leased"
                    and c.execute(
                        "SELECT 1 FROM attempt_events WHERE attempt_id=? AND kind='tool' UNION ALL "
                        "SELECT 1 FROM attempts WHERE id=? AND writes>0 LIMIT 1",
                        (row["id"], row["id"]),
                    ).fetchone()
                )
                retry_state = state = "queued" if row["state"] == "leased" and not acted else "uncertain"
                jobs = c.execute(
                    "SELECT j.id,j.message_id,t.status AS task_status FROM jobs j "
                    "JOIN messages m ON m.id=j.message_id JOIN conversations cv ON cv.id=m.conversation_id "
                    f"LEFT JOIN tasks t ON t.id={H.MESSAGE_TASK_SQL} "
                    "WHERE j.attempt_id=? AND j.state IN ('leased','running','input')",
                    (row["id"],),
                ).fetchall()
                # A lost lease may retry open work, but cannot undo Stop or resurrect a finished task.
                # Inputs folded into a running turn have their own jobs: Stop applies only to its original request.
                # A quarantine's Stop is not the person's choice to drop the request: the run goes back in the queue to run
                # when the quarantine lifts, as it does when the runner hears that Stop (Dev 573), unless a consumed
                # approval, a fallback's unknown work or a named outside action holds it for review (`requeues`).
                benched = (
                    None
                    if row["stop_requested_at"] and CH.calls().closed_attempt(c, row["id"])
                    else quarantine_stops.stopped_by(c, row)
                )
                held_back = bool(benched) and not quarantine_stops.requeues(c, row)
                if benched:
                    retry_state = state = "uncertain" if held_back else "queued"
                canceled = {
                    job["id"]
                    for job in jobs
                    if (row["stop_requested_at"] and job["id"] == row["job_id"] and not benched)
                    or job["task_status"] in ("done", "closed")
                }
                if row["job_id"] in canceled:
                    state = "canceled"
                voice_restart = (
                    row["state"] == "running"
                    and state == "uncertain"
                    and not row["stop_requested_at"]
                    and not row["capped"]
                    and CH.calls().recover(c, row)
                )
                if voice_restart:
                    state = retry_state = "queued"
                if row["state"] == "leased" and reported_planned_drain(c, row["id"]):
                    planned = planned_yield_available(c, row)
                    c.execute(
                        "UPDATE attempts SET result=json_set(coalesce(result,'{}'),'$.planned_hand_back',?) WHERE id=?",
                        (int(planned), row["id"]),
                    )
                c.execute("UPDATE attempts SET state='expired',finished_at=? WHERE id=?", (H.now(), row["id"]))
                task_reads.run_moved(c, row["id"])
                from .performance import stamp_attempt

                stamp_attempt(c, row["id"], row["runner_id"], "end")
                gateway_connection.forget(c, row["id"])
                agent_ops = False
                lapsed = row["state"] == "leased" and state == "queued" and not benched
                # Pausing the bot ends its leases itself (bot_settings_routes): Tico took the run, not the computer.
                paused = c.execute("SELECT 1 FROM bots WHERE id=? AND state='paused'", (row["bot_id"],)).fetchone()
                silent = lapsed and not lost_runner and not paused and computer_missed(c, row["id"])
                if silent:
                    # Never started and never handed back, and not cut by Tico itself: say so on the run (Runs,
                    # run_diagnostics.reason) and in the log.
                    c.execute("UPDATE attempts SET final_text=? WHERE id=?", (LAPSED + ".", row["id"]))
                    logging.getLogger("tico.execution").warning(
                        "run %s of %s never started on runner %s (%s)",
                        row["id"],
                        row["bot_id"],
                        row["runner_id"],
                        UNSTARTED_CATEGORIES[LAPSED],
                    )
                if lapsed and not lost_runner:
                    tries = failed_starts(c, row["job_id"])
                    # SAME silent lapses in a row are as stuck as SAME hand-backs for one reason (RD.stuck).
                    lapses = RD.lapsed_in_a_row(c, row["job_id"]) if silent else 0
                    if tries >= PRE_START_TRIES or lapses >= RD.SAME:
                        computer = c.execute("SELECT label FROM runners WHERE id=?", (row["runner_id"],)).fetchone()
                        label = (computer["label"] if computer else None) or "its Computer"
                        bot = H.bot(c, row["bot_id"])
                        name = (
                            self.store.settings.assistant_name
                            if row["bot_id"] == self.store.settings.assistant_bot
                            else (bot["display_name"] if bot else None)
                        ) or row["bot_id"]
                        version = c.execute(
                            "SELECT release FROM runner_versions WHERE runner_id=?", (row["runner_id"],)
                        ).fetchone()
                        remedy = (
                            "update its Tico"
                            if version and runner_versions.incompatible(version["release"])
                            else "check that Computer"
                        )
                        reason = f"Your {name} couldn't start on {label}; {remedy}"
                        # SAME silent lapses in a row are named as silence; a spent day's budget only as missed starts.
                        silence = lapses >= RD.SAME
                        why = RD.LAPSED_WHY if silence else RD.MISSED_WHY
                        if silence:
                            reason = f"Your {name} couldn't start on {label}: {why}; {remedy}"
                        # Its last tries never started: no wait clears that, and the next wake would loop again.
                        # Agent Ops gets it and the task waits on it, as for hand-backs (bot_stops.cant_start).
                        agent_ops = bool(bot_stops.cant_start(c, row, why, label, lapses=lapses if silence else tries))
                        if agent_ops:
                            reason = f"Your {name} couldn't start on {label}: {why}. {RD.AGENT_OPS_HAS_IT}"
                        state = "failed"
                        c.execute("UPDATE attempts SET state='failed',final_text=? WHERE id=?", (reason, row["id"]))
                        job = c.execute(
                            "SELECT message_id FROM jobs WHERE id=? AND attempt_id=? AND state='leased'",
                            (row["job_id"], row["id"]),
                        ).fetchone()
                        if job:
                            msg = H.message(c, job["message_id"])
                            if H.is_human(msg["sender_id"]):
                                H.say(
                                    c,
                                    "bot:" + row["bot_id"] if bot else H.TICO_ACTOR,
                                    msg["sender_id"],
                                    reason,
                                    kind="notice",
                                    conversation_id=msg["conversation_id"],
                                    in_reply_to=msg["id"],
                                    refs={"turn_id": row["id"]},
                                )
                for job in jobs:
                    job_state = "canceled" if job["id"] in canceled else retry_state if state == "canceled" else state
                    c.execute("UPDATE jobs SET state=? WHERE id=?", (job_state, job["id"]))
                    if silent and job_state == "queued":
                        wait_unstarted(c, job["id"], row["bot_id"], row["id"])
                    if benched and job_state == "queued":
                        quarantine_stops.requeue(c, {"id": row["id"], "job_id": job["id"]}, H.now()[11:16])
                H.turn_finish(
                    c,
                    H.TICO_ACTOR,
                    row["id"],
                    exit_code="failed" if state == "failed" else "interrupted",
                    summary=reason if state == "failed" else "Runner lease expired",
                    usage_reason="no_result",
                )
                facts = (
                    retry_facts(
                        c,
                        {
                            **dict(next((j for j in jobs if j['id'] == row['job_id']), jobs[0])),
                            'bot_id': row['bot_id'],
                            'attempt_id': row['id'],
                            'created_at': row['created_at'],
                        },
                        row['started_at'],
                        H.now(),
                    )
                    if state == 'uncertain' and jobs and not row["stop_requested_at"]
                    else None
                )
                if row["stop_requested_at"]:
                    job = c.execute(
                        "SELECT m.conversation_id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.id=?",
                        (row["job_id"],),
                    ).fetchone()
                    if job:
                        self.stopped(c, row, job["conversation_id"], held=held_back)
                elif state == "canceled":
                    settle_status(c, row["bot_id"], "idle", "", claimed=row["created_at"])
                elif voice_restart:
                    settle_status(
                        c, row["bot_id"], "idle", "Resuming the call after a lost lease", claimed=row["created_at"]
                    )
                elif row["state"] == "leased" and state == "queued":
                    settle_status(
                        c,
                        row["bot_id"],
                        "idle",
                        "Last run didn't start; it is back in the queue",
                        claimed=row["created_at"],
                        stop=row["id"],
                    )
                elif facts and facts['safe']:
                    settle_status(
                        c,
                        row['bot_id'],
                        'idle',
                        'Resuming after a lost lease; waiting for its computer',
                        claimed=row['created_at'],
                        stop=row['id'],
                    )
                elif H.bot(c, row["bot_id"]):
                    settle_status(
                        c,
                        row["bot_id"],
                        "idle" if agent_ops else "crashed",
                        reason if state == "failed" else "One run stopped; saved for later",
                        claimed=row["created_at"],
                        stop=row["id"],
                    )
                    if facts and not compute_pool.borrowed(row):
                        self.tell_held(c, row, facts)
                H.event(
                    c,
                    H.TICO_ACTOR,
                    "attempt.expired",
                    row["id"],
                    {"job_state": state, **({"cause": UNSTARTED_CATEGORIES[LAPSED]} if silent else {})},
                )

    def tell_held(self, c, row, facts):
        """One notice to the person whose message a lapsed run was answering, when the run is held for review rather
        than put back in line: without it they see the reply stop partway and then nothing for hours. The time is
        UTC (Tico keeps no general per-person time zone) and a latest time, since a reviewer may act sooner. Only a first
        start, which the sweep resumes on its own within HELD_REVIEW_HOURS when nobody reviews it sooner, and never a
        run Tico's own update cut, which resumes on the next sweep."""
        if facts['starts'] > 1 or facts['update'] or facts['timeout']:
            return
        job = c.execute(
            "SELECT message_id FROM jobs WHERE id=? AND attempt_id=?", (row["job_id"], row["id"])
        ).fetchone()
        msg = H.message(c, job["message_id"]) if job else None
        if not msg or run_triggers.of_message(msg)[0] != "person_message":
            return
        bot = H.bot(c, row["bot_id"])
        name = (
            self.store.settings.assistant_name
            if row["bot_id"] == self.store.settings.assistant_bot
            else (bot["display_name"] if bot else None)
        ) or row["bot_id"]
        by = H.shift(H.now(), hours=HELD_REVIEW_HOURS)[11:16]
        # A refused notice (the chat closed, a rule) must not undo the expiry itself, which would retry every tick.
        # It names no in_reply_to: a bot message in reply to the request reads as its answer, and the late result or
        # the resumed turn's real answer would then not be posted.
        c.execute("SAVEPOINT held_notice")
        try:
            H.say(
                c,
                "bot:" + row["bot_id"],
                msg["sender_id"],
                f"Your {name} stopped: its computer dropped mid-reply. It will check what it did and pick this up "
                f"again by {by} UTC at the latest.",
                kind="notice",
                conversation_id=msg["conversation_id"],
                refs={"turn_id": row["id"]},
            )
        except (H.Refused, Problem):
            c.execute("ROLLBACK TO held_notice")
        c.execute("RELEASE held_notice")

    def settle_unstarted(self, c, row, summary, event="attempt.expired", *, excused=False):
        """A run its computer took and never started, its attempt already `expired`: its lease lapsed, or its
        computer handed it back (hand_back). Nothing ran, so nothing is held for review and the bot is not crashed:
        the job waits in the queue again and the bot's status line says so softly (last_stop). After PRE_START_TRIES
        such runs within PRE_START_WINDOW_HOURS the job fails instead, with a reason that names the computer, told
        to the person who asked. Hub cuts and planned pauses do not count; the window survives server restarts.
        A computer that hands the job back RD.SAME times in a row for the same reason fails it at once, and
        Agent Ops gets it (bot_stops.cant_start): no wait clears that. A job that goes back in the queue waits first
        (wait_unstarted)."""
        state, reason, agent_ops = "queued", "", False
        tries = failed_starts(c, row["job_id"])
        bot = H.bot(c, row["bot_id"])
        stuck = RD.stuck(c, row) if event == "attempt.returned" else ""
        if not excused and (tries >= PRE_START_TRIES or stuck):
            computer = c.execute("SELECT label FROM runners WHERE id=?", (row["runner_id"],)).fetchone()
            label = (computer["label"] if computer else None) or "its Computer"
            name = (
                self.store.settings.assistant_name
                if row["bot_id"] == self.store.settings.assistant_bot
                else (bot["display_name"] if bot else None)
            ) or row["bot_id"]
            version = c.execute("SELECT release FROM runner_versions WHERE runner_id=?", (row["runner_id"],)).fetchone()
            remedy = (
                "update its Tico"
                if version and runner_versions.incompatible(version["release"])
                else "check that Computer"
            )
            reason = f"Your {name} couldn't start on {label}; {remedy}"
            agent_ops = bool(stuck) and bool(bot_stops.cant_start(c, row, stuck, label))
            if agent_ops:
                reason = f"Your {name} couldn't start on {label}: {stuck}. {RD.AGENT_OPS_HAS_IT}"
            state = "failed"
            c.execute("UPDATE attempts SET state='failed',final_text=? WHERE id=?", (reason, row["id"]))
            job = c.execute(
                "SELECT message_id FROM jobs WHERE id=? AND attempt_id=? AND state='leased'", (row["job_id"], row["id"])
            ).fetchone()
            if job:
                msg = H.message(c, job["message_id"])
                if H.is_human(msg["sender_id"]):
                    H.say(
                        c,
                        "bot:" + row["bot_id"] if bot else H.TICO_ACTOR,
                        msg["sender_id"],
                        reason,
                        kind="notice",
                        conversation_id=msg["conversation_id"],
                        in_reply_to=msg["id"],
                        refs={"turn_id": row["id"]},
                    )
        requeued = c.execute(
            "UPDATE jobs SET state=? WHERE attempt_id=? AND state IN ('leased','running','input') RETURNING id",
            (state, row["id"]),
        ).fetchall()
        for job in requeued if state == "queued" and not excused else ():
            wait_unstarted(c, job["id"], row["bot_id"], row["id"])
        H.turn_finish(
            c,
            H.TICO_ACTOR,
            row["id"],
            exit_code="failed" if state == "failed" else "interrupted",
            summary=reason if state == "failed" else summary,
        )
        if bot:
            settle_status(
                c,
                row["bot_id"],
                "crashed" if state == "failed" and not agent_ops else "idle",
                reason if state == "failed" else "Last run didn't start; it is back in the queue",
                claimed=row["created_at"],
                stop=row["id"],
            )
        detail = {"bot": row["bot_id"], "job_id": row["job_id"], "job_state": state}
        if event == "attempt.returned":
            detail["cause"] = UNSTARTED_CATEGORIES[HANDED_BACK]
        H.event(c, H.TICO_ACTOR, event, row["id"], detail)
        compute_pool.settle(c, row)
        return state

    def return_payer_claim(self, c, runner_id, aid):
        row = c.execute(
            "SELECT * FROM attempts WHERE id=? AND runner_id=? AND state='leased' AND stop_requested_at IS NULL",
            (aid, runner_id),
        ).fetchone()
        if row:
            self.hand_back(c, row, SimpleNamespace(undelivered=[], outcome="interrupted"), payer=True)

    def hand_back(self, c, row, body, *, planned=False, payer=False, burst_return=False):
        """A run its computer gave up on before starting it (it could not set the run up or reach Tico, or a person
        stopped it first) comes back now, not 90 seconds later when its lease lapses: on Oct 22 Agent Ops's runner lost
        Tico for half a minute before a start, its report was refused as not started, and the lapse showed Agent Ops as
        crashed though nothing had run."""
        self.release_undelivered(c, row["id"], body.undelivered)
        now = H.now()
        c.execute(
            "UPDATE attempts SET state='expired',finished_at=?,lease_until=?,final_text=?,"
            "result=CASE WHEN ? THEN json_set(coalesce(result,'{}'),'$.planned_hand_back',?) ELSE result END "
            "WHERE id=?",
            (now, now, HANDED_BACK + ".", planned or burst_return, int(burst_return), row["id"]),
        )
        task_reads.run_moved(c, row["id"])
        gateway_connection.forget(c, row["id"])
        if payer:
            c.execute("UPDATE attempts SET result=? WHERE id=?", ('{"yielded":true}', row["id"]))
        state = self.settle_unstarted(
            c,
            row,
            model_subscriptions.PAYER_UNAVAILABLE if payer else HANDED_BACK,
            event="attempt.payer_unavailable" if payer else "attempt.returned",
            excused=payer or burst_return,
        )
        return {
            "attempt_id": row["id"],
            "outcome": body.outcome,
            "job_state": state,
            "message": None,
            **({"burst_complete": True} if compute_pool.borrowed(row) else {}),
        }

    @staticmethod
    def mark_rejected(c, runner_id, runtime, reason, profile=None, bot=""):
        """Record the refusal now; the runner's next heartbeat repeats it and later lifts it. On a bot-keyed runtime with
        no profile (pi, the Gemini CLI) the refused key is `bot`'s own, so only that bot is marked and the runtime's row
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

    def candidate(self, c, who, body, runner, *, job_id=None, people_only=False, failed=None, skip=(), machine=""):
        if compute_pool.burst_key(machine):
            if job_id is None and body.start_places and not people_only and compute_pool.enabled(c):
                return compute_pool.offer(c, self, runner, only=body.bot, skip=skip)
            return None
        return self._candidate(c, body, runner, job_id, people_only, failed, skip, who.runner_id)

    def _candidate(
        self,
        c,
        body,
        runner,
        job_id,
        people_only,
        failed,
        skip,
        assigned_runner,
        *,
        eligible=None,
        accept=None,
        preparing=False,
        prepare_after=None,
    ):
        """The queued job this runner would be given next, or None. Reads only. `people_only`: only a person's own
        message (start_places.from_person), on a computer that holds every other start. `failed`: the claim's
        ClaimFaults, which takes each job whose checks raise and moves on to the next candidate, passes over the bot of
        a bot-wide check that raises, and stops picking once CLAIM_HOLDS jobs are held; without it the error
        propagates. `skip`: the job ids a claim has already dropped, which are passed over."""
        # Taken lanes, each "bot|lane": the server's active attempts and the runner's own busy list.
        busy = set(live_lanes(c))
        mine = {tuple(entry.split("|", 1)) for entry in (body.busy_lanes or ()) if "|" in entry}
        busy |= mine
        # Prefer the bot holding the fewest real places; waiting workers still fence their lanes,
        # but neither occupy a place nor impose a per-bot cap.
        held = turns_here(c, assigned_runner)
        followed = {}
        ready = readiness_document(runner["readiness"])
        if preparing:
            ready = {**ready, "bots": {}}
        # Unconfirmed effects hold the interrupted conversation and task until review. Other
        # tasks and routines for the same bot can continue. A person's unrelated chat also
        # remains claimable so an interrupted routine cannot silence its owner.
        default = usage_limits.company(c)
        from .subscriptions import context
        from .shared_bots import follow

        subscription_context = context(c)
        held_bots = set(body.busy_bots or ())
        # The runner may name its bot by id or slug, as everywhere a bot is named from outside.
        only = (H.resolve_bot(c, body.bot) or {}).get("id", body.bot) if body.bot is not None else None
        bots = []
        # A selected-job recheck must not classify unrelated queued bots while
        # holding the writer. Resolve its current bot, state and hold here.
        # A bot whose only queued runs wait out a claim error is not read either: an idle computer polls while they
        # wait, up to 50 minutes (one holds_open seek per bot's first queued run).
        queued = (
            "a.bot=(SELECT bot_id FROM jobs WHERE id=? AND state='queued' AND held=0)"
            if job_id is not None
            else "EXISTS(SELECT 1 FROM jobs j WHERE j.bot_id=a.bot AND j.state='queued' AND j.held=0 "
            f"AND NOT {CLAIM_WAITING_SQL})"
        )
        assigned = c.execute(
            f"SELECT a.bot,{BS.CONFIG} AS config,{DRAINING_SQL} draining FROM assignments a "
            f"JOIN bots b ON b.id=a.bot JOIN bot_config bc ON bc.bot=a.bot {BS.JOIN} "
            "WHERE a.runner_id=? AND b.state='active' AND (? IS NULL OR a.bot=?) "
            f"AND {queued}",
            (assigned_runner, only, only, job_id if job_id is not None else H.now()),
        ).fetchall()
        if eligible is not None:
            assigned = [row for row in assigned if row["bot"] in eligible]
        # What the per-bot checks read for every one of these bots, in fixed set queries, before the first check
        # (claim_loads). No queued bot, no reads. The recheck of one job (under the write lock) reads only its bot's
        # holds and this computer's grants, not every open hold and every computer's.
        loads = (
            claim_loads.read(
                c,
                self.store.settings,
                {runner["id"]: runner},
                [row["bot"] for row in assigned],
                narrow=job_id is not None,
                job=job_id,
            )
            if assigned
            else None
        )
        if failed is not None and loads is not None:
            # A narrow read for one job keeps what earlier checks in this claim read (company_waiter checks one job of
            # each waiter, with no write between): a failure recorded for an earlier bot is looked up in it.
            failed.open_holds = (
                loads.holds.joined(failed.open_holds) if isinstance(loads.holds, claim_loads.Part) else loads.holds
            )
        now = H.now()
        for row in assigned:
            bot = row["bot"]
            if failed is not None and bot in failed.bots:
                continue  # its check raised earlier in this claim: passed over for the rest of it
            if loads is not None and holds.waiting(loads.holds.get((holds.CLAIM_ERROR, "bot", bot, bot)), now):
                continue  # its check raised and its back-off has not ended: the check does not run yet
            try:
                with shared_check():
                    why, config = claim_refusal(
                        c,
                        self.store.settings,
                        runner,
                        bot,
                        row["config"],
                        row["draining"],
                        ready,
                        held_bots,
                        subscription_context,
                        default,
                        loads=loads,
                        ignore_refusals=("not_ready", "readiness_unknown") if preparing else (),
                    )
                    if why:
                        continue
                    followed_bot = follow(c, bot, config)
            except Exception as exc:
                # A check of one bot (its back-off or budget) that raises is that bot's alone: the claim passes it over.
                if eligible is not None and not storage_error(exc):
                    report("burst", bot, exc)
                    continue
                if failed is None or storage_error(exc) or shared_scope(exc) == "team":
                    raise
                failed.bot(bot, exc)
                continue
            bots.append(bot)
            followed[bot] = followed_bot
        if not bots:
            return None
        marks = ",".join("?" for _ in bots)
        live = live_tasks(c)
        # Readiness, spend and cooldown are checked once per bot, never once per queued job.
        # Keep human chat priority and interrupted-task/conversation fencing in the query.
        candidates = c.execute(
            "SELECT j.*,a.generation,m.refs AS message_refs,cv.task_id AS room_task_id "
            "FROM jobs j JOIN assignments a ON a.bot=j.bot_id "
            "JOIN messages m ON m.id=j.message_id JOIN conversations cv ON cv.id=m.conversation_id "
            f"LEFT JOIN tasks qt ON qt.id={H.MESSAGE_TASK_SQL} "
            # A job its wake preset holds waits for its release (backend/wake_presets.py tick).
            f"WHERE j.state='queued' AND j.held=0 AND j.bot_id IN ({marks}) AND a.runner_id=? "
            f"AND {lifecycle.claim_message_sql()} "
            f"AND {unfenced_sql()} AND {scoped_sql()} AND {relationship_queue_head_sql()} "
            # A turn refused while its full Claude login was being refreshed waits for the new token (claude_login.gap).
            f"AND NOT {claude_login.PARKED_SQL} "
            + ("AND j.id=? " if job_id is not None else "")
            + ("AND " + H.in_person_name_sql() + " " if people_only else "")
            +
            # A redirect first (it replaces a turn just stopped), then a person's chat. Prep yields its age
            # priority while its own call has a pending reply for the same bot.
            "ORDER BY j.redirect DESC,CASE WHEN "
            + H.in_person_name_sql()
            + " THEN 0 ELSE 1 END,"
            f"CASE j.bot_id {' '.join('WHEN ? THEN ?' for _ in bots)} ELSE 0 END,"
            "CASE WHEN j.created_at<? AND NOT EXISTS ("
            "SELECT 1 FROM calls pc JOIN live_meeting_turns pt ON pt.meeting_id=pc.live_meeting_id "
            "WHERE pc.id=json_extract(m.refs,'$.call_prep') AND pt.bot=j.bot_id AND pt.status='pending'"
            ") THEN j.created_at ELSE '~' END,"
            "CASE WHEN m.sender_id='keeper' AND json_extract(m.refs,'$.live_meeting.meeting_id') IS NOT NULL "
            "THEN 0 ELSE 1 END,"
            "(qt.rank IS NULL),qt.rank,j.created_at,j.id",
            (
                *bots,
                assigned_runner,
                *((job_id,) if job_id is not None else ()),
                *(v for bot in bots for v in (bot, held.get(bot, 0))),
                H.shift(H.now(), seconds=-QUEUE_STARVE_S),
            ),
        )
        candidates = candidates.fetchall()
        if prepare_after is not None:
            # Wrap in bot order so several failed checkouts cannot keep each other ahead of a healthy one.
            candidates.sort(key=lambda row: (row["bot_id"] <= prepare_after, row["bot_id"]))
        if loads is not None and len(candidates) > 1:
            from .worktrees import worktree_links

            prime_job_continuations(c, candidates, loads)
            tasks = {
                task_id
                for row in candidates
                if (
                    task_id := work_task_id(
                        {"refs": H._json(row["message_refs"], {})}, {"task_id": row["room_task_id"]}
                    )
                )
            }
            loads.worktree_links.update(worktree_links(c, tasks))
        for i, row in enumerate(candidates):
            if failed is not None and failed.full():
                break  # CLAIM_HOLDS jobs are held by this claim: it picks no more
            if (
                row["id"] in skip
                or (failed is not None and row["bot_id"] in failed.bots)
                or claim_waiting(c, row, loads)
                or card_slot.busy(c, row)  # one run at a time per card slot: the next waits for it
            ):
                continue
            if i % PRIME_QUEUED == 0 and len(candidates) > 1:
                # A backlog the claim passes over (lane held, check model, budget) is checked again on every claim, a
                # few a second per computer: the next jobs' messages, rooms and tasks are read together, not one by one.
                privacy.snapshot(c)
                part = candidates[i : i + PRIME_QUEUED]
                privacy.prime_queued(c, H.prime_messages(c, [job["message_id"] for job in part]).values())
            try:
                why = job_refusal(
                    c,
                    row,
                    followed[row["bot_id"]],
                    ready,
                    busy,
                    live,
                    runner=runner,
                    loads=loads,
                    settings=self.store.settings,
                    preparing=preparing,
                )
                if why is None and (selected := accept(row) if accept else row) is not None:
                    return selected
            except Exception as exc:
                # Storage errors and a team's check fail the claim. A bot's check is not this job's: the claim passes
                # the bot over, and its other runs wait for the check. This job's own error is logged once, and the
                # claim holds the job, so no other claim evaluates it again.
                scope = shared_scope(exc)
                if eligible is not None and not storage_error(exc):
                    report("burst", row["id"], exc)
                    continue
                if failed is None or storage_error(exc) or scope == "team":
                    raise
                if scope:
                    failed.bot(row["bot_id"], exc)
                    continue
                report("claim", row["id"], exc)
                failed.job(row["id"], type(exc).__name__)
        return None

    def pick(self, c, who, body, runner, now, *, people_only=False, failed, passed, machine):
        """The next candidate a claim may hand out, or None. A job whose checks raise is held, and an obsolete notice
        (obsolete_notice) is passed over, as the claim's own selection passes it over. A backfill or a retry after a
        failed start picks this way too, so it never hands out what the selection would drop. At most CLAIM_PICKS
        are passed over, then none, as the selection loop bounds it."""
        for _ in range(CLAIM_PICKS):
            row = self.candidate(
                c, who, body, runner, people_only=people_only, failed=failed, skip=passed, machine=machine
            )
            self.hold_failed(c, failed)
            if row is None or not self.obsolete_notice(c, who, row, now):
                return row
            passed.append(row["id"])
        return None

    @staticmethod
    def held_answer(c, runner_id):
        hold = start_places.computer_hold(c, runner_id)
        if hold:
            return {"attempt": None, "waiting": hold[1]}
        return {"attempt": None}

    @staticmethod
    def claim_runner_status(c, runner_id):
        paused = runner_versions.paused(c, runner_id)
        return (paused, "") if paused else cloud_machines.claim_status(c, runner_id)

    def held_starts(self, c, runner_id):
        """(people_only, answer) for a computer that holds new starts: overloaded, not reporting, memory high, or with turns already waiting
        to start there. A person's own message passes CPU overload and stale reports; only Linux memory holds it;
        with none eligible, `answer` is the claim's answer at once. Capacity still applies to that message."""
        hold = start_places.computer_hold(c, runner_id)
        if hold and (person_hold := start_places.computer_hold(c, runner_id, person=True)):
            return False, {"attempt": None, "waiting": person_hold[1]}
        if not hold and not start_places.ready_waiting(c, runner_id):
            return False, None
        return True, (None if start_places.person_queued(c, runner_id) else self.held_answer(c, runner_id))

    def company_waiter(self, c, who, body, runner, failed=None):
        """Oldest eligible stop-level waiter across computers; unavailable lanes do not block others.
        Another computer's waiter is eligible only while that computer claims: its claimed busy lists are the only
        record of lanes the attempts table does not show, and an empty list from a silent computer is not "free"."""
        from .models import Claim
        from .read_cache import one

        for queued in c.execute(
            f"SELECT w.job_id,a.runner_id,{H.in_person_name_sql()} AS person "
            "FROM org_turn_waits w JOIN jobs j ON j.id=w.job_id JOIN assignments a ON a.bot=j.bot_id "
            "LEFT JOIN messages m ON m.id=j.message_id WHERE j.state='queued' ORDER BY w.created_at,w.job_id"
        ):
            rid = queued['runner_id']
            remote = rid != runner['id']
            # Share RUNNER_SQL with bot_claimable for the snapshot; skip revoked computers in Python.
            found = one(c, RUNNER_SQL, (rid,)) if remote else runner
            target = found if found and not found["revoked_at"] else None
            gate = None if remote else body
            if (
                not target
                or (remote and not claiming(rid, CLAIMED_WAITING_FRESH))
                or not runner_online.is_online(target['last_seen_at'])
                or not self.awake(target['awake_since'], H.now(), target['platform'])
                or runner_versions.paused(c, rid)
                or cloud_machines.held(c, rid)
                or start_places.computer_hold(c, rid, row=target, person=bool(queued['person']))
                or start_places.ready_waiting(c, rid)
                or sum(start_places.live(c, rid).values()) >= start_places.claim_limit(target, gate)
            ):
                continue
            busy_bots, busy_lanes = claimed_busy(rid, CLAIMED_WAITING_FRESH)
            scope = Claim(busy_bots=list(busy_bots), busy_lanes=['|'.join(x) for x in busy_lanes]) if remote else body
            identity = Identity('runner:' + rid, 'runner', runner_id=rid) if remote else who
            if found := self.candidate(c, identity, scope, target, job_id=queued['job_id'], failed=failed):
                return rid, found
        return None

    def empty_claim(self, c, runner, bot):
        """A runner asking for a particular agent can see why that agent is waiting."""
        if bot and agent_subscriptions.picks(c, bot):
            from .shared_bots import follow

            row = c.execute(BS.ONE_SQL, (bot,)).fetchone()
            if row:
                config = follow(c, bot, H._json(row[0], {}) or {})
                for _, payment in waiting_payers(c, self.store.settings, runner, bot, config):
                    return {"attempt": None, "waiting": payment.reason}
        return {"attempt": None}

    def idle_claim(self, c, who, body, key=None, selected=None, failed=None):
        """The answer to a claim that changes nothing, from a read-only connection, or None when
        the claim has something to write or to hand out and must run in the write transaction.

        Runners ask every fraction of a second, so an idle fleet would otherwise take the
        database's one write lock several times a second for nothing. Everything `claim` writes
        before it looks for work is checked here: a lapsed lease to expire, a contact stamp that
        is due, an obsolete notice to suppress. Any of them, or a job to hand out, sends the claim
        on to `claim`, which repeats every check under the lock."""
        # A retry of a claim that took a job is answered from the record of it, not from here.
        if (
            not key
            or c.execute(
                "SELECT 1 FROM idempotency WHERE binding IS NULL AND actor=? "
                "AND operation='/api/v2/jobs/claim' AND key=?",
                (who.actor, key),
            ).fetchone()
        ):
            return None
        answer = self._idle_claim(c, who, body, selected, failed)
        if answer is not None:
            self.record_contact(H.now())
        return answer

    def _idle_claim(self, c, who, body, selected=None, failed=None):
        runner = self.runner(c, who)
        if not runner:
            return None
        note_claim(runner["id"], body)
        now = H.now()
        if self.maintenance_due(c, who):
            return None  # the writer expires lapsed leases and releases due reset holds before selecting work
        awake_since = self.waking(runner, now)
        if (
            awake_since != runner["awake_since"]
            or not runner["last_seen_at"]
            or runner["last_seen_at"] <= H.shift(now, seconds=-CONTACT_EVERY)
        ):
            return None
        if c.execute("SELECT 1 " + obsolete_notices_sql(c) + " LIMIT 1", (who.runner_id, H.TICO_ACTOR, now)).fetchone():
            return None
        company = org_turns.admission(c)
        if org_turns.needs_observation(c, company):
            return None
        if company['at_stop']:
            # Record new jobs as waiters under the writer lock; an unchanged idle fleet stays read-only.
            if c.execute(
                "SELECT 1 FROM jobs j WHERE j.state='queued' AND NOT EXISTS "
                "(SELECT 1 FROM org_turn_waits w WHERE w.job_id=j.id) LIMIT 1"
            ).fetchone():
                return None
            return {'attempt': None, 'waiting': org_turns.REASON}
        if cloud_access.locked(c):
            return {"attempt": None, "paused": cloud_access.LOCKED}
        if c.execute('SELECT 1 FROM org_turn_waits LIMIT 1').fetchone():
            return None
        why, machine = self.claim_runner_status(c, who.runner_id)
        if why:
            return {"attempt": None, "paused": why}
        people_only, held = self.held_starts(c, who.runner_id)
        if held:
            return held
        count = sum(start_places.live(c, who.runner_id).values())
        if count >= start_places.claim_limit(runner, body) or not self.awake(awake_since, now, runner["platform"]):
            return {"attempt": None}
        row = self.candidate(c, who, body, runner, people_only=people_only, failed=failed, machine=machine)
        if failed:
            return None  # a job that raised is held by the claim, under the writer lock, before any answer
        if row is None and people_only:
            return self.held_answer(c, who.runner_id)
        if row is not None and selected is not None:
            selected.append(row)
        return None if row else self.empty_claim(c, runner, body.bot)

    def stamp(self, c, who, runner, now):
        """Record contact: `last_seen_at`, at most every CONTACT_EVERY, and a new waking period after a silence."""
        awake_since = self.waking(runner, now)
        if awake_since != runner["awake_since"]:
            H.event(
                c,
                H.TICO_ACTOR,
                "runner.waking",
                who.runner_id,
                {"last_seen_at": runner["last_seen_at"], "awake_since": awake_since},
            )
        if self.stamp_due(runner, now):
            runner_states.save(c, who.runner_id, last_seen_at=now, awake_since=awake_since)
        return awake_since

    def stamp_due(self, runner, now):
        return (
            self.waking(runner, now) != runner["awake_since"]
            or not runner["last_seen_at"]
            or runner["last_seen_at"] <= H.shift(now, seconds=-CONTACT_EVERY)
        )

    def contact(self, c, who, *, check=False):
        """A runner's open event stream is contact, as a claim or a heartbeat is: its keepalives keep
        `last_seen_at` (Health, waking periods) current while the runner sends little else, and keep
        `served_at` current so a lapsed lease is not mistaken for this server's stall. Problem 403
        for a revoked computer. With `check`, on a read connection: whether a write is due, writing nothing."""
        runner = self.runner(c, who)
        if not runner:
            raise Problem("forbidden", "This computer is no longer registered", 403)
        now = H.now()
        self.record_contact(now)
        if check:
            return self.stamp_due(runner, now)
        self.stamp(c, who, runner, now)

    def maintenance_due(self, c, who):
        """Whether `maintain` has anything to do for this claim: a start place or lease that lapsed. Read-only, so an
        idle poll stays off the lock. A run whose hold's wait has ended needs no write: the claim reads the wait."""
        return bool(
            start_places.overdue(c)
            or c.execute(
                "SELECT 1 FROM attempts WHERE state IN ('leased','running') AND lease_until<=? LIMIT 1", (H.now(),)
            ).fetchone()
        )

    def maintain(self, c):
        """What a claim cleans up before it looks for work: a bounded number of lapsed leases expired, their work back
        in the queue."""
        self.expire(c, limit=CLAIM_MAINTENANCE)

    def claim(self, c, who, body, selected=None, *, prepared=False, maintained=False, failed=None):
        """`maintained`: the claim route ran `maintain` in its own write before its read snapshot chose `selected`,
        so a job that expiry requeued was there to choose, and this write rechecks only that job.
        `failed`: the read snapshot's ClaimFaults (see candidate): the jobs and bots that raised there. They are held
        first; the claim then chooses under the lock as usual."""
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
        obsolete = c.execute(
            "SELECT j.id,j.bot_id,j.attempt_id,j.message_id,t.id AS task_id "
            + obsolete_notices_sql(c)
            + " ORDER BY j.created_at,j.id LIMIT ?",
            (who.runner_id, H.TICO_ACTOR, now, CLAIM_MAINTENANCE),
        ).fetchall()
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
        if people_only:
            selected, prepared = None, False  # chosen before the hold, perhaps not a person's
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
        if compute_pool.burst_key(machine):
            # Recheck guest eligibility and readiness together under the writer.
            selected, prepared = None, False
        for _ in range(CLAIM_PICKS):
            if prepared:
                row = (
                    self.candidate(c, who, body, runner, job_id=selected["id"], failed=failed)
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
            if row is None and raised:
                # The job checked here was held just now: the next candidate is taken in this same claim.
                row = self.candidate(
                    c, who, body, runner, people_only=people_only, failed=failed, skip=passed, machine=machine
                )
                self.hold_failed(c, failed)
            if row is not None and self.obsolete_notice(c, who, row, now):
                # The obsolete-notice page above cancels CLAIM_MAINTENANCE at a time, and an obsolete notice is never
                # handed out: the claim passes over this one and takes the next.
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
            try:
                answer = self.start_claimed(c, who, body, runner, row)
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
            payer_wait = answer.pop("payer_wait", "")
            burst_wait = answer.pop("burst_wait", False)
            if payer_wait or burst_wait:
                c.execute("ROLLBACK TO claim_start")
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
                # The run is handed out: a retry that starts clears its hold, and its bot's check back-off and Health
                # finding, from what the claim read (no statement when there are none).
                bot = row["bot_id"]
                if hold := failed.open_holds.get((holds.CLAIM_ERROR, "job", row["id"], bot)):
                    bot_stops.clear_job(c, hold, "Its held run started.", how="probe_passed")
                if failed.open_holds.get((holds.CLAIM_ERROR, "bot", bot, bot)):
                    holds.release(c, holds.CLAIM_ERROR, "bot", bot, actor=H.TICO_ACTOR, how="probe_passed")
            return answer

    def start_claimed(self, c, who, body, runner, row):
        """The preparation of the job a claim hands out: its turn, attempt, inputs and hand-out. The claim runs it in a
        savepoint of its own (claim), so an error here rolls back only this job's writes."""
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
            # The engine canceled its wake: the bot has no turn on the task now, or the visit started its 7 runs since
            # it last changed. Under this write lock, so two claims never both take the seventh. The never-stuck check
            # writes a lost wake again for a bot that still has a turn, and hands a task at 7 runs to a person.
            clear_stop_status(c, row)
            H.event(c, H.TICO_ACTOR, "job.suppress", row["id"], {"reason": "no_turn_or_runs"})
            return {"attempt": None, "dropped": True}
        # The bot's budget and back-off: an error in them passes the bot over, and holds no run.
        with shared_check():
            if turn_budgets.enforce(c, self.store.settings, row, msg):
                return {"attempt": None}  # the bot is over its run budget: held now, its queue kept
            if run_failures.probe(c, row["bot_id"], row["id"]):
                return {"attempt": None}  # held for failed runs and its next try is not due, or another took it
        if finance_run_hold(c, row["bot_id"], row["id"]):
            return {"attempt": None}  # a Finance budget at its cutoff refuses the run (usage_limits holds the bot)
        burst = row.get("burst") if isinstance(row, dict) else None
        live_ref = turn_meeting(msg, row["bot_id"])
        if burst and live_ref:
            return {"attempt": None, "burst_wait": True}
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
        task = H.task(c, work_task_id(msg, conv)) if work_task_id(msg, conv) else None
        if task and task["owner_id"] == "bot:" + row["bot_id"] and row["bot_id"] != self.store.settings.assistant_bot:
            # A bot's task filed before task rooms moves to its own room now; this turn's message stays put.
            # The Assistant's stay in the person's own room, where its turns act for that person.
            task = H.give_task_room(c, task)
        from .shared_bots import follow

        followed = follow(c, row["bot_id"], json.loads(c.execute(BS.ONE_SQL, (row["bot_id"],)).fetchone()[0]))
        followed = meeting_model(c, self.store.settings, followed, row["bot_id"], who.runner_id, row["id"], live_ref)
        task_id = task["id"] if task else None
        check = check_models.of(c, task_id, row["bot_id"]) if task_id else None
        followed, model_record = job_model(
            c, self.store.settings, followed, row["bot_id"], who.runner_id, row["id"], task_id, conv["id"], check
        )
        # What really runs this turn: the task's or check's model, or the bot's own after a fallback. A change to
        # the bot's model while the turn is out is told from an effort change by these (ran_another_model).
        handed = providers.bot_choice(c, self.store.settings, followed)
        record = providers.load(c, self.store.settings)
        config = providers.fill(record, followed)
        bot = row["bot_id"]
        paid_tools = agent_subscriptions.picks(c, bot) if bot != relationship_runs.BOT else {}
        source = source_continuation(c, row["id"])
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
        generation = row["generation"] + int(burst is not None)
        token = secrets.token_urlsafe(32)
        until = H.shift(H.now(), seconds=self.store.settings.lease_seconds)
        woke, trigger_source = run_triggers.of_message(msg)
        turn = H.turn_start(
            c,
            H.TICO_ACTOR,
            row["bot_id"],
            trigger="task" if task else msg["kind"],
            message_id=msg["id"],
            # The task may_start admitted the run for (task_wakes.message_task): a carrier's run is the carried
            # message's task's, even in another task's conversation, so it is counted for that task.
            task_id=task_wakes.message_task(c, msg["id"]) or (task["id"] if task else None),
            trigger_kind=woke,
            trigger_source=trigger_source,
            purpose=run_triggers.purpose_of(msg, row["bot_id"], woke),
            rule_id=wake_rule_engine.claimed_rule(
                msg, c.execute("SELECT wake_class FROM jobs WHERE id=?", (row["id"],)).fetchone()
            ),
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
        admitted = {}
        if body.start_places:
            # Decided now, under this write lock: granted a place while the computer holds fewer than its turn limit. A turn
            # past the limit is leased (it counts toward live_limit) and holds no place until one frees.
            admitted = start_places.admit(c, aid, runner, self.store.settings)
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
        org_turns.observe(c, self.store.settings, detailed=False)
        # What woke this turn, the bot's profile and how the release policy let it go, for its run record
        # (backend/wake_presets.py). A job released to fork the bot's latest session names it to a runner that can.
        next_sub_id = payment.subscription["id"] if payment and payment.subscription else ""
        job = c.execute("SELECT wake_class,hold_until,release,released FROM jobs WHERE id=?", (row["id"],)).fetchone()
        fresh_recovery = compute_pool.fresh_recovery(job)
        fork = (
            wake_presets.fork_source(c, row["id"], row["bot_id"], runner["id"])
            if not fresh_recovery and runner_forks(runner)
            else None
        )
        fork_thread = (
            fork["thread_id"]
            if fork
            and fork_source_current(c, row["bot_id"], config, fork, subscription_id=next_sub_id, runtime=handed[0])
            else None
        )
        fresh_session = fresh_recovery or (
            runner_starts_fresh(runner) and wake_presets.fresh_session(job, stale_fork=bool(fork and not fork_thread))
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
        here = runner_readiness.local_sign_ins(readiness_document(runner["readiness"]))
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
        config = without_unknown_fallback(config, readiness_document(runner["readiness"]))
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
        if setup_drafts.status(c, task_id):
            # A setup draft's work runs on a connected plan or API key, never on Gateway credit: the turn as it would be
            # handed out, with no Gateway fallback; one still on the Gateway is not handed out and stays queued.
            config = setup_drafts.no_gateway(config)
            if setup_drafts.on_gateway(config, check):
                return {"attempt": None, "payer_wait": setup_drafts.DRAFT_NEEDS_PLAN}
        if config.get("waiting_for_sign_in") or check and gateway_connection.is_tico(check.get("model")):
            # Moved to the Gateway for this turn, or a check on a Tico model: after a hold on it ends, this is the
            # Gateway's one probe.
            login_holds.take_probe(c, runner["id"], login_holds.GATEWAY, login_holds.GATEWAY_RUNTIME, row["id"])
        config = gateway_admit(c, runner["id"], config, row["id"])
        if burst and not compute_pool.ready(runner, burst, config):
            return {"attempt": None, "burst_wait": True}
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
            history = [msg]
        else:
            history = privacy.page(
                c,
                bot_who,
                conv["id"],
                limit=HISTORY_PAGE * 2,
                since=epoch["updated_at"] if epoch else None,
                session=bot_who.actor,
            )["messages"]
            history = lane_history(c, row["bot_id"], followed, history, conv, lane)[-HISTORY_PAGE:]
        if card_slot.of(row):
            # The bot's own work waiting for its own run (the card's next turn, a comment) is not read in this one.
            waiting = card_slot.pending(c, row["bot_id"], [m["id"] for m in history])
            history = [m for m in history if m["id"] not in waiting]
        conversation = thread_payload(c, conv, msg)
        if conversation and conversation.get("audience_class") == "public":
            from . import threads

            threads.mark_narrower(c, history)
        principal = (
            conv.get("owner_id")
            if conv.get("scope") == "personal"
            else msg["sender_id"]
            if str(msg["sender_id"]).startswith("human:")
            else None
        )
        routine = None
        attached_worktrees = []
        github_repository = None
        root = None
        if task:
            # A task has no description: what was asked is its first message (from whoever wrote it), and a routine's
            # or a setup's working instructions reach its bot through the run, never the chat. A run started by the
            # wake that carries them reads them there; any later run is given them with the task.
            from . import task_wakes

            task = {k: v for k, v in task.items() if k != "body"}
            if asked := H.task_request(c, task["id"]):
                task["request"] = {"from": asked["from"], "text": asked["text"]}
            told = task_wakes.instructions(c, task["id"])
            if told and task_wakes.INSTRUCTIONS_HEAD not in str(msg.get("body") or ""):
                task["instructions"] = told
            # The routine this task came from, so the bot knows its instructions are a standing text and not a
            # person's ask.
            saved = c.execute(
                'SELECT s.id,s.title FROM schedule_occurrences o JOIN schedules s ON s.id=o.schedule_id '
                'WHERE o.task_id=?',
                (task['id'],),
            ).fetchone()
            if saved:
                routine = dict(saved)
                from .routines import _moved

                moved = _moved(c, saved["id"])[1]
                if moved:  # moved to an automation: that is what a change to its text goes to
                    routine["automation"] = moved["id"]

            # Its related tasks the bot may open (kind, direction, title, status); one it may not
            # open is left out without a trace.
            def readable(other):
                try:
                    self.auth.task_row(c, bot_who, other)
                    return True
                except Problem:
                    return False

            from .task_relations import for_prompt

            task = {**task, "relations": for_prompt(c, task["id"], lambda other: bool(other) and readable(other))}
            from .stage_inputs import repository

            # The one repository the task's work is in, for the turn's `gh` (GH_REPO, runner-rs/src/env.rs).
            github_repository = repository(c, task["id"], lambda other: readable(H.task(c, other)))
            from .worktrees import attached, recovery_prompt, worktree_task

            if check:
                task["check"] = {k: check[k] for k in ("runtime", "model", "role")}
            goal = task_goal(c, row["bot_id"], followed, task)
            if goal:
                # Worked as a goal: the runner tells the bot to keep at it until the objective holds.
                task["goal"] = goal
            # The task whose session and worktree this turn continues (H.session_root); the runner keys on it.
            task["session_task_id"] = session_task_id(c, row["bot_id"], followed, task["id"])
            root = H.task(c, task["session_task_id"]) if task["session_task_id"] != task["id"] else None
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
            tree_task = worktree_task(c, row["bot_id"], task["id"], root["id"] if root else None)
            attached_worktrees = attached(c, tree_task, runner["id"], row["bot_id"])
            if recovery_notes := recovery_prompt(c, task if tree_task == task["id"] else root, row["bot_id"]):
                task["worktree_recovery"] = recovery_notes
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
        recovery = c.execute(
            "SELECT * FROM job_recovery WHERE job_id=? AND attempt_id=? AND decision='resume'",
            (row['id'], row['attempt_id']),
        ).fetchone()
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
        # A quota-paused turn that switches to another subscription starts a fresh session on the new plan instead of
        # forcing the exhausted plan's thread across subscriptions.
        cont = continuation_run(c, row["id"]) if not (source and payment is not None) else None
        continue_thread = ""
        failover_fresh = False
        if cont:
            if source:
                continue_thread = source["thread_id"]
            else:
                prev_sub = model_subscriptions.handed(c, cont["id"], cont["handed_runtime"] or handed[0])
                prev_sub_id = prev_sub["subscription_id"] if prev_sub else ""
                if cont["quota_continue"] and prev_sub_id != next_sub_id:
                    failover_fresh = True
                else:
                    continue_thread = cont["thread_id"] or ""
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
        elif failover_fresh:
            msg = {
                **msg,
                "body": msg["body"]
                + "\n\nTico: the previous attempt on another plan hit its usage limit, so this turn starts a fresh "
                "session on a new plan. Check prior work and finish only what remains.",
            }
        # A bot limited to one task (scoped_sql) carries only that task's work: its waiting notes stay where they are
        # for a run after the scope is released.
        scope = claim_scope(c, row["bot_id"])
        making_page = (msg.get("refs") or {}).get("make_page")
        # A check runs on another model for one subtask: the bot's other work waits for its own turns.
        if getattr(body, "next_run", False) and not check and not making_page and row["bot_id"] == "librarian":
            from .docs import refresh_generated_docs

            refresh_generated_docs(c)  # Also covers a Librarian enabled after the upgrade.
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
        # for a person's own Assistant turn, exactly that person's. `mailboxes` is the list older runners read.
        from . import channel_hooks

        # The Assistant's voice session in a call that is its person's alone, or its turn's own job on a runner with no
        # resident voice, is pinned to them first, so the whole claim (mail, Finance, its snapshot) reads as them.
        call_pinned = bool(live_ref and rooms.pin_call_lease(c, aid, row["id"]))
        attempt_row = c.execute("SELECT * FROM attempts WHERE id=?", (aid,)).fetchone()
        acting = self.auth.assistant_principal(c, attempt_row) if attempt_row else None
        if making_page and acting is None:
            raise Problem("forbidden", "The person can no longer run this page request", 403)
        if making_page:
            # Receipts outlive the lease and must retain the person whose rights admitted this request.
            c.execute("UPDATE attempts SET acting_person=? WHERE id=?", (acting.actor, aid))
        mail_levels = {} if relationship else channel_hooks.mail().levels_for(c, acting or ("bot:" + row["bot_id"]))
        subscriptions = model_subscriptions.hand_out(c, aid, subscribed, who.runner_id)
        parked = c.execute("SELECT onboarding_state FROM bot_config WHERE bot=?", (row["bot_id"],)).fetchone()
        from .chat_goals import current
        from . import pipeline_notes, task_context

        make_page_task = self.auth.task(c, acting or bot_who, making_page["task"]) if making_page else None
        if making_page:
            history = [msg]
        chat_goal = current(c, conv["id"])
        if chat_goal and (making_page or relationship or chat_goal["bot"] != row["bot_id"]):
            # Another bot's turn in the room (the requester answering) works without the owner's goal.
            chat_goal = None
        # Runner wire names (backend/runner_wire.py): the stored text beside the decoded values, as runners read them.
        runner_wire.message(c, msg, who=bot_who, auth=self.auth)
        runner_wire.messages(c, history, who=bot_who, auth=self.auth)
        runner_wire.conversation(c, conv)
        runner_wire.conversation(c, conversation)  # the claim's copy (thread_payload) was made before
        wire_task = runner_wire.task(task)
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
        wire_config = runner_versions.wire_template(rooms.session_config(conv, row["bot_id"], config))
        session_fence = None
        moved_history = None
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
            switched_sub = session_subscription_switched(c, row["bot_id"], key, handed[0], next_sub_id)
            session_fence = claim_session_fence(c, aid, row["bot_id"], key, runner["id"], switched=switched_sub)
            # A turn landing on another computer or another subscription starts fresh and needs the replay.
            if (
                home
                and (home["runner_id"] != runner["id"] or switched_sub)
                and not (row["bot_id"] == self.store.settings.assistant_bot and conv["scope"] == "personal")
            ):
                # From the run the checkpoint covers; with no checkpoint, no lower bound (the epoch and page cap bound it).
                checkpoint_at = (root or {}).get("checkpoint_at")
                previous = (
                    c.execute(
                        "SELECT runner_id,thread_id,message_id,created_at FROM attempts WHERE bot_id=? "
                        f"AND computer_session_key=? AND {SAVED_SESSION_RUN} AND created_at<=? "
                        "ORDER BY created_at DESC,rowid DESC LIMIT 1",
                        (row["bot_id"], key, checkpoint_at),
                    ).fetchone()
                    if checkpoint_at
                    else None
                )
                moved_history = self.moved_history(
                    c, bot_who, row, msg["id"], conversation, root, followed, lane, previous, deferred_ids
                )
        return {
            "attempt": rooms.scoped_wake(
                c,
                self.auth,
                {
                    "chat_goal": chat_goal,
                    "routine": routine,
                    "id": aid,
                    "deferred": deferred,
                    # The retired login queue's class: 0.6.x runners require the field (contracts/runner/wire.json).
                    "login_class": "other",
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
                    # The computer the bot's browser reaches the web through, or None (backend/browser_exit.py).
                    "browser_exit": browser_exit.for_turn(c, row["bot_id"]),
                    # A starter bot's chat while it is `needs_setup` is its setup (runner prompt).
                    "onboarding": (parked["onboarding_state"] if parked else "") or "",
                    "mailboxes": list(mail_levels),
                    "mailbox_levels": mail_levels,
                    "next_run": [],  # next-run tasks are gone; the 0.6.0 contract still has the list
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
                    **(
                        {"attempt_credential_required": True}
                        if payment is not None and payment.delivery == "claim"
                        else {}
                    ),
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
                    "task": wire_task,
                    **({"github_repository": github_repository} if github_repository else {}),
                    **({"continue_thread": continue_thread} if continue_thread and not relationship else {}),
                    # A job the release policy let go to continue the bot's latest session (runner-rs forks it).
                    **({"fork_thread": fork_thread} if fork_thread else {}),
                    # A job the release policy let go to run in a session of its own (session `fresh`).
                    **({"fresh_session": True} if fresh_session else {}),
                    **({"source_continuation": source} if source and not relationship and payment is None else {}),
                    # The task's set-up worktrees on this computer, added to its session (runner-rs/src/sessions.rs).
                    "worktrees": attached_worktrees,
                    "history": history,
                    **({"moved_history": moved_history} if moved_history is not None else {}),
                    "principal": principal,
                    # What the person's chat bot has learned, read now: a deleted entry is gone from this turn
                    # (backend/learned.py; rendered by runner-rs/src/prompt.rs). Outside their own chat only
                    # `strategy`, the team's live strategy, which every turn carries (backend/strategy.py).
                    "learned": {} if relationship else learned.for_turn(c, self.store.settings, conv, row["bot_id"]),
                    # What changed in Finance for whoever this turn is for: the person in their own Assistant turn, else the
                    # bot (backend/finance/brief.py). Standing lines in the prompt, so a resumed thread gets them when they change.
                    "finance": None if relationship else area_hooks.finance().turn_brief(c, (acting or bot_who).actor),
                    "task_context": task_context.for_turn(c, self.auth, acting or bot_who, make_page_task or task),
                    # The task's pipeline and stage notes, each a text the runner sends once per session (backend/pipeline_notes.py,
                    # runner-rs/src/prompt.rs): in the turn's message, never the instructions, so the cached prefix stays.
                    **({"pipeline_notes": learned_here} if learned_here else {}),
                    **({"make_page": {"task": runner_wire.task(make_page_task)}} if making_page else {}),
                    # place "updates": the recent updates that person may read and open, read now as them
                    # (backend/updates_chat.py). None for every other turn.
                    "updates": updates_chat.for_turn(c, self.auth, self.store.settings, conv, row["bot_id"], msg, aid),
                    # The owner's earlier Strategy Owner chat is a session of its own (backend/rooms.py).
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
                },
            )
        }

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
    def refuse_unreadable(c, row, msg, aid):
        """The access check every call on a run makes (attempt), made once here as the run is handed out. A run its bot
        may not read (its task does not exist, or the bot cannot read it) would be refused at its first call, lapse,
        and go back to the queue to be refused again, ahead of everything queued behind it (#240: 167 refusals of one
        job). It fails now instead, once, with a reason in the bot's run history that names no task, and its job is
        never taken again: the claim takes the next job. The check itself is the same and no wider."""
        principal = privacy.make_page_actor(c, "bot:" + row["bot_id"], msg)
        # A run of the shared Assistant whose person may no longer sign in reads nothing (rooms.run_scope): no claim. A
        # Make page request is refused before it is handed out, by its own check (the person who asked, chat_person).
        page = isinstance((H._json((msg or {}).get("refs"), {}) or {}).get("make_page"), dict)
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
                "SELECT 1 FROM (SELECT j.id AS id " + obsolete_notices_sql(c) + ") o WHERE o.id=? LIMIT 1",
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

    def attempt(self, c, who, aid, active=True, final=False, arrived=None, voice_control=False):
        """`final` is a runner handing in the result of a turn it has finished. That result
        exists nowhere else, so a lapsed lease must not be grounds for refusing it: ownership
        still decides, the clock does not. `arrived` is when a renewal reached the server: a
        lease that was live then lapsed only while the renewal waited for the lock."""
        self.runner(c, who)
        self.record_contact(H.now())

        def read():
            return c.execute(
                "SELECT a.*,x.runner_id AS assigned_runner,x.generation AS assigned_generation "
                "FROM attempts a JOIN assignments x ON x.bot=a.bot_id WHERE a.id=?",
                (aid,),
            ).fetchone()

        row = read()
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
            self.expire(c, attempt_ids=[aid])
            row = read()
        origin = H.message(c, c.execute("SELECT message_id FROM jobs WHERE id=?", (row["job_id"],)).fetchone()[0])
        principal = privacy.make_page_actor(c, "bot:" + row["bot_id"], origin)
        if not privacy.attempt_readable(c, principal, aid):
            raise Problem("stale_lease", "Task access expired; stop this attempt", 409)
        if (
            row["state"] in ("leased", "running")
            and row["lease_until"] > H.now()
            and row["assigned_runner"] == who.runner_id
            and row["assigned_generation"] == row["generation"]
            and (H.bot(c, row["bot_id"])["state"] == "quarantined" or task_quarantine.for_attempt(c, row))
        ):
            # A quarantine stops this turn the way a person's Stop does, rather than refusing its runner as if the
            # computer were lost (Dev 573): the renewal answers stop, and the turn ends with the quarantine's reason.
            row = quarantine_stops.stop(c, row)
        current = self.current_owner(c, who, row)
        if active and current and row["state"] == "expired":
            row = self.restore(c, row) or row
        if final and row["state"] == "expired":
            return row
        place = c.execute("SELECT start_until FROM start_places WHERE attempt_id=?", (aid,)).fetchone()
        if active and row["state"] == "leased" and place and place[0] and place[0] <= H.now():
            raise Problem("stale_lease", "Start reservation expired; this work returns to the queue", 409)
        if active and (
            row["state"] not in ("leased", "running") or row["lease_until"] <= (arrived or H.now()) or not current
        ):
            raise Problem("stale_lease", "Execution ownership expired; stop this attempt", 409)
        return row

    @staticmethod
    def current_owner(c, who, row):
        """Whether this runner still owns this bot's work: the assignment names it, at the same
        generation, and the bot is active. A transfer to another Mac ends ownership, and with it
        any say over the job. A quarantined bot's runner still speaks for a turn with a Stop on it, so the turn
        ends stopped with its reason rather than lapsing (Dev 573)."""
        state = H.bot(c, row["bot_id"])["state"]
        return bool(
            row["assigned_runner"] == who.runner_id
            and row["assigned_generation"] == row["generation"]
            and (state == "active" or state == "quarantined" and row["stop_requested_at"])
        )

    def restore(self, c, row):
        """A running attempt the server let lapse comes back when its runner reports in within
        STALL_MAX, as long as nothing else touched the job: it is still uncertain and on this
        attempt, no review decided it, and no other attempt runs in its lane. The turn on the
        Mac never stopped, so its result is worth more than a review of a phantom interruption. Neither the computer's
        capacity nor the bot's Turns at once is checked: refusing would not stop the turn on the Mac, only discard
        its result, so a turn claimed while this one lapsed briefly runs beside it."""
        from .run_diagnostics import CAP_EVENT

        now = H.now()
        job = c.execute(
            "SELECT state,message_id FROM jobs WHERE id=? AND attempt_id=?", (row["job_id"], row["id"])
        ).fetchone()
        if (
            not row["finished_at"]
            or row["finished_at"] <= H.shift(now, seconds=-STALL_MAX)
            or not job
            or job["state"] != "uncertain"
            # A Stop recorded after the lease lapsed stands over whatever the turn reports next: nothing brings
            # it back, and `complete` files its result.
            or row["stop_requested_at"]
            # The server ended this run past its limit (run_diagnostics.cap): a renewal does not bring it back.
            or c.execute("SELECT 1 FROM events WHERE target=? AND action=? LIMIT 1", (row["id"], CAP_EVENT)).fetchone()
            or c.execute(
                "SELECT 1 FROM job_recovery WHERE job_id=? AND attempt_id=?", (row["job_id"], row["id"])
            ).fetchone()
            or c.execute(
                "SELECT 1 FROM attempts WHERE bot_id=? AND lane=? AND state IN ('leased','running')",
                (row["bot_id"], row["lane"]),
            ).fetchone()
        ):
            return None
        until = H.shift(now, seconds=self.store.settings.lease_seconds)
        c.execute("UPDATE attempts SET state='running',finished_at=NULL,lease_until=? WHERE id=?", (until, row["id"]))
        task_reads.run_moved(c, row["id"])
        from . import run_diagnostics

        run_diagnostics.restored(c, row["id"])
        c.execute("UPDATE jobs SET state='running' WHERE id=?", (row["job_id"],))
        c.execute("UPDATE attempts SET settled_at=NULL,exit=NULL,summary=NULL WHERE id=?", (row["id"],))
        current = H.message(c, job["message_id"])
        settle_status(
            c,
            row["bot_id"],
            "running",
            "Responding to queued work",
            claimed=row["created_at"],
            task_id=work_task_id(current) or "",
        )
        H.event(
            c,
            H.TICO_ACTOR,
            "attempt.lease-restored",
            row["id"],
            {"bot": row["bot_id"], "job_id": row["job_id"], "lapsed": row["finished_at"], "lease_until": until},
        )
        return c.execute(
            "SELECT a.*,x.runner_id AS assigned_runner,x.generation AS assigned_generation "
            "FROM attempts a JOIN assignments x ON x.bot=a.bot_id WHERE a.id=?",
            (row["id"],),
        ).fetchone()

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

    @staticmethod
    def no_usage_reason(body):
        """Why a result with no token counts records 0 (hubdb.USAGE_REASONS). The runner's one-number `tokens_in`
        is not used for the run's usage: it is the session's size (bot_sessions), a resumed thread's whole total."""
        return "usage_limited" if body.limited else "usage_unreported"

    @staticmethod
    def cache_write_split(item):
        """(5-minute, 1-hour) cache-write tokens of one usage part, for pricing (providers.CACHE_WRITE). A runner that
        reads the harness's split sends `cache_write_1h_tokens`. Without it (an older runner, or a harness that does
        not report one) the run's sign-in decides: Claude Code on a Claude plan writes 1-hour entries, so a `claude`
        runtime billed `subscription` counts every write as 1-hour; anything else (an API key, another harness, a
        runtime the runner did not name) as 5-minute."""
        writes = item.cache_write_tokens or 0
        hour = item.cache_write_1h_tokens
        if hour is None:
            hour = writes if item.runtime == "claude" and item.billing == "subscription" else 0
        hour = min(hour, writes)
        return writes - hour, hour

    def run_usage(self, c, row, body):
        """The turn's usage columns from the tokens its runner counted, or None when it counted none.
        The model is the runner's choice for each primary/fallback portion. Unknown values stay
        unknown; the cost is the list-price estimate, empty for a model with no price, and `est_cost_low` says
        it may be low: a model whose long prompts cost more, without every request's counts (providers.estimate)."""
        used = body.usage
        if not used:
            return None

        def part(item):
            model, runtime = item.model, item.runtime
            catalog = providers.MODEL_BY_ID.get(model) or {}
            provider = catalog.get("provider") or providers.runtime_provider(runtime or catalog.get("runtime"))
            # Cache writes are input (the requests count them so too), plus Anthropic's write premium on a Claude
            # model, by how long each entry lives (cache_write_split).
            writes = item.cache_write_tokens or 0
            cost, low = providers.estimate(
                model,
                item.input_tokens + writes,
                item.cached_tokens,
                item.output_tokens,
                item.requests,
                cache_writes=self.cache_write_split(item),
            )
            return {
                "input_tokens": item.input_tokens,
                "cached_tokens": item.cached_tokens,
                "cache_write_tokens": item.cache_write_tokens,
                "output_tokens": item.output_tokens,
                "model": model or None,
                "provider": provider or None,
                "est_cost_usd": cost,
                "est_cost_low": int(low),
                "billing": item.billing,
                "runtime": runtime or None,
                "harness": item.harness or None,
                "effort": item.effort or None,
                "profile": item.profile_used or None,
                **(gateway(model) if gateway_connection.is_tico(model) else {}),
            }

        def gateway(model):
            # Ledger-ready: which gateway key and install a Gateway segment was spent under; never the key itself. The
            # key is the one its runner was handed (gateway_connection.run_credentials_for), not the one saved now.
            from .census import install_id_in

            return {"gateway_key_id": row["gateway_key_id"] or None, "install_id": install_id_in(c)}

        items = [
            item
            for item in (used.segments or [used])
            if item.input_tokens or item.cached_tokens or item.cache_write_tokens or item.output_tokens
        ]
        segments = [part(item) for item in items]
        if not segments:
            return None
        result = dict(segments[-1])
        for key in ("input_tokens", "cached_tokens", "output_tokens"):
            result[key] = sum(p[key] for p in segments)
        # Unknown (None) only when no segment's runner reported cache writes.
        writes = [p["cache_write_tokens"] for p in segments if p["cache_write_tokens"] is not None]
        result["cache_write_tokens"] = sum(writes) if writes else None
        # Legacy readers of a run's totals see API spend only for a mixed-billing run. Usage and limits
        # consume the immutable segments and keep the subscription equivalent separate.
        billed = [p for p in segments if p["billing"] != "subscription"] or segments
        result["est_cost_usd"] = (
            sum(p["est_cost_usd"] for p in billed) if all(p["est_cost_usd"] is not None for p in billed) else None
        )
        result["billing"] = "subscription" if all(p["billing"] == "subscription" for p in segments) else "api"
        for key in ("model", "provider", "runtime", "harness", "effort", "profile"):
            if len({p[key] for p in segments}) > 1:
                result[key] = None
        result["segments"] = segments
        # The session's context size: the newest of the bot's own requests' prompt, when the last portion's runner
        # marked them (a subagent's request is not the session's). Unknown otherwise.
        own = [r for r in items[-1].requests or () if len(r) > 3 and r[3] == 1]
        result["prompt_tokens"] = own[-1][0] + own[-1][1] if own else None
        return result

    def stamp_reply(self, c, reply, row, aid, msg):
        """Mark a reply Tico posts for a run as that run's: counted as its write, with what it answered."""
        # A reply (to a person, or an answer to a bot's ask) is the run acting, though Tico posts it for
        # the run (backend/run_triggers.py). Only a newly written one: a reply already sent counts once.
        c.execute("UPDATE attempts SET writes=coalesce(writes,0)+1 WHERE id=?", (aid,))
        # Which run wrote this and which messages it took in (the one it was started for and
        # what was folded into it), kept in the reply's refs for the frontends to show.
        handled = [msg["id"]] + [
            r[0]
            for r in c.execute(
                "SELECT i.message_id FROM attempt_inputs i JOIN messages m ON m.id=i.message_id "
                "WHERE i.attempt_id=? AND m.conversation_id=? AND m.deleted_at IS NULL ORDER BY m.rowid",
                (aid, msg["conversation_id"]),
            )
        ]
        refs = {
            **(H.message(c, reply["id"]).get("refs") or {}),
            "run": {"job_id": row["job_id"], "attempt_id": aid},
            "answers": handled,
        }
        c.execute("UPDATE messages SET refs=? WHERE id=?", (encode(refs), reply["id"]))
        H.held_queue_recheck(c, reply["id"])

    def file_result(self, c, row, body, held=False):
        """A result whose job this runner no longer speaks for: a review decided it, another
        attempt owns the work now, or the bot moved to another Mac. The run is recorded against
        its own attempt so the text, the tokens and the outcome survive — a reviewer can now read
        what the run actually produced — and the job is left exactly as its owner left it. The
        attempt stays `expired`, which is the true account of its lease and keeps late output
        archivable against it. `held`: the org rule check held its reply (forget_late_reply), and `body`
        carries only the note."""
        result = {**body.model_dump(exclude={"load_snapshot"}), **({"held_reply": True} if held else {})}
        prior = json.loads(row['result'] or '{}')
        # A late report cannot erase the saved-session decision that already requeued this job.
        for key in (
            'planned_hand_back',
            'lease_continue',
            'quota_continue',
            'capacity_continue',
            'source_continue',
            'source_running',
            'source_pending',
        ):
            if key in prior:
                result[key] = prior[key]
        if prior.get('source_continuation') and (prior.get('source_running') or prior.get('source_continue')):
            result['source_continuation'] = prior['source_continuation']
        c.execute("UPDATE attempts SET final_text=?,result=? WHERE id=?", (body.text, encode(result), row["id"]))
        from .performance import stamp_attempt

        stamp_attempt(c, row["id"], row["runner_id"], "end", body.load_snapshot)
        run_triggers.pushed(c, row["id"], row["runner_id"], body.pushes)
        run_triggers.rotation(c, row["id"], body.rotated)
        run_triggers.session(c, row["id"], body.session)
        run_triggers.notes(c, row["id"], body.notes)
        H.turn_finish(
            c,
            H.TICO_ACTOR,
            row["id"],
            exit_code=body.outcome,
            summary=body.text[:2000],
            usage=self.run_usage(c, row, body),
            usage_reason=self.no_usage_reason(body),
        )
        H.event(
            c,
            H.TICO_ACTOR,
            "attempt.late-result",
            row["id"],
            {"bot": row["bot_id"], "job_id": row["job_id"], "outcome": body.outcome},
        )
        compute_pool.settle(c, row)
        return {
            "attempt_id": row["id"],
            "outcome": body.outcome,
            "message": None,
            "filed": True,
            **({"burst_complete": True} if compute_pool.borrowed(row) else {}),
        }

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
        if if_fresh:
            lease = c.execute("SELECT lease_until FROM attempts WHERE id=?", (aid,)).fetchone()
            if not lease or lease[0] < H.shift(H.now(), seconds=max(20, self.store.settings.lease_seconds * 2 / 3)):
                return None
        row = self.attempt(c, who, aid, active=not if_fresh, arrived=arrived, voice_control=True)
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
        # The runner renews every few seconds, so a person's Stop rides on the answer it already reads. A turn whose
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
                and start_refused(c, aid)
                or start_places.is_waiting(c, aid)
                and held_before_start(c, row)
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
        when it next renews the lease, and `complete` settles it as stopped rather than held for review.
        A turn whose lease already lapsed can be stopped by its id too: its late answer is then filed, not
        posted, and its job ends stopped rather than resumed.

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
            start_places.waiting(c, aid, body.waiting)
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
            self.return_payer_claim(c, row["runner_id"], aid)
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
            current_sub = model_subscriptions.handed(c, aid, row["handed_runtime"])
            switched_sub = session_subscription_switched(
                c,
                row["bot_id"],
                key,
                row["handed_runtime"],
                current_sub["subscription_id"] if current_sub else "",
            )
            c.execute(
                "INSERT INTO session_computers(bot_id,session_key,runner_id,fence) VALUES(?,?,?,0) "
                "ON CONFLICT(bot_id,session_key) DO UPDATE SET runner_id=excluded.runner_id,fence=fence+1 "
                "WHERE session_computers.runner_id<>excluded.runner_id OR ?",
                (row["bot_id"], key, row["runner_id"], 1 if switched_sub else 0),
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

    def record_thread(self, c, who, row, thread_id):
        """The provider thread a running attempt is on: the run's, the bot's session under the model it ran, and the
        task's primary session. Returns the attempt's message id."""
        source = source_continuation(c, row['job_id'])
        if source:
            if source['thread_id'] != thread_id:
                raise Problem('wrong_thread', 'This job must continue its saved provider session', 409)
            self.record_source_thread(c, row, source)
            return c.execute('SELECT message_id FROM jobs WHERE id=?', (row['job_id'],)).fetchone()[0]
        c.execute("UPDATE attempts SET thread_id=? WHERE id=?", (thread_id, row["id"]))
        from .shared_bots import follow

        config = follow(c, row["bot_id"], json.loads(c.execute(BS.ONE_SQL, (row["bot_id"],)).fetchone()[0]))
        runtime, model = providers.bot_choice(c, self.store.settings, config)
        if ran := task_models.handed_out(c, row["id"]):
            # Its thread is the task model's, kept under that model, never as the bot's own session.
            runtime, model = ran["runtime"], ran["model"]
        if not ran and ran_another_model(c, self.store.settings, row):
            # A turn leased before a model change started the old model's thread: it is not the new model's.
            runtime = row["handed_runtime"] or runtime
        else:
            c.execute(
                "INSERT INTO bot_sessions(bot,runtime,model,thread_id,runner_id,tokens_in,updated_at) "
                "VALUES(?,?,?,?,?,0,?) ON CONFLICT(bot,runtime,model) DO UPDATE SET "
                "thread_id=excluded.thread_id,runner_id=excluded.runner_id,updated_at=excluded.updated_at",
                (row["bot_id"], runtime, model, thread_id, who.runner_id, H.now()),
            )
        msg = c.execute("SELECT message_id FROM jobs WHERE id=?", (row["job_id"],)).fetchone()[0]
        # The task's session names the harness that really runs the turn: one the claim moved to the Gateway while
        # the bot's subscription is not signed in (models_preset.main_config) runs on the Gateway's, not the bot's own.
        handed_model = (gateway_connection.handed(c, row["id"]) or {}).get("model")
        harness = models_preset.GATEWAY_RUNTIME if gateway_connection.is_tico(handed_model) else runtime
        H.task_session_started(c, row["bot_id"], row["lane"], msg, thread_id, harness)
        return msg

    @staticmethod
    def fold_behind(c, row, aid, msg, task_id, followed, lane):
        """A resumed run takes the work that queued behind it on its task while it was held (verdicts, subtask
        results, comments: the claim's fence, unfenced_sql, kept them back), so no separate turn waits after it to
        read them again (Dev 543). Each joins this turn as an input given in its prompt, already acknowledged, and its
        job settles with the turn (complete); a lane's other work, a command and a redirect keep their own turns."""
        from . import threads

        rows = c.execute(
            "SELECT m.*,j.id AS job_id FROM jobs j JOIN messages m ON m.id=j.message_id "
            "JOIN conversations cv ON cv.id=m.conversation_id "
            "WHERE j.bot_id=? AND j.state='queued' AND j.held=0 AND j.redirect=0 AND j.id<>? AND j.slot IS NULL "
            "AND m.deleted_at IS NULL AND coalesce(json_extract(m.refs,'$.command'),0)!=1 "
            # A run for a thread's waiting notes carries them at its own claim, so it is never folded.
            f"AND coalesce(json_extract(m.refs,'$.wake'),'')<>'{threads.NOTE_WAKE}' "
            # Nor one waiting out its claim error, as the claim would not start it either.
            f"AND NOT {CLAIM_WAITING_SQL} AND {queued_task_sql()}=? ORDER BY m.rowid",
            (row["bot_id"], row["id"], H.now(), task_id),
        ).fetchall()
        lines, folded = [], []
        for queued in rows:
            if not privacy.message_readable(c, "bot:" + row["bot_id"], queued):
                continue
            message = H.message(c, queued["id"])
            if not threads.still_addressed(c, message, "bot:" + row["bot_id"]):
                continue  # left queued: its own claim settles it
            if job_lane(c, row["bot_id"], followed, message, H.conversation(c, queued["conversation_id"])) != lane:
                continue
            prior = c.execute(
                "SELECT i.attempt_id,a.state FROM attempt_inputs i JOIN attempts a ON a.id=i.attempt_id "
                "WHERE i.message_id=?",
                (queued["id"],),
            ).fetchone()
            if prior and prior["state"] in ("leased", "running"):
                continue
            if prior and prior["attempt_id"] != aid:
                # As in inputs(): the run that already read this message keeps its tasks for privacy.
                privacy.record_moved_input(c, prior["attempt_id"], aid, queued)
            # An update then an insert, never an upsert: SQLite runs an upsert's triggers under its own conflict rule,
            # so the read index's INSERT OR IGNORE fails on a row the move's event just marked, and every claim does.
            c.execute(
                "UPDATE attempt_inputs SET attempt_id=?,acked_at=? WHERE message_id=?", (aid, H.now(), queued["id"])
            )
            c.execute("INSERT OR IGNORE INTO attempt_inputs VALUES(?,?,?)", (aid, queued["id"], H.now()))
            c.execute("INSERT OR IGNORE INTO attempt_conversations VALUES(?,?)", (aid, queued["conversation_id"]))
            thread_bot_digest.grant(c, aid, dict(queued))
            c.execute("UPDATE jobs SET state='input',attempt_id=? WHERE id=?", (aid, queued["job_id"]))
            H.mark_delivered(c, H.TICO_ACTOR, queued["id"])
            text = str(queued["body"] or "")
            # A Tico line reads by what made it ("Task update", "Stuck check"), never as Tico.
            who = (
                (SRC.message_source({}, dict(queued))["name"] or "System")
                if queued["sender_id"] == H.TICO_ACTOR
                else f"From {queued['sender_id']}"
            )
            lines.append(
                f"- {who} at {str(queued['created_at'])[11:16]} UTC:\n"
                + (text if len(text) <= FOLD_TEXT else text[:FOLD_TEXT] + "\u2026")
            )
            folded.append(queued["job_id"])
        if not folded:
            return msg
        H.event(c, H.TICO_ACTOR, "job.fold_behind", aid, {"job_id": row["id"], "jobs": folded})
        return {
            **msg,
            "body": msg["body"] + "\n\nQueued on this task while this run was held, now part of this "
            "turn (no separate run follows for them):\n" + "\n".join(lines),
        }

    @staticmethod
    def record_source_thread(c, row, source):
        # A fallback belongs to this job, not the primary bot/task session recorded at start.
        c.execute(
            "UPDATE attempts SET thread_id=?,result=json_set(coalesce(result,'{}'),"
            "'$.source_running',json('true'),'$.source_pending',json('false'),"
            "'$.source_continuation',json(?)) WHERE id=?",
            (source['thread_id'], encode(source), row['id']),
        )

    def thread(self, c, who, aid, body):
        """A confirmed running provider session, persisted before work can need a lease continuation."""
        row = self.attempt(c, who, aid)
        if row["state"] != "running":
            raise Problem("not_running", "This attempt is not running", 409)
        if body.source_pending or body.source_continuation:
            if body.source_pending:
                # The primary's thread is no proof of where the fallback is. Fence recovery before launching it.
                c.execute(
                    "UPDATE attempts SET result=json_set(coalesce(result,'{}'),"
                    "'$.source_pending',json('true'),'$.source_running',json('false'),"
                    "'$.source_continuation',json('null')) WHERE id=?",
                    (aid,),
                )
            else:
                source = body.source_continuation.model_dump()
                if source['thread_id'] != body.thread_id:
                    raise Problem('wrong_thread', 'The saved provider session must match this thread', 409)
                self.record_source_thread(c, row, source)
        else:
            self.record_thread(c, who, row, body.thread_id)
        return {"thread_id": body.thread_id}

    @staticmethod
    def input_reply(c, attempt):
        aid = attempt["id"]
        rows = c.execute(
            "SELECT m.* FROM attempt_inputs i JOIN messages m ON m.id=i.message_id "
            "WHERE i.attempt_id=? AND i.acked_at IS NULL AND m.deleted_at IS NULL",
            (aid,),
        ).fetchall()
        return {
            "attempt_id": aid,
            "messages": runner_wire.messages(
                c,
                [
                    H.message_view(c, row)
                    for row in rows
                    if privacy.message_readable(c, "bot:" + attempt["bot_id"], row, current=True)
                ],
                who=Identity("bot:" + attempt["bot_id"], "bot", attempt_id=aid),
            ),
        }

    def idle_inputs(self, c, who, aid, *, voice: CH.VoicePhase = "ready"):
        """A poll with no eligible queued input, without restoring or changing an attempt."""
        return self.inputs(c, who, aid, if_idle=True, voice=voice)

    def inputs(self, c, who, aid, *, if_idle=False, voice: CH.VoicePhase = "ready"):
        """Add eligible queued work to a running turn when its runtime can steer.

        A follow-up in the turn's own conversation belongs to that turn. Across conversations,
        only a waited bot question may interrupt it because that has its own explicit answer
        channel. The runner calls this endpoint only for hosts that advertise steering support.
        Re-deliver until acknowledged; a crash remains uncertain, not a new turn.
        """
        from . import threads

        attempt = self.attempt(c, who, aid, active=not if_idle, voice_control=True)
        if attempt["stop_requested_at"] and CH.calls().closed_attempt(c, aid):
            return {"messages": [], "call_voice": {"closed": True}}
        if if_idle and (
            attempt["state"] != "running"
            or attempt["lease_until"] <= H.now()
            or not self.current_owner(c, who, attempt)
        ):
            return None
        if attempt["state"] != "running" or attempt["bot_id"] == relationship_runs.BOT:
            return {"messages": []}
        # A comment its author took back mid-turn (H.task_comment_delete) still started the turn: read its row,
        # whose words are already gone, so the turn keeps polling. Its follow-ups are read the normal way below.
        origin = H.message(
            c,
            c.execute("SELECT message_id FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()[0],
            include_deleted=True,
        )
        ref = ((origin or {}).get("refs") or {}).get("live_meeting") or {}
        if origin and origin["sender_id"] == H.TICO_ACTOR and isinstance(ref, dict) and ref.get("voice_call"):
            if attempt["stop_requested_at"]:
                return {"messages": [], "call_voice": {"closed": True}}
            return CH.calls().voice_inputs(c, attempt, ref["voice_call"], self.auth, phase=voice, if_idle=if_idle)
        if "make_page" in (origin.get("refs") or {}):
            return {"messages": []}
        if card_slot.of(c.execute("SELECT slot FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()):
            return {"messages": []}  # a card slot's run carries its own job alone (backend/card_slot.py)
        origin_task = work_task_id(origin, H.conversation(c, origin["conversation_id"]))
        from .shared_bots import follow

        followed = follow(c, attempt["bot_id"], json.loads(c.execute(BS.ONE_SQL, (attempt["bot_id"],)).fetchone()[0]))
        # A task turn whose message stayed in the chat the task moved out of (H.give_task_room) also takes
        # follow-ups from the task's own room; the lane and privacy checks below apply to both.
        task_room = (
            (H.task(c, origin_task) or {}).get("conversation_id")
            if origin_task and str(dict(attempt).get("lane") or "").startswith("task:")
            else None
        )
        taken = 0
        candidates = c.execute(
            "SELECT m.*,j.id AS job_id FROM jobs j JOIN messages m ON m.id=j.message_id "
            "JOIN conversations cv ON cv.id=m.conversation_id "
            "WHERE j.bot_id=? AND j.state='queued' AND coalesce(json_extract(m.refs,'$.command'),0)!=1 "
            # A card slot's job is never steered: it runs after (backend/card_slot.py).
            "AND j.slot IS NULL "
            # Queued, not steered: it goes in right after the turn (backend/delivery.py).
            "AND coalesce(json_extract(m.refs,'$.delivery'),'')<>'queue' "
            # A run for a thread's waiting notes carries them at its own claim, so it is never folded.
            f"AND coalesce(json_extract(m.refs,'$.wake'),'')<>'{threads.NOTE_WAKE}' "
            # A run a wake preset holds, or one waiting out its claim error, is not taken into a running turn until
            # its wait ends, as the claim would not start it either.
            f"AND j.held=0 AND NOT {CLAIM_WAITING_SQL} "
            # A bot limited to one task takes nothing else into a running turn either.
            f"AND {scoped_sql()} "
            f"AND {task_quarantine.free_sql(queued_task_sql())} "
            # A redirect replaces the turn being stopped, so it starts the next one instead.
            "AND j.redirect=0 AND (m.conversation_id=("
            "SELECT active_message.conversation_id FROM attempts active_attempt "
            "JOIN jobs active_job ON active_job.id=active_attempt.job_id "
            "JOIN messages active_message ON active_message.id=active_job.message_id "
            "WHERE active_attempt.id=?) OR m.conversation_id=? OR ((m.kind='ask' "
            "OR json_extract(m.refs,'$.needs_action')=1) AND m.wait_s>0 "
            "AND m.sender_id LIKE 'bot:%')) ORDER BY m.rowid",
            (attempt["bot_id"], H.now(), aid, task_room),
        ).fetchall()
        read_at = c.total_changes
        for i, row in enumerate(candidates):
            # Ten at a time, counted after the filters below: older work queued for other lanes must
            # never hide this lane's follow-ups.
            if taken >= 10:
                break
            if i % PRIME_QUEUED == 0 and len(candidates) > 1 and c.total_changes == read_at:
                # Every poll of a running turn checks the whole backlog queued for its bot: a dozen reads per
                # message, a few times a second, unless the next ones are read together. Rows read before a write
                # here are never used to seed the cache.
                privacy.prime_queued(c, candidates[i : i + PRIME_QUEUED])
            if not privacy.message_readable(c, "bot:" + attempt["bot_id"], row):
                continue
            incoming_conversation = H.conversation(c, row["conversation_id"])
            incoming_task = work_task_id(H.message(c, row["id"]), incoming_conversation)
            if incoming_task and incoming_task != origin_task and row["kind"] == "notice":
                continue  # a new task gets its own run, even in the same bot room
            if stage_wake(json.loads(row["refs"] or "{}")) and not stage_wake(origin.get("refs")):
                # A task's turn is never steered into a run something else started (a person's chat about it): read
                # there as news, it was answered and the run ended with the stage's work not begun (Nov 20: a
                # storyboard OK'd while the bot's machine woke, then a question). It starts its own run after this one.
                continue
            if (
                job_lane(c, attempt["bot_id"], followed, H.message(c, row["id"]), incoming_conversation)
                != attempt["lane"]
            ):
                continue  # another lane's work is that lane's turn, never folded into this one
            if privacy.private_tasks(c, set(privacy.message_tasks(c, row, include_run=False)) - {origin_task}):
                # Folding another task's private message into this run would make the run private
                # too, shutting out whoever started it. It waits queued and gets its own run.
                continue
            # After the checks above: this reads the thread and its root, and a poll passes over a whole backlog.
            if not threads.still_addressed(c, H.message(c, row["id"]), "bot:" + attempt["bot_id"]):
                continue  # left queued: its own claim settles it
            if attempt["bot_id"] == H.FLEET_MAINTAINER:
                refs = json.loads(row["refs"] or "{}")
                origin = c.execute(
                    "SELECT j.message_id,m.sender_id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.id=?",
                    (attempt["job_id"],),
                ).fetchone()
                origin_message = H.message(c, origin["message_id"], include_deleted=True)
                task_id = work_task_id(origin_message)
                task = H.task(c, task_id) if task_id else None
                requester = task["requester_id"] if task else origin["sender_id"]
                canceled = bool(task and task["status"] == "closed" and refs.get("task") == task_id)
                # The person's next message in the chat this run answers is the same ask, carried on ("add it to
                # engineering"): it joins the run rather than queueing behind it.
                same_chat = (
                    not task
                    and row["conversation_id"] == origin_message["conversation_id"]
                    and row["kind"] == "say"
                    and not refs.get("task")
                )
                related = (
                    same_chat
                    or row["in_reply_to"] == origin["message_id"]
                    or refs.get("turn_id") == aid
                    or (task and task.get("request_id") and row["in_reply_to"] == task["request_id"])
                    or row["kind"] in ("answer", "steer")
                    or refs.get("credential_saved")
                )
                if (
                    str(row["sender_id"]).startswith("human:")
                    and (row["sender_id"] != requester or not related)
                    or row["kind"] == "notice"
                    and not canceled
                ):
                    continue
            # A message keeps one attempt_inputs row (message_id is the key). Its job being queued
            # again means a finished run handed it back on purpose (a requeued or deferred turn, a
            # resumed review), so that old row moves to this run, unacknowledged, and is delivered
            # here once. A row still held by another live run is left alone, and one already on
            # this run keeps its acknowledgement so it is not delivered twice.
            prior = c.execute(
                "SELECT i.attempt_id,a.state FROM attempt_inputs i "
                "LEFT JOIN attempts a ON a.id=i.attempt_id WHERE i.message_id=?",
                (row["id"],),
            ).fetchone()
            if prior and prior["attempt_id"] != aid and prior["state"] in ("leased", "running"):
                continue
            if if_idle:
                # This poll would take an input: that is the write transaction's to do. Until then a poll whose
                # queued work all waits for other runs or lanes answers here, without the write lock.
                return None
            if prior and prior["attempt_id"] != aid:
                # The earlier run did read this message, so it keeps the message's tasks for
                # privacy (attempt_tasks reads this event) once the row is no longer its own.
                privacy.record_moved_input(c, prior["attempt_id"], aid, row)
            # Not an upsert, as in fold_behind: its triggers would fail on the read index row the move just marked.
            c.execute(
                "UPDATE attempt_inputs SET acked_at=CASE WHEN attempt_id=? THEN acked_at END,attempt_id=? "
                "WHERE message_id=?",
                (aid, aid, row["id"]),
            )
            c.execute("INSERT OR IGNORE INTO attempt_inputs VALUES(?,?,NULL)", (aid, row["id"]))
            c.execute("INSERT OR IGNORE INTO attempt_conversations VALUES(?,?)", (aid, row["conversation_id"]))
            thread_bot_digest.grant(c, aid, dict(row))
            bot_stops.clear_claim(c, row["job_id"], "Its held run went into a running turn.")
            c.execute("UPDATE jobs SET state='input',attempt_id=? WHERE message_id=?", (aid, row["id"]))
            taken += 1
        # `attempt_id` lets the response check read these as the bot, as for the turn itself:
        # each message was just checked readable by the bot, and a private task's message is
        # never readable by the computer's own identity.
        return self.input_reply(c, attempt)

    def release_undelivered(self, c, aid, ids):
        """Put inputs the runner says it never gave the runtime back in the queue, before anything below
        settles this run's inputs with its outcome (a goal control's "completed" would mark them answered,
        a failure "uncertain"). Only this run's own unacknowledged inputs: an acknowledged one did reach
        the runtime. Its input row goes too, so the reply does not list it as answered and the next poll
        or claim treats it as new."""
        for mid in dict.fromkeys(ids or ()):
            if not c.execute(
                "SELECT 1 FROM attempt_inputs WHERE attempt_id=? AND message_id=? AND acked_at IS NULL", (aid, mid)
            ).fetchone():
                continue
            c.execute("DELETE FROM attempt_inputs WHERE attempt_id=? AND message_id=?", (aid, mid))
            if c.execute("SELECT 1 FROM messages WHERE id=? AND deleted_at IS NOT NULL", (mid,)).fetchone():
                # Taken back before the runtime saw it: nothing is left to run, as H.task_comment_delete
                # cancels a queued one.
                c.execute(
                    "UPDATE jobs SET state='canceled',attempt_id=NULL WHERE message_id=? AND attempt_id=?", (mid, aid)
                )
                continue
            ended = _ended_work(c, mid)
            job = (
                c.execute(
                    "SELECT id,bot_id,attempt_id,message_id FROM jobs WHERE message_id=? AND attempt_id=?", (mid, aid)
                ).fetchone()
                if ended
                else None
            )
            if ended and job:
                # Its task was closed while this input waited (end_task_work): it does not run again.
                suppress_notice(c, dict(job), ended[0], f"Its task was {H.TASK_ENDED[ended[1]]}.")
                c.execute("UPDATE jobs SET attempt_id=NULL WHERE id=?", (job["id"],))
                continue
            c.execute("UPDATE jobs SET state='queued',attempt_id=NULL WHERE message_id=? AND attempt_id=?", (mid, aid))
            H.event(c, H.TICO_ACTOR, "job.input_returned", aid, {"message_id": mid})

    def acknowledge_input(self, c, who, aid, mid):
        self.attempt(c, who, aid)
        row = c.execute("SELECT * FROM attempt_inputs WHERE attempt_id=? AND message_id=?", (aid, mid)).fetchone()
        if not row:
            raise Problem("not_found", "This input is not assigned to this execution", 404)
        c.execute(
            "UPDATE attempt_inputs SET acked_at=coalesce(acked_at,?) WHERE attempt_id=? AND message_id=?",
            (H.now(), aid, mid),
        )
        H.mark_delivered(c, H.TICO_ACTOR, mid)
        return {"acknowledged": True}

    def events(self, c, who, aid, body):
        # Late output is archived with its historical attempt, never applied to current work.
        row = self.attempt(c, who, aid, active=False, voice_control=True)
        if row["stop_requested_at"] and CH.calls().closed_attempt(c, aid):
            return {"ack_seq": max(row["last_seq"], body.events[-1].seq), "historical": True}
        from . import counsel

        revoked = row["bot_id"] == H.RULES_OWNER and counsel.revoked_page_run(c, aid)
        seq = row["last_seq"]
        # Fetch only the sequences in this bounded request, not the attempt's output history.
        existing_events = {
            r["seq"]: (r["kind"], r["payload"])
            for r in c.execute(
                "SELECT seq,kind,payload FROM attempt_events WHERE attempt_id=? AND seq IN ("
                + ",".join("?" * len(body.events))
                + ")",
                (aid, *(event.seq for event in body.events)),
            )
        }
        inserts, goals, briefs, voice_events = [], [], [], []
        last_event = None
        now = H.now()
        for event in body.events:
            clean = {"text": counsel.REMOVED_PAGE} if revoked else event.payload
            payload = encode(clean)
            existing = existing_events.get(event.seq)
            if existing:
                if existing != (event.kind, payload):
                    raise Problem("event_conflict", "An event sequence was reused with different content", 409)
                continue
            if event.seq != seq + 1:
                raise Problem("event_gap", f"Expected event {seq + 1}", 409)
            if row["state"] in ("completed", "failed", "interrupted"):
                raise Problem("terminal", "Cannot append new output to a completed attempt", 409)
            existing_events[event.seq] = (event.kind, payload)
            inserts.append((aid, event.seq, event.kind, payload, now))
            briefs.append((event.seq, event.kind, payload, clean))
            last_event = (event.kind, clean)
            if not revoked and event.kind == "goal" and row["lease_until"] > now and row["state"] != "expired":
                goals.append(event.payload)
            if not revoked and isinstance(clean.get("voice_turn"), str):
                voice_events.append((event.kind, clean))
            seq = event.seq
        if (
            voice_events
            and row["state"] == "running"
            and row["lease_until"] > now
            and not row["stop_requested_at"]
            and self.current_owner(c, who, row)
        ):
            origin = H.message(c, row["message_id"], include_deleted=True)
            if origin and origin["sender_id"] == H.TICO_ACTOR:
                CH.calls().voice_output(c, row, origin, voice_events)
        c.executemany("INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES(?,?,?,?,?)", inserts)
        # A big output's few fields the status line reads, so it never decodes the output (backend/step_briefs.py).
        step_briefs.record(c, aid, briefs)
        # Managed workers report waits through start-place. Their delayed status stream cannot revoke a grant; a legacy
        # worker's event clears the wait it reported before.
        if row["state"] == "leased" and row["lease_until"] > now and not start_places.managed(c, aid):
            c.execute(
                "UPDATE start_places SET wait_reason='',waiting_since=NULL WHERE attempt_id=? AND managed=0", (aid,)
            )
        if last_event is not None:
            from . import run_diagnostics

            run_diagnostics.touch(c, aid, *last_event)
        for payload in goals:
            from .chat_goals import report

            report(c, row, payload)
        c.execute("UPDATE attempts SET last_seq=? WHERE id=?", (seq, aid))
        return {"ack_seq": seq, "historical": row["lease_until"] <= H.now() or row["state"] == "expired"}

    def background_done(self, c, who, aid, body):
        """The commands a turn left running when it ended on its wait have all ended: one wake for the bot, in the
        turn's task and conversation, with each command's exit and the end of its output. A second report of the same
        turn changes nothing."""
        row = self.attempt(c, who, aid, active=False)
        if c.execute("SELECT 1 FROM events WHERE action='attempt.background-done' AND target=?", (aid,)).fetchone():
            return {"woke": False}
        lines = []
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
        text = (
            "The background commands your earlier turn left running have ended. The runner kept them when that "
            "turn ended on its wait (Claude may have said they did not finish; they did).\n" + "\n".join(lines)
        )
        woke = self._wake_after_turn(c, row, aid, text, "background-done", "background_done")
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
    def _wake_after_turn(c, row, aid, text, wake, trigger, bare=None):
        """One notice to the bot of attempt `row` in its turn's task conversation (else the conversation its message
        came in), which wakes it under `wake`: unless the task has ended or the message is gone. With `bare`, the
        notice says only that when its room could not read what the attempt read (a private task). Returns
        `{woke, task}`."""
        from . import run_triggers
        from .watchers import defang, live

        job = c.execute("SELECT message_id FROM jobs WHERE id=?", (row["job_id"],)).fetchone()
        origin = H.message(c, job["message_id"]) if job else None
        room = H.conversation(c, origin["conversation_id"]) if origin else None
        task = H.task(c, work_task_id(origin, room) or "") if origin else None
        # As the claim decides (obsolete_notices_sql): a Tico notice on a finished task is cancelled, so no turn comes.
        woke = bool(origin) and (task is None or (live(task) and task["status"] != "done"))
        if woke:
            refs = {"task": task["id"]} if task else {}
            bot = "bot:" + row["bot_id"]
            conversation_id = task["conversation_id"] if task else (origin or {})["conversation_id"]
            if bare is not None:
                try:
                    who = Identity(bot, "bot", attempt_id=aid)
                    privacy.require_destination(c, who, bot, conversation_id, {**refs, "turn_id": aid})
                except Problem as refusal:
                    if refusal.code != "privacy":
                        raise
                    text = bare
            with H.session_of(bot, H.TICO_ACTOR):  # its session's run notice on a task's thread
                H.say(
                    c,
                    H.TICO_ACTOR,
                    bot,
                    defang(text, c),
                    kind="notice",
                    conversation_id=conversation_id,
                    refs=run_triggers.stamp({**refs, "wake": wake}, trigger, aid),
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
        broken = [r for r in rule_check["rules"] if r["id"] in rule_check["broken"] and r["if_broken"] != "warn"]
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

    def complete(self, c, who, aid, body, rule_check=None):
        """`rule_check`: the org rule check of the reply (backend/org_rule_check.py), made before this write."""
        row = self.attempt(c, who, aid, final=True, voice_control=True)
        burst = compute_pool.borrowed(row)
        checkout = body.burst_checkout if burst else None
        burst_readiness = (H._json(row["wake"], {}) or {}).get("burst_readiness") if burst else None
        stored_source = (
            (H._json(row["result"], {}) or {}).get("source_continuation")
            if burst and (checkout or body.outcome != "completed")
            else None
        )
        if checkout:
            body = body.model_copy(update={"outcome": "interrupted"})
        from . import counsel

        voice_closed = row["stop_requested_at"] and CH.calls().closed_attempt(c, aid)
        if voice_closed:
            from .models import Completion

            if row["state"] in ("interrupted", "failed", "completed") or (
                row["state"] == "expired" and json.loads(row["result"] or "{}").get("outcome") == "interrupted"
            ):
                return CH.CLOSED_COMPLETION.copy()
            used = body.usage
            usage = (
                used.model_copy(
                    update={
                        "segments": [],
                        "model": row["handed_model"] or "",
                        "runtime": row["handed_runtime"] or "",
                        "billing": "subscription",
                        "requests": used.segments[0].requests if len(used.segments) == 1 else used.requests,
                        "profile_used": None,
                        "harness": "",
                        "effort": "",
                    }
                )
                if used
                else None
            )
            body = Completion(outcome="interrupted", last_seq=row["last_seq"], usage=usage)
        if row["bot_id"] == H.RULES_OWNER and counsel.revoked_page_run(c, aid):
            body = body.model_copy(update={"text": counsel.REMOVED_PAGE})
        if body.limited and body.outcome != "completed" and outage_only(c, aid):
            # A Cloudflare 5xx page is the service down, not a limit, whatever an older runner matched in its
            # boilerplate ("overloaded"): the turn takes the outage's way (the Gateway's backoff, or a quiet failure's
            # retries), never a usage limit's hold, and its usage is not "usage_limited".
            body = body.model_copy(update={"limited": False})
        # A turn a quarantine stopped ends stopped whatever it reports: a quarantined bot can post no answer, so one
        # finished in the seconds before its runner heard stays on the run. Its job goes back in the queue with the
        # rest of the turn's work, to run when the quarantine lifts, unless `quarantine_stops.requeues` holds it for review
        # (a used OK, a fallback's unknown work or a named outside action); the kept answer
        # shows what the run already finished (Dev 573).
        benched = None if voice_closed else quarantine_stops.stopped_by(c, row)
        # A turn that finished before its runner heard a restart's Stop (its computer's subscription changed) stays a
        # finished turn: nothing to run again.
        if benched and body.outcome == "completed" and not quarantine_stops.restarted(c, row):
            body = body.model_copy(update={"outcome": "interrupted"})
        # `attempt` has already given `restore` its chance. What is left is a finished turn whose
        # lease lapsed under it: settle the job with it when the job is still waiting, and file it
        # against the attempt when it is not. Refusing it was how a run that opened three pull
        # requests came back as a phantom interruption.
        late = row["state"] == "expired"
        planned = not row["started_at"] and body.yielded and bool(reported_planned_drain(c, aid))
        if (
            burst
            and row["state"] in ("leased", "expired")
            and not row["started_at"]
            and not row["writes"]
            and not row["stop_requested_at"]
            and (checkout == "mismatch" or planned)
            and burst_readiness
        ):
            if row["last_seq"] != body.last_seq:
                raise Problem("event_gap", "Upload all events before completing the attempt", 409)
            if checkout == "mismatch" and self.current_owner(c, who, row):
                compute_pool.record_mismatch(c, row, burst_readiness)
            if late:
                # Expiry already requeued the job. A late report must not overwrite a newer attempt's state.
                c.execute(
                    "UPDATE attempts SET result=json_set(coalesce(result,'{}'),'$.planned_hand_back',1) WHERE id=?",
                    (aid,),
                )
                compute_pool.settle(c, row)
                return {"attempt_id": aid, "outcome": "interrupted", "message": None, "burst_complete": True}
            return self.hand_back(c, row, body, burst_return=True)
        if planned and (row["stop_requested_at"] or not planned_yield_available(c, row)):
            body = body.model_copy(update={"yielded": False})
        # The one turn that ends before it starts: a Tico model on a runner that can't run one (clients/gateway.py
        # NOT_ISOLATED). Settled now, so the bot says why once rather than its lease lapsing into a retry.
        # Likewise a turn sent away from a held login (`primary_held`) that found no fallback ready after all: nothing
        # ran, and it goes back to wait out the hold (backend/login_holds.py after_turn).
        # And a turn stopped while it waited before it started, failed or interrupted: either settles the Stop.
        # A task done or closed meanwhile (`skipped`) also ends its waiting turn.
        skipped = body.outcome == "interrupted" and not row["stop_requested_at"] and held_before_start(c, row)
        no_copy = (
            (row["lane"] or "").startswith(sessions.LEGACY_MEETING_LANE)
            and body.outcome != "completed"
            and not row["stop_requested_at"]
            and private_copy_failed(c, aid)
        )
        unstarted = (
            row["state"] == "leased"
            and checkout
            or row["state"] == "leased"
            and no_copy
            or row["state"] == "leased"
            and body.outcome == "failed"
            and (
                any(gateway.run_code(error) == gateway.NOT_ISOLATED for error in limit_errors(c, aid))
                or body.primary_held
                and body.limited
                and not body.fallback
            )
            or row["state"] == "leased"
            and body.outcome in ("failed", "interrupted")
            and bool(row["stop_requested_at"])
            or row["state"] == "leased"
            and skipped
            or row["state"] == "leased"
            and body.outcome == "interrupted"
            and body.yielded
        )
        # The runner reports a pre-start bailout as interrupted. A failed completion still requires
        # a start or one of the explicit exceptions above; it is not an unused lease being returned.
        # A planned yield within the job's budget settles below without counting as a failed start.
        returned = (
            row["state"] == "leased"
            and not unstarted
            and body.outcome == "interrupted"
            and not row["stop_requested_at"]
            and not skipped
        )
        if not late and row["state"] != "running" and not unstarted and not returned:
            raise Problem("not_started", "Acknowledge start before completing work", 409)
        if row["last_seq"] != body.last_seq:
            raise Problem("event_gap", "Upload all events before completing the attempt", 409)
        if returned:
            return self.hand_back(c, row, body, planned=planned)
        if (
            late
            and not self.settleable(c, who, row)
            and not self.settles_late(
                c, who, row, body.model_copy(update={"outcome": "completed"}) if checkout else body
            )
        ):
            held_late = self.forget_late_reply(c, row, rule_check)
            if held_late:
                body = body.model_copy(update={"text": held_late})
            filed = self.file_result(c, row, body, held=bool(held_late))
            if row["stop_requested_at"] and not benched and self.holds(c, who, row):
                # The Stop stands over the answer, and over a second run of the request too: the job ends as a
                # stopped one would, rather than waiting uncertain for `auto_reconcile` to resume it. Inputs the runtime
                # never received go back in the queue, as they do for a Stop the runner heard.
                self.release_undelivered(c, aid, body.undelivered)
                c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (row["job_id"],))
                msg = H.message(
                    c,
                    c.execute("SELECT message_id FROM jobs WHERE id=?", (row["job_id"],)).fetchone()[0],
                    include_deleted=True,
                )
                self.stopped(c, row, msg["conversation_id"])
            return CH.CLOSED_COMPLETION.copy() if voice_closed else filed
        if late:
            H.event(
                c,
                H.TICO_ACTOR,
                "attempt.late-settled",
                aid,
                {"bot": row["bot_id"], "job_id": row["job_id"], "outcome": body.outcome},
            )
        self.release_undelivered(c, aid, body.undelivered)
        # A message its author took back during the turn (H.task_comment_delete) still started it: read its row.
        msg = H.message(
            c, c.execute("SELECT message_id FROM jobs WHERE id=?", (row["job_id"],)).fetchone()[0], include_deleted=True
        )
        conv = H.conversation(c, msg["conversation_id"])
        actor = "bot:" + row["bot_id"]
        # A turn on a check subtask ran on the check's model, not the bot's (backend/check_models.py).
        # Decided by what the claim handed out: a check handed to another bot mid-turn still ran on the check's model.
        check_task, check = check_models.handed_out(c, aid)
        reply, held = None, False
        # Nothing is posted under a comment taken back mid-turn: the reply would stand where it was and could
        # restate it. The turn's own result is still recorded below.
        # A turn a carrier started answers the message it carries (reply_source): its sender, in its thread.
        source = reply_source(c, msg)
        carried = source is not None and source["id"] != msg["id"]
        # A turn's reply goes past the request guard: a certain-tier key in it that no grant scrubbed (scrub_attempt
        # takes out only values granted in the attempt) is kept as a mark, in the post and on the run alike, with one
        # audit row; the rest of the reply stays as written (backend/task_text_keys.py).
        if body.text:
            work = work_task_id(source, conv) if source is not None else None
            on = (H.task(c, work) or {}).get("id") if work else None
            on = on or (task_text_keys.task_of_thread(c, conv["id"]) if conv else None)
            kept = task_text_keys.mask_on_task(c, on, actor, body.text)
            if kept != body.text:
                body = body.model_copy(update={"text": kept})
        # Keep-warm turns are gone. One still out on a computer at the upgrade answers its hidden notice ("ok"): nothing
        # is posted for it, and its text stays on the run.
        kept_warm = row["purpose"] == "keep warm"
        if (
            body.text
            and not kept_warm
            and body.outcome == "completed"
            and msg["deleted_at"] is None
            and source is not None
            and source["deleted_at"] is None
        ):
            text, notices = split_runner_notices(body.text)
            already = c.execute(
                "SELECT id FROM messages WHERE sender_id=? AND in_reply_to IN (?,?)", (actor, msg["id"], source["id"])
            ).fetchone()
            # Tool sends need not name in_reply_to. Their authenticated mutation receipt,
            # unlike caller-supplied refs or matching historical text, proves this attempt sent it.
            same = c.execute(
                "SELECT m.id FROM idempotency i JOIN messages m "
                "ON m.id=coalesce(json_extract(i.response,'$.id'),json_extract(i.response,'$.message.id')) "
                "WHERE i.binding IS NULL AND i.actor=? AND i.operation IN (?,?,?) "
                "AND m.conversation_id=? AND m.sender_id=? AND m.body=?",
                (
                    actor + ":" + aid,
                    "/api/v2/messages",
                    "/api/v2/conversations/" + conv["id"] + "/messages",
                    "/api/v2/threads/" + conv["id"] + "/messages",
                    conv["id"],
                    actor,
                    text,
                ),
            ).fetchone()
            task = H.task(c, work_task_id(source, conv)) if work_task_id(source, conv) else None
            # A reply the turn already sent (a tool message) is not posted again; the rule check's verdict on the final
            # text still applies (held, the run keeps only the note), so `posting` decides only the post.
            posting = not already and not same
            if source["kind"] in ("say", "ask", "steer") or task:
                target = source["sender_id"]
                # A bot is answered only when it asked (a message flagged needs_action; an ask before step 6c), except
                # where the thread's wake rule chose to start this run for its message (a carrier): the loop guard,
                # not this rule, bounds bots answering bots there. The reply itself asks nothing back. A bot's
                # needs-action comment on a task only wakes the owner: the work on the task answers it, and posting
                # the run's text back would wake the commenter (bot_to_bot WAKES) on every nudge, a scheduled-only
                # lead included (Dev 606). Bots ask bots in a DM.
                source_refs = H._json(source.get("refs"), {})
                source_refs = source_refs if isinstance(source_refs, dict) else {}
                replyable = (
                    not str(target).startswith("bot:")
                    or source["kind"] == "ask"
                    or carried
                    or (bool(source_refs.get("needs_action")) and not source_refs.get("comment"))
                )
                own_check = False
                if target == H.TICO_ACTOR and task:
                    target = reply_target(source, conv, task)
                    # A check the bot filed for itself (check_models) answers into its own room: its requester is the
                    # bot, so the reply had nobody to go to and was dropped, yet it is the review the parent's turn
                    # reads (Nov 18: a codex check finished its task and its findings were only on the run).
                    own_check = bool(check and check_task == task["id"] and target == actor)
                    # A task in the bot's chat room always delivers, and so does one filed from a chat into
                    # its own room (H.task_from_chat). Any other dedicated task thread hears its owner's turn: on
                    # the open task; once the owner marked the work done; or, for a finished turn that came in after
                    # its lease lapsed, once the task was closed under it: no later turn will answer that room. On
                    # its own open task, a turn that already reached someone from that room (a ❓, a mention, a Reply)
                    # posts nothing more, wherever the room is; a plain comment reached nobody, so it answers nobody.
                    wrote = (
                        actor == task["owner_id"]
                        and task["status"] == "open"
                        and turn_wrote(c, aid, (conv or {}).get("id"), actor, reached=True)
                    )
                    if conv.get("kind") == "chat" or (
                        conv.get("task_id") == task["id"] and H.task_from_chat(c, task["id"])
                    ):
                        replyable = (target not in (H.TICO_ACTOR, actor) or own_check) and not wrote
                    else:
                        replyable = actor == task["owner_id"] and (
                            task["status"] == "done"
                            or (late and task["status"] == "closed")
                            or (task["status"] == "open" and not wrote)
                        )
                    # Woken by Tico on a task finished before it started, a turn that wrote nothing has no news: the
                    # person would only read "nothing changed" again. Its text stays on the run (Dev 359).
                    if posting and replyable and quiet_recheck(c, aid, body, task, msg):
                        replyable = False
                        H.event(
                            c,
                            H.TICO_ACTOR,
                            "reply.withheld",
                            aid,
                            {"bot": row["bot_id"], "task": task["id"], "to": target, "reason": "no_change"},
                        )
                    # Woken by Tico's notice alone, a turn whose text is for nobody (told_only) keeps it on the run.
                    elif posting and replyable and told_only(c, aid, msg, text, task, conv, actor):
                        replyable = False
                        H.event(
                            c,
                            H.TICO_ACTOR,
                            "reply.withheld",
                            aid,
                            {"bot": row["bot_id"], "task": task["id"], "to": target, "reason": "notice_only"},
                        )
                elif (
                    replyable
                    and task
                    and task["status"] == "open"
                    and (conv or {}).get("task_id") == task["id"]
                    and turn_wrote(c, aid, conv["id"], actor, reached=True)
                ):
                    # Any turn on an open task that already reached someone from its room (a ❓, a mention, a Reply)
                    # posts nothing more: an agent woken on a task never posts twice. A post that reached nobody (a
                    # plain comment with files) is no answer: the person who started the turn still gets one.
                    replyable = False
                # A turn a Stop reached after its task was closed (end_task_work) files its answer on the run
                # instead: the closed room takes no more posts from work that was stopped.
                if task and task["status"] == "closed" and row["stop_requested_at"]:
                    replyable = False
                # A reply the turn already sent is not posted again, but the person waiting still hears of a hold.
                reaches = replyable
                replyable = replyable and posting
                if target not in (H.TICO_ACTOR, actor) or own_check:
                    refs = {
                        "turn_id": aid,
                        **({"task": task["id"]} if task else {}),
                        **({"warnings": notices} if notices and msg["kind"] != "ask" else {}),
                    }
                    refused = False
                    try:
                        if replyable and privacy.make_page_actor(c, actor, msg) != target:
                            privacy.require_destination(
                                c, Identity(actor, "bot", attempt_id=aid), target, conv["id"], refs, source
                            )
                    except Problem as refusal:
                        if refusal.code != "privacy":
                            raise
                        refused = True
                        # The run is done; only its reply may not go here. The result stays on the
                        # run, which only the private task's own parties can read, and the person
                        # who expected the reply is told, with nothing from the task named.
                        if H.is_human(target):
                            H._write_message(
                                c,
                                H.TICO_ACTOR,
                                target,
                                f"{(H.bot(c, row['bot_id']) or {}).get('slug', row['bot_id'])} finished, but its reply drew on "
                                "a private task you can't read, so it was not posted here.",
                                conv,
                                "notice",
                                {"withheld": {"bot": row["bot_id"]}},
                                None,
                                None,
                            )
                    # The org rule check's verdict (backend/org_rule_check.py), whether the reply is posted now or
                    # waits on the run until Done: held, the run keeps only the note, never the reply.
                    rule_gate = None
                    if rule_check and not refused:
                        from . import org_rule_check

                        checked = (
                            rule_check
                            if target in rule_check["recipients"]
                            else {**rule_check, "outcome": "unchecked", "error": "target_changed"}
                        )
                        rule_gate = org_rule_check.apply(
                            c, checked, text, {"attempt": aid, "message": msg["id"], "text": body.text}, tell=True
                        )
                    if rule_gate and rule_gate.get("held"):
                        held = True
                        note = org_rule_check.held_note(c, actor, rule_gate["rule"])
                        if H.is_human(target) and reaches:
                            H._write_message(
                                c,
                                H.TICO_ACTOR,
                                target,
                                note,
                                conv,
                                "notice",
                                {
                                    "org_rule": {"hold": rule_gate["hold_id"], "bot": row["bot_id"]},
                                    **({"task": task["id"]} if task else {}),
                                },
                                None,
                                None,
                            )
                        body = body.model_copy(update={"text": note})
                        self.forget_held_reply(c, row, aid, conv["id"], note)
                        replyable = False
                    elif rule_gate and rule_gate.get("warn"):
                        text = org_rule_check.warned_text(rule_gate, text)
                        body = body.model_copy(update={"text": org_rule_check.warned_text(rule_gate, body.text)})
                    if replyable and not refused:

                        def post_reply():
                            # On a task's own thread the reply is the agent's session message (hubdb.session_stamp).
                            with H.session_of(actor, actor):
                                sent = self._say_reply(
                                    c, actor, target, text, conv, source, refs, body.parent_message_id, aid, carried
                                )
                            if sent:
                                self.stamp_reply(c, sent, row, aid, source)
                                if rule_gate and rule_gate.get("breaks"):
                                    from . import rule_breaks

                                    # A Warn rule's break is asked on the reply it was about, on its task or chat.
                                    rule_breaks.link(
                                        c, rule_gate, message=str(sent.get("id") or ""), task=task["id"] if task else ""
                                    )
                            return sent

                        # A paused or quarantined bot's full held queue withholds only this answer: the run is
                        # still done, its text kept on the attempt, so the runner's completion is not refused.
                        reply, full = H.unless_queue_full(c, post_reply)
                        if full:
                            H.event(
                                c,
                                H.TICO_ACTOR,
                                "reply.withheld",
                                aid,
                                {
                                    "bot": row["bot_id"],
                                    "to": target,
                                    "reason": "queue_full",
                                    **({"task": task["id"]} if task else {}),
                                },
                            )
                    if rule_gate and rule_gate.get("breaks"):
                        from . import rule_breaks

                        # A reply not posted (already sent, refused, a full queue) keeps no break: its first line
                        # would outlive the only message whose readers may read it.
                        rule_breaks.unposted(c, rule_gate)
            # A reply that opens with ❓ was meant as a question, but typed words mark nothing: kept on the run or
            # posted plain, nobody's Needs you shows it. Its bot is woken once to ask with a real ❓.
            if task and not held:
                from . import question_marks

                question_marks.unasked_reply(c, aid, actor, task["id"], text, posted=reply is not None, woken_by=msg)
        if check and body.outcome == "completed" and not held and not kept_warm:
            check_unanswered(c, aid, actor, check_task, check, body, reply)
        # Quota is a terminal provider pause even when it happens halfway through fallback work. Reuse the
        # restart safety judgement: local work may continue, while used OKs and outside actions stay held.
        failure = None
        source_pause = False
        worked = False  # set only when source_pause is; read only under it
        quota_acted = False
        notice_only = False
        if body.outcome in ('failed', 'interrupted') and not row['stop_requested_at']:
            failure = run_failures.classify(c, aid, body)
            errors = limit_errors(c, aid)
            notice_only = only_a_notice(c, aid, row, body)
            if notice_only and body.continues and errors and all(login_holds.capacity(e) for e in errors):
                # The runner took the busy notice for work and kept the thread; the turn never ran, so it just waits.
                body = body.model_copy(update={'limited': True, 'continues': False})
            if (
                body.limited
                and not any(gateway.run_code(e) for e in errors)
                and not (errors and all(login_holds.capacity(e) for e in errors))
            ):
                job = c.execute('SELECT * FROM jobs WHERE id=?', (row['job_id'],)).fetchone()
                facts = retry_facts(c, job, row['started_at'], H.now())
                quota_acted = bool(facts['consumed'] or outside_actions(c, job, row['started_at'], H.now()))
                source_pause = not quota_acted
                if source_pause:
                    worked = (
                        not notice_only
                        and c.execute(
                            "SELECT 1 FROM attempt_events WHERE attempt_id=? AND kind IN ('tool','message','delta') LIMIT 1",
                            (aid,),
                        ).fetchone()
                    )
                    body = body.model_copy(
                        update={'outcome': 'interrupted' if worked else body.outcome, 'retryable': True}
                    )
        # A turn on a full Claude login refused its sign-in because the login rotated under it (another computer's
        # refresh revoked its access token before its file was rewritten): no failure and no Reconnect. It goes back in
        # the queue and its next turn continues its session on the new token (backend/claude_login.py `gap`).
        token_gap = (
            body.outcome == "failed"
            and body.auth_rejected is not None
            and not row["stop_requested_at"]
            and claude_login.gap(c, aid, body.auth_rejected.runtime)
        )
        if token_gap:
            body = body.model_copy(update={"outcome": "interrupted", "auth_rejected": None, "retryable": True})
        c.execute(
            "UPDATE attempts SET state=?,finished_at=?,final_text=?,result=? WHERE id=?",
            (
                body.outcome,
                H.now(),
                body.text,
                encode(
                    {
                        **body.model_dump(exclude={"load_snapshot"}),
                        **(
                            {"source_continuation": stored_source}
                            if stored_source and not body.source_continuation
                            else {}
                        ),
                        **({"planned_hand_back": True} if planned and body.yielded and not skipped else {}),
                        **({'source_pause': 'quota'} if source_pause else {}),
                        **({"token_gap": True, "lease_continue": True} if token_gap and row["thread_id"] else {}),
                        **({"check": check["runtime"]} if check else {}),
                        # A held reply's marker: its capture is never taken again (attempt_capture).
                        **({"held_reply": True} if held else {}),
                        # The claim ran it on the Gateway, not the runtime the bot is set to, because that runtime
                        # is not signed in on its computer (models_preset.on_gateway): the runner made no hop of its
                        # own, so this is what tells Runs and Health that it ran on something else.
                        **(
                            {"waiting_for_sign_in": unsigned}
                            if (unsigned := gateway_connection.handed(c, aid).get("waiting_for_sign_in"))
                            else {}
                        ),
                    }
                ),
                aid,
            ),
        )
        task_reads.run_moved(c, aid)
        quota_continue = bool(source_pause and not body.fallback and row['thread_id'] and worked)
        if quota_continue:
            c.execute("UPDATE attempts SET result=json_set(result,'$.quota_continue',json('true')) WHERE id=?", (aid,))
        if body.outcome == "completed":
            H.notes_settle(c, aid)  # read for good; a failed or interrupted run gives its notes back
        from .performance import stamp_attempt

        stamp_attempt(c, aid, row["runner_id"], "end", body.load_snapshot)
        # A usage-limited turn did nothing and had no effects, so the job goes back in the
        # queue however often it happens; the bot cools off (claim() honours the window) and
        # a third limit in a row waits longer and tells a person in Needs attention. Only
        # interrupted or failed work, which may have acted, is held for review.
        # A turn a person stopped is over by their choice: nothing to retry and nothing to review.
        stopped = bool(row["stop_requested_at"]) and body.outcome != "completed" or skipped
        # A quarantine's Stop is no choice to drop the work: what it held back waits for review, not canceled.
        held_back = bool(benched) and not quarantine_stops.requeues(c, row)
        # A provider limit inside any error is the usage limit's, whatever the runner flagged; a prompt too large to
        # send starts the next run in a fresh session (backend/run_failures.py).
        if body.outcome == "failed" and not stopped:
            H.hook(
                c,
                "bot.run_failed",
                row["bot_id"],
                lambda: {
                    "bot": row["bot_id"],
                    "run_id": aid,
                    "error_class": failure if isinstance(failure, str) else None,
                },
                H.TICO_ACTOR,
                revision=aid,
            )
        limited = body.outcome != "completed" and body.limited and not stopped
        # A model at capacity (backend/login_holds.py capacity) is a busy moment, not the login's quota: kept with the
        # run, so Health and a check's next model never count it as quota. Only a refusal before the bot did anything
        # is a turn that never ran; after a message or a tool it may have acted, and a replay could repeat that, so it
        # is saved for review like any other failed run, whatever an older runner reported.
        errors = limit_errors(c, aid)
        busy = (
            body.outcome != "completed"
            and not stopped
            and bool(errors)
            and all(login_holds.capacity(error) for error in errors)
        )
        busy_acted = (
            busy
            and not notice_only
            and c.execute(
                "SELECT 1 FROM attempt_events WHERE attempt_id=? AND kind IN ('message','tool') LIMIT 1", (aid,)
            ).fetchone()
            is not None
        )
        # Unless the runner kept its thread (`continues`): then the job goes back in the queue, and after the capacity
        # hold its next turn continues that thread, which knows what it did. Once only: a continuation the model's
        # capacity stops again is held for review, even before it acts (capacity_continuation).
        continuing = continuation_thread(c, row["job_id"])
        repeated_capacity = busy and bool(continuing)
        continues = busy_acted and body.continues and bool(row["thread_id"]) and not continuing
        if busy and (body.limited or continues):
            c.execute(
                "UPDATE attempts SET result=json_set(result,'$.limit_source',json(?)) WHERE id=?",
                (encode({"kind": login_holds.CAPACITY_KIND, "notice": errors[0][:300]}), aid),
            )
        if continues:
            # Recorded as the capacity limit it is, so the bot's cooldown (last_limit) holds the job for the wait.
            c.execute(
                "UPDATE attempts SET result=json_set(result,'$.limited',json('true'),"
                "'$.capacity_continue',json('true')) WHERE id=?",
                (aid,),
            )
        source = body.source_continuation
        saved_source = (
            (source_pause or continues)
            and source
            and body.fallback
            and source.harness == body.fallback
            and not notice_only
        )
        if saved_source:
            c.execute("UPDATE attempts SET result=json_set(result,'$.source_continue',json('true')) WHERE id=?", (aid,))
        limited = limited and not busy_acted or continues
        if repeated_capacity:
            limited = False
            c.execute("UPDATE attempts SET result=json_set(result,'$.limited',json('false')) WHERE id=?", (aid,))
        # A limit its fallback could not take over is the limit's too (hop_failed): queued again to wait for the reset,
        # never held for a person, and recorded as a limit so the cooldown and the login's hold read it.
        hopped = (
            not limited
            and not stopped
            and not check
            and hop_failed(c, aid, body, row["started_at"] or row["created_at"], H.now())
        )
        if hopped:
            limited = True
            c.execute(
                "UPDATE attempts SET result=json_set(result,'$.limited',json('true'),"
                "'$.fallback_failed',json('true')) WHERE id=?",
                (aid,),
            )
        # Same reasoning, different cause: the runner reports `retryable` when the runtime was
        # refused before the turn began because it could not renew its own sign-in, and only
        # when that turn produced no message and used no tool. Nothing happened, so requeue it
        # rather than blocking the bot behind an uncertain job until a person clears it.
        retryable = body.outcome != "completed" and body.retryable and not limited and not stopped
        yielded = body.outcome == "interrupted" and body.yielded and not stopped
        voice_restart = (
            body.outcome == "interrupted"
            and not stopped
            and (yielded or body.text == RESTART_TEXT)
            and CH.calls().recover(c, row)
        )
        # The general case of the same thing: a turn that failed having streamed nothing at all,
        # no text, no tool, no token count, only the runtime's own error. When a runtime
        # answered every turn of several bots with "Internal error" at the first event, the
        # jobs it left `uncertain` held those bots until a person cleared each one. Nothing ran,
        # so it goes back in the queue; a job that fails this way NO_EFFECT_TRIES times is not
        # unlucky but broken, and waits for a person as before.
        # Codex and Claude never report their tool calls, so for them silence is only evidence
        # together with speed: the Grok failures came back within a second or two of starting.
        # A run whose Tico model (its own, or the fallback it names) the Tico AI Gateway refused ends with the Gateway's
        # code (clients/gateway.py): asking again gets the same answer for a refusal of the request as sent, and an
        # unavailable model is worth a retry.
        tico_code, tico_error = "", ""
        if body.outcome == "failed" and not stopped and body.auth_rejected is None:
            tico_error = next((error for error in limit_errors(c, aid) if gateway.run_code(error)), "")
            if tico_error and gateway_connection.ran_tico(gateway_connection.handed(c, aid), body):
                tico_code = gateway.run_code(tico_error)
        # What the claim handed the turn, not what the bot is set to now: whether it started on a Tico model, and
        # whether a Tico model ended it. Its limit, or its success, is the Gateway login's (login_holds.after_turn).
        gateway_handed = gateway_connection.handed(c, aid)
        started_gateway = gateway_connection.is_tico(gateway_handed.get("model"))
        ran_gateway = gateway_connection.ran_tico(gateway_handed, body)
        gateway_connection.forget(c, aid)
        silent = False
        # A continuation already acted in its earlier turn: a quiet missing-session failure is held, never retried.
        if body.outcome == "failed" and not limited and not retryable and not stopped and not continuing:
            kinds = {r[0] for r in c.execute("SELECT DISTINCT kind FROM attempt_events WHERE attempt_id=?", (aid,))}
            tries = retry_attempts(c, row["job_id"])
            quick = (row["started_at"] or row["created_at"]) >= H.shift(H.now(), seconds=-NO_EFFECT_WITHIN)
            silent = (
                (kinds <= SILENT_KINDS or notice_only)
                and (quick or tico_code == gateway.UNAVAILABLE)
                and tries < NO_EFFECT_TRIES
                and tico_code not in gateway.FINAL
                # A request the harness said fails the same way again (an HTTP 413) is not retried for its silence.
                and not run_failures.terminal(body)
            )
            if silent and not notice_only and positive_effect(c, aid, body):
                silent = False
        # A refused key or sign-in blocks this profile until its credential changes.
        # Only runs with no evidence of actions may wait queued rather than held for review.
        rejected = body.outcome == "failed" and body.auth_rejected is not None and not stopped
        if retryable and body.subscription_unavailable:
            from .repositories import save_metadata

            config = c.execute(BS.ONE_SQL, (row['bot_id'],)).fetchone()
            config = json.loads(config[0]) if config else {}
            primary_runtime = providers.bot_choice(c, self.store.settings, config)[0]
            save_metadata(
                c,
                f"subscription-unavailable:{row['bot_id']}",
                {
                    **body.subscription_unavailable.model_dump(),
                    "runner_id": row["runner_id"],
                    "primary_runtime": primary_runtime,
                    "primary_harness": config.get("harness"),
                },
            )
        # A refused sign-in invalidates readiness even mid-turn. Model output or tools
        # mean the run may have acted; signing in cannot make replay safe.
        rejected_acted = (
            rejected
            and c.execute(
                "SELECT 1 FROM attempt_events WHERE attempt_id=? AND kind IN ('delta','message','tool','tokens') LIMIT 1",
                (aid,),
            ).fetchone()
            is not None
        )
        if rejected:
            silent = False
        # What the bot says about a run the Gateway refused, in its words rather than as a crash.
        refused = (
            gateway.run_status(tico_code, tico_error) if tico_code and not (limited or retryable or rejected) else ""
        )
        reset_wait = not stopped and not check and empty_fallback_interruption(c, self.store.settings, row, body)
        if reset_wait:
            # Do not try this empty fallback again in the same primary hold window.
            hold = own_login_hold(c, self.store.settings, row['bot_id'])
            config_row = c.execute(BS.ONE_SQL, (row['bot_id'],)).fetchone()
            hold.setdefault('failed_fallback', {})[row['bot_id']] = fallback_mark(json.loads(config_row[0] or '{}'))
            login_holds._save(c, hold)
        timeout_cut = run_limit_minutes(c, aid)
        requeue = (
            not rejected_acted if rejected else limited or retryable or silent or yielded or reset_wait or voice_restart
        )
        keep_session = burst and (
            stored_source
            or saved_source
            or continues
            or source_pause
            and worked
            or (body.yielded or token_gap)
            and row["started_at"]
        )
        recovery = (
            compute_pool.hold_for_recovery(c, row, checkout=checkout, session=bool(keep_session))
            if checkout or (not stopped and keep_session)
            else False
        )
        if recovery:
            requeue = False
        if timeout_cut:
            requeue = False  # every run-budget cut goes through the same effect and consecutive-cut judgement
        if quota_acted or (
            body.outcome == 'interrupted' and body.primary_held and body.fallback and not (reset_wait or source_pause)
        ):
            requeue = False  # a yield or limit flag cannot turn unknown fallback effects into a safe retry
        if repeated_capacity:
            requeue = False
        no_copy = no_copy and not stopped  # (above) ended, not queued again nor left for auto_reconcile to resume
        if no_copy:
            requeue = False
        c.execute(
            "UPDATE jobs SET state=? WHERE id=?",
            (
                "completed"
                if body.outcome == "completed"
                else "uncertain"
                if held_back or recovery
                else "queued"
                if benched
                else "canceled"
                if stopped or no_copy
                else "queued"
                if requeue
                else "uncertain",
                row["job_id"],
            ),
        )
        if benched and not (held_back or recovery) and body.outcome != "completed":
            quarantine_stops.requeue(c, row, H.now()[11:16])
        if tico_code == gateway.NOT_ISOLATED and not requeue:
            # Held as it is: never started, so `auto_reconcile` would resume it onto the same runner each sweep. It
            # waits for a person to move the bot or change its model, then retry or dismiss it.
            H.event(c, H.TICO_ACTOR, "job.held", aid, {"job_id": row["job_id"], "tools": [], "reason": tico_code})
        live_ref = (msg.get("refs") or {}).get("live_meeting")
        if (
            isinstance(live_ref, dict)
            and msg.get("sender_id") == H.TICO_ACTOR
            and msg.get("recipient_id") == "bot:" + row["bot_id"]
        ):
            if live_ref.get("voice_call"):
                CH.calls().finish_voice(c, live_ref["meeting_id"], aid)
            else:
                CH.calls().complete_turn(
                    c,
                    live_ref.get("meeting_id"),
                    live_ref.get("turn_id"),
                    row["bot_id"],
                    body.text if body.outcome == "completed" else "",
                    body.outcome,
                    requeued=requeue,
                    attempt_id=aid,
                    may_have_acted=(
                        body.outcome == "completed"
                        and not (body.text or "").strip()
                        and (
                            positive_effect(c, aid, body)
                            or any(call["tool"] not in READ_ONLY_TOOLS for call in recorded_tools(c, aid))
                        )
                    ),
                    failure=PRIVATE_COPY_FAILURE if no_copy else None,
                    runner_id=row["runner_id"],
                )
        turn_task = work_task_id(msg, conv)
        for incoming in c.execute(
            "SELECT i.message_id,m.kind FROM attempt_inputs i "
            "JOIN messages m ON m.id=i.message_id WHERE i.attempt_id=?",
            (aid,),
        ).fetchall():
            message = H.message(c, incoming["message_id"], include_deleted=True)
            if message["deleted_at"]:
                # Taken back mid-turn: nothing is left to answer, defer or hold for review, so its job ends with
                # the turn. A deleted comment's queued job is canceled the same way (H.task_comment_delete).
                c.execute(
                    "UPDATE jobs SET state=? WHERE message_id=?",
                    ("completed" if body.outcome == "completed" else "canceled", incoming["message_id"]),
                )
                continue
            task_id = work_task_id(message, H.conversation(c, message["conversation_id"]))
            deferred = False
            if task_id and task_id != turn_task:
                task = H.task(c, task_id)
                outcome = c.execute(
                    "SELECT 1 FROM history_events WHERE subject_type='task' AND subject_id=? AND actor_id=? "
                    "AND created_at>=? AND (kind='note' OR (kind='move' AND new IN "
                    "(SELECT id FROM stages WHERE kind IN ('done','closed')))) LIMIT 1",
                    (task_id, actor, row["started_at"] or row["created_at"]),
                ).fetchone()
                deferred = bool(task and task["status"] in H.ACTIVE_STATUSES and not outcome)
            state = (
                "queued"
                if deferred
                else "completed"
                if body.outcome == "completed"
                else "uncertain"
                if held_back
                else "queued"
                if benched
                else "canceled"
                if stopped
                else "queued"
                if requeue
                else "uncertain"
            )
            c.execute(
                "UPDATE jobs SET state=?,attempt_id=CASE WHEN ? THEN NULL ELSE attempt_id END WHERE message_id=?",
                (state, deferred, incoming["message_id"]),
            )
        slotted = card_slot.of(c.execute("SELECT slot FROM jobs WHERE id=?", (row["job_id"],)).fetchone())
        if body.outcome == "completed" and not slotted:  # a card slot's run settles its own job alone
            # Notices that queued in this turn's conversation before it was claimed were in the
            # room page it was given, so the turn has read them. Leaving their jobs queued costs
            # one more run each to read the same thing again: a bot could accumulate
            # dozens of Slack digests and hourly occurrences stacked this way. A bot's chat
            # room carries notices for many tasks, so only the ones about this turn's own task
            # (or, for a turn with no task, the ones about none) count as read.
            turn_task = work_task_id(msg, conv)
            # A task's turn is more than news: unless this run was one, it keeps its own run (inputs).
            works = stage_wake(msg.get("refs"))
            for extra in c.execute(
                "SELECT j.id,j.message_id FROM jobs j JOIN messages m ON m.id=j.message_id "
                "WHERE j.bot_id=? AND j.state='queued' AND m.kind='notice' AND j.slot IS NULL "
                "AND m.conversation_id=? AND m.created_at<=? AND j.id<>?",
                (row["bot_id"], conv["id"], row["created_at"], row["job_id"]),
            ).fetchall():
                queued = H.message(c, extra["message_id"])
                if work_task_id(queued, conv) != turn_task or (stage_wake(queued.get("refs")) and not works):
                    continue
                c.execute("UPDATE jobs SET state='completed',attempt_id=? WHERE id=?", (aid, extra["id"]))
                H.mark_delivered(c, H.TICO_ACTOR, extra["message_id"])
                H.event(c, H.TICO_ACTOR, "job.coalesce", extra["id"], {"attempt_id": aid, "job_id": row["job_id"]})
        # A push from the task's worktrees is the run acting too, though only its runner saw it.
        run_triggers.pushed(c, aid, row["runner_id"], body.pushes)
        run_triggers.rotation(c, aid, body.rotated)
        run_triggers.session(c, aid, body.session)
        run_triggers.notes(c, aid, body.notes)
        # The runner's notices (a file left out of the commit) are shown beside the reply, not as the turn's summary.
        H.turn_finish(
            c,
            H.TICO_ACTOR,
            aid,
            exit_code=body.outcome,
            summary=split_runner_notices(body.text)[0][:2000],
            usage=self.run_usage(c, row, body),
            usage_reason=self.no_usage_reason(body),
        )
        from . import automations

        automations.turn_done(c, row, body.outcome, body.text)  # an automation that started this turn is charged it
        from . import counsel

        # The Rules Owner's completed turn on a document's read task finishes that task.
        counsel.turn_done(c, row, "stopped" if stopped else body.outcome, work_task_id(msg, conv), body.text)
        # The checkpoint goes on the task whose session the turn ran in: a subtask's turn runs in its session
        # root's lane (`task:<root>`, set at claim), so it checkpoints that root, never the subtask, even if
        # the subtask moved during the turn. A lane naming a task this bot does not own checkpoints nothing.
        turn_task_id = work_task_id(msg, conv)
        lane_task = row["lane"][len("task:") :] if turn_task_id and str(row["lane"] or "").startswith("task:") else ""
        if lane_task and lane_task != turn_task_id:
            root = H.task(c, lane_task)
            checkpoint_task = root if root and root["owner_id"] == "bot:" + row["bot_id"] else None
        else:
            checkpoint_task = H.task(c, turn_task_id) if turn_task_id else None
        if checkpoint_task:
            bot_config = c.execute(BS.ONE_SQL, (row["bot_id"],)).fetchone()
            # The followed config, as the turn's runner keyed it (a branch's session keys come from its original).
            from .shared_bots import follow

            followed_config = follow(c, row["bot_id"], json.loads(bot_config[0]) if bot_config else {})
            own = (
                sessions.session_key(
                    followed_config,
                    row["bot_id"],
                    checkpoint_task["id"],
                    conv["id"],
                    task_private=H.task_private(c, checkpoint_task),
                )
                == "task:" + checkpoint_task["id"]
            )
            # Only a turn in the task's own session leaves a checkpoint: a shared bot thread carries
            # other tasks. And a session that once took in another private task may carry it in every
            # later turn, even one that does not, so that task never gets a checkpoint again (a private
            # subtask worked in its root's session counts as another task here).
            if not own or checkpoint_task.get("checkpoint_blocked"):
                checkpoint_task = None
            elif not checkpoint_safe(c, aid, checkpoint_task):
                c.execute("UPDATE tasks SET checkpoint_blocked=1 WHERE id=?", (checkpoint_task["id"],))
                checkpoint_task = None
        # A turn that only said why it stopped leaves the task where it stood: its line is no place to pick the work up
        # from, and a checkpoint would have the legacy same-state rule hold stall and status checks on it.
        if (
            (body.outcome == "completed" or yielded or source_pause)
            and not notice_only
            and body.text
            and checkpoint_task
        ):
            # Where the task stood after this turn: a later turn that cannot resume this session
            # starts from it (runner prompt). It is not the task's activity, so `updated_at` stays.
            started = (
                c.execute(
                    "SELECT created_at FROM attempts WHERE id=? AND (job_id IS NULL OR trigger IS NOT NULL)", (aid,)
                ).fetchone()
                or [None]
            )[0]
            c.execute(
                "UPDATE tasks SET checkpoint=?,checkpoint_at=?,checkpoint_by_id=?,checkpoint_state=? WHERE id=?",
                (
                    split_runner_notices(body.text)[0].strip()[:CHECKPOINT_CHARS],
                    H.now(),
                    actor,
                    wake_rules.settled_state(c, checkpoint_task, row["bot_id"], started, aid) if started else None,
                    checkpoint_task["id"],
                ),
            )
        usage_limits.after_run(c, row["bot_id"], self.store.settings.owner_email)
        finance_run_ended(c, row["job_id"], aid)
        config = c.execute(BS.ONE_SQL, (row["bot_id"],)).fetchone()
        runtime, model = providers.bot_choice(c, self.store.settings, json.loads(config[0]) if config else {})
        # A turn on the bot's task model ran on that model (backend/task_models.py): its usage and limit are that login's.
        ran = None if check else task_models.handed_out(c, aid)
        if check:
            runtime, model = check["runtime"], check["model"]
        elif ran:
            runtime, model = ran["runtime"], ran["model"]
        # The bot was moved to another model while this turn ran on the old one: its limit is not the new model's login.
        # A move to another model on the same runtime keeps the login, so the turn's limit is the login's either way.
        # A task-model turn did not run on the bot's own model, so a move of that model says nothing about it.
        superseded = (
            not check
            and not ran
            and ran_another_model(c, self.store.settings, row)
            and row["handed_runtime"] != runtime
        )
        if row["thread_id"] and body.tokens_in is not None:
            c.execute(
                "UPDATE bot_sessions SET tokens_in=?,updated_at=? WHERE bot=? AND runtime=? AND model=? AND thread_id=?",
                (int(body.tokens_in), H.now(), row["bot_id"], runtime, model, row["thread_id"]),
            )
        login_hold = {}
        if not check and not superseded and not stopped and (limited or body.outcome == "completed"):
            # The Tico AI Gateway's cap, rate limit and pause for want of credit hold the Gateway's one login, for its
            # own wait (login_holds.gateway_until), never the computer's.
            login_hold = login_holds.after_turn(
                c,
                row["runner_id"],
                row["bot_id"],
                "",
                runtime,
                body,
                aid,
                H.now(),
                hopped=fallback_mark(json.loads(config[0] or "{}") if config else {}) if hopped else None,
                primary_gateway=started_gateway,
                ended_gateway=ran_gateway,
            )
        elif check and not stopped and (limited or body.outcome == "completed"):
            # A check's own schedule stays its own (check_models.hold below), but a company subscription it signed in
            # with is one login on every computer given it: its limit holds it there too, and a check that worked on it
            # clears it.
            login_holds.after_turn(
                c,
                row["runner_id"],
                row["bot_id"],
                "",
                runtime,
                body,
                aid,
                H.now(),
                subscriptions_only=True,
                primary_gateway=started_gateway,
                ended_gateway=ran_gateway,
            )
        paid_next = None
        exhausted_sub = None
        if not check and not ran and not superseded and not stopped and limited:
            from .shared_bots import follow

            exhausted_sub = model_subscriptions.handed(c, aid, runtime)
            bot_cfg = follow(c, row["bot_id"], json.loads(config[0] or "{}") if config else {})
            filled_cfg = providers.fill(providers.load(c, self.store.settings), bot_cfg)
            place = c.execute(PLACE_SQL, (row["bot_id"],)).fetchone()
            runner_row = c.execute(
                RUNNER_SQL, (place["runner_id"] if place and place["runner_id"] else row["runner_id"],)
            ).fetchone()
            paid_next = (
                agent_subscriptions.for_runner(c, runner_row, row["bot_id"], filled_cfg, enforce_live_limit=False)
                if runner_row is not None
                else agent_subscriptions.resolve(c, row["bot_id"], runtime, model, enforce_live_limit=False)
            )
        pool_failover = bool(
            paid_next is not None
            and paid_next.subscription is not None
            and (not exhausted_sub or paid_next.subscription["id"] != exhausted_sub["subscription_id"])
        )
        wait_hold = login_hold
        if paid_next is not None and paid_next.subscription is None and paid_next.until:
            earliest_iso = login_holds._iso(paid_next.until)
            held_row = (
                login_holds.get(c, "", login_holds.subscription_login(paid_next.held_subscription), runtime)
                if paid_next.held_subscription
                else {}
            )
            wait_hold = held_row if held_row else {"until": earliest_iso, "reset": True}
        if reset_wait or unstarted and body.primary_held and body.limited and not body.fallback:
            # The primary's hold keeps the bot off that fallback until it ends (`failed_fallback`, `stuck`).
            login_hold = (
                note_reset_wait(
                    c,
                    row,
                    own_login_hold(c, self.store.settings, row['bot_id']),
                    'No fallback could take this claim; waiting for the primary login reset.',
                )
                or login_hold
            )
        if (
            source_pause
            and not recovery
            and wait_hold
            and not pool_failover
            and (
                quota_continue
                or body.fallback
                or not fallback_choice(
                    c,
                    self.store.settings,
                    row['runner_id'],
                    row['bot_id'],
                    json.loads(config[0] or '{}') if config else {},
                )
            )
        ):
            note_reset_wait(c, row, wait_hold, 'Provider quota paused this turn; continue its saved session at reset.')
        # A turn signed in with a company subscription: a refusal is that subscription's, never the computer's login.
        subscription = (
            model_subscriptions.turn_rejected(
                c,
                self.store.settings,
                aid,
                row["bot_id"],
                body.auth_rejected.runtime,
                body.auth_rejected.reason,
                turn_task_id,
            )
            if rejected
            else None
        )
        if rejected:
            if not subscription:
                self.mark_rejected(
                    c,
                    row["runner_id"],
                    body.auth_rejected.runtime,
                    body.auth_rejected.reason,
                    body.profile_used,
                    row["bot_id"],
                )
            H.event(
                c,
                H.TICO_ACTOR,
                "attempt.auth_rejected",
                aid,
                {
                    "bot": row["bot_id"],
                    "runtime": body.auth_rejected.runtime,
                    "reason": body.auth_rejected.reason,
                    **({"subscription": subscription["id"]} if subscription else {}),
                },
            )
            link = verify_link(c, aid)
            refused_by = body.auth_rejected.runtime if body.auth_rejected else ""
            if link is not None:
                # The account the login (or the company subscription it was handed) signs in with needs a person to
                # verify it: a card with the provider's link, and the task waits for them.
                reconnects.verify_needed(
                    c,
                    self.store.settings,
                    row["bot_id"],
                    row["runner_id"],
                    refused_by,
                    turn_task_id,
                    body.profile_used or "",
                    link,
                    subscription,
                )
            elif not subscription:
                # The task it ran for waits on a card for whoever signs the computer in (backend/reconnects.py).
                reconnects.login_refused(
                    c,
                    self.store.settings,
                    row["bot_id"],
                    row["runner_id"],
                    body.auth_rejected.runtime,
                    turn_task_id,
                    body.profile_used or "",
                )
        elif body.outcome == "completed" and not check and not body.fallback:
            # A run that completed on the bot's own login (not a fallback's) shows that profile's login works, or
            # the subscription it was handed.
            if given := model_subscriptions.handed(c, aid, runtime):
                model_subscriptions.turn_worked(c, aid, runtime)
                reconnects.turn_worked(c, row["runner_id"], runtime, subscription=given["subscription_id"])
            else:
                # A turn handed out before the bot was moved ran on the runtime it was handed (`superseded`).
                ran_on = (row["handed_runtime"] or runtime) if superseded else runtime
                reconnects.run_works(c, row["runner_id"], ran_on, body.profile_used or "")
        elif body.outcome == "completed":
            # A check, or the fallback, worked on its login (or subscription): a card asking to verify its account
            # ends. Their sign-in state is left as it was: a check's is not the bot's, a fallback's is the primary's.
            fell = (body.usage.segments or [body.usage])[-1] if body.usage and body.fallback else None
            fell_to = ((fell.runtime if fell else "") or body.fallback) if body.fallback else runtime
            given = model_subscriptions.handed(c, aid, fell_to)
            reconnects.turn_worked(
                c,
                row["runner_id"],
                fell_to,
                body.profile_used or "",
                given["subscription_id"] if given else "",
            )
        if body.fallback:
            # The runner ran this turn on the bot's fallback harness: countable here, and
            # named in Runs, so a primary that keeps failing is noticed. `primary_runtime` is what the bot is
            # set to and did not do the work; `model` is what did, when the runner counted it.
            fallback_ran = (body.usage.segments or [body.usage])[-1] if body.usage else None
            H.event(
                c,
                H.TICO_ACTOR,
                "attempt.fallback",
                aid,
                {
                    "bot": row["bot_id"],
                    "job_id": row["job_id"],
                    "primary_runtime": runtime,
                    "fallback": body.fallback,
                    "model": (fallback_ran.model or None) if fallback_ran else None,
                    "outcome": body.outcome,
                    **({"primary_limited": True} if body.primary_limited else {}),
                },
            )
        what = login_holds.CAPACITY_KIND if busy else "usage limit"
        if skipped:
            settle_status(c, row["bot_id"], "idle", "", claimed=row["created_at"])
            H.event(c, H.TICO_ACTOR, "attempt.skipped", aid, {"bot": row["bot_id"], "job_id": row["job_id"]})
        elif stopped:
            self.stopped(c, row, conv["id"], held=held_back)
        elif (
            limited
            and check
            and not model_subscriptions.handed(c, aid, check["runtime"])
            and not body.profile_used
            and (
                moved := check_models.move_on(
                    c, self.store.settings, row["bot_id"], check_task, check, row["runner_id"]
                )
            )
        ):
            # The computer's default login for the check's model is already out of quota (Health's
            # default_login_limited): retrying it every half hour only fails again, so the check's next turn runs
            # on its next check model at once, and goes back to its first when that login works again.
            hit = H.now()
            settle_status(
                c,
                row["bot_id"],
                "idle",
                f"{runtime} is out of quota on this computer's default login; the "
                f"check moved to {moved['runtime']} ({moved['model']}) at {hit[11:16]}",
                claimed=row["created_at"],
            )
            H.event(
                c,
                H.TICO_ACTOR,
                "attempt.check_moved",
                aid,
                {
                    "bot": row["bot_id"],
                    "job_id": row["job_id"],
                    "task_id": check_task,
                    "runtime": runtime,
                    "to_runtime": moved["runtime"],
                    "to_model": moved["model"],
                },
            )
        elif limited and check:
            # A check has no fallback, and its model's limit is not the bot's: hold the check alone, and leave
            # the bot's own work, its status and its Health finding to its own provider.
            hit = H.now()
            retry = H.shift(hit, seconds=reset_cooldown(c, aid, hit, LIMIT_COOLDOWN, body.limit_resets_at))
            check_models.hold(c, check_task, runtime, retry)
            settle_status(
                c,
                row["bot_id"],
                "idle",
                f"{runtime} {what} on a check at {hit[11:16]}; the check retries after {retry[:10]} {retry[11:16]} UTC",
                claimed=row["created_at"],
            )
            H.event(
                c,
                H.TICO_ACTOR,
                "attempt.check_limited",
                aid,
                {
                    "bot": row["bot_id"],
                    "job_id": row["job_id"],
                    "task_id": check_task,
                    "runtime": runtime,
                    "retry_after": retry,
                },
            )
        elif limited and ran:
            # The task model's limit is not the bot's: its login is held (after_turn above), the bot's chat, routines
            # and other work go on on its own model, and its next task turns run there until the hold ends.
            hit = H.now()
            retry = login_hold.get("until") or H.shift(
                hit, seconds=reset_cooldown(c, aid, hit, LIMIT_COOLDOWN, body.limit_resets_at)
            )
            settle_status(
                c,
                row["bot_id"],
                "idle",
                f"{runtime} {what} on the bot's task model at {hit[11:16]}; its "
                f"tasks run on its own model until {retry[:10]} {retry[11:16]} UTC",
                claimed=row["created_at"],
            )
            H.event(
                c,
                H.TICO_ACTOR,
                "attempt.task_model_limited",
                aid,
                {"bot": row["bot_id"], "job_id": row["job_id"], "runtime": runtime, "retry_after": retry},
            )
        elif limited and superseded:
            # Its work goes back in the queue and runs on the model the bot was moved to. When that model waits on
            # the same spent login or key, the bot stays Rate limited as the move left it (lift_after_model_change).
            if not model_change_hold(c, self.store.settings, row["bot_id"]):
                settle_status(
                    c,
                    row["bot_id"],
                    "idle",
                    f"The previous model hit its usage limit at {H.now()[11:16]}; queued work runs on the new model",
                    claimed=row["created_at"],
                )
            H.event(
                c,
                H.TICO_ACTOR,
                "attempt.limited_superseded",
                aid,
                {
                    "bot": row["bot_id"],
                    "job_id": row["job_id"],
                    "runtime": row["handed_runtime"] or runtime,
                    "to_runtime": runtime,
                },
            )
        elif limited and pool_failover:
            assert paid_next is not None and paid_next.subscription is not None
            hit = H.now()
            src = login_holds.source(c, aid, runtime, body, "", row["runner_id"])
            c.execute(
                "UPDATE attempts SET result=json_set(result,'$.limit_source',json(?)) WHERE id=?",
                (encode(src), aid),
            )
            exhausted_row = model_subscriptions.row(c, exhausted_sub["subscription_id"]) if exhausted_sub else None
            exhausted_name = exhausted_row["name"] if exhausted_row else runtime
            next_name = paid_next.subscription["name"]
            if requeue:
                focus = f"{exhausted_name} hit its usage limit at {hit[11:16]}; queued work continues on {next_name}"
                if (H.status(c, row["bot_id"]) or {}).get("state") == "limited":
                    relieve(
                        c, self.store.settings, H.TICO_ACTOR, row["bot_id"], "Pool switched to another plan", free=focus
                    )
                else:
                    settle_status(c, row["bot_id"], "idle", focus, claimed=row["created_at"])
            else:
                settle_status(
                    c,
                    row["bot_id"],
                    "crashed",
                    f"{exhausted_name} hit its usage limit at {hit[11:16]} after the run had acted; this run is saved for review",
                    claimed=row["created_at"],
                    stop=aid,
                )
            H.event(
                c,
                H.TICO_ACTOR,
                "attempt.limited_failover",
                aid,
                {
                    "bot": row["bot_id"],
                    "job_id": row["job_id"],
                    "runtime": runtime,
                    "from_subscription": exhausted_sub["subscription_id"] if exhausted_sub else "",
                    "to_subscription": paid_next.subscription["id"],
                    "requeued": requeue,
                },
            )
        elif limited:
            streak = limit_streak(c, row["bot_id"])
            hit = H.now()
            retry = wait_hold.get("until") or H.shift(hit, seconds=limit_cooldown(c, row["bot_id"]))
            src = {}
            if any(gateway.cap_reached(error) for error in limit_errors(c, aid)):
                # The Tico AI Gateway's monthly cap for the company's key (clients/gateway.py): said as it is.
                focus = (
                    f"{gateway.CAP_MESSAGE} at {hit[11:16]}: the gateway key has used this month's cap; "
                    f"retrying after {retry[:10]} {retry[11:16]} UTC"
                )
            elif tico_code == gateway.RATE_LIMITED:
                focus = f"Tico AI Gateway rate limited at {hit[11:16]}; retrying after {retry[:10]} {retry[11:16]} UTC"
            elif (
                gateway.out_of_credit(wait_hold.get("error"))
                if wait_hold
                else any(gateway.out_of_credit(error) for error in limit_errors(c, aid))
            ):
                # The turn ended on the company's credit, not a login's limit (login_holds.after_turn): its minute.
                focus = (
                    f"{gateway.PAUSED_MESSAGE} at {hit[11:16]}; trying Tico models again at {retry[11:16]} UTC, "
                    "or as soon as credit is added"
                )
            else:
                # Whose limit it was, from the turn's own notes (backend/login_holds.py source): primary or fallback,
                # which provider and login, and an API key's quota told apart from a plan's usage window. A fallback's
                # quota is never reported as the bot's own runtime's (Dev 279).
                profile = ""
                own = login_holds.get(
                    c, row["runner_id"], login_holds.canonical(c, row["runner_id"], profile, runtime), runtime
                )
                src = login_holds.source(
                    c, aid, runtime, body, profile, row["runner_id"], held=own if body.primary_held else None
                )
                parts = body.usage.segments if body.usage else []
                ran = (parts or [body.usage])[-1]
                if ran is not None:
                    # The model that returned the limit, for the run list (login_holds.failure_line).
                    # Only a segment of the source that returned it: a fallback that fails at once leaves the primary's
                    # segment last, and its model is not the fallback's.
                    if ran.model and (not parts or ran.runtime == src.get("runtime")):
                        src["model"] = ran.model
                # Kept with the run: its log and Health name this source after the bot's settings or the login's hold
                # change.
                c.execute(
                    "UPDATE attempts SET result=json_set(result,'$.limit_source',json(?)) WHERE id=?",
                    (encode(src), aid),
                )
                primary_until = ""
                if src["role"] == "fallback" and src.get("primary") in ("limited", "held"):
                    if (own.get("until") or "") > hit:
                        # Its own hold and its own retry time: the fallback's never moves it.
                        primary_until = f"{own['until'][11:16]} UTC" + (
                            "" if own["until"][:10] == hit[:10] else f" on {own['until'][:10]}"
                        )
                said = login_holds.label(src, at=hit[11:16], primary_until=primary_until)
                if src.get("kind") == login_holds.PAYMENT_KIND:
                    focus = login_holds.payment_words(c, src, retry)
                elif wait_hold.get("reset") or (
                    not wait_hold
                    and body.limit_resets_at
                    and provider_reset(last_limit(c, row["bot_id"]), H.parse_ts(hit))
                ):
                    focus = (
                        f"{said}; resumes at {retry[11:16]} UTC"
                        + ("" if retry[:10] == hit[:10] else f" on {retry[:10]}")
                        + " when it resets"
                    )
                else:
                    third = (wait_hold["streak"] if wait_hold else streak) >= LIMIT_STRIKES
                    focus = (
                        said
                        + (", third in a row" if third else "")
                        + f"; retrying after {retry[:10]} {retry[11:16]} UTC"
                    )
            H.status_set(c, H.TICO_ACTOR, row["bot_id"], state="limited", focus=focus)
            # Every limit restarts the cooldown; status_set keeps `since` while the state stays the same.
            c.execute("UPDATE bot_status SET changed_at=? WHERE bot=?", (hit, row["bot_id"]))
            H.event(
                c,
                H.TICO_ACTOR,
                "attempt.limited",
                aid,
                {
                    "bot": row["bot_id"],
                    "job_id": row["job_id"],
                    "runtime": runtime,
                    "streak": streak,
                    "retry_after": retry,
                    "provider_reset": bool(body.limit_resets_at),
                    **({"fallback_failed": body.fallback} if hopped else {}),
                    **({"source": {k: v for k, v in src.items() if k != "notice"}} if src else {}),
                },
            )
        elif busy_acted or repeated_capacity:
            when = "again on its continued thread" if repeated_capacity else "after the run had acted"
            settle_status(
                c,
                row["bot_id"],
                "crashed",
                f"{runtime} {login_holds.CAPACITY_KIND} at {H.now()[11:16]} {when}; this run is saved for review",
                claimed=row["created_at"],
                stop=aid,
            )
        elif rejected and any(gateway.key_refused(error) for error in limit_errors(c, aid)):
            settle_status(
                c,
                row["bot_id"],
                "idle" if requeue else "crashed",
                "The Tico AI Gateway key is not working. Save a new one in Settings > Providers",
                claimed=row["created_at"],
                stop=aid if not requeue else None,
            )
        elif rejected:
            settle_status(
                c,
                row["bot_id"],
                "idle" if requeue else "crashed",
                f"{body.auth_rejected.runtime} sign-in was rejected; "
                + (
                    f"reconnect {subscription['name']} in Settings > Providers"
                    if subscription and requeue
                    else "sign in on this computer to continue"
                    if requeue
                    else "this run is saved for review"
                ),
                claimed=row["created_at"],
                stop=aid if not requeue else None,
            )
        elif silent and tico_code == gateway.UNAVAILABLE:
            hit = H.now()
            tries = retry_attempts(c, row["job_id"])
            retry = H.shift(hit, seconds=GATEWAY_BACKOFF * 2 ** max(tries - 1, 0))
            # The Gateway is down for every Tico turn, not this bot's alone: its one login waits, then one probe.
            login_holds.record(
                c,
                row["runner_id"],
                login_holds.GATEWAY,
                login_holds.GATEWAY_RUNTIME,
                hit,
                attempt_id=aid,
                bot=row["bot_id"],
                error=tico_error,
                until=retry,
            )
            settle_status(
                c,
                row["bot_id"],
                "idle",
                f"{refused} ({hit[11:16]} UTC); the run is back in the queue and "
                f"retries after {retry[11:16]} UTC (try {tries} of {NO_EFFECT_TRIES})",
                claimed=row["created_at"],
            )
            H.event(
                c,
                H.TICO_ACTOR,
                "attempt.no_effect_retry",
                aid,
                {"bot": row["bot_id"], "job_id": row["job_id"], "runtime": runtime, "retry_after": retry},
            )
        elif silent:
            settle_status(
                c,
                row["bot_id"],
                "idle",
                f"{refused} ({H.now()[11:16]} UTC); the run is back in the queue"
                if refused
                else f"{runtime} failed before the run began at {H.now()[11:16]} UTC; the run is back in the queue",
                claimed=row["created_at"],
            )
            H.event(
                c,
                H.TICO_ACTOR,
                "attempt.no_effect_retry",
                aid,
                {"bot": row["bot_id"], "job_id": row["job_id"], "runtime": runtime},
            )
        elif reset_wait:
            settle_status(
                c,
                row['bot_id'],
                'limited',
                f"Fallback ended without output; queued work resumes at {hold['until'][11:16]} UTC",
                claimed=row['created_at'],
            )
        elif voice_restart:
            settle_status(c, row["bot_id"], "idle", "Resuming the call", claimed=row["created_at"])
        elif yielded:
            # Paused for an update: it is back in the queue and continues next, so the bot is idle with the pause
            # line, not crashed until the continuation starts.
            from .run_diagnostics import paused

            settle_status(
                c,
                row["bot_id"],
                "idle",
                paused(c, aid, "interrupted", '{"yielded": true}', row["stop_requested_at"]),
                claimed=row["created_at"],
            )
        elif retryable:
            # Not a crash and not a limit: the box's sign-in lapsed. Say so plainly, leave the
            # bot claimable, and let the requeued job run again as soon as it is handed out.
            settle_status(
                c,
                row["bot_id"],
                "idle",
                f"{runtime} sign-in could not be renewed at {H.now()[11:16]} UTC; the run is back in the queue",
                claimed=row["created_at"],
            )
            H.event(
                c,
                H.TICO_ACTOR,
                "attempt.sign_in_retry",
                aid,
                {"bot": row["bot_id"], "job_id": row["job_id"], "runtime": runtime},
            )
        else:
            # Only this run's outcome decides. A run held from earlier keeps its own "saved for
            # later" item in Health until reviewed; counting it here turned every clean run after
            # it into a crash, so a working bot looked broken.
            healthy = body.outcome == "completed"
            settle_status(
                c,
                row["bot_id"],
                "idle" if healthy else "crashed",
                ""
                if healthy
                else f"{refused}. This run is saved for later"
                if refused
                else "One run stopped; saved for later",
                claimed=row["created_at"],
                stop=aid if not healthy else None,
            )
        # A Gateway outage holds the Gateway's login for its doubling wait and is Tico's, not the bot's: no run backoff.
        outage = silent and tico_code == gateway.UNAVAILABLE
        self.account_failure(
            c,
            row,
            body,
            aid,
            conv,
            failure,
            counts=not (stopped or limited or busy or yielded or outage or voice_restart or recovery),
        )
        if not stopped and timeout_cut:
            self.auto_reconcile(c, attempt_id=aid)
        compute_pool.settle(c, row)
        if voice_closed:
            return CH.CLOSED_COMPLETION.copy()
        return {
            **({"burst_complete": True} if burst else {}),
            "attempt_id": aid,
            "outcome": body.outcome,
            "message": runner_wire.message(
                c, reply, as_read=True, who=Identity("bot:" + row["bot_id"], "bot", attempt_id=aid), auth=self.auth
            ),
        }

    def account_failure(self, c, row, body, aid, conv, failure, counts):
        """What a finished run means for the bot's next ones (backend/run_failures.py): a run that completed starts the
        count over; a failure within a minute of starting makes the bot wait, and holds it after five in a row; a
        prompt too large to send makes the next run compact its session first, and only a second one in a row starts a fresh
        session. A Stop, a usage limit, a busy model, a
        yield and a Gateway outage (`counts` False) are none of that."""
        too_long = body.outcome == "failed" and counts and failure == run_failures.PROMPT_TOO_LONG
        if not too_long:
            run_failures.compact_settle(c, aid, body.outcome == "completed")
        if body.outcome == "completed":
            run_failures.reset(c, row["bot_id"])
            return
        if body.outcome != "failed" or not counts:
            return
        if too_long:
            run_failures.too_long(c, self.store.settings, row, conv["id"], aid)
        run_failures.failed(c, self.store.settings, row, body, aid)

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
            # Retire the old continuation requirements while keeping the saved threads as evidence.
            c.execute(
                "UPDATE attempts SET result=json_remove(result,'$.source_continue','$.capacity_continue',"
                "'$.lease_continue','$.quota_continue') WHERE job_id=?",
                (job_id,),
            )
            release = H._json(row["release"], {})
            release = {**(release if isinstance(release, dict) else {}), "burst_fresh_session": True}
            c.execute("UPDATE jobs SET release=? WHERE id=?", (encode(release), job_id))
            return decision
        compute_pool.check_recovery(c, row["attempt_id"])
        c.execute("UPDATE jobs SET state='queued' WHERE id=?", (job_id,))
        H.event(c, who.actor, "job.retry", job_id)
        return {"job_id": job_id, "state": "queued"}

    def reviewer(self, c, who, bot):
        """The bot's operator, or Agent Ops. A stopped run is recovered by Agent Ops,
        not by a person filling in a review form; Agent Ops' note and decision are audited like theirs."""
        return who.actor == "bot:botops" or self.auth.operator(c, who, bot)

    def review_jobs(self, c, who, bot):
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        if not self.reviewer(c, who, bot):
            raise Problem("forbidden", "Only this bot's operator can review interrupted work", 403)
        jobs = []
        for row in c.execute(
            "SELECT j.*, r.decision AS pending_decision FROM jobs j "
            "LEFT JOIN job_recovery r ON r.job_id=j.id AND r.attempt_id=j.attempt_id "
            "WHERE j.bot_id=? AND j.state='uncertain' ORDER BY j.created_at",
            (bot,),
        ):
            message = H.message(c, row['message_id'])
            # A deleted source message still lists its run, without words, rather than failing the whole review list.
            conv = H.conversation(c, message['conversation_id']) if message else None
            # The operator and Agent Ops (reviewer) must be able to list and unblock the bot whatever it was doing. That is
            # not a way into a person's conversation: a run they may not read is reconcilable but arrives without its
            # words (readable false; no request, output, tool calls or task), as reconcile_job already allows.
            readable = bool(
                message
                and conv
                and self.readable(c, who, conv)
                and privacy.message_readable(c, privacy.actor(who), message)
                and (not row['attempt_id'] or privacy.attempt_readable(c, privacy.actor(who), row['attempt_id']))
            )
            task = H.task(c, H.message_task_id(message, conv)) if message and H.message_task_id(message, conv) else None
            attempt = c.execute(
                "SELECT id,state,created_at,started_at,finished_at,final_text FROM attempts WHERE id=?",
                (row['attempt_id'],),
            ).fetchone()
            events = c.execute(
                "SELECT seq,kind,payload FROM attempt_events WHERE attempt_id=? ORDER BY seq DESC LIMIT 50",
                (row['attempt_id'],),
            ).fetchall()
            output = [
                {'seq': e['seq'], 'kind': e['kind'], 'text': str(json.loads(e['payload']).get('text', ''))[:4000]}
                for e in reversed(events)
            ]
            facts = retry_facts(
                c, row, attempt['started_at'] if attempt else None, attempt['finished_at'] if attempt else None
            )
            if quiet_source_wait(c, row, facts):
                # A safe second computer loss waits for the source, not a person's effects decision.
                continue
            calls, acted = facts['calls'], facts['acted']
            # `stopped` is what the review card leads with (ui/app/settings.ts executionReview), by the same rule the
            # sweep retries by: only a run `auto_reconcile` would call safe, on its first start, is 'read'.
            if facts['fallback_unknown']:
                stopped = 'unknown'
                reason = 'Agent Ops must review this interrupted fallback: its output or effects cannot be ruled out.'
            elif facts['timeout']:
                named = ', '.join(
                    [
                        *facts['outside'],
                        *(['used OK (' + ', '.join(facts['ok_kinds']) + ')'] if facts['consumed'] else []),
                    ]
                )
                stopped = 'changed' if named else 'twice' if facts['limit_cuts'] >= 2 else 'timeout'
                reason = (
                    'The job was cut by the run time limit twice in a row; review it before continuing.'
                    if facts['limit_cuts'] >= 2
                    else 'The run reached its time limit.'
                )
                if named:
                    reason += f' It recorded {named}; check this outside action before resuming.'
            elif facts['died'] and facts['deaths'] >= 2:
                stopped = 'twice'
                reason = (
                    f"The run was cut off twice in a row ({facts['died']}). Check what is already done before "
                    "running it again."
                )
            elif facts['restart'] and (facts['outside'] or facts['consumed']):
                stopped = 'changed'
                named = ', '.join(
                    [
                        *facts['outside'],
                        *(['used OK (' + ', '.join(facts['ok_kinds']) + ')'] if facts['consumed'] else []),
                    ]
                )
                reason = (
                    f"{restart_cause(facts)} after the run recorded {named}; check this outside action before resuming."
                )
            elif facts['restart'] and facts['starts'] <= 1 and not facts['acted']:
                stopped = 'read'
                reason = f"{restart_cause(facts)}; no used OK or named irreversible outside action holds this run."
            elif facts['restart'] and facts['starts'] <= 1:
                # Safe to resume, but the run did reach tools that can change things: the card must
                # never say it only read (ui/app/settings.ts renders each bucket's own words).
                stopped = 'restarted'
                reason = (
                    f"{restart_cause(facts)}; no used OK or named irreversible outside "
                    "action holds this run, but it had started tools that can change things, so check what "
                    "already happened before running it again."
                )
            elif facts['restart'] and facts['starts'] > 1:
                stopped = 'twice'
                reason = "The run stopped the same way more than once, so Tico won't run it again."
            elif acted:
                stopped = 'changed'
                reason = (
                    f"The run stopped after using a tool that can change things ({', '.join(acted)}). Tico "
                    "cannot tell whether it finished, so retrying automatically could repeat the action."
                )
            elif facts['consumed']:
                stopped = 'changed'
                reason = (
                    "The run stopped after using an OK. Tico cannot tell whether the OK'd action "
                    "finished, so retrying automatically could repeat it."
                )
            elif not facts['reported']:
                stopped = 'unknown'
                reason = (
                    "The run stopped before it returned an answer. Its runner did not record "
                    "enough detail for Tico to prove that retrying automatically is safe."
                )
            elif facts['starts'] > 1:
                stopped = 'twice'
                reason = "The run stopped the same way more than once, so Tico won't run it again."
            else:
                stopped = 'read'
                reason = (
                    "The run stopped after only reading, so trying it again repeats nothing."
                    if calls
                    else "The run stopped before it used any tool, so trying it again repeats nothing."
                )
            wait = c.execute(
                "SELECT action,detail FROM events WHERE target=? AND action IN "
                "('job.recovery_wait','job.recovery_ready','job.held') ORDER BY rowid DESC LIMIT 1",
                (row['attempt_id'],),
            ).fetchone()
            if wait:
                owner = 'Agent Ops' if wait['action'] == 'job.held' else 'Tico'
                reason += ' ' + owner + ' owns recovery. ' + json.loads(wait['detail']).get('reason', '')
            if readable and (limit := login_holds.fallback_reset_notice(c, row['attempt_id'])):
                reason += f" Provider limit: {limit['notice']}. Quota reset ~{limit['reset'][11:16]} UTC"
                reason += f" on {limit['reset'][:10]}."
            jobs.append(
                {
                    'id': row['id'],
                    'attempt_id': row['attempt_id'],
                    'readable': readable,
                    'task': {
                        'id': task['id'],
                        'title': task['title'],
                        'status': task['status'],
                        'owner_id': task['owner_id'],
                        'owner_name': owner_name(c, task['owner_id']),
                    }
                    if task and readable
                    else None,
                    'request': message['body'] if readable else '',
                    'run': {
                        **dict(attempt),
                        'state': runs.state(attempt['state']),
                        **({} if readable else {'final_text': ''}),
                    }
                    if attempt
                    else None,
                    'output': output if readable else [],
                    'tools': calls if readable else [],
                    'reason': reason,
                    # `acted` names tools only, as `reason` always has, so a reader of none of the run's words
                    # still sees why it is held.
                    'stopped': stopped,
                    'acted': acted,
                    'pending_decision': {'decision': row['pending_decision']} if row['pending_decision'] else None,
                }
            )
        return {'jobs': jobs}

    def reconcile_job(self, c, who, job_id, body):
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row or not self.reviewer(c, who, row['bot_id']):
            raise Problem("forbidden", "Only this bot's operator or Agent Ops can review interrupted work", 403)
        if not body.acknowledge_uncertain_effects or row['state'] != 'uncertain' or row['attempt_id'] != body.run_id:
            raise Problem("uncertain", "This run changed or its external effects have not been reviewed", 409)
        # A deferred choice keeps the job uncertain; state alone cannot fence another open dialog. Tico's own saved
        # choice for an update cut gives way to a person's.
        if c.execute(
            "SELECT 1 FROM job_recovery WHERE job_id=? AND attempt_id=? AND actor<>?",
            (job_id, body.run_id, H.TICO_ACTOR),
        ).fetchone():
            raise Problem("uncertain", "A choice is already saved for this run. Refresh to see it.", 409)
        note = body.note.strip()
        if len(note) < 20:
            raise Problem("review_note", "Describe completed work and what should happen next", 422)
        # Save the operator's choice now, but keep the hold until the lane is idle. The recovery record also
        # fences a late answer from the stopped run while the scheduler waits to apply the choice.
        busy = c.execute(
            "SELECT 1 FROM attempts WHERE bot_id=? AND state IN ('leased','running') AND lane="
            "coalesce((SELECT lane FROM attempts WHERE id=?),'main')",
            (row['bot_id'], row['attempt_id']),
        ).fetchone()
        result = self._decide(c, row, body.run_id, body.decision, note, who.actor, deferred=bool(busy))
        return result

    def run_now_held(self, c, who, task):
        """Run now on a bot's task whose run stopped partway and waits for a choice: pressing it is the choice. The
        operator or Agent Ops who pressed it runs that run again, accepting it may repeat what it already did, so the task's
        work is not left fenced behind it (unfenced_sql) while Run now answers that a run is already waiting. A choice a
        person already saved stands. How many runs it resumed; a Problem that says who decides when the caller may not."""
        bot = H.actor_id(task['owner_id'])
        rows = c.execute(
            "SELECT j.*, a.started_at, a.finished_at FROM jobs j JOIN messages m ON m.id=j.message_id "
            "JOIN conversations cv ON cv.id=m.conversation_id LEFT JOIN attempts a ON a.id=j.attempt_id "
            f"WHERE j.bot_id=? AND j.state='uncertain' AND j.attempt_id IS NOT NULL AND {H.MESSAGE_TASK_SQL}=? "
            "AND NOT EXISTS(SELECT 1 FROM job_recovery r WHERE r.job_id=j.id AND r.attempt_id=j.attempt_id "
            "AND r.actor<>?) ORDER BY j.created_at",
            (bot, task['id'], H.TICO_ACTOR),
        ).fetchall()
        if not rows:
            return 0
        if not self.reviewer(c, who, bot):
            raise Problem(
                "held", "Its last run stopped partway. Its operator or Agent Ops decides whether to run it again.", 409
            )
        by = owner_name(c, who.actor) or who.actor
        for row in rows:
            facts = retry_facts(c, row, row['started_at'], row['finished_at'])
            busy = c.execute(
                "SELECT 1 FROM attempts WHERE bot_id=? AND state IN ('leased','running') AND lane="
                "coalesce((SELECT lane FROM attempts WHERE id=?),'main')",
                (bot, row['attempt_id']),
            ).fetchone()
            note = self._cut_off_note(row, facts, by=by)
            self._decide(c, row, row['attempt_id'], 'resume', note, who.actor, deferred=bool(busy), cause='run_now')
        return len(rows)

    def _finish_recovery_review(self, c, bot):
        """The review owns saving choices, not waiting for their lanes to become idle."""
        # Reviewing ends when the choices are durably saved, even if their lane is still busy.
        if not c.execute(
            "SELECT 1 FROM jobs j WHERE j.bot_id=? AND j.state='uncertain' AND NOT EXISTS "
            "(SELECT 1 FROM job_recovery r WHERE r.job_id=j.id AND r.attempt_id=j.attempt_id)",
            (bot,),
        ).fetchone():
            title = H.HELD_REVIEW_TITLE.format(bot=(H.bot(c, bot) or {}).get("slug", bot))
            for task in H.bot_review_tasks(c, bot, H.bot_actor(H.FLEET_MAINTAINER), title):
                if task['status'] != 'open':
                    continue
                H.attempt(
                    c,
                    H.task_done,
                    H.TICO_ACTOR,
                    task['id'],
                    'Recovery decisions saved. Tico applies deferred choices when the lane frees.',
                )

    def _decide(
        self,
        c,
        row,
        attempt_id,
        decision,
        note,
        actor,
        *,
        action='job.reconcile',
        shown=None,
        deferred=False,
        saved=False,
        cause=None,
        fresh_session=False,
    ):
        """Record one decision on an uncertain job: resume queues it again, dismiss releases it. `shown` is the
        line people read when the note itself is written to the bot. A deferred choice stays held until its lane is idle.
        `cause` names what stopped the run in the event ('update': the update cuts UPDATE_RESUMES counts)."""
        job_id = row['id']
        if decision == 'resume':
            compute_pool.check_recovery(c, attempt_id, fresh_session=fresh_session)
        state = 'uncertain' if deferred else 'queued' if decision == 'resume' else 'canceled'
        if not saved:
            # A deferred choice applied once its lane is idle keeps the time it was made: that is when it was decided.
            c.execute(
                "INSERT INTO job_recovery VALUES(?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET "
                "created_at=CASE WHEN job_recovery.attempt_id=excluded.attempt_id AND "
                "job_recovery.decision=excluded.decision AND job_recovery.actor=excluded.actor "
                "THEN job_recovery.created_at ELSE excluded.created_at END,"
                "attempt_id=excluded.attempt_id,decision=excluded.decision,note=excluded.note,"
                "actor=excluded.actor",
                (job_id, attempt_id, decision, note, actor, H.now()),
            )
        if decision == 'dismiss' and not deferred:
            c.execute(
                "UPDATE messages SET delivered_at=coalesce(delivered_at,?) WHERE id=?", (H.now(), row['message_id'])
            )
        c.execute("UPDATE jobs SET state=? WHERE id=?", (state, job_id))
        H.event(
            c,
            actor,
            action,
            job_id,
            {
                'attempt_id': attempt_id,
                'decision': decision,
                'note': note,
                **({'deferred': True} if deferred else {}),
                **({'cause': cause} if cause else {}),
                **({'shown': shown} if shown else {}),
            },
        )
        self._finish_recovery_review(c, row['bot_id'])
        if not c.execute("SELECT 1 FROM jobs WHERE bot_id=? AND state='uncertain'", (row['bot_id'],)).fetchone():
            settle_status(c, row['bot_id'], 'idle', 'Stopped run reviewed')
        return {'job_id': job_id, 'state': state, **({'deferred': True} if deferred else {})}

    def hold_unrunnable(self, c):
        """Keep one queued notice per conversation for a bot no machine runs.

        A bot with no assignment never claims anything, so every routine occurrence and digest
        for it only lengthens a queue: a bot created before its
        repository existed can have dozens of hourly jobs a day later. The newest stays
        queued for the machine that eventually takes it on, and the older ones are canceled;
        their messages stay unread in the bot's inbox and conversation, so nothing is lost.
        """
        newest, held = {}, []
        for row in c.execute(
            # From the unassigned bots to their queued jobs (jobs_queue), not from every message.
            "SELECT j.id,j.bot_id,j.message_id FROM bots b CROSS JOIN jobs j CROSS JOIN messages m "
            "WHERE NOT EXISTS(SELECT 1 FROM assignments a WHERE a.bot=b.id) "
            "AND j.bot_id=b.id AND j.state='queued' AND m.id=j.message_id AND m.kind='notice' "
            "ORDER BY j.created_at DESC, j.id DESC"
        ).fetchall():
            with isolated(c, "hold_unrunnable", row["id"]):
                # A chat room carries notices for many tasks: one kept per task, not per room.
                msg = H.message(c, row["message_id"])
                key = (
                    row["bot_id"],
                    msg["conversation_id"],
                    H.message_task_id(msg, H.conversation(c, msg["conversation_id"])),
                )
                if key in newest:
                    held.append(row["id"])
                else:
                    newest[key] = row["id"]
        for job_id in held:
            with isolated(c, "hold_unrunnable", job_id):
                c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (job_id,))
                H.event(
                    c,
                    H.TICO_ACTOR,
                    "job.suppress",
                    job_id,
                    {"reason": "Bot has no machine; a newer notice about the same task stays queued"},
                )
        # An archived bot never runs again: its queued jobs only sit there. The
        # messages stay in its conversations; the job is let go.
        for row in c.execute(
            "SELECT j.id FROM jobs j JOIN bots b ON b.id=j.bot_id WHERE j.state='queued' AND b.state='archived'"
        ).fetchall():
            with isolated(c, "hold_unrunnable", row["id"]):
                c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (row["id"],))
                H.event(c, H.TICO_ACTOR, "job.suppress", row["id"], {"reason": "Bot is archived"})
                held.append(row["id"])
        # A check its model's usage limit held, whose task is done or closed, would go on retrying after
        # every reset and run once on a finished task: its owner's queued turns on it are let go. A person's message
        # stays queued, and so does a check handed to another bot: it is that bot's ordinary task (H.check_model).
        # From the held checks (check_models.hold) to their owner's queue (jobs_queue).
        for row in c.execute(
            "SELECT j.id,t.id AS task_id,t.status FROM registry_metadata r "
            "JOIN tasks t ON t.id=substr(r.key,15) "
            "JOIN task_check_models k ON k.task_id=t.id AND k.created_by=t.owner_id "
            "CROSS JOIN jobs j CROSS JOIN messages m JOIN conversations cv ON cv.id=m.conversation_id "
            "WHERE r.key>='check-limited:' AND r.key<'check-limited;' "
            f"AND t.status NOT IN ({','.join('?' * len(H.ACTIVE_STATUSES))}) "
            "AND t.owner_id LIKE 'bot:%' AND j.bot_id=substr(t.owner_id,5) AND j.state='queued' "
            "AND m.id=j.message_id AND NOT " + H.in_person_name_sql() + " "
            f"AND {H.MESSAGE_TASK_SQL}=t.id",
            H.ACTIVE_STATUSES,
        ).fetchall():
            with isolated(c, "hold_unrunnable", row["id"]):
                c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (row["id"],))
                H.event(
                    c,
                    H.TICO_ACTOR,
                    "job.suppress",
                    row["id"],
                    {
                        "reason": f"Check task is {row['status']}: its turn held by a usage limit is let go",
                        "task_id": row["task_id"],
                    },
                )
                held.append(row["id"])
        return held

    def drop_unreadable(self, c, job_ids=None):
        """Cancel every queued job whose message its bot may no longer read: a private task it was taken off, say.

        The claim passes over such a job for good (job_refusal's "unreadable"), so it would sit queued forever,
        never claimed or expired, and age Health's queue_idle. The bot never read the message, so nothing it was
        owed is lost; the message itself stays where it is. Held jobs too: a wake preset's release or a drain's end
        would only hand the claim the same unreadable message. Runs from the scheduler, once a minute."""
        dropped = []
        # From the bots to their queued jobs (jobs_queue), not from every job ever run.
        for row in c.execute(
            "SELECT j.id,j.bot_id,j.message_id FROM bots b CROSS JOIN jobs j "
            "WHERE j.bot_id=b.id AND j.state='queued'"
            + (" AND j.id IN (" + ",".join("?" * len(job_ids)) + ")" if job_ids else "")
            + " ORDER BY j.created_at,j.id",
            job_ids or (),
        ).fetchall():
            with isolated(c, "drop_unreadable", row["id"]):
                # job_refusal's own check, with its arguments.
                if job_message_readable(c, row["bot_id"], H.message(c, row["message_id"])):
                    continue
                c.execute("UPDATE jobs SET state='canceled' WHERE id=? AND state='queued'", (row["id"],))
                from . import threads

                threads.replace_note_wake(c, H.message(c, row["message_id"]), "bot:" + row["bot_id"])
                H.event(c, H.TICO_ACTOR, "job.suppress", row["id"], {"reason": "unreadable"})
                dropped.append(row["id"])
        return dropped

    def release_limits(self, c):
        """Runs from the scheduler's tick: lift each usage limit whose hold has passed."""
        release_limits(c, self.store.settings)

    def release_deploy_drains(self, c):
        """Undrain the bots a deploy drained and never gave back.

        Runs from the scheduler's tick. A release's migration can bump several
        bots' config revision mid-deploy, the deploy's restore read that as a person's change and
        kept them drained, and they claimed nothing for eleven hours. A bot is released when its
        last drain was the deploy's, more than DEPLOY_DRAIN_MAX ago, and no person has drained or
        paused it since. A deploy's drain record that old is dropped too, so a retry of that
        release drains afresh instead of reusing a list this sweep has already undone.
        """
        now = H.now()
        cutoff, horizon = H.shift(now, seconds=-DEPLOY_DRAIN_MAX), H.shift(now, days=-7)
        released = []
        for row in c.execute(
            "SELECT b.id FROM bots b JOIN bot_control ctl ON ctl.bot=b.id "
            "WHERE ctl.draining=1 AND b.state='active' ORDER BY b.slug"
        ).fetchall():
            with isolated(c, "release_deploy_drains", row["id"]):
                drained = c.execute(
                    "SELECT created_at, detail FROM events WHERE actor='system:deploy' AND action='bot.drain' "
                    "AND target=? ORDER BY created_at DESC LIMIT 1",
                    (row['id'],),
                ).fetchone()
                if not drained or drained['created_at'] > cutoff or drained['created_at'] < horizon:
                    continue
                if c.execute(
                    "SELECT 1 FROM events WHERE actor>='human:' AND actor<'human;' "
                    "AND action IN ('bot.drain','bot.pause','bot.resume') AND target=? AND created_at>=? LIMIT 1",
                    (row['id'], drained['created_at']),
                ).fetchone():
                    continue
                c.execute("UPDATE bot_control SET draining=0 WHERE bot=?", (row['id'],))
                c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (row['id'],))
                release = (json.loads(drained['detail'] or '{}') or {}).get('release')
                H.event(
                    c,
                    H.TICO_ACTOR,
                    'operator.deployment-undrain',
                    row['id'],
                    {'release': release, 'reason': 'stale deploy drain', 'drained_at': drained['created_at']},
                )
                released.append(row['id'])
        for key, value in c.execute(
            "SELECT key, value FROM registry_metadata WHERE key LIKE 'deployment-drain:%'"
        ).fetchall():
            with isolated(c, "release_deploy_drains", key):
                stamps = [r.get('at') for r in json.loads(value or '[]') if isinstance(r, dict)]
                if stamps and all(stamps) and max(stamps) <= cutoff:
                    c.execute("DELETE FROM registry_metadata WHERE key=?", (key,))
        return released

    def auto_reconcile(self, c, *, attempt_id=None):
        """Settle the interrupted work nobody needs to look at, so a person is only asked about
        a run that actually did something.

        Runs from the scheduler's tick, after `expire`. Two decisions are safe without a person:

        - **Dismiss** when the task the delivery was for is already done or closed. There is
          nothing left to deliver, and rows that held bots were often this.
        - **Resume** when the attempt recorded no tool call other than a read (READ_ONLY_TOOLS; on a
          lapsed lease, read_only_shells) and used no OK: it read, it thought, it was cut
          off. Running it again repeats nothing. This needs a host that reports its tool calls (`reports_tools`); a run from a
          host that does not is silent either way, so it is held like one that acted.

        A reported max_run_minutes cut uses this same recovery path immediately. It allows one continuation,
        carries the task's hand-off note, and holds a second consecutive cut for review instead of dismissing it.
        A completed attempt breaks the consecutive-cut streak.

        A computer-reported restart, or its clean stop (run_diagnostics.clean_stop_reported: the computer stopped the turn itself
        and said so), resumes on the next sweep even after a shell or local edit, unless a used OK or a named
        merge, publish, send or payment requires review. Its note gives the interruption time and asks it to check
        existing effects first. Lost leases without that report retain the conservative rule.

        A run whose harness process died under it (killed, crashed or out of memory: harness_died) was not cut off by
        the bot's choice: it resumes at once, once, whatever it used, with a note that asks it to check what is already
        done (branch, PR, comments) and names any outside action or used OK. A second cut-off in a row is held for its
        operator or Agent Ops. Run now on its task resumes it too, as the operator's or Agent Ops's choice (run_now_held).

        A run a quarantine stopped is judged the same way (quarantine_stops.requeues): it resumes once the quarantine
        lifts, unless a used OK, a fallback's unknown work or a named outside action holds it. Its note says it
        was stopped by a quarantine and asks it to check what it already did first. A run the quarantine held before
        this rule is resumed by the sweep the same way.

        A run Tico's update or a hub restart cut (cut_by_update) resumes on the next sweep whatever it used, a named
        outside action or a used OK included (its note names those to verify first): nobody is asked, and
        Agent Ops gets no review. A stale cut or a request cut UPDATE_RESUMES times already ends quietly (_update_choice).

        Any other run, one that used a tool that can change things or whose host cannot say what it
        did, stays held for its operator or Agent Ops to review (`review_jobs`), because the hub cannot
        see what a tool did on the Mac and running it again could repeat an outside action. Agent Ops is
        given the review once per hold (`_hand_to_maintainer`), so a held run never waits unseen; the
        hold is recorded (`job.held`) and the run is not re-judged on later ticks, only checked for a
        task that has since finished. A held run is never held for good: once HELD_REVIEW_HOURS (4) have passed since its
        attempt ended and no choice is saved, it resumes on its own, once, with the update-cut note (`_held_choice`: the
        interruption time, the check-first instruction, and any named outside action or used OK). If that
        resumed try is also held and still unreviewed after the same wait, it ends quietly, with a note on its task.
        Its task being done or closed dismisses it at once, as before. Every review decision (`_decide`)
        closes Agent Ops's review task once no held job remains (`_finish_recovery_review`). The runner's own `restore` gets the first STALL_MAX to reclaim
        a run that is still alive; this sweep only looks after that. A run its runner reported
        interrupted (it restarted) is not alive, so a run that is safe to repeat resumes at once; when
        the same computer picks the job up again it continues the same provider session.

        A run whose lease lapsed without its runner saying it stopped is resumed only after RESULT_GRACE: its
        runner may be stalled after the turn finished, and that result settles the job when it comes.

        Resuming is offered once. A job whose second attempt is also uncertain is not a turn
        that was unlucky, it is one that keeps ending the same way, and running it a third time
        is how a bot once opened the same request eighteen times.
        """
        cutoff = H.shift(H.now(), seconds=-STALL_MAX)
        if attempt_id is None:
            compute_pool.expire_guests(c, cutoff)
        decided, limit_said = [], {}
        task_sql = queued_task_sql()
        # Judged while the bot works on anything else (an always-busy bot never had a free lane, so its stopped runs and
        # the work fenced behind them waited forever, Dev 488); it waits only for a live run that may be doing the same
        # work: one that took this job or folded in its message, one on the same task (a chat with no task: the same
        # conversation), or one in the same session lane, including a shared main lane.
        rows = c.execute(
            "SELECT j.*, a.started_at, a.finished_at, a.state AS attempt_state, a.result, "
            "a.stop_requested_at, a.job_id AS attempt_job, "
            "r.decision AS pending_decision, r.note AS review_note, r.actor AS reviewer, "
            "coalesce(a.finished_at, j.created_at) <= ? AS aged, "
            "(SELECT t.id FROM attempts t "
            "WHERE t.bot_id=j.bot_id AND t.state IN ('leased','running') AND (t.job_id=j.id "
            "OR t.id IN (SELECT attempt_id FROM attempt_inputs WHERE message_id=j.message_id) "
            f"OR t.task_id={task_sql} "
            f"OR ({task_sql} IS NULL AND EXISTS(SELECT 1 FROM attempt_conversations ac "
            "WHERE ac.attempt_id=t.id AND ac.conversation_id=m.conversation_id)) "
            "OR t.lane=a.lane) LIMIT 1) AS blocking_attempt "
            "FROM jobs j LEFT JOIN attempts a ON a.id=j.attempt_id "
            "LEFT JOIN job_recovery r ON r.job_id=j.id AND r.attempt_id=j.attempt_id "
            "LEFT JOIN messages m ON m.id=j.message_id LEFT JOIN conversations cv ON cv.id=m.conversation_id "
            "WHERE j.state='uncertain' AND j.attempt_id IS NOT NULL "
            "AND (? IS NULL OR j.attempt_id=?) "
            "AND NOT EXISTS (SELECT 1 FROM burst_guests g WHERE g.bot=j.bot_id) "
            "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.target=a.id AND e.action='job.held' "
            "AND json_extract(e.detail,'$.burst') IS NOT NULL) "
            "ORDER BY j.created_at",
            (cutoff, attempt_id, attempt_id),
        ).fetchall()
        for row in rows:
            with isolated(c, "auto_reconcile", row["id"]):
                prior = c.execute(
                    "SELECT action,detail FROM events WHERE target=? AND action IN "
                    "('job.recovery_wait','job.recovery_ready') AND json_extract(detail,'$.job_id')=? ORDER BY rowid DESC LIMIT 1",
                    (row['attempt_id'], row['id']),
                ).fetchone()
                if row['blocking_attempt']:
                    detail = {
                        'job_id': row['id'],
                        'owner': H.TICO_ACTOR,
                        'blocking_attempt': row['blocking_attempt'],
                        'reason': 'Tico is waiting for live work on the same task or session lane and re-evaluates when it ends.',
                    }
                    if not prior or prior['action'] != 'job.recovery_wait' or json.loads(prior['detail']) != detail:
                        H.event(c, H.TICO_ACTOR, 'job.recovery_wait', row['attempt_id'], detail)
                    if not row['pending_decision'] and cut_by_update(c, row['attempt_id']):
                        # Tico's own choice for an update cut, saved now so nobody is asked meanwhile; once the lane
                        # frees, the sweep judges the run again rather than applying it blindly.
                        facts = retry_facts(c, row, row['started_at'], row['finished_at'])
                        if facts['update']:
                            decided.append(
                                self._decide(
                                    c,
                                    row,
                                    row['attempt_id'],
                                    *self._update_choice(c, row, facts),
                                    H.TICO_ACTOR,
                                    action='job.auto_reconcile',
                                    deferred=True,
                                    cause='update',
                                )
                            )
                    continue
                freed = bool(prior and prior['action'] == 'job.recovery_wait')
                if freed:
                    H.event(
                        c,
                        H.TICO_ACTOR,
                        'job.recovery_ready',
                        row['attempt_id'],
                        {
                            'job_id': row['id'],
                            'owner': H.TICO_ACTOR,
                            'reason': 'Live task or session lane is free; Tico is re-evaluating recovery.',
                        },
                    )
                if row['pending_decision'] and row['reviewer'] == H.TICO_ACTOR:
                    # Tico's own saved choice is only a placeholder while the lane was busy: the rules below judge the
                    # run afresh, so a Stop, a quarantine, a finished task or a day's wait since it was saved counts.
                    c.execute("DELETE FROM job_recovery WHERE job_id=? AND actor=?", (row['id'], H.TICO_ACTOR))
                elif row['pending_decision']:
                    decided.append(
                        self._decide(
                            c,
                            row,
                            row['attempt_id'],
                            row['pending_decision'],
                            row['review_note'],
                            row['reviewer'],
                            saved=True,
                        )
                    )
                    continue
                held = (
                    row['attempt_id']
                    and c.execute(
                        "SELECT detail FROM events WHERE action='job.held' AND target=?", (row['attempt_id'],)
                    ).fetchone()
                )
                calls, acted, safe = [], [], False
                facts = retry_facts(c, row, row['started_at'], row['finished_at'])
                if not held or facts['restart'] or facts['lease_lost'] or facts['timeout']:
                    calls, acted, safe = facts['calls'], facts['acted'], facts['safe']
                started = facts['starts']
                if (
                    not row['aged']
                    and not freed
                    and not facts['restart']
                    and not facts['timeout']
                    and not facts['update']
                    and not facts['died']
                    and not (safe and started <= 1)
                ):
                    continue  # the usual wait: a person may look first
                msg = H.message(c, row['message_id'])
                conv = H.conversation(c, msg['conversation_id']) if msg else None
                task_id = work_task_id(msg, conv) if msg else None
                task = H.task(c, task_id) if task_id else None
                if not job_message_readable(c, row['bot_id'], msg):
                    decided.append(
                        self._decide(
                            c,
                            row,
                            row['attempt_id'],
                            'dismiss',
                            'Task access was revoked.',
                            H.TICO_ACTOR,
                            action='job.auto_reconcile',
                        )
                    )
                    continue
                # A quarantine's Stop is not a person's: its run is judged like any other lost run below.
                if (
                    row['stop_requested_at']
                    and row['id'] == row['attempt_job']
                    and not quarantine_stops.stopped_by(
                        c, {'stop_requested_at': row['stop_requested_at'], 'id': row['attempt_id']}
                    )
                ):
                    # A person pressed Stop and the computer never reported back: the request is over by their
                    # choice, as it would be had the runner heard it, so it is not resumed. A late answer is only
                    # filed. A message folded into the turn is not what they stopped and is judged as before.
                    decided.append(
                        self._decide(
                            c,
                            row,
                            row['attempt_id'],
                            'dismiss',
                            f"Stopped by {stopper(c, row['stop_requested_at'])}; not resumed.",
                            H.TICO_ACTOR,
                            action='job.auto_reconcile',
                        )
                    )
                    continue
                delivery_task = task
                if delivery_task and delivery_task['status'] in ('done', 'closed'):
                    note = (
                        f"Dismissed automatically: the task \"{delivery_task['title']}\" was already {delivery_task['status']} "
                        "when the interrupted delivery was reviewed, so there was nothing left to deliver."
                    )
                    decided.append(
                        self._decide(
                            c, row, row['attempt_id'], 'dismiss', note, H.TICO_ACTOR, action='job.auto_reconcile'
                        )
                    )
                    continue
                if row['attempt_id'] and hop_failed(
                    c, row['attempt_id'], json.loads(row['result'] or '{}'), row['started_at'], row['finished_at']
                ):
                    # Stopped on a usage limit before it did anything (held before Tico read such a turn as the limit's):
                    # never Agent Ops' to review. All of them go back together, oldest first in the queue: the claim holds
                    # a task's queued work while any run on it is still held (unfenced_sql).
                    said = limit_said.setdefault(row['bot_id'], {'resume': 0, 'dismiss': 0})
                    if self._covered(c, row, task_id):
                        note = (
                            "Dismissed automatically: this run stopped on a usage limit, and a later run of this bot "
                            "on the same task has finished since, so its work is covered."
                        )
                        decided.append(
                            self._decide(
                                c, row, row['attempt_id'], 'dismiss', note, H.TICO_ACTOR, action='job.auto_reconcile'
                            )
                        )
                        said['dismiss'] += 1
                        continue
                    why = limit_lifted(c, self.store.settings, row['bot_id'], row['attempt_id'], row['finished_at'])
                    if why:
                        because = {
                            "model": "the bot has moved to another model",
                            "fallback": "the fallback it names is ready",
                            "reset": "the limit has reset",
                        }[why]
                        note = (
                            f"Resumed automatically: this run stopped on a usage limit before it did anything, and "
                            f"{because}, so it runs again."
                        )
                        decided.append(
                            self._decide(
                                c, row, row['attempt_id'], 'resume', note, H.TICO_ACTOR, action='job.auto_reconcile'
                            )
                        )
                        said['resume'] += 1
                    continue
                if facts['update']:
                    # Cut by Tico's update or a hub restart: resumed like a computer-reported restart, never held for a
                    # person or Agent Ops, whatever it used (_update_choice).
                    decided.append(
                        self._decide(
                            c,
                            row,
                            row['attempt_id'],
                            *self._update_choice(c, row, facts),
                            H.TICO_ACTOR,
                            action='job.auto_reconcile',
                            cause='update',
                        )
                    )
                    continue
                if facts['died'] and facts['deaths'] <= 1:
                    # Its harness process died under the turn (killed or crashed), not by the bot's choice: it runs again
                    # once, at once, told to check what is already done. A second cut-off in a row is held below.
                    decided.append(
                        self._decide(
                            c,
                            row,
                            row['attempt_id'],
                            'resume',
                            self._cut_off_note(row, facts),
                            H.TICO_ACTOR,
                            action='job.auto_reconcile',
                            cause='died',
                        )
                    )
                    continue
                # A try resumed after a held run was left unreviewed is not judged as "stopped twice": if it is held
                # again it waits out HELD_REVIEW_HOURS like any held run, then ends quietly (_held_choice).
                resumed_held = self._held_resumed(c, row)
                # Unreviewed for HELD_REVIEW_HOURS since its attempt ended (the held branch below resumes or ends it).
                held_expired = bool(
                    row['attempt_id']
                    and (row['finished_at'] or row['created_at']) <= H.shift(H.now(), hours=-HELD_REVIEW_HOURS)
                )
                # Only runs that started count: a claim that lapsed before its run began (a computer offline, the
                # hub unreachable) says nothing about the request itself. A resumed try that lost its lease again
                # waits for its computer only until HELD_REVIEW_HOURS pass, then ends quietly like any held run.
                if started > 1 and facts['lease_lost'] and safe and not (resumed_held and held_expired):
                    if not held:
                        H.event(
                            c,
                            H.TICO_ACTOR,
                            'job.held',
                            row['attempt_id'],
                            {
                                'job_id': row['id'],
                                'tools': [],
                                'reason': 'Repeated lease loss; waiting for the computer.',
                            },
                        )
                    settle_status(
                        c, row['bot_id'], 'idle', 'Resuming is held after a second lost lease; waiting for the computer'
                    )
                    continue
                if started > 1 and not facts['timeout'] and not facts['died'] and not resumed_held:
                    # Stopped twice the same way: not bad luck. Let it go and hand the cause to Agent Ops.
                    note = (
                        "Dismissed automatically: this request stopped partway twice, so it is not retried "
                        "again. Agent Ops is looking into why."
                    )
                    decision = self._decide(
                        c, row, row['attempt_id'], 'dismiss', note, H.TICO_ACTOR, action='job.auto_reconcile'
                    )
                    if privacy.message_readable(c, 'bot:' + H.FLEET_MAINTAINER, msg):
                        self._tell_maintainer(c, row, msg)
                    decided.append(decision)
                    continue
                limit_cap = facts['timeout'] and facts['limit_cuts'] >= 2
                # A run a quarantine stopped is judged as a computer restart is (quarantine_stops.requeues): it resumes
                # when the quarantine lifts unless a used OK, a fallback's unknown work or a named outside
                # action holds it. Its note says it was stopped by a quarantine.
                stopped_run = {
                    'id': row['attempt_id'],
                    'job_id': row['id'],
                    'bot_id': row['bot_id'],
                    'started_at': row['started_at'],
                    'stop_requested_at': row['stop_requested_at'],
                }
                if (
                    quarantine_stops.stopped_by(c, stopped_run)
                    and not limit_cap
                    and quarantine_stops.requeues(c, stopped_run)
                ):
                    at = (row['finished_at'] or H.now())[11:16]
                    decided.append(
                        self._decide(
                            c,
                            row,
                            row['attempt_id'],
                            'resume',
                            quarantine_stops.resume_note(at),
                            H.TICO_ACTOR,
                            action='job.auto_reconcile',
                        )
                    )
                    continue
                died_twice = bool(facts['died'])  # a first cut-off resumed above
                if not safe or limit_cap or resumed_held or died_twice:
                    why = (
                        'cut by the run time limit twice in a row'
                        if limit_cap
                        else 'cut off twice in a row: its harness process stopped'
                        if died_twice
                        else 'Review required before repeating possible effects.'
                    )
                    if held_expired:
                        # Unreviewed for HELD_REVIEW_HOURS: resumed once on its own, or ended quietly when its resumed try
                        # was held too. Nothing is repeated without the check-first note, as for an update cut.
                        decision, note = self._held_choice(c, row, facts, resumed_held)
                        decided.append(
                            self._decide(
                                c,
                                row,
                                row['attempt_id'],
                                decision,
                                note,
                                H.TICO_ACTOR,
                                action='job.auto_reconcile',
                                cause='held',
                            )
                        )
                        if decision == 'dismiss' and task:
                            try:
                                H.task_comment(c, H.TICO_ACTOR, task['id'], note, wake=False)
                            except H.Refused:
                                pass
                        continue
                    # Held: running it again could repeat an outside action. While it stays held with no decision,
                    # Agent Ops has an open task for it: one closed or done is reopened on a later sweep.
                    if not held and row['attempt_id']:
                        H.event(
                            c,
                            H.TICO_ACTOR,
                            'job.held',
                            row['attempt_id'],
                            {
                                'job_id': row['id'],
                                'tools': acted,
                                'outside_actions': facts['outside'],
                                'used_ok': bool(facts['consumed']),
                                'owner': H.bot_actor(H.FLEET_MAINTAINER),
                                'reason': why,
                            },
                        )
                    elif held:
                        acted = (json.loads(held[0] or '{}') or {}).get('tools') or []
                    if row['attempt_id']:
                        # The review names what makes the run unsafe to repeat: each outside action, and any
                        # OK it used, before the tools it merely used.
                        named = [
                            *facts['outside'],
                            *(['used OK (' + ', '.join(facts['ok_kinds']) + ')'] if facts['consumed'] else []),
                        ]
                        reviewer = privacy.actor(Identity('bot:' + H.FLEET_MAINTAINER, 'bot'))
                        can_review = privacy.message_readable(c, reviewer, msg) and privacy.attempt_readable(
                            c, reviewer, row['attempt_id']
                        )
                        if can_review:
                            self._hand_to_maintainer(
                                c,
                                row,
                                msg,
                                task,
                                named or acted,
                                again=bool(held),
                                reason=('was ' + why + (f"; recorded {', '.join(named)}" if named else ''))
                                if limit_cap or died_twice
                                else None,
                            )
                        else:
                            self._hand_to_operator(c, row, msg, again=bool(held))
                    continue
                if (
                    not (facts['restart'] or facts['lease_lost'] or facts['timeout'])
                    and row['attempt_state'] == 'expired'
                    and row['started_at']
                    and row['finished_at']
                    and row['finished_at'] > H.shift(H.now(), seconds=-RESULT_GRACE)
                ):
                    # Its lease lapsed but its runner never said the turn stopped: the finished turn may still come
                    # in (`settles_late`), and running it again now would answer the request twice.
                    continue
                reads = sorted({call['tool'] for call in calls})
                did = f"only read ({', '.join(reads)})" if reads else "recorded no tool call"
                note = (
                    f"Resumed automatically: the interrupted run {did} and used no OK before it "
                    "stopped, so running it again repeats nothing. If this conversation already holds your "
                    "earlier partial work, check what already happened, then continue from there."
                )
                if facts['lease_lost']:
                    c.execute(
                        "UPDATE attempts SET result=json_set(coalesce(result,'{}'),'$.lease_continue',json('true')) WHERE id=?",
                        (row['attempt_id'],),
                    )
                    c.execute(
                        "UPDATE attempts SET result=json_set(result,'$.source_continue',json('true')) "
                        "WHERE id=? AND json_extract(result,'$.source_running')=1",
                        (row['attempt_id'],),
                    )
                if facts['restart'] or facts['lease_lost']:
                    # The cut time is the attempt's finished (report) time: the closest Tico has to when
                    # the computer was cut off.
                    at = (row['finished_at'] or H.now())[11:16]
                    note = (
                        f"You were interrupted at {at} UTC by a computer restart or lost lease. "
                        "Check what already happened first, then continue in this provider session. "
                        "No used OK or named irreversible outside action was recorded. " + (note if not acted else '')
                    )
                if facts['timeout']:
                    line = f"Reached its {facts['timeout']}-minute run limit; continuing"
                    note = (
                        line + '. Check what already happened first, then continue in this provider session. '
                        'No used OK or named irreversible outside action was recorded.'
                    )
                    if task and task.get('note'):
                        note += '\n\nHand-off note on the task:\n' + task['note']
                    if task:
                        H.task_comment(c, H.TICO_ACTOR, task['id'], line, wake=False)
                decided.append(
                    self._decide(c, row, row['attempt_id'], 'resume', note, H.TICO_ACTOR, action='job.auto_reconcile')
                )
        for bot, said in limit_said.items():
            with isolated(c, "auto_reconcile", bot):
                self._say_settled(c, bot, said)
        return decided

    @staticmethod
    def _update_choice(c, row, facts):
        """(decision, note) for a run Tico's update or a hub restart cut (facts['update']): resume on the same computer
        and provider session, even after a shell, a local edit, a named outside action or a used OK, with a
        note that names any such action to verify first. A cut more than UPDATE_STALE_S old is dismissed as stale, and
        a request already resumed from UPDATE_RESUMES cuts ends; both quietly, in the recovery record only."""
        cut = facts['update']
        by = "Tico's update" if cut['cause'] == 'update' else "a Tico restart"
        if (row['finished_at'] or row['created_at']) <= H.shift(H.now(), seconds=-UPDATE_STALE_S):
            return 'dismiss', (
                f"Dismissed quietly: stopped by {by} at {cut['at'][:16].replace('T', ' ')} UTC, more than a "
                "day ago, so its stale work is not resumed."
            )
        resumed = c.execute(
            "SELECT count(*) FROM events WHERE action='job.auto_reconcile' AND target=? "
            "AND json_extract(detail,'$.cause')='update' "
            "AND json_extract(detail,'$.decision')='resume' "
            "AND json_extract(detail,'$.deferred') IS NULL",
            (row['id'],),
        ).fetchone()[0]
        if resumed >= UPDATE_RESUMES:
            return 'dismiss', f"Ended quietly: cut by {by} again after {resumed} resumes, so it is not resumed again."
        named = [
            *facts['outside'],
            *(['used OK (' + ', '.join(facts['ok_kinds']) + ')'] if facts['consumed'] else []),
        ]
        return 'resume', (
            f"You were interrupted at {cut['at'][11:16]} UTC by {by}. Check what already happened first, "
            "then continue in this provider session. "
            + (
                f"Before it stopped, this run recorded {', '.join(named)}: verify whether that already took "
                "effect before doing it again."
                if named
                else "No used OK or named irreversible outside action was recorded."
            )
        )

    @staticmethod
    def _held_resumed(c, row):
        """Whether Tico already resumed this job once because its held run went unreviewed (`_held_choice`)."""
        return (
            c.execute(
                "SELECT 1 FROM events WHERE action='job.auto_reconcile' AND target=? "
                "AND json_extract(detail,'$.cause')='held' AND json_extract(detail,'$.decision')='resume' LIMIT 1",
                (row['id'],),
            ).fetchone()
            is not None
        )

    @staticmethod
    def _held_choice(c, row, facts, resumed):
        """(decision, note) for a held run no one reviewed HELD_REVIEW_HOURS after its attempt ended. It resumes once,
        with the note an update cut gets: the interruption time, the check-first instruction, and any named outside
        action or used OK to verify first. A try resumed that way and held again is not resumed a third time:
        it ends quietly, as a stale update cut does (`_update_choice`)."""
        if resumed:
            return 'dismiss', (
                f"Ended quietly: this run was held for review {HELD_REVIEW_HOURS} hours after its resume, "
                "still unreviewed, so it is not resumed again."
            )
        named = [
            *facts['outside'],
            *(['used OK (' + ', '.join(facts['ok_kinds']) + ')'] if facts['consumed'] else []),
        ]
        at = (row['finished_at'] or H.now())[11:16]
        return 'resume', (
            f"You were interrupted at {at} UTC. The run was held for review for {HELD_REVIEW_HOURS} hours and "
            "nobody reviewed it, so Tico resumes it. Check what already happened first, then continue in this "
            "provider session. "
            + (
                f"Before it stopped, this run recorded {', '.join(named)}: verify whether that already took "
                "effect before doing it again."
                if named
                else "No used OK or named irreversible outside action was recorded."
            )
        )

    @staticmethod
    def _cut_off_note(row, facts, by=None):
        """The note a run cut off under the bot gets when it runs again: when and how, and to check what is already done
        before acting again, naming any outside action or used OK. `by`: the person who ran it again."""
        named = [
            *facts['outside'],
            *(['used OK (' + ', '.join(facts['ok_kinds']) + ')'] if facts['consumed'] else []),
        ]
        at = (row['finished_at'] or H.now())[11:16]
        how = f": {facts['died']}" if facts.get('died') else ''
        return (
            f"Your last turn was cut off at {at} UTC{how}. "
            + (f"{by} pressed Run now to run it again. " if by else '')
            + "Check what is already done (branch, PR, comments) before acting again, then continue. "
            + (
                f"Before it stopped, it recorded {', '.join(named)}: verify whether that already took effect first."
                if named
                else "No used OK or named outside action was recorded."
            )
        )

    @staticmethod
    def _covered(c, row, task_id):
        """Whether a turn of the bot on the same task finished after this run stopped: it worked the task with this
        request in its room, so running the request again would do that twice. A chat outside any task never counts:
        a later turn there may have answered something else, so that run resumes instead."""
        return (
            bool(task_id)
            and c.execute(
                "SELECT 1 FROM attempts a WHERE a.bot_id=? AND a.task_id=? AND a.state='completed' "
                "AND a.started_at>? LIMIT 1",
                (row['bot_id'], task_id, row['finished_at'] or row['created_at']),
            ).fetchone()
            is not None
        )

    @staticmethod
    def _say_settled(c, bot, said):
        """One plain line in the bot's activity for the runs a usage limit held that the sweep settled. It names no
        task: the bot's status is read more widely than its private tasks."""
        parts = []
        if said['resume']:
            parts.append(f"resumed {said['resume']} run{'s' if said['resume'] > 1 else ''} held by a usage limit")
        if said['dismiss']:
            parts.append(
                f"dismissed {said['dismiss']} held run{'s' if said['dismiss'] > 1 else ''} a later run already covered"
            )
        if not parts:
            return
        line = "Tico " + " and ".join(parts)
        status = H.status(c, bot) or {}
        if status.get("state") == "limited" and status.get("focus"):
            line = f"{status['focus'].split('. Tico ')[0]}. {line}"
        H.status_set(c, H.TICO_ACTOR, bot, focus=line, reason="Held runs settled")
        H.event(c, H.TICO_ACTOR, "limit.held_settled", bot, dict(said))

    def _hand_to_maintainer(self, c, row, msg, task, acted, again=False, *, reason=None):
        """One open Agent Ops task per bot to review its held runs: Agent Ops, not a person, recovers a stopped run.
        `again`: the run was held on an earlier sweep. Reopen its review if it was closed while work remained."""
        maintainer = H.FLEET_MAINTAINER
        if row['bot_id'] == maintainer or not H.bot(c, maintainer):
            return
        label = (H.bot(c, row['bot_id']) or {}).get('slug', row['bot_id'])
        title = H.HELD_REVIEW_TITLE.format(bot=label)
        did = reason or (f"used {', '.join(acted)}" if acted else "ran on a host that does not report its tool calls")
        about = f" on the task \"{task['title']}\" (owner {owner_name(c, task['owner_id'])})" if task else ""
        # bot_review_tasks decides whose review this is, so the create below skips the same-title refusal: a new bot that
        # takes a renamed bot's slug files its own review under the same title.
        review = next(iter(H.bot_review_tasks(c, row['bot_id'], H.bot_actor(maintainer), title)), None)
        if review:
            if review['status'] in ('done', 'closed'):
                why = "Stopped runs are still held with no recovery decision."
                if H.attempt(c, H.task_move, H.TICO_ACTOR, review['id'], H.TASK_REOPEN, why) is None:
                    return
                try:
                    H.task_comment(
                        c,
                        H.TICO_ACTOR,
                        review['id'],
                        "Reopened: stopped runs are still held with no recovery decision. "
                        "Check each held run before closing this review.",
                    )
                except H.Refused:
                    return
            # The open review names every run it covers: one held after it was filed gets a comment naming its job,
            # once, so later holds cannot disappear behind an earlier review.
            if (
                row['id'] in str(review['body'] or '')
                or c.execute(
                    "SELECT 1 FROM events WHERE action='job.held_named' AND target=? "
                    "AND json_extract(detail,'$.task')=?",
                    (row['id'], review['id']),
                ).fetchone()
            ):
                return
            try:
                H.task_comment(
                    c,
                    H.TICO_ACTOR,
                    review['id'],
                    f"Another run of {label}{about} (job {row['id']}) stopped after it {did}, so Tico "
                    "holds it too. Review it with the others: check what already happened, then resume or "
                    f"dismiss it with POST jobs/{row['id']}/reconcile.",
                )
            except H.Refused:
                return
            H.event(c, H.TICO_ACTOR, 'job.held_named', row['id'], {'task': review['id'], 'bot': row['bot_id']})
            return
        held = c.execute(
            "SELECT count(*) FROM jobs j WHERE j.bot_id=? AND j.state='uncertain' AND NOT EXISTS("
            "SELECT 1 FROM job_recovery r WHERE r.job_id=j.id AND r.attempt_id=j.attempt_id)",
            (row['bot_id'],),
        ).fetchone()[0]
        still = (
            f"\nThe last review task for these runs was closed while {held} of them "
            f"{'was' if held == 1 else 'were'} still held with no decision, so Tico opened this one."
            if again
            else ""
        )
        # The request's words stay out: this task is company-wide, and the review shows them only to readers of
        # the conversation they came from.
        try:
            H.task_create(
                c,
                H.TICO_ACTOR,
                title,
                f"A run of {label}{about} (job {row['id']}) stopped after it {did}, so Tico holds it "
                f"rather than repeat a possible outside action.{still}\n"
                f"Read GET bots/{label}/execution-review (the request, its tool calls and saved output), check what "
                "already happened, then resume or dismiss each held run with POST jobs/<id>/reconcile. "
                "The review is done once all choices are saved; Tico applies deferred choices when the lane frees.\n\n"
                + H.BOT_REVIEW_ID.format(id=row['bot_id']),
                H.bot_actor(maintainer),
                deduplicate=False,
            )
        except H.Refused:
            pass

    def _hand_to_operator(self, c, row, msg, again=False):
        """Agent Ops cannot read every held request. Keep an open review task with its authorized operator when the
        request or attempt is private to them; an access failure is not a recovery decision (Dev 543)."""
        bot = H.bot(c, row['bot_id']) or {}
        config = c.execute("SELECT owner_id FROM bot_config WHERE bot=?", (row['bot_id'],)).fetchone()
        operator = (config['owner_id'] if config else None) or self.auth.owner_id(c)
        owner = 'human:' + operator if operator else None
        if not owner or not H._actor_exists(c, owner):
            return
        display_name = bot.get('display_name') or bot.get('slug') or row['bot_id']
        title = H.HELD_OPERATOR_REVIEW_TITLE.format(display_name=display_name)
        tasks = [t for t in H.bot_review_tasks(c, row['bot_id'], owner, title) if t['status'] == 'open']
        boundary = (
            "Tico cannot show Agent Ops this interrupted run because only the bot's owner or operator can inspect "
            "interrupted-run details. Agent Ops has made no recovery decision. Review the run through the bot's "
            "interrupted-run review and choose only after checking what already happened."
        )
        named = H.HELD_OPERATOR_REVIEW_BOT.format(slug=bot.get('slug') or row['bot_id'])
        by_id = H.BOT_REVIEW_ID.format(id=row['bot_id'])
        if tasks:
            existing = tasks[0]
            missing = [part for part in (boundary, named, by_id) if part not in str(existing['body'] or '')]
            if missing:
                from . import task_engine, task_wakes

                engine_row = task_engine.task(c, existing['id'])
                if engine_row:
                    task_wakes.tell(c, engine_row, "\n\n".join(missing))
            return
        job_line = f" Held job: {row['id']}." if row['id'] else ""
        if again:
            job_line += " The earlier review task was closed while the run remained unresolved."
        try:
            from . import person_asks

            person_asks.task_for(
                c,
                H.TICO_ACTOR,
                title,
                boundary + job_line + "\n\n" + named + "\n" + by_id,
                owner,
                question="Resume or dismiss the held run, once you have checked what it did?",
                why="It stopped partway, so Tico holds it rather than repeat a possible outside action.",
                private=True,
                deduplicate=False,
                lint=True,
            )
        except H.Refused:
            pass

    def _tell_maintainer(self, c, row, msg):
        """One task for Agent Ops per bot and day when a request keeps stopping."""
        maintainer = H.FLEET_MAINTAINER
        if row['bot_id'] == maintainer or not H.bot(c, maintainer):
            return
        label = (H.bot(c, row['bot_id']) or {}).get('slug', row['bot_id'])
        title = f"Find why {label}'s runs keep stopping"
        if any(t['status'] == 'open' for t in H.bot_review_tasks(c, row['bot_id'], H.bot_actor(maintainer), title)):
            return
        # The request's words stay out, as in _hand_to_maintainer: its attempts hold them behind the usual reads.
        try:
            H.task_create(
                c,
                H.TICO_ACTOR,
                title,
                f"Job {row['id']} stopped partway twice and was dismissed.\n"
                f"Read its attempts (`tico sql`), fix the cause, and send the request again if it still matters.\n\n"
                + H.BOT_REVIEW_ID.format(id=row['bot_id']),
                H.bot_actor(maintainer),
                deduplicate=False,
            )
        except H.Refused:
            pass
