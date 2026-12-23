"""One rate limiter for every automatic action: sliding windows over `limit_hits`, checked and charged in the caller's
write transaction.

An action (`task.auto_run`, `bot.message`, ...) is limited per scope (`task:<id>`, `bot:<slug>`, `conv:<id>`, ...) by
its ceilings, one per window (WINDOWS: a second, a minute, an hour, a day, a week, 30 days). `take` asks for one or
more (scope, action) pairs at once, all or nothing: either every pair is under every ceiling and each is recorded as a
hit of `action_id`, or none is recorded and the answer says when the last full window has room again (`readmit_at`).
The same `action_id` is never charged twice: a pair it already holds counts as admitted.

What a caller does with a `Limited` is the action's SEMANTICS: `defer` keeps the work and starts it at `readmit_at`
(a queued run is held, `defer_job`, behind a visible `limited` hold), `refuse` says no now. Neither is ever silent.

A person's own act (`person`, hubdb.typed_by_person) always passes and is still recorded: it is counted against what
comes after it, and never wipes what came before.

Hits older than KEEP_DAYS go in Maintenance's clean up (`prune`); a hit charged for a run that never started goes back
(`release_action`).
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

WINDOWS = {"sec": 1, "min": 60, "hr": 3600, "day": 86_400, "wk": 604_800, "mo": 2_592_000}
WORDS = {"sec": "second", "min": "minute", "hr": "hour", "day": "day", "wk": "week", "mo": "30 days"}
DEFER = "defer"
REFUSE = "refuse"
MAX = 100_000  # the highest ceiling an override may set (turn_budgets.MAX)
KEEP_DAYS = 31  # longer than the longest window

# High-volume actions leave out the week and month: a check reads at most a day of their hits.
CEILINGS: dict[str, dict[str, int]] = {
    "task.auto_run": {"min": 4, "hr": 20, "day": 100, "wk": 400},
    "bot.run": {"min": 30},
    "bot.message": {"hr": 200},
    "task.snooze": {"day": 20, "wk": 60},
    "monitor.call": {"min": 10, "hr": 120, "day": 1500},
    "monitor.action": {"min": 5, "hr": 30, "day": 200},
    "monitor.preview": {"hr": 10, "day": 40},
    "manager.tell": {"hr": 1},
    "manager.tell_urgent": {"min": 1, "hr": 12},
    "quiet.flag": {"wk": 1},
    "health.file": {"day": 10},
    "health.file_sig": {"day": 1},
    "health.report": {"day": 5},
    "gate.hold": {"hr": 20, "day": 80},
    # Non-gate Decide callers (each isolated from `decide.gate` / `decide.gate_author`, which stay reserved for
    # bot Block/Escalate enforcement).
    "decide.call": {"day": 5_000},
    "decide.rules": {"day": 5_000},
    "decide.draft": {"day": 200},
    "decide.screen": {"day": 5_000},
    # An Inbox read asks about up to inbox_cache.TOP items, each provider attempt one hit: room for several cold passes
    # (a rules edit asks about every item again) an hour, per person.
    "decide.rank": {"hr": 500, "day": 5_000},
    # Per-viewer opt-in Inbox ask rewrites (backend/inbox_rewrite.py), bounded per hour and day per person.
    "inbox.rewrite": {"hr": 60, "day": 300},
    # A bot's Block or Escalate rule check, one hit per Decide call it makes (org_rule_check.reserve_gate): the
    # company's room and each author's own, so drafts, Warn-only checks, Monitors and other Decide callers never spend
    # it, and one flooding bot never spends every other's.
    "decide.gate": {"day": 25_000},
    "decide.gate_author": {"hr": 1_500, "day": 10_000},
    "pr.requeue": {"day": 10},
    # One "Arrived after this task ended" line in a task's history a day (task_wakes.may_start_decision).
    "task.ended_note": {"day": 1},
    # Bot-authored tasks filed for a person (backend/task_creation_rule.py), per recipient person.
    "task.for_person": {"hr": 15, "day": 50},
    # Daily/hourly Decide call cap for Task Creation Rule checks so they never starve company Block gates.
    "decide.task_create": {"hr": 200, "day": 1_000},
    # Bookings made through an availability endpoint (backend/modules/channels/calendar/availability.py): per endpoint,
    # per booker (a hash of the address or the IP, never itself), and the bookings held for a person.
    "availability.book": {"min": 10, "hr": 60, "day": 300},
    "availability.book_email": {"day": 3},
    "availability.book_ip": {"hr": 5, "day": 10},
    "availability.hold": {"hr": 10, "day": 20},  # a hold can last a day, so no more than 20 are live at once
    "decide.availability": {"hr": 120, "day": 1_000},
}
SEMANTICS: dict[str, str] = {
    "task.auto_run": DEFER,
    "bot.run": DEFER,
    "bot.message": REFUSE,
    "task.snooze": REFUSE,
    "monitor.call": DEFER,
    "monitor.action": DEFER,
    "monitor.preview": REFUSE,
    "manager.tell": DEFER,
    "manager.tell_urgent": DEFER,
    "quiet.flag": DEFER,
    "health.file": DEFER,
    "health.file_sig": DEFER,
    "health.report": DEFER,
    "gate.hold": REFUSE,
    "decide.call": REFUSE,
    "decide.rules": REFUSE,
    "decide.draft": REFUSE,
    "decide.screen": REFUSE,
    "decide.rank": DEFER,
    "inbox.rewrite": REFUSE,
    "decide.gate": REFUSE,
    "decide.gate_author": REFUSE,
    "pr.requeue": DEFER,
    "task.ended_note": REFUSE,
    "task.for_person": REFUSE,
    "decide.task_create": REFUSE,
    "availability.book": REFUSE,
    "availability.book_email": REFUSE,
    "availability.book_ip": REFUSE,
    "availability.hold": REFUSE,
    "decide.availability": REFUSE,
}
# Each action as a limit's words name it ("20 snoozes in the last day"): what a person or an agent is told was counted.
NAMES: dict[str, str] = {
    "task.auto_run": "automatic runs",
    "bot.run": "runs",
    "bot.message": "messages",
    "task.snooze": "snoozes",
    "monitor.call": "checks",
    "monitor.action": "actions",
    "monitor.preview": "previews",
    "manager.tell": "messages to the manager",
    "manager.tell_urgent": "urgent messages to the manager",
    "quiet.flag": "flags",
    "health.file": "Health tasks",
    "health.file_sig": "tasks about this problem",
    "health.report": "Health reports",
    "gate.hold": "writes held unchecked",
    "decide.call": "Decide calls",
    "decide.rules": "rule checks",
    "decide.draft": "draft checks",
    "decide.screen": "screenings",
    "decide.rank": "Inbox rankings",
    "inbox.rewrite": "Inbox rewrites",
    "decide.gate": "rule checks",
    "decide.gate_author": "rule checks",
    "pr.requeue": "requeues",
    "task.ended_note": "notes",
    "task.for_person": "tasks",
    "decide.task_create": "task checks",
    "availability.book": "bookings",
    "availability.book_email": "bookings",
    "availability.book_ip": "bookings",
    "availability.hold": "bookings",
    "decide.availability": "booking checks",
}


@dataclass(frozen=True)
class Admit:
    """Every pair passed. `charged`: the pairs recorded now; the rest `action_id` already held."""

    action_id: str
    charged: tuple[tuple[str, str], ...] = ()

    @property
    def already(self) -> bool:
        return not self.charged


@dataclass(frozen=True)
class Over:
    """One full window: `count` hits in the last `window` against `limit`, room again at `readmit_at` (ms)."""

    scope: str
    action: str
    window: str
    count: int
    limit: int
    readmit_at: int


@dataclass(frozen=True)
class Limited:
    """At least one pair is over a ceiling; nothing was recorded. `readmit_at` (ms) is when every full window has room
    again, `first` the window that opens last."""

    action_id: str
    readmit_at: int
    over: tuple[Over, ...] = field(default_factory=tuple)

    @property
    def first(self) -> Over:
        # Mixed hits: refuse beats defer so callers never silently defer a refused action.
        refusals = [o for o in self.over if SEMANTICS.get(o.action, DEFER) == REFUSE]
        pool = refusals if refusals else self.over
        return max(pool, key=lambda o: o.readmit_at)

    @property
    def action(self) -> str:
        return self.first.action

    @property
    def semantics(self) -> str:
        if any(SEMANTICS.get(o.action, DEFER) == REFUSE for o in self.over):
            return REFUSE
        return DEFER

    @property
    def until(self) -> str:
        return iso(self.readmit_at)

    def words(self) -> str:
        from . import plain_time

        o = self.first
        words = f"{o.count} {NAMES.get(o.action, o.action)} in the last {WORDS[o.window]} (the limit is {o.limit})"
        # To the minute, rounded up: at the time it says, there is room.
        until = iso(-(-self.readmit_at // 60_000) * 60_000) if self.readmit_at else ""
        # A Unix timestamp in seconds rendered as milliseconds also lands near the epoch.
        if until and not until.startswith("1970-"):
            words += f"; room again from {plain_time.day_time(until)}"
        return words


def clock_ms() -> int:
    """Now, in milliseconds, on the hub's clock (hubdb.now)."""
    from .store import H

    return ms(H.now())


def ms(ts: str) -> int:
    from .store import H

    at = H.parse_ts(ts) or datetime.now(timezone.utc)
    return int(round(at.timestamp() * 1000))


def iso(at_ms: int) -> str:
    return datetime.fromtimestamp(at_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _apply_window_map(target: dict[str, int], values: Mapping[str, int] | None) -> None:
    for window, limit in (values or {}).items():
        if window in WINDOWS and isinstance(limit, int) and not isinstance(limit, bool):
            target[window] = max(0, min(limit, MAX))


def ceilings(
    action: str,
    overrides: Mapping[Any, Mapping[str, int]] | None = None,
    *,
    scope: str | None = None,
    conn: Any | None = None,
) -> dict[str, int]:
    """The ceilings in force for `(scope, action)`: code defaults in CEILINGS, overlaid with DB `limit_overrides`
    (`company` then `scope`), then any explicit `overrides` (accepting `{action: {w: n}}` and `{(scope, action): {w: n}}`).
    0 means no limit; every value is clamped to [0, MAX]."""
    found = dict(CEILINGS.get(action, {}))
    if conn is not None:
        scopes = ("company",) if not scope or scope == "company" else ("company", scope)
        for sc in scopes:
            for row in conn.execute(
                "SELECT window, ceiling FROM limit_overrides WHERE scope=? AND action=? AND ceiling IS NOT NULL",
                (sc, action),
            ).fetchall():
                w = str(row[0])
                if w in WINDOWS:
                    found[w] = max(0, min(int(row[1]), MAX))
    if overrides:
        _apply_window_map(found, overrides.get(action))
        if scope is not None:
            _apply_window_map(found, overrides.get((scope, action)))
    return found


def get_overrides(conn: Any, scope: str, action: str) -> dict[str, dict[str, Any]]:
    """Active `limit_overrides` rows (ceiling IS NOT NULL) for `(scope, action)` keyed by window."""
    return {
        str(row["window"]): {
            "ceiling": int(row["ceiling"]),
            "revision": int(row["revision"]),
            "updated_at": str(row["updated_at"]),
            "updated_by": str(row["updated_by"]),
        }
        for row in conn.execute(
            "SELECT window, ceiling, revision, updated_at, updated_by FROM limit_overrides "
            "WHERE scope=? AND action=? AND ceiling IS NOT NULL",
            (scope, action),
        ).fetchall()
    }


def get_override_revisions(conn: Any, scope: str, action: str) -> dict[str, int]:
    """Monotonic revision per window for `(scope, action)`, including cleared tombstones (`ceiling IS NULL`)."""
    return {
        str(row["window"]): int(row["revision"])
        for row in conn.execute(
            "SELECT window, revision FROM limit_overrides WHERE scope=? AND action=?",
            (scope, action),
        ).fetchall()
    }


def set_override(
    conn: Any,
    scope: str,
    action: str,
    window: str,
    ceiling: int,
    actor: str,
    *,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """Upsert one `limit_overrides` row (0 = no limit; never stores blocks). Checks `expected_revision` when passed."""
    from .store import H, Problem

    if window not in WINDOWS:
        raise Problem("limit", f"Unknown window: {window}", 422)
    if not isinstance(ceiling, int) or isinstance(ceiling, bool) or ceiling < 0 or ceiling > MAX:
        raise Problem("limit", f"Ceiling must be an integer between 0 and {MAX}", 422)
    existing = conn.execute(
        "SELECT ceiling, revision FROM limit_overrides WHERE scope=? AND action=? AND window=?",
        (scope, action, window),
    ).fetchone()
    if expected_revision is not None:
        current_rev = int(existing["revision"]) if existing else 0
        if current_rev != expected_revision:
            raise Problem("version_conflict", "Limit changed before saving; refresh and try again", 409)
    now = H.now()
    prev = int(existing["ceiling"]) if existing and existing["ceiling"] is not None else None
    new_rev = (int(existing["revision"]) + 1) if existing else 1
    conn.execute(
        "INSERT INTO limit_overrides(scope, action, window, ceiling, revision, updated_at, updated_by) "
        "VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(scope, action, window) DO UPDATE SET ceiling=excluded.ceiling, revision=excluded.revision, "
        "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
        (scope, action, window, ceiling, new_rev, now, actor),
    )
    return {
        "scope": scope,
        "action": action,
        "window": window,
        "ceiling": ceiling,
        "revision": new_rev,
        "previous": prev,
    }


def clear_override(
    conn: Any,
    scope: str,
    action: str,
    window: str,
    *,
    actor: str = "system",
    expected_revision: int | None = None,
) -> bool:
    """Clear one `limit_overrides` row (`ceiling = NULL`) so `(scope, action, window)` inherits its default again
    while preserving a monotonic `revision` (preventing ABA revision reuse on clear-and-recreate)."""
    from .store import H, Problem

    if window not in WINDOWS:
        raise Problem("limit", f"Unknown window: {window}", 422)
    existing = conn.execute(
        "SELECT ceiling, revision FROM limit_overrides WHERE scope=? AND action=? AND window=?",
        (scope, action, window),
    ).fetchone()
    if expected_revision is not None:
        current_rev = int(existing["revision"]) if existing else 0
        if current_rev != expected_revision:
            raise Problem("version_conflict", "Limit changed before saving; refresh and try again", 409)
    if not existing or existing["ceiling"] is None:
        return False
    conn.execute(
        "UPDATE limit_overrides SET ceiling=NULL, revision=revision+1, updated_at=?, updated_by=? "
        "WHERE scope=? AND action=? AND window=?",
        (H.now(), actor, scope, action, window),
    )
    return True


def _pairs(wants: Mapping[str, str] | Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    items = wants.items() if isinstance(wants, Mapping) else wants
    return list(dict.fromkeys((str(scope), str(action)) for scope, action in items))


_COUNT = "SELECT {sums} FROM limit_hits INDEXED BY limit_hits_lookup WHERE scope=? AND action=? AND at>?"
_NTH = (
    "SELECT at FROM limit_hits INDEXED BY limit_hits_lookup WHERE scope=? AND action=? AND at>? "
    "ORDER BY at LIMIT 1 OFFSET ?"
)


def over(
    conn: Any, scope: str, action: str, *, overrides: Mapping[Any, Mapping[str, int]] | None = None, at: int
) -> list[Over]:
    """Each window of `action` on `scope` with no room at `at` (ms). A hit counts in a window while at - window < its
    time. The next slot opens when the (count - limit + 1)-th oldest hit in it leaves, so a lowered ceiling (count over
    the limit) waits for every hit above it to leave too. Reads one index range: the largest limited window."""
    limits = {w: n for w, n in ceilings(action, overrides, scope=scope, conn=conn).items() if n > 0}
    if not limits:
        return []
    order = sorted(limits, key=lambda w: WINDOWS[w])
    sums = ",".join(f"coalesce(sum(at>{at - WINDOWS[w] * 1000}),0)" for w in order)
    counts = conn.execute(_COUNT.format(sums=sums), (scope, action, at - WINDOWS[order[-1]] * 1000)).fetchone()
    found: list[Over] = []
    for window, seen in zip(order, counts, strict=True):
        limit = limits[window]
        if seen < limit:
            continue
        since = at - WINDOWS[window] * 1000
        nth = conn.execute(_NTH, (scope, action, since, seen - limit)).fetchone()
        found.append(Over(scope, action, window, int(seen), limit, int(nth[0]) + WINDOWS[window] * 1000))
    return found


def take(
    conn: Any,
    action_id: str,
    wants: Mapping[str, str] | Iterable[tuple[str, str]],
    *,
    person: bool = False,
    overrides: Mapping[Any, Mapping[str, int]] | None = None,
    now_ms: int | None = None,
) -> Admit | Limited:
    """Admit `action_id` for every (scope, action) in `wants` (a {scope: action} mapping, or pairs), or none of them.
    Called inside the caller's write transaction, so two takes never both get the last slot. A pair `action_id`
    already holds is admitted again without a second charge. `person`: a person's own act always passes, and is
    recorded. `overrides`: {action: {window: limit}} over CEILINGS (0 is no limit)."""
    at = clock_ms() if now_ms is None else now_ms
    pairs = _pairs(wants)
    held = {
        (str(row[0]), str(row[1]))
        for row in conn.execute("SELECT scope, action FROM limit_hits WHERE action_id=?", (action_id,)).fetchall()
    }
    owed = [pair for pair in pairs if pair not in held]
    if not person:
        full = [o for scope, action in owed for o in over(conn, scope, action, overrides=overrides, at=at)]
        if full:
            return Limited(action_id, max(o.readmit_at for o in full), tuple(full))
    conn.executemany(
        "INSERT OR IGNORE INTO limit_hits(action_id, scope, action, at) VALUES (?,?,?,?)",
        [(action_id, scope, action, at) for scope, action in owed],
    )
    return Admit(action_id, tuple(owed))


def record(
    conn: Any, action_id: str, wants: Mapping[str, str] | Iterable[tuple[str, str]], *, now_ms: int | None = None
):
    """Count `action_id` without asking: what happened anyway (a person's message) still fills the windows."""
    return take(conn, action_id, wants, person=True, now_ms=now_ms)


def count(conn: Any, scope: str, action: str, since_ms: int) -> int:
    """The hits of `action` on `scope` after `since_ms`."""
    return int(
        conn.execute(
            "SELECT count(*) FROM limit_hits INDEXED BY limit_hits_lookup WHERE scope=? AND action=? AND at>?",
            (scope, action, since_ms),
        ).fetchone()[0]
    )


def release_action(conn: Any, action_id: str, *, only: Iterable[str] | None = None) -> int:
    """Give back every hit of `action_id`: the action it was charged for never happened (a leased run that expired
    before it started). `only`: just the hits of these actions. Answers how many went."""
    if only is None:
        return int(conn.execute("DELETE FROM limit_hits WHERE action_id=?", (action_id,)).rowcount or 0)
    sql = "DELETE FROM limit_hits WHERE action_id=? AND action IN (SELECT value FROM json_each(?))"
    return int(conn.execute(sql, (action_id, json.dumps(list(only)))).rowcount or 0)


def prune(target: Any, now_ms: int | None = None, batch: int | None = None) -> int:
    """Delete hits older than KEEP_DAYS in short batches (Maintenance's clean up). Yields the writer between batches
    when given a Store, and runs directly when given a connection."""
    from .store import SWEEP_BATCH

    step = SWEEP_BATCH if batch is None else batch
    at = clock_ms() if now_ms is None else now_ms
    cutoff = at - KEEP_DAYS * 86_400_000
    sql = "DELETE FROM limit_hits WHERE rowid IN (SELECT rowid FROM limit_hits WHERE at<? LIMIT ?)"
    total = 0
    while True:
        if hasattr(target, "transaction"):
            with target.transaction() as tx:
                took = int(tx.execute(sql, (cutoff, step)).rowcount or 0)
        else:
            took = int(target.execute(sql, (cutoff, step)).rowcount or 0)
        total += took
        if took < step:
            return total


# ---------------------------------------------------------------------------------------------- deferred runs
LIMITED = "limited"  # the holds kind and the jobs.hold_kind of a run a limit deferred


def defer_job(
    conn: Any, job: Mapping[str, Any], limited: Limited, *, task_id: str | None, reason: str = ""
) -> dict[str, Any]:
    """Keep a queued run a `defer` limit stopped and start it at `readmit_at`: the job is held (`hold_kind` limited, so
    backend/wake_presets.py never batches or releases it) and a `limited` hold on its task (or its bot, for a run about
    no task) says why and until when, listing the jobs it holds. Never canceled: `readmit_due` lets it go to the claim,
    which asks the limits again."""
    from . import holds
    from .store import H

    until = limited.until
    bot = str(job["bot_id"])
    jid = str(job["id"])
    conn.execute(
        "UPDATE jobs SET held=1, hold_until=?, hold_kind=? WHERE id=? AND state='queued'", (until, LIMITED, jid)
    )
    holdable = ("task", task_id) if task_id else ("bot", bot)
    # Remove this job from any other open `limited` hold so raising an earlier action never unholds a job
    # that has since been deferred by a different action/scope.
    for other in conn.execute(
        "SELECT id, details FROM holds INDEXED BY holds_open WHERE kind=? AND released_at IS NULL "
        "AND NOT (holdable_type=? AND holdable_id=? AND coalesce(bot_id,'')=? AND coalesce(action,'')=?) "
        "AND EXISTS (SELECT 1 FROM json_each(holds.details, '$.jobs') WHERE value=?)",
        (LIMITED, *holdable, bot, limited.action, jid),
    ).fetchall():
        try:
            od = dict(json.loads(other["details"] or "{}"))
        except (TypeError, ValueError):
            continue
        ojobs = od.get("jobs")
        if isinstance(ojobs, list) and jid in ojobs:
            od["jobs"] = [x for x in ojobs if x != jid]
            conn.execute(
                "UPDATE holds SET details=?, updated_at=? WHERE id=?",
                (json.dumps(od, separators=(",", ":")), H.now(), other["id"]),
            )
    was = conn.execute(
        "SELECT details, until_at FROM holds INDEXED BY holds_open WHERE kind=? AND holdable_type=? AND holdable_id=? "
        "AND coalesce(bot_id,'')=? AND coalesce(action,'')=? AND released_at IS NULL",
        (LIMITED, *holdable, bot, limited.action),
    ).fetchone()
    details: dict[str, Any] = {}
    if was:
        try:
            details = dict(json.loads(was[0] or "{}"))
        except (TypeError, ValueError):
            details = {}
    jobs = [j for j in details.get("jobs") or [] if j != jid] + [jid]
    details.pop("raised_by", None)
    first = limited.first
    details.update(
        {"jobs": jobs, "window": first.window, "count": first.count, "limit": first.limit, "scope": first.scope}
    )
    return holds.put(
        conn,
        LIMITED,
        holdable[0],
        str(holdable[1]),
        actor=H.TICO_ACTOR,
        bot_id=bot,
        action=limited.action,
        reason=reason or f"Paused by a limit: {limited.words()}",
        details=details,
        until_at=max(until, str(was[1] or "")) if was else until,
    )


READMIT_AT_MOST = 200  # due deferred runs let go per scheduler tick, oldest first
_DUE = (
    "SELECT j.id FROM jobs j INDEXED BY jobs_held_queued WHERE j.held=1 AND j.state='queued' AND j.hold_kind=? "
    "AND j.hold_until<=? ORDER BY j.created_at, j.id LIMIT ?"
)


def readmit_due(conn: Any, at: str | None = None) -> list[str]:
    """Let go of the deferred runs whose wait is over, oldest first: each goes back to the claim unheld, which takes
    the limits again (and defers it again while they are still full). Their `limited` holds that have passed end as
    expired. Runs in the scheduler's write transaction (wake_presets.tick)."""
    from .store import H

    now = at or H.now()
    due = [str(row[0]) for row in conn.execute(_DUE, (LIMITED, now, READMIT_AT_MOST)).fetchall()]
    if due:
        conn.execute(
            "UPDATE jobs SET held=0, hold_until=NULL, hold_kind='' WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(due),),
        )
    conn.execute(_EXPIRED, (now, now, LIMITED, now, LIMITED))
    return due


# A limited hold whose wait has passed ends once none of its jobs is still held: a job past READMIT_AT_MOST waits for
# the next tick under its hold, so the task still shows why and a snooze or end still finds it (moot).
# When an overflow hold finishes draining after `readmit_raised`, preserve its `raised` attribution and actor.
_EXPIRED = (
    "UPDATE holds SET released_at=?, "
    "released_by_id=COALESCE(json_extract(details, '$.raised_by'), 'keeper'), "
    "released_how=CASE WHEN json_extract(details, '$.raised_by') IS NOT NULL THEN 'raised' ELSE 'expired' END, "
    "updated_at=? "
    "WHERE kind=? AND released_at IS NULL AND until_at<=? AND NOT EXISTS (SELECT 1 FROM json_each(holds.details, "
    "'$.jobs') x JOIN jobs j ON j.id = x.value WHERE j.state='queued' AND j.held=1 AND j.hold_kind=?)"
)


def readmit_raised(conn: Any, scope: str, action: str, actor: str, *, at: str | None = None) -> list[str]:
    """Bounded readmit after a ceiling for `(scope, action)` was raised (or set to no limit).

    Releases at most READMIT_AT_MOST linked queued jobs immediately (oldest first) back to the claim — where every gate
    (Spend, Finance, Company pause, Runaway, Pace) is rechecked — and marks any remaining linked jobs' `hold_until=now`
    so subsequent `readmit_due` ticks durably finish draining large backlogs. Closes each matching `limited` hold with
    `released_how='raised'` ONLY once zero of its linked queued jobs remain held.
    """
    from .store import H

    now = at or H.now()
    if scope == "company":
        hold_rows = conn.execute(
            "SELECT id, details FROM holds INDEXED BY holds_open WHERE kind=? AND action=? AND released_at IS NULL",
            (LIMITED, action),
        ).fetchall()
    else:
        hold_rows = conn.execute(
            "SELECT id, details FROM holds INDEXED BY holds_open "
            "WHERE kind=? AND action=? AND released_at IS NULL AND json_extract(details, '$.scope')=?",
            (LIMITED, action, scope),
        ).fetchall()
    if not hold_rows:
        return []
    hold_ids = [str(r["id"]) for r in hold_rows]
    linked_job_ids: list[str] = []
    for r in hold_rows:
        try:
            d = json.loads(r["details"] or "{}")
        except (TypeError, ValueError):
            d = {}
        for jid in d.get("jobs") or []:
            if isinstance(jid, str):
                linked_job_ids.append(jid)
    linked_job_ids = list(dict.fromkeys(linked_job_ids))

    released: list[str] = []
    if linked_job_ids:
        all_held = [
            str(r[0])
            for r in conn.execute(
                "SELECT id FROM jobs WHERE id IN (SELECT value FROM json_each(?)) "
                "AND state='queued' AND held=1 AND hold_kind=? ORDER BY created_at, id",
                (json.dumps(linked_job_ids), LIMITED),
            ).fetchall()
        ]
        released = all_held[:READMIT_AT_MOST]
        overflow = all_held[READMIT_AT_MOST:]
        if released:
            conn.execute(
                "UPDATE jobs SET held=0, hold_until=NULL, hold_kind='' WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(released),),
            )
        if overflow:
            conn.execute(
                "UPDATE jobs SET hold_until=? WHERE id IN (SELECT value FROM json_each(?))",
                (now, json.dumps(overflow)),
            )
            conn.execute(
                "UPDATE holds SET until_at=?, details=json_set(COALESCE(NULLIF(details,''), '{}'), '$.raised_by', ?), "
                "updated_at=? WHERE id IN (SELECT value FROM json_each(?)) AND released_at IS NULL",
                (now, actor, now, json.dumps(hold_ids)),
            )

    conn.execute(
        "UPDATE holds SET released_at=?, released_by_id=?, released_how='raised', updated_at=? "
        "WHERE id IN (SELECT value FROM json_each(?)) AND released_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM json_each(holds.details, '$.jobs') x "
        "JOIN jobs j ON j.id = x.value WHERE j.state='queued' AND j.held=1 AND j.hold_kind=?)",
        (now, actor, now, json.dumps(hold_ids), LIMITED),
    )
    return released
