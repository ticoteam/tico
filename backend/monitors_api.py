# pyright: strict
"""Monitors over HTTP: what watches a task, a stage, a pipeline or the company, a preview of one, and saving one.

- `GET /api/v2/monitors?on=<kind>:<id>`: every sweep rule that watches it (backend/stage_rules.py: Monitors, with
  `questions`, and facts-only timers), grouped by where it comes from, narrowest first: the task's own, its stage's,
  its pipeline's, the company's. Every teammate reads them; `on=task:<id>` needs the task to be readable. Only this
  listing is in the stable v2 API: previewing and saving are internal routes the web app calls.
  `on=system:health` is the built-in Health System Monitor (backend/health_monitor.py): every teammate reads it, only
  the company's owner and Admins may change it (`can_edit`), and it is changed in code.
- `POST /api/v2/monitors/{kind}:{id}/preview`: a saved Monitor of that place (`monitor_id`), a draft, or a draft of a
  change to a saved one (both) asked about a few open tasks it would watch, with nothing done: no action, no check
  written. It needs both the right to change the Monitor's rules (stage_rules_api.may_change) and the right to read
  each task. Charged to the caller's `monitor.preview` limit and written as one `monitor.preview` event with the
  place and the digest (monitor_core.preview_digest); a preview whose every answer failed writes none.
- `POST /api/v2/monitors/system:health/preview`: the Health Monitor asked about the signals of its newest allowlisted
  snapshots (`limit`, at most 10), with nothing done. Only the company's owner and Admins; charged and recorded as any
  preview.
- `POST /api/v2/monitors/{kind}:{id}`: a person saves a sweep Monitor there (new, or `monitor_id` at its `revision`,
  which must be a Monitor of that same place). Refused (422 `disabled`) while it carries typed questions, as every
  Monitor does: `save` is the write itself. A Monitor that can change a task (anything but leave_alone,
  monitor_actions.MUTATING) is saved only after the same person previewed that same Monitor at that place within
  monitor_core.PREVIEWED_S.
"""

from typing import TYPE_CHECKING, Any, cast

from fastapi import Request
from pydantic import Field

from . import api_routing, health_monitor
from . import hubdb as _hubdb
from . import monitor_actions, monitor_core
from . import stage_rules as _stage_rules
from . import stage_rules_api
from .api_contract import api_v2
from .deps import Injected
from .models import Contract
from .store import Problem

if TYPE_CHECKING:
    import sqlite3
    from contextlib import AbstractContextManager

H: Any = _hubdb
SR: Any = _stage_rules
Row = dict[str, Any]

KINDS = ("task", "stage", "pipeline", "company", "system")
SYSTEMS = (health_monitor.TARGET,)  # the system Monitors there are: `system:health`
PREVIEW_TASKS = 5  # open tasks a preview asks about, at most
PREVIEW_SNAPSHOTS = health_monitor.SNAPSHOTS  # Health snapshots a system preview asks about, at most
PREVIEW_SIGNALS = 10  # signals of those snapshots a system preview asks Decide about, at most
LISTED = 200  # rules one listing returns, at most


class MonitorDraft(Contract):
    """A sweep Monitor as a caller writes it (stage_rules: Then `monitor`)."""

    name: str = Field(default="", max_length=stage_rules_api.NAME_MAX)
    questions: list[dict[str, Any]] = Field(default_factory=list, max_length=monitor_core.MOST_QUESTIONS)
    then_map: dict[str, Any] = Field(default_factory=dict)
    timer: dict[str, Any] = Field(default_factory=lambda: {"kind": "quiet", "hours": 2})
    cond: dict[str, Any] = Field(default_factory=dict)
    every_minutes: int | None = Field(default=None, ge=SR.EVERY_MINUTES[0], le=SR.EVERY_MINUTES[1])
    recheck_minutes: int | None = Field(default=None, ge=SR.RECHECK_MINUTES[0], le=SR.RECHECK_MINUTES[1])
    reason: str = Field(default="", max_length=stage_rules_api.TEXT_MAX)


class MonitorPreview(Contract):
    monitor_id: str | None = Field(default=None, max_length=100, description="A saved Monitor to preview")
    draft: MonitorDraft | None = Field(default=None, description="Or a draft, as it would be saved")
    limit: int = Field(
        default=3,
        ge=1,
        le=PREVIEW_SNAPSHOTS,
        description="Open tasks to ask about, at most 5; for system:health, Health snapshots, at most 10",
    )


class MonitorSave(MonitorDraft):
    monitor_id: str | None = Field(default=None, max_length=100, description="The Monitor to change; none adds one")
    revision: int | None = Field(default=None, ge=1, description="The Monitor's revision as read, when changing one")


def _on(c: Any, auth: Any, who: Any, on: str) -> Row:
    """`<kind>:<id>` as a place: its kind, id, pipeline and stage (a task's are its own). Refused when it is not one,
    or a task the caller may not read."""
    kind, _, ident = on.partition(":")
    if kind not in KINDS or (kind != "company" and not ident):
        raise Problem("validation", f"on is one of {', '.join(k + ':<id>' for k in KINDS)}", 422)
    if kind == "system":
        if ident not in SYSTEMS:
            raise Problem("not_found", "No such system Monitor", 404)
        return {"kind": kind, "id": ident, "pipeline_id": None, "stage_id": None}
    if kind == "task":
        row: Row = auth.task(c, who, ident, tags=False)
        if not row.get("pipeline_id"):
            raise Problem("not_found", "This task is on no pipeline", 404)
        return {"kind": kind, "id": row["id"], "pipeline_id": row["pipeline_id"], "stage_id": row["stage_id"]}
    if kind == "stage":
        found = c.execute("SELECT id, pipeline_id FROM stages WHERE id=?", (ident,)).fetchone()
        if not found:
            raise Problem("not_found", "No such stage", 404)
        return {"kind": kind, "id": ident, "pipeline_id": str(found[1]), "stage_id": ident}
    if kind == "pipeline":
        if not c.execute("SELECT 1 FROM pipelines WHERE id=?", (ident,)).fetchone():
            raise Problem("not_found", "No such pipeline", 404)
        return {"kind": kind, "id": ident, "pipeline_id": ident, "stage_id": None}
    return {"kind": kind, "id": "", "pipeline_id": None, "stage_id": None}


def _level(rule: Row) -> str:
    if rule.get("on_kind") == SR.SYSTEM:
        return "system"
    if rule.get("target_id"):
        return "task"
    return "stage" if rule.get("stages") else ("pipeline" if rule.get("pipeline_id") else "company")


def _applies(rule: Row, place: Row) -> bool:
    level = _level(rule)
    if level == "system" or place["kind"] == "system":
        return level == place["kind"] and rule["target_id"] == place["id"]
    if level == "task":
        return place["kind"] == "task" and rule["target_id"] == place["id"]
    if level == "company":
        return True
    if rule["pipeline_id"] != place["pipeline_id"]:
        return False
    if level == "pipeline":
        return place["kind"] != "company"
    return bool(place["stage_id"]) and place["stage_id"] in rule["stages"]


def _view(rule: Row, may: bool) -> Row:
    keep = (
        "id",
        "name",
        "status",
        "revision",
        "pipeline_id",
        "stages",
        "target_id",
        "timer",
        "cond",
        "then",
        "questions",
        "then_map",
        "every_minutes",
        "recheck_minutes",
        "reason",
        "builtin",
        "cost",
        "not_acting",
    )
    return {**{k: rule.get(k) for k in keep}, "on_kind": _level(rule), "can_edit": may}


def listing(c: Any, actor: str, place: Row) -> Row:
    """The sweep rules that watch `place`, grouped narrowest first."""
    groups: dict[str, list[Row]] = {level: [] for level in ("task", "stage", "pipeline", "company", "system")}
    count = 0
    system = place["kind"] == "system"
    for rule in SR.listed(c, place["pipeline_id"] or None, system=system):
        if "timer" not in rule["events"] or not _applies(rule, place) or count >= LISTED:
            continue
        groups[_level(rule)].append(_view(rule, stage_rules_api.may_change(c, actor, rule["pipeline_id"] or None)))
        count += 1
    return {
        "on": f"{place['kind']}:{place['id']}",
        "groups": [{"level": level, "monitors": rows} for level, rows in groups.items() if rows],
        "truncated": count >= LISTED,
    }


def _place_on(place: Row) -> str:
    """A place as a preview's receipt names it."""
    return f"{place['kind']}:{place['id']}"


def _same_place(rule: Row, data: Row) -> bool:
    """Whether a saved rule watches exactly the place a save names: its pipeline, stages and task."""
    return (
        (rule.get("pipeline_id") or "") == data["pipeline_id"]
        and list(rule.get("stages") or []) == list(data["stages"])
        and (rule.get("target_id") or "") == data["target_id"]
    )


def _draft_monitor(draft: Row) -> Row:
    """A draft checked as a Monitor is saved (stage_rules._monitor_shape), refused with its reason."""
    try:
        questions = monitor_core.check_questions(draft.get("questions") or [])
        if not questions:
            raise ValueError(SR.NO_QUESTIONS)
        then_map = monitor_core.check_then_map(draft.get("then_map") or {}, questions, monitor_actions.SWEEP)
    except ValueError as exc:
        raise Problem("validation", str(exc), 422) from None
    return {"id": "draft", "name": draft.get("name") or "Draft", "questions": questions, "then_map": then_map}


def _acts(monitor: Row) -> bool:
    return monitor_actions.acts(monitor.get("then_map"))


def _read(store: Any) -> "AbstractContextManager[sqlite3.Connection]":
    return cast("AbstractContextManager[sqlite3.Connection]", store.read())


router = api_routing.router()


@router.get(
    "/api/v2/monitors",
    **api_v2(
        "Rules",
        "listMonitors",
        "The sweep Monitors and timers that watch a task, stage, pipeline or the company, grouped narrowest first",
        parameters={"on": "task:<id>, stage:<id>, pipeline:<id>, company: or system:health"},
    ),
)
def monitors_list(request: Request, deps: Injected, on: str = "company:") -> Row:
    """What watches `on`, grouped by where it comes from."""
    who: Any = request.state.identity
    deps.auth.domain(who)  # pyright: ignore[reportUnknownMemberType]
    with _read(deps.store) as c:
        place = _on(c, deps.auth, who, on)
        return listing(c, who.actor, place)


def _preview_tasks(c: Any, auth: Any, who: Any, place: Row, limit: int, cond: Any = None) -> list[Row]:
    """Up to `limit` open tasks in `place` the caller may read and the Monitor's If (`cond`) holds for, as the sweep
    reads them: a conditioned draft previews the tasks it would watch, not the first few in its place."""
    from . import stage_rule_timers

    timers: Any = stage_rule_timers
    rule: Row = {
        "event": "timer",
        "cond": cond if isinstance(cond, dict) else {},
        "pipeline_id": place["pipeline_id"] or "",
        "stages": [place["stage_id"]] if place["stage_id"] else [],
    }
    out: list[Row] = []
    for found in c.execute(timers._TASKS + " ORDER BY active_at").fetchall():
        task = dict(found)
        if place["kind"] == "task" and task["id"] != place["id"]:
            continue
        if place["pipeline_id"] and task["pipeline_id"] != place["pipeline_id"]:
            continue
        if place["stage_id"] and task["stage_id"] != place["stage_id"]:
            continue
        try:
            auth.task(c, who, task["id"], tags=False)
        except (Problem, H.Refused):
            continue
        if rule["cond"] and not timers._matches(c, rule, task):
            continue
        mark = timers.evidence_mark(c, task["id"])
        out.append({"task": task, "mark": mark[0] if mark else ""})
        if len(out) >= limit:
            break
    return out


# Internal, as is saving one: the typed questions, then_map and timings are not a stable API, so they never enter the
# v2 document or the MCP tool table, and only the web app writes them.
@router.post("/api/v2/monitors/{on}/preview")
def monitors_preview(request: Request, on: str, body: MonitorPreview, deps: Injected) -> Row:
    """What the Monitor would answer and do on up to `limit` open tasks it watches. Nothing is done."""
    from . import stage_rule_timers

    timers: Any = stage_rule_timers
    store = deps.store
    who: Any = request.state.identity
    deps.auth.domain(who)  # pyright: ignore[reportUnknownMemberType]
    if on.partition(":")[0] == "system":
        return _system_preview(store, deps.auth, who, on, body)
    with _read(store) as c:
        place = _on(c, deps.auth, who, on)
        if not H.is_human(who.actor) or not stage_rules_api.may_change(c, who.actor, place["pipeline_id"] or None):
            raise Problem("forbidden", "Only a person who may change these rules previews a Monitor.", 403)
        if body.monitor_id:
            # Only a Monitor of this place: its pipeline's right to change was checked above, and a task's Monitor
            # only through a task the caller reads (`_on`).
            saved = SR.get(c, body.monitor_id)
            if not saved or saved.get("then") != SR.MONITOR or _place_on(place) not in monitor_core.rule_ons(saved):
                raise Problem("not_found", "No such Monitor here", 404)
            if body.draft is not None:
                shape: Row = body.draft.model_dump()
                monitor: Row = _draft_monitor(shape)
            else:
                monitor = {**saved, "id": saved["id"]}
                shape = {k: saved.get(k) for k in monitor_core.DIGESTED}
        elif body.draft is not None:
            shape = body.draft.model_dump()
            monitor = _draft_monitor(shape)
        else:
            raise Problem("validation", "Preview a monitor_id or a draft", 422)
        checks = _preview_tasks(c, deps.auth, who, place, min(body.limit, PREVIEW_TASKS), shape.get("cond"))
        items = [timers._item(c, check) for check in checks]
    engine = timers._engine(store)
    if engine is None:
        raise Problem("decide_unconfigured", "Decide is not configured: a Monitor cannot be previewed.", 409)
    asked = monitor_core.ask(store, engine, monitor, items, preview=True, scope=f"person:{H.actor_id(who.actor)}")
    results: list[Row] = []
    for check, answer in zip(checks, asked.answers, strict=True):
        task_id = str(check["task"]["id"])
        if isinstance(answer, monitor_core.Limited):
            raise Problem("limited", f"Too many previews: room again at {answer.until}", 429)
        if isinstance(answer, BaseException):
            results.append({"task_id": task_id, "error": str(getattr(answer, "code", "") or "failed")})
            continue
        verdict = monitor_core.decide(monitor, answer)
        results.append(
            {"task_id": task_id, "action": verdict["action"], "rule": verdict["rule"], "words": verdict["words"]}
        )
    where = _place_on(place)
    sealed = monitor_core.preview_digest(shape, on=where, monitor_id=body.monitor_id or "")
    if results and all("error" in r for r in results):
        # Decide answered nothing: the person saw no verdict, so the preview unlocks no save.
        return {"results": results, "event": None, "digest": sealed}
    with store.transaction() as c:
        event = H.event(
            c,
            who.actor,
            "monitor.preview",
            str(body.monitor_id or "draft"),
            {"on": where, "digest": sealed, "tasks": len(results), "calls": len(asked.calls)},
        )
    return {"results": results, "event": event["id"], "digest": sealed}


# What a Monitor's typed DSL is written in. Over HTTP none of it is taken (`monitors_save`): `tico api` and the MCP
# `tico_api` tool forward any /api/v2 path, internal or not, so only the fence keeps it from outside callers.
TYPED = ("questions", "then_map", "every_minutes", "recheck_minutes", "limits")


def save(c: Any, auth: Any, who: Any, on: str, fields: Row) -> Row:
    """Save the Monitor `fields` (MonitorSave's shape) where `on` says, as `who`: new, or `monitor_id` at its
    `revision`. One that can change a task needs a preview of the same draft by the same person within the hour."""
    place = _on(c, auth, who, on)
    if place["kind"] == "system":
        raise Problem("forbidden", SR.BUILT_IN_SYSTEM, 403)
    if not stage_rules_api.may_change(c, who.actor, place["pipeline_id"] or None):
        raise Problem("forbidden", "Only the pipeline's owner, its manager and Admins change its Monitors.", 403)
    monitor = _draft_monitor(fields)
    data: Row = {
        "name": fields["name"] or "Monitor",
        "pipeline_id": place["pipeline_id"] or "",
        "stages": [place["stage_id"]] if place["kind"] == "stage" else [],
        "target_id": place["id"] if place["kind"] == "task" else "",
        "event": "timer",
        "timer": fields["timer"],
        "cond": fields["cond"],
        "jev": "",
        "then": SR.MONITOR,
        "then_params": {},
        "reason": fields["reason"],
        "questions": monitor["questions"],
        "then_map": monitor["then_map"],
        "every_minutes": fields["every_minutes"],
        "recheck_minutes": fields["recheck_minutes"],
    }
    if fields.get("monitor_id"):
        # Only a Monitor of this very place changes here: never another pipeline's, the company's or a rule that is
        # not a Monitor, whatever its id.
        if fields.get("revision") is None:
            raise Problem("validation", "Changing a Monitor needs its revision as read", 422)
        existing = SR.get(c, fields["monitor_id"])
        if not existing or existing.get("then") != SR.MONITOR:
            raise Problem("not_found", "No such Monitor", 404)
        if not _same_place(existing, data):
            raise Problem("forbidden", "This Monitor watches another place: change it there.", 403)
    where = _place_on(place)
    sealed = monitor_core.preview_digest(fields, on=where, monitor_id=fields.get("monitor_id") or "")
    if _acts(monitor) and H.is_human(who.actor) and not monitor_core.previewed(c, who.actor, where, sealed):
        raise Problem("preview_first", "Preview this Monitor before saving it: it can act on tasks.", 409)
    if fields.get("monitor_id"):
        return {"id": SR.edit(c, who.actor, fields["monitor_id"], data, fields.get("revision"))["id"]}
    return {"id": SR.add(c, who.actor, data)["id"]}


def _system_preview(store: Any, auth: Any, who: Any, on: str, body: MonitorPreview) -> Row:
    """The Health Monitor asked about the signals of its newest allowlisted snapshots, with nothing done: only the
    company's owner and Admins, never a draft (it is changed in code). One `monitor.preview` event, as any preview."""
    with _read(store) as c:
        place = _on(c, auth, who, on)
        if not H.is_human(who.actor) or not stage_rules_api.may_change(c, who.actor, None):
            raise Problem("forbidden", "Only the company's owner and Admins preview the Health Monitor.", 403)
        if body.draft is not None or (body.monitor_id and body.monitor_id != health_monitor.HEALTH_ID):
            raise Problem("validation", "The Health Monitor is built in: preview it as it is, with no draft", 422)
        monitor = health_monitor.monitor(c)
        snaps = health_monitor.snapshots(c, body.limit)
    if monitor is None:
        raise Problem("not_found", "The Health Monitor is off", 404)
    pairs = health_monitor.preview_targets(snaps, PREVIEW_SIGNALS)
    engine = health_monitor.engine(store)
    if engine is None:
        raise Problem("decide_unconfigured", "Decide is not configured: a Monitor cannot be previewed.", 409)
    targets = [health_monitor.SignalTarget(signal) for _, signal in pairs]
    asked = monitor_core.ask(store, engine, monitor, targets, preview=True, scope=f"person:{H.actor_id(who.actor)}")
    results: list[Row] = []
    for (snap, signal), answer in zip(pairs, asked.answers, strict=True):
        found: Row = {"at": snap.get("at"), "signature": signal.get("signature"), "title": signal.get("title")}
        if isinstance(answer, monitor_core.Limited):
            raise Problem("limited", f"Too many previews: room again at {answer.until}", 429)
        if isinstance(answer, BaseException):
            results.append({**found, "error": str(getattr(answer, "code", "") or "failed")})
            continue
        verdict = monitor_core.decide(monitor, answer)
        results.append({**found, "action": verdict["action"], "rule": verdict["rule"], "words": verdict["words"]})
    where = _place_on(place)
    shape: Row = {k: monitor.get(k) for k in monitor_core.DIGESTED}
    sealed = monitor_core.preview_digest(shape, on=where, monitor_id=health_monitor.HEALTH_ID)
    if results and all("error" in r for r in results):
        return {"results": results, "snapshots": len(snaps), "event": None, "digest": sealed}
    with store.transaction() as c:
        event = H.event(
            c,
            who.actor,
            "monitor.preview",
            health_monitor.HEALTH_ID,
            {
                "on": where,
                "digest": sealed,
                "snapshots": len(snaps),
                "signals": len(results),
                "calls": len(asked.calls),
            },
        )
    return {"results": results, "snapshots": len(snaps), "event": event["id"], "digest": sealed}


@router.post("/api/v2/monitors/{on}")
def monitors_save(request: Request, on: str, body: MonitorSave, deps: Injected) -> Row:
    """Saving a Monitor over HTTP: refused while typed questions are not taken from any caller (`TYPED`). Only a
    person saves one (`save`), and no bot or outside agent writes typed questions."""
    store = deps.store
    who: Any = request.state.identity
    deps.auth.domain(who)  # pyright: ignore[reportUnknownMemberType]
    if not H.is_human(who.actor):
        raise Problem("forbidden", "Only a person saves a Monitor.", 403)
    fields = body.model_dump()
    if any(fields.get(key) not in (None, [], {}) for key in TYPED):
        raise Problem("disabled", "Typed Monitor authoring is disabled; plain Rules launch next.", 422)

    def work(c: Any) -> Row:
        return save(c, deps.auth, who, on, fields)

    made: Row = deps.mutate(request, body, work)
    with _read(store) as c:
        rule = SR.get(c, made["id"]) or {}
        return _view(rule, stage_rules_api.may_change(c, who.actor, rule.get("pipeline_id") or None))
