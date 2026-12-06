"""Post-Rules-unification cleanup migration:

1. Drop retired Ask Ingest tables (`ask_ingest_items`, `ask_ingest_settings`).
2. Move any post-#6062 bot-scoped `rules` rows (excluding `tico-notice-*`) into each bot's `auto_wakes_*`
   What-wakes automation via `redesign_migration.add_wake_rules` so every bot wake rule lives in one place.
3. Clear retired `stages.task_limit` values so existing preset stages no longer enforce hidden WIP caps.
"""

from collections import defaultdict


def up(conn):
    from backend import hubdb as H
    from backend import redesign_migration as RM

    conn.execute("DROP TABLE IF EXISTS ask_ingest_items")
    conn.execute("DROP TABLE IF EXISTS ask_ingest_settings")

    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rules'").fetchone():
        rows = conn.execute(
            "SELECT * FROM rules WHERE scope_kind='bot' AND id NOT LIKE 'tico-notice-%' ORDER BY position, id"
        ).fetchall()
        by_bot = defaultdict(list)
        migrated_ids = []
        for raw in rows:
            row = dict(raw)
            bot = H.resolve_bot(conn, str(row.get("scope_id") or ""))
            if not bot:
                continue
            bid = str(bot["id"])
            row["scope_id"] = bid
            by_bot[bid].append(row)
            migrated_ids.append(str(row["id"]))
        for bid, bot_rows in by_bot.items():
            RM.add_wake_rules(conn, "bot", bid, bot_rows, via="migration")
        for rid in migrated_ids:
            conn.execute("DELETE FROM rules WHERE id=?", (rid,))

    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stages'").fetchone():
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(stages)")}
        if "task_limit" in cols:
            conn.execute("UPDATE stages SET task_limit = NULL WHERE task_limit IS NOT NULL")
