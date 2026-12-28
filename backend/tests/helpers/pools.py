"""Pools of enrolled computers, what each reports and which agents it hosts."""

import time

from backend import hubdb_pools as pools
from backend import performance
from backend.store import H, encode
from backend.tests.helpers.api import assign, runner
from backend.tests.helpers.compute_pool import heartbeat

GB = 1024**3


def pool(api, name="Production", **fields):
    with api.app.state.store.transaction() as c:
        pid = pools.create(c, name, None)["id"]
        if fields:
            pools.update(c, pid, fields)
        return pid


def report(api, r, free, *bots, installed=True, state="idle"):
    tools = {
        name: {"installed": installed, "state": state}
        for name in ("fake", "hermes", "pi", "codex", "claude", "claude-code")
    }
    doc = dict(
        schema_version=1,
        isolated=True,
        harnesses=tools,
        runtimes=tools,
        disk=dict(total_bytes=100 * 1024**3, free_bytes=free * 1024**3),
        bots={bot: {"published": True} for bot in bots},
    )
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET readiness=?,last_seen_at=? WHERE runner_id=?",
            (encode(doc), H.now(), r["runner_id"]),
        )


def add(api, pid, free=70, paid=None):
    r = paid or runner(api, label="BYO")
    heartbeat(api, r, bots={})
    report(api, r, free)
    with api.app.state.store.transaction() as c:
        if pools.add(c, pid, r["runner_id"], "human:ana")["tier"]:
            # A Pool that rents nothing empties a machine at once, so one given a machine here rents that many.
            c.execute(
                "UPDATE compute_pools SET tico_machines_mode='fixed',tico_machines_count=(SELECT count(*) "
                "FROM compute_pool_members WHERE pool_id=?1 AND tier=1) WHERE id=?1 AND tico_machines_mode='off'",
                (pid,),
            )
    return r


def host(api, pid, r, *bots):
    for bot in bots:
        assign(api, r, bot)
        with api.app.state.store.transaction() as c:
            pools.set_bot(c, bot, pid, "human:ana")


def where(api, bot="ops"):
    with api.app.state.store.read() as c:
        return c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()[0]


def away(api, r, seconds):
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE runner_states SET last_seen_at=? WHERE runner_id=?",
            (H.shift(H.now(), seconds=-seconds), r["runner_id"]),
        )


def sample(api, r, *, free_disk=100, used=4, cpu=5, turns=0, at=None):
    """The computer's newest reading: 16 GB of memory and a 200 GB disk."""
    at = int(time.time() if at is None else at)
    minute = at // 60 * 60
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runners SET performance='on' WHERE id=?", (r["runner_id"],))
        c.execute(
            """INSERT OR REPLACE INTO perf_points(runner_id,span,created_at,n,cpu,cpu_max,disk_free,disk_total)
            VALUES(?,?,?,1,?,?,?,?)""",
            (r["runner_id"], performance.MINUTE, minute, cpu, cpu, free_disk * GB, 200 * GB),
        )
        c.execute(
            """INSERT OR REPLACE INTO runner_load_samples
            (runner_id,created_at,sampled_at,cpu_pct,mem_used,mem_total,running_turns) VALUES(?,?,?,?,?,?,?)""",
            (r["runner_id"], minute, at, cpu, used * GB, 16 * GB, turns),
        )
