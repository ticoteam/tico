# pyright: strict
"""Which queued job a runner may claim, and why the rest wait: the runners' busy lists, the queue's SQL scopes and
fences, the bot-wide and per-job refusals, the payer each job runs on, the reasons the queue shows, the session a
claimed run starts in, and a start refused for good. execution.py re-exports every name here, and the code reaches
execution's own helpers through `_E()` at call time, so a test that patches `execution.<name>` (job_refusal,
bot_claimable, CLAIMED_BUSY, time) still reaches it.
"""

import json
import threading
from typing import Any, cast


# What execution re-exports: the private ones too, which execution itself and its callers use.
__all__ = [
    "turns_here",
    "CLAIMED_BUSY",
    "CLAIMED_FRESH",
    "CLAIMED_WAITING_FRESH",
    "note_claim",
    "claiming",
    "claimed_busy",
    "source_idle",
    "FORK_SESSION",
    "FRESH_SESSION",
    "runner_forks",
    "runner_starts_fresh",
    "capability_set",
    "session_task_id",
    "computer_session_key",
    "run_session_key",
    "SAVED_SESSION_RUN",
    "LATEST_SESSION_RUN_SQL",
    "latest_session_run",
    "session_computer",
    "claim_session_fence",
    "fork_source_current",
    "finished_before_start",
    "START_REFUSED",
    "start_refused",
    "refuse_start",
    "held_before_start",
    "queued_task_sql",
    "claim_refusal",
    "people_only",
    "relationship_readiness",
    "_claim_refusal",
    "unfenced_sql",
    "scoped_sql",
    "relationship_queue_head_sql",
    "claim_scope",
    "in_scope",
    "live_tasks",
    "live_lanes",
    "PRIME_QUEUED",
    "prime_samples",
    "OPEN_SNOOZE_SQL",
    "task_snoozed",
    "job_message_readable",
    "turn_meeting",
    "meeting_model",
    "job_model",
    "continuation_payer",
    "queued_payer",
    "waiting_payers",
    "job_refusal",
    "turn_moved_on",
    "QUEUE_STARVE_S",
    "FILER_HOLD_S",
    "filer_live",
    "bot_refusal",
    "RUNNER_SQL",
    "queued_jobs_sql",
    "prime_claimables",
    "prime_job_continuations",
    "prime_job_checks",
    "bot_claimable",
    "queued_reasons",
    "claim_waiting",
    "job_reason",
]


def _E() -> Any:
    from . import execution

    return cast(Any, execution)


# A runner that advertises this starts a turn whose claim names `fork_thread` on a fork of that session
# (`claude --resume <thread> --fork-session`), leaving the original untouched (backend/wake_presets.py, session `fork`).
# Any other runner is handed no fork and starts the job on a fresh session.
FORK_SESSION = "fork_session_v1"


# A runner that advertises this starts a turn whose claim says `fresh_session` in a new session, and leaves its
# conversation's saved session as it was (backend/wake_presets.py, session `fresh`). Any other runner is not told,
# resumes as usual, and the run record then says the session was resumed.
FRESH_SESSION = "fresh_session_v1"


def turns_here(c: Any, runner_id: Any):
    """{bot: turns it holds on this computer now}."""
    E = _E()
    return E.start_places.held(c, runner_id)


# The busy lists each runner sent with its latest claim: {runner id: (bots, lanes, monotonic time)}. Only the runner
# knows a lapsed lease whose worker still runs, or a bot whose worktrees it is maintaining: Health reads them here
# (bot_refusal). In memory: after a server restart they are empty until each runner's next claim, a second later.
CLAIMED_BUSY = {}


CLAIMED_BUSY_MAX = 1024  # cap tracked runner claim entries in memory
_CLAIMED_BUSY_LOCK = threading.Lock()
_claimed_last_prune: float = 0.0
_CLAIMED_PRUNE_INTERVAL = 60.0  # seconds between periodic stale sweeps when under CLAIMED_BUSY_MAX


CLAIMED_FRESH = 120  # seconds a runner's busy lists are believed; a runner claims several times a second


# An idle runner whose event stream is up claims again only on a work event or after its backup poll (BACKUP_POLL_S,
# 300 s, in runner-rs/src/events.rs), so the company's stop-level waiter order believes its lists that long and a
# minute more: a computer still online and waiting is not mistaken for one that stopped claiming.
CLAIMED_WAITING_FRESH = 360


def _prune_claimed_busy_locked(busy: dict[Any, Any], now: float) -> None:
    """Drop stale runner busy entries past CLAIMED_WAITING_FRESH and cap total size. Caller holds _CLAIMED_BUSY_LOCK."""
    global _claimed_last_prune
    if len(busy) <= CLAIMED_BUSY_MAX and 0 <= now - _claimed_last_prune < _CLAIMED_PRUNE_INTERVAL:
        return
    _claimed_last_prune = now
    stale = [rid for rid, entry in list(busy.items()) if now - entry[2] > CLAIMED_WAITING_FRESH]
    for rid in stale:
        busy.pop(rid, None)
    while len(busy) > CLAIMED_BUSY_MAX:
        busy.pop(next(iter(busy)), None)


def note_claim(runner_id: Any, body: Any):
    """Keep the busy lists of every claim, before any early answer: Health and the company's stop-level waiter
    order read them, and a claim answered early (at the stop level, say) still says what the runner is running."""
    E = _E()
    now = E.time.monotonic()
    entry = (
        frozenset(body.busy_bots or ()),
        frozenset(body.busy_lanes or ()),
        now,
        E.H.now(),
    )
    with _CLAIMED_BUSY_LOCK:
        busy = E.CLAIMED_BUSY
        busy.pop(runner_id, None)
        busy[runner_id] = entry
        _prune_claimed_busy_locked(busy, now)


def claiming(runner_id: Any, fresh: Any = CLAIMED_FRESH):
    """Whether the runner has claimed lately, so its busy lists are known. One that has stopped claiming (its own
    places are full, perhaps with a worker whose lease lapsed) takes nothing, however free the server thinks it is."""
    E = _E()
    now = E.time.monotonic()
    with _CLAIMED_BUSY_LOCK:
        seen = E.CLAIMED_BUSY.get(runner_id)
        if not seen:
            return False
        age = now - seen[2]
        if age > max(fresh, CLAIMED_WAITING_FRESH):
            E.CLAIMED_BUSY.pop(runner_id, None)
            return False
        return age <= fresh


def claimed_busy(runner_id: Any, fresh: Any = CLAIMED_FRESH) -> Any:
    """(bots, {(bot, lane)}) the runner said were busy on its latest claim; empty when it has not claimed lately."""
    E = _E()
    now = E.time.monotonic()
    with _CLAIMED_BUSY_LOCK:
        seen = E.CLAIMED_BUSY.get(runner_id)
        if not seen:
            return frozenset(), frozenset()
        age = now - seen[2]
        if age > fresh:
            if age > CLAIMED_WAITING_FRESH:
                E.CLAIMED_BUSY.pop(runner_id, None)
            return frozenset(), frozenset()
    return seen[0], frozenset(tuple(entry.split("|", 1)) for entry in seen[1] if "|" in entry)


def source_idle(c: Any, runner_id: Any, bot: Any):
    E = _E()
    with _CLAIMED_BUSY_LOCK:
        seen = E.CLAIMED_BUSY.get(runner_id)
    expired = c.execute(
        "SELECT max(finished_at) FROM attempts WHERE bot_id=? AND runner_id=? AND state='expired' "
        "AND (started_at IS NOT NULL OR writes>0) AND json_extract(result,'$.outcome') IS NULL",
        (bot, runner_id),
    ).fetchone()[0]
    if expired and (not seen or seen[3] < expired):
        return False
    return not seen or (bot not in seen[0] and all(lane.partition("|")[0] != bot for lane in seen[1]))


def runner_forks(runner: Any):
    """Whether this runner row (its `capabilities`) forks a session a claim names (FORK_SESSION)."""
    E = _E()
    return bool(runner) and E.FORK_SESSION in E.capability_set(runner["capabilities"])


def runner_starts_fresh(runner: Any):
    """Whether this runner row starts a claim's `fresh_session` in a session of its own (FRESH_SESSION)."""
    E = _E()
    return bool(runner) and E.FRESH_SESSION in E.capability_set(runner["capabilities"])


def capability_set(capabilities_json: Any):
    """A runner's capability flags as a set. Parsed each time it is asked: the claim parses its runner's row once per
    pass and passes the set to every check (candidate, _claim_refusal); Health and the flag helpers parse the row they hold."""
    E = _E()
    return frozenset(E.H._json(capabilities_json, []) or cast("list[Any]", []))


def session_task_id(c: Any, bot: Any, config: Any, task_id: Any):
    """The task a turn on `task_id` keys its session and lane on: its session root (H.session_root), so a subtask
    continues its parent's session."""
    E = _E()
    return E.H.session_root(c, bot, task_id, config) if task_id else task_id


def computer_session_key(config: Any, bot: Any, task: Any, task_root: Any, conversation: Any):
    E = _E()
    return E.sessions.session_key(
        config,
        bot,
        task_root,
        conversation["id"],
        conversation["root_id"],
        conversation["audience_class"],
        bool(task and task.get("private")),
    )


def run_session_key(c: Any, bot: Any, config: Any, run: Any):
    """Recover the key of a run made before attempts recorded it."""
    E = _E()
    if run["computer_session_key"]:
        return run["computer_session_key"]
    if run["lane"].startswith("task:"):
        return run["lane"]
    msg = E.H.message(c, run["message_id"], include_deleted=True)
    conv = E.H.conversation(c, msg["conversation_id"]) if msg else None
    task_id = E.work_task_id(msg, conv) if msg else run["task_id"]
    if not conv and not task_id:
        return None
    task = E.H.task_untagged(c, task_id) if task_id else None
    root = E.session_task_id(c, bot, config, task_id)
    if not conv:
        return E.sessions.session_key(config, bot, root, None, task_private=bool(task and task.get("private")))
    return E.computer_session_key(
        E.rooms.session_config(conv, bot, config), bot, task, root, E.thread_payload(c, conv, msg)
    )


SAVED_SESSION_RUN = (
    "(started_at IS NOT NULL OR finished_at IS NOT NULL) "
    "AND runner_id IS NOT NULL AND thread_id IS NOT NULL AND thread_id<>''"
)


LATEST_SESSION_RUN_SQL = (
    "SELECT runner_id,thread_id,message_id,created_at FROM attempts "
    f"WHERE bot_id=? AND computer_session_key=? AND {SAVED_SESSION_RUN} ORDER BY created_at DESC,rowid DESC LIMIT 1"
)


def latest_session_run(c: Any, bot: Any, key: Any):
    """A point lookup also covers older saved threads whose keys were set during the upgrade."""
    E = _E()
    return c.execute(E.LATEST_SESSION_RUN_SQL, (bot, key)).fetchone()


def session_computer(c: Any, bot: Any, key: Any):
    return c.execute(
        "SELECT runner_id,fence FROM session_computers WHERE bot_id=? AND session_key=?", (bot, key)
    ).fetchone()


def claim_session_fence(c: Any, aid: Any, bot: Any, key: Any, runner_id: Any):
    """Offer the next fence without advancing it for a lease handed back before start."""
    E = _E()
    c.execute("UPDATE attempts SET computer_session_key=? WHERE id=?", (key, aid))
    previous = E.session_computer(c, bot, key)
    return previous["fence"] + (previous["runner_id"] != runner_id) if previous else 0


def fork_source_current(c: Any, bot: Any, config: Any, source: Any):
    E = _E()
    key = E.run_session_key(c, bot, config, source)
    if not key:
        return False
    home = E.session_computer(c, bot, key)
    if not home:
        return True
    if home["runner_id"] != source["runner_id"]:
        return False
    if not home["fence"]:
        return True
    # After a move, an earlier visit to the same computer may have left a different thread.
    latest = E.latest_session_run(c, bot, key)
    return bool(latest and latest["runner_id"] == source["runner_id"] and latest["thread_id"] == source["thread_id"])


def queued_task_sql():
    """Match message_task_id's string/list handling before testing interrupted work."""
    refs: list[Any] = []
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


def _job_message_id(c: Any, row: Any) -> Any:
    """The id of the message an attempt's job answers: joined on the row `Execution.attempt` gives, else read once a
    snapshot."""
    if "job_message_id" in row.keys():
        return row["job_message_id"]
    from .read_cache import one

    job = one(c, "SELECT message_id FROM jobs WHERE id=?", (row["job_id"],))
    return job[0] if job else None


def finished_before_start(c: Any, row: Any):
    """Whether a turn that has not started (it waits before it starts: start_places) is for a task
    that was marked done or closed after the message that started it: it is skipped rather than run. A person's own
    message is never skipped: their words still get an answer."""
    E = _E()
    if row["state"] != "leased":
        return False
    msg = E.H.message(c, _job_message_id(c, row), include_deleted=True)
    if msg and E.H.in_person_name(msg):
        return False
    task_id = E.H.message_task_id(msg, E.H.conversation(c, msg["conversation_id"])) if msg else None
    task = E.H.task_untagged(c, task_id) if task_id else None
    ended = task and task["status"] in ("done", "closed") and (task.get("closed_at") or task.get("done_at"))
    return bool(ended and ended >= msg["created_at"])


START_REFUSED = "attempt.start_refused"


def start_refused(c: Any, aid: Any):
    """Whether this lease's `started` was refused once (refuse_start): it never starts after that, whatever the task
    does next. Read on the events index by actor, action and target."""
    E = _E()
    return bool(
        c.execute(
            "SELECT 1 FROM events WHERE actor=? AND action=? AND target=? LIMIT 1",
            (E.H.TICO_ACTOR, E.START_REFUSED, aid),
        ).fetchone()
    )


def refuse_start(c: Any, row: Any, detail: Any):
    """Refuse a lease's start for good, in the transaction that answers `started`: the refusal is on record and its
    place is let go. From then on `started` is refused, renew and start-place say stop, and the run its computer reports
    interrupted settles as skipped (held_before_start), even once the task wants a run again: a fresh wake, on a new
    lease, is what runs. Returns the answer the route turns into a 409 `start_wait` after the write commits."""
    E = _E()
    if not E.start_refused(c, row["id"]):
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            E.START_REFUSED,
            row["id"],
            {"bot": row["bot_id"], "job_id": row["job_id"], "why": detail},
        )
    c.execute("UPDATE start_places SET start_until=NULL WHERE attempt_id=?", (row["id"],))
    return {"started": False, "refused": {"code": "start_wait", "detail": detail}}


def held_before_start(c: Any, row: Any):
    """Whether a turn its computer has not started is no longer wanted: its task ended after the message that started
    it (finished_before_start), or the engine holds it now (task_wakes.may_start, the turn's own lease not counted).
    The claim asked the engine, but the task may have been snoozed, closed, handed to a person or given another owner
    since: the turn is stopped before it starts and its job canceled, not run nor queued again."""
    E = _E()
    if row["state"] != "leased":
        return False
    if E.start_refused(c, row["id"]) or E.finished_before_start(c, row):
        return True
    from . import task_wakes

    message = _job_message_id(c, row)
    return bool(message) and not task_wakes.may_start(c, message, attempt=row["id"])


def claim_refusal(
    c: Any,
    settings: Any,
    runner: Any,
    bot: Any,
    config_json: Any,
    draining: Any,
    ready: Any,
    held_bots: Any = (),
    subscription_context: Any = None,
    default: Any = None,
    *,
    loads: Any = None,
    ignore_refusals: Any = (),
):
    """Why `runner`'s claim passes over all of `bot`'s queued work, or (None, config) when it may look at the bot's
    jobs. A bot at its own "Turns at once" holds its work on every computer ("bot_limit") once nothing else holds it:
    ("bot_limit", config) while its person lane is open (start_places.PERSON_LANE), when a person's message may still
    start (people_only), and ("bot_limit", None) when nothing may. A caller that only reads the reason holds it all.
    `loads` is the rows the checks read for the runner's bots (claim_loads.read), when the caller has them; without
    them each check reads its own rows as before.
    `ignore_refusals`: diagnostics skip last-boot predicates but still check later holds; admission never uses it."""
    E = _E()
    why, config = E._claim_refusal(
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
    if why is None and (limit := E.start_places.bot_limit(config)) is not None:
        held = loads.held_of(c, bot) if loads is not None else E.start_places.bot_held(c, bot)
        if E.start_places.bot_full(c, bot, limit, held):
            persons = loads.persons_of(c, bot) if loads is not None else None
            lane = not E.start_places.bot_full(c, bot, limit, held, person=True, persons=persons)
            return "bot_limit", (config if lane else None)
    return why, config


def people_only(why: Any, config: Any):
    """Whether claim_refusal holds only the bot's work that answers no person: at its limit with its person lane open,
    the claim passes over every other job (as "bot_limit") and may hand out a person's message."""
    return why == "bot_limit" and config is not None


def relationship_readiness(ready: Any):
    # An isolated runner still needs its turn-user pool for the Gateway relay.
    E = _E()
    if (
        ready.get("isolated") is True
        and (ready.get("runtimes", {}).get(E.models_preset.GATEWAY_RUNTIME) or cast("dict[Any, Any]", {})).get(
            "turn_user"
        )
        != "own"
    ):
        return {**ready, "isolated": False}
    return ready


def _claim_refusal(
    c: Any,
    settings: Any,
    runner: Any,
    bot: Any,
    config_json: Any,
    draining: Any,
    ready: Any,
    held_bots: Any = (),
    subscription_context: Any = None,
    default: Any = None,
    *,
    loads: Any = None,
    ignore_refusals: Any = (),
) -> Any:
    """Why `runner`'s claim passes over all of `bot`'s queued work before it looks at any one job: (reason, None), or
    (None, config) when it may look at the bot's jobs. The claim (Execution.candidate) and Health (bot_refusal) use
    this one rule, so Health never calls work the claim holds on purpose a Tico bug. `held_bots`: bots the runner
    says are busy (a lane runner sends only the bots whose worktrees it is maintaining) and, for a runner without
    lanes, every bot with a running turn. `ready` is the computer's readiness document. `config_json`: the bot's stored
    settings, as text or already read. `loads`: see claim_refusal."""
    E = _E()
    ready = E.runner_readiness.local_sign_ins(ready)
    if draining:
        return ("moving" if draining == 2 else "draining"), None
    from .execution_machines import can_run

    if not can_run(c, bot, runner, placed=True):
        return "computer_closed", None  # its delivery leaves the bot out for the same reason
    # The company pause, a locked Tico Cloud company, and the bot's failed runs: held, or waiting out a back-off that a
    # person's waiting message goes past (backend/holds.py).
    if why := E.holds.why(c, bot, kinds=E.holds.CLAIM_BOT, claim=True, loads=loads):
        return why, None
    if bot in held_bots and "maintaining" not in ignore_refusals:
        return "maintaining", None
    relationship = bot == E.relationship_runs.BOT
    if relationship:
        if ready.get("relationship_lanes") is not True:
            return "readiness_unknown", None
        ready = E.relationship_readiness(ready)
    try:
        config = config_json if isinstance(config_json, dict) else json.loads(config_json)
    except (ValueError, TypeError):
        config = None
    if not isinstance(config, dict):
        return "config", None
    config = cast("dict[Any, Any]", config)
    from .subscriptions import login_upgrade  # pyright: ignore[reportUnknownVariableType] - untyped module

    one_login = loads is not None and loads.one_login(c, runner["id"])
    if not one_login and cast(Any, login_upgrade)(runner, ready, bot=bot):
        return "login_upgrade", None
    record = loads.record if loads is not None else E.providers.load(c, settings)
    filled = E.providers.fill(record, config)
    if not relationship and E.agent_subscriptions.loaded_picks(c, bot, loads):
        # Jobs can use their task or check model. Common fences run here and payer/readiness checks run per job.
        mine = loads.limit_of(c, bot) if loads is not None else None
        if E.usage_limits.blocked(c, bot, default=E.usage_limits.company(c) if default is None else default, mine=mine):
            return "limit", None
        return None, config
    covers: dict[Any, Any] = {}
    waits = E.models_preset.waiting(record, ready, filled)
    access = loads.access if loads is not None else E.cloud_access.access(c)
    if E.cloud_access.frozen(c, access) and (E.gateway_connection.is_tico(filled.get("model")) or waits):
        # A Tico Cloud company out of credit: no new turn that would spend it. A bot on its own subscription or keys
        # still runs; this one starts again once credit lands, with no restart.
        return "out_of_credit", None
    if (E.gateway_connection.is_tico(filled.get("model")) or waits) and E.setup_drafts.waits_for_plan(
        c, settings, bot, loads
    ):
        # Every turn of this agent would spend Gateway credit before the owner connects a plan: its whole queue waits,
        # so none of it fills a claim's picks ahead of the assistant's (start_claimed refuses it again under the lock).
        return E.setup_drafts.NEEDS_PLAN, None
    if E.gateway_connection.is_tico(filled.get("model")) and not E.models_preset.runs_gateway(ready):
        # A Tico model runs only where bots run as their own user, or on a cloud machine (runner-rs/src/gateway_relay.rs
        # Separation): elsewhere the runner would refuse the turn, so the work waits here instead of failing there.
        why = "not_isolated" if ready.get("isolated") is False else "isolation_unknown"
        if why not in ignore_refusals:
            return why, None
    check = E.bot_readiness(ready, bot)
    if relationship:
        if waits or E.gateway_connection.is_tico(filled.get("model")):
            if not E.gateway_connection.has_run_key(c, settings):
                return "gateway_disconnected", None
        elif (key := E.bot_key({**filled, "fallback": {}})) and not E.credentials.relationship_has_model_key(c, key):
            return "model_key_missing", None
        if (check.get("runtime"), check.get("harness")) != (filled.get("runtime"), E.resolve_harness(filled)):
            return "readiness_unknown", None
    if waits:
        # Its subscription is not signed in on this computer yet: the turn runs on the Gateway instead
        # (backend/models_preset.py), so the missing sign-in is the one problem that doesn't hold it. Its checkout,
        # its settings and the Gateway's own runtime still have to be ready.
        if bot not in (ready.get("bots") or cast("dict[Any, Any]", {})) and "readiness_unknown" not in ignore_refusals:
            return "readiness_unknown", None
        if "not_ready" not in ignore_refusals and (
            (not relationship and check.get("repository_present") is not True)
            or check.get("configuration_valid") is not True
            or (
                (ready.get("runtimes") or cast("dict[Any, Any]", {})).get(E.models_preset.GATEWAY_RUNTIME)
                or cast("dict[Any, Any]", {})
            ).get("installed")
            is not True
        ):
            return "not_ready", None
        mine = loads.limit_of(c, bot) if loads is not None else None
        if E.usage_limits.blocked(c, bot, default=E.usage_limits.company(c) if default is None else default, mine=mine):
            return "limit", None
        # The turn runs on the Gateway: its hold, and its one probe, decide (gateway_wait).
        return ("cooling_off", None) if E.gateway_wait(c, runner["id"], bot, loads, strict=True) else (None, config)
    if check.get("ready") is not True:
        reported = check.get("ready") is False and bot in (ready.get("bots") or cast("dict[Any, Any]", {}))
        why = "not_ready" if reported else "readiness_unknown"
        if why not in ignore_refusals:
            return why, None
    if E.signed_in_by_lapsed_plan(ready, check, covers):
        return "sign_in_missing", None
    if (
        (ready.get("runtimes", {}).get(check.get("runtime")) or cast("dict[Any, Any]", {})).get("authenticated")
        == "rejected"
        and not check.get("profile")
        and check.get("sign_in") != "ready"
    ):
        return "sign_in_rejected", None
    mine = loads.limit_of(c, bot) if loads is not None else None
    if E.usage_limits.blocked(c, bot, default=E.usage_limits.company(c) if default is None else default, mine=mine):
        return "limit", None
    # A hold on the login the turn would sign in with decides (login_refusal), so a ready fallback can take the turn.
    if E.login_refusal(c, settings, runner["id"], bot, config, ctx=subscription_context, loads=loads):
        # Already-started fallback work continues its own login even if new fallbacks have since been disabled.
        pending = c.execute("SELECT id FROM jobs WHERE bot_id=? AND state='queued' AND held=0", (bot,)).fetchall()
        E.prime_job_continuations(c, pending, loads)
        if not any(
            E.source_continuation(c, j['id'], loads=loads)
            and not E.login_refusal(c, settings, runner['id'], bot, config, j['id'], loads=loads)
            for j in pending
        ):
            return "cooling_off", None
    return None, config


def unfenced_sql():
    """SQL over a queued job's message `m` and conversation `cv`: true unless the bot's interrupted work holds it.
    Unconfirmed effects hold the interrupted task and conversation until review; other tasks and routines of the same
    bot continue, and a person's chat outside any task stays claimable so an interrupted routine cannot silence its
    owner."""
    E = _E()
    task_sql = E.queued_task_sql()
    return (
        f"(({E.task_quarantine.free_sql(task_sql)}) AND (({E.H.in_person_name_sql()} AND cv.kind='chat' AND {task_sql} IS NULL) "
        "OR NOT EXISTS(SELECT 1 FROM jobs u JOIN messages um ON um.id=u.message_id "
        "JOIN conversations uc ON uc.id=um.conversation_id WHERE u.bot_id=j.bot_id AND u.state='uncertain' "
        f"AND (({task_sql} IS NOT NULL AND "
        + E.H.MESSAGE_TASK_SQL.replace("m.", "um.").replace("cv.", "uc.")
        + f"={task_sql}) "
        f"OR ({task_sql} IS NULL AND cv.kind='chat' AND um.conversation_id=m.conversation_id)))))"
    )


def scoped_sql():
    """SQL over a queued job `j`, its message `m` and conversation `cv`: true unless an operator limited the bot's
    claims to one task (bot_control.claim_task) and this job is about neither that task nor a direct subtask of it.
    Work outside the scope stays queued, untouched, until the scope is released; the scope only narrows what the
    other checks (pause, drain, readiness, the interrupted-work fence, privacy) already allow."""
    E = _E()
    task_sql = E.queued_task_sql()
    return (
        "NOT EXISTS(SELECT 1 FROM bot_control sc WHERE sc.bot=j.bot_id AND sc.claim_task IS NOT NULL "
        f"AND coalesce({task_sql},'')<>sc.claim_task AND NOT EXISTS(SELECT 1 FROM task_relations sr "
        f"WHERE sr.from_task={task_sql} AND sr.to_task=sc.claim_task AND sr.kind='parent'))"
    )


def relationship_queue_head_sql():
    """A held or interrupted relationship wake still precedes the rest of its lane."""
    E = _E()
    entity = f"$.{E.relationship_runs.REF}.entity"
    return (
        f"(j.bot_id<>'{E.relationship_runs.BOT}' OR NOT EXISTS("
        "SELECT 1 FROM jobs older JOIN messages om ON om.id=older.message_id "
        "WHERE older.bot_id=j.bot_id AND older.state IN ('queued','leased','running','input','uncertain') "
        # Job rowids preserve insertion order when two notices have the same time and no message sequence.
        "AND (older.created_at,coalesce(om.seq,0),older.rowid)<(j.created_at,coalesce(m.seq,0),j.rowid) "
        "AND om.sender_id=m.sender_id AND om.recipient_id=m.recipient_id "
        f"AND json_extract(om.refs,'{entity}')=json_extract(m.refs,'{entity}')))"
    )


def claim_scope(c: Any, bot: Any):
    """The one task `bot`'s claims are limited to, or None (scoped_sql)."""
    row = c.execute("SELECT claim_task FROM bot_control WHERE bot=?", (bot,)).fetchone()
    return row[0] if row else None


def in_scope(c: Any, scope: Any, task_id: Any):
    """Whether `task_id` is `scope` or a direct subtask of it: what a scoped bot may still be given."""
    return bool(task_id) and (
        task_id == scope
        or bool(
            c.execute(
                "SELECT 1 FROM task_relations WHERE from_task=? AND to_task=? AND kind='parent'", (task_id, scope)
            ).fetchone()
        )
    )


# Without the hint SQLite walked the covering attempts_task_bot_state_started over every task-linked attempt ever run
# (`task_id>?`) on each populated claim and its writer recheck; the partial index holds the live turns only.
LIVE_TASKS_SQL = (
    "SELECT bot_id,task_id FROM attempts INDEXED BY attempts_live_lease "
    "WHERE state IN ('leased','running') AND task_id IS NOT NULL"
)
LIVE_LANES_SQL = "SELECT bot_id,lane FROM attempts INDEXED BY attempts_live_lease WHERE state IN ('leased','running')"


def live_tasks(c: Any):
    """{(bot, task)} with a turn out now. A later wake for that bot about that task waits for the turn even when its
    lane is another one: a task moved under another of the bot's tasks mid-turn keys a new lane (session_root), and
    one task never has two turns of the same bot at once.

    Cached for the read snapshot: Health `_waiting` / `queued_reasons` and claim paths asked once per slow bot.
    Frozen: callers share it.
    """
    from . import read_cache

    values = cast(Any, read_cache).cache(c)
    key = "execution.live_tasks"
    if values is not None and key in values:
        return values[key]
    out = frozenset((r[0], r[1]) for r in c.execute(LIVE_TASKS_SQL))
    if values is not None:
        values[key] = out
    return out


def live_lanes(c: Any):
    """{(bot, lane)} with a leased or running attempt. Claim fences and Health `_waiting` ask once per bot; reuse the
    set for the current read snapshot instead of re-SELECTing and rebuilding it each time. Frozen: callers share it."""
    from . import read_cache

    values = cast(Any, read_cache).cache(c)
    key = "execution.live_lanes"
    if values is not None and key in values:
        return values[key]
    out = frozenset((r[0], r[1]) for r in c.execute(LIVE_LANES_SQL))
    if values is not None:
        values[key] = out
    return out


PRIME_QUEUED = 50  # queued messages a claim or an input poll reads together before checking them one by one


# task_engine.task()'s read of a task's open snooze, word for word, so one snapshot read serves both.
OPEN_SNOOZE_SQL = "SELECT * FROM snoozes WHERE task_id=? AND ended_at IS NULL"


def task_snoozed(c: Any, task_id: Any):
    """The task has an open snooze (backend/task_engine.py writes snoozes). Read once per snapshot: a pass over many
    queued jobs reads them together first (prime_job_checks)."""
    E = _E()
    from .read_cache import one

    return cast(Any, one)(c, E.OPEN_SNOOZE_SQL, (task_id,)) is not None


def job_message_readable(c: Any, bot: Any, message: Any):
    # Claiming the person's page request does not grant the shared bot later access to its private task.
    E = _E()
    actor = "bot:" + bot
    refs = E.H._json((message or {}).get("refs"), {}) or {}
    if (
        isinstance(refs, dict)
        and actor == E.H.assistant_actor(c)
        and (message or {}).get("sender_id") == E.H.TICO_ACTOR
        and refs.get("wake") == "assistant_follow_up"
    ):
        from . import rooms

        room = rooms.assistant_root(c, (message or {}).get("conversation_id"))
        owner = str((room or {}).get("owner_id") or "")
        if owner and (reply_id := refs.get("assistant_reply")):
            from . import task_effects

            if not task_effects.assistant_reply_readable(c, owner, E.H.message(c, reply_id)):
                return False
        return bool(owner and rooms.signs_in(c, owner)) and E.privacy.message_readable(c, owner, message)
    return E.privacy.message_readable(c, E.privacy.make_page_actor(c, actor, message), message)


def turn_meeting(msg: Any, bot: Any) -> Any:
    E = _E()
    ref = (msg.get("refs") or cast("dict[Any, Any]", {})).get("live_meeting")
    if isinstance(ref, dict) and msg["sender_id"] == E.H.TICO_ACTOR and msg["recipient_id"] == "bot:" + bot:
        return cast("dict[Any, Any]", ref)
    return None


def meeting_model(
    c: Any, settings: Any, config: Any, bot: Any, runner_id: Any, job_id: Any, ref: Any, *, preview: Any = False
):
    E = _E()
    if not ref:
        return config
    return E.CH.calls().turn_config(
        c, settings, config, bot, ref.get("meeting_id"), runner_id, job_id, ref.get("turn_id"), preview=preview
    )


def job_model(
    c: Any,
    settings: Any,
    config: Any,
    bot: Any,
    runner_id: Any,
    job_id: Any,
    task_id: Any,
    conversation_id: Any,
    check: Any,
    loads: Any = None,
):
    E = _E()
    config, note = E.task_models.pick(
        c,
        settings,
        bot,
        config,
        task_id,
        E.session_task_id(c, bot, config, task_id) if task_id else None,
        conversation_id,
        runner_id,
        job_id,
        check,
        loads=loads,
    )
    return E.check_models.apply(config, check), note


def continuation_payer(c: Any, runner: Any, bot: Any, source: Any, job: Any, loads: Any = None):
    E = _E()
    if source and E.agent_subscriptions.for_runner(c, runner, bot, source, loads=loads, job=job) is not None:
        # The saved session names a computer sign-in, with no proof it uses the selected payer.
        tool = E.model_subscriptions.RUNTIME_LABELS.get(source["runtime"], source["runtime"])
        return E.agent_subscriptions.Payment(None, f"Paid by: clear the {tool} selection to resume its saved session")
    return None


def queued_payer(
    c: Any,
    settings: Any,
    runner: Any,
    job: Any,
    followed: Any,
    message: Any,
    conversation: Any,
    task_id: Any,
    check: Any,
    loads: Any = None,
):
    E = _E()
    bot = job["bot_id"]
    ref = E.turn_meeting(message, bot)
    base = E.meeting_model(c, settings, followed, bot, runner["id"], job["id"], ref, preview=True)
    config, _ = E.job_model(c, settings, base, bot, runner["id"], job["id"], task_id, conversation["id"], check, loads)
    record = loads.record if loads is not None else E.providers.load(c, settings)
    config = E.providers.fill(record, config)
    if E.agent_subscriptions.loaded_picks(c, bot, loads) and (source := E.source_continuation(c, job["id"])):
        if held := E.continuation_payer(c, runner, bot, source, job["id"], loads):
            return source, held
    return config, E.agent_subscriptions.for_runner(c, runner, bot, config, loads=loads, job=job["id"])


def waiting_payers(
    c: Any, settings: Any, runner: Any, bot: Any, followed: Any, loads: Any = None, *, readable: Any = None
):
    """The waiting payer of each tool used by this agent's queued work."""
    E = _E()
    tools = E.agent_subscriptions.loaded_picks(c, bot, loads).keys()
    if not tools:
        return
    if loads is None:
        loads = E.claim_loads.read(c, settings, {runner["id"]: runner}, [bot])
    found: set[Any] = set()
    for job in c.execute(
        "SELECT * FROM jobs WHERE bot_id=? AND state='queued' AND held=0 ORDER BY created_at,id LIMIT ?",
        (bot, E.PRIME_QUEUED),
    ):
        if not (message := E.H.message(c, job["message_id"])) or not E.job_message_readable(c, bot, message):
            continue
        if readable is not None and not readable(message):
            continue
        room = E.H.conversation(c, message["conversation_id"])
        task = E.work_task_id(message, room)
        check = E.check_models.of(c, task, bot, loads=loads)
        config, payment = E.queued_payer(c, settings, runner, job, followed, message, room, task, check, loads)
        runtime = config["runtime"]
        if payment and not payment.subscription and runtime not in found:
            found.add(runtime)
            yield runtime, payment
            if found == tools:
                break


def job_refusal(
    c: Any,
    job: Any,
    followed: Any,
    ready: Any,
    busy: Any,
    live: Any = frozenset(),
    *,
    runner: Any = None,
    loads: Any = None,
    settings: Any = None,
    worktree_waits: Any = None,
    preparing: Any = False,
):
    """Why the claim passes over one queued job of a bot claim_refusal let through, or None when it hands it out.
    `followed` is the bot's followed config; `busy` the taken (bot, lane) pairs; `live` the (bot, task) pairs with a
    turn out (live_tasks); `runner` the computer's row, whose company subscription signs a check's runtime in; `loads`
    the claim's reads (claim_loads), whose open holds answer a job's own wait with no statement. A job waiting out its
    claim error is never asked (claim_waiting)."""
    E = _E()
    ready = E.runner_readiness.local_sign_ins(ready)
    message = E.H.message(c, job["message_id"])
    if not message or not E.job_message_readable(c, job["bot_id"], message):
        return "unreadable"
    # The bot's budget and back-off are the bot's own state: an error reading them is shared_check's, and the whole
    # bot is passed over. The checks below depend on this job, so an error in them holds this job alone.
    with E.shared_check():
        if why := E.holds.why(c, job["bot_id"], kinds=E.holds.CLAIM_JOB, message=message, job=job, claim=True):
            return why  # over its run budget or waiting out failed runs: except for a person's message
    conversation = E.H.conversation(c, message["conversation_id"])
    task_id = E.work_task_id(message, conversation)
    if (
        task_id
        and message.get("sender_id") == E.H.TICO_ACTOR
        and not E.H.in_person_name(message)
        and E.task_snoozed(c, task_id)
    ):
        # Tico wakes no bot about a snoozed task (docs/dev/pipelines-v3.md, rule 7); a person still can, through the
        # Tico's carrier of their own message too (task_wakes.may_start).
        return "task_wait"
    if E.setup_drafts.status(c, task_id, loads) == E.setup_drafts.WAITING:
        return E.setup_drafts.DRAFT_WAIT  # a setup draft runs only after its person's Send, whoever wrote since
    refs = message.get("refs") or cast("dict[Any, Any]", {})
    # Whose turn a task is the engine's to say: it writes a task's wake only for the bot whose turn it is and cancels
    # it when the turn moves on (backend/task_wakes.py), so the claim does not judge a task's waits again.
    wanted = E.check_models.of(c, task_id, job["bot_id"], loads=loads)
    config = E.check_models.apply(followed, wanted)
    if E.setup_drafts.on_gateway(E.setup_drafts.no_gateway(config), wanted) and E.setup_drafts.waits_for_plan(
        c, settings, job["bot_id"], loads
    ):
        # A turn on a Gateway model or check before the company's first plan, which start_claimed refuses, is passed
        # over here too, so it never fills a claim's picks ahead of the assistant's; a setup draft's says so.
        return (
            E.setup_drafts.DRAFT_NEEDS_PLAN if E.setup_drafts.status(c, task_id, loads) else E.setup_drafts.NEEDS_PLAN
        )
    bot = job["bot_id"]
    choices = (
        E.agent_subscriptions.loaded_picks(c, bot, loads)
        if runner is not None and settings is not None and bot != E.relationship_runs.BOT
        else cast("dict[Any, Any]", {})
    )
    payment = None
    if choices:
        config, payment = E.queued_payer(
            c, settings, runner, job, followed, message, conversation, task_id, wanted, loads
        )
    payer = payment.subscription if payment else None
    if E.reconnects.verify_waits(c, task_id, runtime=config.get("runtime", ""), payer=payer):
        return "verify_wait"
    if runner is not None and settings is not None:
        if choices:
            record = loads.record if loads is not None else E.providers.load(c, settings)
            machine = E.bot_readiness(ready, bot)
            runtime = config["runtime"]
            state = (ready.get("runtimes") or cast("dict[Any, Any]", {})).get(runtime) or cast("dict[Any, Any]", {})
            if payment is not None:
                if not payment.subscription:
                    return "payer_update" if payment.update else "payer_wait"
                if not preparing and bot not in (ready.get("bots") or cast("dict[Any, Any]", {})):
                    return "readiness_unknown"
                if not state.get("installed") or (
                    not preparing
                    and machine.get("ready") is not True
                    and (
                        machine.get("repository_present") is not True or machine.get("configuration_valid") is not True
                    )
                ):
                    return "not_ready"
                ready = E.model_subscriptions.covered(ready, [runtime])
            else:
                gateway = E.gateway_connection.is_tico(config.get("model"))
                waits = E.models_preset.waiting(record, ready, config)
                if (gateway or waits) and E.cloud_access.frozen(c, loads.access if loads else E.cloud_access.access(c)):
                    return "out_of_credit"
                if (gateway or waits) and E.setup_drafts.waits_for_plan(c, settings, bot, loads):
                    return E.setup_drafts.NEEDS_PLAN
                if gateway and not E.models_preset.runs_gateway(ready):
                    return "not_isolated" if ready.get("isolated") is False else "isolation_unknown"
                if not preparing and bot not in (ready.get("bots") or cast("dict[Any, Any]", {})):
                    return "readiness_unknown"
                if waits:
                    if (
                        not preparing
                        and (
                            machine.get("repository_present") is not True
                            or machine.get("configuration_valid") is not True
                        )
                    ) or not (
                        (ready.get("runtimes") or cast("dict[Any, Any]", {})).get(E.models_preset.GATEWAY_RUNTIME)
                        or cast("dict[Any, Any]", {})
                    ).get("installed"):
                        return "not_ready"
                    if E.gateway_wait(c, runner["id"], bot, loads, strict=True):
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
                if not gateway and E.signed_in_by_lapsed_plan(ready, {**machine, "runtime": runtime}, {}):
                    return "sign_in_missing"
                if (
                    not gateway
                    and state.get("authenticated") == "rejected"
                    and not machine.get("profile")
                    and machine.get("sign_in") != "ready"
                ):
                    return "sign_in_rejected"
                if not waits and E.login_refusal(c, settings, runner["id"], bot, config, job["id"], loads=loads):
                    return "cooling_off"
        elif E.login_refusal(c, settings, runner["id"], bot, config, job["id"], loads=loads):
            return "cooling_off"
    if not E.check_models.runs_here(ready, wanted) or (wanted and E.check_models.held(c, task_id)):
        return "check_model"
    if wanted and not E.H.in_person_name(message) and E.check_models.dropped(c, task_id):
        return "check_model"  # hold_unrunnable cancels it on the scheduler's next tick
    if (
        wanted
        and runner is not None
        and E.gateway_connection.is_tico(wanted.get("model"))
        and E.login_holds.holding(c, runner["id"], E.login_holds.GATEWAY, E.login_holds.GATEWAY_RUNTIME, job["id"])
    ):
        return "cooling_off"  # a check on a Tico model waits on the Gateway's hold and its one probe
    lane = E.job_lane(c, job["bot_id"], config, message, conversation)
    if (job["bot_id"], lane) in busy or (job["bot_id"], task_id) in live or E.filer_live(c, message):
        return "lane_held"
    if E.turn_moved_on(c, job["bot_id"], task_id, refs, live or None):
        return "task_turn_out"
    if runner is not None and job["attempt_id"]:
        if E.compute_pool.fresh_recovery(job) and not E.runner_starts_fresh(runner):
            return "continuation_home"
        saved = E.continuation_run(c, job["id"], loads)
        if saved and saved["runner_id"] != runner["id"] and not saved["retired"]:
            return "continuation_home"
    if task_id and runner is not None:
        from .worktrees import worktree_homes  # pyright: ignore[reportUnknownVariableType] - untyped module

        root = (
            lane.removeprefix("task:")
            if lane.startswith("task:")
            else E.session_task_id(c, job["bot_id"], config, task_id)
        )
        homes = cast(Any, worktree_homes)(
            c, job["bot_id"], task_id, root, loads.worktree_links if loads is not None else None
        )
        if homes and homes != {runner["id"]}:
            if worktree_waits is not None:
                worktree_waits[job["id"]] = homes
            return "worktree_conflict" if len(homes) > 1 else "worktree_home"
    return E.holds.why(c, job["bot_id"], kinds=(E.holds.HANDED_BACK,), job=job, loads=loads)


def turn_moved_on(c: Any, bot: Any, task_id: Any, refs: Any, live: Any = None):
    """Whether this job, a turn the engine gave `bot` on a task (a `task_turn` wake), waits for another bot's turn on
    the same visit that is still out though the task no longer waits on that bot: the task was given to `bot` while the
    other's run was under way. That run ends as it would have (a check it was doing still settles as the check). One
    task has one turn of its work at a time, keyed on the task and its visit, not on the bot, so two bots never build
    one task at once (#171). A bot the task still waits on (asked for an OK or an answer) has a turn of its own and
    holds nothing. `live` is the claim's live_tasks: with no other bot's turn out on the task there, nothing more is
    read."""
    E = _E()
    visit = refs.get("visit")
    if not task_id or refs.get("wake") != "task_turn" or not visit:
        return False
    if not any(task == task_id and other != bot for other, task in (E.live_tasks(c) if live is None else live)):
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
    if not row or (row.get("visit") or cast("dict[Any, Any]", {})).get("id") != visit:
        return False  # the task moved on: this wake is about a visit that ended, and the engine drops it
    turns = {str(E.H.actor_id(who)) for who in waiting_on.turns(c, row)}
    return any(other not in turns for other in others)


# How long a queued job waits before it is claimed ahead of task rank, oldest first. Rank alone let a job with no
# task (a plain message to the bot) wait behind every newer task job: on Nov 13 a bot at its turns-at-once limit left
# four such messages queued 97+ minutes while task work kept arriving.
QUEUE_STARVE_S = 30 * 60


# How long a task a bot filed for itself waits for the turn that filed it. Long enough for that turn to finish or
# drop it (on Oct 22 that took 9 s); short enough that work it meant to run beside itself is not held behind a long
# build or a login wait.
FILER_HOLD_S = 300


def filer_live(c: Any, message: Any):
    """Whether this is the first notice of a task its bot filed for itself in a turn still out (refs.filed_in,
    H.task_create), filed under FILER_HOLD_S ago. It starts the task's turn once that turn ends or the hold passes; a
    task the filing turn finished by then is canceled by the claim's obsolete-notice check instead, so the bot never
    runs twice on one thought (Dev 359)."""
    E = _E()
    filed_in = (message.get("refs") or cast("dict[Any, Any]", {})).get("filed_in")
    return (
        bool(filed_in)
        and message["sender_id"] == E.H.TICO_ACTOR
        and message["created_at"] > E.H.shift(E.H.now(), seconds=-E.FILER_HOLD_S)
        and c.execute("SELECT 1 FROM attempts WHERE id=? AND state IN ('leased','running')", (filed_in,)).fetchone()
        is not None
    )


def bot_refusal(c: Any, settings: Any, runner_id: Any, bot: Any):
    """Why `runner_id`'s next claim would give none of `bot`'s queued work, by the claim's own rules (claim_refusal,
    the interrupted-work fence, job_refusal) and the busy lists the runner sent with its latest claim; None when it
    could take one. For Health, about a bot with no leased or running attempt: the reason of its oldest held job."""
    E = _E()
    return E.bot_claimable(c, settings, runner_id, bot)[0]


RUNNER_SQL = "SELECT * FROM runners_with_state WHERE id=?"


def queued_jobs_sql(bots: Any = None, *, sampled: Any = False):
    """A bot's queued jobs in the order its claim takes them, each with whether the interrupted-work fence and a claim
    scope let it through and whether it is first in its relationship lane. With `bots`, the same rows for all of them
    at once (prime_claimables)."""
    E = _E()
    return (
        f"SELECT j.*,m.sender_id,{E.H.in_person_name_sql()} person_sent,{E.unfenced_sql()} free,{E.scoped_sql()} in_scope,"
        f"{E.task_quarantine.free_sql(E.queued_task_sql())} quarantine_free,{E.relationship_queue_head_sql()} lane_head "
        "FROM jobs j "
        "JOIN messages m ON m.id=j.message_id JOIN conversations cv ON cv.id=m.conversation_id "
        f"WHERE j.bot_id{'=?' if bots is None else ' IN (' + ','.join('?' * len(bots)) + ')'} "
        "AND j.state='queued' AND j.held=0 "
        # A turn refused while its full Claude login was being refreshed waits for the new token (claude_login.gap).
        f"AND NOT {E.claude_login.PARKED_SQL} "
        + (
            "AND j.id IN (SELECT value FROM json_each(?)) ORDER BY j.created_at,j.id"
            if sampled
            else f"ORDER BY j.redirect DESC,CASE WHEN {E.H.in_person_name_sql()} THEN 0 ELSE 1 END,j.created_at,lane_head DESC,j.id"
        )
    )


def prime_claimables(c: Any, bots: Any, first: int | None = 3, *, loads: Any = None):
    """What bot_claimable reads for each of these bots with queued work, one table at a time: the computer's row, the
    bot's configuration, its queued jobs and (for the first few of each) their messages, rooms and tasks. `first`
    None reads every queued job's message: Health walks the whole queue (`queued_reasons`), and the first few are
    only enough for the claim's next job. Outside a snapshot nothing is kept."""
    E = _E()
    from . import readiness, run_failures
    from .read_cache import cache, configs as cached_configs, prime, prime_rows

    if cast(Any, cache)(c) is None:
        return
    bots = set(bots)
    all_configs = {r["bot"]: r for r in cast(Any, cached_configs)(c)}
    all_jobs: list[Any] = []
    for part in E.H.chunks(sorted(bots)):
        cast(Any, run_failures).prime_person_waiting(c, part)
        marks = ",".join("?" * len(part))
        draining = {
            r["bot"]: r["draining"]
            for r in c.execute(
                f"SELECT bc.bot,{E.DRAINING_SQL.replace('a.bot', 'bc.bot')} draining FROM bot_config bc "
                f"WHERE bc.bot IN ({marks})",
                part,
            )
        }
        found = {
            s: {"config": all_configs[s]["config"], "draining": draining.get(s, 0)} for s in part if s in all_configs
        }
        cast(Any, prime)(c, E.CLAIM_CONFIG_SQL, {(s,): found.get(s) for s in part})
        cast(Any, prime)(
            c,
            cast(Any, readiness).CONFIG_SQL,
            {(s,): E.BS.OneRow((all_configs[s]["config"],)) if s in all_configs else None for s in part},
        )
        jobs = {s: cast("list[Any]", []) for s in part}
        for row in c.execute(E.queued_jobs_sql(part), part):
            jobs[row["bot_id"]].append(row)
        cast(Any, prime_rows)(c, E.queued_jobs_sql(), {(s,): queue for s, queue in jobs.items()})
        E.privacy.snapshot(c)
        waiting = [job["message_id"] for queue in jobs.values() for job in (queue if first is None else queue[:first])]
        E.privacy.prime_queued(c, E.H.prime_messages(c, waiting).values())
        if first is None:
            all_jobs.extend(job for queue in jobs.values() for job in queue)
    if first is None:
        E.prime_job_checks(c, all_jobs, loads)
        if loads is not None:
            loads.queued_bots.update(bots)


def prime_job_continuations(c: Any, jobs: Any, loads: Any):
    """Read exact continuations together, including whether their computer is still registered."""
    E = _E()
    from .read_cache import prime, projected

    if not jobs:
        return
    ids = [job["id"] for job in jobs]
    cols = ("runner_id", "thread_id", "source", "retired")
    found = dict.fromkeys(ids)
    for row in c.execute(
        f"SELECT {E.CONTINUATION_FIELDS},job_id {E.CONTINUATION_FROM} "
        f"WHERE job_id IN (SELECT value FROM json_each(?)) AND {E.CONTINUATION_WHERE} {E.CONTINUATION_ORDER}",
        (json.dumps(ids),),
    ):
        if found[row["job_id"]] is None:
            found[row["job_id"]] = projected(row, cols)
    if loads is not None:
        loads.continuations.update(found)
    cast(Any, prime)(c, E.CONTINUATION_SQL, {(job_id,): row for job_id, row in found.items()})


def prime_job_checks(c: Any, jobs: Any, loads: Any):
    """Batch the queued jobs' continuation, worktree, check model, session root and snooze reads."""
    E = _E()
    from .read_cache import prime
    from .worktrees import worktree_links  # pyright: ignore[reportUnknownVariableType] - untyped module

    if not jobs:
        return
    E.prime_job_continuations(c, jobs, loads)
    pairs: set[Any] = set()
    for job in jobs:
        message = E.H.message(c, job["message_id"])
        if not message:
            continue
        pairs.add((E.work_task_id(message, E.H.conversation(c, message["conversation_id"])), job["bot_id"]))
    E.check_models.prime(c, pairs)
    # The session root each job's lane is keyed on (session_task_id), with every ancestor the walk reaches.
    E.H.prime_session_roots(c, [task_id for task_id, _ in pairs])
    tasks = {task_id for task_id, _ in pairs if task_id}
    if loads is not None:
        loads.worktree_links.update(cast(Any, worktree_links)(c, tasks - loads.worktree_links.keys()))
    snoozed: dict[Any, Any] = {}
    for part in E.H.chunks(sorted(tasks)):
        for row in c.execute(
            "SELECT * FROM snoozes WHERE task_id IN (%s) AND ended_at IS NULL ORDER BY rowid"
            % ",".join("?" * len(part)),
            part,
        ):
            snoozed.setdefault(row["task_id"], row)
    cast(Any, prime)(c, E.OPEN_SNOOZE_SQL, {(task_id,): snoozed.get(task_id) for task_id in tasks})
    E.reconnects.prime_verify(c, tasks)


def prime_samples(c: Any, settings: Any, runners: Any, samples: Any):
    """Before `queued_reasons` is asked about these bots' sampled jobs, {bot: job ids}: what each ask reads, one table
    at a time for all of them. Returns the shared claim_loads for the asks, None when there is nothing to share."""
    E = _E()
    from .read_cache import cache, prime_rows

    samples = {bot: ids for bot, ids in samples.items() if ids}
    if not samples or cast(Any, cache)(c) is None:
        return None
    loads = E.claim_loads.read(c, settings, dict(runners), list(samples))
    for part in E.H.chunks(sorted(samples)):
        jobs = {bot: cast("list[Any]", []) for bot in part}
        for row in c.execute(
            E.queued_jobs_sql(part, sampled=True), (*part, json.dumps([i for bot in part for i in samples[bot]]))
        ):
            jobs[row["bot_id"]].append(row)
        cast(Any, prime_rows)(
            c, E.queued_jobs_sql(sampled=True), {(bot, json.dumps(samples[bot])): jobs[bot] for bot in part}
        )
        found = [job for bot in part for job in jobs[bot]]
        messages = E.H.prime_messages(c, [job["message_id"] for job in found])
        E.H.prime_conversations(c, [row["conversation_id"] for row in messages.values()])
        E.prime_job_checks(c, found, loads)
    return loads


def bot_claimable(
    c: Any,
    settings: Any,
    runner_id: Any,
    bot: Any,
    default: Any = None,
    oldest: Any = False,
    with_job: Any = False,
    *,
    loads: Any = None,
    ignore_refusals: Any = (),
) -> Any:
    """(reason, first, person) for `bot`'s queued work on `runner_id`'s next claim: `reason` as bot_refusal says it;
    otherwise None with `first`, when the job the claim would hand out next was queued, and `person`, True when a
    person sent it. The scan keeps the claim's own order (Execution.candidate: a redirect, then a person's message, then
    a builder hand-off, then the longest waiting), so Health ages the job the claim would take: an old held job beside a young free one is
    neither held nor slow, and neither is an old free job behind a young chat the claim takes first.
    `oldest` diagnoses the oldest job outside a held lane; `with_job` also returns its ID for
    observation aging and message-level authorization.
    `ignore_refusals` diagnoses work past last-boot holds on a sleeping cloud machine; admission never uses it."""
    E = _E()

    def result(reason: Any, first: Any = None, person: Any = None, job: Any = None) -> Any:
        values = (reason, first, person, job)
        return values if with_job else values[:3]

    # Diagnostics skip a held lane to explain the oldest job that could use another lane.
    from .read_cache import one, readiness, rows  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

    runner = cast(Any, one)(c, E.RUNNER_SQL, (runner_id,))
    row = cast(Any, one)(c, E.CLAIM_CONFIG_SQL, (bot,))
    if not runner:
        return result(None)
    if not row:
        return result("config")  # the claim reads only bots with a configuration
    held_bots, held_lanes = E.claimed_busy(runner_id)
    # Parsed once a snapshot for every bot asked about on this computer; the claim's checks only read it.
    ready = cast(Any, readiness)(c, runner_id, runner["readiness"])
    why, config = E.claim_refusal(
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
    lane = E.people_only(why, config)
    if why and not lane:
        if oldest:
            first = min(
                cast(Any, rows)(c, E.queued_jobs_sql(), (bot,)), key=lambda j: (j["created_at"], j["id"]), default=None
            )
            return result(why, first["created_at"] if first else None, job=first["id"] if first else None)
        return result(why)
    busy = set(E.live_lanes(c)) | held_lanes
    live = E.live_tasks(c)
    followed, refused = cast(Any, follow)(c, bot, config), None  # refused: (created, reason) of the oldest held job
    queue = cast(Any, rows)(c, E.queued_jobs_sql(), (bot,))
    for job in sorted(queue, key=lambda j: (j["created_at"], j["id"])) if oldest else queue:
        person = bool(job["person_sent"])
        why = (
            "bot_limit"
            if lane and not person
            else E.job_reason(c, settings, runner, job, followed, ready, busy, live, loads)
        )
        if why is None or why in ignore_refusals or (oldest and why != "lane_held"):
            return result(None if why in ignore_refusals else why, job["created_at"], person, job["id"])
        if refused is None or job["created_at"] < refused[0]:
            refused = (job["created_at"], why, person, job["id"])
    return result(refused[1], refused[0] if oldest else None, refused[2], refused[3]) if refused else result(None)


def queued_reasons(
    c: Any,
    settings: Any,
    runner_id: Any,
    bot: Any,
    default: Any = None,
    *,
    oldest: Any = False,
    loads: Any = None,
    ignore_refusals: Any = (),
    sample: Any = None,
    worktree_waits: Any = None,
):
    """Each queued job with its own claim reason; common bot fences are read once. `ignore_refusals`: last-boot holds
    to look past, as bot_claimable takes it."""
    E = _E()
    from .read_cache import one, readiness, rows  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

    runner = cast(Any, one)(c, E.RUNNER_SQL, (runner_id,))
    row = cast(Any, one)(c, E.CLAIM_CONFIG_SQL, (bot,))
    if not runner:
        return
    if loads is None and E.agent_subscriptions.picks(c, bot):
        loads = E.claim_loads.read(c, settings, {runner_id: runner}, [bot])
    held_bots, held_lanes = E.claimed_busy(runner_id)
    # Shared with bot_claimable and Health's other asks of this computer in the snapshot; read only.
    ready = cast(Any, readiness)(c, runner_id, runner["readiness"])
    why, config = (
        E.claim_refusal(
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
        else ("config", cast("dict[Any, Any]", {}))
    )
    queue = (
        cast(Any, rows)(c, E.queued_jobs_sql(), (bot,))
        if sample is None
        else cast(Any, rows)(c, E.queued_jobs_sql(sampled=True), (bot, json.dumps(sample)))
    )
    if oldest:
        queue = sorted(queue, key=lambda j: (j["created_at"], j["id"]))
    lane = E.people_only(why, config)
    if why and not lane:
        for job in queue:
            yield job, why
        return
    busy = set(E.live_lanes(c)) | held_lanes
    followed = cast(Any, follow)(c, bot, config)
    live = E.live_tasks(c)
    for job in queue:
        if lane and not job["person_sent"]:
            yield job, "bot_limit"
            continue
        why = E.job_reason(c, settings, runner, job, followed, ready, busy, live, loads, worktree_waits=worktree_waits)
        yield job, None if why in ignore_refusals else why


def claim_waiting(c: Any, job: Any, loads: Any = None):
    """Whether the queued `job` waits out its own claim error's back-off (bot_stops.hold_job): the claim passes it over
    before any check, as it once did held jobs in its query. With the claim's `loads`, no statement."""
    E = _E()
    return E.holds.why(c, job["bot_id"], kinds=(E.holds.CLAIM_HELD,), job=job, loads=loads) is not None


def job_reason(
    c: Any,
    settings: Any,
    runner: Any,
    job: Any,
    followed: Any,
    ready: Any,
    busy: Any,
    live: Any,
    loads: Any,
    *,
    worktree_waits: Any = None,
):
    """Why the claim passes over one queued job (a queued_jobs_sql row) of a bot claim_refusal let through, or None:
    the one per-job answer bot_claimable and queued_reasons give. A claim scope, the interrupted-work fence and a
    quarantine on its task or chat come from the row; the rest is job_refusal's, then the job's own login hold."""
    E = _E()
    if not job["in_scope"]:
        return "scoped"
    if not job["free"]:
        return "uncertain" if job["quarantine_free"] else E.holds.TASK_QUARANTINE
    if not job["lane_head"]:
        return "lane_held"
    if E.claim_waiting(c, job, loads):
        return E.holds.CLAIM_HELD
    return E.job_refusal(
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
