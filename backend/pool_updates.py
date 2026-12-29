"""Serialize planned updates in a Pool. Both ways of asking for a release are reads.

Choose the next computer in the heartbeat's write transaction. Remember the choice through
a restart and a change of server release. A fresh report that the updater is still settling
holds the place even when it already runs the new release.
"""

from . import releases, runner_online
from .store import H

RESTART_GRACE = 10 * 60
DRAINING = ("waiting", "updating")
DEFERRED = ("blocked", "failed", "rolled_back", "pinned")


def _place(c, rid):
    return c.execute(
        """SELECT m.pool_id, k.value AS holder FROM compute_pool_members m
        LEFT JOIN registry_metadata k ON k.key='pool-update:' || m.pool_id WHERE m.runner_id=?""",
        (rid,),
    ).fetchone()


def _planned(row, server, kind=""):
    from . import runner_versions as versions

    return (
        releases.parse(row["release"])
        and versions.outdated(row["release"], server)
        and not versions.incompatible(row["release"], server)
        and not versions.through(row, server, kind)
        and not versions.held(row, server, kind)
    )


def _grant(rid, release):
    # After a successful upgrade the previous holder must earn its next turn again.
    return f"{rid}/{release}"


def _busy(c, rid):
    # A single long-running bot alone still gets the ordinary update. Avoid stopping
    # all starts behind it when the same computer is also serving other work.
    live = c.execute(
        "SELECT 1 FROM attempts WHERE runner_id=? AND state IN ('leased','running') AND lease_until>? LIMIT 2",
        (rid, H.now()),
    ).fetchall()
    if len(live) != 1:
        return bool(live)
    return bool(
        c.execute(
            """SELECT 1 FROM assignments a JOIN jobs j ON j.bot_id=a.bot
            WHERE a.runner_id=? AND j.state='queued' AND j.held=0 LIMIT 1""",
            (rid,),
        ).fetchone()
    )


def wait(c, rid, row, server, kind):
    # Never delay a required compatibility update or cancel an update already in flight.
    if row["update_state"] in DRAINING or not _planned(row, server, kind):
        return False
    place = _place(c, rid)
    return bool(place and place["holder"] != _grant(rid, row["release"]))


def heartbeat(c, rid, release):
    from . import events, runner_versions as versions

    server = releases.version()
    if not releases.parse(release) or not versions.outdated(release, server) or versions.incompatible(release, server):
        return
    place = _place(c, rid)
    if not place:
        return
    # A lost worker gets time to reboot. After the grace period it cannot stall the rest
    # of the Pool forever. Its next planned update needs a new turn.
    peers = [
        dict(r)
        for r in c.execute(
            """SELECT v.runner_id,v.release,v.kind,v.update_state,v.reported_at,e.entry,s.last_seen_at,
                v.outdated_for,v.outdated_since,s.restart_requested_at,s.restart_since
            FROM compute_pool_members m JOIN runners_with_state s ON s.id=m.runner_id
            JOIN runner_versions v ON v.runner_id=m.runner_id LEFT JOIN runner_entries e ON e.runner_id=m.runner_id
            WHERE m.pool_id=? AND s.revoked_at IS NULL AND (v.reported_at>? OR s.last_seen_at>?)""",
            (place["pool_id"], H.shift(H.now(), seconds=-RESTART_GRACE), runner_online.cutoff()),
        )
    ]
    if any(p["update_state"] in DRAINING for p in peers):
        return
    candidates = [p for p in peers if p["update_state"] not in DEFERRED and _planned(p, server)]
    if any(_grant(p["runner_id"], p["release"]) == place["holder"] for p in candidates):
        return
    here = next((p for p in candidates if p["runner_id"] == rid), None)
    if not here:
        return
    # A compatible update can wait for the queue to ease until the usual owner
    # notification. A direct restart request does not wait for a quieter queue.
    since = here["outdated_since"] if here["outdated_for"] == server else None
    # Delivery clears the request, even if another member still owns the update.
    # The worker reports restart_since while it waits for its live turns to finish.
    restarting = here["restart_requested_at"] or here["restart_since"]
    if not restarting and (not since or H.shift(since, seconds=versions.NUDGE_AFTER_S) > H.now()):
        if _busy(c, rid):
            return
    changed = c.execute(
        """INSERT INTO registry_metadata(key,value) VALUES(?,?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE value IS NOT excluded.value""",
        ("pool-update:" + place["pool_id"], _grant(rid, release)),
    )
    if changed.rowcount:
        # A sync makes even a connected runner ask for desired again instead of trusting its stream's old release.
        events.tell_runners(c, "assignments", "SELECT ? AS rid", (rid,))
