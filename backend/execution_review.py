# pyright: strict
"""Interrupted work as it is reviewed and reconciled: who may review a bot's stopped runs, the review list, a person's
or Agent Ops' decision, runs held because they cannot run or cannot be read, released limits and deploy drains, the
automatic reconcile, and the notes and hand-offs to the maintainer and the operator.

These were methods of execution.Execution; the class keeps each as an attribute that is the same function, and
the code reaches execution's names through `_E()` at call time, so a test that patches `execution.<name>` or
`Execution.<name>` still reaches it.
"""

import json
from typing import Any, cast

from .plain_time import day_time

# What execution.Execution binds as its methods.
__all__ = [
    "reviewer",
    "review_jobs",
    "reconcile_job",
    "run_now_held",
    "_finish_recovery_review",
    "_decide",
    "hold_unrunnable",
    "drop_unreadable",
    "release_limits",
    "release_deploy_drains",
    "auto_reconcile",
    "_update_choice",
    "_held_resumed",
    "_held_choice",
    "_cut_off_note",
    "_covered",
    "_say_settled",
    "_hand_to_maintainer",
    "_operator",
    "_hand_to_operator",
    "_tell_maintainer",
]


def _E() -> Any:
    from . import execution

    return cast(Any, execution)


def reviewer(self: Any, c: Any, who: Any, bot: Any):
    """The bot's operator, or Agent Ops. A stopped run is recovered by Agent Ops,
    not by a person filling in a review form; Agent Ops' note and decision are audited like theirs."""
    return who.actor == "bot:botops" or self.auth.operator(c, who, bot)


def review_jobs(self: Any, c: Any, who: Any, bot: Any):
    E = _E()
    bot = (E.H.resolve_bot(c, bot) or cast("dict[Any, Any]", {})).get("id", bot)
    if not self.reviewer(c, who, bot):
        raise E.Problem("forbidden", "Only this bot's operator can review interrupted work", 403)
    jobs = cast("list[Any]", [])
    for row in c.execute(
        "SELECT j.*, r.decision AS pending_decision FROM jobs j "
        "LEFT JOIN job_recovery r ON r.job_id=j.id AND r.attempt_id=j.attempt_id "
        "WHERE j.bot_id=? AND j.state='uncertain' ORDER BY j.created_at",
        (bot,),
    ):
        message = E.H.message(c, row['message_id'])
        # A deleted source message still lists its run, without words, rather than failing the whole review list.
        conv = E.H.conversation(c, message['conversation_id']) if message else None
        # The operator and Agent Ops (reviewer) must be able to list and unblock the bot whatever it was doing. That is
        # not a way into a person's conversation: a run they may not read is reconcilable but arrives without its
        # words (readable false; no request, output, tool calls or task), as reconcile_job already allows.
        readable = bool(
            message
            and conv
            and self.readable(c, who, conv)
            and E.privacy.message_readable(c, E.privacy.actor(who), message)
            and (not row['attempt_id'] or E.privacy.attempt_readable(c, E.privacy.actor(who), row['attempt_id']))
        )
        task = (
            E.H.task(c, E.H.message_task_id(message, conv)) if message and E.H.message_task_id(message, conv) else None
        )
        attempt = c.execute(
            "SELECT id,state,created_at,started_at,finished_at,final_text FROM attempts WHERE id=?",
            (row['attempt_id'],),
        ).fetchone()
        events = c.execute(
            "SELECT seq,kind,payload FROM attempt_events WHERE attempt_id=? ORDER BY seq DESC LIMIT 50",
            (row['attempt_id'],),
        ).fetchall()
        output = [
            {'seq': e['seq'], 'kind': e['kind'], 'text': str(json.loads(e['payload']).get('text', ''))[:4000]}
            for e in reversed(events)
        ]
        facts = E.retry_facts(
            c, row, attempt['started_at'] if attempt else None, attempt['finished_at'] if attempt else None
        )
        if E.quiet_source_wait(c, row, facts):
            # A safe second computer loss waits for the source, not a person's effects decision.
            continue
        calls, acted = facts['calls'], facts['acted']
        # `stopped` is what the review card leads with (ui/app/settings.ts executionReview), by the same rule the
        # sweep retries by: only a run `auto_reconcile` would call safe, on its first start, is 'read'.
        if facts['fallback_unknown']:
            stopped = 'unknown'
            reason = 'Agent Ops must review this interrupted fallback: its output or effects cannot be ruled out.'
        elif facts['timeout']:
            named = ', '.join(
                [
                    *facts['outside'],
                    *(['used OK (' + ', '.join(facts['ok_kinds']) + ')'] if facts['consumed'] else []),
                ]
            )
            stopped = 'changed' if named else 'twice' if facts['limit_cuts'] >= 2 else 'timeout'
            reason = (
                'The job was cut by the run time limit twice in a row; review it before continuing.'
                if facts['limit_cuts'] >= 2
                else 'The run reached its time limit.'
            )
            if named:
                reason += f' It recorded {named}; check this outside action before resuming.'
        elif facts['died'] and facts['deaths'] >= 2:
            stopped = 'twice'
            reason = (
                f"The run was cut off twice in a row ({facts['died']}). Check what is already done before "
                "running it again."
            )
        elif facts['restart'] and (facts['outside'] or facts['consumed']):
            stopped = 'changed'
            named = ', '.join(
                [
                    *facts['outside'],
                    *(['used OK (' + ', '.join(facts['ok_kinds']) + ')'] if facts['consumed'] else []),
                ]
            )
            reason = (
                f"{E.restart_cause(facts)} after the run recorded {named}; check this outside action before resuming."
            )
        elif facts['restart'] and facts['starts'] <= 1 and not facts['acted']:
            stopped = 'read'
            reason = f"{E.restart_cause(facts)}; no used OK or named irreversible outside action holds this run."
        elif facts['restart'] and facts['starts'] <= 1:
            # Safe to resume, but the run did reach tools that can change things: the card must
            # never say it only read (ui/app/settings.ts renders each bucket's own words).
            stopped = 'restarted'
            reason = (
                f"{E.restart_cause(facts)}; no used OK or named irreversible outside "
                "action holds this run, but it had started tools that can change things, so check what "
                "already happened before running it again."
            )
        elif facts['restart'] and facts['starts'] > 1:
            stopped = 'twice'
            reason = "The run stopped the same way more than once, so Tico won't run it again."
        elif acted:
            stopped = 'changed'
            reason = (
                f"The run stopped after using a tool that can change things ({', '.join(acted)}). Tico "
                "cannot tell whether it finished, so retrying automatically could repeat the action."
            )
        elif facts['consumed']:
            stopped = 'changed'
            reason = (
                "The run stopped after using an OK. Tico cannot tell whether the OK'd action "
                "finished, so retrying automatically could repeat it."
            )
        elif not facts['reported']:
            stopped = 'unknown'
            reason = (
                "The run stopped before it returned an answer. Its runner did not record "
                "enough detail for Tico to prove that retrying automatically is safe."
            )
        elif facts['starts'] > 1:
            stopped = 'twice'
            reason = "The run stopped the same way more than once, so Tico won't run it again."
        else:
            stopped = 'read'
            reason = (
                "The run stopped after only reading, so trying it again repeats nothing."
                if calls
                else "The run stopped before it used any tool, so trying it again repeats nothing."
            )
        wait = c.execute(
            "SELECT action,detail FROM events WHERE target=? AND action IN "
            "('job.recovery_wait','job.recovery_ready','job.held') ORDER BY rowid DESC LIMIT 1",
            (row['attempt_id'],),
        ).fetchone()
        if wait:
            owner = 'Agent Ops' if wait['action'] == 'job.held' else 'Tico'
            reason += ' ' + owner + ' owns recovery. ' + json.loads(wait['detail']).get('reason', '')
        if readable and (limit := E.login_holds.fallback_reset_notice(c, row['attempt_id'])):
            reason += f" Provider limit: {limit['notice']}. Quota reset ~{limit['reset'][11:16]} UTC"
            reason += f" on {limit['reset'][:10]}."
        jobs.append(
            {
                'id': row['id'],
                'attempt_id': row['attempt_id'],
                'readable': readable,
                'task': {
                    'id': task['id'],
                    'title': task['title'],
                    'status': task['status'],
                    'owner_id': task['owner_id'],
                    'owner_name': E.owner_name(c, task['owner_id']),
                }
                if task and readable
                else None,
                'request': message['body'] if readable else '',
                'run': {
                    **dict(attempt),
                    'state': E.runs.state(attempt['state']),
                    **({} if readable else {'final_text': ''}),
                }
                if attempt
                else None,
                'output': output if readable else [],
                'tools': calls if readable else [],
                'reason': reason,
                # `acted` names tools only, as `reason` always has, so a reader of none of the run's words
                # still sees why it is held.
                'stopped': stopped,
                'acted': acted,
                'pending_decision': {'decision': row['pending_decision']} if row['pending_decision'] else None,
            }
        )
    return {'jobs': jobs}


def reconcile_job(self: Any, c: Any, who: Any, job_id: Any, body: Any):
    E = _E()
    row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row or not self.reviewer(c, who, row['bot_id']):
        raise E.Problem("forbidden", "Only this bot's operator or Agent Ops can review interrupted work", 403)
    if not body.acknowledge_uncertain_effects or row['state'] != 'uncertain' or row['attempt_id'] != body.run_id:
        raise E.Problem("uncertain", "This run changed or its external effects have not been reviewed", 409)
    # A deferred choice keeps the job uncertain; state alone cannot fence another open dialog. Tico's own saved
    # choice for an update cut gives way to a person's.
    if c.execute(
        "SELECT 1 FROM job_recovery WHERE job_id=? AND attempt_id=? AND actor<>?",
        (job_id, body.run_id, E.H.TICO_ACTOR),
    ).fetchone():
        raise E.Problem("uncertain", "A choice is already saved for this run. Refresh to see it.", 409)
    note = body.note.strip()
    if len(note) < 20:
        raise E.Problem("review_note", "Describe completed work and what should happen next", 422)
    # Save the operator's choice now, but keep the hold until the lane is idle. The recovery record also
    # fences a late answer from the stopped run while the scheduler waits to apply the choice.
    busy = c.execute(
        "SELECT 1 FROM attempts WHERE bot_id=? AND state IN ('leased','running') AND lane="
        "coalesce((SELECT lane FROM attempts WHERE id=?),'main')",
        (row['bot_id'], row['attempt_id']),
    ).fetchone()
    result = self._decide(c, row, body.run_id, body.decision, note, who.actor, deferred=bool(busy))
    return result


def run_now_held(self: Any, c: Any, who: Any, task: Any):
    """Run now on a bot's task whose run stopped partway and waits for a choice: pressing it is the choice. The
    operator or Agent Ops who pressed it runs that run again, accepting it may repeat what it already did, so the task's
    work is not left fenced behind it (unfenced_sql) while Run now answers that a run is already waiting. A choice a
    person already saved stands. How many runs it resumed; a Problem that says who decides when the caller may not."""
    E = _E()
    bot = E.H.actor_id(task['owner_id'])
    rows = c.execute(
        "SELECT j.*, a.started_at, a.finished_at FROM jobs j JOIN messages m ON m.id=j.message_id "
        "JOIN conversations cv ON cv.id=m.conversation_id LEFT JOIN attempts a ON a.id=j.attempt_id "
        f"WHERE j.bot_id=? AND j.state='uncertain' AND j.attempt_id IS NOT NULL AND {E.H.MESSAGE_TASK_SQL}=? "
        "AND NOT EXISTS(SELECT 1 FROM job_recovery r WHERE r.job_id=j.id AND r.attempt_id=j.attempt_id "
        "AND r.actor<>?) ORDER BY j.created_at",
        (bot, task['id'], E.H.TICO_ACTOR),
    ).fetchall()
    if not rows:
        return 0
    if not self.reviewer(c, who, bot):
        raise E.Problem(
            "held", "Its last run stopped partway. Its operator or Agent Ops decides whether to run it again.", 409
        )
    by = E.owner_name(c, who.actor) or who.actor
    for row in rows:
        facts = E.retry_facts(c, row, row['started_at'], row['finished_at'])
        busy = c.execute(
            "SELECT 1 FROM attempts WHERE bot_id=? AND state IN ('leased','running') AND lane="
            "coalesce((SELECT lane FROM attempts WHERE id=?),'main')",
            (bot, row['attempt_id']),
        ).fetchone()
        note = self._cut_off_note(row, facts, by=by)
        self._decide(c, row, row['attempt_id'], 'resume', note, who.actor, deferred=bool(busy), cause='run_now')
    return len(rows)


def _finish_recovery_review(self: Any, c: Any, bot: Any):
    """The review owns saving choices, not waiting for their lanes to become idle."""
    E = _E()
    # Reviewing ends when the choices are durably saved, even if their lane is still busy.
    if not c.execute(
        "SELECT 1 FROM jobs j WHERE j.bot_id=? AND j.state='uncertain' AND NOT EXISTS "
        "(SELECT 1 FROM job_recovery r WHERE r.job_id=j.id AND r.attempt_id=j.attempt_id)",
        (bot,),
    ).fetchone():
        found = E.H.bot(c, bot) or cast("dict[Any, Any]", {})
        slug = found.get('slug') or bot
        maintainer = E.H.bot_actor(E.H.FLEET_MAINTAINER)
        reviews = list(E.H.bot_review_tasks(c, bot, maintainer, E.H.HELD_REVIEW_TITLE, slug))
        # A private held run's review went to its operator (`_hand_to_operator`): it ends with the choices too.
        operator = self._operator(c, bot)
        if operator:
            named = found.get('display_name') or slug
            reviews += E.H.bot_review_tasks(c, bot, operator, E.H.HELD_OPERATOR_REVIEW_TITLE, named)
        for task in reviews:
            E.H.attempt(
                c,
                E.H.task_done,
                E.H.TICO_ACTOR,
                task['id'],
                'Recovery decisions saved. Tico applies deferred choices when the lane frees.',
            )


def _decide(
    self: Any,
    c: Any,
    row: Any,
    attempt_id: Any,
    decision: Any,
    note: Any,
    actor: Any,
    *,
    action: Any = 'job.reconcile',
    shown: Any = None,
    deferred: Any = False,
    saved: Any = False,
    cause: Any = None,
    fresh_session: Any = False,
):
    """Record one decision on an uncertain job: resume queues it again, dismiss releases it. `shown` is the
    line people read when the note itself is written to the bot. A deferred choice stays held until its lane is idle.
    `cause` names what stopped the run in the event ('update': the update cuts UPDATE_RESUMES counts)."""
    E = _E()
    job_id = row['id']
    if decision == 'resume':
        E.compute_pool.check_recovery(c, attempt_id, fresh_session=fresh_session)
    state = 'uncertain' if deferred else 'queued' if decision == 'resume' else 'canceled'
    if not saved:
        # A deferred choice applied once its lane is idle keeps the time it was made: that is when it was decided.
        c.execute(
            "INSERT INTO job_recovery VALUES(?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET "
            "created_at=CASE WHEN job_recovery.attempt_id=excluded.attempt_id AND "
            "job_recovery.decision=excluded.decision AND job_recovery.actor=excluded.actor "
            "THEN job_recovery.created_at ELSE excluded.created_at END,"
            "attempt_id=excluded.attempt_id,decision=excluded.decision,note=excluded.note,"
            "actor=excluded.actor",
            (job_id, attempt_id, decision, note, actor, E.H.now()),
        )
    if decision == 'dismiss' and not deferred:
        c.execute(
            "UPDATE messages SET delivered_at=coalesce(delivered_at,?) WHERE id=?", (E.H.now(), row['message_id'])
        )
    c.execute("UPDATE jobs SET state=? WHERE id=?", (state, job_id))
    if state == 'canceled':
        E.bot_stops.clear_claim(c, job_id, "Its run was dismissed.")
    if not deferred:
        # The uncertain run is settled: what its claim handed it for the Gateway (kept past its lapse) goes.
        E.gateway_connection.forget(c, attempt_id)
    E.H.event(
        c,
        actor,
        action,
        job_id,
        {
            'attempt_id': attempt_id,
            'decision': decision,
            'note': note,
            **({'deferred': True} if deferred else {}),
            **({'cause': cause} if cause else {}),
            **({'shown': shown} if shown else {}),
        },
    )
    self._finish_recovery_review(c, row['bot_id'])
    if not c.execute("SELECT 1 FROM jobs WHERE bot_id=? AND state='uncertain'", (row['bot_id'],)).fetchone():
        E.settle_status(c, row['bot_id'], 'idle', 'Stopped run reviewed')
    return {'job_id': job_id, 'state': state, **({'deferred': True} if deferred else {})}


def hold_unrunnable(self: Any, c: Any):
    """Keep one queued notice per conversation for a bot no machine runs.

    A bot with no assignment never claims anything, so every routine occurrence and digest
    for it only lengthens a queue: a bot created before its
    repository existed can have dozens of hourly jobs a day later. The newest stays
    queued for the machine that eventually takes it on, and the older ones are canceled;
    their messages stay unread in the bot's inbox and conversation, so nothing is lost.
    """
    E = _E()
    newest, held = {}, cast("list[Any]", [])
    for row in c.execute(
        # From the unassigned bots to their queued jobs (jobs_queue), not from every message.
        "SELECT j.id,j.bot_id,j.message_id FROM bots b CROSS JOIN jobs j CROSS JOIN messages m "
        "WHERE NOT EXISTS(SELECT 1 FROM assignments a WHERE a.bot=b.id) "
        "AND j.bot_id=b.id AND j.state='queued' AND m.id=j.message_id AND m.kind='notice' "
        "ORDER BY j.created_at DESC, j.id DESC"
    ).fetchall():
        with E.isolated(c, "hold_unrunnable", row["id"]):
            # A chat room carries notices for many tasks: one kept per task, not per room.
            msg = E.H.message(c, row["message_id"])
            key = (
                row["bot_id"],
                msg["conversation_id"],
                E.H.message_task_id(msg, E.H.conversation(c, msg["conversation_id"])),
            )
            if key in newest:
                held.append(row["id"])
            else:
                newest[key] = row["id"]
    for job_id in held:
        with E.isolated(c, "hold_unrunnable", job_id):
            c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (job_id,))
            E.H.event(
                c,
                E.H.TICO_ACTOR,
                "job.suppress",
                job_id,
                {"reason": "Bot has no machine; a newer notice about the same task stays queued"},
            )
    # An archived bot never runs again: its queued jobs only sit there. The
    # messages stay in its conversations; the job is let go.
    for row in c.execute(
        "SELECT j.id FROM jobs j JOIN bots b ON b.id=j.bot_id WHERE j.state='queued' AND b.state='archived'"
    ).fetchall():
        with E.isolated(c, "hold_unrunnable", row["id"]):
            c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (row["id"],))
            E.H.event(c, E.H.TICO_ACTOR, "job.suppress", row["id"], {"reason": "Bot is archived"})
            held.append(row["id"])
    # A check its model's usage limit held, whose task is done or closed, would go on retrying after
    # every reset and run once on a finished task: its owner's queued turns on it are let go. A person's message
    # stays queued, and so does a check handed to another bot: it is that bot's ordinary task (H.check_model).
    # From the held checks (check_models.hold) to their owner's queue (jobs_queue).
    for row in c.execute(
        "SELECT j.id,t.id AS task_id,t.status FROM registry_metadata r "
        "JOIN tasks t ON t.id=substr(r.key,15) "
        "JOIN task_check_models k ON k.task_id=t.id AND k.created_by=t.owner_id "
        "CROSS JOIN jobs j CROSS JOIN messages m JOIN conversations cv ON cv.id=m.conversation_id "
        "WHERE r.key>='check-limited:' AND r.key<'check-limited;' "
        f"AND t.status NOT IN ({','.join('?' * len(E.H.ACTIVE_STATUSES))}) "
        "AND t.owner_id LIKE 'bot:%' AND j.bot_id=substr(t.owner_id,5) AND j.state='queued' "
        "AND m.id=j.message_id AND NOT " + E.H.in_person_name_sql() + " "
        f"AND {E.H.MESSAGE_TASK_SQL}=t.id",
        E.H.ACTIVE_STATUSES,
    ).fetchall():
        with E.isolated(c, "hold_unrunnable", row["id"]):
            c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (row["id"],))
            E.H.event(
                c,
                E.H.TICO_ACTOR,
                "job.suppress",
                row["id"],
                {
                    "reason": f"Check task is {row['status']}: its turn held by a usage limit is let go",
                    "task_id": row["task_id"],
                },
            )
            held.append(row["id"])
    return held


def drop_unreadable(self: Any, c: Any, job_ids: Any = None):
    """Cancel every queued job whose message its bot may no longer read: a private task it was taken off, say.

    The claim passes over such a job for good (job_refusal's "unreadable"), so it would sit queued forever,
    never claimed or expired, and age Health's queue_idle. The bot never read the message, so nothing it was
    owed is lost; the message itself stays where it is. Held jobs too: a wake preset's release or a drain's end
    would only hand the claim the same unreadable message. Runs from the scheduler, once a minute."""
    E = _E()
    dropped = cast("list[Any]", [])
    # From the bots to their queued jobs (jobs_queue), not from every job ever run.
    for row in c.execute(
        "SELECT j.id,j.bot_id,j.message_id FROM bots b CROSS JOIN jobs j "
        "WHERE j.bot_id=b.id AND j.state='queued'"
        + (" AND j.id IN (" + ",".join("?" * len(job_ids)) + ")" if job_ids else "")
        + " ORDER BY j.created_at,j.id",
        job_ids or (),
    ).fetchall():
        with E.isolated(c, "drop_unreadable", row["id"]):
            # job_refusal's own check, with its arguments.
            msg = E.H.message(c, row["message_id"])
            if E.job_message_readable(c, row["bot_id"], msg):
                continue
            c.execute("UPDATE jobs SET state='canceled' WHERE id=? AND state='queued'", (row["id"],))
            from . import threads

            cast(Any, threads).replace_note_wake(c, msg, "bot:" + row["bot_id"])
            if (
                msg
                and msg.get("sender_id") == E.H.TICO_ACTOR
                and (E.H._json(msg.get("refs"), {}) or {}).get("wake") == "assistant_follow_up"
            ):
                from . import task_effects

                task_effects.fallback_follow_up(c, msg, E.H.conversation(c, msg["conversation_id"]))
            E.H.event(c, E.H.TICO_ACTOR, "job.suppress", row["id"], {"reason": "unreadable"})
            dropped.append(row["id"])
    return dropped


def release_limits(self: Any, c: Any):
    """Runs from the scheduler's tick: lift each usage limit whose hold has passed."""
    E = _E()
    E.release_limits(c, self.store.settings)


def release_deploy_drains(self: Any, c: Any):
    """Undrain the bots a deploy drained and never gave back.

    Runs from the scheduler's tick. A release's migration can bump several
    bots' config revision mid-deploy, the deploy's restore read that as a person's change and
    kept them drained, and they claimed nothing for eleven hours. A bot is released when its
    last drain was the deploy's, more than DEPLOY_DRAIN_MAX ago, and no person has drained or
    paused it since. A deploy's drain record that old is dropped too, so a retry of that
    release drains afresh instead of reusing a list this sweep has already undone.
    """
    E = _E()
    now = E.H.now()
    cutoff, horizon = E.H.shift(now, seconds=-E.DEPLOY_DRAIN_MAX), E.H.shift(now, days=-7)
    released = cast("list[Any]", [])
    for row in c.execute(
        "SELECT b.id FROM bots b JOIN bot_control ctl ON ctl.bot=b.id "
        "WHERE ctl.draining=1 AND b.state='active' ORDER BY b.slug"
    ).fetchall():
        with E.isolated(c, "release_deploy_drains", row["id"]):
            drained = c.execute(
                "SELECT created_at, detail FROM events WHERE actor='system:deploy' AND action='bot.drain' "
                "AND target=? ORDER BY created_at DESC LIMIT 1",
                (row['id'],),
            ).fetchone()
            if not drained or drained['created_at'] > cutoff or drained['created_at'] < horizon:
                continue
            if c.execute(
                "SELECT 1 FROM events WHERE actor>='human:' AND actor<'human;' "
                "AND action IN ('bot.drain','bot.pause','bot.resume') AND target=? AND created_at>=? LIMIT 1",
                (row['id'], drained['created_at']),
            ).fetchone():
                continue
            c.execute("UPDATE bot_control SET draining=0 WHERE bot=?", (row['id'],))
            c.execute("UPDATE bot_config SET revision=revision+1 WHERE bot=?", (row['id'],))
            release = (json.loads(drained['detail'] or '{}') or cast("dict[Any, Any]", {})).get('release')
            E.H.event(
                c,
                E.H.TICO_ACTOR,
                'operator.deployment-undrain',
                row['id'],
                {'release': release, 'reason': 'stale deploy drain', 'drained_at': drained['created_at']},
            )
            released.append(row['id'])
    for key, value in c.execute(
        "SELECT key, value FROM registry_metadata WHERE key LIKE 'deployment-drain:%'"
    ).fetchall():
        with E.isolated(c, "release_deploy_drains", key):
            records: list[dict[str, str | None]] = [r for r in json.loads(value or '[]') if isinstance(r, dict)]
            stamps = [r.get('at') for r in records]
            present = [at for at in stamps if at]
            # every record stamped, and the newest stamp before the cutoff
            if stamps and len(present) == len(stamps) and max(present) <= cutoff:
                c.execute("DELETE FROM registry_metadata WHERE key=?", (key,))
    return released


def auto_reconcile(self: Any, c: Any, *, attempt_id: Any = None):
    """Settle the interrupted work nobody needs to look at, so a person is only asked about
    a run that actually did something.

    Runs from the scheduler's tick, after `expire`, and for one run (`attempt_id`) as its runner's `interrupted` report
    settles (execution_complete.py). Two decisions are safe without a person:

    - **Dismiss** when the task the delivery was for is already done or closed. There is
      nothing left to deliver, and rows that held bots were often this.
    - **Resume** when the attempt recorded no tool call other than a read (READ_ONLY_TOOLS; on a
      lapsed lease, read_only_shells) and used no OK: it read, it thought, it was cut
      off. Running it again repeats nothing. This needs a host that reports its tool calls (`reports_tools`); a run from a
      host that does not is silent either way, so it is held like one that acted.

    A reported max_run_minutes cut uses this same recovery path immediately. It allows one continuation,
    carries the task's hand-off note, and holds a second consecutive cut for review instead of dismissing it.
    A completed attempt breaks the consecutive-cut streak.

    A computer-reported restart, or its clean stop (run_diagnostics.clean_stop_reported: the computer stopped the turn itself
    and said so), resumes as it is reported (on the next sweep for a runner before runner_versions.ENDS_LEFT_TURNS) even
    after a shell or local edit, unless a used OK or a named merge, publish, send or payment requires review. Its note gives the interruption time and asks it to check
    existing effects first. Lost leases without that report retain the conservative rule.

    A run whose harness process died under it (killed, crashed or out of memory: harness_died) was not cut off by
    the bot's choice: it resumes at once, once, whatever it used, with a note that asks it to check what is already
    done (branch, PR, comments) and names any outside action or used OK. A second cut-off in a row is held for its
    operator or Agent Ops. Run now on its task resumes it too, as the operator's or Agent Ops's choice (run_now_held).

    A run a quarantine stopped is judged the same way (quarantine_stops.requeues): it resumes once the quarantine
    lifts, unless a used OK, a fallback's unknown work or a named outside action holds it. Its note says it
    was stopped by a quarantine and asks it to check what it already did first. A run the quarantine held before
    this rule is resumed by the sweep the same way.

    A run Tico's update or a hub restart cut (cut_by_update) resumes on the next sweep whatever it used, a named
    outside action or a used OK included (its note names those to verify first): nobody is asked, and
    Agent Ops gets no review. A stale cut or a request cut UPDATE_RESUMES times already ends quietly (_update_choice).

    Any other run, one that used a tool that can change things or whose host cannot say what it
    did, stays held for its operator or Agent Ops to review (`review_jobs`), because the hub cannot
    see what a tool did on the Mac and running it again could repeat an outside action. Agent Ops is
    given the review once per hold (`_hand_to_maintainer`), so a held run never waits unseen; the
    hold is recorded (`job.held`) and the run is not re-judged on later ticks, only checked for a
    task that has since finished. A held run is never held for good: once HELD_REVIEW_HOURS (4) have passed since its
    attempt ended and no choice is saved, it resumes on its own, once, with the update-cut note (`_held_choice`: the
    interruption time, the check-first instruction, and any named outside action or used OK). If that
    resumed try is also held and still unreviewed after the same wait, it ends quietly, with a note on its task.
    Its task being done or closed dismisses it at once, as before. Every review decision (`_decide`)
    closes Agent Ops's review task once no held job remains (`_finish_recovery_review`). The runner's own `restore` gets the first STALL_MAX to reclaim
    a run that is still alive; this sweep only looks after that. A run its runner reported
    interrupted (it restarted) is not alive, so a run that is safe to repeat resumes at once; when
    the same computer picks the job up again it continues the same provider session.

    A run whose lease lapsed without its runner saying it stopped is resumed only after RESULT_GRACE: its
    runner may be stalled after the turn finished, and that result settles the job when it comes.

    Resuming is offered once. A job whose second attempt is also uncertain is not a turn
    that was unlucky, it is one that keeps ending the same way, and running it a third time
    is how a bot once opened the same request eighteen times.
    """
    E = _E()
    cutoff = E.H.shift(E.H.now(), seconds=-E.STALL_MAX)
    if attempt_id is None:
        E.compute_pool.expire_guests(c, cutoff)
    decided, limit_said = cast("list[Any]", []), cast("dict[Any, Any]", {})
    # Each attempt's tool events, decoded once for the pass (retry_facts): deliveries folded into one attempt share it,
    # and the pass is one write, so they cannot change under it.
    tools = cast("dict[Any, Any]", {})
    task_sql = E.queued_task_sql()
    # Judged while the bot works on anything else (an always-busy bot never had a free lane, so its stopped runs and
    # the work fenced behind them waited forever, Dev 488); it waits only for a live run that may be doing the same
    # work: one that took this job or folded in its message, one on the same task (a chat with no task: the same
    # conversation), or one in the same session lane, including a shared main lane.
    rows = c.execute(
        "SELECT j.*, a.started_at, a.finished_at, a.state AS attempt_state, a.result, "
        "a.stop_requested_at, a.job_id AS attempt_job, "
        "r.decision AS pending_decision, r.note AS review_note, r.actor AS reviewer, "
        "coalesce(a.finished_at, j.created_at) <= ? AS aged, "
        "(SELECT t.id FROM attempts t "
        "WHERE t.bot_id=j.bot_id AND t.state IN ('leased','running') AND (t.job_id=j.id "
        "OR t.id IN (SELECT attempt_id FROM attempt_inputs WHERE message_id=j.message_id) "
        f"OR t.task_id={task_sql} "
        f"OR ({task_sql} IS NULL AND EXISTS(SELECT 1 FROM attempt_conversations ac "
        "WHERE ac.attempt_id=t.id AND ac.conversation_id=m.conversation_id)) "
        "OR t.lane=a.lane) LIMIT 1) AS blocking_attempt "
        "FROM jobs j LEFT JOIN attempts a ON a.id=j.attempt_id "
        "LEFT JOIN job_recovery r ON r.job_id=j.id AND r.attempt_id=j.attempt_id "
        "LEFT JOIN messages m ON m.id=j.message_id LEFT JOIN conversations cv ON cv.id=m.conversation_id "
        "WHERE j.state='uncertain' AND j.attempt_id IS NOT NULL "
        "AND (? IS NULL OR j.attempt_id=?) "
        "AND NOT EXISTS (SELECT 1 FROM burst_guests g WHERE g.bot=j.bot_id AND g.return_pending<>'sticky') "
        "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.target=a.id AND e.action='job.held' "
        "AND json_extract(e.detail,'$.burst') IS NOT NULL) "
        "ORDER BY j.created_at",
        (cutoff, attempt_id, attempt_id),
    ).fetchall()
    for row in rows:
        with E.isolated(c, "auto_reconcile", row["id"]):
            prior = c.execute(
                "SELECT action,detail FROM events WHERE target=? AND action IN "
                "('job.recovery_wait','job.recovery_ready') AND json_extract(detail,'$.job_id')=? ORDER BY rowid DESC LIMIT 1",
                (row['attempt_id'], row['id']),
            ).fetchone()
            if row['blocking_attempt']:
                detail = {
                    'job_id': row['id'],
                    'owner': E.H.TICO_ACTOR,
                    'blocking_attempt': row['blocking_attempt'],
                    'reason': 'Tico is waiting for live work on the same task or session lane and re-evaluates when it ends.',
                }
                if not prior or prior['action'] != 'job.recovery_wait' or json.loads(prior['detail']) != detail:
                    E.H.event(c, E.H.TICO_ACTOR, 'job.recovery_wait', row['attempt_id'], detail)
                if not row['pending_decision'] and E.cut_by_update(c, row['attempt_id']):
                    # Tico's own choice for an update cut, saved now so nobody is asked meanwhile; once the lane
                    # frees, the sweep judges the run again rather than applying it blindly.
                    facts = E.retry_facts(c, row, row['started_at'], row['finished_at'], tools)
                    if facts['update']:
                        decided.append(
                            self._decide(
                                c,
                                row,
                                row['attempt_id'],
                                *self._update_choice(c, row, facts),
                                E.H.TICO_ACTOR,
                                action='job.auto_reconcile',
                                deferred=True,
                                cause='update',
                            )
                        )
                continue
            freed = bool(prior and prior['action'] == 'job.recovery_wait')
            if freed:
                E.H.event(
                    c,
                    E.H.TICO_ACTOR,
                    'job.recovery_ready',
                    row['attempt_id'],
                    {
                        'job_id': row['id'],
                        'owner': E.H.TICO_ACTOR,
                        'reason': 'Live task or session lane is free; Tico is re-evaluating recovery.',
                    },
                )
            if row['pending_decision'] and row['reviewer'] == E.H.TICO_ACTOR:
                # Tico's own saved choice is only a placeholder while the lane was busy: the rules below judge the
                # run afresh, so a Stop, a quarantine, a finished task or a day's wait since it was saved counts.
                c.execute("DELETE FROM job_recovery WHERE job_id=? AND actor=?", (row['id'], E.H.TICO_ACTOR))
            elif row['pending_decision']:
                decided.append(
                    self._decide(
                        c,
                        row,
                        row['attempt_id'],
                        row['pending_decision'],
                        row['review_note'],
                        row['reviewer'],
                        saved=True,
                    )
                )
                continue
            if c.execute("SELECT 1 FROM bots WHERE id=? AND state='archived'", (row['bot_id'],)).fetchone():
                # An archived bot never runs again: its stopped run is let go, as its queued ones are (hold_unrunnable).
                decided.append(
                    self._decide(
                        c,
                        row,
                        row['attempt_id'],
                        'dismiss',
                        'Its agent is archived; not resumed.',
                        E.H.TICO_ACTOR,
                        action='job.auto_reconcile',
                    )
                )
                continue
            held = (
                row['attempt_id']
                and c.execute(
                    "SELECT detail FROM events WHERE action='job.held' AND target=?", (row['attempt_id'],)
                ).fetchone()
            )
            calls, acted, safe = cast("list[Any]", []), cast("list[Any]", []), False
            facts = E.retry_facts(c, row, row['started_at'], row['finished_at'], tools)
            if not held or facts['restart'] or facts['lease_lost'] or facts['timeout']:
                calls, acted, safe = facts['calls'], facts['acted'], facts['safe']
            started = facts['starts']
            if (
                not row['aged']
                and not freed
                and not facts['restart']
                and not facts['timeout']
                and not facts['update']
                and not facts['died']
                and not (safe and started <= 1)
            ):
                continue  # the usual wait: a person may look first
            msg = E.H.message(c, row['message_id'])
            conv = E.H.conversation(c, msg['conversation_id']) if msg else None
            task_id = E.work_task_id(msg, conv) if msg else None
            task = E.H.task(c, task_id) if task_id else None
            if not E.job_message_readable(c, row['bot_id'], msg):
                decided.append(
                    self._decide(
                        c,
                        row,
                        row['attempt_id'],
                        'dismiss',
                        'Task access was revoked.',
                        E.H.TICO_ACTOR,
                        action='job.auto_reconcile',
                    )
                )
                continue
            # A quarantine's Stop is not a person's: its run is judged like any other lost run below.
            if (
                row['stop_requested_at']
                and row['id'] == row['attempt_job']
                and not E.quarantine_stops.stopped_by(
                    c, {'stop_requested_at': row['stop_requested_at'], 'id': row['attempt_id']}
                )
            ):
                # A person pressed Stop and the computer never reported back: the request is over by their
                # choice, as it would be had the runner heard it, so it is not resumed. A late answer is only
                # filed. A message folded into the turn is not what they stopped and is judged as before.
                decided.append(
                    self._decide(
                        c,
                        row,
                        row['attempt_id'],
                        'dismiss',
                        f"Stopped by {E.stopper(c, row['stop_requested_at'])}; not resumed.",
                        E.H.TICO_ACTOR,
                        action='job.auto_reconcile',
                    )
                )
                continue
            delivery_task = task
            if delivery_task and delivery_task['status'] in ('done', 'closed'):
                note = (
                    f"Dismissed automatically: the task \"{delivery_task['title']}\" was already {delivery_task['status']} "
                    "when the interrupted delivery was reviewed, so there was nothing left to deliver."
                )
                decided.append(
                    self._decide(
                        c, row, row['attempt_id'], 'dismiss', note, E.H.TICO_ACTOR, action='job.auto_reconcile'
                    )
                )
                continue
            if row['attempt_id'] and E.hop_failed(
                c, row['attempt_id'], json.loads(row['result'] or '{}'), row['started_at'], row['finished_at']
            ):
                # Stopped on a usage limit before it did anything (held before Tico read such a turn as the limit's):
                # never Agent Ops' to review. All of them go back together, oldest first in the queue: the claim holds
                # a task's queued work while any run on it is still held (unfenced_sql).
                said = limit_said.setdefault(row['bot_id'], {'resume': 0, 'dismiss': 0})
                if self._covered(c, row, task_id):
                    note = (
                        "Dismissed automatically: this run stopped on a usage limit, and a later run of this bot "
                        "on the same task has finished since, so its work is covered."
                    )
                    decided.append(
                        self._decide(
                            c, row, row['attempt_id'], 'dismiss', note, E.H.TICO_ACTOR, action='job.auto_reconcile'
                        )
                    )
                    said['dismiss'] += 1
                    continue
                why = E.limit_lifted(c, self.store.settings, row['bot_id'], row['attempt_id'], row['finished_at'])
                if why:
                    because = {
                        "model": "the bot has moved to another model",
                        "fallback": "the fallback it names is ready",
                        "reset": "the limit has reset",
                    }[why]
                    note = (
                        f"Resumed automatically: this run stopped on a usage limit before it did anything, and "
                        f"{because}, so it runs again."
                    )
                    decided.append(
                        self._decide(
                            c, row, row['attempt_id'], 'resume', note, E.H.TICO_ACTOR, action='job.auto_reconcile'
                        )
                    )
                    said['resume'] += 1
                continue
            if facts['update']:
                # Cut by Tico's update or a hub restart: resumed like a computer-reported restart, never held for a
                # person or Agent Ops, whatever it used (_update_choice).
                decided.append(
                    self._decide(
                        c,
                        row,
                        row['attempt_id'],
                        *self._update_choice(c, row, facts),
                        E.H.TICO_ACTOR,
                        action='job.auto_reconcile',
                        cause='update',
                    )
                )
                continue
            if facts['died'] and facts['deaths'] <= 1:
                # Its harness process died under the turn (killed or crashed), not by the bot's choice: it runs again
                # once, at once, told to check what is already done. A second cut-off in a row is held below.
                decided.append(
                    self._decide(
                        c,
                        row,
                        row['attempt_id'],
                        'resume',
                        self._cut_off_note(row, facts),
                        E.H.TICO_ACTOR,
                        action='job.auto_reconcile',
                        cause='died',
                    )
                )
                continue
            # A try resumed after a held run was left unreviewed is not judged as "stopped twice": if it is held
            # again it waits out HELD_REVIEW_HOURS like any held run, then ends quietly (_held_choice).
            resumed_held = self._held_resumed(c, row)
            # Unreviewed for HELD_REVIEW_HOURS since its attempt ended (the held branch below resumes or ends it).
            held_expired = bool(
                row['attempt_id']
                and (row['finished_at'] or row['created_at']) <= E.H.shift(E.H.now(), hours=-E.HELD_REVIEW_HOURS)
            )
            # Only runs that started count: a claim that lapsed before its run began (a computer offline, the
            # hub unreachable) says nothing about the request itself. A resumed try that lost its lease again
            # waits for its computer only until HELD_REVIEW_HOURS pass, then ends quietly like any held run.
            if started > 1 and facts['lease_lost'] and safe and not (resumed_held and held_expired):
                if not held:
                    E.H.event(
                        c,
                        E.H.TICO_ACTOR,
                        'job.held',
                        row['attempt_id'],
                        {
                            'job_id': row['id'],
                            'tools': [],
                            'reason': 'Repeated lease loss; waiting for the computer.',
                        },
                    )
                    # Said once, as the run is held: this sweep comes by every few seconds, and each status is a row in
                    # the bot's history.
                    E.settle_status(
                        c, row['bot_id'], 'idle', 'Resuming is held after a second lost lease; waiting for the computer'
                    )
                continue
            if started > 1 and not facts['timeout'] and not facts['died'] and not resumed_held:
                # Stopped twice the same way: not bad luck. Let it go and hand the cause to Agent Ops.
                note = (
                    "Dismissed automatically: this request stopped partway twice, so it is not retried "
                    "again. Agent Ops is looking into why."
                )
                decision = self._decide(
                    c, row, row['attempt_id'], 'dismiss', note, E.H.TICO_ACTOR, action='job.auto_reconcile'
                )
                if E.privacy.message_readable(c, 'bot:' + E.H.FLEET_MAINTAINER, msg):
                    self._tell_maintainer(c, row, msg)
                decided.append(decision)
                continue
            limit_cap = facts['timeout'] and facts['limit_cuts'] >= 2
            # A run a quarantine stopped is judged as a computer restart is (quarantine_stops.requeues): it resumes
            # when the quarantine lifts unless a used OK, a fallback's unknown work or a named outside
            # action holds it. Its note says it was stopped by a quarantine.
            stopped_run = {
                'id': row['attempt_id'],
                'job_id': row['id'],
                'bot_id': row['bot_id'],
                'started_at': row['started_at'],
                'stop_requested_at': row['stop_requested_at'],
            }
            if (
                E.quarantine_stops.stopped_by(c, stopped_run)
                and not limit_cap
                and E.quarantine_stops.requeues(c, stopped_run)
            ):
                at = (row['finished_at'] or E.H.now())[11:16]
                decided.append(
                    self._decide(
                        c,
                        row,
                        row['attempt_id'],
                        'resume',
                        E.quarantine_stops.resume_note(at),
                        E.H.TICO_ACTOR,
                        action='job.auto_reconcile',
                    )
                )
                continue
            died_twice = bool(facts['died'])  # a first cut-off resumed above
            if not safe or limit_cap or resumed_held or died_twice:
                why = (
                    'cut by the run time limit twice in a row'
                    if limit_cap
                    else 'cut off twice in a row: its harness process stopped'
                    if died_twice
                    else 'Review required before repeating possible effects.'
                )
                if held_expired:
                    # Unreviewed for HELD_REVIEW_HOURS: resumed once on its own, or ended quietly when its resumed try
                    # was held too. Nothing is repeated without the check-first note, as for an update cut.
                    decision, note = self._held_choice(c, row, facts, resumed_held)
                    decided.append(
                        self._decide(
                            c,
                            row,
                            row['attempt_id'],
                            decision,
                            note,
                            E.H.TICO_ACTOR,
                            action='job.auto_reconcile',
                            cause='held',
                        )
                    )
                    if decision == 'dismiss' and task:
                        try:
                            E.H.task_comment(c, E.H.TICO_ACTOR, task['id'], note, wake=False)
                        except E.H.Refused:
                            pass
                    continue
                # Held: running it again could repeat an outside action. While it stays held with no decision,
                # Agent Ops has an open task for it: one closed or done is reopened on a later sweep.
                if not held and row['attempt_id']:
                    E.H.event(
                        c,
                        E.H.TICO_ACTOR,
                        'job.held',
                        row['attempt_id'],
                        {
                            'job_id': row['id'],
                            'tools': acted,
                            'outside_actions': facts['outside'],
                            'used_ok': bool(facts['consumed']),
                            'owner': E.H.bot_actor(E.H.FLEET_MAINTAINER),
                            'reason': why,
                        },
                    )
                elif held:
                    acted = (json.loads(held[0] or '{}') or cast("dict[Any, Any]", {})).get('tools') or cast(
                        "list[Any]", []
                    )
                if row['attempt_id']:
                    # The review names what makes the run unsafe to repeat: each outside action, and any
                    # OK it used, before the tools it merely used.
                    named = [
                        *facts['outside'],
                        *(['used OK (' + ', '.join(facts['ok_kinds']) + ')'] if facts['consumed'] else []),
                    ]
                    reviewer = E.privacy.actor(E.Identity('bot:' + E.H.FLEET_MAINTAINER, 'bot'))
                    can_review = E.privacy.message_readable(c, reviewer, msg) and E.privacy.attempt_readable(
                        c, reviewer, row['attempt_id']
                    )
                    if can_review:
                        self._hand_to_maintainer(
                            c,
                            row,
                            msg,
                            task,
                            named or acted,
                            again=bool(held),
                            reason=('was ' + why + (f"; recorded {', '.join(named)}" if named else ''))
                            if limit_cap or died_twice
                            else None,
                        )
                    else:
                        self._hand_to_operator(c, row, msg, again=bool(held))
                continue
            if (
                not (facts['restart'] or facts['lease_lost'] or facts['timeout'])
                and row['attempt_state'] == 'expired'
                and row['started_at']
                and row['finished_at']
                and row['finished_at'] > E.H.shift(E.H.now(), seconds=-E.RESULT_GRACE)
            ):
                # Its lease lapsed but its runner never said the turn stopped: the finished turn may still come
                # in (`settles_late`), and running it again now would answer the request twice.
                continue
            reads = sorted({call['tool'] for call in calls})
            did = f"only read ({', '.join(reads)})" if reads else "recorded no tool call"
            note = (
                f"Resumed automatically: the interrupted run {did} and used no OK before it "
                "stopped, so running it again repeats nothing. If this conversation already holds your "
                "earlier partial work, check what already happened, then continue from there."
            )
            if facts['lease_lost']:
                c.execute(
                    "UPDATE attempts SET result=json_set(coalesce(result,'{}'),'$.lease_continue',json('true')) WHERE id=?",
                    (row['attempt_id'],),
                )
                c.execute(
                    "UPDATE attempts SET result=json_set(result,'$.source_continue',json('true')) "
                    "WHERE id=? AND json_extract(result,'$.source_running')=1",
                    (row['attempt_id'],),
                )
            if facts['restart'] or facts['lease_lost']:
                # The cut time is the attempt's finished (report) time: the closest Tico has to when
                # the computer was cut off.
                at = (row['finished_at'] or E.H.now())[11:16]
                note = (
                    f"You were interrupted at {at} UTC by a computer restart or lost lease. "
                    "Check what already happened first, then continue in this provider session. "
                    "No used OK or named irreversible outside action was recorded. " + (note if not acted else '')
                )
            if facts['timeout']:
                line = f"Reached its {facts['timeout']}-minute run limit; continuing"
                note = (
                    line + '. Check what already happened first, then continue in this provider session. '
                    'No used OK or named irreversible outside action was recorded.'
                )
                if task and task.get('note'):
                    note += '\n\nHand-off note on the task:\n' + task['note']
                if task:
                    E.H.task_comment(c, E.H.TICO_ACTOR, task['id'], line, wake=False)
            decided.append(
                self._decide(c, row, row['attempt_id'], 'resume', note, E.H.TICO_ACTOR, action='job.auto_reconcile')
            )
    for bot, said in limit_said.items():
        with E.isolated(c, "auto_reconcile", bot):
            self._say_settled(c, bot, said)
    return decided


def _update_choice(c: Any, row: Any, facts: Any):
    """(decision, note) for a run Tico's update or a hub restart cut (facts['update']): resume on the same computer
    and provider session, even after a shell, a local edit, a named outside action or a used OK, with a
    note that names any such action to verify first. A cut more than UPDATE_STALE_S old is dismissed as stale, and
    a request already resumed from UPDATE_RESUMES cuts ends; both quietly, in the recovery record only."""
    E = _E()
    cut = facts['update']
    by = "Tico's update" if cut['cause'] == 'update' else "a Tico restart"
    if (row['finished_at'] or row['created_at']) <= E.H.shift(E.H.now(), seconds=-E.UPDATE_STALE_S):
        return 'dismiss', (
            f"Dismissed quietly: stopped by {by} on {day_time(cut['at'])}, more than a "
            "day ago, so its stale work is not resumed."
        )
    resumed = c.execute(
        "SELECT count(*) FROM events WHERE action='job.auto_reconcile' AND target=? "
        "AND json_extract(detail,'$.cause')='update' "
        "AND json_extract(detail,'$.decision')='resume' "
        "AND json_extract(detail,'$.deferred') IS NULL",
        (row['id'],),
    ).fetchone()[0]
    if resumed >= E.UPDATE_RESUMES:
        return 'dismiss', f"Ended quietly: cut by {by} again after {resumed} resumes, so it is not resumed again."
    named = [
        *facts['outside'],
        *(['used OK (' + ', '.join(facts['ok_kinds']) + ')'] if facts['consumed'] else []),
    ]
    return 'resume', (
        f"You were interrupted at {cut['at'][11:16]} UTC by {by}. Check what already happened first, "
        "then continue in this provider session. "
        + (
            f"Before it stopped, this run recorded {', '.join(named)}: verify whether that already took "
            "effect before doing it again."
            if named
            else "No used OK or named irreversible outside action was recorded."
        )
    )


def _held_resumed(c: Any, row: Any):
    """Whether Tico already resumed this job once because its held run went unreviewed (`_held_choice`)."""
    return (
        c.execute(
            "SELECT 1 FROM events WHERE action='job.auto_reconcile' AND target=? "
            "AND json_extract(detail,'$.cause')='held' AND json_extract(detail,'$.decision')='resume' LIMIT 1",
            (row['id'],),
        ).fetchone()
        is not None
    )


def _held_choice(c: Any, row: Any, facts: Any, resumed: Any):
    """(decision, note) for a held run no one reviewed HELD_REVIEW_HOURS after its attempt ended. It resumes once,
    with the note an update cut gets: the interruption time, the check-first instruction, and any named outside
    action or used OK to verify first. A try resumed that way and held again is not resumed a third time:
    it ends quietly, as a stale update cut does (`_update_choice`)."""
    E = _E()
    if resumed:
        return 'dismiss', (
            f"Ended quietly: this run was held for review {E.HELD_REVIEW_HOURS} hours after its resume, "
            "still unreviewed, so it is not resumed again."
        )
    named = [
        *facts['outside'],
        *(['used OK (' + ', '.join(facts['ok_kinds']) + ')'] if facts['consumed'] else []),
    ]
    at = (row['finished_at'] or E.H.now())[11:16]
    return 'resume', (
        f"You were interrupted at {at} UTC. The run was held for review for {E.HELD_REVIEW_HOURS} hours and "
        "nobody reviewed it, so Tico resumes it. Check what already happened first, then continue in this "
        "provider session. "
        + (
            f"Before it stopped, this run recorded {', '.join(named)}: verify whether that already took "
            "effect before doing it again."
            if named
            else "No used OK or named irreversible outside action was recorded."
        )
    )


def _cut_off_note(row: Any, facts: Any, by: Any = None):
    """The note a run cut off under the bot gets when it runs again: when and how, and to check what is already done
    before acting again, naming any outside action or used OK. `by`: the person who ran it again."""
    E = _E()
    named = [
        *facts['outside'],
        *(['used OK (' + ', '.join(facts['ok_kinds']) + ')'] if facts['consumed'] else []),
    ]
    at = (row['finished_at'] or E.H.now())[11:16]
    how = f": {facts['died']}" if facts.get('died') else ''
    return (
        f"Your last turn was cut off at {at} UTC{how}. "
        + (f"{by} pressed Run now to run it again. " if by else '')
        + "Check what is already done (branch, PR, comments) before acting again, then continue. "
        + (
            f"Before it stopped, it recorded {', '.join(named)}: verify whether that already took effect first."
            if named
            else "No used OK or named outside action was recorded."
        )
    )


def _covered(c: Any, row: Any, task_id: Any):
    """Whether a turn of the bot on the same task finished after this run stopped: it worked the task with this
    request in its room, so running the request again would do that twice. A chat outside any task never counts:
    a later turn there may have answered something else, so that run resumes instead."""
    return (
        bool(task_id)
        and c.execute(
            "SELECT 1 FROM attempts a WHERE a.bot_id=? AND a.task_id=? AND a.state='completed' "
            "AND a.started_at>? LIMIT 1",
            (row['bot_id'], task_id, row['finished_at'] or row['created_at']),
        ).fetchone()
        is not None
    )


def _say_settled(c: Any, bot: Any, said: Any):
    """One plain line in the bot's activity for the runs a usage limit held that the sweep settled. It names no
    task: the bot's status is read more widely than its private tasks."""
    E = _E()
    parts = cast("list[Any]", [])
    if said['resume']:
        parts.append(f"resumed {said['resume']} run{'s' if said['resume'] > 1 else ''} held by a usage limit")
    if said['dismiss']:
        parts.append(
            f"dismissed {said['dismiss']} held run{'s' if said['dismiss'] > 1 else ''} a later run already covered"
        )
    if not parts:
        return
    line = "Tico " + " and ".join(parts)
    status = E.H.status(c, bot) or cast("dict[Any, Any]", {})
    if status.get("state") == "limited" and status.get("focus"):
        line = f"{status['focus'].split('. Tico ')[0]}. {line}"
    E.H.status_set(c, E.H.TICO_ACTOR, bot, focus=line, reason="Held runs settled")
    E.H.event(c, E.H.TICO_ACTOR, "limit.held_settled", bot, dict(said))


def _hand_to_maintainer(
    self: Any, c: Any, row: Any, msg: Any, task: Any, acted: Any, again: Any = False, *, reason: Any = None
):
    """One open Agent Ops task per bot to review its held runs: Agent Ops, not a person, recovers a stopped run.
    `again`: the run was held on an earlier sweep. Reopen its review if it was closed while work remained."""
    E = _E()
    maintainer = E.H.FLEET_MAINTAINER
    if row['bot_id'] == maintainer or not E.H.bot(c, maintainer):
        return
    label = (E.H.bot(c, row['bot_id']) or cast("dict[Any, Any]", {})).get('slug', row['bot_id'])
    title = E.H.HELD_REVIEW_TITLE.format(bot=label)
    did = reason or (f"used {', '.join(acted)}" if acted else "ran on a host that does not report its tool calls")
    about = f" on the task \"{task['title']}\" (owner {E.owner_name(c, task['owner_id'])})" if task else ""
    # last_bot_review decides whose review this is, so the create below skips the same-title refusal: a new bot that
    # takes a renamed bot's slug files its own review under the same title.
    review = E.H.last_bot_review(c, row['bot_id'], E.H.bot_actor(maintainer), E.H.HELD_REVIEW_TITLE, label)
    if review:
        if review['status'] in ('done', 'closed'):
            why = "Stopped runs are still held with no recovery decision."
            if E.H.attempt(c, E.H.task_move, E.H.TICO_ACTOR, review['id'], E.H.TASK_REOPEN, why) is None:
                return
            try:
                E.H.task_comment(
                    c,
                    E.H.TICO_ACTOR,
                    review['id'],
                    "Reopened: stopped runs are still held with no recovery decision. "
                    "Check each held run before closing this review.",
                )
            except E.H.Refused:
                return
        # The open review names every run it covers: one held after it was filed gets a comment naming its job,
        # once, so later holds cannot disappear behind an earlier review.
        if (
            row['id'] in str(review['body'] or '')
            or c.execute(
                "SELECT 1 FROM events WHERE action='job.held_named' AND target=? AND json_extract(detail,'$.task')=?",
                (row['id'], review['id']),
            ).fetchone()
        ):
            return
        try:
            E.H.task_comment(
                c,
                E.H.TICO_ACTOR,
                review['id'],
                f"Another run of {label}{about} (job {row['id']}) stopped after it {did}, so Tico "
                "holds it too. Review it with the others: check what already happened, then resume or "
                f"dismiss it with POST jobs/{row['id']}/reconcile.",
            )
        except E.H.Refused:
            return
        E.H.event(c, E.H.TICO_ACTOR, 'job.held_named', row['id'], {'task': review['id'], 'bot': row['bot_id']})
        return
    held = c.execute(
        "SELECT count(*) FROM jobs j WHERE j.bot_id=? AND j.state='uncertain' AND NOT EXISTS("
        "SELECT 1 FROM job_recovery r WHERE r.job_id=j.id AND r.attempt_id=j.attempt_id)",
        (row['bot_id'],),
    ).fetchone()[0]
    still = (
        f"\nThe last review task for these runs was closed while {held} of them "
        f"{'was' if held == 1 else 'were'} still held with no decision, so Tico opened this one."
        if again
        else ""
    )
    # The request's words stay out: this task is company-wide, and the review shows them only to readers of
    # the conversation they came from.
    try:
        E.H.task_create(
            c,
            E.H.TICO_ACTOR,
            title,
            f"A run of {label}{about} (job {row['id']}) stopped after it {did}, so Tico holds it "
            f"rather than repeat a possible outside action.{still}\n"
            f"Read GET bots/{label}/execution-review (the request, its tool calls and saved output), check what "
            "already happened, then resume or dismiss each held run with POST jobs/<id>/reconcile. "
            "The review is done once all choices are saved; Tico applies deferred choices when the lane frees.\n\n"
            + E.H.BOT_REVIEW_ID.format(id=row['bot_id']),
            E.H.bot_actor(maintainer),
            deduplicate=False,
        )
    except E.H.Refused:
        pass


def _operator(self: Any, c: Any, bot: Any) -> str | None:
    """The person who operates the bot (its owner in bot_config, else the company's owner), as an actor that exists,
    or None: who reviews a held run Agent Ops cannot read (`_hand_to_operator`)."""
    E = _E()
    config = c.execute("SELECT owner_id FROM bot_config WHERE bot=?", (bot,)).fetchone()
    operator = (config['owner_id'] if config else None) or self.auth.owner_id(c)
    owner = 'human:' + operator if operator else None
    return owner if owner and E.H._actor_exists(c, owner) else None


def _hand_to_operator(self: Any, c: Any, row: Any, msg: Any, again: Any = False):
    """Agent Ops cannot read every held request. Keep an open review task with its authorized operator when the
    request or attempt is private to them; an access failure is not a recovery decision (Dev 543)."""
    E = _E()
    bot = E.H.bot(c, row['bot_id']) or cast("dict[Any, Any]", {})
    owner = self._operator(c, row['bot_id'])
    if not owner:
        return
    display_name = bot.get('display_name') or bot.get('slug') or row['bot_id']
    title = E.H.HELD_OPERATOR_REVIEW_TITLE.format(display_name=display_name)
    tasks = E.H.bot_review_tasks(c, row['bot_id'], owner, E.H.HELD_OPERATOR_REVIEW_TITLE, display_name)
    boundary = (
        "Tico cannot show Agent Ops this interrupted run because only the bot's owner or operator can inspect "
        "interrupted-run details. Agent Ops has made no recovery decision. Review the run through the bot's "
        "interrupted-run review and choose only after checking what already happened."
    )
    named = E.H.HELD_OPERATOR_REVIEW_BOT.format(slug=bot.get('slug') or row['bot_id'])
    by_id = E.H.BOT_REVIEW_ID.format(id=row['bot_id'])
    if tasks:
        existing = tasks[0]
        missing = [part for part in (boundary, named, by_id) if part not in str(existing['body'] or '')]
        if missing:
            from . import task_engine, task_wakes

            engine_row = task_engine.task(c, existing['id'])
            if engine_row:
                task_wakes.tell(c, engine_row, "\n\n".join(missing))
        return
    job_line = f" Held job: {row['id']}." if row['id'] else ""
    if again:
        job_line += " The earlier review task was closed while the run remained unresolved."
    try:
        from . import person_asks

        person_asks.task_for(
            c,
            E.H.TICO_ACTOR,
            title,
            boundary + job_line + "\n\n" + named + "\n" + by_id,
            owner,
            question="Resume or dismiss the held run, once you have checked what it did?",
            why="It stopped partway, so Tico holds it rather than repeat a possible outside action.",
            private=True,
            deduplicate=False,
            lint=True,
        )
    except E.H.Refused:
        pass


def _tell_maintainer(self: Any, c: Any, row: Any, msg: Any):
    """One task for Agent Ops per bot and day when a request keeps stopping."""
    E = _E()
    maintainer = E.H.FLEET_MAINTAINER
    if row['bot_id'] == maintainer or not E.H.bot(c, maintainer):
        return
    label = (E.H.bot(c, row['bot_id']) or cast("dict[Any, Any]", {})).get('slug', row['bot_id'])
    title = E.H.KEEPS_STOPPING_TITLE.format(bot=label)
    if E.H.bot_review_tasks(c, row['bot_id'], E.H.bot_actor(maintainer), E.H.KEEPS_STOPPING_TITLE, label):
        return
    # The request's words stay out, as in _hand_to_maintainer: its attempts hold them behind the usual reads.
    try:
        E.H.task_create(
            c,
            E.H.TICO_ACTOR,
            title,
            f"Job {row['id']} stopped partway twice and was dismissed.\n"
            f"Read its attempts (`tico run list {row['bot_id']}`), fix the cause, and send the request again if it still matters.\n\n"
            + E.H.BOT_REVIEW_ID.format(id=row['bot_id']),
            E.H.bot_actor(maintainer),
            deduplicate=False,
        )
    except E.H.Refused:
        pass
