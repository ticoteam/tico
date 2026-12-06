# pyright: strict
"""The tasks made from the drafts an agent wrote in setup (a company file an older release imported), held by the server.

A draft is the agent's own words from before the company had an account, so the person decides, not the model:

- `waiting`: the agent asked the person Approve, Edit or Drop (its comment on the task that @mentions them). No run of
  the agent starts on the task, a person's own message included (execution.job_refusal: `draft_wait`). One thing
  releases it: the person who was asked replies Approve, in their own hand (`answered`). That makes it `approved` and
  wakes the agent once. It is refused with "Connect your plan first" while the company has no connected plan or API key
  (`plan_connected`). Any other words stay context for the agent's turn after the Approve: Edit asks what to change,
  Drop asks nothing more, and anything else asks again. Drafts asked before Approve offered Send, Edit or Later: Send
  there is Approve and Later is Drop.
- `approved`: the agent carries it out, only on a connected plan or API key. The handout resolves the turn's model as
  it would hand it out, with no Gateway fallback (`no_gateway`); a turn whose model is still the Gateway is not handed
  out and stays queued (execution.start_claimed: `draft_needs_plan`).

Until the owner of a company a setup file made connects a plan (`plan_owed`), every agent's turn is held the same way
(`needs_plan`): agents never run on Gateway credit before a plan. The assistant is not held: it walks the owner through
setup.
"""

import sqlite3
from typing import Any

from . import hubdb as _hubdb
from .store import Problem

H: Any = _hubdb  # untyped module, through Any
Row = dict[str, Any]

WAITING, APPROVED = "waiting", "approved"
APPROVE = "Approve"
APPROVES = (APPROVE, "Send")  # Send: what cards asked before Approve, still on older tasks
DROPS = ("drop", "later")
ASK_WHY = "I drafted it in setup. Approve, edit, or drop it."
EDIT_LINE = "What should change? Write it here, then choose Approve."
EDIT_WHY = "Nothing goes out until you choose Approve."
AGAIN_LINE = "Approve this {kind}?"
NO_PLAN = "Connect your plan first"
SENT = (
    "The person approved your draft from setup: carry it out now, as drafted and within the company's rules. "
    "Anything they wrote in this task's chat is context for it."
)
# The claim's reasons (backend/health.py HELD has their words).
DRAFT_WAIT = "draft_wait"
DRAFT_NEEDS_PLAN = "draft_needs_plan"
NEEDS_PLAN = "needs_plan"


def hold(c: sqlite3.Connection, task_id: str, bot: str, person: str, kind: str, status: str) -> None:
    """Record a task made from a setup draft, waiting on `person`'s Approve or approved already."""
    c.execute(
        "INSERT INTO setup_drafts (task_id, bot_id, person_id, kind, status, created_at) VALUES (?,?,?,?,?,?)",
        (task_id, bot, person, kind, status, H.now()),
    )


def get(c: sqlite3.Connection, task_id: object) -> Row | None:
    """The setup draft a task was made from, or None."""
    if not task_id:
        return None
    row: Any = c.execute("SELECT * FROM setup_drafts WHERE task_id=?", (str(task_id),)).fetchone()
    return dict(row) if row else None


def status(c: sqlite3.Connection, task_id: object, loads: Any = None) -> str | None:
    """A task's setup draft status (WAITING or APPROVED), or None for a task not made from one; through the claim's reads
    (claim_loads.Loads.setup_draft) when it has them, so Health asks once for every queued job."""
    if not task_id:
        return None
    if loads is not None:
        found: Any = loads.setup_draft(c, str(task_id))
        return str(found) if found else None
    row: Any = c.execute("SELECT status FROM setup_drafts WHERE task_id=?", (str(task_id),)).fetchone()
    return str(row[0]) if row else None


def _ask(c: sqlite3.Connection, bot: str, task_id: str, person: str, line: str, why: str) -> None:
    """The agent's question to the person on the task, in Tico's words for it: its comment that @mentions them
    (person_asks.mention)."""
    from . import person_asks

    asks: Any = person_asks
    shaped: Any = asks.shaped(line, why)
    asks.mention(c, bot, task_id, person, "\n\n".join(part for part in (str(shaped[0]), str(shaped[1])) if part))


def answered(c: sqlite3.Connection, task_id: str, actor: str, message: Row) -> None:
    """A person wrote in a task's chat (hubdb._write_message): when the task is a setup draft waiting on them and they
    replied Approve in their own hand, it is released; anything else asks again (see the module's docstring)."""
    found = get(c, task_id)
    if not found or found["status"] != WAITING or actor != found["person_id"] or not H.by_own_hand(actor):
        return
    bot = str(found["bot_id"])
    body = str(message.get("body") or "").strip()
    if body in APPROVES:
        if not plan_connected(c):
            raise Problem("no_plan", NO_PLAN, 409)  # the whole reply is refused: Approve works once a plan is connected
        c.execute(
            "UPDATE setup_drafts SET status=?, decided_at=?, decided_by_id=? WHERE task_id=?",
            (APPROVED, H.now(), actor, task_id),
        )
        _wake(c, task_id, bot)
    elif body.lower() == "edit":
        _ask(c, bot, task_id, actor, EDIT_LINE, EDIT_WHY)
    elif body.lower() not in DROPS:
        _ask(c, bot, task_id, actor, AGAIN_LINE.format(kind=str(found["kind"])), ASK_WHY)


def plan_connected(c: sqlite3.Connection) -> bool:
    """Whether the company can run work on its own plan or key: a connected plan or API key (model_subscriptions, one
    not waiting to be reconnected), or a computer signed in to a runtime itself. Not the Gateway's own runtime: pi
    reads signed in whenever none of its bots needs an OpenRouter key, which is no plan. Nor a retired tool's (Muse
    Code's): its saved key (SUBS leaves the kind out) or an older computer's sign-in to it runs nothing."""
    from . import harnesses as _harnesses
    from . import model_subscriptions as _model_subscriptions
    from . import models_preset as _models_preset
    from . import store as _store

    preset: Any = _models_preset
    store: Any = _store

    if (
        H._has_table(c, "model_subscriptions")
        and c.execute(f"SELECT 1 FROM {_model_subscriptions.SUBS} WHERE status<>'needs_reconnect' LIMIT 1").fetchone()
    ):
        return True
    for found in c.execute("SELECT readiness FROM runners_with_state WHERE revoked_at IS NULL"):
        ready: Any = store.readiness_document(found[0])
        runtimes: Any = ready.get("runtimes") or {}
        skip = {preset.GATEWAY_RUNTIME, *_harnesses.RETIRED_RUNTIMES}
        if any(preset.signed_in(ready, runtime) for runtime in runtimes if runtime not in skip):
            return True
    return False


def plan_owed(c: sqlite3.Connection, loads: Any = None) -> bool:
    """Whether a company a setup file made still owes its owner's setup in the app (`live_owed`, which only an install
    from before setup files were retired holds) and has no plan connected yet. Any other company is never held here. Read on every claim: the one flag, not the
    whole onboarding record, and once per claim or Health read with `loads` (claim_loads.Loads)."""
    if loads is not None and loads.plan_owed is not None:
        return loads.plan_owed
    row: Any = c.execute(
        "SELECT json_extract(value,'$.live_owed') FROM registry_metadata WHERE key='onboarding' AND json_valid(value)"
    ).fetchone()
    owed = bool(row and row[0]) and not plan_connected(c)
    if loads is not None:
        loads.plan_owed = owed
    return owed


def waits_for_plan(c: sqlite3.Connection, settings: Any, bot: str, loads: Any = None) -> bool:
    """Whether `bot`'s turn on the Gateway waits for a plan (`needs_plan`): any agent but the assistant, which runs
    setup itself, in a company that owes its setup with no plan connected. Asked only of a turn already known to be
    on the Gateway."""
    return settings is not None and bot != settings.assistant_bot and plan_owed(c, loads)


def _wake(c: sqlite3.Connection, task_id: str, bot: str) -> None:
    from . import task_engine, task_wakes

    task: Any = task_engine.task(c, task_id)
    if not task or task.get("status") != "open" or not task.get("visit"):
        return
    task_wakes.add(c, task, bot, task["visit"], SENT, wake_key="%s:setup-send" % task_id)


def no_gateway(config: Row) -> Row:
    """A turn's config with no Gateway fallback: a setup draft's work runs on a connected plan or not at all."""
    out: Row = {key: value for key, value in config.items() if key not in ("gateway_fallback", "automatic_fallbacks")}
    fallback: Any = out.get("fallback")
    if isinstance(fallback, dict) and _is_tico(_as_row(fallback).get("model")):
        out["fallback"] = {"off": True}
    return out


def on_gateway(config: Row, check: Row | None = None) -> bool:
    """Whether a turn handed out on `config` (with `check`, its task's check model) would spend Gateway credit."""
    return (
        bool(config.get("waiting_for_sign_in"))
        or _is_tico(config.get("model"))
        or bool(check and _is_tico(check.get("model")))
    )


def _as_row(value: Any) -> Row:
    return value


def _is_tico(model: object) -> bool:
    from . import gateway_connection

    connection: Any = gateway_connection
    return bool(connection.is_tico(model))
