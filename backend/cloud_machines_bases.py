"""Several shared Bases (`cloud_machines.bases`): a bot moves off a Base that is nearly out of disk onto one with room,
and the Bases a company stops running are emptied and deleted. Each look moves at most one bot per Base, and only a
bot that loses nothing by moving: idle, its checkout published, and no task worktree on the computer it leaves."""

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


def movable(c: Any, key: Any):
    """The bots on shared Base `key`'s computer that can move to another Base now, in id order: nothing ties them to it
    (`compute_pool.stays_put`: no turn out, no live call, no task worktree, no pin), no turn queued, and that computer
    says their checkout is published, so nothing only its disk has is left behind."""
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
        "AND NOT EXISTS (SELECT 1 FROM jobs q WHERE q.bot_id=a.bot AND q.state='queued') "
        f"AND {CM.compute_pool.stays_put()} ORDER BY a.bot",
        (CM.SHARED, key, current["runner_id"]),
    )
    return [r["bot"] for r in found if bot_readiness(document, r["bot"]).get("published") is True]


def move(c: Any, execution: Any, bot: Any, key: Any, reason: Any):
    """Put `bot` on shared Base `key` and its computer. False, with nothing changed, when that computer cannot take it
    now (`bind`)."""
    CM = _CM()
    was = CM.row(c, bot)["base"] or CM.SHARED
    c.execute("SAVEPOINT base_move")
    CM.save(c, bot, base=None if key == CM.SHARED else key)
    if not CM.bind(c, execution, bot):
        c.execute("ROLLBACK TO base_move")
        c.execute("RELEASE base_move")
        return False
    c.execute("RELEASE base_move")
    CM.H.event(c, CM.H.TICO_ACTOR, "cloud_machine.base_moved", bot, {"from": was, "to": key, "reason": reason})
    return True


def rebalance(c: Any, execution: Any, at: Any):
    """A Base nearly out of disk (`low_disk`) gives one movable bot to the roomiest other Base that has room to spare
    (`roomy`), at most once an hour per Base: a checkout moves by GitHub, so the next look sees the new disks first."""
    CM = _CM()
    keys = CM.base_keys(CM.bases(c))
    disks = CM.base_disks(c, keys, at)
    for key in keys:
        if not CM.low_disk(disks[key]):
            continue
        last = c.execute("SELECT value FROM registry_metadata WHERE key=?", (MOVED_KEY + key,)).fetchone()
        if last and at - float(last[0]) < BASE_MOVE_GAP:
            continue
        targets = sorted((k for k in keys if k != key and CM.roomy(disks[k])), key=lambda k: -disks[k]["free_bytes"])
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
    extra = [
        r["bot"]
        for r in c.execute("SELECT bot FROM cloud_machines WHERE bot GLOB '_shared:*'")
        if CM.shared_key(r["bot"]) and r["bot"] not in kept
    ]
    for key in sorted(extra, key=lambda k: -int(k.removeprefix(CM.SHARED_PREFIX))):
        current = CM.row(c, key)
        for bot in CM.members(c, key):
            if not c.execute("SELECT 1 FROM assignments WHERE bot=?", (bot,)).fetchone():
                CM.save(c, bot, base=None if (to := CM.roomiest_base(c, kept, at)) == CM.SHARED else to)
        for bot in movable(c, key):
            if move(c, execution, bot, CM.roomiest_base(c, kept, at), "base_removed"):
                break
        if CM.members(c, key) or current["deleting"]:
            continue
        if current["machine_id"] and current["state"] != "deleted":
            CM.intend_delete(c, current, "base_removed")
            continue
        c.execute("DELETE FROM cloud_machine_codes WHERE bot=?", (key,))
        c.execute("DELETE FROM cloud_machine_enrollment_failures WHERE bot=?", (key,))
        c.execute("DELETE FROM registry_metadata WHERE key IN (?,?)", (MOVED_KEY + key, CM.REPLACES_KEY + key))
        c.execute("DELETE FROM cloud_machines WHERE bot=?", (key,))
        CM.H.event(c, CM.H.TICO_ACTOR, "cloud_machine.base_removed", key, {})
