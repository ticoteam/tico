# pyright: strict
"""What starts a run (CONTRACT §2): the run guard and its holds, the queue, and each trigger's way in (a task received, a catalog event, mail, Slack, a webhook, an intake), their only-if checks and the end of a turn a run waits on.

automations.py re-exports every name here, and the code reaches automations' own helpers and imports through `_AU()` at call time, so a test that patches `automations.<name>` still reaches it.
"""

import contextlib
import hashlib
import json
from datetime import timedelta
from datetime import timezone
from zoneinfo import ZoneInfo
from typing import Any, cast


# What automations re-exports: the private ones too, which automations itself and its callers use.
__all__ = [
    "_count",
    "_ring",
    "_guard",
    "LAST_RELEASE_SQL",
    "OPEN_HOLD",
    "_hold_row",
    "_counted",
    "RUNNABLE",
    "_runnable",
    "hold_of",
    "_hold",
    "_hold_told",
    "_unhold",
    "_absorbed",
    "_bot_away",
    "_no_input",
    "_stored_ref",
    "queue",
    "queue_sweep",
    "_queue",
    "_insert_run",
    "INTAKE_AUTOMATION",
    "replay_intake",
    "queue_intake",
    "_turn_chain",
    "_attempt_chain",
    "acting_for",
    "for_attempt",
    "turn_source",
    "fire",
    "hub_checks",
    "on_event",
    "_received_task",
    "MAIL_CATEGORIES",
    "_mail_category",
    "_calendar_invite",
    "mail_watch",
    "on_mail",
    "on_slack",
    "on_webhook",
    "_run_flow",
    "_only_if",
    "_bind_only_if",
    "turn_done",
    "_take_parked",
    "_take",
]


def _AU() -> Any:
    from . import automations

    return cast(Any, automations)


def _count(c: Any, aid: Any, field: Any):
    AU = _AU()
    c.execute(
        f"INSERT INTO automation_daily(automation_id,day,{field}) VALUES(?,?,1) "
        f"ON CONFLICT(automation_id,day) DO UPDATE SET {field}={field}+1",
        (aid, AU.H.now()[:10]),
    )


def _ring(c: Any):
    bell = getattr(c, "automation_bell", None)
    if bell is None:
        return  # A standalone connection has no app to notify; the scheduler also reads queued runs.
    if hasattr(c, "after_commit"):
        c.after_commit.append(bell.set)
    else:
        bell.set()


def _guard(c: Any, row: Any):
    """The backstop for loops the chain cannot see (a webhook that calls back with a new id each time, a mail rule
    answered by mail): the rule that holds now, with what it counted, or None. It counts the runs already started,
    before the new one is added, so the run past each count is the one held: `flood`, more than RUN_GUARD_BURST in the
    last RUN_GUARD_MINUTES; `sustained`, more than RUN_GUARD_SUSTAINED in the last RUN_GUARD_SPAN minutes, the ones
    before it falling in at least RUN_GUARD_SPREAD distinct minutes of it (a loop keeps going over time; a backlog lands
    in a minute or two and does not spread). Exact repeats are not counted here: redelivery is deduped per source, and a
    bot's own writes are stopped by the chain. Manual runs are not counted, nor skipped ones (an Only if that missed
    ran nothing). Only runs since its last hold was cleared count, so runs a person released do not put it straight
    back on hold."""
    AU = _AU()
    now = AU.H.now()
    floor = c.execute(AU.LAST_RELEASE_SQL, (row["id"],)).fetchone()[0] or ""
    flood_since = max(AU.H.shift(now, minutes=-AU.RUN_GUARD_MINUTES), floor)
    span_since = max(AU.H.shift(now, minutes=-AU.RUN_GUARD_SPAN), floor)
    flood = c.execute(
        "SELECT count(*) FROM automation_runs WHERE automation_id=? AND started_at>=? AND trigger_ref<>'manual' "
        "AND status<>'skipped'",
        (row["id"], flood_since),
    ).fetchone()[0]
    span, minutes = c.execute(
        "SELECT count(*), count(DISTINCT substr(started_at,1,16)) FROM automation_runs "
        "WHERE automation_id=? AND started_at>=? AND trigger_ref<>'manual' AND status<>'skipped'",
        (row["id"], span_since),
    ).fetchone()
    rule = (
        "flood"
        if flood >= AU.RUN_GUARD_BURST
        else "sustained"
        if span >= AU.RUN_GUARD_SUSTAINED and minutes >= AU.RUN_GUARD_SPREAD
        else ""
    )
    return (rule, {"runs": span, "minutes": minutes, "flood": flood}) if rule else None


# The run guard's hold is a `runaway` hold on the automation (backend/holds.py): its rule is the reason, what arrived and
# what was dropped while it held are in its details, and its owner's Needs-you task is its upkeep task. Its last release
# is where the guard starts counting again (holds_released).
LAST_RELEASE_SQL = (
    "SELECT max(released_at) FROM holds INDEXED BY holds_released WHERE holdable_type='automation' "
    "AND holdable_id=? AND kind='runaway' AND released_at IS NOT NULL"
)


# Its open hold, one seek of holds_open: what a held count or its Needs-you task changes.
OPEN_HOLD = (
    "kind='runaway' AND holdable_type='automation' AND holdable_id=? AND coalesce(bot_id,'')='' AND released_at IS NULL"
)


def _hold_row(c: Any, aid: Any):
    """The automation's open hold as the guard reads it ({rule, held_at, arrivals, dropped, task_id}), or None."""
    AU = _AU()
    hold = AU.holds.get(c, AU.holds.RUNAWAY, "automation", aid)
    if not hold:
        return None
    details = json.loads(hold["details"] or "{}")
    return {
        "rule": hold["reason"],
        "held_at": hold["created_at"],
        "arrivals": int(details.get("arrivals") or 0),
        "dropped": int(details.get("dropped") or 0),
        "task_id": hold["upkeep_task_id"],
    }


def _counted(c: Any, aid: Any, field: Any):
    """One more run arrived (`arrivals`) or was dropped (`dropped`) while the automation is on hold."""
    AU = _AU()
    c.execute(
        f"UPDATE holds INDEXED BY holds_open SET details=json_set(details,'$.{field}',"
        f"coalesce(json_extract(details,'$.{field}'),0)+1),updated_at=? WHERE {AU.OPEN_HOLD}",
        (AU.H.now(), aid),
    )


# Where a run goes when it can run again (a wake comes, a turn answers, a step is ready, a cut-off run resumes):
# `queued`, or `held` while its automation is on hold, its state kept so a release resumes it where it was.
RUNNABLE = (
    "CASE WHEN EXISTS(SELECT 1 FROM holds g INDEXED BY holds_open WHERE g.kind='runaway' "
    "AND g.holdable_type='automation' AND g.holdable_id=automation_runs.automation_id AND coalesce(g.bot_id,'')='' "
    "AND g.released_at IS NULL) THEN 'held' ELSE 'queued' END"
)


def _runnable(c: Any, aid: Any):
    AU = _AU()
    return "held" if AU._hold_row(c, aid) else "queued"


def hold_of(c: Any, aid: Any):
    """The automation's live hold as its readers get it ({rule, since, held, dropped, task}), or None."""
    AU = _AU()
    row = AU._hold_row(c, aid)
    if not row:
        return None
    held = c.execute("SELECT count(*) FROM automation_runs WHERE status='held' AND automation_id=?", (aid,)).fetchone()[
        0
    ]
    return {
        "rule": row["rule"],
        "since": row["held_at"],
        "held": held,
        "dropped": row["dropped"],
        "task": row["task_id"],
    }


def _hold(c: Any, row: Any, rule: Any):
    """Put the automation on hold: what it has queued is held now, so a loop stops spending at once."""
    AU = _AU()
    AU.holds.put(
        c,
        AU.holds.RUNAWAY,
        "automation",
        row["id"],
        actor=AU.H.TICO_ACTOR,
        reason=rule,
        details={"arrivals": 0, "dropped": 0},
    )
    c.execute("UPDATE automation_runs SET status='held' WHERE automation_id=? AND status='queued'", (row["id"],))


def _hold_told(c: Any, row: Any, rule: Any, counted: Any, held: Any):
    """Once a hold: a task in its owner's Needs you (closed when the hold ends) and a notice to the Health Monitor."""
    AU = _AU()
    flow = AU.flow_of(row)
    why = {
        "flood": f"it queued {AU.RUN_GUARD_BURST} runs in {AU.RUN_GUARD_MINUTES} minutes",
        "sustained": f"it kept queuing runs for {AU.RUN_GUARD_SPAN} minutes",
    }[rule]
    words = (
        f"Automation {flow['name']} is on hold: {why}. That is most often a loop. {held} runs are waiting. "
        "Release them if this was real work, or drop them, after fixing what starts it."
    )
    if rule == "sustained":
        words += " Held runs resume automatically after one hour."
    refs = {"kind": "run_guard", "automation": row["id"]}
    AU.H.event(c, AU.H.TICO_ACTOR, "automation.run_guard", row["id"], {"rule": rule, **counted, "held": held})
    lead = AU.A.acts_as(c, {"flow": flow})
    person = AU.owner_person(c, flow["owner"]) or (lead[6:] if lead.startswith("human:") else "")
    if person:
        from . import person_asks

        task = person_asks.task_for(
            c,
            AU.H.TICO_ACTOR,
            f"Automation {flow['name']} on hold"[:300],
            words,
            "human:" + person,
            question=f"Release or drop the runs automation {flow['name']} is holding?",
            why=f"It is on hold because {why}, which is most often a loop.",
            asker=person_asks.agent_ops(),
            deduplicate=False,
            wake_refs=refs,
        )
        c.execute(
            f"UPDATE holds INDEXED BY holds_open SET upkeep_task_id=?,updated_at=? WHERE {AU.OPEN_HOLD}",
            (task["id"], AU.H.now(), row["id"]),
        )


def _unhold(c: Any, aid: Any, actor: Any, how: Any, via: Any = None, moot: Any = False):
    """End the hold: its held runs go back to the queue (`release`) or are skipped (`drop`, and a turn off or delete,
    `moot`), its Needs-you task is closed, and the change is on record. Returns how many runs it moved, or None with no
    hold."""
    AU = _AU()
    hold = AU._hold_row(c, aid)
    if not hold:
        return None
    ended = "moot" if moot else AU.H.released_how(actor)
    AU.holds.release(c, AU.holds.RUNAWAY, "automation", aid, actor=actor, how=ended)
    now = AU.H.now()
    if how == "release":
        n = c.execute(
            "UPDATE automation_runs SET status='queued' WHERE automation_id=? AND status='held'", (aid,)
        ).rowcount
        AU._ring(c)
    else:
        # A run mid-step is dropped too: it finishes that step (`HubServices.on_hold`) and nothing after it runs.
        for run in c.execute(
            "SELECT id FROM automation_runs WHERE automation_id=? AND status IN ('held','running')", (aid,)
        ).fetchall():
            AU._cancel_mail(c, run["id"])
        n = c.execute(
            "UPDATE automation_runs SET status='skipped',finished_at=? WHERE automation_id=? "
            "AND status IN ('held','running')",
            (now, aid),
        ).rowcount
    task = AU.H.task(c, hold["task_id"]) if hold["task_id"] else None
    if task and task["status"] == "open":
        AU.H.attempt(c, AU.H.task_close, AU.H.TICO_ACTOR, task["id"], "Released." if how == "release" else "Dropped.")
    before = {"hold": {"rule": hold["rule"], "held_at": hold["held_at"], "dropped": hold["dropped"]}}
    AU.H.event(
        c,
        actor,
        "automation.hold_" + ("released" if how == "release" else "dropped"),
        aid,
        {"runs": n, "rule": hold["rule"], "dropped": hold["dropped"]},
    )
    AU.audit_log.write(c, actor, "automation:" + aid, before, {"hold": None, how: n}, via)
    return n


def _absorbed(c: Any, row: Any):
    """A schedule keeps the routine's one-open-run rule (CONTRACT section 4, Overlap), converted or made new: an
    occurrence while the task its last run opened is unfinished starts no run, so hours missed while its bot was held
    arrive as one turn, not one each. It counts as dropped and its owner bot is told, as the routine told it
    (backend/scheduler.py), so the open task is never left in silence. A schedule that finds works on the tasks it
    found, not one of its own, and runs one at a time instead (`queue`)."""
    AU = _AU()
    flow = AU.flow_of(row)
    if (flow.get("trigger") or cast("dict[Any, Any]", {})).get("type") != "schedule" or AU._finds(flow["steps"]):
        return False
    last = c.execute(
        "SELECT ref_task_id AS task FROM message_refs "
        "WHERE json_extract(refs,'$.automation')=? ORDER BY created_at DESC LIMIT 1",
        (row["id"],),
    ).fetchone()
    open_task = (
        c.execute("SELECT id FROM tasks WHERE id=? AND status='open'", (last["task"],)).fetchone()
        if last and last["task"]
        else None
    )
    if not open_task:
        return False
    AU._count(c, row["id"], "dropped")
    owner = str(flow.get("owner") or "")
    if owner.startswith("bot:"):
        AU.H.notice(
            c,
            AU.H.TICO_ACTOR,
            owner,
            f"Scheduled occurrence {AU.H.now()[:16].replace('T', ' ')}Z of {flow.get('name')} "
            "absorbed into this open task; continue it or mark it done.",
            refs={"task": open_task["id"], "wake": "occurrence"},
        )
    return True


def _bot_away(c: Any, row: Any):
    """Why a schedule owned by a bot that is not active (paused, being set up) is passed over until it is back, as the
    routine scheduler passed over its routines, or None."""
    AU = _AU()
    owner = AU.flow_of(row).get("owner") or ""
    found = AU.H.bot(c, owner[4:]) if owner.startswith("bot:") else None
    return f"its bot is {found.get('state')}" if found and found.get("state") != "active" else None


def _no_input(c: Any, row: Any, settings: Any, at: Any, zone: Any):
    """Why a converted routine's scheduled run would have nothing to work on (backend/routines.py `no_input`: the
    Strategy Owner's KPI pass with the regular checks off, the Librarian's curate run with nothing new), or None."""
    AU = _AU()
    flow = AU.flow_of(row)
    source = flow.get("source")
    if not isinstance(source, dict) or cast("dict[Any, Any]", source).get("kind") != "routine" or settings is None:
        return None
    sid = str(cast("dict[Any, Any]", source).get("id") or "")
    bot, _, key = sid.partition(":")
    # A routine the cutover moved keeps its old row; one made as an automation is named by its id, `<bot>:<key>`.
    schedule = c.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone() or {
        "id": sid,
        "bot": bot,
        "routine_key": key,
    }
    # Its words are the automation's now: a team that rewrote them (or added steps) gave it other work.
    steps = flow.get("steps") or cast("list[Any]", [])
    words = steps[0].get("prompt") if len(steps) == 1 and steps[0].get("type") == "bot_turn" else None
    from . import routines

    try:
        return cast(Any, routines).no_input(
            c, settings, {**dict(schedule), "playbook": words}, at.astimezone(ZoneInfo(zone))
        )
    except Exception:  # a check that fails lets the run go ahead
        AU.log.exception("no_input check failed for %s", row["id"])
        return None


def _stored_ref(ref: Any):
    """A run's trigger ref as the table keeps it, for both the insert and the dedupe lookup. A ref over 200 characters
    (a long mailbox leaves no room for its message id) keeps its first 183 and the first 16 hex of its sha256, so two
    refs that share a long prefix stay distinct and each finds its own run."""
    text = str(ref or "")
    if len(text) <= 200:
        return text
    return text[:183] + ":" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def queue(c: Any, row: Any, payload: Any, ref: Any = "", *, manual: Any = False, chain: Any = ()):
    AU = _AU()
    with AU.SRC.writing_as(AU.SRC.automation_key(row["id"])):  # Tico lines this run's guard and runs write
        return AU._queue(c, row, payload, ref, manual=manual, chain=chain)


def queue_sweep(c: Any, row: Any, due_at: Any):
    """Queue a scheduled sweep run for a `message` automation's `sweep` section, overlap-guarded and deduped."""
    AU = _AU()
    flow = AU.flow_of(row)
    sweep = flow.get("sweep")
    if not isinstance(sweep, dict):
        return None
    sweep_map = cast("dict[Any, Any]", sweep)
    payload: dict[str, Any] = {"sweep": {"at": due_at, "tz": sweep_map.get("tz") or "UTC"}}
    return AU.queue(c, row, payload, f"sweep:{due_at}", chain=(row["id"],))


def _queue(c: Any, row: Any, payload: Any, ref: Any = "", *, manual: Any = False, chain: Any = ()):
    """A queued run of this automation's current version, or None: an automation with a `find` runs one at a time (an
    occurrence while one is unfinished is passed over, counted as dropped), a schedule absorbs an occurrence
    while its last task is open (`_absorbed`), and on hold (the run guard's, `_guard`) the run is kept as `held`, the
    one that trips it included; past RUN_GUARD_BURST runs since the hold started it is dropped (the queued runs moved
    to held when it started do not count). A manual run never trips the guard and is refused while on hold."""
    AU = _AU()
    stored = AU._stored_ref(ref)
    if (
        not manual
        and stored.startswith("sweep:")
        and c.execute(
            "SELECT 1 FROM automation_runs WHERE automation_id=? AND trigger_ref LIKE 'sweep:%' "
            "AND status IN ('queued','running','waiting','held') LIMIT 1",
            (row["id"],),
        ).fetchone()
    ):
        AU._count(c, row["id"], "dropped")
        return None
    if (
        not manual
        and AU._finds(AU.flow_of(row)["steps"])
        and c.execute(
            "SELECT 1 FROM automation_runs WHERE automation_id=? AND status IN ('queued','running','waiting','held') "
            "LIMIT 1",
            (row["id"],),
        ).fetchone()
    ):
        AU._count(c, row["id"], "dropped")
        return None
    if not manual and AU._absorbed(c, row):
        return None
    if (
        stored.startswith("due:")
        and c.execute(
            "SELECT 1 FROM automation_runs WHERE automation_id=? AND trigger_ref=? AND status!='failed' LIMIT 1",
            (row["id"], stored),
        ).fetchone()
    ):
        # One due day, one run: a repeated or concurrent pass for the same day starts nothing new.
        return None
    if (
        stored.startswith(("slack:", "mail:", "listening:", "sweep:"))
        and c.execute(
            "SELECT 1 FROM automation_runs WHERE automation_id=? AND trigger_ref=? LIMIT 1", (row["id"], stored)
        ).fetchone()
    ):
        # One Slack or mail message, one run: a message offered again (its mail row swept, or a label change exported
        # it again) starts nothing new. A listening's send time likewise: a repeated pass cannot send twice. The run stays after its message's row goes (automation_runs_trigger).
        return None
    held = AU._hold_row(c, row["id"])
    if held and manual:
        return None
    tripped = None if held or manual else AU._guard(c, row)
    if tripped:
        AU._hold(c, row, tripped[0])
    on_hold = bool(held or tripped)
    arrivals = held["arrivals"] if held else 0
    rid = None
    if on_hold and arrivals >= AU.RUN_GUARD_BURST:
        AU._count(c, row["id"], "dropped")
        AU._counted(c, row["id"], "dropped")
    else:
        rid = AU._insert_run(c, row, payload, stored, on_hold, manual=manual, chain=chain)
    if tripped:
        AU._hold_told(c, row, tripped[0], tripped[1], AU.hold_of(c, row["id"])["held"])
    return rid


def _insert_run(c: Any, row: Any, payload: Any, ref: Any, on_hold: Any, *, manual: Any = False, chain: Any = ()):
    AU = _AU()
    rid = "run_" + AU.H.new_id()
    c.execute(
        "INSERT INTO automation_runs(id,automation_id,version,trigger_ref,started_at,status,saved_state,chain) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            rid,
            row["id"],
            row["version"],
            ref,
            AU.H.now(),
            "held" if on_hold else "queued",
            json.dumps(AU.E.start(payload, manual=manual), default=str),
            json.dumps(list(chain)),
        ),
    )
    AU._count(c, row["id"], "runs")
    if on_hold:
        AU._counted(c, row["id"], "arrivals")
    else:
        AU._ring(c)
    return rid


INTAKE_AUTOMATION = "auto_builtin_intake:"


def replay_intake(c: Any, connection_id: Any, ref: Any):
    AU = _AU()
    prior = c.execute(
        "SELECT id,status,saved_state FROM automation_runs WHERE automation_id=? AND trigger_ref=? "
        "AND trigger_ref LIKE 'intake:%'",
        (AU.INTAKE_AUTOMATION + connection_id, ref),
    ).fetchone()
    if prior and prior["status"] == "failed" and prior["saved_state"]:
        state = json.loads(prior["saved_state"])
        if state.get("payload") and not state.get("replayed"):
            state.update(replayed=True, recover=True)
            c.execute(
                "UPDATE automation_runs SET status='queued',finished_at=NULL,wake_at=NULL,saved_state=? WHERE id=?",
                (json.dumps(state), prior["id"]),
            )
            AU._ring(c)
    return prior["id"] if prior else None


def queue_intake(c: Any, connection_id: Any, owner_id: Any, ref: Any, payload: Any):
    """Persist an authenticated arrival even when ordinary automation triggers would drop it."""
    AU = _AU()
    aid = AU.INTAKE_AUTOMATION + connection_id
    row = AU._row(c, aid)
    owner = "person:" + owner_id
    if row is None:
        flow = AU.F.check(
            {
                "name": "Conversation intake",
                "owner": owner,
                "builtin": True,
                "readonly": True,
                "trigger": {"type": "event", "name": "mail.intake"},
            }
        )
        AU._save(c, AU.H.TICO_ACTOR, aid, flow, None, audit=False)
        row = AU._row(c, aid)
    return AU._insert_run(c, row, payload, ref, AU._runnable(c, aid) == "held")


def _turn_chain(c: Any):
    """The chain of the bot turn this write comes from, when an automation's notice or task started it: what the
    automation wrote carries `automation_chain` in its refs, and the turn's writes inherit it."""
    AU = _AU()
    attempt = AU.H.RUN.get()
    return AU._attempt_chain(c, attempt) if attempt else ()


def _attempt_chain(c: Any, attempt: Any):
    """The chain on the message that started this attempt's job (empty when no automation started the turn)."""
    found = c.execute(
        "SELECT m.refs FROM attempts a JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id WHERE a.id=?",
        (attempt,),
    ).fetchone()
    try:
        return tuple(
            (json.loads(found[0] or "{}") if found else cast("dict[Any, Any]", {})).get("automation_chain") or ()
        )
    except (TypeError, ValueError):
        return ()


@contextlib.contextmanager
def acting_for(chain: Any):
    """What a runner does for a turn (its claim, start and end) acts with the chain of the automation that started the
    turn, as the turn's own writes do, so the change it makes (a task's state, say) cannot start that automation again.
    Without it, a turn that moves its own task re-runs the automation on task.step_changed, and each run's turn does the
    same. An empty chain changes nothing."""
    AU = _AU()
    token = AU.CHAIN.set(tuple(chain) or AU.CHAIN.get())
    try:
        yield
    finally:
        AU.CHAIN.reset(token)


def for_attempt(c: Any, attempt: Any):
    """The chain of the attempt's turn, for `acting_for` around the runner's start or end of it."""
    AU = _AU()
    return AU.acting_for(AU._attempt_chain(c, attempt))


def turn_source(c: Any) -> Any:
    """The automation run behind the bot turn this write comes from (`H.RUN`), as a market change names it:
    {turn: {attempt, bot, task}, automation, run}. None for a write no automation's turn made."""
    AU = _AU()
    attempt = AU.H.RUN.get()
    found = (
        c.execute(
            "SELECT a.bot_id, m.refs FROM attempts a JOIN jobs j ON j.id=a.job_id "
            "JOIN messages m ON m.id=j.message_id WHERE a.id=?",
            (attempt,),
        ).fetchone()
        if attempt
        else None
    )
    try:
        refs = json.loads(found["refs"] or "{}") if found else cast("dict[Any, Any]", {})
    except (TypeError, ValueError):
        refs: dict[Any, Any] = {}
    run = (
        c.execute(
            "SELECT automation_id, saved_state FROM automation_runs WHERE id=?", (refs.get("automation_run"),)
        ).fetchone()
        if refs.get("automation_run")
        else None
    )
    if not run:
        return None
    return {
        "turn": {"attempt": attempt, "bot": cast(Any, found)["bot_id"], "task": AU.H._task_ref(refs.get("task"))},
        "automation": run["automation_id"],
        "run": refs["automation_run"],
    }


def fire(
    c: Any,
    kind: Any,
    payload: Any,
    ref: Any = "",
    match: Any = None,
    access: Any = None,
    only: Any = None,
    now: Any = None,
) -> Any:
    """Queue a run of every enabled automation on a `kind` trigger (or the one `only`) that `match(trigger)` takes,
    that may read what arrived (`access(row)`, its owner's rights now) and whose trigger filters hold; one dropped
    counts toward its day. Returns the queued run ids. Never raises: an automation problem must not undo the write
    that triggered it. `now` is the time its end dates are read at, when the caller already decided on one."""
    AU = _AU()
    try:
        chain = AU.CHAIN.get() or AU._turn_chain(c)
        if len(chain) >= AU.MAX_CHAIN:
            return cast("list[Any]", [])
        queued, now = cast("list[Any]", []), now or AU.H.now()
        for row in c.execute(
            "SELECT * FROM automations WHERE deleted_at IS NULL AND enabled=1 AND trigger_type=? "
            + ("AND id=? " if only else "")
            + "ORDER BY created_at",
            (kind, *((only,) if only else ())),
        ).fetchall():
            row = dict(row)
            if row["id"] in chain:
                continue
            flow = AU.flow_of(row)
            if flow.get("readonly") or AU.F.ended(flow, now):  # a built-in that shows work Tico runs itself, or ended
                continue
            trigger = flow["trigger"]
            if match and not match(trigger):
                continue
            if row["builtin"] and AU._stands_down(c, row["id"], trigger):
                continue
            if (access and not access(row)) or not AU.F.all_hold(
                trigger.get("filters") or cast("list[Any]", []), payload
            ):
                AU._count(c, row["id"], "dropped")
                continue
            rid = AU.queue(c, row, payload, ref, chain=(*chain, row["id"]))
            if rid:
                queued.append(rid)
        return queued
    except Exception:  # noqa: BLE001 - logged, never raised into the trigger's write
        AU.log.warning("automation trigger %s failed", kind, exc_info=True)  # automations' logger, as before the move
        return cast("list[Any]", [])


def hub_checks(c: Any, task: Any):
    """Hook point for the task flow's own checks before a task_received automation runs (CONTRACT §2). Nothing yet:
    every task passes."""
    return True


def on_event(c: Any, type_: Any, subject: Any, data: Any, actor: Any, access: Any = None) -> Any:
    """A catalog event (backend/event_catalog.py): `event` automations on it, and `task_received` on a task that now
    has an owner. `access(row)`: whether this automation's owner may hear of it, for an event about something private."""
    AU = _AU()
    from . import event_catalog as CAT

    name = cast(Any, CAT).canonical(type_) or type_
    facts = data() if callable(data) else (data or cast("dict[Any, Any]", {}))
    payload = {
        "event": {
            "name": name,
            "subject": subject,
            "actor": actor,
            **({"data": facts} if facts else cast("dict[Any, Any]", {})),
        }
    }
    # A trigger may name an event by an alias (a converted routine's `release_published`): it hears the canonical name.
    AU.fire(
        c,
        "event",
        payload,
        f"{name}:{subject}",
        lambda t: cast(Any, CAT).matches(t["name"], name) or (cast(Any, CAT).canonical(t["name"]) or t["name"]) == name,  # pyright: ignore[reportUnknownLambdaType]
        access=access,
    )
    if (
        name in ("task.created", "task.assigned")
        and isinstance(facts, dict)
        and cast("dict[Any, Any]", facts).get("owner_id")
    ):
        task = AU.H.task(c, subject)
        if task and not AU.H.task_private(c, task) and AU.hub_checks(c, task):
            # The owner is the event's: the one the task was given to by the change that published it.
            task = AU._received_task(c, task, facts["owner_id"])
            owner = AU.F.owner_ref(facts["owner_id"])
            AU.fire(
                c,
                "task_received",
                {"task": task, "event": {"name": name}},
                f"task:{subject}:{name}",
                lambda t: AU.F.owner_ref(t["to"]) == owner,  # pyright: ignore[reportUnknownLambdaType]
            )


def _received_task(c: Any, task: Any, owner: Any):
    """The task as a `task_received` automation hears it, keyed by the names its flow reads. The row's columns are read
    under this code's names, so a column renamed since the row was read still fills its field. `body` is what it was
    asked with, its first message (a task has no description)."""
    AU = _AU()
    fields = ("id", "title", "status", "requester", "pipeline_id", "stage_id")
    return {
        **{k: task.get(AU.renames.current_column("tasks", k)) for k in fields},
        "body": AU.H.task_request_text(c, task["id"]),
        "owner": owner,
    }


# The Gmail category labels a message can carry, as the words a rule reads. A message in no category has none.
MAIL_CATEGORIES = {
    "CATEGORY_PERSONAL": "primary",
    "CATEGORY_PROMOTIONS": "promotions",
    "CATEGORY_SOCIAL": "social",
    "CATEGORY_UPDATES": "updates",
    "CATEGORY_FORUMS": "forums",
}


def _mail_category(labels: Any):
    AU = _AU()
    return next(
        (AU.MAIL_CATEGORIES[str(label).upper()] for label in labels if str(label).upper() in AU.MAIL_CATEGORIES), ""
    )


def _calendar_invite(attachments: Any):
    """A calendar part or an .ics file. Each attachment comes with its MIME type (backend/modules/channels/mail/mail_lib/gmail.py),
    so the type is read as well as the name; a bare name (no type) is read as the name alone."""
    for a in attachments:
        if isinstance(a, dict):
            if str(cast("dict[Any, Any]", a).get("type") or "").lower() == "text/calendar" or str(
                cast("dict[Any, Any]", a).get("name") or ""
            ).lower().endswith(".ics"):
                return True
        elif str(a or "").lower().endswith(".ics"):
            return True
    return False


def mail_watch(c: Any, mailbox: Any, synced_at: Any):
    """Where a mailbox's watch starts, as an ISO time: its message automations act on the mail received from there on,
    once each. The server's first check of a mailbox sets it, a day before that check (MAIL_LOOKBACK_HOURS), so the last
    day's mail is news when a mailbox is connected. It never moves after that: a gap (an outage, a quiet weekend) leaves
    the mail that arrived in it news, and the per-automation cap (MAX_IN_FLIGHT) paces the backlog. The caller stores
    the result on the mailbox's row (backend/gmail_watch.py), which keeps the first one stored."""
    AU = _AU()
    row = c.execute("SELECT watching_since_at FROM mailboxes WHERE address=?", (str(mailbox).lower(),)).fetchone()
    if row and row["watching_since_at"]:
        return row["watching_since_at"]
    # In UTC: an offset in the sync's stamp is an instant, and H.shift would keep its local clock.
    at = AU.H.parse_ts(synced_at)
    at = (at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at).astimezone(timezone.utc)
    return (at - timedelta(hours=AU.MAIL_LOOKBACK_HOURS)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def on_mail(c: Any, mailbox: Any, message: Any, watch: Any = None) -> Any:
    """A new message in a mailbox (backend/gmail_watch.py read it from Gmail), for the automations of that mailbox's
    person: whose it is is checked again now, since a person may have lost it since. `watch` (`mail_watch`): a message
    received before the mailbox's watch began is old mail a check listed again, and no automation hears it.
    A message with no received time (0) is heard as it always was."""
    AU = _AU()
    epoch = int(getattr(message, "epoch", 0) or 0)
    since = AU.H.parse_ts(watch)
    if since and since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    if since and 0 < epoch < since.timestamp():
        return cast("list[Any]", [])
    raw = list(getattr(message, "attachments", None) or cast("list[Any]", []))
    attachments = [cast("dict[Any, Any]", a).get("name") if isinstance(a, dict) else str(a) for a in raw]
    sender = str(message.from_addr or "").lower()
    payload = {
        "message": {
            "source": "mail",
            "mailbox": mailbox,
            "id": message.msg_id,
            "thread": message.thread_id,
            "from": message.from_addr,
            "from_name": getattr(message, "from_header", "") or "",
            "from_domain": sender.rpartition("@")[2] if "@" in sender else "",
            "to": list(message.to or cast("list[Any]", [])),
            "cc": list(getattr(message, "cc", None) or cast("list[Any]", [])),
            "subject": message.subject,
            "snippet": message.snippet,
            "body": (message.body or "")[:8000],
            "labels": list(message.labels or cast("list[Any]", [])),
            "list_id": message.list_id,
            "category": AU._mail_category(message.labels or cast("list[Any]", [])),
            "unsubscribe": bool(getattr(message, "has_unsubscribe", False)),
            "attachments": [a for a in attachments if a],
            "is_calendar_invite": AU._calendar_invite(raw),
            "known_sender": getattr(message, "known_sender", None),
            "internal": bool(message.is_internal),
            "date": message.date,
        }
    }
    return AU.fire(
        c,
        "message",
        payload,
        f"mail:{mailbox}:{message.msg_id}",
        lambda t: str(t["inbox"]).lower() == str(mailbox).lower(),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        access=lambda row: AU.may_read_inbox(c, row["owner_id"], mailbox),  # pyright: ignore[reportUnknownLambdaType]
    )


def on_slack(c: Any, event: Any, person: Any, channel: Any = None, settings: Any = None):
    """A Slack message the gateway let in: queued for a `message` automation on its inbox, `slack:dm` for a direct
    message (the owner's own only) or `slack:#<channel>` (a channel the owner reads). Returns the run ids; any means
    the automation handles it and the gateway's own routing does not."""
    AU = _AU()
    channel = channel or cast("dict[Any, Any]", {})
    dm = event.get("channel_kind") == "im" or channel.get("kind") == "im"
    inbox = "slack:dm" if dm else "slack:#" + str(channel.get("name") or event.get("channel") or "").lstrip("#").lower()
    payload = {
        "message": {
            "source": "slack",
            "inbox": inbox,
            "channel": str(event.get("channel") or ""),
            "ts": event.get("ts"),
            "thread_ts": event.get("thread_ts") or event.get("ts"),
            "from": "person:" + person["id"],
            "text": str(event.get("text") or "")[:8000],
        }
    }
    return AU.fire(
        c,
        "message",
        payload,
        f"slack:{event.get('channel')}:{event.get('ts')}",
        lambda t: str(t["inbox"]).lower() == inbox,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        access=lambda row: AU.may_read_inbox(  # pyright: ignore[reportUnknownLambdaType]
            c, row["owner_id"], inbox, sender="person:" + person["id"], settings=settings
        ),
    )


def on_webhook(c: Any, trigger_id: Any, name: Any, type_: Any, delivery: Any, payload: Any, content: Any) -> Any:
    """A call to an incoming trigger (backend/triggers.py), after its secret, dedupe and rate limit."""
    AU = _AU()
    queued = AU.fire(
        c,
        "webhook",
        {
            "webhook": {
                "id": trigger_id,
                "name": name,
                "type": type_,
                "delivery": delivery,
                "data": payload,
                "content": content,
            }
        },
        f"webhook:{trigger_id}:{delivery}",
        lambda t: t["id"] == trigger_id,  # pyright: ignore[reportUnknownLambdaType]
    )
    held = (
        {
            r[0]
            for r in c.execute(
                "SELECT id FROM automation_runs WHERE status='held' AND id IN (SELECT value FROM json_each(?))",
                (json.dumps(queued),),
            )
        }
        if queued
        else cast("set[Any]", set())
    )
    return [
        {"outcome": "automation", "target": rid, "ok": True, "detail": "run held" if rid in held else "run queued"}
        for rid in queued
    ]


def _run_flow(c: Any, run: Any) -> Any:
    """The flow a run works on, as `Hub.go` builds it: its version's steps, with the owner and the rest as they are now.
    None when the automation or its version is gone."""
    AU = _AU()
    row = c.execute("SELECT * FROM automations WHERE id=?", (run["automation_id"],)).fetchone()
    version = c.execute(
        "SELECT flow FROM automation_versions WHERE automation_id=? AND n=?", (run["automation_id"], run["version"])
    ).fetchone()
    if not row or not version:
        return None
    flow: dict[str, Any] = {
        **{k: v for k, v in AU.flow_of(row).items() if k not in AU.VERSIONED},
        **json.loads(version["flow"]),
    }
    sweep = flow.get("sweep")
    if str(run["trigger_ref"] or "").startswith("sweep:") and isinstance(sweep, dict):
        flow = {
            **flow,
            "steps": cast("dict[Any, Any]", sweep).get("steps") or cast("list[Any]", []),
            "batch": None,
            "_sweep_run": True,
        }
    return flow


def _only_if(app: Any, flow: Any, state: Any):
    """The trigger's Only if check (backend/automation_only_if.py), read once, as the run is first claimed and before
    any step: its record (count and rule, never the items) kept in the run's state as `only_if`, its count and items in
    the payload for the steps to read. A miss, or a check that cannot be read, skips the run with its reason. A run
    started by hand, or one already past the check, is not checked again."""
    only_if = (flow.get("trigger") or cast("dict[Any, Any]", {})).get("only_if")
    if not only_if or "only_if" in state or state.get("manual") or state.get("steps"):
        return state
    from . import automation_only_if

    checked, items = automation_only_if.evaluate(app, only_if)
    state = {
        **state,
        "only_if": checked,
        # A skipped run keeps no items: no step reads them.
        "payload": {
            **(state.get("payload") or cast("dict[Any, Any]", {})),
            "only_if": {"count": checked["count"], "items": items if checked["ok"] else cast("list[Any]", [])},
        },
    }
    if not checked["ok"]:
        state.update(status="skipped", threads=[])
    return state


def _bind_only_if(flow: Any, before: Any, actor: Any) -> Any:
    """An Only if reads with the access of whoever last set what the run does (backend/automation_only_if.py): its
    items reach the steps, so a save or proposal that changes the check, the steps, the owner they act as or anything
    else the run does binds it to `actor`, and an editor never has items sent where they chose that only another could
    see. A save that changes none of it (a rename, a pause) keeps the reader; `before` None (a version made current)
    binds it to `actor` all the same. A `set_by` a client sent is never kept."""
    AU = _AU()
    only_if = (flow.get("trigger") or cast("dict[Any, Any]", {})).get("only_if")
    if not isinstance(only_if, dict):
        return flow
    from . import automation_only_if as O

    def does(f: Any) -> Any:
        trigger = dict((f or cast("dict[Any, Any]", {})).get("trigger") or cast("dict[Any, Any]", {}))
        if isinstance(trigger.get("only_if"), dict):
            trigger["only_if"] = O.rule(trigger["only_if"])
        # Its owner too: the steps act as the owner, so a new owner is a new home for the items.
        return {
            **AU._versioned({**(f or cast("dict[Any, Any]", {})), "trigger": trigger}),
            "owner": (f or cast("dict[Any, Any]", {})).get("owner"),
        }

    was = ((before or cast("dict[Any, Any]", {})).get("trigger") or cast("dict[Any, Any]", {})).get("only_if")
    kept = cast("dict[Any, Any]", was).get("set_by") if isinstance(was, dict) and does(flow) == does(before) else None
    bound = {**O.rule(cast("dict[Any, Any]", only_if)), "set_by": kept or actor}
    return {**flow, "trigger": {**flow["trigger"], "only_if": bound}}


def turn_done(c: Any, attempt: Any, outcome: Any, text: Any):
    """A bot's turn ended (after `H.turn_finish` priced it). The run that started it (its notice carries
    `automation_run`) is charged its cost, which counts toward the spend cap, and a run waiting on it takes its answer
    and is queued. A run being worked now finds the answer when it is saved."""
    AU = _AU()
    job = (
        c.execute("SELECT message_id FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()
        if attempt["job_id"]
        else None
    )
    msg = AU.H.message(c, job["message_id"]) if job and job["message_id"] else None
    refs = (msg or cast("dict[Any, Any]", {})).get("refs") or cast("dict[Any, Any]", {})
    rid = refs.get("automation_run")
    run = c.execute("SELECT * FROM automation_runs WHERE id=?", (rid,)).fetchone() if rid else None
    if not run:
        return
    # A turn the run started is its task's; a notice (wake_bot, note) is its message.
    ref = AU.H._task_ref(refs.get("task")) if refs.get("automation_step") else cast(Any, msg)["id"]
    priced = c.execute("SELECT est_cost_usd FROM attempts WHERE id=?", (attempt["id"],)).fetchone()
    cost, ok = float((priced and priced[0]) or 0), outcome == "completed"
    if run["status"] == "running" or (run["status"] == "skipped" and run["claimed_at"]):
        # Still being worked (a run dropped mid-step is too, until its step is saved): the save takes the answer.
        c.execute(
            "INSERT OR REPLACE INTO automation_turn_answers(run_id,ref,text,cost,ok,created_at) VALUES(?,?,?,?,?,?)",
            (rid, ref, text or "", cost, int(ok), AU.H.now()),
        )
        return
    state = json.loads(run["saved_state"]) if run["saved_state"] else None
    c.execute("DELETE FROM automation_holds WHERE ref=?", (ref,))
    AU._ring(c)  # the slot the turn held is free: a queued run of its automation may start now
    if state is None:
        c.execute("UPDATE automation_runs SET cost=round(cost+?,6) WHERE id=?", (cost, rid))
        return
    answered = AU._take(state, ref, text, cost, ok, AU._run_flow(c, run))
    status = (
        AU._runnable(c, run["automation_id"]) if answered and run["status"] in ("waiting", "queued") else run["status"]
    )
    c.execute(
        "UPDATE automation_runs SET status=?,saved_state=?,cost=?,wake_at=CASE WHEN ? IN ('queued','held') "
        "THEN NULL ELSE wake_at END WHERE id=?",
        (status, json.dumps(state, default=str), state["cost"], status, rid),
    )
    if status == "queued":
        AU._ring(c)


def _take_parked(c: Any, rid: Any, state: Any):
    """Turns that ended while the run was being worked: their answers and costs on its state, their spend holds
    released."""
    AU = _AU()
    run = c.execute("SELECT * FROM automation_runs WHERE id=?", (rid,)).fetchone()
    flow = AU._run_flow(c, run) if run else None
    for answer in c.execute(
        "SELECT * FROM automation_turn_answers WHERE run_id=? ORDER BY created_at", (rid,)
    ).fetchall():
        if state.get("threads") is not None:
            AU._take(state, answer["ref"], answer["text"], answer["cost"], bool(answer["ok"]), flow)
        else:
            state["cost"] = round(state.get("cost", 0) + answer["cost"], 6)
        c.execute("DELETE FROM automation_holds WHERE ref=?", (answer["ref"],))
    c.execute("DELETE FROM automation_turn_answers WHERE run_id=?", (rid,))


def _take(state: Any, ref: Any, text: Any, cost: Any, ok: Any, flow: Any):
    """A turn's end on the run's state: the answer of a waiting step, else the cost of a step it started, else the
    cost on the run. Returns whether a waiting step took it. `flow` is the run's flow as it is now: a choose answer
    decides its owner against it, as it is recorded."""
    AU = _AU()
    if AU.E.answer(state, ref, text or "", cost, ok=ok, flow=flow):
        return True
    if not AU.E.charge(state, ref, cost):
        state["cost"] = round(state.get("cost", 0) + cost, 6)
    return False
