"""Maintenance step: Update. Queues every bot whose update has gone stale, from START_HOUR Pacific.

The step builds `update_queue` (updates.build_queue): every bot due on its own cadence (`updates.due_bots`) and not
already queued gets a request. The pump (`updates.dispatch`, scheduler.py's tick) queues the same way on its own while
this step is on and sends them one at a time: the step returns `pending` while any of today's requests is queued or out
(`updates.cycle_done`). Maintenance completes the pending step once the queue drains.
"""

from .. import updates
from ..store import H


def _result(status, reason, checked=0, found=0, details=None):
    return {
        "status": status,
        "reason": reason,
        "checked": checked,
        "found": found,
        "woke": 0,
        "cost_usd": 0.0,
        "details": details or {},
    }


def _at(ctx):
    """The step's clock. PR1's ctx carries `now` as an H.now() string; a datetime is taken as it is (a test's clock)."""
    now = ctx.get("now")
    return H.parse_ts(now) if isinstance(now, str) else now


def run(c, ctx):
    """Queue the due bots (from START_HOUR); `pending` while the pump sends their requests.

    `c` is PR1's pooled read connection and is not written to. The cycle's queue is built on one write transaction
    (ctx["store"])."""
    local = updates.local_now(_at(ctx))
    if local.hour < updates.START_HOUR:
        return _result("skipped", f"before {updates.START_HOUR:02d}:00 Pacific: today's cycle has not started")
    with ctx["store"].transaction() as tx:
        return _cycle(tx, ctx, local)


def _cycle(c, ctx, local):
    day = local.date().isoformat()
    built = updates.build_queue(c, day)
    c.execute("UPDATE update_queue SET run_id=? WHERE day=? AND run_id IS NULL", (ctx["run_id"], day))
    # Pending while any of today's requests is queued or out: the pump sends the queued ones and settles the ones out.
    open_ = c.execute(
        "SELECT count(*) FROM update_queue WHERE day=? AND state IN ('queued','sent')", (day,)
    ).fetchone()[0]
    return _result(
        "ran" if updates.cycle_done(c, day) else "pending",
        f"today's update cycle: {built} asked, {open_} requests queued or out",
        checked=built,
        found=built,
        details={"day": day, "built": built, "open": open_},
    )
