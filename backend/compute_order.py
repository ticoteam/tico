"""Project today's Pool onto an ordered list, without changing membership or policy."""

from . import cloud_machines as CM, compute_pool, hubdb_pools, hybrid_cloud, pool_scheduler


def project(c, pool, order=None):
    """Identify shared Bases by their stable machine keys, including those awaiting enrollment."""
    pid = pool["id"]
    fleet = pool_scheduler.fleet(c, pid, CM.now())
    by_runner = {m["id"]: key for key, m in fleet.items() if m["id"]}
    keys = [by_runner[r["runner_id"]] for r in hubdb_pools.members(c, pid) if r["runner_id"] in by_runner]
    keys.extend(sorted(fleet.keys() - set(keys)))
    if order is not None:
        order = list(order)
        if sorted(order) != sorted(keys):
            raise ValueError("Order must name every machine in this Pool exactly once")
        keys = order
    entries = [dict(entry_id=key, runner_id=fleet[key]["id"]) for key in keys]
    if pool["burst_enabled"] and compute_pool.autoscale(c):
        entries.append(
            dict(
                entry_id="provider:boat",
                provider_id="boat",
                profile=CM.BURST_SIZE,
                wait_seconds=CM.BURST_WAIT,
                policy_held=hybrid_cloud.paused(c)
                or not CM.offered(c)
                or CM.cloud_access.locked(c)
                or CM.cloud_access.frozen(c)
                or CM.now() < (CM.meta_float(c, CM.BURST_NEXT) or 0),
            )
        )
    return entries, fleet


def pick(entries, remaining, job, eligible):
    """Debit just the first eligible warm machine. A provider entry never represents free capacity."""
    skipped = {}
    for entry in entries:
        rid = entry.get("runner_id")
        if not rid:
            continue
        if remaining[rid] <= 0:
            skipped[rid] = "no_room"
        elif not eligible(rid, job):
            skipped[rid] = "ineligible"
        else:
            remaining[rid] -= 1
            return rid, skipped
    return None, skipped
