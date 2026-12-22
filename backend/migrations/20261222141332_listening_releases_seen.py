"""The releases each listening has seen (backend/listening.py `save`), kept after their items are deleted. Starts with
those whose items are still here and came from a GitHub read.

An id alone does not say so: a push source can post any id. Nor does the item's source as it is now: a source keeps its
row when it becomes another kind or follows another repository. The audit log says what the source was when it saved the
item: it holds the automation before and after every change to its settings, and is never edited or pruned. It also
holds rows that are not settings (a runaway hold released or dropped): those change no source, and are left out."""

import json


def _history(conn, aid):
    """What each source read over time, oldest first: [(from when, {source key: the id its releases start with})]."""
    changes = [
        (at, json.loads(before or "null"), json.loads(after or "null"))
        for at, before, after in conn.execute(
            "SELECT created_at,before,after FROM audit_log WHERE object=? ORDER BY created_at,rowid",
            ("automation:" + aid,),
        )
    ]
    changes = [(at, before, after) for at, before, after in changes if "trigger" in (after or {})]
    if changes:
        flows = [("", changes[0][1]), *((at, after) for at, _, after in changes)]
    else:  # its settings never changed since it was made
        flow = conn.execute("SELECT flow FROM automations WHERE id=?", (aid,)).fetchone()
        flows = [("", json.loads(flow[0]) if flow else None)]
    history = []
    for at, flow in flows:
        trigger = (flow or {}).get("trigger") or {}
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
