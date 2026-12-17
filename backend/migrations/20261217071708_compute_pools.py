"""Preserve the existing shared fleet as the default Pool."""

import json
from datetime import UTC, datetime


def up(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS compute_pools(
        id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
        is_default INTEGER NOT NULL DEFAULT 0 CHECK(is_default IN (0,1)),
        tico_machines_mode TEXT NOT NULL DEFAULT 'off' CHECK(tico_machines_mode IN ('off','auto','fixed')),
        tico_machines_count INTEGER NOT NULL DEFAULT 0 CHECK(tico_machines_count BETWEEN 0 AND 8),
        tico_machines_min INTEGER NOT NULL DEFAULT 0 CHECK(tico_machines_min BETWEEN 0 AND 8),
        tico_machines_size TEXT NOT NULL DEFAULT 'large',
        always_on INTEGER NOT NULL DEFAULT 0 CHECK(always_on IN (0,1)), pause_minutes INTEGER,
        grow_storage INTEGER NOT NULL DEFAULT 1 CHECK(grow_storage IN (0,1)),
        burst_enabled INTEGER NOT NULL DEFAULT 1 CHECK(burst_enabled IN (0,1)),
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_compute_pools_default ON compute_pools(is_default) WHERE is_default=1"
    )
    conn.execute("""CREATE TABLE IF NOT EXISTS compute_pool_members(
        runner_id TEXT PRIMARY KEY REFERENCES runners(id) ON DELETE CASCADE,
        pool_id TEXT NOT NULL REFERENCES compute_pools(id) ON DELETE CASCADE,
        tier INTEGER NOT NULL DEFAULT 0 CHECK(tier IN (0,1)),
        draining INTEGER NOT NULL DEFAULT 0 CHECK(draining IN (0,1)),
        added_at TEXT NOT NULL, added_by TEXT NOT NULL DEFAULT '')""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_compute_pool_members ON compute_pool_members(pool_id,tier,draining)")
    conn.execute("""CREATE TABLE IF NOT EXISTS bot_pools(
        bot TEXT PRIMARY KEY REFERENCES bots(id) ON DELETE CASCADE,
        pool_id TEXT NOT NULL REFERENCES compute_pools(id) ON DELETE RESTRICT,
        updated_at TEXT NOT NULL, updated_by TEXT NOT NULL DEFAULT '')""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bot_pools ON bot_pools(pool_id)")
    # A separate relation keeps the schema independent of pending cloud_machines column additions.
    conn.execute("""CREATE TABLE IF NOT EXISTS cloud_machine_pools(
        bot TEXT PRIMARY KEY REFERENCES cloud_machines(bot) ON DELETE CASCADE,
        pool_id TEXT NOT NULL REFERENCES compute_pools(id) ON DELETE CASCADE)""")
    shared = conn.execute(
        "SELECT size,always_on,pause_minutes,coalesce(grow_storage,1) FROM cloud_machines WHERE bot='_shared'"
    ).fetchone()
    bots = """SELECT m.bot FROM cloud_machines m JOIN bots b ON b.id=m.bot
              WHERE m.mode='cloud' AND m.placement='shared'"""
    if not shared and not conn.execute(bots).fetchone():
        return

    def metadata(key):
        row = conn.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()
        try:
            return json.loads(row[0]) if row else None
        except (TypeError, ValueError):
            return None

    def amount(value):
        return value if type(value) is int and 0 <= value <= 8 else 1

    now = datetime.now(UTC).isoformat()
    policy = metadata("cloud-machine-bases-policy")
    policy = policy if isinstance(policy, dict) else {}
    conn.execute(
        """INSERT OR IGNORE INTO compute_pools
        (id,slug,name,is_default,tico_machines_mode,tico_machines_count,tico_machines_min,
         tico_machines_size,always_on,pause_minutes,grow_storage,created_at,updated_at)
        VALUES('default','default','Default',1,?,?,?,?,?,?,?,?,?)""",
        (
            "fixed" if policy.get("mode") == "fixed" else "auto",
            amount(metadata("cloud-machine-bases")),
            amount(policy.get("min")),
            *(shared or ("large", 0, None, 1)),
            now,
            now,
        ),
    )
    conn.execute("""INSERT OR IGNORE INTO cloud_machine_pools(bot,pool_id)
        SELECT bot,'default' FROM cloud_machines WHERE
        (bot='_shared' OR bot GLOB '_shared:[0-9]*' OR bot GLOB '_burst:[0-9]*')""")
    conn.execute(
        """INSERT OR IGNORE INTO compute_pool_members(runner_id,pool_id,tier,added_at)
        SELECT r.id,'default',1,? FROM cloud_machines m JOIN runners r ON r.id=m.runner_id
        JOIN cloud_machine_pools p ON p.bot=m.bot
        WHERE r.revoked_at IS NULL AND p.pool_id='default' AND (m.bot='_shared' OR m.bot GLOB '_shared:[0-9]*')""",
        (now,),
    )
    conn.execute(
        f"INSERT OR IGNORE INTO bot_pools(bot,pool_id,updated_at) SELECT bot,'default',? FROM ({bots})", (now,)
    )
