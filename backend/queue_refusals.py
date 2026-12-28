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
    if payer := waits_on(c, settings, row['runner_id'], bot, why, job, loads):
        value['payer'] = payer
    return value


def of_job(c, settings, bot, job, seen) -> RefusalState:
    """Why the claim passes over this one queued job, given the bot's recorded refusal `seen`, which is about its oldest
    held job only: `seen` itself when it is this job's own, else this job's own reason asked of the claim now, {} when
    nothing holds it. With nothing recorded, a job no other is queued ahead of is not held; one behind another can be:
    the older can start, or waits on purpose (ON_PURPOSE). `settings` None (a caller without the server's) cannot ask,
    and reads `seen` as it is."""
    if not job or settings is None or (seen and seen.get('job') == job):
        return seen or {}
    if not seen and not c.execute(BEHIND_SQL, (job, bot)).fetchone():
        return {}
    return ask_job(c, settings, bot, job, seen or {})


# Whether the bot has a queued job older than this one.
BEHIND_SQL = (
    "SELECT 1 FROM jobs own CROSS JOIN jobs j ON j.state='queued' AND j.held=0 AND j.bot_id=own.bot_id "
    "AND (j.created_at,j.id)<(own.created_at,own.id) WHERE own.id=? AND own.bot_id=? LIMIT 1"
)


def ask_job(c, settings, bot, job, seen) -> RefusalState:
    """This one queued job's own refusal, asked of the claim now. Its login's limit comes with it: a provider and a
    reset. A Paid by plan's name is a person's own label, said only to who may read the recorded job: `seen` itself
    answers when the same plan holds both, and any other plan's wait is the code alone."""
    from . import claim_loads
    from .batch_work import report, storage_error
    from .read_cache import one, value

    row = one(c, CURRENT_SQL, (bot,))
    if not row:
        return {}
    runner_id = row['runner_id']
    try:
        runner = one(c, E.RUNNER_SQL, (runner_id,))
        if not runner:
            return {}
        # Read once a snapshot: a chat or a task list asks about several of a bot's jobs.
        loads = value(
            c,
            ('queue_refusals.loads', runner_id, bot),
            lambda: claim_loads.read(c, settings, {runner_id: runner}, [bot]),
            shared=True,
        )
        why = next((why for _, why in E.queued_reasons(c, settings, runner_id, bot, sample=[job], loads=loads)), None)
        if not why or why in ON_PURPOSE:
            return {}
        out: RefusalState = {'bot': bot, 'runner_id': runner_id, 'job': job, 'reason': why}
        payer = waits_on(c, settings, runner_id, bot, why, job, loads)
        if why == 'payer_wait' == seen.get('reason') and limit_words(payer) == limit_words(seen.get('payer')):
            return seen
        if payer and why != 'payer_wait':
            out['payer'] = payer
        return out
    except Exception as exc:
        if storage_error(exc):
            raise
        report('queued job wait check', job, exc)  # the claim holds such a job by itself; the chat still renders
        return {}


def waits_on(c, settings, runner_id, bot, why, job, loads=None):
    """The plan or limit this queued job waits on when `why` is one ({'plan', 'until'}, {'busy'}), else {}."""
    if why == 'payer_wait':
        return payer_wait(c, settings, runner_id, bot, loads, job=job)
    return login_limit(c, settings, runner_id, bot, job=job, loads=loads) if why == 'cooling_off' else {}


def _turn(c, settings, runner, bot, followed, job, loads=None):
    """(config, payment) this queued job's turn would run with, as the claim works it out (execution.job_refusal)."""
    from .read_cache import one

    row = one(c, JOB_SQL, (job,))
    message = H.message(c, row['message_id']) if row else None
    if not message:
        return followed, None
    room = H.conversation(c, message['conversation_id'])
    task = E.work_task_id(message, room)
    check = E.check_models.of(c, task, bot, loads=loads)
    if E.agent_subscriptions.loaded_picks(c, bot, loads):
        return E.queued_payer(c, settings, runner, row, followed, message, room, task, check, loads)
    return E.check_models.apply(followed, check), None


# A bot's queued jobs, each with the task it is for.
TASK_JOBS_SQL = (
    f"SELECT j.id, {H.MESSAGE_TASK_SQL} AS task FROM jobs j JOIN messages m ON m.id=j.message_id "
    "JOIN conversations cv ON cv.id=m.conversation_id WHERE j.bot_id=? AND j.state='queued' AND j.held=0 "
    "ORDER BY j.created_at, j.id"
)
JOB_SQL = 'SELECT * FROM jobs WHERE id=?'


def prime_task_holds(c, owners):
    """What task_hold reads for the queued turns of {task: its bot}, one table at a time, for a list that asks it
    of each task. Outside a snapshot nothing is kept."""
    from .batch_work import report, storage_error

    try:
        _prime_task_holds(c, owners)
    except Exception as exc:
        if storage_error(exc):
            raise
        report('task usage limit reads', None, exc)  # each task then reads its own


def _prime_task_holds(c, owners):
    from . import claim_loads, read_cache as RC, task_models, task_run_models

    values = RC.cache(c)
    if values is None:
        return
    bots = [bot for bot in sorted(set(owners.values())) if ('queue_refusals.task_jobs', bot) not in values]
    if not bots:
        return
    E.agent_subscriptions.prime_picks(c, bots)
    queues, asked, places = {bot: {} for bot in bots}, [], dict.fromkeys(bots)
    for part in H.chunks(bots):
        marks = ','.join('?' * len(part))
        for row in c.execute(
            TASK_JOBS_SQL.replace('SELECT j.id', 'SELECT j.bot_id, j.id').replace('bot_id=?', f'bot_id IN ({marks})'),
            part,
        ):
            queues[row['bot_id']].setdefault(row['task'], []).append(row['id'])
            if owners.get(row['task']) == row['bot_id']:
                asked.append((row['id'], row['task'], row['bot_id']))
        for row in c.execute(f'SELECT runner_id,bot FROM assignments WHERE bot IN ({marks})', part):
            places[row['bot']] = RC.one_col('runner_id', row['runner_id'])
    values.update({('queue_refusals.task_jobs', bot): queue for bot, queue in queues.items()})
    E.check_models.prime(c, [(task, bot) for _, task, bot in asked])
    asked = [(job, task, bot) for job, task, bot in asked if _may_hold(c, bot, task)]
    if not asked:
        return
    E.check_models.prime_records(c, [task for _, task, bot in asked if H.check_model(c, task, bot)])
    RC.prime(c, E.PLACE_SQL, {(bot,): place for bot, place in places.items()})
    jobs = {}
    for part in H.chunks([job for job, _, _ in asked]):
        for row in c.execute(f"SELECT * FROM jobs WHERE id IN ({','.join('?' * len(part))})", part):
            jobs[row['id']] = row
    RC.prime(c, JOB_SQL, {(job,): jobs.get(job) for job, _, _ in asked})
    messages = H.prime_messages(c, [job['message_id'] for job in jobs.values()])
    H.prime_conversations(c, [message['conversation_id'] for message in messages.values()])
    H.prime_session_roots(c, [task for _, task, _ in asked])
    task_run_models.prime(c, [task for _, task, _ in asked])
    for part in H.chunks(sorted({task for _, task, _ in asked})):
        routines = {
            row['id']: RC.one_col('routine', row['routine'])
            for row in c.execute(f"SELECT id,routine FROM tasks WHERE id IN ({','.join('?' * len(part))})", part)
        }
        RC.prime(c, task_models.ROUTINE_SQL, {(task,): routines.get(task) for task in part})
    queued = sorted({bot for _, _, bot in asked})
    found = {place['runner_id'] for bot in queued if (place := places[bot])}
    runners = {rid: runner for rid in found if (runner := RC.one(c, E.RUNNER_SQL, (rid,)))}
    loads = claim_loads.read(c, None, runners, queued)
    E.prime_job_continuations(c, list(jobs.values()), loads)
    for bot in queued:
        values.setdefault(('queue_refusals.limit_loads', bot), loads)


def _may_hold(c, bot, task):
    """Whether a queued turn of a bot with room can be held on `task` at all, which every list asks of every task: only
    by a Paid by, a login's limit, or the model of a check."""
    from .read_cache import one

    return bool(
        E.agent_subscriptions.loaded_picks(c, bot) or one(c, E.holds.ANY_LOGIN_HOLD_SQL) or H.check_model(c, task, bot)
    )


def task_hold(c, bot, task, limited=True):
    """What holds `bot`'s work on `task`, as the claim's own reason code: 'cooling_off' for a usage limit, 'payer_wait'
    or 'payer_update' when the plan its turn is paid by cannot take it for another reason, 'sign_in' when its computer
    is signed out of the check's tool, or None when a turn queued there has a plan or login with room. `limited`:
    whether a usage limit stops the bot itself (task_wakes.USAGE_LIMIT), which then answers for a task with no queued
    turn; a bot with room holds only a turn whose own plan is held."""
    from .batch_work import report, storage_error
    from .read_cache import value

    unknown = 'cooling_off' if limited else None
    try:
        if limited and not value(c, ('queue_refusals.by_job', bot), lambda: _judged_by_job(c, bot), shared=True):
            return 'cooling_off'
        jobs = value(c, ('queue_refusals.task_jobs', bot), lambda: _task_jobs(c, bot), shared=True).get(task, [])
        if not jobs or not (limited or _may_hold(c, bot, task)) or not _place(c, bot)[0]:
            return unknown  # nothing queued there, or on no computer: only the bot's own answer
        why = [_plan_hold(c, bot, task, job) for job in jobs]
    except Exception as exc:
        if storage_error(exc):
            raise
        report('task usage limit check', task, exc)  # the page still renders, with the agent's own answer
        return unknown
    return why[0] if all(why) else None


def _task_jobs(c, bot):
    """{task: the ids of the bot's jobs queued for it, oldest first}."""
    out = {}
    for row in c.execute(TASK_JOBS_SQL, (bot,)):
        out.setdefault(row['task'], []).append(row['id'])
    return out


def _judged_by_job(c, bot):
    """Whether the claim judges each of the bot's queued jobs by the plan or login of its own turn. With no Paid by, the
    bot's login at its limit holds its whole queue, unless a turn saved on another login can go on there
    (execution.claim_refusal)."""
    if E.agent_subscriptions.loaded_picks(c, bot):
        return True
    runner, followed, loads = _place(c, bot)
    if not runner:
        return False
    jobs = c.execute("SELECT id FROM jobs WHERE bot_id=? AND state='queued' AND held=0", (bot,)).fetchall()
    E.prime_job_continuations(c, jobs, loads)
    return any(
        E.source_continuation(c, job['id'], loads)
        and not E.login_refusal(c, None, runner['id'], bot, followed, job['id'], loads=loads)
        for job in jobs
    )


def _place(c, bot):
    """(runner, settings, loads) the bot's turns run with, or three Nones. Read once a snapshot, and without Settings,
    as holds._usage_limit does. Shared: a caller must not change it."""
    from .read_cache import value

    return value(c, ('queue_refusals.place', bot), lambda: _read_place(c, bot), shared=True)


def _read_place(c, bot):
    from . import claim_loads
    from .read_cache import one, value
    from .shared_bots import follow

    place = one(c, E.PLACE_SQL, (bot,))
    runner = one(c, E.RUNNER_SQL, (place['runner_id'],)) if place else None
    config = E.BS.one(c, bot)  # as execution.cooling_off reads it: the roster shares it between requests
    if not runner or not config:
        return None, None, None
    loads = value(
        c,
        ('queue_refusals.limit_loads', bot),
        lambda: claim_loads.read(c, None, {runner['id']: runner}, [bot]),
        shared=True,
    )
    return runner, follow(c, bot, H._json(config['config'], {}) or {}), loads


def _plan_hold(c, bot, task, job):
    """Why the plan or login this one queued job would run on cannot take it now (task_hold), or None. Its place in line
    is not asked: a turn behind the agent's running ones still waits for its own plan."""
    from .read_cache import readiness

    runner, followed, loads = _place(c, bot)
    config, payment = _turn(c, None, runner, bot, followed, job, loads)
    check = E.check_models.of(c, task, bot, loads=loads)
    if check and E.check_models.held(c, task):
        return 'cooling_off'  # the check's own wait for its model's reset, whoever pays
    if payment:
        # full: it waits for a running turn, not for the plan. refreshing: for seconds.
        if payment.subscription or payment.full or payment.refreshing:
            return None
        if payment.limited:
            return 'cooling_off'
        return 'payer_update' if payment.update else 'payer_wait'
    if E.gateway_waits(c, None, runner, config, loads, bot=bot):
        held = E.gateway_wait(c, runner['id'], bot, loads)
    else:
        held = E.login_refusal(c, None, runner['id'], bot, config, job, loads=loads)
    if held:
        return 'cooling_off'
    if not check:
        return None
    ready = E.runner_readiness.local_sign_ins(readiness(c, runner['id'], runner['readiness']))
    return 'sign_in' if E.check_models.signed_out(ready, check) else None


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


def login_limit(c, settings, runner_id, bot, job=None, loads=None):
    """{'plan', 'until'} when the bot's own login waits out its provider's usage limit (login_holds), else {}: a
    capacity or payment hold on it is no usage limit. `job`: the login this one queued job waits on, which is another
    when it runs on a check model or continues a fallback's session."""
    from .model_subscriptions import RUNTIME_LABELS
    from .read_cache import one
    from .shared_bots import follow

    config = one(c, E.CLAIM_CONFIG_SQL, (bot,))
    if not config:
        return {}
    followed = follow(c, bot, H._json(config['config'], {}) or {})
    source = None
    # The bot's own login at its limit holds its whole queue (claim_refusal), unless its jobs are judged one by one.
    if job and (E.agent_subscriptions.loaded_picks(c, bot, loads) or not E.cooling_off(c, settings, bot)):
        source = E.source_continuation(c, job, loads)
        followed, _ = _turn(c, settings, one(c, E.RUNNER_SQL, (runner_id,)), bot, followed, job, loads)
    if source:
        runtime = source['runtime']
        login = (runner_id, login_holds.canonical(c, runner_id, source['profile'], runtime), runtime)
    else:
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
    if job:
        payment = _turn(c, settings, runner, bot, followed, job, loads)[1]
        waiting = [payment] if payment and not payment.subscription else []
    else:
        waiting = (payment for _, payment in E.waiting_payers(c, settings, runner, bot, followed, loads))
    for payment in waiting:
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
