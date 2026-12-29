# pyright: strict
"""Usage limits and what lifts them: limit cooldowns and resets, holds after a model, connection or login change,
gateway waits, the login a run uses and its fallbacks, and the continuations a limited run hands its work to.
execution.py re-exports every name here, and the code reaches execution's own helpers through `_E()` at call time,
so a test that patches `execution.<name>` still reaches it.
"""

import json
import re
from typing import Any, cast


# What execution re-exports: the private ones too, which execution itself and its callers use.
__all__ = [
    "LIMIT_COOLDOWN",
    "LIMIT_COOLDOWN_LONG",
    "LIMIT_RESET_MAX",
    "LIMIT_STRIKES",
    "BILLING_LIMIT_RE",
    "model_changed_since",
    "ran_another_model",
    "model_choice",
    "model_change_hold",
    "lift_after_model_change",
    "lift_after_connection_change",
    "relieve",
    "lift_limited_on_computer",
    "lift_after_login_switch",
    "limit_streak",
    "limit_errors",
    "outage_only",
    "CONTINUE_NOTE",
    "capacity_continuation",
    "CONTINUATION_SOURCE",
    "CONTINUATION_CAPACITY",
    "CONTINUATION_WHERE",
    "CONTINUATION_ORDER",
    "CONTINUATION_FIELDS",
    "CONTINUATION_FROM",
    "CONTINUATION_SQL",
    "continuation_run",
    "source_continuation",
    "continuation_thread",
    "LAST_LIMIT_SQL",
    "last_limit",
    "billing_limit",
    "provider_reset",
    "limit_cooldown",
    "reset_cooldown",
    "limit_until",
    "release_limits",
    "empty_fallback_interruption",
    "note_reset_wait",
    "fallback_mark",
    "limit_lifted",
    "person_wrote_since",
    "PLACE_SQL",
    "cooling_off_loads",
    "cooling_off",
    "gateway_admit",
    "gateway_waits",
    "gateway_wait",
    "_limits_login",
    "clear_limits",
    "own_login_hold",
    "signed_in_by_lapsed_plan",
    "login_refusal",
    "primary_hold",
    "login_wait",
    "fallback_uses_primary_login",
    "without_unknown_fallback",
    "restrict_fallbacks",
    "fallback_choice",
    "login_key",
    "verify_link",
]


def _E() -> Any:
    from . import execution

    return cast(Any, execution)


# The wait after a usage limit whose provider gave no reset time; a reported reset is used instead.
LIMIT_COOLDOWN = 1800  # seconds a bot waits after its runtime reported a usage limit


LIMIT_COOLDOWN_LONG = 7200  # after the third limit in a row: the subscription window is spent, not busy


LIMIT_RESET_MAX = 8 * 86400  # a reported reset further off than a weekly window is not believed


LIMIT_STRIKES = 3


# An API key's own quota or billing refusal: the fix is the key's plan and billing, not waiting out a subscription window.
BILLING_LIMIT_RE = re.compile(
    r"quota exceeded\. check your plan|exceeded your current quota|insufficient[_ ]quota", re.I
)


def model_changed_since(c: Any, bot: Any, since: Any):
    """Whether a person moved the bot to another model in Settings after `since`, a turn's lease. Only for a turn
    leased before its claim recorded the model it handed out (ran_another_model)."""
    return (
        c.execute(
            "SELECT 1 FROM bot_transitions WHERE bot=? AND kind='model' AND state='applied' AND applied_at>? LIMIT 1",
            (bot, since),
        ).fetchone()
        is not None
    )


def ran_another_model(c: Any, settings: Any, attempt: Any):
    """Whether the bot is now set to another runtime or model than the one its claim handed this turn. The turn runs
    on what it was handed, so what it meets (a usage limit, a provider thread) is that model's, not the bot's now
    (Dev 334: a rate-limited bot can be moved off the spent model while a turn is out). An effort change, or a move
    away and back, leaves the turn on the bot's own model, and its limit holds (Dev 353). A turn on a task model or
    a check model ran on that one, so the bot's own model moving says nothing about it."""
    E = _E()
    if E.task_models.off_bot_model(c, attempt["id"]):
        return False
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

    row = E.BS.one(c, attempt["bot_id"])
    now = E.providers.bot_choice(
        c, settings, cast(Any, follow)(c, attempt["bot_id"], json.loads(row[0]) if row and row[0] else {})
    )
    # A whole attempts row already says what the claim handed out; only a caller's shorter one is read again.
    handed = (
        attempt
        if {"handed_runtime", "handed_model"} <= set(attempt.keys())
        else c.execute("SELECT handed_runtime,handed_model FROM attempts WHERE id=?", (attempt["id"],)).fetchone()
    )
    if not handed or handed["handed_runtime"] is None:
        return E.model_changed_since(c, attempt["bot_id"], attempt["created_at"])
    return (handed["handed_runtime"], handed["handed_model"]) != tuple(now)


def model_choice(c: Any, settings: Any, bot: Any):
    """The (runtime, model) the bot's own turns are handed now."""
    E = _E()
    row = E.BS.one(c, bot)
    return tuple(E.providers.bot_choice(c, settings, json.loads(row[0]) if row and row[0] else {}))


def model_change_hold(c: Any, settings: Any, bot: Any):
    """Why the model a limited bot was just moved to waits too, or "": its login on the bot's computer is held
    (backend/login_holds.py), "gateway" when that login is the Tico AI Gateway's (the new model is a Tico model on the
    same company key). Only then does the bot stay Rate limited after the move (Dev 353)."""
    E = _E()
    hold = E.own_login_hold(c, settings, bot)
    if (hold.get("until") or "") > E.H.now():
        return "gateway" if hold.get("profile") == E.login_holds.GATEWAY else "login"
    return ""


def lift_after_model_change(c: Any, settings: Any, actor: Any, bot: Any, was: Any):
    """A person moved the bot from `was` (model_choice before the change) to another model: a usage limit that was the
    old model's lifts, and the new model starts on the queued work now. A turn still out on the old model keeps the bot
    at work. When the new model waits on the same spent login or Gateway key (model_change_hold), the bot stays Rate
    limited and says so. An effort-only change leaves the bot on the spent model: nothing lifts."""
    E = _E()
    if (E.H.status(c, bot) or cast("dict[Any, Any]", {})).get("state") != "limited" or E.model_choice(
        c, settings, bot
    ) == tuple(was):
        return
    why = E.model_change_hold(c, settings, bot)
    shared = "the same Tico AI Gateway key" if why == "gateway" else "the same login"
    E.relieve(
        c,
        settings,
        actor,
        bot,
        "Model changed",
        held=f"Model changed; the new model uses {shared}, which is still at its usage limit",
        free="Model changed; queued work resumes",
    )


def lift_after_connection_change(c: Any, settings: Any, actor: Any, bot: Any):
    """The bot's connection changed (it moved to another computer, so another login; a computer's login was switched
    to another account): a usage limit it showed was the previous login's. Only a hold on the login it runs on now
    counts (backend/login_holds.py): with none the bot is free and its queued work starts now; with one (and no
    fallback to take the turn) it shows Rate limited and names that hold's end."""
    E = _E()
    hold = E.own_login_hold(c, settings, bot)
    until = hold.get("until") or ""
    held = (
        "Connection changed; the Tico AI Gateway key is still at its usage limit"
        if hold.get("profile") == E.login_holds.GATEWAY
        else "Connection changed; the new login is at its usage limit"
        + (f" until {until[11:16]} UTC" if until > E.H.now() else "")
    )
    E.relieve(c, settings, actor, bot, "Connection changed", held=held, free="Connection changed; queued work resumes")


def relieve(c: Any, settings: Any, actor: Any, bot: Any, reason: Any, held: Any = "", free: Any = ""):
    """The one way a bot's usage-limit status follows the login holds after something changed them (Try now, another
    connection or model, a hold that ran out): it shows Rate limited exactly while cooling_off says its next turn
    waits. `held` is its line while a hold still keeps it waiting (empty: its status is left as it is), `free` its line
    once none does. Returns whether it is free."""
    E = _E()
    if E.cooling_off(c, settings, bot):
        if held:
            E.H.status_set(c, actor, bot, state="limited", focus=held, reason=reason)
        return False
    if (E.H.status(c, bot) or cast("dict[Any, Any]", {})).get("state") == "limited":
        out = c.execute(
            "SELECT 1 FROM attempts WHERE bot_id=? AND state IN ('leased','running') LIMIT 1", (bot,)
        ).fetchone()
        until = E.own_login_hold(c, settings, bot).get("until") or ""
        if free and until > E.H.now():
            # Its own login is still held, but a fallback takes its turns (login_refusal).
            free = f"Its login is at its usage limit until {until[11:16]} UTC; queued work runs on its fallback"
        E.H.status_set(
            c,
            actor,
            bot,
            state="running" if out else "idle",
            focus="Working on other tasks" if out else free,
            reason=reason,
        )
    return True


def lift_limited_on_computer(c: Any, settings: Any, actor: Any, runner_id: Any, runtime: Any):
    """Re-judge each Rate limited bot on this computer that runs `runtime`, as its primary or its named fallback
    (lift_after_connection_change). Its config is the one a claim runs (shared_bots.follow). Call it after the
    computer's sign-in for `runtime` has changed in the database: the re-judge reads the login the bot would use now."""
    E = _E()
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

    record = E.providers.load(c, settings)
    for row in c.execute(
        "SELECT s.bot FROM bot_status s JOIN assignments a ON a.bot=s.bot "
        "WHERE s.state='limited' AND a.runner_id=? ORDER BY s.bot",
        (runner_id,),
    ).fetchall():
        config = E.BS.one(c, row[0])
        filled = E.providers.fill(
            record, cast(Any, follow)(c, row[0], json.loads(config[0]) if config and config[0] else {})
        )
        if runtime == filled.get("runtime") or runtime in E.model_subscriptions.turn_runtimes(filled):
            E.lift_after_connection_change(c, settings, actor, row[0])


def lift_after_login_switch(c: Any, settings: Any, actor: Any, runner_id: Any, runtime: Any):
    """A computer's login for `runtime` was switched to another account or key: the hold on it was the old account's.
    It ends as Try now does (login_holds.try_now: one probe turn tests the new account), and every bot that was
    Rate limited on it is freed."""
    E = _E()
    for key in {k for k in (E.login_holds.canonical(c, runner_id, "", runtime), "") if k is not None}:
        E.login_holds.try_now(c, runner_id, key, runtime)
    E.lift_limited_on_computer(c, settings, actor, runner_id, runtime)


def limit_streak(c: Any, bot: Any):
    """How many of the bot's latest finished attempts in a row ended on a usage limit (capped
    at LIMIT_STRIKES; a lapsed lease or any other outcome ends the run)."""
    E = _E()
    streak = 0
    for row in c.execute(
        "SELECT result FROM attempts WHERE bot_id=? AND state IN ('completed','failed','interrupted') "
        "AND json_extract(result,'$.check') IS NULL ORDER BY created_at DESC LIMIT ?",
        (bot, E.LIMIT_STRIKES),
    ):
        if not (row[0] and json.loads(row[0]).get("limited")):
            break
        streak += 1
    return streak


def limit_errors(c: Any, attempt_id: Any):
    """The runtime's latest error texts on an attempt, newest first."""
    return [
        str(json.loads(row["payload"]).get("error") or "")
        for row in c.execute(
            "SELECT payload FROM attempt_events WHERE attempt_id=? AND kind='error' ORDER BY seq DESC LIMIT 8",
            (attempt_id,),
        )
    ]


def verify_link(c: Any, attempt_id: Any):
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


def outage_only(c: Any, attempt_id: Any):
    """Whether every error the attempt's runtime reported is a Cloudflare 5xx page (clients/gateway.py edge_outage)."""
    E = _E()
    errors = [error for error in E.limit_errors(c, attempt_id) if error]
    return bool(errors) and all(E.gateway.edge_outage(error) for error in errors)


# Said to the turn that continues one the model's capacity stopped (capacity_continuation): its thread holds what it did.
CONTINUE_NOTE = (
    "\n\nTico: the model was at capacity and stopped your previous turn on this request partway through. "
    "This turn continues that same session once the model is free again: carry on from where it stopped, "
    "and do not repeat anything it already did."
)


def capacity_continuation(c: Any, job_id: Any):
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
    f"a.runner_id,thread_id,CASE WHEN {CONTINUATION_SOURCE} THEN result END AS source,"
    "CASE WHEN a.runner_id<>'' AND r.id IS NULL THEN json_extract(a.wake,'$.burst') IS NOT TRUE ELSE 0 END AS retired"
)


CONTINUATION_FROM = "FROM attempts a LEFT JOIN runners r ON r.id=a.runner_id AND r.revoked_at IS NULL"


CONTINUATION_SQL = (
    f"SELECT {CONTINUATION_FIELDS} {CONTINUATION_FROM} WHERE job_id=? "
    f"AND {CONTINUATION_WHERE} {CONTINUATION_ORDER} LIMIT 1"
)


def continuation_run(c: Any, job_id: Any, loads: Any = None):
    E = _E()
    from .read_cache import one

    if loads is not None and job_id in loads.continuations:
        return loads.continuations[job_id]
    return cast(Any, one)(c, E.CONTINUATION_SQL, (job_id,))


def source_continuation(c: Any, job_id: Any, loads: Any = None) -> Any:
    """The actual quota- or capacity-stopped fallback, bound to its job instead of the primary session."""
    E = _E()
    row = E.continuation_run(c, job_id, loads)
    saved = json.loads(row["source"]).get('source_continuation') if row and row["source"] else None
    if not isinstance(saved, dict) or not cast("dict[Any, Any]", saved).get("model"):
        return cast(Any, saved)
    # A thread saved on a retired id (gateway_tiers.ALIASES, such as `mercury-3`) resumes on the id it is now.
    return {**cast("dict[Any, Any]", saved), "model": E.providers.gateway_tiers.new_id(saved["model"])}


def continuation_thread(c: Any, job_id: Any, loads: Any = None):
    """Require the saved provider session for capacity, quota or safe lease recovery."""
    E = _E()
    source = E.source_continuation(c, job_id, loads)
    if source:
        return source["thread_id"]
    row = E.continuation_run(c, job_id, loads)
    return row["thread_id"] if row else None


# Its WHERE repeats the partial index attempts_bot_limited_finished word for word, or SQLite cannot use it.
LAST_LIMIT_SQL = (
    "SELECT id,finished_at,json_extract(result,'$.limit_resets_at') AS resets_at "
    "FROM attempts WHERE bot_id=? AND state IN ('failed','interrupted') "
    "AND finished_at IS NOT NULL AND CASE WHEN json_valid(result) THEN json_extract(result,'$.limited') END=1 "
    "AND CASE WHEN json_valid(result) THEN json_extract(result,'$.check') END IS NULL "
    "ORDER BY finished_at DESC LIMIT 1"
)


def last_limit(c: Any, bot: Any):
    """The bot's most recent attempt that ended on a usage limit. Read through the snapshot: a page asks for it several
    times per limited bot (limit_cooldown, limit_until, the status check)."""
    E = _E()
    # Another lane begun before the limit can finish afterwards without lifting the bot's hold.
    from .read_cache import one

    return cast(Any, one)(c, E.LAST_LIMIT_SQL, (bot,))


def billing_limit(c: Any, bot: Any = None, attempt_id: Any = None):
    """Whether the limit (the bot's last, or this attempt's) was an API key's quota or billing."""
    E = _E()
    if attempt_id is None:
        last = E.last_limit(c, bot)
        attempt_id = last["id"] if last else None
    # The Gateway's out-of-credit refusal says insufficient_quota too, but it is the company's credit, not a key's plan.
    return bool(attempt_id) and any(
        E.BILLING_LIMIT_RE.search(error) and not E.gateway.out_of_credit(error)
        for error in E.limit_errors(c, attempt_id)
    )


def provider_reset(last: Any, finished: Any):
    """Seconds from the limit to the reset its runner reported from the provider's own fields, or None."""
    E = _E()
    reset = E.H.parse_ts(last["resets_at"])
    if not reset or not reset.tzinfo:
        return None
    wait = int((reset - finished).total_seconds()) + 1
    return wait if 0 < wait <= E.LIMIT_RESET_MAX else None


def limit_cooldown(c: Any, bot: Any):
    """Seconds held after the last limit: until the provider's reported reset when there is one, else
    the default wait, stretched to a reset the error text names."""
    E = _E()
    cooldown = E.LIMIT_COOLDOWN_LONG if E.limit_streak(c, bot) >= E.LIMIT_STRIKES else E.LIMIT_COOLDOWN
    last = E.last_limit(c, bot)
    if not last:
        return cooldown
    hold = E.login_holds.for_attempt(c, last["id"])
    if hold and (finished := E.H.parse_ts(last["finished_at"])) and (until := E.H.parse_ts(hold.get("until"))):
        # The login's hold (backend/login_holds.py) already chose the wait: the provider's reset, or its backoff.
        return max(int((until - finished).total_seconds()), 1)
    return E.reset_cooldown(c, last["id"], last["finished_at"], cooldown, last["resets_at"])


def reset_cooldown(c: Any, attempt_id: Any, finished: Any, cooldown: Any, resets_at: Any = None):
    """`cooldown`, or until the reset the runner reported from the provider, or longer to reach a reset the
    attempt's limit error names."""
    E = _E()
    finished = E.H.parse_ts(finished)
    if not finished:
        return cooldown
    errors = E.limit_errors(c, attempt_id)
    if any(E.gateway.cap_reached(error) for error in errors):
        # The Tico AI Gateway's cap is the key's for the UTC month: no retry before the next one, whatever a reported
        # reset or Retry-After said.
        return max(cooldown, int((E.gateway.month_after(finished) - finished).total_seconds()) + 1)
    reported = E.provider_reset({"resets_at": resets_at}, finished)
    if any(E.gateway.out_of_credit(error) for error in errors):
        # The company is out of credit: the Gateway lets the next call through as soon as credit lands, so the bot
        # asks again after its Retry-After (a minute), never a login's 30-minute hold.
        return reported or E.gateway.OUT_OF_CREDIT_WAIT
    if errors and all(E.login_holds.capacity(error) for error in errors):
        # The provider was busy for the moment, not out of quota: a short retry (backend/login_holds.py CAPACITY_WAIT),
        # never a reset the runner read from the plan's usage window.
        return E.login_holds.CAPACITY_WAIT
    if any(E.gateway.rate_limited(error) for error in errors):
        # Retry-After covers both the key's minute window and an address block; older runners keep the safe default.
        return reported or max(cooldown, E.gateway.RETRY_AFTER)
    if reported:
        return reported
    for error in errors:
        match = re.search(r"usage window resets at (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)", error, re.I)
        reset = E.H.parse_ts(match[1]) if match else None
        if reset:
            cooldown = max(cooldown, int((reset - finished).total_seconds()) + 1)
    return cooldown


def limit_until(c: Any, bot: Any, since: Any) -> Any:
    """An absolute provider deadline wins over a later status refresh on another lane."""
    E = _E()
    last = E.last_limit(c, bot)
    hold = E.login_holds.for_attempt(c, last['id']) if last else cast("dict[Any, Any]", {})
    return hold.get('until') or E.H.shift(since, seconds=E.limit_cooldown(c, bot))


def release_limits(c: Any, settings: Any):
    """Lift each Rate limited status no hold keeps waiting any more (cooling_off): the bot shows it is back, and the
    status change tells its computer to ask for the queued work now rather than at its next backup poll."""
    E = _E()
    for row in c.execute("SELECT bot,changed_at FROM bot_status WHERE state='limited'").fetchall():
        if E.relieve(
            c,
            settings,
            E.H.TICO_ACTOR,
            row["bot"],
            "Usage limit lifted",
            free="Usage limit lifted; queued work resumes",
        ):
            E.H.event(c, E.H.TICO_ACTOR, "limit.released", row["bot"], {"since": row["changed_at"]})


def empty_fallback_interruption(c: Any, settings: Any, row: Any, result: Any):
    """An acknowledged terminal interruption with complete telemetry, before any output or effects."""
    E = _E()
    field = E.login_holds.field
    if not (
        field(result, 'outcome') == 'interrupted'
        and field(result, 'primary_held')
        and field(result, 'fallback')
        and not field(result, 'text')
    ):
        return False
    hold = E.own_login_hold(c, settings, row['bot_id'])
    if not hold.get('reset') or (hold.get('until') or '') <= E.H.now():
        return False
    job = c.execute("SELECT * FROM jobs WHERE id=?", (row['job_id'],)).fetchone()
    facts = E.retry_facts(c, job, row['started_at'], E.H.now())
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
            output = payload.get('output', (payload.get('usage') or cast("dict[Any, Any]", {})).get('output'))
            if output != 0:
                return False
        if event['kind'] == 'diagnostic' and payload.get('interruption_complete') is True:
            terminal = True
    usage = field(result, 'usage')
    spent = [usage, *(field(usage, 'segments') or cast("list[Any]", []))] if usage else []
    return (
        terminal and not (field(result, 'tokens_out') or 0) and not any(field(part, 'output_tokens') for part in spent)
    )


def note_reset_wait(c: Any, row: Any, hold: Any, reason: Any):
    """Record that a requeued turn waits for its login's known reset. The login's hold is what keeps it waiting
    (login_refusal): the bot's own login with no fallback for it (`stuck`, `failed_fallback`), or the saved session's
    own login (source_continuation). The job itself is never held: one hold, one probe after it."""
    E = _E()
    until = hold.get('until') or ''
    if not hold.get('reset') or until <= E.H.now():
        return
    # A claim that ran nowhere inherits the existing deadline, not another default cooldown.
    c.execute("UPDATE attempts SET result=json_set(result,'$.limit_resets_at',?) WHERE id=?", (until, row['id']))
    E.H.event(
        c,
        E.H.TICO_ACTOR,
        'job.reset_wait',
        row['job_id'],
        {'attempt_id': row['id'], 'owner': E.H.TICO_ACTOR, 'until': until, 'reason': reason},
    )
    return hold


def fallback_mark(config: Any):
    """The fallback a bot names, as a hold remembers it failed (login_holds.after_turn `hopped`): naming another
    one, or none, lets the bot try again."""
    return json.dumps(
        (cast("dict[Any, Any]", config) or cast("dict[Any, Any]", {})).get("fallback")
        if isinstance(config, dict)
        else None,
        sort_keys=True,
    )


def limit_lifted(c: Any, settings: Any, bot: Any, attempt_id: Any, finished: Any):
    """Why a run a usage limit stopped (hop_failed) may run again now, or None: the bot was moved to another model
    since ("model"), its own limit is over ("reset": no cooldown, no hold on its login, and no reset named in the
    limit's notice still ahead), or a fallback it names is ready here and has not failed in this hold ("fallback")."""
    E = _E()
    if E.model_changed_since(c, bot, finished):
        return "model"
    paid = c.execute(
        "SELECT a.handed_runtime,a.handed_model FROM attempts a JOIN attempt_subscriptions s ON s.attempt_id=a.id "
        "AND s.runtime=a.handed_runtime WHERE a.id=? AND s.delivery IN ('claim','agent')",
        (attempt_id,),
    ).fetchone()
    if (
        paid
        and (
            payment := E.agent_subscriptions.resolve(
                c, bot, paid["handed_runtime"], paid["handed_model"], enforce_live_limit=False
            )
        )
        is not None
    ):
        return "reset" if payment.subscription else None
    now = E.H.now()
    hold = E.own_login_hold(c, settings, bot)
    named = [E.login_holds.reset_from_text(error, finished) for error in E.limit_errors(c, attempt_id)]
    if (
        not E.cooling_off(c, settings, bot)
        and (hold.get("until") or "") <= now
        and not any(at and at > E.H.parse_ts(now) for at in named)
    ):
        return "reset"
    row = E.BS.one(c, bot)
    config = json.loads(row[0] or "{}") if row else cast("dict[Any, Any]", {})
    place = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()
    if (
        isinstance(config.get("fallback"), dict)
        and config["fallback"].get("harness")
        and place
        and place["runner_id"]
        and E.fallback_choice(c, settings, place["runner_id"], bot, config)
    ):
        return "fallback"
    return None


def person_wrote_since(c: Any, bot: Any, since: Any):
    """Whether a person's message to the bot is queued from after its latest usage limit. A person
    who writes to a limited bot has often just renewed the plan, so the bot tries once now; a
    run that hits the limit again finishes after the message and the cooldown holds."""
    E = _E()
    last = c.execute("SELECT max(finished_at) FROM attempts WHERE bot_id=?", (bot,)).fetchone()[0]
    # A carrier is a Tico notice; it counts as the person's own message, the notices a person did not send do not.
    return (
        c.execute(
            "SELECT 1 FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.bot_id=? AND j.state='queued' "
            f"AND {E.H.typed_by_person_sql()} AND (m.kind<>'notice' OR m.sender_id='keeper') AND m.created_at>? LIMIT 1",
            (bot, max(since, last or "")),
        ).fetchone()
        is not None
    )


PLACE_SQL = "SELECT runner_id FROM assignments WHERE bot=?"


def cooling_off_loads(c: Any):
    """What cooling_off reads, for a page that asks it of many bots in one snapshot (holds._usage_limit): the claim's
    loads (backend/claim_loads.py: the company's providers, each bot's payer picks, every open hold and every assigned
    computer's row, read once, as Health passes them). Each bot's computer (PLACE_SQL) and configuration (BS.ONE_SQL)
    are primed in the snapshot's read cache, the configurations from every bot's declaration as the roster shares it
    between requests (roster_clock.configs, as BS.one reads it), and built here only when it cannot be shared. A row a
    page primed already stays. None outside a snapshot. Only computers not revoked are in it: a revoked one is judged
    without loads (holds._usage_limit), as the loads read a revoked computer differently in places
    (model_subscriptions.held_plan's live=True)."""
    E = _E()
    from . import claim_loads, roster_clock
    from .read_cache import cache, one_col, prime

    if cast(Any, cache)(c) is None:
        return None
    shared = roster_clock.configs(c)
    configs = (
        {
            r["bot"]: E.BS.OneRow((r["config"],))
            for r in c.execute(f"SELECT {E.BS.CONFIG} AS config,bc.bot FROM bot_config bc {E.BS.JOIN}")
        }
        if shared is None
        else {bot: E.BS.OneRow((text,)) for bot, text in shared.items()}
    )
    places = {
        r["bot"]: one_col("runner_id", r["runner_id"]) for r in c.execute("SELECT runner_id,bot FROM assignments")
    }
    bots = configs.keys() | places.keys()
    cast(Any, prime)(c, E.BS.ONE_SQL, {(b,): configs.get(b) for b in bots})
    cast(Any, prime)(c, E.PLACE_SQL, {(b,): places.get(b) for b in bots})
    runners = {
        r["id"]: r
        for r in c.execute(
            "SELECT * FROM runners_with_state WHERE id IN (SELECT runner_id FROM assignments) AND revoked_at IS NULL"
        )
    }
    return cast(Any, claim_loads).read(c, None, runners, bots)


def cooling_off(c: Any, settings: Any, bot: Any, loads: Any = None):
    """Whether a usage limit keeps the bot's next turn waiting: the claim's own answer (claim_refusal), from the login
    holds alone (backend/login_holds.py). The login its turn would sign in with (its own, a company subscription's, or
    the Gateway's) is held, or another job's probe turn is out on it, and no fallback is ready to take the turn; or the
    turn would run on the Gateway while its subscription is not signed in here (gateway_wait) and the Gateway is held.
    A person who has written since a hold with no named reset began gets one try (primary_hold). The bot's Rate limited
    status is this answer's display: release_limits lifts it when this turns False."""
    E = _E()
    from .read_cache import one
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

    place = cast(Any, one)(c, E.PLACE_SQL, (bot,))
    row = cast(Any, one)(
        c, E.BS.ONE_SQL, (bot,)
    )  # by name: pages prime this row with other columns too (prime_claimables)
    if not place or not place["runner_id"] or not row:
        return False
    runner = (
        loads.runner_of(c, place["runner_id"])
        if loads is not None
        else cast(Any, one)(c, E.RUNNER_SQL, (place["runner_id"],))
    )
    config = cast(Any, follow)(c, bot, json.loads(row["config"] or "{}"))
    if (
        runner is not None
        and (
            payment := E.agent_subscriptions.for_runner(
                c,
                runner,
                bot,
                E.providers.fill(loads.record if loads else E.providers.load(c, settings), config),
                loads=loads,
                enforce_live_limit=False,
            )
        )
        is not None
    ):
        return payment.subscription is None
    if runner is not None and E.gateway_waits(c, settings, runner, config, loads, bot=bot):
        return bool(E.gateway_wait(c, runner["id"], bot, loads))
    return bool(E.login_refusal(c, settings, place["runner_id"], bot, config, loads=loads))


def gateway_admit(c: Any, runner_id: Any, config: Any, job_id: Any):
    """`config` with the Gateway as a fallback (`gateway_fallback`, or a Tico model the bot names as its fallback) only
    when the Gateway may take a turn: the runner hops there mid-turn with the credentials the claim hands it
    (gateway_connection.hand_out), and an older runner reads no Gateway hold, so the claim decides. While the Gateway
    is held, or another job's probe is out on it, the turn gets no Gateway fallback (a named one is turned off); after
    a hold ends, the first turn handed one is the Gateway's one probe, whether or not it hops."""
    E = _E()
    named = config.get("fallback") if isinstance(config.get("fallback"), dict) else cast("dict[Any, Any]", {})
    tico_named = (
        bool(named.get("harness")) and not named.get("off") and E.gateway_connection.is_tico(named.get("model"))
    )
    if E.gateway_connection.is_tico(config.get("model")) or not (config.get("gateway_fallback") or tico_named):
        return config  # on the Gateway itself (admitted by its own login), or no Gateway to hop to
    gw, rt = E.login_holds.GATEWAY, E.login_holds.GATEWAY_RUNTIME
    if E.login_holds.holding(c, runner_id, gw, rt, job_id):
        config = {k: v for k, v in config.items() if k != "gateway_fallback"}
        return {**config, "fallback": {"off": True}} if tico_named else config
    E.login_holds.take_probe(c, runner_id, gw, rt, job_id)
    return config


def gateway_waits(c: Any, settings: Any, runner: Any, config: Any, loads: Any = None, *, bot: Any = ""):
    """Whether the claim runs the bot's next turn on the Gateway because its subscription is not signed in on `runner`
    yet (models_preset.waiting), and its plans there have not run out: _claim_refusal's `waits`."""
    E = _E()
    record = loads.record if loads is not None else E.providers.load(c, settings)
    filled = E.providers.fill(record, config)
    if bot and filled.get("runtime") in E.agent_subscriptions.loaded_picks(c, bot, loads):
        return False
    ready = E.runner_readiness.local_sign_ins(E.readiness_document(runner["readiness"]))
    return E.models_preset.waiting(record, ready, filled)


def gateway_wait(c: Any, runner_id: Any, bot: Any, loads: Any = None, strict: Any = False):
    """Why a turn on the Gateway waits ("held", "probing"), or None: its one login's hold (login_holds.GATEWAY), as
    primary_hold judges a bot's own login, a person's message being worth one try. `strict` (the claim, which answers
    for all of the bot's jobs at once here): a probe out on the Gateway holds every other turn, the bot's own too."""
    E = _E()
    gw, rt = E.login_holds.GATEWAY, E.login_holds.GATEWAY_RUNTIME
    why = (
        E.login_holds.holding(c, runner_id, gw, rt, loads=loads) if strict else E.login_wait(c, runner_id, gw, rt, bot)
    )
    hold = E.login_holds.get(c, runner_id, E.login_holds.GATEWAY, E.login_holds.GATEWAY_RUNTIME, loads)
    if why == "held" and not hold.get("reset") and E.person_wrote_since(c, bot, hold.get("since") or ""):
        return None
    return why


def _limits_login(c: Any, settings: Any, runner: Any, bot: Any, config: Any):
    """Login a person can retry for this agent, including a held provider selected by Paid by."""
    E = _E()
    local = E.login_key(c, settings, runner, bot, config)
    runtime, model = E.providers.bot_choice(c, settings, config)
    payment = E.agent_subscriptions.resolve(c, bot, runtime, model)
    if payment is None:
        return local
    sid = payment.subscription["id"] if payment.subscription else payment.held_subscription
    return ("", E.login_holds.subscription_login(sid), runtime) if sid else None


def clear_limits(c: Any, settings: Any, actor: Any, bot: Any):
    """Try the selected login again, and relieve other limited agents sharing that login here."""
    E = _E()
    bot = (E.H.resolve_bot(c, bot) or cast("dict[Any, Any]", {})).get("id", bot)
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

    def config(slug: Any):
        row = E.BS.one(c, slug)
        return cast(Any, follow)(c, slug, json.loads(row[0]) if row and row[0] else {})

    primary = config(bot)
    runtime = E.providers.bot_choice(c, settings, primary)[0]
    place = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()
    runner_id = place["runner_id"] if place else None
    runner = c.execute(E.RUNNER_SQL, (runner_id,)).fetchone() if runner_id else None
    bots = [bot]
    if runner and (login := E._limits_login(c, settings, runner_id, bot, primary)):
        bots += [
            row[0]
            for row in c.execute(
                "SELECT s.bot FROM bot_status s JOIN assignments a ON a.bot=s.bot "
                "WHERE s.state='limited' AND a.runner_id=? AND s.bot<>? ORDER BY s.bot",
                (runner_id, bot),
            )
            if E._limits_login(c, settings, runner_id, row[0], config(row[0])) == login
        ]
        E.login_holds.try_now(c, *login)
    for slug in bots:
        if runner and E.gateway_waits(c, settings, runner, config(slug), bot=slug):
            E.login_holds.try_now(c, runner_id, E.login_holds.GATEWAY, E.login_holds.GATEWAY_RUNTIME)
        E.relieve(c, settings, actor, slug, "Try now")
        E.H.event(c, actor, "limit.cleared", slug, {"from": bot, "runtime": runtime})
    return len(bots)


def own_login_hold(c: Any, settings: Any, bot: Any) -> Any:
    """The hold on the bot's own login on its computer (backend/login_holds.py), or {}: it can stand while the bot is
    not `limited`, its work going on on a fallback. The bot's config is the one a claim runs (shared_bots.follow)."""
    E = _E()
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

    place = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()
    row = E.BS.one(c, bot)
    if not place or not place["runner_id"] or not row:
        return {}
    config = cast(Any, follow)(c, bot, json.loads(row[0] or "{}"))
    login = E._limits_login(c, settings, place["runner_id"], bot, config)
    return E.login_holds.get(c, *login) if login else {}


def signed_in_by_lapsed_plan(ready: Any, check: Any, covers: Any) -> Any:
    """Whether the computer called the bot ready only because a subscription signed its runtime in, and none does now:
    the runner reads a missing sign-in as ready for a runtime its last assignments said a plan covers
    (runner-rs/src/readiness.rs `subscribed`), so between a plan lapsing (held, needs reconnecting, removed) and its
    next report, the bot reads ready with nothing signed in, and its turn would fail on the missing login. The
    computer's own login (no profile, not a per-bot key) is still missing, and the claim's own plans cover nothing."""
    E = _E()
    runtime = str(check.get("runtime") or "")
    if not runtime or runtime in (covers or cast("dict[Any, Any]", {})) or check.get("profile") or E.bot_keyed(runtime):
        return False
    row = (ready.get("runtimes") or cast("dict[Any, Any]", {})).get(runtime) or cast("dict[Any, Any]", {})
    # The bot's own login's row, as the runner's preflight reads it: the runtime row is the worst of its profiles, so
    # another profile signed out would read as this login missing.
    own = (row.get("profiles") or cast("dict[Any, Any]", {})).get("")
    row = cast("dict[Any, Any]", own) if isinstance(own, dict) else row
    return row.get("authenticated") == "missing" and (
        check.get("sign_in") == "ready" or (row.get("key") or cast("dict[Any, Any]", {})).get("source") == "shared"
    )


def login_refusal(
    c: Any, settings: Any, runner_id: Any, bot: Any, config: Any, job_id: Any = None, ctx: Any = None, loads: Any = None
):
    """Whether a hold on the bot's own login keeps it waiting (backend/login_holds.py): before the hold ends, no bot
    on the login starts a turn; after it, only the probe job does until its turn ends. A bot with a fallback that is
    ready here and not held itself does not wait: its turn runs there (primary_hold marks the job so the runner skips
    the held login). Without `job_id` it answers for the bot: a probe of its own still lets it through, for
    job_refusal's per-job answer."""
    E = _E()
    source = E.source_continuation(c, job_id, loads) if job_id else None
    if source:
        return E.login_wait(
            c,
            runner_id,
            E.login_holds.canonical(c, runner_id, source["profile"], source["runtime"]),
            source["runtime"],
            bot,
            job_id,
        )
    why = E.primary_hold(c, settings, runner_id, bot, config, job_id, ctx, loads)
    if why and job_id and E.continuation_thread(c, job_id, loads):
        return why  # only its own thread, on its own login, continues it
    return None if why and E.fallback_choice(c, settings, runner_id, bot, config, job_id, ctx, loads=loads) else why


def primary_hold(
    c: Any, settings: Any, runner_id: Any, bot: Any, config: Any, job_id: Any = None, ctx: Any = None, loads: Any = None
):
    """Why the bot's own login takes no turn now ("held" or "probing"), or None."""
    E = _E()
    _, profile, runtime = E.login_key(c, settings, runner_id, bot, config, ctx, loads)
    why = E.login_wait(c, runner_id, profile, runtime, bot, job_id, loads)
    hold = E.login_holds.get(c, runner_id, profile, runtime, loads)
    if why == "held" and not hold.get("reset") and E.person_wrote_since(c, bot, hold.get("since") or ""):
        return None  # a person who writes has often just renewed the plan: one try (cooling_off)
    return why


def login_wait(c: Any, runner_id: Any, profile: Any, runtime: Any, bot: Any, job_id: Any = None, loads: Any = None):
    """login_holds.holding for one of `bot`'s jobs; without `job_id`, for the bot: a probe of its own still lets
    it through, for the per-job answer."""
    E = _E()
    why = E.login_holds.holding(c, runner_id, profile, runtime, job_id, loads=loads)
    if why == "probing" and job_id is None:
        probe = E.login_holds.get(c, runner_id, profile, runtime, loads).get("probe_job")
        if c.execute("SELECT 1 FROM jobs WHERE id=? AND bot_id=?", (probe, bot)).fetchone():
            return None
    return why


def fallback_uses_primary_login(config: Any, named: Any, primary: Any):
    from .harnesses import harness_caps, runtime_of  # pyright: ignore[reportUnknownVariableType] - untyped module

    return (
        named.get("harness")
        and named.get("model")
        and cast(Any, runtime_of)(named["harness"]) == primary
        and cast(Any, harness_caps)(config.get("harness"), primary).get("api_keys") != "bot"
        and cast(Any, harness_caps)(named["harness"]).get("api_keys") != "bot"
    )


def without_unknown_fallback(config: Any, readiness: Any):
    """`config` without its named Antigravity fallback on a computer whose runner does not report the antigravity
    runtime: a runner from before Antigravity had a runtime of its own takes that harness for the Gemini CLI and would
    run Neon or Hydrogen there. Nor a fallback named on a retired harness (Muse Code), which no runner runs: the
    company's fallbacks take its place. Its other fallbacks stay."""
    from .harnesses import retired  # pyright: ignore[reportUnknownVariableType] - untyped module

    named = config.get("fallback")
    runtimes = (readiness or cast("dict[Any, Any]", {})).get("runtimes") or cast("dict[Any, Any]", {})
    harness = cast("dict[Any, Any]", named).get("harness") if isinstance(named, dict) else None
    if (harness == "antigravity" and "antigravity" not in runtimes) or cast(Any, retired)(harness):
        return {key: value for key, value in config.items() if key != "fallback"}
    return config


def restrict_fallbacks(config: Any, paid_tools: Any, caps: Any):
    """Keep a turn on unset tools when it starts on an unset tool."""
    E = _E()
    from .harnesses import runtime_of  # pyright: ignore[reportUnknownVariableType] - untyped module

    config = {**config, "blocked_fallback_runtimes": sorted(paid_tools)}
    fallback = config.get("fallback")
    named = cast("dict[Any, Any]", fallback) if isinstance(fallback, dict) else cast("dict[Any, Any]", {})
    if named.get("harness") and cast(Any, runtime_of)(named["harness"]) in paid_tools:
        config.pop("fallback")
        named = cast("dict[Any, Any]", {})
    if E.agent_subscriptions.CAPABILITY not in caps and (
        not named.get("harness") or E.fallback_uses_primary_login(config, named, config.get("runtime"))
    ):
        # Older runners get automatic hops from the company config and cannot filter them per turn.
        config["fallback"] = {"off": True}
    return config


def fallback_choice(
    c: Any,
    settings: Any,
    runner_id: Any,
    bot: Any,
    config: Any,
    job_id: Any = None,
    ctx: Any = None,
    *,
    loads: Any = None,
):
    """Where a turn of `bot` held off its own login runs on this computer, as (profile, runtime), or None to wait. It
    is the runner's own choice (runner-rs/src/fallback.rs `configured`, `default_choice`): the fallback the bot names,
    else the first of the company's providers on another installed runtime signed in locally or by an effective
    computer subscription, with no hold keeping it off (the runner skips those too, from the holds its config carries).
    That login's hold having just ended, the turn is its one probe. With another job's probe out on it the bot waits
    rather than the runner picking it anyway. The Gateway counts when the turn would be handed it (models_preset.with_gateway_fallback). A fallback
    turned off, none, or one the runner already found not ready in this hold window (`stuck`) means waiting."""
    E = _E()
    from .harnesses import runtime_of  # pyright: ignore[reportUnknownVariableType] - untyped module

    row = c.execute("SELECT readiness FROM runners_with_state WHERE id=?", (runner_id,)).fetchone()
    ready = E.readiness_document(row["readiness"]) if row else cast("dict[Any, Any]", {})
    # The fallback the bot names, as `complete` remembers it failed (`failed_fallback`): taken before any filtering, so
    # one the claim drops here still matches the mark and the bot waits out the hold.
    mark = E.fallback_mark(config)
    # The fallbacks the claim hands this computer (without_unknown_fallback), so admission waits on the same ones.
    config = E.without_unknown_fallback(config, ready)
    paid_tools = E.agent_subscriptions.loaded_picks(c, bot, loads)
    if paid_tools:
        record = loads.record if loads is not None else E.providers.load(c, settings)
        runner = (
            loads.runner_of(c, runner_id, live=True)
            if loads is not None
            else c.execute(E.model_subscriptions.RUNNER_CAPABILITIES_SQL, (runner_id,)).fetchone()
        )
        caps = E.H._json(runner["capabilities"], cast("list[Any]", [])) if runner else cast("list[Any]", [])
        config = E.restrict_fallbacks(E.providers.fill(record, config), paid_tools, caps or cast("list[Any]", []))
    fallback = config.get("fallback")
    named = cast("dict[Any, Any]", fallback) if isinstance(fallback, dict) else cast("dict[Any, Any]", {})
    if named.get("off"):
        return None
    _, own, primary = E.login_key(c, settings, runner_id, bot, config, ctx)
    # The runner ignores a named model on this same spent login and continues through the company list.
    # Match it here, so the claim admits that next provider, or holds the job when there is none.
    if E.fallback_uses_primary_login(config, named, primary):
        named = cast("dict[Any, Any]", {})
    hold = E.login_holds.get(c, runner_id, own, primary)
    if bot in hold.get("stuck", []) or (hold.get("failed_fallback") or cast("dict[Any, Any]", {})).get(bot) == mark:
        return None
    if named.get("harness"):
        if not named.get("model"):
            return None
        rows = [{"runtime": cast(Any, runtime_of)(named["harness"]), "model": named["model"]}]
    else:
        record = E.providers.load(c, settings)
        gateway = "gateway_fallback" in E.models_preset.with_gateway_fallback(
            record,
            ready,
            E.providers.fill(record, config),
            falls_back=E.models_preset.computer_falls_back(c, runner_id),
        )
        rows = [
            r
            for r in E.providers.default_fallbacks(record)
            if r["runtime"] != primary and (gateway or not E.providers.gateway_model(r["model"]))
        ]
    for choice in rows:
        if choice["runtime"] in paid_tools:
            continue
        if E.providers.gateway_model(choice["model"]):
            # Signs in with the turn's relay, on the company's Gateway login, only where bots run as their own user (a
            # company row is listed only then; one the bot names is checked here).
            if not E.models_preset.runs_gateway(ready):
                continue
            why = E.login_wait(c, runner_id, E.login_holds.GATEWAY, E.login_holds.GATEWAY_RUNTIME, bot, job_id)
            if why == "held":
                continue
            return None if why else (E.login_holds.GATEWAY, E.login_holds.GATEWAY_RUNTIME)
        signed = (ready.get("runtimes") or cast("dict[Any, Any]", {})).get(choice["runtime"]) or cast(
            "dict[Any, Any]", {}
        )
        if signed.get("installed") is not True or signed.get("authenticated") != "ready":
            continue
        login = E.login_holds.canonical(c, runner_id, "", choice["runtime"])
        why = E.login_wait(c, runner_id, login, choice["runtime"], bot, job_id)
        if why == "held":
            continue
        return None if why else (login, choice["runtime"])
    return None


def login_key(c: Any, settings: Any, runner_id: Any, bot: Any, config: Any, ctx: Any = None, loads: Any = None):
    """(runner, login, runtime) of the bot's own login, as holds key it (login_holds.canonical): the Gateway's one login
    (login_holds.GATEWAY) for a bot on a Tico model, and a company plan held at its limit while the computer has no
    login of its own for the runtime (model_subscriptions.held_plan)."""
    E = _E()
    runtime, model = E.providers.bot_choice(c, settings, config, record=loads.record if loads is not None else None)
    if E.gateway_connection.is_tico(model):
        return runner_id, E.login_holds.GATEWAY, E.login_holds.GATEWAY_RUNTIME
    login = E.login_holds.canonical(c, runner_id, "", runtime, loads=loads)
    return runner_id, login, runtime
