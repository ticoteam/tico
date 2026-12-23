"""Continuous claim observations, evaluated without holding the scheduler's write lock."""

from typing import Any, NotRequired, TypedDict, cast

from clients import gateway

from . import execution as E, hubdb as H, login_holds, usage_limits
from .plain_time import day_time

EVENT = 'job.refusal-observed'
KEY = 'queue-refusal:'
REFRESH_SECONDS = 60
MAX_GAP_SECONDS = 300
# Refusals that hold a job on purpose, each until a person or a date ends it, never an aged refusal: a card's lane
# held, a card On ice (D69) until a person moves it out, and a Tico notice on a snoozed task (task_wait,
# docs/dev/pipelines-v3.md rule 7) until the snooze ends. Health's slow-queue check shows the last as resting.
ON_PURPOSE = frozenset({'lane_held', 'on_ice', 'task_wait'})


class RefusalState(TypedDict, total=False):
    """A bot's last claim observation (`plan` writes it; Health, the chat and the update pump read it): its oldest
    queued job, why the claim refused it, since when, and the plan or limit it waits on. Empty when nothing is refused."""

    bot: str
    runner_id: str
    name: str
    job: str
    oldest: str
    reason: str
    payer: dict[str, Any]
    since: str
    observed_at: str
    refused_since: NotRequired[str]


def state(c, bot) -> RefusalState:
    row = c.execute('SELECT value FROM registry_metadata WHERE key=?', (KEY + bot,)).fetchone()
    return cast(RefusalState, H._json(row[0], {}) if row else {})


def states(c, bots):
    """{bot: its state} for these bots, read in one query per 500 bots (a bot with no state is left out)."""
    out = {}
    bots = sorted(set(bots))
    for start in range(0, len(bots), 500):
        part = bots[start : start + 500]
        for key, value in c.execute(
            "SELECT key,value FROM registry_metadata WHERE key IN (%s)" % ",".join("?" * len(part)),
            [KEY + bot for bot in part],
        ):
            out[key[len(KEY) :]] = H._json(value, {})
    return out


def targets(c):
    # Include prior observations even after pause, unassignment, holding or cancellation, to clear them.
    return sorted(
        {
            r[0]
            for r in c.execute(
                "SELECT bot FROM assignments WHERE bot IN (SELECT bot_id FROM jobs WHERE state='queued')"
            )
        }
        # A half-open range of the key seeks registry_metadata's primary key; a LIKE scans it.
        | {
            r[0][len(KEY) :]
            for r in c.execute(
                "SELECT key FROM registry_metadata WHERE key>=? AND key<?", (KEY, KEY[:-1] + chr(ord(KEY[-1]) + 1))
            )
        }
    )


CURRENT_SQL = (
    "SELECT a.bot,a.runner_id,b.display_name FROM assignments a JOIN bots b ON b.id=a.bot "
    "WHERE a.bot=? AND b.state='active'"
)


def current(c, settings, bot, default=None, loads=None):
    """`default`: the company's limit default, shared by a pass over many bots so its budget and spend reads are made
    once (usage_limits.Default)."""
    from .read_cache import one

    row = one(c, CURRENT_SQL, (bot,))
    if not row:
        return {}
    # with_job=True always returns four values; cast, so the unpacking below still fails loudly if that changes.
    why, created, _, job = cast(
        tuple[Any, Any, Any, Any],
        E.bot_claimable(c, settings, row['runner_id'], bot, default, oldest=True, with_job=True, loads=loads),
    )
    if not job or not why or why in ON_PURPOSE:
        return {}
    value = {
        'bot': bot,
        'runner_id': row['runner_id'],
        'name': row['display_name'] or bot,
        'job': job,
        'oldest': created,
        'reason': why,
    }
    if why == 'payer_wait' and (payer := payer_wait(c, settings, row['runner_id'], bot, loads)):
        value['payer'] = payer
    elif why == 'cooling_off' and (limit := login_limit(c, settings, row['runner_id'], bot)):
        value['payer'] = limit
    return value


def of_job(c, settings, bot, job, seen) -> RefusalState:
    """Why the claim passes over this one queued job, given the bot's recorded refusal `seen`, which is about its oldest
    held job only: `seen` itself when it is this job's own, else this job's own reason asked of the claim now, {} when
    nothing holds it. Nothing recorded means nothing asked, so a chat with no held bot costs no claim check.
    `settings` None (a caller without the server's) cannot ask, and reads `seen` as it is."""
    if not seen or not job or settings is None or seen.get('job') == job:
        return seen or {}
    return ask_job(c, settings, bot, job, seen)


def ask_job(c, settings, bot, job, seen) -> RefusalState:
    """This one queued job's own refusal, asked of the claim now; `seen` when the same plan holds both (`of_job`)."""
    from .batch_work import report, storage_error
    from .read_cache import one

    row = one(c, CURRENT_SQL, (bot,))
    if not row:
        return {}
    runner_id = row['runner_id']
    try:
        why = next((why for _, why in E.queued_reasons(c, settings, runner_id, bot, sample=[job])), None)
        if not why or why in ON_PURPOSE:
            return {}
        if why == seen.get('reason') and (
            why == 'cooling_off'
            or why == 'payer_wait'
            and limit_words(payer_wait(c, settings, runner_id, bot, job=job)) == limit_words(seen.get('payer'))
        ):
            return seen  # the recorded plan and reset are this job's too, for whoever may read the recorded job
    except Exception as exc:
        if storage_error(exc):
            raise
        report('queued job wait check', job, exc)  # the claim holds such a job by itself; the chat still renders
        return {}
    return {'bot': bot, 'runner_id': runner_id, 'job': job, 'reason': why}


def limit_words(payer):
    """ "It hit its Antigravity usage limit (resets Nov 26, 17:40 UTC)" from a recorded {'plan', 'until'}, or
    the full-plan wait from {'busy'}, or ""."""
    if (payer or {}).get('cause') == gateway.OUT_OF_CREDIT:
        return gateway.PAUSED_MESSAGE
    plan, until = (payer or {}).get('plan'), (payer or {}).get('until')
    if plan and until:
        return f'It hit its {plan} usage limit (resets {day_time(until)})'
    return str((payer or {}).get('busy') or '')


def wait_words(c, bot, reason):
    """The words for a bot's queued work waiting on `reason` (payer_wait or cooling_off): its plan's limit and reset
    when the claim's last look recorded them, else the reason's own words (wait_reasons)."""
    from . import wait_reasons

    seen = state(c, bot)
    return (limit_words(seen.get('payer')) if seen.get('reason') == reason else '') or wait_reasons.say(reason)[0]


def gateway_credit_hold(c):
    hold = login_holds.get(c, "", login_holds.GATEWAY, login_holds.GATEWAY_RUNTIME)
    return hold if (hold.get('until') or '') > H.now() and gateway.out_of_credit(hold.get('error')) else {}


def login_limit(c, settings, runner_id, bot):
    """{'plan', 'until'} when the bot's own login waits out its provider's usage limit (login_holds), else {}: a
    capacity or payment hold on it is no usage limit."""
    from .model_subscriptions import RUNTIME_LABELS
    from .read_cache import one
    from .shared_bots import follow

    config = one(c, E.CLAIM_CONFIG_SQL, (bot,))
    if not config:
        return {}
    followed = follow(c, bot, H._json(config['config'], {}) or {})
    login = E._limits_login(c, settings, runner_id, bot, followed)
    if credit := gateway_credit_hold(c):
        runner = one(c, E.RUNNER_SQL, (runner_id,))
        if (login and login[1] == login_holds.GATEWAY) or (
            runner and E.gateway_waits(c, settings, runner, followed, bot=bot)
        ):
            return {'cause': gateway.OUT_OF_CREDIT, 'until': credit['until']}
    if not login:
        return {}
    hold = login_holds.get(c, *login)
    # A busy provider (capacity) says nothing of the plan, and a payment hold ends at a retry, not a reset.
    if (
        not hold.get('until')
        or hold.get('capacity')
        or login_holds.payment(hold.get('error'))
        or login_holds.credit_refusal(hold.get('error'))
        or gateway.out_of_credit(hold.get('error'))
    ):
        return {}
    runtime = login[2]
    return {'plan': RUNTIME_LABELS.get(runtime, runtime), 'until': hold['until']}


def payer_wait(c, settings, runner_id, bot, loads=None, job=None):
    """What the bot's Paid by waits for, so the chat can say it (thread_bot_status): {'text'} as Health says it,
    'plan' and 'until' when a plan waits out its usage limit, and 'busy' when every plan is at max_live_turns.
    {} when no queued job waits on a payer now. `job`: only what this one queued job waits for."""
    from .read_cache import one
    from .shared_bots import follow

    runner = one(c, E.RUNNER_SQL, (runner_id,))
    config = one(c, E.CLAIM_CONFIG_SQL, (bot,))
    if not runner or not config:
        return {}
    followed = follow(c, bot, H._json(config['config'], {}) or {})
    asked = c.execute('SELECT message_id FROM jobs WHERE id=?', (job,)).fetchone() if job else None
    own = (lambda message: message['id'] == asked['message_id']) if asked else None
    for _, payment in E.waiting_payers(c, settings, runner, bot, followed, loads, readable=own):
        out = {'text': payment.reason}
        if payment.limited and payment.until:
            out.update(plan=payment.limited, until=payment.until.isoformat())
        elif payment.full:
            out['busy'] = payment.reason
        return out
    return {}


def plan(c, settings, bot, at, previous=None, default=None, loads=None):
    previous = state(c, bot) if previous is None else previous
    value = current(c, settings, bot, default, loads)
    if not value:
        return (bot, previous, {}) if previous else None
    continuous = (
        previous.get('job') == value['job']
        and previous.get('reason') == value['reason']
        and previous.get('observed_at', '') >= H.shift(at, seconds=-MAX_GAP_SECONDS)
    )
    if continuous and previous['observed_at'] > H.shift(at, seconds=-REFRESH_SECONDS):
        return None
    value.update(since=previous['since'] if continuous else at, observed_at=at)
    return bot, previous, value


def pending(c, settings, at, failures):
    out = []
    bots = targets(c)
    previous_of = states(c, bots)  # one read for every bot, as aged() does, not one per bot
    default, loads = _fleet(c, settings, bots)
    for bot in bots:
        try:
            change = plan(c, settings, bot, at, previous_of.get(bot, {}), default, loads)
            if change:
                out.append(change)
        except Exception as exc:
            failures.append({'queue_refusals': bot, 'error': type(exc).__name__})
    return out


def apply(c, change):
    """Write one observation. True when it was a real change (a new or changed job, reason or start, or one cleared),
    False for a refresh of the same one or a pass a newer one beat."""
    bot, previous, value = change
    if state(c, bot) != previous:
        return False  # a newer scheduler pass already refreshed this observation
    if (
        value
        and not c.execute(
            "SELECT 1 FROM jobs j JOIN bots b ON b.id=j.bot_id "
            "JOIN assignments a ON a.bot=b.id WHERE j.id=? AND j.bot_id=? "
            "AND j.state='queued' AND j.held=0 AND b.state='active' AND a.runner_id=?",
            (value['job'], bot, value['runner_id']),
        ).fetchone()
    ):
        value = {}
    if value:
        c.execute(
            'INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            (KEY + bot, H._dump(value)),
        )
    else:
        c.execute('DELETE FROM registry_metadata WHERE key=?', (KEY + bot,))
    if (previous.get('job'), previous.get('reason'), previous.get('since')) != (
        value.get('job'),
        value.get('reason'),
        value.get('since'),
    ):
        H.event(
            c,
            H.TICO_ACTOR,
            EVENT,
            value.get('job') or previous['job'],
            {'reason': value.get('reason'), 'since': value.get('since')},
        )
        return True
    return False


def observe(c, settings, at=None):
    """Synchronous helper; the scheduler plans in a read, then applies one short transaction per bot."""
    for change in pending(c, settings, at or H.now(), []):
        apply(c, change)


def _prime(c, bots):
    """What `current` reads for each of these bots, one query (read_cache): its assignment. Nothing outside a snapshot:
    then each bot's check reads its own."""
    from .read_cache import cache, prime

    if cache(c) is None or not bots:
        return
    found = {}
    for part in H.chunks(bots):
        found.update(
            (row['bot'], row)
            for row in c.execute(
                "SELECT a.bot,a.runner_id,b.display_name FROM assignments a JOIN bots b ON b.id=a.bot "
                f"WHERE a.bot IN ({','.join('?' * len(part))}) AND b.state='active'",
                part,
            )
        )
    prime(c, CURRENT_SQL, {(bot,): found.get(bot) for bot in bots})


def _fleet(c, settings, bots):
    """What every bot's check in one pass shares, read once in set queries as Health reads it (`aged`): the company's
    limit default (usage_limits.Default) and, inside a snapshot, the claim's Loads for these bots and their computers,
    their assignments and queues primed. Loads answer as the database does (claim_loads), so the checks say the same.
    Outside a snapshot (`observe` under a write) only the default is shared: each bot reads its own."""
    from . import claim_loads
    from .read_cache import cache, prime

    default = usage_limits.company(c)
    if cache(c) is None or not bots:
        return default, None
    _prime(c, bots)
    runner_ids = sorted(
        {
            row['runner_id']
            for part in H.chunks(bots)
            for row in c.execute(f"SELECT runner_id FROM assignments WHERE bot IN ({','.join('?' * len(part))})", part)
        }
    )
    runners = {}
    for part in H.chunks(runner_ids):
        runners.update(
            (row['id'], row)
            for row in c.execute(f"SELECT * FROM runners_with_state WHERE id IN ({','.join('?' * len(part))})", part)
        )
    prime(c, E.RUNNER_SQL, {(rid,): runners.get(rid) for rid in runner_ids})
    loads = claim_loads.read(c, settings, runners, bots)
    E.prime_claimables(c, bots, first=None, loads=loads)
    return default, loads


def aged(c, settings, loads=None):
    at = H.now()
    bots = targets(c)
    previous_of = states(c, bots)  # one read for every bot, not one per queued bot
    due = [
        bot
        for bot in bots
        if (previous := previous_of.get(bot, {})).get('since')
        and previous['since'] <= H.shift(at, hours=-12)
        and previous.get('observed_at', '') >= H.shift(at, seconds=-MAX_GAP_SECONDS)
    ]
    _prime(c, due)  # Health asks every refused queue on each poll
    if loads is not None and (unprimed := set(due) - loads.queued_bots):
        E.prime_claimables(c, unprimed, first=None, loads=loads)
    default = usage_limits.company(c)  # one pass: every bot's limit check shares its budget and spend reads
    for bot in due:
        previous = previous_of[bot]
        value = current(c, settings, bot, default, loads)
        if value and value['job'] == previous['job'] and value['reason'] == previous['reason']:
            yield {**value, 'refused_since': previous['since']}
