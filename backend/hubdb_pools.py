"""Pool membership and bot intent share the placement transaction."""

import re
from uuid import uuid4

from . import runner_online
from .store import H, Problem

SUMMARY = """SELECT p.*,
    (SELECT count(*) FROM compute_pool_members WHERE pool_id=p.id AND tier=0) AS byo_count,
    (SELECT count(*) FROM compute_pool_members WHERE pool_id=p.id AND tier=1) AS tico_count,
    (SELECT count(*) FROM bot_pools WHERE pool_id=p.id) AS bot_count
    FROM compute_pools p"""


# Set where Tico made the default Pool by itself (`ensure_default`): an agent it puts on a Base there joins that Pool.
OWN_DEFAULT_KEY = "compute-pool-default-by-tico"


def summary(row):
    result = dict(row)
    for key in ("is_default", "always_on", "grow_storage", "burst_enabled"):
        result[key] = bool(result[key])
    return result


def find(c, ref):
    row = c.execute(SUMMARY + " WHERE p.id=? OR p.slug=?", (ref, ref)).fetchone()
    if not row:
        raise Problem("not_found", "Pool not found", 404)
    return summary(row)


def create(c, name, slug, settings=None):
    slug = slug or re.sub("[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug:
        raise Problem("validation", "Give this Pool a slug with letters or digits", 422)
    if c.execute("SELECT 1 FROM compute_pools WHERE slug=? OR id=?", (slug, slug)).fetchone():
        raise Problem("conflict", "Pool slug already taken", 409)
    default = slug == "default"
    now = H.now()
    from . import hybrid_cloud

    # A self-hosted server's Pool borrows cloud machines only once someone turns that on.
    burst = hybrid_cloud.hosted(c, settings)
    c.execute(
        "INSERT INTO compute_pools(id,slug,name,is_default,burst_enabled,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
        (slug if default else str(uuid4()), slug, name, default, burst, now, now),
    )
    return find(c, slug)


def ensure_default(c):
    """The default Pool of a company that has Base 1's row and no Pool yet: it takes over the count, size and pauses the
    company chose, every machine it already has, and the agents on them. A company with any Pool keeps the ones it has."""
    from . import cloud_machines as CM

    if c.execute("SELECT 1 FROM compute_pools LIMIT 1").fetchone():
        return
    create(c, "Default", "default", getattr(c, "settings", None))
    CM.put_meta(c, OWN_DEFAULT_KEY, "1")
    sync_default(c)
    # Those past the count too: the Pool is what empties them.
    c.execute(
        f"""INSERT OR IGNORE INTO cloud_machine_pools(bot,pool_id) SELECT bot,'default' FROM cloud_machines m
        WHERE ({CM.BASE_ROW} OR bot GLOB '_burst:[0-9]*')
        AND (runner_id IS NOT NULL OR create_asked_at IS NOT NULL OR state NOT IN ('none','deleted'))"""
    )
    c.execute(
        f"""INSERT OR IGNORE INTO compute_pool_members(runner_id,pool_id,tier,added_at,added_by)
        SELECT r.id,'default',1,?,? FROM cloud_machines m JOIN runners r ON r.id=m.runner_id
        WHERE r.revoked_at IS NULL AND {CM.BASE_ROW}""",
        (H.now(), H.TICO_ACTOR),
    )
    c.execute(
        """INSERT OR IGNORE INTO bot_pools(bot,pool_id,updated_at,updated_by)
        SELECT m.bot,'default',?,? FROM cloud_machines m JOIN bots b ON b.id=m.bot JOIN assignments a ON a.bot=b.id
        WHERE m.mode='cloud' AND m.placement='shared'""",
        (H.now(), H.TICO_ACTOR),
    )


def join_base(c, bot, key):
    """An agent placed on shared Base `key` joins that Base's Pool, unless it has one: only a Pool's own agents borrow its
    overflow and move off a full or removed Base. In a Pool a person made, or an upgrade filled, who belongs is theirs
    to say, and an agent in none stays on its own."""
    c.execute(
        """INSERT OR IGNORE INTO bot_pools(bot,pool_id,updated_at,updated_by)
        SELECT ?,pool_id,?,? FROM cloud_machine_pools WHERE bot=? AND pool_id='default'
        AND EXISTS (SELECT 1 FROM registry_metadata WHERE key=?)""",
        (bot, H.now(), H.TICO_ACTOR, key, OWN_DEFAULT_KEY),
    )


def update(c, pid, fields):
    fields = {**fields, "updated_at": H.now()}
    c.execute("UPDATE compute_pools SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?", (*fields.values(), pid))


def sync_default(c, mode=None):
    from . import cloud_machines as CM

    if not c.execute("SELECT 1 FROM compute_pools WHERE id='default'").fetchone():
        return
    shared = CM.row(c, CM.SHARED)
    policy = CM.bases_policy(c)
    update(
        c,
        "default",
        dict(
            tico_machines_mode=mode or policy["mode"],
            tico_machines_count=CM.bases(c),
            tico_machines_min=policy["min"],
            tico_machines_size=shared["size"],
            always_on=shared["always_on"],
            pause_minutes=shared["pause_minutes"],
            grow_storage=CM.grows(shared),
        ),
    )
    # Keep mappings for machines still draining, but never adopt another Pool's numbered slots, nor bring back a
    # removed Base by the row it left (only Base 1's stays on purpose): pool_scale makes the slot a new one.
    c.executemany(
        """INSERT OR IGNORE INTO cloud_machine_pools(bot,pool_id)
        SELECT bot,'default' FROM cloud_machines WHERE bot=? AND (bot=? OR state<>'deleted')""",
        [(key, CM.SHARED) for key in CM.due_bases(c)],
    )


def members(c, pid):
    """The Pool's computers. One being emptied (`draining`: removed, or rented by a Pool that rents nothing any more)
    says what still keeps it (`blocked`)."""
    from . import cloud_machines as CM, pool_scheduler

    online = {r["id"] for r in runner_online.online_rows(c)}
    leaving = {m["id"]: m for m in pool_scheduler.fleet(c, pid, CM.now()).values() if m["id"] and m["draining"]}
    return [
        {
            **dict(r),
            "draining": bool(r["draining"]) or r["runner_id"] in leaving,
            "blocked": pool_scheduler.blocked(c, leaving[r["runner_id"]]) if r["runner_id"] in leaving else "",
            "online": r["runner_id"] in online,
        }
        for r in c.execute(
            """SELECT m.runner_id,r.label,r.platform,m.draining,m.tier FROM compute_pool_members m
           JOIN runners r ON r.id=m.runner_id WHERE m.pool_id=? ORDER BY m.tier,m.added_at,m.runner_id""",
            (pid,),
        )
    ]


def computer(c, ref, *, removing=False):
    rows = c.execute(
        "SELECT id,revoked_at FROM runners WHERE id=? OR lower(trim(label))=lower(trim(?)) ORDER BY id=? DESC LIMIT 2",
        (ref, ref, ref),
    ).fetchall()
    if not rows or (rows[0]["revoked_at"] and not removing):
        raise Problem("not_found", "Computer missing or revoked", 404)
    if len(rows) > 1 and rows[0]["id"] != ref:
        raise Problem("conflict", "Ambiguous computer label, use the id", 409)
    return rows[0]["id"]


def add(c, pid, rid, actor):
    from . import cloud_machines as CM

    machine = c.execute("SELECT bot FROM cloud_machines WHERE runner_id=?", (rid,)).fetchone()
    if machine and not CM.shared_key(machine["bot"]):
        raise Problem("conflict", "Dedicated and overflow machines cannot join a Pool", 409)
    changed = c.execute(
        """INSERT INTO compute_pool_members(runner_id,pool_id,tier,added_at,added_by)
        VALUES(?,?,?,?,?) ON CONFLICT(runner_id) DO UPDATE SET draining=0,tier=excluded.tier
        WHERE pool_id=excluded.pool_id""",
        (rid, pid, int(bool(machine)), H.now(), actor),
    )
    if not changed.rowcount:
        raise Problem("conflict", "Computer is already in another Pool", 409)
    if machine:
        c.execute(
            """INSERT INTO cloud_machine_pools(bot,pool_id) VALUES(?,?)
            ON CONFLICT(bot) DO UPDATE SET pool_id=excluded.pool_id""",
            (machine["bot"], pid),
        )
    return {"runner_id": rid, "tier": int(bool(machine)), "draining": False}


def gone(c, rid):
    """Whether this computer was removed and never comes back to save a checkout or end a job: only its agents still
    have to move. One whose rented machine still exists is not gone, since that disk may hold the only copy."""
    return bool(
        c.execute(
            """SELECT 1 FROM runners r WHERE r.id=? AND r.revoked_at IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM cloud_machines m WHERE m.runner_id=r.id)""",
            (rid,),
        ).fetchone()
    )


def remove(c, pid, rid):
    from . import compute_jobs
    from .cloud_machines_bases import unsaved

    busy = c.execute(
        """SELECT 1 FROM assignments a JOIN bot_pools b ON b.bot=a.bot
        LEFT JOIN burst_guests g ON g.bot=a.bot
        WHERE (a.runner_id=? OR g.base_runner=?) AND b.pool_id=?""",
        (rid, rid, pid),
    ).fetchone()
    busy = busy or not gone(c, rid) and (unsaved(c, rid) or compute_jobs.busy(c, rid))
    action = "UPDATE compute_pool_members SET draining=1" if busy else "DELETE FROM compute_pool_members"
    if not c.execute(action + " WHERE pool_id=? AND runner_id=?", (pid, rid)).rowcount:
        raise Problem("not_found", "Computer is not in this Pool", 404)
    if not busy:
        c.execute(
            """DELETE FROM cloud_machine_pools WHERE pool_id=?
            AND bot IN (SELECT bot FROM cloud_machines WHERE runner_id=?)""",
            (pid, rid),
        )
    return {"runner_id": rid, "draining": bool(busy)}


def set_bot(c, bot, pid, actor):
    if pid is None:
        c.execute("DELETE FROM bot_pools WHERE bot=?", (bot,))
        return
    c.execute(
        """INSERT INTO bot_pools(bot,pool_id,updated_at,updated_by) VALUES(?,?,?,?)
        ON CONFLICT(bot) DO UPDATE SET pool_id=excluded.pool_id,updated_at=excluded.updated_at,
        updated_by=excluded.updated_by""",
        (bot, pid, H.now(), actor),
    )
