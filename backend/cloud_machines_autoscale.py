"""Auto-Base scaling: how many shared Bases a company on `auto` (cloud_machines.bases_policy, the default) runs, read
from its Bases' disks and the pool pressure ledger (cloud_machines_pressure). The manager looks at most every UP_LOOK
for a Base to add and every DOWN_LOOK for one to remove (cloud_machines_bases.balance), and a look that changes nothing
writes nothing.

- Add (`up`), one at a time, below `cloud_machines.max_bases` (a Pool: `room_for_base`), with none still being made,
  UP_COOLDOWN after the last change, and the company open and under its turn stop, when any of:
  - disk: no made Base has room to spare (`roomy`) and one has been nearly full (`low_disk`) for LOW_DISK_FOR
    unbroken, so the room move (`rebalance`) has nowhere to send a bot;
  - disk_critical: no made Base has room to spare (`roomy`) and at least one has been critically low (`critical_disk`:
    under CRITICAL_PCT percent or CRITICAL_BYTES free) for CRITICAL_DISK_FOR unbroken (2 h instead of 6 h). Requiring
    no roomy sibling prevents a single Base with an uncleaned disk from runaway-scaling when other Bases already have
    plenty of room for `rebalance`;
  - load: turns waited on a full computer (`sat`) SAT_LEAST of the last SAT_HOURS hours' minutes, whether or not
    overflow machines cover for them;
  - job: in a Pool (`pool_scale`), a compute job has waited for room that only a new machine would have
    (`compute_jobs.wants_machine`), whatever the last change but another of FOR_WORK;
  - work: in a Pool, a bot has work that could start and no computer of the Pool can take it, on the same terms.
  A disk's wait goes on through a missing reading, ends at one with room, and adds a Base only at a fresh low one.
  In a Pool the new Base is a slot (`cloud_machine_pools`), and the slot is what has it made (`cloud_machines.facts`),
  so it needs no bot that can move at that moment: queued work moves once it is up. One bot that can move goes at once,
  from the fullest computer (disk, disk_critical) or the busiest (load).
- Remove (`down`), down to the policy's floor, nothing being made or emptied, DOWN_AFTER_ADD after an add and
  DOWN_COOLDOWN after any change, when each of the last QUIET_DAYS days (with that much ledger kept) had no waiting turn
  and at most QUIET_OVF overflow VM-minutes, and what the Base's bots bring fits on the computers left (`fits_on`).
  A Pool with a floor of 0 gives up its last Base once no bot lives there. `drain` empties and deletes the Base.
  Without Pools that is the highest Base. A Pool gives up the one that costs its work least (`_least_missed`).
- Consolidate (`_asleep_for_good`), in a Pool, on the same cooldowns and one Base at a time but with no wait for quiet
  days: a Base that sleeps with nothing to do, is empty or nearly out of disk, and whose every bot can move now to a
  running computer with room. Such a Base takes no new work, so it only fills a slot and keeps the Pool on Health.
- Take back (`create_failed`), at once and whatever the cooldowns: a Base HQ will not make
  (`cloud_machines.base_open`). In a Pool that is the very slot that failed, wherever it is among them, and the job it
  was added for may ask again later; a slot the floor or a fixed count asks for stays, and is tried again at the pace
  HQ's refusals set. A create whose answer never came is no failure: its slot stays until HQ's list says.
- Off, in a Pool: no Base, whatever the cooldowns (`pool_scheduler.fleet` marks every one to be emptied).

The two never meet: adding needs every computer under 25% free (with one low for 6 h or critical for 2 h) or hours of
waiting turns, while removing waits DOWN_AFTER_ADD after any add and needs 45% free on average and three quiet days.
Without Pools, a Base still being emptied when an add is due comes back: its bots stay.
"""

import json
from typing import Any

UP_LOOK = 600  # seconds between two looks for a Base to add
DOWN_LOOK = 3600  # seconds between two looks for a Base to remove
UP_COOLDOWN = 6 * 3600  # no add this soon after any change of the count
DOWN_AFTER_ADD = DOWN_COOLDOWN = 24 * 3600  # no removal this soon after an add, or after any other change
LOW_DISK_KEY = "cloud-machine-bases-low-disk"  # {Base key: when it was first seen nearly full, unbroken since}
LOW_DISK_FOR = 6 * 3600
CRITICAL_PCT = 8  # under this much free (percent), or under CRITICAL_BYTES, is critically low (`critical_disk`)
CRITICAL_BYTES = 8 * 1024**3  # 8 GiB free
CRITICAL_DISK_FOR = 2 * 3600  # 2 hours unbroken before adding a Base when no sibling Base is roomy
CRITICAL_SINCE_KEY = "cloud-machine-critical-disk-since"  # {Base key: when first seen critically low, unbroken since}
SAT_HOURS, SAT_LEAST = 3, 108  # 60% of three hours' minutes saturated
QUIET_DAYS, QUIET_OVF = 3, 60  # days with no saturated minute and at most an overflow VM-hour each
FIT_USED = 0.55  # the Bases left after a removal average at least 45% free
FIT_PEAK = 0.6  # and their turn places would have held the week's busiest hour at 60%
SLOT_JOB_KEY = "cloud-machine-slot-job:"  # + Base key: the compute job that Base was added for (`pool_scale`)
# Changes made for one job or bot that could not start at all. The next such add skips the wait after any other change,
# but not after one of these: a machine HQ will not make is not asked for again at every look.
FOR_WORK = ("job", "work", "create_failed")


def _CM() -> Any:
    from . import cloud_machines

    return cloud_machines


def _within(buckets: Any, at: Any, hours: int, field: str):
    hour = int(at // 3600)
    return sum(b[field] for b in buckets if hour - hours < b["h"] <= hour)


def low_disk_since(c: Any):
    """{Base key: epoch seconds it has been nearly full since}, as last recorded."""
    value = _CM()._stored_json(c, LOW_DISK_KEY)
    if not isinstance(value, dict):
        return {}
    return {k: float(v) for k, v in value.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def tracked(was: Any, disks: Any, test: Any, at: Any):
    """{key: since when its disk has met `test`}, from what was recorded (`was`) and the readings now ({key: disk, or
    None for no reading}). Only a reading with room ends a wait: a computer that reports nothing for a while keeps it."""
    now = {k: was[k] if disk is None else was.get(k, float(at)) for k, disk in disks.items() if k in was or disk}
    return {k: since for k, since in now.items() if disks[k] is None or test(disks[k])}


def low_disk_now(c: Any, at: Any):
    """What `low_disk_since` should say at `at`: each made Base nearly full, since when it was first seen so."""
    CM = _CM()
    keys = _made(c, CM.base_keys(CM.bases(c)))
    return tracked(low_disk_since(c), CM.base_disks(c, keys, at), CM.low_disk, at)


def critical_disk(disk: Any) -> bool:
    """Whether a disk reading ({free_bytes, total_bytes}) is under CRITICAL_PCT percent or CRITICAL_BYTES free."""
    if not disk or not disk.get("total_bytes"):
        return False
    free, total = disk["free_bytes"], disk["total_bytes"]
    return free * 100 < CRITICAL_PCT * total or free < CRITICAL_BYTES


def critical_disk_since(c: Any):
    """{Base key: epoch seconds it has been critically low on disk since}, as last recorded."""
    value = _CM()._stored_json(c, CRITICAL_SINCE_KEY)
    if not isinstance(value, dict):
        return {}
    return {k: float(v) for k, v in value.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def critical_disk_now(c: Any, at: Any):
    """What `critical_disk_since` should say at `at`: each made Base critically low, since when it was first seen so."""
    CM = _CM()
    keys = _made(c, CM.base_keys(CM.bases(c)))
    return tracked(critical_disk_since(c), CM.base_disks(c, keys, at), critical_disk, at)


def _made(c: Any, keys: Any):
    CM = _CM()
    return [k for k in keys if (r := CM.row(c, k)) and r["runner_id"] and not r["deleting"]]


def _unmade(c: Any, keys: Any):
    CM = _CM()
    return any((r := CM.row(c, k)) is None or not r["runner_id"] and not r["deleting"] for k in keys)


def _closed(c: Any):
    CM = _CM()
    from . import org_turns

    return bool(
        CM.cloud_access.locked(c)
        or CM.cloud_access.frozen(c)
        or CM.hybrid_cloud.paused(c)
        or org_turns.admission(c)["at_stop"]
    )


def _slots(c: Any, runner_id: Any):
    from .start_places import routine_limit

    runner = c.execute("SELECT capacity,turns_at_once FROM runners_with_state WHERE id=?", (runner_id,)).fetchone()
    return routine_limit(runner) if runner else 0


def up_reason(c: Any, at: Any, since: Any = None, critical_since: Any = None):
    """`disk`, `disk_critical` or `load` when a Base is due to be added for that reason, else None (the triggers only;
    `plan` checks the rest). `since` is `low_disk_since` and `critical_since` is `critical_disk_since` as of now."""
    from . import cloud_machines_pressure as pressure

    CM = _CM()
    disks = CM.base_disks(c, _made(c, CM.base_keys(CM.bases(c))), at)
    since = low_disk_since(c) if since is None else since
    critical_since = critical_disk_since(c) if critical_since is None else critical_since
    return triggers(disks, since, critical_since, pressure.ledger(c, at), at)


def triggers(disks, since, critical_since, buckets, at, fresh=None):
    """`disks`: the last reading of each computer that takes work, or None. Only one of `fresh` (all, by default) can
    make a Base due, however long it was low before: an old reading says nothing of its disk now."""
    CM = _CM()
    read = {k: disk for k, disk in disks.items() if disk}
    now = read if fresh is None else {k: disk for k, disk in read.items() if k in fresh}
    if read and not any(CM.roomy(disk) for disk in read.values()):
        if any(CM.low_disk(disk) and k in since and at - since[k] >= LOW_DISK_FOR for k, disk in now.items()):
            return "disk"
        if any(
            critical_disk(disk) and k in critical_since and at - critical_since[k] >= CRITICAL_DISK_FOR
            for k, disk in now.items()
        ):
            return "disk_critical"
    if _within(buckets, at, SAT_HOURS, "sat") >= SAT_LEAST:
        return "load"
    return None


def quiet(c: Any, at: Any, pid="default"):
    """Whether each of the last QUIET_DAYS days had no waiting turn and at most QUIET_OVF overflow VM-minutes, with the
    ledger kept for all of them (`pressure.since`: a fresh ledger is not a quiet one, an empty old one is)."""
    from . import cloud_machines_pressure as pressure

    hour = int(at // 3600)
    began = pressure.since(c, pid)
    if began is None or began > hour - 24 * QUIET_DAYS:
        return False
    buckets = pressure.ledger(c, at, pid)
    for day in range(QUIET_DAYS):
        found = [b for b in buckets if hour - 24 * (day + 1) < b["h"] <= hour - 24 * day]
        if sum(b["sat"] for b in found) or sum(b["ovf"] for b in found) > QUIET_OVF:
            return False
    return True


def fits(c: Any, at: Any, keys: Any):
    """Whether the work on Bases `keys` fits on all but the last (`fits_on`)."""
    from .cloud_machines_bases import moving_bytes
    from .store import readiness_document

    CM = _CM()
    rows = [CM.row(c, k) for k in keys]
    if not all(r and r["runner_id"] for r in rows):
        return False
    disks = CM.base_disks(c, keys, at)
    runners = [r["runner_id"] for r in rows]
    said = c.execute("SELECT readiness FROM runners_with_state WHERE id=?", (runners[-1],)).fetchone()
    moving = moving_bytes(readiness_document(said["readiness"]) if said else {}, CM.members(c, keys[-1]))
    return fits_on(c, at, keys, disks, runners, "default", moving)


def fits_on(c, at, keys, disks, runners, pid, moving=None):
    """Whether what is on the last of `keys` fits on the others: their used disk with the `moving` bytes its bots bring
    within FIT_USED of their disks, and the busiest hour of the last QUIET_DAYS within FIT_PEAK of their places for
    routine work (start_places.routine_limit). Its system, images and caches stay behind with its disk. When its
    computer measured nothing, `moving` is all of its used disk: the most it could be."""
    rest, last = [disks.get(k) for k in keys[:-1]], disks.get(keys[-1])
    if not rest or not all(rest) or moving is None and not last:
        return False
    if moving is None:
        moving = last["total_bytes"] - last["free_bytes"]
    if sum(d["total_bytes"] - d["free_bytes"] for d in rest) + moving > sum(d["total_bytes"] for d in rest) * FIT_USED:
        return False
    return holds_peak(c, at, runners[:-1], pid)


def holds_peak(c, at, runners, pid):
    """Whether these computers' places would have held the busiest hour of the last QUIET_DAYS (FIT_PEAK)."""
    from . import cloud_machines_pressure as pressure

    hour = int(at // 3600)
    peak = max((b["peak"] for b in pressure.ledger(c, at, pid) if b["h"] > hour - 24 * QUIET_DAYS), default=0)
    return peak <= FIT_PEAK * sum(_slots(c, rid) for rid in runners)


def create_failed(c: Any, policy: Any, count: int, change: Any):
    """Whether the highest Base is one Tico added that HQ will not make (`base_open`: it refused the create, it never
    enrolled, or the company is out of credit). Its bot waits on a machine that is not coming, and every look after
    sees a Base being made, so nothing scales again: it is taken back at once, whatever the cooldowns, and `drain`
    sends its bot back and deletes its row. A person's Base stays, with its problem on Health."""
    CM = _CM()
    top = CM.row(c, CM.base_keys(count)[-1]) if count > max(1, policy["min"]) else None
    return bool(
        top
        and not top["runner_id"]
        and top["create_asked_at"] is None
        and not CM.base_open(top)
        and change
        and change["by"] == CM.H.TICO_ACTOR
        and change["from"] < change["to"] == count
    )


def plan(c: Any, at: Any, up: bool = True, down: bool = True, since: Any = None, critical_since: Any = None):
    """(count, reason) when the count is due to change now, else None; read only."""
    from .cloud_machines_bases import extra, making, movable

    CM = _CM()
    policy = CM.bases_policy(c)
    if policy["mode"] != "auto":
        return None
    count = CM.bases(c)
    keys = CM.base_keys(count)
    change = CM.bases_change(c)
    after = at - change["at"] if change else float("inf")
    # Only the Base just past the count may be being emptied: adding it back keeps it and the bots still on it.
    gone, back = extra(c), CM.base_keys(count + 1)[-1]
    if gone and (gone != [back] or (CM.row(c, back) or {}).get("deleting")):
        return None
    if create_failed(c, policy, count, change):
        return count - 1, "create_failed"
    if up and count < CM.max_bases(c) and after >= UP_COOLDOWN and not _unmade(c, keys) and not _closed(c):
        reason = up_reason(c, at, since, critical_since)
        # A new Base is made with its first bot: with none that can move now (all mid-turn), the next look tries again
        # rather than leave an empty Base waiting to be made. For `disk_critical`, require a movable bot on a critically
        # low Base so a roomy Base is never drained while an unmovable critical Base stays untouched.
        if reason:
            sources = keys
            if reason == "disk_critical":
                disks = CM.base_disks(c, keys, at)
                sources = [k for k in keys if critical_disk(disks.get(k))]
            if (gone == [back] and CM.members(c, back)) or any(movable(c, k) for k in sources):
                return count + 1, reason
    added = change is not None and change["to"] > change["from"]
    if (
        down
        and count > max(1, policy["min"])
        and after >= DOWN_COOLDOWN
        and not (added and after < DOWN_AFTER_ADD)
        and not making(c, keys)
        and quiet(c, at)
        and fits(c, at, keys)
    ):
        return count - 1, "quiet"
    return None


def wanted(c: Any, at: Any, up: bool = True, down: bool = True):
    """Whether `scale` has anything to write: the record of nearly full or critically low Bases moved (on an `up` look),
    or a change is due. Read only."""
    since = low_disk_now(c, at) if up else None
    critical_since = critical_disk_now(c, at) if up else None
    if up and (since != low_disk_since(c) or critical_since != critical_disk_since(c)):
        return True
    return plan(c, at, up, down, since, critical_since) is not None


def scale(c: Any, execution: Any, at: Any, up: bool = True, down: bool = True):
    """Keep the record of nearly full and critically low Bases (on an `up` look) and change the count when `plan` says
    so. A new Base is given one movable bot at once, from the fullest Base for disk or the busiest for load, so its
    machine is made now (`cloud_machines_bases.move`). Whether the count changed."""
    from . import cloud_machines_bases as B

    CM = _CM()
    since = None
    critical_since = None
    if up:
        since = low_disk_now(c, at)
        if since != low_disk_since(c):
            CM.put_meta(c, LOW_DISK_KEY, json.dumps(since, separators=(",", ":")))
        critical_since = critical_disk_now(c, at)
        if critical_since != critical_disk_since(c):
            CM.put_meta(c, CRITICAL_SINCE_KEY, json.dumps(critical_since, separators=(",", ":")))
    found = plan(c, at, up, down, since, critical_since)
    if not found:
        return False
    count, reason = found
    was = CM.base_keys(CM.bases(c))
    CM.auto_set_bases(c, count, reason, at)
    if count < len(was):
        return True
    new = CM.base_keys(count)[-1]
    disks = CM.base_disks(c, was, at)

    def fullest(key):
        disk = disks.get(key)
        return disk["free_bytes"] / disk["total_bytes"] if disk else float("inf")

    if CM.members(c, new):  # a Base still being emptied, kept again with its bots
        return True
    sources = [k for k in was if critical_disk(disks.get(k))] if reason == "disk_critical" else was
    for source in sorted(
        sources, key=fullest if reason in ("disk", "disk_critical") else lambda k: -B.base_load(c, k, at)
    ):
        bots = B.movable(c, source)
        if reason == "load":  # the busiest bot takes the most load with it
            minutes = B.turn_minutes(c, bots, at)
            bots.sort(key=lambda bot: -minutes.get(bot, 0))
        for bot in bots:
            if B.move(c, execution, bot, new, "base_added"):
                B.settle(c, bot, at)
                return True
    return True


def room_for_base(c, pool):
    """Whether one more machine of `pool`'s size fits the company: under BASES_MOST shared Bases, counting each slot
    still to be made, and under the CPU ceilings (`cloud_machines.cpu_over`) with every unmade slot and one overflow
    machine set aside. Before HQ has listed a CPU cap, one shared Base in all."""
    CM = _CM()
    rows = c.execute(f"""SELECT m.bot,m.size,m.state,m.create_asked_at,m.start_asked_at,p.bot AS slot
        FROM cloud_machines m LEFT JOIN cloud_machine_pools p ON p.bot=m.bot
        WHERE {CM.BASE_ROW} AND (m.runner_id IS NOT NULL OR m.state NOT IN ('none','deleted')
        OR p.bot IS NOT NULL)""").fetchall()
    if len(rows) >= CM.BASES_MOST:
        return False
    if type(CM.listed_caps(c).get("max_cpu")) is not int:
        return not rows
    at = CM.now()
    provider = CM.cluster.wanted(c, CM.SHARED)[0]
    size = pool["tico_machines_size"] if provider == CM.cluster.BOAT else CM.cluster.size_for(c, provider)
    promised = {}
    for row in rows:
        if row["state"] in ("none", "deleted") and row["create_asked_at"] is None:
            asked = row["size"] if provider == CM.cluster.BOAT else size
            promised[provider] = promised.get(provider, 0) + CM.size_cpu(c, provider, asked, CM.BASE_CPU)
    overflow = max(0, CM.size_cpu(c, CM.cluster.BOAT, CM.BURST_SIZE, CM.BASE_CPU) - CM.burst_cpu(c, at))
    promised[CM.cluster.BOAT] = promised.get(CM.cluster.BOAT, 0) + overflow
    return not CM.cpu_over(c, None, provider, size, at, promised=promised)


def slot_failed(machine):
    """Whether a Pool's slot has no machine and is not getting one: HQ refused it, or it never enrolled. One whose
    create was asked and not answered may exist, so it has not failed yet."""
    return bool(
        machine
        and not machine["runner_id"]
        and machine["create_asked_at"] is None
        and not machine["deleting"]
        and not _CM().base_open(machine)
    )


def _unhoused(c, pid, members, at):
    """The Pool's bots with work that could start now and no computer that can take it: none of the Pool's computers is
    up or can be woken, and the bot has none, or one silent too long to wait for. A Tico Cloud company's default Pool
    answers for its bots in no Pool too: they go on its Bases, and with none rented (`cloud_machines.unrented`) nothing
    else would ask for one. The company's own computers in the Pool never take those, so only a Base is room for them.
    """
    from . import agents, pool_scheduler as scheduler
    from .execution_claims import queued_jobs_sql

    CM = _CM()
    room = [m for m in members.values() if scheduler.available(c, m)]
    if any(m["tier"] for m in room):
        return []
    out = []
    for row in c.execute(
        """SELECT b.id AS bot,a.runner_id,s.last_seen_at FROM bots b LEFT JOIN bot_pools p ON p.bot=b.id
        LEFT JOIN assignments a ON a.bot=b.id LEFT JOIN runner_states s ON s.runner_id=a.runner_id
        LEFT JOIN cloud_machines m ON m.bot=b.id
        WHERE b.state='active' AND (? AND p.pool_id=? OR ? AND p.bot IS NULL AND a.bot IS NULL
            AND coalesce(m.mode,'cloud')='cloud' AND coalesce(m.placement,'shared')='shared')
        AND EXISTS (SELECT 1 FROM jobs j WHERE j.bot_id=b.id AND j.state='queued' AND j.held=0)
        ORDER BY b.id""",
        (not room, pid, pid == "default" and CM.hybrid_cloud.hosted(c)),
    ).fetchall():
        if not row["runner_id"] and agents.external_harness(c, row["bot"]):
            continue
        seen = CM.epoch(row["last_seen_at"])
        if row["runner_id"] and (seen is None or at - seen < scheduler.OFFLINE_EVICT_DELAY):
            continue
        if any(
            j["free"] and j["in_scope"] and j["lane_head"] and j["quarantine_free"]
            for j in c.execute(queued_jobs_sql(), (row["bot"],))
        ):
            out.append(row)
    return out


def _asleep_for_good(c, m, bots, siblings, at):
    """Whether paid machine `m` sleeps, has nothing to do, and is of no more use to its Pool than `siblings`, the
    computers running now: it is empty and they hold the Pool's busiest hour without it, or it is nearly out of disk
    and each of its `bots` can move to one with room. Its own disk says nothing of theirs, so only what the bots bring
    counts; one not measured is weighed at each move, which `ranked` keeps off a disk that is low by then. A bot that
    cannot move yet would leave the machine half emptied, so it stays until all can."""
    from . import cloud_machines_bases as bases, compute_jobs, pool_scheduler as scheduler

    CM = _CM()
    rid, machine = m["id"], m["cloud"]
    if machine["state"] != "stopped" or machine["start_asked_at"] is not None or m["online"]:
        return False
    if (
        c.execute("SELECT 1 FROM attempts WHERE runner_id=? AND state IN ('leased','running')", (rid,)).fetchone()
        or compute_jobs.busy(c, rid)
        or compute_jobs.woken_for(c, m["key"])
        or any(scheduler.claimable_work(c, bot) for bot in bots)
    ):
        return False
    if not bots:
        return CM.low_disk(m["disk"]) or holds_peak(c, at, [s["id"] for s in siblings], m["pool_id"])
    roomy = [s for s in siblings if CM.roomy(s["disk"])]
    if not roomy or not CM.low_disk(m["disk"]):
        return False
    total = sum(s["disk"]["total_bytes"] for s in roomy)
    left = sum(s["disk"]["free_bytes"] for s in roomy) - (bases.moving_bytes(m["doc"], bots) or 0)
    if left * 100 < CM.ROOMY_PCT * total:
        return False
    ready = {row["bot"] for row in scheduler.movable(c, m, "drain", at)}
    return all(
        (bot in ready or not scheduler.assigned(c, bot)) and scheduler.homes_for(c, bot, roomy, at) for bot in bots
    )


def _least_missed(c, pid, members, homes, paid, floor, disks, at):
    """(key, reason) of the paid machine its Pool can give up now, or None. Base 1 goes only as the last one: a person's
    sign-in runs there, and would have it made again."""
    from . import cloud_machines_bases as bases, pool_scheduler as scheduler

    keys = [k for k in paid if k != _CM().SHARED] or paid
    bots = {k: scheduler.residents(c, members[k]) for k in keys}
    running = [m for m in homes if m["online"]]
    if sum(bool(m["tier"]) for m in running) >= max(1, floor):
        # The fullest first: it is the one on Health.
        for key in sorted(keys, key=lambda k: bases._pct(disks[k]) if disks[k] else float("inf")):
            if _asleep_for_good(c, members[key], bots[key], [m for m in running if m["key"] != key], at):
                return key, "consolidated"
    if not quiet(c, at, pid):
        return None
    own = [m["key"] for m in homes if not m["tier"]]
    for key in sorted(
        reversed(keys), key=lambda k: (bool(bots[k]), members[k]["cloud"]["state"] != "stopped", len(bots[k]))
    ):
        rest = own + [k for k in paid if k != key]
        moving = bases.moving_bytes(members[key]["doc"], bots[key])
        if not bots[key] or (
            fits_on(c, at, [*rest, key], disks, [members[k]["id"] for k in [*rest, key]], pid, moving)
            and all(scheduler.homes_for(c, bot, [members[k] for k in rest], at) for bot in bots[key])
        ):
            return key, "quiet"
    return None


def pool_scale(c, execution, pool, members, at, looks, cloud):
    """One look at how many paid machines `pool` runs. Every slot is counted once, made or not: one being made is room
    on its way, so nothing more is bought for the same need, and one that failed holds up no other."""
    from . import (
        compute_jobs,
        pool_scheduler as scheduler,
        cloud_machines_pressure as pressure,
        hubdb_pools,
    )

    CM = _CM()
    pid = pool["id"]
    mode = pool["tico_machines_mode"]
    paid = sorted((k for k, m in members.items() if m["tier"] and not m["draining"]), key=lambda k: (len(k), k))
    count = len(paid)
    floor = pool["tico_machines_min"]
    target = max(pool["tico_machines_count"], floor if mode == "auto" else 0)
    disks = {k: m["disk"] for k, m in members.items() if m["id"] and not m["draining"] and not m["revoked_at"]}
    fresh = {k for k in disks if disks[k] and members[k]["online"]}
    changed = False

    def track(key, test):
        nonlocal changed
        key = pressure.scoped(key, pid)
        old = CM._stored_json(c, key)
        old = {k: v for k, v in old.items() if type(v) in (int, float)} if isinstance(old, dict) else {}
        now = tracked(old, {k: disk if k in fresh else None for k, disk in disks.items()}, test, at)
        if old != now:
            changed = True
            if execution:
                CM._put(c, key, now)
        return now

    def counted(was, now, reason):
        hubdb_pools.update(c, pid, {"tico_machines_count": now})
        detail = {"from": was, "to": now, "reason": reason, "by": CM.H.TICO_ACTOR}
        CM._put(c, pressure.scoped(CM.BASES_CHANGE_KEY, pid), {"at": at, **detail})
        CM.H.event(c, CM.H.TICO_ACTOR, "cloud_machine.bases_changed", CM.SHARED if pid == "default" else pid, detail)
        if pid == "default":
            CM._put(c, CM.BASES_KEY, now)

    if mode == "off":
        if not pool["tico_machines_count"]:
            return False
        if execution:
            counted(pool["tico_machines_count"], 0, "off")
        return True
    if "up" in looks:
        low = track(LOW_DISK_KEY, CM.low_disk)
        critical = track(CRITICAL_SINCE_KEY, critical_disk)
    if not cloud:
        return changed
    homes = [m for m in members.values() if scheduler.available(c, m)]
    failed = [k for k in paid if not members[k]["id"] and slot_failed(members[k]["cloud"])]
    for key in failed:
        job = CM._stored_json(c, SLOT_JOB_KEY + key)
        if job is not None:
            changed = True
            if execution:
                compute_jobs.added(c, job, False)
                c.execute("DELETE FROM registry_metadata WHERE key=?", (SLOT_JOB_KEY + key,))
        if mode == "auto" and count > floor:
            drained = scheduler.drain(c, execution, members[key], homes, at, True, release=True)
            if (
                drained
                and execution
                and not c.execute("SELECT 1 FROM cloud_machine_pools WHERE bot=?", (key,)).fetchone()
            ):
                counted(count, count - 1, "create_failed")
            if drained or changed:
                return True
            continue
        # The slot stays, for the floor or the fixed count it fills. Its bots go on where they still can.
        changed |= scheduler.relink(c, execution, members[key], homes, at)
    if changed and failed:
        return True
    change = CM._stored_json(c, pressure.scoped(CM.BASES_CHANGE_KEY, pid)) or {}
    if not isinstance(change, dict) or not all(type(change.get(k)) in (int, float) for k in ("at", "from", "to")):
        change = {}
    after = at - change.get("at", float("-inf"))
    coming = [k for k in paid if not members[k]["id"] and k not in failed]
    reason = job = going = None
    unhoused = []
    if mode == "auto" and count == target:
        # A floor's slot HQ will not make is tried again by itself: another beside it would only fail the same way.
        if "up" in looks and not coming and not failed:
            if after >= UP_COOLDOWN:
                reason = triggers(disks, low, critical, pressure.ledger(c, at, pid), at, fresh)
            # Work that cannot start does not wait out another change's cooldown, only that of the last machine added
            # for such work.
            if not reason and (after >= UP_COOLDOWN or change.get("reason") not in FOR_WORK):
                if job := compute_jobs.wants_machine(c, pool):
                    reason = "job"
                elif unhoused := _unhoused(c, pid, members, at):
                    reason = "work"
            if reason:
                target += 1
        added = change.get("to", 0) > change.get("from", 0)
        if (
            "down" in looks
            and target == count > floor
            and len(paid) == sum(bool(m["tier"]) for m in members.values())
            and not any(
                not members[k]["id"] or members[k]["revoked_at"] or members[k]["cloud"]["deleting"] for k in paid
            )
            and after >= (DOWN_AFTER_ADD if added else DOWN_COOLDOWN)
            and (found := _least_missed(c, pid, members, homes, paid, floor, disks, at))
        ):
            going, reason = found
            target = count - 1
    if target == count or (target > count and (_closed(c) or not room_for_base(c, pool))):
        return changed
    if target < count:
        # For a lower count a person chose, a slot with no computer yet costs nothing to give up, so it goes before the
        # highest one with bots.
        key = going or next((k for k in reversed(paid) if not members[k]["id"]), paid[-1])
        if not members[key]["id"]:
            others = [m for m in homes if m["key"] != key]
            return scheduler.drain(c, execution, members[key], others, at, True, release=True) or changed
        if execution:
            c.execute("UPDATE compute_pool_members SET draining=1 WHERE runner_id=?", (members[key]["id"],))
    else:
        # Numbered slots above the legacy range never collide with Default's contiguous Base keys.
        candidates = CM.base_keys(CM.BASES_MOST * 2)
        choices = candidates[: CM.BASES_MOST] if pid == "default" else candidates[CM.BASES_MOST :]
        key = next(
            (
                k
                for k in choices
                if not c.execute(
                    """SELECT 1 FROM cloud_machine_pools WHERE bot=? UNION ALL SELECT 1 FROM cloud_machines
                    WHERE bot=? AND (runner_id IS NOT NULL OR state NOT IN ('none','deleted')
                    OR create_asked_at IS NOT NULL)""",
                    (k, k),
                ).fetchone()
            ),
            None,
        )
        if key is None:
            return changed
        if execution:
            CM.ensure_shared(c, key)
            CM.save(
                c,
                key,
                state="none",
                size=pool["tico_machines_size"],
                always_on=pool["always_on"],
                pause_minutes=pool["pause_minutes"],
                grow_storage=pool["grow_storage"],
                # A key used before starts clean: an earlier machine's refusals are not this one's.
                problem="",
                problem_at=None,
                failures=0,
                next_try_at=None,
                enroll_fails=0,
                wake_key=None,
                woke_at=None,
            )
            c.execute("INSERT INTO cloud_machine_pools VALUES(?,?)", (key, pid))
            c.execute("DELETE FROM registry_metadata WHERE key=?", (SLOT_JOB_KEY + key,))
            if job:
                compute_jobs.added(c, job)
                CM._put(c, SLOT_JOB_KEY + key, job)
            for row in unhoused:
                if not row["runner_id"]:
                    scheduler.reserve(c, row["bot"], key, CM.H.TICO_ACTOR)
            if reason and reason != "work":
                _seed(c, execution, members, key, reason, at, pid)
    if not execution:
        return True
    if reason or target != pool["tico_machines_count"]:
        counted(count, target, reason or "floor")
    return True


def _seed(c, execution, members, key, reason, at, pid):
    """Give the new slot `key` one bot that can move now, from the computer that needs it most. None can when all are at
    work: the slot is made all the same."""
    from . import cloud_machines_bases as bases, pool_scheduler as scheduler

    sources = [
        m
        for k, m in members.items()
        if k != key and m["id"] and (reason != "disk_critical" or critical_disk(m["disk"]))
    ]
    sources = [m for m in sources if scheduler.movable(c, m, "base_added", at)]
    if reason == "load":
        sources.sort(key=lambda m: -sum(bases.turn_minutes(c, scheduler.hosted(c, m), at).values()))
    else:
        sources.sort(key=lambda m: bases._pct(m["disk"]) if m["disk"] else float("inf"))
    if sources:
        scheduler.transfer(c, execution, sources[0], [scheduler.fleet(c, pid, at)[key]], "base_added", at)
