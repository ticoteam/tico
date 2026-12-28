"""Growth and Success Experiments Building gates stop hardcoding 'Release report'.

Existing pipelines still on the unedited shipped wording move to an unnamed page gate (`line: 'Go-live'`, no fixed
`settings.document`) so each channel agent publishes under whatever label fits its experiment. User-edited stages stay
untouched. Running again changes nothing.
"""

import json
from datetime import datetime, timezone

OLD_BUILDING_PURPOSE = (
    "Make the real thing, not yet live: the email, the page change, the ad. Write the Release report: what goes "
    "live. Writing it here submits it; a person approves it before it goes live."
)
NEW_BUILDING_PURPOSE = (
    "Make the real thing, not yet live: the email, the page change, the ad. Publish a page showing what goes "
    "live with a clear label (such as Ad launch or Email draft). Publishing it here submits it; a person "
    "approves it before it goes live."
)
OLD_GROWTH_RUNNING_PURPOSE = (
    "Put it live as the Release report approved it: one approval covers the total spend, audience, allowed edits and "
    "end date. Add the idea:live label and the live URL to the task note, then snooze this task to its end date. When "
    "it wakes, measure from the day it went live, tag the result and write its Results. If it is kept and watched, file "
    "a Monitoring task as its follow-up first."
)
NEW_GROWTH_RUNNING_PURPOSE = (
    "Put it live as approved: one approval covers the total spend, audience, allowed edits and "
    "end date. Add the idea:live label and the live URL to the task note, then snooze this task to its end date. When "
    "it wakes, measure from the day it went live, tag the result and write its Results. If it is kept and watched, file "
    "a Monitoring task as its follow-up first."
)

PRESET_EARLIER: dict[str, tuple[str, ...]] = {
    "growth-experiments-building/purpose": (OLD_BUILDING_PURPOSE,),
    "growth-experiments-building/page/line": ("Release report",),
    "growth-experiments-running/purpose": (OLD_GROWTH_RUNNING_PURPOSE,),
    "success-experiments-building/purpose": (OLD_BUILDING_PURPOSE,),
    "success-experiments-building/page/line": ("Release report",),
}

BUILDING_STAGES = ("growth-experiments-building", "success-experiments-building")


def _norm(text: object) -> str:
    return " ".join(str(text or "").split())


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def up(conn) -> None:
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"pipelines", "stages", "requirements"} <= tables:
        return
    ts = _now()
    touched: set[str] = set()

    for stage_id in BUILDING_STAGES:
        stage = conn.execute("SELECT pipeline_id, purpose FROM stages WHERE id=?", (stage_id,)).fetchone()
        if not stage:
            continue
        pipeline_id, purpose = stage[0], stage[1]
        if _norm(purpose) == _norm(OLD_BUILDING_PURPOSE):
            conn.execute("UPDATE stages SET purpose=?, updated_at=? WHERE id=?", (NEW_BUILDING_PURPOSE, ts, stage_id))
            touched.add(pipeline_id)
        reqs = conn.execute(
            "SELECT id, line, settings FROM requirements "
            "WHERE stage_id=? AND visit_id IS NULL AND kind='page' AND withdrawn_at IS NULL",
            (stage_id,),
        ).fetchall()
        for rid, line, raw_settings in reqs:
            try:
                settings = json.loads(raw_settings or "{}")
            except ValueError:
                settings = {}
            if not isinstance(settings, dict):
                settings = {}
            changed = False
            next_line = line
            if _norm(line) == "Release report":
                next_line = "Go-live"
                changed = True
            if settings.get("document") == "Release report":
                settings = {k: v for k, v in settings.items() if k != "document"}
                changed = True
            if changed:
                conn.execute(
                    "UPDATE requirements SET line=?, settings=? WHERE id=?",
                    (next_line, json.dumps(settings), rid),
                )
                touched.add(pipeline_id)

    running = conn.execute("SELECT pipeline_id, purpose FROM stages WHERE id='growth-experiments-running'").fetchone()
    if running and _norm(running[1]) == _norm(OLD_GROWTH_RUNNING_PURPOSE):
        conn.execute(
            "UPDATE stages SET purpose=?, updated_at=? WHERE id='growth-experiments-running'",
            (NEW_GROWTH_RUNNING_PURPOSE, ts),
        )
        touched.add(running[0])

    for pipeline_id in touched:
        conn.execute(
            "UPDATE pipelines SET settings_version = settings_version + 1, updated_at=? WHERE id=?",
            (ts, pipeline_id),
        )
