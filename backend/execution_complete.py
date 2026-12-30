# pyright: strict
"""How a run's end is filed: the completion a runner sends when a turn ends (`complete`: the reply and where it goes,
the org rule check's verdict, holds for limits and sign-in refusals, requeues, the job's and the bot's state), the
result a run files before it ends (`file_result`), the usage it reports, and the stamp on a reply it already sent.

These were methods of execution.Execution; the class keeps each as an attribute that is the same function. The code
reads execution's names through `from . import execution as E`, the typed module, at call time (there is no `Any`
accessor), so a test that patches `execution.<name>` or `Execution.<name>` still reaches it, and this module never
imports execution at load.
"""

import functools
import json
from contextlib import nullcontext
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .execution import Execution

# What execution.Execution binds as its methods.
__all__ = [
    "stamp_reply",
    "file_result",
    "no_usage_reason",
    "cache_write_split",
    "run_usage",
    "complete",
    "account_failure",
]


def reply_answers(c: Any, aid: Any, msg: Any) -> list[Any]:
    """The messages a run's reply answers: the one it was started for (`msg`) and what was folded into it."""
    return [msg["id"]] + [
        r[0]
        for r in c.execute(
            "SELECT i.message_id FROM attempt_inputs i JOIN messages m ON m.id=i.message_id "
            "WHERE i.attempt_id=? AND m.conversation_id=? AND m.deleted_at IS NULL ORDER BY m.rowid",
            (aid, msg["conversation_id"]),
        )
    ]


def stamp_reply(self: "Execution", c: Any, reply: Any, row: Any, aid: Any, msg: Any):
    """Mark a reply already written as a run's: counted as its write, with what it answered. `complete` writes its
    reply with this stamp instead, since a change to a written message fires every message trigger a second time."""
    from . import execution as E

    # A reply (to a person, or an answer to a bot's ask) is the run acting, though Tico posts it for
    # the run (backend/run_triggers.py). Only a newly written one: a reply already sent counts once.
    c.execute("UPDATE attempts SET writes=coalesce(writes,0)+1 WHERE id=?", (aid,))
    # Which run wrote this and which messages it took in (the one it was started for and
    # what was folded into it), kept in the reply's refs for the frontends to show.
    handled = reply_answers(c, aid, msg)
    stored = E.H.message(c, reply["id"])  # pyright: ignore[reportUnknownVariableType] - untyped hubdb.message
    refs = {  # pyright: ignore[reportUnknownVariableType] - untyped hubdb.message
        **(stored.get("refs") or {}),
        "run": {"job_id": row["job_id"], "attempt_id": aid},
        "answers": handled,
    }
    c.execute("UPDATE messages SET refs=? WHERE id=?", (E.encode(refs), reply["id"]))  # pyright: ignore[reportUnknownArgumentType] - untyped hubdb.message result
    E.H.held_queue_recheck(c, reply["id"], stored)


def file_result(self: "Execution", c: Any, row: Any, body: Any, held: Any = False):
    """A result whose job this runner no longer speaks for: a review decided it, another
    attempt owns the work now, or the bot moved to another Mac. The run is recorded against
    its own attempt so the text, the tokens and the outcome survive — a reviewer can now read
    what the run actually produced — and the job is left exactly as its owner left it. The
    attempt stays `expired`, which is the true account of its lease and keeps late output
    archivable against it. `held`: the org rule check held its reply (forget_late_reply), and `body`
    carries only the note."""
    from . import execution as E

    result = {**body.model_dump(exclude={"load_snapshot"}), **({"held_reply": True} if held else {})}
    prior = json.loads(row['result'] or '{}')
    # A late report cannot erase the saved-session decision that already requeued this job.
    for key in (
        'planned_hand_back',
        'lease_continue',
        'quota_continue',
        'capacity_continue',
        'source_continue',
        'source_running',
        'source_pending',
    ):
        if key in prior:
            result[key] = prior[key]
    if prior.get('source_continuation') and (prior.get('source_running') or prior.get('source_continue')):
        result['source_continuation'] = prior['source_continuation']
    c.execute("UPDATE attempts SET final_text=?,result=? WHERE id=?", (body.text, E.encode(result), row["id"]))
    from .performance import stamp_attempt  # pyright: ignore[reportUnknownVariableType] - untyped performance.stamp_attempt

    stamp_attempt(c, row["id"], row["runner_id"], "end", body.load_snapshot)
    E.run_triggers.pushed(c, row["id"], row["runner_id"], body.pushes)  # pyright: ignore[reportUnknownMemberType] - untyped run_triggers.pushed
    E.run_triggers.rotation(c, row["id"], body.rotated)  # pyright: ignore[reportUnknownMemberType] - untyped run_triggers.rotation
    E.run_triggers.session(c, row["id"], body.session)  # pyright: ignore[reportUnknownMemberType] - untyped run_triggers.session
    E.run_triggers.notes(c, row["id"], body.notes)  # pyright: ignore[reportUnknownMemberType] - untyped run_triggers.notes
    E.H.turn_finish(
        c,
        E.H.TICO_ACTOR,
        row["id"],
        exit_code=body.outcome,
        summary=body.text[:2000],
        usage=self.run_usage(c, row, body),
        usage_reason=self.no_usage_reason(body),
    )
    E.finance_run_ended(c, row["job_id"], row["id"])  # pyright: ignore[reportUnknownMemberType] - untyped execution.finance_run_ended
    # Filed for good: what the claim handed a Gateway run, kept past its lapse for this result, goes now.
    E.gateway_connection.forget(c, row["id"])  # pyright: ignore[reportUnknownMemberType] - untyped gateway_connection.forget
    E.H.event(
        c,
        E.H.TICO_ACTOR,
        "attempt.late-result",
        row["id"],
        {"bot": row["bot_id"], "job_id": row["job_id"], "outcome": body.outcome},
    )
    E.compute_pool.settle(c, row)
    return {
        "attempt_id": row["id"],
        "outcome": body.outcome,
        "message": None,
        "filed": True,
        **({"burst_complete": True} if E.compute_pool.borrowed(row) else {}),
    }


def no_usage_reason(body: Any):
    """Why a result with no token counts records 0 (hubdb.USAGE_REASONS). The runner's one-number `tokens_in`
    is not used for the run's usage: it is the session's size (bot_sessions), a resumed thread's whole total."""
    return "usage_limited" if body.limited else "usage_unreported"


def cache_write_split(item: Any):
    """(5-minute, 1-hour) cache-write tokens of one usage part, for pricing (providers.CACHE_WRITE). A runner that
    reads the harness's split sends `cache_write_1h_tokens`. Without it (an older runner, or a harness that does
    not report one) the run's sign-in decides: Claude Code on a Claude plan writes 1-hour entries, so a `claude`
    runtime billed `subscription` counts every write as 1-hour; anything else (an API key, another harness, a
    runtime the runner did not name) as 5-minute."""
    writes = item.cache_write_tokens or 0
    hour = item.cache_write_1h_tokens
    if hour is None:
        hour = writes if item.runtime == "claude" and item.billing == "subscription" else 0
    hour = min(hour, writes)
    return writes - hour, hour


def run_usage(self: "Execution", c: Any, row: Any, body: Any):
    """The turn's usage columns from the tokens its runner counted, or None when it counted none.
    The model is the runner's choice for each primary/fallback portion. Unknown values stay
    unknown; the cost is the list-price estimate, empty for a model with no price, and `est_cost_low` says
    it may be low: a model whose long prompts cost more, without every request's counts (providers.estimate)."""
    from . import execution as E

    used = body.usage
    if not used:
        return None

    def part(item: Any) -> dict[str, Any]:
        model, runtime = item.model, item.runtime
        catalog = E.providers.MODEL_BY_ID.get(model) or {}  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped providers.MODEL_BY_ID.get
        provider = catalog.get("provider") or E.providers.runtime_provider(runtime or catalog.get("runtime"))  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped providers.runtime_provider and providers.MODEL_BY_ID.get result
        # Cache writes are input (the requests count them so too), plus Anthropic's write premium on a Claude
        # model, by how long each entry lives (cache_write_split).
        writes = item.cache_write_tokens or 0
        cost, low = E.providers.estimate(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped providers.estimate
            model,
            item.input_tokens + writes,
            item.cached_tokens,
            item.output_tokens,
            item.requests,
            cache_writes=self.cache_write_split(item),
        )
        return {
            "input_tokens": item.input_tokens,
            "cached_tokens": item.cached_tokens,
            "cache_write_tokens": item.cache_write_tokens,
            "output_tokens": item.output_tokens,
            "model": model or None,
            "provider": provider or None,
            "est_cost_usd": cost,
            "est_cost_low": int(low),
            "billing": item.billing,
            "runtime": runtime or None,
            "harness": item.harness or None,
            "effort": item.effort or None,
            "profile": item.profile_used or None,
            **(gateway(model) if E.gateway_connection.is_tico(model) else {}),  # pyright: ignore[reportUnknownMemberType] - untyped gateway_connection.is_tico
        }

    def gateway(model: Any) -> dict[str, Any]:
        # Ledger-ready: which gateway key and install a Gateway segment was spent under; never the key itself. The
        # key is the one its runner was handed (gateway_connection.run_credentials_for), not the one saved now.
        from .census import install_id_in  # pyright: ignore[reportUnknownVariableType] - untyped census.install_id_in

        return {"gateway_key_id": row["gateway_key_id"] or None, "install_id": install_id_in(c)}

    items = [
        item
        for item in (used.segments or [used])
        if item.input_tokens or item.cached_tokens or item.cache_write_tokens or item.output_tokens
    ]
    segments = [part(item) for item in items]
    if not segments:
        return None
    result = dict(segments[-1])
    for key in ("input_tokens", "cached_tokens", "output_tokens"):
        result[key] = sum(p[key] for p in segments)
    # Unknown (None) only when no segment's runner reported cache writes.
    writes = [p["cache_write_tokens"] for p in segments if p["cache_write_tokens"] is not None]
    result["cache_write_tokens"] = sum(writes) if writes else None
    # Legacy readers of a run's totals see API spend only for a mixed-billing run. Usage and limits
    # consume the immutable segments and keep the subscription equivalent separate.
    billed = [p for p in segments if p["billing"] != "subscription"] or segments
    result["est_cost_usd"] = (
        sum(p["est_cost_usd"] for p in billed) if all(p["est_cost_usd"] is not None for p in billed) else None
    )
    result["billing"] = "subscription" if all(p["billing"] == "subscription" for p in segments) else "api"
    for key in ("model", "provider", "runtime", "harness", "effort", "profile"):
        if len({p[key] for p in segments}) > 1:
            result[key] = None
    result["segments"] = segments
    # The session's context size: the newest of the bot's own requests' prompt, when the last portion's runner
    # marked them (a subagent's request is not the session's). Unknown otherwise.
    own = [r for r in items[-1].requests or () if len(r) > 3 and r[3] == 1]
    result["prompt_tokens"] = own[-1][0] + own[-1][1] if own else None
    return result


def settle_inputs(c: Any, aid: Any, turn_task: Any, actor: str, since: Any, ending: str) -> None:
    """End the job of each message a run took in, as its turn ends. One about another task that is still open, which
    `actor` neither noted nor finished since the turn began, goes back to the queue for a run of its own; any other
    ends as the turn did (`ending`). All of it is read before the first write: a write ends the snapshot the reads
    share, and each message would then be read on its own while the write lock is held."""
    from . import execution as E

    taken = [r[0] for r in c.execute("SELECT message_id FROM attempt_inputs WHERE attempt_id=?", (aid,))]
    if not taken:
        return
    E.H.prime_messages(c, taken)
    messages = [m for mid in taken if (m := E.H.message(c, mid, include_deleted=True))]
    E.H.prime_conversations(c, [m["conversation_id"] for m in messages if not m["deleted_at"]])
    about: dict[str, Any] = {
        m["id"]: E.work_task_id(m, E.H.conversation(c, m["conversation_id"]))  # pyright: ignore[reportUnknownMemberType] - untyped execution.work_task_id
        for m in messages
        if not m["deleted_at"]
    }
    others = {task for task in about.values() if task and task != turn_task}
    E.H.prime_tasks(c, others, with_tags=False)
    still_open = [
        tid for tid in sorted(others) if (E.H.task_untagged(c, tid) or {}).get("status") in E.H.ACTIVE_STATUSES
    ]
    deferred = set(still_open)
    if still_open:
        dealt_with = c.execute(
            "SELECT t.value FROM json_each(?) t WHERE EXISTS(SELECT 1 FROM history_events WHERE subject_type='task' "
            "AND subject_id=t.value AND actor_id=? AND created_at>=? AND (kind='note' OR (kind='move' AND new IN "
            "(SELECT id FROM stages WHERE kind IN ('done','closed')))))",
            (json.dumps(still_open), actor, since),
        )
        deferred -= {r[0] for r in dealt_with}
    ended: list[tuple[str, bool, str, Any]] = []
    for mid in (m["id"] for m in messages):
        if mid not in about:
            # Taken back mid-turn: nothing is left to answer, defer or hold for review, so its job ends with
            # the turn. A deleted comment's queued job is canceled the same way (H.task_comment_delete).
            ended.append(("completed" if ending == "completed" else "canceled", False, mid, aid))
        elif about[mid] in deferred:
            ended.append(("queued", True, mid, aid))
        else:
            ended.append((ending, False, mid, aid))
    c.executemany(
        "UPDATE jobs SET state=?,attempt_id=CASE WHEN ? THEN NULL ELSE attempt_id END "
        "WHERE message_id=? AND attempt_id=?",
        ended,
    )


def tell_start_failure(c: Any, source: Any, conv: Any, actor: str, reason: str, next_step: str, state: str) -> None:
    """Tell the person who sent the message. A queued retry can fail again without adding another notice."""
    from . import execution as E

    if (
        not conv
        or conv.get("archived_at")
        or not source
        or source["deleted_at"]
        or not E.H.is_human(source["sender_id"])
    ):
        return
    if c.execute(
        "SELECT 1 FROM messages WHERE in_reply_to=? AND kind='notice' AND sender_id=? "
        "AND json_extract(refs,'$.start_failure.bot')=? AND json_extract(refs,'$.start_failure.state')=? LIMIT 1",
        (source["id"], E.H.TICO_ACTOR, actor, state),
    ).fetchone():
        return
    E.H._write_message(  # pyright: ignore[reportPrivateUsage] - system notices use the same thread write as replies
        c,
        E.H.TICO_ACTOR,
        source["sender_id"],
        f"{E.H.actor_name(c, actor)} couldn't answer your message. {reason} {next_step}",
        conv,
        "notice",
        {"start_failure": {"bot": actor, "state": state}},
        source["id"],
        None,
    )


def check_again() -> Exception:
    """The refusal of a completion its rule check no longer covers. Only a run that was checked loads the module."""
    from . import org_rule_check

    return org_rule_check.check_again()


def complete(self: "Execution", c: Any, who: Any, aid: Any, body: Any, rule_check: Any = None, clock: Any = None):  # pyright: ignore[reportUnknownParameterType] - returns dicts that hold a bare {}, no declared type
    """`rule_check`: the org rule check of the reply (backend/org_rule_check.py), made before this write, or its
    `UNADDRESSED` when it found the reply to be for nobody. `clock`: the server's part of the run's timings
    (performance.ServerClock), written with the result."""
    from . import execution as E

    row = self.attempt(c, who, aid, final=True, voice_control=True)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped Execution.attempt
    burst = E.compute_pool.borrowed(row)
    checkout = body.burst_checkout if burst else None
    burst_readiness = (E.H._json(row["wake"], {}) or {}).get("burst_readiness") if burst else None  # pyright: ignore[reportPrivateUsage, reportUnknownArgumentType, reportUnknownMemberType, reportUnknownVariableType] - private, untyped hubdb._json, called as before the move
    stored_source = (  # pyright: ignore[reportUnknownVariableType] - untyped hubdb._json result
        (E.H._json(row["result"], {}) or {}).get("source_continuation")  # pyright: ignore[reportPrivateUsage, reportUnknownArgumentType, reportUnknownMemberType] - private, untyped hubdb._json, called as before the move
        if burst and (checkout or body.outcome != "completed")
        else None
    )
    if checkout:
        body = body.model_copy(update={"outcome": "interrupted"})
    from . import counsel

    unaddressed = rule_check is not None and not rule_check  # org_rule_check.UNADDRESSED: no verdict is empty
    voice_closed = row["stop_requested_at"] and E.CH.calls().closed_attempt(c, aid)  # pyright: ignore[reportUnknownVariableType] - untyped attempt row from Execution.attempt
    if voice_closed:
        from .models import Completion

        if row["state"] in ("interrupted", "failed", "completed") or (
            row["state"] == "expired" and json.loads(row["result"] or "{}").get("outcome") == "interrupted"  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
        ):
            E.finance_run_ended(c, row["job_id"], aid)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped execution.finance_run_ended
            return E.CH.CLOSED_COMPLETION.copy()
        used = body.usage
        usage = (
            used.model_copy(
                update={
                    "segments": [],
                    "model": row["handed_model"] or "",
                    "runtime": row["handed_runtime"] or "",
                    "billing": "subscription",
                    "requests": used.segments[0].requests if len(used.segments) == 1 else used.requests,
                    "profile_used": None,
                    "harness": "",
                    "effort": "",
                }
            )
            if used
            else None
        )
        body = Completion(outcome="interrupted", last_seq=row["last_seq"], usage=usage)  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
    if row["bot_id"] == E.H.RULES_OWNER and counsel.revoked_page_run(c, aid):  # pyright: ignore[reportUnknownMemberType] - untyped counsel.revoked_page_run
        body = body.model_copy(update={"text": counsel.REMOVED_PAGE})
    if body.limited and body.outcome != "completed" and E.outage_only(c, aid):
        # A Cloudflare 5xx page is the service down, not a limit, whatever an older runner matched in its
        # boilerplate ("overloaded"): the turn takes the outage's way (the Gateway's backoff, or a quiet failure's
        # retries), never a usage limit's hold, and its usage is not "usage_limited".
        body = body.model_copy(update={"limited": False})
    # A turn a quarantine stopped ends stopped whatever it reports: a quarantined bot can post no answer, so one
    # finished in the seconds before its runner heard stays on the run. Its job goes back in the queue with the
    # rest of the turn's work, to run when the quarantine lifts, unless `quarantine_stops.requeues` holds it for review
    # (a used OK, a fallback's unknown work or a named outside action); the kept answer
    # shows what the run already finished (Dev 573).
    benched = None if voice_closed else E.quarantine_stops.stopped_by(c, row)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType, reportUnknownVariableType] - untyped quarantine_stops.stopped_by
    # A turn that finished before its runner heard a restart's Stop (its computer's subscription changed) stays a
    # finished turn: nothing to run again.
    if benched and body.outcome == "completed" and not E.quarantine_stops.restarted(c, row):  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped quarantine_stops.restarted
        body = body.model_copy(update={"outcome": "interrupted"})
    # `attempt` has already given `restore` its chance. What is left is a finished turn whose
    # lease lapsed under it: settle the job with it when the job is still waiting, and file it
    # against the attempt when it is not. Refusing it was how a run that opened three pull
    # requests came back as a phantom interruption.
    late = row["state"] == "expired"  # pyright: ignore[reportUnknownVariableType] - untyped attempt row from Execution.attempt
    planned = not row["started_at"] and body.yielded and bool(E.reported_planned_drain(c, aid))
    if (
        burst
        and row["state"] in ("leased", "expired")
        and not row["started_at"]
        and not row["writes"]
        and not row["stop_requested_at"]
        and (checkout == "mismatch" or planned)
        and burst_readiness
    ):
        if row["last_seq"] != body.last_seq:
            raise E.Problem("event_gap", "Upload all events before completing the attempt", 409)
        if checkout == "mismatch" and self.current_owner(c, who, row):  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped Execution.current_owner and attempt row
            E.compute_pool.record_mismatch(c, row, burst_readiness)  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
        if late:
            # Expiry already requeued the job. A late report must not overwrite a newer attempt's state.
            c.execute(
                "UPDATE attempts SET result=json_set(coalesce(result,'{}'),'$.planned_hand_back',1) WHERE id=?",
                (aid,),
            )
            E.compute_pool.settle(c, row)
            E.finance_run_ended(c, row["job_id"], aid)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped execution.finance_run_ended
            E.gateway_connection.forget(c, aid)  # pyright: ignore[reportUnknownMemberType] - untyped gateway_connection.forget
            return {"attempt_id": aid, "outcome": "interrupted", "message": None, "burst_complete": True}
        return self.hand_back(c, row, body, burst_return=True)
    if planned and (row["stop_requested_at"] or not E.planned_yield_available(c, row)):
        body = body.model_copy(update={"yielded": False})
    # A provider sign-in refusal, or a Tico model on a runner that can't run one (clients/gateway.py NOT_ISOLATED),
    # can fail while leased. Settle it now so the person sees what happened.
    # Likewise a turn sent away from a held login (`primary_held`) that found no fallback ready after all: nothing
    # ran, and it goes back to wait out the hold (backend/login_holds.py after_turn).
    # And a turn stopped while it waited before it started, failed or interrupted: either settles the Stop.
    # A task done or closed meanwhile (`skipped`) also ends its waiting turn.
    skipped = body.outcome == "interrupted" and not row["stop_requested_at"] and E.held_before_start(c, row)
    # Read once, and only by a turn that did not complete: nothing below changes a failed turn's error events.
    limit_errors = functools.cache(lambda: E.limit_errors(c, aid))
    unstarted = (  # pyright: ignore[reportUnknownVariableType] - untyped attempt row from Execution.attempt
        row["state"] == "leased"
        and checkout
        or row["state"] == "leased"
        and body.outcome == "failed"
        and (
            body.auth_rejected is not None
            or E.login_holds.shared_failure(body.failure)
            or any(E.gateway.run_code(error) == E.gateway.NOT_ISOLATED for error in limit_errors())  # pyright: ignore[reportUnknownMemberType] - untyped clients.gateway.run_code
            or body.primary_held
            and body.limited
            and not body.fallback
        )
        or row["state"] == "leased"
        and body.outcome in ("failed", "interrupted")
        and bool(row["stop_requested_at"])  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
        or row["state"] == "leased"
        and skipped
        or row["state"] == "leased"
        and body.outcome == "interrupted"
        and body.yielded
    )
    # The runner reports a pre-start bailout as interrupted. A failed completion still requires
    # a start or one of the explicit exceptions above; it is not an unused lease being returned.
    # A planned yield within the job's budget settles below without counting as a failed start.
    returned = (  # pyright: ignore[reportUnknownVariableType] - untyped attempt row from Execution.attempt
        row["state"] == "leased"
        and not unstarted
        and body.outcome == "interrupted"
        and not row["stop_requested_at"]
        and not skipped
    )
    if not late and row["state"] != "running" and not unstarted and not returned:
        raise E.Problem("not_started", "Acknowledge start before completing work", 409)
    if row["last_seq"] != body.last_seq:
        raise E.Problem("event_gap", "Upload all events before completing the attempt", 409)
    if returned:
        return self.hand_back(c, row, body, planned=planned)
    if (
        late
        and not self.settleable(c, who, row)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped Execution.settleable and attempt row
        and not self.settles_late(c, who, row, body.model_copy(update={"outcome": "completed"}) if checkout else body)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped Execution.settles_late and attempt row
    ):
        if unaddressed:
            raise check_again()  # the lease lapsed since the check, and a late reply is filed only once checked
        held_late = self.forget_late_reply(c, row, rule_check)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped Execution.forget_late_reply and attempt row
        if held_late:
            body = body.model_copy(update={"text": held_late})
        filed = self.file_result(c, row, body, held=bool(held_late))
        # Inputs the runtime never received go back in the queue, as they do for a turn that settles.
        self.release_filed(c, aid, body.undelivered)
        if row["stop_requested_at"] and not benched and self.holds(c, who, row):  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped attempt row from Execution.attempt
            # The Stop stands over the answer, and over a second run of the request too: the job ends as a
            # stopped one would, rather than waiting uncertain for `auto_reconcile` to resume it.
            c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (row["job_id"],))
            msg = E.H.message(c, row["job_message_id"], include_deleted=True)
            self.stopped(c, row, msg["conversation_id"])  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped Execution.stopped, attempt row and hubdb.message result
        return E.CH.CLOSED_COMPLETION.copy() if voice_closed else filed
    if late:
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            "attempt.late-settled",
            aid,
            {"bot": row["bot_id"], "job_id": row["job_id"], "outcome": body.outcome},
        )
    self.release_undelivered(c, aid, body.undelivered)
    # A message its author took back during the turn (H.task_comment_delete) still started it: read its row.
    msg = E.H.message(c, row["job_message_id"], include_deleted=True)
    conv = E.H.conversation(c, msg["conversation_id"])
    actor = "bot:" + row["bot_id"]  # pyright: ignore[reportUnknownVariableType] - untyped attempt row from Execution.attempt
    # A turn on a check subtask ran on the check's model, not the bot's (backend/check_models.py).
    # Decided by what the claim handed out: a check handed to another bot mid-turn still ran on the check's model.
    check_task, check = E.check_models.handed_out(c, aid)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped check_models.handed_out
    reply, held, privacy_refused = None, False, False
    # Nothing is posted under a comment taken back mid-turn: the reply would stand where it was and could
    # restate it. The turn's own result is still recorded below.
    # A turn a carrier started answers the message it carries (reply_source): its sender, in its thread.
    source = E.reply_source(c, msg)  # pyright: ignore[reportUnknownMemberType] - untyped execution.reply_source
    carried = source is not None and source["id"] != msg["id"]
    assistant_follow_up = (
        source is not None
        and source["deleted_at"] is None
        and source["sender_id"] == E.H.TICO_ACTOR
        and (conv or {}).get("scope") == "personal"
        and (conv or {}).get("room_key") == "assistant"
        and (E.H._json(source.get("refs"), {}) or {}).get("wake") == "assistant_follow_up"
    )
    follow_up_source = source if assistant_follow_up else None
    # A turn's reply goes past the request guard: a certain-tier key in it that no grant scrubbed (scrub_attempt
    # takes out only values granted in the attempt) is kept as a mark, in the post and on the run alike, with one
    # audit row; the rest of the reply stays as written (backend/task_text_keys.py).
    if body.text and E.task_text_keys.any_in(body.text):  # pyright: ignore[reportUnknownArgumentType] - untyped completion body
        work = E.work_task_id(source, conv) if source is not None else None  # pyright: ignore[reportUnknownMemberType] - untyped execution.work_task_id
        on = (E.H.task_untagged(c, work) or {}).get("id") if work else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped hubdb.task and execution.work_task_id results
        on = on or (E.task_text_keys.task_of_thread(c, conv["id"]) if conv else None)  # pyright: ignore[reportUnknownVariableType] - on holds the untyped hubdb.task result
        kept = E.task_text_keys.mask_on_task(c, on, actor, body.text)  # pyright: ignore[reportUnknownArgumentType] - on and actor come from untyped hubdb.task and the attempt row
        if kept != body.text:
            body = body.model_copy(update={"text": kept})
    # Keep-warm turns are gone. One still out on a computer at the upgrade answers its hidden notice ("ok"): nothing
    # is posted for it, and its text stays on the run.
    kept_warm = row["purpose"] == "keep warm"  # pyright: ignore[reportUnknownVariableType] - untyped attempt row from Execution.attempt
    # An explicit post by this attempt counts even when it did not notify anyone. The final text stays on the run.
    posted = bool(
        conv
        and (assistant_follow_up or (body.text and body.outcome == "completed" and not kept_warm))
        and E.turn_wrote(c, aid, conv["id"], actor)
    )
    if (
        body.text
        and not kept_warm
        and body.outcome == "completed"
        and msg["deleted_at"] is None
        and source is not None
        and source["deleted_at"] is None
    ):
        text, notices = E.split_runner_notices(body.text)
        task = E.H.task_untagged(c, E.work_task_id(source, conv)) if E.work_task_id(source, conv) else None  # pyright: ignore[reportUnknownMemberType] - untyped execution.work_task_id
        posting = not posted
        if source["kind"] in ("say", "ask", "steer") or task or assistant_follow_up:
            target = source["sender_id"]
            # A bot is answered only when it asked (a message flagged needs_action; an ask before step 6c), except
            # where the thread's wake rule chose to start this run for its message (a carrier): the loop guard,
            # not this rule, bounds bots answering bots there. The reply itself asks nothing back. A bot's
            # needs-action comment on a task only wakes the owner: the work on the task answers it, and posting
            # the run's text back would wake the commenter (bot_to_bot WAKES) on every nudge, a scheduled-only
            # lead included (Dev 606). Bots ask bots in a DM.
            source_refs = E.H._json(source.get("refs"), {})  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType] - private, untyped hubdb._json, called as before the move
            source_refs = source_refs if isinstance(source_refs, dict) else {}  # pyright: ignore[reportUnknownVariableType] - untyped hubdb._json result
            replyable = (
                not str(target).startswith("bot:")
                or source["kind"] == "ask"
                or carried
                or (bool(source_refs.get("needs_action")) and not source_refs.get("comment"))  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped hubdb._json result
            )
            own_check = False
            if target == E.H.TICO_ACTOR and task:
                target = E.reply_target(source, conv, task)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped execution.reply_target
                # A check the bot filed for itself (check_models) answers into its own room: its requester is the
                # bot, so the reply had nobody to go to and was dropped, yet it is the review the parent's turn
                # reads (Nov 18: a codex check finished its task and its findings were only on the run).
                own_check = bool(check and check_task == task["id"] and target == actor)  # pyright: ignore[reportUnknownArgumentType] - untyped check_models.handed_out and hubdb.task results
                # A task in the bot's chat room always delivers, and so does one filed from a chat into
                # its own room (H.task_from_chat). Other task threads take their owner's reply on an open or done
                # task, or a late reply if the task was closed during the turn.
                if conv.get("kind") == "chat" or (
                    conv.get("task_id") == task["id"] and E.H.task_from_chat(c, task["id"])
                ):
                    replyable = target not in (E.H.TICO_ACTOR, actor) or own_check
                else:
                    replyable = actor == task["owner_id"] and (  # pyright: ignore[reportUnknownVariableType] - untyped hubdb.task result and attempt row
                        task["status"] in ("open", "done") or (late and task["status"] == "closed")
                    )
                # Woken by Tico on a task finished before it started, a turn that wrote nothing has no news: the
                # person would only read "nothing changed" again. Its text stays on the run (Dev 359).
                if posting and replyable and E.quiet_recheck(c, aid, body, task, msg):
                    replyable = False
                    E.H.event(
                        c,
                        E.H.TICO_ACTOR,
                        "reply.withheld",
                        aid,
                        {"bot": row["bot_id"], "task": task["id"], "to": target, "reason": "no_change"},
                    )
                # Woken by Tico on a task still asking a person, a turn that changed nothing and names only them has no
                # news either: "@ana hasn't answered yet" in her Inbox again. Its text stays on the run.
                elif posting and replyable and E.waiting_recheck(c, aid, body, task, msg, text, conv, actor):
                    replyable = False
                    E.H.event(
                        c,
                        E.H.TICO_ACTOR,
                        "reply.withheld",
                        aid,
                        {"bot": row["bot_id"], "task": task["id"], "to": target, "reason": "still_waiting"},
                    )
                # Woken by Tico's notice alone, a turn whose text is for nobody (told_only) keeps it on the run.
                elif posting and replyable and E.told_only(c, aid, msg, text, task, conv, actor):
                    replyable = False
                    E.H.event(
                        c,
                        E.H.TICO_ACTOR,
                        "reply.withheld",
                        aid,
                        {"bot": row["bot_id"], "task": task["id"], "to": target, "reason": "notice_only"},
                    )
            elif assistant_follow_up:
                target = (conv or {}).get("owner_id") or target
            # A turn a Stop reached after its task was closed (end_task_work) files its answer on the run
            # instead: the closed room takes no more posts from work that was stopped.
            if task and task["status"] == "closed" and row["stop_requested_at"]:
                replyable = False
            # A reply the turn already sent is not posted again, but the person waiting still hears of a hold.
            reaches = replyable  # pyright: ignore[reportUnknownVariableType] - replyable reads untyped task and attempt rows
            replyable = replyable and posting  # pyright: ignore[reportUnknownVariableType] - replyable reads untyped task and attempt rows
            if target not in (E.H.TICO_ACTOR, actor) or own_check:
                warning_only = []
                if reaches and posted:
                    # If the runner returned only notices, the splitter leaves the first one in the reply.
                    warning_only = ([text.strip()] if E.RUNNER_NOTICE.fullmatch(text.strip()) else []) + notices
                refs = {
                    "turn_id": aid,
                    **({"task": task["id"]} if task else {}),
                    **({"warnings": notices} if notices and msg["kind"] != "ask" else {}),
                }
                refused = False
                try:
                    if (replyable or warning_only) and E.privacy.make_page_actor(c, actor, msg) != target:  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped task_privacy.make_page_actor
                        E.privacy.require_destination(  # pyright: ignore[reportUnknownMemberType] - untyped task_privacy.require_destination
                            c,
                            E.Identity(actor, "bot", attempt_id=aid),  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
                            target,
                            conv["id"],
                            refs,
                            source,
                        )
                except E.Problem as refusal:
                    if refusal.code != "privacy":
                        raise
                    refused = True
                    privacy_refused = True
                    # The run is done; only its reply may not go here. The result stays on the
                    # run, which only the private task's own parties can read, and the person
                    # who expected the reply is told, with nothing from the task named.
                    if E.H.is_human(target):
                        E.H._write_message(  # pyright: ignore[reportPrivateUsage] - hubdb's private _write_message, called as before the move
                            c,
                            E.H.TICO_ACTOR,
                            target,
                            f"{(E.H.bot(c, row['bot_id']) or {}).get('slug', row['bot_id'])} finished, but its reply drew on "  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped attempt row from Execution.attempt
                            "a private task you can't read, so it was not posted here.",
                            conv,
                            "notice",
                            {"withheld": {"bot": row["bot_id"]}},
                            None,
                            None,
                        )
                # The org rule check's verdict (backend/org_rule_check.py), whether the reply is posted now or
                # waits on the run until Done: held, the run keeps only the note, never the reply.
                rule_gate = None
                if unaddressed and not refused:
                    raise check_again()  # someone is to be answered now: the check found nobody
                if rule_check and not refused:
                    from . import org_rule_check

                    checked = (
                        rule_check
                        if target in rule_check["recipients"]
                        else {**rule_check, "outcome": "unchecked", "error": "target_changed"}
                    )
                    rule_gate = org_rule_check.apply(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped org_rule_check.apply
                        c, checked, text, {"attempt": aid, "message": msg["id"], "text": body.text}, tell=True
                    )
                    if rule_gate and rule_gate.get("held"):  # pyright: ignore[reportUnknownMemberType] - untyped org_rule_check.apply result
                        held = True
                        note = org_rule_check.held_note(c, actor, rule_gate["rule"])  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped org_rule_check.held_note
                        if E.H.is_human(target) and reaches:
                            E.H._write_message(  # pyright: ignore[reportPrivateUsage] - hubdb's private _write_message, called as before the move
                                c,
                                E.H.TICO_ACTOR,
                                target,
                                note,
                                conv,
                                "notice",
                                {
                                    "org_rule": {"hold": rule_gate["hold_id"], "bot": row["bot_id"]},
                                    **({"task": task["id"]} if task else {}),
                                },
                                None,
                                None,
                            )
                        body = body.model_copy(update={"text": note})
                        self.forget_held_reply(c, row, aid, conv["id"], note)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped attempt row and org_rule_check.held_note result
                        replyable = False
                    elif rule_gate and rule_gate.get("warn"):  # pyright: ignore[reportUnknownMemberType] - untyped org_rule_check.apply result
                        text = org_rule_check.warned_text(rule_gate, text)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType, reportUnknownVariableType] - untyped org_rule_check.warned_text
                        body = body.model_copy(update={"text": org_rule_check.warned_text(rule_gate, body.text)})  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped org_rule_check.warned_text
                if warning_only and not refused and not held:
                    E.H._write_message(  # pyright: ignore[reportPrivateUsage] - same authorized destination as the reply
                        c,
                        E.H.TICO_ACTOR,
                        None if own_check else target,
                        "\n\n".join(warning_only),
                        conv,
                        "notice",
                        {"quiet": True, "turn_id": aid, **({"task": task["id"]} if task else {})},
                        source["id"],
                        None,
                    )
                if replyable and not refused:

                    def post_reply():  # pyright: ignore[reportUnknownParameterType] - returns the untyped Execution._say_reply result
                        # Which run wrote this and which messages it took in, for the frontends to show. In the insert:
                        # a later change to the message would index it, announce it and drop its room's read index again.
                        stamped = {
                            **refs,
                            "run": {"job_id": row["job_id"], "attempt_id": aid},
                            "answers": reply_answers(c, aid, source),
                        }
                        # A reply during quarantine needs the same attempt identity as its tool calls.
                        hold = E.H.typed_by_person(msg) and (
                            E.H.quarantine_hold(c, row["bot_id"])
                            or E.task_quarantine.for_task(c, row["bot_id"], task["id"] if task else conv.get("task_id"))
                        )
                        with E.H.RUN.set(aid) if hold else nullcontext(), E.H.session_of(actor, actor):
                            sent = self._say_reply(  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType, reportUnknownVariableType] - private, untyped Execution._say_reply, called as before the move
                                c,
                                actor,  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
                                target,
                                text,
                                conv,
                                source,
                                stamped,
                                body.parent_message_id,
                                aid,
                                carried,
                            )
                        if sent:
                            # A reply takes its source's meetings into its references after the held queue admits it.
                            E.H.held_queue_recheck(c, sent["id"], sent)
                            if rule_gate and rule_gate.get("breaks"):  # pyright: ignore[reportUnknownMemberType] - untyped org_rule_check.apply result
                                from . import rule_breaks

                                # A Warn rule's break is asked on the reply it was about, on its task or chat.
                                rule_breaks.link(
                                    c,
                                    rule_gate,  # pyright: ignore[reportUnknownArgumentType] - untyped org_rule_check.apply result
                                    message=str(sent.get("id") or ""),  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped Execution._say_reply result
                                    task=task["id"] if task else "",
                                )
                        return sent  # pyright: ignore[reportUnknownVariableType] - untyped Execution._say_reply result

                    # A paused or quarantined bot's full held queue withholds only this answer: the run is
                    # still done, its text kept on the attempt, so the runner's completion is not refused.
                    reply, full = E.H.unless_queue_full(c, post_reply)
                    if full:
                        E.H.event(
                            c,
                            E.H.TICO_ACTOR,
                            "reply.withheld",
                            aid,
                            {
                                "bot": row["bot_id"],
                                "to": target,
                                "reason": "queue_full",
                                **({"task": task["id"]} if task else {}),
                            },
                        )
                if rule_gate and rule_gate.get("breaks"):  # pyright: ignore[reportUnknownMemberType] - untyped org_rule_check.apply result
                    from . import rule_breaks

                    # A reply not posted (already sent, refused, a full queue) keeps no break: its first line
                    # would outlive the only message whose readers may read it.
                    rule_breaks.unposted(c, rule_gate)  # pyright: ignore[reportUnknownArgumentType] - untyped org_rule_check.apply result
    if check and body.outcome == "completed" and not held and not kept_warm:
        E.check_unanswered(c, aid, actor, check_task, check, body, reply)
    # Quota is a terminal provider pause even when it happens halfway through fallback work. Reuse the
    # restart safety judgement: local work may continue, while used OKs and outside actions stay held.
    failure = None
    source_pause = False
    worked = False  # set only when source_pause is; read only under it
    quota_acted = False
    notice_only = False
    credit_refused_before_work = False
    if body.outcome in ('failed', 'interrupted') and not row['stop_requested_at']:
        failure = E.run_failures.classify(c, aid, body)  # pyright: ignore[reportUnknownMemberType] - untyped run_failures.classify
        errors = limit_errors()
        notice_only = E.only_a_notice(c, aid, row, body)
        if notice_only and body.continues and errors and all(E.login_holds.capacity(e) for e in errors):  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.capacity
            # The runner took the busy notice for work and kept the thread; the turn never ran, so it just waits.
            body = body.model_copy(update={'limited': True, 'continues': False})
        if (
            body.limited and not (errors and all(E.login_holds.capacity(e) for e in errors))  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.capacity
        ):
            job = c.execute('SELECT * FROM jobs WHERE id=?', (row['job_id'],)).fetchone()
            facts = E.retry_facts(c, job, row['started_at'], E.H.now())
            quota_acted = bool(facts['consumed'] or E.outside_actions(c, job, row['started_at'], E.H.now()))
            credit_refused_before_work = bool(
                notice_only and not quota_acted and E.run_failures.credit_refusal(body, errors)  # pyright: ignore[reportUnknownMemberType] - untyped run_failures.credit_refusal
            )
            source_pause = not quota_acted and not any(E.gateway.run_code(e) for e in errors)  # pyright: ignore[reportUnknownMemberType] - untyped clients.gateway.run_code
            if source_pause:
                worked = (
                    not notice_only
                    and c.execute(
                        "SELECT 1 FROM attempt_events WHERE attempt_id=? AND kind IN ('tool','message','delta') LIMIT 1",
                        (aid,),
                    ).fetchone()
                )
                body = body.model_copy(update={'outcome': 'interrupted' if worked else body.outcome, 'retryable': True})
    # A turn on a full Claude login refused its sign-in because the login rotated under it (another computer's
    # refresh revoked its access token before its file was rewritten): no failure and no Reconnect. It goes back in
    # the queue and its next turn continues its session on the new token (backend/claude_login.py `gap`).
    token_gap = (
        body.outcome == "failed"
        and body.auth_rejected is not None
        and not row["stop_requested_at"]
        and E.claude_login.gap(c, aid, body.auth_rejected.runtime)
    )
    if token_gap:
        body = body.model_copy(update={"outcome": "interrupted", "auth_rejected": None, "retryable": True})
    from .performance import completed_timings, stamp_attempt  # pyright: ignore[reportUnknownVariableType] - untyped performance

    # What the claim handed the turn, not what the bot is set to now. Read before `forget` drops it.
    gateway_handed = E.gateway_connection.handed(c, aid)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped gateway_connection.handed
    c.execute(
        "UPDATE attempts SET state=?,finished_at=?,final_text=?,writes=coalesce(writes,0)+?,result=? WHERE id=?",
        (
            body.outcome,
            E.H.now(),
            body.text,
            # A reply (to a person, or an answer to a bot's ask) is the run acting, though Tico posts it for the run
            # (backend/run_triggers.py). Only one written now: a reply already sent counted when it was.
            1 if reply else 0,
            E.encode(
                {  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
                    **body.model_dump(exclude={"load_snapshot"}),
                    **(
                        {"timings": completed_timings(c, clock, body.timings.model_dump(), row, msg)}
                        if clock is not None and body.timings is not None
                        else {}
                    ),
                    **(
                        {"source_continuation": stored_source} if stored_source and not body.source_continuation else {}
                    ),
                    **({"planned_hand_back": True} if planned and body.yielded and not skipped else {}),
                    **({'source_pause': 'quota'} if source_pause else {}),
                    **({"credit_refused_before_work": True} if credit_refused_before_work else {}),
                    **({"token_gap": True, "lease_continue": True} if token_gap and row["thread_id"] else {}),
                    **({"check": check["runtime"]} if check else {}),
                    # A held reply's marker: its capture is never taken again (attempt_capture).
                    **({"held_reply": True} if held else {}),
                    # The claim ran it on the Gateway, not the runtime the bot is set to, because that runtime
                    # is not signed in on its computer (models_preset.on_gateway): the runner made no hop of its
                    # own, so this is what tells Runs and Health that it ran on something else.
                    **(
                        {"waiting_for_sign_in": unsigned}
                        if (unsigned := gateway_handed.get("waiting_for_sign_in"))  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped gateway_connection.handed
                        else {}
                    ),
                }
            ),
            aid,
        ),
    )
    if body.outcome == "completed" and row["task_id"]:
        # A completed turn on the task supersedes the bot's stopped wakes on it, in other chats too (wake_retry).
        from . import thread_bot_status

        statuses: Any = thread_bot_status
        statuses.send_for_task(c, row["task_id"], row["bot_id"], aid)
    E.task_reads.run_moved(c, aid)
    quota_continue = bool(source_pause and not body.fallback and row['thread_id'] and worked)  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
    if quota_continue:
        c.execute("UPDATE attempts SET result=json_set(result,'$.quota_continue',json('true')) WHERE id=?", (aid,))
    if body.outcome == "completed":
        E.H.notes_settle(c, aid)  # read for good; a failed or interrupted run gives its notes back
    stamp_attempt(c, aid, row["runner_id"], "end", body.load_snapshot)  # pyright: ignore[reportUnknownArgumentType] - untyped performance.stamp_attempt
    # A usage-limited turn did nothing and had no effects, so the job goes back in the
    # queue however often it happens; the bot cools off (claim() honours the window) and
    # a third limit in a row waits longer and tells a person in Needs attention. Only
    # interrupted or failed work, which may have acted, is held for review.
    # A turn a person stopped is over by their choice: nothing to retry and nothing to review.
    stopped = bool(row["stop_requested_at"]) and body.outcome != "completed" or skipped  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
    # A quarantine's Stop is no choice to drop the work: what it held back waits for review, not canceled.
    held_back = bool(benched) and not E.quarantine_stops.requeues(c, row)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped quarantine_stops.requeues
    # Report the run's failure class. A prompt too large to send can start the next run in a fresh session.
    if body.outcome == "failed" and not stopped:
        E.H.hook(
            c,
            "bot.run_failed",
            row["bot_id"],
            lambda: {  # pyright: ignore[reportUnknownLambdaType] - untyped attempt row from Execution.attempt
                "bot": row["bot_id"],
                "run_id": aid,
                "error_class": failure if isinstance(failure, str) else None,
            },
            E.H.TICO_ACTOR,
            revision=aid,
        )
    limited = body.outcome != "completed" and body.limited and not stopped
    # A model at capacity (backend/login_holds.py capacity) is a busy moment, not the login's quota: kept with the
    # run, so Health and a check's next model never count it as quota. Only a refusal before the bot did anything
    # is a turn that never ran; after a message or a tool it may have acted, and a replay could repeat that, so it
    # is saved for review like any other failed run, whatever an older runner reported.
    errors = limit_errors() if body.outcome != "completed" and not stopped else []
    busy = (
        bool(errors) and all(E.login_holds.capacity(error) for error in errors)  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.capacity
    )
    busy_acted = (
        busy
        and not notice_only
        and c.execute(
            "SELECT 1 FROM attempt_events WHERE attempt_id=? AND kind IN ('message','tool') LIMIT 1", (aid,)
        ).fetchone()
        is not None
    )
    # Unless the runner kept its thread (`continues`): then the job goes back in the queue, and after the capacity
    # hold its next turn continues that thread, which knows what it did. Once only: a continuation the model's
    # capacity stops again is held for review, even before it acts (capacity_continuation).
    continuing = E.continuation_thread(c, row["job_id"]) if body.outcome != "completed" and not stopped else None
    repeated_capacity = busy and bool(continuing)
    continues = busy_acted and body.continues and bool(row["thread_id"]) and not continuing  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
    if busy and (body.limited or continues):
        c.execute(
            "UPDATE attempts SET result=json_set(result,'$.limit_source',json(?)) WHERE id=?",
            (E.encode({"kind": E.login_holds.CAPACITY_KIND, "notice": errors[0][:300]}), aid),
        )
    if continues:
        # Recorded as the capacity limit it is, so the bot's cooldown (last_limit) holds the job for the wait.
        c.execute(
            "UPDATE attempts SET result=json_set(result,'$.limited',json('true'),"
            "'$.capacity_continue',json('true')) WHERE id=?",
            (aid,),
        )
    continuation = body.source_continuation
    saved_source = (
        (source_pause or continues)
        and continuation
        and body.fallback
        and continuation.harness == body.fallback
        and not notice_only
    )
    if saved_source:
        c.execute("UPDATE attempts SET result=json_set(result,'$.source_continue',json('true')) WHERE id=?", (aid,))
    limited = limited and not busy_acted or continues
    if repeated_capacity:
        limited = False
        c.execute("UPDATE attempts SET result=json_set(result,'$.limited',json('false')) WHERE id=?", (aid,))
    # A limit its fallback could not take over is the limit's too (hop_failed): queued again to wait for the reset,
    # never held for a person, and recorded as a limit so the cooldown and the login's hold read it.
    hopped = (
        not limited
        and not stopped
        and not check
        and E.hop_failed(c, aid, body, row["started_at"] or row["created_at"], E.H.now())
    )
    if hopped:
        limited = True
        c.execute(
            "UPDATE attempts SET result=json_set(result,'$.limited',json('true'),"
            "'$.fallback_failed',json('true')) WHERE id=?",
            (aid,),
        )
    # Same reasoning, different cause: the runner reports `retryable` when the runtime was
    # refused before the turn began because it could not renew its own sign-in, and only
    # when that turn produced no message and used no tool. Nothing happened, so requeue it
    # rather than blocking the bot behind an uncertain job until a person clears it.
    retryable = body.outcome != "completed" and body.retryable and not limited and not stopped
    yielded = body.outcome == "interrupted" and body.yielded and not stopped
    voice_restart = (
        body.outcome == "interrupted"
        and not stopped
        and (yielded or body.text == E.RESTART_TEXT)
        and E.CH.calls().recover(c, row)
    )
    # The general case of the same thing: a turn that failed having streamed nothing at all,
    # no text, no tool, no token count, only the runtime's own error. When a runtime
    # answered every turn of several bots with "Internal error" at the first event, the
    # jobs it left `uncertain` held those bots until a person cleared each one. Nothing ran,
    # so it goes back in the queue; a job that fails this way NO_EFFECT_TRIES times is not
    # unlucky but broken, and waits for a person as before.
    # Codex and Claude never report their tool calls, so for them silence is only evidence
    # together with speed: the Grok failures came back within a second or two of starting.
    # A run whose Tico model (its own, or the fallback it names) the Tico AI Gateway refused ends with the Gateway's
    # code (clients/gateway.py): asking again gets the same answer for a refusal of the request as sent, and an
    # unavailable model is worth a retry.
    tico_code, tico_error = "", ""
    if body.outcome == "failed" and not stopped and body.auth_rejected is None:
        tico_error = next((error for error in limit_errors() if E.gateway.run_code(error)), "")  # pyright: ignore[reportUnknownMemberType] - untyped clients.gateway.run_code
        if tico_error and E.gateway_connection.ran_tico(gateway_handed, body):  # pyright: ignore[reportUnknownMemberType] - untyped gateway_connection.ran_tico and gateway_connection.handed
            tico_code = E.gateway.run_code(tico_error)  # pyright: ignore[reportUnknownMemberType] - untyped clients.gateway.run_code
    # Whether the turn started on a Tico model, and whether a Tico model ended it. Its limit, or its success, is the
    # Gateway login's (login_holds.after_turn).
    started_gateway = E.gateway_connection.is_tico(gateway_handed.get("model"))  # pyright: ignore[reportUnknownMemberType] - untyped gateway_connection.is_tico and gateway_connection.handed result
    ran_gateway = E.gateway_connection.ran_tico(gateway_handed, body)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped gateway_connection.ran_tico and gateway_connection.handed result
    E.gateway_connection.forget(c, aid)  # pyright: ignore[reportUnknownMemberType] - untyped gateway_connection.forget
    no_work = False
    if body.outcome in ("failed", "interrupted") and not limited and not stopped and not continuing:
        kinds = {r[0] for r in c.execute("SELECT DISTINCT kind FROM attempt_events WHERE attempt_id=?", (aid,))}
        no_work = notice_only or (kinds <= E.SILENT_KINDS and not E.positive_effect(c, aid, body))
    silent = False
    # Notify even after the time for a safe retry has passed. A continuation already acted in its earlier turn.
    if body.outcome == "failed" and no_work and not retryable:
        tries = E.retry_attempts(c, row["job_id"])
        quick = (row["started_at"] or row["created_at"]) >= E.H.shift(E.H.now(), seconds=-E.NO_EFFECT_WITHIN)  # pyright: ignore[reportUnknownMemberType] - untyped hubdb.shift
        silent = (  # pyright: ignore[reportUnknownVariableType] - untyped attempt row and clients.gateway.run_code
            (quick or tico_code == E.gateway.UNAVAILABLE)
            and tries < E.NO_EFFECT_TRIES
            and tico_code not in E.gateway.FINAL
            # A request the harness said fails the same way again (an HTTP 413) is not retried for its silence.
            and not E.run_failures.terminal(body)  # pyright: ignore[reportUnknownMemberType] - untyped run_failures.terminal
        )
    # New structured 401s take a timed login hold. An explicit account-verification step and legacy
    # credential-repair reports still go through sign-in repair.
    rejection = (
        body.auth_rejected
        if body.outcome == "failed"
        and not stopped
        and (not E.login_holds.shared_failure(body.failure) or E.verify_link(c, aid) is not None)
        else None
    )
    rejected = rejection is not None
    if retryable and body.subscription_unavailable:
        from .repositories import save_metadata  # pyright: ignore[reportUnknownVariableType] - untyped repositories.save_metadata

        config = E.BS.one(c, row['bot_id'])
        config = json.loads(config[0]) if config else {}  # pyright: ignore[reportUnknownVariableType] - json.loads or a bare {} literal, no declared key type
        primary_runtime = E.providers.bot_choice(c, self.store.settings, config)[0]  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType, reportUnknownVariableType] - untyped providers.bot_choice and Store.settings
        save_metadata(
            c,
            f"subscription-unavailable:{row['bot_id']}",
            {
                **body.subscription_unavailable.model_dump(),
                "runner_id": row["runner_id"],
                "primary_runtime": primary_runtime,
                "primary_harness": config.get("harness"),  # pyright: ignore[reportUnknownMemberType] - json.loads or a bare {} literal, no declared key type
            },
        )
    # A refused sign-in invalidates readiness even mid-turn. Model output or tools
    # mean the run may have acted; signing in cannot make replay safe.
    rejected_acted = rejected and (
        bool(continuing)
        or (
            not notice_only
            and (
                E.positive_effect(c, aid, body)
                or c.execute(
                    "SELECT 1 FROM attempt_events WHERE attempt_id=? AND kind IN ('delta','message','tool','tokens') LIMIT 1",
                    (aid,),
                ).fetchone()
                is not None
            )
        )
    )
    if rejected:
        silent = False
    # What the bot says about a run the Gateway refused, in its words rather than as a crash.
    refused = (
        E.gateway.run_status(tico_code, tico_error) if tico_code and not (limited or retryable or rejected) else ""  # pyright: ignore[reportUnknownMemberType] - untyped clients.gateway.run_status
    )
    reset_wait = not stopped and not check and E.empty_fallback_interruption(c, self.store.settings, row, body)  # pyright: ignore[reportUnknownMemberType] - untyped Store.settings
    hold: dict[str, Any] = {}
    if reset_wait:
        # Do not try this empty fallback again in the same primary hold window.
        hold = E.own_login_hold(c, self.store.settings, row['bot_id'])  # pyright: ignore[reportUnknownMemberType] - untyped Store.settings
        config_row = E.BS.one(c, row['bot_id'])
        hold.setdefault('failed_fallback', {})[row['bot_id']] = E.fallback_mark(json.loads(config_row[0] or '{}'))
        E.login_holds._save(c, hold)  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType] - private, untyped login_holds._save, called as before the move
    timeout_cut = E.run_limit_minutes(c, aid) if body.outcome == "interrupted" and not stopped else None
    requeue = (  # pyright: ignore[reportUnknownVariableType] - reads silent and limits built from the untyped attempt row
        not rejected_acted if rejected else limited or retryable or silent or yielded or reset_wait or voice_restart
    )
    keep_session = burst and (  # pyright: ignore[reportUnknownVariableType] - untyped attempt row from Execution.attempt
        stored_source
        or saved_source
        or continues
        or source_pause
        and worked
        or (body.yielded or token_gap)
        and row["started_at"]
    )
    recovery = (
        E.compute_pool.hold_for_recovery(c, row, checkout=checkout, session=bool(keep_session))  # pyright: ignore[reportUnknownArgumentType] - keep_session reads untyped hubdb._json result and attempt row
        if checkout or (not stopped and keep_session)
        else False
    )
    if recovery:
        requeue = False
    if timeout_cut:
        requeue = False  # every run-budget cut goes through the same effect and consecutive-cut judgement
    if quota_acted or (
        body.outcome == 'interrupted' and body.primary_held and body.fallback and not (reset_wait or source_pause)
    ):
        requeue = False  # a yield or limit flag cannot turn unknown fallback effects into a safe retry
    if repeated_capacity:
        requeue = False
    # A request the harness said fails the same way again (a Codex start its managed requirements refuse, an HTTP 413)
    # that did nothing ends here: an uncertain job would be resumed by the recovery sweep and fail again. Its text is the
    # reason it failed, not work, so only the rest of positive_effect counts.
    terminal = (
        body.outcome == "failed"
        and not stopped
        and not continuing
        and E.run_failures.terminal(body)  # pyright: ignore[reportUnknownMemberType] - untyped run_failures.terminal
        and {r[0] for r in c.execute("SELECT DISTINCT kind FROM attempt_events WHERE attempt_id=?", (aid,))}
        <= E.SILENT_KINDS
        and not E.positive_effect(c, aid, body.model_copy(update={"text": ""}))
    )
    job_state = (
        "completed"
        if body.outcome == "completed"
        else "failed"
        if terminal and not (held_back or recovery or requeue)
        else "uncertain"
        if held_back or recovery
        else "queued"
        if benched
        else "canceled"
        if stopped
        else "queued"
        if requeue
        else "uncertain"
    )
    c.execute("UPDATE jobs SET state=? WHERE id=?", (job_state, row["job_id"]))
    if not row["started_at"] and job_state in ("canceled", "failed"):
        E.bot_stops.clear_claim(c, row["job_id"], "Its held run ended before it started.")
    if (
        follow_up_source is not None
        and job_state != "queued"
        and not held
        and not privacy_refused
        and reply is None
        and not posted
    ):
        from . import task_effects

        task_effects.fallback_follow_up(c, follow_up_source, conv)
    if (
        limited
        and requeue
        and not (held_back or recovery or benched)
        and not c.execute(
            "SELECT 1 FROM attempts WHERE id=? AND (coalesce(writes,0)>0 OR EXISTS("
            "SELECT 1 FROM attempt_events WHERE attempt_id=attempts.id AND kind='tool'))",
            (aid,),
        ).fetchone()
    ):
        from . import limits as rate_limits

        # A usage-limited turn that did nothing: the run it was charged (turn_budgets.charge) is given back, so a
        # refusal such as the Gateway's out of credit never uses up the task's or the bot's runs. A turn that ran a
        # tool or wrote (a capacity continuation) keeps its charge.
        rate_limits.release_action(c, aid)
    if benched and not (held_back or recovery) and body.outcome != "completed":
        E.quarantine_stops.requeue(c, row, E.H.now()[11:16])  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped quarantine_stops.requeue
    if tico_code == E.gateway.NOT_ISOLATED and not requeue:
        # Held as it is: never started, so `auto_reconcile` would resume it onto the same runner each sweep. It
        # waits for a person to move the bot or change its model, then retry or dismiss it.
        E.H.event(c, E.H.TICO_ACTOR, "job.held", aid, {"job_id": row["job_id"], "tools": [], "reason": tico_code})
    live_ref = (msg.get("refs") or {}).get("live_meeting")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped hubdb.message result
    if (
        isinstance(live_ref, dict)
        and msg.get("sender_id") == E.H.TICO_ACTOR
        and msg.get("recipient_id") == "bot:" + row["bot_id"]
    ):
        if live_ref.get("voice_call"):  # pyright: ignore[reportUnknownMemberType] - untyped hubdb.message result
            E.CH.calls().finish_voice(c, live_ref["meeting_id"], aid)  # pyright: ignore[reportUnknownArgumentType] - untyped hubdb.message result
        else:
            E.CH.calls().complete_turn(
                c,
                live_ref.get("meeting_id"),  # pyright: ignore[reportUnknownMemberType] - untyped attempt row from Execution.attempt
                live_ref.get("turn_id"),  # pyright: ignore[reportUnknownMemberType] - untyped attempt row from Execution.attempt
                row["bot_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
                body.text if body.outcome == "completed" else "",
                body.outcome,
                requeued=requeue or job_state == "queued",
                attempt_id=aid,
                may_have_acted=(
                    body.outcome == "completed"
                    and not (body.text or "").strip()
                    and (
                        E.positive_effect(c, aid, body)
                        or any(call["tool"] not in E.READ_ONLY_TOOLS for call in E.recorded_tools(c, aid))
                    )
                ),
            )
    turn_task = E.work_task_id(msg, conv)  # pyright: ignore[reportUnknownMemberType] - untyped execution.work_task_id
    ending = (
        "completed"
        if body.outcome == "completed"
        else "uncertain"
        if held_back
        else "queued"
        if benched
        else "canceled"
        if stopped
        else "queued"
        if requeue
        else "uncertain"
    )
    settle_inputs(c, aid, turn_task, actor, row["started_at"] or row["created_at"], ending)  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
    if body.outcome == "completed" and not E.card_slot.of(
        {"slot": row["job_slot"]}
    ):  # a card slot's run settles its own job alone
        # Notices that queued in this turn's conversation before it was claimed were in the
        # room page it was given, so the turn has read them. Leaving their jobs queued costs
        # one more run each to read the same thing again: a bot could accumulate
        # dozens of Slack digests and hourly occurrences stacked this way. A bot's chat
        # room carries notices for many tasks, so only the ones about this turn's own task
        # (or, for a turn with no task, the ones about none) count as read.
        turn_task = E.work_task_id(msg, conv)  # pyright: ignore[reportUnknownMemberType] - untyped execution.work_task_id
        # A task's turn is more than news: unless this run was one, it keeps its own run (inputs).
        works = E.stage_wake(msg.get("refs"))  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped execution.stage_wake
        extras = c.execute(
            "SELECT j.id,j.message_id FROM jobs j JOIN messages m ON m.id=j.message_id "
            "WHERE j.bot_id=? AND j.state='queued' AND m.kind='notice' AND j.slot IS NULL "
            "AND m.conversation_id=? AND m.created_at<=? AND j.id<>?",
            (row["bot_id"], conv["id"], row["created_at"], row["job_id"]),
        ).fetchall()
        # Read together, before the first write below ends the snapshot they share.
        E.H.prime_messages(c, [extra["message_id"] for extra in extras])
        for extra, queued in [(extra, E.H.message(c, extra["message_id"])) for extra in extras]:
            if E.work_task_id(queued, conv) != turn_task or (E.stage_wake(queued.get("refs")) and not works):  # pyright: ignore[reportUnknownMemberType] - untyped execution.work_task_id result and execution.work_task_id
                continue
            c.execute("UPDATE jobs SET state='completed',attempt_id=? WHERE id=?", (aid, extra["id"]))
            E.H.mark_delivered(c, E.H.TICO_ACTOR, extra["message_id"])
            E.H.event(c, E.H.TICO_ACTOR, "job.coalesce", extra["id"], {"attempt_id": aid, "job_id": row["job_id"]})
    # A push from the task's worktrees is the run acting too, though only its runner saw it.
    E.run_triggers.pushed(c, aid, row["runner_id"], body.pushes)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped run_triggers.pushed
    E.run_triggers.rotation(c, aid, body.rotated)  # pyright: ignore[reportUnknownMemberType] - untyped run_triggers.rotation
    E.run_triggers.session(c, aid, body.session)  # pyright: ignore[reportUnknownMemberType] - untyped run_triggers.session
    E.run_triggers.notes(c, aid, body.notes)  # pyright: ignore[reportUnknownMemberType] - untyped run_triggers.notes
    # The runner's notices (a file left out of the commit) are shown beside the reply, not as the turn's summary.
    E.H.turn_finish(
        c,
        E.H.TICO_ACTOR,
        aid,
        exit_code=body.outcome,
        summary=E.split_runner_notices(body.text)[0][:2000],
        usage=self.run_usage(c, row, body),
        usage_reason=self.no_usage_reason(body),
        attempt=row,
    )
    from . import automations

    automations.turn_done(c, row, body.outcome, body.text, msg)  # an automation that started this turn is charged it
    from . import counsel

    # The Rules Owner's completed turn on a document's read task finishes that task.
    counsel.turn_done(c, row, "stopped" if stopped else body.outcome, E.work_task_id(msg, conv), body.text)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped counsel.turn_done and execution.work_task_id
    # The checkpoint goes on the task whose session the turn ran in: a subtask's turn runs in its session
    # root's lane (`task:<root>`, set at claim), so it checkpoints that root, never the subtask, even if
    # the subtask moved during the turn. A lane naming a task this bot does not own checkpoints nothing.
    turn_task_id = E.work_task_id(msg, conv)  # pyright: ignore[reportUnknownMemberType] - untyped execution.work_task_id
    lane_task = row["lane"][len("task:") :] if turn_task_id and str(row["lane"] or "").startswith("task:") else ""  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType] - untyped attempt row from Execution.attempt
    if lane_task and lane_task != turn_task_id:
        root = E.H.task_untagged(c, lane_task)
        checkpoint_task = root if root and root["owner_id"] == "bot:" + row["bot_id"] else None
    else:
        checkpoint_task = E.H.task_untagged(c, turn_task_id) if turn_task_id else None
    config = E.BS.one(c, row["bot_id"])
    if checkpoint_task:
        # The followed config, as the turn's runner keyed it (a branch's session keys come from its original).
        from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped shared_bots.follow

        followed_config = follow(c, row["bot_id"], json.loads(config[0]) if config else {})  # pyright: ignore[reportUnknownArgumentType] - untyped shared_bots.follow
        own = (  # pyright: ignore[reportUnknownVariableType] - untyped sessions.session_key
            E.sessions.session_key(  # pyright: ignore[reportUnknownMemberType] - untyped clients.sessions.session_key and shared_bots.follow result
                followed_config,
                row["bot_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
                checkpoint_task["id"],
                conv["id"],
                task_private=E.H.task_private(c, checkpoint_task),
            )
            == "task:" + checkpoint_task["id"]
        )
        # Only a turn in the task's own session leaves a checkpoint: a shared bot thread carries
        # other tasks. And a session that once took in another private task may carry it in every
        # later turn, even one that does not, so that task never gets a checkpoint again (a private
        # subtask worked in its root's session counts as another task here).
        if not own or checkpoint_task.get("checkpoint_blocked"):
            checkpoint_task = None
        elif not E.checkpoint_safe(c, aid, checkpoint_task):  # pyright: ignore[reportUnknownMemberType] - untyped execution.checkpoint_safe
            c.execute("UPDATE tasks SET checkpoint_blocked=1 WHERE id=?", (checkpoint_task["id"],))
            checkpoint_task = None
    # A turn that only said why it stopped leaves the task where it stood: its line is no place to pick the work up
    # from, and a checkpoint would have the legacy same-state rule hold stall and status checks on it.
    if (body.outcome == "completed" or yielded or source_pause) and not notice_only and body.text and checkpoint_task:
        # Where the task stood after this turn: a later turn that cannot resume this session
        # starts from it (runner prompt). It is not the task's activity, so `updated_at` stays.
        started = row["created_at"] if row["job_id"] is None or row["trigger"] is not None else None  # pyright: ignore[reportUnknownVariableType] - untyped attempt row from Execution.attempt
        c.execute(
            "UPDATE tasks SET checkpoint=?,checkpoint_at=?,checkpoint_by_id=?,checkpoint_state=? WHERE id=?",
            (
                E.split_runner_notices(body.text)[0].strip()[: E.CHECKPOINT_CHARS],
                E.H.now(),
                actor,
                E.wake_rules.settled_state(c, checkpoint_task, row["bot_id"], started, aid) if started else None,  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped wake_rules.settled_state
                checkpoint_task["id"],
            ),
        )
    E.usage_limits.after_run(c, row["bot_id"], self.store.settings.owner_email)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped usage_limits.after_run and Store.settings.owner_email
    E.finance_run_ended(c, row["job_id"], aid)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped execution.finance_run_ended
    runtime, model = E.providers.bot_choice(c, self.store.settings, json.loads(config[0]) if config else {})  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType, reportUnknownVariableType] - untyped providers.bot_choice and Store.settings
    # A turn on the bot's task model ran on that model (backend/task_models.py): its usage and limit are that login's.
    ran = None if check else E.task_models.handed_out(c, aid)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped check_models.handed_out result and task_models.handed_out
    if check:
        runtime, model = check["runtime"], check["model"]  # pyright: ignore[reportUnknownVariableType] - untyped check_models.handed_out result
    elif ran:
        runtime, model = ran["runtime"], ran["model"]  # pyright: ignore[reportUnknownVariableType] - untyped task_models.handed_out result
    # The bot was moved to another model while this turn ran on the old one: its limit is not the new model's login.
    # A move to another model on the same runtime keeps the login, so the turn's limit is the login's either way.
    # A task-model turn did not run on the bot's own model, so a move of that model says nothing about it.
    superseded = (  # pyright: ignore[reportUnknownVariableType] - untyped execution_limits.ran_another_model
        not check and not ran and E.ran_another_model(c, self.store.settings, row) and row["handed_runtime"] != runtime  # pyright: ignore[reportUnknownMemberType] - untyped Store.settings
    )
    if row["thread_id"] and body.tokens_in is not None:
        c.execute(
            "UPDATE bot_sessions SET tokens_in=?,updated_at=? WHERE bot=? AND runtime=? AND model=? AND thread_id=?",
            (int(body.tokens_in), E.H.now(), row["bot_id"], runtime, model, row["thread_id"]),
        )
    login_hold = {}
    if not check and not superseded and not stopped and (limited or body.outcome == "completed"):
        # The Tico AI Gateway's cap, rate limit and pause for want of credit hold the Gateway's one login, for its
        # own wait (login_holds.gateway_until), never the computer's.
        login_hold = E.login_holds.after_turn(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped login_holds.after_turn
            c,
            row["runner_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
            row["bot_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
            "",
            runtime,
            body,
            aid,
            E.H.now(),
            hopped=E.fallback_mark(json.loads(config[0] or "{}") if config else {}) if hopped else None,
            primary_gateway=started_gateway,
            ended_gateway=ran_gateway,  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
            claimed=row["created_at"],
        )
    elif check and not stopped and (limited or body.outcome == "completed"):
        # A check's own schedule stays its own (check_models.hold below), but a company subscription it signed in
        # with is one login on every computer given it: its limit holds it there too, and a check that worked on it
        # clears it.
        E.login_holds.after_turn(  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.after_turn
            c,
            row["runner_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
            row["bot_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
            "",
            runtime,
            body,
            aid,
            E.H.now(),
            subscriptions_only=True,
            primary_gateway=started_gateway,
            ended_gateway=ran_gateway,  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
            claimed=row["created_at"],
        )
    if reset_wait or unstarted and body.primary_held and body.limited and not body.fallback:
        # The primary's hold keeps the bot off that fallback until it ends (`failed_fallback`, `stuck`).
        login_hold = (  # pyright: ignore[reportUnknownVariableType] - untyped execution_limits.note_reset_wait
            E.note_reset_wait(
                c,
                row,
                E.own_login_hold(c, self.store.settings, row['bot_id']),  # pyright: ignore[reportUnknownMemberType] - untyped Store.settings
                'No fallback could take this claim; waiting for the primary login reset.',
            )
            or login_hold
        )
    if (
        source_pause
        and not recovery
        and login_hold
        and (
            quota_continue
            or body.fallback
            or not E.fallback_choice(
                c,
                self.store.settings,  # pyright: ignore[reportUnknownMemberType] - untyped Store.settings
                row['runner_id'],
                row['bot_id'],
                json.loads(config[0] or '{}') if config else {},
            )
        )
    ):
        E.note_reset_wait(c, row, login_hold, 'Provider quota paused this turn; continue its saved session at reset.')
    # A turn signed in with a company subscription: a refusal is that subscription's, never the computer's login.
    subscription = (
        E.model_subscriptions.turn_rejected(  # pyright: ignore[reportUnknownMemberType] - untyped model_subscriptions.turn_rejected
            c,
            self.store.settings,  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped Store.settings
            aid,
            row["bot_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
            rejection.runtime,
            rejection.reason,
            turn_task_id,
        )
        if rejected
        else None
    )
    # A rejected plan is skipped on the next claim. Backing off the whole bot would also delay its spare plans.
    plan_rejected = requeue and subscription and E.model_subscriptions.owned(subscription["kind"])
    if rejected:
        if not subscription:
            self.mark_rejected(  # pyright: ignore[reportUnknownMemberType] - untyped attempt row from Execution.attempt
                c,
                row["runner_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
                rejection.runtime,
                rejection.reason,
                body.profile_used,
                row["bot_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
            )
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            "attempt.auth_rejected",
            aid,
            {
                "bot": row["bot_id"],
                "runtime": rejection.runtime,
                "reason": rejection.reason,
                **({"subscription": subscription["id"]} if subscription else {}),
            },
        )
        link = E.verify_link(c, aid)
        refused_by = body.auth_rejected.runtime if body.auth_rejected else ""
        if link is not None:
            # The account the login (or the company subscription it was handed) signs in with needs a person to
            # verify it. The card stays open even when a spare can take the queued retry.
            E.reconnects.verify_needed(  # pyright: ignore[reportUnknownMemberType] - untyped reconnects.verify_needed and Store.settings
                c,
                self.store.settings,  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped Store.settings
                row["bot_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
                row["runner_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
                refused_by,
                turn_task_id,
                body.profile_used or "",
                link,
                subscription,
            )
        elif not subscription:
            # The task it ran for waits on a card for whoever signs the computer in (backend/reconnects.py).
            E.reconnects.login_refused(  # pyright: ignore[reportUnknownMemberType] - untyped reconnects.login_refused and Store.settings
                c,
                self.store.settings,  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped Store.settings
                row["bot_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
                row["runner_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
                rejection.runtime,
                turn_task_id,
                body.profile_used or "",
            )
        from .bot_tools import HARNESS_NAMES

        provider = HARNESS_NAMES.get(rejection.runtime, "The AI provider")
        notice_state, next_step = "held", "The run is saved for review."
        if job_state == "queued":
            notice_state = "auth_queued"
            next_step = "Your message will be retried automatically when the connection works again."
            if plan_rejected:
                next_step = "Your message is queued to retry when an eligible plan can run."
                if turn_task_id and source and E.H.is_human(source["sender_id"]):
                    from .shared_bots import follow

                    bot = row["bot_id"]  # pyright: ignore[reportUnknownVariableType] - untyped attempt row
                    job = c.execute("SELECT * FROM jobs WHERE id=?", (row["job_id"],)).fetchone()
                    followed = follow(c, bot, json.loads(config[0] or "{}") if config else {})
                    wanted = E.check_models.of(c, turn_task_id, bot)
                    retry_config, payment = E.queued_payer(
                        c, self.store.settings, self.runner(c, who), job, followed, msg, conv, turn_task_id, wanted
                    )
                    payer = payment.subscription if payment else None
                    if E.reconnects.verify_waits(c, turn_task_id, runtime=retry_config["runtime"], payer=payer):
                        notice_state = "auth_verify_wait"
                        next_step = "Your message will wait for verification unless another eligible plan can run it."
                    elif payer and retry_config["runtime"] == refused_by and payer["id"] != subscription["id"]:
                        notice_state = "auth_spare_queued"
                        next_step = "Your message is queued to retry on another plan."
        tell_start_failure(c, source, conv, actor, f"{provider} rejected its sign-in.", next_step, notice_state)
    elif (
        not stopped
        and not limited
        and not token_gap
        and not yielded
        and not reset_wait
        and not voice_restart
        and (no_work or body.outcome == "failed" and (retryable or unstarted))
    ):
        tell_start_failure(
            c,
            source,
            conv,
            actor,
            "The model failed before it could respond.",
            "Your message is queued to try again automatically."
            if job_state == "queued"
            else "The run is saved for review.",
            job_state,
        )
    elif body.outcome == "completed" and not check and not body.fallback:
        # A run that completed on the bot's own login (not a fallback's) shows that profile's login works, or
        # the subscription it was handed.
        if given := E.model_subscriptions.handed(c, aid, runtime):  # pyright: ignore[reportUnknownMemberType] - untyped model_subscriptions.handed
            E.model_subscriptions.turn_worked(c, aid, runtime)  # pyright: ignore[reportUnknownMemberType] - untyped model_subscriptions.turn_worked
            E.reconnects.turn_worked(c, row["runner_id"], runtime, subscription=given["subscription_id"])  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped reconnects.turn_worked
        else:
            # A turn handed out before the bot was moved ran on the runtime it was handed (`superseded`).
            ran_on = (row["handed_runtime"] or runtime) if superseded else runtime  # pyright: ignore[reportUnknownVariableType] - untyped attempt row from Execution.attempt
            E.reconnects.run_works(c, row["runner_id"], ran_on, body.profile_used or "")  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped reconnects.run_works
    elif body.outcome == "completed":
        # A check, or the fallback, worked on its login (or subscription): a card asking to verify its account
        # ends. Their sign-in state is left as it was: a check's is not the bot's, a fallback's is the primary's.
        fell = (body.usage.segments or [body.usage])[-1] if body.usage and body.fallback else None
        fell_to = ((fell.runtime if fell else "") or body.fallback) if body.fallback else runtime  # pyright: ignore[reportUnknownVariableType] - runtime from untyped check_models and task_models handed_out results
        given = E.model_subscriptions.handed(c, aid, fell_to)  # pyright: ignore[reportUnknownMemberType] - untyped model_subscriptions.handed
        E.reconnects.turn_worked(  # pyright: ignore[reportUnknownMemberType] - untyped reconnects.turn_worked
            c,
            row["runner_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
            fell_to,
            body.profile_used or "",
            given["subscription_id"] if given else "",
        )
    if body.fallback:
        # The runner ran this turn on the bot's fallback harness: countable here, and
        # named in Runs, so a primary that keeps failing is noticed. `primary_runtime` is what the bot is
        # set to and did not do the work; `model` is what did, when the runner counted it.
        fallback_ran = (body.usage.segments or [body.usage])[-1] if body.usage else None
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            "attempt.fallback",
            aid,
            {
                "bot": row["bot_id"],
                "job_id": row["job_id"],
                "primary_runtime": runtime,
                "fallback": body.fallback,
                "model": (fallback_ran.model or None) if fallback_ran else None,
                "outcome": body.outcome,
                **({"primary_limited": True} if body.primary_limited else {}),
            },
        )
    what = E.login_holds.CAPACITY_KIND if busy else "usage limit"
    if skipped:
        E.settle_status(c, row["bot_id"], "idle", "", claimed=row["created_at"])
        E.H.event(c, E.H.TICO_ACTOR, "attempt.skipped", aid, {"bot": row["bot_id"], "job_id": row["job_id"]})
    elif stopped:
        self.stopped(c, row, conv["id"], held=held_back)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped Execution.stopped
    elif (
        limited
        and check
        and not E.model_subscriptions.handed(c, aid, check["runtime"])  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped model_subscriptions.handed
        and not body.profile_used
        and (
            moved := E.check_models.move_on(c, self.store.settings, row["bot_id"], check_task, check, row["runner_id"])  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType, reportUnknownVariableType] - untyped check_models.move_on and Store.settings
        )
    ):
        # The computer's default login for the check's model is already out of quota (Health's
        # default_login_limited): retrying it every half hour only fails again, so the check's next turn runs
        # on its next check model at once, and goes back to its first when that login works again.
        hit = E.H.now()
        E.settle_status(
            c,
            row["bot_id"],
            "idle",
            f"{runtime} is out of quota on this computer's default login; the "
            f"check moved to {moved['runtime']} ({moved['model']}) at {hit[11:16]}",
            claimed=row["created_at"],
        )
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            "attempt.check_moved",
            aid,
            {
                "bot": row["bot_id"],
                "job_id": row["job_id"],
                "task_id": check_task,
                "runtime": runtime,
                "to_runtime": moved["runtime"],
                "to_model": moved["model"],
            },
        )
    elif limited and check:
        # A check has no fallback, and its model's limit is not the bot's: hold the check alone, and leave
        # the bot's own work, its status and its Health finding to its own provider.
        hit = E.H.now()
        retry = E.H.shift(hit, seconds=E.reset_cooldown(c, aid, hit, E.LIMIT_COOLDOWN, body.limit_resets_at))  # pyright: ignore[reportUnknownMemberType] - untyped hubdb.shift
        given = E.model_subscriptions.handed(c, aid, runtime)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType, reportUnknownVariableType] - untyped model_subscriptions.handed
        plan_hold = (  # pyright: ignore[reportUnknownVariableType] - untyped login_holds.get
            E.login_holds.get(c, "", E.login_holds.subscription_login(given["subscription_id"]), runtime)  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.get
            if given and E.login_holds.sign_in_refused(body.failure)
            else {}
        )
        if plan_hold:
            # A plan whose sign-in was refused is held itself (after_turn above). That hold ends at a reconnect, and
            # another plan ready for the check is taken at once; a time of the check's own would outlast both.
            retry = plan_hold["until"]  # pyright: ignore[reportUnknownVariableType] - untyped login_holds.get
        E.check_models.hold(c, check_task, runtime, hit if plan_hold else retry)  # pyright: ignore[reportUnknownMemberType] - untyped check_models.hold
        E.settle_status(
            c,
            row["bot_id"],
            "idle",
            f"{runtime} {what} on a check at {hit[11:16]}; the check retries after {retry[:10]} {retry[11:16]} UTC",
            claimed=row["created_at"],
        )
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            "attempt.check_limited",
            aid,
            {
                "bot": row["bot_id"],
                "job_id": row["job_id"],
                "task_id": check_task,
                "runtime": runtime,
                "retry_after": retry,
            },
        )
    elif limited and ran:
        # The task model's limit is not the bot's: its login is held (after_turn above), the bot's chat, routines
        # and other work go on on its own model, and its next task turns run there until the hold ends.
        hit = E.H.now()
        retry = login_hold.get("until") or E.H.shift(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped hubdb.shift
            hit, seconds=E.reset_cooldown(c, aid, hit, E.LIMIT_COOLDOWN, body.limit_resets_at)
        )
        E.settle_status(
            c,
            row["bot_id"],
            "idle",
            f"{runtime} {what} on the bot's task model at {hit[11:16]}; its "
            f"tasks run on its own model until {retry[:10]} {retry[11:16]} UTC",
            claimed=row["created_at"],
        )
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            "attempt.task_model_limited",
            aid,
            {"bot": row["bot_id"], "job_id": row["job_id"], "runtime": runtime, "retry_after": retry},
        )
    elif limited and superseded:
        # Its work goes back in the queue and runs on the model the bot was moved to. When that model waits on
        # the same spent login or key, the bot stays Rate limited as the move left it (lift_after_model_change).
        if not E.model_change_hold(c, self.store.settings, row["bot_id"]):  # pyright: ignore[reportUnknownMemberType] - untyped Store.settings
            E.settle_status(
                c,
                row["bot_id"],
                "idle",
                f"The previous model hit its usage limit at {E.H.now()[11:16]}; queued work runs on the new model",
                claimed=row["created_at"],
            )
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            "attempt.limited_superseded",
            aid,
            {
                "bot": row["bot_id"],
                "job_id": row["job_id"],
                "runtime": row["handed_runtime"] or runtime,
                "to_runtime": runtime,
            },
        )
    elif limited:
        streak = E.limit_streak(c, row["bot_id"])
        hit = E.H.now()
        retry = login_hold.get("until") or E.H.shift(hit, seconds=E.limit_cooldown(c, row["bot_id"]))  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped hubdb.shift
        src = {}
        if any(E.gateway.cap_reached(error) for error in limit_errors()):  # pyright: ignore[reportUnknownMemberType] - untyped clients.gateway.cap_reached
            # The Tico AI Gateway's monthly cap for the company's key (clients/gateway.py): said as it is.
            focus = (
                f"{E.gateway.CAP_MESSAGE} at {hit[11:16]}: the gateway key has used this month's cap; "
                f"retrying after {retry[:10]} {retry[11:16]} UTC"
            )
        elif tico_code == E.gateway.RATE_LIMITED:
            focus = f"Tico AI Gateway rate limited at {hit[11:16]}; retrying after {retry[:10]} {retry[11:16]} UTC"
        elif (
            E.gateway.out_of_credit(login_hold.get("error"))  # pyright: ignore[reportUnknownMemberType] - untyped clients.gateway.out_of_credit
            if login_hold
            else any(E.gateway.out_of_credit(error) for error in limit_errors())  # pyright: ignore[reportUnknownMemberType] - untyped clients.gateway.out_of_credit
        ):
            # The turn ended on the company's credit, not a login's limit (login_holds.after_turn): its minute.
            focus = (
                f"{E.gateway.PAUSED_MESSAGE} at {hit[11:16]}; trying Tico models again at {retry[11:16]} UTC, "
                "or as soon as credit is added"
            )
        else:
            # Whose limit it was, from the turn's own notes (backend/login_holds.py source): primary or fallback,
            # which provider and login, and an API key's quota told apart from a plan's usage window. A fallback's
            # quota is never reported as the bot's own runtime's (Dev 279).
            profile = ""
            own = E.login_holds.get(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped login_holds.get
                c,
                row["runner_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
                E.login_holds.canonical(c, row["runner_id"], profile, runtime),  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped login_holds.canonical
                runtime,
            )
            src = E.login_holds.source(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] - untyped login_holds.source
                c,
                aid,
                runtime,
                body,
                profile,
                row["runner_id"],  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
                held=own if body.primary_held else None,
            )
            parts = body.usage.segments if body.usage else []  # pyright: ignore[reportUnknownVariableType] - a bare [] fallback, no declared element type
            ran = (parts or [body.usage])[-1]  # pyright: ignore[reportUnknownVariableType] - a bare [] fallback, no declared element type
            if ran is not None:
                # The model that returned the limit, for the run list (login_holds.failure_line).
                # Only a segment of the source that returned it: a fallback that fails at once leaves the primary's
                # segment last, and its model is not the fallback's.
                if ran.model and (not parts or ran.runtime == src.get("runtime")):  # pyright: ignore[reportUnknownMemberType] - a bare [] fallback and untyped login_holds.source result
                    src["model"] = ran.model  # pyright: ignore[reportUnknownMemberType] - a bare [] fallback, no declared element type
            # Kept with the run: its log and Health name this source after the bot's settings or the login's hold
            # change.
            c.execute(
                "UPDATE attempts SET result=json_set(result,'$.limit_source',json(?)) WHERE id=?",
                (E.encode(src), aid),  # pyright: ignore[reportUnknownArgumentType] - untyped login_holds.source result
            )
            primary_until = ""
            if src["role"] == "fallback" and src.get("primary") in ("limited", "held"):  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.source result
                if (own.get("until") or "") > hit:  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.get result
                    # Its own hold and its own retry time: the fallback's never moves it.
                    primary_until = f"{own['until'][11:16]} UTC" + (
                        "" if own["until"][:10] == hit[:10] else f" on {own['until'][:10]}"
                    )
            said = E.login_holds.label(src, at=hit[11:16], primary_until=primary_until)  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.label
            if src.get("kind") == E.login_holds.PAYMENT_KIND:  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.source result
                focus = E.login_holds.payment_words(c, src, retry)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped login_holds.payment_words
            elif login_hold.get("reset") or (  # pyright: ignore[reportUnknownMemberType] - untyped login_holds.after_turn and execution_limits.note_reset_wait results
                not login_hold
                and body.limit_resets_at
                and E.provider_reset(E.last_limit(c, row["bot_id"]), E.H.parse_ts(hit))  # pyright: ignore[reportUnknownMemberType] - untyped hubdb.parse_ts
            ):
                focus = (
                    f"{said}; resumes at {retry[11:16]} UTC"
                    + ("" if retry[:10] == hit[:10] else f" on {retry[:10]}")
                    + " when it resets"
                )
            else:
                third = (login_hold["streak"] if login_hold else streak) >= E.LIMIT_STRIKES  # pyright: ignore[reportUnknownVariableType] - untyped login_holds.after_turn and execution_limits.note_reset_wait results
                focus = (
                    said + (", third in a row" if third else "") + f"; retrying after {retry[:10]} {retry[11:16]} UTC"
                )
        E.H.status_set(c, E.H.TICO_ACTOR, row["bot_id"], state="limited", focus=focus)
        # Every limit restarts the cooldown; status_set keeps `since` while the state stays the same.
        c.execute("UPDATE bot_status SET changed_at=? WHERE bot=?", (hit, row["bot_id"]))
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            "attempt.limited",
            aid,
            {
                "bot": row["bot_id"],
                "job_id": row["job_id"],
                "runtime": runtime,
                "streak": streak,
                "retry_after": retry,
                "provider_reset": bool(body.limit_resets_at),
                **({"fallback_failed": body.fallback} if hopped else {}),
                **({"source": {k: v for k, v in src.items() if k != "notice"}} if src else {}),  # pyright: ignore[reportUnknownVariableType] - untyped attempt row from Execution.attempt
            },
        )
    elif busy_acted or repeated_capacity:
        when = "again on its continued thread" if repeated_capacity else "after the run had acted"
        E.settle_status(
            c,
            row["bot_id"],
            "crashed",
            f"{runtime} {E.login_holds.CAPACITY_KIND} at {E.H.now()[11:16]} {when}; this run is saved for review",
            claimed=row["created_at"],
            stop=aid,
        )
    elif rejected and any(E.gateway.key_refused(error) for error in limit_errors()):  # pyright: ignore[reportUnknownMemberType] - untyped clients.gateway.key_refused
        E.settle_status(
            c,
            row["bot_id"],
            "idle" if requeue else "crashed",
            "The Tico AI Gateway key is not working. Save a new one in Settings > Providers",
            claimed=row["created_at"],
            stop=aid if not requeue else None,
        )
    elif rejected:
        E.settle_status(
            c,
            row["bot_id"],
            "idle" if requeue else "crashed",
            f"{rejection.runtime} sign-in was rejected; "
            + (
                f"{subscription['name']} needs connection in Settings > Providers"
                if plan_rejected
                else f"reconnect {subscription['name']} in Settings > Providers"
                if subscription and requeue
                else "sign in on this computer to continue"
                if requeue
                else "this run is saved for review"
            ),
            claimed=row["created_at"],
            stop=aid if not requeue else None,
        )
    elif silent and tico_code == E.gateway.UNAVAILABLE:
        hit = E.H.now()
        tries = E.retry_attempts(c, row["job_id"])
        E.settle_status(
            c,
            row["bot_id"],
            "idle",
            f"{refused} ({hit[11:16]} UTC); the run is back in the queue (try {tries} of {E.NO_EFFECT_TRIES})",
            claimed=row["created_at"],
        )
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            "attempt.no_effect_retry",
            aid,
            {"bot": row["bot_id"], "job_id": row["job_id"], "runtime": runtime},
        )
    elif silent:
        E.settle_status(
            c,
            row["bot_id"],
            "idle",
            f"{refused} ({E.H.now()[11:16]} UTC); the run is back in the queue"
            if refused
            else f"{runtime} failed before the run began at {E.H.now()[11:16]} UTC; the run is back in the queue",
            claimed=row["created_at"],
        )
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            "attempt.no_effect_retry",
            aid,
            {"bot": row["bot_id"], "job_id": row["job_id"], "runtime": runtime},
        )
    elif reset_wait:
        E.settle_status(
            c,
            row['bot_id'],
            'limited',
            f"Fallback ended without output; queued work resumes at {hold['until'][11:16]} UTC",
            claimed=row['created_at'],
        )
    elif voice_restart:
        E.settle_status(c, row["bot_id"], "idle", "Resuming the call", claimed=row["created_at"])
    elif yielded:
        # Paused for an update: it is back in the queue and continues next, so the bot is idle with the pause
        # line, not crashed until the continuation starts.
        from .run_diagnostics import paused  # pyright: ignore[reportUnknownVariableType] - untyped run_diagnostics.paused

        E.settle_status(
            c,
            row["bot_id"],
            "idle",
            paused(c, aid, "interrupted", '{"yielded": true}', row["stop_requested_at"]),  # pyright: ignore[reportUnknownArgumentType] - untyped run_diagnostics.paused
            claimed=row["created_at"],
        )
    elif retryable:
        # Not a crash and not a limit: the box's sign-in lapsed. Say so plainly, leave the
        # bot claimable, and let the requeued job run again as soon as it is handed out.
        E.settle_status(
            c,
            row["bot_id"],
            "idle",
            f"{runtime} sign-in could not be renewed at {E.H.now()[11:16]} UTC; the run is back in the queue",
            claimed=row["created_at"],
        )
        E.H.event(
            c,
            E.H.TICO_ACTOR,
            "attempt.sign_in_retry",
            aid,
            {"bot": row["bot_id"], "job_id": row["job_id"], "runtime": runtime},
        )
    else:
        # Only this run's outcome decides. A run held from earlier keeps its own "saved for
        # later" item in Health until reviewed; counting it here turned every clean run after
        # it into a crash, so a working bot looked broken.
        healthy = body.outcome == "completed"
        E.settle_status(
            c,
            row["bot_id"],
            "idle" if healthy else "crashed",
            ""
            if healthy
            else f"{refused}. This run is saved for later"
            if refused
            else "One run stopped; saved for later",
            claimed=row["created_at"],
            stop=aid if not healthy else None,
        )
    # A Gateway outage is Tico's, not the bot's, so it does not count towards a bot's failed-run hold.
    outage = silent and tico_code == E.gateway.UNAVAILABLE  # pyright: ignore[reportUnknownVariableType] - silent reads the untyped attempt row
    self.account_failure(
        c,
        row,
        body,
        aid,
        conv,
        failure,
        counts=not (stopped or limited or busy or yielded or outage or voice_restart or recovery or plan_rejected),
    )
    if not stopped and timeout_cut:
        self.auto_reconcile(c, attempt_id=aid)
    # A borrowed turn that published its checkout and holds nothing for recovery keeps its bot on the pool computer.
    E.compute_pool.settle(c, row, stay=not checkout and not recovery)  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
    if (
        body.outcome == "interrupted"
        and job_state == "uncertain"
        and not (timeout_cut or recovery)
        and E.runner_versions.at_least(c, row["runner_id"], E.runner_versions.ENDS_LEFT_TURNS)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped runner_versions.at_least and attempt row
    ):
        # Judged now, by the sweep's own rules, not on its next 10-second pass. Only for a runner that ended the run's
        # processes before it reported: an older one may leave them alive, so its report keeps the sweep's pace. An error
        # here undoes only this step, and the sweep settles the run.
        with E.isolated(c, "settle_interrupted", aid):
            self.auto_reconcile(c, attempt_id=aid)
    if voice_closed:
        return E.CH.CLOSED_COMPLETION.copy()
    return {  # pyright: ignore[reportUnknownVariableType] - untyped attempt row from Execution.attempt
        **({"burst_complete": True} if burst else {}),
        "attempt_id": aid,
        "outcome": body.outcome,
        "message": E.runner_wire.message(  # pyright: ignore[reportUnknownMemberType] - untyped runner_wire.message
            c,
            reply,
            as_read=True,
            who=E.Identity("bot:" + row["bot_id"], "bot", attempt_id=aid),  # pyright: ignore[reportUnknownArgumentType] - untyped attempt row from Execution.attempt
            auth=self.auth,  # pyright: ignore[reportUnknownArgumentType] - untyped Execution.auth
        ),
    }


def account_failure(self: "Execution", c: Any, row: Any, body: Any, aid: Any, conv: Any, failure: Any, counts: Any):
    """What a finished run means for the bot's next ones (backend/run_failures.py): a run that completed starts the
    count over; a failure within a minute of starting makes the bot wait, and holds it after five in a row; a
    prompt too large to send makes the next run compact its session first, and only a second one in a row starts a fresh
    session. A Stop, a usage limit, a busy model, a
    yield, a Gateway outage and a requeued plan sign-in refusal (`counts` False) are none of that."""
    from . import execution as E

    too_long = body.outcome == "failed" and counts and failure == E.run_failures.PROMPT_TOO_LONG
    if not too_long:
        E.run_failures.compact_settle(c, aid, body.outcome == "completed")  # pyright: ignore[reportUnknownMemberType] - untyped run_failures.compact_settle
    if body.outcome == "completed":
        E.run_failures.reset(c, row["bot_id"])  # pyright: ignore[reportUnknownMemberType] - untyped run_failures.reset
        return
    if body.outcome != "failed" or not counts:
        return
    if too_long:
        E.run_failures.too_long(c, self.store.settings, row, conv["id"], aid)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped run_failures.too_long and Store.settings
    E.run_failures.failed(c, self.store.settings, row, body, aid)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] - untyped run_failures.failed and Store.settings
