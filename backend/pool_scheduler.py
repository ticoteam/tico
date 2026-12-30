"""Placement and moves within one named Pool. A paid home can exist before its runner enrolls."""

from types import SimpleNamespace

from . import bot_settings, cloud_machines as CM, cloud_machines_autoscale as scale
from . import cloud_machines_bases as bases, compute_pool, gateway_connection, hybrid_cloud, models_preset, performance
from . import execution_machines, hubdb_pools, providers, runner_online, runner_versions, shared_bots, start_places
from .store import H, Problem, readiness_document, bot_readiness

OFFLINE_EVICT_DELAY = 10 * 60
RECLAIM_GAP = 30 * 60
RECLAIM_KEY = "cloud-machine-base-reclaim:"
GUIDED_KEY = "pool-keeper-moved:"  # + bot or computer key: when the Pool keeper last moved it, or a bot off it
GUIDED_REST = 6 * 3600  # the keeper's move stands this long, so nothing sends the bot back and forth
GUIDING_KEY = "pool-keeper-guiding:"  # + Pool: when the keeper last had a decision model for this Pool's guidance
GUIDING_FOR = 3600
NOT_READY_KEY = "pool-not-ready-moved:"  # + bot: when it last left a computer that could not start its turns. It rests
# GUIDED_REST before it leaves another for that, so one that can start nowhere does not go round the Pool.
STARVED_KEY = "pool-starved-since:"  # + computer key: since when it has kept work waiting that could start elsewhere
TOOK_KEY = "pool-took-starved:"  # + computer key: when it last took a bot from such a computer
TOOK_GAP = 60  # its next reading counts what that bot brought, so one stale reading never fills it
STARVED = ("disk_hold", "load_hold")  # its computer starts no turns: what waits there is worth more than staying put


def fleet(c, pid, at):
    """Key paid machines by their stable HQ key, BYO computers by runner id. A BYO computer removed from the company
    stays listed as `gone` while it still has the Pool's bots (`drain`)."""
    rows = c.execute(
        f"""SELECT r.*,x.tier,x.draining,m.bot AS machine FROM compute_pool_members x
        JOIN runners_with_state r ON r.id=x.runner_id
        LEFT JOIN cloud_machines m ON m.runner_id=r.id
        WHERE x.pool_id=? AND ((x.tier=0 AND m.bot IS NULL) OR (x.tier=1 AND {CM.BASE_ROW}))""",
        (pid,),
    ).fetchall()
    disks = performance.latest_disks(c, [r["id"] for r in rows], at)
    # A Pool set to rent nothing empties every paid machine it has, whatever its row says: an enrollment that comes
    # late, or a wake, cannot bring one back into use.
    pool = c.execute("SELECT tico_machines_mode FROM compute_pools WHERE id=?", (pid,)).fetchone()
    off = bool(pool and pool[0] == "off")
    result = {}
    for row in rows:
        rid, key = row["id"], row["machine"] or row["id"]
        machine = CM.row(c, key) if row["tier"] else {}
        doc = readiness_document(row["readiness"])
        disk = CM.fresh_disk(machine, disks.get(rid)) or doc.get("disk")
        if not isinstance(disk, dict) or not disk.get("total_bytes") or not isinstance(disk.get("free_bytes"), int):
            disk = None
        result[key] = {
            **dict(row),
            "draining": bool(row["draining"] or off and row["tier"]),
            "key": key,
            "pool_id": pid,
            "disk": disk,
            "doc": doc,
            "online": runner_online.is_online(row["last_seen_at"]),
            "cloud": machine,
            "gone": bool(row["revoked_at"]) and hubdb_pools.gone(c, rid),
        }
    for row in c.execute(
        f"""SELECT m.bot FROM cloud_machine_pools p JOIN cloud_machines m ON m.bot=p.bot
            WHERE p.pool_id=? AND m.runner_id IS NULL AND {CM.BASE_ROW}""",
        (pid,),
    ):
        key = row[0]
        result[key] = dict(
            id=None,
            key=key,
            pool_id=pid,
            tier=1,
            cloud=CM.row(c, key),
            online=False,
            disk=None,
            draining=off,
            gone=False,
            revoked_at=None,
            label=CM.base_label(key),
        )
    return result


def docker(m):
    """Whether Docker works on this computer: its runner last had an answer from it (readiness_extra.rs `container`)."""
    return ((m.get("doc") or {}).get("container_exec") or {}).get("ok") is True


def compatible(member, bot, config):
    doc = member["doc"]
    runtime = config.get("runtime")
    if gateway_connection.is_tico(config.get("model")) and not (
        models_preset.runs_gateway(doc) or member["gateway_fallback"]
    ):
        return False
    return bool(
        runtime
        and compute_pool.ready(member, dict(bot=bot, runtime=runtime, harness=compute_pool.resolve_harness(config)))
    )


def steady(m, at):
    """Whether one more agent here costs nothing more: the Pool's own computer, or a rented one that is running and
    Always on, which runs as long as any agent lives there. Work spreads over these alike. One that has only just gone
    quiet, as a restart does, still counts."""
    if not m["tier"]:
        return True
    seen = m["id"] and CM.epoch(m["last_seen_at"])
    return bool(m["cloud"]["always_on"] and seen and at - seen < OFFLINE_EVICT_DELAY)


def available(c, m):
    """Whether it takes work now, whichever bot asks; whether it may host one bot is execution_machines.can_run."""
    if m["revoked_at"] or m["draining"]:
        return False
    if m["tier"]:
        machine = m["cloud"]
        if (
            not CM.base_open(machine)
            or machine["problem"] == "out_of_credit"
            or CM.cloud_access.frozen(c)
            or not CM.cloud_compute_enabled(c)
        ):
            return False
        if not m["online"] and machine["state"] in ("none", "stopped", "stopping"):
            return not hybrid_cloud.paused(c)  # HQ would refuse the start: the Pool's own computers take the bot
    return m["online"] and not runner_versions.new_work_hold(c, m["id"])


def active(c, m):
    return [
        r[0]
        for r in c.execute(
            """SELECT a.bot FROM assignments a JOIN bots b ON b.id=a.bot
        WHERE a.runner_id=? AND b.state='active'""",
            (m["id"],),
        )
    ]


def runs_on(c, bot):
    """What the bot runs on, which may be the company's default or its original's that its own settings do not name."""
    declared = H._json((bot_settings.one(c, bot) or {"config": "{}"})["config"], {}) or {}
    return providers.fill(providers.load(c), shared_bots.follow(c, bot, declared))


def ranked(c, bot, members, at, low=False):
    """The computers of `members` that can host `bot`, best first; `low` allows one low on disk."""
    config = runs_on(c, bot)
    eligible = [
        m
        for m in members
        if available(c, m)
        # A machine not made yet enrolls as the company's, open to every bot of its Pool.
        and (not m["id"] or execution_machines.can_run(c, bot, m, automatic=True, pool=m["pool_id"]))
        and (low or not CM.low_disk(m["disk"]))
        and (not m["online"] or compatible(m, bot, config))
    ]

    online = [m["id"] for m in eligible if m["online"]]
    loads = performance.load_statuses(c, online) if len(online) > 1 else {}

    def rank(m):
        # A busy home can still queue work. Prefer an open place on an already
        # running machine, without waking a paid machine for a transient spike.
        busy = m["id"] in loads and not has_capacity(c, m, loads[m["id"]])
        return not m["online"], busy, not steady(m, at)

    # A placement runs inside a write transaction. Only tied candidates need the
    # expensive turn history, and each bot contributes to just one computer.
    groups = {}
    for m in eligible:
        groups.setdefault(rank(m), []).append(m)
    result = []
    for key in sorted(groups):
        # Measure the gap from the freest eligible disk. Fixed buckets would
        # send a whole wave to a disk with 110 GB over one with 109 GB.
        group = groups[key]
        most = max(free_bytes(m) for m in group)
        bands = {}
        for m in group:
            band = (most - free_bytes(m)) // CM.PLACE_DISK_STEP
            bands.setdefault(band, []).append(m)
        for band in sorted(bands):
            peers = bands[band]
            result.extend(by_load(c, peers, at) if len(peers) > 1 else peers)
    return result


def free_bytes(m):
    return (m["disk"] or {}).get("free_bytes", 0)


def by_load(c, group, at):
    assigned = {m["key"]: active(c, m) for m in group}
    minutes = bases.turn_minutes(c, [b for bots in assigned.values() for b in bots], at)

    def load(m):
        bots = assigned[m["key"]]
        return sum(minutes.get(b, 0) for b in bots), len(bots), m["id"] or m["key"]

    return sorted(group, key=load)


def options(c, pid, bot):
    at = CM.now()
    members = fleet(c, pid, at)
    return ranked(c, bot, members.values(), at)


def reserve(c, bot, key, actor):
    """Give an unmade Base demand. The manager binds through Execution.assign on enrollment."""
    c.execute(
        """INSERT INTO cloud_machines(bot,mode,placement,base,changed_by,updated_at)
        VALUES(?,'cloud','shared',?,?,?) ON CONFLICT(bot) DO UPDATE SET mode='cloud', placement='shared',
        base=excluded.base,changed_by=excluded.changed_by,updated_at=excluded.updated_at""",
        (bot, None if key == CM.SHARED else key, actor, H.now()),
    )


def hosted(c, m):
    return [
        r[0]
        for r in c.execute(
            """SELECT b.bot FROM bot_pools b LEFT JOIN assignments a ON a.bot=b.bot
        LEFT JOIN burst_guests g ON g.bot=b.bot WHERE b.pool_id=? AND (a.runner_id=? OR g.base_runner=?)""",
            (m["pool_id"], m["id"], m["id"]),
        )
    ]


def residents(c, m):
    """Every bot `drain` waits for: those placed on this computer or due back to it, whether or not its Pool counts them,
    and those set to run on this machine that have no computer yet. An archived one has none and needs none: `relink`
    lets it go."""
    placed = c.execute(
        "SELECT bot FROM assignments WHERE runner_id=?1 UNION SELECT bot FROM burst_guests WHERE base_runner=?1",
        (m["id"],),
    ).fetchall()
    return {r[0] for r in placed} | {b for b in CM.members(c, m["key"]) if not assigned(c, b) and not archived(c, b)}


def assigned(c, bot):
    return bool(c.execute("SELECT 1 FROM assignments WHERE bot=?", (bot,)).fetchone())


def archived(c, bot):
    return bool(c.execute("SELECT 1 FROM bots WHERE id=? AND state='archived'", (bot,)).fetchone())


def homes_for(c, bot, targets, at):
    """`ranked`, for a bot that leaves a rented machine: one in no Pool goes on rented machines only, since a Pool's own
    computers refuse it."""
    pooled = c.execute("SELECT 1 FROM bot_pools WHERE bot=?", (bot,)).fetchone()
    return ranked(c, bot, targets if pooled else [t for t in targets if t["tier"]], at)


def leaves_nothing(check, reason):
    """Whether GitHub has what the bot's checkout here holds. One this computer could not check out has nothing to
    publish, so it may leave a computer that cannot start it; `execution.stranded` still refuses unpublished work."""
    if reason == "not_ready" and check.get("repository_present") is False:
        return check.get("published") is not False
    return check.get("published") is True


def movable(c, m, reason, at):
    from .lifecycle import claim_message_sql
    from .execution_claims import queued_jobs_sql, source_idle

    starved = reason in STARVED
    evacuate = starved or reason in ("offline", "not_ready")
    leaves_checkouts = starved or reason in ("offline", "drain", "session")
    # These may leave a queued turn whose session is saved here: it waits, and `reunite` brings the bot back to it.
    any_session = starved or reason == "session"
    # A computer being emptied that is not running takes none of its queue: that work goes with its bot.
    any_queue = reason == "session" or reason == "drain" and not m["online"]
    discretionary = reason in ("reclaim", "gentle")
    queued = f"""EXISTS (SELECT 1 FROM jobs j JOIN messages m ON m.id=j.message_id
        WHERE j.bot_id=a.bot AND j.state='queued' AND j.held=0 AND {claim_message_sql()})"""
    rows = c.execute(
        f"""SELECT a.bot,a.generation,{queued} AS waits,EXISTS (SELECT 1 FROM jobs q
            WHERE q.bot_id=a.bot AND q.state='queued' AND q.attempt_id IS NOT NULL) AS started
        FROM assignments a JOIN bot_pools b ON b.bot=a.bot
        WHERE a.runner_id=? AND b.pool_id=? AND {compute_pool.stays_put(not leaves_checkouts)}
        AND NOT EXISTS (SELECT 1 FROM cloud_machines p WHERE p.bot=a.bot AND p.mode='cloud' AND
            (p.placement='own' OR coalesce(p.base,'_shared')<>?))
        {f"AND {queued}" if evacuate else ""}
        AND NOT EXISTS (SELECT 1 FROM bot_control d WHERE d.bot=a.bot AND d.draining=1)""",
        (m["id"], m["pool_id"], m["key"]),
    ).fetchall()
    found = {
        r["bot"]: r
        for r in rows
        if leaves_nothing(bot_readiness(m["doc"], r["bot"]), reason)
        and (any_session or not r["started"] or not bound(c, r["bot"], m["id"], started=True))
        and (evacuate or any_queue or not r["waits"] or not bound(c, r["bot"], m["id"], started=False))
        and (not starved and reason not in ("not_ready", "session") or source_idle(c, m["id"], r["bot"]))
        and (not discretionary or not bases.settled(c, r["bot"], at) and not bases.warm(c, r["bot"], at))
        and (reason not in ("reclaim", "guided") or elapsed(c, GUIDED_KEY + r["bot"], at, GUIDED_REST))
        and (reason != "gentle" or elapsed(c, GUIDED_KEY + r["bot"], at, bases.SETTLED_FOR))
        and (reason != "guided" or elapsed(c, bases.SETTLED_KEY + r["bot"], at, GUIDED_REST))
        and (
            not evacuate
            or any(
                j["free"]
                and j["in_scope"]
                and j["lane_head"]
                and j["quarantine_free"]
                and not (starved and session_home(c, j))
                for j in c.execute(queued_jobs_sql(), (r["bot"],))
            )
        )
    }
    return [found[bot] for bot in bases.move_order(c, found, m.get("doc"), at)]


def session_home(c, job):
    """The computer whose saved session this queued job must go on in, or None when it can start anywhere."""
    from .execution import continuation_run

    saved = continuation_run(c, job["id"]) if job["attempt_id"] else None
    return saved["runner_id"] if saved and not saved["retired"] else None


def bound(c, bot, rid, started):
    """Whether a queued turn of the bot may start only on computer `rid`, where the bot is, and so holds it there: any
    of its queued turns, or, with `started`, one that ran before. A turn whose session is saved on another computer
    waits for that one, and one that is to start fresh can do so anywhere."""
    return any(
        not job["attempt_id"]
        or (not compute_pool.fresh_recovery(job) or not started)
        and session_home(c, job) in (None, rid)
        for job in c.execute(
            f"SELECT * FROM jobs WHERE bot_id=? AND state='queued' AND {'attempt_id IS NOT NULL' if started else 'held=0'}",
            (bot,),
        ).fetchall()
    )


def awaited(c, rid):
    """Whether a queued turn can only go on in the session it saved on this computer, wherever its bot is now."""
    return any(
        session_home(c, job) == rid
        for job in c.execute("SELECT * FROM jobs WHERE state='queued' AND held=0 AND attempt_id IS NOT NULL").fetchall()
    )


def well(c, m):
    """End the time this computer has been `starving`. Writes only when there is one."""
    if CM.meta_float(c, STARVED_KEY + m["key"]) is not None:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (STARVED_KEY + m["key"],))


def starving(c, m, at):
    """(reason, long): why this computer starts no turns while a bot here has work that could start elsewhere (one of
    STARVED, or None), and whether that has gone on for OFFLINE_EVICT_DELAY without a break. Writes only when it starts
    or ends."""
    full = CM.out_of_disk(m["disk"])
    reason = "disk_hold" if full else "load_hold"
    if not (m["online"] and movable(c, m, reason, at) and (full or start_places.computer_hold(c, m["id"], row=m))):
        well(c, m)
        return None, False
    since = CM.meta_float(c, STARVED_KEY + m["key"])
    if since is None:
        CM.put_meta(c, STARVED_KEY + m["key"], str(at))
    return reason, since is not None and at - since >= OFFLINE_EVICT_DELAY


def stranded_by_disk(c, members, at):
    """Whether work has long been stuck on a computer under the disk floor (`starving`) and no computer of the Pool with
    room can host its bot. One a running Tico machine with room cannot host is not counted: another would not either."""
    takes = [m for m in members.values() if available(c, m)]
    roomy = [m for m in takes if CM.roomy(m["disk"]) or not m["id"]]
    if any(m["tier"] and m["online"] for m in roomy):
        return False
    return any(
        m["online"]
        and CM.out_of_disk(m["disk"])
        and at - (CM.meta_float(c, STARVED_KEY + m["key"]) or at) >= OFFLINE_EVICT_DELAY
        and any(not ranked(c, row["bot"], roomy, at) for row in movable(c, m, "disk_hold", at))
        for m in takes
    )


def transfer(c, execution, source, targets, reason, at, only=None):
    for row in movable(c, source, reason, at):
        bot = row["bot"]
        if only and bot != only:
            continue
        for target in ranked(c, bot, targets, at, low=reason == "session"):
            waiting = queued_jobs(c, bot)
            c.execute("SAVEPOINT pool_move")
            try:
                if target["id"]:
                    execution.assign(
                        c,
                        execution.auth.owner_identity(c),
                        bot,
                        SimpleNamespace(runner_id=target["id"], expected_generation=row["generation"]),
                        automatic=True,
                        leave_sessions=reason in (*STARVED, "session"),
                    )
                else:
                    reserve(c, bot, target["key"], H.TICO_ACTOR)
            except Problem:
                c.execute("ROLLBACK TO pool_move")
                continue
            finally:
                c.execute("RELEASE pool_move")
            if reason == "guided":
                # Not `settle`: a paid home that can pause gives the bot back once this rest is over and a computer has room.
                bases.unsettle(c, bot)
                CM.put_meta(c, GUIDED_KEY + bot, str(at))
                CM.put_meta(c, GUIDED_KEY + source["key"], str(at))
            elif reason == "session":
                bases.unsettle(c, bot)
            elif reason in ("offline", *STARVED) and not (target["tier"] and target["cloud"]["always_on"]):
                bases.unsettle(c, bot)  # it goes home once its computer is well, not a week later
            else:
                bases.settle(c, bot, at)
            if reason in STARVED:
                CM.put_meta(c, TOOK_KEY + target["key"], str(at))
            detail = {"from": source["key"], "to": target["key"], "reason": reason}
            if target["id"]:
                detail["jobs"] = waiting
            H.event(c, H.TICO_ACTOR, "cloud_machine.base_moved", bot, detail)
            if reason == "reclaim":
                CM.put_meta(c, RECLAIM_KEY + target["id"], str(at))
            return True
    return False


def may_start(c, settings, target, bot, job):
    """False when `target` is known not to run what this queued job runs on (the bot's model, its task's or a check's):
    a tool it lacks, or one signed out there. `ranked` asks only whether the bot's own tool is installed."""
    from . import queue_refusals, readiness

    config = providers.fill(providers.load(c), queue_refusals._turn(c, settings, target, bot, runs_on(c, bot), job)[0])
    found = readiness.can_run(
        c,
        bot,
        config.get("runtime"),
        runner=target["id"],
        harness=compute_pool.resolve_harness(config),
        model=config.get("model") or "",
    )
    return found["can_run"] is not False


def rescue(c, execution, m, others, at):
    """Move one bot whose queued work this online computer has refused as `not_ready` for OFFLINE_EVICT_DELAY without a
    break to another that is up, has room and can run that work. Never wakes or rents a machine. The claim is asked
    again first, so a sign-in that was just repaired keeps the bot where it is."""
    from . import queue_refusals

    # A refusal's `since` follows the job from one computer to the next, so the time here counts from the placement.
    placed = dict(c.execute("SELECT bot,updated_at FROM assignments WHERE runner_id=?", (m["id"],)).fetchall())

    def lasting(bot, seen):
        if seen.get("reason") != "not_ready" or seen.get("runner_id") != m["id"]:
            return False
        since, here, observed = (CM.epoch(v) for v in (seen.get("since"), placed[bot], seen.get("observed_at")))
        return (
            None not in (since, here, observed)
            and at - max(since, here) >= OFFLINE_EVICT_DELAY
            and at - observed <= queue_refusals.MAX_GAP_SECONDS
            and elapsed(c, NOT_READY_KEY + bot, at, GUIDED_REST)
        )

    refused = {bot: seen for bot, seen in queue_refusals.states(c, placed).items() if lasting(bot, seen)}
    if not refused:
        return False
    warm = [t for t in others if t["online"] and CM.roomy(t["disk"]) and has_capacity(c, t)]
    if not warm:
        return False
    settings = execution.store.settings
    for row in movable(c, m, "not_ready", at):
        bot = row["bot"]
        if bot not in refused:
            continue
        now = queue_refusals.current(c, settings, bot)
        if (now.get("job"), now.get("reason")) != (refused[bot]["job"], "not_ready"):
            continue
        able = [t for t in warm if may_start(c, settings, t, bot, now["job"])]
        if able and transfer(c, execution, m, able, "not_ready", at, bot):
            CM.put_meta(c, NOT_READY_KEY + bot, str(at))
            return True
    return False


def relieve(c, execution, m, others, reason, long, at):
    """Move one bot with waiting work off a computer that starts no turns (`starving`) to one that is up and has room.
    One under the disk floor does so at every look and, after a `long` wait, wakes a machine that sleeps. One short of
    CPU or memory, or whose readings stopped, does so only after a long wait and every CRITICAL_MOVE_GAP, and wakes
    nothing. Each computer takes one such bot in TOOK_GAP."""
    full = reason == "disk_hold"
    if not full and not (long and elapsed(c, bases.MOVED_KEY + m["key"], at, bases.CRITICAL_MOVE_GAP)):
        return False
    roomy = [t for t in others if t["id"] and CM.roomy(t["disk"])]
    ready = [t for t in roomy if elapsed(c, TOOK_KEY + t["key"], at, TOOK_GAP)]
    resting = [t for t in roomy if t["online"] and t not in ready]
    warm = [t for t in ready if t["online"] and has_capacity(c, t, slow_disk=full)]
    if not (warm and transfer(c, execution, m, warm, reason, at)):
        asleep = [t for t in ready if full and long and not t["online"]]
        # One that rests between two bots takes the next within TOOK_GAP: no machine is woken for that.
        if (
            not asleep
            or any(ranked(c, row["bot"], resting, at) for row in movable(c, m, reason, at))
            or not transfer(c, execution, m, asleep, reason, at)
        ):
            return False
    CM.put_meta(c, bases.MOVED_KEY + m["key"], str(at))
    return True


def reunite(c, execution, members, targets, pid, at):
    """Bring one idle bot back to the computer that saved the session a queued turn of its must go on in: a move off a
    `starving` computer leaves such a turn waiting. It goes once that computer can start a turn, awake or asleep, with
    any disk that is not nearly full, since that turn can run nowhere else. A bot with such a turn where it is now runs
    that one first, unless that computer is under the disk floor."""
    by_runner = {m["id"]: m for m in members.values() if m["id"]}
    ready = {t["id"]: t for t in targets if t["id"] and not scale.critical_disk(t["disk"])}
    waiting = [
        (job["bot_id"], by_runner.get(job["placed"]), session_home(c, job))
        for job in c.execute(
            """SELECT j.*,a.runner_id AS placed FROM jobs j JOIN assignments a ON a.bot=j.bot_id
            JOIN bot_pools b ON b.bot=j.bot_id
            WHERE j.state='queued' AND j.held=0 AND j.attempt_id IS NOT NULL AND b.pool_id=?
            ORDER BY j.created_at,j.id""",
            (pid,),
        ).fetchall()
    ]
    at_home = {
        bot for bot, source, home in waiting if source and home == source["id"] and not CM.out_of_disk(source["disk"])
    }
    for bot, source, home in waiting:
        target = ready.get(home)
        if (
            source
            and target
            and target is not source
            and bot not in at_home
            and (not target["online"] or has_capacity(c, target, slow_disk=True))
            and transfer(c, execution, source, [target], "session", at, bot)
        ):
            return True
    return False


def queued_jobs(c, bot):
    """The bot's queued work its release policy does not hold, as Health counts it behind a silent computer."""
    return c.execute("SELECT count(*) FROM jobs WHERE bot_id=? AND state='queued' AND held=0", (bot,)).fetchone()[0]


def claimable_work(c, bot):
    """Whether the bot has queued work its state lets a computer take: a paused, planned or archived bot's waits for a
    person, wherever the bot is."""
    from .lifecycle import claim_message_sql

    return bool(
        c.execute(
            "SELECT 1 FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.bot_id=? AND j.state='queued' "
            f"AND j.held=0 AND {claim_message_sql()} LIMIT 1",
            (bot,),
        ).fetchone()
    )


def elapsed(c, key, at, gap):
    last = CM.meta_float(c, key)
    return last is None or at - last >= gap


def has_capacity(c, m, status=None, slow_disk=False):
    """Whether it has room for more work; `slow_disk` takes a busy disk too, where the other choice is worse."""
    rid = m["id"]
    return (
        not start_places.computer_hold(c, rid, row=m, status=status)
        and (slow_disk or not start_places.disk_busy(m))
        and not start_places.ready_waiting(c, rid)
        and not start_places.routine_full(c, m)
    )


def reclaimable(c, m, at, slow_disk):
    disk = m["disk"]
    rid = m["id"]
    return (
        not m["tier"]
        and disk
        and disk["free_bytes"] >= 25 * 1024**3
        and bases._pct(disk) > 30
        and elapsed(c, RECLAIM_KEY + rid, at, RECLAIM_GAP)
        and has_capacity(c, m, slow_disk=slow_disk)
    )


def clear_gone(c, execution, m, targets, at):
    """Finish a BYO computer removed from the company: nothing on it can be saved or finished any more, so its bots with
    published work waiting move first, then its idle ones, one a look, and its Pool row goes with the last. A pinned
    bot, or one whose checkout was never published, stays and keeps the row, so people see what is left."""
    moved = bool(hosted(c, m)) and any(transfer(c, execution, m, targets, why, at) for why in ("offline", "drain"))
    if hosted(c, m):
        return moved
    c.execute("DELETE FROM compute_pool_members WHERE runner_id=?", (m["id"],))
    return True


def clear_replaced(c, pid):
    """Delete the rows of paid runners no machine names any more. Their bots follow the machine's stable key, so there
    is nothing to move and no machine to delete; a row waits only for work still recorded on its old runner."""
    rows = c.execute(
        """SELECT x.runner_id FROM compute_pool_members x WHERE x.pool_id=? AND x.tier=1
        AND NOT EXISTS (SELECT 1 FROM assignments a WHERE a.runner_id=x.runner_id)
        AND NOT EXISTS (SELECT 1 FROM burst_guests g WHERE g.runner_id=x.runner_id OR g.base_runner=x.runner_id)
        AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.runner_id=x.runner_id AND a.state IN ('leased','running'))""",
        (pid,),
    ).fetchall()
    done = [(rid,) for (rid,) in rows if hubdb_pools.gone(c, rid)]
    c.executemany("DELETE FROM compute_pool_members WHERE runner_id=?", done)
    return bool(done)


def relink(c, execution, m, targets, at, release=False):
    """Settle the bots a paid machine still counts as its own though none of their work is there: one placed elsewhere
    belongs to that computer, and one with no computer goes to another. `release` lets go of one nothing can take, for
    a machine that will never be made. An archived bot is let go wherever it was: it has no more work for a computer. A
    bot in no Pool (`homes_for`) is bound to its rented machine once that is up. Whether anything changed: a bot
    every home refuses stays as it was, and holds up nothing else its Pool has to do."""
    changed = False
    for bot in CM.members(c, m["key"]):
        at_home = c.execute(
            """SELECT a.runner_id,a.generation,(SELECT m.bot FROM cloud_machines m WHERE m.runner_id=a.runner_id) AS key
            FROM assignments a WHERE a.bot=?""",
            (bot,),
        ).fetchone()
        # Still on the computer of a machine deleted since, it is placed nowhere: it waits for this one or moves on.
        if at_home and not hubdb_pools.gone(c, at_home["runner_id"]):
            back = c.execute("SELECT 1 FROM burst_guests WHERE bot=? AND base_runner IS ?", (bot, m["id"])).fetchone()
            if at_home["runner_id"] == m["id"] or back or CM.burst_key(at_home["key"] or ""):
                continue
            CM.placed(c, bot, at_home["runner_id"], H.TICO_ACTOR)
            changed = True
            continue
        if archived(c, bot):
            let_go(c, bot)
            changed = True
            continue
        pooled = c.execute("SELECT 1 FROM bot_pools WHERE bot=?", (bot,)).fetchone()
        homes = homes_for(c, bot, targets, at)
        if not homes and not release:
            continue
        if homes:
            placed = False
            for home in homes:
                if home["id"] and pooled:
                    asked = SimpleNamespace(
                        runner_id=home["id"], expected_generation=at_home["generation"] if at_home else 0
                    )
                    c.execute("SAVEPOINT pool_relink")
                    try:
                        execution.assign(c, execution.auth.owner_identity(c), bot, asked, automatic=True)
                        placed = True
                    except Problem:
                        c.execute("ROLLBACK TO pool_relink")
                    finally:
                        c.execute("RELEASE pool_relink")
                    if placed:
                        break
                else:
                    reserve(c, bot, home["key"], H.TICO_ACTOR)
                    placed = True
                    break
            if not placed:
                continue
        elif pooled:
            CM.save(c, bot, mode="computer", base=None)
        else:
            let_go(c, bot)
        changed = True
    return changed


def let_go(c, bot):
    """A bot in no Pool waits for no machine any more. On `computer` it would read as a person's choice and nothing would
    ask for a machine for it again, so with no machine of its own it is as one nobody placed yet (`cloud_machines.adopt`,
    the autoscaler's `_unhoused`), and with one it goes back there: that row is what names the machine."""
    own = CM.row(c, bot)
    there = own["machine_id"] and own["state"] != "deleted"
    if there or own["deleting"] or own["create_asked_at"] is not None:
        CM.save(c, bot, placement="own", base=None)
    else:
        c.execute("DELETE FROM cloud_machines WHERE bot=?", (bot,))


def blocked(c, m):
    """What keeps a computer being emptied, in a person's words, or "": Tico deletes nothing that would be lost."""
    rid = m["id"]
    from .compute_jobs import busy

    if (
        rid
        and c.execute(
            "SELECT 1 FROM attempts WHERE runner_id=? AND state IN ('leased','running') LIMIT 1", (rid,)
        ).fetchone()
    ):
        return "A turn is still running here"
    if rid and busy(c, rid):
        return "A command is still running here"
    if rid and bases.unsaved(c, rid):
        return "Holds a task checkout that is not saved to GitHub yet"
    here = hosted(c, m)
    if here:
        unpublished = [b for b in here if bot_readiness(m.get("doc") or {}, b).get("published") is not True]
        if unpublished:
            return f"{len(unpublished)} of its agents have work that is not on GitHub yet"
        return f"No other computer can take {len(here)} of its agents now"
    left = {r[0] for r in c.execute("SELECT bot FROM assignments WHERE runner_id=?", (rid,))} if rid else set()
    left |= set(CM.members(c, m["key"])) if m["tier"] else set()
    if left:  # `drain` waits for these too, though this Pool does not count them as its own
        return f"{len(left)} {'agent is' if len(left) == 1 else 'agents are'} still set to run here"
    if m["tier"] and m["cloud"]["create_asked_at"] is not None:
        return "Waiting to hear whether this machine was made"
    return ""


def drain(c, execution, m, targets, at, cloud, release=False):
    moved = bool(m["tier"] and cloud and relink(c, execution, m, targets, at, release))
    if hosted(c, m):
        if not transfer(c, execution, m, targets, "drain", at):
            return moved
        moved = True
        if hosted(c, m):
            return True
    rid = m["id"]
    from .compute_jobs import busy  # it places jobs with this module's reads

    if rid and (bases.unsaved(c, rid) or busy(c, rid)):
        return moved
    if m["tier"]:
        machine = m["cloud"]
        if not cloud or machine["deleting"] or machine["create_asked_at"] is not None or CM.members(c, m["key"]):
            return moved
        if (
            rid
            and c.execute(
                """SELECT 1 FROM assignments WHERE runner_id=? UNION ALL
            SELECT 1 FROM attempts WHERE runner_id=? AND state IN ('leased','running')""",
                (rid, rid),
            ).fetchone()
        ):
            return moved
        if machine["machine_id"] and machine["state"] != "deleted":
            CM.intend_delete(c, machine, "base_removed")
            return True
        bases.forget(c, m["key"])
    c.execute("DELETE FROM compute_pool_members WHERE runner_id=? AND pool_id=?", (rid, m["pool_id"]))
    return True


def ease(c, execution, m, others, at, guided):
    """Move one bot off a computer that has no room for it or its work, or that costs more than another would."""
    reason, long = starving(c, m, at)
    # Work that waits goes before an idle bot, which is moved only for room.
    if reason and relieve(c, execution, m, others, reason, long, at):
        return True
    if CM.low_disk(m["disk"]):
        roomy = [t for t in others if CM.roomy(t["disk"]) or not t["id"]]
        if roomy and bases.move_due(c, m["key"], m["disk"], at) and transfer(c, execution, m, roomy, "low_disk", at):
            CM.put_meta(c, bases.MOVED_KEY + m["key"], str(at))
            return True
        return False
    if m["online"] and rescue(c, execution, m, others, at):
        return True
    if steady(m, at) or guided:
        return False
    # An agent left on a sleeping rented machine would wake it, which costs more than a slow disk.
    byo = [t for t in others if reclaimable(c, t, at, not m["online"])]
    return bool(byo) and transfer(c, execution, m, byo, "reclaim", at)


def balance(c, execution, at, looks, cloud, drain_only=False):
    """One look over every Pool: whether anything changed. The manager runs it on a read snapshot first
    (`Store.write_if_due`), so it writes only what differs, and touches nothing in memory before its first write."""
    any_changed = False
    # While Decide answers for a Pool's guidance it weighs load and cost too (backend/pool_keeper.py): no reclaim or
    # gentle move here then undoes what people asked for.
    for pool in c.execute("SELECT * FROM compute_pools ORDER BY id").fetchall():
        changed = False
        pid = pool["id"]
        changed |= clear_replaced(c, pid)
        guided = pool["guidance"] and not elapsed(c, GUIDING_KEY + pid, at, GUIDING_FOR)
        everyone = fleet(c, pid, at)
        # A computer that is gone has no room to count and must not hold the others' scaling and moves.
        members = {k: m for k, m in everyone.items() if not m["gone"]}
        if not drain_only and scale.pool_scale(c, execution, pool, members, at, looks, cloud):
            any_changed = True
            everyone = fleet(c, pid, at)
            members = {k: m for k, m in everyone.items() if not m["gone"]}
        targets = [m for m in members.values() if (cloud or not m["tier"]) and available(c, m)]
        for key, m in everyone.items():
            others = [t for t in targets if t["key"] != key]
            if not m["online"] or m["draining"]:
                well(c, m)
            if m["gone"]:
                changed |= clear_gone(c, execution, m, others, at)
            elif m["draining"]:
                changed |= drain(c, execution, m, others, at, cloud, release=pool["tico_machines_mode"] == "off")
            elif drain_only or not m["id"] or m["revoked_at"]:
                continue
            elif not m["online"] and (not m["tier"] or hybrid_cloud.stranded(c)):
                seen = CM.epoch(m["last_seen_at"])
                if seen and at - seen >= OFFLINE_EVICT_DELAY:
                    changed |= transfer(c, execution, m, others, "offline", at)
            else:
                changed |= ease(c, execution, m, others, at, guided)
        if not drain_only and not changed:
            changed |= reunite(c, execution, members, targets, pid, at)
        if not drain_only and "gentle" in looks and not changed and not guided:
            changed |= gentle(c, execution, members, targets, pid, at)
        any_changed |= changed
    return any_changed


def gentle(c, execution, members, targets, pid, at):
    from .cloud_machines_pressure import scoped

    change = CM._stored_json(c, scoped(CM.BASES_CHANGE_KEY, pid))
    if isinstance(change, dict) and isinstance(change.get("at"), (float, int)) and at - change["at"] < bases.GENTLE_GAP:
        return False
    for even in (True, False):
        # One still being made has nothing on it to weigh: placement fills it once it is up.
        keys = [m["key"] for m in targets if m["id"] and steady(m, at) == even]
        if len(keys) < 2:
            continue
        moves = bases.spread(
            c,
            at,
            keys,
            {k: members[k]["disk"] for k in keys},
            lambda k: [r["bot"] for r in movable(c, members[k], "gentle", at)],
            lambda k: sum(bases.turn_minutes(c, hosted(c, members[k]), at).values()),
            pid,
            even and any(members[k]["tier"] for k in keys),
        )
        for bot, source, target, _ in moves:
            if (not even or has_capacity(c, members[target])) and transfer(
                c, execution, members[source], [members[target]], "gentle", at, bot
            ):
                CM.put_meta(c, bases.GENTLE_KEY + source, str(at))
                return True
    return False
