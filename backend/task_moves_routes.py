# pyright: strict
"""The routes that work a task (docs/dev/pipelines-v3-cutover.md, "HTTP"): done, move, owner, snooze, unsnooze, try
again, asks and their answers, OKs bound to what a person was shown (task_asks), and taking an answer back.

Each route calls one task call (`H.task_done`, `H.task_move`, ...) inside the store's write and answers the task as
JSON. None of them writes a task's status, stage or owner: the engine does. A refusal is the engine's
(`task_not_met`, `task_changed`, ...), with what is missing, the commands allowed next and the version.
"""

import asyncio
import json
import logging
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, time, timezone
from typing import Any, cast
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request

from . import comment_lend
from . import api_routing
from . import approval_asks
from . import flight as _flight
from . import media as _media
from . import models as M
from . import org_rule_check as _org_rule_check
from . import person_asks
from . import reach as _reach
from . import setup_live as _setup_live
from . import task_asks as _task_asks
from . import task_caps as _task_caps
from . import task_creation_rule
from . import task_rule_gate as _task_rule_gate
from . import task_engine as _task_engine
from . import task_privacy as _task_privacy
from . import task_text_keys as _task_text_keys
from . import thread_api as _thread_api
from .store import H as _H
from .store import Problem, reject_probe
from .models_base import is_probe_text
from . import store as _store_module
from .api_contract import ASK_REFUSED, ASK_RULE_REFUSED, DEPRECATED_AT, api_v2, error
from .auth import delegated_unconfirmed
from .api_answers.tasks import OkPreview, TaskManyResult, TaskMoved, TaskMoveResult, TaskResult
from .deps import Deps, Injected
from .task_rule_gate import Row, TaskRules

# Untyped modules, reached through Any in this strict module.
media: Any = _media
H: Any = _H
flight: Any = _flight
org_rule_check: Any = _org_rule_check
reach: Any = _reach
setup_live: Any = _setup_live
task_asks: Any = _task_asks
task_caps: Any = _task_caps
task_rule_gate: Any = _task_rule_gate
task_engine: Any = _task_engine
privacy: Any = _task_privacy
task_text_keys: Any = _task_text_keys
thread_api: Any = _thread_api
store_module: Any = _store_module

# One bulk move takes at most this many tasks (`POST /api/v2/tasks/move`): a board's stage of a few hundred, in one write.
MOVE_CAP = 500

# A snooze's bare date is the start of that day here, as the bot tools say ("the start of that day, Pacific").
ZONE = ZoneInfo("America/Los_Angeles")

# What a CLI or MCP install from before asks lost their thumbs is told when it still sends one.
THUMBS_REMOVED = (
    "Thumbs up and down on asks were removed. Answer the ask instead (tico task answer), "
    "and update tico to drop the old command"
)


def parse_until(value: object) -> str | None:
    """`value` (an ISO-8601 date or date-time) as a stored UTC timestamp. A bare date, or a time with no offset, reads
    in the team's zone. None for none; Problem for one that is not a date."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if len(text) == 10:
            at = datetime.combine(datetime.fromisoformat(text).date(), time(0), ZONE)
        else:
            at = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if at.tzinfo is None:
                at = at.replace(tzinfo=ZONE)
    except ValueError:
        raise Problem("date", "until is an ISO-8601 date or date-time", 422) from None
    stamp = at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    if stamp <= H.now():
        raise Problem("date", "until is a date to come", 422)
    return stamp


# An OK approves what it shows: the choices an older client's question carried are not an OK's.
OK_NO_CHOICES = (
    'An OK approves what it shows and has no choices. To ask a question, @mention the person in a comment: tico task '
    'comment <id> "@<person> <question>", with the options in its words.'
)


# The routes, in three parts: `many_router`'s go before `POST /api/v2/tasks/{tid}` once included (`place_many`).
router = api_routing.router()
many_router = api_routing.router()
late_router = api_routing.router()


@dataclass(frozen=True)
class Services:
    """What these routes take from create_app besides the app's deps (backend/deps.py)."""

    delegated_identity: Callable[..., Any]
    handoff_preflight: Callable[..., Any]
    mover: Callable[..., Any]
    task_rules: TaskRules
    task_view: Callable[..., Any]


@dataclass(frozen=True)
class _Moves:
    """What a route here, or Send anyway's replay of one of its writes, works with: the app, its deps and this
    module's services."""

    app: FastAPI
    deps: Deps
    services: Services


def wire(
    app: FastAPI,
    *,
    delegated_identity: Callable[..., Any],
    handoff_preflight: Callable[..., Any],
    mover: Callable[..., Any],
    task_rules: TaskRules,
    task_view: Callable[..., Any],
) -> None:
    """`task_rules` is the org rule check of a task write (backend/task_rule_gate.py): every route here that carries
    words goes through it (`checked`), and Send anyway replays the same write (`replays`). Kept on the app where the
    old register call stood; the replays are registered here, for this app."""
    services = Services(
        delegated_identity=delegated_identity,
        handoff_preflight=handoff_preflight,
        mover=mover,
        task_rules=task_rules,
        task_view=task_view,
    )
    app.state.task_moves_routes_services = services
    deps: Deps = app.state.deps
    _replays(_Moves(app, deps, services))


def _services(request: Request) -> Services:
    return request.app.state.task_moves_routes_services


def _moves(request: Request, deps: Deps) -> _Moves:
    return _Moves(request.app, deps, _services(request))


def _acting(m: _Moves, c: Any, caller: Any, body: Any) -> Any:
    """Who the change is made as: the caller, or the person whose request Agent Ops carries (`on_behalf_of`)."""
    delegated_identity = m.services.delegated_identity
    ref = getattr(body, "on_behalf_of", None)
    return delegated_identity(c, caller, ref) if ref else caller


def _acting_now(m: _Moves, caller: Any, body: Any) -> Any:
    """`_acting` outside the store's write, for a check made before it: nothing it lends stays lent, and a request it
    cannot resolve is the caller (the write refuses it)."""
    ref = getattr(body, "on_behalf_of", None)
    if not ref:
        return caller
    store = m.deps.store
    delegated_identity = m.services.delegated_identity
    probe = H.CLOSE_PROBE.set(True)  # nothing is written here
    lent = H.DELEGATION.get()
    via = H.VIA.get()
    try:
        with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
            return delegated_identity(c, caller, ref)
    except Problem:
        return caller
    finally:
        H.DELEGATION.set(lent)
        H.VIA.set(via)
        H.CLOSE_PROBE.reset(probe)


def _answer(m: _Moves, c: Any, who: Any, task_id: str, **more: Any) -> dict[str, Any]:
    auth = m.deps.auth
    task_view = m.services.task_view
    return {"task": task_view(H.task(c, task_id), c, visible_sql=auth.task_sql(c, who), who=who), **more}  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task_sql


def _acting_for_read(m: _Moves, c: Any, caller: Any, body: Any) -> Any:
    """Resolve `on_behalf_of` on a read connection without mutating delegation contextvars."""
    ref = getattr(body, "on_behalf_of", None)
    if not ref:
        return caller
    probe = H.CLOSE_PROBE.set(True)
    lent = H.DELEGATION.get()
    via = H.VIA.get()
    try:
        return m.services.delegated_identity(c, caller, ref)
    except Problem:
        return caller
    finally:
        H.DELEGATION.set(lent)
        H.VIA.set(via)
        H.CLOSE_PROBE.reset(probe)


def _hydrate_result(m: _Moves, caller: Any, body: Any, result: Any) -> Any:
    """Read the current task for an older receipt that stored only its id."""
    if not isinstance(result, dict) or not isinstance(result.get("task"), str):
        return result
    task_id = result["task"]
    auth = m.deps.auth
    task_view = m.services.task_view
    with cast("AbstractContextManager[sqlite3.Connection]", m.deps.store.read_transaction()) as c:
        view_who = _acting_for_read(m, c, caller, body)
        # Authorize in the same snapshot used to build the legacy receipt's response.
        row = auth.task(c, caller, task_id)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task
        hydrated = task_view(row, c, visible_sql=auth.task_sql(c, view_who), who=view_who)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task_sql
        return privacy.require_payload(c, caller, {**result, "task": hydrated})


def _work(m: _Moves, request: Request, tid: str, body: Any, call: Callable[[Any, Any, str], Any]) -> Any:
    """One task call on the task `tid` names, as the caller (or the person they act for), in the store's write.
    `call(c, who, task_id)` makes it and returns what the answer carries besides the task (or None); the answer is
    captured with the write so a retry sees the same task even after later edits."""
    auth = m.deps.auth
    mutate = m.deps.mutate
    caller: Any = request.state.identity

    def write(c: Any) -> dict[str, Any]:
        who = _acting(m, c, caller, body)
        task_id = cast(str, auth.resolve_task(c, who, tid))  # pyright: ignore[reportUnknownMemberType] - untyped Auth.resolve_task
        auth.task(c, who, task_id, tags=False)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task
        # A person's comment lent through a bot: checked again under the write's lock (backend/comment_lend.py).
        comment_lend.recheck(
            c,
            who,
            task_id,
            closes=str(getattr(body, "to", "") or "").strip().lower() == "closed",
            refiles=bool(getattr(body, "to_pipeline", None)),
        )
        listed = getattr(body, "closes_too", None)
        only = task_engine.CLOSES_TOO.set(None if listed is None else frozenset(listed))
        try:
            more: Any = call(c, who, task_id) or {}
        finally:
            task_engine.CLOSES_TOO.reset(only)
        return _answer(m, c, who, task_id, **more)

    return _hydrate_result(m, caller, body, mutate(request, body, write))


def _requirement_on(c: Any, task_id: str, requirement_id: str) -> str:
    """A requirement of this task's current visit or of its stage: what an ask route names. 404 otherwise."""
    found = c.execute(
        "SELECT 1 FROM requirements r JOIN visits v ON v.task_id=? AND v.left_at IS NULL "
        "WHERE r.id=? AND (r.visit_id=v.id OR r.stage_id=v.stage_id)",
        (task_id, requirement_id),
    ).fetchone()
    if not found:
        raise Problem("not_found", "No such ask on this task", 404)
    return requirement_id


# ------------------------------------------------------------------ the rule check of what a write says
# Each write that carries words, by its rule check operation: its body's model, what it says ((label, text)
# pairs), who it reaches besides the task's people, whether it hands the task over or asks, and the write itself:
# `call(m, c, who, task_id, body, gate, params, ingest)`, where `gate` is the verdict applied (a warning line goes
# on what the recipient reads: `carry`) and `ingest` the Task Creation Rule's verdict on a bot's hand-over, else None.
_writes: dict[str, dict[str, Any]] = {}


def _says(
    operation: str,
    model: Any,
    said: Callable[[Any], Any],
    call: Callable[..., Any],
    *,
    to: Callable[[Any], Any] = lambda body: None,
    also: Callable[[Any, Any], Any] | None = None,
    hands_over: bool = False,
    ask: bool = False,
    first: Callable[..., bool] | None = None,
    unchecked: Callable[[_Moves, Any, Any], bool] | None = None,
) -> None:
    """`also(c, params)`: actors the write reaches besides the task's people and `to` (an answer's asker).
    `unchecked(moves, caller, params)`: a write no rule checks at all (a person's own
    click on a page several people approve), so no check, nor its model, runs for it."""
    _writes[operation] = {
        "model": model,
        "said": said,
        "call": call,
        "to": to,
        "also": also,
        "hands_over": hands_over,
        "ask": ask,
        "first": first,
        "unchecked": unchecked,
    }


def _carry(m: _Moves, c: Any, who: Any, task_id: str, gate: Any, text: Any, version: Any) -> tuple[Any, Any]:
    """A warned write's words, the line first: on its own text when it has some, else before the task's note.
    Returns (text, version to write with)."""
    mover = m.services.mover
    if text:
        return task_rule_gate.warn_on(gate, text), version
    return text, task_rule_gate.note_first(c, who, task_id, gate, version, mover(c, who) or None)


def _gated(
    m: _Moves,
    c: Any,
    who: Any,
    task_id: str,
    body: Any,
    verdict: Any,
    operation: str,
    params: Any = None,
    ingest: Any = None,
    replaying: bool = False,
    unchecked: bool = False,
) -> dict[str, Any]:
    """The write inside the store's write, through its verdict: held, nothing is written but the hold. `unchecked`:
    no rule check ran for it (`checked`), which only a write the gate never holds may take."""
    task_rules = m.services.task_rules
    spec = _writes[operation]
    # Refuses before any hold could keep the write, and a replay of one that must not wait (Send anyway); True
    # for a direct human action the rule gate never holds.
    ungated = bool(spec["first"] and spec["first"](m, c, who, task_id, body, params or {}, verdict, replaying))
    if unchecked and not ungated:
        # Read as never gated, and no longer so (the page stopped being shared): check it again, from the start.
        raise Problem("task_changed", task_rule_gate.CHANGED, 409, retryable=True)
    if ungated:
        return spec["call"](m, c, who, task_id, body, None, params or {}, ingest) or {}
    replay: dict[str, Any] = {
        "task": task_id,
        "body": body.model_dump(mode="json", by_alias=True),
        "params": params or {},
    }
    gate = task_rules.apply(
        c,
        who,
        task_id,
        verdict,
        spec["said"](body),
        replay,
        to=spec["to"](body),
        also=_reached(spec, params),
        hands_over=spec["hands_over"],
        ask=spec["ask"],
    )
    if task_rule_gate.held(gate):
        return org_rule_check.answer(gate)
    out: Any = spec["call"](m, c, who, task_id, body, gate, params or {}, ingest) or {}
    return {**out, **org_rule_check.answer(gate)}


def _reached(spec: dict[str, Any], params: Any) -> Callable[[Any], Any] | None:
    """The write's `also`, bound to its params: a function of the connection, or None."""
    also = spec["also"]
    return (lambda c: also(c, params or {})) if also else None


def _check(m: _Moves, caller: Any, tid: str, body: Any, operation: str, params: Any = None) -> Any:
    """The verdict for this write, outside the store's write."""
    task_rules = m.services.task_rules
    spec = _writes[operation]
    return task_rules.check(
        caller,
        tid,
        operation,
        spec["said"](body),
        to=spec["to"](body),
        also=_reached(spec, params),
        hands_over=spec["hands_over"],
        ask=spec["ask"],
    )


def _checked(m: _Moves, request: Request, tid: str, body: Any, operation: str, params: Any = None) -> Any:
    """A route's write: checked outside the store's write, then made through its verdict inside it."""
    spec = _writes[operation]
    caller = request.state.identity
    if getattr(request.state, "own_rights", False) and getattr(body, "on_behalf_of", None):
        # Agent Ops ends its own task with its own rights: the citation was weighed once (agent_ops_act
        # `ends_own_task`). Without it, neither this write nor its Send anyway, if a rule holds it, lends again.
        body = body.model_copy(update={"on_behalf_of": None})
    skip = bool(spec["unchecked"] and spec["unchecked"](m, caller, params))
    rc = None
    if not skip:
        with flight.part("rule_check"):
            rc = _check(m, caller, tid, body, operation, params)
    return _work(
        m,
        request,
        tid,
        body,
        lambda c, who, task_id: _gated(m, c, who, task_id, body, rc, operation, params, unchecked=skip),
    )


def _replays(m: _Moves) -> None:
    """Send anyway on a held task write: the same write once, as its author, at the version it was checked at
    (`org_rule_check.send` refuses once the task changed), with a newer rule's warning line if any (`gate`)."""
    auth = m.deps.auth
    task_rules = m.services.task_rules

    def replay_of(operation: str) -> tuple[Callable[..., Any], Callable[..., Any]]:
        spec = _writes[operation]

        def replay(c: Any, bot: Any, hold: Any, data: Any, ingest: Any, gate: Any = None) -> dict[str, Any]:
            body = spec["model"].model_validate(data["body"])
            who = _acting(m, c, bot, body)
            task_id = cast(str, auth.resolve_task(c, who, data["task"]))  # pyright: ignore[reportUnknownMemberType] - untyped Auth.resolve_task
            row = cast(Row, auth.task(c, who, task_id, tags=False))  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task
            if getattr(body, "version", None) is not None:
                body = body.model_copy(update={"version": row["version"]})
            decided = org_rule_check.decided(gate)
            listed = getattr(body, "closes_too", None)  # a held close keeps its card's list (as `_work` does)
            only = task_engine.CLOSES_TOO.set(None if listed is None else frozenset(listed))
            try:
                done = _gated(
                    m, c, who, task_id, body, decided, operation, data.get("params"), ingest=ingest, replaying=True
                )
            except task_creation_rule.StaleVerdict:
                raise Problem("rule_changed", "Task creation rules changed while sending; try again.", 409) from None
            finally:
                task_engine.CLOSES_TOO.reset(only)
            return _answer(m, c, who, task_id, **done)

        def audience(c: Any, bot: Any, data: Any) -> Any:
            body = spec["model"].model_validate(data["body"])
            row = cast(Row, auth.task(c, bot, auth.resolve_task(c, bot, data["task"]), tags=False))  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task and Auth.resolve_task
            also = _reached(spec, data.get("params"))
            return task_rules.audience(c, bot, row, spec["to"](body), also)

        return replay, audience

    def owner_prepare(store: Any, bot: Any, data: Any) -> Any:
        # A bot's held hand-over to a person is checked by the Task Creation Rule before Send anyway writes it.
        body = M.TaskOwner.model_validate(data.get("body") or {})
        return _owner_verdict(m, _acting_now(m, bot, body), str(data.get("task") or ""), body)

    prepares: dict[str, Callable[..., Any]] = {"task_owner": owner_prepare}
    for operation in _writes:
        replay, audience = replay_of(operation)
        org_rule_check.replayer(operation, prepare=prepares.get(operation), audience=audience)(replay)


# ------------------------------------------------------------------ where it is
def _setup_finished(m: _Moves, c: Any, who: Any, task_id: str) -> None:
    """A seat bot's "Set up" task is done once the bot is live, and its template's routines are on by then: go-live
    turned them on, and one made active another way (its Settings switch) gets them here, once."""
    app = m.app
    bot = setup_live.require_live(c, task_id)
    onboarding = getattr(app.state, "onboarding", None)
    if bot and onboarding:
        onboarding.arm_routines(c, who, bot)


def _done_call(m: _Moves, c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
    mover = m.services.mover
    _setup_finished(m, c, who, task_id)
    note, version = _carry(m, c, who, task_id, gate, body.note or "", body.version)
    H.task_done(c, who.actor, task_id, note, version, mover=mover(c, who) or None)


_says("task_done", M.TaskDone, lambda body: [("Done", body.note)], _done_call)


@router.post(
    "/api/v2/tasks/{tid}/done",
    **api_v2(
        "Tasks",
        "doneTask",
        "The work of this stage is finished, with a note. It never pushes past anything: while something else is missing it is refused (409 task_not_met) with what is missing and the commands allowed next. In the last stage the task is Done",
        TaskResult,
    ),
)
def task_done(request: Request, tid: str, body: M.TaskDone, deps: Injected):
    """The work of this stage is finished. It never pushes past anything: while something else is missing it is
    refused with what is missing and the commands allowed next. In the last stage the task is Done."""
    reject_probe(request.state.identity, body.note)
    request.state.write_preview = body.dry_run
    return _checked(_moves(request, deps), request, tid, body, "task_done")


def _move_call(m: _Moves, c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
    """The move, and its receipt: `moved` and the task's new `version` when it changed the task. A rule's hold never
    reaches here (`_gated` answers `held`), so a client offers its Undo only on `moved`."""
    before = _version(c, task_id)
    _move(m, c, who, task_id, body, gate)
    after = _version(c, task_id)
    return {"moved": True, "version": after} if after != before else {"moved": False}


def _version(c: Any, task_id: str) -> int:
    row: Row = H.task_untagged(c, task_id) or {}
    return int(row.get("version") or 0)


def _undo_alone(body: Any) -> None:
    beside = body.to_pipeline or getattr(body, "let_see", None)
    if body.undo and (beside or str(body.to or "").strip().lower() != "reopen"):
        raise Problem("bad_request", "Undo takes back a close or a Done: to is reopen, alone", 422)


def _move(m: _Moves, c: Any, who: Any, task_id: str, body: Any, gate: Any) -> None:
    mover = m.services.mover
    _undo_alone(body)
    if body.to_pipeline:
        if body.let_see:
            raise Problem("bad_request", "Letting someone see a task moves it to the next stage: no to_pipeline", 422)
        why, version = _carry(m, c, who, task_id, gate, body.why, body.version)
        H.task_move_to(
            c,
            who.actor,
            task_id,
            body.to_pipeline,
            body.to,
            why,
            version,
            mover=mover(c, who) or None,
            reason_is_probe=is_probe_text(body.why),
        )
        return
    if not body.to:
        raise Problem("bad_request", "Say where it goes: to (a stage, next, done, closed or reopen)", 422)
    if str(body.to).strip().lower() == "done":
        _setup_finished(m, c, who, task_id)
    why, version = _carry(m, c, who, task_id, gate, body.why, body.version)
    if body.let_see:
        if str(body.to).strip().lower() != "next":
            raise Problem("bad_request", "Letting someone see a task moves it to the next stage: to is next", 422)
        if delegated_unconfirmed(who):
            # As the readers route: Agent Ops acting for a person changes who sees a task only on their own tap.
            raise Problem("confirm_required", "Letting someone see a private task needs the person's own tap", 403)

        def check(added: list[str]) -> None:
            privacy.require_readers(c, who, task_id, added, task_id)

        H.task_let_see(c, who.actor, task_id, body.let_see, version, mover=mover(c, who) or None, check=check)
        return
    H.task_move(
        c,
        who.actor,
        task_id,
        body.to,
        why,
        version,
        mover=mover(c, who) or None,
        undo_close=bool(body.undo),
        reason_is_probe=is_probe_text(body.why),
    )


_says("task_move", M.TaskMove, lambda body: [("Why", body.why)], _move_call)


@router.post(
    "/api/v2/tasks/{tid}/move",
    **api_v2(
        "Tasks",
        "moveTask",
        "Move a task: to is next (with a why, past what is not met), done, closed, reopen, or a stage's id or name. With to_pipeline (another pipeline's id or name) it moves there, keeping its number, label and history. A Done or Closed task keeps its status unless the caller names a work stage and can reopen it. A move that changed the task answers moved true with its new version; a company rule's hold answers held and changes nothing. A refusal is 409 with error, detail, missing, next and version (task_turn_running for a bot moving another bot's active task)",
        TaskMoved,
        description="Within a pipeline, moves between a side stage and another work stage or Done need no why and count no requirements as skipped. Next from a side stage goes to the next main stage, or to Done when there is none.",
    ),
)
def task_move(request: Request, tid: str, body: M.TaskMove, deps: Injected):
    """Forward (`next`; with a why, past what is not met), back to an earlier stage, `done`, `closed` or `reopen`;
    with `to_pipeline`, to a stage of another pipeline (`to`, its first when left out)."""
    request.state.write_preview = body.dry_run
    return _checked(_moves(request, deps), request, tid, body, "task_move")


# ------------------------------------------------------------------ many at once
def _many_ids(m: _Moves, c: Any, who: Any, body: Any) -> tuple[list[str], list[dict[str, Any]]]:
    """The tasks a write to many names (M.TaskManyOf) as `who` reads them, and those it skips already: an id that
    names nothing they read is counted, never named (it may not be theirs). Past MOVE_CAP it is refused whole."""
    auth = m.deps.auth
    ids: list[str] = []
    skipped: list[dict[str, Any]] = []
    if body.from_ is not None:
        place = body.from_
        pipe = task_engine.pipeline_named(c, who.actor, place.pipeline)
        pipe_stages = task_engine.stages(c, pipe["id"])
        stage = next(
            (s for s in pipe_stages if s["id"] == place.stage or str(s["name"]).lower() == place.stage.lower()),
            None,
        ) or task_engine.unique_stage_by_key(pipe_stages, place.stage)
        if not stage:
            raise Problem("task_no_such_stage", f"No stage {place.stage} in {pipe['name']}", 409)
        ids = [
            r[0]
            for r in c.execute(
                f"SELECT id FROM tasks WHERE pipeline_id=? AND stage_id=? AND ({auth.task_sql(c, who)}) "  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task_sql
                "ORDER BY created_at, id LIMIT ?",
                (pipe["id"], stage["id"], MOVE_CAP + 1),
            )
        ]
    else:
        for ident in dict.fromkeys(body.ids or []):
            try:
                ids.append(cast(str, auth.resolve_task(c, who, ident)))  # pyright: ignore[reportUnknownMemberType] - untyped Auth.resolve_task
            except Problem as exc:
                skipped.append({"code": exc.code, "reason": exc.detail})
    if len(ids) > MOVE_CAP:
        raise Problem("too_many", f"A change takes at most {MOVE_CAP} tasks at once", 422, extra={"cap": MOVE_CAP})
    return ids, skipped


def _many(m: _Moves, c: Any, who: Any, body: Any, batch: str, one: Callable[[str, Any], bool]) -> dict[str, Any]:
    """One write to many tasks: `one(task_id, version)` makes the single write on each, as it is now (read inside
    this write, so a caller names tasks, not versions), and says whether it changed it. A task that can't is
    skipped with its code and the rest still change. One live `bulk` change for the lot, not one per task.
    Answers what changed and what was skipped; a task the write took out of the caller's sight is only counted."""
    auth = m.deps.auth
    ids, skipped = _many_ids(m, c, who, body)
    seq = c.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0]
    changed: list[str] = []
    unchanged = 0
    token = H.BULK_CALL.set(batch)  # the tasks it skips keep their refusals, counted once
    try:
        for task_id in ids:
            try:
                # Read here, after the tasks before it are written: one of them may have changed this one.
                current = cast(Row, auth.task(c, who, task_id, tags=False))  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task
            except Problem as exc:
                skipped.append({"code": exc.code, "reason": exc.detail})  # not named: not theirs to read
                continue
            c.execute("SAVEPOINT tasks_many_one")
            before = len(c.after_commit)
            try:
                done = one(task_id, current["version"])
            except H.Refused as exc:
                del c.after_commit[before:]
                problem = store_module.refused(c, who, exc, savepoint="tasks_many_one")
                skipped.append({"id": task_id, "code": problem.code, "reason": problem.detail})
            except Problem as exc:
                c.execute("ROLLBACK TO tasks_many_one")
                c.execute("RELEASE tasks_many_one")
                del c.after_commit[before:]
                skipped.append({"id": task_id, "code": exc.code, "reason": exc.detail})
            else:
                c.execute("RELEASE tasks_many_one")
                if done:
                    changed.append(task_id)
                else:
                    unchanged += 1
    finally:
        H.BULK_CALL.reset(token)
    if len(changed) > 1:
        # One `bulk` change for the open screens (events.FAN_CAP): each reads its list once, not a task at a time.
        c.execute("DELETE FROM changes WHERE topic='tasks' AND kind<>'bulk' AND seq>?", (seq,))
        c.execute("INSERT INTO changes(topic,kind,created_at) VALUES('tasks','bulk',?)", (H.now(),))
    readable = {
        r[0]
        for r in c.execute(
            f"SELECT id FROM tasks WHERE id IN (SELECT value FROM json_each(?)) AND ({auth.task_sql(c, who)})",  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task_sql
            (json.dumps(changed + [s["id"] for s in skipped if s.get("id")]),),
        )
    }
    return {
        "batch_id": batch,
        "changed": [t for t in changed if t in readable],
        "changed_unseen": len([t for t in changed if t not in readable]),
        "unchanged": unchanged,
        "skipped": [s for s in skipped if not s.get("id") or s["id"] in readable],
    }


@many_router.post(
    "/api/v2/tasks/move",
    **api_v2(
        "Tasks",
        "moveTasks",
        "Move many tasks: ids, or from {pipeline, stage} for every open task there; to_pipeline and to (its first "
        "stage when left out), or to alone (next, done, closed, reopen or a stage, each in its own pipeline); why (a "
        "bot's is required). Each moves as one move does; one that cannot is skipped with its code "
        "(task_turn_running, task_not_met, not_found, ...) and the rest still move. At most 500 tasks",
        TaskMoveResult,
    ),
)
def tasks_move(request: Request, body: M.TaskMoveMany, deps: Injected):
    """Move many tasks: the tasks `ids` names, or every open task in the stage `from` names. With `to_pipeline`, to
    its stage `to`, each as a single move there would (H.task_move_to); without, each in its own pipeline as a
    single move's `to` says (next, done, closed, reopen or a stage). One that can't move is skipped with its code
    (a bot's turn running on it, no room, what its stage still needs, not one the caller reads) and the rest still
    move. A bot says why. One live `bulk` change for the lot, not one per task."""
    m = _moves(request, deps)
    auth = deps.auth
    mutate = deps.mutate
    store = deps.store
    mover = m.services.mover
    task_rules = m.services.task_rules
    caller: Any = request.state.identity
    auth.domain(caller)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.domain
    if H.is_bot(caller.actor) and not (body.why or "").strip():
        raise Problem("task_why", "Say why you move them", 422)
    _undo_alone(body)
    batch = H.new_id()
    said = [("Why", body.why or "")]

    def readable(c: Any, who: Any) -> list[Row]:
        """The named tasks `who` reads: one they don't is skipped by the move, so it names no rule audience and
        gets no refusal record."""
        ids, _ = _many_ids(m, c, who, body)
        out: list[Row] = []
        for task_id in ids:
            try:
                out.append(cast(Row, auth.task(c, who, task_id, tags=False)))  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task
            except Problem:
                continue
        return out

    if body.why and task_text_keys.found(body.why):
        with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
            selected = [row["id"] for row in readable(c, _acting(m, c, caller, body))]
        task_text_keys.refuse_text(store, str(caller.actor), selected, {"why": body.why})

    def reached(c: Any) -> list[tuple[Any, list[str]]]:
        rows = readable(c, _acting(m, c, caller, body))
        return [(row, [a for a in (row["owner_id"], row["requester_id"]) if a]) for row in rows]

    def reach(c: Any) -> list[str]:
        return list(dict.fromkeys(a for _, people in reached(c) for a in people))

    def private_to(c: Any) -> dict[str, list[str]]:
        tasks = reached(c)
        seen = {a for row, people in tasks if not H.task_private(c, row) for a in people}
        hidden = {row["id"]: [a for a in people if a not in seen] for row, people in tasks if H.task_private(c, row)}
        return {tid: people for tid, people in hidden.items() if people}

    verdict = task_rules.check_words(caller, "task_move", said, reach)

    def write(c: Any) -> dict[str, Any]:
        who = _acting(m, c, caller, body)
        gate = task_rules.apply_words(c, caller, verdict, said, reach, private_to=private_to)
        if task_rule_gate.held(gate):
            # Nothing moved: the answer keeps its shape, with the hold beside it.
            return {"batch_id": batch, "moved": [], "moved_unseen": 0, "skipped": [], **org_rule_check.answer(gate)}
        why = task_rule_gate.warn_on(gate, body.why or "") if gate and gate.get("warn") else body.why
        moves = mover(c, who) or None
        reason_is_probe = is_probe_text(body.why)

        def one(task_id: str, version: Any) -> bool:
            if body.to_pipeline:
                H.task_move_to(
                    c,
                    who.actor,
                    task_id,
                    body.to_pipeline,
                    body.to,
                    why,
                    version,
                    mover=moves,
                    batch=batch,
                    reason_is_probe=reason_is_probe,
                )
                return True
            if str(body.to).strip().lower() == "done":
                _setup_finished(m, c, who, task_id)
            after: Any = H.task_move(
                c,
                who.actor,
                task_id,
                body.to,
                why,
                version,
                mover=moves,
                undo_close=bool(body.undo),
                reason_is_probe=reason_is_probe,
            )
            # A move to where the task already is changes nothing (the engine leaves it as it is).
            return not after or after.get("version") != version

        out = _many(m, c, who, body, batch, one)
        return {
            "batch_id": batch,
            "moved": out["changed"],
            "moved_unseen": out["changed_unseen"],
            "skipped": out["skipped"],
            **org_rule_check.answer(gate),
        }

    return mutate(request, body, write)


def _write_many(
    m: _Moves, request: Request, body: Any, operation: str, said: Any, new_owner: Any, one: Callable[..., bool]
):
    """Run the single write for each selected task. Check company rules once for everyone the batch reaches."""
    auth = m.deps.auth
    mutate = m.deps.mutate
    task_rules = m.services.task_rules
    caller: Any = request.state.identity
    auth.domain(caller)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.domain
    batch = H.new_id()

    def reach(c: Any) -> list[str]:
        who = _acting(m, c, caller, body)
        ids, _ = _many_ids(m, c, who, body)
        people = [task_rules.rule_target(c, caller, new_owner)] if new_owner else []
        for task_id in ids:
            try:
                row = cast(Row, auth.task(c, who, task_id, tags=False))  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task
            except Problem:
                continue
            people += [row["owner_id"], row["requester_id"]]
        return list(dict.fromkeys(a for a in people if a))

    verdict = task_rules.check_words(caller, operation, said, reach)

    def write(c: Any) -> dict[str, Any]:
        who = _acting(m, c, caller, body)
        gate = task_rules.apply_words(c, caller, verdict, said, reach)
        if task_rule_gate.held(gate):
            return org_rule_check.answer(gate)
        why = task_rule_gate.warn_on(gate, body.why) if gate and gate.get("warn") else body.why
        out = _many(m, c, who, body, batch, lambda task_id, version: one(c, who, task_id, version, why))
        return {**out, **org_rule_check.answer(gate)}

    return mutate(request, body, write)


@many_router.post(
    "/api/v2/tasks/owner",
    **api_v2(
        "Tasks",
        "reassignTasks",
        "Give many tasks to one owner for their stage: ids, or from {pipeline, stage} for every open task there; "
        "owner and why. Each is given as one reassign is; one that can't be is skipped with its code and the rest "
        "still change. At most 500 tasks",
        TaskManyResult,
    ),
)
def tasks_owner(request: Request, body: M.TaskOwnerMany, deps: Injected):
    m = _moves(request, deps)

    caller = request.state.identity
    owner = M.TaskOwner(owner=body.owner, why=body.why)
    verdicts: dict[str, Any] = {}
    who = _acting_now(m, caller, body)
    if person_asks.gated(who, str(m.deps.auth.settings.assistant_bot)):  # pyright: ignore[reportUnknownMemberType] - untyped Auth.settings
        with cast("AbstractContextManager[sqlite3.Connection]", m.deps.store.read()) as c:
            ids, _ = _many_ids(m, c, who, body)
        verdicts = {tid: _owner_verdict(m, who, tid, owner) for tid in ids}

    def one(c: Any, who: Any, task_id: str, version: Any, why: Any) -> bool:
        before: Any = H.task_untagged(c, task_id)
        try:
            _reassign(
                m, c, who, task_id, M.TaskOwner(owner=body.owner, why=why, version=version), verdicts.get(task_id)
            )
        except task_creation_rule.StaleVerdict:
            raise Problem("rule_changed", "Task creation rules changed while handing over; try again.", 409) from None
        after: Any = H.task_untagged(c, task_id)
        return bool(after and before and after["version"] != before["version"])

    return _write_many(m, request, body, "task_owner", [("Why", body.why)], body.owner, one)


@many_router.post(
    "/api/v2/tasks/snooze",
    **api_v2(
        "Tasks",
        "snoozeTasks",
        "Snooze many tasks in their stages: ids, or from {pipeline, stage} for every open task there; until (a date "
        "to come; none is On ice) and why. Each is snoozed as one snooze is; one that can't be is skipped with its "
        "code and the rest still change. At most 500 tasks",
        TaskManyResult,
    ),
)
def tasks_snooze(request: Request, body: M.TaskSnoozeMany, deps: Injected):
    m = _moves(request, deps)
    mover = m.services.mover
    until = parse_until(body.until)  # a bad date is refused before anything is checked

    def one(c: Any, who: Any, task_id: str, version: Any, why: Any) -> bool:
        setup_live.refuse_snooze_once_live(c, task_id)  # a seat's setup task waits for its go-live
        H.task_snooze(c, who.actor, task_id, why, until, version, mover=mover(c, who) or None)
        return True

    return _write_many(m, request, body, "task_snooze", [("Why", body.why)], None, one)


def place_many(app: FastAPI) -> None:
    """`many_router`'s routes, once included, moved to stand before `POST /api/v2/tasks/{tid}`."""
    # Before `POST /api/v2/tasks/{tid}` (app.py), which would take "move", "owner" or "snooze" for a task's id.
    routes = app.router.routes
    many_paths = ("/api/v2/tasks/move", "/api/v2/tasks/owner", "/api/v2/tasks/snooze")
    mine = [r for r in routes if getattr(r, "path", None) in many_paths]
    for r in mine:
        routes.remove(r)
    at = next(
        (
            i
            for i, r in enumerate(routes)
            if getattr(r, "path", None) == "/api/v2/tasks/{tid}" and "POST" in (getattr(r, "methods", None) or ())
        ),
        len(routes),
    )
    routes[at:at] = mine


def _reassign(m: _Moves, c: Any, who: Any, task_id: str, body: Any, verdict: Any = None) -> Any:
    """H.task_reassign, with the checks a hand-over makes before it: the new owner is someone the caller may give
    work to and reach, within the caller's task cap for them, and, for a bot handing its own task to a person, the
    Task Creation Rule (backend/task_creation_rule.py) `verdict` checked again here before anything is written, then
    charged to the person's `task.for_person` limit as a task the bot files for them is."""
    auth = m.deps.auth
    mover = m.services.mover
    row = H.task_untagged(c, task_id)
    if not row:
        raise Problem("not_found", "No such task", 404)
    target = auth.target(c, who, body.owner, need="write")  # pyright: ignore[reportUnknownMemberType] - untyped Auth.target
    if target == row["owner_id"] and not task_engine.replaces_rejected_assignee(c, row, target):
        return None
    reach.check(c, who, target, "task", task_id=task_id)
    task_caps.check(c, who.actor, target)
    assistant_bot = str(auth.settings.assistant_bot)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.settings
    asks_person = row["owner_id"] == who.actor and person_asks.gated(who, assistant_bot) and H.is_human(target)
    if asks_person:
        # No verdict, or one on a title or request edited since, is checked again (`StaleVerdict`), never let through.
        if verdict is not None and verdict.judged != task_creation_rule.opening(c, task_id):
            raise task_creation_rule.StaleVerdict(who, target)
        task_creation_rule.enforce(c, who, target, verdict, assistant_bot=assistant_bot)
    H.task_reassign(
        c,
        who.actor,
        task_id,
        target,
        body.why,
        body.version,
        mover=mover(c, who) or None,
        set_anyway=bool(getattr(body, "set_anyway", False)),
    )
    task_caps.record(c, task_id, who.actor, target)
    if asks_person:
        task_creation_rule.charge(c, target, task_id, handoff=row["version"])
    return None


def _owner_verdict(m: _Moves, who: Any, tid: str, body: Any, owner: Any = None) -> Any:
    """The Task Creation Rule's verdict on `who`, the bot acting (the caller, or the bot Agent Ops acts for), handing
    its own task to a person (`owner`, else the body's), checked outside the write like a task it files for them;
    None when nothing is checked (a person's hand-over, or a bot's for a person)."""
    auth = m.deps.auth
    store = m.deps.store
    handoff_preflight = m.services.handoff_preflight
    if not person_asks.gated(who, str(auth.settings.assistant_bot)):  # pyright: ignore[reportUnknownMemberType] - untyped Auth.settings
        return None
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
        try:
            row = cast(Row, auth.task(c, who, auth.resolve_task(c, who, tid), tags=False))  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task and Auth.resolve_task
        except Problem:
            return None
    if row["owner_id"] != who.actor:
        return None
    return handoff_preflight(who, row, owner or body.owner, body.why)


def _owner_call(m: _Moves, c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, verdict: Any) -> Any:
    # A warned hand-off's line goes on its why, or with none before the task's note (kept whole).
    why, version = _carry(m, c, who, task_id, gate, body.why, body.version)
    return _reassign(m, c, who, task_id, body.model_copy(update={"why": why, "version": version}), verdict)


def _unchecked_retry(c: Any, who: Any, task_id: str) -> Any:
    # Runs only when the saved answer a retry was read to have is gone by the write: it was never checked, so it is
    # sent again from the start.
    raise Problem("task_changed", task_rule_gate.CHANGED, 409, retryable=True)


# The 409 of a hand-over whose Task Creation Rule check went stale twice (`task_owner`).
RULE_CHANGED = error(
    "rule_changed: the Task Creation Rule, the person or the task's words changed while a bot's hand-over was "
    "checked, twice; nothing is changed. Try again."
)

_says(
    "task_owner",
    M.TaskOwner,
    lambda body: [("Why", body.why)],
    _owner_call,
    to=lambda body: body.owner,
    hands_over=True,
)


@late_router.post(
    "/api/v2/tasks/{tid}/owner",
    **api_v2(
        "Tasks",
        "reassignTask",
        "Give the task to another owner for this stage, with a why",
        TaskResult,
        responses={"409": RULE_CHANGED, "422": ASK_REFUSED},
    ),
)
def task_owner(request: Request, tid: str, body: M.TaskOwner, deps: Injected):
    """Give the task to another owner for this stage."""
    m = _moves(request, deps)
    store = m.deps.store
    caller = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
        # A retry `mutate` answers from its saved answer is not checked again: no Decide call, no limit charged.
        saved = store.saved(c, caller, request.url.path, request.headers.get("idempotency-key"))
    if saved:
        return _work(m, request, tid, body, _unchecked_retry)
    rc = _check(m, caller, tid, body, "task_owner")
    verdict = None if org_rule_check.holds(rc) else _owner_verdict(m, _acting_now(m, caller, body), tid, body)

    def call(c: Any, who: Any, task_id: str) -> Any:
        return _gated(m, c, who, task_id, body, rc, "task_owner", ingest=verdict)

    try:
        return _work(m, request, tid, body, call)
    except task_creation_rule.StaleVerdict as stale:
        # The person, the rules or the task's words moved between the check and the write: check once more, as the
        # create route does.
        verdict = _owner_verdict(m, stale.who, tid, body, stale.owner)
    try:
        return _work(m, request, tid, body, call)
    except task_creation_rule.StaleVerdict:
        raise Problem("rule_changed", "Task creation rules changed while handing over; try again.", 409) from None


# ------------------------------------------------------------------ set aside, hand back
def _customer_wait(m: _Moves, c: Any, who: Any, task_id: str, body: M.TaskSnooze) -> tuple[str, str, int] | None:
    auth = m.deps.auth
    if not body.wait_thread_id or not body.wait_sender:
        return None
    missing = Problem("not_found", "Outbound message not found in that thread", 404)
    bot = H.is_bot(who.actor)
    if bot:
        task = H.task_untagged(c, task_id)
        if not task or not H.task_can_work(c, who.actor, task):
            raise missing
        try:
            H._writer(c, who.actor, task_id=task_id)
        except H.Refused:
            raise missing from None
        # A receipt can park work for the same relationship without granting inbox access.
        thread = H.conversation(c, body.wait_thread_id)
        if (
            not thread
            or thread["audience"] != "entity"
            or not thread["entity_id"]
            or thread["entity_id"] != task.get("entity_id")
        ):
            raise missing
    else:
        thread = auth.conversation(c, who, body.wait_thread_id)
    try:
        anchor = task_engine.customer_wait_anchor(
            c, thread, body.wait_sender, body.wait_after_seq, body.wait_provider_reply_id
        )
    except Problem:
        if bot:
            raise missing from None
        raise
    if not anchor:
        raise missing
    if not bot:
        try:
            thread_api.require_message_read(c, auth, who, H.message(c, anchor["id"]))
        except Problem:
            raise missing from None
    return body.wait_thread_id, body.wait_sender, int(anchor["seq"])


def _snooze_call(
    m: _Moves, c: Any, who: Any, task_id: str, body: M.TaskSnooze, gate: Any, params: Any, ingest: Any
) -> Any:
    mover = m.services.mover
    setup_live.refuse_snooze_once_live(c, task_id)  # a seat's setup task waits for its go-live, not after it
    wait = _customer_wait(m, c, who, task_id, body)
    why, version = _carry(m, c, who, task_id, gate, body.why, body.version)
    until = parse_until(body.until)
    done = H.task_snooze(c, who.actor, task_id, why, until, version, mover=mover(c, who) or None, customer_wait=wait)
    return {"note": done["note"]} if done.get("note") else None


def _snooze_first(
    m: _Moves, c: Any, who: Any, task_id: str, body: M.TaskSnooze, params: Any, verdict: Any, replaying: bool
) -> bool:
    # Past the pipeline's snooze limits is refused before a hold could keep it for a reviewer.
    task_engine.refuse_snooze_over(
        c, task_id, who.actor, parse_until(body.until), customer_wait=bool(body.wait_thread_id)
    )
    if not replaying and org_rule_check.holds(verdict):
        _customer_wait(m, c, who, task_id, body)  # a hold can save the request for replay before snooze_call runs
    return False


_says("task_snooze", M.TaskSnooze, lambda body: [("Why", body.why)], _snooze_call, first=_snooze_first)


@late_router.post(
    "/api/v2/tasks/{tid}/snooze",
    **api_v2(
        "Tasks",
        "snoozeTask",
        "Set a task aside in its stage, with a why, until `until` (an ISO-8601 date or date-time) or with none (on ice). With a root outside thread, sender, and outbound anchor, a reply can end the snooze before its fallback date",
        TaskResult,
    ),
)
def task_snooze(request: Request, tid: str, body: M.TaskSnooze, deps: Injected):
    """Set a task aside in its stage until a date, or with none."""
    m = _moves(request, deps)
    request.state.write_preview = body.dry_run
    parse_until(body.until)  # a bad date is refused before anything is checked
    _snooze_over_refused(m, request, tid, body)
    return _checked(m, request, tid, body, "task_snooze")


def _snooze_over_refused(m: _Moves, request: Request, tid: str, body: M.TaskSnooze) -> None:
    """A bot's snooze past its pipeline's limits (task_engine.snooze_limit) is refused before the rule check's model
    call, with what to do instead, and nothing is written but the refusal. The write checks it again, so a task that
    changed in between is told to try again rather than snoozed past them."""
    store = m.deps.store
    auth = m.deps.auth
    if body.wait_thread_id:
        return  # a customer wait has its own limit
    until = parse_until(body.until)
    try:
        with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
            who = _acting(m, c, request.state.identity, body)
            task_id = cast(str, auth.resolve_task(c, who, tid))  # pyright: ignore[reportUnknownMemberType] - untyped Auth.resolve_task
            auth.task(c, who, task_id, tags=False)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task
            over = task_engine.snooze_over(c, task_id, who.actor, until)
    except (Problem, H.Refused):
        return  # the write itself says why
    if not over:
        return

    def refuse(c: Any, who: Any, task_id: str) -> None:
        task_engine.refuse_snooze_over(c, task_id, who.actor, until)
        raise Problem("task_changed", task_rule_gate.CHANGED, 409, retryable=True)

    _work(m, request, tid, body, refuse)


def _unsnooze_call(m: _Moves, c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
    H.task_unsnooze(c, who.actor, task_id, task_rule_gate.warn_on(gate, body.why))


_says("task_unsnooze", M.TaskWhy, lambda body: [("Why", body.why)], _unsnooze_call)


@late_router.post(
    "/api/v2/tasks/{tid}/unsnooze", **api_v2("Tasks", "unsnoozeTask", "Bring a snoozed task back now", TaskResult)
)
def task_unsnooze(request: Request, tid: str, body: M.TaskWhy, deps: Injected):
    """Bring a snoozed task back now."""
    return _checked(_moves(request, deps), request, tid, body, "task_unsnooze")


def _try_again_call(m: _Moves, c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
    mover = m.services.mover
    H.task_try_again(c, who.actor, task_id, task_rule_gate.warn_on(gate, body.why), mover=mover(c, who) or None)


_says("task_try_again", M.TaskWhy, lambda body: [("Why", body.why)], _try_again_call)


@late_router.post(
    "/api/v2/tasks/{tid}/try-again",
    **api_v2(
        "Tasks",
        "tryTaskAgain",
        "A person hands a task that reached them back to its owner, with the count at zero",
        TaskResult,
    ),
)
def task_try_again(request: Request, tid: str, body: M.TaskWhy, deps: Injected):
    """A person hands a task that reached them back to its owner, with the count at zero."""
    return _checked(_moves(request, deps), request, tid, body, "task_try_again")


# ------------------------------------------------------------------ asks
def _ask_said(body: Any) -> list[tuple[str, Any]]:
    """What the rule check reads of an ask: its line and what it shows. One call reads all of it."""
    return [("Ask", body.line), ("Shows", "\n".join(body.show or []))]


def _ask_words_refused(m: _Moves, request: Request, tid: str, body: M.TaskAsk | M.TaskOkAsk) -> None:
    """An empty or oversized ask from a bot to a person, or one containing a credential or internal storage link,
    is refused before the rule check's call, and nothing is written but the refusal (rule `lint`: fixed by rewriting, never
    counted toward quarantine). The rule check judges whether it is clear."""
    store = m.deps.store
    caller: Any = request.state.identity
    if caller.role != "bot":
        return
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
        target = H.resolve_actor(c, body.to) or ""
        if not H.is_human(target):
            return
    if detail := H.plain_ask_refusal(body.line):
        _work(
            m,
            request,
            tid,
            body,
            lambda c, who, task_id: H.refuse(c, who.actor, "lint", detail, task=task_id),
        )


def _ask_call(m: _Moves, c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
    mover = m.services.mover
    from . import lifecycle as _lifecycle

    lifecycle: Any = _lifecycle
    # An onboarding bot puts nothing to anyone but its manager and the people above it.
    lifecycle.refuse_send(c, who, H.resolve_actor(c, body.to) or body.to, what="a question")
    # An ask's line is one plain sentence: a warning line goes before the task's note instead.
    version = task_rule_gate.note_first(c, who, task_id, gate, body.version, mover(c, who) or None)
    made = H.task_ask(
        c,
        who.actor,
        task_id,
        body.to,
        body.line,
        kind=body.kind,
        shows=body.show or None,
        seen_version=version,
        mover=mover(c, who) or None,
    )
    return {"requirement_id": made.get("requirement_id")}


_says("task_ask", M.TaskAsk, _ask_said, _ask_call, to=lambda body: body.to, ask=True)


@late_router.post(
    "/api/v2/tasks/{tid}/asks",
    deprecated=True,
    **api_v2(
        "Tasks",
        "askOnTask",
        "Legacy task sign-off. Use a comment with an @mention for a question, a task with parent and owner "
        "for blocking work, or POST /api/v2/tasks/{tid}/oks for a supported action bound to exact content.",
        TaskResult,
        responses={"409": ASK_RULE_REFUSED},
        openapi_extra={DEPRECATED_AT: "2026-12-28"},
    ),
)
def task_ask(request: Request, tid: str, body: M.TaskAsk, deps: Injected):
    """Ask a person on the task for an OK of what it shows, in one sentence (C19). A bot's ask a company rule covers
    is refused with the rule's words (docs/dev/pipelines-v3.md, "How a rule stops the next one"). The ask's line passes the size and
    leak checks before the rule check. A question (`answer`, what an older client sends) is refused with how to ask it: a comment that @mentions them."""
    if body.kind == "answer":
        from .task_engine import QUESTION_INSTEAD

        raise Problem("validation", QUESTION_INSTEAD, 422)
    if body.choices or body.details or body.recommend:
        raise Problem("validation", OK_NO_CHOICES, 422)
    m = _moves(request, deps)
    _ask_words_refused(m, request, tid, body)
    return _checked(m, request, tid, body, "task_ask")


def _withdraw_call(m: _Moves, c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
    mover = m.services.mover
    requirement = _requirement_on(c, task_id, params["requirement_id"])
    H.task_withdraw_ask(c, who.actor, requirement, task_rule_gate.warn_on(gate, body.why), mover=mover(c, who) or None)


_says("task_withdraw_ask", M.TaskWhy, lambda body: [("Why", body.why)], _withdraw_call)


@late_router.delete(
    "/api/v2/tasks/{tid}/asks/{requirement_id}",
    **api_v2("Tasks", "withdrawAsk", "Take back an ask that was added to the task", TaskResult),
)
def task_withdraw_ask(request: Request, tid: str, requirement_id: str, deps: Injected, body: M.TaskWhy | None = None):
    """Take back an ask that was added to the task."""
    body = body or M.TaskWhy()
    return _checked(_moves(request, deps), request, tid, body, "task_withdraw_ask", {"requirement_id": requirement_id})


def _answer_said(body: Any) -> list[tuple[str, Any]]:
    return [("Note", getattr(body, "judged", None) or body.note)]


def _answer_first(
    m: _Moves, c: Any, who: Any, task_id: str, body: Any, params: Any, verdict: Any, replaying: bool
) -> bool:
    """An OK, or any answer on a page several people approve, is the person's own click: refused before the rule
    check could hold it as a write to send later. A page several people approve is settled by its first answer,
    in this write: an approver's own click is a direct human action, which no rule gates (True: the write skips
    the rule gate). Send anyway cannot replay a bound OK or a person's answer on a shared page."""
    asked = _requirement_on(c, task_id, params["requirement_id"])
    refused = task_asks.refuses_ok_by(c, who, asked, body.value)
    if refused:
        raise Problem("ok_not_yours", refused, 403)
    from . import answers

    value = answers.normalize_for_requirement(c, asked, body.value)
    if replaying and value == "ok" and task_asks.bound(c, asked):
        raise Problem("ok_not_yours", "A bound OK needs your direct answer", 403)
    if not task_asks.shared_page(c, asked):
        return False
    if replaying and str(getattr(who, "actor", "")).startswith("human:"):
        # A person's decision is settled in its own write; an agent's read of new commits goes the rule path.
        raise Problem("task_requirement", task_asks.SHARED_NOT_HELD, 409)
    return task_asks.own_click(who, c)


def _answer_call(m: _Moves, c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
    auth = m.deps.auth
    from . import files

    def page_reader(refs: list[str]) -> bool:
        return files.page_refs_readable(c, auth, who, refs)  # pyright: ignore[reportUnknownMemberType]

    asked = _requirement_on(c, task_id, params["requirement_id"])
    # A warned answer carries the line in its own notes, with or without a note of its own: answering never needs
    # the right to edit the task.
    note = task_rule_gate.warn_on(gate, body.note) if body.note else org_rule_check.warn_line(gate) or body.note
    from . import answers

    value = answers.normalize_for_requirement(c, asked, body.value)
    own_click = task_asks.own_click(who, c)
    if value == "ok" and own_click and task_asks.bound(c, asked):
        ctx = task_asks.Context(auth, auth.settings, who, m.app)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.settings
        answer_id = task_asks.give_ok(
            c, who.actor, asked, body.shown_hash, own_click=own_click, ctx=ctx, note=note, seen_version=body.version
        )
        H.durable_commit(c)
        c.after_commit.extend(ctx.after)
        return {"answer_id": answer_id}
    if uploads := getattr(body, "uploads", None):
        note += media.attach_feedback(c, m.deps, who, task_id, uploads)
    done = H.task_answer(
        c,
        who.actor,
        task_id,
        asked,
        value,
        note,
        body.version,
        own_click=own_click,
        page_version=body.page_version,
        visit_id=body.visit_id,
        keyed=True,
        page_reader=page_reader,
    )
    return {"answer_id": done.get("answer_id")}


def _asker(c: Any, params: dict[str, Any]) -> list[str]:
    """Whoever asked what an answer answers: the answer reaches them too."""
    found: Any = c.execute(
        "SELECT added_by_id FROM requirements WHERE id=?", (params.get("requirement_id"),)
    ).fetchone()
    return [found[0]] if found and found[0] else []


def _answer_unchecked(m: _Moves, who: Any, params: Any) -> bool:
    """A person's own click on a page several people approve: never gated (`answer_first`), so never checked."""
    store = m.deps.store
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
        return task_asks.own_click(who, c) and task_asks.shared_page(c, params["requirement_id"])


_says(
    "task_ask_answer",
    media.AnswerWrite,
    _answer_said,
    _answer_call,
    also=_asker,
    first=_answer_first,
    unchecked=_answer_unchecked,
)


@late_router.post(
    "/api/v2/tasks/{tid}/asks/{requirement_id}/answer",
    **api_v2(
        "Tasks",
        "answerAsk",
        "Answer an OK: ok, or no (send it back, with a note); carries answer_id",
        TaskResult,
    ),
)
def task_answer(request: Request, tid: str, requirement_id: str, body: M.TaskAskAnswer, deps: Injected):
    """OK, or send back (`no` with a note). A requirement of the stage is answered here too."""
    return _checked(_moves(request, deps), request, tid, body, "task_ask_answer", {"requirement_id": requirement_id})


@late_router.post(
    "/api/v2/uploads/tasks/{tid}/asks/{requirement_id}/answer",
    **api_v2(
        "Tasks",
        "uploadChangeRequest",
        "Request changes (value no) with a note and files",
        TaskResult,
        openapi_extra=media.required_upload_contract(M.TaskAskAnswer),
    ),
)
@api_routing.guarded(body_limit=media.PERSON_ATTACHMENT_UPLOAD)
async def task_answer_upload(request: Request, tid: str, requirement_id: str, deps: Injected):
    body = await media.change_request(request, deps, tid)
    result = await asyncio.to_thread(task_answer, request, tid, requirement_id, body, deps)
    request.app.state.file_metadata.wake.set()
    return result


@late_router.post(
    "/api/v2/tasks/{tid}/pages",
    **api_v2(
        "Tasks",
        "attachTaskPage",
        "Attach a page to a page requirement: the Decision model checks it, then a named person OKs that version; carries page",
        TaskResult,
    ),
)
def task_page_attach(request: Request, tid: str, body: M.TaskPageAttach, deps: Injected):
    """Attach a page to a page requirement of the task's stage: Jev checks it, then a person OKs it if one is
    named. Attaching again replaces the page."""
    auth = deps.auth
    from . import files as F
    from . import page_links
    from . import task_engine
    from . import task_pages
    from . import task_requirements

    def call(c: Any, who: Any, task_id: str) -> Any:
        ref = body.page.strip()
        try:
            file_id, _ = task_pages.parse_ref(ref)
        except ValueError as exc:
            raise Problem("validation", str(exc), 422) from None
        row = c.execute("SELECT * FROM bot_files WHERE id=?", (file_id,)).fetchone()
        if not row or not F.file_visible(c, auth, who, row, {}):  # pyright: ignore[reportUnknownMemberType]
            raise Problem("not_found", "That page is not one you can read", 404)
        task = task_engine.task(c, task_id)
        requirement = task_pages.requirement_of(c, task, body.requirement) if task else None
        if requirement and task_requirements.document_of(requirement) and not page_links.may_write(c, auth, who, row):
            raise Problem("forbidden", "Only a page writer may link it as a task document", 403)
        made = H.task_page_attach(
            c,
            who.actor,
            task_id,
            body.requirement,
            ref,
            body.version,
            note=body.note,
            changed=body.changed,
            answered=body.answered,
            add=body.add,
        )
        out: dict[str, Any] = {"page": {"file_id": made["file_id"], "version": made["version"]}}
        if made.get("said"):
            out["said"] = made["said"]  # a person's OK this version keeps (task_pages.attach)
        if made.get("replaced"):
            out["replaced"] = made["replaced"]  # the pages this one took off a document approval
        return out

    return _work(_moves(request, deps), request, tid, body, call)


@late_router.get("/api/v2/tasks/{tid}/asks/{requirement_id}/rounds")
def task_page_rounds(request: Request, tid: str, requirement_id: str, deps: Injected):
    """A page requirement's rounds on this task, oldest first (backend/page_rounds.py): each version, what the bot
    said with it, Jev's verdict and each answer to it. The decision view's right side and review history."""
    from . import page_rounds

    store = deps.store
    auth = deps.auth

    who = request.state.identity
    with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
        task_id = cast(str, auth.resolve_task(c, who, tid))  # pyright: ignore[reportUnknownMemberType] - untyped Auth.resolve_task
        auth.task(c, who, task_id, tags=False)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task
        return {
            "rounds": page_rounds.rounds(c, task_id, requirement_id),
            "notices": page_rounds.notices(c, task_id, requirement_id),
        }


@late_router.post(
    "/api/v2/tasks/{tid}/asks/{requirement_id}/give",
    **api_v2(
        "Tasks",
        "giveAsk",
        "Give an ask to another person: it leaves your Needs you and goes to theirs",
        TaskResult,
    ),
)
def task_give(request: Request, tid: str, requirement_id: str, body: M.TaskAskGive, deps: Injected):
    """Give an ask to another person: it leaves your list and goes to theirs."""

    def call(c: Any, who: Any, task_id: str) -> Any:
        H.task_give(c, who.actor, task_id, _requirement_on(c, task_id, requirement_id), body.to, body.version)

    return _work(_moves(request, deps), request, tid, body, call)


@late_router.post("/api/v2/tasks/{tid}/asks/{requirement_id}/thumbs", include_in_schema=False)
def retired_ask_thumbs(tid: str, requirement_id: str):
    """Asks no longer take a thumbs up or down. A CLI or MCP install from before the removal still sends
    `tico task thumbs` / `tico_task_thumbs` here: it gets a plain 410 saying so, not a bare 404. Remove this
    route once those versions leave the supported window."""
    raise Problem("removed", THUMBS_REMOVED, 410)


# ------------------------------------------------------------------ OKs bound to what was shown (task_asks)
def _ok_task(m: _Moves, c: Any, who: Any, requirement_id: str) -> str:
    """The task an OK is on, when the caller may read it. 404 otherwise, alike for one that is not there."""
    auth = m.deps.auth
    task_id = task_asks.task_of(c, requirement_id) if task_asks.grant(c, requirement_id) else None
    if not task_id:
        raise Problem("not_found", "No such OK", 404)
    try:
        auth.task(c, who, task_id, tags=False)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task
    except Problem:
        raise Problem("not_found", "No such OK", 404) from None
    return task_id


@late_router.get(
    "/api/v2/oks/{requirement_id}",
    **api_v2(
        "Tasks",
        "previewOk",
        "What an OK is for, exactly as asked, with the shown_hash its OK sends back",
        OkPreview,
    ),
)
def ok_preview(request: Request, requirement_id: str, deps: Injected):
    """What an OK is for, exactly as it was asked, with the `shown_hash` to send back with the OK. Opened by a
    person in their own session, it records that they were shown it."""
    m = _moves(request, deps)
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    with store.transaction() as c:
        task_id = _ok_task(m, c, who, requirement_id)
        if not task_asks.may_see(c, auth, who, requirement_id):
            # The subject's own reader check: reading the task an OK is on never widens who sees what it is for.
            raise Problem("not_found", "No such OK", 404)
        shown = task_asks.preview(c, who.actor, requirement_id, own_click=task_asks.own_click(who, c))
        return {**shown, "task_id": task_id}


@late_router.post(
    "/api/v2/tasks/{tid}/asks/{requirement_id}/ok",
    **api_v2(
        "Tasks",
        "giveOk",
        "Give your own OK to exactly what you were shown, subject to the company approval rule",
        TaskResult,
    ),
)
def task_give_ok(request: Request, tid: str, requirement_id: str, body: M.TaskOkGive, deps: Injected):
    """The person it is asked of OKs exactly what they were shown under the company's approval rule."""
    m = _moves(request, deps)
    auth = deps.auth
    mutate = deps.mutate
    app = m.app
    who = request.state.identity
    ctx = task_asks.Context(auth, auth.settings, who, app)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.settings

    def write(c: Any) -> dict[str, Any]:
        task_id = cast(str, auth.resolve_task(c, who, tid))  # pyright: ignore[reportUnknownMemberType] - untyped Auth.resolve_task
        auth.task(c, who, task_id, tags=False)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task
        if task_asks.task_of(c, requirement_id) != task_id or not task_asks.grant(c, requirement_id):
            raise Problem("not_found", "No such OK on this task", 404)
        answer_id = task_asks.give_ok(
            c, who.actor, requirement_id, body.shown_hash, own_click=task_asks.own_click(who, c), ctx=ctx
        )
        return _answer(m, c, who, task_id, requirement_id=requirement_id, answer_id=answer_id)

    out = mutate(request, body, write, durable=True)
    for after in ctx.after:
        after()
    return _hydrate_result(m, who, body, out)


def _ok_ask_said(body: Any) -> list[tuple[str, Any]]:
    content = json.dumps(body.content, sort_keys=True, default=str) if body.content is not None else ""
    return [("Ask", body.line), ("Shows", "\n".join(body.show or [])), ("Content", content)]


def _ok_ask_call(m: _Moves, c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
    mover = m.services.mover
    from . import lifecycle as _lifecycle
    from . import task_engine

    lifecycle: Any = _lifecycle
    lifecycle.refuse_send(c, who, H.resolve_actor(c, body.to) or body.to, what="an ask for an OK")
    row = H.task_untagged(c, task_id)
    if not row:
        raise Problem("not_found", "No such task", 404)
    task_engine.check_version(c, who.actor, row, body.version)
    # The OK's line and content are exactly what is OK'd: a warning line goes before the task's note instead.
    task_rule_gate.note_first(c, who, task_id, gate, body.version, mover(c, who) or None)
    asked = task_asks.ask_ok(
        c,
        who.actor,
        body.to,
        body.line,
        shows=body.show or None,
        subject=body.subject,
        content=body.content,
        task_id=task_id,
    )
    return {"requirement_id": asked["requirement_id"]}


_says("task_ok_ask", M.TaskOkAsk, _ok_ask_said, _ok_ask_call, to=lambda body: body.to, ask=True)


@late_router.post(
    "/api/v2/tasks/{tid}/oks",
    **api_v2(
        "Tasks",
        "askOk",
        "Ask a person to OK exactly this content before doing subject (kind:id); carries requirement_id",
        TaskResult,
    ),
)
def task_ask_ok(request: Request, tid: str, body: M.TaskOkAsk, deps: Injected):
    """A bot asks a person to OK exactly this content before it does `subject`. Subjects whose own module asks
    (an email, a letter, an edition...) are asked there, not here. One a company rule covers is refused like any
    ask."""
    if not task_asks.generic(body.subject):
        raise Problem("validation", "This kind of OK is asked where the work is, not here", 422)
    m = _moves(request, deps)
    _ask_words_refused(m, request, tid, body)
    return _checked(m, request, tid, body, "task_ok_ask")


def _ok_use_call(m: _Moves, c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
    requirement_id = params["requirement_id"]
    task_asks.use(c, requirement_id, body.subject, body.content, who.actor)
    task_asks.settle(c, requirement_id, task_rule_gate.warn_on(gate, body.note) or "Done")
    return {"requirement_id": requirement_id}


_says("task_ok_use", M.OkUse, lambda body: [("Done", body.note)], _ok_use_call)


@late_router.post(
    "/api/v2/oks/{requirement_id}/use",
    **api_v2(
        "Tasks",
        "useOk",
        "Use an OK once, for the same subject and exactly the same content, just before the act",
        TaskResult,
    ),
)
def ok_use(request: Request, requirement_id: str, body: M.OkUse, deps: Injected):
    """Whoever asked uses the OK, once, for the same subject and exactly the same content, just before the act."""
    if not task_asks.generic(body.subject):
        raise Problem("validation", "This kind of OK is used where the work is, not here", 422)
    m = _moves(request, deps)
    store = deps.store
    mutate = deps.mutate
    who = request.state.identity
    rc = None
    if body.note:
        with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
            tid = task_asks.task_of(c, requirement_id) if task_asks.grant(c, requirement_id) else None
        rc = _check(m, who, tid, body, "task_ok_use") if tid else None
    params = {"requirement_id": requirement_id}

    def write(c: Any) -> dict[str, Any]:
        task_id = _ok_task(m, c, who, requirement_id)
        return _answer(m, c, who, task_id, **_gated(m, c, who, task_id, body, rc, "task_ok_use", params))

    return _hydrate_result(m, who, body, mutate(request, body, write, durable=True))


@late_router.post(
    "/api/v2/answers/{answer_id}/undo", **api_v2("Tasks", "undoAnswer", "Take an answer back", TaskResult)
)
def answer_undo(request: Request, answer_id: str, body: M.Empty, deps: Injected):
    """Take an answer back: whoever gave it, or any person."""
    m = _moves(request, deps)
    auth = deps.auth
    mutate = deps.mutate

    def write(c: Any) -> dict[str, Any]:
        who = request.state.identity
        found = c.execute(
            "SELECT v.task_id FROM answers a JOIN visits v ON v.id=a.visit_id WHERE a.id=?", (answer_id,)
        ).fetchone()
        if not found:
            raise Problem("not_found", "No such answer", 404)
        auth.task(c, who, found[0], tags=False)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task
        # Undoing a bound or shared OK uses the same identity check as giving it.
        own = task_asks.own_click(who, c)
        bound = c.execute(
            "SELECT 1 FROM answers a JOIN ok_grants g ON g.requirement_id=a.requirement_id WHERE a.id=?",
            (answer_id,),
        ).fetchone()
        if bound and not own:
            raise Problem("ok_not_yours", task_asks.NOT_YOURS, 403)
        H.task_answer_undo(c, who.actor, answer_id, own_click=own)
        return _answer(m, c, who, found[0])

    who = request.state.identity
    return _hydrate_result(m, who, body, mutate(request, body, write))


@late_router.post(
    "/api/v2/approvals/{message_id}/undo",
    **api_v2(
        "Tasks",
        "undoApproval",
        "Take back what a reply to a Human approval counted as (an OK or a send back): only whoever wrote it. The OK waits on them again. 409 task_changed when the task has left that stage: nothing moves back",
        TaskResult,
    ),
)
def approval_undo(request: Request, message_id: str, body: M.Empty, deps: Injected):
    """The replier takes back what their reply to a Human approval counted as (backend/approval_asks.py)."""
    m = _moves(request, deps)
    auth = deps.auth
    mutate = deps.mutate

    def write(c: Any) -> dict[str, Any]:
        who = request.state.identity
        found = c.execute("SELECT task_id FROM approval_replies WHERE message_id=?", (message_id,)).fetchone()
        if not found:
            raise Problem("not_found", approval_asks.NOT_COUNTED_REPLY, 404)
        auth.task(c, who, found[0], tags=False)  # pyright: ignore[reportUnknownMemberType] - untyped Auth.task
        approval_asks.undo(c, who.actor, str(found[0]), message_id)
        return _answer(m, c, who, found[0])

    who = request.state.identity
    return _hydrate_result(m, who, body, mutate(request, body, write))


# ------------------------------------------------------------------ the merge queue
@late_router.post(
    "/api/v2/tasks/{tid}/queue",
    **api_v2(
        "Tasks",
        "queueTask",
        "Queue again: put the PRs GitHub took out of the merge queue (or refused) back in it at their newest commit. The stage owner, the pipeline's manager or any person. 409 task_stage off a stage that queues PRs, task_requirement when nothing was taken out or its checks are running or failing",
        TaskResult,
    ),
)
def task_queue(request: Request, tid: str, body: M.TaskQueue, deps: Injected):
    """Queue again: after GitHub took a PR out of the merge queue (or refused it), put it back at its newest
    commit (backend/item_sources/github.py `requeue`). The stage owner, the pipeline's manager or any person."""

    def call(c: Any, who: Any, task_id: str) -> Any:
        from .item_sources import github as GS

        owed = H.task_requeue(c, who.actor, task_id, body.version)
        prs = [(GS.split_key(e["item_key"]), e["pinned"]) for e in owed]
        answer: dict[str, Any] = {
            "queued": [{"repo": repo, "number": number, "head": head} for (repo, number), head in prs]
        }
        # Nothing queued because a limit holds Queue again: why, and when it may be tried again.
        limited = None if owed else GS.requeue_limit(c, task_id)
        if limited:
            answer["limited"] = limited
        return answer

    return _work(_moves(request, deps), request, tid, body, call)


@late_router.post(
    "/api/v2/tasks/{tid}/release",
    **api_v2(
        "Tasks",
        "releaseTask",
        "Cut the release the task waits for, the way its In a release names (`release_with`: run the release workflow, or create the tag `tag`), through Tico's GitHub App on the next Heartbeat. The stage owner, the pipeline's manager or any person; a bot only once a person signed off before release. 409 task_stage off a stage that waits for a release, task_needs_person with no person's sign-off, task_requirement with no way set, no tag named, nothing merged, already released, or an earlier ask still waiting",
        TaskResult,
    ),
)
def task_release(request: Request, tid: str, body: M.TaskRelease, deps: Injected):
    """Cut the release the task waits for in its Release stage, the way In a release names (`release_with`): Tico
    runs the release workflow or creates the tag through its GitHub App (backend/item_sources/github_release.py).
    The stage owner, the pipeline's manager or any person; a bot only once a person signed off before release."""

    def call(c: Any, who: Any, task_id: str) -> Any:
        owed = H.task_release(c, who.actor, task_id, body.tag, body.version)
        return {"asked": [{"repo": e["item_key"], "how": e["pinned"].rpartition("#")[0]} for e in owed]}

    m = _moves(request, deps)
    _read_releases_first(m, request, tid)
    return _work(m, request, tid, body, call)


def _read_releases_first(m: _Moves, request: Request, tid: str) -> None:
    """Read the releases the task waits on from GitHub before the write, with no transaction held: the repo may
    have published one with the merge since Tico last read them, and then the answer names it instead of asking
    for another (item_sources/github.py `read_releases_now`). Anything that fails here leaves the call as it was."""
    auth = m.deps.auth
    store = m.deps.store
    service = getattr(request.app.state, "github_app", None)
    try:
        if service is None or service.row() is None:
            return
        with cast("AbstractContextManager[sqlite3.Connection]", store.read()) as c:
            task_id = cast(str, auth.resolve_task(c, request.state.identity, tid))  # pyright: ignore[reportUnknownMemberType] - untyped Auth.resolve_task
        from .github import AppGitHub
        from .item_sources import github as GS

        GS.read_releases_now(store, AppGitHub(service), task_id)
    except Exception:  # noqa: BLE001 - the write below answers as it would have
        logging.getLogger("tico.github").info("No releases read before the release of %s", tid, exc_info=True)
