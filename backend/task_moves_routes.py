# pyright: strict
"""The routes that work a task (docs/dev/pipelines-v3-cutover.md, "HTTP"): done, move, owner, snooze, unsnooze, try
again, asks and their answers, OKs bound to what a person was shown (task_asks), and taking an answer back.

Each route calls one task call (`H.task_done`, `H.task_move`, ...) inside the store's write and answers the task as
JSON. None of them writes a task's status, stage or owner: the engine does. A refusal is the engine's
(`task_not_met`, `task_changed`, ...), with what is missing, the commands allowed next and the version.
"""

import json
import logging
from collections.abc import Callable
from datetime import datetime, time, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request

from . import ask_ingest as _ask_ingest
from . import ask_shape
from . import models as M
from . import org_rule_check as _org_rule_check
from . import reach as _reach
from . import setup_live as _setup_live
from . import task_asks as _task_asks
from . import task_caps as _task_caps
from . import task_rule_gate as _task_rule_gate
from . import stage_rules as _stage_rules
from . import task_engine as _task_engine
from . import task_privacy as _task_privacy
from . import task_text_keys as _task_text_keys
from . import thread_api as _thread_api
from .store import H as _H
from .store import Problem
from . import store as _store_module
from .api_contract import QUESTION_REFUSED, api_v2
from .api_answers.tasks import OkPreview, TaskManyResult, TaskMoveResult, TaskResult

# Untyped modules, reached through Any in this strict module.
H: Any = _H
ask_ingest: Any = _ask_ingest
org_rule_check: Any = _org_rule_check
reach: Any = _reach
setup_live: Any = _setup_live
task_asks: Any = _task_asks
task_caps: Any = _task_caps
task_rule_gate: Any = _task_rule_gate
stage_rules: Any = _stage_rules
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
    'An OK approves what it shows and has no choices. To ask a question, ask it: tico task ask <id> --to <person> "<line>", '
    "with the options in its words."
)


def question_words(body: M.TaskAsk) -> str:
    """An older client's question (`answer`) as a ❓'s words: its line first, then why it matters, each choice with
    what happens on it, and the one it recommends. Its title is the line's heading only, so it is left out."""
    parts = [body.line.strip()]
    if body.why and body.why.strip():
        parts.append(body.why.strip())
    details = list(body.details or [])
    picks = [
        f"- {choice.strip()}: {details[n].strip()}"
        if n < len(details) and details[n].strip()
        else f"- {choice.strip()}"
        for n, choice in enumerate(body.choices or [])
    ]
    if body.recommend and body.recommend.strip():
        picks.append(f"I'd pick {body.recommend.strip()}.")
    if picks:
        parts.append("\n".join(picks))
    return "\n\n".join(parts)


def register(
    app: FastAPI,
    auth: Any,
    delegated_identity: Callable[..., Any],
    handoff_preflight: Callable[..., Any],
    mover: Callable[..., Any],
    mutate: Callable[..., Any],
    task_rules: Any,
    store: Any,
    task_view: Callable[..., Any],
) -> None:
    """`task_rules` is the org rule check of a task write (backend/task_rule_gate.py): every route here that carries
    words goes through it (`checked`), and Send anyway replays the same write (`replays`)."""

    def acting(c: Any, caller: Any, body: Any) -> Any:
        """Who the change is made as: the caller, or the person whose request Agent Ops carries (`on_behalf_of`)."""
        ref = getattr(body, "on_behalf_of", None)
        return delegated_identity(c, caller, ref) if ref else caller

    def answer(c: Any, who: Any, task_id: str, **more: Any) -> dict[str, Any]:
        return {"task": task_view(H.task(c, task_id), c, visible_sql=auth.task_sql(c, who), who=who), **more}

    def work(request: Request, tid: str, body: Any, call: Callable[[Any, Any, str], Any]) -> Any:
        """One task call on the task `tid` names, as the caller (or the person they act for), in the store's write.
        `call(c, who, task_id)` makes it and returns what the answer carries besides the task (or None); the answer is
        the task as it is after."""
        caller: Any = request.state.identity

        def write(c: Any) -> dict[str, Any]:
            who = acting(c, caller, body)
            task_id = auth.resolve_task(c, who, tid)
            auth.task(c, who, task_id)
            more: Any = call(c, who, task_id) or {}
            return answer(c, who, task_id, **more)

        return mutate(request, body, write)

    def requirement_on(c: Any, task_id: str, requirement_id: str) -> str:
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
    # `call(c, who, task_id, body, gate, params, ingest)`, where `gate` is the verdict applied (a warning line goes
    # on what the recipient reads: `carry`).
    writes: dict[str, dict[str, Any]] = {}

    def says(
        operation: str,
        model: Any,
        said: Callable[[Any], Any],
        call: Callable[..., Any],
        *,
        to: Callable[[Any], Any] = lambda body: None,
        also: Callable[[Any, Any], Any] | None = None,
        hands_over: bool = False,
        ask: bool = False,
        late: bool = False,
        first: Callable[..., bool] | None = None,
        unchecked: Callable[[Any, Any], bool] | None = None,
    ) -> None:
        """`also(c, params)`: actors the write reaches besides the task's people and `to` (an answer's asker). `late`:
        under rules that only warn, the write goes first and its check right after; its call says where its words went
        (org_rule_check `late_on`). `unchecked(caller, params)`: a write no rule checks at all (a person's own click
        on a page several people approve), so no check, nor its model, runs for it."""
        writes[operation] = {
            "model": model,
            "said": said,
            "call": call,
            "to": to,
            "also": also,
            "hands_over": hands_over,
            "ask": ask,
            "late": late,
            "first": first,
            "unchecked": unchecked,
        }

    def carry(c: Any, who: Any, task_id: str, gate: Any, text: Any, version: Any) -> tuple[Any, Any]:
        """A warned write's words, the line first: on its own text when it has some, else before the task's note.
        Returns (text, version to write with)."""
        if text:
            return task_rule_gate.warn_on(gate, text), version
        return text, task_rule_gate.note_first(c, who, task_id, gate, version, mover(c, who) or None)

    def gated(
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
        spec = writes[operation]
        # Refuses before any hold could keep the write, and a replay of one that must not wait (Send anyway); True
        # for a direct human action the rule gate never holds.
        ungated = bool(spec["first"] and spec["first"](c, who, task_id, body, params or {}, verdict, replaying))
        if unchecked and not ungated:
            # Read as never gated, and no longer so (the page stopped being shared): check it again, from the start.
            raise Problem("task_changed", task_rule_gate.CHANGED, 409, retryable=True)
        if ungated:
            return spec["call"](c, who, task_id, body, None, params or {}, ingest) or {}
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
            also=reached(spec, params),
            hands_over=spec["hands_over"],
            ask=spec["ask"],
        )
        if task_rule_gate.held(gate):
            return org_rule_check.answer(gate)
        out: Any = spec["call"](c, who, task_id, body, gate, params or {}, ingest) or {}
        return {**out, **org_rule_check.answer(gate)}

    def reached(spec: dict[str, Any], params: Any) -> Callable[[Any], Any] | None:
        """The write's `also`, bound to its params: a function of the connection, or None."""
        also = spec["also"]
        return (lambda c: also(c, params or {})) if also else None

    def check(caller: Any, tid: str, body: Any, operation: str, params: Any = None) -> Any:
        """The verdict for this write, outside the store's write."""
        spec = writes[operation]
        return task_rules.check(
            caller,
            tid,
            operation,
            spec["said"](body),
            to=spec["to"](body),
            also=reached(spec, params),
            hands_over=spec["hands_over"],
            late=spec["late"],
            ask=spec["ask"],
        )

    def checked(request: Request, tid: str, body: Any, operation: str, params: Any = None) -> Any:
        """A route's write: checked outside the store's write, then made through its verdict inside it."""
        spec = writes[operation]
        caller = request.state.identity
        if getattr(request.state, "own_rights", False) and getattr(body, "on_behalf_of", None):
            # Agent Ops ends its own task with its own rights: the citation was weighed once (agent_ops_act
            # `ends_own_task`). Without it, neither this write nor its Send anyway, if a rule holds it, lends again.
            body = body.model_copy(update={"on_behalf_of": None})
        skip = bool(spec["unchecked"] and spec["unchecked"](caller, params))
        rc = None if skip else check(caller, tid, body, operation, params)
        return work(
            request,
            tid,
            body,
            lambda c, who, task_id: gated(c, who, task_id, body, rc, operation, params, unchecked=skip),
        )

    def replays() -> None:
        """Send anyway on a held task write: the same write once, as its author, at the version it was checked at
        (`org_rule_check.send` refuses once the task changed), with a newer rule's warning line if any (`gate`)."""

        def replay_of(operation: str) -> tuple[Callable[..., Any], Callable[..., Any]]:
            spec = writes[operation]

            def replay(c: Any, bot: Any, hold: Any, data: Any, ingest: Any, gate: Any = None) -> dict[str, Any]:
                body = spec["model"].model_validate(data["body"])
                who = acting(c, bot, body)
                task_id = auth.resolve_task(c, who, data["task"])
                auth.task(c, who, task_id)
                row = H.task(c, task_id)
                if row and getattr(body, "version", None) is not None:
                    body = body.model_copy(update={"version": row["version"]})
                decided = org_rule_check.decided(gate)
                done = gated(c, who, task_id, body, decided, operation, data.get("params"), replaying=True)
                return answer(c, who, task_id, **done)

            def audience(c: Any, bot: Any, data: Any) -> Any:
                body = spec["model"].model_validate(data["body"])
                row = auth.task(c, bot, auth.resolve_task(c, bot, data["task"]))
                also = reached(spec, data.get("params"))
                return task_rules.audience(c, bot, row, spec["to"](body), also)

            return replay, audience

        for operation in writes:
            replay, audience = replay_of(operation)
            org_rule_check.replayer(operation, audience=audience)(replay)

    # ------------------------------------------------------------------ where it is
    def setup_finished(c: Any, who: Any, task_id: str) -> None:
        """A seat bot's "Set up" task is done once the bot is live, and its template's routines are on by then: go-live
        turned them on, and one made active another way (its Settings switch) gets them here, once."""
        bot = setup_live.require_live(c, task_id)
        onboarding = getattr(app.state, "onboarding", None)
        if bot and onboarding:
            onboarding.arm_routines(c, who, bot)

    def done_call(c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
        setup_finished(c, who, task_id)
        note, version = carry(c, who, task_id, gate, body.note or "", body.version)
        done: dict[str, Any] = H.task_done(c, who.actor, task_id, note, version, mover=mover(c, who) or None) or {}
        # A done note is kept on the answer it gave (answers.answer names it): a late check's warning line goes there.
        answered: str | None = done.get("answer_id")
        if answered:
            org_rule_check.late_on(c, gate, "answer", answer=answered)

    says("task_done", M.TaskDone, lambda body: [("Done", body.note)], done_call, late=True)

    @app.post(
        "/api/v2/tasks/{tid}/done",
        **api_v2(
            "Tasks",
            "doneTask",
            "The work of this stage is finished, with a note. It never pushes past anything: while something else is missing it is refused (409 task_not_met) with what is missing and the commands allowed next. In the last stage the task is Done",
            TaskResult,
        ),
    )
    def task_done(request: Request, tid: str, body: M.TaskDone):
        """The work of this stage is finished. It never pushes past anything: while something else is missing it is
        refused with what is missing and the commands allowed next. In the last stage the task is Done."""
        return checked(request, tid, body, "task_done")

    def move_call(c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
        if body.undo and (body.to_pipeline or body.let_see or str(body.to or "").strip().lower() != "reopen"):
            raise Problem("bad_request", "Undo takes back a close: to is reopen, alone", 422)
        if body.to_pipeline:
            if body.let_see:
                raise Problem(
                    "bad_request", "Letting someone see a task moves it to the next stage: no to_pipeline", 422
                )
            why, version = carry(c, who, task_id, gate, body.why, body.version)
            H.task_move_to(c, who.actor, task_id, body.to_pipeline, body.to, why, version, mover=mover(c, who) or None)
            return
        if not body.to:
            raise Problem("bad_request", "Say where it goes: to (a stage, next, done, closed or reopen)", 422)
        if str(body.to).strip().lower() == "done":
            setup_finished(c, who, task_id)
        why, version = carry(c, who, task_id, gate, body.why, body.version)
        if body.let_see:
            if str(body.to).strip().lower() != "next":
                raise Problem("bad_request", "Letting someone see a task moves it to the next stage: to is next", 422)
            if who.via == "botops" and not who.confirmed:
                # As the readers route: Agent Ops acting for a person changes who sees a task only on their own tap.
                raise Problem("confirm_required", "Letting someone see a private task needs the person's own tap", 403)

            def check(added: list[str]) -> None:
                privacy.require_readers(c, who, task_id, added, task_id)

            H.task_let_see(c, who.actor, task_id, body.let_see, version, mover=mover(c, who) or None, check=check)
            return
        H.task_move(
            c, who.actor, task_id, body.to, why, version, mover=mover(c, who) or None, undo_close=bool(body.undo)
        )

    says("task_move", M.TaskMove, lambda body: [("Why", body.why)], move_call)

    @app.post(
        "/api/v2/tasks/{tid}/move",
        **api_v2(
            "Tasks",
            "moveTask",
            "Move a task: to is next (with a why, past what is not met), done, closed, reopen, or a stage's id or name. With to_pipeline (another pipeline's id or name) it moves there, to the stage to names (its first when left out), keeping its number, label and history; a Done or Closed task lands in that pipeline's Done or Closed. A refusal is 409 with error, detail, missing, next and version (task_turn_running while a bot's turn on it runs)",
            TaskResult,
            description="Within a pipeline, moves between a side stage and another work stage or Done need no why and count no requirements as skipped. Next from a side stage goes to the next main stage, or to Done when there is none.",
        ),
    )
    def task_move(request: Request, tid: str, body: M.TaskMove):
        """Forward (`next`; with a why, past what is not met), back to an earlier stage, `done`, `closed` or `reopen`;
        with `to_pipeline`, to a stage of another pipeline (`to`, its first when left out)."""
        return checked(request, tid, body, "task_move")

    # ------------------------------------------------------------------ many at once
    def many_ids(c: Any, who: Any, body: Any) -> tuple[list[str], list[dict[str, Any]]]:
        """The tasks a write to many names (M.TaskManyOf) as `who` reads them, and those it skips already: an id that
        names nothing they read is counted, never named (it may not be theirs). Past MOVE_CAP it is refused whole."""
        ids: list[str] = []
        skipped: list[dict[str, Any]] = []
        if body.from_ is not None:
            place = body.from_
            pipe = task_engine.pipeline_named(c, who.actor, place.pipeline)
            stage = next(
                (
                    s
                    for s in task_engine.stages(c, pipe["id"])
                    if s["id"] == place.stage or str(s["name"]).lower() == place.stage.lower()
                ),
                None,
            )
            if not stage:
                raise Problem("task_no_such_stage", f"No stage {place.stage} in {pipe['name']}", 409)
            ids = [
                r[0]
                for r in c.execute(
                    f"SELECT id FROM tasks WHERE pipeline_id=? AND stage_id=? AND ({auth.task_sql(c, who)}) "
                    "ORDER BY created_at, id LIMIT ?",
                    (pipe["id"], stage["id"], MOVE_CAP + 1),
                )
            ]
        else:
            for ident in dict.fromkeys(body.ids or []):
                try:
                    ids.append(auth.resolve_task(c, who, ident))
                except Problem as exc:
                    skipped.append({"code": exc.code, "reason": exc.detail})
        if len(ids) > MOVE_CAP:
            raise Problem("too_many", f"A change takes at most {MOVE_CAP} tasks at once", 422, extra={"cap": MOVE_CAP})
        return ids, skipped

    def many(c: Any, who: Any, body: Any, batch: str, one: Callable[[str, Any], bool]) -> dict[str, Any]:
        """One write to many tasks: `one(task_id, version)` makes the single write on each, as it is now (read inside
        this write, so a caller names tasks, not versions), and says whether it changed it. A task that can't is
        skipped with its code and the rest still change. One live `bulk` change for the lot, not one per task.
        Answers what changed and what was skipped; a task the write took out of the caller's sight is only counted."""
        ids, skipped = many_ids(c, who, body)
        seq = c.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0]
        changed: list[str] = []
        unchanged = 0
        token = H.BULK_CALL.set(batch)  # the tasks it skips keep their refusals, counted once
        try:
            for task_id in ids:
                try:
                    auth.task(c, who, task_id)
                except Problem as exc:
                    skipped.append({"code": exc.code, "reason": exc.detail})  # not named: not theirs to read
                    continue
                c.execute("SAVEPOINT tasks_many_one")
                before = len(c.after_commit)
                try:
                    current: Any = H.task(c, task_id)
                    done = one(task_id, current["version"] if current else None)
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
                f"SELECT id FROM tasks WHERE id IN (SELECT value FROM json_each(?)) AND ({auth.task_sql(c, who)})",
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

    @app.post(
        "/api/v2/tasks/move",
        **api_v2(
            "Tasks",
            "moveTasks",
            "Move many tasks: ids, or from {pipeline, stage} for every open task there; to_pipeline and to (its first "
            "stage when left out), or to alone (next, done, closed, reopen or a stage, each in its own pipeline); why (a "
            "bot's is required). Each moves as one move does; one that cannot is skipped with its code "
            "(task_turn_running, task_stage_full, task_not_met, not_found, ...) and the rest still move. At most 500 tasks",
            TaskMoveResult,
        ),
    )
    def tasks_move(request: Request, body: M.TaskMoveMany):
        """Move many tasks: the tasks `ids` names, or every open task in the stage `from` names. With `to_pipeline`, to
        its stage `to`, each as a single move there would (H.task_move_to); without, each in its own pipeline as a
        single move's `to` says (next, done, closed, reopen or a stage). One that can't move is skipped with its code
        (a bot's turn running on it, no room, what its stage still needs, not one the caller reads) and the rest still
        move. A bot says why. One live `bulk` change for the lot, not one per task."""
        caller: Any = request.state.identity
        auth.domain(caller)
        if H.is_bot(caller.actor) and not (body.why or "").strip():
            raise Problem("task_why", "Say why you move them", 422)
        batch = H.new_id()
        said = [("Why", body.why or "")]

        def readable(c: Any, who: Any) -> list[str]:
            """The named tasks `who` reads: one they don't is skipped by the move, so it names no rule audience and
            gets no refusal record."""
            ids, _ = many_ids(c, who, body)
            out: list[str] = []
            for task_id in ids:
                try:
                    auth.task(c, who, task_id)
                except Problem:
                    continue
                out.append(task_id)
            return out

        if body.why and task_text_keys.found(body.why):
            with store.read() as c:
                selected = readable(c, acting(c, caller, body))
            task_text_keys.refuse_text(store, str(caller.actor), selected, {"why": body.why})

        def reached(c: Any) -> list[tuple[Any, list[str]]]:
            out: list[tuple[Any, list[str]]] = []
            for task_id in readable(c, acting(c, caller, body)):
                row: Any = H.task(c, task_id)
                if row:
                    out.append((row, [a for a in (row["owner_id"], row["requester_id"]) if a]))
            return out

        def reach(c: Any) -> list[str]:
            return list(dict.fromkeys(a for _, people in reached(c) for a in people))

        def private_to(c: Any) -> dict[str, list[str]]:
            tasks = reached(c)
            seen = {a for row, people in tasks if not H.task_private(c, row) for a in people}
            hidden = {
                row["id"]: [a for a in people if a not in seen] for row, people in tasks if H.task_private(c, row)
            }
            return {tid: people for tid, people in hidden.items() if people}

        verdict = task_rules.check_words(caller, "task_move", said, reach)

        def write(c: Any) -> dict[str, Any]:
            who = acting(c, caller, body)
            gate = task_rules.apply_words(c, caller, verdict, said, reach, private_to=private_to)
            if task_rule_gate.held(gate):
                # Nothing moved: the answer keeps its shape, with the hold beside it.
                return {"batch_id": batch, "moved": [], "moved_unseen": 0, "skipped": [], **org_rule_check.answer(gate)}
            why = task_rule_gate.warn_on(gate, body.why or "") if gate and gate.get("warn") else body.why
            moves = mover(c, who) or None

            def one(task_id: str, version: Any) -> bool:
                if body.to_pipeline:
                    H.task_move_to(
                        c, who.actor, task_id, body.to_pipeline, body.to, why, version, mover=moves, batch=batch
                    )
                    return True
                if str(body.to).strip().lower() == "done":
                    setup_finished(c, who, task_id)
                after: Any = H.task_move(c, who.actor, task_id, body.to, why, version, mover=moves)
                # A move to where the task already is changes nothing (the engine leaves it as it is).
                return not after or after.get("version") != version

            out = many(c, who, body, batch, one)
            return {
                "batch_id": batch,
                "moved": out["changed"],
                "moved_unseen": out["changed_unseen"],
                "skipped": out["skipped"],
                **org_rule_check.answer(gate),
            }

        return mutate(request, body, write)

    def people_many(request: Request, body: Any, operation: str, said: Any, new_owner: Any, one: Callable[..., bool]):
        """A write to many tasks that only a person makes, or a bot for a person (`on_behalf_of`): a bot acting alone
        reassigns or snoozes one task at a time, through the checks that single write has. What it says (`said`) is
        checked once against the company's rules for all the people it reaches (each task's owner and requester, and
        `new_owner`), outside the write, as `POST /api/v2/task-bulk` checks it; held, nothing changes, and warned,
        each task's why carries the line. `one(c, who, task_id, version, why)` is the single write."""
        caller: Any = request.state.identity
        auth.domain(caller)
        batch = H.new_id()

        def reach(c: Any) -> list[str]:
            who = acting(c, caller, body)
            ids, _ = many_ids(c, who, body)
            people = [task_rules.rule_target(c, caller, new_owner)] if new_owner else []
            for task_id in ids:
                row: Any = H.task(c, task_id)
                if row:
                    people += [row["owner_id"], row["requester_id"]]
            return list(dict.fromkeys(a for a in people if a))

        verdict = task_rules.check_words(caller, operation, said, reach)

        def write(c: Any) -> dict[str, Any]:
            who = acting(c, caller, body)
            if not H.is_human(who.actor):
                raise Problem("forbidden", "A bot changes these one task at a time; a person changes many at once", 403)
            gate = task_rules.apply_words(c, caller, verdict, said, reach)
            if task_rule_gate.held(gate):
                return org_rule_check.answer(gate)
            why = task_rule_gate.warn_on(gate, body.why) if gate and gate.get("warn") else body.why
            out = many(c, who, body, batch, lambda task_id, version: one(c, who, task_id, version, why))
            return {**out, **org_rule_check.answer(gate)}

        return mutate(request, body, write)

    @app.post(
        "/api/v2/tasks/owner",
        **api_v2(
            "Tasks",
            "reassignTasks",
            "Give many tasks to one owner for their stage: ids, or from {pipeline, stage} for every open task there; "
            "owner and why. Each is given as one reassign is; one that can't be is skipped with its code and the rest "
            "still change. A person's, or a bot's for a person (on_behalf_of). At most 500 tasks",
            TaskManyResult,
        ),
    )
    def tasks_owner(request: Request, body: M.TaskOwnerMany):
        def one(c: Any, who: Any, task_id: str, version: Any, why: Any) -> bool:
            before: Any = H.task(c, task_id)
            reassign(c, who, task_id, M.TaskOwner(owner=body.owner, why=why, version=version))
            after: Any = H.task(c, task_id)
            return bool(after and before and after["owner_id"] != before["owner_id"])

        return people_many(request, body, "task_owner", [("Why", body.why)], body.owner, one)

    @app.post(
        "/api/v2/tasks/snooze",
        **api_v2(
            "Tasks",
            "snoozeTasks",
            "Snooze many tasks in their stages: ids, or from {pipeline, stage} for every open task there; until (a date "
            "to come; none is On ice) and why. Each is snoozed as one snooze is; one that can't be is skipped with its "
            "code and the rest still change. A person's, or a bot's for a person (on_behalf_of). At most 500 tasks",
            TaskManyResult,
        ),
    )
    def tasks_snooze(request: Request, body: M.TaskSnoozeMany):
        until = parse_until(body.until)  # a bad date is refused before anything is checked

        def one(c: Any, who: Any, task_id: str, version: Any, why: Any) -> bool:
            setup_live.refuse_snooze_once_live(c, task_id)  # a seat's setup task waits for its go-live
            H.task_snooze(c, who.actor, task_id, why, until, version, mover=mover(c, who) or None)
            return True

        return people_many(request, body, "task_snooze", [("Why", body.why)], None, one)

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

    def reassign(c: Any, who: Any, task_id: str, body: Any, ingest: Any = None) -> Any:
        """H.task_reassign, with the checks a hand-over makes before it: the new owner is someone the caller may give
        work to and reach, within the caller's task cap for them, and ask ingest's verdict on a bot handing its own
        task to a person."""
        row = H.task(c, task_id)
        if not row:
            raise Problem("not_found", "No such task", 404)
        target = auth.target(c, who, body.owner, need="write")
        if target == row["owner_id"]:
            return None
        auth.require_bot_contact(c, who, target, task_id=task_id, kind="task")
        reach.check(c, who, target, "task", task_id=task_id)
        task_caps.check(c, who.actor, target)
        gate = None
        if ingest and ingest["person"] == target and row["owner_id"] == who.actor:
            gate = ask_ingest.apply(c, ingest)
            ask_ingest.record(c, ingest, gate, task_id)
            if gate["acts"]:
                return ask_ingest.reply(gate)  # the bot keeps the task: its ask joins one the person has
        elif ingest:
            ask_ingest.skipped(c, ingest, "not_applied")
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
        return ask_ingest.reply(gate) if gate else None

    def owner_ingest(caller: Any, tid: str, body: Any) -> Any:
        """Ask ingest for a bot handing its own task to a person, judged outside the write like a task filed for them."""
        if not ask_ingest.gated(caller, auth.settings.assistant_bot):
            return None
        with store.read() as c:
            try:
                row = auth.task(c, caller, auth.resolve_task(c, caller, tid))
            except Problem:
                return None
        if row["owner_id"] != caller.actor:
            return None
        return handoff_preflight(caller, row, body.owner, body.why)

    def owner_call(c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
        # A warned hand-off's line goes on its why, or with none before the task's note (kept whole).
        why, version = carry(c, who, task_id, gate, body.why, body.version)
        return reassign(c, who, task_id, body.model_copy(update={"why": why, "version": version}), ingest)

    says(
        "task_owner",
        M.TaskOwner,
        lambda body: [("Why", body.why)],
        owner_call,
        to=lambda body: body.owner,
        hands_over=True,
    )

    @app.post(
        "/api/v2/tasks/{tid}/owner",
        **api_v2("Tasks", "reassignTask", "Give the task to another owner for this stage, with a why", TaskResult),
    )
    def task_owner(request: Request, tid: str, body: M.TaskOwner):
        """Give the task to another owner for this stage."""
        caller = request.state.identity
        rc = check(caller, tid, body, "task_owner")
        ingest = None if org_rule_check.holds(rc) else owner_ingest(caller, tid, body)

        def call(c: Any, who: Any, task_id: str) -> Any:
            return gated(c, who, task_id, body, rc, "task_owner", ingest=ingest)

        return ask_ingest.judged(store, [ingest] if ingest else [], lambda: work(request, tid, body, call))

    # ------------------------------------------------------------------ set aside, hand back
    def customer_wait(c: Any, who: Any, task_id: str, body: M.TaskSnooze) -> tuple[str, str, int] | None:
        if not body.wait_thread_id or not body.wait_sender:
            return None
        missing = Problem("not_found", "Outbound message not found in that thread", 404)
        bot = H.is_bot(who.actor)
        if bot:
            task = H.task(c, task_id)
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

    def snooze_call(c: Any, who: Any, task_id: str, body: M.TaskSnooze, gate: Any, params: Any, ingest: Any) -> Any:
        setup_live.refuse_snooze_once_live(c, task_id)  # a seat's setup task waits for its go-live, not after it
        wait = customer_wait(c, who, task_id, body)
        why, version = carry(c, who, task_id, gate, body.why, body.version)
        until = parse_until(body.until)
        done = H.task_snooze(
            c, who.actor, task_id, why, until, version, mover=mover(c, who) or None, customer_wait=wait
        )
        return {"note": done["note"]} if done.get("note") else None

    def snooze_first(
        c: Any, who: Any, task_id: str, body: M.TaskSnooze, params: Any, verdict: Any, replaying: bool
    ) -> bool:
        if not replaying and org_rule_check.holds(verdict):
            customer_wait(c, who, task_id, body)  # a hold can save the request for replay before snooze_call runs
        return False

    says("task_snooze", M.TaskSnooze, lambda body: [("Why", body.why)], snooze_call, first=snooze_first)

    @app.post(
        "/api/v2/tasks/{tid}/snooze",
        **api_v2(
            "Tasks",
            "snoozeTask",
            "Set a task aside in its stage, with a why, until `until` (an ISO-8601 date or date-time) or with none (on ice). With a root outside thread, sender, and outbound anchor, a reply can end the snooze before its fallback date",
            TaskResult,
        ),
    )
    def task_snooze(request: Request, tid: str, body: M.TaskSnooze):
        """Set a task aside in its stage until a date, or with none."""
        until = parse_until(body.until)  # a bad date is refused before anything is checked
        if not body.wait_thread_id:
            snooze_rules(request, tid, body, until)
        return checked(request, tid, body, "task_snooze")

    def snooze_rules(request: Request, tid: str, body: Any, until: Any) -> None:
        """The stage rules on a bot's snooze with a Jev question (Snooze only for a real wait), asked once for all of
        them, outside the store's write (stage_rules.judge_snooze). A Block is written on the task's history, naming
        the rule, and the snooze is refused with its reason. Jev off or failing lets the snooze go."""
        caller = request.state.identity
        if not H.is_bot(caller.actor) or getattr(body, "on_behalf_of", None):
            return  # a person's snooze, or one made for a person, is not judged
        with store.read() as c:
            try:
                task_id = auth.resolve_task(c, caller, tid)
                row = auth.task(c, caller, task_id)
            except Problem:
                return  # the write itself says what is wrong
            row = H.task(c, task_id) or row
            if row.get("status") != "open":
                return
            found, asked = stage_rules.snooze_rules(c, row, caller.actor, body.why or "", until)
        found = found or stage_rules.ask_snooze(row, body.why or "", until, asked, store=store)
        if not found:
            return
        rule, line = found
        with store.transaction() as c:
            stage_rules.record(c, task_id, rule, line, caller.actor, data={"why": body.why or "", "until": until or ""})
        # The bot is told what to do instead, at this version: depend on the task it waits for, or ask the person.
        extra = {"next": task_engine._then(row, "depends", "ask"), "version": row.get("version")}
        raise Problem("task_stage_rule", task_engine.refusal_line(rule, line), 409, extra=extra)

    def unsnooze_call(c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
        H.task_unsnooze(c, who.actor, task_id, task_rule_gate.warn_on(gate, body.why))

    says("task_unsnooze", M.TaskWhy, lambda body: [("Why", body.why)], unsnooze_call)

    @app.post(
        "/api/v2/tasks/{tid}/unsnooze", **api_v2("Tasks", "unsnoozeTask", "Bring a snoozed task back now", TaskResult)
    )
    def task_unsnooze(request: Request, tid: str, body: M.TaskWhy):
        """Bring a snoozed task back now."""
        return checked(request, tid, body, "task_unsnooze")

    def try_again_call(c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
        H.task_try_again(c, who.actor, task_id, task_rule_gate.warn_on(gate, body.why), mover=mover(c, who) or None)

    says("task_try_again", M.TaskWhy, lambda body: [("Why", body.why)], try_again_call)

    @app.post(
        "/api/v2/tasks/{tid}/try-again",
        **api_v2(
            "Tasks",
            "tryTaskAgain",
            "A person hands a task that reached them back to its owner, with the count at zero",
            TaskResult,
        ),
    )
    def task_try_again(request: Request, tid: str, body: M.TaskWhy):
        """A person hands a task that reached them back to its owner, with the count at zero."""
        who = request.state.identity
        if who.role == "bot" or who.task_actor:
            raise Problem("forbidden", "A person hands a task back to its owner", 403)
        return checked(request, tid, body, "task_try_again")

    # ------------------------------------------------------------------ asks
    def ask_said(body: Any) -> list[tuple[str, Any]]:
        """What the rule check reads of an ask: its line and what it shows. One call reads all of it."""
        return [("Ask", body.line), ("Shows", "\n".join(body.show or []))]

    def ask_shape_refused(request: Request, tid: str, body: M.TaskAsk | M.TaskOkAsk) -> None:
        """A bot's ask to a person whose line is not shaped as one (backend/ask_shape.py) is refused before the rule
        check's call, and nothing is written but the refusal (rule `task_ask_shape`: fixed by rewriting, never counted
        toward quarantine). What an OK shows is the engine's to check (task_engine.shows_a_file)."""
        caller: Any = request.state.identity
        if caller.role != "bot":
            return
        with store.read() as c:
            target = H.resolve_actor(c, body.to) or ""
            if not H.is_human(target):
                return
        if detail := ask_shape.line_refusal(body.line):
            work(
                request,
                tid,
                body,
                lambda c, who, task_id: H.refuse(c, who.actor, "task_ask_shape", detail, task=task_id),
            )

    def ask_call(c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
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
        if gate and gate.get("late"):
            saved: dict[str, Any] = H.task(c, task_id) or {}
            org_rule_check.late_on(c, gate, "task_note", task=task_id, note=saved.get("note") or "")
        return {"requirement_id": made.get("requirement_id")}

    says("task_ask", M.TaskAsk, ask_said, ask_call, to=lambda body: body.to, ask=True, late=True)

    @app.post(
        "/api/v2/tasks/{tid}/asks",
        **api_v2(
            "Tasks",
            "askOnTask",
            "Ask a person on the task for an OK of what it shows, in one sentence. The task stays in its stage until they answer; carries requirement_id. A question is a message marked ❓ (POST /api/v2/tasks/{tid}/questions)",
            TaskResult,
            responses={"409": QUESTION_REFUSED},
        ),
    )
    def task_ask(request: Request, tid: str, body: M.TaskAsk):
        """Ask a person on the task for an OK of what it shows, in one sentence (C19). A bot's ask a company rule covers
        is refused with the rule's words (docs/dev/pipelines-v3.md, "How a rule stops the next one"). A bot's ask to a
        person has a short first line that stands on its own and shows only what the person can open
        (backend/ask_shape.py): refused before any check otherwise. A question (`answer`) is a message marked ❓: it is
        asked as one (POST /api/v2/tasks/{tid}/questions, backend/question_marks.py), with the parts an older client
        sends as words in it (`question_words`), so a computer's `tico` from before ❓ marks still asks."""
        if body.kind == "answer":
            text = question_words(body)
            return request.app.state.task_question(request, tid, M.Question(to=body.to, text=text))
        if body.choices or body.details or body.recommend:
            raise Problem("validation", OK_NO_CHOICES, 422)
        ask_shape_refused(request, tid, body)
        return checked(request, tid, body, "task_ask")

    def withdraw_call(c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
        requirement = requirement_on(c, task_id, params["requirement_id"])
        H.task_withdraw_ask(
            c, who.actor, requirement, task_rule_gate.warn_on(gate, body.why), mover=mover(c, who) or None
        )

    says("task_withdraw_ask", M.TaskWhy, lambda body: [("Why", body.why)], withdraw_call)

    @app.delete(
        "/api/v2/tasks/{tid}/asks/{requirement_id}",
        **api_v2("Tasks", "withdrawAsk", "Take back an ask that was added to the task", TaskResult),
    )
    def task_withdraw_ask(request: Request, tid: str, requirement_id: str, body: M.TaskWhy | None = None):
        """Take back an ask that was added to the task."""
        body = body or M.TaskWhy()
        return checked(request, tid, body, "task_withdraw_ask", {"requirement_id": requirement_id})

    def answer_said(body: Any) -> list[tuple[str, Any]]:
        return [("Note", body.note)]

    def answer_first(c: Any, who: Any, task_id: str, body: Any, params: Any, verdict: Any, replaying: bool) -> bool:
        """An OK, or any answer on a page several people approve, is the person's own click: refused before the rule
        check could hold it as a write to send later. A page several people approve is settled by its first answer,
        in this write: an approver's own click is a direct human action, which no rule gates (True: the write skips
        the rule gate), and Send anyway never replays a person's answer to one."""
        asked = requirement_on(c, task_id, params["requirement_id"])
        refused = task_asks.refuses_ok_by(c, who, asked, body.value, task_id=task_id)
        if refused:
            raise Problem("ok_not_yours", refused, 403)
        if not task_asks.shared_page(c, asked):
            return False
        if replaying and str(getattr(who, "actor", "")).startswith("human:"):
            # A person's decision is settled in its own write; an agent's read of new commits goes the rule path.
            raise Problem("task_requirement", task_asks.SHARED_NOT_HELD, 409)
        return task_asks.own_click(who)

    def answer_call(c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
        from . import files

        def page_reader(refs: list[str]) -> bool:
            return files.page_refs_readable(c, auth, who, refs)  # pyright: ignore[reportUnknownMemberType]

        asked = requirement_on(c, task_id, params["requirement_id"])
        # A warned answer carries the line in its own notes, with or without a note of its own: answering never needs
        # the right to edit the task.
        note = task_rule_gate.warn_on(gate, body.note) if body.note else org_rule_check.warn_line(gate) or body.note
        done = H.task_answer(
            c,
            who.actor,
            task_id,
            asked,
            body.value,
            note,
            body.version,
            own_click=task_asks.own_click(who),
            page_version=body.page_version,
            visit_id=body.visit_id,
            keyed=True,
            page_reader=page_reader,
        )
        return {"answer_id": done.get("answer_id")}

    def asker(c: Any, params: dict[str, Any]) -> list[str]:
        """Whoever asked what an answer answers: the answer reaches them too."""
        found: Any = c.execute(
            "SELECT added_by_id FROM requirements WHERE id=?", (params.get("requirement_id"),)
        ).fetchone()
        return [found[0]] if found and found[0] else []

    def answer_unchecked(who: Any, params: Any) -> bool:
        """A person's own click on a page several people approve: never gated (`answer_first`), so never checked."""
        if not task_asks.own_click(who):
            return False
        with store.read() as c:
            return task_asks.shared_page(c, params["requirement_id"])

    says(
        "task_ask_answer",
        M.TaskAskAnswer,
        answer_said,
        answer_call,
        also=asker,
        first=answer_first,
        unchecked=answer_unchecked,
    )

    @app.post(
        "/api/v2/tasks/{tid}/asks/{requirement_id}/answer",
        **api_v2(
            "Tasks",
            "answerAsk",
            "Answer an OK: ok, or no (send it back, with a note); carries answer_id",
            TaskResult,
        ),
    )
    def task_answer(request: Request, tid: str, requirement_id: str, body: M.TaskAskAnswer):
        """OK, or send back (`no` with a note). A requirement of the stage is answered here too."""
        return checked(request, tid, body, "task_ask_answer", {"requirement_id": requirement_id})

    @app.post(
        "/api/v2/tasks/{tid}/pages",
        **api_v2(
            "Tasks",
            "attachTaskPage",
            "Attach a page to a page requirement: the Decision model checks it, then a named person OKs that version; carries page",
            TaskResult,
        ),
    )
    def task_page_attach(request: Request, tid: str, body: M.TaskPageAttach):
        """Attach a page to a page requirement of the task's stage: Jev checks it, then a person OKs it if one is
        named. Attaching again replaces the page."""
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
            if (
                requirement
                and task_requirements.document_of(requirement)
                and not page_links.may_write(c, auth, who, row)
            ):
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

        return work(request, tid, body, call)

    @app.get("/api/v2/tasks/{tid}/asks/{requirement_id}/rounds")
    def task_page_rounds(request: Request, tid: str, requirement_id: str):
        """A page requirement's rounds on this task, oldest first (backend/page_rounds.py): each version, what the bot
        said with it, Jev's verdict and each answer to it. The decision view's right side and review history."""
        from . import page_rounds

        who = request.state.identity
        with store.read() as c:
            task_id = auth.resolve_task(c, who, tid)
            auth.task(c, who, task_id)
            return {
                "rounds": page_rounds.rounds(c, task_id, requirement_id),
                "notices": page_rounds.notices(c, task_id, requirement_id),
            }

    @app.post(
        "/api/v2/tasks/{tid}/asks/{requirement_id}/give",
        **api_v2(
            "Tasks",
            "giveAsk",
            "Give an ask to another person: it leaves your Needs you and goes to theirs",
            TaskResult,
        ),
    )
    def task_give(request: Request, tid: str, requirement_id: str, body: M.TaskAskGive):
        """Give an ask to another person: it leaves your list and goes to theirs."""

        def call(c: Any, who: Any, task_id: str) -> Any:
            H.task_give(c, who.actor, task_id, requirement_on(c, task_id, requirement_id), body.to, body.version)

        return work(request, tid, body, call)

    @app.post("/api/v2/tasks/{tid}/asks/{requirement_id}/thumbs", include_in_schema=False)
    def retired_ask_thumbs(tid: str, requirement_id: str):
        """Asks no longer take a thumbs up or down. A CLI or MCP install from before the removal still sends
        `tico task thumbs` / `tico_task_thumbs` here: it gets a plain 410 saying so, not a bare 404. Remove this
        route once those versions leave the supported window."""
        raise Problem("removed", THUMBS_REMOVED, 410)

    # ------------------------------------------------------------------ OKs bound to what was shown (task_asks)
    def ok_task(c: Any, who: Any, requirement_id: str) -> str:
        """The task an OK is on, when the caller may read it. 404 otherwise, alike for one that is not there."""
        task_id = task_asks.task_of(c, requirement_id) if task_asks.grant(c, requirement_id) else None
        if not task_id:
            raise Problem("not_found", "No such OK", 404)
        try:
            auth.task(c, who, task_id)
        except Problem:
            raise Problem("not_found", "No such OK", 404) from None
        return task_id

    @app.get(
        "/api/v2/oks/{requirement_id}",
        **api_v2(
            "Tasks",
            "previewOk",
            "What an OK is for, exactly as asked, with the shown_hash its OK sends back",
            OkPreview,
        ),
    )
    def ok_preview(request: Request, requirement_id: str):
        """What an OK is for, exactly as it was asked, with the `shown_hash` to send back with the OK. Opened by a
        person in their own session, it records that they were shown it."""
        who = request.state.identity
        with store.transaction() as c:
            task_id = ok_task(c, who, requirement_id)
            if not task_asks.may_see(c, auth, who, requirement_id):
                # The subject's own reader check: reading the task an OK is on never widens who sees what it is for.
                raise Problem("not_found", "No such OK", 404)
            shown = task_asks.preview(c, who.actor, requirement_id, own_click=task_asks.own_click(who))
            return {**shown, "task_id": task_id}

    @app.post(
        "/api/v2/tasks/{tid}/asks/{requirement_id}/ok",
        **api_v2(
            "Tasks",
            "giveOk",
            "OK exactly what you were shown, by your own click: only the person asked, never a bot or anyone acting for them",
            TaskResult,
        ),
    )
    def task_give_ok(request: Request, tid: str, requirement_id: str, body: M.TaskOkGive):
        """The person it is asked of OKs exactly what they were shown, by their own click. Never a bot, a token, the
        Assistant or anyone acting for them; never content that changed since they opened it."""
        who = request.state.identity
        ctx = task_asks.Context(auth, auth.settings, who, app)

        def write(c: Any) -> dict[str, Any]:
            task_id = auth.resolve_task(c, who, tid)
            auth.task(c, who, task_id)
            if task_asks.task_of(c, requirement_id) != task_id or not task_asks.grant(c, requirement_id):
                raise Problem("not_found", "No such OK on this task", 404)
            answer_id = task_asks.give_ok(
                c, who.actor, requirement_id, body.shown_hash, own_click=task_asks.own_click(who), ctx=ctx
            )
            return answer(c, who, task_id, requirement_id=requirement_id, answer_id=answer_id)

        out = mutate(request, body, write, durable=True)
        for after in ctx.after:
            after()
        return out

    def ok_ask_said(body: Any) -> list[tuple[str, Any]]:
        content = json.dumps(body.content, sort_keys=True, default=str) if body.content is not None else ""
        return [("Ask", body.line), ("Shows", "\n".join(body.show or [])), ("Content", content)]

    def ok_ask_call(c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
        from . import lifecycle as _lifecycle
        from . import task_engine

        lifecycle: Any = _lifecycle
        lifecycle.refuse_send(c, who, H.resolve_actor(c, body.to) or body.to, what="an ask for an OK")
        row = H.task(c, task_id)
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

    says("task_ok_ask", M.TaskOkAsk, ok_ask_said, ok_ask_call, to=lambda body: body.to, ask=True)

    @app.post(
        "/api/v2/tasks/{tid}/oks",
        **api_v2(
            "Tasks",
            "askOk",
            "Ask a person to OK exactly this content before doing subject (kind:id); carries requirement_id",
            TaskResult,
        ),
    )
    def task_ask_ok(request: Request, tid: str, body: M.TaskOkAsk):
        """A bot asks a person to OK exactly this content before it does `subject`. Subjects whose own module asks
        (an email, a letter, an edition...) are asked there, not here. One a company rule covers is refused like any
        ask."""
        if not task_asks.generic(body.subject):
            raise Problem("validation", "This kind of OK is asked where the work is, not here", 422)
        ask_shape_refused(request, tid, body)
        return checked(request, tid, body, "task_ok_ask")

    def ok_use_call(c: Any, who: Any, task_id: str, body: Any, gate: Any, params: Any, ingest: Any) -> Any:
        requirement_id = params["requirement_id"]
        task_asks.use(c, requirement_id, body.subject, body.content, who.actor)
        task_asks.settle(c, requirement_id, task_rule_gate.warn_on(gate, body.note) or "Done")
        return {"requirement_id": requirement_id}

    says("task_ok_use", M.OkUse, lambda body: [("Done", body.note)], ok_use_call)

    @app.post(
        "/api/v2/oks/{requirement_id}/use",
        **api_v2(
            "Tasks",
            "useOk",
            "Use an OK once, for the same subject and exactly the same content, just before the act",
            TaskResult,
        ),
    )
    def ok_use(request: Request, requirement_id: str, body: M.OkUse):
        """Whoever asked uses the OK, once, for the same subject and exactly the same content, just before the act."""
        if not task_asks.generic(body.subject):
            raise Problem("validation", "This kind of OK is used where the work is, not here", 422)
        who = request.state.identity
        rc = None
        if body.note:
            with store.read() as c:
                tid = task_asks.task_of(c, requirement_id) if task_asks.grant(c, requirement_id) else None
            rc = check(who, tid, body, "task_ok_use") if tid else None
        params = {"requirement_id": requirement_id}

        def write(c: Any) -> dict[str, Any]:
            task_id = ok_task(c, who, requirement_id)
            return answer(c, who, task_id, **gated(c, who, task_id, body, rc, "task_ok_use", params))

        return mutate(request, body, write, durable=True)

    @app.post("/api/v2/answers/{answer_id}/undo", **api_v2("Tasks", "undoAnswer", "Take an answer back", TaskResult))
    def answer_undo(request: Request, answer_id: str, body: M.Empty):
        """Take an answer back: whoever gave it, or any person."""

        def write(c: Any) -> dict[str, Any]:
            who = request.state.identity
            found = c.execute(
                "SELECT v.task_id FROM answers a JOIN visits v ON v.id=a.visit_id WHERE a.id=?", (answer_id,)
            ).fetchone()
            if not found:
                raise Problem("not_found", "No such answer", 404)
            auth.task(c, who, found[0])
            # An undo that touches a bound OK (the OK or its send back) is the person's own click: never the
            # Assistant's, Agent Ops' or a token's.
            bound = c.execute(
                "SELECT 1 FROM answers a JOIN ok_grants g ON g.requirement_id=a.requirement_id WHERE a.id=?",
                (answer_id,),
            ).fetchone()
            if bound and not task_asks.own_click(who):
                raise Problem("ok_not_yours", task_asks.NOT_YOURS, 403)
            H.task_answer_undo(c, who.actor, answer_id, own_click=task_asks.own_click(who))
            return answer(c, who, found[0])

        return mutate(request, body, write)

    # ------------------------------------------------------------------ the merge queue
    @app.post(
        "/api/v2/tasks/{tid}/queue",
        **api_v2(
            "Tasks",
            "queueTask",
            "Queue again: put the PRs GitHub took out of the merge queue (or refused) back in it at their newest commit. The stage owner, the pipeline's manager or any person. 409 task_stage off a stage that queues PRs, task_requirement when nothing was taken out or its checks are running or failing",
            TaskResult,
        ),
    )
    def task_queue(request: Request, tid: str, body: M.TaskQueue):
        """Queue again: after GitHub took a PR out of the merge queue (or refused it), put it back at its newest
        commit (backend/item_sources/github.py `requeue`). The stage owner, the pipeline's manager or any person."""

        def call(c: Any, who: Any, task_id: str) -> Any:
            from .item_sources import github as GS

            owed = H.task_requeue(c, who.actor, task_id, body.version)
            prs = [(GS.split_key(e["item_key"]), e["pinned"]) for e in owed]
            return {"queued": [{"repo": repo, "number": number, "head": head} for (repo, number), head in prs]}

        return work(request, tid, body, call)

    @app.post(
        "/api/v2/tasks/{tid}/release",
        **api_v2(
            "Tasks",
            "releaseTask",
            "Cut the release the task waits for, the way its In a release names (`release_with`: run the release workflow, or create the tag `tag`), through Tico's GitHub App on the next Heartbeat. The stage owner, the pipeline's manager or any person; a bot only once a person signed off before release. 409 task_stage off a stage that waits for a release, task_needs_person with no person's sign-off, task_requirement with no way set, no tag named, nothing merged, already released, or an earlier ask still waiting",
            TaskResult,
        ),
    )
    def task_release(request: Request, tid: str, body: M.TaskRelease):
        """Cut the release the task waits for in its Release stage, the way In a release names (`release_with`): Tico
        runs the release workflow or creates the tag through its GitHub App (backend/item_sources/github_release.py).
        The stage owner, the pipeline's manager or any person; a bot only once a person signed off before release."""

        def call(c: Any, who: Any, task_id: str) -> Any:
            owed = H.task_release(c, who.actor, task_id, body.tag, body.version)
            return {"asked": [{"repo": e["item_key"], "how": e["pinned"].rpartition("#")[0]} for e in owed]}

        read_releases_first(request, tid)
        return work(request, tid, body, call)

    def read_releases_first(request: Request, tid: str) -> None:
        """Read the releases the task waits on from GitHub before the write, with no transaction held: the repo may
        have published one with the merge since Tico last read them, and then the answer names it instead of asking
        for another (item_sources/github.py `read_releases_now`). Anything that fails here leaves the call as it was."""
        service = getattr(request.app.state, "github_app", None)
        try:
            if service is None or service.row() is None:
                return
            with store.read() as c:
                task_id = auth.resolve_task(c, request.state.identity, tid)
            from .github import AppGitHub
            from .item_sources import github as GS

            GS.read_releases_now(store, AppGitHub(service), task_id)
        except Exception:  # noqa: BLE001 - the write below answers as it would have
            logging.getLogger("tico.github").info("No releases read before the release of %s", tid, exc_info=True)

    replays()
