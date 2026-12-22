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


def wait(c, rid, row, server, kind):
    # Never delay a required compatibility update or cancel an update already in flight.
    if row["update_state"] in DRAINING or not _planned(row, server, kind):
        return False
    place = _place(c, rid)
    return bool(place and place["holder"] != rid)


def heartbeat(c, rid, release):
    from . import runner_versions as versions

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
            """SELECT v.runner_id,v.release,v.kind,v.update_state,v.reported_at,e.entry,s.last_seen_at
            FROM compute_pool_members m JOIN runners_with_state s ON s.id=m.runner_id
            JOIN runner_versions v ON v.runner_id=m.runner_id LEFT JOIN runner_entries e ON e.runner_id=m.runner_id
            WHERE m.pool_id=? AND s.revoked_at IS NULL AND (v.reported_at>? OR s.last_seen_at>?)""",
            (place["pool_id"], H.shift(H.now(), seconds=-RESTART_GRACE), runner_online.cutoff()),
        )
    ]
    if any(p["update_state"] in DRAINING for p in peers):
        return
    candidates = {p["runner_id"] for p in peers if p["update_state"] not in DEFERRED and _planned(p, server)}
    if place["holder"] in candidates or rid not in candidates:
        return
    c.execute(
        """INSERT INTO registry_metadata(key,value) VALUES(?,?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
        ("pool-update:" + place["pool_id"], rid),
    )
