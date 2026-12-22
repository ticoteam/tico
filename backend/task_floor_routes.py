# pyright: strict
"""A pipeline manager's Log (S10), its visits, and the Floor, read from the pipelines' own tables.

GET /api/v2/pipelines/{id}/log: each push past, each snooze a bot made with no end date, and each save of the pipeline
(Tico's included), newest first. GET /api/v2/company/floor is the Floor, Company's first card (backend/company_floor.py).
"""

import base64
import json
import sqlite3
import time
from collections.abc import Callable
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
EVENTS_MAX = 2000
EVENT_BYTES = 262_144
EVENT_SECONDS = 20.0
EVENT_PROGRESS_STEPS = 2000
EVENT_KINDS_MAX = 20
EVENT_STAGES_MAX = 50
EVENT_TASKS_MAX = 200
EVENT_HIDDEN_KINDS = ("entity_id", "goal_id")
EVENT_INCLUDES = frozenset({"tasks"})
EVENT_TASK_DEFAULT_FIELDS = ("id", "number", "title", "status", "stage_id", "owner_id", "assignee_id", "created_at")
EVENT_TASK_FIELDS = frozenset(
    {
        "id",
        "number",
        "title",
        "status",
        "stage_id",
        "owner_id",
        "assignee_id",
        "requester_id",
        "created_at",
        "note",
        "links",
        "roles",
    }
)
EVENT_QUERY_PARAMS = frozenset(
    {
        "kind",
        "stage",
        "tasks",
        "since",
        "until",
        "after",
        "limit",
        "entered",
        "first_entry",
        "include",
        "task_fields",
    }
)
# Read by Agent Ops middleware (`backend/request_guard.py`), matching `task_list_routes._LIST_PASSED`.
EVENT_PASSED_PARAMS = frozenset({"on_behalf_of"})
EVENT_TASK_SQL_CHUNK = 500


def _and(words: list[str]) -> str:
    """`A`, `A and B`, `A, B and C`."""
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def _actor_resolver(c: Any, actors: set[str]) -> Callable[[str], str]:
    """Batch-load human and bot display names matching `H.actor_name` and cache lookups per actor."""
    cache: dict[str, str] = {}
    human_ids = sorted({a[6:] for a in actors if a.startswith("human:") and a[6:]})
    tico_bot = "bot:" + str(H.TICO_ACTOR)
    bot_ids = sorted({a[4:] for a in actors if a.startswith("bot:") and a != tico_bot and a[4:]})
    humans: dict[str, str] = {}
    for part in H.chunks(human_ids):
        for r in c.execute(f"SELECT id, name FROM humans WHERE id IN ({','.join('?' * len(part))})", part):
            humans[str(r[0])] = str(r[1] or "")
    bots: dict[str, str] = {}
    for part in H.chunks(bot_ids):
        for r in c.execute(f"SELECT id, slug, display_name FROM bots WHERE id IN ({','.join('?' * len(part))})", part):
            bots[str(r[0])] = str(r[2] or r[1] or r[0])

    def resolve(actor: Any) -> str:
        actor = str(actor or "")
        if actor in cache:
            return cache[actor]
        if actor.startswith("human:"):
            key = actor[6:]
            name = humans.get(key) or key
        elif actor.startswith("bot:") and actor != tico_bot and actor[4:] in bots:
            name = bots[actor[4:]]
        else:
            name = str(H.actor_name(c, actor))
        cache[actor] = name
        return name

    return resolve


def _save_entry(
    c: Any,
    by: str,
    detail: dict[str, Any],
    pipeline_id: str,
    stage_names: dict[str, str],
    actor_name: Callable[[str], str],
) -> tuple[str, list[str]]:
    """(summary line, detailed change list) for one `pipeline.save` event, evaluating `pipeline_changes.sentence` once."""
    moved = detail.get("newer_preset_text")
    if not moved:
        return pipeline_changes.sentence(c, by, pipeline_id, detail)
    who = actor_name(by)
    where: list[str] = []
    for path in moved:
        label = "the goal" if path.endswith("/goal") else stage_names.get(path.split("/")[0])
        if label and label not in where:
            where.append(label)
    return f"{who} updated check wording to the new default" + (f" on {_and(where)}" if where else ""), []


def _readable(visible_sql: str) -> str:
    """The reader may read task `t`. Asked of each task a query reaches: `t.id IN (SELECT id FROM tasks WHERE ...)`
    asks it of every task the company ever had before the first row comes back."""
    return f"EXISTS (SELECT 1 FROM tasks WHERE tasks.id=t.id AND ({visible_sql}))"


def log(c: Any, pipeline_id: str, visible_sql: str) -> list[dict[str, Any]]:
    """The manager rail's Log (S10): each push past out of a stage of this pipeline, each snooze a bot made with no end
    date on one of its tasks, and each save of the pipeline (`pipeline.save`, written to events with the pipeline as its
    target), and each change a person made to a rule in force on it (`pipeline.rule`), newest first. Tasks by title; a
    task the reader may not read is left out."""
    t_visible = _readable(visible_sql)
    pushed_rows = c.execute(
        "SELECT v.left_at, v.by_id, t.title, s.name, v.why, t.id FROM visits v JOIN stages s ON s.id=v.stage_id "
        "JOIN tasks t ON t.id=v.task_id "
        f"WHERE s.pipeline_id=? AND v.how='pushed_past' AND {t_visible} ORDER BY v.left_at DESC LIMIT ?",
        (pipeline_id, LOG_LIMIT),
    ).fetchall()
    snooze_rows = c.execute(
        "SELECT z.created_at, z.by_id, t.title, z.why, t.id FROM snoozes z JOIN tasks t ON t.id=z.task_id "
        f"WHERE t.pipeline_id=? AND z.until_at IS NULL AND z.by_id LIKE 'bot:%' AND {t_visible} "
        "ORDER BY z.created_at DESC LIMIT ?",
        (pipeline_id, LOG_LIMIT),
    ).fetchall()
    save_rows = [
        (at, by, H._json(detail, {}))
        for at, by, detail in c.execute(
            "SELECT created_at, actor, detail FROM events WHERE action='pipeline.save' AND target=? "
            "ORDER BY created_at DESC LIMIT ?",
            (pipeline_id, LOG_LIMIT),
        ).fetchall()
    ]
    rule_rows = [
        (at, by, H._json(detail, {}))
        for at, by, detail in c.execute(
            "SELECT created_at, actor, detail FROM events WHERE action='pipeline.rule' AND target=? "
            "ORDER BY created_at DESC LIMIT ?",
            (pipeline_id, LOG_LIMIT),
        ).fetchall()
    ]
    actor_ids: set[str] = {str(by) for _, by, _, _, _, _ in pushed_rows if by}
    actor_ids.update(str(by) for _, by, _, _, _ in snooze_rows if by)
    actor_ids.update(str(by) for _, by, data in save_rows if by and data.get("newer_preset_text"))
    actor_name = _actor_resolver(c, actor_ids)
    stage_names = (
        {
            str(r["id"]): str(r["name"])
            for r in c.execute("SELECT id,name FROM stages WHERE pipeline_id=?", (pipeline_id,))
        }
        if any(data.get("newer_preset_text") for _, _, data in save_rows)
        else {}
    )
    lines: list[dict[str, Any]] = []
    for at, by, title, stage, why, tid in pushed_rows:
        text = f"{actor_name(str(by)) if by else 'Someone'} moved {title or 'a task'} past {stage}"
        lines.append({"at": at, "text": text, "task_id": tid, "by": by, "why": why or ""})
    for at, by, title, why, tid in snooze_rows:
        text = f"{actor_name(str(by))} snoozed {title or 'a task'} with no end"
        lines.append({"at": at, "text": text, "task_id": tid, "by": by, "why": why or ""})
    for at, by, data in save_rows:
        text, every = _save_entry(c, by, data, pipeline_id, stage_names, actor_name)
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
    rule_ids = sorted({str(data.get("rule") or "") for _, _, data in rule_rows if data.get("rule")})
    rule_targets: dict[str, str] = {}
    for part in H.chunks(rule_ids):
        for r in c.execute(f"SELECT id, target_id FROM stage_rules WHERE id IN ({','.join('?' * len(part))})", part):
            rule_targets[str(r[0])] = str(r[1] or "")
    for at, by, data in rule_rows:
        rid = str(data.get("rule") or "")
        if rid:
            tid = rule_targets.get(rid, "")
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
    where, args = ["s.pipeline_id=?", _readable(visible_sql)], [pipeline_id]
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


def _csv_filter(raw: str | None, name: str, cap: int, *, code: str | None = None) -> list[str]:
    if raw is None:
        return []
    parts = [part.strip() for part in raw.split(",")]
    if not parts or any(not part or len(part) > 128 for part in parts) or len(parts) > cap:
        raise Problem(code or name, f"{name} is a comma-separated list of 1 to {cap} values", 422)
    return list(dict.fromkeys(parts))


def _load_event_tasks(
    c: Any,
    auth: Any,
    who: Any,
    known: Any,
    task_ids: list[str],
    fields: list[str],
) -> dict[str, dict[str, Any]]:
    """Lean task summaries for `include=tasks` on pipeline events, reusing the task list's privacy filters
    (`files.readable_page_refs` and `teammate_access.Known.tasks`) and link/role shapes without hydrating turns,
    waits, attachments, or child summaries."""
    from . import task_roles as TRo
    from .files import readable_page_refs

    if not task_ids:
        return {}
    want = set(fields) | {"id"}
    want_links = "links" in want
    want_roles = "roles" in want
    raw_rows: list[dict[str, Any]] = []
    for i in range(0, len(task_ids), EVENT_TASK_SQL_CHUNK):
        chunk = task_ids[i : i + EVENT_TASK_SQL_CHUNK]
        marks = ",".join("?" * len(chunk))
        task_rows = c.execute(
            "SELECT id, number, title, status, stage_id, owner_id, assignee_id, requester_id, "
            "created_at, note, public_title, public_summary, acceptance, conversation_id "
            f"FROM tasks WHERE id IN ({marks})",
            chunk,
        ).fetchall()
        roles_by_task: dict[str, dict[str, list[str]]] = TRo.grouped(c, chunk) if want_roles else {}
        links_by_task: dict[str, list[dict[str, Any]]] = {tid: [] for tid in chunk} if want_links else {}
        if want_links:
            for link in c.execute(
                "SELECT id, task_id, kind, url, title, state, added_by, created_at, pr_merged_at, repo, number, "
                "branch, computer_id, path, checks, mergeable, review_state, pending_comments "
                f"FROM task_links WHERE task_id IN ({marks}) ORDER BY created_at",
                chunk,
            ):
                link_dict = dict(link)
                links_by_task[str(link_dict["task_id"])].append({k: v for k, v in link_dict.items() if v is not None})
        for row in task_rows:
            tid = str(row[0])
            # Keep requester_id, conversation_id and all list-checked text fields until after readable_page_refs and
            # Known.tasks run so party checks and unreadable page-ref hiding match GET /api/v2/tasks identically.
            entry: dict[str, Any] = {
                "id": tid,
                "number": row[1],
                "title": str(row[2] or ""),
                "status": str(row[3] or ""),
                "stage_id": row[4],
                "owner_id": row[5],
                "assignee_id": row[6],
                "requester_id": row[7],
                "created_at": row[8],
                "note": str(row[9] or ""),
                "public_title": str(row[10] or ""),
                "public_summary": str(row[11] or ""),
                "acceptance_criteria": H._json(row[12], []),
                "conversation_id": row[13],
            }
            if want_links:
                entry["links"] = links_by_task.get(tid, [])
            if want_roles:
                entry["roles"] = roles_by_task.get(tid, {})
            raw_rows.append(entry)

    readable: list[dict[str, Any]] = readable_page_refs(c, auth, auth.run_viewer(c, who), raw_rows)
    masked: list[dict[str, Any]] = known.tasks(readable)
    out: dict[str, dict[str, Any]] = {}
    for item in masked:
        if not isinstance(item, dict) or item.get("removed") is True or "id" not in item:
            continue
        tid = str(item["id"])
        out[tid] = {k: item[k] for k in fields if k in item}
        out[tid]["id"] = tid
    return out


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
    task_ids: list[str],
    limit: int,
    *,
    entered: bool = False,
    first_entry: bool = False,
    includes: list[str] | None = None,
    task_fields: list[str] | None = None,
) -> dict[str, Any]:
    """A page of task history events for this pipeline, oldest first by (created_at, id), of the tasks the reader may
    read. Stage moves (`kind='move'`) are scoped to moves entering or leaving this pipeline's stages (so cross-pipeline
    task transfers preserve each pipeline's history) and carry `old`/`new` stage ids; other kinds scope to tasks
    currently in this pipeline and return `old: null, new: null` (metadata-only, omitting prose and hidden-entity
    kinds). Hidden teammates on `actor_id` are masked identically to task reads.

    With `stage`: `entered=True` keeps only moves entering the requested stage set (`old IS NULL OR old NOT IN stage`),
    and `first_entry=True` (which implies `entered`) keeps only each task's first-ever entry into that stage set.
    With `include=tasks`: returns a lean `tasks` map for distinct visible tasks on the page, projected to `task_fields`
    and counted against `EVENT_BYTES`."""
    from . import teammate_access

    stage_ids = [str(r[0]) for r in c.execute("SELECT id FROM stages WHERE pipeline_id=?", (pipeline_id,)).fetchall()]
    stage_set = set(stage_ids)
    include_tasks = bool(includes and "tasks" in includes)
    if (entered or first_entry) and stages:
        bad_stages = [s for s in stages if s not in stage_set]
        if bad_stages:
            raise Problem(
                "stage",
                f"stage must name stages of pipeline '{pipeline_id}'; unknown: {', '.join(bad_stages[:5])}",
                422,
            )
    if stages and not stage_ids:
        cursor = _visits_token(after) if after is not None else None
        empty: dict[str, Any] = {"events": [], "next_after": None, "cursor": cursor}
        if include_tasks:
            empty["tasks"] = {}
        return empty

    where: list[str] = ["e.subject_type='task'"]
    args: list[Any] = []
    if stages:
        # Gate stage filtering to `move` rows touching this pipeline so `stage` can never probe `new` on other kinds.
        smarks = ",".join("?" * len(stage_ids))
        fmarks = ",".join("?" * len(stages))
        where.append("e.kind='move'")
        where.append(f"(e.old IN ({smarks}) OR e.new IN ({smarks}))")
        args.extend(stage_ids)
        args.extend(stage_ids)
        where.append(f"e.new IN ({fmarks})")
        args.extend(stages)
        if entered or first_entry:
            where.append(f"(e.old IS NULL OR e.old NOT IN ({fmarks}))")
            args.extend(stages)
        if first_entry:
            # First-ever entry per task into the requested stage set; uses history_events_subject_kind.
            # Restrict `prev` to entries from outside the stage set too so a same-timestamp intra-set move with a
            # lexicographically smaller UUID can never shadow the task's real entry.
            where.append(
                "NOT EXISTS ("
                "SELECT 1 FROM history_events prev "
                "WHERE prev.subject_type='task' AND prev.subject_id=e.subject_id AND prev.kind='move' "
                f"AND prev.new IN ({fmarks}) AND (prev.old IS NULL OR prev.old NOT IN ({fmarks})) "
                "AND (prev.created_at < e.created_at OR (prev.created_at = e.created_at AND prev.id < e.id))"
                ")"
            )
            args.extend(stages)
            args.extend(stages)
    elif kinds == ["move"]:
        if not stage_ids:
            cursor = _visits_token(after) if after is not None else None
            empty_move: dict[str, Any] = {"events": [], "next_after": None, "cursor": cursor}
            if include_tasks:
                empty_move["tasks"] = {}
            return empty_move
        smarks = ",".join("?" * len(stage_ids))
        where.append("e.kind='move'")
        where.append(f"(e.old IN ({smarks}) OR e.new IN ({smarks}))")
        args.extend(stage_ids)
        args.extend(stage_ids)
    else:
        if stage_ids:
            smarks = ",".join("?" * len(stage_ids))
            where.append(
                f"((e.kind='move' AND (e.old IN ({smarks}) OR e.new IN ({smarks}))) "
                "OR (e.kind!='move' AND t.pipeline_id=?))"
            )
            args.extend(stage_ids)
            args.extend(stage_ids)
            args.append(pipeline_id)
        else:
            where.append("e.kind!='move' AND t.pipeline_id=?")
            args.append(pipeline_id)
    hmarks = ",".join("?" * len(EVENT_HIDDEN_KINDS))
    where.append(f"e.kind NOT IN ({hmarks})")
    args.extend(EVENT_HIDDEN_KINDS)
    if kinds:
        marks = ",".join("?" * len(kinds))
        where.append(f"e.kind IN ({marks})")
        args.extend(kinds)
    if task_ids:
        tmarks = ",".join("?" * len(task_ids))
        where.append(f"e.subject_id IN ({tmarks})")
        args.extend(task_ids)
    if visible_sql != "1":
        where.append(_readable(visible_sql))
    if after is not None:
        where.append("(e.created_at, e.id) > (?, ?)")
        args.extend(after)
    if since is not None:
        where.append("e.created_at >= ?")
        args.append(since)
    if until is not None:
        where.append("e.created_at < ?")
        args.append(until)

    deadline = time.monotonic() + EVENT_SECONDS
    c.set_progress_handler(lambda: int(time.monotonic() > deadline), EVENT_PROGRESS_STEPS)
    try:
        rows = c.execute(
            "SELECT e.id, e.subject_id, t.number, e.created_at, e.actor_id, e.kind, "
            "CASE WHEN e.kind='move' THEN e.old END, "
            "CASE WHEN e.kind='move' THEN e.new END, "
            "t.owner_id, t.requester_id, t.assignee_id, t.conversation_id "
            "FROM history_events e JOIN tasks t ON t.id=e.subject_id "
            f"WHERE {' AND '.join(where)} ORDER BY e.created_at, e.id LIMIT ?",
            (*args, limit + 1),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if time.monotonic() > deadline or "interrupted" in str(exc):
            raise Problem(
                "timeout",
                f"Pipeline events stopped after {EVENT_SECONDS:g} s; narrow with since, stage, tasks, or limit",
                422,
            ) from exc
        raise
    finally:
        c.set_progress_handler(None, 0)

    known: Any = teammate_access.Known(c, who, auth)
    kept = rows[:limit]
    hidden_actors: set[str] = known.strangers_of([row[4] for row in kept])
    loaded_tasks: dict[str, dict[str, Any]] = {}
    task_sizes: dict[str, int] = {}
    if include_tasks and kept:
        distinct_ids = list(dict.fromkeys(str(row[1]) for row in kept))
        fields = list(task_fields) if task_fields else list(EVENT_TASK_DEFAULT_FIELDS)
        loaded_tasks = _load_event_tasks(c, auth, who, known, distinct_ids, fields)
        for tid, task_obj in loaded_tasks.items():
            task_sizes[tid] = (
                len(json.dumps(tid, separators=(",", ":")).encode())
                + len(json.dumps(task_obj, separators=(",", ":")).encode())
                + 2
            )
    me = str(getattr(who, "actor", "") or "")
    me_human = H.is_human(me)
    page: list[dict[str, Any]] = []
    page_tasks: dict[str, dict[str, Any]] = {}
    more = len(rows) > limit
    used = 256
    for row in kept:
        tid = str(row[1])
        actor_id = row[4]
        if hidden_actors and actor_id in hidden_actors:
            owner_id, requester_id, assignee_id, conversation_id = row[8], row[9], row[10], row[11]
            party_assignee = assignee_id if me_human else None
            if me not in (owner_id, requester_id, party_assignee) and not known.member(conversation_id):
                actor_id = ""
        item: dict[str, Any] = {
            "id": str(row[0]),
            "task_id": tid,
            "number": row[2],
            "at": str(row[3] or ""),
            "actor_id": actor_id,
            "kind": str(row[5] or ""),
            "old": row[6],
            "new": row[7],
        }
        size = len(json.dumps(item, separators=(",", ":")).encode()) + 1
        has_task = include_tasks and tid in loaded_tasks and tid not in page_tasks
        extra_task_size = task_sizes[tid] if has_task else 0
        if page and used + size + extra_task_size > EVENT_BYTES:
            more = True
            break
        used += size + extra_task_size
        page.append(item)
        if has_task:
            page_tasks[tid] = loaded_tasks[tid]
    last = [page[-1]["at"], page[-1]["id"]] if page else after
    cursor = _visits_token(last) if last is not None else None
    result: dict[str, Any] = {"events": page, "next_after": cursor if more else None, "cursor": cursor}
    if include_tasks:
        result["tasks"] = page_tasks
    return result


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
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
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
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
        if not c.execute("SELECT 1 FROM pipelines WHERE id=?", (pipeline_id,)).fetchone():
            raise Problem("not_found", "No such pipeline", 404)
        return visits(c, pipeline_id, auth.task_sql(c, who), start, at, limit)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task_sql


@router.get(
    "/api/v2/pipelines/{pipeline_id}/events",
    **api_v2(
        "Pipelines",
        "listPipelineEvents",
        "Task history events on this pipeline, oldest first, of the tasks the caller may read (capped at 256 KB a page). "
        "Stage moves (kind=move) are scoped to moves entering or leaving this pipeline's stages and carry old/new stage "
        "ids; other event kinds scope to tasks currently in this pipeline and return metadata only (old: null, new: null, "
        "omitting prose and hidden-entity kinds). kind=<csv> narrows to event kinds, stage=<csv> narrows to moves entering "
        "those stages, entered=true keeps only entries from outside the stage set, first_entry=true (implies entered) "
        "keeps only each task's first-ever entry into the stage set, include=tasks embeds a lean tasks map for the page's "
        "distinct tasks (projected to task_fields, defaulting to id,number,title,status,stage_id,owner_id,assignee_id,"
        "created_at), tasks=<csv> narrows to up to 200 task ids, since=<ISO time or 7d> and until=<ISO time or 7d> "
        "bound created_at, after=<next_after|cursor> pages or tails, limit 1-2000 (500)",
        "PipelineEvents",
        parameters={
            "kind": "Optional comma-separated event kinds (e.g. move,link)",
            "stage": "Optional comma-separated destination stage ids (filters to moves entering those stages)",
            "entered": "With stage: true keeps only moves entering the requested stage set (old is null or outside stage)",
            "first_entry": "With stage: true (implies entered) keeps only each task's first-ever entry into the stage set",
            "include": "Optional comma-separated extras to embed alongside events (allowed: tasks)",
            "task_fields": "With include=tasks: comma-separated task fields to return (default: "
            "id,number,title,status,stage_id,owner_id,assignee_id,created_at; allowed also: requester_id,note,links,roles)",
            "tasks": "Optional comma-separated task ids (up to 200) to narrow events to specific tasks",
            "since": "An ISO date/time or a duration such as 7d: only events at or after this time",
            "until": "An ISO date/time or a duration such as 7d: only events before this time",
            "after": "A page's next_after or cursor: the events after it",
            "limit": "At most this many events, 1 to 2000 (pages also stop at 256 KB including embedded tasks with next_after set)",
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
    entered: bool = False,
    first_entry: bool = False,
    include: str | None = None,
    task_fields: str | None = None,
    tasks: str | None = None,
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
    bad_params = sorted(set(request.query_params.keys()) - EVENT_QUERY_PARAMS - EVENT_PASSED_PARAMS)
    if bad_params:
        raise Problem(
            "filter",
            f"Unknown filter(s): {', '.join(bad_params)}. Filters: {', '.join(sorted(EVENT_QUERY_PARAMS))}.",
            422,
        )
    if limit < 1 or limit > EVENTS_MAX:
        raise Problem("limit", f"limit is between 1 and {EVENTS_MAX}", 422)
    start = _visits_start(after) if after is not None else None
    kinds = _csv_filter(kind, "kind", EVENT_KINDS_MAX)
    stages = _csv_filter(stage, "stage", EVENT_STAGES_MAX)
    task_ids = _csv_filter(tasks, "tasks", EVENT_TASKS_MAX)
    includes = _csv_filter(include, "include", 20)
    bad_includes = [inc for inc in includes if inc not in EVENT_INCLUDES]
    if bad_includes:
        raise Problem(
            "include",
            f"include allows only: {', '.join(sorted(EVENT_INCLUDES))}; unknown: {', '.join(bad_includes)}",
            422,
        )
    # Use error code `fields` rather than `task_fields` because request_guard.py formats `task_*` codes as flat
    # task-engine refusals instead of the standard v2 `{"error": {"code": ...}}` envelope.
    fields = _csv_filter(task_fields, "task_fields", 20, code="fields")
    if fields and "tasks" not in includes:
        raise Problem("fields", "task_fields requires include=tasks", 422)
    bad_fields = [f for f in fields if f not in EVENT_TASK_FIELDS]
    if bad_fields:
        raise Problem(
            "fields",
            f"task_fields allows: {', '.join(sorted(EVENT_TASK_FIELDS))}; unknown: {', '.join(bad_fields)}",
            422,
        )
    if (entered or first_entry) and not stages:
        raise Problem(
            "first_entry" if first_entry else "entered",
            "entered and first_entry require stage",
            422,
        )
    try:
        since_at = since_time(since) if since else None
    except (Problem, OverflowError, ValueError):
        raise Problem("since", "since is an ISO date/time or a duration such as 7d", 422) from None
    try:
        until_at = since_time(until) if until else None
    except (Problem, OverflowError, ValueError):
        raise Problem("until", "until is an ISO date/time or a duration such as 7d", 422) from None
    with cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction()) as c:
        if not c.execute("SELECT 1 FROM pipelines WHERE id=?", (pipeline_id,)).fetchone():
            raise Problem("not_found", "No such pipeline", 404)
        visible_sql: str = auth.task_sql(c, who)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task_sql
        return events(
            c,
            auth,
            who,
            pipeline_id,
            visible_sql,
            start,
            since_at,
            until_at,
            kinds,
            stages,
            task_ids,
            limit,
            entered=entered,
            first_entry=first_entry,
            includes=includes,
            task_fields=fields or None,
        )
