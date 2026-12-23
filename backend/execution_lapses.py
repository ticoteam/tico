# pyright: strict
"""Work whose attempt lapsed or was handed back: expiring leases a runner stopped renewing (`expire`), telling the
owner of a run held for review, settling a job that never started, returning a payer's claim, handing claimed work
back to the queue, and restoring a lapsed run whose runner came back.

These were methods of execution.Execution; the class keeps each as an attribute that is the same function. The code
reads execution's names through `from . import execution as E`, the typed module, at call time (there is no `Any`
accessor), so a test that patches `execution.<name>` (PRE_START_TRIES, time) or `Execution.<name>` still reaches it,
and this module never imports execution at load.
"""

import logging
from types import SimpleNamespace
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .execution import Execution

# What execution.Execution binds as its methods.
__all__ = [
    "expire",
    "tell_held",
    "settle_unstarted",
    "return_payer_claim",
    "hand_back",
    "restore",
]

NEVER_STARTED = "Its held run ended before it started."


def expire(
    self: "Execution",
    c: Any,
    *,
    attempt_ids: Any = None,
    limit: Any = None,
    lost_runner: Any = None,
    completing: Any = False,
    paused: Any = False,
    forced: Any = False,
):
    from . import execution as E

    now = E.H.now()
    overdue = set(E.start_places.overdue(c)) if not lost_runner else set()  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped start_places.overdue
    # The existing indexed event is committed atomically with its extension, so rollback
    # cannot consume grace and a later contact cohort cannot extend the same attempt twice.
    from .run_diagnostics import CAP_EVENT

    rows = c.execute(
        "SELECT a.*,EXISTS(SELECT 1 FROM events e WHERE e.target=a.id "
        "AND e.action='attempt.lease-grace') AS already_graced,"
        "EXISTS(SELECT 1 FROM events e WHERE e.target=a.id AND e.action=?) AS capped,"
        "EXISTS(SELECT 1 FROM bots b WHERE b.id=a.bot_id AND b.state='paused') AS bot_paused "
        "FROM attempts a WHERE state IN ('leased','running') AND "
        + (
            "runner_id=?"
            if lost_runner
            else "(lease_until<=?" + (" OR id IN (" + ",".join("?" * len(overdue)) + ")" if overdue else "") + ")"  # pyright: ignore[reportUnknownArgumentType] - untyped start_places.overdue result
        )
        + (" AND id IN (" + ','.join('?' * len(attempt_ids)) + ")" if attempt_ids else "")
        + " ORDER BY lease_until,id"
        + (" LIMIT ?" if limit is not None else ""),
        (CAP_EVENT, lost_runner or now, *overdue, *(attempt_ids or ()), *((limit,) if limit is not None else ())),
    ).fetchall()
    # Contact alone does not enroll future work in a grace cohort: expiration must
    # first observe overdue leases, as it did before maintenance was chunked.
    graces = (  # pyright: ignore[reportUnknownVariableType] - untyped Execution.stall_recovery
        self.stall_recovery(now)  # pyright: ignore[reportUnknownMemberType] - untyped start_places.overdue result
        if not lost_runner
        and not paused
        and not forced
        and any(row["id"] not in overdue and not row["bot_paused"] for row in rows)
        else ()
    )
    for row in rows:
        with E.isolated(c, "expire", row["id"]):  # pyright: ignore[reportUnknownMemberType] - untyped batch_work.isolated
            row_paused = bool(paused or row["bot_paused"])
            # Its runner's call arrived and waits for the lock: the lease lapsed on our side, not the runner's.
            # A run the server capped or a paused bot is not extended by a call in flight or by stall grace.
            heard = (  # pyright: ignore[reportUnknownVariableType] - untyped Execution.still_calling
                None
                if lost_runner or forced or row_paused or row["id"] in overdue or row["capped"]
                else self.still_calling(row, now)  # pyright: ignore[reportUnknownMemberType] - untyped Execution.still_calling
            )
            if heard:
                until = E.H.shift(heard, seconds=self.store.settings.lease_seconds)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped hubdb.shift and Store.settings.lease_seconds
                c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (until, row["id"]))
                E.H.event(
                    c,
                    E.H.TICO_ACTOR,
                    "attempt.lease-held",
                    row["id"],
                    {"bot": row["bot_id"], "lapsed": row["lease_until"], "heard_at": heard, "lease_until": until},
                )
                continue
            grace = next((g for g in graces if row["lease_until"] <= g[1]), None)  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType] - untyped attempt row from Execution.attempt
            if (
                grace
                and not row["already_graced"]
                and not forced
                and not row_paused
                and row["id"] not in overdue
                and not row["capped"]
            ):
                served_at, _, until = grace  # pyright: ignore[reportUnknownVariableType] - untyped Execution.stall_recovery result
                c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (until, row["id"]))
                E.H.event(
                    c,
                    E.H.TICO_ACTOR,
                    "attempt.lease-grace",
                    row["id"],
                    {
                        "bot": row["bot_id"],
                        "lapsed": row["lease_until"],
                        "lease_until": until,
                        "served_at": served_at,
                    },
                )
                continue
            # A start that reported a tool call or a push did run something: like a running turn, it may have
            # pushed, sent or paid, so it is held for a check (auto_reconcile), never put back in line blindly.
            acted = (
                row["state"] == "leased"
                and c.execute(
                    "SELECT 1 FROM attempt_events WHERE attempt_id=? AND kind='tool' UNION ALL "
                    "SELECT 1 FROM attempts WHERE id=? AND writes>0 LIMIT 1",
                    (row["id"], row["id"]),
                ).fetchone()
            )
            retry_state = state = "queued" if row["state"] == "leased" and not acted else "uncertain"
            jobs = c.execute(
                "SELECT j.id,j.message_id,t.status AS task_status FROM jobs j "
                "JOIN messages m ON m.id=j.message_id JOIN conversations cv ON cv.id=m.conversation_id "
                f"LEFT JOIN tasks t ON t.id={E.H.MESSAGE_TASK_SQL} "
                "WHERE j.attempt_id=? AND j.state IN ('leased','running','input')",
                (row["id"],),
            ).fetchall()
            # A lost lease may retry open work, but cannot undo Stop or resurrect a finished task.
            # Inputs folded into a running turn have their own jobs: Stop applies only to its original request.
            # A quarantine's Stop is not the person's choice to drop the request: the run goes back in the queue to run
            # when the quarantine lifts, as it does when the runner hears that Stop (Dev 573), unless a consumed
            # approval, a fallback's unknown work or a named outside action holds it for review (`requeues`).
            benched = (  # pyright: ignore[reportUnknownVariableType] - untyped quarantine_stops.stopped_by
                None
                if row["stop_requested_at"] and E.CH.calls().closed_attempt(c, row["id"])
                else E.quarantine_stops.stopped_by(c, row)  # pyright: ignore[reportUnknownMemberType] - untyped quarantine_stops.stopped_by
            )
            held_back = bool(benched) and not E.quarantine_stops.requeues(c, row)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped quarantine_stops.requeues
            if benched:
                retry_state = state = "uncertain" if held_back else "queued"
            canceled = {
                job["id"]
                for job in jobs
                if (row["stop_requested_at"] and job["id"] == row["job_id"] and not benched)
                or job["task_status"] in ("done", "closed")
            }
            if row["job_id"] in canceled:
                state = "canceled"
            voice_restart = (
                not completing
                and not row_paused
                and row["state"] == "running"
                and state == "uncertain"
                and not row["stop_requested_at"]
                and not row["capped"]
                and E.CH.calls().recover(c, row)
            )
            if voice_restart:
                state = retry_state = "queued"
            if row["state"] == "leased" and E.reported_planned_drain(c, row["id"]):
                planned = E.planned_yield_available(c, row)
                c.execute(
                    "UPDATE attempts SET result=json_set(coalesce(result,'{}'),'$.planned_hand_back',?) WHERE id=?",
                    (int(planned), row["id"]),
                )
            c.execute("UPDATE attempts SET state='expired',finished_at=? WHERE id=?", (E.H.now(), row["id"]))
            if row["state"] == "leased" and not row["started_at"] and not acted:
                from . import limits

                limits.release_action(c, row["id"])  # it never started: the limits it was charged give the run back
            E.task_reads.run_moved(c, row["id"])
            from .performance import stamp_attempt  # pyright: ignore[reportUnknownVariableType] - untyped performance.stamp_attempt

            stamp_attempt(c, row["id"], row["runner_id"], "end")
            # What the claim handed a Gateway run stays while its result may still settle it: a late completion
            # (`completing`) and an `uncertain` run (restored, or decided later: file_result, review._decide) read it.
            if not completing and state != "uncertain":
                E.gateway_connection.forget(c, row["id"])  # pyright: ignore[reportUnknownMemberType] - untyped gateway_connection.forget
            agent_ops, reason = False, ""
            lapsed = row["state"] == "leased" and state == "queued" and not benched
            # Pausing the bot ends its leases itself (bot_settings_routes): Tico took the run, not the computer.
            silent = lapsed and not lost_runner and not row_paused and E.computer_missed(c, row["id"])
            if silent:
                # Never started and never handed back, and not cut by Tico itself: say so on the run (Runs,
                # run_diagnostics.reason) and in the log.
                c.execute("UPDATE attempts SET final_text=? WHERE id=?", (E.LAPSED + ".", row["id"]))
                logging.getLogger("tico.execution").warning(
                    "run %s of %s never started on runner %s (%s)",
                    row["id"],
                    row["bot_id"],
                    row["runner_id"],
                    E.UNSTARTED_CATEGORIES[E.LAPSED],
                )
            if lapsed and not lost_runner:
                tries = E.failed_starts(c, row["job_id"])
                # SAME silent lapses in a row are as stuck as SAME hand-backs for one reason (RD.stuck).
                lapses = E.RD.lapsed_in_a_row(c, row["job_id"]) if silent else 0  # pyright: ignore[reportUnknownMemberType] - untyped run_diagnostics.lapsed_in_a_row
                if tries >= E.PRE_START_TRIES or lapses >= E.RD.SAME:
                    computer = c.execute("SELECT label FROM runners WHERE id=?", (row["runner_id"],)).fetchone()
                    label = (computer["label"] if computer else None) or "its Computer"
                    bot = E.H.bot(c, row["bot_id"])
                    name = (  # pyright: ignore[reportUnknownVariableType] - untyped Store.settings.assistant_name and Store.settings.assistant_bot
                        self.store.settings.assistant_name  # pyright: ignore[reportUnknownMemberType] - untyped Store.settings.assistant_name and Store.settings.assistant_bot
                        if row["bot_id"] == self.store.settings.assistant_bot  # pyright: ignore[reportUnknownMemberType] - untyped Store.settings.assistant_bot
                        else (bot["display_name"] if bot else None)
                    ) or row["bot_id"]
                    version = c.execute(
                        "SELECT release FROM runner_versions WHERE runner_id=?", (row["runner_id"],)
                    ).fetchone()
                    remedy = (
                        "update its Tico"
                        if version and E.runner_versions.incompatible(version["release"])  # pyright: ignore[reportUnknownMemberType] - untyped runner_versions.incompatible
                        else "check that Computer"
                    )
                    reason = f"Your {name} couldn't start on {label}; {remedy}"
                    # SAME silent lapses in a row are named as silence; a spent day's budget only as missed starts.
                    silence = lapses >= E.RD.SAME
                    why = E.RD.LAPSED_WHY if silence else E.RD.MISSED_WHY
                    if silence:
                        reason = f"Your {name} couldn't start on {label}: {why}; {remedy}"
                    # Its last tries never started: no wait clears that, and the next wake would loop again.
                    # Agent Ops gets it and the task waits on it, as for hand-backs (bot_stops.cant_start).
                    agent_ops = bool(E.bot_stops.cant_start(c, row, why, label, lapses=lapses if silence else tries))  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped bot_stops.cant_start
                    if agent_ops:
                        reason = f"Your {name} couldn't start on {label}: {why}. {E.RD.AGENT_OPS_HAS_IT}"
                    state = "failed"
                    c.execute("UPDATE attempts SET state='failed',final_text=? WHERE id=?", (reason, row["id"]))
                    job = c.execute(
                        "SELECT message_id FROM jobs WHERE id=? AND attempt_id=? AND state='leased'",
                        (row["job_id"], row["id"]),
                    ).fetchone()
                    if job:
                        msg = E.H.message(c, job["message_id"])
                        if E.H.is_human(msg["sender_id"]):
                            E.H.say(
                                c,
                                "bot:" + row["bot_id"] if bot else E.H.TICO_ACTOR,
                                msg["sender_id"],
                                reason,
                                kind="notice",
                                conversation_id=msg["conversation_id"],
                                in_reply_to=msg["id"],
                                refs={"turn_id": row["id"]},
                            )
                        elif (
                            msg["sender_id"] == E.H.TICO_ACTOR
                            and (E.H._json(msg.get("refs"), {}) or {}).get("wake") == "assistant_follow_up"
                        ):
                            from . import task_effects

                            task_effects.fallback_follow_up(c, msg, E.H.conversation(c, msg["conversation_id"]))
            for job in jobs:
                job_state = "canceled" if job["id"] in canceled else retry_state if state == "canceled" else state
                c.execute("UPDATE jobs SET state=? WHERE id=?", (job_state, job["id"]))
                if not row["started_at"] and job_state in ("canceled", "failed"):
                    E.bot_stops.clear_claim(c, job["id"], NEVER_STARTED)
                if silent and job_state == "queued":
                    E.wait_unstarted(c, job["id"], row["bot_id"], row["id"])
                if benched and job_state == "queued":
                    E.quarantine_stops.requeue(c, {"id": row["id"], "job_id": job["id"]}, E.H.now()[11:16])  # pyright: ignore[reportUnknownMemberType] - untyped quarantine_stops.requeue
            E.H.turn_finish(
                c,
                E.H.TICO_ACTOR,
                row["id"],
                exit_code="failed" if state == "failed" else "interrupted",
                summary=reason or (E.LAPSED + "." if silent else "Runner lease expired (no heartbeat)"),
                usage_reason="no_result",
            )
            if not completing:
                E.finance_run_ended(c, row["job_id"], row["id"])  # pyright: ignore[reportUnknownMemberType] - untyped execution.finance_run_ended
            facts = (
                E.retry_facts(
                    c,
                    {
                        **dict(next((j for j in jobs if j['id'] == row['job_id']), jobs[0])),
                        'bot_id': row['bot_id'],
                        'attempt_id': row['id'],
                        'created_at': row['created_at'],
                    },
                    row['started_at'],
                    E.H.now(),
                )
                if state == 'uncertain' and jobs and not row["stop_requested_at"]
                else None
            )
            if row["stop_requested_at"]:
                job = c.execute(
                    "SELECT m.conversation_id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.id=?",
                    (row["job_id"],),
                ).fetchone()
                if job:
                    self.stopped(c, row, job["conversation_id"], held=held_back)  # pyright: ignore[reportUnknownMemberType] - untyped Execution.stopped
            elif state == "canceled":
                E.settle_status(c, row["bot_id"], "idle", "", claimed=row["created_at"])
            elif voice_restart:
                E.settle_status(
                    c, row["bot_id"], "idle", "Resuming the call after a lost lease", claimed=row["created_at"]
                )
            elif row["state"] == "leased" and state == "queued":
                E.settle_status(
                    c,
                    row["bot_id"],
                    "idle",
                    "Last run didn't start; it is back in the queue",
                    claimed=row["created_at"],
                    stop=row["id"],
                )
            elif facts and facts['safe']:
                E.settle_status(
                    c,
                    row['bot_id'],
                    'idle',
                    'Resuming after a lost lease; waiting for its computer',
                    claimed=row['created_at'],
                    stop=row['id'],
                )
            elif not completing and E.H.bot(c, row["bot_id"]):
                if not row_paused:
                    E.settle_status(
                        c,
                        row["bot_id"],
                        "idle" if agent_ops else "crashed",
                        reason if state == "failed" else "One run stopped; saved for later",
                        claimed=row["created_at"],
                        stop=row["id"],
                    )
                    if facts and not E.compute_pool.borrowed(row):
                        self.tell_held(c, row, facts)
            E.H.event(
                c,
                E.H.TICO_ACTOR,
                "attempt.expired",
                row["id"],
                {"job_state": state, **({"cause": E.UNSTARTED_CATEGORIES[E.LAPSED]} if silent else {})},
            )


def tell_held(self: "Execution", c: Any, row: Any, facts: Any):
    """One notice to the person whose message a lapsed run was answering, when the run is held for review rather
    than put back in line: without it they see the reply stop partway and then nothing for hours. The time is
    UTC (Tico keeps no general per-person time zone) and a latest time, since a reviewer may act sooner. Only a first
    start, which the sweep resumes on its own within HELD_REVIEW_HOURS when nobody reviews it sooner, and never a
    run Tico's own update cut, which resumes on the next sweep."""
    from . import execution as E

    if facts['starts'] > 1 or facts['update'] or facts['timeout']:
        return
    job = c.execute("SELECT message_id FROM jobs WHERE id=? AND attempt_id=?", (row["job_id"], row["id"])).fetchone()
    msg = E.H.message(c, job["message_id"]) if job else None
    if not msg or E.run_triggers.of_message(msg)[0] != "person_message":  # pyright: ignore[reportUnknownMemberType] - untyped run_triggers.of_message and hubdb.message result
        return
    bot = E.H.bot(c, row["bot_id"])
    name = (  # pyright: ignore[reportUnknownVariableType] - untyped Store.settings.assistant_name and Store.settings.assistant_bot
        self.store.settings.assistant_name  # pyright: ignore[reportUnknownMemberType] - untyped Store.settings.assistant_name and Store.settings.assistant_bot
        if row["bot_id"] == self.store.settings.assistant_bot  # pyright: ignore[reportUnknownMemberType] - untyped Store.settings.assistant_bot
        else (bot["display_name"] if bot else None)
    ) or row["bot_id"]
    by = E.H.shift(E.H.now(), hours=E.HELD_REVIEW_HOURS)[11:16]  # pyright: ignore[reportUnknownMemberType] - untyped hubdb.shift
    # A refused notice (the chat closed, a rule) must not undo the expiry itself, which would retry every tick.
    # It names no in_reply_to: a bot message in reply to the request reads as its answer, and the late result or
    # the resumed turn's real answer would then not be posted.
    c.execute("SAVEPOINT held_notice")
    try:
        E.H.say(
            c,
            "bot:" + row["bot_id"],
            msg["sender_id"],
            f"Your {name} stopped: its computer dropped mid-reply. It will check what it did and pick this up "
            f"again by {by} UTC at the latest.",
            kind="notice",
            conversation_id=msg["conversation_id"],
            refs={"turn_id": row["id"]},
        )
    except (E.H.Refused, E.Problem):
        c.execute("ROLLBACK TO held_notice")
    c.execute("RELEASE held_notice")


def settle_unstarted(
    self: "Execution", c: Any, row: Any, summary: Any, event: Any = "attempt.expired", *, excused: Any = False
):
    """A run its computer took and never started, its attempt already `expired`: its lease lapsed, or its
    computer handed it back (hand_back). Nothing ran, so nothing is held for review and the bot is not crashed:
    the job waits in the queue again and the bot's status line says so softly (last_stop). After PRE_START_TRIES
    such runs within PRE_START_WINDOW_HOURS the job fails instead, with a reason that names the computer, told
    to the person who asked. Hub cuts and planned pauses do not count; the window survives server restarts.
    A computer that hands the job back RD.SAME times in a row for the same reason fails it at once, and
    Agent Ops gets it (bot_stops.cant_start): no wait clears that. A job that goes back in the queue waits first
    (wait_unstarted)."""
    from . import execution as E

    state, reason, agent_ops = "queued", "", False
    tries = E.failed_starts(c, row["job_id"])
    bot = E.H.bot(c, row["bot_id"])
    stuck = E.RD.stuck(c, row) if event == "attempt.returned" else ""  # pyright: ignore[reportUnknownMemberType] - untyped run_diagnostics.stuck
    if not excused and (tries >= E.PRE_START_TRIES or stuck):
        computer = c.execute("SELECT label FROM runners WHERE id=?", (row["runner_id"],)).fetchone()
        label = (computer["label"] if computer else None) or "its Computer"
        name = (  # pyright: ignore[reportUnknownVariableType] - untyped Store.settings.assistant_name and Store.settings.assistant_bot
            self.store.settings.assistant_name  # pyright: ignore[reportUnknownMemberType] - untyped Store.settings.assistant_name and Store.settings.assistant_bot
            if row["bot_id"] == self.store.settings.assistant_bot  # pyright: ignore[reportUnknownMemberType] - untyped Store.settings.assistant_bot
            else (bot["display_name"] if bot else None)
        ) or row["bot_id"]
        version = c.execute("SELECT release FROM runner_versions WHERE runner_id=?", (row["runner_id"],)).fetchone()
        remedy = (
            "update its Tico"
            if version and E.runner_versions.incompatible(version["release"])  # pyright: ignore[reportUnknownMemberType] - untyped runner_versions.incompatible
            else "check that Computer"
        )
        reason = f"Your {name} couldn't start on {label}; {remedy}"
        agent_ops = bool(stuck) and bool(E.bot_stops.cant_start(c, row, stuck, label))  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped bot_stops.cant_start and run_diagnostics.stuck result
        if agent_ops:
            reason = f"Your {name} couldn't start on {label}: {stuck}. {E.RD.AGENT_OPS_HAS_IT}"
        state = "failed"
        c.execute("UPDATE attempts SET state='failed',final_text=? WHERE id=?", (reason, row["id"]))
        job = c.execute(
            "SELECT message_id FROM jobs WHERE id=? AND attempt_id=? AND state='leased'", (row["job_id"], row["id"])
        ).fetchone()
        if job:
            msg = E.H.message(c, job["message_id"], include_deleted=True)
            source = E.reply_source(c, msg) if msg else None
            if source and not source["deleted_at"] and E.H.is_human(source["sender_id"]):
                E.H.say(
                    c,
                    "bot:" + row["bot_id"] if bot else E.H.TICO_ACTOR,
                    source["sender_id"],
                    reason,
                    kind="notice",
                    conversation_id=source["conversation_id"],
                    in_reply_to=source["id"],
                    refs={"turn_id": row["id"]},
                )
    requeued = c.execute(
        "UPDATE jobs SET state=? WHERE attempt_id=? AND state IN ('leased','running','input') RETURNING id",
        (state, row["id"]),
    ).fetchall()
    # A missing sign-in does not count against the job, but its next try waits like any other.
    waits = not excused or event == "attempt.payer_unavailable"
    for job in requeued if state == "queued" and waits else ():
        E.wait_unstarted(c, job["id"], row["bot_id"], row["id"])
    for job in requeued if state == "failed" else ():
        E.bot_stops.clear_claim(c, job["id"], NEVER_STARTED)
    E.H.turn_finish(
        c,
        E.H.TICO_ACTOR,
        row["id"],
        exit_code="failed" if state == "failed" else "interrupted",
        summary=reason if state == "failed" else summary,
    )
    if bot:
        E.settle_status(
            c,
            row["bot_id"],
            "crashed" if state == "failed" and not agent_ops else "idle",
            reason if state == "failed" else "Last run didn't start; it is back in the queue",
            claimed=row["created_at"],
            stop=row["id"],
        )
    detail = {"bot": row["bot_id"], "job_id": row["job_id"], "job_state": state}
    if event == "attempt.returned":
        detail["cause"] = E.UNSTARTED_CATEGORIES[E.HANDED_BACK]
    E.H.event(c, E.H.TICO_ACTOR, event, row["id"], detail)
    E.compute_pool.settle(c, row)
    return state


def return_payer_claim(
    self: "Execution", c: Any, runner_id: Any, aid: Any, *, cancel_stopped: Any = False, why: Any = None
):
    """A claim that cannot be handed out goes back unstarted: its payer's credential is not there, or `why`."""
    from . import execution as E

    row = c.execute(
        "SELECT * FROM attempts WHERE id=? AND runner_id=? AND state='leased'"
        + ("" if cancel_stopped else " AND stop_requested_at IS NULL"),
        (aid, runner_id),
    ).fetchone()
    if not row:
        return False
    if row["stop_requested_at"] and not E.quarantine_stops.stopped_by(c, row):  # pyright: ignore[reportUnknownMemberType] - untyped quarantine_stops.stopped_by
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (E.H.now(), row["id"]))
        self.expire(c, attempt_ids=[row["id"]], forced=True)
        E.compute_pool.settle(c, row)
        return True
    self.hand_back(c, row, SimpleNamespace(undelivered=[], outcome="interrupted"), payer=True, why=why)
    # Nothing ran: the probes its claim took go back. A login's probe job back in the queue would hold the login's other
    # jobs for PROBE_STALE, and a held bot's try would wait out the next gap having tried nothing.
    now = E.H.now()
    c.execute(
        "UPDATE holds SET probe_job_id=NULL,probe_at=NULL,updated_at=? WHERE kind=? AND probe_job_id=? "
        "AND released_at IS NULL",
        (now, E.holds.LOGIN_LIMIT, row["job_id"]),
    )
    c.execute(
        "UPDATE holds SET probe_job_id=NULL,probe_at=?,updated_at=? WHERE kind=? AND probe_job_id=? "
        "AND released_at IS NULL",
        (now, now, E.holds.FAILING, row["job_id"]),
    )
    return True


def hand_back(
    self: "Execution",
    c: Any,
    row: Any,
    body: Any,
    *,
    planned: Any = False,
    payer: Any = False,
    burst_return: Any = False,
    why: Any = None,
):
    """A run its computer gave up on before starting it (it could not set the run up or reach Tico, or a person
    stopped it first) comes back now, not 90 seconds later when its lease lapses: on Oct 22 Agent Ops's runner lost
    Tico for half a minute before a start, its report was refused as not started, and the lapse showed Agent Ops as
    crashed though nothing had run."""
    from . import execution as E

    self.release_undelivered(c, row["id"], body.undelivered)
    now = E.H.now()
    said = why or E.model_subscriptions.PAYER_UNAVAILABLE
    c.execute(
        "UPDATE attempts SET state='expired',finished_at=?,lease_until=?,final_text=?,"
        "result=CASE WHEN ? THEN json_set(coalesce(result,'{}'),'$.planned_hand_back',?) ELSE result END "
        "WHERE id=?",
        (
            now,
            now,
            said if payer else E.HANDED_BACK + ".",
            planned or burst_return,
            int(burst_return),
            row["id"],
        ),
    )
    from . import limits

    if not c.execute(
        "SELECT 1 FROM attempt_events WHERE attempt_id=? AND kind='tool' UNION ALL "
        "SELECT 1 FROM attempts WHERE id=? AND writes>0 LIMIT 1",
        (row["id"], row["id"]),
    ).fetchone():
        # Handed back before it started, having done nothing: the limits it was charged give the run back. One that
        # called a tool or wrote first keeps its charge, as it does when its lease lapses (`expire`).
        limits.release_action(c, row["id"])
    E.task_reads.run_moved(c, row["id"])
    E.gateway_connection.forget(c, row["id"])  # pyright: ignore[reportUnknownMemberType] - untyped gateway_connection.forget
    if payer:
        c.execute("UPDATE attempts SET result=? WHERE id=?", ('{"yielded":true}', row["id"]))
    state = self.settle_unstarted(
        c,
        row,
        said if payer else E.HANDED_BACK,
        event="attempt.refused" if why else "attempt.payer_unavailable" if payer else "attempt.returned",
        excused=payer or burst_return,
    )
    E.finance_run_ended(c, row["job_id"], row["id"])  # pyright: ignore[reportUnknownMemberType] - untyped execution.finance_run_ended
    return {
        "attempt_id": row["id"],
        "outcome": body.outcome,
        "job_state": state,
        "message": None,
        **({"burst_complete": True} if E.compute_pool.borrowed(row) else {}),
    }


def restore(self: "Execution", c: Any, row: Any, reading: bool = False):
    """A running attempt the server let lapse comes back when its runner reports in within
    STALL_MAX, as long as nothing else touched the job: it is still uncertain and on this
    attempt, no review decided it, and no other attempt runs in its lane. The turn on the
    Mac never stopped, so its result is worth more than a review of a phantom interruption. Neither the computer's
    capacity nor the bot's Turns at once is checked: refusing would not stop the turn on the Mac, only discard
    its result, so a turn claimed while this one lapsed briefly runs beside it. With `reading`, the row as it would come
    back, and nothing is written."""
    from . import execution as E
    from .run_diagnostics import CAP_EVENT

    now = E.H.now()
    job = c.execute(
        "SELECT state,message_id FROM jobs WHERE id=? AND attempt_id=?", (row["job_id"], row["id"])
    ).fetchone()
    if (
        not row["finished_at"]
        or row["finished_at"] <= E.H.shift(now, seconds=-E.STALL_MAX)  # pyright: ignore[reportUnknownMemberType] - untyped hubdb.shift
        or not job
        or job["state"] != "uncertain"
        # A Stop recorded after the lease lapsed stands over whatever the turn reports next: nothing brings
        # it back, and `complete` files its result.
        or row["stop_requested_at"]
        # The server ended this run past its limit (run_diagnostics.cap): a renewal does not bring it back.
        or c.execute("SELECT 1 FROM events WHERE target=? AND action=? LIMIT 1", (row["id"], CAP_EVENT)).fetchone()
        or c.execute(
            "SELECT 1 FROM job_recovery WHERE job_id=? AND attempt_id=?", (row["job_id"], row["id"])
        ).fetchone()
        or c.execute(
            "SELECT 1 FROM attempts WHERE bot_id=? AND lane=? AND state IN ('leased','running')",
            (row["bot_id"], row["lane"]),
        ).fetchone()
    ):
        return None
    until = E.H.shift(now, seconds=self.store.settings.lease_seconds)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped hubdb.shift and Store.settings.lease_seconds
    if reading:
        return {**row, "state": "running", "finished_at": None, "lease_until": until}
    c.execute("UPDATE attempts SET state='running',finished_at=NULL,lease_until=? WHERE id=?", (until, row["id"]))
    E.task_reads.run_moved(c, row["id"])
    from . import run_diagnostics

    run_diagnostics.restored(c, row["id"])  # pyright: ignore[reportUnknownMemberType] - untyped run_diagnostics.restored
    c.execute("UPDATE jobs SET state='running' WHERE id=?", (row["job_id"],))
    # Its lapse released the run's Finance hold (expire): hold it again. A refusal at a budget's cutoff is ignored,
    # as capacity is: the turn on the Mac runs on either way.
    E.finance_run_hold(c, row["bot_id"], row["job_id"])  # pyright: ignore[reportUnknownMemberType] - untyped execution.finance_run_hold
    c.execute(
        "UPDATE jobs SET state='input' WHERE attempt_id=? AND state='uncertain' AND id<>?",
        (row["id"], row["job_id"]),
    )
    c.execute("UPDATE attempts SET settled_at=NULL,exit=NULL,summary=NULL WHERE id=?", (row["id"],))
    current = E.H.message(c, job["message_id"])
    E.settle_status(
        c,
        row["bot_id"],
        "running",
        "Responding to queued work",
        claimed=row["created_at"],
        task_id=E.work_task_id(current) or "",  # pyright: ignore[reportUnknownMemberType] - untyped execution.work_task_id
    )
    E.H.event(
        c,
        E.H.TICO_ACTOR,
        "attempt.lease-restored",
        row["id"],
        {"bot": row["bot_id"], "job_id": row["job_id"], "lapsed": row["finished_at"], "lease_until": until},
    )
    return c.execute(
        "SELECT a.*,x.runner_id AS assigned_runner,x.generation AS assigned_generation "
        "FROM attempts a JOIN assignments x ON x.bot=a.bot_id WHERE a.id=?",
        (row["id"],),
    ).fetchone()
