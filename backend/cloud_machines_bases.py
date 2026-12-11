"""Several shared Bases (`cloud_machines.bases`): a bot moves off a Base that is nearly out of disk onto one with room,
and the Bases a company stops running are emptied and deleted. Each look moves at most one bot per Base, and only a
bot that loses nothing by moving: idle and its checkout published. A full Base keeps a bot with a task worktree on its
computer; a Base being emptied lets it go, and that computer saves the checkout for the bot's new one
(`worktrees.left_behind`) before it is deleted."""

from typing import Any

BASE_MOVE_GAP = 3600  # seconds between two moves off the same nearly full Base
MOVED_KEY = "cloud-machine-base-moved:"  # + Base key: when a bot last moved off it for room (`rebalance`)


def _CM() -> Any:
    from . import cloud_machines

    return cloud_machines


def balance(c: Any, execution: Any, at: Any):
    """One look over the company's shared Bases: room first (`rebalance`), then the Bases it no longer runs (`drain`)."""
    rebalance(c, execution, at)
    drain(c, execution, at)


def movable(c: Any, key: Any, worktrees: bool = True):
    """The bots on shared Base `key`'s computer that can move to another Base now, in id order: nothing ties them to it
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
    return [r["bot"] for r in found if bot_readiness(document, r["bot"]).get("published") is True]


def unsaved(c: Any, computer: Any):
    """Whether `computer` still holds a task checkout of a bot that moved off it: it saves the checkout to GitHub and
    removes it, and the bot's new computer sets it up again (`worktrees.left_behind`, `carry_over`), so its machine is
    not deleted before then."""
    from .worktrees import WORKTREE_OWNER, left_behind

    return any(
        left_behind(c, dict(row), computer)
        for row in c.execute(
            f"SELECT DISTINCT {WORKTREE_OWNER} AS owner_id FROM task_links l JOIN tasks t ON t.id=l.task_id "
            "WHERE l.kind='worktree' AND l.computer_id=? AND coalesce(l.state,'unknown')<>'removed'",
            (computer,),
        )
    )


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


def due(c: Any, at: Any):
    """The company's Bases that may give a bot now (`rebalance`): nearly out of disk, and none given this past hour."""
    CM = _CM()
    keys = CM.base_keys(CM.bases(c))
    disks = CM.base_disks(c, keys, at) if len(keys) > 1 else {}
    found = []
    for key in keys:
        if not CM.low_disk(disks.get(key)):
            continue
        last = c.execute("SELECT value FROM registry_metadata WHERE key=?", (MOVED_KEY + key,)).fetchone()
        if not last or at - float(last[0]) >= BASE_MOVE_GAP:
            found.append(key)
    return found


def extra(c: Any):
    """The shared Bases' rows past the company's count (`bases`): emptied and deleted by `drain`."""
    CM = _CM()
    kept = CM.base_keys(CM.bases(c))
    return [
        r["bot"]
        for r in c.execute("SELECT bot FROM cloud_machines WHERE bot GLOB '_shared:*'")
        if CM.shared_key(r["bot"]) and r["bot"] not in kept
    ]


def rebalance(c: Any, execution: Any, at: Any):
    """A Base nearly out of disk (`low_disk`) gives one movable bot to another Base, at most once an hour per Base: a
    checkout moves by GitHub, so the next look sees the new disks first. A Base not made yet comes first (its disk is
    fresh: taking the bot makes it), then the one with the most free of those with room to spare (`roomy`)."""
    CM = _CM()
    keys = CM.base_keys(CM.bases(c))
    disks = CM.base_disks(c, keys, at)
    for key in due(c, at):
        unmade = [k for k in keys if k != key and (r := CM.row(c, k)) and not r["runner_id"] and CM.base_open(r)]
        roomy = sorted((k for k in keys if k != key and CM.roomy(disks[k])), key=lambda k: -disks[k]["free_bytes"])
        targets = unmade + roomy
        if not targets:
            continue
        for bot in movable(c, key):
            if move(c, execution, bot, targets[0], "low_disk"):
                c.execute(
                    "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (MOVED_KEY + key, str(at)),
                )
                break


def drain(c: Any, execution: Any, at: Any):
    """Empty the Bases the company no longer runs, highest first: a bot with no computer yet just takes the roomiest
    Base it runs; one on the Base's computer moves once it is movable, one bot a look; a bot out on an overflow computer
    comes back first. An empty Base's machine is deleted (`intend_delete`, finished by the manager's deletion sweep),
    and its row once HQ confirms."""
    CM = _CM()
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
        c.execute("DELETE FROM registry_metadata WHERE key IN (?,?)", (MOVED_KEY + key, CM.REPLACES_KEY + key))
        c.execute("DELETE FROM cloud_machines WHERE bot=?", (key,))
        CM.H.event(c, CM.H.TICO_ACTOR, "cloud_machine.base_removed", key, {})
