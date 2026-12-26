"""Auto-Base scaling: how many shared Bases a company on `auto` (cloud_machines.bases_policy, the default) runs, read
from its Bases' disks and the pool pressure ledger (cloud_machines_pressure). The manager looks at most every UP_LOOK
for a Base to add and every DOWN_LOOK for one to remove (cloud_machines_bases.balance), and a look that changes nothing
writes nothing.

- Add (`up`), one at a time, below `cloud_machines.max_bases`, with no Base being made or emptied, UP_COOLDOWN after the
  last change, and the company open and under its turn stop, when any of:
  - disk: no made Base has room to spare (`roomy`) and one has been nearly full (`low_disk`) for LOW_DISK_FOR
    unbroken, so the room move (`rebalance`) has nowhere to send a bot;
  - disk_critical: no made Base has room to spare (`roomy`) and at least one has been critically low (`critical_disk`:
    under CRITICAL_PCT percent or CRITICAL_BYTES free) for CRITICAL_DISK_FOR unbroken (2 h instead of 6 h). Requiring
    no roomy sibling prevents a single Base with an uncleaned disk from runaway-scaling when other Bases already have
    plenty of room for `rebalance`;
  - load: turns waited on a Base (`sat`) SAT_LEAST of the last SAT_HOURS hours' minutes, and overflow machines ran
    OVF_LEAST VM-minutes in the last OVF_HOURS: the Bases are short every day and overflow covers for them.
  - job: in a Pool (`pool_scale`), a compute job has waited for room that only a new machine would have
    (`compute_jobs.wants_machine`), whatever the last change but another of these.
  The new Base is made at once with one movable bot from the fullest Base (disk / disk_critical), or the busiest bot of
  the busiest Base (load).
- Remove (`down`), down to the policy's floor and never below 1, nothing being made or emptied, DOWN_AFTER_ADD after an
  add and DOWN_COOLDOWN after any change, when each of the last QUIET_DAYS days (with that much ledger kept) had no
  waiting turn and at most QUIET_OVF overflow VM-minutes, the Bases left would still average FIT_USED of their disk
  used at most, and the busiest hour of those days used at most FIT_PEAK of their places for routine work. `drain`
  empties and deletes the highest Base.
- Take back (`create_failed`), at once and whatever the cooldowns: the highest Base when Tico added it and HQ will not
  make it (`cloud_machines.base_open`). `drain` sends its first bot back and deletes its row.

The two never meet: adding needs every Base under 25% free (with one low for 6 h or critical for 2 h) or daily
overflow, while removing waits DOWN_AFTER_ADD after any add and needs 45% free on average and three quiet days.
A Base still being emptied when an add is due comes back: setting the count back keeps it and its bots stay.
"""

import json
from typing import Any

UP_LOOK = 600  # seconds between two looks for a Base to add
DOWN_LOOK = 3600  # seconds between two looks for a Base to remove
UP_COOLDOWN = 6 * 3600  # no add this soon after any change of the count
DOWN_AFTER_ADD = 7 * 86400  # no removal this soon after an add
DOWN_COOLDOWN = 72 * 3600  # no removal this soon after any change
LOW_DISK_KEY = "cloud-machine-bases-low-disk"  # {Base key: when it was first seen nearly full, unbroken since}
LOW_DISK_FOR = 6 * 3600
CRITICAL_PCT = 8  # under this much free (percent), or under CRITICAL_BYTES, is critically low (`critical_disk`)
CRITICAL_BYTES = 8 * 1024**3  # 8 GiB free
CRITICAL_DISK_FOR = 2 * 3600  # 2 hours unbroken before adding a Base when no sibling Base is roomy
CRITICAL_SINCE_KEY = "cloud-machine-critical-disk-since"  # {Base key: when first seen critically low, unbroken since}
SAT_HOURS, SAT_LEAST = 3, 108  # 60% of three hours' minutes saturated
OVF_HOURS, OVF_LEAST = 24, 360  # six overflow VM-hours a day
QUIET_DAYS, QUIET_OVF = 3, 60  # days with no saturated minute and at most an overflow VM-hour each
FIT_USED = 0.55  # the Bases left after a removal average at least 45% free
FIT_PEAK = 0.6  # and their turn places would have held the week's busiest hour at 60%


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


def low_disk_now(c: Any, at: Any):
    """What `low_disk_since` should say at `at`: each made Base nearly full now, since when it was first seen so; a Base
    seen with room, or with no reading, starts again."""
    CM = _CM()
    keys = CM.base_keys(CM.bases(c))
    disks = CM.base_disks(c, keys, at)
    was = low_disk_since(c)
    return {k: was.get(k, float(at)) for k in keys if CM.low_disk(disks[k])}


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
    """What `critical_disk_since` should say at `at`: each made Base critically low now, since when it was first seen
    so; a Base seen above critical, or with no reading, starts again."""
    CM = _CM()
    keys = CM.base_keys(CM.bases(c))
    disks = CM.base_disks(c, keys, at)
    was = critical_disk_since(c)
    return {k: was.get(k, float(at)) for k in keys if critical_disk(disks[k])}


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
    keys = CM.base_keys(CM.bases(c))
    made = [k for k in keys if (r := CM.row(c, k)) and r["runner_id"] and not r["deleting"]]
    disks = CM.base_disks(c, made, at)
    since = low_disk_since(c) if since is None else since
    critical_since = critical_disk_since(c) if critical_since is None else critical_since
    return triggers(disks, since, critical_since, pressure.ledger(c, at), at)


def triggers(disks, since, critical_since, buckets, at):
    CM = _CM()
    made = list(disks)
    no_room = bool(made) and all(disks[k] and not CM.roomy(disks[k]) for k in made)
    if no_room and any(CM.low_disk(disks[k]) and k in since and at - since[k] >= LOW_DISK_FOR for k in made):
        return "disk"
    if no_room and any(
        critical_disk(disks[k]) and k in critical_since and at - critical_since[k] >= CRITICAL_DISK_FOR for k in made
    ):
        return "disk_critical"
    if _within(buckets, at, SAT_HOURS, "sat") >= SAT_LEAST and _within(buckets, at, OVF_HOURS, "ovf") >= OVF_LEAST:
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
    """Whether the work on Bases `keys` fits on all but the last: their used disk within FIT_USED of the rest's disks,
    and the busiest hour of the last QUIET_DAYS within FIT_PEAK of the rest's places for routine work
    (start_places.routine_limit)."""
    CM = _CM()
    rows = [CM.row(c, k) for k in keys]
    if not all(r and r["runner_id"] for r in rows):
        return False
    disks = CM.base_disks(c, keys, at)
    return fits_on(c, at, keys, disks, [r["runner_id"] for r in rows], "default")


def fits_on(c, at, keys, disks, runners, pid):
    from . import cloud_machines_pressure as pressure

    if len(keys) < 2 or not all(disks[k] for k in keys):
        return False
    used = sum(disks[k]["total_bytes"] - disks[k]["free_bytes"] for k in keys)
    if used > sum(disks[k]["total_bytes"] for k in keys[:-1]) * FIT_USED:
        return False
    hour = int(at // 3600)
    peak = max((b["peak"] for b in pressure.ledger(c, at, pid) if b["h"] > hour - 24 * QUIET_DAYS), default=0)
    return peak <= FIT_PEAK * sum(_slots(c, rid) for rid in runners[:-1])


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
    """Reserve one overflow VM and count paid machines across all Pools, including pending creates."""
    CM = _CM()
    rows = c.execute(f"""SELECT m.size,m.machine_size FROM cloud_machines m
        WHERE {CM.BASE_ROW} AND (m.runner_id IS NOT NULL OR m.state NOT IN ('none','deleted')
        OR EXISTS (SELECT 1 FROM cloud_machine_pools p WHERE p.bot=m.bot))""").fetchall()
    if len(rows) >= CM.BASES_MOST:
        return False
    cap = CM.listed_caps(c).get("max_cpu")
    if not isinstance(cap, int):
        return not rows
    sizes = {s["name"]: s.get("cpu") or 0 for s in CM.sizes(c)}
    own = c.execute(
        "SELECT size,machine_size FROM cloud_machines WHERE mode='cloud' AND placement='own' AND bot NOT GLOB '_*'"
    ).fetchall()

    def cpu(r):
        return max(sizes.get(r[0], 0), sizes.get(r[1], 0))

    return (
        sum(cpu(r) for r in own)
        + sum(max(CM.BASE_CPU, cpu(r)) for r in rows)
        + CM.BASE_CPU
        + max(CM.BASE_CPU, sizes.get(pool["tico_machines_size"], 0))
        <= cap
    )


def pool_scale(c, execution, pool, members, at, looks, cloud):
    from . import (
        compute_jobs,
        pool_scheduler as scheduler,
        cloud_machines_pressure as pressure,
        hubdb_pools,
        cloud_machines_bases as bases,
    )

    CM = _CM()
    pid = pool["id"]
    mode = pool["tico_machines_mode"]
    paid = sorted((k for k, m in members.items() if m["tier"] and not m["draining"]), key=lambda k: (len(k), k))
    count = len(paid)
    floor = pool["tico_machines_min"]
    target = max(pool["tico_machines_count"], floor if mode == "auto" else 0)
    disks = {k: m["disk"] for k, m in members.items() if m["id"] and not m["draining"] and not m["revoked_at"]}
    changed = False

    def track(key, test):
        nonlocal changed
        key = pressure.scoped(key, pid)
        old = CM._stored_json(c, key)
        old = {k: v for k, v in old.items() if type(v) in (int, float)} if isinstance(old, dict) else {}
        now = {k: old.get(k, at) for k, d in disks.items() if test(d)}
        if old != now:
            changed = True
            if execution:
                CM._put(c, key, now)
        return now

    if "up" in looks:
        low = track(LOW_DISK_KEY, CM.low_disk)
        critical = track(CRITICAL_SINCE_KEY, critical_disk)
    if not cloud or mode == "off" or any(m["draining"] for m in members.values()):
        return changed
    change_key = pressure.scoped(CM.BASES_CHANGE_KEY, pid)
    change = CM._stored_json(c, change_key) or {}
    if not isinstance(change, dict) or not all(type(change.get(k)) in (int, float) for k in ("at", "from", "to")):
        change = {}
    after = at - change.get("at", float("-inf"))
    reason = job = None
    sources = []
    if mode == "auto" and count == target and len(disks) == len(members):
        if "up" in looks:
            if after >= UP_COOLDOWN:
                reason = triggers(disks, low, critical, pressure.ledger(c, at, pid), at)
            # Work that cannot start does not wait out another change's cooldown, only that of the last machine added
            # for a job.
            if not reason and (after >= UP_COOLDOWN or change.get("reason") != "job"):
                job = compute_jobs.wants_machine(c, pool)
                reason = "job" if job else None
            if reason:
                sources = [
                    m
                    for k, m in members.items()
                    if (reason != "disk_critical" or critical_disk(disks[k]))
                    and scheduler.movable(c, m, "base_added", at)
                ]
                if sources:
                    target += 1
        if (
            "down" in looks
            and count > floor
            and after >= DOWN_COOLDOWN
            and (change.get("to", 0) <= change.get("from", 0) or after >= DOWN_AFTER_ADD)
            and quiet(c, at, pid)
        ):
            keys = [k for k, m in members.items() if not m["tier"] and scheduler.available(c, m)] + paid
            if (
                target == count
                and fits_on(c, at, keys, disks, [members[k]["id"] for k in keys], pid)
                and all(
                    scheduler.ranked(c, bot, [members[k] for k in keys[:-1]], at)
                    for bot in scheduler.hosted(c, members[paid[-1]])
                )
            ):
                target = count - 1
                reason = "quiet"
    if target == count or (target > count and (_closed(c) or not room_for_base(c, pool))):
        return changed
    if not execution:
        return True
    if target < count:
        key = paid[-1]
        if not members[key]["id"]:
            return scheduler.drain(c, execution, members[key], [], at, True)
        c.execute("UPDATE compute_pool_members SET draining=1 WHERE runner_id=?", (members[key]["id"],))
    else:
        # Numbered slots above the legacy range never collide with Default's contiguous Base keys.
        candidates = CM.base_keys(CM.BASES_MOST * 2)
        choices = candidates[: CM.BASES_MOST] if pid == "default" else candidates[CM.BASES_MOST :]
        key = next(
            k
            for k in choices
            if not c.execute(
                """SELECT 1 FROM cloud_machine_pools WHERE bot=?
                UNION ALL SELECT 1 FROM cloud_machines WHERE bot=? AND (runner_id IS NOT NULL OR state NOT IN ('none','deleted'))""",
                (k, k),
            ).fetchone()
        )
        CM.ensure_shared(c, key)
        CM.save(
            c,
            key,
            state="none",
            size=pool["tico_machines_size"],
            always_on=pool["always_on"],
            pause_minutes=pool["pause_minutes"],
            grow_storage=pool["grow_storage"],
        )
        c.execute("INSERT INTO cloud_machine_pools VALUES(?,?)", (key, pid))
        if job:
            compute_jobs.added(c, job)
        if sources:
            if reason == "load":
                sources.sort(key=lambda m: -sum(bases.turn_minutes(c, scheduler.hosted(c, m), at).values()))
            else:
                sources.sort(key=lambda m: bases._pct(m["disk"]) if m["disk"] else float("inf"))
            new = scheduler.fleet(c, pid, at)[key]
            scheduler.transfer(c, execution, sources[0], [new], "base_added", at)
    if reason or target != pool["tico_machines_count"]:
        hubdb_pools.update(c, pid, {"tico_machines_count": target})
        detail = {"from": count, "to": target, "reason": reason or "floor", "by": CM.H.TICO_ACTOR}
        CM._put(c, change_key, {"at": at, **detail})
        CM.H.event(c, CM.H.TICO_ACTOR, "cloud_machine.bases_changed", CM.SHARED if pid == "default" else pid, detail)
        if pid == "default":
            CM._put(c, CM.BASES_KEY, target)
    return True
