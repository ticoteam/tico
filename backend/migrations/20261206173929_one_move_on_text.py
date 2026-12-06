"""A stage has one Move on when… text: its extra decision model checks become lines of the first.

A stage judged its first `check` requirement's rubric as its Move on when… text, and each further `check` ("Another
check") as a check of its own. Each further check's text is appended to the first's as one `- ` line, in order, and the
further check is withdrawn as a stage's removed requirement is (`withdrawn_at`, pipeline_settings._write_requirements);
the engine then judges the one text. The one check can be pushed past only when each it holds could be. A text the lines would take past 1000 characters (the stage panel's limit, its
RULE_TEXT_MAX) is left as it was, with every check of the stage, and the migration logs which stage. Running it again
changes nothing: a stage it folded has one check left.
"""

import json
import logging
from datetime import datetime, timezone

log = logging.getLogger(__name__)

TEXT_MAX = 1000


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _rubric(settings):
    try:
        said = json.loads(settings or "{}")
    except ValueError:
        return {}, ""
    said = said if isinstance(said, dict) else {}
    rubric = said.get("rubric")
    return said, rubric if isinstance(rubric, str) else ""


def up(conn):
    if not {"requirements", "stages", "pipelines"} <= _tables(conn):
        return
    rows = conn.execute(
        "SELECT r.id, r.stage_id, r.settings, r.can_push_past, s.pipeline_id FROM requirements r JOIN stages s ON s.id = r.stage_id "
        "WHERE r.kind = 'check' AND r.stage_id IS NOT NULL AND r.withdrawn_at IS NULL "
        "ORDER BY r.stage_id, r.position, r.created_at, r.id"
    ).fetchall()
    stages = {}
    for rid, stage_id, settings, push, pipeline_id in rows:
        stages.setdefault((stage_id, pipeline_id), []).append((rid, settings, push))
    ts = _now()
    kept = []
    for (stage_id, pipeline_id), checks in stages.items():
        if len(checks) < 2:
            continue
        (first_id, first_settings, _), extras = checks[0], checks[1:]
        said, text = _rubric(first_settings)
        lines = [" ".join(_rubric(settings)[1].split()) for _, settings, _ in extras]
        added = "\n".join(f"- {line}" for line in lines if line)
        merged = f"{text.rstrip()}\n{added}" if text.strip() and added else (text.rstrip() or added)
        if len(merged) > TEXT_MAX:
            kept.append(stage_id)
            continue
        push = 1 if all(push for _, _, push in checks) else 0
        conn.execute(
            "UPDATE requirements SET settings=?, can_push_past=? WHERE id=?",
            (json.dumps({**said, "rubric": merged}), push, first_id),
        )
        conn.execute(
            f"UPDATE requirements SET withdrawn_at=? WHERE id IN ({','.join('?' * len(extras))})",
            (ts, *(rid for rid, _, _ in extras)),
        )
        conn.execute(
            "UPDATE pipelines SET settings_version = settings_version + 1, updated_at=? WHERE id=?", (ts, pipeline_id)
        )
    if kept:
        log.warning("Stages left with more than one check, their text has no room for the rest: %s", ", ".join(kept))
