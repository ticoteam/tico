# pyright: strict
"""History: what happened to each thing, one row per change, in `history_events` (backend/migrations/baseline.sql).

A task's, a goal's and the company profile's. `kind` is the field that changed
(or what happened), `old`/`new` its values, `data` a JSON object of the type's own extras. A task's rows read the
way its old `task_events` rows did through TASK_EVENT_COLUMNS, so its history keeps its shape in every answer.

Split out of hubdb.py, which re-exports every name here, so `H.history_event` and `from .hubdb import ...` callers
are unchanged. This module imports nothing from hubdb at load, so hubdb can import it; its writers reach hubdb's
helpers (`now`, `new_id`, `VIA`) through `_H()` when they run, so a test that patches `H.now` patches them too.
"""

import json
import sys
from collections import OrderedDict
from typing import Any

from . import row_clock, sources
from .hubdb_core import hub as _H

SRC: Any = sources  # untyped: bound as Any, as strict modules read it
CLOCK: Any = row_clock


# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "HISTORY_SUBJECTS",
    "TASK_EVENT_COLUMNS",
    "history_event",
    "_task_event",
    "task_history",
    "forget_task_history",
]


HISTORY_SUBJECTS = ("task", "goal", "company")
# An edit of the task's note was stored with the new note as its own reason too: it is given once, as `new`.
TASK_EVENT_COLUMNS = (
    "id, subject_id AS task_id, created_at, actor_id AS actor, kind AS field, old, new, "
    "CASE WHEN kind='note' AND note=new THEN '' ELSE note END AS note, action_id, via"
)


def history_event(
    conn: Any,
    subject_type: Any,
    subject_id: Any,
    actor: Any,
    kind: Any,
    old: Any = None,
    new: Any = None,
    note: Any = None,
    data: Any = None,
    *,
    action_id: Any = None,
    via: Any = None,
    created_at: Any = None,
    event_id: Any = None,
):
    """Append one change to `history_events`; returns its id. Values are stored as text, `data` as JSON. `event_id` is
    for a caller whose id is deterministic."""
    H = _H()
    if subject_type not in HISTORY_SUBJECTS:
        raise ValueError(f"unknown history subject type {subject_type!r}")
    data = SRC.stamp_data(data, actor)
    event_id = event_id or H.new_id()
    conn.execute(
        "INSERT INTO history_events (id, subject_type, subject_id, actor_id, kind, old, new, note, action_id, "
        "via, data, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            event_id,
            subject_type,
            subject_id,
            actor,
            kind,
            None if old is None else str(old),
            None if new is None else str(new),
            note,
            action_id,
            via,
            None if data is None else json.dumps(data, sort_keys=True, ensure_ascii=False),
            created_at or H.now(),
        ),
    )
    return event_id


def _task_event(
    conn: Any,
    task_id: Any,
    actor: Any,
    field: Any,
    old: Any,
    new: Any,
    note: Any = "",
    *,
    event_id: Any = None,
    data: Any = None,
):
    """One row of a task's history; returns its id."""
    H = _H()
    return history_event(
        conn,
        "task",
        task_id,
        actor,
        field,
        old,
        new,
        note,
        # Task wording is a source of instructions for Agent Ops. Stamp token edits as we do token comments.
        via=H.VIA.get() or ("token" if H.BY_TOKEN.get() and field in ("title", "body") else None),
        data=data,
        event_id=event_id,
    )


# A history can hold every body its task ever had, so what is kept is bounded in bytes as well as in number.
HISTORIES_KEPT = 512
HISTORIES_BYTES = 8 * 1024 * 1024
HISTORY_BYTES = 2 * 1024 * 1024  # a larger one is read each time, so it cannot push out most of the others


def _weight(rows: tuple[dict[str, Any], ...]) -> int:
    """The bytes these rows take in memory: each text's own size, as a character takes one to four, and its row's."""
    return sys.getsizeof(rows) + sum(
        sys.getsizeof(row) + sum(sys.getsizeof(text) for text in row.values() if text is not None) for row in rows
    )


def forget_task_history(conn: Any):
    """Call it in the transaction that rewrites stored history rows in place: the count and the newest row that
    `task_history` compares stay the same then. The counter commits or rolls back with the rewrite, so a reader still on
    the rows from before cannot share them with a later one. A rewrite of a row its own transaction added needs no call."""
    conn.execute(
        "INSERT INTO row_clock VALUES('history_edits',1) ON CONFLICT(name) DO UPDATE SET value=row_clock.value+1"
    )


def task_history(conn: Any, task_id: Any, *, provenance: Any = False) -> list[dict[str, Any]]:
    """A task's history, oldest first, as dicts of the caller's own. The rows as stored are shared between requests while
    the task's row count, its newest row and the `forget_task_history` counter stay the same; what a reader may see of
    them is decided by each caller."""
    from . import read_cache

    columns = TASK_EVENT_COLUMNS + (", data" if provenance else "")

    def read() -> list[dict[str, Any]]:
        return _H()._rows(
            conn.execute(
                f"SELECT {columns} FROM history_events WHERE subject_type='task' AND subject_id=? "
                "ORDER BY created_at, rowid",
                (task_id,),
            )
        )

    cache, values = getattr(conn, "row_cache", None), read_cache.cache(conn)
    if cache is None or values is None or CLOCK._written(conn):
        return read()
    count, newest = conn.execute(
        "SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM history_events WHERE subject_type='task' AND subject_id=?",
        (task_id,),
    ).fetchone()
    mark = (count, newest, CLOCK.counters(conn, values).get("history_edits", 0))
    key = (task_id, bool(provenance))
    with cache.lock:
        kept = cache.values.setdefault("task_history", OrderedDict[Any, Any]())
        found = kept.get(key)
        if found is not None and found[0] == mark:
            kept.move_to_end(key)
        else:
            found = None
    if found is None:
        rows = tuple(read())
        found = (mark, rows, _weight(rows))
        with cache.lock:
            kept.pop(key, None)
            if found[2] <= HISTORY_BYTES:
                kept[key] = found
            held = sum(entry[2] for entry in kept.values())
            while len(kept) > HISTORIES_KEPT or held > HISTORIES_BYTES:
                held -= kept.popitem(last=False)[1][2]
    return [dict(row) for row in found[1]]
