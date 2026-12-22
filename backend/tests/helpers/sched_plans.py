"""TIDY's stale planner statistics, for tests that check a read's plan as production would make it."""

# TIDY's stale statistics (sqlite_stat1, 2026-10-29): only messages has rows.
TIDY_STATS = [
    ("messages", "messages_sender_kind_created", "16209 181 99 1"),
    ("messages", "messages_reply_kind", "16209 6 6"),
    ("messages", "messages_conversation", "16209 8 1"),
    ("messages", "messages_to_delivered", "16209 173 3"),
    ("messages", "sqlite_autoindex_messages_1", "16209 1"),
]


def tidy_stats(api):
    """Reproduce TIDY's planner statistics on this store's schema."""
    with api.app.state.store.transaction() as c:
        c.execute("ANALYZE")
        c.execute("DELETE FROM sqlite_stat1")
        c.executemany("INSERT INTO sqlite_stat1 VALUES(?,?,?)", TIDY_STATS)
