"""A stage's and a pipeline's notes become lines of its Goal (`stages.purpose`, `pipelines.goal`).

Each live pipeline's and stage's notes in force are appended to its Goal, in their order, one `- ` line each (the
note, and its why when that is short: backend/pipeline_notes.py `goal_line`), and each is retired with the line
"merged into Goal". A Goal they would take past 4000 characters is left as it was, with its notes in force; the turn
still reads them after the Goal.

A bot no longer proposes notes: only people change a Goal. Each note still proposed is retired with the line
"proposals removed", never added to a Goal. Declined and retired notes stay as they are, and no row is deleted.

Running it again changes nothing: a merged note is no longer in force, and a retired proposal no longer proposed.
"""

import logging
from datetime import datetime, timezone

log = logging.getLogger(__name__)

GOAL_MAX = 4000
GOAL_WHY_MAX = 120
MERGED = "merged into Goal"
PROPOSALS_REMOVED = "proposals removed"
BY = "keeper"  # hubdb_core.TICO_ACTOR


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _line(note, why):
    why = (why or "").strip().rstrip(".")
    return f"- {note}" + (f" (why: {why})" if why and len(why) <= GOAL_WHY_MAX else "")


def up(conn):
    if not {"pipeline_notes", "pipeline_note_changes", "pipelines", "stages"} <= _tables(conn):
        return
    rows = conn.execute(
        "SELECT n.id, n.pipeline_id, n.stage_id, n.note, n.why FROM pipeline_notes n "
        "JOIN pipelines p ON p.id = n.pipeline_id AND p.retired_at IS NULL "
        "LEFT JOIN stages s ON s.id = n.stage_id "
        "WHERE n.state = 'active' AND (n.stage_id IS NULL OR s.retired_at IS NULL) "
        "ORDER BY n.pipeline_id, n.stage_id, n.position, n.created_at, n.id"
    ).fetchall()
    groups = {}
    for nid, pipeline_id, stage_id, note, why in rows:
        groups.setdefault((pipeline_id, stage_id), []).append((nid, _line(note, why)))
    ts = _now()
    kept = []
    for (pipeline_id, stage_id), notes in groups.items():
        if stage_id:
            row = conn.execute("SELECT purpose FROM stages WHERE id=?", (stage_id,)).fetchone()
        else:
            row = conn.execute("SELECT goal FROM pipelines WHERE id=?", (pipeline_id,)).fetchone()
        text = (row[0] or "") if row else ""
        lines = "\n".join(line for _, line in notes)
        merged = f"{text.rstrip()}\n{lines}" if text.strip() else lines
        if len(merged) > GOAL_MAX:
            kept.append(f"{pipeline_id}/{stage_id or '-'}")
            continue
        if stage_id:
            conn.execute("UPDATE stages SET purpose=?, updated_at=? WHERE id=?", (merged, ts, stage_id))
        else:
            conn.execute("UPDATE pipelines SET goal=?, updated_at=? WHERE id=?", (merged, ts, pipeline_id))
        conn.execute(
            "UPDATE pipelines SET settings_version = settings_version + 1, updated_at=? WHERE id=?", (ts, pipeline_id)
        )
        for nid, _ in notes:
            conn.execute("UPDATE pipeline_notes SET state='retired', updated_at=? WHERE id=?", (ts, nid))
            conn.execute(
                "INSERT INTO pipeline_note_changes (note_id, by_id, kind, line, created_at) "
                "VALUES (?, ?, 'retired', ?, ?)",
                (nid, BY, MERGED, ts),
            )
    if kept:
        log.warning("Notes left in force, their Goal has no room for them: %s", ", ".join(kept))
    for (nid,) in conn.execute("SELECT id FROM pipeline_notes WHERE state = 'proposed' ORDER BY id").fetchall():
        conn.execute("UPDATE pipeline_notes SET state='retired', updated_at=? WHERE id=?", (ts, nid))
        conn.execute(
            "INSERT INTO pipeline_note_changes (note_id, by_id, kind, line, created_at) VALUES (?, ?, 'retired', ?, ?)",
            (nid, BY, PROPOSALS_REMOVED, ts),
        )
