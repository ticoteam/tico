# pyright: strict
"""The daily release hour and Release now (docs/dev/pipelines-v3.md D13): GET/PATCH /api/v2/release-schedule and POST
/api/v2/release/now, the paths and methods the CLI calls.

The setting (`release-schedule`, a team setting in registry_metadata) is what it was: on or off, one or two hours in
company time (`updates.ZONE`), and the Release Owner and Technical Writer, named or found by starter template. What
waits for a release is now the open tasks in a stage that has an "In a release" requirement. Release now gives the
Release Owner ONE task, naming no waiting work, or answers with its unfinished one. Firing the daily hour is a routine on the Release Owner
(D13); this module only reads the next hour.
"""

import json
import re
import sqlite3
from contextlib import AbstractContextManager
from datetime import datetime, tzinfo
from typing import Any, cast

from fastapi import Request

from . import api_routing
from . import bot_settings as _BS
from . import models as M
from .store import H as _H
from .store import Problem
from .api_contract import api_v2
from .deps import Injected

H: Any = _H
BS: Any = _BS

KEY = "release-schedule"
FIRED = "release-schedule-fired"
DEFAULT_TIMES = ["10:00"]
MAX_TIMES = 2
AT = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
TITLE = "Release: "
# Starter templates (templates/catalog): the Release Owner comes from release-owner. release-notes is a writer, not
# the Release Owner (D1).
RELEASE_OWNER, WRITER = "release-owner", "technical-writer"


def zone() -> tzinfo:
    from .updates import ZONE

    found: tzinfo = ZONE
    return found


def load(c: Any) -> dict[str, Any]:
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
    try:
        loaded: Any = json.loads(row[0]) if row else {}
    except ValueError:
        loaded = {}
    # isinstance narrows the parsed JSON to dict[Unknown, Unknown]; its values are any JSON
    stored = cast("dict[str, Any]", loaded) if isinstance(loaded, dict) else {}
    given: list[Any] = stored.get("times") or []
    times = [t for t in given if isinstance(t, str) and AT.match(t)][:MAX_TIMES]
    return {
        "on": stored["on"] if isinstance(stored.get("on"), bool) else True,
        "times": sorted(dict.fromkeys(times)) or list(DEFAULT_TIMES),
        "bot": str(stored.get("bot") or ""),
        "writer": str(stored.get("writer") or ""),
    }


def save(c: Any, actor: str, changes: dict[str, Any]) -> dict[str, Any]:
    """Set what `changes` names: `on`, `times` (one or two HH:MM in company time), `bot` (the Release Owner) and
    `writer` (the Technical Writer), the last two a bot or "" to go back to finding it by template."""
    before = load(c)
    after = dict(before)
    if changes.get("on") is not None:
        after["on"] = bool(changes["on"])
    if changes.get("times") is not None:
        asked: list[Any] = changes["times"]
        times = [str(t).strip() for t in asked]
        if not 1 <= len(times) <= MAX_TIMES or any(not AT.match(t) for t in times):
            raise Problem("invalid", "Give one or two release times as HH:MM, from 00:00 to 23:59", 422)
        after["times"] = sorted(dict.fromkeys(times))
    for field in ("bot", "writer"):
        if changes.get(field) is not None:
            value = H.actor_id(str(changes[field]).strip())
            resolved: dict[str, Any] = (H.resolve_bot(c, value) or {}) if value else {}
            slug: str = resolved.get("id", value) if value else ""
            bot: dict[str, Any] = (H.bot(c, slug) or {}) if slug else {}
            if slug and not bot.get("state") == "active":
                raise Problem("invalid", f"No active bot {slug}", 422)
            after[field] = slug
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, json.dumps(after, sort_keys=True)),
    )
    if after != before:
        H.event(c, actor, "release.schedule", "team", {"before": before, "after": after})
    return after


def _named(c: Any, slug: str, templates: tuple[str, ...]) -> str | None:
    """The bot the setting names (if active), else the first active bot of the first template that has one."""
    if slug:
        bot: dict[str, Any] = H.resolve_bot(c, slug) or {}
        return bot["id"] if bot.get("state") == "active" else None
    for template in templates:
        found = c.execute(
            f"SELECT b.id FROM bots b JOIN bot_config bc ON bc.bot=b.id {BS.JOIN} WHERE b.state='active' "
            "AND s.template=? ORDER BY b.slug LIMIT 1",
            (template,),
        ).fetchone()
        if found:
            return found[0]
    return None


def release_manager(c: Any, cfg: dict[str, Any] | None = None) -> str | None:
    return _named(c, (cfg or load(c))["bot"], (RELEASE_OWNER,))


def technical_writer(c: Any, cfg: dict[str, Any] | None = None) -> str | None:
    return _named(c, (cfg or load(c))["writer"], (WRITER,))


# The stages a release moves on: those with an "In a release" requirement.
RELEASE_STAGES = (
    "SELECT DISTINCT stage_id FROM requirements WHERE stage_id IS NOT NULL AND kind='item' AND source='github' "
    "AND condition='in_release' AND withdrawn_at IS NULL"
)
# One release stage's open tasks, sought in tasks_stage (stage_id, status) on both columns: a stage keeps its done and
# closed tasks, and a read of the stage alone would step through all of them. A row-value range of one value, not
# `stage_id=? AND status='open'`: when ANALYZE finds every task in one stage, sqlite_stat1 says a stage matches every
# row ("N N N"), and SQLite 3.45 (Ubuntu 24.04's, CI's) then scans all of tasks_stage for any equality on it, = or IN,
# INDEXED BY or not, where 3.51 seeks. A range it costs without sqlite_stat1, and seeks on both (test_scheduler_lock).
# Stage ids and statuses are text: the range is the one (stage, 'open') pair.
IN_STAGE = (
    "SELECT id, created_at FROM tasks INDEXED BY tasks_stage "
    "WHERE (stage_id, status) >= (?1, 'open') AND (stage_id, status) <= (?1, 'open')"
)


def pending(c: Any, visible_sql: str | None = None) -> list[str]:
    """The open tasks waiting for a release: in a stage with an "In a release" requirement, oldest first. With
    `visible_sql`, only those a reader may read: what a person is shown. A release itself moves them all.
    The few release stages first, then each one's open tasks by stage: never a read of every open task, under the
    scheduler's write lock at the release hour, whatever the planner's statistics say (IN_STAGE)."""
    stages = [row[0] for row in c.execute(RELEASE_STAGES).fetchall()]
    found = sorted(
        (created or "", task) for stage in stages for task, created in c.execute(IN_STAGE, (stage,)).fetchall()
    )
    ids = [task for _, task in found]
    if visible_sql and ids:
        seen = {
            row[0]
            for row in c.execute(
                f"SELECT id FROM tasks WHERE id IN (SELECT value FROM json_each(?)) AND ({visible_sql})",
                (json.dumps(ids),),
            )
        }
        ids = [task for task in ids if task in seen]
    return ids


def next_at(cfg: dict[str, Any], at: datetime) -> datetime | None:
    """The next release hour after `at`, or None while the schedule is off (release_hour.following)."""
    from . import release_hour

    found = release_hour.following(cfg, at)
    return found.astimezone(zone()) if found else None


def may_release(c: Any, who: Any) -> bool:
    """Any person on the team; of the bots, the Release Owner and the manager of a pipeline a release moves on."""
    if who.role in ("owner", "human"):
        return True
    if who.role != "bot":
        return False
    me = H.actor_id(who.actor)
    if me == release_manager(c):
        return True
    return any(
        H.actor_id(row[0]) == me
        for row in c.execute(
            "SELECT DISTINCT p.manager_id FROM pipelines p JOIN stages s ON s.pipeline_id=p.id "
            "JOIN requirements r ON r.stage_id=s.id WHERE r.kind='item' AND r.source='github' "
            "AND r.condition='in_release' AND p.manager_id IS NOT NULL"
        )
    )


def view(c: Any, who: Any, auth: Any) -> dict[str, Any]:
    cfg = load(c)
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (FIRED,)).fetchone()
    loaded: Any = json.loads(row[0]) if row and row[0] else {}
    # isinstance narrows the parsed JSON to dict[Unknown, Unknown]; its values are any JSON
    fired = cast("dict[str, Any]", loaded) if isinstance(loaded, dict) else {}
    nxt = next_at(cfg, datetime.now(zone()))
    return {
        **cfg,
        "zone": str(zone()),
        "release_manager": release_manager(c, cfg),
        "technical_writer": technical_writer(c, cfg),
        "next": nxt.isoformat() if nxt else None,
        "last": fired[max(fired)] if fired else None,
        "pending": len(pending(c, auth.task_sql(c, who))),
        "can_change": bool(auth.bot_admin(who)),
        "can_release": may_release(c, who),
    }


class _Recheck(Exception):
    """Release now's write found what its read did not (the open Release task gone): it checks again outside it."""


def open_release(c: Any, owner: str) -> Any:
    """The Release Owner's unfinished Release task (its id first), or None."""
    return c.execute(
        "SELECT id FROM tasks WHERE owner_id=? AND status='open' AND substr(title, 1, ?)=? "
        "ORDER BY created_at DESC LIMIT 1",
        (owner, len(TITLE), TITLE),
    ).fetchone()


def would_file(c: Any, who: Any) -> bool:
    """Whether Release now by `who` would file a task now: theirs to ask, a Release Owner named, none open."""
    manager = release_manager(c)
    return may_release(c, who) and bool(manager) and not open_release(c, H.bot_actor(manager))


def request_now(c: Any, actor: str, note: str = "", visible_sql: str | None = None) -> dict[str, Any]:
    """ONE task for the Release Owner, or its unfinished Release task. Anyone may read that task, so it says who
    asked and their note, never which tasks wait or how many: the Release Owner finds what waits itself, and closes
    the task when nothing does. It is filed whether or not anything waits, so the answer never tells a requester that
    hidden work waits. The answer's `tasks` counts only the waiting tasks the requester may read (`visible_sql`).
    `sent` is false, with a `reason` (no_release_manager, already_open), when no new task was filed; the unfinished
    task's id is given only to someone who may read it."""
    seen = len(pending(c, visible_sql))
    manager = release_manager(c)
    if not manager:
        return {"sent": False, "reason": "no_release_manager", "task": None, "tasks": seen}
    owner = H.bot_actor(manager)
    found = open_release(c, owner)
    if found:
        mine = (
            not visible_sql or c.execute(f"SELECT 1 FROM tasks WHERE id=? AND ({visible_sql})", (found[0],)).fetchone()
        )
        return {"sent": False, "reason": "already_open", "task": found[0] if mine else None, "tasks": seen}
    name = H.actor_name(c, actor)
    body = (
        f"Asked by {name}" + (f": {note}" if note else ".") + "\n\nRelease every task waiting for a release, or close "
        "this task if none waits."
    )
    task = H.task_create(c, actor, f"{TITLE}requested by {name}", body, owner, deduplicate=False)
    H.event(c, actor, "release.requested", task["id"], {})
    return {"sent": True, "reason": None, "task": task["id"], "tasks": seen}


router = api_routing.router()


@router.get(
    "/api/v2/release-schedule",
    **api_v2(
        "Pipelines",
        "getReleaseSchedule",
        "The daily release: on or off, its hours, the Release Owner and Technical Writer, the next hour, how many tasks you may read wait for a release, and what you may do",
        "ReleaseSchedule",
    ),
)
def release_schedule(request: Request, deps: Injected):
    """The team's release schedule, the Release Owner and Technical Writer found, the next hour, how many
    tasks wait for a release, and what this viewer may do (`can_change`, `can_release`)."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType] - Auth is untyped
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:  # its read() is typed loosely
        return view(c, who, auth)


@router.patch(
    "/api/v2/release-schedule",
    **api_v2(
        "Pipelines",
        "updateReleaseSchedule",
        "Turn the daily release on or off, set its hours, or name the Release Owner and Technical Writer (owner, Admins)",
        "ReleaseSchedule",
    ),
)
def release_schedule_save(request: Request, body: M.ReleaseScheduleUpdate, deps: Injected):
    """Turn the daily release on or off, set its hours, or name the Release Owner and Technical Writer. An
    owner or an admin; only what is sent changes."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType] - Auth is untyped
    if not auth.bot_admin(who):  # pyright: ignore[reportUnknownMemberType] - Auth is untyped
        raise Problem("forbidden", "Only an owner or an admin changes the release schedule", 403)

    def write(c: Any) -> dict[str, Any]:
        return save(c, who.actor, body.model_dump(exclude_none=True))

    mutate(request, body, write)
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:  # its read() is typed loosely
        return view(c, who, auth)


@router.post(
    "/api/v2/release/now",
    **api_v2(
        "Pipelines",
        "releaseNow",
        "Ask the Release Owner for a release now: one task, or the open one named, or why nothing was sent",
        "ReleaseNowResult",
    ),
)
def release_now(request: Request, body: M.ReleaseNow, deps: Injected):
    """Ask the Release Owner for a release now, without waiting for the daily hour."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    auth.domain(who)  # pyright: ignore[reportUnknownMemberType] - Auth is untyped
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:  # its read() is typed loosely
        if not may_release(c, who):
            raise Problem("forbidden", "Only a person, the Release Owner or a releasing pipeline's manager", 403)

    from . import rule_links as _rule_links

    links: Any = _rule_links
    agent = links.is_agent(store, who)

    def filing_now(c: Any) -> bool:
        return would_file(c, who)

    for _ in range(2):
        # An agent's ask meets the org rules first (backend/rule_links.py), its one event in the ask's write; only
        # an ask that would file a task is checked, on its name only (never its note). Log-only.
        filing = agent and links.would_write(store, who, request, filing_now)
        found = (
            links.check(store, request.app.state.judge, who, "release", "release", "Release now") if filing else None
        )

        def write(c: Any, filing: bool = filing, found: Any = found) -> dict[str, Any]:
            if agent and not filing and would_file(c, who):
                raise _Recheck  # the open Release task went since it was read: check again, outside this write
            out = request_now(c, who.actor, body.note or "", auth.task_sql(c, who))  # pyright: ignore[reportUnknownMemberType] - Auth is untyped
            if out["sent"]:
                links.record(c, found)
            return out

        try:
            return mutate(request, body, write)
        except _Recheck:
            continue
    raise Problem("release_changed", "The Release task changed while this was asked. Ask again.", 409, retryable=True)
