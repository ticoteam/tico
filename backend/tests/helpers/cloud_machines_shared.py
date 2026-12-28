"""Shared Base test helpers for multi-Base and autoscale cloud machine tests."""

import json

from backend import cloud_machines as CM, hubdb_pools, pool_scheduler
from backend.store import H
from backend.tests.helpers.cloud_machines import adopt, reported
from backend.tests.helpers.api import assign, runner

GB = 1024**3
LOOKS = ("up", "down", "gentle")  # every slower look (`Manager.base_looks`)


def base_computer(cloud, key, free_gb, published=(), hq=False):
    """Shared Base `key` running on an enrolled computer whose disk has `free_gb` of 100 GB free and on which these
    bots' checkouts are published; returns the computer's enrollment answer. `hq`: HQ lists its machine too."""
    computer = runner(cloud.api, label=key)
    reported(cloud, computer)
    with cloud.store.transaction() as c:
        CM.ensure_shared(c, key)
        CM.save(c, key, runner_id=computer["runner_id"], machine_id="m-" + key, state="running")
        slot = c.execute("SELECT pool_id FROM cloud_machine_pools WHERE bot=?", (key,)).fetchone()
        if pid := slot[0] if slot else default_pool(c):
            hubdb_pools.add(c, pid, computer["runner_id"], H.TICO_ACTOR)
    if hq:
        cloud.hq.machines["m-" + key] = {
            **{"cost_month_usd": 0.0, "starts_month": 1, "last_error": "", "pending": None, "stopped_at": None},
            **{"id": "m-" + key, "key": key, "size": "large", "state": "running", "started_at": H.now()},
        }
    disk(cloud, computer, free_gb, published)
    return computer


def default_pool(c):
    found = c.execute("SELECT id FROM compute_pools WHERE id='default'").fetchone()
    return found and found[0]


def disk(cloud, computer, free_gb, published=()):
    tools = {name: {"installed": True, "state": "idle"} for name in ("fake", "hermes", "claude", "claude-code")}
    with cloud.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET readiness=? WHERE runner_id=?",
            (
                json.dumps(
                    {
                        "schema_version": 1,
                        "harnesses": tools,
                        "runtimes": tools,
                        "disk": {"free_bytes": free_gb * GB, "total_bytes": 100 * GB},
                        "bots": {bot: {"ready": True, "published": True} for bot in published},
                    }
                ),
                computer["runner_id"],
            ),
        )


def on_base(cloud, computer, *bots):
    """These bots set to a shared machine and assigned to Base `computer`."""
    for bot in bots:
        adopt(cloud, bot, "shared")
        with cloud.store.read() as c:
            now = c.execute("SELECT generation FROM assignments WHERE bot=?", (bot,)).fetchone()
        assign(cloud.api, computer, bot, generation=now[0] if now else 0)
        with cloud.store.transaction() as c:
            hubdb_pools.join_base(c, bot, CM.base_of(c, computer["runner_id"]))


def balance(cloud):
    with cloud.store.transaction() as c:
        pool_scheduler.balance(c, cloud.execution, cloud.at[0], LOOKS, True)


class Refused(Exception):
    pass


def wanted(cloud, looks=LOOKS):
    """Whether that look would write: its run on the snapshot was refused one, and the run that would is stopped."""

    def look(c):
        if not c.execute("PRAGMA query_only").fetchone()[0]:
            raise Refused
        pool_scheduler.balance(c, cloud.execution, cloud.at[0], looks, True)

    try:
        cloud.store.write_if_due(look)
    except Refused:
        return True
    return False


def bases_of(cloud, *bots):
    return {bot: cloud.row(bot)["base"] or CM.SHARED for bot in bots}
