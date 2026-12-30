# pyright: strict
"""Which job a claim hands out: the next candidate for a computer, the starts a computer holds back, the company-wide
waiter, a claim that changes nothing (answered from a read-only connection), and the upkeep a claim runs first.

These were methods of execution.Execution; the class keeps each as an attribute that is the same function, and
the code reaches execution's names through `_E()` at call time, so a test that patches `execution.<name>` or
`Execution.<name>` still reaches it.
"""

import json
from typing import Any, cast

from . import roster_clock, row_clock

CLOCK: Any = row_clock

# What execution.Execution binds as its methods.
__all__ = [
    "candidate",
    "_candidate",
    "pick",
    "held_answer",
    "claim_runner_status",
    "plan_claim",
    "held_starts",
    "company_waiter",
    "empty_claim",
    "idle_claim",
    "_idle_claim",
    "maintenance_due",
    "maintain",
]


def _E() -> Any:
    from . import execution

    return cast(Any, execution)


def candidate(
    self: Any,
    c: Any,
    who: Any,
    body: Any,
    runner: Any,
    *,
    job_id: Any = None,
    people_only: Any = False,
    failed: Any = None,
    skip: Any = (),
    machine: Any = "",
    burst: Any = None,
):
    E = _E()
    # A pool computer is an ordinary computer for the bots that live on it (its sticky guests): their turns, a
    # rechecked `job_id` included, are picked as on any computer (`_candidate` leaves out every other guest). With room
    # left it then takes a bot off a busy Base (compute_pool.offer). `burst`: recheck only this job, chosen to come off
    # Base; its bot is not on this computer, so the ordinary queue is not read for it.
    row = None if burst else self._candidate(c, body, runner, job_id, people_only, failed, skip, who.runner_id)
    if (
        row is None
        and E.compute_pool.burst_key(machine)
        and job_id is None
        and body.start_places
        and not people_only
        and E.compute_pool.enabled(c)
    ):
        return E.compute_pool.offer(c, self, runner, only=body.bot, job=burst, skip=skip)
    return row


def _remembered(c: Any, name: str, bot: Any, build: Any) -> Any:
    """`build()`, what a pass works out from `bot`'s stored settings alone, kept in memory from one handout to the next
    until the roster's change counter moves (roster_clock.shared: any bot's settings or declaration). Settings only: a
    check's answer, and whatever moves without that counter (holds, limits, readiness, a turn), is never kept. The value
    is read-only, as every later pass gets the same one."""
    return roster_clock.shared(c, (name, bot), lambda: row_clock.read_only(build()))


def _parsed(text: Any) -> Any:
    """A bot's stored settings, or None when they are not readable (claim_refusal then says "config")."""
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _candidate(
    self: Any,
    c: Any,
    body: Any,
    runner: Any,
    job_id: Any,
    people_only: Any,
    failed: Any,
    skip: Any,
    assigned_runner: Any,
    *,
    eligible: Any = None,
    accept: Any = None,
    preparing: Any = False,
    prepare_after: Any = None,
):
    """The queued job this runner would be given next, or None. Reads only. `people_only`: only a person's own
    message (start_places.from_person), on a computer that holds every other start. `failed`: the claim's
    ClaimFaults, which takes each job whose checks raise and moves on to the next candidate, passes over the bot of
    a bot-wide check that raises, and stops picking once CLAIM_HOLDS jobs are held; without it the error
    propagates. `skip`: the job ids a claim has already dropped, which are passed over."""
    E = _E()
    from . import read_cache
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .subscriptions import context  # pyright: ignore[reportUnknownVariableType] - untyped module

    # The runner may name its bot by id or slug, as everywhere a bot is named from outside.
    only = (
        (E.H.resolve_bot(c, body.bot) or cast("dict[Any, Any]", {})).get("id", body.bot)
        if body.bot is not None
        else None
    )
    # A selected-job recheck must not classify unrelated queued bots while
    # holding the writer. Resolve its current bot, state and hold here.
    # A bot whose only queued runs wait out a claim error is not read either: an idle computer polls while they
    # wait, up to 50 minutes (one holds_open seek per bot's first queued run).
    queued = (
        "a.bot=(SELECT bot_id FROM jobs WHERE id=? AND state='queued' AND held=0)"
        if job_id is not None
        else "EXISTS(SELECT 1 FROM jobs j WHERE j.bot_id=a.bot AND j.state='queued' AND j.held=0 "
        f"AND NOT {E.CLAIM_WAITING_SQL})"
    )
    assigned = c.execute(
        f"SELECT a.bot,{E.DRAINING_SQL} draining FROM assignments a "
        "JOIN bots b ON b.id=a.bot "
        "WHERE a.runner_id=? AND b.state IN ('active','quarantined') AND (? IS NULL OR a.bot=?) "
        # A guest on a pool computer takes turns there only once it lives there (sticky): not while its borrowed turn
        # is out, nor once it is going home. Every picker reads this, the company's oldest waiter too.
        "AND NOT EXISTS (SELECT 1 FROM burst_guests g WHERE g.bot=a.bot AND g.runner_id=a.runner_id "
        "AND g.return_pending<>?) "
        f"AND {queued}",
        (assigned_runner, only, only, E.compute_pool.STICKY, job_id if job_id is not None else E.H.now()),
    ).fetchall()
    if eligible is not None:
        assigned = [row for row in assigned if row["bot"] in eligible]
    if not assigned:
        return None
    configs = {r["bot"]: r["config"] for r in read_cache.configs(c)}
    assigned = [row for row in assigned if row["bot"] in configs]
    if not assigned:
        return None
    # Taken lanes, each "bot|lane": the server's active attempts and the runner's own busy list.
    busy = set(E.live_lanes(c))
    mine = {tuple(entry.split("|", 1)) for entry in (body.busy_lanes or ()) if "|" in entry}
    busy |= mine
    # Prefer the bot holding the fewest real places; waiting workers still fence their lanes,
    # but neither occupy a place nor impose a per-bot cap.
    held = E.turns_here(c, assigned_runner)
    followed = {}
    ready: Any = E.runner_readiness.local_sign_ins(read_cache.readiness(c, runner["id"], runner["readiness"]))
    if preparing:
        ready = {**ready, "bots": {}}
    # Unconfirmed effects hold the interrupted conversation and task until review. Other
    # tasks and routines for the same bot can continue. A person's unrelated chat also
    # remains claimable so an interrupted routine cannot silence its owner.
    default = E.usage_limits.company(c)
    subscription_context = cast(Any, context)(c)
    held_bots = set(body.busy_bots or ())
    bots: list[Any] = []
    # What the per-bot checks read for every one of these bots, in fixed set queries, before the first check
    # (claim_loads). The recheck of one job (under the write lock) reads only its bot's
    # holds and this computer's grants, not every open hold and every computer's.
    loads = E.claim_loads.read(
        c,
        self.store.settings,
        {runner["id"]: runner},
        [row["bot"] for row in assigned],
        narrow=job_id is not None,
        job=job_id,
    )
    if failed is not None and loads is not None:
        # A narrow read for one job keeps what earlier checks in this claim read (company_waiter checks one job of
        # each waiter, with no write between): a failure recorded for an earlier bot is looked up in it.
        failed.open_holds = (
            loads.holds.joined(failed.open_holds) if isinstance(loads.holds, E.claim_loads.Part) else loads.holds
        )
    now = E.H.now()
    # Outside a snapshot the settings and the counter could be two states; a recheck of one job works out its own.
    remember = job_id is None and c.in_transaction
    people_bots: set[Any] = set()
    for row in assigned:
        bot = row["bot"]
        if failed is not None and bot in failed.bots:
            continue  # its check raised earlier in this claim: passed over for the rest of it
        if loads is not None and E.holds.waiting(loads.holds.get((E.holds.CLAIM_ERROR, "bot", bot, bot)), now):
            continue  # its check raised and its back-off has not ended: the check does not run yet
        try:
            with E.shared_check():
                stored = configs[bot]
                if remember:
                    stored = _remembered(c, "claim.config", bot, lambda text=stored: _parsed(text)) or stored
                why, config = E.claim_refusal(
                    c,
                    self.store.settings,
                    runner,
                    bot,
                    stored,
                    row["draining"],
                    ready,
                    held_bots,
                    subscription_context,
                    default,
                    loads=loads,
                    ignore_refusals=("not_ready", "readiness_unknown") if preparing else (),
                )
                if why and not E.people_only(why, config):
                    continue
                if why:
                    people_bots.add(bot)  # at its limit, only a person's message takes its person lane
                followed_bot = (
                    _remembered(c, "claim.followed", bot, lambda bot=bot, config=config: follow(c, bot, config))
                    if remember
                    else follow(c, bot, config)
                )
        except Exception as exc:
            # A check of one bot (its back-off or budget) that raises is that bot's alone: the claim passes it over.
            if eligible is not None and not E.storage_error(exc):
                E.report("burst", bot, exc)
                continue
            if failed is None or E.storage_error(exc) or E.shared_scope(exc) == "team":
                raise
            failed.bot(bot, exc)
            continue
        bots.append(bot)
        followed[bot] = followed_bot
    if not bots:
        return None
    marks = ",".join("?" for _ in bots)
    # Only a person's messages: on a computer that holds every other start (`people_only`), and of a bot at its limit
    # with its person lane open. Filtered in the query, so a held backlog is never fetched nor primed on a poll.
    persons_only = list(bots) if people_only else [bot for bot in bots if bot in people_bots]
    person = E.H.in_person_name_sql()
    if len(persons_only) == len(bots):
        persons_sql, persons_args = f"AND {person} ", ()
    elif persons_only:
        persons_sql, persons_args = (
            f"AND (j.bot_id NOT IN ({','.join('?' * len(persons_only))}) OR {person}) ",
            tuple(persons_only),
        )
    else:
        persons_sql, persons_args = "", ()
    live = E.live_tasks(c)
    # Readiness, spend and cooldown are checked once per bot, never once per queued job.
    # Keep human chat priority and interrupted-task/conversation fencing in the query.
    candidates = c.execute(
        "SELECT j.*,a.generation,m.refs AS message_refs,cv.task_id AS room_task_id "
        "FROM jobs j JOIN assignments a ON a.bot=j.bot_id "
        "JOIN messages m ON m.id=j.message_id JOIN conversations cv ON cv.id=m.conversation_id "
        f"LEFT JOIN tasks qt ON qt.id={E.H.MESSAGE_TASK_SQL} "
        # A job its wake preset holds waits for its release (backend/wake_presets.py tick).
        f"WHERE j.state='queued' AND j.held=0 AND j.bot_id IN ({marks}) AND a.runner_id=? "
        # Replaying a stopped turn is an automatic wake, even if a person wrote its original message.
        f"AND {E.lifecycle.claim_message_sql(retry='j.attempt_id')} "
        f"AND {E.unfenced_sql()} AND {E.scoped_sql()} AND {E.relationship_queue_head_sql()} "
        # A turn refused while its full Claude login was being refreshed waits for the new token (claude_login.gap).
        f"AND NOT {E.claude_login.PARKED_SQL} "
        + ("AND j.id=? " if job_id is not None else "")
        + persons_sql
        +
        # A redirect first (it replaces a turn just stopped), then a person's chat. Prep yields its age
        # priority while its own call has a pending reply for the same bot.
        "ORDER BY j.redirect DESC,CASE WHEN "
        + person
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
            *persons_args,
            *(v for bot in bots for v in (bot, held.get(bot, 0))),
            E.H.shift(E.H.now(), seconds=-E.QUEUE_STARVE_S),
        ),
    )
    candidates = cast("list[Any]", candidates.fetchall())
    if prepare_after is not None:
        # Wrap in bot order so several failed checkouts cannot keep each other ahead of a healthy one.
        candidates.sort(key=lambda row: (row["bot_id"] <= prepare_after, row["bot_id"]))
    # The candidates whose messages, rooms, continuations and worktree links are read together. The first usually goes,
    # so it reads its own and the ones behind it are read only once it is passed over.
    primed = 1
    for i, row in enumerate(candidates):
        if failed is not None and failed.full():
            break  # CLAIM_HOLDS jobs are held by this claim: it picks no more
        if i >= primed:
            # A backlog the claim passes over (lane held, check model, budget) is checked again on every claim, a
            # few a second per computer: the next jobs' messages, rooms, continuations and tasks' worktrees are read
            # together, a window at a time, not one by one and not the whole backlog.
            part = candidates[i : i + E.PRIME_QUEUED]
            primed = i + len(part)
            if loads is not None:
                from .worktrees import worktree_links  # pyright: ignore[reportUnknownVariableType] - untyped module

                E.prime_job_continuations(c, part, loads)
                tasks = {
                    task_id
                    for row in part
                    if (
                        task_id := E.work_task_id(
                            {"refs": E.H._json(row["message_refs"], {})}, {"task_id": row["room_task_id"]}
                        )
                    )
                }
                loads.worktree_links.update(worktree_links(c, tasks - loads.worktree_links.keys()))
            E.privacy.snapshot(c)
            E.privacy.prime_queued(c, E.H.prime_messages(c, [job["message_id"] for job in part]).values())
        if (
            row["id"] in skip
            or (failed is not None and row["bot_id"] in failed.bots)
            or E.claim_waiting(c, row, loads)
            or E.card_slot.busy(c, row)  # one run at a time per card slot: the next waits for it
        ):
            continue
        try:
            why = E.job_refusal(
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
            scope = E.shared_scope(exc)
            if eligible is not None and not E.storage_error(exc):
                E.report("burst", row["id"], exc)
                continue
            if failed is None or E.storage_error(exc) or scope == "team":
                raise
            if scope:
                failed.bot(row["bot_id"], exc)
                continue
            E.report("claim", row["id"], exc)
            failed.job(row["id"], type(exc).__name__)
    return None


def pick(
    self: Any,
    c: Any,
    who: Any,
    body: Any,
    runner: Any,
    now: Any,
    *,
    people_only: Any = False,
    failed: Any,
    passed: Any,
    machine: Any,
):
    """The next candidate a claim may hand out, or None. A job whose checks raise is held, and an obsolete notice
    (obsolete_notice) is passed over, as the claim's own selection passes it over. A backfill or a retry after a
    failed start picks this way too, so it never hands out what the selection would drop. At most CLAIM_PICKS
    are passed over, then none, as the selection loop bounds it."""
    E = _E()
    for _ in range(E.CLAIM_PICKS):
        row = self.candidate(c, who, body, runner, people_only=people_only, failed=failed, skip=passed, machine=machine)
        self.hold_failed(c, failed)
        if row is None or not self.obsolete_notice(c, who, row, now):
            return row
        passed.append(row["id"])
    return None


def held_answer(c: Any, runner_id: Any):
    E = _E()
    hold = E.start_places.computer_hold(c, runner_id)
    if hold:
        return {"attempt": None, "waiting": hold[1]}
    return {"attempt": None}


def claim_runner_status(c: Any, runner_id: Any):
    E = _E()
    paused = E.runner_versions.new_work_hold(c, runner_id)
    return (paused, "") if paused else E.cloud_machines.claim_status(c, runner_id)


def held_starts(self: Any, c: Any, runner_id: Any):
    """(people_only, answer) for a computer that holds new starts: overloaded, not reporting, memory high, with turns
    already waiting to start there, or with only the place kept for people left (start_places.routine_full). A person's
    own message passes CPU overload and stale reports; only Linux memory holds it; with none eligible, `answer` is the
    claim's answer at once. Capacity still applies to that message."""
    from .read_cache import one

    E = _E()
    row = one(c, E.RUNNER_SQL, (runner_id,))
    hold = E.start_places.computer_hold(c, runner_id, row=row)
    if hold and (person_hold := E.start_places.computer_hold(c, runner_id, row=row, person=True)):
        return False, {"attempt": None, "waiting": person_hold[1]}
    if (
        not hold
        and not E.start_places.ready_waiting(c, runner_id)
        and not (row and E.start_places.routine_full(c, row))
    ):
        return False, None
    return True, (None if E.start_places.person_queued(c, runner_id) else self.held_answer(c, runner_id))


def company_waiter(self: Any, c: Any, who: Any, body: Any, runner: Any, failed: Any = None, plan: Any = None):
    """Oldest eligible stop-level waiter across computers; unavailable lanes do not block others.
    Another computer's waiter is eligible only while that computer claims: its claimed busy lists are the only
    record of lanes the attempts table does not show, and an empty list from a silent computer is not "free".

    The claim's read snapshot plans it (`plan`, a dict this fills): `passed` the waiters whose own job was not runnable
    there. The claim's write (`failed.waiters`, that plan) passes those over and checks the jobs the snapshot found or
    never saw, at most CLAIM_PICKS of them: past that it answers (None, None), "waiting", and the next poll plans
    again. Its computer's gates (online, awake, holds, capacity) are read again under the lock, once per computer."""
    E = _E()
    from .models import Claim
    from .read_cache import one

    planned = None if plan is not None else getattr(failed, "waiters", None)
    passed = plan.setdefault("passed", set()) if plan is not None else (planned or {}).get("passed", set())
    gates: dict[Any, Any] = {}
    checked = 0
    for queued in c.execute(
        f"SELECT w.job_id,a.runner_id,{E.H.in_person_name_sql()} AS person "
        "FROM org_turn_waits w JOIN jobs j ON j.id=w.job_id JOIN assignments a ON a.bot=j.bot_id "
        "LEFT JOIN messages m ON m.id=j.message_id WHERE j.state='queued' ORDER BY w.created_at,w.job_id"
    ):
        if planned is not None and queued["job_id"] in passed:
            continue
        rid = queued['runner_id']
        remote = rid != runner['id']
        gate = None if remote else body
        key = (rid, bool(queued['person']))
        if key not in gates:
            # Share RUNNER_SQL with bot_claimable for the snapshot; skip revoked computers in Python.
            found = one(c, E.RUNNER_SQL, (rid,)) if remote else runner
            target = found if found and not found["revoked_at"] else None
            gates[key] = (
                target
                if target
                and not (remote and not E.claiming(rid, E.CLAIMED_WAITING_FRESH))
                and E.runner_online.is_online(target['last_seen_at'])
                and self.awake(target['awake_since'], E.H.now(), target['platform'])
                and not E.runner_versions.new_work_hold(c, rid)
                and not E.cloud_machines.held(c, rid)
                and not E.start_places.computer_hold(c, rid, row=target, person=bool(queued['person']))
                and not E.start_places.ready_waiting(c, rid)
                and sum(E.start_places.live(c, rid).values()) < E.start_places.claim_limit(target, gate)
                and (queued['person'] or not E.start_places.routine_full(c, target))
                else None
            )
        target = gates[key]
        if target is None:
            continue
        if planned is not None:
            if checked >= E.CLAIM_PICKS:
                return None, None
            checked += 1
        busy_bots, busy_lanes = E.claimed_busy(rid, E.CLAIMED_WAITING_FRESH)
        scope = Claim(busy_bots=list(busy_bots), busy_lanes=['|'.join(x) for x in busy_lanes]) if remote else body
        identity = E.Identity('runner:' + rid, 'runner', runner_id=rid) if remote else who
        if found := self.candidate(c, identity, scope, target, job_id=queued['job_id'], failed=failed):
            return rid, found
        if plan is not None:
            passed.add(queued["job_id"])
    return None


def empty_claim(self: Any, c: Any, runner: Any, bot: Any):
    """A runner asking for a particular agent can see why that agent is waiting."""
    E = _E()
    if bot and E.agent_subscriptions.picks(c, bot):
        from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

        row = E.BS.one(c, bot)
        if row:
            config = follow(c, bot, E.H._json(row[0], {}) or {})
            for _, payment in E.waiting_payers(c, self.store.settings, runner, bot, config):
                return {"attempt": None, "waiting": payment.reason}
    return {"attempt": None}


def plan_claim(self: Any, c: Any, who: Any, body: Any, failed: Any = None, skip: Any = ()):
    """The job a claim should hand out, chosen in a read snapshot by the rules its write rechecks (which computer this
    is, and whether it takes only a person's message now), or None. `skip`: jobs an earlier write found stale."""
    opened = _E().privacy.snapshot(c)
    try:
        runner = self.runner(c, who)
        people_only, machine = False, ""
        if runner:
            why, machine = self.claim_runner_status(c, runner["id"])
            people_only, held = self.held_starts(c, runner["id"])
            if why or held:
                return None  # the write reads the same hold and says why
        return self.candidate(c, who, body, runner, people_only=people_only, failed=failed, skip=skip, machine=machine)
    finally:
        # Ended before the caller asks for the write lock, which rechecks the job against current policy.
        if opened and c.in_transaction:
            c.rollback()


def idle_claim(self: Any, c: Any, who: Any, body: Any, key: Any = None, selected: Any = None, failed: Any = None):
    """The answer to a claim that changes nothing, from a read-only connection, or None when
    the claim has something to write or to hand out and must run in the write transaction.

    Runners ask every fraction of a second, so an idle fleet would otherwise take the
    database's one write lock several times a second for nothing. Everything `claim` writes
    before it looks for work is checked here: a lapsed lease to expire, a contact stamp that
    is due, an obsolete notice to suppress. Any of them, or a job to hand out, sends the claim
    on to `claim`, which repeats every check under the lock."""
    E = _E()
    # A retry of a claim that took a job is answered from the record of it, not from here.
    if (
        not key
        or c.execute(
            "SELECT 1 FROM idempotency WHERE binding IS NULL AND actor=? AND operation='/api/v2/jobs/claim' AND key=?",
            (who.actor, key),
        ).fetchone()
    ):
        return None
    opened = E.privacy.snapshot(c)
    try:
        answer = self._idle_claim(c, who, body, selected, failed)
    finally:
        if opened and c.in_transaction:
            c.rollback()
    if answer is not None:
        self.record_contact(E.H.now())
    return answer


def _idle_claim(self: Any, c: Any, who: Any, body: Any, selected: Any = None, failed: Any = None):
    E = _E()
    runner = self.runner(c, who)
    if not runner:
        return None
    E.note_claim(runner["id"], body)
    now = E.H.now()
    if self.maintenance_due(c, who):
        return None  # the writer expires lapsed leases and releases due reset holds before selecting work
    awake_since = self.waking(runner, now)
    if awake_since != runner["awake_since"] or not runner["last_seen_at"]:
        return None
    # When there are no queued jobs, keep idle claims on the read-only fast path even if `last_seen_at` is >10s stale
    # right after a restart; heartbeat/events refresh `last_seen_at` without piling idle runners onto WriterGate.
    if (
        runner["last_seen_at"] <= E.H.shift(now, seconds=-E.CONTACT_EVERY)
        and c.execute("SELECT 1 FROM jobs WHERE state='queued' LIMIT 1").fetchone() is not None
    ):
        return None

    def obsolete() -> bool:
        found = c.execute(
            "SELECT 1 " + E.obsolete_notices_sql(c) + " LIMIT 1", (who.runner_id, E.H.TICO_ACTOR, now)
        ).fetchone()
        return found is not None

    if CLOCK.obsolete_notices(c, who.runner_id, now, obsolete):
        return None
    company = E.org_turns.admission(c)
    if E.org_turns.needs_observation(c, company):
        return None
    if company['at_stop']:
        # Record new jobs as waiters under the writer lock; an unchanged idle fleet stays read-only.
        if c.execute(
            "SELECT 1 FROM jobs j WHERE j.state='queued' AND NOT EXISTS "
            "(SELECT 1 FROM org_turn_waits w WHERE w.job_id=j.id) LIMIT 1"
        ).fetchone():
            return None
        return {'attempt': None, 'waiting': E.org_turns.REASON}
    if E.cloud_access.locked(c):
        return {"attempt": None, "paused": E.cloud_access.LOCKED}
    waiting = c.execute('SELECT 1 FROM org_turn_waits LIMIT 1').fetchone() is not None
    defunct_waiter = (
        "SELECT 1 FROM org_turn_waits w WHERE NOT EXISTS "
        "(SELECT 1 FROM jobs j WHERE j.id=w.job_id AND j.state='queued') LIMIT 1"
    )
    if waiting and (failed is None or not company['at_warning'] or c.execute(defunct_waiter).fetchone()):
        return None  # the writer's observation drops waiters (all of them below the warning) before choosing
    why, machine = self.claim_runner_status(c, who.runner_id)
    if why:
        return {"attempt": None, "paused": why}
    people_only, held = self.held_starts(c, who.runner_id)
    if held:
        return held
    count = sum(E.start_places.live(c, who.runner_id).values())
    if count >= E.start_places.claim_limit(runner, body) or not self.awake(awake_since, now, runner["platform"]):
        return {"attempt": None}
    if waiting:
        # The waiters are judged here, in the read snapshot, not job by job under the write lock: the write passes
        # over what this found not runnable and checks only the waiter chosen (company_waiter).
        plan: dict[str, Any] = {}
        oldest = self.company_waiter(c, who, body, runner, failed=failed, plan=plan)
        if failed:
            return None  # a check that raised is held by the claim, under the writer lock
        failed.waiters = plan
        if oldest:
            if oldest[0] != who.runner_id:
                return {'attempt': None, 'waiting': E.org_turns.REASON}
            if selected is not None:
                selected.append(oldest[1])
            return None
    row = self.candidate(c, who, body, runner, people_only=people_only, failed=failed, machine=machine)
    if failed:
        return None  # a job that raised is held by the claim, under the writer lock, before any answer
    if row is None and people_only:
        return self.held_answer(c, who.runner_id)
    if row is not None and selected is not None:
        selected.append(row)
    return None if row else self.empty_claim(c, runner, body.bot)


def maintenance_due(self: Any, c: Any, who: Any):
    """Whether `maintain` has anything to do for this claim: a start place or lease that lapsed. Read-only, so an
    idle poll stays off the lock. A run whose hold's wait has ended needs no write: the claim reads the wait."""
    E = _E()
    return bool(
        E.start_places.overdue(c)
        or c.execute(
            "SELECT 1 FROM attempts WHERE state IN ('leased','running') AND lease_until<=? LIMIT 1", (E.H.now(),)
        ).fetchone()
    )


def maintain(self: Any, c: Any):
    """What a claim cleans up before it looks for work: a bounded number of lapsed leases expired, their work back
    in the queue."""
    E = _E()
    self.expire(c, limit=E.CLAIM_MAINTENANCE)
