"""Several shared Bases (`cloud_machines.bases`): a bot moves off a Base that is nearly out of disk onto one with room,
and the Bases a company stops running are emptied and deleted. Each look moves at most one bot per Base, and only a
bot that loses nothing by moving: idle and its checkout published. A full Base keeps a bot with a task worktree on its
computer; a Base being emptied lets it go, and that computer saves the checkout for the bot's new one
(`worktrees.left_behind`) before it is deleted.

Gently, too (`gentle_rebalance`): a Base filling up gives a bot to one with far more room, and a Base doing twice the
turn time of another while turns waited gives it the bot that best evens them, one bot per Base every GENTLE_GAP. A
bot moved gently stays put SETTLED_FOR, and nothing moves gently while a Base is made or emptied, or for GENTLE_GAP
after the count changed, so a new Base fills by placement first (`cloud_machines.roomiest_base`)."""

import json
from typing import Any

BASE_MOVE_GAP = 3600  # seconds between two moves off the same nearly full Base
CRITICAL_MOVE_GAP = 5 * 60  # allow a fresh disk report between emergency moves
MOVED_KEY = "cloud-machine-base-moved:"  # + Base key: when a bot last moved off it for room (`rebalance`)
GENTLE_GAP = 6 * 3600  # seconds between two gentle moves off the same Base, and after the count changed
EVEN_GAP = 30 * 60  # the same where every computer costs the same however its load is spread (`spread`'s `always`)
GENTLE_KEY = "cloud-machine-base-gentle:"  # + Base key: when a bot last moved off it gently (`gentle_rebalance`)
SETTLED_KEY = "cloud-machine-base-settled:"  # + bot: when it last moved gently, or onto a new Base
SETTLED_FOR = 7 * 86400  # a bot moved gently is not moved gently again this long
SPREAD_BELOW_PCT = 35  # a Base under this much free disk (the runner's own sweep mark) may give a bot gently
SPREAD_GAP_PCT = 30  # to a roomy Base with at least this many more percentage points free
LOAD_RATIO = 2  # a Base with this many times another's turn time this week, while turns waited, gives it a bot
TURN_WINDOW = 7 * 86400  # the turn time `turn_minutes` adds up
WARM_FOR = 15 * 60  # a bot whose last turn ended this recently still has a warm session: it leaves last (`move_order`)
LOOKS = ("up", "down", "gentle")  # the slower looks `balance` may take (cloud_machines_autoscale, `gentle_rebalance`)


def _CM() -> Any:
    from . import cloud_machines

    return cloud_machines


def balance(c: Any, execution: Any, at: Any, looks: Any = LOOKS, *, cloud: bool = True):
    """One look over the company's shared Bases: room first (`rebalance`), then the count (cloud_machines_autoscale:
    `up` adds a Base, `down` removes one), then the Bases it no longer runs (`drain`), then the gentle moves."""
    from . import cloud_machines_autoscale as autoscale, pool_scheduler

    if pool_scheduler.configured(c):
        return pool_scheduler.balance(c, execution, at, looks, cloud)
    if not cloud:
        return
    rebalance(c, execution, at)
    # Before `drain`: a Base past the count that an add keeps again is not deleted on this very look.
    autoscale.scale(c, execution, at, up="up" in looks, down="down" in looks)
    drain(c, execution, at)
    if "gentle" in looks:
        gentle_rebalance(c, execution, at)


def wanted(c: Any, at: Any, looks: Any = LOOKS, *, cloud: bool = True):
    """Whether `balance` with these looks has anything to write: read only, so a look with nothing due opens no write."""
    from . import cloud_machines_autoscale as autoscale, pool_scheduler

    if pool_scheduler.configured(c):
        return pool_scheduler.balance(c, None, at, looks, cloud)
    if not cloud:
        return False
    if rebalance(c, None, at) or extra(c):
        return True
    if ("up" in looks or "down" in looks) and autoscale.wanted(c, at, up="up" in looks, down="down" in looks):
        return True
    return "gentle" in looks and bool(gentle_moves(c, at))


def session_bytes(document: Any, bot: Any):
    """The bytes of `bot`'s session worktrees on the computer that sent this readiness (`session_worktrees`), which its
    leaving frees there; 0 for a bot it did not name, None from a computer that has not measured any."""
    report = document.get("session_worktrees") if isinstance(document, dict) else None
    bots = report.get("bots") if isinstance(report, dict) else None
    if not isinstance(bots, dict):
        return None
    found = bots.get(bot)
    size = found.get("bytes") if isinstance(found, dict) else 0
    return size if type(size) is int and size > 0 else 0


def moving_bytes(document: Any, bots: Any):
    """What these bots would bring with them, as their computer measured it, or None when it has measured nothing."""
    sizes = [session_bytes(document, bot) for bot in bots]
    return None if None in sizes else sum(sizes)


def warm(c: Any, bot: Any, at: Any):
    """Whether `bot` has a turn out, or had one end in the last WARM_FOR."""
    return bool(
        c.execute(
            "SELECT 1 FROM attempts WHERE bot_id=?1 AND finished_at>?2 UNION ALL "
            "SELECT 1 FROM attempts WHERE bot_id=?1 AND finished_at IS NULL AND state IN ('leased','running') LIMIT 1",
            (bot, _CM().stamp(at - WARM_FOR)),
        ).fetchone()
    )


def move_order(c: Any, bots: Any, document: Any, at: Any):
    """Who leaves a computer first: a bot that is idle before one still warm, then the one whose leaving frees the most
    known bytes, so one move makes the most room and costs the least context. The id only settles a tie."""
    return sorted(bots, key=lambda bot: (warm(c, bot, at), -(session_bytes(document, bot) or 0), bot))


def movable(c: Any, key: Any, worktrees: bool = True):
    """The bots on shared Base `key`'s computer that can move to another Base now, in `move_order`: nothing ties them to it
    (`compute_pool.stays_put`: no turn out, no live call, no pin, and with `worktrees` no task worktree), no turn queued
    that could start soon or must start there, and that computer says their checkout is published, so nothing only its
    disk has is left behind. A queued turn of a bot no claim takes (paused, planned, archived: only active and
    quarantined bots are claimed), or one under a limit's hold (`held`), is claimed wherever the bot is once it may run; a continuation (`attempt_id`) may have to resume on this computer
    (execution_claims `continuation_home`)."""
    CM = _CM()
    from .store import bot_readiness, readiness_document

    current = CM.row(c, key)
    if not current or not current["runner_id"]:
        return []
    runner = c.execute("SELECT readiness FROM runners_with_state WHERE id=?", (current["runner_id"],)).fetchone()
    document = readiness_document(runner["readiness"]) if runner else {}
    found = c.execute(
        "SELECT a.bot FROM assignments a JOIN cloud_machines p ON p.bot=a.bot AND p.mode='cloud' "
        "AND p.placement='shared' AND coalesce(p.base,?)=? WHERE a.runner_id=? "
        "AND NOT EXISTS (SELECT 1 FROM jobs q WHERE q.bot_id=a.bot AND q.state='queued' AND (q.attempt_id IS NOT NULL "
        "OR (q.held=0 AND EXISTS (SELECT 1 FROM bots b WHERE b.id=q.bot_id AND b.state IN ('active','quarantined'))))) "
        f"AND {CM.compute_pool.stays_put(worktrees)} ORDER BY a.bot",
        (CM.SHARED, key, current["runner_id"]),
    )
    bots = [r["bot"] for r in found if bot_readiness(document, r["bot"]).get("published") is True]
    return move_order(c, bots, document, CM.now())


def emptying(c: Any, computer: Any):
    """Whether `computer` is a rented Base its Pool is emptying, which is deleted with its disk once it is empty."""
    return bool(
        c.execute(
            "SELECT 1 FROM cloud_machines m JOIN cloud_machine_pools s ON s.bot=m.bot "
            "JOIN compute_pools p ON p.id=s.pool_id "
            "LEFT JOIN compute_pool_members x ON x.runner_id=m.runner_id AND x.pool_id=s.pool_id "
            "WHERE m.runner_id=? AND (p.tico_machines_mode='off' OR x.draining=1)",
            (computer,),
        ).fetchone()
    )


def left_behind_checkouts(c: Any, computer: Any):
    """The details of the task checkouts `computer` still holds of bots that moved off it: it saves each to GitHub and
    removes it, and the bot's new computer sets it up again (`worktrees.left_behind`, `carry_over`). An archived bot's
    are saved and removed too, but in their own time: they count only on a Base about to be deleted (`emptying`), so
    no other sleeping Base is woken for them."""
    from .worktrees import WORKTREE_OWNER, left_behind

    archived = (
        {f"bot:{r[0]}" for r in c.execute("SELECT id FROM bots WHERE state='archived'")}
        if emptying(c, computer)
        else set()
    )
    moved: dict[str, Any] = {}
    found = []
    for row in c.execute(
        f"SELECT {WORKTREE_OWNER} AS owner_id,l.detail FROM task_links l JOIN tasks t ON t.id=l.task_id "
        "WHERE l.kind='worktree' AND l.computer_id=? AND coalesce(l.state,'unknown')<>'removed'",
        (computer,),
    ):
        owner = row["owner_id"] or ""
        if owner not in moved:
            moved[owner] = owner in archived or left_behind(c, {"owner_id": owner}, computer)
        if moved[owner]:
            try:
                detail = json.loads(row["detail"] or "{}")
            except (TypeError, ValueError):
                detail = {}
            found.append(detail if isinstance(detail, dict) else {})
    return found


def unsaved(c: Any, computer: Any):
    """Whether `computer` still holds a task checkout only it can save (`left_behind_checkouts`): its machine is not
    deleted before it has saved them all."""
    return bool(left_behind_checkouts(c, computer))


def unsaved_due(c: Any, computer: Any):
    """When `computer` is next due to save such a checkout, as epoch seconds: one never tried, or whose refused
    save's retry (`cleanup_retry_at`, worktrees' backoff) has come, is due now (`at` or earlier; 0 for never tried).
    None when it holds none. Between retries nothing is due, so its machine may pause until the next one."""
    CM = _CM()
    found = [CM.epoch(d.get("cleanup_retry_at")) or 0 for d in left_behind_checkouts(c, computer)]
    return min(found) if found else None


def move(c: Any, execution: Any, bot: Any, key: Any, reason: Any):
    """Put `bot` on shared Base `key` and its computer. A Base with no computer yet takes it at once: the bot's move is
    then that Base's want, so its machine is made (`bot_want`), and its computer takes the bot when it enrolls. False,
    with nothing changed, for a Base being deleted, or when its computer cannot take the bot now (`bind`)."""
    CM = _CM()
    target = CM.row(c, key)
    if not target or target["deleting"]:
        return False
    was = CM.row(c, bot)["base"] or CM.SHARED
    c.execute("SAVEPOINT base_move")
    CM.save(c, bot, base=None if key == CM.SHARED else key)
    if target["runner_id"] and not CM.bind(c, execution, bot):
        c.execute("ROLLBACK TO base_move")
        c.execute("RELEASE base_move")
        return False
    c.execute("RELEASE base_move")
    CM.H.event(c, CM.H.TICO_ACTOR, "cloud_machine.base_moved", bot, {"from": was, "to": key, "reason": reason})
    return True


def move_due(c: Any, key: str, disk: Any, at: Any) -> bool:
    """Pace both schedulers from the last successful move, using current disk pressure."""
    from .cloud_machines_autoscale import critical_disk

    last = _CM().meta_float(c, MOVED_KEY + key)
    gap = CRITICAL_MOVE_GAP if critical_disk(disk) else BASE_MOVE_GAP
    return last is None or at - last >= gap


def due(c: Any, at: Any, disks: Any = None):
    """Nearly full Bases that may give a bot now (`rebalance`)."""
    CM = _CM()
    if disks is None:
        keys = CM.base_keys(CM.bases(c))
        disks = CM.base_disks(c, keys, at)
    if len(disks) < 2:
        return []
    found = []
    for key in disks:
        if not CM.low_disk(disks.get(key)):
            continue
        if move_due(c, key, disks[key], at):
            found.append(key)
    return found


def extra(c: Any):
    """The shared Bases' rows past the company's count (`bases`): emptied and deleted by `drain`."""
    CM = _CM()
    # Base 1 holds the shared settings even at zero. Only numbered rows can be removed.
    kept = CM.base_keys(CM.bases(c)) or [CM.SHARED]
    return [
        r["bot"] for r in c.execute(f"SELECT m.bot FROM cloud_machines m WHERE {CM.BASE_ROW}") if r["bot"] not in kept
    ]


def rebalance(c: Any, execution: Any, at: Any):
    """A Base nearly out of disk (`low_disk`) gives one movable bot to another Base, at the pace set by `move_due`: a
    checkout moves by GitHub, so the next look sees the new disks first. A Base not made yet comes first (its disk is
    fresh: taking the bot makes it), then the one with the most free of those with room to spare (`roomy`)."""
    CM = _CM()
    keys = CM.base_keys(CM.bases(c))
    if len(keys) < 2:
        return False
    disks = CM.base_disks(c, keys, at)
    changed = False
    for key in due(c, at, disks):
        unmade = [k for k in keys if k != key and (r := CM.row(c, k)) and not r["runner_id"] and CM.base_open(r)]
        roomy = sorted((k for k in keys if k != key and CM.roomy(disks[k])), key=lambda k: -disks[k]["free_bytes"])
        targets = unmade + roomy
        if not targets:
            continue
        for bot in movable(c, key):
            if execution is None:  # preview without opening a writer for an immovable bot
                return True
            if move(c, execution, bot, targets[0], "low_disk"):
                changed = True
                CM.put_meta(c, MOVED_KEY + key, str(at))
                break
    return changed


def drain(c: Any, execution: Any, at: Any):
    """Empty the Bases the company no longer runs, highest first: a bot with no computer yet just takes the roomiest
    Base it runs; one on the Base's computer moves once it is movable, one bot a look; a bot out on an overflow computer
    comes back first. An empty Base's machine is deleted (`intend_delete`, finished by the manager's deletion sweep),
    and its row once HQ confirms."""
    CM = _CM()
    from . import pool_scheduler

    if pool_scheduler.configured(c):
        return pool_scheduler.balance(c, execution, at, (), CM.cloud_compute_enabled(c), drain_only=True)
    kept = CM.base_keys(CM.bases(c))
    for key in sorted(extra(c), key=lambda k: -int(k.removeprefix(CM.SHARED_PREFIX))):
        current = CM.row(c, key)
        here = current["runner_id"]
        for bot in CM.members(c, key):
            # Not on this Base's computer, nor out on an overflow computer due back to it: nothing of it is here to move.
            if not c.execute(
                "SELECT 1 FROM assignments a WHERE a.bot=? AND (a.runner_id=? OR EXISTS "
                "(SELECT 1 FROM burst_guests g WHERE g.bot=a.bot AND g.base_runner=?))",
                (bot, here, here),
            ).fetchone():
                CM.save(c, bot, base=None if (to := CM.roomiest_base(c, kept, at)) == CM.SHARED else to)
        for bot in movable(c, key, worktrees=False):
            if move(c, execution, bot, CM.roomiest_base(c, kept, at), "base_removed"):
                break
        if CM.members(c, key) or current["deleting"] or current["create_asked_at"] is not None:
            continue
        # A bot still on its computer (put there by hand), a turn still out there, a guest due back to it, or a moved
        # bot's task checkout its computer has not saved yet waits.
        if here and (
            c.execute(
                "SELECT 1 FROM assignments WHERE runner_id=? UNION ALL "
                "SELECT 1 FROM attempts WHERE runner_id=? AND state IN ('leased','running') UNION ALL "
                "SELECT 1 FROM burst_guests WHERE base_runner=? LIMIT 1",
                (here, here, here),
            ).fetchone()
            or unsaved(c, here)
        ):
            continue
        if current["machine_id"] and current["state"] != "deleted":
            CM.intend_delete(c, current, "base_removed")
            continue
        c.execute("DELETE FROM cloud_machine_codes WHERE bot=?", (key,))
        c.execute("DELETE FROM cloud_machine_enrollment_failures WHERE bot=?", (key,))
        c.execute(
            "DELETE FROM registry_metadata WHERE key IN (?,?,?,?)",
            (MOVED_KEY + key, GENTLE_KEY + key, CM.REPLACES_KEY + key, CM.HELD_KEY + key),
        )
        c.execute("DELETE FROM cloud_machines WHERE bot=?", (key,))
        CM.H.event(c, CM.H.TICO_ACTOR, "cloud_machine.base_removed", key, {})


def turn_minutes(c: Any, bots: Any, at: Any):
    """{bot: minutes} of these bots' turns, on any computer, in the TURN_WINDOW up to `at`; a turn still out counts to
    `at`. A Base's load is its bots' (`base_load`), so a bot's move counts at once."""
    bots = list(bots)
    if not bots:
        return {}
    CM = _CM()
    now, since = CM.stamp(at), CM.stamp(at - TURN_WINDOW)
    out = {}
    for start in range(0, len(bots), 200):
        part = bots[start : start + 200]
        for r in c.execute(
            TURN_MINUTES_SQL.format(marks=",".join(f"?{n}" for n in range(3, len(part) + 3))), (now, since, *part)
        ):
            if r[1]:
                out[r[0]] = r[1]
    return out


# Two branches, each a seek on attempts_bot_finished (bot_id, finished_at): an OR of them would scan every attempt.
TURN_MINUTES_SQL = (
    "SELECT bot_id,sum(minutes) FROM ("
    "SELECT bot_id,(julianday(min(finished_at,?1))-julianday(max(started_at,?2)))*1440 AS minutes FROM attempts "
    "WHERE bot_id IN ({marks}) AND finished_at>=?2 AND started_at IS NOT NULL AND started_at<=?1 "
    "UNION ALL "
    "SELECT bot_id,(julianday(?1)-julianday(max(started_at,?2)))*1440 FROM attempts "
    "WHERE bot_id IN ({marks}) AND finished_at IS NULL AND state IN ('leased','running') "
    "AND started_at IS NOT NULL AND started_at<=?1"
    ") WHERE minutes>0 GROUP BY bot_id"
)


def base_load(c: Any, key: Any, at: Any):
    """Minutes of turns this past week (`turn_minutes`) of the bots on shared Base `key`."""
    return sum(turn_minutes(c, _CM().members(c, key), at).values())


def settled(c: Any, bot: Any, at: Any):
    """Whether `bot` moved gently (or onto a new Base) in the last SETTLED_FOR: no gentle move takes it again yet."""
    last = _CM().meta_float(c, SETTLED_KEY + bot)
    return last is not None and at - last < SETTLED_FOR


def settle(c: Any, bot: Any, at: Any):
    """Mark `bot` moved now, and forget the marks that have run out (one per bot at most)."""
    _CM().put_meta(c, SETTLED_KEY + bot, str(at))
    for found in c.execute("SELECT key,value FROM registry_metadata WHERE key GLOB ?", (SETTLED_KEY + "*",)).fetchall():
        try:
            gone = at - float(found[1]) >= SETTLED_FOR
        except (TypeError, ValueError):
            gone = True
        if gone:
            c.execute("DELETE FROM registry_metadata WHERE key=?", (found[0],))


def unsettle(c: Any, bot: Any):
    """Forget that `bot` moved lately: a move its computer's trouble forced is no reason to keep it where it went."""
    c.execute("DELETE FROM registry_metadata WHERE key=?", (SETTLED_KEY + bot,))


def making(c: Any, keys: Any):
    """Whether one of the company's Bases `keys` is being made (no computer yet, with a bot or a create asked) or
    deleted, or a Base past the count is being emptied (`extra`)."""
    CM = _CM()
    for key in keys:
        current = CM.row(c, key)
        if current and (
            current["deleting"]
            or not current["runner_id"]
            and (current["create_asked_at"] is not None or CM.members(c, key))
        ):
            return True
    return bool(extra(c))


def _gapped(c: Any, key: Any, at: Any, gap: float = GENTLE_GAP):
    last = _CM().meta_float(c, GENTLE_KEY + key)
    return last is not None and at - last < gap


def _pct(disk: Any):
    return 100 * disk["free_bytes"] / disk["total_bytes"]


def gentle_moves(c: Any, at: Any):
    """The gentle moves due now, best first, as (bot, from Base, to Base, reason); read only. `disk_spread`: a Base
    under SPREAD_BELOW_PCT free gives a bot to a roomy Base with SPREAD_GAP_PCT more points free. `load_spread`: the
    Base with the most turn time this week, at least LOAD_RATIO times the least busy one's, while turns waited on a Base
    in the last day (cloud_machines_pressure), gives it the bot whose own turn time leaves them closest without the
    busier Base becoming the less busy one. Each Base gives one bot per GENTLE_GAP, a bot moves gently once per
    SETTLED_FOR, and nothing moves while a Base is made or emptied, or for GENTLE_GAP after the count changed."""
    CM = _CM()
    keys = CM.base_keys(CM.bases(c))
    change = CM.bases_change(c)
    if len(keys) < 2 or (change and at - change["at"] < GENTLE_GAP) or making(c, keys):
        return []
    rows = {key: CM.row(c, key) for key in keys}
    made = [k for k in keys if rows[k] and rows[k]["runner_id"] and CM.base_open(rows[k])]
    disks = CM.base_disks(c, made, at)
    return spread(
        c,
        at,
        made,
        disks,
        lambda key: [bot for bot in movable(c, key) if not settled(c, bot, at) and not warm(c, bot, at)],
        lambda key: base_load(c, key, at),
        "default",
    )


def spread(c, at, made, disks, candidates, load, pid, always=False):
    """The gentle moves among computers `made`. Turn time is evened only when turns waited for a place in the last day,
    or `always`: a disk slows everyone on a computer long before a turn waits, so there it is also done every EVEN_GAP,
    not GENTLE_GAP. Each agent still moves once per SETTLED_FOR at most."""
    from . import cloud_machines_pressure as pressure

    CM = _CM()
    found = []
    read = [k for k in made if disks[k]]
    for source in sorted(read, key=lambda k: _pct(disks[k])):
        # A nearly full Base is `rebalance`'s, at its own pace.
        if _pct(disks[source]) >= SPREAD_BELOW_PCT or CM.low_disk(disks[source]) or _gapped(c, source, at):
            continue
        targets = sorted(
            (
                k
                for k in read
                if k != source and CM.roomy(disks[k]) and _pct(disks[k]) - _pct(disks[source]) >= SPREAD_GAP_PCT
            ),
            key=lambda k: -_pct(disks[k]),
        )
        if targets and (bots := candidates(source)):
            found.append((bots[0], source, targets[0], "disk_spread"))
    hour = int(at // 3600)
    waited = always or any(b["sat"] for b in pressure.ledger(c, at, pid) if b["h"] > hour - 24)
    if len(made) < 2 or not waited:
        return found
    busy = {k: load(k) for k in made}
    source = max(made, key=lambda k: (busy[k], -made.index(k)))
    # At the faster pace a computer short of room would soon be full, and then have to give the agents away again.
    targets = [k for k in made if k != source and (CM.roomy(disks[k]) if always else not CM.low_disk(disks[k]))]
    if CM.low_disk(disks[source]) or not targets or _gapped(c, source, at, EVEN_GAP if always else GENTLE_GAP):
        return found
    target = min(targets, key=lambda k: (busy[k], made.index(k)))
    gap = busy[source] - busy[target]
    if busy[source] <= 0 or busy[source] < LOAD_RATIO * busy[target]:
        return found
    bots = candidates(source)
    minutes = turn_minutes(c, bots, at)
    # The gap after a move is gap - 2 * the bot's minutes: kept at 0 or more, so the busier Base stays the busier.
    narrowing = [(gap - 2 * minutes[bot], bot) for bot in bots if 0 < minutes.get(bot, 0) and 2 * minutes[bot] <= gap]
    if narrowing:
        found.append((min(narrowing)[1], source, target, "load_spread"))
    return found


def gentle_rebalance(c: Any, execution: Any, at: Any):
    """Make the first gentle move that goes through (`gentle_moves`): one a look."""
    for bot, source, target, reason in gentle_moves(c, at):
        if move(c, execution, bot, target, reason):
            _CM().put_meta(c, GENTLE_KEY + source, str(at))
            settle(c, bot, at)
            return True
    return False
