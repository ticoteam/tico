# pyright: strict
"""Item metadata: Tico's saved copy of what a source said of one item (docs/dev/pipelines-v3.md "Sources and items").

Requirements read saved metadata only; nothing here calls a source. One `item_metadata` row per item (source, item
type, item key, connection). A task reaches its items through its `task_links` rows that name one (`source`,
`item_type`, `item_key`, `connection_id`). The source's module (backend/item_sources) says what `fields` hold and reads
them. The connection is the `tools` row the item came through, '' for none (GitHub's): every read, lookup and due read
keys on it, so two connections holding the same key never read, wake or move each other's tasks.

- Newest wins. `metadata_version` is when the read or webhook that saw the metadata began, in ms. A save with an older
  version than the row's changes nothing, so a slow read can't undo a webhook that came after it began. Two saves at
  the same version that say different things cannot be ordered (two webhooks GitHub stamped in the same second may
  arrive either way round; two server processes may read in the same ms, though one process never repeats a version):
  the second is saved and the item is marked due in the same write, so the next pass reads the source and the saved
  metadata ends at what it says.
- `read_at` is the last word from the source. `due_at` asks for a full read on the next pass whatever the item's age
  (`mark_due`); a save at a newer version clears it, one at the same version keeps it. `final_at`: the item can never
  change again (a merged PR), so it is not read again. An item that can still change (a closed PR can be reopened) is
  never final.

Every function takes the caller's open write transaction and never commits, except `refresh`.
"""

import json
import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]
LOG = logging.getLogger("tico.item_metadata")
REREAD_S = 300  # an item an open task waits on is read again when its metadata is older than this
REREAD_BATCH = 50  # at most this many items per pass and source


def _h() -> Any:
    from . import hubdb

    return hubdb


def _rows(conn: "sqlite3.Connection", sql: str, args: tuple[Any, ...]) -> list[Row]:
    cursor = conn.execute(sql, args)
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, found, strict=True)) for found in cursor.fetchall()]


def _loaded(row: Row) -> Row:
    try:
        row["fields"] = json.loads(row.get("fields") or "{}") or {}
    except ValueError:
        row["fields"] = {}
    return row


def get(conn: "sqlite3.Connection", source: str, item_type: str, key: str, connection_id: str = "") -> Row | None:
    """One item's saved metadata (an `item_metadata` row with `fields` loaded), or None when Tico has none yet."""
    from . import read_cache

    values: dict[Any, Any] | None = read_cache.cache(conn)
    cached = (GET_SQL, source, item_type, str(key), connection_id)
    if values is not None and cached in values:
        kept: Row | None = values[cached]
        return _loaded(dict(kept)) if kept else None
    found = _rows(conn, GET_SQL, (source, item_type, key, connection_id))
    if values is not None:  # kept for the read snapshot as stored; `prime_of_task` reads its tasks' items together
        values[cached] = dict(found[0]) if found else None
    return _loaded(found[0]) if found else None


GET_SQL = "SELECT * FROM item_metadata WHERE source=? AND item_type=? AND item_key=? AND connection_id=?"


def save(
    conn: "sqlite3.Connection",
    source: str,
    item_type: str,
    key: str,
    fields: Row,
    version: int,
    *,
    final: bool = False,
    title: str | None = None,
    connection_id: str = "",
) -> bool:
    """Save what the source said of an item, as seen by a read or webhook that began at `version`. `fields` replaces the
    saved fields (the source merges first). False, and nothing written, when the saved metadata is newer. Saved at the
    same version as different fields, an item that is not final is also marked due: which of the two is newer is
    unknown, so the next pass reads the source (`due_reads`)."""
    H = _h()
    now = H.now()
    old = get(conn, source, item_type, key, connection_id)
    if old and int(old["metadata_version"]) > version:
        return False
    text = json.dumps(fields)
    same = not final and bool(old) and int(old["metadata_version"]) == version
    tied = same and old is not None and old["fields"] != json.loads(text)
    if tied:
        LOG.info("equal_version_conflict %s %s %s at %s: read again on the next pass", source, item_type, key, version)
    values = (title, text, version, now, (old or {}).get("final_at") or now if final else None, now)
    if old:
        conn.execute(
            "UPDATE item_metadata SET title=COALESCE(?, title), fields=?, metadata_version=?, read_at=?, final_at=?, "
            "updated_at=?, due_at=? WHERE id=?",
            # A later save at the same version that agrees with the tied one settles nothing: the due mark stays.
            (*values, now if tied else old["due_at"] if same else None, old["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO item_metadata (title, fields, metadata_version, read_at, final_at, updated_at, id, source, "
            "item_type, item_key, connection_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (*values, H.new_id(), source, item_type, key, connection_id, now),
        )
    return True


def save_read(
    conn: "sqlite3.Connection",
    item: tuple[str, str, str, str],
    fields: Row,
    version: int,
    due_seen: str = "",
    title: str | None = None,
) -> bool:
    """Save what a read saw of an item at `version` (newest wins, item_metadata.save) and clear a failed read's marks.
    `title`, when the read saw one, replaces the saved title.
    The due mark is cleared only when it is still `due_seen`, the one the read began under: a newer mark stays. Whether
    it was saved."""
    scoped = "source=? AND item_type=? AND item_key=? AND connection_id=?"
    source, item_type, key, connection_id = item
    found = conn.execute(f"SELECT due_at FROM item_metadata WHERE {scoped}", item).fetchone()
    due_now = str(found[0] or "") if found else ""
    if not save(conn, source, item_type, key, fields, version, title=title, connection_id=connection_id):
        return False
    after = conn.execute(f"SELECT due_at FROM item_metadata WHERE {scoped}", item).fetchone()[0]
    # A tie at the same version keeps or sets its own mark (item_metadata.save); else a mark newer than the read's stays.
    kept = after or (due_now if due_now and due_now != due_seen else None)
    conn.execute(f"UPDATE item_metadata SET read_error=NULL, refused_at=NULL, due_at=? WHERE {scoped}", (kept, *item))
    return True


def failed_read(
    conn: "sqlite3.Connection",
    item: tuple[str, str, str, str],
    why: str,
    version: int,
    *,
    refused_at: str | None = None,
) -> bool:
    """Keep the last good fields and record a failure unless a newer read has already been saved."""
    H = _h()
    now = H.now()
    found = conn.execute(
        "INSERT INTO item_metadata (id, source, item_type, item_key, connection_id, metadata_version, "
        "read_error, refused_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(source, item_type, item_key, connection_id) DO UPDATE SET "
        "metadata_version=excluded.metadata_version, read_error=excluded.read_error, refused_at=excluded.refused_at, "
        "updated_at=excluded.updated_at WHERE item_metadata.metadata_version <= excluded.metadata_version",
        (H.new_id(), *item, version, why[:300], refused_at or now, now, now),
    )
    return found.rowcount > 0


def mark_due(conn: "sqlite3.Connection", source: str, item_type: str, key: str, connection_id: str = "") -> None:
    """Ask for a full read of an item on the next pass, whatever its age (it is not final)."""
    conn.execute(
        "UPDATE item_metadata SET due_at=? WHERE source=? AND item_type=? AND item_key=? AND connection_id=? "
        "AND final_at IS NULL",
        (_h().now(), source, item_type, key, connection_id),
    )


def linked(conn: "sqlite3.Connection", source: str, item_type: str, key: str, connection_id: str = "") -> bool:
    """Whether any task links this item."""
    return (
        conn.execute(
            "SELECT 1 FROM task_links WHERE source=? AND item_type=? AND item_key=? AND connection_id=? LIMIT 1",
            (source, item_type, key, connection_id),
        ).fetchone()
        is not None
    )


def of_task(conn: "sqlite3.Connection", task_id: str, source: str, item_type: str) -> list[Row]:
    """The items of one type linked to a task, oldest link first (links made in one millisecond in the order they were
    made): its `task_links` rows, each with `metadata` (`get`, through the link's own connection) or None."""
    from . import read_cache

    values: dict[Any, Any] | None = read_cache.cache(conn)
    key = (OF_TASK_SQL, str(task_id), source, item_type)
    if values is not None and key in values:
        links: list[Row] = [dict(link) for link in values[key]]
    else:
        links = _rows(conn, OF_TASK_SQL, (task_id, source, item_type))
        if values is not None:  # kept for the read snapshot; `prime_of_task` reads many tasks' together
            values[key] = tuple(dict(link) for link in links)
    return [
        {**link, "metadata": get(conn, source, item_type, str(link["item_key"]), str(link.get("connection_id") or ""))}
        for link in links
    ]


OF_TASK_SQL = "SELECT * FROM task_links WHERE task_id=? AND source=? AND item_type=? ORDER BY created_at, rowid"
OF_TASKS_SQL = (
    "SELECT * FROM task_links WHERE task_id IN (SELECT value FROM json_each(?)) AND source=? AND item_type=? "
    "ORDER BY created_at, rowid"
)


def prime_of_task(conn: "sqlite3.Connection", task_ids: "Iterable[str]", source: str, item_type: str) -> None:
    """The links `of_task` reads, of many tasks in one statement (a task with none too), for the reads that follow in
    this snapshot. Nothing outside a snapshot."""
    from . import read_cache

    values: dict[Any, Any] | None = read_cache.cache(conn)
    if values is None:
        return
    wanted = sorted({str(t) for t in task_ids if t and (OF_TASK_SQL, str(t), source, item_type) not in values})
    if not wanted:
        return
    found: dict[str, list[Row]] = {task_id: [] for task_id in wanted}
    for link in _rows(conn, OF_TASKS_SQL, (json.dumps(wanted), source, item_type)):
        found[str(link["task_id"])].append(link)
    for task_id, links in found.items():
        values.setdefault((OF_TASK_SQL, task_id, source, item_type), tuple(links))
    keys = sorted(
        {(str(link["item_key"]), str(link.get("connection_id") or "")) for links in found.values() for link in links}
    )
    keys = [(k, via) for k, via in keys if (GET_SQL, source, item_type, k, via) not in values]
    if keys:
        # `item_key` is COLLATE NOCASE: a link's key finds its row whatever the case of either, so both sides are
        # matched as NOCASE compares them (ASCII letters only), as `get` finds it. The connection matches exactly: only
        # the (key, connection) pairs asked for are read.
        items = {
            (nocase(str(row["item_key"])), str(row["connection_id"])): row
            for row in _rows(
                conn,
                # CROSS JOIN keeps the pairs outermost, so each is one search of item_metadata_item.
                "SELECT m.* FROM json_each(?) p CROSS JOIN item_metadata m ON m.source=? AND m.item_type=? "
                "AND m.item_key = json_extract(p.value, '$[0]') AND m.connection_id = json_extract(p.value, '$[1]')",
                (json.dumps(keys), source, item_type),
            )
        }
        for k, via in keys:
            values.setdefault((GET_SQL, source, item_type, k, via), items.get((nocase(k), via)))


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def nocase(text: str) -> str:
    """`text` as SQLite's NOCASE collation compares it: ASCII A-Z folded to a-z, every other character as it is."""
    return text.translate(_ASCII_LOWER)


def tasks_of(conn: "sqlite3.Connection", source: str, item_type: str, key: str, connection_id: str = "") -> list[str]:
    """The open tasks on the engine that link this item, oldest link first."""
    return [
        str(found[0])
        for found in conn.execute(
            "SELECT l.task_id FROM task_links l JOIN tasks t ON t.id = l.task_id WHERE l.source=? AND l.item_type=? "
            "AND l.item_key=? AND l.connection_id=? AND t.status='open' AND t.pipeline_id IS NOT NULL "
            "GROUP BY l.task_id ORDER BY MIN(l.created_at), l.task_id",
            (source, item_type, key, connection_id),
        ).fetchall()
    ]


def nudge(conn: "sqlite3.Connection", task_ids: list[str]) -> None:
    """Metadata came in: move each task on if it now has all it needs (`task_engine.advance`). Each in a savepoint, so
    one that cannot move leaves the others and the saved metadata as they are; the never-stuck check tries it again."""
    from . import task_engine

    for task_id in task_ids:
        conn.execute("SAVEPOINT nudge")
        try:
            task_engine.advance(conn, task_id)
        except Exception as exc:  # noqa: BLE001 - the metadata stands; the next never-stuck pass moves the task
            conn.execute("ROLLBACK TO nudge")
            LOG.warning("Moving %s on after new item metadata failed: %s", task_id, exc)
        conn.execute("RELEASE nudge")


# The open tasks on the engine, with their open visit, that wait on a source: their stage acts on it when entered, or a
# requirement of the stage or visit is an item of it, or a page is for the newest version of the linked items.
_WAITING_TASKS = (
    "SELECT t.id FROM tasks t JOIN visits v ON v.task_id = t.id AND v.left_at IS NULL "
    "JOIN stages s ON s.id = t.stage_id WHERE t.status='open' AND t.pipeline_id IS NOT NULL AND ("
    "COALESCE(json_extract(CASE WHEN json_valid(s.on_enter) THEN s.on_enter END, '$.act'), '') LIKE ? || '.%' "
    "OR EXISTS (SELECT 1 FROM requirements r WHERE (r.stage_id = t.stage_id OR r.visit_id = v.id) "
    "AND r.withdrawn_at IS NULL AND (r.kind = 'item' AND r.source = ? "
    "OR r.kind = 'page' AND COALESCE(json_extract(CASE WHEN json_valid(r.settings) THEN r.settings END, "
    "'$.at_head'), 0))))"
)


def due_reads(
    conn: "sqlite3.Connection",
    source: str,
    item_type: str,
    now: str,
    limit: int = REREAD_BATCH,
    connection_id: str = "",
) -> list[str]:
    """The keys of one connection's items an open task waits on whose metadata is missing or older than REREAD_S, oldest
    read first, at most `limit`. A final item is not read again. An item marked due (`mark_due`) is read once more
    whatever links it: a task closed while the source changed the item anyway so leaves no metadata stale for ever."""
    cutoff = _h().shift(now, seconds=-REREAD_S)
    found = conn.execute(
        "SELECT MIN(l.item_key), MIN(CASE WHEN m.due_at IS NOT NULL THEN '' ELSE COALESCE(m.read_at, '') END) AS seen "
        f"FROM task_links l LEFT JOIN ({_WAITING_TASKS}) w ON w.id = l.task_id "
        "LEFT JOIN item_metadata m ON m.source = l.source AND m.item_type = l.item_type AND m.item_key = l.item_key "
        "AND m.connection_id = l.connection_id "
        "WHERE l.source=? AND l.item_type=? AND l.connection_id=? AND l.item_key IS NOT NULL AND l.item_key <> '' "
        "AND (w.id IS NOT NULL AND (m.id IS NULL OR m.final_at IS NULL AND (m.read_at < ? OR m.due_at IS NOT NULL)) "
        "OR m.final_at IS NULL AND m.due_at IS NOT NULL) "
        "GROUP BY lower(l.item_key) ORDER BY seen, lower(l.item_key) LIMIT ?",
        (source, source, source, item_type, connection_id, cutoff, limit),
    ).fetchall()
    return [str(key) for key, _ in found]
