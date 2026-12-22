"""Replay one round of ordered placement on a fresh copy of a hub database.

Run python -m backend.compute_shadow SNAPSHOT POOL [--order KEY ...].
Save the JSON. Run again on a later copy with --compare SAVED_JSON to see actual starts.
The estimate uses conservative build slots and today's bot eligibility. It never
claims, prepares, moves or rents. No snapshot proves a continuous rental wait.
"""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from . import compute_order, compute_pool, hubdb_pools, org_turns, plan_exits, pool_preview
from .auth import Auth
from .cloud_machines_manager import Manager
from .config import Settings
from .execution import Execution, capability_set
from .store import H


def shadow(c, executor, pool_ref, order=None):
    sampled_at = H.now()
    pool = hubdb_pools.find(c, pool_ref)
    entries, fleet = compute_order.project(c, pool, order)
    workers = {m["id"]: m for m in fleet.values() if m["id"]}
    remaining = {}
    for entry in entries:
        if rid := entry.get("runner_id"):
            slots, reason = pool_preview.room(c, workers[rid])
            entry.update(slots=slots, limiting_factor=reason)
            remaining[rid] = slots
    company = org_turns.admission(c)
    free = max(0, company["stop"] - company["in_use"])
    demand = compute_pool.Demand(c)
    borrow = (
        pool["burst_enabled"] and plan_exits.stored_flags(c, compute_pool.SETTING).get(compute_pool.SETTING) == "true"
    )

    def eligible(rid, job):
        worker = workers[rid]
        if rid == job["runner_id"]:
            return Manager.free_slot(c, executor, worker, job)
        if (
            not borrow
            or not (
                worker["doc"].get("isolated") is True
                or worker["doc"].get("trust") == "cloud_machine"
                and worker["tier"] == 1
            )
            or compute_pool.PREPARATION not in capability_set(worker["capabilities"])
        ):
            return False
        if compute_pool.slot_admission(c, executor, worker, burst=True) is not False:
            return False
        return (
            compute_pool.candidate(c, executor, worker, job=dict(job), demand=demand, company_paid=True, open_slot=True)
            is not None
        )

    jobs = c.execute(
        """SELECT j.id,j.bot_id,j.created_at,a.runner_id,a.generation,
        (SELECT max(started_at) FROM attempts WHERE job_id=j.id) AS last_start FROM jobs j
        JOIN bot_pools p ON p.bot=j.bot_id LEFT JOIN assignments a ON a.bot=j.bot_id
        WHERE p.pool_id=? AND j.state='queued' AND j.held=0 ORDER BY j.created_at,j.id LIMIT ?""",
        (pool["id"], pool_preview.WINDOW + 1),
    ).fetchall()
    rows = []
    placed = set()
    for job in jobs[: pool_preview.WINDOW]:
        bot, home = job["bot_id"], job["runner_id"]
        row = dict(
            job=job["id"],
            queued_at=job["created_at"],
            home=home,
            generation=job["generation"],
            last_start=job["last_start"],
            destination=None,
        )
        rows.append(row)
        # One proposed start per bot. Later turns need a new view of its lanes and assignment.
        if bot in placed:
            row["reason"] = "next_round"
        elif home not in workers:
            row["reason"] = "outside_warm_fleet" if home else "unassigned"
        elif not free:
            row["reason"] = "company_limit"
        else:
            dest, skipped = compute_order.pick(entries, remaining, job, eligible)
            row.update(destination=dest, skipped=skipped)
            if dest:
                row["reason"] = "home" if dest == home else "would_prepare"
                placed.add(bot)
                free -= 1
            else:
                row["reason"] = "no_warm_match"
    return dict(
        mode="shadow",
        sampled_at=sampled_at,
        pool_id=pool["id"],
        entries=entries,
        jobs=rows,
        more=len(jobs) > pool_preview.WINDOW,
    )


def snapshot(path):
    c = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA query_only=ON")
    c.execute("BEGIN")
    return c


def compare(c, pool_ref, report):
    """Keep the original decisions. Replaying an old snapshot now would mark its runners offline."""
    if report["pool_id"] != hubdb_pools.find(c, pool_ref)["id"] or report["mode"] != "shadow":
        raise ValueError("Expected a shadow report for this Pool")
    for row in report["jobs"]:
        actual = c.execute(
            """SELECT runner_id,started_at FROM attempts WHERE job_id=? AND started_at>?
            ORDER BY started_at,id LIMIT 1""",
            (row["job"], row["last_start"] or ""),
        ).fetchone()
        row["observed_runner"] = actual["runner_id"] if actual else None
        row["started_at"] = actual["started_at"] if actual else None
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("pool")
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--order", nargs="+")
    options.add_argument("--compare", type=Path)
    args = parser.parse_args()
    with closing(snapshot(args.snapshot)) as c:
        if args.compare:
            report = compare(c, args.pool, json.loads(args.compare.read_text()))
        else:
            store = SimpleNamespace(settings=Settings(db_path=args.snapshot))
            report = shadow(c, Execution(store, Auth(store)), args.pool, args.order)
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
