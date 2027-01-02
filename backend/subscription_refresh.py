"""Explicit, bounded runner reads of provider allowance. Credentials stay on the computer."""

import json
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import Request
from pydantic import Field

from clients.harness_manifests import caps

from . import api_routing
from . import hubdb as H, models as M
from . import plan_exits, runner_online
from .repositories import metadata, save_metadata
from .store import Problem
from .api_contract import api_v2
from .deps import Injected

LIFETIME = 120
COOLDOWN = 60


class Refresh(M.Contract):
    runner_id: M.ID
    profile: M.Slug
    runtime: M.WeeklyRuntime


class PlanRead(M.Contract):
    """A plan's usage window reported by a computer (`request_plan_read` / periodic Antigravity poll)."""

    used_percent: float = Field(ge=0, le=100, allow_inf_nan=False)
    resets_at: str | None = Field(
        default=None, max_length=40
    )  # an ISO instant with its offset, or null right after reset


class Report(M.Contract):
    # A plan's read names its plan (`subscription`, `plan`/`five_hour`) and no profile; a computer's own login names its profile.
    profile: M.Slug | Literal[''] = ''
    runtime: M.WeeklyRuntime
    state: Literal['succeeded', 'unavailable', 'failed']
    weekly: M.SubscriptionWeekly | None = None
    subscription: M.ID | None = None
    plan: PlanRead | None = None
    five_hour: PlanRead | None = None


def key(runner, profile, runtime):
    return f'subscription-refresh:{runner}:{profile}:{runtime}'


def view(value):
    result = {k: v for k, v in value.items() if k != 'weekly'}
    if result.get('state') == 'requested' and result['expires_at'] <= H.now():
        result['state'] = 'expired'
    return result


def signin_key(runner, profile):
    return f'subscription-reading-after:{runner}:{profile}'


def signin_after(c, runner, profile):
    return metadata(c, signin_key(runner, profile))


def invalidate_signin(c, runner, profile, runtime, at):
    if profile:
        value = signin_after(c, runner, profile)
        save_metadata(c, signin_key(runner, profile), {**value, runtime: at})
        storage_key = key(runner, profile, runtime)
        refresh = metadata(c, storage_key)
        if refresh and refresh['state'] == 'requested':
            save_metadata(c, storage_key, {**refresh, 'state': 'failed', 'updated_at': at})


def request_refresh(c, auth, who, body):
    auth.domain(who)
    runner = c.execute(
        'SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL', (body.runner_id,)
    ).fetchone()
    if (
        not runner
        or who.role not in ('human', 'owner')
        or not (auth.bot_admin(who) or runner['owner_id'] == H.actor_id(who.actor))
    ):
        raise Problem('forbidden', 'Only a computer operator or administrator can refresh weekly usage', 403)
    row = c.execute(
        'SELECT runtimes FROM computer_profiles WHERE runner_id=? AND profile=?', (body.runner_id, body.profile)
    ).fetchone()
    state = json.loads(row[0] or '{}').get(body.runtime) if row else None
    if state is None:
        raise Problem('not_found', 'Subscription runtime not found on this computer', 404)
    if c.execute(
        "SELECT 1 FROM model_logins WHERE runner_id=? AND profile=? AND runtime=? "
        "AND state IN ('requested','starting','waiting','finishing') AND expires_at>?",
        (body.runner_id, body.profile, body.runtime, H.now()),
    ).fetchone():
        raise Problem('busy', 'Finish signing in before refreshing weekly usage', 409)
    storage_key = key(body.runner_id, body.profile, body.runtime)
    old = metadata(c, storage_key)
    same_signin = old and old['requested_at'] >= signin_after(c, body.runner_id, body.profile).get(body.runtime, '')
    if same_signin and (
        (old['state'] == 'requested' and old['expires_at'] > H.now())
        or old['requested_at'] > H.shift(H.now(), seconds=-COOLDOWN)
    ):
        return view(old)
    now = H.now()
    value = {
        'id': H.new_id(),
        'profile': body.profile,
        'runtime': body.runtime,
        'state': 'requested',
        'requested_at': now,
        'updated_at': now,
        'expires_at': H.shift(now, seconds=LIFETIME),
        'weekly': old.get('weekly'),
    }
    # Only a runtime whose weekly usage can be read on demand (`weekly_usage = "refresh"`) is asked.
    if caps(body.runtime).get('weekly_usage') != 'refresh':
        value['state'] = 'unavailable'
    elif state.get('signed_in') is False:
        raise Problem('signed_out', 'Sign in before refreshing this subscription', 409)
    elif not runner_online.is_online(runner['last_seen_at']):
        raise Problem('offline', 'This computer is offline; its last weekly reading is unchanged', 409)
    elif len(pending(c, body.runner_id)) >= 5:
        raise Problem('busy', 'This computer already has weekly refreshes queued; try again shortly', 409)
    save_metadata(c, storage_key, value)
    H.event(c, who.actor, 'subscription.refresh_requested', body.profile, body.model_dump())
    return view(value)


def pending(c, runner, exits=None, *, write=False):
    prefix = f'subscription-refresh:{runner}:'
    # LIKE is unnecessary: runner IDs may contain wildcard characters.
    rows = c.execute('SELECT value FROM registry_metadata WHERE substr(key,1,?)=? ORDER BY key', (len(prefix), prefix))
    reads = [
        view(value)
        for row in rows
        if (value := json.loads(row[0])).get('state') == 'requested' and value['expires_at'] > H.now()
    ]
    return (reads + plan_pending(c, runner, exits, write=write))[:5]


def report(c, runner, rid, body):
    from .subscriptions import weekly_snapshot

    if body.subscription:
        return plan_report(c, runner, rid, body)
    storage_key = key(runner, body.profile, body.runtime)
    value = metadata(c, storage_key)
    if not value or value['id'] != rid:
        raise Problem('not_found', 'Weekly refresh request not found', 404)
    if value['requested_at'] < signin_after(c, runner, body.profile).get(body.runtime, ''):
        raise Problem('changed', 'Sign-in changed after this refresh was requested', 409)
    if value['state'] != 'requested' or value['expires_at'] <= H.now():
        return view(value)
    row = c.execute(
        'SELECT runtimes FROM computer_profiles WHERE runner_id=? AND profile=?', (runner, body.profile)
    ).fetchone()
    state = json.loads(row[0] or '{}').get(body.runtime) if row else None
    weekly = weekly_snapshot(body.weekly.model_dump()) if body.weekly else None
    if weekly:
        # A named login's refresh is never a plan's reading, whatever the computer sent: no provenance is kept.
        weekly['origin'] = weekly['subscription_id'] = None
    if body.state == 'succeeded' and (
        not weekly
        or H.parse_ts(weekly['reported_at']) < H.parse_ts(value['requested_at'])
        or state is None
        or state.get('signed_in') is False
    ):
        raise Problem('invalid', 'Weekly refresh has no current valid reading', 422)
    value.update(state=body.state, updated_at=H.now())
    if body.state == 'succeeded':
        value['weekly'] = weekly
    save_metadata(c, storage_key, value)
    return view(value)


# A Claude plan's usage, read on demand (Settings > Providers: the refresh button beside the plan).
#
# The server asks one online computer that has the plan to read its week, and gives it the plan's setup-token for that one
# read. A setup-token may only run prompts (Claude Code refuses it `/usage`), so the computer runs a one-line prompt on
# Haiku in an empty home of its own (runner-rs subscription_refresh.rs `read_claude_plan`) and sends back the week from
# the rate-limit event that turn prints, as any turn's reading. The server keeps it as the plan's reading, which
# `_plan_usage` takes like a turn's (origin "subscription", this plan's). The read spends a few tokens of the plan. Only a
# Claude setup-token is read this way: it does not rotate, so a read elsewhere cannot strand the login. A ChatGPT login's
# refresh token rotates, so its week still comes from its computers' runs.
PLAN_CAPABILITY = 'plan_usage_v1'  # what a runner says it can do a Claude setup-token read
AGY_CAPABILITY = 'antigravity_usage_v1'  # what a runner says it can do an Antigravity `agy usage --json` read
AGY_ACP_CAPABILITY = 'antigravity_acp_v1'
PLAN_PREFIX = 'subscription-usage:'
PLAN_WEEK = timedelta(days=8)  # the longest a week runs from its reading to its reset (subscriptions.WINDOWS)
AGY_FIVE_HOUR = timedelta(hours=6)
# Antigravity launches `agy` (~1 GB unpack), so normal polling is every 3 hours; when blocked/at 100% it polls every
# 30 minutes and right after a known reset timestamp so early resets or credits are caught without staying deadlocked.
AGY_USAGE_EVERY = 3 * 60 * 60
AGY_BLOCKED_EVERY = 30 * 60
AGY_RESET_GRACE = 60
AGY_BACKOFF = (5 * 60, 15 * 60, 30 * 60, 60 * 60, AGY_USAGE_EVERY)


class _NeedWrite(Exception):
    """Raised on a read-only runner poll when a scheduled Antigravity usage read must be recorded."""


def _instant(text):
    """An ISO instant with its offset, in UTC; None for anything else."""
    try:
        when = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return when.astimezone(timezone.utc) if when.tzinfo else None


def plan_key(sid: str) -> str:
    return PLAN_PREFIX + sid


def plan_reading(value):
    """The plan's last reading as a read reported it (validated where `_plan_usage` reads it), or None."""
    return (value or {}).get('reading')


def plan_view(value):
    """The plan's refresh as Settings > Providers shows it: `state` ("requested", "succeeded", "failed", "unavailable",
    "expired") and when it was asked; None when never asked."""
    request = (value or {}).get('request')
    if not request:
        return None
    state = request.get('state')
    if state == 'requested' and request['expires_at'] <= H.now():
        state = 'expired'
    return {'state': state, 'requested_at': request['requested_at']}


def _can_read_plan(runner, kind='claude_token'):
    from . import model_login

    if not model_login._online(runner):
        return False
    runner_caps = H._json(runner['capabilities'], []) or []
    if kind == 'antigravity_login':
        return AGY_CAPABILITY in runner_caps and AGY_ACP_CAPABILITY in runner_caps
    return PLAN_CAPABILITY in runner_caps


def _agy_installed(runner):
    ready = H._json(runner['readiness'], {}) or {}
    if not isinstance(ready, dict):
        return False
    runtimes = ready.get('runtimes') or {}
    agy = runtimes.get('antigravity') if isinstance(runtimes, dict) else None
    return isinstance(agy, dict) and bool(agy.get('installed'))


def _plan_computers(c, sub, route):
    from .agent_subscriptions import provider_runners

    if route:
        return {route.runner_id} if route.runner_id else set()
    ids = set(provider_runners(c, sub))
    # When all bots temporarily switch off Antigravity (e.g. while at 100%), the owner's own online computers still
    # belong to the same trust boundary and can refresh/poll their personal Antigravity plan so resets are detected.
    if sub['kind'] == 'antigravity_login' and (sub.get('owner_id') or '').startswith('human:'):
        person = sub['owner_id'].removeprefix('human:')
        for row in c.execute('SELECT id FROM runners_with_state WHERE revoked_at IS NULL AND owner_id=?', (person,)):
            ids.add(row['id'])
    return ids


def _ready_plan_computers(c, sub, route):
    computers = _plan_computers(c, sub, route)
    if not computers:
        return [], False
    rows = []
    for runner_id in sorted(computers):
        row = c.execute('SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL', (runner_id,)).fetchone()
        if row and _can_read_plan(row, sub['kind']):
            rows.append(row)
    if sub['kind'] == 'antigravity_login':
        rows.sort(key=lambda r: (not _agy_installed(r), r['id']))
    return [r['id'] for r in rows], True


def request_plan_read(c, sid, actor):
    """Ask a computer that has the plan to read its usage now: one read at a time, and not again within COOLDOWN.
    The route admits admins/plan owners. Returns the plan's refresh (`view`)."""
    from . import model_subscriptions as MS

    sub = MS.row(c, sid)
    if not sub:
        raise Problem('not_found', 'Subscription not found', 404)
    routed_codex = sub['kind'] == plan_exits.CODEX_KIND and plan_exits.selected(c, sub)
    if routed_codex and sub['status'] == 'needs_reconnect':
        raise Problem('signed_out', 'Sign in again before reading this plan', 409)
    if (sub['kind'] == 'claude_login' or routed_codex) and sub['status'] != 'needs_reconnect':
        from . import claude_login

        # A full login's usage is read from its computers with its access token (claude_login.ask_usage).
        return claude_login.ask_usage(c, sid, actor)
    if sub['kind'] not in ('claude_token', 'antigravity_login'):
        raise Problem(
            'unavailable',
            "Only Claude and Antigravity plans are read on demand; a ChatGPT plan's week comes from its computers' runs",
            409,
        )
    if sub['status'] == 'needs_reconnect':
        raise Problem('signed_out', 'Sign in again before reading this plan', 409)
    route = plan_exits.routed(c, sub)
    ready, has_computers = _ready_plan_computers(c, sub, route)
    if not has_computers:
        if route:
            raise Problem('offline', "Waiting for the plan's exit computer", 409)
        raise Problem('no_computer', 'Choose this plan or its pool for an agent on a computer first', 409)
    if not ready:
        if route:
            raise Problem('offline', "Waiting for the plan's exit computer", 409)
        raise Problem('offline', 'Its computers are offline or not yet updated to read usage', 409)
    value = metadata(c, plan_key(sid)) or {}
    old = value.get('request') or {}
    if old and not plan_exits.matches(route, old.get('runner_id'), old.get('exit_generation')):
        old = {}
    now = H.now()
    if (old.get('state') == 'requested' and old.get('expires_at', '') > now) or old.get('requested_at', '') > H.shift(
        now, seconds=-COOLDOWN
    ):
        return plan_view(value)
    runtime = 'antigravity' if sub['kind'] == 'antigravity_login' else 'claude'
    value['request'] = {
        'id': H.new_id(),
        'runner_id': ready[0],
        'runtime': runtime,
        'requested_at': now,
        'updated_at': now,
        'expires_at': H.shift(now, seconds=LIFETIME),
        'state': 'requested',
        **({'exit_generation': route.generation} if route else {}),
    }
    save_metadata(c, plan_key(sid), value)
    H.event(c, actor, 'subscription.usage_requested', sid, {'runner_id': ready[0]})
    return plan_view(value)


def _antigravity_latest_windows(value):
    """Newest reading per window across scheduled reads (`reading`/`five_hour`) and turn readings (`turn_*`)."""
    out = []
    for keys in (('reading', 'turn_weekly'), ('five_hour', 'turn_five_hour')):
        best = None
        best_at = None
        for key_name in keys:
            rec = value.get(key_name)
            if not isinstance(rec, dict):
                continue
            at = _instant(rec.get('reported_at'))
            if best is None or (at is not None and (best_at is None or at >= best_at)):
                best = rec
                best_at = at
        if best is not None:
            out.append(best)
    return out


def _antigravity_is_blocked(c, sid, value, now_at):
    from . import login_holds

    hold = login_holds.get(c, '', login_holds.subscription_login(sid), 'antigravity')
    if hold and (hold.get('until') or '') > H.now():
        return True
    for rec in _antigravity_latest_windows(value):
        used = rec.get('used_percent')
        if not isinstance(used, (int, float)) or used < login_holds.FULL_PCT:
            continue
        resets = _instant(rec.get('resets_at')) if rec.get('resets_at') else None
        if resets is None or resets > now_at:
            return True
    return False


def _antigravity_next_at(now_at, top_pct, plan_when, five_when, blocked=False):
    from . import login_holds

    interval = (
        AGY_BLOCKED_EVERY if (blocked or (top_pct is not None and top_pct >= login_holds.FULL_PCT)) else AGY_USAGE_EVERY
    )
    candidate = now_at + timedelta(seconds=interval)
    for when in (plan_when, five_when):
        if when is not None and when > now_at:
            after_reset = when + timedelta(seconds=AGY_RESET_GRACE)
            if after_reset < candidate:
                candidate = after_reset
    return candidate.isoformat().replace('+00:00', 'Z')


def _antigravity_reset_passed(value, read_at, now_at):
    """True when a recorded window reset timestamp has already passed since the last scheduled read."""
    read_dt = _instant(read_at)
    for rec in _antigravity_latest_windows(value):
        if not rec.get('resets_at'):
            continue
        when = _instant(rec['resets_at'])
        if when is not None and when <= now_at and (read_dt is None or read_dt < when):
            return True
    return False


def _schedule_antigravity_reads(c, runner, exits, write):
    """Enqueue periodic Antigravity usage reads due on this polling runner (3h normal, 30m while blocked, right after reset)."""
    from . import model_subscriptions as MS

    if not MS._present(c):
        return
    runner_row = c.execute('SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL', (runner,)).fetchone()
    if not runner_row or not _can_read_plan(runner_row, 'antigravity_login'):
        return
    now = H.now()
    now_at = datetime.now(timezone.utc)
    for row in c.execute(f"SELECT * FROM {MS.SUBS} WHERE kind='antigravity_login' AND status<>'needs_reconnect'"):
        sub = dict(row)
        sid = sub['id']
        route = plan_exits.routed(c, sub, exits)
        ready, _ = _ready_plan_computers(c, sub, route)
        if runner not in ready:
            continue
        storage = plan_key(sid)
        value = metadata(c, storage) or {}
        request = value.get('request') or {}
        if request.get('state') == 'requested' and request.get('expires_at', '') > now:
            continue
        schedule = value.get('schedule') or {}
        failures = int(schedule.get('failures') or 0)
        # If the previous request expired without reporting, record backoff instead of re-dispatching every 15s.
        if (
            request.get('state') == 'requested'
            and request.get('expires_at', '') <= now
            and request.get('id') != schedule.get('expired_id')
        ):
            if not write:
                raise _NeedWrite
            failures += 1
            wait = AGY_BACKOFF[min(failures - 1, len(AGY_BACKOFF) - 1)]
            value['request'] = {**request, 'state': 'expired', 'updated_at': now}
            value['schedule'] = {
                **schedule,
                'failures': failures,
                'expired_id': request.get('id'),
                'next_at': H.shift(now, seconds=wait),
            }
            save_metadata(c, storage, value)
            continue
        next_at = schedule.get('next_at') or ''
        read_at = schedule.get('read_at') or ''
        next_dt = _instant(next_at)
        read_dt = _instant(read_at)
        # Honor exponential backoff after a failure or expiry before overriding with reset/blocked shortcuts.
        if failures > 0 and next_dt is not None and next_dt > now_at:
            continue
        blocked = _antigravity_is_blocked(c, sid, value, now_at)
        due = False
        if read_dt is None and next_dt is None:
            due = True
        elif next_dt is not None and next_dt <= now_at:
            due = True
        elif _antigravity_reset_passed(value, read_at, now_at):
            due = True
        elif blocked and (read_dt is None or read_dt <= now_at - timedelta(seconds=AGY_BLOCKED_EVERY)):
            due = True
        elif next_dt is None and read_dt is not None and read_dt <= now_at - timedelta(seconds=AGY_USAGE_EVERY):
            due = True
        if not due:
            continue
        # Avoid hammering right after a manual or recent request.
        req_dt = _instant(request.get('requested_at'))
        if req_dt is not None and req_dt > now_at - timedelta(seconds=COOLDOWN):
            continue
        chosen = ready[failures % len(ready)]
        if chosen != runner:
            continue
        if not write:
            raise _NeedWrite
        value['request'] = {
            'id': H.new_id(),
            'runner_id': runner,
            'runtime': 'antigravity',
            'source': 'scheduled',
            'requested_at': now,
            'updated_at': now,
            'expires_at': H.shift(now, seconds=LIFETIME),
            'state': 'requested',
        }
        save_metadata(c, storage, value)


def plan_pending(c, runner, exits=None, *, write=False):
    """This computer's reads asked and not yet answered (at most five), as its runner polls them."""
    from . import model_subscriptions as MS

    if exits is None:
        exits = plan_exits.selections(c)
    _schedule_antigravity_reads(c, runner, exits, write)
    rows = c.execute(
        'SELECT key, value FROM registry_metadata WHERE key>=? AND key<?', (PLAN_PREFIX, PLAN_PREFIX[:-1] + ';')
    )
    now = H.now()
    out = []
    for row in rows:
        request = (json.loads(row['value'] or '{}')).get('request') or {}
        if request.get('kind') == 'oauth_usage':
            continue  # a full login's read, polled with its token (backend/claude_login.py)
        if request.get('state') == 'requested' and request.get('runner_id') == runner and request['expires_at'] > now:
            sid = row['key'][len(PLAN_PREFIX) :]
            sub = MS.row(c, sid)
            route = plan_exits.routed(c, sub, exits) if exits and sub else None
            if not plan_exits.matches(route, runner, request.get('exit_generation')):
                continue
            runtime = request.get('runtime') or (
                'antigravity' if sub and sub['kind'] == 'antigravity_login' else 'claude'
            )
            out.append(
                {
                    'id': request['id'],
                    'subscription': sid,
                    'profile': '',
                    'runtime': runtime,
                    'state': 'requested',
                    'requested_at': request['requested_at'],
                    'expires_at': request['expires_at'],
                }
            )
            if len(out) == 5:
                break
    return out


def plan_with_value(c, vault, runner, item, exits=None):
    """The pending read with its plan's credential, for this poll only: the value is never kept in a request, and it
    goes only to a computer the plan is still given to."""
    from . import model_subscriptions as MS

    sid = item['subscription']
    sub = MS.row(c, sid)
    route = plan_exits.routed(c, sub, exits)
    if not sub or sub['status'] == 'needs_reconnect' or runner not in _plan_computers(c, sub, route):
        return item
    if plan_exits.enabled(c):
        request = (metadata(c, plan_key(sid)) or {}).get('request') or {}
        if (
            request.get('id') != item['id']
            or request.get('runner_id') != runner
            or not plan_exits.matches(route, runner, request.get('exit_generation'))
        ):
            return item
    value = MS.value_of(c, vault.cipher, sub)
    if value is None:
        return item
    spec = MS.delivered(sub['kind'], value)
    if spec.get('env'):
        return {**item, 'env': {spec['env']: spec['value']}}
    return {**item, 'value': spec['value']}


def plan_report(c, runner, rid, body):
    """A computer's answer to a read it was asked. A succeeded read with valid window(s) is kept as the plan's reading;
    any other answer ends the read with its state (and schedules backoff for periodic Antigravity polls)."""
    from . import model_subscriptions as MS

    storage = plan_key(body.subscription)
    value = metadata(c, storage) or {}
    request = value.get('request') or {}
    if not request or request.get('id') != rid or request.get('runner_id') != runner:
        raise Problem('not_found', 'Usage request not found', 404)
    sub = MS.row(c, body.subscription)
    route = plan_exits.routed(c, sub) if plan_exits.enabled(c) and sub else None
    if not plan_exits.matches(route, runner, request.get('exit_generation')):
        raise Problem('not_found', 'Usage request not found', 404)
    now = H.now()
    if request['state'] != 'requested' or request['expires_at'] <= now:
        return plan_view(value)
    runtime = request.get('runtime') or ('antigravity' if sub and sub['kind'] == 'antigravity_login' else 'claude')
    now_at = datetime.now(timezone.utc)
    if runtime == 'antigravity':
        plan_when = None
        five_when = None
        top = None
        if body.state == 'succeeded':
            if body.plan is None and body.five_hour is None:
                raise Problem('invalid', 'Antigravity usage has no valid window', 422)
            if body.plan is not None:
                if body.plan.resets_at is not None:
                    plan_when = _instant(body.plan.resets_at)
                    if plan_when is None or not now_at < plan_when <= now_at + PLAN_WEEK:
                        raise Problem('invalid', 'Usage has no current valid week', 422)
                value['reading'] = {
                    'used_percent': body.plan.used_percent,
                    'resets_at': plan_when.isoformat() if plan_when else None,
                    'reported_at': now,
                    'status': None,
                    'origin': 'subscription',
                    'subscription_id': body.subscription,
                }
            else:
                value.pop('reading', None)
            if body.five_hour is not None:
                if body.five_hour.resets_at is not None:
                    five_when = _instant(body.five_hour.resets_at)
                    if five_when is None or not now_at < five_when <= now_at + AGY_FIVE_HOUR:
                        raise Problem('invalid', 'Usage has no current valid 5-hour window', 422)
                value['five_hour'] = {
                    'used_percent': body.five_hour.used_percent,
                    'resets_at': five_when.isoformat() if five_when else None,
                    'reported_at': now,
                    'status': None,
                    'origin': 'subscription',
                    'subscription_id': body.subscription,
                }
            else:
                value.pop('five_hour', None)
            top = max(w.used_percent for w in (body.plan, body.five_hour) if w is not None)
            from . import login_holds

            login_holds.after_reading(
                c,
                body.subscription,
                'antigravity',
                request['requested_at'],
                top,
                weekly_only=(body.five_hour is None),
                now=now,
            )
            blocked = _antigravity_is_blocked(c, body.subscription, value, now_at)
            value['schedule'] = {
                'read_at': now,
                'next_at': _antigravity_next_at(now_at, top, plan_when, five_when, blocked=blocked),
                'failures': 0,
            }
        else:
            schedule = value.get('schedule') or {}
            failures = int(schedule.get('failures') or 0) + 1
            wait = AGY_BACKOFF[min(failures - 1, len(AGY_BACKOFF) - 1)]
            value['schedule'] = {
                **schedule,
                'failures': failures,
                'next_at': H.shift(now, seconds=wait),
            }
        value['request'] = {**request, 'state': body.state, 'updated_at': now}
        save_metadata(c, storage, value)
        return plan_view(value)
    if body.state == 'succeeded':
        when = _instant(body.plan.resets_at) if body.plan and body.plan.resets_at else None
        if when is None or not now_at < when <= now_at + PLAN_WEEK:
            raise Problem('invalid', 'Usage has no current valid week', 422)
        value['reading'] = {
            'used_percent': body.plan.used_percent,
            'resets_at': when.isoformat(),
            'reported_at': now,
            'status': None,
            'origin': 'subscription',
            'subscription_id': body.subscription,
        }
    value['request'] = {**request, 'state': body.state, 'updated_at': now}
    save_metadata(c, storage, value)
    if body.state == 'succeeded':
        from . import login_holds

        # A week with room again ends a weekly hold for one probe turn (login_holds.after_reading).
        login_holds.after_reading(
            c, body.subscription, 'claude', request['requested_at'], body.plan.used_percent, weekly_only=True, now=now
        )
    return plan_view(value)


router = api_routing.router()


@router.post(
    '/api/v2/subscriptions/refresh',
    **api_v2(
        "Subscriptions",
        "refreshSubscriptionWeekly",
        "Request a bounded weekly allowance read on its computer",
        "SubscriptionRefreshResult",
    ),
)
def refresh_subscription(request: Request, body: Refresh, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    return mutate(request, body, lambda c: request_refresh(c, auth, request.state.identity, body))


@router.get('/api/v2/runner-subscription-refreshes')
def runner_refreshes(request: Request, deps: Injected):
    store = deps.store
    who = request.state.identity

    def refreshes(c, *, write=False):
        request.app.state.execution.require_runner(who)
        vault = request.app.state.vault
        exits = plan_exits.selections(c)
        # A plan's read gets its credential here, for this poll only (`plan_with_value`); nothing stores it.
        return {
            'refreshes': [
                plan_with_value(c, vault, who.runner_id, item, exits) if item.get('subscription') else item
                for item in pending(c, who.runner_id, exits, write=write)
            ]
        }

    try:
        with store.read_plan_upkeep() as c:
            answer = refreshes(c, write=False)
            if store.plan_exit_current(c):
                return answer
    except _NeedWrite:
        pass
    with store.transaction() as c:
        return refreshes(c, write=True)


@router.post('/api/v2/runner-subscription-refreshes/{rid}/report')
def report_refresh(request: Request, rid: str, body: Report, deps: Injected):
    mutate = deps.mutate
    who = request.state.identity
    return mutate(
        request,
        body,
        lambda c: (request.app.state.execution.require_runner(who), report(c, who.runner_id, rid, body))[1],
    )
