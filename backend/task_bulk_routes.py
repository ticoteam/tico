"""Bulk task routes: one change to many tasks (people only), and task run-now."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import Any

from .store import H
from . import models as M
from .store import Problem
from fastapi import Request
import json
from . import task_privacy as privacy
from .store import refused
from . import org_rule_check, task_engine, task_rule_gate, task_text_keys
from .api_contract import api_v2
from .api_answers.tasks import TaskBulkResult
from . import api_routing
from .deps import Injected


@dataclass(frozen=True)
class Services:
    mover: Callable[..., Any]
    task_filters: Callable[..., Any]
    task_idents: Callable[..., Any]
    task_view: Callable[..., Any]


def wire(
    app: Any,
    *,
    mover: Callable[..., Any],
    task_filters: Callable[..., Any],
    task_idents: Callable[..., Any],
    task_view: Callable[..., Any],
) -> None:
    """The task readers the bulk and run-now routes use (task_actions_routes.core's task_filters and task_idents among
    them), kept on the app where the old register call stood."""
    app.state.task_bulk_routes_services = Services(
        mover=mover, task_filters=task_filters, task_idents=task_idents, task_view=task_view
    )


def _services(request: Request) -> Services:
    return request.app.state.task_bulk_routes_services


# One bulk change holds the write lock for every task it changes, and answers with a line for each:
# past this many matching tasks it is refused whole, and the caller narrows the filter.
BULK_CAP = 200


def _bulk_select(auth, task_filters, task_idents, c, who, f):
    """The ids of the tasks `_bulk_select_rows` selects."""
    return [row["id"] for row in _bulk_select_rows(auth, task_filters, task_idents, c, who, f)]


def _bulk_select_rows(auth, task_filters, task_idents, c, who, f):
    """The tasks `f` (M.TaskFilter) selects that `who` may read, whole rows in the list's order. A filter that
    names nothing, or more than BULK_CAP matches, is refused."""
    named = (
        f.owner,
        f.exclude_owner,
        f.requester,
        f.status not in (None, "", "all") or None,
        f.label,
        f.number,
        f.updated_since,
        f.member,
        f.ids,
    )
    if not any(named):
        raise Problem("filter", "Name at least one filter: a bulk change never applies to every task", 422)
    owner, requester, filters = task_filters(
        c,
        owner=f.owner,
        requester=f.requester,
        status=f.status,
        lane=f.lane,
        label=f.label,
        number=f.number,
        updated_since=f.updated_since,
        member=f.member,
        role=f.role,
        snoozed=f.snoozed,
        by_id=f.ids is not None or f.number is not None,
        exact=True,
    )
    exclude_owner = None
    if f.exclude_owner:
        # An owner who is nobody would exclude nothing and widen the filter to every task, so it is refused.
        exclude_owner = H.resolve_actor(c, f.exclude_owner)
        if not exclude_owner:
            raise Problem("exclude_owner", "exclude_owner is a person or a bot on the roster", 422)
    visible_sql = auth.task_sql(c, who)
    if f.ids is not None:
        _, found = task_idents(c, who, ",".join(f.ids), visible_sql)
        filters["ids"] = [tid for tid in found.values() if tid]
    rows = H.tasks(
        c,
        owner=owner,
        exclude_owner=exclude_owner,
        requester=requester,
        limit=BULK_CAP + 1,
        visible=visible_sql,
        **filters,
    )
    if len(rows) > BULK_CAP:
        raise Problem(
            "too_many",
            f"More than {BULK_CAP} tasks match; a bulk change takes at most {BULK_CAP}: narrow the filter",
            422,
            extra={"cap": BULK_CAP},
        )
    return rows


def _bulk_one(c, who, row, body, moves, target):
    """The one task call `body` (M.TaskBulk) makes on the task `row`, or False when the task already is that way.
    `moves`: whether `who` may move any task. `target`: the new owner's actor, for the owner action."""
    if body.action == "close" or body.action == "move" and body.to == "closed":
        if row["status"] == "closed":
            return False
        H.task_close(c, who.actor, row["id"], body.why or "", None, mover=moves)
    elif body.action == "move":
        if body.to == "done" and row["status"] == "done":
            return False
        # A move to where the task already is changes nothing (the engine leaves it as it is).
        after = H.task_move(c, who.actor, row["id"], body.to, body.why, None, mover=moves)
        return not after or after.get("version") != row.get("version")
    elif body.action == "owner":
        if target == row["owner_id"] and not task_engine.replaces_rejected_assignee(c, row, target):
            return False
        after = H.task_reassign(c, who.actor, row["id"], target, body.why, None, mover=moves)
        return after["version"] != row["version"]
    else:
        labels = H.task_labels(row)
        add = [key for key in dict.fromkeys(str(t).strip().lower() for t in body.add) if key not in labels]
        drop = {str(t).strip().lower() for t in body.remove}
        changed = [key for key in labels if key not in drop] + add
        if changed == labels:
            return False
        H.task_update(c, who.actor, row["id"], labels=changed, mover=moves)
    return True


router = api_routing.router()


@router.post(
    "/api/v2/task-bulk",
    **api_v2(
        "Tasks",
        "bulkChangeTasks",
        "One change to every task a filter selects (filter takes the listTasks filters, ids, and exclude_owner: everything not that owner's); action is move (to), owner, tags (add, remove) or close, with a why. People only. Each task changes by the call a single change makes: a task the caller may not change is skipped with its reason, the rest still change. At most 200 tasks: a filter matching more is refused (422 too_many). dry_run makes every change and undoes it, so its counts are the real ones",
        TaskBulkResult,
    ),
)
def task_bulk(request: Request, body: M.TaskBulk, deps: Injected):
    """One change to every task a filter selects (the filters of `GET /api/v2/tasks`), each made by the task call
    a single change would make: a task the caller may not change is skipped with the reason, the rest still
    change. A dry run makes every change and rolls all of them back, so its counts are the real ones. People only,
    signed in as themselves."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    s = _services(request)

    caller = request.state.identity
    if caller.role == "bot" or getattr(caller, "via", "") or caller.task_actor:
        raise Problem("forbidden", "Only a person, signed in as themselves, changes many tasks at once", 403)
    auth.domain(caller)
    # The why goes on every task the filter selects: checked once against the company's rules
    # (backend/task_rule_gate.py) for all their people and a new owner, outside the write, applied inside it. Held,
    # no task changes; warned, each task's why carries the line. A dry run writes nothing, so it is not checked.
    rules = request.app.state.task_rules
    said = [("Why", body.why or "")]
    # A key in the why is refused before any task changes, a dry run's too, with an audit row on each task it
    # would have gone on (backend/task_text_keys.py).
    if body.why and task_text_keys.found(body.why):
        with store.read() as c:
            selected = _bulk_select(auth, s.task_filters, s.task_idents, c, caller, body.filter)
        task_text_keys.refuse_text(store, str(caller.actor), selected, {"why": body.why})

    def select(c):
        return _bulk_select_rows(auth, s.task_filters, s.task_idents, c, caller, body.filter)

    def reached(c, rows):
        """Each selected task with the people the why reaches through it: its owner, its requester, a new owner."""
        new = [rules.rule_target(c, caller, body.owner)] if body.action == "owner" and body.owner else []
        return [(row, [a for a in (*new, row["owner_id"], row["requester_id"]) if a]) for row in rows]

    def reach(c, rows):
        return list(dict.fromkeys(a for _, people in reached(c, rows) for a in people))

    def private_to(c, rows):
        # The judge reads everyone (`reach`); a hold lists a private task's people only to whoever may read it.
        tasks = reached(c, rows)
        seen = {a for row, people in tasks if not H.task_private(c, row) for a in people}
        hidden = {row["id"]: [a for a in people if a not in seen] for row, people in tasks if H.task_private(c, row)}
        return {tid: people for tid, people in hidden.items() if people}

    verdict = None if body.dry_run else rules.check_words(caller, "task_bulk", said, lambda c: reach(c, select(c)))

    def work(c):
        # Chosen under the write lock, so each task is judged as it is now, and once: applying the verdict changes no
        # task unless it holds the call, which then changes none of these.
        rows = cache(select)
        gate = rules.apply_words(
            c,
            caller,
            verdict,
            said,
            lambda c: reach(c, rows(c)),
            private_to=lambda c: private_to(c, rows(c)),
        )
        if task_rule_gate.held(gate):
            return org_rule_check.answer(gate)
        if gate and gate.get("warn"):
            checked = body.model_copy(update={"why": task_rule_gate.warn_on(gate, body.why or "")})
        else:
            checked = body
        # Every task this call skips keeps its refusal on record, and the call counts once toward quarantine.
        token = H.BULK_CALL.set(H.new_id())
        try:
            return {**bulk_work(c, checked, [row["id"] for row in rows(c)]), **org_rule_check.answer(gate)}
        finally:
            H.BULK_CALL.reset(token)

    def bulk_work(c, body, ids):
        # No task call changes who may move any task, or who the new owner is and whether the caller may write to it.
        moves, target = s.mover(c, caller) or None, None
        changed, unchanged, skipped = [], [], []
        # Work queued to run after commit (a webhook's doorbell) goes with the rows a rollback takes back.
        queued = len(c.after_commit)
        if body.dry_run:
            c.execute("SAVEPOINT bulk_dry_run")
        for tid in ids:
            # Read again here: changing one task can change a later one. Only the tags action reads its tags.
            row = H.task(c, tid) if body.action == "tags" else H.task_untagged(c, tid)
            c.execute("SAVEPOINT bulk_task")
            before = len(c.after_commit)
            try:
                if body.action == "owner" and target is None:  # refused, it is refused for each task
                    target = auth.target(c, caller, body.owner, need="write")
                done = _bulk_one(c, caller, row, body, moves, target)
            except H.Refused as exc:
                # Audited and answered as the single change's refusal would be; the other tasks go on.
                del c.after_commit[before:]
                problem = refused(c, caller, exc, savepoint="bulk_task")
                skipped.append((tid, problem.code, problem.detail))
            except Problem as exc:
                c.execute("ROLLBACK TO bulk_task")
                c.execute("RELEASE bulk_task")
                del c.after_commit[before:]
                skipped.append((tid, exc.code, exc.detail))
            else:
                c.execute("RELEASE bulk_task")
                (changed if done else unchanged).append(tid)
        if body.dry_run:
            c.execute("ROLLBACK TO bulk_dry_run")
            c.execute("RELEASE bulk_dry_run")
            del c.after_commit[queued:]
        # Each task the caller can still read is named; one a change took out of their sight is only counted.
        readable = {
            r["id"]: {"id": r["id"], "number": r["number"], "title": r["title"]}
            for r in c.execute(
                f"SELECT id, number, title FROM tasks WHERE id IN (SELECT value FROM json_each(?)) AND ({auth.task_sql(c, caller)})",
                (json.dumps(ids),),
            )
        }

        def line(tid, code=None, reason=None):
            return {**readable[tid], **({"code": code, "reason": reason} if code else {})}

        return {
            "dry_run": body.dry_run,
            "matched": len(ids),
            "cap": BULK_CAP,
            "changed": len(changed),
            "unchanged": len(unchanged),
            "skipped": len(skipped),
            "tasks": {
                "changed": [line(t) for t in changed if t in readable],
                "skipped": [line(t, code, reason) for t, code, reason in skipped if t in readable],
            },
        }

    return mutate(request, body, work)


@router.post("/api/v2/tasks/{tid}/run-now")
def task_run_now(request: Request, tid: str, body: M.Empty, deps: Injected):
    """Wake the task's bot for this task now, as the task (not a chat). A person, the task's
    requester, or the fleet maintainer's stuck-task sweep (never on a private bot's task)."""
    auth = deps.auth
    mutate = deps.mutate
    task_view = _services(request).task_view

    def work(c):
        who = request.state.identity
        maintainer = who.actor == H.bot_actor(H.FLEET_MAINTAINER)
        task_id = auth.resolve_task(c, who, tid, visible=auth.fleet_task_sql(c, who) if maintainer else None)
        if maintainer:
            row = H.task_untagged(c, task_id)
            if not row:
                raise Problem("not_found", "Task not found", 404)
            if not privacy.task_readable(c, who, row):
                raise Problem("not_found", "Task not found", 404)
            hidden = auth.unreadable_bots(c, who)
            if any(
                str(a).startswith("bot:") and H.actor_id(a) in hidden for a in (row["owner_id"], row["requester_id"])
            ):
                raise Problem("forbidden", "This task involves a bot whose activity Agent Ops may not read", 403)
        else:
            row = auth.task(c, who, task_id, tags=False)
            if (
                who.role not in ("human", "owner")
                and not H.task_represents(c, who.actor, row["requester_id"])
                and not (who.actor != row["owner_id"] and H.task_represents(c, who.actor, row["owner_id"]))
            ):
                raise Problem(
                    "forbidden",
                    "Only a person, the task's requester, a party's manager or Agent Ops starts it early",
                    403,
                )
            # Running it wakes the bot: that is a request to it.
            if str(row["owner_id"]).startswith("bot:") and who.actor != row["owner_id"]:
                auth.require_write(c, who, H.actor_id(row["owner_id"]))
        after, queued = H.task_run_now(c, who.actor, task_id)
        # A run on this task that stopped partway fences its queued work: Run now runs it again, or says who
        # decides, never a quiet "already waiting" (execution.run_now_held).
        if after and H.is_bot(after["owner_id"]) and request.app.state.execution.run_now_held(c, who, after):
            queued = True
        if not queued and after and H.is_bot(after["owner_id"]):
            # Its run was already waiting: on a cloud machine that was started for it once and ran nothing, Run now
            # starts the machine again instead of answering yes and doing nothing.
            from . import cloud_machines

            cloud_machines.asked_again(c, H.actor_id(after["owner_id"]))
        return {"task": task_view(after, c, visible_sql=auth.task_sql(c, who), who=who), "queued": queued}

    return mutate(request, body, work)
