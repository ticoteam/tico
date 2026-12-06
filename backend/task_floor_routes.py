# pyright: strict
"""A pipeline manager's Log (S10), its visits, and the Floor, read from the pipelines' own tables.

GET /api/v2/pipelines/{id}/log: each push past, each snooze a bot made with no end date, and each save of the pipeline
(Tico's included), newest first. GET /api/v2/company/floor is the Floor, Company's first card (backend/company_floor.py).
"""

import base64
import json
import sqlite3
from contextlib import AbstractContextManager
from typing import Any, cast

from fastapi import Request

from . import api_routing
from . import company_floor as _floor
from . import pipeline_changes
from .store import H as _H
from .store import Problem
from .api_contract import api_v2, error
from .deps import Injected

H: Any = _H

LOG_LIMIT = 100
VISITS_MAX = 500
VISIT_FIELDS = ("id", "task_id", "number", "stage_id", "entered_at", "entered_how", "left_at", "how", "by_id")


def _and(words: list[str]) -> str:
    """`A`, `A and B`, `A, B and C`."""
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def _save_text(c: Any, by: str, detail: dict[str, Any], pipeline_id: str) -> str:
    """What a pipeline save says in the Log. Tico's move of untouched preset wording names the stages it moved (the goal
    for the pipeline's own goal); any other save names its first change from and to (pipeline_changes.sentence)."""
    who = H.actor_name(c, by)
    moved = detail.get("newer_preset_text")
    if not moved:
        return pipeline_changes.sentence(c, by, pipeline_id, detail)[0]
    names = {
        str(r["id"]): r["name"] for r in c.execute("SELECT id,name FROM stages WHERE pipeline_id=?", (pipeline_id,))
    }
    where: list[str] = []
    for path in moved:
        label = "the goal" if path.endswith("/goal") else names.get(path.split("/")[0])
        if label and label not in where:
            where.append(label)
    return f"{who} updated check wording to the new default" + (f" on {_and(where)}" if where else "")


def log(c: Any, pipeline_id: str, visible_sql: str) -> list[dict[str, Any]]:
    """The manager rail's Log (S10): each push past out of a stage of this pipeline, each snooze a bot made with no end
    date on one of its tasks, and each save of the pipeline (`pipeline.save`, written to events with the pipeline as its
    target), and each change a person made to a rule in force on it (`pipeline.rule`), newest first. Tasks by title; a
    task the reader may not read is left out."""
    t_visible = f"t.id IN (SELECT id FROM tasks WHERE {visible_sql})"
    lines: list[dict[str, Any]] = []
    for at, by, title, stage, why, tid in c.execute(
        "SELECT v.left_at, v.by_id, t.title, s.name, v.why, t.id FROM visits v JOIN stages s ON s.id=v.stage_id "
        "JOIN tasks t ON t.id=v.task_id "
        f"WHERE s.pipeline_id=? AND v.how='pushed_past' AND {t_visible} ORDER BY v.left_at DESC LIMIT ?",
        (pipeline_id, LOG_LIMIT),
    ):
        text = f"{H.actor_name(c, by) if by else 'Someone'} moved {title or 'a task'} past {stage}"
        lines.append({"at": at, "text": text, "task_id": tid, "by": by, "why": why or ""})
    for at, by, title, why, tid in c.execute(
        "SELECT z.created_at, z.by_id, t.title, z.why, t.id FROM snoozes z JOIN tasks t ON t.id=z.task_id "
        f"WHERE t.pipeline_id=? AND z.until_at IS NULL AND z.by_id LIKE 'bot:%' AND {t_visible} "
        "ORDER BY z.created_at DESC LIMIT ?",
        (pipeline_id, LOG_LIMIT),
    ):
        text = f"{H.actor_name(c, by)} snoozed {title or 'a task'} with no end"
        lines.append({"at": at, "text": text, "task_id": tid, "by": by, "why": why or ""})
    for at, by, detail in c.execute(
        "SELECT created_at, actor, detail FROM events WHERE action='pipeline.save' AND target=? "
        "ORDER BY created_at DESC LIMIT ?",
        (pipeline_id, LOG_LIMIT),
    ):
        data = H._json(detail, {})
        text = _save_text(c, by, data, pipeline_id)
        every = [] if data.get("newer_preset_text") else pipeline_changes.sentence(c, by, pipeline_id, data)[1]
        lines.append(
            {
                "at": at,
                "text": text,
                "task_id": None,
                "by": by,
                "why": "",
                "version": data.get("version"),
                "changes": every,
            }
        )
    for at, by, detail in c.execute(
        "SELECT created_at, actor, detail FROM events WHERE action='pipeline.rule' AND target=? "
        "ORDER BY created_at DESC LIMIT ?",
        (pipeline_id, LOG_LIMIT),
    ):
        data = H._json(detail, {})
        rid = str(data.get("rule") or "")
        if rid:
            rule_row = c.execute("SELECT target_id FROM stage_rules WHERE id=?", (rid,)).fetchone()
            tid = str(rule_row[0] or "") if rule_row else ""
            if tid and not c.execute(f"SELECT 1 FROM tasks WHERE id=? AND ({visible_sql})", (tid,)).fetchone():
                continue  # never leak private task-scoped rule changes in pipeline log
        # A rule in force on it changed, such as a timer's hours (pipeline_settings.rule_changed): no version.
        text, every = pipeline_changes.rule_sentence(c, by, pipeline_id, data)
        lines.append({"at": at, "text": text, "task_id": None, "by": by, "why": "", "version": None, "changes": every})
    lines.sort(key=lambda line: line["at"] or "", reverse=True)
    return lines[:LOG_LIMIT]


def _visits_token(key: list[str]) -> str:
    return base64.urlsafe_b64encode(json.dumps(key, separators=(",", ":")).encode()).decode().rstrip("=")


def _visits_start(token: str) -> list[str]:
    """The (entered_at, visit id) a page's `next_after` carries, checked: 422 `after` for anything else."""
    key: Any = None
    if len(token) < 600:
        try:
            key = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode())
        except (ValueError, UnicodeDecodeError):
            key = None
    parts = cast("list[Any]", key) if isinstance(key, list) else []
    if len(parts) != 2 or not all(isinstance(part, str) for part in parts):
        raise Problem("after", "after is a page's next_after", 422)
    return cast("list[str]", parts)


def visits(
    c: Any, pipeline_id: str, visible_sql: str, after: list[str] | None, since: str | None, limit: int
) -> dict[str, Any]:
    """A page of the visits to this pipeline's stages, oldest first by (entered_at, id), of the tasks the reader may
    read: each task's stay in a stage, as stored. `next_after` is the next page's start while there is more; `cursor`
    is where this page ended (or `after` again when nothing came after it): a client tailing the feed reads after it
    later. The feed is ordered by when a visit was entered, and a visit is sent once: a change to a visit already sent
    does not move the cursor. Most leaves enter the task's next visit here, but a move to another pipeline leaves
    this one with nothing new in it, and an undone close or a reopen can change a visit entered earlier. A client
    that tracks open visits reads again from its oldest open visit's entered_at (`since`) now and then."""
    where, args = ["s.pipeline_id=?", f"t.id IN (SELECT id FROM tasks WHERE {visible_sql})"], [pipeline_id]
    if after is not None:
        where.append("(v.entered_at, v.id) > (?, ?)")
        args += after
    if since is not None:
        where.append("v.entered_at >= ?")
        args.append(since)
    rows = c.execute(
        "SELECT v.id, v.task_id, t.number, v.stage_id, v.entered_at, v.entered_how, v.left_at, v.how, v.by_id "
        "FROM visits v JOIN stages s ON s.id=v.stage_id JOIN tasks t ON t.id=v.task_id "
        f"WHERE {' AND '.join(where)} ORDER BY v.entered_at, v.id LIMIT ?",
        (*args, limit + 1),
    ).fetchall()
    page = [dict(zip(VISIT_FIELDS, row, strict=True)) for row in rows[:limit]]
    last = [page[-1]["entered_at"], page[-1]["id"]] if page else after
    cursor = _visits_token(last) if last is not None else None
    return {"visits": page, "next_after": cursor if len(rows) > limit else None, "cursor": cursor}


router = api_routing.router()


@router.get(
    "/api/v2/company/floor",
    **api_v2(
        "Pipelines",
        "getCompanyFloor",
        "The Floor (Company's first card): each live pipeline you see, its tasks in and out over a day and a week, and each work stage's open tasks by who holds them (the 12 most loaded, the rest summed) and how many are in your Needs you",
        "CompanyFloor",
    ),
)
def company_floor(request: Request, deps: Injected):
    """The Floor: each live pipeline the reader sees, its in and out rates, and each work stage's open tasks by
    who holds them (backend/company_floor.py)."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.domain
    # A read snapshot, so its Needs-you count reads the open tasks in batches (waiting_on.prime, read_cache).
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
        return _floor.floor(c, auth, who)


@router.get(
    "/api/v2/pipelines/{pipeline_id}/log",
    **api_v2(
        "Pipelines",
        "getPipelineLog",
        "The manager rail's Log: each push past, each snooze with no end date, and each pipeline save, newest first",
        "PipelineLog",
    ),
)
def pipeline_log(request: Request, pipeline_id: str, deps: Injected):
    """The manager rail's Log and Learned (S10). Learned has no source in this engine yet: it is always empty."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.domain
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
        if not c.execute("SELECT 1 FROM pipelines WHERE id=?", (pipeline_id,)).fetchone():
            raise Problem("not_found", "No such pipeline", 404)
        return {"log": log(c, pipeline_id, auth.task_sql(c, who)), "learned": []}  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task_sql


@router.get(
    "/api/v2/pipelines/{pipeline_id}/visits",
    **api_v2(
        "Pipelines",
        "listPipelineVisits",
        "Each stay of a task in one of this pipeline's stages (when it came in and how, when it left and how, and "
        "who moved it), oldest first, of the tasks the caller may read; after=<next_after> pages, after=<cursor> later "
        "reads only what came since, since=<ISO time or 7d> starts at a time, limit 1-500 (200). Ordered by entered_at, "
        "each visit sent once: a later change to one already sent (a move to another pipeline, an undone close or "
        "a reopen) does not come again, so a client tracking open visits reads again from its oldest open visit's "
        "entered_at (since) now and then",
        "PipelineVisits",
        parameters={
            "after": "A page's next_after or cursor: the visits after it",
            "since": "An ISO date/time or a duration such as 7d: only visits entered then or later",
            "limit": "At most this many visits, 1 to 500",
        },
        responses={"404": error("not_found: no such pipeline")},
    ),
)
def pipeline_visits(
    request: Request,
    pipeline_id: str,
    deps: Injected,
    after: str | None = None,
    since: str | None = None,
    limit: int = 200,
):
    """A pipeline's visits as a feed (`visits`), for a client that works out its own flow measures."""
    from .views import since_time

    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.domain
    if limit < 1 or limit > VISITS_MAX:
        raise Problem("limit", f"limit is between 1 and {VISITS_MAX}", 422)
    start = _visits_start(after) if after is not None else None
    try:
        at = since_time(since) if since else None
    except (Problem, OverflowError, ValueError):  # a duration too long for a date, or a year out of range
        raise Problem("since", "since is an ISO date/time or a duration such as 7d", 422) from None
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
        if not c.execute("SELECT 1 FROM pipelines WHERE id=?", (pipeline_id,)).fetchone():
            raise Problem("not_found", "No such pipeline", 404)
        return visits(c, pipeline_id, auth.task_sql(c, who), start, at, limit)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task_sql
