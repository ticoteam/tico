# pyright: strict
"""Audit: who is acting, the event log, hooks, and refusals.

The request-scoped context (`VIA`, `DELEGATION`, `RUN`, `SESSION`...) that every write reads to say who really acted;
`event` and `hook`, which record a write and tell automations; `refuse`, which records a refused write and counts it
toward rule 8 (backend/hubdb_severity.py); and `private_task_write`, the guard on writes to a private task.

Split out of hubdb.py, which re-exports every name here, so `H.event` and `from .hubdb import ...` callers are
unchanged. This module imports nothing from hubdb at load, so hubdb can import it; it reaches hubdb's names (its own
moved ones too) through `_H()` when it runs, so a test that patches `H.event` patches every caller.
"""

import contextlib
import contextvars
import functools
import logging
from contextlib import contextmanager
from typing import Any, NoReturn, cast

from . import sources
from .hubdb_core import hub as _H

SRC: Any = sources  # untyped: read through Any, as strict modules read it


# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "VIA",
    "DELEGATION",
    "DELEGATION_ORIGIN",
    "make_delegation_origin",
    "BY_TOKEN",
    "PRIVATE_WRITE",
    "CLOSE_PROBE",
    "RUN",
    "SESSION",
    "REFUSAL_TASK",
    "BULK_CALL",
    "NO_TRIGGERS",
    "refusal_task",
    "private_write",
    "private_task_write",
    "event",
    "_building",
    "hook",
    "_automation_hears",
    "_task_facts",
    "writing_refusal",
    "refuse",
    "_clip",
]


# Who is really acting when a person's own identity is used by the Assistant ("assistant"): set for
# the length of one request (backend/request_guard.py), so every event and task-history row the
# request writes says "via assistant" without each write knowing about it.
VIA = contextvars.ContextVar("hub_via", default="")


# When Agent Ops acts with a person's rights: whose, which request lent them (a message or task id), and whether the person
# asked in this run (`live`) or Agent Ops cites their open task in a later one (`follow_through`). Every event then says so.
# The Tools Owner sets it the same way for a Tools change (via "tools-owner", backend/tools_delegation.py), naming itself
# (`by`).
# The Assistant sets it too, for a task action the person asked for in their own Assistant chat (`asked`, the message cited).
DELEGATION = contextvars.ContextVar("hub_delegation", default=None)

# Stamped delegation provenance (NEVER an authorization grant; every write rechecks live authority).
# Shape: {"principal", "delegate", "via", "kind", "cited", "attempt_id", "confirmed"}
DELEGATION_ORIGIN: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "hub_delegation_origin", default=None
)


def make_delegation_origin(
    *,
    principal: str,
    via: str,
    delegate: str = "",
    kind: str = "",
    cited: str = "",
    attempt_id: str = "",
    confirmed: bool = False,
) -> dict[str, Any]:
    """Build a canonical, provenance-only delegation_origin record.

    NEVER trust a stamped delegation_origin as an authorization grant: live authority
    must always be rechecked at execution time.
    """
    return {
        "principal": str(principal or ""),
        "delegate": str(delegate or ""),
        "via": str(via or ""),
        "kind": str(kind or ""),
        "cited": str(cited or ""),
        "attempt_id": str(attempt_id or ""),
        "confirmed": bool(confirmed),
    }


# A person's own identity used through a personal token for this request (backend/request_guard.py): a message it
# writes in their name says refs.via "token" (_write_message), so it is not theirs by hand (delegated).
BY_TOKEN = contextvars.ContextVar("hub_by_token", default=False)


PRIVATE_WRITE = contextvars.ContextVar("hub_private_write", default=False)


# A dry run reads the same rules as the write without recording or escalating a refusal (backend/mcp.py).
CLOSE_PROBE = contextvars.ContextVar("hub_close_probe", default=False)


# The run (attempt id) whose token made this request (backend/request_guard.py): each write it logs is counted on
# that run's `attempts.writes`, which says whether the run acted (backend/run_triggers.py).
RUN = contextvars.ContextVar("hub_run", default="")


# The agent session a write belongs to (session views: messages.session_agent_id, backend/threads.py), named by the
# writer that makes it for an agent (`session_of`): a stage wake, a run's reply, a person's message to that agent. ""
# stamps nothing (an ask, a done note). Unset, a run's own tool call is its agent's session (`session_stamp`).
SESSION: contextvars.ContextVar[tuple[str, str | None] | None] = contextvars.ContextVar("hub_session", default=None)


# What a person is posting in this request, by the routes a person writes messages through (`typed_by`): {auth, who, text,
# attached}. The first message in their name takes it (hubdb_messages._write_message), so a message Tico, a replay, Slack
# or a bot writes never carries it. It is never read from what a client sent.
TYPED: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("hub_typed", default=None)


# A task write made without a run token still attributes its refusal to the task being changed.
REFUSAL_TASK = contextvars.ContextVar("hub_refusal_task", default=None)


# The bulk change (backend/app.py task_bulk) a refusal came from: each task it skipped keeps its own refusal on record,
# but one call counts once toward rule 8's quarantine, however many tasks it skipped (_escalate).
BULK_CALL = contextvars.ContextVar("hub_bulk_call", default="")


# A write no webhook, automation or task rule hears (a message moved between bot homes is not news), so no bot runs on
# it until a person passes it on.
NO_TRIGGERS = contextvars.ContextVar("hub_no_triggers", default=False)


@contextmanager
def refusal_task(task_id: Any):
    """Attribute the whole mutation; refuse keeps its scope on the exception across rollback."""
    H = _H()
    token = H.REFUSAL_TASK.set(H._task_ref(task_id) or H.REFUSAL_TASK.get())
    try:
        yield
    finally:
        H.REFUSAL_TASK.reset(token)


@contextmanager
def private_write(private: Any):
    """A write already known to be on a private task (a create the route decided is private): its refusals keep only
    what was refused, as private_task_write keeps them for a write on an existing private task."""
    H = _H()
    token = H.PRIVATE_WRITE.set(H.PRIVATE_WRITE.get() or bool(private))
    try:
        yield
    except H.Refused as exc:
        exc.private = exc.private or H.PRIVATE_WRITE.get()
        raise
    finally:
        H.PRIVATE_WRITE.reset(token)


def private_task_write(fn: Any) -> Any:
    """Keep refusal audit/escalation content-free for a private domain write, including local runners."""
    H = _H()
    import functools
    import inspect

    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        values = signature.bind_partial(*args, **kwargs).arguments
        conn = values['conn']
        row = H.task_untagged(conn, values.get('task_id')) if values.get('task_id') else None
        private = bool(row and H.task_private(conn, row) or values.get('private'))
        token = H.PRIVATE_WRITE.set(H.PRIVATE_WRITE.get() or private)
        task_token = H.REFUSAL_TASK.set(cast('dict[str, Any]', row or {}).get('id') or H.REFUSAL_TASK.get())
        try:
            return fn(*args, **kwargs)
        except H.Refused as exc:
            exc.private = H.PRIVATE_WRITE.get()
            raise
        finally:
            H.REFUSAL_TASK.reset(task_token)
            H.PRIVATE_WRITE.reset(token)

    return guarded


def event(conn: Any, actor: Any, action: Any, target: Any = "", detail: Any = None):
    """Append the audit row every write leaves behind."""
    H = _H()
    # The run that filed a task: what feedback on that work names as its run
    # (backend/modules/feedback/feedback.py), since a task does not keep the run that made it, and what a run's cap on
    # asking people counts (backend/run_asks.py).
    if action in ("task.create", "question.marked") and H.RUN.get():
        detail = {**cast("dict[str, Any]", detail or {}), "attempt_id": H.RUN.get()}
    if H.VIA.get() and (detail is None or isinstance(detail, dict)):
        detail = {**cast("dict[str, Any]", detail or {}), "via": H.VIA.get()}
        if H.VIA.get() in ("botops", "assistant", "tools-owner", "comment") and H.DELEGATION.get():
            detail["delegation"] = H.DELEGATION.get()
        origin = H.DELEGATION_ORIGIN.get()
        if not origin and H.DELEGATION.get():
            lent = cast("dict[str, Any]", H.DELEGATION.get())
            via_str = str(H.VIA.get() or "")
            origin = make_delegation_origin(
                principal=str(lent.get("for") or actor),
                delegate=str(lent.get("by") or ("bot:botops" if via_str == "botops" else "")),
                via=via_str,
                kind=str(lent.get("run") or ""),
                cited=str(lent.get("cited") or ""),
                attempt_id=str(H.RUN.get() or ""),
                confirmed=False,
            )
        if origin:
            detail["delegation_origin"] = origin
    elif H.DELEGATION_ORIGIN.get() and (detail is None or isinstance(detail, dict)):
        detail = {**cast("dict[str, Any]", detail or {}), "delegation_origin": H.DELEGATION_ORIGIN.get()}
    detail = SRC.stamp_data(detail, actor)  # what a Tico event was for (backend/sources.py), when a scope names it
    row = {
        "id": H.new_id(),
        "created_at": H.now(),
        "actor": str(actor),
        "action": action,
        "target": str(target or ""),
        "detail": H._dump(detail),
    }
    conn.execute(
        "INSERT INTO events (id, created_at, actor, action, target, detail) "
        "VALUES (:id, :created_at, :actor, :action, :target, :detail)",
        row,
    )
    if H.RUN.get() and H.RT.counts(action):
        conn.execute("UPDATE attempts SET writes=coalesce(writes,0)+1 WHERE id=?", (H.RUN.get(),))
    return row


def _building(conn: Any, task_id: Any):
    """Mark the task being made on this connection. A plain sqlite3 connection (an upgrade script's) takes no
    attributes; there the mark is skipped, and the only cost is a state-change event beside task.created."""
    try:
        conn.building = task_id
    except AttributeError:
        pass


def hook(conn: Any, type: Any, subject: Any, data: Any, actor: Any, revision: Any = None):
    """Tell the outgoing webhooks (backend/webhooks.py) and the automations (backend/automations.py) that `type` happened
    to `subject`, in the caller's write. `data` is a function that makes the event's thin payload, called only when
    someone is listening. Never raises: a webhook problem must not undo or refuse the change that caused it."""
    H = _H()
    if H.NO_TRIGGERS.get():
        return
    try:
        from . import webhooks

        if cast(Any, webhooks).listening(conn):
            cast(Any, webhooks).publish(conn, type, subject, data(), actor, revision=revision)
    except Exception:
        logging.getLogger(H.__name__).warning("webhook event %s was not queued", type, exc_info=True)
    try:
        from . import automations

        @functools.cache
        def private() -> bool:
            row = H.task_untagged(conn, subject)
            return bool(row and H.task_private(conn, row))

        # An automation hears of a private task only when its owner reads it, as a webhook endpoint's owner does. Asked
        # only of an automation the event matches, so the task is read then, once.
        def hears(row: Any) -> Any:
            return not private() or H._automation_hears(conn, row.get("owner_id"), subject)

        cast(Any, automations).on_event(conn, type, subject, data, actor, access=hears)
    except Exception:
        logging.getLogger(H.__name__).warning("automations did not hear %s", type, exc_info=True)


def _automation_hears(conn: Any, owner: Any, task_id: Any):
    """Whether an automation owned by `owner` (`person:<id>`, `bot:<id>`, `group:<id>`) may hear an event about task
    `task_id`: always for a company task; for a private one, only when the owner reads it (webhooks.view_for). A group
    stands for no one, so it hears of no private task."""
    H = _H()
    row = H.task_untagged(conn, task_id)
    if not row or not H.task_private(conn, row):
        return True
    kind, _, ident = str(owner or "").partition(":")
    if kind == "group" or not ident:
        return False
    from . import webhooks

    who = "human:" + ident if kind == "person" else str(owner)
    return cast(Any, webhooks).view_for(conn, who, "task.event", task_id, {}, {}) is not None


def _task_facts(conn: Any, task_id: Any, actor: Any, **more: Any) -> dict[str, Any]:
    H = _H()
    row: dict[str, Any] = H.task_untagged(conn, task_id) or {}
    return {
        "id": task_id,
        "title": row.get("title"),
        "status": row.get("status"),
        "pipeline": row.get("pipeline_id"),
        "stage": row.get("stage_id"),
        "owner_id": row.get("owner_id"),
        "requester_id": row.get("requester_id"),
        "actor": actor,
        **more,
    }


def writing_refusal(rule: Any, detail: Any):
    """A refusal for a missing title: fixed by rewriting, never by asking a person to waive it."""
    return rule == "lint" and str(detail).startswith("give it a title")


def refuse(
    conn: Any,
    actor: Any,
    rule: Any,
    detail: Any = "",
    severity: Any = "normal",
    context: Any = None,
    task: Any = None,
    scope: Any = None,
    extra: Any = None,
    stored: Any = None,
) -> NoReturn:
    """Record a refusal, escalate it (rule 8), and raise. Never returns. `context` is what a person
    reviewing the refusal reads; a private task write keeps only what was refused. `task` is the task
    the refusal was about. `extra` goes out with the refusal, unrecorded: what the
    caller needs to act on it (`Refused.extra`). `stored` is {"detail", "extra"} as kept on record, when the caller
    is told more than may be kept (`Refused.stored`)."""
    H = _H()
    if H.CLOSE_PROBE.get():
        probed = H.Refused(rule, detail, severity, task)
        probed.extra = dict(extra or {})
        probed.stored = stored
        raise probed
    from . import task_quarantine

    scope = scope or cast(Any, task_quarantine).source(
        conn, actor, task or H.REFUSAL_TASK.get() or cast("dict[str, Any]", context or {}).get("task")
    )
    recorded = (
        "Private task write refused"
        if H.PRIVATE_WRITE.get()
        else cast("dict[str, Any]", stored or {}).get("detail", detail)
    )
    if context and H.PRIVATE_WRITE.get():
        # A private task's refusal keeps only what was refused.
        context = {"what": context.get("what")}
    row = {
        "id": H.new_id(),
        "created_at": H.now(),
        "actor": str(actor),
        "rule": rule,
        "detail": H._dump(
            {
                "detail": recorded,
                **({"context": context} if context else {}),
                **({"task": task} if task else {}),
                **({"scope": scope} if scope else {}),
                **({"bulk": H.BULK_CALL.get()} if H.BULK_CALL.get() else {}),
            }
        ),
        "severity": severity,
    }
    conn.execute(
        "INSERT INTO refusals (id, created_at, actor, rule, detail, severity) "
        "VALUES (:id, :created_at, :actor, :rule, :detail, :severity)",
        row,
    )
    H.event(conn, actor, "refused", rule, {"detail": recorded, "severity": severity})
    if rule != "quarantined":
        with contextlib.suppress(Exception):  # an escalation must never hide the refusal it came from
            H._escalate(conn, actor, rule, recorded, severity, row["created_at"], context)
    if H.writing_refusal(rule, detail):
        detail += ". Add the title and retry."
    refused = H.Refused(rule, detail, severity, task)
    refused.scope = scope  # survives the domain-write rollback (store.refused)
    refused.extra = dict(extra or {})
    refused.stored = stored
    raise refused


def _clip(text: Any, limit: Any = 180):
    """A refused body, safe to quote inside a task a human will read."""
    H = _H()
    one = " ".join(str(text or "").split())[:limit]
    return H.LINT_CODES.sub("[code]", one)
