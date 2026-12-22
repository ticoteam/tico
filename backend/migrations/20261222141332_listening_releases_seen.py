"""The releases each listening has seen (backend/listening.py `save`), kept after their items are deleted. Starts with
those whose items are still here and came from a GitHub read. An id alone does not say so: a push source can post any id,
and a source keeps its row when it becomes another kind. A GitHub source's first read sets its `since` and saves no item,
so what it read is newer than `since`, and what its row saved as another kind is not."""


def up(conn):
    conn.execute(
        "CREATE TABLE listening_releases (automation_id TEXT NOT NULL, native_id TEXT NOT NULL, seen_at TEXT NOT NULL, "
        "PRIMARY KEY (automation_id, native_id)) WITHOUT ROWID"
    )
    conn.execute(
        "INSERT INTO listening_releases(automation_id,native_id,seen_at) "
        "SELECT i.automation_id,i.native_id,i.created_at FROM listening_items i "
        "JOIN listening_sources s ON s.id=i.source_id WHERE i.native_id LIKE 'gh:%#release:%' AND s.kind='github' "
        "AND CASE WHEN json_valid(s.snapshot) THEN json_extract(s.snapshot,'$.follow')='releases' "
        "AND i.created_at>json_extract(s.snapshot,'$.since') ELSE 0 END"
    )
