"""Clean up: pruning (docs/maintenance.md, plan 2.2).
These are the retention sweeps the hourly cleanup block of backend/scheduler.py ran, the VACUUM that gives their pages back, and the run history past 30 days.

Deadline work stays in the engine on its own cadence (scheduler.py): support triage, screening, webhook auto-disable,
approval expiry and the finance sweep. No model, and no customer tokens.
"""

import logging
import sqlite3

from ..store import (
    H,
    delete_where,
    reclaim_free_pages,
    sweep_credential_uses,
    sweep_deltas,
    sweep_events,
    sweep_idempotency,
    sweep_tokens,
)

RUN_HISTORY_DAYS = 30
LOG = logging.getLogger("tico.maintenance")


def _prune_history(c, now):
    """Maintenance's own history: the runs past RUN_HISTORY_DAYS, with their step rows. A live run is never pruned."""
    cutoff = H.shift(now, days=-RUN_HISTORY_DAYS)
    c.execute(
        "DELETE FROM maintenance_run_steps WHERE maintenance_run_id IN (SELECT id FROM maintenance_runs "
        "WHERE started_at<? AND finished_at IS NOT NULL)",
        (cutoff,),
    )
    c.execute("DELETE FROM maintenance_runs WHERE started_at<? AND finished_at IS NOT NULL", (cutoff,))


def _prune_service_health(c, now):
    # A duplicate is not a failure (batch_work.isolated); rows an older server wrote for one go.
    c.execute(
        "DELETE FROM service_health WHERE service LIKE 'background:%' AND "
        "julianday(json_extract(detail,'$.failed_at')) < julianday(?) - 30",
        (now,),
    )
    c.execute("DELETE FROM service_health WHERE service LIKE 'background:%' AND last_error LIKE '%: duplicate: %'")


# In parentheses: `delete_where` adds a condition of its own beside it.
_ORPHAN_PLAN_EXIT = (
    "((kind='attempt' AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.id=plan_exit_bindings.ref_id)) OR "
    "(kind='connect' AND NOT EXISTS "
    "(SELECT 1 FROM subscription_connects s WHERE s.login_id=plan_exit_bindings.ref_id)))"
)


def _prune_plan_exits(store):
    """Plan exit bindings whose run or connect is gone; returns the count. A finished run keeps its own: it can still
    substantiate a delayed usage report. The orphans are found outside the write lock and deleted in short batches."""
    return delete_where(store, "plan_exit_bindings", _ORPHAN_PLAN_EXIT, ())


def run(c, ctx):
    store, now = ctx["store"], ctx["now"]
    from .. import api_tools, automations, events, flight, limits, performance, presence, rules, triggers
    from .. import channel_hooks
    from .. import inbox_rewrite
    from .. import webhook_delivery
    from .. import system_routines as SR

    # Each retention class is its own short write: they share nothing, and one transaction over all of them held the
    # writer for the sum of their deletes after a backlog (downtime, an upgrade).
    for prune in (
        _prune_service_health,
        lambda tx, now: SR.prune(tx),  # each system job keeps its last runs
        lambda tx, now: rules.prune_events(tx),  # the webhook rules' repeat ledger keeps 30 days
        _prune_history,
        presence.sweep,
        lambda tx, now: channel_hooks.calendar().purge_cancelled(tx, now),  # cancelled calendar events keep 90 days
    ):
        with store.transaction() as tx:
            prune(tx, now)
    _prune_plan_exits(store)
    webhook_delivery.prune(store, now)  # outgoing webhooks: events and finished sends keep a month, in short batches
    limits.prune(store, limits.ms(now))  # rate limit hits keep 31 days, past the longest window, in short batches
    sweep_idempotency(store, now)
    sweep_deltas(store, now)  # finished runs' streamed text pieces keep a day
    sweep_tokens(store, now)  # finished runs' token rows keep a week
    sweep_events(store, now)  # bookkeeping events keep 7 or 30 days
    sweep_credential_uses(store, now)  # old credential use rows to one per USE_WINDOW a pass
    api_tools.sweep(store, now)  # tool calls and checks keep 90 days
    automations.prune(store, now)  # automation runs: step detail keeps 30 days, in short batches
    at = H.parse_ts(now).timestamp()
    inbox_rewrite.prune_kept(store, at)  # kept inbox rewrites expire after 7 days, in short batches
    reclaim_free_pages(store)  # the pages those sweeps freed go back to the disk
    events.sweep(store, now)  # live events keep a day
    triggers.sweep(store, now)  # webhook bodies keep their trigger's days, delivery ids 30
    performance.sweep(store, at)  # computers' minutes become ten-minute points
    details = {}
    try:
        flight.sweep(store, at)  # the flight recorder's minutes become hours, in its own disposable file
    except (sqlite3.Error, OSError) as exc:  # that file's trouble is not the server database's: the rest has run
        LOG.warning("Flight recorder sweep skipped: %s", type(exc).__name__)
        details["flight"] = f"not swept: {type(exc).__name__}"
    return {
        "status": "ran",
        "reason": "Done",
        "checked": 0,
        "found": 0,
        "woke": 0,
        "cost_usd": 0.0,
        "details": details,
    }
