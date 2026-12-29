# pyright: strict
"""The thread and the inputs of a running turn: the provider thread an attempt is on, notices folded behind a turn, what
a person sent meanwhile and how the runner acknowledges it, inputs a turn never took, and the runner's event batches.

These were methods of execution.Execution; the class keeps each as an attribute that is the same function, and
the code reaches execution's names through `_E()` at call time, so a test that patches `execution.<name>` or
`Execution.<name>` still reaches it.
"""

import json
from typing import Any, cast

from . import channel_hooks as CH  # standard library only, so this module still loads without execution

# What execution.Execution binds as its methods.
__all__ = [
    "record_thread",
    "fold_behind",
    "record_source_thread",
    "thread",
    "input_reply",
    "idle_inputs",
    "inputs",
    "release_filed",
    "release_undelivered",
    "acknowledge_input",
    "events",
]


def _E() -> Any:
    from . import execution

    return cast(Any, execution)


def job_message(c: Any, row: Any) -> Any:
    """The id of the message an attempt's job answers: joined on the row `Execution.attempt` gives, else read here."""
    if "job_message_id" in row.keys():
        return row["job_message_id"]
    job = c.execute("SELECT message_id FROM jobs WHERE id=?", (row["job_id"],)).fetchone()
    return job[0] if job else None


def record_thread(self: Any, c: Any, who: Any, row: Any, thread_id: Any):
    """The provider thread a running attempt is on: the run's, the bot's session under the model it ran, and the
    task's primary session. Returns the attempt's message id."""
    E = _E()
    source = E.source_continuation(c, row['job_id'])
    if source:
        if source['thread_id'] != thread_id:
            raise E.Problem('wrong_thread', 'This job must continue its saved provider session', 409)
        self.record_source_thread(c, row, source)
        return job_message(c, row)
    c.execute("UPDATE attempts SET thread_id=? WHERE id=?", (thread_id, row["id"]))
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

    config = cast(Any, follow)(c, row["bot_id"], json.loads(E.BS.one(c, row["bot_id"])[0]))
    runtime, model = E.providers.bot_choice(c, self.store.settings, config)
    if ran := E.task_models.handed_out(c, row["id"]):
        # Its thread is the task model's, kept under that model, never as the bot's own session.
        runtime, model = ran["runtime"], ran["model"]
    if not ran and E.ran_another_model(c, self.store.settings, row):
        # A turn leased before a model change started the old model's thread: it is not the new model's.
        runtime = row["handed_runtime"] or runtime
    else:
        c.execute(
            "INSERT INTO bot_sessions(bot,runtime,model,thread_id,runner_id,tokens_in,updated_at) "
            "VALUES(?,?,?,?,?,0,?) ON CONFLICT(bot,runtime,model) DO UPDATE SET "
            "thread_id=excluded.thread_id,runner_id=excluded.runner_id,updated_at=excluded.updated_at",
            (row["bot_id"], runtime, model, thread_id, who.runner_id, E.H.now()),
        )
    msg = job_message(c, row)
    # The task's session names the harness that really runs the turn: one the claim moved to the Gateway while
    # the bot's subscription is not signed in (models_preset.main_config) runs on the Gateway's, not the bot's own.
    handed_model = (E.gateway_connection.handed(c, row["id"]) or cast("dict[Any, Any]", {})).get("model")
    harness = E.models_preset.GATEWAY_RUNTIME if E.gateway_connection.is_tico(handed_model) else runtime
    E.H.task_session_started(c, row["bot_id"], row["lane"], msg, thread_id, harness)
    return msg


def fold_behind(c: Any, row: Any, aid: Any, msg: Any, task_id: Any, followed: Any, lane: Any):
    """A resumed run takes the work that queued behind it on its task while it was held (verdicts, subtask
    results, comments: the claim's fence, unfenced_sql, kept them back), so no separate turn waits after it to
    read them again (Dev 543). Each joins this turn as an input given in its prompt, already acknowledged, and its
    job settles with the turn (complete); a lane's other work, a command and a redirect keep their own turns."""
    E = _E()
    from . import threads

    rows = c.execute(
        "SELECT m.*,j.id AS job_id FROM jobs j JOIN messages m ON m.id=j.message_id "
        "JOIN conversations cv ON cv.id=m.conversation_id "
        "WHERE j.bot_id=? AND j.state='queued' AND j.held=0 AND j.redirect=0 AND j.id<>? AND j.slot IS NULL "
        "AND m.deleted_at IS NULL AND coalesce(json_extract(m.refs,'$.command'),0)!=1 "
        # A run for a thread's waiting notes carries them at its own claim, so it is never folded.
        f"AND coalesce(json_extract(m.refs,'$.wake'),'')<>'{threads.NOTE_WAKE}' "
        # Nor one waiting out its claim error, as the claim would not start it either.
        f"AND NOT {E.CLAIM_WAITING_SQL} AND {E.queued_task_sql()}=? ORDER BY m.rowid",
        (row["bot_id"], row["id"], E.H.now(), task_id),
    ).fetchall()
    lines, folded = cast("list[Any]", []), cast("list[Any]", [])
    for queued in rows:
        if not E.privacy.message_readable(c, "bot:" + row["bot_id"], queued):
            continue
        message = E.H.message(c, queued["id"])
        if not cast(Any, threads).still_addressed(c, message, "bot:" + row["bot_id"]):
            continue  # left queued: its own claim settles it
        if E.job_lane(c, row["bot_id"], followed, message, E.H.conversation(c, queued["conversation_id"])) != lane:
            continue
        prior = c.execute(
            "SELECT i.attempt_id,a.state FROM attempt_inputs i JOIN attempts a ON a.id=i.attempt_id "
            "WHERE i.message_id=?",
            (queued["id"],),
        ).fetchone()
        if prior and prior["state"] in ("leased", "running"):
            continue
        if prior and prior["attempt_id"] != aid:
            # As in inputs(): the run that already read this message keeps its tasks for privacy.
            E.privacy.record_moved_input(c, prior["attempt_id"], aid, queued)
        # An update then an insert, never an upsert: SQLite runs an upsert's triggers under its own conflict rule,
        # so the read index's INSERT OR IGNORE fails on a row the move's event just marked, and every claim does.
        c.execute(
            "UPDATE attempt_inputs SET attempt_id=?,acked_at=? WHERE message_id=?", (aid, E.H.now(), queued["id"])
        )
        c.execute("INSERT OR IGNORE INTO attempt_inputs VALUES(?,?,?)", (aid, queued["id"], E.H.now()))
        c.execute("INSERT OR IGNORE INTO attempt_conversations VALUES(?,?)", (aid, queued["conversation_id"]))
        E.thread_bot_digest.grant(c, aid, dict(queued))
        c.execute("UPDATE jobs SET state='input',attempt_id=? WHERE id=?", (aid, queued["job_id"]))
        E.H.mark_delivered(c, E.H.TICO_ACTOR, queued["id"])
        text = str(queued["body"] or "")
        # A Tico line reads by what made it ("Task update", "Stuck check"), never as Tico.
        who = (
            (E.SRC.message_source({}, dict(queued))["name"] or "System")
            if queued["sender_id"] == E.H.TICO_ACTOR
            else f"From {queued['sender_id']}"
        )
        lines.append(
            f"- {who} at {str(queued['created_at'])[11:16]} UTC:\n"
            + (text if len(text) <= E.FOLD_TEXT else text[: E.FOLD_TEXT] + "\u2026")
        )
        folded.append(queued["job_id"])
    if not folded:
        return msg
    E.H.event(c, E.H.TICO_ACTOR, "job.fold_behind", aid, {"job_id": row["id"], "jobs": folded})
    return {
        **msg,
        "body": msg["body"] + "\n\nQueued on this task while this run was held, now part of this "
        "turn (no separate run follows for them):\n" + "\n".join(lines),
    }


def record_source_thread(c: Any, row: Any, source: Any):
    # A fallback belongs to this job, not the primary bot/task session recorded at start.
    E = _E()
    c.execute(
        "UPDATE attempts SET thread_id=?,result=json_set(coalesce(result,'{}'),"
        "'$.source_running',json('true'),'$.source_pending',json('false'),"
        "'$.source_continuation',json(?)) WHERE id=?",
        (source['thread_id'], E.encode(source), row['id']),
    )


def thread(self: Any, c: Any, who: Any, aid: Any, body: Any):
    """A confirmed running provider session, persisted before work can need a lease continuation."""
    E = _E()
    row = self.attempt(c, who, aid)
    if row["state"] != "running":
        raise E.Problem("not_running", "This attempt is not running", 409)
    if body.source_pending or body.source_continuation:
        if body.source_pending:
            # The primary's thread is no proof of where the fallback is. Fence recovery before launching it.
            c.execute(
                "UPDATE attempts SET result=json_set(coalesce(result,'{}'),"
                "'$.source_pending',json('true'),'$.source_running',json('false'),"
                "'$.source_continuation',json('null')) WHERE id=?",
                (aid,),
            )
        else:
            source = body.source_continuation.model_dump()
            if source['thread_id'] != body.thread_id:
                raise E.Problem('wrong_thread', 'The saved provider session must match this thread', 409)
            self.record_source_thread(c, row, source)
    else:
        self.record_thread(c, who, row, body.thread_id)
    return {"thread_id": body.thread_id}


def input_reply(c: Any, attempt: Any):
    E = _E()
    aid = attempt["id"]
    rows = c.execute(
        "SELECT m.* FROM attempt_inputs i JOIN messages m ON m.id=i.message_id "
        "WHERE i.attempt_id=? AND i.acked_at IS NULL AND m.deleted_at IS NULL",
        (aid,),
    ).fetchall()
    return {
        "attempt_id": aid,
        "messages": E.runner_wire.messages(
            c,
            [
                E.H.message_view(c, row)
                for row in rows
                if E.privacy.message_readable(c, "bot:" + attempt["bot_id"], row, current=True)
            ],
            who=E.Identity("bot:" + attempt["bot_id"], "bot", attempt_id=aid),
        ),
    }


def idle_inputs(self: Any, c: Any, who: Any, aid: Any, *, voice: CH.VoicePhase = "ready"):
    """A poll with no eligible queued input, without restoring or changing an attempt."""
    return self.inputs(c, who, aid, if_idle=True, voice=voice)


def inputs(self: Any, c: Any, who: Any, aid: Any, *, if_idle: Any = False, voice: CH.VoicePhase = "ready"):
    """Add eligible queued work to a running turn when its runtime can steer.

    A follow-up in the turn's own conversation belongs to that turn. Across conversations,
    only a waited bot question may interrupt it because that has its own explicit answer
    channel. The runner calls this endpoint only for hosts that advertise steering support.
    Re-deliver until acknowledged; a crash remains uncertain, not a new turn.
    """
    E = _E()
    from . import threads

    attempt = self.attempt(c, who, aid, active=not if_idle, voice_control=True, reading=if_idle)
    if attempt["stop_requested_at"] and E.CH.calls().closed_attempt(c, aid):
        return {"messages": cast("list[Any]", []), "call_voice": {"closed": True}}
    if if_idle and (
        attempt["state"] != "running" or attempt["lease_until"] <= E.H.now() or not self.current_owner(c, who, attempt)
    ):
        return None
    if attempt["state"] != "running" or attempt["bot_id"] == E.relationship_runs.BOT:
        return {"messages": cast("list[Any]", [])}
    # A comment its author took back mid-turn (H.task_comment_delete) still started the turn: read its row,
    # whose words are already gone, so the turn keeps polling. Its follow-ups are read the normal way below.
    if "job_message_id" in attempt.keys() and "job_slot" in attempt.keys():
        job_row = {"message_id": attempt["job_message_id"], "slot": attempt["job_slot"]}
    else:
        job_row = c.execute("SELECT message_id,slot FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()
    origin = E.H.message(c, job_row["message_id"], include_deleted=True)
    ref = ((origin or cast("dict[Any, Any]", {})).get("refs") or cast("dict[Any, Any]", {})).get(
        "live_meeting"
    ) or cast("dict[Any, Any]", {})
    if origin and origin["sender_id"] == E.H.TICO_ACTOR and isinstance(ref, dict) and cast(Any, ref).get("voice_call"):
        if attempt["stop_requested_at"]:
            return {"messages": cast("list[Any]", []), "call_voice": {"closed": True}}
        return E.CH.calls().voice_inputs(c, attempt, ref["voice_call"], self.auth, phase=voice, if_idle=if_idle)
    if "make_page" in (origin.get("refs") or {}):
        return {"messages": cast("list[Any]", [])}
    if (
        origin
        and origin["sender_id"] == E.H.TICO_ACTOR
        and (origin.get("refs") or {}).get("wake") == "assistant_follow_up"
    ):
        return {"messages": cast("list[Any]", [])}
    if E.card_slot.of(job_row):
        return {"messages": cast("list[Any]", [])}  # a card slot's run carries its own job alone (backend/card_slot.py)
    # Most polls find nothing queued for the bot. Every condition here is one the candidates below must also meet, so
    # no row here means none there, and the poll skips the room, the task and the bot's settings.
    if not c.execute(
        "SELECT 1 FROM jobs WHERE bot_id=? AND state='queued' AND held=0 AND redirect=0 AND slot IS NULL LIMIT 1",
        (attempt["bot_id"],),
    ).fetchone():
        return self.input_reply(c, attempt)
    origin_task = E.work_task_id(origin, E.H.conversation(c, origin["conversation_id"]))
    # A task turn whose message stayed in the chat the task moved out of (H.give_task_room) also takes
    # follow-ups from the task's own room; the lane and privacy checks below apply to both.
    task_room = (
        (E.H.task_untagged(c, origin_task) or cast("dict[Any, Any]", {})).get("conversation_id")
        if origin_task and str(dict(attempt).get("lane") or "").startswith("task:")
        else None
    )
    taken = 0
    candidates = c.execute(
        "SELECT m.*,j.id AS job_id FROM jobs j JOIN messages m ON m.id=j.message_id "
        "JOIN conversations cv ON cv.id=m.conversation_id "
        "WHERE j.bot_id=? AND j.state='queued' AND coalesce(json_extract(m.refs,'$.command'),0)!=1 "
        # A card slot's job is never steered: it runs after (backend/card_slot.py).
        "AND j.slot IS NULL "
        # Queued, not steered: it goes in right after the turn (backend/delivery.py).
        "AND coalesce(json_extract(m.refs,'$.delivery'),'')<>'queue' "
        # A run for a thread's waiting notes carries them at its own claim, so it is never folded.
        f"AND coalesce(json_extract(m.refs,'$.wake'),'')<>'{threads.NOTE_WAKE}' "
        # A run a wake preset holds, or one waiting out its claim error, is not taken into a running turn until
        # its wait ends, as the claim would not start it either.
        f"AND j.held=0 AND NOT {E.CLAIM_WAITING_SQL} "
        # A bot limited to one task takes nothing else into a running turn either.
        f"AND {E.scoped_sql()} "
        f"AND {E.task_quarantine.free_sql(E.queued_task_sql())} "
        # A redirect replaces the turn being stopped, so it starts the next one instead.
        "AND j.redirect=0 AND (m.conversation_id=? OR m.conversation_id=? OR ((m.kind='ask' "
        "OR json_extract(m.refs,'$.needs_action')=1) AND m.wait_s>0 "
        "AND m.sender_id LIKE 'bot:%')) ORDER BY m.rowid",
        (attempt["bot_id"], E.H.now(), origin["conversation_id"], task_room),
    ).fetchall()
    if not candidates:
        return self.input_reply(c, attempt)
    from .shared_bots import follow  # pyright: ignore[reportUnknownVariableType] - untyped module

    followed = cast(Any, follow)(c, attempt["bot_id"], json.loads(E.BS.one(c, attempt["bot_id"])[0]))
    maintainer_origin: tuple[Any, Any, Any, Any, Any] | None = None
    if attempt["bot_id"] == E.H.FLEET_MAINTAINER:
        maintainer_task_id = E.work_task_id(origin)
        maintainer_task = E.H.task_untagged(c, maintainer_task_id) if maintainer_task_id else None
        maintainer_origin = (
            origin["id"],
            origin["conversation_id"],
            maintainer_task_id,
            maintainer_task,
            maintainer_task["requester_id"] if maintainer_task else origin["sender_id"],
        )
    read_at = c.total_changes
    for i, row in enumerate(candidates):
        # Ten at a time, counted after the filters below: older work queued for other lanes must
        # never hide this lane's follow-ups.
        if taken >= 10:
            break
        if i % E.PRIME_QUEUED == 0 and len(candidates) > 1 and c.total_changes == read_at:
            # Every poll of a running turn checks the whole backlog queued for its bot: a dozen reads per
            # message, a few times a second, unless the next ones are read together. Rows read before a write
            # here are never used to seed the cache.
            E.privacy.prime_queued(c, candidates[i : i + E.PRIME_QUEUED])
        if not E.privacy.message_readable(c, "bot:" + attempt["bot_id"], row):
            continue
        incoming_conversation = E.H.conversation(c, row["conversation_id"])
        incoming_message = E.H.message(c, row["id"])
        incoming_task = E.work_task_id(incoming_message, incoming_conversation)
        if incoming_task and incoming_task != origin_task and row["kind"] == "notice":
            continue  # a new task gets its own run, even in the same bot room
        if E.stage_wake(json.loads(row["refs"] or "{}")) and not E.stage_wake(origin.get("refs")):
            # A task's turn is never steered into a run something else started (a person's chat about it): read
            # there as news, it was answered and the run ended with the stage's work not begun (Nov 20: a
            # storyboard OK'd while the bot's machine woke, then a question). It starts its own run after this one.
            continue
        if E.job_lane(c, attempt["bot_id"], followed, incoming_message, incoming_conversation) != attempt["lane"]:
            continue  # another lane's work is that lane's turn, never folded into this one
        if E.privacy.private_tasks(c, set(E.privacy.message_tasks(c, row, include_run=False)) - {origin_task}):
            # Folding another task's private message into this run would make the run private
            # too, shutting out whoever started it. It waits queued and gets its own run.
            continue
        # After the checks above: this reads the thread and its root, and a poll passes over a whole backlog.
        if not cast(Any, threads).still_addressed(c, incoming_message, "bot:" + attempt["bot_id"]):
            continue  # left queued: its own claim settles it
        if maintainer_origin is not None:
            refs = json.loads(row["refs"] or "{}")
            origin_id, origin_conv_id, task_id, task, requester = maintainer_origin
            canceled = bool(task and task["status"] == "closed" and refs.get("task") == task_id)
            # The person's next message in the chat this run answers is the same ask, carried on ("add it to
            # engineering"): it joins the run rather than queueing behind it.
            same_chat = (
                not task and row["conversation_id"] == origin_conv_id and row["kind"] == "say" and not refs.get("task")
            )
            related = (
                same_chat
                or row["in_reply_to"] == origin_id
                or refs.get("turn_id") == aid
                or (task and task.get("request_id") and row["in_reply_to"] == task["request_id"])
                or row["kind"] in ("answer", "steer")
                or refs.get("credential_saved")
            )
            if (
                str(row["sender_id"]).startswith("human:")
                and (row["sender_id"] != requester or not related)
                or row["kind"] == "notice"
                and not canceled
            ):
                continue
        # A message keeps one attempt_inputs row (message_id is the key). Its job being queued
        # again means a finished run handed it back on purpose (a requeued or deferred turn, a
        # resumed review), so that old row moves to this run, unacknowledged, and is delivered
        # here once. A row still held by another live run is left alone, and one already on
        # this run keeps its acknowledgement so it is not delivered twice.
        prior = c.execute(
            "SELECT i.attempt_id,a.state FROM attempt_inputs i "
            "LEFT JOIN attempts a ON a.id=i.attempt_id WHERE i.message_id=?",
            (row["id"],),
        ).fetchone()
        if prior and prior["attempt_id"] != aid and prior["state"] in ("leased", "running"):
            continue
        if if_idle:
            # This poll would take an input: that is the write transaction's to do. Until then a poll whose
            # queued work all waits for other runs or lanes answers here, without the write lock.
            return None
        # Take the job by its id, and only while it is still queued: a job another run claimed after the read above
        # is that run's, and this one must not rewrite it (formal/ExecutionSteerAndClaim.tla, NoLiveJobClobber).
        if not c.execute(
            "UPDATE jobs SET state='input',attempt_id=? WHERE id=? AND state='queued'", (aid, row["job_id"])
        ).rowcount:
            continue
        if prior and prior["attempt_id"] != aid:
            # The earlier run did read this message, so it keeps the message's tasks for
            # privacy (attempt_tasks reads this event) once the row is no longer its own.
            E.privacy.record_moved_input(c, prior["attempt_id"], aid, row)
        # Not an upsert, as in fold_behind: its triggers would fail on the read index row the move just marked.
        c.execute(
            "UPDATE attempt_inputs SET acked_at=CASE WHEN attempt_id=? THEN acked_at END,attempt_id=? "
            "WHERE message_id=?",
            (aid, aid, row["id"]),
        )
        c.execute("INSERT OR IGNORE INTO attempt_inputs VALUES(?,?,NULL)", (aid, row["id"]))
        c.execute("INSERT OR IGNORE INTO attempt_conversations VALUES(?,?)", (aid, row["conversation_id"]))
        E.thread_bot_digest.grant(c, aid, dict(row))
        E.bot_stops.clear_claim(c, row["job_id"], "Its held run went into a running turn.")
        taken += 1
    # `attempt_id` lets the response check read these as the bot, as for the turn itself:
    # each message was just checked readable by the bot, and a private task's message is
    # never readable by the computer's own identity.
    return self.input_reply(c, attempt)


def release_undelivered(self: Any, c: Any, aid: Any, ids: Any):
    """Put inputs the runner says it never gave the runtime back in the queue, before anything below
    settles this run's inputs with its outcome (a goal control's "completed" would mark them answered,
    a failure "uncertain"). Only this run's own unacknowledged inputs: an acknowledged one did reach
    the runtime. Its input row goes too, so the reply does not list it as answered and the next poll
    or claim treats it as new."""
    E = _E()
    for mid in dict.fromkeys(ids or ()):
        if not c.execute(
            "SELECT 1 FROM attempt_inputs WHERE attempt_id=? AND message_id=? AND acked_at IS NULL", (aid, mid)
        ).fetchone():
            continue
        c.execute("DELETE FROM attempt_inputs WHERE attempt_id=? AND message_id=?", (aid, mid))
        if c.execute("SELECT 1 FROM messages WHERE id=? AND deleted_at IS NOT NULL", (mid,)).fetchone():
            # Taken back before the runtime saw it: nothing is left to run, as H.task_comment_delete
            # cancels a queued one.
            c.execute(
                "UPDATE jobs SET state='canceled',attempt_id=NULL WHERE message_id=? AND attempt_id=?", (mid, aid)
            )
            continue
        ended = E._ended_work(c, mid)
        job = (
            c.execute(
                "SELECT id,bot_id,attempt_id,message_id FROM jobs WHERE message_id=? AND attempt_id=?", (mid, aid)
            ).fetchone()
            if ended
            else None
        )
        if ended and job:
            # Its task was closed while this input waited (end_task_work): it does not run again.
            E.suppress_notice(c, dict(job), ended[0], f"Its task was {E.H.TASK_ENDED[ended[1]]}.")
            c.execute("UPDATE jobs SET attempt_id=NULL WHERE id=?", (job["id"],))
            continue
        c.execute("UPDATE jobs SET state='queued',attempt_id=NULL WHERE message_id=? AND attempt_id=?", (mid, aid))
        E.H.event(c, E.H.TICO_ACTOR, "job.input_returned", aid, {"message_id": mid})


def release_filed(self: Any, c: Any, aid: Any, ids: Any):
    """`release_undelivered` for a late result that is only filed: its runner may no longer speak for the bot (moved to
    another computer meanwhile), but nobody else can say the message was never read. Only an input the lapse left
    uncertain on this run and nobody has decided: one a later run took, or a review settled, stays as it is."""
    held = [
        mid
        for mid in dict.fromkeys(ids or ())
        if c.execute(
            "SELECT 1 FROM jobs j WHERE j.message_id=? AND j.attempt_id=? AND j.state='uncertain' AND NOT EXISTS"
            "(SELECT 1 FROM job_recovery r WHERE r.job_id=j.id AND r.attempt_id=j.attempt_id)",
            (mid, aid),
        ).fetchone()
    ]
    self.release_undelivered(c, aid, held)


def acknowledge_input(self: Any, c: Any, who: Any, aid: Any, mid: Any):
    E = _E()
    self.attempt(c, who, aid)
    row = c.execute("SELECT * FROM attempt_inputs WHERE attempt_id=? AND message_id=?", (aid, mid)).fetchone()
    if not row:
        raise E.Problem("not_found", "This input is not assigned to this execution", 404)
    c.execute(
        "UPDATE attempt_inputs SET acked_at=coalesce(acked_at,?) WHERE attempt_id=? AND message_id=?",
        (E.H.now(), aid, mid),
    )
    E.H.mark_delivered(c, E.H.TICO_ACTOR, mid)
    return {"acknowledged": True}


def events(self: Any, c: Any, who: Any, aid: Any, body: Any):
    # Late output is archived with its historical attempt, never applied to current work.
    E = _E()
    row = self.attempt(c, who, aid, active=False, voice_control=True)
    if row["stop_requested_at"] and E.CH.calls().closed_attempt(c, aid):
        return {"ack_seq": max(row["last_seq"], body.events[-1].seq), "historical": True}
    from . import counsel

    revoked = row["bot_id"] == E.H.RULES_OWNER and cast(Any, counsel).revoked_page_run(c, aid)
    seq = row["last_seq"]
    # Fetch only the sequences in this bounded request, not the attempt's output history. No stored event is past
    # last_seq (both are written below, in one transaction), so a batch wholly past it has nothing to fetch.
    existing_events: dict[Any, Any] = {}
    if any(event.seq <= seq for event in body.events):
        existing_events = {
            r["seq"]: (r["kind"], r["payload"])
            for r in c.execute(
                "SELECT seq,kind,payload FROM attempt_events WHERE attempt_id=? AND seq IN ("
                + ",".join("?" * len(body.events))
                + ")",
                (aid, *(event.seq for event in body.events)),
            )
        }
    inserts, goals, briefs, voice_events = (
        cast("list[Any]", []),
        cast("list[Any]", []),
        cast("list[Any]", []),
        cast("list[Any]", []),
    )
    last_event = None
    now = E.H.now()
    for event in body.events:
        clean = {"text": counsel.REMOVED_PAGE} if revoked else event.payload
        payload = E.encode(clean)
        existing = existing_events.get(event.seq)
        if existing:
            if existing != (event.kind, payload):
                raise E.Problem("event_conflict", "An event sequence was reused with different content", 409)
            continue
        if event.seq != seq + 1:
            raise E.Problem("event_gap", f"Expected event {seq + 1}", 409)
        if row["state"] in ("completed", "failed", "interrupted"):
            raise E.Problem("terminal", "Cannot append new output to a completed attempt", 409)
        existing_events[event.seq] = (event.kind, payload)
        inserts.append((aid, event.seq, event.kind, payload, now))
        briefs.append((event.seq, event.kind, payload, clean))
        last_event = (event.kind, clean)
        if not revoked and event.kind == "goal" and row["lease_until"] > now and row["state"] != "expired":
            goals.append(event.payload)
        if not revoked and isinstance(clean.get("voice_turn"), str):
            voice_events.append((event.kind, clean))
        seq = event.seq
    if (
        voice_events
        and row["state"] == "running"
        and row["lease_until"] > now
        and not row["stop_requested_at"]
        and self.current_owner(c, who, row)
    ):
        origin = E.H.message(c, row["message_id"], include_deleted=True)
        if origin and origin["sender_id"] == E.H.TICO_ACTOR:
            E.CH.calls().voice_output(c, row, origin, voice_events)
    if inserts:
        c.executemany("INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES(?,?,?,?,?)", inserts)
        # A big output's few fields the status line reads, so it never decodes the output (backend/step_briefs.py).
        E.step_briefs.record(c, aid, briefs)
    # Managed workers report waits through start-place. Their delayed status stream cannot revoke a grant; a legacy
    # worker's event clears the wait it reported before.
    if row["state"] == "leased" and row["lease_until"] > now and not E.start_places.managed(c, aid):
        c.execute("UPDATE start_places SET wait_reason='',waiting_since=NULL WHERE attempt_id=? AND managed=0", (aid,))
    if last_event is not None:
        from . import run_diagnostics

        cast(Any, run_diagnostics).touch(c, aid, *last_event)
    for payload in goals:
        from .chat_goals import report  # pyright: ignore[reportUnknownVariableType] - untyped module

        cast(Any, report)(c, row, payload)
    if seq != row["last_seq"]:  # a batch sent again changes nothing, so it writes no page
        c.execute("UPDATE attempts SET last_seq=? WHERE id=?", (seq, aid))
    return {"ack_seq": seq, "historical": row["lease_until"] <= E.H.now() or row["state"] == "expired"}
