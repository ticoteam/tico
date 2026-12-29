"""Bounded attempt diagnostics. Metadata follows run permissions; stderr follows raw export permissions."""

import json
import re
from typing import TypedDict

from .store import H
from . import bot_settings as BS

STALL_MINUTES = 5
# The server's own cap (cap below): a silent run ends this long past its bot's max_run_minutes, on the server's clock.
# The runner enforces the limit itself, but a frozen computer cannot, so the server must not wait for it.
MAX_RUN_MINUTES, MAX_RUN_GRACE_MINUTES = 24 * 60, 5  # the runner default, runner-rs execute.rs DEFAULT_RUN_MINUTES
CAP_EVENT = 'attempt.max-run-cap'
# The computer's own reports that it stopped a turn itself. A restart is a synthetic completion text from the runner's
# recovery (runner-rs state.rs). A clean stop is never a completion text (that is the model's reply): the runner saves it
# as a diagnostic event, read by clean_stop_reported. Both relax generic tool uncertainty (execution.restart_reported).
RESTART_TEXT = 'Runner restarted during execution'
CLEAN_STOP = 'Runner stopped during execution'
HANDED_BACK = 'Its computer handed the run back before starting it'
# A run its computer claimed and then went silent on: never started, never renewed its lease, never handed it back
# (Tico Team, Nov 12: the shared machine did this to Performance Owner ~344 times in a day). Its expiry saves this as
# the run's final_text (execution.expire), as hand_back saves HANDED_BACK.
LAPSED = 'Its computer took the run and never started it, renewed its lease or handed it back'
# Why a run never started, as one word for logs and events: told apart by the text above (run_diagnostics.reason,
# execution.wait_unstarted).
UNSTARTED_CATEGORIES = {HANDED_BACK: 'handed_back', LAPSED: 'lapsed_unstarted'}
# A silent lapse as Runs says it: the computer by its name, so a person sees which machine to look at.
LAPSED_NAMED = '{computer} took it and never started it'

# One job's runs its computer could not start, SAME in a row: handed back for one reason (its `runner_error`), or taken
# and dropped in silence on one computer. No wait clears that, so the job fails and Agent Ops gets it (bot_stops.cant_start).
# On Acme (Nov 11) a computer handed back every run of a task for one reason and the task read "Queued"; on Tico Team
# (Nov 12) one took ~344 runs in a day and never started them, and nobody was told.
SAME = 3
AGENT_OPS_HAS_IT = 'Agent Ops is checking why.'  # ends the failed run's text: no person is asked (execution.last_stop)
OLD_HAS_IT = 'BotOps is checking why.'  # the same, in a run saved before the rename (#4863)
# The reason a job's runs that only lapsed are filed with: the computer said nothing, so this is all that is known.
LAPSED_WHY = 'it took each run and never started it, renewed its lease or handed it back'
# The reason when the day's budget of missed starts (execution.PRE_START_TRIES) runs out with fewer than SAME silent
# lapses in a row: some of those runs may have been handed back or cut, so silence is not claimed.
MISSED_WHY = 'it never started the run on any try before its lease ran out'


class AttemptRow(TypedDict):
    """One `attempts` row (SELECT *): a run, its lease and its record. The lease columns are NULL together on a run
    recorded with no lease (migration 0072); the record's columns are NULL on one that failed before it had one."""

    id: str
    job_id: str | None
    bot_id: str
    runner_id: str | None
    generation: int | None
    token_hash: str | None
    state: str | None
    lease_until: str | None
    created_at: str
    started_at: str | None
    finished_at: str | None
    thread_id: str | None
    result: str | None
    final_text: str | None
    last_seq: int
    stop_requested_at: str | None
    gateway_key_id: str | None
    handed_runtime: str | None
    handed_model: str | None
    acting_person: str | None
    lane: str
    wake: str | None
    model: str | None
    settled_at: str | None
    trigger: str | None
    message_id: str | None
    task_id: str | None
    exit: str | None
    summary: str | None
    trigger_kind: str | None
    trigger_source: str | None
    purpose: str | None
    rule_id: str | None
    writes: int | None
    outcome: str | None
    did_nothing: int | None
    rotated: str | None
    session_kind: str | None
    session_why: str | None
    input_tokens: int | None
    cached_tokens: int | None
    cache_write_tokens: int | None
    output_tokens: int | None
    prompt_tokens: int | None
    usage_model: str | None
    provider: str | None
    est_cost_usd: float | None
    billing: str | None
    usage_reason: str | None


def clean_stop_reported(c, attempt_id):
    """The end reason of a stop the computer reported in its own diagnostic (the runner saves it as an event when it
    stops a turn: runner-rs drive.rs), or None. A clean stop reaches the hub this way, not as the completion's text,
    which is the reply and usually empty, and it stays readable when the completion never arrived."""
    found = c.execute(
        "SELECT 1 FROM attempt_events WHERE attempt_id=? AND kind='diagnostic' "
        "AND json_extract(payload,'$.end_reason')=? ORDER BY seq DESC LIMIT 1",
        (attempt_id, CLEAN_STOP),
    ).fetchone()
    return CLEAN_STOP if found else None


TAIL_BYTES = 64 * 1024
TAIL_LINES = 200
# Defense in depth after the runner's literal/encoded granted-secret redactor.
SECRET = re.compile(
    r"(?i)(?:bearer|basic)\s+\S+|\b(?:sk|pk|xai|gsk|ghp|github_pat|xox[a-z]|xapp)[-_][\w-]{6,}|\b[A-Za-z0-9_+=-]{32,}\b|(?i:password|token|api[_ -]?key|secret)\s*[:=]\s*\S+"
)


# A failed tool call's text fields and their caps, as the model allows them.
FAILED_TEXT = {'item_id': 200, 'tool': 200, 'command': 4000, 'output_tail': 8192}
FAILED_KEPT = 20


def scrub(text: object) -> str:
    return SECRET.sub('[redacted]', str(text or ''))


def tail(text):
    value = '\n'.join(scrub(text).splitlines()[-TAIL_LINES:])
    return value.encode()[-TAIL_BYTES:].decode('utf-8', errors='ignore')


def ensure(c, aid):
    c.execute('INSERT OR IGNORE INTO attempt_diagnostics(attempt_id) SELECT id FROM attempts WHERE id=?', (aid,))


def touch(c, aid, kind=None, payload=None):
    if kind:
        payload = payload or {}
        # No arguments, message text or tool output in list metadata.
        label = scrub(payload.get('tool') or kind)[:120]
        sql = 'UPDATE attempt_diagnostics SET last_event_at=?,last_event=?,stalled_at=NULL WHERE attempt_id=?'
        params = (H.now(), label, aid)
    else:
        sql = 'UPDATE attempt_diagnostics SET heartbeat_at=?,stalled_at=NULL WHERE attempt_id=?'
        params = (H.now(), aid)
    if c.execute(sql, params).rowcount == 0:  # only an attempt's first touch has no row yet
        ensure(c, aid)
        c.execute(sql, params)


def keep(c, row: AttemptRow, body):
    """A runner's diagnostics for its run (`body` is models.AttemptStderr): its stderr tail, its failed tool calls, or
    both."""
    kept: dict[str, object] = dict(keep_stderr(c, row, body.tail)) if body.tail is not None else {'kept': False}
    if body.failed_tools:
        calls = [t.model_dump() for t in body.failed_tools]
        kept['failed_tools'] = keep_failed_tools(c, row, calls)
        from . import reconnect_tasks

        reconnect_tasks.diagnosed(c, row, calls)  # a key the vendor refused gets its tool's Reconnect task
    return kept


def _closed(c, row: AttemptRow):
    """Over a week old, or a secret was taken out while it ran: nothing more is kept for it."""
    return bool(
        row['finished_at']
        and row['finished_at'] < H.shift(H.now(), days=-7)
        or c.execute('SELECT 1 FROM attempt_capture_drops WHERE attempt_id=?', (row['id'],)).fetchone()
    )


def keep_failed_tools(c, row: AttemptRow, calls):
    """A run's failed tool calls, merged by call with the newest FAILED_KEPT kept: what each ran and the end of what it
    printed, scrubbed again here. Read through the run's capture (stream_capture.export), never a list or an event."""
    ensure(c, row['id'])
    if _closed(c, row):
        return 0
    found = c.execute('SELECT failed_tools FROM attempt_diagnostics WHERE attempt_id=?', (row['id'],)).fetchone()
    merged = {t['item_id']: t for t in json.loads(found[0] or '[]')} if found else {}
    for call in calls:
        merged.pop(call['item_id'], None)
        merged[call['item_id']] = {k: (scrub(v)[: FAILED_TEXT[k]] if k in FAILED_TEXT else v) for k, v in call.items()}
    kept = list(merged.values())[-FAILED_KEPT:]
    c.execute(
        'UPDATE attempt_diagnostics SET failed_tools=?,failed_tools_at=? WHERE attempt_id=?',
        (json.dumps(kept), H.now(), row['id']),
    )
    return len(kept)


def failed_tools(c, aid, since):
    """The run's failed tool calls kept since `since`, oldest first."""
    found = c.execute(
        'SELECT failed_tools FROM attempt_diagnostics WHERE attempt_id=? AND failed_tools_at>=?', (aid, since)
    ).fetchone()
    return json.loads(found[0] or '[]') if found else []


def keep_stderr(c, row: AttemptRow, text):
    ensure(c, row['id'])
    if _closed(c, row):
        return {'kept': False}
    value = tail(text)
    c.execute(
        'UPDATE attempt_diagnostics SET stderr_tail=?,stderr_at=? WHERE attempt_id=?', (value, H.now(), row['id'])
    )
    if row['state'] in ('leased', 'running'):
        touch(c, row['id'], 'stderr')
    return {'kept': True, 'bytes': len(value.encode())}


def stop_supersedes(stop_requested_at, outcome):
    """A Stop wins over an interrupted or failed turn, while an already completed turn stays finished."""
    return bool(stop_requested_at) and outcome != 'completed'


# What a run that gave its place up for an update says when the runner's own line is missing.
PAUSED = "Paused while its computer updated; continues right after it"


def paused(c, aid, state, result_json, stop_requested_at):
    """Why a run paused for an update (runner-rs/src/drain.rs), including a hand-back reported after lease expiry: the
    runner's `status` `{"yielded": line}` event, else PAUSED when its completion says it yielded."""
    run = {"id": aid, "state": state, "result": result_json, "stop_requested_at": stop_requested_at}
    return paused_many(c, [run])[aid]


def paused_many(c, runs):
    """{run id: `paused`} for `runs` (each its id, state, result and stop_requested_at), their events read together."""
    from .turns import clip

    out, results = {r["id"]: None for r in runs}, {}
    for r in runs:
        if r["state"] not in ("interrupted", "expired") or stop_supersedes(r["stop_requested_at"], r["state"]):
            continue
        try:
            result = json.loads(r["result"] or "{}") or {}
        except (TypeError, ValueError):
            result = {}
        # A completion can withdraw the earlier pause when its fallback session cannot resume. Without a completion,
        # the saved event still explains a lease that expired before the runner could hand the turn back.
        if isinstance(result, dict) and ("yielded" in result or "outcome" in result) and not result.get("yielded"):
            continue
        results[r["id"]] = result
    lines = newest_events(c, results, "status", "yielded")
    for aid, result in results.items():
        try:
            line = json.loads(lines.get(aid) or "{}").get("yielded")
        except (TypeError, ValueError, AttributeError):
            line = None
        if isinstance(line, str) and line.strip():
            out[aid] = clip(line, 200)
        elif isinstance(result, dict) and result.get("yielded"):
            out[aid] = PAUSED
    return out


def newest_events(c, aids, kind, key):
    """{run id: payload text} of each run's newest `kind` event whose payload has `key`; a run without one is left out.
    One statement per 500 runs. Each run is still read newest first and only as far as its match, not grouped over
    every event it has."""
    out = {}
    for part in H.chunks(aids):
        for aid, payload in c.execute(
            "SELECT a.id,(SELECT e.payload FROM attempt_events e WHERE e.attempt_id=a.id AND e.kind=? "
            "AND json_extract(e.payload,?) IS NOT NULL ORDER BY e.seq DESC LIMIT 1) FROM attempts a "
            f"WHERE a.id IN ({','.join('?' * len(part))})",
            (kind, f"$.{key}", *part),
        ):
            if payload is not None:
                out[aid] = payload
    return out


def reason(c, row: AttemptRow, outcome, summary=''):
    if stop_supersedes(row['stop_requested_at'], outcome):
        from .quarantine_stops import stopped_by

        # A quarantine's Stop reads as the quarantine, never as a lost computer or Tico (Dev 573).
        return stopped_by(c, row) or f"Canceled by {row['stop_requested_at']}"
    if outcome in ('completed', 'ok'):
        return 'Finished'
    # The computer said it stopped the turn itself (its clean stop), even when its completion never reached the hub.
    stopped = clean_stop_reported(c, row['id'])
    if stopped:
        return stopped
    result = json.loads(row['result'] or '{}')
    if result.get('text') == RESTART_TEXT:
        return RESTART_TEXT
    # A saved pause event or late yield report explains even an expired lease. Stop above still takes precedence.
    yielded = paused(c, row['id'], row['state'], row['result'], row['stop_requested_at'])
    if yielded:
        return scrub(yielded)[:500]
    if row['state'] == 'expired':
        capped = c.execute(
            "SELECT detail FROM events WHERE target=? AND action=? LIMIT 1", (row['id'], CAP_EVENT)
        ).fetchone()
        if capped:
            return scrub(json.loads(capped[0]).get('reason') or 'Ended by the server')[:500]
        if not row['started_at'] and row['final_text'] == LAPSED + '.':
            found = c.execute('SELECT label FROM runners WHERE id=?', (row['runner_id'],)).fetchone()
            return scrub(LAPSED_NAMED.format(computer=found['label'])) if found and found['label'] else LAPSED
        if not row['started_at'] and row['final_text'] == HANDED_BACK + '.':
            return HANDED_BACK
        return 'Computer lost or heartbeat stopped (attempt lease expired)'
    if row['state'] == 'failed' and not row['started_at'] and row['final_text'] and not row['result']:
        # Failed by the server before its computer started it (execution.expire, settle_unstarted, after
        # PRE_START_TRIES or SAME): the text it saved says why, where a fallback would say a process failed.
        return scrub(row['final_text'])[:500]
    # The newest terminal cause wins over a primary model that failed before a fallback succeeded.
    events = c.execute(
        "SELECT kind,payload FROM attempt_events WHERE attempt_id=? "
        "AND kind IN ('error','diagnostic') ORDER BY seq DESC LIMIT 50",
        (row['id'],),
    ).fetchall()
    for ev in events:
        p = json.loads(ev['payload'])
        if p.get('end_reason'):
            return scrub(p['end_reason'])[:500]
    for ev in events:
        p = json.loads(ev['payload'])
        if p.get('runner_error'):
            continue
        if p.get('process_exit') and isinstance(p.get('exit_code'), int):
            code = p['exit_code']
            if p.get('oom_killed') is True:
                return 'OOM-killed (reported by the runner)'
            detail = p.get('process_exit_detail')
            if isinstance(detail, str) and detail.strip():
                return scrub(detail)[:500]
            return f'Process exited (signal {-code})' if code < 0 else f'Process exited (exit code {code})'
        if ev['kind'] == 'error' and p.get('error'):
            err = p['error']
            if isinstance(err, dict):
                err = json.dumps(err, ensure_ascii=False)
            code = p.get('code') or ''
            from clients.gateway import edge_summary

            # A Cloudflare 5xx page says only its status, host and ray id worth keeping (what support looks it up by).
            err = edge_summary(err) or err
            return scrub('Model error' + (' (' + str(code) + ')' if code else '') + ': ' + str(err))[:500]
    for ev in events:
        p = json.loads(ev['payload'])
        if p.get('runner_error'):
            return scrub(str(p.get('error_type') or 'Runner error') + ': ' + str(p['runner_error']))[:500]
    return scrub(
        result.get('error')
        or result.get('reason')
        or (
            'Process interrupted (no exit status reported)'
            if outcome == 'interrupted'
            else 'Process failed (no exit status reported)'
        )
    )[:500]


def finish(c, aid, outcome, summary=''):
    row = c.execute('SELECT * FROM attempts WHERE id=?', (aid,)).fetchone()
    if not row:
        return
    ensure(c, aid)
    c.execute(
        'UPDATE attempt_diagnostics SET end_reason=?,ended_at=?,stalled_at=NULL WHERE attempt_id=?',
        (reason(c, row, outcome, summary), row['finished_at'] or H.now(), aid),
    )


def restored(c, aid):
    ensure(c, aid)
    c.execute(
        'UPDATE attempt_diagnostics SET end_reason=NULL,ended_at=NULL,stalled_at=NULL,heartbeat_at=? '
        'WHERE attempt_id=?',
        (H.now(), aid),
    )


METADATA_COLUMNS = 'end_reason,ended_at,last_event,last_event_at,heartbeat_at,stalled_at'


def metadata(c, aid):
    from .read_cache import one

    return _metadata(one(c, f'SELECT {METADATA_COLUMNS} FROM attempt_diagnostics WHERE attempt_id=?', (aid,)))


def metadata_many(c, aids):
    """{run id: `metadata`} for every one of `aids`, read in one statement per 500."""
    found = {}
    for part in H.chunks(aids):
        for row in c.execute(
            f'SELECT attempt_id,{METADATA_COLUMNS} FROM attempt_diagnostics '
            f"WHERE attempt_id IN ({','.join('?' * len(part))})",
            part,
        ):
            found[row['attempt_id']] = row
    return {aid: _metadata(found.get(aid)) for aid in aids}


def _metadata(row):
    return {
        'end_reason': row['end_reason'] if row else None,
        'ended_at': row['ended_at'] if row else None,
        'last_event': row['last_event'] if row else None,
        'last_event_at': row['last_event_at'] if row else None,
        'last_heartbeat_at': row['heartbeat_at'] if row else None,
        'stalled': bool(row and row['stalled_at']),
        'stalled_at': row['stalled_at'] if row else None,
        'stall_minutes': STALL_MINUTES,
    }


def sweep_due(c, at=None, listening_since=None) -> bool:
    """Whether `sweep` would write now, one check per write of its: asked on a read, so an idle minute takes no lock."""
    at = at or H.now()
    cutoff, old = H.shift(at, seconds=-STALL_MINUTES * 60), H.shift(at, days=-7)
    return bool(
        c.execute(
            "SELECT 1 FROM attempts a LEFT JOIN attempt_diagnostics d ON d.attempt_id=a.id "
            "WHERE a.state IN ('leased','running') AND (d.attempt_id IS NULL OR (d.stalled_at IS NULL AND "
            "max(coalesce(d.heartbeat_at,a.created_at),coalesce(d.last_event_at,a.created_at))<=?)) LIMIT 1",
            (cutoff,),
        ).fetchone()
        or any(_cap_candidates(c, at, listening_since))
        or c.execute('SELECT 1 FROM attempt_diagnostics WHERE stderr_at<? LIMIT 1', (old,)).fetchone()
        or c.execute('SELECT 1 FROM attempt_diagnostics WHERE failed_tools_at<? LIMIT 1', (old,)).fetchone()
    )


def sweep(c, at=None, listening_since=None):
    at = at or H.now()
    cutoff = H.shift(at, seconds=-STALL_MINUTES * 60)
    # Include leased attempts, which might never have reached started. Never change their lifecycle or lease.
    c.execute(
        "INSERT OR IGNORE INTO attempt_diagnostics(attempt_id) SELECT id FROM attempts "
        "WHERE state IN ('leased','running')"
    )
    # Only a run not yet marked: one already stalled keeps its first mark, and rewriting it every minute dirtied the
    # page for nothing.
    c.execute(
        "UPDATE attempt_diagnostics SET stalled_at=? WHERE attempt_id IN "
        "(SELECT a.id FROM attempts a JOIN attempt_diagnostics d ON d.attempt_id=a.id "
        "WHERE a.state IN ('leased','running') AND d.stalled_at IS NULL AND max(coalesce(d.heartbeat_at,a.created_at),"
        "coalesce(d.last_event_at,a.created_at))<=?)",
        (at, cutoff),
    )
    cap(c, at, listening_since)
    c.execute(
        'UPDATE attempt_diagnostics SET stderr_tail=NULL,stderr_at=NULL WHERE stderr_at<?', (H.shift(at, days=-7),)
    )
    c.execute(
        'UPDATE attempt_diagnostics SET failed_tools=NULL,failed_tools_at=NULL WHERE failed_tools_at<?',
        (H.shift(at, days=-7),),
    )


def max_run_minutes(c, bot):
    """The bot's own limit, read as the runner reads it (runner-rs execute.rs): a number or a numeric text."""
    row = BS.one(c, bot)
    try:
        return float(H._json(row[0], {}).get('max_run_minutes') or MAX_RUN_MINUTES) if row else MAX_RUN_MINUTES
    except (TypeError, ValueError):
        return MAX_RUN_MINUTES


def _cap_candidates(c, at, listening_since=None):
    """(row, its limit in minutes, silent since) of each live run `cap` ends now, for it and `sweep_due`."""
    cutoff = H.shift(at, seconds=-STALL_MINUTES * 60)
    for row in c.execute(
        "SELECT a.id,a.bot_id,a.started_at,max(a.started_at,coalesce(d.heartbeat_at,''),"
        "coalesce(d.last_event_at,'')) AS seen FROM attempts a "
        "LEFT JOIN attempt_diagnostics d ON d.attempt_id=a.id "
        "WHERE a.state IN ('leased','running') AND a.started_at IS NOT NULL "
        "AND NOT EXISTS(SELECT 1 FROM events e WHERE e.target=a.id AND e.action=?)",
        (CAP_EVENT,),
    ).fetchall():
        minutes = max_run_minutes(c, row['bot_id'])
        seen = max(row['seen'], listening_since or '')
        if H.shift(row['started_at'], seconds=(minutes + MAX_RUN_GRACE_MINUTES) * 60) <= at and seen <= cutoff:
            yield row, minutes, seen


def cap(c, at, listening_since=None):
    """End a run the computer has gone silent on, once it is past its limit plus the grace.

    Silent means no heartbeat or event for STALL_MINUTES; past means started more than max_run_minutes plus
    MAX_RUN_GRACE_MINUTES ago. Silence is counted only from listening_since, when this server began listening, so a
    server outage is never the computer's silence. The lease lapses now and execution.expire ends the run on its
    existing path. That path never extends a capped run (execution.expire reads CAP_EVENT), and the reason names the
    cap. A run whose computer still heartbeats is left to the runner's own limit."""
    now = H.now()
    for row, minutes, seen in _cap_candidates(c, at, listening_since):
        reason = (
            f'Ended by the server: no heartbeat for {STALL_MINUTES} minutes, more than '
            f'{MAX_RUN_GRACE_MINUTES} minutes past max_run_minutes ({minutes:g} minutes)'
        )
        H.event(
            c,
            H.TICO_ACTOR,
            CAP_EVENT,
            row['id'],
            {'bot': row['bot_id'], 'max_run_minutes': minutes, 'silent_since': seen, 'reason': reason},
        )
        c.execute('UPDATE attempts SET lease_until=? WHERE id=?', (now, row['id']))


def stalled_runs(c, who, auth):
    from .stream_capture import require_run
    from .store import Problem

    rows = []
    for r in c.execute(
        "SELECT a.id,a.bot_id FROM attempts a JOIN attempt_diagnostics d ON d.attempt_id=a.id "
        "WHERE a.state IN ('leased','running') AND d.stalled_at IS NOT NULL ORDER BY d.stalled_at LIMIT 200"
    ):
        try:
            require_run(c, who, auth, r['id'])
        except Problem:
            continue
        rows.append({'run': r['id'], 'bot': r['bot_id'], **metadata(c, r['id'])})
    return rows


def runner_error(c, aid):
    """What run `aid`'s computer said stopped it from starting the run (its `runner_error` diagnostic), or '' when it
    said nothing: a hand-back with no reason (Tico unreachable for a moment, a person's Stop) is a hiccup, never
    counted."""
    for row in c.execute(
        "SELECT payload FROM attempt_events WHERE attempt_id=? AND kind='diagnostic' ORDER BY seq DESC LIMIT 20", (aid,)
    ):
        try:
            payload = json.loads(row[0])
        except ValueError:
            continue
        said = payload.get('runner_error') if isinstance(payload, dict) else None
        if said:
            return scrub(' '.join(str(said).split()))[:500]
    return ''


def stuck(c, row):
    """The reason this handed-back run (its attempt already expired) is the SAME'th in a row on its job, or ''."""
    if not row['job_id'] or row['stop_requested_at']:
        return ''
    why = runner_error(c, row['id'])
    if not why:
        return ''
    for count, run in enumerate(
        c.execute(
            "SELECT id,state,started_at,final_text FROM attempts WHERE job_id=? "
            "ORDER BY created_at DESC,rowid DESC LIMIT ?",
            (row['job_id'], SAME),
        ).fetchall()
    ):
        if (
            run['started_at']
            or run['state'] != 'expired'
            or not str(run['final_text'] or '').startswith(HANDED_BACK)
            or runner_error(c, run['id']) != why
        ):
            return ''
        if count + 1 >= SAME:
            return why
    return ''


def lapsed_in_a_row(c, job_id):
    """How many of the job's latest runs in a row (up to SAME) its computer took and went silent on before starting
    them (execution.expire saves LAPSED on each). A run that started, a hand-back, a lapse Tico excused (its own cut,
    a planned yield: no LAPSED) or a lapse on another computer ends the row: Agent Ops is told one computer took them."""
    count, computer = 0, None
    for row in c.execute(
        "SELECT state,started_at,final_text,runner_id FROM attempts WHERE job_id=? "
        "ORDER BY created_at DESC,rowid DESC LIMIT ?",
        (job_id, SAME),
    ):
        if row['started_at'] or row['state'] != 'expired' or not str(row['final_text'] or '').startswith(LAPSED):
            break
        if count and row['runner_id'] != computer:
            break
        computer = row['runner_id']
        count += 1
    return count
