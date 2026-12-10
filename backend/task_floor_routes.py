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

from fastapi import Request, Response

from . import api_routing
from . import company_floor as _floor
from . import pipeline_changes, task_reads
from .store import H as _H
from .store import Problem
from .api_contract import api_v2, error
from .deps import Injected

H: Any = _H

LOG_LIMIT = 100
VISITS_MAX = 500
VISIT_FIELDS = ("id", "task_id", "number", "stage_id", "entered_at", "entered_how", "left_at", "how", "by_id")
EVENTS_MAX = 2000
EVENT_FIELDS = ("id", "task_id", "number", "at", "actor_id", "kind", "old", "new")
EVENT_KINDS_MAX = 20
EVENT_STAGES_MAX = 50
MOVE_KINDS = ("move", "step")
TASKS_MAX = 2000
TASK_STATUSES = frozenset({"open", "done", "closed"})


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


def _csv_filter(raw: str | None, name: str, cap: int) -> list[str]:
    if raw is None:
        return []
    parts = [part.strip() for part in raw.split(",")]
    if not parts or any(not part or len(part) > 128 for part in parts) or len(parts) > cap:
        raise Problem(name, f"{name} is a comma-separated list of 1 to {cap} values", 422)
    return list(dict.fromkeys(parts))


def events(
    c: Any,
    auth: Any,
    who: Any,
    pipeline_id: str,
    visible_sql: str,
    after: list[str] | None,
    since: str | None,
    until: str | None,
    kinds: list[str],
    stages: list[str],
    limit: int,
) -> dict[str, Any]:
    """A page of task history events for this pipeline, oldest first by (created_at, id), of the tasks the reader may
    read. `old` and `new` carry stage ids for stage moves (`move`, `step`) only; other kinds omit payload text so
    structured flow analytics never leak prose. Hidden teammates on `actor_id` are masked identically to task reads."""
    from . import teammate_access

    where: list[str] = [
        "e.subject_type='task'",
        "t.pipeline_id=?",
    ]
    if visible_sql != "1":
        where.append(f"t.id IN (SELECT id FROM tasks WHERE {visible_sql})")
    args: list[Any] = [pipeline_id]
    if kinds:
        marks = ",".join("?" * len(kinds))
        where.append(f"e.kind IN ({marks})")
        args.extend(kinds)
    if stages:
        # Always gate stage filtering to move/step rows so `stage` can never probe `new` on prose/other kinds.
        where.append("e.kind IN ('move', 'step')")
        marks = ",".join("?" * len(stages))
        where.append(f"e.new IN ({marks})")
        args.extend(stages)
    if after is not None:
        where.append("(e.created_at, e.id) > (?, ?)")
        args.extend(after)
    if since is not None:
        where.append("e.created_at >= ?")
        args.append(since)
    if until is not None:
        where.append("e.created_at < ?")
        args.append(until)
    rows = c.execute(
        "SELECT e.id, e.subject_id, t.number, e.created_at, e.actor_id, e.kind, "
        "CASE WHEN e.kind IN ('move', 'step') THEN e.old END, "
        "CASE WHEN e.kind IN ('move', 'step') THEN e.new END, "
        "t.owner_id, t.requester_id, t.assignee_id, t.conversation_id "
        "FROM history_events e JOIN tasks t ON t.id=e.subject_id "
        f"WHERE {' AND '.join(where)} ORDER BY e.created_at, e.id LIMIT ?",
        (*args, limit + 1),
    ).fetchall()
    known: Any = teammate_access.Known(c, who, auth)
    hidden_people: set[str] = known.people
    me = str(getattr(who, "actor", "") or "")
    me_human = H.is_human(me)
    page: list[dict[str, Any]] = []
    for row in rows[:limit]:
        actor_id = row[4]
        if hidden_people and actor_id in hidden_people:
            owner_id, requester_id, assignee_id, conversation_id = row[8], row[9], row[10], row[11]
            party_assignee = assignee_id if me_human else None
            if me not in (owner_id, requester_id, party_assignee) and not known.member(conversation_id):
                actor_id = ""
        page.append(
            {
                "id": str(row[0]),
                "task_id": str(row[1]),
                "number": row[2],
                "at": str(row[3] or ""),
                "actor_id": actor_id,
                "kind": str(row[5] or ""),
                "old": row[6],
                "new": row[7],
            }
        )
    last = [page[-1]["at"], page[-1]["id"]] if page else after
    cursor = _visits_token(last) if last is not None else None
    return {"events": page, "next_after": cursor if len(rows) > limit else None, "cursor": cursor}


def _resolve_actor_filter(c: Any, who: Any, raw: str | None) -> str | None:
    if raw is None:
        return None
    val = raw.strip()
    if not val:
        return None
    if val.lower() == "me":
        return str(getattr(who, "actor", "") or "")
    resolved = H.resolve_actor(c, val)
    return str(resolved) if resolved else val


def tasks_feed(
    c: Any,
    auth: Any,
    who: Any,
    pipeline_id: str,
    visible_sql: str,
    after: list[str] | None,
    statuses: list[str],
    stages: list[str],
    owner: str | None,
    assignee: str | None,
    updated_since: str | None,
    limit: int,
) -> dict[str, Any]:
    """A fast, lean page of tasks in this pipeline for flow/analytics clients: only core task metadata, link URLs,
    and task roles (3 indexed queries per page, up to 2000 rows), respecting task privacy and teammate visibility."""
    from . import teammate_access

    where: list[str] = ["pipeline_id=?"]
    if visible_sql != "1":
        where.append(f"({visible_sql})")
    args: list[Any] = [pipeline_id]
    if statuses:
        marks = ",".join("?" * len(statuses))
        where.append(f"status IN ({marks})")
        args.extend(statuses)
    if stages:
        marks = ",".join("?" * len(stages))
        where.append(f"stage_id IN ({marks})")
        args.extend(stages)
    if owner:
        where.append("owner_id=?")
        args.append(owner)
    if assignee:
        where.append("(assignee_id=? OR (assignee_id IS NULL AND human_id=?))")
        args.extend((assignee, assignee))
    if updated_since is not None:
        where.append("COALESCE(updated_at, created_at, '') >= ?")
        args.append(updated_since)
    if after is not None:
        where.append("(COALESCE(created_at, ''), id) > (?, ?)")
        args.extend(after)
    rows = c.execute(
        "SELECT id, number, title, owner_id, assignee_id, human_id, status, stage_id, "
        "created_at, updated_at, done_at, closed_at, requester_id, conversation_id "
        f"FROM tasks WHERE {' AND '.join(where)} ORDER BY COALESCE(created_at, ''), id LIMIT ?",
        (*args, limit + 1),
    ).fetchall()
    kept = rows[:limit]
    ids = [str(row[0]) for row in kept]
    links_by_task: dict[str, list[str]] = {tid: [] for tid in ids}
    roles_by_task: dict[str, dict[str, list[str]]] = {tid: {} for tid in ids}
    if ids:
        # SQLite SQLITE_MAX_VARIABLE_NUMBER is 32766 on modern builds, chunk at 500 to stay conservative.
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            marks = ",".join("?" * len(chunk))
            for tid, url in c.execute(
                f"SELECT task_id, url FROM task_links WHERE task_id IN ({marks}) ORDER BY created_at",
                chunk,
            ):
                if url:
                    links_by_task[str(tid)].append(str(url))
            for tid, role, actor in c.execute(
                f"SELECT task_id, role, actor FROM task_roles WHERE task_id IN ({marks})",
                chunk,
            ):
                roles_by_task[str(tid)].setdefault(str(role), []).append(str(actor))
    known: Any = teammate_access.Known(c, who, auth)
    hidden_people: set[str] = known.people
    me = str(getattr(who, "actor", "") or "")
    me_human = H.is_human(me)
    page: list[dict[str, Any]] = []
    for row in kept:
        tid = str(row[0])
        owner_id = row[3]
        assignee_id = row[4] or row[5]
        task_roles = roles_by_task[tid]
        if hidden_people:
            requester_id, conversation_id = row[12], row[13]
            party_assignee = assignee_id if me_human else None
            if me not in (owner_id, requester_id, party_assignee) and not known.member(conversation_id):
                if owner_id in hidden_people:
                    owner_id = ""
                if assignee_id in hidden_people:
                    assignee_id = ""
                if task_roles:
                    task_roles = {r: [a for a in actors if a not in hidden_people] for r, actors in task_roles.items()}
                    task_roles = {r: actors for r, actors in task_roles.items() if actors}
        page.append(
            {
                "id": tid,
                "number": row[1],
                "title": str(row[2] or ""),
                "owner_id": owner_id,
                "assignee_id": assignee_id,
                "status": str(row[6] or ""),
                "stage_id": row[7],
                "created_at": row[8],
                "updated_at": row[9],
                "done_at": row[10],
                "closed_at": row[11],
                "links": links_by_task[tid],
                "roles": task_roles,
            }
        )
    last = [str(page[-1]["created_at"] or ""), page[-1]["id"]] if page else after
    cursor = _visits_token(last) if last is not None else None
    return {"tasks": page, "next_after": cursor if len(rows) > limit else None, "cursor": cursor}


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


@router.get(
    "/api/v2/pipelines/{pipeline_id}/events",
    **api_v2(
        "Pipelines",
        "listPipelineEvents",
        "Task history events on this pipeline (stage moves with from/to stage ids, plus other task event kinds without "
        "prose payloads), oldest first, of the tasks the caller may read; kind=<csv> narrows to event kinds (such as "
        "move), stage=<csv> narrows to moves entering those stages, since=<ISO time or 7d> and until=<ISO time or 7d> "
        "bound created_at, after=<next_after|cursor> pages or tails, limit 1-2000 (500)",
        "PipelineEvents",
        parameters={
            "kind": "Optional comma-separated event kinds (e.g. move,link)",
            "stage": "Optional comma-separated destination stage ids (filters to moves entering those stages)",
            "since": "An ISO date/time or a duration such as 7d: only events at or after this time",
            "until": "An ISO date/time or a duration such as 7d: only events before this time",
            "after": "A page's next_after or cursor: the events after it",
            "limit": "At most this many events, 1 to 2000",
        },
        responses={"404": error("not_found: no such pipeline")},
    ),
)
def pipeline_events(
    request: Request,
    pipeline_id: str,
    deps: Injected,
    kind: str | None = None,
    stage: str | None = None,
    since: str | None = None,
    until: str | None = None,
    after: str | None = None,
    limit: int = 500,
):
    """A pipeline's task history events as a keyset-paged feed (`events`), for any flow or stage-transition query."""
    from .views import since_time

    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.domain
    if limit < 1 or limit > EVENTS_MAX:
        raise Problem("limit", f"limit is between 1 and {EVENTS_MAX}", 422)
    start = _visits_start(after) if after is not None else None
    kinds = _csv_filter(kind, "kind", EVENT_KINDS_MAX)
    stages = _csv_filter(stage, "stage", EVENT_STAGES_MAX)
    try:
        since_at = since_time(since) if since else None
    except (Problem, OverflowError, ValueError):
        raise Problem("since", "since is an ISO date/time or a duration such as 7d", 422) from None
    try:
        until_at = since_time(until) if until else None
    except (Problem, OverflowError, ValueError):
        raise Problem("until", "until is an ISO date/time or a duration such as 7d", 422) from None
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
        if not c.execute("SELECT 1 FROM pipelines WHERE id=?", (pipeline_id,)).fetchone():
            raise Problem("not_found", "No such pipeline", 404)
        visible_sql: str = auth.task_sql(c, who)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task_sql
        return events(c, auth, who, pipeline_id, visible_sql, start, since_at, until_at, kinds, stages, limit)


@router.get(
    "/api/v2/pipelines/{pipeline_id}/tasks",
    **api_v2(
        "Pipelines",
        "listPipelineTasks",
        "Lean, fast feed of tasks in this pipeline (core metadata, link URLs, and roles), oldest first, of the tasks "
        "the caller may read; supports status/stage/owner/assignee/updated_since filters, keyset paging (limit 1-2000), "
        "and ETag/304",
        "PipelineTasks",
        parameters={
            "status": "Optional comma-separated statuses: open, done, closed (omit for all)",
            "stage": "Optional comma-separated stage ids",
            "owner": "Optional current holder actor id or 'me'",
            "assignee": "Optional assignee actor id or 'me'",
            "updated_since": "An ISO date/time or duration such as 7d: only tasks updated then or later",
            "after": "A page's next_after: the tasks after it",
            "limit": "At most this many tasks, 1 to 2000",
        },
        responses={"404": error("not_found: no such pipeline")},
    ),
)
def pipeline_tasks(
    request: Request,
    response: Response,
    pipeline_id: str,
    deps: Injected,
    status: str | None = None,
    stage: str | None = None,
    owner: str | None = None,
    assignee: str | None = None,
    updated_since: str | None = None,
    after: str | None = None,
    limit: int = 500,
):
    """Lean task feed for a pipeline (flow/analytics/reporting), avoiding heavy board-UI enrichment."""
    from .views import since_time

    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.domain
    if limit < 1 or limit > TASKS_MAX:
        raise Problem("limit", f"limit is between 1 and {TASKS_MAX}", 422)
    start = _visits_start(after) if after is not None else None
    statuses = _csv_filter(status, "status", len(TASK_STATUSES))
    if any(s not in TASK_STATUSES for s in statuses):
        raise Problem("status", "status values must be open, done, or closed", 422)
    stages = _csv_filter(stage, "stage", EVENT_STAGES_MAX)
    try:
        updated_at = since_time(updated_since) if updated_since else None
    except (Problem, OverflowError, ValueError):
        raise Problem("updated_since", "updated_since is an ISO date/time or a duration such as 7d", 422) from None
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
        if not c.execute("SELECT 1 FROM pipelines WHERE id=?", (pipeline_id,)).fetchone():
            raise Problem("not_found", "No such pipeline", 404)
        visible_sql: str = auth.task_sql(c, who)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task_sql
        owner_id = _resolve_actor_filter(c, who, owner)
        assignee_id = _resolve_actor_filter(c, who, assignee)
        answer = tasks_feed(
            c, auth, who, pipeline_id, visible_sql, start, statuses, stages, owner_id, assignee_id, updated_at, limit
        )
    tag = task_reads.etag(f"pipeline-tasks:{pipeline_id}", who.actor, answer)
    if task_reads.fresh(request, tag):
        return task_reads.not_modified(tag)
    response.headers["ETag"] = tag
    return answer
