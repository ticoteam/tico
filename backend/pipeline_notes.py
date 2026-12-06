# pyright: strict
"""A pipeline's and a stage's Goal as the bot doing the work reads it, and the notes that add lines to it.

- The Goal is the pipeline's `goal` and the stage's `purpose`: what it is for and what the agent should know. The claim
  hands the task's two Goals (`for_task`) as text; the runner sends each once per session, again when its text changes
  or the session is new, and never in the system prompt, so the cached prefix stays the same (runner-rs/src/prompt.rs,
  the Notes parts).
- Only people change a Goal: a person who may change the pipeline (pipeline_settings.may_change) edits it in the
  pipeline editor, or adds a note, a line with what we tried, when and why, appended to the Goal at once. The note is
  kept, retired with the line "merged into Goal" (`pipeline_note_changes`). A bot changes neither. Notes a bot
  proposed before were retired with the line "proposals removed" (the migration 20261206070528_goal_takes_notes); the
  `proposed`, `declined` and `accepted` states and change kinds stay only so those rows read back.
- A note still in force is one the Goal had no room for (`GOAL_MAX`) when notes were merged into it (the migration
  20261206070528_goal_takes_notes): it is read after the Goal's own text until someone edits or retires it.
- Guards: a note may name a guard (`GUARDS`), kept with it; no write refuses on a guard now.
"""

import json
import uuid
from datetime import date
from typing import Any

from . import hubdb as _hubdb
from . import pipeline_settings as _pipeline_settings
from .store import Problem

H: Any = _hubdb
pipeline_settings: Any = _pipeline_settings
Row = dict[str, Any]

STATES = ("active", "proposed", "declined", "retired")
NOTE_MAX = 1000
WHY_MAX = 1000
EVIDENCE_MAX = 500
LINE_MAX = 1000
# The guards whose refusal can quote a note: name -> the refusal's own why, said when no note names it.
GUARDS = {
    "approval_first": "one card per person per task; approvers got two cards for one decision.",
}
# The longest Goal the editor saves (web PipelinePanels), and so the longest a note may grow it to.
GOAL_MAX = 4000
# A note's why is kept on its Goal line only when it is this short; the note keeps it in full either way.
GOAL_WHY_MAX = 120
MERGED = "merged into Goal"


def _id() -> str:
    return "n_" + uuid.uuid4().hex[:8]


def _pipeline(c: Any, pipeline_id: str) -> Row:
    row = c.execute("SELECT * FROM pipelines WHERE id=? AND retired_at IS NULL", (pipeline_id,)).fetchone()
    if not row:
        raise Problem("not_found", f"No such pipeline: {pipeline_id}", 404)
    return dict(row)


def _stage(c: Any, pipeline_id: str, stage_id: str | None) -> Row | None:
    """The stage, by id or name, when it is this pipeline's; None for the whole pipeline."""
    if not stage_id:
        return None
    row = c.execute(
        "SELECT * FROM stages WHERE pipeline_id=? AND retired_at IS NULL AND (id=? OR name=? COLLATE NOCASE) "
        "ORDER BY id=? DESC, position LIMIT 1",
        (pipeline_id, stage_id, stage_id, stage_id),
    ).fetchone()
    if not row:
        raise Problem("invalid", f"Not a stage of {pipeline_id}: {stage_id}", 422)
    return dict(row)


def get(c: Any, note_id: str) -> Row:
    row = c.execute("SELECT * FROM pipeline_notes WHERE id=?", (note_id,)).fetchone()
    if not row:
        raise Problem("not_found", f"No such note: {note_id}", 404)
    return dict(row)


def changes(c: Any, note_id: str) -> list[Row]:
    rows = c.execute(
        "SELECT by_id, kind, line, created_at FROM pipeline_note_changes WHERE note_id=? ORDER BY id", (note_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def may_change(c: Any, actor: str, pipeline: Row) -> bool:
    """A person who may change the pipeline adds, edits and retires its notes. A bot never does."""
    return bool(H.is_human(actor)) and bool(pipeline_settings.may_change(c, actor, pipeline))


def _text(value: Any, name: str, limit: int, *, required: bool) -> str:
    out = " ".join(str(value or "").split())
    if required and not out:
        raise Problem("invalid", f"A note needs {name}.", 422)
    if len(out) > limit:
        raise Problem("invalid", f"{name.capitalize()} is over {limit} characters.", 422)
    return out


def _since(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return H.now()[:10]
    try:
        return date.fromisoformat(raw[:10]).isoformat()
    except ValueError:
        raise Problem("invalid", "Since is a date: YYYY-MM-DD.", 422) from None


def _guard(value: Any) -> str:
    name = str(value or "").strip()
    if name and name not in GUARDS:
        raise Problem("invalid", f"No guard named {name}; one of: {', '.join(sorted(GUARDS))}.", 422)
    return name


def _fields(fields: Row, *, base: Row | None = None) -> Row:
    """The note's own fields, checked; with `base`, only those sent change it."""
    base = base or {}
    pick = {k: fields[k] if fields.get(k) is not None else base.get(k) for k in ("note", "why", "since", "evidence")}
    return {
        "note": _text(pick["note"], "a note", NOTE_MAX, required=True),
        "why": _text(pick["why"], "a why", WHY_MAX, required=True),
        "since": _since(pick["since"]),
        "evidence": _text(pick["evidence"], "evidence", EVIDENCE_MAX, required=False),
        "guard": _guard(fields["guard"] if fields.get("guard") is not None else base.get("guard")),
    }


def _next_position(c: Any, pipeline_id: str, stage_id: str | None) -> int:
    row = c.execute(
        "SELECT COALESCE(MAX(position), 0) FROM pipeline_notes WHERE pipeline_id=? AND stage_id IS ?",
        (pipeline_id, stage_id),
    ).fetchone()
    return int(row[0]) + 1


def _log(c: Any, note_id: str, by: str, kind: str, line: str, before: Row | None = None) -> None:
    c.execute(
        "INSERT INTO pipeline_note_changes (note_id, by_id, kind, line, before, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (note_id, by, kind, line[:LINE_MAX], json.dumps(before) if before else None, H.now()),
    )


def _line(value: Any, what: str) -> str:
    line = " ".join(str(value or "").split())
    if not line:
        raise Problem("invalid", f"Say in one line what changed and why ({what}).", 422)
    return line[:LINE_MAX]


def _insert(c: Any, by: str, pipeline: Row, stage: Row | None, data: Row, state: str) -> Row:
    ts, nid = H.now(), _id()
    stage_id = stage["id"] if stage else None
    c.execute(
        "INSERT INTO pipeline_notes (id, pipeline_id, stage_id, note, why, since, evidence, guard, state, position, "
        "created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            nid,
            pipeline["id"],
            stage_id,
            data["note"],
            data["why"],
            data["since"],
            data["evidence"],
            data["guard"],
            state,
            _next_position(c, pipeline["id"], stage_id) if state == "active" else 0,
            by,
            ts,
            ts,
        ),
    )
    return get(c, nid)


def add(c: Any, by: str, pipeline_id: str, stage_id: str | None, fields: Row) -> Row:
    """A line for a Goal, written by a person who may change the pipeline: appended at once, the note kept."""
    pipeline = _pipeline(c, pipeline_id)
    stage = _stage(c, pipeline["id"], stage_id)
    _refuse_writer(c, by, pipeline)
    data = _fields(fields)
    note = _insert(c, by, pipeline, stage, data, "active")
    _log(c, note["id"], by, "added", str(fields.get("line") or "").strip() or f"Added: {data['why']}")
    return _merge(c, by, note)


def goal_line(note: Row) -> str:
    """A note as one line of a Goal: its text, and its why when that is short."""
    why = str(note.get("why") or "").strip().rstrip(".")
    return f"- {note['note']}" + (f" (why: {why})" if why and len(why) <= GOAL_WHY_MAX else "")


def _merge(c: Any, by: str, note: Row) -> Row:
    """Append the note to its stage's or pipeline's Goal and retire it there, refused when the Goal has no room."""
    line = goal_line(note)
    if note["stage_id"]:
        row = c.execute("SELECT purpose FROM stages WHERE id=?", (note["stage_id"],)).fetchone()
        text = str(row["purpose"] or "") if row else ""
    else:
        row = c.execute("SELECT goal FROM pipelines WHERE id=?", (note["pipeline_id"],)).fetchone()
        text = str(row["goal"] or "") if row else ""
    merged = f"{text.rstrip()}\n{line}" if text.strip() else line
    if len(merged) > GOAL_MAX:
        raise Problem(
            "conflict", f"The Goal has no room for this line (at most {GOAL_MAX} characters): shorten it first.", 409
        )
    ts = H.now()
    if note["stage_id"]:
        c.execute("UPDATE stages SET purpose=?, updated_at=? WHERE id=?", (merged, ts, note["stage_id"]))
    else:
        c.execute("UPDATE pipelines SET goal=?, updated_at=? WHERE id=?", (merged, ts, note["pipeline_id"]))
    # An editor open on the pipeline saves against its version, so it reloads instead of writing the old Goal back.
    c.execute(
        "UPDATE pipelines SET settings_version = settings_version + 1, updated_at=? WHERE id=?",
        (ts, note["pipeline_id"]),
    )
    c.execute("UPDATE pipeline_notes SET state='retired', updated_at=? WHERE id=?", (ts, note["id"]))
    _log(c, note["id"], by, "retired", MERGED)
    return get(c, note["id"])


def _refuse_writer(c: Any, by: str, pipeline: Row) -> None:
    if H.is_human(by) and may_change(c, by, pipeline):
        return
    if not H.is_human(by):
        raise Problem("forbidden", "A bot never changes a Goal or its notes: a person edits the Goal.", 403)
    raise Problem("forbidden", "Only the pipeline's owner, its manager and Admins change its Goal and notes.", 403)


def edit(c: Any, by: str, note_id: str, fields: Row, line: str, revision: int | None = None) -> Row:
    """Change a note in force against the revision read; the line on what changed and why is required."""
    note = get(c, note_id)
    pipeline = _pipeline(c, note["pipeline_id"])
    _refuse_writer(c, by, pipeline)
    if note["state"] != "active":
        raise Problem("conflict", f"Only a note in force is edited; this one is {note['state']}.", 409)
    if revision is not None and revision != note["revision"]:
        raise Problem("conflict", "The note changed since you read it. Read it again.", 409)
    said = _line(line, "a required line under the note")
    data = _fields(fields, base=note)
    before = {k: note[k] for k in ("note", "why", "since", "evidence", "guard")}
    if data == before:
        raise Problem("invalid", "Nothing changed.", 422)
    c.execute(
        "UPDATE pipeline_notes SET note=?, why=?, since=?, evidence=?, guard=?, revision=revision+1, updated_at=? "
        "WHERE id=?",
        (data["note"], data["why"], data["since"], data["evidence"], data["guard"], H.now(), note_id),
    )
    _log(c, note_id, by, "edited", said, before)
    return get(c, note_id)


def retire(c: Any, by: str, note_id: str, line: str) -> Row:
    """Take a note out of force; it stays readable with its lines. The line on why is required."""
    note = get(c, note_id)
    _refuse_writer(c, by, _pipeline(c, note["pipeline_id"]))
    if note["state"] != "active":
        raise Problem("conflict", f"Only a note in force is retired; this one is {note['state']}.", 409)
    said = _line(line, "why it is retired")
    c.execute("UPDATE pipeline_notes SET state='retired', updated_at=? WHERE id=?", (H.now(), note_id))
    _log(c, note_id, by, "retired", said)
    return get(c, note_id)


def listing(c: Any, pipeline_id: str, *, states: tuple[str, ...] = ("active",)) -> Row:
    """A pipeline's notes in `states`: its own and each stage's, in order, with each note's change lines."""
    pipeline = _pipeline(c, pipeline_id)
    marks = ",".join("?" * len(states))
    rows = [
        dict(r)
        for r in c.execute(
            f"SELECT * FROM pipeline_notes WHERE pipeline_id=? AND state IN ({marks}) ORDER BY position, created_at",
            (pipeline["id"], *states),
        ).fetchall()
    ]
    for row in rows:
        row["changes"] = changes(c, row["id"])
    stages = c.execute(
        "SELECT id, name FROM stages WHERE pipeline_id=? AND retired_at IS NULL ORDER BY position, id",
        (pipeline["id"],),
    ).fetchall()
    return {
        "pipeline": {"id": pipeline["id"], "name": pipeline["name"]},
        "notes": [r for r in rows if not r["stage_id"]],
        "stages": [
            {"id": s["id"], "name": s["name"], "notes": [r for r in rows if r["stage_id"] == s["id"]]} for s in stages
        ],
    }


def _active(c: Any, pipeline_id: str, stage_id: str | None) -> list[Row]:
    return [
        dict(r)
        for r in c.execute(
            "SELECT * FROM pipeline_notes WHERE pipeline_id=? AND stage_id IS ? AND state='active' "
            "ORDER BY position, created_at",
            (pipeline_id, stage_id),
        ).fetchall()
    ]


def _bullet(note: Row) -> str:
    evidence = f" ({note['evidence']})" if note["evidence"] else ""
    out = f"- {note['note']} Why: {note['why'].rstrip('.')}. Since {note['since']}{evidence}."
    return out


def render(title: str, goal: str, notes: list[Row]) -> str:
    """One Goal as the turn reads it: a heading, the Goal's text, and any note still in force after it."""
    goal = goal.strip()
    if not goal and not notes:
        return ""
    lines = [f"Goal for {title} (what it is for and what to know; follow it):"]
    if goal:
        lines.append(goal)
    lines.extend(_bullet(n) for n in notes)
    return "\n".join(lines)


def for_task(c: Any, task: Row) -> Row:
    """The task's two Goals as the runner sends them: {"pipeline": text, "stage": text}, each left out when it is
    empty. Empty when the task is in no pipeline or neither has a Goal, so the turn reads as before."""
    pipeline_id = task.get("pipeline_id")
    if not pipeline_id:
        return {}
    pipeline = c.execute("SELECT id, name, goal FROM pipelines WHERE id=?", (pipeline_id,)).fetchone()
    if not pipeline:
        return {}
    out: Row = {}
    listed = render(str(pipeline["name"]), str(pipeline["goal"] or ""), _active(c, pipeline_id, None))
    if listed:
        out["pipeline"] = listed
    stage_id = task.get("stage_id")
    if stage_id:
        stage = c.execute("SELECT id, name, purpose FROM stages WHERE id=?", (stage_id,)).fetchone()
        if stage:
            listed = render(str(stage["name"]), str(stage["purpose"] or ""), _active(c, pipeline_id, stage_id))
            if listed:
                out["stage"] = listed
    return out
