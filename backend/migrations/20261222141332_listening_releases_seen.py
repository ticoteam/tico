"""The releases each listening has seen (backend/listening.py `save`), kept after their items are deleted. Starts with
those whose items are still here."""


def up(conn):
    conn.execute(
        "CREATE TABLE listening_releases (automation_id TEXT NOT NULL, native_id TEXT NOT NULL, seen_at TEXT NOT NULL, "
        "PRIMARY KEY (automation_id, native_id)) WITHOUT ROWID"
    )
    conn.execute(
        "INSERT INTO listening_releases(automation_id,native_id,seen_at) "
        "SELECT automation_id,native_id,created_at FROM listening_items WHERE native_id LIKE 'gh:%#release:%'"
    )
