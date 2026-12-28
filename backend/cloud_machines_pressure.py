"""How hard the company's cloud pool works, hour by hour, for the last week: the ledger auto-Base scaling and the pool
view read (`ledger`). Observe only: nothing here changes what runs where.

The manager takes one reading a minute (`Manager.pressure`) and adds it to the hour's bucket in registry_metadata
`cloud-pool-pressure`, a JSON list of at most HOURS buckets, oldest first:

    {"h": epoch hour, "sat": minutes, "ovf": VM-minutes, "ovb": VM-minutes, "peak": turns}

- `sat`: minutes in which some queued job had already waited BURST_WAIT on its Base (`compute_pool.base_saturated`,
  or the overflow scaler's own wait).
- `ovf`: overflow machines running, summed over the hour's minutes; `ovb`: those of them with a turn or a guest
  (`cloud_machines.burst_work`).
- `peak`: the most turns leased or running at once in the hour on the Pool's computers, overflow included.

A quiet minute changes no bucket and writes nothing, and an hour with nothing in it has no bucket: an idle company's
ledger never opens a write. A week of buckets is about 9 KB.

`cloud-pool-pressure-since` is the hour the ledger began, written once: a ledger kept for days with nothing in it is a
quiet one, and a new one is not (`since`).
"""

import json
from typing import Any

KEY = "cloud-pool-pressure"
SINCE_KEY = "cloud-pool-pressure-since"  # the epoch hour the ledger began (`since`)
HOURS = 168  # a week of hourly buckets
SAMPLE_S = 60  # one reading a minute
FIELDS = ("sat", "ovf", "ovb", "peak")

OVERFLOW_SQL = "SELECT runner_id FROM cloud_machines WHERE bot GLOB '_burst:[0-9]*' AND state='running'"
# Turns out on any of the company's cloud machines: attempts_runner_state per machine, a row per cloud machine at most.
TURNS_SQL = (
    "SELECT count(*) FROM cloud_machines m JOIN attempts a ON a.runner_id=m.runner_id "
    "AND a.state IN ('leased','running') WHERE m.runner_id IS NOT NULL"
)


def _CM() -> Any:
    from . import cloud_machines

    return cloud_machines


def scoped(key: str, pid: str):
    return key if pid == "default" else f"{key}:{pid}"


def _stored(c: Any, pid: str = "default") -> list[dict[str, int]]:
    """The stored buckets, oldest first; anything unreadable is left out."""
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (scoped(KEY, pid),)).fetchone()
    try:
        raw = json.loads(found[0]) if found else []
    except (TypeError, ValueError):
        raw = []
    out: dict[int, dict[str, int]] = {}
    for bucket in raw if isinstance(raw, list) else []:
        if not isinstance(bucket, dict):
            continue
        values = {k: bucket.get(k) for k in ("h", *FIELDS)}
        if all(type(v) is int and v >= 0 for v in values.values()):
            out[values["h"]] = values
    return [out[h] for h in sorted(out)]


def ledger(c: Any, at: float | None = None, pid: str = "default") -> list[dict[str, int]]:
    """The buckets of the last HOURS hours up to `at` (now), oldest first. An hour with no bucket had no pressure."""
    hour = int((_CM().now() if at is None else at) // 3600)
    return [b for b in _stored(c, pid) if hour - HOURS < b["h"] <= hour]


def week(c: Any, pid: str) -> dict[str, int]:
    """The ledger in four numbers, for `tico pool show`."""
    buckets = ledger(c, pid=pid)
    return {
        "waiting_minutes": sum(b["sat"] for b in buckets),
        "overflow_minutes": sum(b["ovf"] for b in buckets),
        "overflow_busy_minutes": sum(b["ovb"] for b in buckets),
        "peak_turns": max((b["peak"] for b in buckets), default=0),
    }


def since(c: Any, pid: str = "default") -> int | None:
    """The epoch hour the ledger began keeping readings, or None before its first."""
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (scoped(SINCE_KEY, pid),)).fetchone()
    try:
        hour = json.loads(found[0]) if found else None
    except (TypeError, ValueError):
        hour = None
    return hour if type(hour) is int and hour >= 0 else None


def begin(c: Any, at: float, pid: str = "default") -> None:
    """Record when the ledger began, once: its oldest bucket's hour, else `at`'s. Called in a write transaction."""
    if since(c, pid) is not None:
        return
    buckets = _stored(c, pid)
    hour = min([int(at // 3600), *(b["h"] for b in buckets)])
    _CM().put_meta(c, scoped(SINCE_KEY, pid), json.dumps(hour))


def queued_at_capacity(c, at, execution):
    """A BYO-only Pool can have waiting work even when no overflow computer polls for it."""
    from . import org_turns, start_places
    from .models import Claim
    from .lifecycle import claim_message_sql

    CM = _CM()
    cutoff = CM.stamp(at - CM.BURST_WAIT)
    rows = c.execute(
        f"""SELECT DISTINCT x.pool_id,r.id,r.capacity,r.turns_at_once,j.bot_id
        FROM jobs j JOIN messages m ON m.id=j.message_id JOIN bot_pools b ON b.bot=j.bot_id
        JOIN assignments a ON a.bot=b.bot JOIN compute_pool_members x ON x.runner_id=a.runner_id AND x.pool_id=b.pool_id
        JOIN runners_with_state r ON r.id=x.runner_id WHERE j.state='queued' AND j.held=0 AND j.created_at<=?
        AND x.draining=0 AND r.revoked_at IS NULL AND r.last_seen_at>? AND {claim_message_sql()}""",
        (cutoff, CM.runner_online.cutoff()),
    )
    # Only a full computer needs the claim's read-only check. Age alone would
    # count a snooze, an occupied session or a provider hold as a missing worker.
    full = {}
    busy = {}
    for row in rows:
        rid = row["id"]
        if rid not in busy:
            # A paused computer is not a full one: its work waits for a person, and more computers would not help it.
            # The place kept for a person's message is not room for the rest of the queue.
            busy[rid] = not start_places.paused(row) and sum(
                start_places.held(c, rid).values()
            ) >= start_places.routine_limit(row)
        if busy[rid]:
            full.setdefault((row["pool_id"], rid), set()).add(row["bot_id"])
    if not full or org_turns.admission(c)["at_stop"]:
        return set()
    saturated = set()
    for (pid, rid), bots in full.items():
        if pid in saturated or execution.claim_runner_status(c, rid)[0]:
            continue
        runner = c.execute("SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (rid,)).fetchone()
        people_wait = runner and sum(start_places.held(c, rid).values()) >= start_places.turn_limit(runner)
        job = runner and execution._candidate(
            c,
            Claim(),
            runner,
            None,
            False,
            None,
            (),
            rid,
            eligible=bots,
            # A person's message can still take the place kept for one: only a computer with none left holds it.
            accept=lambda job, people_wait=people_wait: (
                job
                if job["created_at"] <= cutoff and (people_wait or not start_places.from_person(c, job["id"]))
                else None
            ),
        )
        if job:
            saturated.add(pid)
    return saturated


def reading(c: Any, saturated: bool, pid: str = "default") -> dict[str, int]:
    """This minute's reading: `saturated` is whether a queued job has waited BURST_WAIT on its Base."""
    CM = _CM()
    running = [
        r[0]
        for r in c.execute(
            OVERFLOW_SQL
            + """
        AND coalesce((SELECT pool_id FROM cloud_machine_pools p WHERE p.bot=cloud_machines.bot),'default')=?""",
            (pid,),
        )
    ]
    peak = c.execute(
        """SELECT count(*) FROM attempts a JOIN bot_pools b ON b.bot=a.bot_id
        WHERE b.pool_id=? AND a.state IN ('leased','running') AND (EXISTS
        (SELECT 1 FROM compute_pool_members m WHERE m.runner_id=a.runner_id AND m.pool_id=b.pool_id)
        OR EXISTS (SELECT 1 FROM burst_guests g WHERE g.bot=a.bot_id AND g.runner_id=a.runner_id))""",
        (pid,),
    ).fetchone()[0]
    if pid == "default" and not c.execute("SELECT 1 FROM compute_pools").fetchone():
        peak = c.execute(TURNS_SQL).fetchone()[0]
    return {
        "sat": int(saturated),
        "ovf": len(running),
        "ovb": sum(1 for runner_id in running if CM.burst_work(c, runner_id)),
        "peak": peak,
    }


def merged(buckets: list[dict[str, int]], now: dict[str, int], at: float) -> list[dict[str, int]] | None:
    """`buckets` with reading `now` added to `at`'s hour and hours past the week dropped, or None when the reading
    changes nothing (a quiet minute, or a peak no higher than the hour's)."""
    hour = int(at // 3600)
    current = next((b for b in buckets if b["h"] == hour), None)
    base = current or {"h": hour, "sat": 0, "ovf": 0, "ovb": 0, "peak": 0}
    added = {
        "h": hour,
        "sat": base["sat"] + now["sat"],
        "ovf": base["ovf"] + now["ovf"],
        "ovb": base["ovb"] + now["ovb"],
        "peak": max(base["peak"], now["peak"]),
    }
    if added == base:
        return None
    kept = [b for b in buckets if hour - HOURS < b["h"] < hour] + [added]
    return kept[-HOURS:]


def record(c: Any, now: dict[str, int], at: float, pid: str = "default") -> bool:
    """Add reading `now` to the ledger; whether that wrote. Called in a write transaction."""
    changed = merged(_stored(c, pid), now, at)
    if changed is None:
        return False
    _CM().put_meta(c, scoped(KEY, pid), json.dumps(changed, separators=(",", ":")))
    return True
