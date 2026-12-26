"""A usage limit belongs to a provider login, not to the bot that met it.

A login is (computer, subscription profile or "" for the computer's own login, runtime). When the harness reports a structured rate-limit or authentication failure, a hold is saved in the database (`holds`, kind `usage_limit` on the login: backend/holds.py), so it
outlives a restart of the runner or the server:
- until the provider's reset, with a maximum wait of 30 minutes (the reset itself is kept as `reset_at`, which the
  plan's row shows);
- for 30 minutes when a structured rate-limit or authentication failure gives no earlier reset.
While it holds, no bot starts a turn on that login: a bot with a fallback that is ready and not held itself runs
there instead (Dev 137), and only one with none waits. When it ends, one queued job (the probe) may start on the login and
every other job on it waits for that turn's result: a success clears the hold, another limit starts a new window. So a
login sees at most one turn per hold window, however many jobs and bots wait on it. Try now ends the hold early the
same way (`try_now`): one probe, and the cut-short window back if it meets the limit again.

A company subscription given to computers (backend/model_subscriptions.py) is one login wherever it runs: its login is
`sub:<id>` (SUBSCRIPTION) on every computer it is given to, and its hold is keyed without a computer, so a limit met on
one computer holds every computer using it until the reset. The Tico AI Gateway is one login too (GATEWAY): the
company's key, wherever a Tico model runs. A structured rate-limit or authentication failure holds this shared login
for at most 30 minutes.

A hold here is the only record of a usage limit that decides anything: a bot's Rate limited status is the display of
the hold that keeps its next turn waiting (execution.cooling_off), and no job or bot keeps a wait of its own.
"""

import json
import re
from datetime import timedelta, timezone

from clients import gateway

from . import holds
from .store import H

PREFIX = "login-hold:"  # a login's name as an outage source; its hold's holdable_id is the rest
# The hold's fields kept in the row's own columns; the rest are its details.
COLUMNS = {"until": "until_at", "streak": "streak", "probe_job": "probe_job_id", "probe_at": "probe_at"}
OPEN_SQL = (  # holds_open, as holds.OPEN_SQL
    "SELECT * FROM holds INDEXED BY holds_open WHERE kind='usage_limit' AND holdable_type='login' AND released_at IS NULL"
)
MAX_HOLD_SECONDS = 1800
LIMIT_RESET_MAX = 8 * 86400  # a reset further off than a weekly window is not believed
PROBE_STALE = 900  # a probe job that has not started within this long stops holding the others back
LIVE_JOB = ("leased", "running")
CAPACITY_WAIT = 120  # seconds held after a temporary model-capacity refusal
CAPACITY_KIND = "temporary model capacity"
REFUSED_KIND = "refused the request"
PAYMENT_KIND = "payment past due"
PAYMENT_WAIT = 600  # seconds between tries of a plan the provider refused for its billing: back soon after it is paid
BILLING_URL = "https://claude.ai/settings/billing"

# A provider out of capacity for the moment (runner-rs/src/hosts/mod.rs capacity_re): "Selected model is at capacity.
# Please try a different model.", "overloaded_error", HTTP 503, "rate limited, try again in 20s". Quota or billing words
# in the same notice win (_QUOTA_RE): "Quota exceeded. Check your plan and billing details." is the plan's, not a busy
# moment.
_CAPACITY_RE = re.compile(
    r"model is at capacity|no capacity available|\boverloaded(?:_error)?\b|"
    r"\b(?:code|status|http) 503\b|(?:retry|try again) (?:after|in) \d+(?:\.\d+)? ?"
    r"(?:s|secs?|seconds)\b",
    re.I,
)
_QUOTA_RE = re.compile(
    r"hit your (?:usage|session|weekly) limit|usage limit|usage_limit_reached|quota|spend(?:ing)? "
    r"limit|monthly (?:usage |spend(?:ing)? )?limit|out_of_credit|billing|\bresets?\b",
    re.I,
)

_MONTHS = {
    m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)
}
# Claude Code's limit notice: "You've hit your session limit · resets 2:40am (UTC)", "resets 9pm (Europe/Paris)",
# "resets Oct 24, 9am (UTC)" or "resets Oct 24 at 9am (UTC)".
_RESET_RE = re.compile(
    r"\bresets\s+(?:(?P<month>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:,|\s+at)?\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[ap]m)\b\s*(?:\((?P<zone>[^)]+)\))?",
    re.I,
)
# An API's own words with a timestamp: "Your usage window resets at 2026-10-19T00:00:00Z".
_WINDOW_RE = re.compile(r"usage window resets at (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)", re.I)
# The runner's words for an Antigravity quota or rate limit whose reset it read (runner-rs hosts/antigravity.rs):
# "...(QUOTA_EXHAUSTED); it resets at <stamp>".
_RUNNER_RESET_RE = re.compile(r"; it resets at (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)")
# What makes a retry hint (the runner's reset, retryDelay, "Resets in") a usage limit's: Google's quota or rate-limit
# status in the same text. A reset alone names no limit (a 503 or 500 may carry RetryInfo too), and any reset this
# module reads makes the text a limit (run_failures.is_limit), which holds the login for every bot on it.
_LIMITED_RE = re.compile(r"\b(?:QUOTA_EXHAUSTED|RESOURCE_EXHAUSTED)\b|\b(?:Error|HTTP|code) 429\b")
# Antigravity's quota refusal, a Google API error: "...metadata:map[quotaResetDelay:3600s
# quotaResetTimeStamp:2026-11-09T01:05:00Z] reason:QUOTA_EXHAUSTED". The timestamp wins; a delay (a Go duration such as
# 1h2m3.5s) counts from the hit. Both are bounded, so a long or odd notice costs nothing and falls back to the backoff.
# With no quota delay, a plain rate limit's google.rpc.RetryInfo (retryDelay:30s), then Antigravity 1.5's message
# ("... Resets in 4m42s."), as T3 Code's AntigravityTurnOutcome reads them. Antigravity 1.5 may send the same details
# as the HTTP JSON body instead ("quotaResetDelay": "3600s"), pretty-printed or compact: both forms are read.
_FIELD = r'"?\s{0,8}:\s{0,8}"?'
_QUOTA_STAMP_RE = re.compile(
    rf"\bquotaResetTimeStamp{_FIELD}(\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}:\d{{2}}:\d{{2}}(?:\.\d{{1,9}})?Z)"
)
_GO_DURATION = r"((?:\d{1,9}(?:\.\d{1,9})?(?:ns|us|µs|ms|h|m|s)){1,6})(?!\w|\.\d)"
_QUOTA_DELAY_RE = re.compile(rf"\bquotaResetDelay{_FIELD}{_GO_DURATION}")
_RETRY_DELAY_RES = tuple(re.compile(rf"\b{words}{_GO_DURATION}") for words in (f"retryDelay{_FIELD}", "Resets in "))
_GO_PART_RE = re.compile(r"(\d{1,9}(?:\.\d{1,9})?)(ns|us|µs|ms|h|m|s)")
_GO_SECONDS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600}


# A plan the provider refuses for its billing, not its usage: Claude Code's "Claude Code can't use your Claude
# subscription, usually because a payment is past due · Pay or renew at https://claude.ai/settings/billing". Every turn
# on that login fails the same way until someone pays, whichever bot runs it, so it holds the login, never the bot.
_PAYMENT_RE = re.compile(r"can.?t use your claude subscription|payment is past due", re.I)
_CREDIT_RE = re.compile(
    r"\b(?:insufficient credits|credit balance is too low|api_error_402)\b|"
    r"\b(?:http|api error|status|code)[: ]+402\b|\b402 payment required\b",
    re.I,
)


def credit_refusal(notice):
    """A provider refused the request because its credit balance is too low."""
    return bool(_CREDIT_RE.search(str(notice or "")))


def payment(notice):
    """Whether a notice says the provider refused the plan for its billing (a payment past due)."""
    return bool(_PAYMENT_RE.search(str(notice or "")))


_KEY_RE = re.compile(
    r"\b(?:invalid|incorrect)[ _](?:x-)?api[ _-]?key\b|\bapi key (?:has |is |was )?(?:expired|revoked|invalid)\b", re.I
)


def key_refused(notice, *, known_api_key=False):
    """Whether a notice says the provider refused the API key itself. Claude Code can word a refused sign-in the
    same way, with "Please run /login". That notice needs separate evidence that the attempt used an API key."""
    notice = str(notice or "")
    return bool(_KEY_RE.search(notice)) and (known_api_key or "/login" not in notice)


# A provider turning the request down: the turn may carry the login's limit, but this line is what stopped it.
_REFUSED_RE = re.compile(r"\bAPI Error: 4(?!29)\d\d\b|does not support this model", re.I)


def capacity(notice):
    """Whether a limit notice is a provider's temporary model capacity, not a login's quota or plan."""
    notice = str(notice or "")
    return (
        bool(_CAPACITY_RE.search(notice))
        and not _QUOTA_RE.search(notice)
        and not gateway.run_code(notice)
        and not credit_refusal(notice)
    )


def _iso(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


SUBSCRIPTION = "sub:"
# The company's Tico AI Gateway key, as a login: one wherever a Tico model runs (models_preset.GATEWAY_RUNTIME).
GATEWAY = "gateway"
GATEWAY_RUNTIME = "pi"


def key(runner_id, profile, runtime):
    if str(profile or "").startswith(SUBSCRIPTION) or profile == GATEWAY:
        return f"{PREFIX}{profile}|{runtime}"  # one login on every computer it is given to
    return f"{PREFIX}{runner_id}|{profile or ''}|{runtime}"


def gateway_notice(notice):
    """Whether a limit notice is the Tico AI Gateway's (its cap, its rate limit, the company's credit, an outage): the
    company key's wait, never a provider login's."""
    return bool(
        gateway.cap_reached(notice)
        or gateway.out_of_credit(notice)
        or gateway.rate_limited(notice)
        or gateway.run_code(notice) in (gateway.RATE_LIMITED, gateway.UNAVAILABLE)
    )


def gateway_until(notice, hit, reported=None, last=True, floor=1800):
    """How long the Gateway's notice holds it, from `hit`: a cap until the next UTC month (at least `floor`), whatever a
    reported reset says; the company out of credit for its Retry-After (a minute); a rate limit for the reset the runner
    reported, else an hour on the turn it ended (a refused key may have extended an address block) and a minute when
    another model finished the turn. A reset already past (a runner's clock behind) counts as none reported."""
    at = H.parse_ts(hit) if isinstance(hit, str) else hit
    if at is None:
        raise ValueError(f"unreadable limit time: {hit!r}")
    if gateway.cap_reached(notice):
        return _iso(max(at + timedelta(seconds=floor), gateway.month_after(at) + timedelta(seconds=1)))
    said = believable(reported, at) if last else None
    if said:
        return _iso(said)
    wait = gateway.RETRY_AFTER if last and not gateway.out_of_credit(notice) else gateway.GATEWAY_WAIT
    return _iso(at + timedelta(seconds=wait))


def subscription_login(subscription_id):
    return SUBSCRIPTION + subscription_id


def canonical(c, runner_id, profile, runtime, subscription=True, loads=None):
    """The login a profile's turns on `runtime` sign in with, as holds key it: "" (the computer's own) for a profile
    the computer reports shares it (`shared_login`, runner-rs/src/fallback.rs `login`), else the profile.
    Inside a transaction it is answered once: a claim scan asks it per bot and per job, and the runner's readiness
    document is parsed each time. Writes clear the read cache (backend/read_cache.py), so a changed runner is re-read.
    Paid-by holds name the subscription explicitly."""
    from .read_cache import cache

    if loads is not None:
        return _canonical(c, runner_id, profile, runtime, loads)
    values = cache(c)
    if values is None:
        return _canonical(c, runner_id, profile, runtime)
    key = ("login_holds.canonical", runner_id, profile, runtime)
    if key not in values:
        values[key] = _canonical(c, runner_id, profile, runtime)
    return values[key]


def _canonical(c, runner_id, profile, runtime, loads=None):
    from .store import readiness_document
    from .read_cache import one

    row = (
        loads.runner_of(c, runner_id)
        if loads is not None
        else one(c, "SELECT readiness,capabilities FROM runners_with_state WHERE id=?", (runner_id,))
    )
    ready = readiness_document(row["readiness"]) if row else {}
    from .subscriptions import computer_logins

    current = row and computer_logins(row, ready)
    if not profile and current:
        # Keep the physical home as the identity: existing holds on a retained default profile still apply.
        profile = ready['computer_profile']
    if current and profile != ready['computer_profile']:
        return profile  # an older in-flight turn on another home is never folded into the new default
    if not profile:
        return ""
    report = (ready.get("runtimes") or {}).get(runtime) or {}
    report = (report.get("profiles") or {}).get(profile) or report
    return "" if report.get("shared_login") is True else profile


def _login(runner_id, profile, runtime):
    return key(runner_id, profile, runtime)[len(PREFIX) :]


def _hold(row):
    """An open hold row as the login's hold: its details with its end, streak and probe ({} for none)."""
    if not row:
        return {}
    try:
        value = json.loads(row["details"] or "{}")
    except ValueError:
        value = {}
    hold = {**(value if isinstance(value, dict) else {}), **{name: row[col] for name, col in COLUMNS.items()}}
    if hold.get("until") and (since := H.parse_ts(hold.get("since"))):
        hold["until"] = min(hold["until"], _iso(since + timedelta(seconds=MAX_HOLD_SECONDS)))
    return hold


def get(c, runner_id, profile, runtime, loads=None):
    """The hold on the login, as a dict ({} for none). `loads`: the claim's set of every open hold (claim_loads)."""
    login = _login(runner_id, profile, runtime)
    if loads is not None:
        return _hold(loads.holds.get((holds.LOGIN_LIMIT, "login", login, "")))
    return _hold(holds.get(c, holds.LOGIN_LIMIT, "login", login))


def every(c):
    """Every login's hold now, by login."""
    return [_hold(row) for row in c.execute(OPEN_SQL + " ORDER BY holdable_id")]


def _save(c, hold):
    holds.put(
        c,
        holds.LOGIN_LIMIT,
        "login",
        _login(hold["runner_id"], hold["profile"], hold["runtime"]),
        actor=H.TICO_ACTOR,
        details={name: value for name, value in hold.items() if name not in COLUMNS},
        streak=int(hold.get("streak") or 0),
        until_at=hold.get("until"),
        probe_at=hold.get("probe_at"),
        probe_job_id=hold.get("probe_job"),
    )


def _zone(name):
    name = (name or "").strip()
    if not name or name.upper() in ("UTC", "GMT", "Z"):
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        return None


def reset_from_text(text, hit):
    """The reset a limit notice names in words, as a UTC datetime, or None. A time with no date is its next
    occurrence after `hit`, unless that is most of a day away: then the time named has just passed."""
    hit = H.parse_ts(hit) if isinstance(hit, str) else hit
    text = text or ""
    limited = bool(_LIMITED_RE.search(text))
    stamped = (
        _WINDOW_RE.search(text) or _QUOTA_STAMP_RE.search(text) or (limited and _RUNNER_RESET_RE.search(text)) or None
    )
    at = H.parse_ts(stamped[1]) if stamped and hit else None  # one that does not parse falls through to the delay
    if at and hit < at <= hit + timedelta(seconds=LIMIT_RESET_MAX):
        return at
    # The quota's own delay first, then a retry's; one of no time or too far off gives way to the next, and any usable
    # one to a stamp already past or too far off.
    delays = [_QUOTA_DELAY_RE, *(_RETRY_DELAY_RES if limited else ())]
    found = [delay for pattern in delays if (delay := pattern.search(text))]
    for delay in found if hit else ():
        seconds = sum(float(n) * _GO_SECONDS[unit] for n, unit in _GO_PART_RE.findall(delay[1]))
        if 0 < seconds <= LIMIT_RESET_MAX:
            return hit + timedelta(seconds=seconds)
    if at or found:
        return at  # a stamp out of reach is still the notice's reset: believable() turns it away
    match = _RESET_RE.search(text or "")
    if not match or not hit:
        return None
    zone = _zone(match["zone"])
    if zone is None:
        return None
    hour, minute = int(match["hour"]), int(match["minute"] or 0)
    if not (1 <= hour <= 12 and minute < 60):
        return None
    hour = hour % 12 + (12 if match["ampm"].lower() == "pm" else 0)
    local = hit.astimezone(zone)
    if match["month"]:
        month = _MONTHS.get(match["month"][:3].lower())
        if not month:
            return None
        try:
            at = local.replace(month=month, day=int(match["day"]), hour=hour, minute=minute, second=0, microsecond=0)
        except ValueError:
            return None
        if at < local - timedelta(days=180):
            at = at.replace(year=at.year + 1)
        return at.astimezone(timezone.utc)
    at = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if at <= local:
        at += timedelta(days=1)
    if at - local > timedelta(hours=20):
        return None
    return at.astimezone(timezone.utc)


def believable(reset, hit):
    """`reset` (an ISO string or datetime) when it is after `hit` and no further than LIMIT_RESET_MAX, else None: a
    reset already past would be a hold of no time at all, and one weeks away is not a usage window."""
    reset = H.parse_ts(reset) if isinstance(reset, str) else reset
    hit = H.parse_ts(hit) if isinstance(hit, str) else hit
    if not reset or not hit or not reset.tzinfo:
        return None
    return reset if timedelta(0) < reset - hit <= timedelta(seconds=LIMIT_RESET_MAX) else None


def record(
    c,
    runner_id,
    profile,
    runtime,
    hit,
    reset=None,
    attempt_id=None,
    bot=None,
    error="",
    until=None,
    named=False,
    busy=None,
):
    """Save a hold on the login after a turn ended on its usage limit at `hit`, and return it. A hold still saved
    means no turn has worked on the login since, so this limit is the next in a row. A hold keeps every turn off the
    login, even when the bot's work went on to finish on a fallback: the next turn goes straight there. A capacity
    notice holds for CAPACITY_WAIT and keeps the quota streak as it was: a busy provider says nothing of the plan.
    `until`: the end the caller worked out itself (the Gateway's waits, `gateway_until`), in place of a reset or the
    backoff; `named` when that end is one the provider gave, as a reset is. `busy`: whether the harness's own fields
    said a busy model (True) or the login's quota (False); None reads it from `error`'s words."""
    old = get(c, runner_id, profile, runtime)
    if (payment(error) or credit_refusal(error)) and until is None:
        # Not the usage backoff: the plan works again the moment it is paid, so it is tried again soon.
        until = H.shift(hit, seconds=PAYMENT_WAIT)
    busy = (capacity(error) if busy is None else busy) and until is None
    if busy:
        reset = H.shift(hit, seconds=CAPACITY_WAIT)
    at = believable(reset, hit) if until is None else None
    given = H.parse_ts(until) if until else None
    hit_at = H.parse_ts(hit)
    if hit_at is None:
        raise ValueError(f"unreadable limit time: {hit!r}")
    max_until = hit_at + timedelta(seconds=MAX_HOLD_SECONDS)
    # The provider's own reset, kept beside the hold for the plan's view (model_subscriptions._usage): the hold ends
    # MAX_HOLD_SECONDS after the limit at most, for a probe, but a weekly window days away still resets when it said.
    said = _iso(at) if at and not busy else ""
    # A window Try now cut short (`try_now`) still counts as in force for a limit its probe meets.
    end = max(old.get("until") or "", old.get("cut") or "") if old else ""
    if old and end > _iso(hit_at) and (busy or not old.get("capacity")):
        # Met while the hold was still in force (a person's one try, or a turn sent to a fallback that was not ready
        # after all): the same window, so neither the streak nor the end moves earlier, and a quota hold stays one, its
        # end too: a busy model says nothing of the plan's reset. A quota notice during a capacity hold starts its own
        # quota hold.
        streak = int(old.get("streak") or (0 if busy else 1))
        ended = H.parse_ts(end)
        if ended is None:
            raise ValueError(f"unreadable hold end: {end!r}")
        until = max(given or at or hit_at, ended)
        said = max(said, old.get("reset_at") or "")
        if busy and not old.get("capacity"):
            busy, at, error, until = False, old.get("reset"), old.get("error") or "", H.parse_ts(end)
    else:
        streak = int(old.get("streak") or 0) + (0 if busy else 1) if old else (0 if busy else 1)
        until = given or at or max_until
    # A turn that started before the hold and ends on the limit late leaves another job's live probe in place: only
    # that probe's own result decides the login, so no second turn starts beside it, and the hold keeps the start the
    # probe was claimed after, so the probe's success still clears it.
    probe = old.get("probe_job") if old else None
    keep = (
        probe
        and _probe_live(c, old, H.now())
        and not c.execute("SELECT 1 FROM jobs WHERE id=? AND attempt_id IS ?", (probe, attempt_id)).fetchone()
    )
    since = old.get("since") if keep and old.get("since") else _iso(hit_at)
    if keep:
        max_until = H.parse_ts(since) + timedelta(seconds=MAX_HOLD_SECONDS)
    hold = {
        "runner_id": runner_id,
        "profile": profile or "",
        "runtime": runtime,
        "since": since,
        "until": _iso(min(until, max_until)),
        "streak": streak,
        "reset": bool(at) and not busy or bool(given) and named,
        "capacity": busy,
        "attempt_id": attempt_id,
        "bot": bot,
        "error": (error or "")[:300],
        "probe_job": probe if keep else None,
        "probe_at": old.get("probe_at") if keep else None,
    }
    if said:
        hold["reset_at"] = said
    if old.get("cut") and keep:
        hold["cut"] = old["cut"]
    if old.get("item"):
        hold["item"] = old["item"]  # the plan owner's one Needs-you item (model_subscriptions.payment_refused)
    _save(c, hold)
    return hold


def clear(
    c, runner_id, profile, runtime, how="probe_passed", note="The plan works again, so Tico released the agents on it."
):
    """A turn worked on the login: it is no longer held (kept as history). A plan refused for its billing closes its
    owner's Needs-you item with `note`."""
    item = get(c, runner_id, profile, runtime).get("item")
    holds.release(c, holds.LOGIN_LIMIT, "login", _login(runner_id, profile, runtime), actor=H.TICO_ACTOR, how=how)
    if item:
        from . import bot_stops

        bot_stops.close_item(c, item, note)


def try_now(c, runner_id, profile, runtime, now=None):
    """A person asked to try now: the hold ends at once, and as when it runs out, one queued job (the probe) starts on
    the login and every other job on it, whichever bot it is for, waits for that turn's result. The end it cut short
    is kept (`cut`), so a probe that meets the limit again puts the same window back rather than a shorter one. A hold
    already ended keeps its probe."""
    hold = get(c, runner_id, profile, runtime)
    now = now or H.now()
    if not hold or (hold.get("until") or "") <= now:
        return
    live = _probe_live(c, hold, now)
    _save(
        c,
        {
            **hold,
            "until": now,
            "cut": max(hold["until"], hold.get("cut") or ""),
            "probe_job": hold.get("probe_job") if live else None,
            "probe_at": hold.get("probe_at") if live else None,
        },
    )


FULL_PCT = 99.5  # a window at or over this is at its limit (agent_subscriptions._usage blocks a plan there)


def after_reading(c, subscription_id, runtime, asked_at, top, weekly_only=False, now=None):
    """A plan's usage was read without a turn (claude_login.usage_result, subscription_refresh.plan_report), from a read
    asked at `asked_at`; `top` is its most-used window's percent. A read asked after the hold began says where the plan
    stands now: a plan refused for its billing that answers again was paid, and a plan held on its usage limit whose
    windows are all below FULL_PCT has room again (its window reset early, or it was upgraded). Either way the hold ends
    as Try now ends it (`try_now`): one probe turn, and the cut-short window back if that turn meets the limit again.
    `weekly_only`: the read has the week alone, so it ends only a weekly hold. Returns whether it ended the hold."""
    login = subscription_login(subscription_id)
    hold = get(c, "", login, runtime)
    if not hold or asked_at < (hold.get("since") or ""):
        return False  # one asked before the limit was met says nothing of the plan since
    error = hold.get("error") or ""
    if not payment(error):
        kind = window(error)
        if hold.get("capacity") or not kind.startswith("plan usage limit") or top is None or top >= FULL_PCT:
            return False
        if weekly_only and "weekly" not in kind:
            return False
    before = hold.get("until") or ""
    try_now(c, "", login, runtime, now)
    return before > (now or H.now())


def probing(c, hold, now=None):
    """Whether a probe turn is out on the login now, so Try now has nothing more to start."""
    return bool(hold) and _probe_live(c, hold, now or H.now())


def _probe_live(c, hold, now):
    from .read_cache import one

    job = hold.get("probe_job")
    if not job:
        return False
    row = one(c, "SELECT state FROM jobs WHERE id=?", (job,))
    if not row:
        return False
    if row["state"] in LIVE_JOB:
        return True
    # Back in the queue (its runner restarted mid-turn): still the probe for a while, so a restarted runner's stale
    # or repeated claim cannot start a second job on the login in its place.
    return row["state"] == "queued" and (hold.get("probe_at") or "") > H.shift(now, seconds=-PROBE_STALE)


def holding(c, runner_id, profile, runtime, job_id=None, now=None, loads=None):
    """Why no turn may start on the login now: "held" before the hold ends, "probing" while another job's probe turn
    is out after it; None when one may (with `job_id`, when that job may)."""
    hold = get(c, runner_id, profile, runtime, loads)
    if not hold:
        return None
    now = now or H.now()
    if (hold.get("until") or "") > now:
        return "held"
    if hold.get("probe_job") != job_id and _probe_live(c, hold, now):
        return "probing"
    return None


def take_probe(c, runner_id, profile, runtime, job_id, now=None):
    """A job starts on a login whose hold has ended: it is the probe for this hold window."""
    hold = get(c, runner_id, profile, runtime)
    now = now or H.now()
    if not hold or (hold.get("until") or "") > now or hold.get("probe_job") == job_id:
        return
    if _probe_live(c, hold, now):
        return
    _save(c, {**hold, "probe_job": job_id, "probe_at": now})


def on_runner(c, runner_id):
    """Every saved hold on the computer's logins, oldest first, and on the subscriptions it is given."""
    from .model_subscriptions import given_to

    own = c.execute(  # "<runner>|..." up to "<runner>}": "}" sorts right after "|"
        OPEN_SQL + " AND holdable_id>=? AND holdable_id<? ORDER BY holdable_id", (runner_id + "|", runner_id + "}")
    ).fetchall()
    given = [get(c, "", subscription_login(sid), runtime) for runtime, sid in given_to(c, runner_id)]
    return [_hold(row) for row in own] + [hold for hold in given if hold]


def for_attempt(c, attempt_id):
    """The hold an attempt's limit saved, while it is still the login's latest. A turn that met limits on two logins
    saved two; the one it ended on comes first, so the bot's wait does not depend on which row is read first."""
    if not attempt_id:
        return {}
    found = {}
    for row in c.execute(OPEN_SQL + " AND json_extract(details,'$.attempt_id')=? ORDER BY holdable_id", (attempt_id,)):
        hold = _hold(row)
        if hold.get("ended"):
            return hold
        found = found or hold
    return found


def limit_texts(c, attempt_id, *, structured=False):
    """The attempt's limit errors and fallback notes in order: (kind, text)."""
    out = []
    for row in c.execute(
        "SELECT kind,payload FROM attempt_events WHERE attempt_id=? AND kind IN "
        "('error','diagnostic') ORDER BY seq LIMIT 50",
        (attempt_id,),
    ):
        try:
            payload = json.loads(row["payload"])
        except ValueError:
            continue
        if row["kind"] == "error" and (shared_failure(payload) if structured else payload.get("limit")):
            out.append(("limit", str(payload.get("error") or "")))
        elif row["kind"] == "diagnostic":
            out.append(("note", str(payload.get("text") or "")))
    return out


HOP_RE = re.compile(r"running this turn on (\S+)")


def chain(texts, runtime, final=None, *, structured=False):
    """The logins a turn ran on, in order, and the first limit notice each met: [(runtime, notice or None)]. A limit
    belongs to the login running when it came; the runner's note "<x> hit its usage limit; running this turn on <y>"
    moves the turn on (and says <x> was limited even when its notice carried no text); "<x> login held ..." and
    "unavailable" move it on without a limit. `final` is the harness the runner says ended the turn."""
    from .harnesses import runtime_of

    steps = [[runtime, None, False]]
    for kind, text in texts:
        if kind == "limit":
            if not steps[-1][2]:
                steps[-1][1:] = [text, True]
            continue
        moved = HOP_RE.search(text)
        if not moved:
            continue
        if not structured and "hit its usage limit; running this turn on" in text and not steps[-1][2]:
            steps[-1][1:] = ["", True]
        steps.append([runtime_of(moved[1]), None, False])
    if final and steps[-1][0] != runtime_of(final):
        steps.append([runtime_of(final), None, False])
    return steps


def field(result, name):
    return result.get(name) if isinstance(result, dict) else getattr(result, name, None)


def shared_failure(failure):
    """The harness/provider's structured rate-limit or authentication failure code."""
    return field(failure, "code") in ("api_error_429", "api_error_401", "authentication_failed")


def sign_in_refused(failure):
    """The provider refused the login itself, rather than its usage."""
    return field(failure, "code") in ("api_error_401", "authentication_failed")


def turn_steps(c, attempt_id, runtime, result, *, structured=False):
    """The logins a finished turn ran on, in order, each [runtime, its first limit notice or None, limited]: `chain`,
    with what the runner's result says on top. A turn whose fallback ran with no note naming the hop (an older runner)
    puts its limit notices on that fallback unless the result says the primary was limited: a fallback's quota text
    must not hold the bot's own login (Dev 279)."""
    final, limited = field(result, "fallback"), bool(field(result, "limited"))
    if field(result, "primary_held") and limited and not final:
        # Sent away from its held login, no fallback ran it: the turn ran nowhere, so no login met a limit.
        return [[runtime, None, False]]
    texts = limit_texts(c, attempt_id, structured=structured)
    steps = chain(texts, runtime, final, structured=structured)
    if (
        final
        and len(steps) == 2
        and not field(result, "primary_limited")
        and not any(kind == "note" and HOP_RE.search(text) for kind, text in texts)
    ):
        steps = [[runtime, None, False], [steps[1][0], steps[0][1], steps[0][2]]]
    if field(result, "primary_limited") and not structured:
        steps[0][2] = True
    if limited and (not structured or shared_failure(field(result, "failure"))):
        steps[-1][2] = True
        said = str(field(result, "text") or "")
        if not steps[-1][1] and (payment(said) or credit_refusal(said)):
            steps[-1][1] = said  # a runner that named the billing refusal only in the turn's summary
        notice = steps[-1][1]
        failure = field(result, "failure")
        if (
            failure
            and field(failure, "code") == "api_error_402"
            and not (gateway_notice(notice) or credit_refusal(notice) or payment(notice))
        ):
            steps[-1][1] = "api_error_402"
    return steps


# This residual's display contract is deliberately narrower than the existing hold parser.
_FALLBACK_RESET_RE = re.compile(r"\bresets ([0-9]{1,2}:[0-9]{2}[ap]m) \(UTC\)")


def fallback_reset_notice(c, attempt_id):
    """The fallback's original limit notice and named UTC reset, pinned to when this run ended."""
    row = c.execute("SELECT result,handed_runtime,finished_at FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    result = json.loads(row['result'] or '{}') if row else {}
    if not row or not result.get('fallback'):
        return None
    _, notice, limited = turn_steps(c, attempt_id, row['handed_runtime'], result)[-1]
    # A reply may quote a reset without being the provider error that stopped this login.
    notice = notice or ''
    match = _FALLBACK_RESET_RE.search(notice)
    if not limited or not match:
        return None
    reset = believable(reset_from_text(match[0], row['finished_at']), row['finished_at'])
    return {'notice': notice, 'reset': _iso(reset)} if reset else None


def fallback_resume_reason(c, attempt_id):
    """A live named fallback hold's visible reason; never invent a reset for other errors."""
    detail = fallback_reset_notice(c, attempt_id)
    hold = for_attempt(c, attempt_id) if detail else {}
    if hold.get('reset') and (hold.get('until') or '') > H.now():
        until = hold['until']
        return f"resumes ~{until[11:16]} UTC" + (f" on {until[:10]}" if until[:10] != H.now()[:10] else '')
    return None


def window(notice):
    """Which kind of limit a notice is: an API key's quota or billing refusal, or the plan's usage window."""
    from .execution import BILLING_LIMIT_RE

    if payment(notice):
        return PAYMENT_KIND
    if gateway.out_of_credit(notice):
        return "Tico models paused, out of credit"
    if gateway.rate_limited(notice):
        return "Tico AI Gateway rate limit"
    if capacity(notice):
        return CAPACITY_KIND
    if credit_refusal(notice) or BILLING_LIMIT_RE.search(notice or ""):
        return "API quota or billing limit"
    if _REFUSED_RE.search(notice or "") or _KEY_RE.search(notice or ""):
        return f"{REFUSED_KIND} ({' '.join(notice.split())[:160]})"
    if re.search(r"\bweekly\b", notice or "", re.I):
        return "plan usage limit (weekly)"
    if re.search(r"\bsession limit\b|5-hour|five-hour", notice or "", re.I):
        return "plan usage limit (5-hour window)"
    return "plan usage limit"


def source(c, attempt_id, runtime, result, profile="", runner_id=None, held=None):
    """Whose limit ended a turn: the login it came from (primary or fallback, runtime, login), which kind of limit it
    was, and how the primary fared. Worked out when the turn finishes, with the runtime and login it ran on (`profile`
    is the bot's own, `profile_used` the one the runner reports) and kept with the attempt (`limit_source`), so a
    later settings change or another turn's hold does not rename it. `held` is the primary's hold when the claim sent
    the turn away from it: a turn that ran nowhere waits on that hold and keeps its kind."""
    steps = turn_steps(c, attempt_id, runtime, result)
    used, fallback = field(result, "profile_used"), field(result, "fallback")
    own = (used if used is not None and not fallback else profile) or ""
    hop = (used if used is not None and fallback else profile) or ""
    if runner_id:
        from .model_subscriptions import handed

        def login(name, rt):
            given = handed(c, attempt_id, rt)
            return (
                subscription_login(given["subscription_id"])
                if given
                else canonical(c, runner_id, name, rt, subscription=False)
            )

        own, hop = login(own, runtime), login(hop, steps[-1][0])
    held_kind = window(held.get("error")) if held else ""
    if field(result, "primary_held") and field(result, "limited") and not fallback:
        # Sent away from its held login and no fallback started: nothing new was refused.
        return {
            "role": "primary",
            "runtime": runtime,
            "profile": own,
            "kind": held_kind or "plan usage limit",
            "billing": held_kind.startswith("API"),
            "notice": ((held or {}).get("error") or "")[:300],
            "primary_runtime": runtime,
            "waiting": True,
        }
    n = max((i for i, step in enumerate(steps) if step[2]), default=len(steps) - 1)
    rt, notice, _ = steps[n]
    out = {
        "role": "fallback" if n else "primary",
        "runtime": rt,
        "profile": hop if n else own,
        "kind": window(notice),
        "billing": window(notice).startswith("API"),
        "notice": (notice or "")[:300],
        "primary_runtime": runtime,
        "primary_profile": own,
    }
    if n:
        out["primary"] = "held" if field(result, "primary_held") else "limited" if steps[0][2] else "not limited"
        out["primary_kind"] = held_kind if field(result, "primary_held") else window(steps[0][1]) if steps[0][2] else ""
    return out


def recorded(c, attempt_id, result, runtime):
    """The source a limited turn kept (`source`), or for a run from before it was kept, worked out again with the
    runtime its limit event named at the time, so a later settings change does not rename the provider."""
    if isinstance(result.get("limit_source"), dict):
        return result["limit_source"]
    # Tico's events by action and target: the events_task_origin index.
    row = c.execute(
        "SELECT json_extract(detail,'$.runtime') FROM events WHERE actor=? AND action='attempt.limited' "
        "AND target=? LIMIT 1",
        (H.TICO_ACTOR, attempt_id),
    ).fetchone()
    return source(c, attempt_id, (row and row[0]) or runtime or "primary", result)


def failure_line(result):
    """A failed run's reason in plain words from the limit source its attempt kept (`limit_source`): "failed: quota
    (Codex fallback, login work, model gpt-5.5)" or "failed: usage limit (Claude, primary)". None when the attempt
    did not end on a limit, so its own error text is used."""
    src = result.get("limit_source") if isinstance(result, dict) else None
    if not isinstance(src, dict) or not src.get("runtime"):
        return None
    kind = src.get("kind") or ""
    what = (
        "model capacity"
        if kind == CAPACITY_KIND
        else PAYMENT_KIND
        if kind == PAYMENT_KIND
        else "quota"
        if src.get("billing")
        else "request refused"
        if kind.startswith(REFUSED_KIND)
        else "usage limit"
    )
    who = str(src["runtime"]).capitalize() + (" fallback" if src.get("role") == "fallback" else "")
    parts = [who + ("" if src.get("role") == "fallback" else ", primary")]
    if str(src.get("profile") or "").startswith(SUBSCRIPTION):
        parts.append("a saved subscription")
    elif src.get("profile"):
        parts.append(f"login {src['profile']}")
    if src.get("model"):
        parts.append(f"model {src['model']}")
    return f"failed: {what} ({', '.join(parts)})"


def payment_words(c, src, retry=""):
    """The status line of a bot whose plan the provider refused for its billing, naming the plan: "The Claude plan
    ana@acme.example can't be used: payment past due. Pay or renew at https://claude.ai/settings/billing. Retrying at
    20:15 UTC." """
    profile = str(src.get("profile") or "")
    runtime = str(src.get("runtime") or "")
    name = ""
    if profile.startswith(SUBSCRIPTION):
        found = c.execute("SELECT name FROM model_subscriptions WHERE id=?", (profile[len(SUBSCRIPTION) :],)).fetchone()
        name = found[0] if found else ""
    plan = (
        f"The {runtime.capitalize()} plan {name}".rstrip() if name else f"This computer's {runtime.capitalize()} login"
    )
    again = f" Retrying at {retry[11:16]} UTC." if len(retry) >= 16 else ""
    return f"{plan} can't be used: payment past due. Pay or renew at {BILLING_URL}.{again}"


def label(src, at="", primary_until=""):
    """One line a person reads: "Fallback codex (the work login) API quota or billing limit at 20:05; primary claude
    not limited", "Primary claude plan usage limit (5-hour window)". `at` is when it was met; `primary_until` when the
    primary's own hold ends, for a fallback's limit met while the primary is held too."""
    login = (
        " (a saved subscription)"
        if str(src.get("profile") or "").startswith(SUBSCRIPTION)
        else f" (the {src['profile']} login)"
        if src.get("profile")
        else ""
    )
    said = f"{src['role'].capitalize()} {src['runtime']}{login} {src['kind']}"
    if src.get("waiting"):
        return said + ", held from an earlier turn; no fallback could take this one"
    said += f" at {at}" if at else ""
    if src["role"] == "fallback":
        own = f" (the {src['primary_profile']} login)" if src.get("primary_profile") else ""
        said += f"; primary {src['primary_runtime']}{own} " + {
            "held": "login held from an earlier limit"
            + (f" ({src['primary_kind']})" if src.get("primary_kind") else ""),
            "limited": "also limited" + (f" ({src['primary_kind']})" if src.get("primary_kind") else ""),
        }.get(src.get("primary"), "not limited")
        if primary_until and src.get("primary") in ("limited", "held"):
            said += f" until {primary_until}"
    return said


def after_turn(
    c,
    runner_id,
    bot,
    profile,
    runtime,
    body,
    attempt_id,
    hit,
    hopped=None,
    subscriptions_only=False,
    primary_gateway=False,
    ended_gateway=False,
):
    """Save or clear the logins' holds a finished turn shows, and return the hold that keeps the bot waiting, or {}.
    `profile` and `runtime` are the bot's own login. Every login the turn met a usage limit on is held, with the reset
    its own notice names, whatever the turn's outcome: an intermediate fallback that ran out stays held after a later
    one finishes the turn. A login the turn completed on is cleared, but only by a turn claimed after its hold began:
    a lane leased before the limit says nothing about the login now. `hopped` is the bot's fallback (execution.fallback_mark)
    when it met the limit and could not start the turn (execution.hop_failed): the bot waits out its own hold rather than
    being sent there again, until it names another fallback. `subscriptions_only` (a check's turn) holds or clears only
    the company subscriptions and the Gateway the turn signed in with: each is a login shared by every computer, while
    the check keeps its own schedule (execution.complete) and the computer's own logins are left as they are.
    The Gateway is the login (GATEWAY) of a step whose notice is the Gateway's (`gateway_notice`), of the first step when
    the claim handed the turn a Tico model (`primary_gateway`), and of the last step when a Tico model ended the turn
    (`ended_gateway`, gateway_connection.ran_tico): a Gateway wait never holds the computer's own login."""
    # Sent away from its held login, no fallback ran it (none was ready, or it failed before it acknowledged the
    # turn): the turn ran nowhere, so no login met a limit; the hop its notes name only failed to start.
    unstarted = body.primary_held and body.limited and not body.fallback
    steps = turn_steps(c, attempt_id, runtime, body, structured=True)
    # The home is pinned across primary and fallback work. An older in-flight turn may finish on a retired home
    # after the server's upgrade: its reported login, not the new default, owns that limit.
    if body.profile_used is not None:
        profile = body.profile_used
    hop_profile = body.profile_used if body.fallback and body.profile_used is not None else profile
    claimed = (c.execute("SELECT created_at FROM attempts WHERE id=?", (attempt_id,)).fetchone() or [""])[0] or ""
    kept = {}
    from .model_subscriptions import API_KINDS, api_key_refused, handed, row

    for n, (rt, notice, limited) in enumerate(steps):
        # A step signed in with a company subscription met its limit (or worked) on that subscription, wherever it
        # runs; any other step on the computer's own login.
        given = handed(c, attempt_id, rt)
        sub = row(c, given["subscription_id"]) if given else None
        if given and not sub:
            continue  # a plan removed while the turn ran: its hold went with it (model_subscriptions.remove)
        last = n == len(steps) - 1
        on_gateway = gateway_notice(notice) or (n == 0 and primary_gateway) or (last and ended_gateway)
        if subscriptions_only and not given and not on_gateway:
            continue
        if on_gateway:
            login, rt = GATEWAY, GATEWAY_RUNTIME
        else:
            login = (
                subscription_login(given["subscription_id"])
                if given
                else canonical(c, runner_id, profile if n == 0 else hop_profile, rt, subscription=False)
            )
            # A late result cannot override a refusal or hold the replacement key it did not use.
            if (
                sub
                and sub["kind"] in API_KINDS
                and (sub["revision"] != given["revision"] or api_key_refused(sub, get(c, runner_id, login, rt)))
            ):
                continue
        if limited:
            if n == 0 and body.primary_held:
                continue  # never tried: its hold stands as it is
            if gateway_notice(notice):
                # The Tico AI Gateway's cap, rate limit or pause for want of credit: the company key's wait, never the
                # backoff (gateway_until). A turn that ended here waits it too, even while its primary's own hold is
                # longer.
                until = gateway_until(notice, hit, body.limit_resets_at if last else None, last)
                hold = record(
                    c, runner_id, login, rt, hit, None, attempt_id, bot, error=notice or "", until=until, named=True
                )
            else:
                # The turn's typed failure (`failure`) is the last step's: its kind and its reset decide over words.
                typed = getattr(body, "failure", None) if last else None
                if typed is not None and typed.kind == "usage_limit":
                    reset = body.limit_resets_at or reset_from_text(notice, hit)
                    busy = typed.capacity
                else:
                    reset = reset_from_text(notice, hit) or (body.limit_resets_at if last else None)
                    busy = None
                hold = record(c, runner_id, login, rt, hit, reset, attempt_id, bot, error=notice or "", busy=busy)
                if given and payment(notice) and not hold.get("item"):
                    # A plan refused for its billing: its owner gets one Needs-you item, however many bots wait on it.
                    from .model_subscriptions import payment_item

                    item = payment_item(c, given["subscription_id"])
                    if item:
                        hold = {**hold, "item": item}
                        _save(c, hold)
            if last:
                # The login the turn ended on: the one its bot waits for (for_attempt), when a turn held two.
                hold = {**hold, "ended": True}
                _save(c, hold)
            if last or n == 0:
                kept = hold
        elif last and body.outcome == "completed" and not (n == 0 and body.primary_held):
            old = get(c, runner_id, login, rt)
            if old and claimed >= (old.get("since") or ""):
                clear(c, runner_id, login, rt)
    if subscriptions_only:
        return {}
    own, runtime = (
        (GATEWAY, GATEWAY_RUNTIME) if primary_gateway else (canonical(c, runner_id, profile, runtime), runtime)
    )
    if unstarted:
        # The bot waits out this hold rather than being sent to that fallback again (fallback_choice).
        hold = get(c, runner_id, own, runtime)
        if hold:
            _save(c, {**hold, "stuck": sorted({*hold.get("stuck", []), bot})})
            kept = get(c, runner_id, own, runtime)
    if hopped is not None:
        hold = get(c, runner_id, own, runtime)
        if hold:
            _save(c, {**hold, "failed_fallback": {**(hold.get("failed_fallback") or {}), bot: hopped}})
            kept = get(c, runner_id, own, runtime)
    return kept if body.limited or hopped is not None else {}
