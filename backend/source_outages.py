"""Outside failures have one durable incident, independent of bot/task recovery.

Only transitions send notes. A changed waiter count or repeated failed probe updates the same incident; neither
opens work nor wakes a manager. Source keys are digests and notices carry no task, login name or provider error.
"""

import hashlib
import json

from .store import H
from . import bot_settings as BS

PREFIX = 'source-outage:'


def observe(c, source, kind, *, waiting=0, until=None, active=True, since=None):
    """Record an observation in the caller's transaction; a rollback also rolls back the notice."""
    key = PREFIX + hashlib.sha256(source.encode()).hexdigest()[:32]
    saved = c.execute('SELECT value FROM registry_metadata WHERE key=?', (key,)).fetchone()
    old = H._json(saved[0], {}) if saved else {}
    if not active and not old.get('active'):
        return
    if (
        old.get('active') == bool(active)
        and old.get('kind') == kind
        and old.get('waiting') == int(waiting)
        and old.get('until') == until
    ):
        return
    now = H.now()
    record = {
        'source': source,
        'kind': kind,
        'active': bool(active),
        'since': old.get('since') if old.get('active') else since or now,
        'waiting': int(waiting),
        'until': until,
        'updated': now,
    }
    c.execute(
        'INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        (key, json.dumps(record)),
    )
    if bool(old.get('active')) == bool(active):
        return
    transition = 'waiting' if active else 'restored'
    expected = (
        (
            until[:16].replace('T', ' ') + ' UTC'
            if until and until > now
            else 'checking availability now'
            if until
            else 'unknown; checked automatically'
        )
        if active
        else 'available now'
    )
    text = (
        f"{kind}: {'waiting' if active else 'available again'}. Since {record['since'][:16].replace('T', ' ')} UTC; "
        f"{int(waiting)} turns waiting. Expected return: {expected}."
    )
    # The pipeline that builds the software names its own manager: Product, or Engineering of the pair it replaced.
    # Never assume the company's bot slug.
    from . import pipeline_rights

    managers = {
        r[0]
        for r in c.execute(
            "SELECT manager_id FROM pipelines WHERE preset IN ('engineering', 'features') AND retired_at IS NULL "
            "AND manager_id IS NOT NULL AND manager_id<>''"
        )
    }
    recipients = {pipeline_rights.canonical(c, x) for x in managers}
    for target in sorted(recipients):
        bot = H.bot(c, H.actor_id(target))
        if not bot or bot['state'] in ('planned', 'archived'):
            continue
        H.say(
            c,
            H.TICO_ACTOR,
            target,
            text,
            kind='notice',
            refs={
                'quiet': True,
                'source_outage': {
                    'key': key,
                    'state': transition,
                    **{k: record[k] for k in ('kind', 'since', 'waiting', 'until')},
                },
            },
        )
    H.event(
        c,
        H.TICO_ACTOR,
        'source_outage.' + transition,
        key,
        {k: record[k] for k in ('kind', 'since', 'waiting', 'until')},
    )


def sync(c, settings):
    """Observe persisted login holds and the computer's busy brake each scheduler tick.

    A reset permits one probe; it does not claim the source recovered. A successful turn removes the login hold,
    which ends the incident. Expired reset times are never presented as future availability.
    """
    from . import execution, login_holds, performance

    seen = set()
    holds = [h for h in login_holds.every(c) if h.get('runner_id') and h.get('runtime')]
    now_ts = H.parse_ts(H.now()).timestamp()
    # Keep capacity transitions in runner ID order even when filtering revocations changes the scan order.
    runner_ids = [r[0] for r in c.execute('SELECT id FROM runners WHERE revoked_at IS NULL ORDER BY id')]
    loads = performance.load_statuses(c, runner_ids, now=now_ts)
    overloaded = [rid for rid in runner_ids if loads[rid]['overloaded']]
    # Only a held login or a busy computer reports how many turns wait on it. Read before the batching below, so each
    # count is of the turns that waited, not of the digests that carry them.
    queued = []
    if holds or overloaded:
        queued = [
            dict(r)
            for r in c.execute(
                "SELECT j.bot_id,count(*) n,a.runner_id FROM jobs j JOIN assignments a ON a.bot=j.bot_id "
                "JOIN bot_config bc ON bc.bot=j.bot_id WHERE j.state='queued' GROUP BY j.bot_id,a.runner_id"
            )
        ]
    counts = {}
    for row in queued if holds else ():
        config = H._json(BS.one(c, row['bot_id'])[0], {}) or {}
        primary = execution.login_key(c, settings, row['runner_id'], row['bot_id'], config)
        last = execution.last_limit(c, row['bot_id'])
        ended = login_holds.for_attempt(c, last['id']) if last else {}
        keys = set()
        if ended:
            keys.add((ended['runner_id'], ended.get('profile') or '', ended['runtime']))
        if not execution.fallback_choice(c, settings, row['runner_id'], row['bot_id'], config):
            keys.add(primary)
        for key in keys:
            counts[key] = counts.get(key, 0) + row['n']
    for bot in batchable_bots(c):
        # Reuse wake batching's history/digest carrier; retries retain their own jobs and checkpoints.
        if execution.cooling_off(c, settings, bot):
            batch_waiters(c, bot)
    for hold in holds:
        source = login_holds.key(hold['runner_id'], hold.get('profile'), hold['runtime'])
        count = counts.get((hold['runner_id'], hold.get('profile') or '', hold['runtime']), 0)
        kind = (
            'Tico AI Gateway'
            if hold.get('profile') == login_holds.GATEWAY
            else f"{hold['runtime'].capitalize()} "
            + ('provider capacity' if hold.get('capacity') else 'subscription quota')
        )
        observe(c, source, kind, waiting=count, until=hold.get('until'), since=hold.get('since'))
        seen.add(PREFIX + hashlib.sha256(source.encode()).hexdigest()[:32])
    for runner_id in overloaded:
        source = 'computer:' + runner_id
        observe(c, source, 'Computer capacity', waiting=sum(x['n'] for x in queued if x['runner_id'] == runner_id))
        seen.add(PREFIX + hashlib.sha256(source.encode()).hexdigest()[:32])
    for key, raw in c.execute('SELECT key,value FROM registry_metadata WHERE key LIKE ?', (PREFIX + '%',)).fetchall():
        value = H._json(raw, {}) or {}
        if value.get('active') and key not in seen:
            # The digest is already the durable identity; finish through the same transition writer without hashing twice.
            _finish(c, key, value)


def _finish(c, key, value):
    # The raw identity stays in private metadata; notices and transition events use only its digest.
    source = value.get('source')
    if source:
        observe(c, source, value['kind'], active=False)


# Bots with two or more queued Tico notices in one room. The index and the join order are fixed: without statistics
# SQLite starts from every notice Tico ever sent, where the queue holds a few rows.
BATCHABLE_SQL = (
    "SELECT j.bot_id FROM jobs j INDEXED BY jobs_queued JOIN assignments a ON a.bot=j.bot_id "
    "JOIN bot_config bc ON bc.bot=j.bot_id CROSS JOIN message_refs m ON m.id=j.message_id "
    "WHERE j.state='queued' AND j.attempt_id IS NULL AND j.redirect=0 "
    "AND m.sender_id=? AND m.kind='notice' AND m.deleted_at IS NULL AND m.ref_quiet=0 AND m.ref_command=0 "
    "GROUP BY j.bot_id,m.conversation_id HAVING count(*)>1"
)


def batchable_bots(c):
    """The bots `batch_waiters` may have work for. `_batch_groups` decides: it also reads each notice's task and cause."""
    return sorted({row[0] for row in c.execute(BATCHABLE_SQL, (H.TICO_ACTOR,))})


def _batch_groups(c, bot):
    """The bot's queued Tico notices that one wake can carry: two or more about one task in one room."""
    groups = {}
    for row in c.execute(
        "SELECT j.*,m.conversation_id,m.refs FROM jobs j JOIN message_refs m ON m.id=j.message_id "
        "WHERE j.bot_id=? AND j.state='queued' AND j.attempt_id IS NULL AND j.redirect=0 "
        "AND m.sender_id=? AND m.kind='notice' AND m.deleted_at IS NULL "
        "AND m.ref_quiet=0 AND m.ref_command=0 "
        "ORDER BY j.created_at,j.rowid",
        (bot, H.TICO_ACTOR),
    ).fetchall():
        refs = H._json(row['refs'], {}) or {}
        if refs.get('caused_by', '').startswith('human:') or refs.get('wake_digest'):
            continue
        groups.setdefault((row['conversation_id'], H._task_ref(refs.get('task'))), []).append(dict(row))
    return [jobs for jobs in groups.values() if len(jobs) > 1]


def batch_waiters(c, bot):
    from . import wake_presets

    for jobs in _batch_groups(c, bot):
        wake_presets._release(c, bot, jobs)
