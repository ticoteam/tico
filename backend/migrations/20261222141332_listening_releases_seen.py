"""The releases each listening has seen (backend/listening.py `save`), kept after their items are deleted. Starts with
those whose items are still here and came from a GitHub read.

An id alone does not say so: a push source can post any id. Nor does the item's source as it is now: a source keeps its
row when it becomes another kind or follows another repository. The audit log says what the source was when it saved the
item: it holds the automation before and after every change, and is never edited or pruned."""

import json


def _history(conn, aid):
    """What each source read over time, oldest first: [(from when, {source key: the id its releases start with})]."""
    changes = conn.execute(
        "SELECT created_at,before,after FROM audit_log WHERE object=? ORDER BY created_at,rowid", ("automation:" + aid,)
    ).fetchall()
    if changes:
        flows = [("", changes[0][1]), *((at, after) for at, _, after in changes)]
    else:  # never changed since it was made
        flows = [("", flow) for (flow,) in conn.execute("SELECT flow FROM automations WHERE id=?", (aid,))]
    history = []
    for at, flow in flows:
        trigger = (json.loads(flow) if flow else {}).get("trigger") or {}
        history.append(
            (
                at,
                {
                    source.get("id"): f"gh:{str(source.get('target') or '').lower()}#release:"
                    for source in trigger.get("sources") or []
                    if source.get("kind") == "github" and source.get("follow") == "releases"
                },
            )
        )
    return history


def up(conn):
    conn.execute(
        "CREATE TABLE listening_releases (automation_id TEXT NOT NULL, native_id TEXT NOT NULL, seen_at TEXT NOT NULL, "
        "PRIMARY KEY (automation_id, native_id)) WITHOUT ROWID"
    )
    items = conn.execute(
        "SELECT i.automation_id,s.key,i.native_id,i.created_at FROM listening_items i "
        "JOIN listening_sources s ON s.id=i.source_id WHERE i.native_id LIKE 'gh:%#release:%'"
    ).fetchall()
    histories = {}
    for aid, key, native, saved_at in items:
        if aid not in histories:
            histories[aid] = _history(conn, aid)
        reads = next((reads for at, reads in reversed(histories[aid]) if at <= saved_at), {})
        if key in reads and native.startswith(reads[key]):
            conn.execute("INSERT INTO listening_releases VALUES(?,?,?)", (aid, native, saved_at))
