"""What the Pool scheduler (`pool_scheduler.balance`) asks about shared Bases: which agent leaves a computer first and
what it brings with it, the task checkouts a computer still has to save (`worktrees.left_behind`) before it is deleted,
how fast agents may move off one, and which gentle moves would even the computers out (`spread`)."""

import json
from typing import Any

BASE_MOVE_GAP = 3600  # seconds between two moves off the same nearly full Base
CRITICAL_MOVE_GAP = 5 * 60  # allow a fresh disk report between emergency moves
MOVED_KEY = "cloud-machine-base-moved:"  # + Base key: when a bot last moved off it for room
GENTLE_GAP = 6 * 3600  # seconds between two gentle moves off the same Base, and after the count changed
EVEN_GAP = 30 * 60  # the same where every computer costs the same however its load is spread (`spread`'s `always`)
GENTLE_KEY = "cloud-machine-base-gentle:"  # + Base key: when a bot last moved off it gently
SETTLED_KEY = "cloud-machine-base-settled:"  # + bot: when it last moved gently, or onto a new Base
SETTLED_FOR = 7 * 86400  # a bot moved gently is not moved gently again this long
SPREAD_BELOW_PCT = 35  # a Base under this much free disk (the runner's own sweep mark) may give a bot gently
SPREAD_GAP_PCT = 30  # to a roomy Base with at least this many more percentage points free
LOAD_RATIO = 2  # a Base with this many times another's turn time this week, while turns waited, gives it a bot
TURN_WINDOW = 7 * 86400  # the turn time `turn_minutes` adds up
WARM_FOR = 15 * 60  # a bot whose last turn ended this recently still has a warm session: it leaves last (`move_order`)
LOOKS = ("up", "down", "gentle")  # the slower looks `pool_scheduler.balance` may take


def _CM() -> Any:
    from . import cloud_machines

    return cloud_machines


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


def move_due(c: Any, key: str, disk: Any, at: Any) -> bool:
    """Pace the scheduler from the last successful move, using current disk pressure."""
    from .cloud_machines_autoscale import critical_disk

    last = _CM().meta_float(c, MOVED_KEY + key)
    gap = CRITICAL_MOVE_GAP if critical_disk(disk) else BASE_MOVE_GAP
    return last is None or at - last >= gap


def turn_minutes(c: Any, bots: Any, at: Any):
    """{bot: minutes} of these bots' turns, on any computer, in the TURN_WINDOW up to `at`; a turn still out counts to
    `at`. A Base's load is its bots', so a bot's move counts at once."""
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


def _gapped(c: Any, key: Any, at: Any, gap: float = GENTLE_GAP):
    last = _CM().meta_float(c, GENTLE_KEY + key)
    return last is not None and at - last < gap


def _pct(disk: Any):
    return 100 * disk["free_bytes"] / disk["total_bytes"]


def spread(c, at, made, disks, candidates, load, pid, always=False):
    """The gentle moves among computers `made`. Turn time is evened only when turns waited for a place in the last day,
    or `always`: a disk slows everyone on a computer long before a turn waits, so there it is also done every EVEN_GAP,
    not GENTLE_GAP. Each agent still moves once per SETTLED_FOR at most."""
    from . import cloud_machines_pressure as pressure

    CM = _CM()
    found = []
    read = [k for k in made if disks[k]]
    for source in sorted(read, key=lambda k: _pct(disks[k])):
        # A nearly full Base gives its bots away at its own pace (`move_due`).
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


def forget(c: Any, key: Any):
    """Its Pool gave up Base `key`, and HQ has no machine of it and is making none. A later Base may take its number, so nothing of this
    one stays for it. Base 1's row stays for the settings it holds, but not for the refusal of a slot nobody wants."""
    from .cloud_machines_autoscale import SLOT_JOB_KEY

    CM = _CM()
    c.execute("DELETE FROM cloud_machine_pools WHERE bot=?", (key,))
    marks = (SLOT_JOB_KEY, MOVED_KEY, GENTLE_KEY, CM.REPLACES_KEY, CM.HELD_KEY)
    c.executemany("DELETE FROM registry_metadata WHERE key=?", [(mark + key,) for mark in marks])
    c.execute(
        "DELETE FROM enrollments WHERE code_hash IN (SELECT code_hash FROM cloud_machine_codes WHERE bot=?)", (key,)
    )
    for table in ("cloud_machine_codes", "cloud_machine_enrollment_failures"):
        c.execute(f"DELETE FROM {table} WHERE bot=?", (key,))
    if key == CM.SHARED:
        CM.save(c, key, problem="", problem_at=None, next_try_at=None, failures=0, enroll_fails=0)
        return
    c.execute("DELETE FROM cloud_machines WHERE bot=?", (key,))
    CM.H.event(c, CM.H.TICO_ACTOR, "cloud_machine.base_removed", key, {})
