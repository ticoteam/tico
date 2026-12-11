"""How hard the company's cloud pool works, hour by hour, for the last week: the ledger auto-Base scaling and the pool
view read (`ledger`). Observe only: nothing here changes what runs where.

The manager takes one reading a minute (`Manager.pressure`) and adds it to the hour's bucket in registry_metadata
`cloud-pool-pressure`, a JSON list of at most HOURS buckets, oldest first:

    {"h": epoch hour, "sat": minutes, "ovf": VM-minutes, "ovb": VM-minutes, "peak": turns}

- `sat`: minutes in which some queued job had already waited BURST_WAIT on its Base (`compute_pool.base_saturated`,
  or the overflow scaler's own wait).
- `ovf`: overflow machines running, summed over the hour's minutes; `ovb`: those of them with a turn or a guest
  (`cloud_machines.burst_work`).
- `peak`: the most turns leased or running at once on the company's cloud machines in the hour.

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


def _stored(c: Any) -> list[dict[str, int]]:
    """The stored buckets, oldest first; anything unreadable is left out."""
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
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


def ledger(c: Any, at: float | None = None) -> list[dict[str, int]]:
    """The buckets of the last HOURS hours up to `at` (now), oldest first. An hour with no bucket had no pressure."""
    hour = int((_CM().now() if at is None else at) // 3600)
    return [b for b in _stored(c) if hour - HOURS < b["h"] <= hour]


def since(c: Any) -> int | None:
    """The epoch hour the ledger began keeping readings, or None before its first."""
    found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (SINCE_KEY,)).fetchone()
    try:
        hour = json.loads(found[0]) if found else None
    except (TypeError, ValueError):
        hour = None
    return hour if type(hour) is int and hour >= 0 else None


def begin(c: Any, at: float) -> None:
    """Record when the ledger began, once: its oldest bucket's hour, else `at`'s. Called in a write transaction."""
    if since(c) is not None:
        return
    buckets = _stored(c)
    hour = min([int(at // 3600), *(b["h"] for b in buckets)])
    c.execute(
        "INSERT INTO registry_metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (SINCE_KEY, json.dumps(hour)),
    )


def reading(c: Any, saturated: bool) -> dict[str, int]:
    """This minute's reading: `saturated` is whether a queued job has waited BURST_WAIT on its Base."""
    CM = _CM()
    running = [r[0] for r in c.execute(OVERFLOW_SQL)]
    return {
        "sat": int(saturated),
        "ovf": len(running),
        "ovb": sum(1 for runner_id in running if CM.burst_work(c, runner_id)),
        "peak": c.execute(TURNS_SQL).fetchone()[0],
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


def record(c: Any, now: dict[str, int], at: float) -> bool:
    """Add reading `now` to the ledger; whether that wrote. Called in a write transaction."""
    changed = merged(_stored(c), now, at)
    if changed is None:
        return False
    c.execute(
        "INSERT INTO registry_metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, json.dumps(changed, separators=(",", ":"))),
    )
    return True
