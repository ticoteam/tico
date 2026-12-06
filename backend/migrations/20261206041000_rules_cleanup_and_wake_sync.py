"""Rules cleanup migration:

1. Drop retired Ask Ingest tables (`ask_ingest_items`, `ask_ingest_settings`).
2. Move any remaining bot-scoped `rules` rows (excluding `tico-notice-*`) into each bot's `auto_wakes_*`
   What-wakes automation via `redesign_migration.add_wake_rules` so every bot wake rule lives in one place.
   Each bot runs inside its own savepoint so an unusual legacy row rolls back cleanly and stays readable in
   `rules` instead of blocking server start.
3. Clear retired `stages.task_limit` values so existing stages no longer store per-stage WIP caps.
"""

from collections import defaultdict


def up(conn):
    from backend import hubdb as H
    from backend import redesign_migration as RM
    from backend.store import Problem

    conn.execute("DROP TABLE IF EXISTS ask_ingest_items")
    conn.execute("DROP TABLE IF EXISTS ask_ingest_settings")

    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rules'").fetchone():
        rows = conn.execute(
            "SELECT * FROM rules WHERE scope_kind='bot' AND id NOT LIKE 'tico-notice-%' ORDER BY position, id"
        ).fetchall()
        by_bot = defaultdict(list)
        for raw in rows:
            row = dict(raw)
            bot = H.resolve_bot(conn, str(row.get("scope_id") or ""))
            if not bot:
                continue
            bid = str(bot["id"])
            row["scope_id"] = bid
            by_bot[bid].append(row)
        for idx, (bid, bot_rows) in enumerate(by_bot.items()):
            sp = f"wake_sync_{idx}"
            conn.execute(f"SAVEPOINT {sp}")
            try:
                RM.add_wake_rules(conn, "bot", bid, bot_rows, via="migration")
                for row in bot_rows:
                    conn.execute("DELETE FROM rules WHERE id=?", (str(row["id"]),))
            except (Problem, ValueError):
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            finally:
                conn.execute(f"RELEASE SAVEPOINT {sp}")

    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stages'").fetchone():
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(stages)")}
        if "task_limit" in cols:
            conn.execute("UPDATE stages SET task_limit = NULL WHERE task_limit IS NOT NULL")
