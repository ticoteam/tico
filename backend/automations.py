"""Automations (CONTRACT §2): saved flows, their versions and runs, who may change them, and how a trigger runs one.

Routines are automations, and each scope's wake rules live in its "What wakes" automations
(backend/redesign_migration.py).

A trigger never runs a flow inside its own write. `fire` checks the trigger's filters there (a run they drop only
counts toward the day, `automation_daily`) and queues a run; a doorbell after the commit has the request that caused
it, or the scheduler's next tick, `drain` the queue. Draining claims one run at a time and hands its flow to the pure
executor (backend/automation_engine.py) with `HubServices`, whose judge calls and actions each take their own short
transaction. A run that waits (an llm turn, a batch time) is saved with its threads; the turn's end
(`turn_done`) or the tick puts it back in the queue.

A run is saved after every step that did something, before the next starts, and each effect is written once: its key
(`<run id>:<step record>`) goes in `automation_effects` in the effect's own transaction, so doing it again answers
what it answered the first time. A run claimed whose server stopped is put back in the queue by the tick and goes on
from its last save (at most MAX_RESUMES times). Each claim stamps its own token, which the tick clears when it takes a
run back: a worker that was only stalled, not stopped, finds another token when it comes back, and neither its saves
nor its result touch the run. A turn that ends while its run is still being worked leaves its answer
in `automation_turn_answers`, which the run picks up when it is saved.

Reading mail and Slack is the owner's: an automation hears and finds only what its owner may read (`may_read_inbox`),
checked on save and again when a message arrives. A turn holds its bot's usual cost against the spend cap until it is
priced (`automation_holds`).

The run guard stops spending, never work. An automation whose runs keep coming over time (RUN_GUARD_SUSTAINED runs in
RUN_GUARD_SPAN minutes spread over at least RUN_GUARD_SPREAD of those minutes) or flood in (RUN_GUARD_BURST runs in
RUN_GUARD_MINUTES) is put on hold (a `runaway` hold on the automation, backend/holds.py): its queued runs and every new one are kept as `held`, which
the drain never claims, up to RUN_GUARD_BURST of them (past that each is counted as dropped, on the hold too). No rate
tells a slow catch-up from a loop. A sustained hold releases to the queue after one hour. The owner can release
or drop held runs sooner, and decides when a flood hold ends.
Turning the automation off or deleting it skips them too. A burst of distinct events inside a minute or two is a
backlog and simply queues.

Every mail action (archive, label, leave, draft, send, forward, unsubscribe) runs on the server, for any mailbox it holds
a credential for (the Workspace key or the person's own Connect Google grant): its drain claims a lease of
MAIL_LEASE_MINUTES (MAIL_TRIES claims at most) and reports each result; the step and run wait until then
(`settle_mail`). A send waits on past its lease, as `waiting_send`, until the send queue settles it.

The run state keeps every step's outputs for 30 days; after that `prune` keeps the status, cost and times only.

Four parts live in sibling modules, and every name in them is re-exported here: who may change, see or tell an
automation (automation_access.py), the built-ins and system mirrors (automation_builtins.py), what starts a run
(automation_triggers.py) and how mail actions settle (automation_mail.py). Their code reads this module's names at
call time, so a patch of `automations.<name>` reaches it.
"""

import asyncio
import contextvars
import itertools
import json
import logging
import threading
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from pydantic import Field

from . import automation_actions as A
from . import automation_due as D
from . import automation_engine as E
from . import automation_flow as F
from . import people as people  # the moved code reads these five through automations (`AU.people`)
from . import report_managers as report_managers
from . import task_models as task_models
from . import task_run_models as task_run_models
from .migrations import renames as renames
from .models import Contract
from . import audit_log, cloud_access, holds as holds, listening, outbox
from .store import H, Problem, SWEEP_BATCH
from . import sources as SRC
from . import api_routing
from .deps import Deps, Injected
from .api_contract import api_v2
from .automation_access import (
    _key as _key,
    Chart as Chart,
    _managers_down as _managers_down,
    may_change as may_change,
    may_pause as may_pause,
    _intake_inbox as _intake_inbox,
    _may_end_intake_hold as _may_end_intake_hold,
    readable_intake_ids as readable_intake_ids,
    may_see as may_see,
    may_see_run_details as may_see_run_details,
    readable_owners as readable_owners,
    may_reference as may_reference,
    _seen_if_builtin as _seen_if_builtin,
    deletable as deletable,
    _require as _require,
    _approved as _approved,
    _stamp_blocked as _stamp_blocked,
    _by_agent_ops as _by_agent_ops,
    _bot_draft as _bot_draft,
    _owner_known as _owner_known,
    _checked as _checked,
    BOT_ARGS as BOT_ARGS,
    _bot_ids as _bot_ids,
    _actions as _actions,
    _step_actions as _step_actions,
    RUN_MODEL_KEYS as RUN_MODEL_KEYS,
    _run_model_steps as _run_model_steps,
    _stamp as _stamp,
    _stamps as _stamps,
    _checked_run_models as _checked_run_models,
    _finds as _finds,
    may_tell as may_tell,
    _chooser_fits as _chooser_fits,
    _assistants as _assistants,
    owner_person as owner_person,
    owner_mailboxes as owner_mailboxes,
    _channel_readable as _channel_readable,
    may_read_inbox as may_read_inbox,
)
from .automation_builtins import (
    BUILTINS as BUILTINS,
    LIBRARIAN as LIBRARIAN,
    LISTENING_NAME as LISTENING_NAME,
    LISTENING_MADE as LISTENING_MADE,
    listening_flow as listening_flow,
    ensure_listening as ensure_listening,
    top_person as top_person,
    _catalog as _catalog,
    builtins_needed as builtins_needed,
    ensure_builtins as ensure_builtins,
    MIRROR_VIA as MIRROR_VIA,
    MIRRORS_SQL as MIRRORS_SQL,
    HEALTH as HEALTH,
    MIRROR_RETRY_SECONDS as MIRROR_RETRY_SECONDS,
    _mirror_failed as _mirror_failed,
    _monotonic as _monotonic,
    _health_mirror as _health_mirror,
    system_mirrors_needed as system_mirrors_needed,
    sync_system_mirrors as sync_system_mirrors,
)
from .automation_triggers import (
    _count as _count,
    _ring as _ring,
    _guard as _guard,
    LAST_RELEASE_SQL as LAST_RELEASE_SQL,
    OPEN_HOLD as OPEN_HOLD,
    _hold_row as _hold_row,
    _counted as _counted,
    RUNNABLE as RUNNABLE,
    _runnable as _runnable,
    hold_of as hold_of,
    _hold as _hold,
    _hold_told as _hold_told,
    _unhold as _unhold,
    _absorbed as _absorbed,
    _bot_away as _bot_away,
    _stored_ref as _stored_ref,
    queue as queue,
    queue_sweep as queue_sweep,
    _queue as _queue,
    _insert_run as _insert_run,
    INTAKE_AUTOMATION as INTAKE_AUTOMATION,
    replay_intake as replay_intake,
    queue_intake as queue_intake,
    _turn_chain as _turn_chain,
    _attempt_chain as _attempt_chain,
    acting_for as acting_for,
    for_attempt as for_attempt,
    turn_source as turn_source,
    fire as fire,
    hub_checks as hub_checks,
    on_event as on_event,
    _received_task as _received_task,
    MAIL_CATEGORIES as MAIL_CATEGORIES,
    _mail_category as _mail_category,
    _calendar_invite as _calendar_invite,
    mail_watch as mail_watch,
    on_mail as on_mail,
    on_slack as on_slack,
    on_webhook as on_webhook,
    _run_flow as _run_flow,
    _only_if as _only_if,
    _bind_only_if as _bind_only_if,
    turn_done as turn_done,
    _take_parked as _take_parked,
    _take as _take,
)
from .automation_mail import (
    _entries as _entries,
    settle_mail as settle_mail,
    _cancel_mail as _cancel_mail,
    _chain_end as _chain_end,
    _requeue as _requeue,
    _settle_run as _settle_run,
    restate as restate,
    _mail_report as _mail_report,
    _MAIL_DUE as _MAIL_DUE,
    _send_off as _send_off,
    _computer_lease_ran_out as _computer_lease_ran_out,
    _claim_workspace_mail as _claim_workspace_mail,
    _workspace_mail as _workspace_mail,
    drain_workspace_mail as drain_workspace_mail,
)

if TYPE_CHECKING:
    from .auth import Auth
    from .store import Store

log = logging.getLogger(__name__)

KEEP_DAYS = 30  # step detail; the daily counts and the run rows stay
TURN_WAIT_DAYS = 1
STALE_MINUTES = 15  # a claimed run not saved by then was cut off: queued again, to go on from its last save
MAX_RESUMES = 3  # a run cut off this often is failed: it may be what stops the server
MAX_CHAIN = 3  # automations started by automations: at most this deep, never the same one twice
MAX_IN_FLIGHT = 10  # runs one automation has going at once, turns included; the rest queue
TURN_SLOT_MINUTES = 30  # a turn holds its slot until it reports, up to this long: one that never reports frees it
MAIL_LOOKBACK_HOURS = 24  # a mailbox's first sync acts on mail this recent; its watch then never moves
RUN_GUARD_MINUTES = 10  # the window a flood is counted in
RUN_GUARD_BURST = 500  # runs in RUN_GUARD_MINUTES, any refs: a flood, held; also the held runs kept
RUN_GUARD_SPAN = 20  # the minutes a sustained loop is watched over
RUN_GUARD_SUSTAINED = 120  # runs in RUN_GUARD_SPAN that make it sustained...
RUN_GUARD_SPREAD = 15  # ...if they fall in at least this many distinct minutes (a burst does not)
TURN_COST = 0.25  # what a turn holds against the spend cap when its bot has no priced turns
TURN_COST_SAMPLE = 20  # its bot's recent priced turns averaged for the hold
HOLD_STALE_HOURS = 24  # a hold whose turn never ended (its job lost) is swept then, and the sweep recorded
ITEM_TRIES = 2  # a found item whose run fails is tried again once, then passed over (counted as dropped)
LIST_BYTES = 262_144
RUN_BYTES = 524_288
VALUES_BYTES = 60_000  # what a judge call is shown of a run's values
MAIL_LEASE_MINUTES = 5  # a claimed mail action not reported by then goes back to the queue
MAIL_TRIES = 3  # claims a mail action gets before it fails
# Mail actions safe to carry out again on any computer (Gmail label changes): an expired lease another computer held
# goes back to the queue for these. The rest may already have run there (a sent draft, a sent unsubscribe request).
REPEATABLE_MAIL = ("archive", "label", "leave")
SERVER_MAIL = "server:workspace-mail"
AGENT_OPS = "bot:botops"  # builds automations for whoever asks it, with that asker's rights (backend/agent_ops_act.py)
VERSIONED = (
    "trigger",
    "steps",
    "batch",
    "destinations",
    "sweep",
)  # what the automation does; a change here is a new version
ENDED = "Its end date has passed: set a later one or clear it"
# The automations a write in this context comes from: their own actions never start them again.
CHAIN = contextvars.ContextVar("automation_chain", default=())


def _via(who):
    """Who acted for the actor, for the audit row: the Assistant, or a personal token's assistant."""
    return who.via or (f"token:{who.token_label}" if who.via_token and who.token_label else None)


def _created_via(who):
    """How an automation was made when its creator (`created_by_id`) did not make it by a direct call: through Agent Ops
    or the Assistant, or with a personal token. None for a direct call, and for any other way in."""
    if who.via in ("botops", "assistant"):
        return who.via
    return "token" if who.via_token else None


# ---------------------------------------------------------------------------------------------------- the rows
def _row(c, aid):
    row = c.execute("SELECT * FROM automations WHERE id=? AND deleted_at IS NULL", (aid,)).fetchone()
    return dict(row) if row else None


def flow_of(row):
    return json.loads(row["flow"])


def _preload_views(c, pairs):
    """What `view` reads of each automation, read together for a page of (row, flow) pairs: {last, guards, listening}
    by automation id. Their holds go in the snapshot's read cache, where `hold_of` finds them."""
    ids = [row["id"] for row, _ in pairs]
    off = [row["id"] for row, flow in pairs if flow.get("enabled") is False]
    holds.prime(c, holds.RUNAWAY, "automation", ids)
    # One index step per automation: a window over its runs would read its whole history for the newest.
    last = c.execute(
        "SELECT r.automation_id, r.id, r.status, r.started_at, r.finished_at FROM json_each(?) p "
        "CROSS JOIN automation_runs r ON r.rowid=(SELECT rowid FROM automation_runs WHERE automation_id=p.value "
        "ORDER BY started_at DESC LIMIT 1)",
        (json.dumps(ids),),
    )
    guards = c.execute(
        "SELECT target, max(created_at) FROM events WHERE action='automation.run_guard' "
        "AND target IN (SELECT value FROM json_each(?)) GROUP BY target",
        (json.dumps(off),),
    )
    return {
        "last": {r["automation_id"]: {k: r[k] for k in ("id", "status", "started_at", "finished_at")} for r in last},
        "guards": {r[0]: r[1] for r in guards},
        "listening": listening.summaries(c, [p for p in pairs if p[1]["trigger"]["type"] == "listening"]),
    }


def view(c, row, who=None, detail=False, chart=None, jobs=None, flow=None, preloaded=None):
    """An automation as its readers get it: `can_edit` for `who`, and with `detail` each Decide step that names a set
    carries that set's questions (read-only: a write sends `set` or `questions`, never both). `kind` is the trigger as
    the overview groups it (`system` for Tico's own jobs); a system job's mirror takes its last and next run from the
    job (`jobs`, AO.system_jobs, read once for a list). `flow` is the row's flow already decoded, which it keeps;
    `preloaded` is what a list read for all its rows at once (`_preload_views`)."""
    from . import automation_overview as AO

    flow = flow_of(row) if flow is None else flow
    if detail:
        flow["steps"] = _with_questions(flow["steps"])
        if isinstance(flow.get("sweep"), dict):
            flow["sweep"] = {**flow["sweep"], "steps": _with_questions(flow["sweep"].get("steps") or [])}
    if preloaded is not None:
        last = preloaded["last"].get(row["id"])
    else:
        last = c.execute(
            "SELECT id, status, started_at, finished_at FROM automation_runs WHERE automation_id=? "
            "ORDER BY started_at DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
    from . import redesign_migration

    out = {
        "id": row["id"],
        **{k: v for k, v in flow.items() if k != "owner"},
        "owner_id": flow["owner"],
        "version": row["version"],
        "created_at": row["created_at"],
        "created_by_id": row["created_by_id"],
        "updated_at": row["updated_at"],
        "last_run": dict(last) if last else None,
        "kind": AO.kind_of(flow),
        # Wake rules that name a step their type does not have: they never fire until one is changed.
        "problems": redesign_migration.wake_problems(c, row["id"], flow) if flow.get("wakes") else [],
    }
    if flow["trigger"]["type"] == "schedule":
        out["next_run"] = row["next_due_at"] or _iso(_due(flow["trigger"], datetime.now(timezone.utc)))
    if flow["trigger"]["type"] == "message" and isinstance(flow.get("sweep"), dict):
        nxt = _next_sweep(flow["sweep"], datetime.now(timezone.utc))
        out["next_sweep"] = row["next_due_at"] or (_iso(nxt) if nxt else None)
    if flow["trigger"]["type"] == "due":
        # next_due is the next due day (a date); next_run is when its run starts.
        day = _due_day(row["next_due_at"])
        out["next_due_at"], out["next_run"] = (
            (None, None)
            if not day
            else (day.isoformat(), _iso(D.fire_at(day, D.open_days_of(flow["trigger"]), D.zone_of(flow["trigger"]))))
        )
    if flow["trigger"]["type"] == "listening":
        heard = listening.summary(c, row, flow) if preloaded is None else preloaded["listening"].get(row["id"])
        if heard is not None:
            out["listening"] = heard
            out["next_run"] = heard["next_send_at"]
    if F.ended(flow, H.now()):
        out["ended"] = True
        out["next_run"] = None
    if flow.get("enabled") is False:
        # Paused, not just off: the run guard turned it off and nobody has changed it since.
        if preloaded is not None:
            guard = preloaded["guards"].get(row["id"])
        else:
            guard = c.execute(
                "SELECT max(created_at) FROM events WHERE target=? AND action='automation.run_guard'", (row["id"],)
            ).fetchone()[0]
        out["paused"] = bool(guard and guard >= row["updated_at"])
    if hold := hold_of(c, row["id"]):
        out["hold"] = hold
    job = AO.system_key(flow)
    if job:
        known = (jobs if jobs is not None else AO.system_jobs(c)).get(job) or {}
        out["last_run"] = known.get("last") or out["last_run"]
        out["next_run"] = known.get("next")
        out["schedule"] = known.get("schedule") or (flow.get("controls") or {}).get("schedule")
    if detail:
        today = c.execute(
            "SELECT runs, dropped FROM automation_daily WHERE automation_id=? AND day=?", (row["id"], H.now()[:10])
        ).fetchone()
        out["counts"] = {"today": {"runs": today["runs"] if today else 0, "dropped": today["dropped"] if today else 0}}
    if who is not None:
        out["can_edit"] = may_change(c, who, flow, chart)
        out["can_pause"] = not row["id"].startswith(INTAKE_AUTOMATION) and may_pause(c, who, flow, out["can_edit"])
        if row["id"].startswith(INTAKE_AUTOMATION):
            out["can_end_hold"] = _may_end_intake_hold(c, who, row["id"])
    return out


def _with_questions(steps):
    out = []
    for step in steps:
        step = dict(step)
        if step.get("type") == "decide" and step.get("set"):
            try:
                step["questions"] = F.question_set(step["set"])
            except F.Invalid:
                pass  # the set was removed since the save: the step shows its name only
        if step.get("type") == "paths":
            step["paths"] = [{**path, "steps": _with_questions(path.get("steps") or [])} for path in step["paths"]]
            if step.get("otherwise") is not None:
                step["otherwise"] = {"steps": _with_questions(step["otherwise"].get("steps") or [])}
        out.append(step)
    return out


def _versioned(flow):
    return {key: flow[key] for key in VERSIONED if flow.get(key) is not None}


def _next_n(c, aid):
    """Versions are numbered in the order they were written, proposals included, so a proposal keeps its number."""
    row = c.execute("SELECT max(n) FROM automation_versions WHERE automation_id=?", (aid,)).fetchone()
    return (row[0] or 0) + 1


def _due_link(flow):
    trigger = (flow or {}).get("trigger")
    return str(trigger.get("rule_due_id") or "") if isinstance(trigger, dict) else ""


def _check_due_link(c, aid, flow, before):
    """A trigger's `rule_due_id` is its due date's own routine's alone (backend/rule_due_routine.py links it): a save,
    proposal or restore that names a due date this automation is not the routine of is refused, so no automation opens
    tasks that count toward someone else's due date. A link it already had is left as it is (a rename or pause)."""
    due_id = _due_link(flow)
    if not due_id or due_id == _due_link(before):
        return
    from . import rule_due

    if not (H._has_table(c, "rule_due_dates") and rule_due.links(c, due_id, aid)):
        raise Problem("forbidden", "Only the routine a rule's due date links may name it in rule_due_id", 403)


def _sweep_find(flow):
    """The (source, query) of a flow's sweep find step, or None."""
    sweep = (flow or {}).get("sweep")
    if not isinstance(sweep, dict):
        return None
    step = next((s for s in sweep.get("steps") or [] if isinstance(s, dict) and s.get("type") == "find"), None)
    return (step.get("source"), step.get("query") or "") if step else None


def _save(c, actor, aid, flow, before, *, current=None, summary=None, new_version=False, via=None, audit=True):
    """Write the automation, with its audit row (`audit`: a bot's new draft has none). A change to what it does
    (trigger, steps, batch) is a new version; a rename, pause or cap is not. `current` makes that pending version the
    current one instead; `new_version` writes one even when nothing it does changed (restoring an old version)."""
    _check_due_link(c, aid, flow, before)
    # Making a version current (turning on a draft, restoring a proposal) makes whoever does it the reader.
    flow.update(_bind_only_if(flow, None if current is not None else before, actor))
    now, prior = H.now(), c.execute("SELECT version FROM automations WHERE id=?", (aid,)).fetchone()
    n = prior["version"] if prior else None
    if current is not None:
        n = current
        # The version as it is made current: an Only if it changed reads as whoever makes it current.
        c.execute(
            "UPDATE automation_versions SET status='active', flow=? WHERE automation_id=? AND n=?",
            (json.dumps(_versioned(flow), sort_keys=True), aid, n),
        )
    elif new_version or prior is None or _versioned(flow) != _versioned(before or {}):
        n = _next_n(c, aid)
        c.execute(
            "INSERT INTO automation_versions(automation_id,n,actor,created_at,flow,status,summary) "
            "VALUES(?,?,?,?,?,'active',?)",
            (aid, n, actor, now, json.dumps(_versioned(flow), sort_keys=True), summary),
        )
    columns = (
        flow["name"],
        flow["owner"],
        flow.get("group") or None,
        flow["trigger"]["type"],
        int(flow["enabled"]),
        int(flow["builtin"]),
        json.dumps(flow, sort_keys=True),
        n,
        now,
    )
    # A new schedule is due at its next time after now, set here, so the time GET shows as next_run is the one the
    # scheduler runs even when its first pass comes after it.
    at = datetime.fromisoformat(now.replace("Z", "+00:00"))
    due = _iso(_due(flow["trigger"], at)) if flow["trigger"]["type"] == "schedule" else None
    if flow["trigger"]["type"] == "message" and isinstance(flow.get("sweep"), dict):
        nxt = _next_sweep(flow["sweep"], at)
        due = _iso(nxt) if nxt else None
    # Back on from past its end date: the times it missed while ended are skipped, a due run that opened then too.
    revived = flow["enabled"] and F.ended(before or {}, now) and not F.ended(flow, now)
    if flow["trigger"]["type"] == "due":
        due = _due_text(_due_after(flow["trigger"], at) if revived else D.start(flow["trigger"], at))
    if flow["trigger"]["type"] == "listening":
        due = _iso(listening.next_send(flow["trigger"], at))  # its next send time, as a schedule's next run
    if prior:
        # A due time stays through a rename, cap or group change, so the occurrence due now still runs; a new
        # schedule, or one turned back on or no longer ended, starts from the next time after now.
        again = (
            (before or {}).get("trigger") != flow["trigger"]
            or (before or {}).get("sweep") != flow.get("sweep")
            or (flow["enabled"] and not (before or {}).get("enabled"))
            or revived
        )
        # Adding a sweep to an existing automation, or changing its find source/query, resets the find watermark to now
        # so the first sweep does not replay history back to the automation's original creation time.
        before_sweep = (before or {}).get("sweep")
        new_sweep = flow.get("sweep")
        reset_found = isinstance(new_sweep, dict) and (
            not isinstance(before_sweep, dict) or _sweep_find(before) != _sweep_find(flow)
        )
        sweep_idle = any(
            step.get("type") == "find" and step.get("idle_hours")
            for step in (new_sweep or {}).get("steps") or []
            if isinstance(step, dict)
        )
        found_reset = "" if sweep_idle else now
        c.execute(
            "UPDATE automations SET name=?,owner_id=?,group_id=?,trigger_type=?,enabled=?,builtin=?,flow=?,version=?,"
            "updated_at=?,next_due_at=CASE WHEN ? THEN ? ELSE next_due_at END,"
            "found_since=CASE WHEN ? THEN ? ELSE found_since END WHERE id=?",
            (*columns, int(again), due, int(reset_found), found_reset, aid),
        )
    else:
        # A find starts at the automation's creation, so it does not act on what came before it. A stale-PR find is the
        # exception: its clock is each PR's own activity, so the PRs already idle when it is made are its first items.
        all_steps = [*(flow.get("steps") or []), *((flow.get("sweep") or {}).get("steps") or [])]
        idle = any(
            isinstance(step, dict) and step.get("type") == "find" and step.get("idle_hours") for step in all_steps
        )
        c.execute(
            "INSERT INTO automations(name,owner_id,group_id,trigger_type,enabled,builtin,flow,version,updated_at,id,"
            "created_at,created_by_id,found_since,next_due_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*columns, aid, now, actor, "" if idle else now, due),
        )
    listening.sync_sources(c, aid, flow, now)  # a listening's source rows follow its trigger
    if audit:
        audit_log.write(c, actor, "automation:" + aid, before, flow, via)
    if before and before.get("enabled") and not flow["enabled"]:
        _unhold(
            c, aid, actor, "drop", via, moot=True
        )  # turned off, by whoever: what it held is skipped, as a delete does
    source = flow.get("source")
    if (
        before
        and bool(before.get("enabled")) != bool(flow["enabled"])
        and isinstance(source, dict)
        and source.get("kind") == "routine"
        and source.get("id")
    ):
        # A converted routine turned on or off, by whoever: what read the routine's own switch still sees it.
        H.event(c, actor, "routine.updated", source["id"], {"enabled": bool(flow["enabled"]), "automation": aid})
    return _row(c, aid)


def remove(c, actor, row, via=None):
    """Delete an automation: what it holds is dropped, its unfinished runs are skipped (one mid-step finishes that step
    and stops there, `HubServices.on_hold`), and the delete is on record. The row stays, marked deleted."""
    aid = row["id"]
    _unhold(c, aid, actor, "drop", via, moot=True)
    c.execute("UPDATE automations SET deleted_at=?, enabled=0 WHERE id=?", (H.now(), aid))
    listening.sync_sources(c, aid, None)  # a deleted listening reads nothing: what it had not sent expires
    dropped = c.execute(
        "SELECT id FROM automation_runs WHERE automation_id=? AND status IN ('queued','waiting','running')", (aid,)
    ).fetchall()
    for run in dropped:
        _cancel_mail(c, run["id"])
    c.execute(
        "UPDATE automation_runs SET status='skipped',finished_at=? WHERE automation_id=? "
        "AND status IN ('queued','waiting','running')",
        (H.now(), aid),
    )
    for run in dropped:
        listening.settle(c, run["id"])  # what a dropped send held: its source is gone, so it expires
    audit_log.write(c, actor, "automation:" + aid, flow_of(row), None, via)


def follow(c, owner, old, new):
    """A teammate moved group: its automations in the old group go with it (backend/groups.py calls this)."""
    if old == new or not old:
        return
    for row in c.execute(
        "SELECT * FROM automations WHERE owner_id=? AND group_id=? AND deleted_at IS NULL", (owner, "group:" + old)
    ).fetchall():
        before = flow_of(row)
        flow = {k: v for k, v in before.items() if k != "group"} | ({"group": "group:" + new} if new else {})
        _save(c, H.TICO_ACTOR, row["id"], flow, before, via="group:" + (new or old))


def regroup(c, old, new):
    """A group was deleted: what is still in it or owned by it (its members' went with them, `follow`) moves to the
    group it was in; with none, the group tag goes and a group-owned automation goes to the top of the org."""
    gone = "group:" + old
    top = top_person(c)
    for row in c.execute(
        "SELECT * FROM automations WHERE (group_id=? OR owner_id=?) AND deleted_at IS NULL", (gone, gone)
    ).fetchall():
        before = flow_of(row)
        flow = {k: v for k, v in before.items() if k != "group"}
        if before.get("group") and before["group"] != gone:
            flow["group"] = before["group"]
        elif new:
            flow["group"] = "group:" + new
        if before["owner"] == gone:
            flow["owner"] = "group:" + new if new else "person:" + top if top else H.TICO_ACTOR
        _save(c, H.TICO_ACTOR, row["id"], flow, before, via="group:" + (new or old))


def _propose(c, actor, aid, flow, before, summary):
    """A bot's change it may not make itself: kept as a pending version that a person with edit rights restores."""
    _check_due_link(c, aid, flow, before)
    flow = _bind_only_if(flow, before, actor)
    n = _next_n(c, aid)
    c.execute(
        "INSERT INTO automation_versions(automation_id,n,actor,created_at,flow,status,summary) "
        "VALUES(?,?,?,?,?,'pending',?)",
        (aid, n, actor, H.now(), json.dumps(_versioned(flow), sort_keys=True), summary),
    )
    return n


# ---------------------------------------------------------------------------------------------------- running
def _next_batch(flow, now):
    zone = ZoneInfo((flow.get("batch") or {}).get("tz") or "UTC")
    local = now.astimezone(zone)
    times = sorted((flow.get("batch") or {}).get("times") or ["00:00"])
    for days in (0, 1):
        day = (local + timedelta(days=days)).date()
        for t in times:
            hour, minute = map(int, t.split(":"))
            at = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
            if at > local:
                return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    return H.now()


def _next_sweep(sweep, at):
    """The next scheduled sweep time strictly after `at`, in `sweep["tz"]` (honoring `weekend_times` on Sat/Sun)."""
    zone = ZoneInfo(sweep.get("tz") or "UTC")
    local = at.astimezone(zone)
    weekday_times = sorted(sweep.get("times") or [])
    has_weekend = "weekend_times" in sweep and sweep["weekend_times"] is not None
    weekend_times = sorted(sweep["weekend_times"]) if has_weekend else weekday_times
    for days in range(8):
        day = (local + timedelta(days=days)).date()
        times = weekend_times if day.weekday() >= 5 else weekday_times
        for t in times:
            hour, minute = map(int, t.split(":"))
            candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
            if candidate > local:
                return candidate.astimezone(timezone.utc)
    return None


def _trim(values, cap=VALUES_BYTES):
    """A run's values as the judge sees them: long text cut until the whole is under `cap` bytes."""
    values = json.loads(json.dumps(values, default=str))
    limit = 4000
    while len(json.dumps(values)) > cap and limit > 50:
        values = _cut(values, limit)
        limit //= 2
    return values


def _cut(node, limit):
    if isinstance(node, str):
        return node if len(node) <= limit else node[:limit] + " … (cut)"
    if isinstance(node, dict):
        return {k: _cut(v, limit) for k, v in node.items()}
    if isinstance(node, list):
        return [_cut(v, limit) for v in node[:50]]
    return node


def _spent(c, aid, rid):
    """What the automation's other runs spent in the last 30 minutes, and what its turns not priced yet hold: a hold
    counts until its turn is priced or ends, however long that takes (the tick sweeps one lost for a day)."""
    since = H.shift(H.now(), minutes=-30)
    ran = c.execute(
        "SELECT coalesce(sum(cost),0) FROM automation_runs WHERE automation_id=? AND id<>? AND started_at>=?",
        (aid, rid, since),
    ).fetchone()[0]
    held = c.execute("SELECT coalesce(sum(amount),0) FROM automation_holds WHERE automation_id=?", (aid,)).fetchone()[0]
    return float(ran or 0) + float(held or 0)


def _usual_cost(c, bot):
    """What a turn of `bot` usually costs: its last TURN_COST_SAMPLE priced turns' average, else TURN_COST."""
    rows = [
        r[0]
        for r in c.execute(
            "SELECT est_cost_usd FROM attempts WHERE bot_id=? AND est_cost_usd IS NOT NULL "
            "ORDER BY created_at DESC LIMIT ?",
            (bot, TURN_COST_SAMPLE),
        )
    ]
    return round(sum(rows) / len(rows), 6) if rows else TURN_COST


def _mark(value):
    """The `find` watermark: the (time, id) cursor of the last item finished in order, the items finished past it
    (`done`, while an earlier one waits for its retry) and how often each item past it failed (`tried`). Older rows
    hold [time, id] or the time alone."""
    try:
        mark = json.loads(value)
    except (TypeError, ValueError):
        mark = [value or "", ""]
    if isinstance(mark, list):
        mark = {"at": mark[0] if mark else "", "id": mark[1] if len(mark) > 1 else ""}
    if not isinstance(mark, dict):
        mark = {"at": str(value or ""), "id": ""}
    return {
        "at": str(mark.get("at") or ""),
        "id": str(mark.get("id") or ""),
        "done": [tuple(map(str, p)) for p in mark.get("done") or []],
        "tried": dict(mark.get("tried") or {}),
    }


def _cursor(value):
    mark = _mark(value)
    return mark["at"], mark["id"]


def _found_done(c, aid, state, ended=False):
    """Move the automation's `find` watermark past the items finished in order. An item still being worked stops it
    (the next run finds it again if this one stops). An item whose thread failed, or that a run ended without
    finishing (`ended`), stops it too and is found again by the next run, once: failing again it is passed over and
    counted as dropped. Items finished past a stop are kept in `done`, so the retry never repeats them. The watermark
    moves no further than the last item this run found: an item past it that it never saw is not passed over. A
    together find's thread holds all its items (`found`), each counted on its own: handed off only once its task started
    (`settled`), whatever the run did after, and left new with no try when its turn did not start."""
    found = c.execute("SELECT found_since FROM automations WHERE id=?", (aid,)).fetchone()
    mark = _mark(found[0] if found else "")
    finished = {p: True for p in mark["done"]}
    reach = ("", "")
    for thread in (t for t in state.get("threads") or [] if t.get("item") is not None and not t.get("split")):
        value = thread.get("value") if isinstance(thread.get("value"), dict) else {}
        places = [(str(at), str(ident)) for at, ident in thread.get("found") or []] or [
            (str(value.get("at") or ""), str(value.get("id") or ""))
        ]
        reach = max(reach, *places)
        together = bool(thread.get("found"))
        gathered = bool(thread.get("gathered"))
        if (
            thread.get("settled") is True
            or (not together and thread["state"] == E.DONE)
            or (gathered and thread["state"] == E.DONE and thread.get("settled") is not False)
        ):
            for place in places:
                mark["tried"].pop(place[1], None)
                finished[place] = True
        elif thread.get("settled") is False or (together and thread["state"] == E.DONE):
            for place in places:  # stopped by the cap or screening, overflow, or done without its turn: new, no try
                finished.setdefault(place, False)
        elif thread["state"] == E.FAILED or ended:
            if not thread.get("counted"):  # once per thread, however often the run is saved
                thread["counted"] = True
                over = []
                for _, ident in places:
                    tries = int(mark["tried"].get(ident) or 0) + 1
                    if tries >= ITEM_TRIES:
                        mark["tried"].pop(ident, None)
                        over.append(ident)
                        _count(c, aid, "dropped")
                    else:
                        mark["tried"][ident] = tries
                thread["passed_over"] = over
            over = thread.get("passed_over")  # True on a run saved before it held ids
            for place in places:
                finished[place] = over is True or place[1] in (over or ())
        else:
            for place in places:
                finished.setdefault(place, False)
    cursor = (mark["at"], mark["id"])
    for place in sorted(finished):
        if place <= cursor:
            continue
        if not finished[place] or place > reach:
            break
        cursor = place
    after = {
        "at": cursor[0],
        "id": cursor[1],
        "done": [list(p) for p in sorted(finished) if p > cursor and finished[p]],
        "tried": mark["tried"],
    }
    if not found or _mark(found[0]) != _mark(json.dumps(after)):
        c.execute("UPDATE automations SET found_since=? WHERE id=?", (json.dumps(after), aid))


def _held(c, aid, rid):
    """The ids of items the automation's other unfinished runs are working on: a `find` leaves them to those runs."""
    out = set()
    for row in c.execute(
        "SELECT saved_state FROM automation_runs WHERE automation_id=? AND id<>? "
        "AND status IN ('queued','running','waiting','held')",
        (aid, rid),
    ):
        for thread in json.loads(row[0] or "{}").get("threads") or []:
            if thread.get("item") is not None and not thread.get("split") and isinstance(thread.get("value"), dict):
                if thread.get("found"):
                    out.update(str(ident) for _, ident in thread["found"])
                else:
                    out.add(str(thread["value"].get("id")))
    return out


# The automation steps whose words go to someone, and the arguments that hold them, checked against org rules
# (backend/org_rule_check.py) when the automation acts as a bot.
RULE_CHECKED = {
    "create_task": ("title", "body"),
    "assign": ("text", "note"),
    "label": ("text", "note"),
    "note": ("text", "note"),
    "wake_bot": ("text", "prompt"),
    "post_update": ("text", "body"),
    "send_reply": ("body", "text"),
}


def _rule_key(do, args):
    """The argument a warned step's reader gets, which its warning line goes on: the first checked argument the step
    sets; a new task, its body (a title is kept whole); a post of the turn's own output, its `text` (what
    `_post_update` posts); an assign, its hand-off `note`."""
    if do == "create_task":
        return "body"
    keys = RULE_CHECKED.get(do) or ()
    key = next((k for k in keys if args.get(k)), None)
    if key:
        return key
    if do == "post_update":
        return "text"
    if do == "assign" and args.get("owner"):
        return "note"
    return None


def _reply_addresses(values):
    """The addresses a mail reply goes to: the message's sender and the others it was sent to."""
    message = A._message(values) or {}
    if message.get("source") == "slack":
        return []
    mailbox = str(message.get("mailbox") or "").strip().lower()
    found = [
        str(a).strip().lower()
        for a in [message.get("from"), *(message.get("to") or []), *(message.get("cc") or [])]
        if a and "@" in str(a)
    ]
    return sorted({a for a in found if a != mailbox})


def _reply_audience(c, auto, args, values):
    """Who a reply step's words reach. In Slack: the room its bot posts in (the operator, or a shared room's people)
    and the person who wrote. By mail: the roster people it is addressed to."""
    from . import org_rule_check

    message = A._message(values) or {}
    if message.get("source") != "slack":
        return org_rule_check.mail_recipients(c, _reply_addresses(values))
    out = [str(message.get("from") or "").replace("person:", "human:")]
    bot = A.R._slug(args.get("bot")) or A._owner_bot(c, auto)
    bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
    if bot:
        from . import rooms

        if rooms.thread_mode(c, bot) == rooms.SHARED:
            room = c.execute(
                "SELECT id FROM conversations WHERE scope='shared' AND room_key=? AND closed_at IS NULL "
                "ORDER BY COALESCE(last_message_at,created_at) DESC LIMIT 1",
                (bot,),
            ).fetchone()
            out += (H.conversation(c, room["id"]) or {}).get("participants") or [] if room else []
        operator = c.execute("SELECT owner_id FROM bot_config WHERE bot=?", (bot,)).fetchone()
        if operator and operator["owner_id"]:
            out.append(H.human_actor(operator["owner_id"]))
    return out


def _rule_audience(c, auto, do, args, values):
    """Who a step's words reach, for a rule's With: a new task's owner, the run's task's owner and requester, the bot
    a note or wake goes to, a reply's people, and the whole company for an update."""
    from . import org_rule_check

    out = []
    try:
        task = A.task_of(c, auto, values)
    except ValueError:
        task = None
    if do == "send_reply":
        out += _reply_audience(c, auto, args, values)
    if do == "post_update":
        out += org_rule_check.company(c)
    if do in ("create_task", "assign") and args.get("owner"):
        owner = str(args["owner"]).replace("person:", "human:")
        out.append(H.resolve_actor(c, owner) or (owner if ":" in owner else "bot:" + owner))
    if do in ("assign", "label", "note") and task:
        out += [task["owner_id"], task["requester_id"]]
    if do in ("note", "wake_bot") and args.get("bot"):
        bot = str(args["bot"]).removeprefix("bot:")
        out.append("bot:" + (H.resolve_bot(c, bot) or {}).get("id", bot))
    if do == "wake_bot" and not args.get("bot") and A._owner_bot(c, auto):
        out.append("bot:" + A._owner_bot(c, auto))
    return sorted({a for a in out if a and a not in ("human:", "bot:")})


def _warned_args(c, auto, gate, do, args, key, values):
    """A warned step's arguments: the warning line on the argument its reader gets (`key`, from `_rule_key`): a post
    of the turn's output posts that output with the line first. An assign with no note of its own keeps its arguments:
    its line goes before the note the task already has (`_warned_run`), not on the hand-off's why."""
    from . import org_rule_check

    if not (gate and gate.get("warn") and key):
        return args
    said = args.get(key)
    if not said and do == "post_update":
        said = A._turn_output(values).get("text")
    if not said and do == "assign":
        return args
    if do == "create_task":  # its own task, warning and all: never a reuse comment that would not carry the line
        args = {k: v for k, v in args.items() if k != "reuse"}
    return {**args, key: org_rule_check.warned_text(gate, str(said or "")).rstrip()}


def _warned_run(c, auto, run_id, gate, do, args, values, step=None):
    """A step's write (`A.run`) with its warning line: an assign that says nothing of its own puts the line before the
    task's note, which stays whole, in one savepoint with the hand-off, so a refused hand-off leaves the note as it
    was. Any other step carries its line in its arguments (`_warned_args`)."""
    from . import org_rule_check

    if not (gate and gate.get("warn") and do == "assign" and not any(args.get(k) for k in RULE_CHECKED["assign"])):
        return A.run(c, auto, run_id, do, args, values, step=step)
    c.execute("SAVEPOINT warned_hand_off")
    try:
        task = A.task_of(c, auto, values)
        if task:
            note = org_rule_check.warned_note(gate, task.get("note") or "")
            H.task_update(c, A._actor(c, auto), task["id"], note=note, seen_version=task["version"])
        result = A.run(c, auto, run_id, do, args, values, step=step)
    except (H.Refused, Problem, ValueError) as exc:
        result = A._fail(getattr(exc, "detail", None) or exc)
    if isinstance(result, dict) and result.get("ok") is False:
        c.execute("ROLLBACK TO warned_hand_off")
    c.execute("RELEASE warned_hand_off")
    return result


class TaskMoved(Exception):
    """The task a step was checked on changed before its write: nothing is written, and the step checks again."""


RULE_TRIES = 3  # checks of one step whose task keeps changing under it, before the step fails


def replay_step(c, bot, hold, replay, ingest, gate=None):
    """Send anyway on a held automation step: the step runs once, as its automation acts now, with no second check of
    the rules it was held on (a newer rule's Warn, `gate`, goes on the step's text)."""
    row = c.execute("SELECT * FROM automations WHERE id=?", (replay["automation"],)).fetchone()
    if not row:
        raise Problem("not_found", "The automation is gone", 409)
    auto = {"id": row["id"], "flow": flow_of(row), "assistant_bot": "", "chain": replay.get("chain") or []}
    if A.acts_as(c, auto) != hold["author"]:
        # The output was approved as the held bot's: run as anyone else (a new owner, a group's new lead), it would
        # write under another bot's permissions and rules. That is a new, checked write.
        raise Problem(
            "changed",
            "Who this automation acts as changed since it was held; it stays held. Run it again to check it.",
            409,
        )
    args = replay["args"]
    if replay["do"] == "create_task":  # what was approved is a new task, never a comment on one chosen at replay
        args = {k: v for k, v in args.items() if k != "reuse"}
    args = _warned_args(c, auto, gate, replay["do"], args, _rule_key(replay["do"], args), replay["values"])
    chain, via = CHAIN.set(tuple(auto["chain"])), H.VIA.set("automation:" + row["id"])
    try:
        return _warned_run(c, auto, replay["run"], gate, replay["do"], args, replay["values"], step=replay.get("step"))
    finally:
        H.VIA.reset(via)
        CHAIN.reset(chain)


def replay_audience(c, bot, replay):
    """Who a held step would reach now (org_rule_check._same_audience), counted as its check counted them."""
    row = c.execute("SELECT * FROM automations WHERE id=?", (replay["automation"],)).fetchone()
    if not row:
        raise Problem("not_found", "The automation is gone", 409)
    auto = {"id": row["id"], "flow": flow_of(row), "assistant_bot": "", "chain": replay.get("chain") or []}
    return _rule_audience(c, auto, replay["do"], replay["args"], replay["values"])


class ClaimLapsed(BaseException):
    """This worker's claim on the run lapsed (the tick took it back, and another claim may hold it): stop without
    writing effects. A run dropped, turned off or held under this claim is not lapsed: its step finishes and the
    settlement in Hub.go keeps what it did (`on_hold` stops the next step)."""


class HubServices:
    """The executor's services in the hub. Each call with an effect takes its own short transaction, acting as the
    automation's owner with `via: automation:<id>` on what it logs and its chain on what it writes."""

    def __init__(self, hub, row, flow, run_id, chain, token=None):
        self.hub, self.row, self.flow, self.run_id, self.chain = hub, row, flow, run_id, chain
        self.token = token  # the claim this worker runs the run under (Hub.claim)
        self.auto = {
            "id": row["id"],
            "flow": flow,
            "assistant_bot": hub.settings.assistant_bot,
            "chain": list(chain),
            "settings": hub.settings,
            "store": hub.store,
            "vault": getattr(getattr(hub.app, "state", None), "vault", None),
        }
        self.dirty = False

    def _write(self, fn):
        chain, via = CHAIN.set(self.chain), H.VIA.set("automation:" + self.row["id"])
        try:
            with self.hub.store.transaction() as c:
                return fn(c)
        finally:
            H.VIA.reset(via)
            CHAIN.reset(chain)

    def _once(self, ctx, fn):
        """An effect done once per `<run id>:<step record>`: a resumed run that repeats the step gets the first
        answer back, written in the same transaction as the effect."""
        key = f"{self.run_id}:{ctx['key']}"
        self.dirty = True

        def work(c):
            if not c.execute(
                "SELECT 1 FROM automation_runs WHERE id=? AND claim_token=?", (self.run_id, self.token)
            ).fetchone():
                raise ClaimLapsed(self.run_id)
            done = c.execute("SELECT result FROM automation_effects WHERE key=?", (key,)).fetchone()
            if done:
                return json.loads(done[0])
            result = fn(c)
            c.execute(
                "INSERT INTO automation_effects(key,run_id,created_at,result) VALUES(?,?,?,?)",
                (key, self.run_id, H.now(), json.dumps(result, default=str)),
            )
            return result

        return self._write(work)

    def now(self):
        return H.now()

    def next_batch(self):
        return _next_batch(self.flow, datetime.now(timezone.utc))

    def spent_30m(self):
        with self.hub.store.read() as c:
            return _spent(c, self.row["id"], self.run_id)

    def question_set(self, ref):
        return F.question_set(ref)

    def state_fields(self, ref):
        from clients import judge as J

        try:
            return list(J.load_set(str(ref).partition("@")[0]).get("state") or []) or None
        except (J.JudgeError, OSError, ValueError):
            return None

    def judge(self, values, questions, label):
        from clients import judge as J
        from . import limits
        from .judge import DECIDE_CALL, audit_detail, release_call, reserve_call, server_engine

        store = self.hub.store
        with store.read() as c:
            engine = server_engine(store, c, self.hub.app.state.judge)
            scope = A.acts_as(c, self.auto) or H.TICO_ACTOR
            if engine is None or limits.over(c, scope, DECIDE_CALL, at=limits.clock_ms()):
                return None
        J.validate(values, questions, label)
        taken = reserve_call(store, scope, DECIDE_CALL)
        if isinstance(taken, limits.Limited):
            return None
        try:
            result = engine(_trim(values), questions, label)
        except J.JudgeError as exc:
            code = J.error_code(exc)
            if code in ("spend_cap", "unconfigured") or (code == "invalid" and not exc.status):
                release_call(store, taken)
            raise
        self.dirty = True
        self._write(
            lambda c: H.event(
                c,
                A.acts_as(c, self.auto) or H.TICO_ACTOR,
                "judge.call",
                label,
                {
                    "label": label,
                    "automation": self.row["id"],
                    "run": self.run_id,
                    **audit_detail(result),
                    "answers": J.summary(result["answers"]),
                },
            )
        )
        return result

    def judge_many(self, items, label):
        """Several find items' Decide calls (backend/automation_engine.py `_judge`): `items` are (values, questions)
        pairs, asked in as few calls as fit (backend/decide_groups.py), one `judge.call` row per call. Each item's
        reply is its own result, or the exception its call ended in; None when Decide is off."""
        from clients import judge as J
        from . import decide_groups as DG
        from . import limits
        from .judge import DECIDE_CALL, release_call, reserve_call, server_engine

        store = self.hub.store
        with store.read() as c:
            engine = server_engine(store, c, self.hub.app.state.judge)
            scope = A.acts_as(c, self.auto) or H.TICO_ACTOR
            if engine is None or limits.over(c, scope, DECIDE_CALL, at=limits.clock_ms()):
                return None

        def charged(state, questions, called=None):
            taken = reserve_call(store, scope, DECIDE_CALL)
            if isinstance(taken, limits.Limited):
                raise J.JudgeError("budget", taken.words(), 429)
            try:
                return engine(state, questions, called)
            except J.JudgeError as exc:
                code = J.error_code(exc)
                if code in ("spend_cap", "unconfigured") or (code == "invalid" and not exc.status):
                    release_call(store, taken)
                raise

        pairs = [(_trim(values), questions) for values, questions in items]
        replies, calls = DG.ask(charged, pairs, label, max(E.GROUP, len(pairs)))
        replies = [None if isinstance(r, J.JudgeError) and J.error_code(r) == "budget" else r for r in replies]
        sent = [call for call in calls if call.sent]
        if sent:
            self.dirty = True

            def audit(c):
                who = A.acts_as(c, self.auto) or H.TICO_ACTOR
                for call in sent:
                    H.event(
                        c,
                        who,
                        "judge.call",
                        label,
                        DG.audit_row(call, label, automation=self.row["id"], run=self.run_id),
                    )

            self._write(audit)
        return replies

    def _screened(self, bot, values):
        """A webhook run's call, screened for prompt injection before a bot gets work from it (backend/screening.py);
        None for any other run. Outside every transaction: it may wait on the decision model."""
        if self.row.get("trigger_type") != "webhook" or not bot:
            return None
        from . import screening

        return screening.automation_check(self.hub.store, self.hub.app.state.judge, values, bot)

    def act(self, do, args, ctx):
        found = None
        # A create_task is one occurrence task per producing action: its producer, `<step>@<slot>`, from
        # automation_engine._filter. Every other action is ordered under the step's own id, so a step's mail actions on
        # one message form one chain.
        ident = (ctx.get("producer") or ctx.get("step")) if do == "create_task" else ctx.get("step")
        if do == "create_task":
            owner = str(args.get("owner") or "")
            bot = owner[4:] if owner.startswith("bot:") else "" if ":" in owner else owner
            if bot:
                with self.hub.store.read() as c:
                    bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
            found = self._screened(bot, ctx["values"]) if bot else None
            if found and found["action"] != "pass":
                args = self._screened_task(found, bot, args, ctx["values"])
        for _ in range(RULE_TRIES):
            rule = self._rule_check(do, args, ctx["values"], ctx.get("step"))
            try:
                result = self._once(ctx, lambda c, rule=rule: self._ruled(c, rule, do, args, ctx["values"], step=ident))
                break
            except TaskMoved:
                continue  # rolled back, nothing written or recorded: check it as it is now
        else:
            raise RuntimeError("The task kept changing while this step's rule check ran; nothing was done")
        if found and found["action"] != "pass" and isinstance(result, dict) and result.get("task"):
            from . import screening

            self._write(
                lambda c: screening.note(
                    c,
                    found,
                    "webhook",
                    result["task"],
                    bot=bot,
                    to=args.get("owner") if found["action"] == "hold" else None,
                )
            )
        return result

    def _rule_text(self, c, do, args, values, hide_private=False):
        """What a step says, as the rule check reads it, and the argument a warning line goes on. A task handed to a
        new owner (`assign`) says its title and what it asks (`H.task_words`) to them, with or without a note.
        `hide_private`: a private task's title and words are left out (a hold's reviewer may not read the task)."""
        keys = RULE_CHECKED.get(do)
        if not keys:
            return "", None
        text = "\n\n".join(str(args[k]) for k in keys if args.get(k))
        reuse = args.get("reuse") if do == "create_task" else None
        if isinstance(reuse, dict) and reuse.get("comment"):  # what it writes on an open task instead of filing one
            text = "\n\n".join(filter(None, (text, str(reuse["comment"]))))
        if do == "post_update" and not text:
            text = str(A._turn_output(values).get("text") or "")
        if do == "assign" and args.get("owner"):
            try:
                task = A.task_of(c, self.auto, values)
            except ValueError:
                task = None
            if task:
                said = (
                    "Assigned: a private task"
                    if hide_private and H.task_private(c, task)
                    else f"Assigned: {task['title']}\n\n{H.task_words(c, task['id'])}".rstrip()
                )
                text = "\n\n".join(filter(None, (text, said)))
        return text, _rule_key(do, args)

    def _rule_check(self, do, args, values, step=None):
        """The org rule check of what this step writes, when the automation acts as a bot (backend/org_rule_check.py):
        outside every transaction, as Decide's own calls are. A person's automation is never checked."""
        from . import org_rule_check
        from .auth import Identity

        store = self.hub.store
        with store.read() as c:
            if do not in RULE_CHECKED or not org_rule_check.in_force(c):
                return None  # no rule in force: the step's audience (a roster read) is never resolved
            text, _ = self._rule_text(c, do, args, values)
            if not text:
                return None
            author = A.acts_as(c, self.auto)
            if not author or not H.is_bot(author):
                return None
            recipients = _rule_audience(c, self.auto, do, args, values)
            task = None
            if do == "assign":
                try:
                    task = A.task_of(c, self.auto, values)
                except ValueError:
                    pass
        addresses = _reply_addresses(values) if do == "send_reply" else []
        context = {
            "automation": self.flow.get("name") or self.row["id"],
            "step": do,
            "step_id": step or "",
            **({"to": addresses} if addresses else {}),
        }
        return org_rule_check.preflight(
            store,
            self.hub.app.state.judge,
            Identity(author, "bot"),
            "automation",
            text,
            recipients,
            context=context,
            obj=f"{task['id']}@{task['version']}" if task else "",
        )

    def _ruled(self, c, rule, do, args, values, step=None):
        """The step inside its write: held by a rule, nothing is done and the run goes on with the step failed. A task
        an assign was checked on that changed since (its version) is still held by a verdict that held; any other
        verdict is stale, so nothing is written (`TaskMoved`) and `act` checks the task again outside the write."""
        if rule:
            from . import org_rule_check

            # The reviewer's copy leaves a private task's words out; the hold keeps what was judged for its recheck.
            judged, key = self._rule_text(c, do, args, values)
            text, _ = self._rule_text(c, do, args, values, hide_private=True)
            gate = org_rule_check.apply(
                c,
                rule,
                text,
                {
                    "automation": self.row["id"],
                    "run": self.run_id,
                    "do": do,
                    "args": args,
                    "values": _trim(values),
                    "step": step,
                    "chain": list(self.chain),
                },
                tell=True,
                obj_now=org_rule_check.current_obj(c, rule.get("obj")),
                judged=judged,
            )
            if gate and gate.get("moved"):
                raise TaskMoved()
            if gate and gate.get("held"):
                return {"ok": False, "detail": "held by a rule", "held": gate["held"]["id"]}
            args = _warned_args(c, self.auto, gate, do, args, key, values)
            return _warned_run(c, self.auto, self.run_id, gate, do, args, values, step=step)
        return A.run(c, self.auto, self.run_id, do, args, values, step=step)

    def _screened_task(self, found, bot, args, values):
        """A create_task step's arguments after screening: held for a person, or with the warning line first."""
        from . import screening

        # It files its own task, warning and all: never a comment on an open one for the same break (`reuse`).
        args = {k: v for k, v in args.items() if k != "reuse"}
        body = str(args.get("body") or args.get("title") or "")
        if found["action"] == "hold":
            with self.hub.store.read() as c:
                person = screening.automation_person(c, values, self.flow.get("owner"), bot)
                name = screening._name(c, bot)
            if person:
                return {
                    **args,
                    "owner": person,
                    "title": screening.held_title(args.get("title")),
                    "body": screening.held_body(found, bot, name, body),
                }
            found["action"] = "warn"
        return {**args, "body": screening.warning_line(found) + "\n\n" + body}

    def start_turn(self, who, prompt, ctx, wait):
        """The cap check and the start in one write: the turns of runs going at once cannot each see room under the
        cap. A started turn holds its bot's usual cost until it is priced. On a webhook's run the call is screened
        first: at `hold` the turn is not started and its prompt is a held task for a person (`held` in the answer)."""
        cap = (self.flow.get("spend_cap") or {}).get("per_30m")
        bot = who[4:] if who.startswith("bot:") else ""
        if bot:
            with self.hub.store.read() as c:
                bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        found = self._screened(bot, ctx["values"])
        person = None
        if found and found["action"] == "hold":
            from . import screening

            with self.hub.store.read() as c:
                person = screening.automation_person(c, ctx["values"], self.flow.get("owner"), bot)
            if not person:
                found["action"] = "warn"
        if found and found["action"] == "warn":
            from . import screening

            prompt = screening.warning_line(found) + "\n\n" + prompt

        def work(c):
            if person:
                from . import screening

                name = str(self.flow.get("name") or self.row["id"])
                from . import person_asks

                task = person_asks.task_for(
                    c,
                    A._actor(c, self.auto),
                    screening.held_title(name),
                    screening.held_body(found, bot, screening._name(c, bot), prompt),
                    person,
                    question=screening.HELD_ASK,
                    why=screening.HELD_WHY,
                    asker=person_asks.agent_ops(),  # never the automation's lead: screening is Tico's own notice
                    deduplicate=False,
                )
                screening.note(c, found, "webhook", task["id"], bot=bot, to=person)
                return {"ref": task["id"], "held": True}
            if cap is not None and _spent(c, self.row["id"], self.run_id) + float(ctx.get("cost") or 0) >= float(cap):
                return None
            started = A.start_turn(
                c,
                self.auto,
                self.run_id,
                ctx["step"],
                who,
                prompt,
                self.hub.settings.assistant_bot,
                ctx["key"],
                label=ctx.get("label"),
                about=ctx.get("about"),
                run_model=ctx.get("run_model"),
                # A together find runs on a schedule: a `due` it sees is a sample's, never an occurrence to reuse.
                occurrence=None if F.together(self.flow) else ctx["values"].get("due"),
            )
            if found and found["action"] == "warn":
                from . import screening

                screening.note(c, found, "webhook", started["ref"], bot=bot)
            c.execute(
                "INSERT OR REPLACE INTO automation_holds(ref,automation_id,run_id,amount,created_at) VALUES(?,?,?,?,?)",
                (started["ref"], self.row["id"], self.run_id, _usual_cost(c, started["turn"]["bot"]), H.now()),
            )
            return started

        return self._once(ctx, work)

    def find(self, source, query, limit, idle_hours=None):
        """Items after the watermark, which moves only as items are finished (`_found_done`)."""
        self.dirty = True
        with self.hub.store.read() as c:
            found = c.execute("SELECT found_since FROM automations WHERE id=?", (self.row["id"],)).fetchone()
            mark = _mark(found[0] if found else "")
            mailboxes = ()
            if source == "mail":
                owned = owner_mailboxes(c, self.flow["owner"])
                trig = self.flow.get("trigger") or {}
                if trig.get("type") == "message":
                    inbox = str(trig.get("inbox") or "").strip().lower()
                    mailboxes = [m for m in owned if m.lower() == inbox] if "@" in inbox else []
                else:
                    mailboxes = owned
            return A.find(
                c,
                self.auto,
                source,
                query,
                limit,
                (mark["at"], mark["id"]),
                mailboxes=mailboxes,
                skip=_held(c, self.row["id"], self.run_id) | {ident for _, ident in mark["done"]},
                idle_hours=idle_hours,
            )

    def on_hold(self):
        """Whether no further step may start: the run guard put the automation on hold since this run was claimed, the
        run was dropped meanwhile (it is no longer `running`), or this worker's claim lapsed (the tick took the run back
        after STALE_MINUTES without a save, and another worker may have it now)."""
        with self.hub.store.read() as c:
            run = c.execute("SELECT status, claim_token FROM automation_runs WHERE id=?", (self.run_id,)).fetchone()
            return (
                _hold_row(c, self.row["id"]) is not None
                or not run
                or run["status"] != "running"
                or run["claim_token"] != self.token
            )

    def checkpoint(self, state):
        """Save the run after a step that did something, before the next one starts."""
        if not self.dirty:
            return
        self.dirty = False

        def work(c):
            # Only under this worker's claim: once the tick has taken the run back, the save is the next worker's.
            if not c.execute(
                "UPDATE automation_runs SET saved_state=?,cost=?,claimed_at=? WHERE id=? AND status='running' "
                "AND claim_token=?",
                (json.dumps(state, default=str), state.get("cost", 0), H.now(), self.run_id, self.token),
            ).rowcount:
                log.warning("automation run %s: a save from a lapsed claim was dropped", self.run_id)
                return
            _found_done(c, self.row["id"], state)

        self._write(work)


# An automation's slots taken: its runs in flight (running, or waiting on a turn or a mail computer, not a batch time)
# plus the turn holds still inside their slot window whose run is not already counted. Served by automation_runs_active
# (migration 0080) and automation_holds_of, so it reads only this automation's rows. Counted once per automation per
# claim pass (Hub.claim), not once per queued candidate.
OCCUPIED = (
    "SELECT (SELECT count(*) FROM automation_runs f WHERE f.automation_id=:aid "
    "AND f.status IN ('running','waiting') AND f.wake_at IS NULL) "
    "+ (SELECT count(*) FROM automation_holds h WHERE h.automation_id=:aid AND h.created_at>:cutoff "
    "AND h.run_id NOT IN (SELECT f.id FROM automation_runs f WHERE f.automation_id=:aid "
    "AND f.status IN ('running','waiting') AND f.wake_at IS NULL))"
)


class RunClaim(NamedTuple):
    """A run this worker holds, and the claim's token that its saves and its settling must carry."""

    id: str
    token: str


class Hub:
    """What draining needs: the store, the settings and the app's judge."""

    def __init__(self, app, store):
        # The app weakly: the store outlives its app in places (tico_storage keeps each live store), and a strong
        # link here would keep every app and its thread pools alive with it.
        self._app, self.store, self.settings = weakref.ref(app), store, store.settings
        self.lock = threading.Lock()
        self.worker = None  # the queue's drain worker (backend/drains.py) while the server runs one
        # Which half of a budgeted pass goes first. They take turns on every budgeted pass, the re-pass after a spent
        # budget included, so neither half waits behind the other for more than one pass: fairness over time.
        self.mail_first = False

    @property
    def app(self):
        return self._app()

    def claim(self):
        # An automation's runs in flight (running, or waiting on a turn or a mail computer, not a batch time) are
        # capped: a backlog of triggers (a first mail sync) starts MAX_IN_FLIGHT at a time, and the rest wait queued
        # until one of them finishes or its turns answer. A run that ended with a turn still going (its last step is
        # an llm step, which does not wait) keeps its slot through that turn's hold, which lapses after
        # TURN_SLOT_MINUTES so a turn that never reports cannot block the automation.
        cutoff = H.shift(H.now(), minutes=-TURN_SLOT_MINUTES)
        # An empty queue (the usual case, every drain pass) is seen on a read: the write lock is for a claim.
        with self.store.read() as c:
            if not c.execute("SELECT 1 FROM automation_runs WHERE status='queued' LIMIT 1").fetchone():
                return None
        with self.store.transaction() as c:
            occupied = {}  # automation id -> slots taken, counted once for this pass
            pick = None
            queued = c.execute(
                "SELECT id, automation_id FROM automation_runs WHERE status='queued' ORDER BY started_at"
            )
            for r in queued:
                aid = r["automation_id"]
                if aid not in occupied:
                    occupied[aid] = c.execute(OCCUPIED, {"aid": aid, "cutoff": cutoff}).fetchone()[0]
                if occupied[aid] < MAX_IN_FLIGHT:
                    pick = r["id"]
                    break
            queued.close()  # the write below must not run under a read still open on the table
            if pick is None:
                return None
            token = outbox.new_token()
            c.execute(
                "UPDATE automation_runs SET status='running',claimed_at=?,claim_token=? WHERE id=? AND status='queued'",
                (H.now(), token, pick),
            )
            return RunClaim(pick, token)

    def drain(self, limit=200, budget=None):
        """Advance queued runs, then Workspace mail; each pass is bounded so one request never drains forever. With a
        `budget` (backend/drains.py) both share it: nothing new is claimed once it is spent, and the two take turns
        going first, so a long queue of runs never keeps the mail waiting for ever (or the other way round)."""
        from . import drains

        def runs():
            done = 0
            while done < limit and drains.left(budget):
                claimed = self.claim()
                if not claimed:
                    break
                self.go(claimed)
                done += 1
            return done

        if budget is not None:
            self.mail_first = not self.mail_first
            if self.mail_first:
                drain_workspace_mail(self.store, budget=budget)
                return runs()
        done = runs()
        drain_workspace_mail(self.store, budget=budget)
        return done

    def drain_now(self, wait=None):
        """A drain asked for now (the doorbell, a manual run). With the server's worker running it wakes the worker
        (one more pass after the one in progress, never a second beside it) and, given `wait` seconds, waits for that
        pass to end; without one it drains here, as before."""
        worker = self.worker
        if worker is None:
            return self.drain()
        ticket = worker.wake()
        if wait:
            worker.wait(ticket, wait)
        return None

    def go(self, claimed):
        """Advance a claimed run and settle it. True when this claim settled it; False when the claim lapsed first (the
        tick took the run back after STALE_MINUTES without a save): then what this worker found is logged and dropped,
        and the run, its cost and its parked turn answers are left to the claim that replaced it."""
        rid, token = claimed
        with self.store.read() as c:
            run = dict(c.execute("SELECT * FROM automation_runs WHERE id=?", (rid,)).fetchone())
            if run["claim_token"] != token:
                log.warning("automation run %s: its claim lapsed before it started; left to the claim that has it", rid)
                return False
            if run["automation_id"].startswith(INTAKE_AUTOMATION):
                flow_rows = None
            else:
                flow_rows = (
                    c.execute("SELECT * FROM automations WHERE id=?", (run["automation_id"],)).fetchone(),
                    c.execute(
                        "SELECT flow FROM automation_versions WHERE automation_id=? AND n=?",
                        (run["automation_id"], run["version"]),
                    ).fetchone(),
                )
        if flow_rows is None:
            return self._go_intake(run, token)
        row, version = flow_rows
        state = json.loads(run["saved_state"] or "{}")
        try:
            # What it does comes from the run's version; its owner, cap and the rest are as they are now.
            flow = {**{k: v for k, v in flow_of(row).items() if k not in VERSIONED}, **json.loads(version["flow"])}
            if str(run.get("trigger_ref") or "").startswith("sweep:") and isinstance(flow.get("sweep"), dict):
                flow = {**flow, "steps": flow["sweep"].get("steps") or [], "batch": None, "_sweep_run": True}
            checking = "only_if" not in state
            state = _only_if(self.app, flow, state)
            if checking and state.get("only_if") and state.get("status") != "skipped":
                # A passing check is saved under this claim before the first step: a run its claim lapsed on and
                # that is picked up again goes on from it, and is never skipped after a step had an effect.
                with self.store.transaction() as c:
                    kept = c.execute(
                        "UPDATE automation_runs SET saved_state=? WHERE id=? AND status='running' AND claim_token=?",
                        (json.dumps(state, default=str), rid, token),
                    ).rowcount
                if not kept:
                    log.warning("automation run %s: its claim lapsed during its Only if check", rid)
                    return False
            if state.get("status") != "skipped":
                services = HubServices(self, dict(row), flow, rid, tuple(json.loads(run["chain"] or "[]")), token)
                with SRC.writing_as(SRC.automation_key(row["id"])):  # Tico lines its steps write name it
                    state = E.advance(flow, state, services)
        except ClaimLapsed:
            log.warning("automation run %s: its claim lapsed before an effect", rid)
            return False
        except Exception as exc:  # noqa: BLE001 - a bug in a run fails that run, not the drain
            state = {**state, "status": "failed", "error": (str(exc) or type(exc).__name__)[:300]}
        with self.store.transaction() as c:
            now = c.execute("SELECT status, claim_token FROM automation_runs WHERE id=?", (rid,)).fetchone()
            if now["claim_token"] != token:
                log.warning(
                    "automation run %s: a late result (%s, cost %s) from a lapsed claim was dropped; the run is %s",
                    rid,
                    state.get("status"),
                    state.get("cost", 0),
                    now["status"],
                )
                return False
            _take_parked(c, rid, state)
            settle_mail(c, state)  # in the same write as the save, so a result reported meanwhile is not lost
            if now["status"] == "skipped":
                # Dropped (or its automation turned off or deleted) during the step: what the step did is saved (with
                # the answers and costs of turns that ended meanwhile, taken above), the items it finished are
                # done, the run stays skipped, and nothing it queued is sent.
                state["status"] = "skipped"
                _found_done(c, run["automation_id"], state)
                _cancel_mail(c, rid, state)
                c.execute(
                    "UPDATE automation_runs SET cost=?,saved_state=?,claimed_at=NULL,claim_token=NULL WHERE id=?",
                    (state.get("cost", 0), json.dumps(state, default=str), rid),
                )
                return True
            status = state["status"]
            if any(t.get("state") == E.READY for t in state.get("threads") or []) and status not in ("failed",):
                # Put on hold while a step ran: it finished that step and stopped, and waits held, not queued.
                status = state["status"] = _runnable(c, run["automation_id"])
            if status == "failed":
                _cancel_mail(c, rid, state)
            if status == "skipped" and (state.get("only_if") or {}).get("reason"):
                # Its Only if missed: a drop, with its row and reason, and not a run as well on the day it arrived.
                c.execute(
                    "UPDATE automation_daily SET runs=max(runs-1,0) WHERE automation_id=? AND day=?",
                    (run["automation_id"], str(run["started_at"])[:10]),
                )
                _count(c, run["automation_id"], "dropped")
            _found_done(c, run["automation_id"], state, ended=status not in ("waiting", "queued", "held"))
            waits = [
                t["wait"]["until"] for t in state.get("threads", []) if (t.get("wait") or {}).get("kind") == "batch"
            ]
            if status == "waiting":
                state["waiting_since"] = H.now()  # a turn's day to answer runs from here, not from the run's start
            c.execute(
                "UPDATE automation_runs SET status=?,cost=?,saved_state=?,finished_at=?,wake_at=?,claimed_at=NULL,"
                "claim_token=NULL WHERE id=?",
                (
                    status,
                    state.get("cost", 0),
                    json.dumps(state, default=str),
                    None if status in ("waiting", "queued", "held") else H.now(),
                    min(waits) if waits and status == "waiting" else None,
                    rid,
                ),
            )
            if status == "failed":
                _due_failed(c, rid, _run_error(state))
            # An ended listening run's items: sent if a step delivered them, else waiting again.
            listening.settle(c, rid)
            if status not in ("waiting", "held"):
                _ring(c)  # queued again, or done: a run of this automation that the cap held back can start now
        return True

    def _go_intake(self, run, token):
        from . import channel_hooks, outside_intake

        with self.store.transaction(notify=True) as c:
            current = c.execute("SELECT * FROM automation_runs WHERE id=?", (run["id"],)).fetchone()
            if not current or current["claim_token"] != token:
                return False
            state = json.loads(current["saved_state"])
            status = current["status"]
            wake_at = None
            if status == "running":
                aid = current["automation_id"]
                connection = aid.removeprefix(INTAKE_AUTOMATION)
                box = channel_hooks.mail().row_by_id(c, connection)
                if not outside_intake.eligible_owner(c, box):
                    status = "held"
                else:
                    status = "queued" if state.get("recover") else _runnable(c, aid)
                if status == "queued":
                    args = (
                        c,
                        connection,
                        current["trigger_ref"],
                        state["payload"],
                        current["started_at"],
                    )
                    if not state.get("recover"):
                        status = _intake_step(c, run["id"], outside_intake.process, *args)
                        if status == "matched":
                            app = self.app
                            status = (
                                _intake_step(
                                    c, run["id"], outside_intake.wake_relationship, *args, authority=app.state.auth
                                )
                                if app is not None
                                else "failed"
                            )
                    if status == "failed" or state.get("recover"):
                        status = _intake_step(c, run["id"], outside_intake.triage, *args, recovery=True)
                        if status == "failed":
                            state.update(status=status, recover=True, error="The inbox handoff will be retried.")
                            wake_at = H.shift(H.now(), hours=1)
            if status not in ("held", "failed"):
                state = {"status": status}
            c.execute(
                "UPDATE automation_runs SET status=?,saved_state=?,finished_at=?,wake_at=?,claimed_at=NULL,claim_token=NULL "
                "WHERE id=?",
                (status, json.dumps(state), None if status == "held" else H.now(), wake_at, run["id"]),
            )
            if status != "held":
                _ring(c)
        return True


def _intake_step(c, rid, work, *args, **kwargs):
    c.execute("SAVEPOINT intake_step")
    try:
        return work(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - one arrival's failure must leave the drain running
        c.execute("ROLLBACK TO intake_step")
        log.warning("intake run %s: %s failed (%s)", rid, work.__name__, type(exc).__name__)
        return "failed"
    finally:
        c.execute("RELEASE intake_step")


def _listening_due(c, now):
    """Whether `listening.run_pass` has any source, active item, or due send clock to work on."""
    if not (H._has_table(c, "listening_items") and H._has_table(c, "listening_sources")):
        return False
    rows = c.execute(
        "SELECT id, enabled, flow, next_due_at FROM automations WHERE deleted_at IS NULL AND trigger_type='listening'"
    ).fetchall()
    if not rows:
        return False
    if c.execute("SELECT 1 FROM listening_items WHERE status IN ('new','kept','sending') LIMIT 1").fetchone():
        return True
    ids = [r["id"] for r in rows]
    if c.execute(
        f"SELECT 1 FROM listening_sources WHERE deleted_at IS NULL AND automation_id IN ({','.join('?' * len(ids))}) "
        "LIMIT 1",
        ids,
    ).fetchone():
        return True
    clock = max(now, H.now())
    for row in rows:
        if not row["enabled"]:
            continue
        flow = flow_of(row)
        if F.ended(flow, clock):
            continue
        if (flow.get("trigger") or {}).get("sources"):
            return True
        if not row["next_due_at"] or row["next_due_at"] <= now:
            return True
    return False


def _due_needs_write(c, row, at, now):
    """Whether `_due_pass` would initialize a cursor, fire/retry a due day, or record a deferral."""
    flow = flow_of(row)
    if F.ended(flow, now):
        return False
    if row["next_due_at"] is None:
        return True
    trigger = flow["trigger"]
    cursor = _next_due_day(row, trigger, at)
    zone, open_days = D.zone_of(trigger), D.open_days_of(trigger)
    owed = _owed(c, row, trigger)
    if why := (cloud_access.routines_paused(c) or _bot_away(c, row)):
        waiting = [date.fromisoformat(ref[4:]) for ref, _ in owed]
        if cursor and D.fire_at(cursor, open_days, zone) <= at:
            waiting.append(cursor)
        if not waiting:
            return False
        last = c.execute(
            "SELECT detail FROM events WHERE action='automation.deferred' AND target=? ORDER BY rowid DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        return not (last and json.loads(last[0] or "{}") == {"due_on": min(waiting).isoformat(), "reason": why})
    cutoff = _iso(at - DUE_RETRY)
    if any(not last or last <= cutoff for _, last in owed) and not _held_by_find(c, row):
        return True
    if cursor and D.fire_at(cursor, open_days, zone) <= at and not _held_by_find(c, row):
        return True
    return False


def _tick_needs_write(c, at, now, settings):
    """Read-first check for `tick`: True if any housekeeping, schedule, due pass, or mirror sync has work."""
    from . import channel_hooks, outside_intake

    if c.execute(
        "SELECT 1 FROM holds INDEXED BY holds_open WHERE kind='runaway' AND holdable_type='automation' "
        "AND reason='sustained' AND released_at IS NULL AND created_at<=? LIMIT 1",
        (H.shift(now, hours=-1),),
    ).fetchone():
        return True
    if builtins_needed(c, settings=settings):
        return True
    try:
        if system_mirrors_needed(c):
            return True
    except Exception:  # noqa: BLE001 - fall through to the write path's warning handler
        return True
    for row in c.execute(
        "SELECT flow, next_due_at FROM automations WHERE deleted_at IS NULL AND enabled=1 AND trigger_type='schedule' "
        "AND (next_due_at IS NULL OR next_due_at<=?)",
        (now,),
    ).fetchall():
        if not F.ended(flow_of(row), now):
            return True
    for row in c.execute(
        "SELECT * FROM automations WHERE deleted_at IS NULL AND enabled=1 AND trigger_type='due'"
    ).fetchall():
        if _due_needs_write(c, row, at, now):
            return True
    for row in c.execute(
        "SELECT flow, next_due_at FROM automations WHERE deleted_at IS NULL AND enabled=1 AND trigger_type='message' "
        "AND (next_due_at IS NULL OR next_due_at<=?) AND json_extract(flow, '$.sweep') IS NOT NULL",
        (now,),
    ).fetchall():
        flow = flow_of(row)
        sweep = flow.get("sweep")
        if not isinstance(sweep, dict) or F.ended(flow, now):
            continue
        if not row["next_due_at"]:
            if _next_sweep(sweep, at):
                return True
            continue
        if row["next_due_at"] <= now:
            return True
    if c.execute("SELECT 1 FROM automation_runs WHERE status='waiting' AND wake_at<=? LIMIT 1", (now,)).fetchone():
        return True
    deadline = H.shift(now, hours=-outside_intake.DEADLINE_HOURS)
    due_intake = (
        "trigger_ref LIKE 'intake:%' "
        f"AND ((status='held' AND (started_at<=? OR ({RUNNABLE})='queued')) "
        "OR (status='failed' AND wake_at<=?))"
    )
    for (aid,) in c.execute(
        f"SELECT DISTINCT automation_id FROM automation_runs WHERE automation_id GLOB ? AND {due_intake}",
        (INTAKE_AUTOMATION + "*", deadline, now),
    ).fetchall():
        box = channel_hooks.mail().row_by_id(c, aid.removeprefix(INTAKE_AUTOMATION))
        if outside_intake.eligible_owner(c, box):
            return True
    stale = H.shift(now, minutes=-STALE_MINUTES)
    if c.execute("SELECT 1 FROM automation_runs WHERE status='running' AND claimed_at<? LIMIT 1", (stale,)).fetchone():
        return True
    if c.execute(
        "SELECT 1 FROM automation_runs WHERE status='skipped' AND claimed_at IS NOT NULL AND claimed_at<? LIMIT 1",
        (stale,),
    ).fetchone():
        return True
    cutoff = H.shift(now, days=-TURN_WAIT_DAYS)
    for run in c.execute(
        "SELECT started_at, saved_state FROM automation_runs WHERE status='waiting' AND wake_at IS NULL AND started_at<?",
        (cutoff,),
    ).fetchall():
        state = json.loads(run["saved_state"] or "{}")
        if (state.get("waiting_since") or run["started_at"]) < cutoff:
            return True
    if c.execute(
        "SELECT 1 FROM automation_mail_actions WHERE state='claimed' AND claimed_at<=? LIMIT 1",
        (H.shift(now, minutes=-MAIL_LEASE_MINUTES),),
    ).fetchone():
        return True
    if c.execute(
        "SELECT 1 FROM automation_holds WHERE created_at<? LIMIT 1",
        (H.shift(now, hours=-HOLD_STALE_HOURS),),
    ).fetchone():
        return True
    return False


# ---------------------------------------------------------------------------------------------------- the tick and due dates
def tick(store, at=None, drain=True):
    """The scheduler's pass: due schedules fire, batch waits whose time came and answered turns go back in the
    queue, runs cut off and Gmail actions whose lease ran out go back in it, and the queue is drained (`drain`; the
    server's scheduler leaves that to its drain worker, backend/drains.py)."""
    hub = getattr(store, "automations", None)
    at = at or datetime.now(timezone.utc)
    now = at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    settings = getattr(store, "settings", None)
    with store.read() as c:
        run_listening = _listening_due(c, now)
        needs_write = _tick_needs_write(c, at, now, settings)
    if run_listening:
        try:
            # The listenings' pass, before and outside this tick's transaction: it asks the decision model and compares
            # texts between short transactions of its own. What it sends is queued here and drained below.
            state = getattr(getattr(hub, "app", None), "state", None)
            listening.run_pass(store, at, getattr(state, "judge", None), getattr(state, "github_app", None))
        except Exception:  # the automations go on without it
            log.exception("listening pass failed")
    if not needs_write:
        return hub.drain() if hub and drain else 0
    with store.transaction() as c:
        # Legacy sustained holds started their hour at created_at.
        for (aid,) in c.execute(
            "SELECT holdable_id FROM holds INDEXED BY holds_open WHERE kind='runaway' AND holdable_type='automation' "
            "AND reason='sustained' AND released_at IS NULL AND created_at<=?",
            (H.shift(now, hours=-1),),
        ).fetchall():
            _unhold(c, aid, H.TICO_ACTOR, "release")
        if builtins_needed(c, settings=settings):
            ensure_builtins(c, settings=settings)
        try:
            if system_mirrors_needed(c):
                sync_system_mirrors(c)  # the system jobs' read-only mirrors, in step with JOBS
        except Exception as exc:  # noqa: BLE001 - the mirrors wait for the next tick; the automations go on
            log.warning("System mirror sync failed: %s", type(exc).__name__)
        from .scheduler import next_due

        # Only those whose time has come or was never set: a later one is passed over without its flow read.
        for row in c.execute(
            "SELECT * FROM automations WHERE deleted_at IS NULL AND enabled=1 AND trigger_type='schedule' "
            "AND (next_due_at IS NULL OR next_due_at<=?)",
            (now,),
        ).fetchall():
            flow = flow_of(row)
            if F.ended(flow, now):  # passed over, its next time kept: a later end date restarts it from now
                continue
            trigger = flow["trigger"]
            zone = trigger.get("tz") or "UTC"
            if not row["next_due_at"]:
                due = next_due(trigger["cron"], at, zone)
                c.execute("UPDATE automations SET next_due_at=? WHERE id=?", (_iso(due), row["id"]))
                continue
            if row["next_due_at"] > now:
                continue
            # A Tico Cloud company out of credit or locked passes its schedules over (backend/cloud_access.py).
            if why := (cloud_access.routines_paused(c) or _bot_away(c, row)):
                _count(c, row["id"], "dropped")
                H.event(c, H.TICO_ACTOR, "automation.skipped", row["id"], {"at": row["next_due_at"], "reason": why})
            else:
                # Through `fire`, so the trigger's filters hold the schedule's run as they hold any other.
                fire(
                    c,
                    "schedule",
                    {"schedule": {"at": row["next_due_at"], "cron": trigger["cron"], "tz": zone}},
                    f"schedule:{row['next_due_at']}",
                    only=row["id"],
                )
            c.execute(
                "UPDATE automations SET next_due_at=? WHERE id=?",
                (_iso(next_due(trigger["cron"], at, zone)), row["id"]),
            )
        for row in c.execute(
            "SELECT * FROM automations WHERE deleted_at IS NULL AND enabled=1 AND trigger_type='due'"
        ).fetchall():
            if not F.ended(flow_of(row), now):
                _due_pass(c, row, at)
        for row in c.execute(
            "SELECT * FROM automations WHERE deleted_at IS NULL AND enabled=1 AND trigger_type='message' "
            "AND (next_due_at IS NULL OR next_due_at<=?) AND json_extract(flow, '$.sweep') IS NOT NULL",
            (now,),
        ).fetchall():
            flow = flow_of(row)
            sweep = flow.get("sweep")
            if not isinstance(sweep, dict) or F.ended(flow, now):
                continue
            if not row["next_due_at"]:
                nxt = _next_sweep(sweep, at)
                if nxt:
                    c.execute("UPDATE automations SET next_due_at=? WHERE id=?", (_iso(nxt), row["id"]))
                continue
            if row["next_due_at"] > now:
                continue
            if why := (cloud_access.routines_paused(c) or _bot_away(c, row)):
                _count(c, row["id"], "dropped")
                H.event(c, H.TICO_ACTOR, "automation.skipped", row["id"], {"at": row["next_due_at"], "reason": why})
            else:
                queue_sweep(c, row, row["next_due_at"])
            nxt = _next_sweep(sweep, at)
            c.execute("UPDATE automations SET next_due_at=? WHERE id=?", (_iso(nxt) if nxt else None, row["id"]))
        c.execute(
            f"UPDATE automation_runs SET status={RUNNABLE},wake_at=NULL WHERE status='waiting' AND wake_at<=?", (now,)
        )
        from . import channel_hooks, outside_intake

        # A held arrival resumes when the inbox has an eligible owner. A run guard holds it until the deadline.
        deadline = H.shift(now, hours=-outside_intake.DEADLINE_HOURS)
        due_intake = (
            "trigger_ref LIKE 'intake:%' "
            f"AND ((status='held' AND (started_at<=? OR ({RUNNABLE})='queued')) "
            "OR (status='failed' AND wake_at<=?))"
        )
        for (aid,) in c.execute(
            f"SELECT DISTINCT automation_id FROM automation_runs WHERE automation_id GLOB ? AND {due_intake}",
            (INTAKE_AUTOMATION + "*", deadline, now),
        ).fetchall():
            box = channel_hooks.mail().row_by_id(c, aid.removeprefix(INTAKE_AUTOMATION))
            if outside_intake.eligible_owner(c, box):
                c.execute(
                    "UPDATE automation_runs SET status='queued',finished_at=NULL,wake_at=NULL,"
                    "saved_state=CASE WHEN status='failed' OR started_at<=? THEN json_set(saved_state,'$.recover',1) "
                    f"ELSE saved_state END WHERE automation_id=? AND {due_intake}",
                    (deadline, aid, deadline, now),
                )
        # A run cut off (the server stopped mid-run) goes on from its last save; its effects are not done twice.
        for run in c.execute(
            "SELECT id, automation_id, saved_state FROM automation_runs WHERE status='running' AND claimed_at<?",
            (H.shift(now, minutes=-STALE_MINUTES),),
        ).fetchall():
            state = json.loads(run["saved_state"] or "{}")
            state["resumes"] = int(state.get("resumes") or 0) + 1
            intake = run["automation_id"].startswith(INTAKE_AUTOMATION)
            if intake and state["resumes"] > MAX_RESUMES:
                state["recover"] = True
            if not intake and (not state.get("threads") or state["resumes"] > MAX_RESUMES):
                _fail(c, run["id"], state, now, "it was cut off more than %d times" % MAX_RESUMES)
            else:
                c.execute(
                    f"UPDATE automation_runs SET status=CASE WHEN ? THEN 'queued' ELSE {RUNNABLE} END,"
                    "claimed_at=NULL,claim_token=NULL,saved_state=? "
                    "WHERE id=?",
                    (intake and bool(state.get("recover")), json.dumps(state, default=str), run["id"]),
                )
        # One dropped mid-step whose step was never saved (the server stopped first): it is not resumed, but what its
        # turns cost meanwhile is charged to it and their holds released.
        for run in c.execute(
            "SELECT id, saved_state FROM automation_runs WHERE status='skipped' "
            "AND claimed_at IS NOT NULL AND claimed_at<?",
            (H.shift(now, minutes=-STALE_MINUTES),),
        ).fetchall():
            state = {**json.loads(run["saved_state"] or "{}"), "status": "skipped"}
            _take_parked(c, run["id"], state)
            c.execute(
                "UPDATE automation_runs SET cost=?,saved_state=?,claimed_at=NULL,claim_token=NULL WHERE id=?",
                (state.get("cost", 0), json.dumps(state, default=str), run["id"]),
            )
        # A turn (or a mail computer) that never answered would hold the run waiting for ever.
        cutoff = H.shift(now, days=-TURN_WAIT_DAYS)
        for run in c.execute(
            "SELECT id, started_at, saved_state FROM automation_runs WHERE status='waiting' "
            "AND wake_at IS NULL AND started_at<?",
            (cutoff,),
        ).fetchall():
            state = json.loads(run["saved_state"] or "{}")
            if (state.get("waiting_since") or run["started_at"]) < cutoff:
                _fail(c, run["id"], state, now, "nothing answered for a day")
        # A Gmail action the server's own drain claimed and never reported (its worker stuck or stopped) goes back in
        # the queue when its lease runs out, here on the loop, whatever the worker is doing; a late result from that
        # worker finds the lease gone and is dropped (drain_workspace_mail). One a computer of an older release still
        # held when the server took mail over is not run again unless it repeats safely: that computer may already
        # have made the draft or sent the request.
        for row in c.execute(
            "SELECT * FROM automation_mail_actions WHERE state='claimed' AND claimed_at<=?",
            (H.shift(now, minutes=-MAIL_LEASE_MINUTES),),
        ).fetchall():
            result = json.loads(row["result"] or "{}")
            if _computer_lease_ran_out(c, row):
                continue
            if row["attempts"] >= MAIL_TRIES:
                _mail_report(c, row, "failed", {**result, "ok": False, "detail": f"no result after {MAIL_TRIES} tries"})
            elif _requeue(c, row) == "canceled":
                _mail_report(c, row, "canceled", {**result, "ok": False, "detail": "canceled: the run failed"})
            else:
                _mail_report(c, row, "queued", result)
        # A hold whose turn never ended (its job lost) stops counting after a day; the sweep is on record.
        for hold in c.execute(
            "SELECT * FROM automation_holds WHERE created_at<?", (H.shift(now, hours=-HOLD_STALE_HOURS),)
        ).fetchall():
            c.execute("DELETE FROM automation_holds WHERE ref=?", (hold["ref"],))
            H.event(
                c,
                H.TICO_ACTOR,
                "automation.hold_swept",
                hold["automation_id"],
                {
                    "run": hold["run_id"],
                    "turn": hold["ref"],
                    "amount": hold["amount"],
                    "held_since": hold["created_at"],
                },
            )
    return hub.drain() if hub and drain else 0


def _due_after(trigger, at):
    """The first due day whose run starts after `at`, or None when none is left."""
    day, zone, open_days = D.start(trigger, at), D.zone_of(trigger), D.open_days_of(trigger)
    while day and D.fire_at(day, open_days, zone) <= at:
        day = D.next_after(D.first_due(trigger), trigger["repeats"], day)
    return day


def _due_day(value):
    """The cursor's due day as a date, or None (none left, or not yet set)."""
    return date.fromisoformat(value) if value else None


def _due_text(day):
    """A due day as the cursor is stored: its ISO date, or "" once none is left (NULL means not yet set)."""
    return day.isoformat() if day else ""


DUE_RETRY = timedelta(hours=1)  # a due day whose run failed is run again no sooner than this after the failure
DUE_TRIES = 3  # failed runs of one due day before the routine gives that day up


def due_input(trigger, day):
    """The payload a due occurrence's run starts with, for its due day `day`: what `_due_pass` fires, and what a manual
    run without input is given. Its `due` object makes the task's due and occurrence (backend/automation_actions.py)."""
    zone, open_days = D.zone_of(trigger), D.open_days_of(trigger)
    return {
        "due": {
            "due_on": day.isoformat(),
            "first_due": trigger["first_due"],
            "repeats": trigger["repeats"],
            "open_days": open_days,
            "tz": zone,
            "rule_due_id": trigger.get("rule_due_id"),
            "run_at": _iso(D.fire_at(day, open_days, zone)),
        }
    }


def _next_due_day(row, trigger, at):
    """The routine's next due day not yet queued (its cursor), or None when none is left."""
    return _due_day(row["next_due_at"]) if row["next_due_at"] is not None else D.start(trigger, at)


def _same_trigger(c, aid, version, trigger):
    """Whether a run's version had this due trigger (its days and zone): a run made under a trigger since changed, or
    before the routine was a due one, is not an occurrence of the routine any more."""
    row = c.execute("SELECT flow FROM automation_versions WHERE automation_id=? AND n=?", (aid, version)).fetchone()
    if not row:
        return False
    was = json.loads(row[0]).get("trigger") or {}
    return (
        was.get("type") == "due"
        and all(was.get(k) == trigger.get(k) for k in ("first_due", "repeats"))
        and D.open_days_of(was) == D.open_days_of(trigger)
        and D.zone_of(was) == D.zone_of(trigger)
    )


def _owed(c, row, trigger):
    """The due days whose runs failed and are still owed a try, oldest first, as (trigger_ref, last failure): fewer than
    DUE_TRIES failed runs, no run that stands (ok, unfinished or skipped), made under this due trigger. Each day counts
    its own failures, so the days of one catch-up that failed each keep their own tries. A routine with no failed day
    (the usual case, every pass) is answered by that one read."""
    failed = c.execute(
        "SELECT trigger_ref, version, finished_at FROM automation_runs WHERE automation_id=? "
        "AND trigger_ref LIKE 'due:%' AND status='failed' ORDER BY started_at",
        (row["id"],),
    ).fetchall()
    if not failed:
        return []
    settled = {
        r[0]
        for r in c.execute(
            "SELECT DISTINCT trigger_ref FROM automation_runs WHERE automation_id=? "
            "AND trigger_ref LIKE 'due:%' AND status<>'failed'",
            (row["id"],),
        )
    }
    seen = {}
    for r in failed:
        if r["trigger_ref"] in settled:
            continue
        count = seen.get(r["trigger_ref"], (0, "", 0))[0]
        seen[r["trigger_ref"]] = (count + 1, r["finished_at"] or "", r["version"])
    return [
        (ref, last)
        for ref, (count, last, version) in sorted(seen.items())
        if count < DUE_TRIES and _same_trigger(c, row["id"], version, trigger)
    ]


def _held_by_find(c, row):
    """A find runs one at a time: a day waits while another run of the routine is unfinished."""
    return bool(
        _finds(flow_of(row)["steps"])
        and c.execute(
            "SELECT 1 FROM automation_runs WHERE automation_id=? AND status IN ('queued','running','waiting','held') "
            "LIMIT 1",
            (row["id"],),
        ).fetchone()
    )


def _batching(c, aid, flow):
    """Whether a run would overlap a together find's: a run is unfinished, and this flow or that run's version has one."""
    unfinished = [
        json.loads(v[0])
        for v in c.execute(
            "SELECT v.flow FROM automation_runs r JOIN automation_versions v ON v.automation_id=r.automation_id "
            "AND v.n=r.version WHERE r.automation_id=? AND r.status IN ('queued','running','waiting','held')",
            (aid,),
        )
    ]
    return bool(unfinished) and any(F.together(f) for f in [flow, *unfinished])


def _due_pass(c, row, at):
    """A routine's due days whose run time has come, one run each: the cursor (`next_due`) walks forward, queueing each
    day (`queue` refuses a second run for it). A failed day is owed another try (`_owed`), at most hourly, until
    DUE_TRIES failed runs; the cursor is never moved back for it, so several failed days each keep their own tries.
    A pause (access, or the bot not active) holds every day, with one `automation.deferred` event per reason and day,
    and nothing is dropped: the next pass after it runs them. A find waits for its unfinished run."""
    flow = flow_of(row)
    trigger = flow["trigger"]
    cursor = _next_due_day(row, trigger, at)
    zone, open_days = D.zone_of(trigger), D.open_days_of(trigger)
    owed = _owed(c, row, trigger)
    if why := cloud_access.routines_paused(c) or _bot_away(c, row):
        waiting = [date.fromisoformat(ref[4:]) for ref, _ in owed]
        if cursor and D.fire_at(cursor, open_days, zone) <= at:
            waiting.append(cursor)
        if waiting:
            _deferred(c, row, min(waiting).isoformat(), why)
        return
    cutoff = _iso(at - DUE_RETRY)
    for ref, last in owed:
        if last and last > cutoff:
            continue  # a failed day is tried again no sooner than an hour after it failed
        if _held_by_find(c, row):
            break
        _due_fire(c, row, trigger, date.fromisoformat(ref[4:]), ref)
    day, passed = cursor, 0
    while day and passed < D.MAX_CATCH_UP and D.fire_at(day, open_days, zone) <= at:
        if _held_by_find(c, row):
            break
        _due_fire(c, row, trigger, day, f"due:{day.isoformat()}")
        day = D.next_after(D.first_due(trigger), trigger["repeats"], day)
        passed += 1
    # Unchanged on most passes (nothing came due): then no row is written.
    c.execute(
        "UPDATE automations SET next_due_at=? WHERE id=? AND next_due_at IS NOT ?",
        (_due_text(day), row["id"], _due_text(day)),
    )


def _due_fire(c, row, trigger, day, ref):
    """One due day's run, or, for a routine linked to a rule's due date (`rule_due_id`) whose day someone already marked
    Satisfied by hand, a skipped run in its place: it opens no task, and the day counts as done."""
    from . import rule_due

    if trigger.get("rule_due_id") and rule_due.marked(c, trigger["rule_due_id"], day.isoformat()):
        if not c.execute(
            "SELECT 1 FROM automation_runs WHERE automation_id=? AND trigger_ref=? AND status!='failed' LIMIT 1",
            (row["id"], ref),
        ).fetchone():
            state = {**E.start(due_input(trigger, day)), "status": "skipped"}
            now = H.now()
            c.execute(
                "INSERT INTO automation_runs(id,automation_id,version,trigger_ref,started_at,finished_at,status,"
                "saved_state,chain) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    "run_" + H.new_id(),
                    row["id"],
                    row["version"],
                    ref,
                    now,
                    now,
                    "skipped",
                    json.dumps(state, default=str),
                    "[]",
                ),
            )
            H.event(
                c, H.TICO_ACTOR, "automation.skipped", row["id"], {"due_on": day.isoformat(), "reason": "satisfied"}
            )
        return
    fire(c, "due", due_input(trigger, day), ref, only=row["id"])


def _deferred(c, row, day, why):
    """A due day a pause holds: one `automation.deferred` event per reason and day, not one per pass."""
    last = c.execute(
        "SELECT detail FROM events WHERE action='automation.deferred' AND target=? ORDER BY rowid DESC LIMIT 1",
        (row["id"],),
    ).fetchone()
    detail = {"due_on": day, "reason": why}
    if last and json.loads(last[0] or "{}") == detail:
        return
    H.event(c, H.TICO_ACTOR, "automation.deferred", row["id"], detail)


def _run_error(state):
    """Why a run failed, in words: the run's own error, else the first failed step's detail (an action's refusal)."""
    if state.get("error"):
        return str(state["error"])
    for record in state.get("steps") or []:
        if record.get("status") == "failed":
            found = next((a.get("detail") or a.get("error") for a in _entries(record) if not a.get("ok", True)), None)
            return str(found or record.get("error") or "a step failed")
    return "failed"


def _due_failed(c, rid, error=""):
    """A due day's run has failed (once, as the run turns failed). Nothing moves: the day stays owed its next try
    (`_owed`), and the cursor stays where it is. The try that makes DUE_TRIES failures gives the day up, with one
    `automation.due_gave_up` event. A run under another trigger, or a routine that is no longer a due one, says nothing."""
    run = c.execute("SELECT automation_id, trigger_ref, version FROM automation_runs WHERE id=?", (rid,)).fetchone()
    ref = str(run["trigger_ref"] or "") if run else ""
    if not ref.startswith("due:"):
        return
    try:
        day = date.fromisoformat(ref[4:])
    except ValueError:
        return
    aid = run["automation_id"]
    auto = c.execute("SELECT trigger_type, flow FROM automations WHERE id=?", (aid,)).fetchone()
    if not auto or auto["trigger_type"] != "due":
        return
    trigger = json.loads(auto["flow"])["trigger"]
    if not _same_trigger(c, aid, run["version"], trigger):
        return
    failed = c.execute(
        "SELECT count(*) FROM automation_runs WHERE automation_id=? AND trigger_ref=? AND status='failed'", (aid, ref)
    ).fetchone()[0]
    if failed == DUE_TRIES:
        H.event(
            c, H.TICO_ACTOR, "automation.due_gave_up", aid, {"due_on": day.isoformat(), "error": str(error or "")[:300]}
        )


def _fail(c, rid, state, now, why):
    """The tick gives up on a run: failed, its unclaimed mail canceled, its unfinished items left for a retry."""
    run = c.execute("SELECT automation_id FROM automation_runs WHERE id=?", (rid,)).fetchone()
    if state:
        state.update(status="failed", error=why)
        _cancel_mail(c, rid, state)
        _found_done(c, run["automation_id"], state, ended=True)
    else:
        _cancel_mail(c, rid)
    was = c.execute("SELECT status FROM automation_runs WHERE id=?", (rid,)).fetchone()
    c.execute(
        "UPDATE automation_runs SET status='failed',finished_at=?,claimed_at=NULL,claim_token=NULL,"
        "saved_state=coalesce(?,saved_state) WHERE id=?",
        (now, json.dumps(state, default=str) if state else None, rid),
    )
    if was and was["status"] != "failed":
        _due_failed(c, rid, why)
    listening.settle(c, rid)


def _due(trigger, at):
    """The schedule's next time after `at`, in its zone's wall clock, so 09:00 stays 09:00 across a DST change."""
    from .scheduler import next_due

    return next_due(trigger["cron"], at, trigger.get("tz") or "UTC")


def _iso(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _drain_batches(target, sql, params, batch):
    """Run a bounded `LIMIT ?` write until fewer than `batch` rows change, yielding the writer between batches when
    `target` is a Store."""
    while True:
        if hasattr(target, "transaction"):
            with target.transaction() as tx:
                took = tx.execute(sql, (*params, batch)).rowcount
        else:
            took = target.execute(sql, (*params, batch)).rowcount
        if took < batch:
            return


def prune(c, now, batch=SWEEP_BATCH):
    """Step detail keeps KEEP_DAYS: older finished runs keep their status, cost and times."""
    old = H.shift(now, days=-KEEP_DAYS)
    for sql in (
        "UPDATE automation_runs SET saved_state=NULL WHERE rowid IN "
        "(SELECT rowid FROM automation_runs WHERE saved_state IS NOT NULL AND finished_at IS NOT NULL "
        "AND finished_at<? AND wake_at IS NULL LIMIT ?)",
        "DELETE FROM automation_effects WHERE rowid IN "
        "(SELECT rowid FROM automation_effects WHERE created_at<? LIMIT ?)",
        "DELETE FROM automation_turn_answers WHERE rowid IN "
        "(SELECT rowid FROM automation_turn_answers WHERE created_at<? LIMIT ?)",
    ):
        _drain_batches(c, sql, (old,), batch)
    if hasattr(c, "transaction"):
        with c.transaction() as tx:
            listening.prune(tx, now)  # a listening's items: sent ones keep 90 days, the rest 30
    else:
        listening.prune(c, now)  # a listening's items: sent ones keep 90 days, the rest 30


# ---------------------------------------------------------------------------------------------------- routes
class AutomationIn(Contract):
    name: str = Field(min_length=1, max_length=120)
    owner: str = Field(min_length=1, max_length=80)
    group: str | None = Field(default=None, max_length=80)
    enabled: bool = True
    builtin: bool = False
    spend_cap: dict | None = None
    batch: dict | None = None
    # A scheduled routine's run settings (automation_flow._check_release, backend/wake_presets.py).
    release: dict | None = None
    trigger: dict
    steps: list = Field(default_factory=list)
    destinations: list | None = None
    sweep: dict | None = None
    ends_at: str | None = Field(default=None, max_length=40)  # ISO-8601 with Z or an offset; nothing new starts then


class AutomationPatch(Contract):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    owner: str | None = Field(default=None, min_length=1, max_length=80)
    group: str | None = Field(default=None, max_length=80)
    enabled: bool | None = None
    spend_cap: dict | None = None
    batch: dict | None = None
    release: dict | None = None  # a scheduled routine's run settings; null takes them away
    trigger: dict | None = None
    steps: list | None = None
    destinations: list | None = None  # null takes them away
    sweep: dict | None = None  # scheduled sweep on a message automation; null takes it away
    ends_at: str | None = Field(default=None, max_length=40)  # a later one restarts an ended automation; null clears it
    summary: str | None = Field(default=None, max_length=200)  # a few words on a new version or proposal


class Empty(Contract):
    pass


class InboxSend(Contract):
    send: bool


class HeldAction(Contract):
    action: str = Field(pattern="^(release|drop)$")  # release: held runs are queued; drop: they are skipped


class RunNow(Contract):
    input: dict = Field(default_factory=dict)  # shaped like the trigger's output: message, task, item, event, body


FLOW_KEYS = (
    "name",
    "owner",
    "group",
    "enabled",
    "builtin",
    "spend_cap",
    "batch",
    "release",
    "trigger",
    "steps",
    "destinations",
    "sweep",
)


def page(rows, limit, offset, cap):
    out, used = [], 256
    for row in rows:
        size = len(json.dumps(row, default=str).encode()) + 1
        if len(out) >= limit or used + size > cap:
            return out, offset + len(out)
        used += size
        out.append(row)
    return out, None


def _summary(state):
    """A few words for the run's row: what a listening's run did not deliver, else where it failed, else how many items
    a together find took, the paths it took and what the cap stopped."""
    steps = state.get("steps") or []
    found = state.get("delivery")
    if isinstance(found, dict) and found.get("missed"):
        missed, total = found["missed"], len(found["missed"]) + len(found.get("sent") or [])
        whys = ", ".join(dict.fromkeys(missed.values()))
        if found.get("sent"):
            return f"Partly delivered · {len(missed)} of {total} not delivered ({whys})"[:120]
        why = str(state.get("error") or "").removeprefix("nothing delivered: ") or whys
        return f"Nothing delivered: {why} · {len(missed)} back to waiting"[:120]
    failed = next((s["id"] for s in steps if s["status"] == "failed"), None)
    if failed:
        return f"failed at {failed}"
    taken = list(
        dict.fromkeys(str(s["outputs"].get("path")) for s in steps if s["type"] == "paths" and s["outputs"].get("path"))
    )
    capped = sum(s["status"] == "spend_cap" for s in steps)
    together = E.together_count(state)
    words = (
        ([E.items_words(together)] if together else [])
        + (["path " + ", ".join(taken)] if taken else [])
        + ([f"{capped} stopped by the spend cap"] if capped else [])
    )
    return "; ".join(words)[:120] or None


def run_view(run, detail=True):
    state = json.loads(run["saved_state"]) if detail and run["saved_state"] else None
    out = {
        "id": run["id"],
        "automation_id": run["automation_id"],
        "version": run["version"],
        "trigger_ref": run["trigger_ref"] if detail else "",
        "started_at": run["started_at"],
        "finished_at": run["finished_at"],
        "status": run["status"],
        "cost": run["cost"],
    }
    if state:
        out["summary"] = _summary(state)
        if run["status"] == "skipped" and (state.get("only_if") or {}).get("reason"):
            out["reason"] = state["only_if"]["reason"]
        sent = (state.get("payload") or {}).get("listening")
        if isinstance(sent, dict):
            out["listening"] = {k: sent.get(k) for k in ("text", "count", "waiting", "sent_at", "counts")}
            found = state.get("delivery")
            counts = dict(sent.get("counts") or {})
            if isinstance(found, dict):  # ended: what a step delivered, and what went back to waiting
                counts.update(sent=len(found.get("sent") or []), back=len(found.get("missed") or {}))
                counts.pop("sending", None)
            elif run["status"] in ("queued", "running", "waiting", "held"):  # reserved for this run, not sent yet
                counts["sending"] = counts.pop("sent", sent.get("count"))
            out["listening"]["counts"] = counts
            going = "sending" in counts
            n = counts["sending"] if going else counts.get("sent", sent.get("count"))
            out["summary"] = out["summary"] or f"{n or 0} {'sending' if going else 'sent'}"
    if detail:
        out["steps"] = (state or {}).get("steps") if state else None  # None: pruned after KEEP_DAYS
        if state and state.get("error"):
            out["error"] = state["error"]
    return out


def _sample_in_trigger_inbox(trigger, given):
    """A sample message for a mail trigger that names no mailbox is mail in the trigger's inbox, as real mail is:
    its mail actions then target (and are checked against) that mailbox instead of none."""
    message, inbox = (given or {}).get("message"), str(trigger.get("inbox") or "").strip().lower()
    if trigger.get("type") != "message" or "@" not in inbox or not isinstance(message, dict) or message.get("mailbox"):
        return given or {}
    return {**given, "message": {**message, "mailbox": inbox}}


def _input_readable(c, owner, given):
    """A manual run's input names only what the owner may read: a task it may not see, or mail in someone else's
    mailbox, is refused before any run is queued."""
    task = given.get("task")
    tid = task.get("id") if isinstance(task, dict) else None
    if tid:
        row = H.task(c, tid)
        actor = A.acts_as(c, {"flow": {"owner": owner}})
        if row and not (actor and H.task_private_readable(c, actor, row)):
            raise Problem("forbidden", f"{owner} may not read task {tid}", 403)
    message = given.get("message")
    box = message.get("mailbox") if isinstance(message, dict) else None
    if box and not may_read_inbox(c, owner, box):
        raise Problem("forbidden", f"{owner} may not read {box}", 403)


@dataclass(frozen=True)
class Services:
    """What the automation routes take beyond `deps`, one per app: its Hub, made where the old install stood."""

    hub: Hub


def _services(request: Request) -> Services:
    services: Services = request.app.state.automations_services
    return services


def wire(app: FastAPI, store: "Store") -> None:
    """The app's Hub on its store, and the middleware that drains what a request queued, where the old install stood.
    The routes are `router`, then automation_overview's `router` (/runs and /stats, before /{aid} reads them as ids),
    then `late_router`."""
    hub = Hub(app, store)
    store.automations = hub  # pyright: ignore[reportAttributeAccessIssue] - read by drains.Drains, as before
    app.state.automations_services = Services(hub=hub)

    app.add_middleware(Doorbell, store=store, hub=hub)


class Doorbell:
    """Pure ASGI middleware: as a request's answer starts, what the request queued for the automations is handed to the
    worker's next pass, or drained here before the answer goes out when there is no worker (backend/drains.py)."""

    def __init__(self, app, *, store: "Store", hub: Hub) -> None:
        self.app = app
        self.store = store
        self.hub = hub

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def ring(message) -> None:
            if message["type"] == "http.response.start" and self.store.automation_bell.is_set():
                self.store.automation_bell.clear()
                if self.hub.worker is not None:
                    self.hub.worker.wake()
                else:
                    # A fresh context: the drain acts for no one, never as the request's caller, token or run.
                    await asyncio.to_thread(contextvars.Context().run, self.hub.drain)
            await send(message)

        await self.app(scope, receive, ring)


router = api_routing.router()


def _push_addresses(store: "Store", c, aid) -> dict[str, dict[str, str]]:
    """A listening's new push sources get their addresses here, in the answer to the save that made them and
    nowhere after: only each token's hash is kept."""
    made = listening.issue_addresses(c, store.settings, aid)
    return {"push_addresses": {m["source"]: m["address"] for m in made}} if made else {}


def _found(auth: "Auth", c, who, aid, what="see this automation", rule=None):
    auth.domain(who)
    row = _row(c, aid)
    if not row:
        raise Problem("not_found", "No such automation", 404)
    if aid.startswith(INTAKE_AUTOMATION):
        if _intake_inbox(c, who, aid) is None:
            raise Problem("not_found", "No such automation", 404)
        if rule is may_see:
            return row
    if not (rule or may_change)(c, who, flow_of(row)):
        raise Problem("forbidden", f"Only its owner, the people above its owner or its group's lead may {what}", 403)
    return row


def _owner_filter(c, owner: str) -> str:
    """Resolve an `owner` query value the same way save stores it (`_bot_ids`): `human:<id>` -> `person:<id>` and
    `bot:<slug>` -> `bot:<uuid>` (an unknown slug stays as-is so the query matches nothing without leaking existence)."""
    found = _owner_bot(c, owner)
    return "bot:" + found["id"] if found else F.owner_ref(owner)


def _owner_bot(c, owner: str):
    """The bot an `owner` query value names: `bot:<id or slug>`, or a bare slug as `tico automation list --owner ops`
    sends it. None for anything else."""
    ref = F.owner_ref(owner)
    return H.resolve_bot(c, ref) if ref.startswith("bot:") or ":" not in ref else None


@router.get(
    "/api/v2/automations",
    **api_v2(
        "Automations",
        "listAutomations",
        "The automations you may see, newest first, each with can_edit; paged by cursor",
        "AutomationList",
    ),
)
def automations_list(
    request: Request, deps: Injected, owner: str = "", trigger: str = "", limit: int = 50, cursor: int = 0
):
    """The automations the caller may see, newest first; up to 500 a page,
    and `next` is the `cursor` for the page after. `trigger` keeps one trigger type (`listening`: the Listening
    list)."""
    store, auth = deps.store, deps.auth
    from . import automation_overview as AO

    who = request.state.identity
    with store.read_transaction() as c:
        auth.domain(who)
        rows = c.execute(
            "SELECT * FROM automations WHERE deleted_at IS NULL"
            + (" AND owner_id=?" if owner else "")
            + (" AND trigger_type=?" if trigger else "")
            + " ORDER BY created_at DESC",
            (*((_owner_filter(c, owner),) if owner else ()), *((trigger,) if trigger else ())),
        ).fetchall()
        pending = {
            r[0]: r[1]
            for r in c.execute(
                "SELECT automation_id, COUNT(*) FROM automation_versions WHERE status='pending' GROUP BY automation_id"
            )
        }
        chart = Chart(c) if who.role in ("human", "bot") else None  # one chart for every row's rule
        jobs = AO.system_jobs(c, store.settings)
        hidden = AO.hidden_jobs(c, store.settings)  # a system job that cannot run here is not listed
        start = max(cursor, 0)
        size, offset = max(1, min(limit, 500)), min(start, len(rows))
        # Each row's flow decoded once, for the visibility rule; only the rows the page takes are read further (their
        # last runs, holds and more, together), and one past them, which tells the pager there is more.
        flows = ((r, flow_of(r)) for r in rows)
        readable = readable_owners(c, who, (r["owner_id"] for r in rows))
        visible = (
            (r, flow)
            for r, flow in flows
            if AO.shown(flow, hidden) and may_see(c, who, flow, chart, aid=r["id"], readable=readable)
        )
        taken = list(itertools.islice(visible, offset, offset + size + 1))
        ready = _preload_views(c, taken) if taken else None
        built = (
            {
                **view(c, dict(r), who, chart=chart, jobs=jobs, flow=flow, preloaded=ready),
                "pending": pending.get(r["id"], 0),
            }
            for r, flow in taken
        )
        shown, more = page(built, size, start, LIST_BYTES)
        if owner and not shown and not start:
            _hidden_owner(auth, c, who, owner, chart)
    return {"automations": shown, "next": more}


def _hidden_owner(auth: "Auth", c, who, owner: str, chart):
    """A person or bot asked for one bot's automations and got none. When it sees that bot but may neither read it nor
    change its automations, say they are hidden (403) rather than answer an empty list. A bot it cannot see answers
    empty, as an unknown one does, so the answer never says it exists. Access is keyed by the bot's id, not its slug."""
    found = _owner_bot(c, owner) if who.role in ("bot", "human") else None
    if not found or may_see(c, who, {"owner": "bot:" + found["id"], "readonly": False}, chart):
        return
    access = auth.bot_access(c, who, found["id"])
    if access["see"] and not access["read"]:
        raise Problem("forbidden", f"You can't read {found['slug']}'s activity, so its automations are hidden", 403)


@router.get(
    "/api/v2/automations/question-sets",
    **api_v2(
        "Automations",
        "listQuestionSets",
        "The saved question sets a Decide step may name (`set`), each with its questions",
        "QuestionSets",
    ),
)
def automations_question_sets(request: Request, deps: Injected):
    """The saved question sets a Decide step may name, each with its questions."""
    auth = deps.auth
    from clients import judge as J

    auth.domain(request.state.identity)
    sets = []
    for listed in J.list_sets():
        if listed.get("error"):
            continue
        data = J.load_set(listed["id"])
        sets.append(
            {"id": f"{data['id']}@{data['version']}", "summary": data["summary"], "questions": data["questions"]}
        )
    return {"sets": sets}


@router.get(
    "/api/v2/automations/guide",
    **api_v2(
        "Automations",
        "getAutomationGuide",
        "How Agent Ops builds and edits automations, with the flow format generated from the hub's code",
        "AutomationGuide",
    ),
)
def automations_guide(request: Request, deps: Injected):
    """How Agent Ops builds and edits automations, with the flow format generated from the code."""
    auth = deps.auth
    auth.domain(request.state.identity)
    return {"text": F.guide_text()}


# The templates come before /{aid}, which would read "templates" as an id.
@router.get(
    "/api/v2/automations/templates",
    **api_v2(
        "Automations",
        "listAutomationTemplates",
        "The inbox templates a new inbox starts from: each with its id, name and destination names",
        "AutomationTemplates",
    ),
)
def automations_templates(request: Request, deps: Injected):
    """The inbox templates a new inbox starts from: each with its id, name and destination names."""
    auth = deps.auth
    from . import automation_templates as T

    auth.domain(request.state.identity)
    return {"templates": T.listing()}


@router.get(
    "/api/v2/automations/templates/{tid}",
    **api_v2(
        "Automations",
        "getAutomationTemplate",
        "One template filled in for `owner` and `inbox`, as the flow the hub would save: enabled off, nothing saved",
        "AutomationTemplate",
    ),
)
def automations_template(request: Request, deps: Injected, tid: str, owner: str, inbox: str):
    """A template filled in for `owner` on `inbox`, as the flow the hub would save: its roles resolved on the org
    chart, the destinations the owner may not use taken out, `enabled` off. Nothing is saved; POST
    /api/v2/automations saves it. The caller must be allowed to change the owner's automations, and the owner must
    hear the inbox."""
    store, auth = deps.store, deps.auth
    from . import automation_templates as T

    who = request.state.identity
    with store.read() as c:
        auth.domain(who)
        raw = T.fill(c, tid, owner, inbox, store.settings)
        _require(c, who, raw, "make an automation for " + raw["owner"])
        return _checked(c, raw, store.settings)


@router.post(
    "/api/v2/automations",
    **api_v2(
        "Automations",
        "createAutomation",
        "Save a new automation as version 1; a flow that fails its checks is refused with where and why. An agent may save one for an owner whose automations it may change (its own, or those of agents it manages); without that right the call is refused (403). Two requests save a proposal instead (off, version 1 pending, for a person to turn on): Agent Ops for a bot that may not change that owner's automations, and a request from someone who may change them whose flow sets a task model or compaction they may not set (a person who may change it and may set that model approves it). Agent Ops saves what it makes off unless `enabled` is sent. A caller sends choose.mode (draft or reply) with a chooser",
        "Automation",
    ),
)
def automations_create(request: Request, deps: Injected, body: AutomationIn):
    """Save a new automation as version 1. The caller must be allowed to change an automation of that owner, or it is
    refused (403); the exception is Agent Ops acting for a bot that may not, which saves a proposal (off, version 1
    pending). A flow that sets a task model the caller may not set is proposed too, when the caller may change the
    owner's automations. What Agent Ops builds is saved off unless `enabled` is sent."""
    store, auth, mutate = deps.store, deps.auth, deps.mutate
    who = request.state.identity
    created_via = _created_via(who)

    def work(c):
        auth.domain(who)
        fields = {k: v for k, v in body.model_dump().items() if v is not None}
        if _by_agent_ops(who) and "enabled" not in body.model_fields_set:
            fields["enabled"] = False  # what Agent Ops builds waits for a Turn on, unless the request said on
        flow = _checked(c, fields, store.settings)
        if created_via:
            flow["created_via"] = created_via  # server-only: AutomationIn has no such field, and an edit keeps it
        if flow["builtin"]:
            raise Problem("forbidden", "Built-in automations come with Tico; the hub makes them", 403)
        # A step that sets its task's model is saved as a draft for a person who may set that model, as a bot's is.
        blocked = _stamp_blocked(c, auth, who, flow)
        if (who.role == "bot" and _by_agent_ops(who) and not may_change(c, who, flow)) or (
            blocked and may_change(c, who, flow)
        ):
            return _bot_draft(c, who, flow)
        _require(c, who, flow, "make an automation for " + flow["owner"])
        row = _save(c, who.actor, "auto_" + H.new_id(), flow, None, via=_via(who))
        return {**view(c, row, who, detail=True), **_push_addresses(store, c, row["id"])}

    return mutate(request, body, work)


# After automation_overview's router (/runs and /stats): /{aid} would read them as ids.
late_router = api_routing.router()


@late_router.get(
    "/api/v2/automations/{aid}",
    **api_v2(
        "Automations",
        "getAutomation",
        "One automation with set questions filled in, today's counts and, for a schedule or a due date, next_run (for a due date, next_due too)",
        "Automation",
    ),
)
def automations_get(request: Request, deps: Injected, aid: str):
    store, auth = deps.store, deps.auth
    who = request.state.identity
    with store.read() as c:
        return view(c, _found(auth, c, who, aid, rule=may_see), who, detail=True)


@late_router.patch(
    "/api/v2/automations/{aid}",
    **api_v2(
        "Automations",
        "updateAutomation",
        "Change it: a new trigger, steps or batch is a new version. A bot without edit rights gets `pending`, a proposal a person restores",
        "Automation",
    ),
)
def automations_update(request: Request, deps: Injected, aid: str, body: AutomationPatch):
    """Change an automation. A change to its trigger, steps or batch times is a new version. A bot that may not
    change it proposes instead: a pending version a person restores. Agent Ops acting for a person changes it as that
    person could. Pausing a built-in one is the top of the org's alone."""
    store, auth, mutate = deps.store, deps.auth, deps.mutate
    who = request.state.identity

    def work(c):
        row = _found(auth, c, who, aid, "change this automation", rule=lambda c, who, flow: True)
        if aid.startswith(INTAKE_AUTOMATION):
            raise Problem("readonly", "This built-in shows work Tico runs itself", 409)
        before = flow_of(row)
        changes = body.model_dump(exclude_unset=True)
        summary = changes.pop("summary", None)
        # A null spend cap, routine settings, sweep or end date takes them away.
        cleared = [k for k in ("spend_cap", "release", "ends_at", "sweep") if k in changes and changes[k] is None]
        for key in cleared:
            changes.pop(key)
        before_cap = {k: v for k, v in before.items() if k not in cleared}
        # What it reads is checked when that changes; pausing or renaming one whose owner lost access still works.
        merged = {**before_cap, **changes}
        flow = _checked(
            c,
            merged,
            store.settings,
            access=any(merged.get(k) != before.get(k) for k in ("trigger", "steps", "owner", "destinations", "sweep")),
            saved=before,
            aid=aid,
        )
        if before.get("readonly"):
            # Tico's own rules, shown read-only: the top of the org may pause or resume it, and nothing else.
            if who.role != "owner" or set(changes) - {"enabled"}:
                raise Problem(
                    "forbidden",
                    "This built-in shows rules Tico runs itself; only the top of the org "
                    "pauses it, and nobody edits it",
                    403,
                )
            if changes.get("enabled", before["enabled"]) != before["enabled"]:
                row = _save(c, who.actor, aid, {**before, "enabled": changes["enabled"]}, before, via=_via(who))
            warning = (
                (
                    "This is a built-in automation: the rules it shows are Tico's own and keep working while "
                    "it is paused."
                )
                if changes.get("enabled") is False
                else None
            )
            return {**view(c, row, who, detail=True), **({"warning": warning} if warning else {})}
        # What a save makes live is checked against the steps already approved: a draft's are not, until someone who
        # may set their models turns it on, so turning it on by anyone else is refused.
        approved = _approved(c, row)
        turns_on = changes.get("enabled") is True and not before.get("enabled")
        versioned = bool(set(changes) & set(VERSIONED))
        blocked = _stamp_blocked(c, auth, who, flow, before if approved else None) if versioned or turns_on else None
        if blocked and turns_on and not versioned:
            raise Problem(
                "forbidden", f"Only whoever may change {blocked}'s model may turn on a routine that sets it", 403
            )
        # A bot never sets the model a step's task runs on, and a person who may change the automation but not that
        # model proposes it: either way the change is a pending version a person with the rights restores.
        proposed = who.role == "bot" and not may_change(c, who, before)
        if proposed or (blocked and may_change(c, who, before)):
            if not changes or set(changes) - set(VERSIONED):
                raise Problem(
                    "forbidden",
                    "A bot may only propose a change to an automation's trigger, steps or batch times"
                    if proposed
                    else "A change to the model a step's task runs on is "
                    "proposed as a version: send only its trigger, steps or batch times",
                    403,
                )
            n = _propose(c, who.actor, aid, flow, before, summary)
            if may_see(c, who, before):
                return {**view(c, row, who, detail=True), "pending": n}
            return {"id": aid, "pending": n, "can_edit": False}
        _require(c, who, before, "change this automation")
        _require(c, who, flow, "give this automation to " + flow["owner"])
        if changes.get("enabled") is True and F.ended(flow, H.now()):
            raise Problem("ended", ENDED, 422)
        warning = None
        if before.get("builtin") and changes.get("enabled") is False:
            if who.role != "owner":
                raise Problem("forbidden", "Only the top of the org pauses a built-in automation", 403)
            warning = "This is a built-in automation: the work it does stops until it is turned back on."
        if flow != before:
            # Turning a draft on is its approval, as restoring its version is: that version is active from now on.
            approve = turns_on and not approved and _versioned(flow) == _versioned(before)
            row = _save(
                c,
                who.actor,
                aid,
                flow,
                before,
                summary=summary,
                via=_via(who),
                current=row["version"] if approve else None,
            )
        return {
            **view(c, row, who, detail=True),
            **({"warning": warning} if warning else {}),
            **_push_addresses(store, c, aid),
        }

    return mutate(request, body, work)


def _delete(request: Request, deps: Deps, aid, body):
    auth, mutate = deps.auth, deps.mutate
    who = request.state.identity

    def work(c):
        auth.domain(who)
        row = deletable(c, who, aid)
        remove(c, who.actor, row, _via(who))
        return {"id": aid, "deleted": True}

    return mutate(request, body, work)


@late_router.delete(
    "/api/v2/automations/{aid}",
    **api_v2(
        "Automations",
        "deleteAutomation",
        "Delete it; its runs stay. A built-in one is refused",
        "AutomationDeleted",
    ),
)
def automations_delete(request: Request, deps: Injected, aid: str, body: Empty | None = None):
    return _delete(request, deps, aid, body or Empty())


@late_router.post(
    "/api/v2/automations/{aid}/delete",
    **api_v2("Automations", "deleteAutomationPost", "The same delete, for clients that only POST", "AutomationDeleted"),
)
def automations_delete_post(request: Request, deps: Injected, aid: str, body: Empty | None = None):
    """The same delete for clients that only POST (the tico CLI and MCP)."""
    return _delete(request, deps, aid, body or Empty())


@late_router.post(
    "/api/v2/automations/{aid}/run",
    **api_v2(
        "Automations",
        "runAutomation",
        "Run it now with `input` standing in for the trigger's output; answers the run",
        "AutomationRunNow",
    ),
)
def automations_run(request: Request, deps: Injected, aid: str, body: RunNow | None = None):
    """Run it now, whatever its trigger and batch times say; `input` stands in for the trigger's output (the page's
    "Test with sample"). Answers with the run once it has gone as far as it can now."""
    store, auth, mutate = deps.store, deps.auth, deps.mutate
    hub = _services(request).hub
    who, body = request.state.identity, body or RunNow()

    def work(c):
        row = _found(
            auth,
            c,
            who,
            aid,
            "run this automation",
            rule=lambda c, who, flow: (may_see if flow.get("readonly") else may_change)(c, who, flow),
        )
        flow = flow_of(row)
        if flow.get("readonly"):
            raise Problem("readonly", "This built-in shows work Tico runs itself; it has nothing to run", 409)
        if _batching(c, aid, flow):
            # Two runs would hand the same new items to two turns: a together find runs one at a time.
            raise Problem("already_running", "Already running", 409)
        if _hold_row(c, aid):
            raise Problem("on_hold", "The automation is on hold: release or drop its held runs first", 409)
        if not _approved(c, row) and (blocked := _stamp_blocked(c, auth, who, flow)):
            raise Problem(
                "forbidden",
                f"Only whoever may change {blocked}'s model may run a routine that sets it before it is turned on",
                403,
            )
        given = _sample_in_trigger_inbox(flow["trigger"], body.input)
        _input_readable(c, flow["owner"], given)
        if given and not F.all_hold(flow["trigger"].get("filters") or [], given):
            # A sample the trigger's filters drop is dropped as the trigger would drop it: counted, no run row.
            _count(c, aid, "dropped")
            return {"run": None, "dropped": True}
        start = dict(given)
        if not start and flow["trigger"].get("type") == "due":
            # A due routine run by hand with no sample starts as its scheduler would for its next due day.
            day = _next_due_day(row, flow["trigger"], datetime.now(timezone.utc)) or D.first_due(flow["trigger"])
            start = due_input(flow["trigger"], day)
        rid = queue(c, row, {**start, "manual": {"by": who.actor}}, "manual", manual=True, chain=(aid,))
        if not rid:
            raise Problem("on_hold", "The automation is on hold: release or drop its held runs first", 409)
        return {"run": rid}

    done = mutate(request, body, work)
    if done.get("dropped"):
        return done
    rid = done["run"]
    from . import drains

    hub.drain_now(wait=drains.MANUAL_WAIT)  # answers once the run has gone as far as it can now
    with store.read() as c:
        return {"run": run_view(c.execute("SELECT * FROM automation_runs WHERE id=?", (rid,)).fetchone())}


@late_router.post(
    "/api/v2/automations/{aid}/held",
    **api_v2(
        "Automations",
        "endAutomationHold",
        "End the run guard's hold: `release` queues its held runs, oldest first; `drop` skips them. "
        "For conversation intake, only the inbox owner may do this. `moved` is how many",
        "AutomationHeld",
    ),
)
def automations_held(request: Request, deps: Injected, aid: str, body: HeldAction):
    """End the run guard's hold: `release` queues its held runs, oldest first; `drop` skips them. Whoever may
    change the automation may do either. For intake, its inbox owner decides."""
    auth, mutate = deps.auth, deps.mutate
    who = request.state.identity

    def work(c):
        if aid.startswith(INTAKE_AUTOMATION):
            row = _found(auth, c, who, aid, rule=may_see)
            if not _may_end_intake_hold(c, who, aid):
                raise Problem("forbidden", "Only the inbox owner may release or drop held intake runs", 403)
        else:
            row = _found(auth, c, who, aid, "release or drop its held runs")
        n = _unhold(c, aid, who.actor, body.action, _via(who))
        if n is None:
            raise Problem("not_on_hold", "The automation is not on hold", 409)
        return {**view(c, row, who, detail=True), "moved": n}  # released runs drain after the commit (_ring)

    return mutate(request, body, work)


@late_router.get(
    "/api/v2/automations/{aid}/runs",
    **api_v2(
        "Automations",
        "listAutomationRuns",
        "Its runs, newest first (limit, before → next), step detail for 30 days, and daily run and drop counts",
        "AutomationRuns",
    ),
)
def automations_runs(request: Request, deps: Injected, aid: str, limit: int = 25, before: str = ""):
    """Its runs, newest first, each with its steps' status, outputs and cost (kept 30 days); `next` is the `before`
    for the page after. `daily` holds the counts, which include what the trigger's filters dropped. A system job's
    built-in shows the job's own runs (no steps; `count` the quiet runs folded into one)."""
    store, auth = deps.store, deps.auth
    limit = max(1, min(limit, 100))
    with store.read() as c:
        from . import automation_overview as AO

        who = request.state.identity
        row = _found(auth, c, who, aid, rule=may_see)
        flow = flow_of(row)
        job = AO.system_key(flow)
        if job:
            rows, more = AO.system_runs_of(c, job, limit, before)
            runs = [AO.system_run_view(r, aid) for r in rows]
            return {"runs": runs, "next": runs[-1]["id"] if more and runs else None, "daily": []}
        detail = may_see_run_details(c, who, flow, aid=aid)
        at = (
            c.execute(
                "SELECT started_at, id FROM automation_runs WHERE id=? AND automation_id=?", (before, aid)
            ).fetchone()
            if before
            else None
        )
        if before and not at:
            raise Problem("not_found", "No such run", 404)
        rows = c.execute(
            "SELECT * FROM automation_runs WHERE automation_id=?"
            + (" AND (started_at<? OR (started_at=? AND id<?))" if at else "")
            + " ORDER BY started_at DESC, id DESC LIMIT ?",
            (aid, *((at["started_at"], at["started_at"], at["id"]) if at else ()), limit + 1),
        ).fetchall()
        days = [
            dict(r)
            for r in c.execute(
                "SELECT day, runs, dropped FROM automation_daily WHERE automation_id=? ORDER BY day DESC LIMIT 30",
                (aid,),
            )
        ]
    runs, cut = page([run_view(r, detail=detail) for r in rows], limit, 0, RUN_BYTES)
    return {"runs": runs, "next": runs[-1]["id"] if cut is not None and runs else None, "daily": days}


@late_router.get(
    "/api/v2/automations/{aid}/versions",
    **api_v2(
        "Automations",
        "listAutomationVersions",
        "Its versions, newest first; status=pending for proposals",
        "AutomationVersions",
    ),
)
def automations_versions(
    request: Request, deps: Injected, aid: str, status: str = "", limit: int = 50, cursor: int = 0
):
    """Its versions, newest first; `status=pending` for the proposals waiting on a person."""
    store, auth = deps.store, deps.auth
    with store.read() as c:
        _found(auth, c, request.state.identity, aid, rule=may_see)
        rows = [
            {
                "n": r["n"],
                "actor": r["actor"],
                "created_at": r["created_at"],
                "status": r["status"],
                **({"summary": r["summary"]} if r["summary"] else {}),
                "flow": json.loads(r["flow"]),
            }
            for r in c.execute(
                "SELECT * FROM automation_versions WHERE automation_id=?"
                + (" AND status=?" if status else "")
                + " ORDER BY n DESC",
                (aid, *((status,) if status else ())),
            )
        ]
    shown, more = page(rows[max(cursor, 0) :], max(1, min(limit, 200)), max(cursor, 0), LIST_BYTES)
    return {"versions": shown, "next": more}


@late_router.post(
    "/api/v2/automations/{aid}/versions/{n}/restore",
    **api_v2(
        "Automations",
        "restoreAutomationVersion",
        "Make a version current: a pending one keeps its number, an older one is saved as a new version; a draft's first pending version turns it on",
        "Automation",
    ),
)
def automations_restore(request: Request, deps: Injected, aid: str, n: int, body: Empty | None = None):
    """A pending version becomes the current one and keeps its number; an older one is saved as a new version.
    Either way its trigger, steps and batch times replace the current ones."""
    store, auth, mutate = deps.store, deps.auth, deps.mutate
    who, body = request.state.identity, body or Empty()

    def work(c):
        row = _found(auth, c, who, aid, "change this automation")
        old = c.execute("SELECT * FROM automation_versions WHERE automation_id=? AND n=?", (aid, n)).fetchone()
        if not old:
            raise Problem("not_found", f"No version {n}", 404)
        before = flow_of(row)
        pending = old["status"] == "pending"
        # A draft (off, with no version live yet) is turned on by its first pending version: Turn on.
        draft = (
            pending
            and not before["enabled"]
            and not c.execute(
                "SELECT 1 FROM automation_versions WHERE automation_id=? AND status='active'", (aid,)
            ).fetchone()
        )
        flow = _checked(
            c,
            {
                **{k: v for k, v in before.items() if k not in VERSIONED},
                **json.loads(old["flow"]),
                **({"enabled": True} if draft else {}),
            },
            store.settings,
            saved=before,
            aid=aid,
        )
        _require(c, who, flow, "restore this version")
        if F.ended(flow, H.now()):  # extend or clear the end date first
            raise Problem("ended", ENDED, 422)
        # A draft's row already holds the steps its pending version turns on, so nothing of it counts as kept.
        blocked = _stamp_blocked(c, auth, who, flow, before if _approved(c, row) else None)
        if blocked:
            raise Problem(
                "forbidden",
                f"Only whoever may change {blocked}'s model may restore a version that sets the model its tasks run on",
                403,
            )
        saved = _save(
            c, who.actor, aid, flow, before, current=n if pending else None, new_version=not pending, via=_via(who)
        )
        return view(c, saved, who, detail=True)

    return mutate(request, body, work)


@late_router.delete(
    "/api/v2/automations/{aid}/versions/{n}",
    **api_v2("Automations", "discardAutomationVersion", "Discard a pending version (409 for any other)", "Automation"),
)
def automations_discard(request: Request, deps: Injected, aid: str, n: int, body: Empty | None = None):
    """Discard a pending version (a proposal); any other version stays (409)."""
    auth, mutate = deps.auth, deps.mutate
    who, body = request.state.identity, body or Empty()

    def work(c):
        row = _found(auth, c, who, aid, "discard a proposal")
        old = c.execute("SELECT status FROM automation_versions WHERE automation_id=? AND n=?", (aid, n)).fetchone()
        if not old:
            raise Problem("not_found", f"No version {n}", 404)
        if old["status"] != "pending":
            raise Problem("not_pending", "Only a pending version can be discarded", 409)
        c.execute("DELETE FROM automation_versions WHERE automation_id=? AND n=?", (aid, n))
        return view(c, row, who, detail=True)

    return mutate(request, body, work)


# An inbox's send switch: on by default; off, send_reply saves a draft and logs send_off.
def _inbox_rights(auth: "Auth", c, who, inbox) -> None:
    auth.domain(who)
    if who.role == "owner":
        return
    person = H.human(c, H.actor_id(who.actor)) if who.role == "human" else None
    if not (person and "@" in inbox and str(person.get("email") or "").lower() == inbox):
        raise Problem("forbidden", "Only the inbox's person or the top of the org sets its send switch", 403)


@late_router.get(
    "/api/v2/inboxes/{inbox}",
    **api_v2(
        "Automations",
        "getInboxSend",
        "An inbox's send switch (on by default): email address, slack:dm or slack:#<channel>",
        "InboxSwitch",
    ),
)
def inbox_view(request: Request, deps: Injected, inbox: str):
    store, auth = deps.store, deps.auth
    inbox = inbox.strip().lower()
    with store.read() as c:
        _inbox_rights(auth, c, request.state.identity, inbox)
        return {"inbox": inbox, "send": A.send_on(c, inbox)}


@late_router.patch(
    "/api/v2/inboxes/{inbox}",
    **api_v2(
        "Automations",
        "setInboxSend",
        "Turn the send switch on or off (the inbox's person, or the owner); off, send_reply saves a draft",
        "InboxSwitch",
    ),
)
def inbox_update(request: Request, deps: Injected, inbox: str, body: InboxSend):
    auth, mutate = deps.auth, deps.mutate
    who, inbox = request.state.identity, inbox.strip().lower()

    def work(c):
        _inbox_rights(auth, c, who, inbox)
        before = {"inbox": inbox, "send": A.send_on(c, inbox)}
        c.execute(
            "INSERT INTO automation_inboxes(inbox,send,updated_at,updated_by) VALUES(?,?,?,?) "
            "ON CONFLICT(inbox) DO UPDATE SET send=excluded.send,updated_at=excluded.updated_at,"
            "updated_by=excluded.updated_by",
            (inbox, int(body.send), H.now(), who.actor),
        )
        after = {"inbox": inbox, "send": body.send}
        if after != before:
            audit_log.write(c, who.actor, "inbox:" + inbox, before, after, _via(who))
        return after

    return mutate(request, body, work)


@late_router.get(
    "/api/v2/humans/{person}/assistant",
    **api_v2(
        "Automations",
        "getPersonAssistant",
        "The bot behind a person's Assistant, or null until it is first used",
        "PersonAssistant",
    ),
)
def person_assistant(request: Request, deps: Injected, person: str):
    """The bot an `assistant:<person>` step runs on, once one has run (null before)."""
    store, auth = deps.store, deps.auth
    hub = _services(request).hub
    from . import assistant

    with store.read() as c:
        auth.domain(request.state.identity)
        from . import teammate_access

        if not H.human(c, person) or not teammate_access.can(c, request.state.identity, "see", "human:" + person, auth):
            raise Problem("not_found", "No such person", 404)
        return {"bot": hub.settings.assistant_bot if assistant.find_room(c, "human:" + person) else None}
