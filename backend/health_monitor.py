# pyright: strict
"""The Health System Monitor: Check health's findings (backend/maintenance_steps/check_health.py) as one deduplicated
list of signals, and which of them may become an Agent Ops task now.

- Signals (`signals`): the readers' findings grouped by signature, as allowlisted records: the check, its fixed
  meaning (maintenance_health.MEANING, else the check's own label), the worst severity, how many places have it, a hash
  of its fix, when it was first and last seen, and three flags (`resting`, `urgent`, `is_invariant`). No finding
  detail, task text or message text is in a signal.
- Resting (`resting`): an intentional pause or an expected wait. A bot a person paused, a company pause (for the
  checks in PAUSE_SENSITIVE), a task snoozed, a check subtask held until its model's reset (`check-limited:<task>`), a
  `limited` hold (backend/limits.py) or a usage-limit hold still ahead on a login the bot signs in with (`login_wait`),
  or a finding whose reset (`until_at`: a provider's, or a page check's login hold) is still ahead. Once that reset passes, or turns keep failing on the limit after an earlier reset
  (maintenance_health.LOGIN_LIMITS of them), the signal is actionable again. A resting signal is recorded and shown,
  and never files a task or wakes Agent Ops.
- The Monitor: the built-in `builtin:health` row in stage_rules (on_kind `system`, target `health`, every 60 minutes:
  each Maintenance run). Its typed
  question (questions/monitor.json) is asked about a plain warning only: not resting, not bad, not a production check,
  not an urgent check, with no Agent Ops task open, seen on an earlier run. `file` files it; `leave_alone` leaves it
  until its signal changes or RECHECK_HOURS pass. Decide down, unconfigured or unsure files it, as before Monitors.
- Floor (`gate`): a bad signal, a production check (`inv:*`) or an urgent check files whatever Decide says, on the run
  that first finds it.
- Rate limit: a new task takes `health.file_sig` on `health_sig:<sig>` (1 a day) and `health.file` on
  `system:health` (10 a day), both or neither (limits.take). A signal the limit defers is kept in DEFERRED_KEY with its
  `retry_after`, read whatever the watermark says, and filed on the first pass after that time while it is still
  there. The run's wake says how many wait (`overflow_notice`). The out-of-band `worker_died` filing
  (check_health.file_check_now) takes no limit.
- Acknowledgment: each signal has a private fingerprint (`fingerprint`: a hash of its filed places' keys, its severity
  and its normalized fix, never its count alone or its resting state) and a clear generation (`gen`, one more on each
  confirmed clear). The registry entry of a signature's Health task keeps the fingerprint the task last showed (`fp`:
  set only when the task or a comment on it showed those places, dropped on a clear) and the generation (`gen`). A
  person who closes that task acknowledges them (`on_task_closed`, inside the engine's close); a task with nothing
  shown since its problem cleared acknowledges nothing, and a reopen takes the acknowledgment back
  (`on_task_reopened`). While the signal keeps the acknowledged fingerprint
  and generation and stays off the floor, it files no task, retries no deferral and asks Decide nothing (`acked`). A
  clear, a change of keys, severity or fix, or the floor files again. A bot's close, Tico's own clear, Done and a
  reassignment acknowledge nothing.
- Fence (FENCE_KEY): a scan reads the fence with its findings (`fence`); its write is refused when another scan wrote
  since (`stale`), and a signature whose task a person closed, or anyone reopened, since the scan read (`task_rev`) is
  left whole for the next scan: its findings and its task alike. Decide's
  answers carry the mark they judged (`ask`); an answer whose signal moved since is asked again (`judged`).
- Watermark (`watermark`): a hash over each signal's (signature, severity, fingerprint, generation, resting, open task,
  closed at, acknowledged). An unchanged watermark with no deferred signal due and no verdict due asks Decide nothing.
"""

import hashlib
import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from . import hubdb as _hubdb
from . import limits
from . import maintenance_health as _maintenance_health
from . import monitor_core

if TYPE_CHECKING:
    from .store import Store

H: Any = _hubdb
MH: Any = _maintenance_health
Row = dict[str, Any]

HEALTH_ID = "builtin:health"
TARGET = "health"
ON = "system:health"
SCOPE = "system:health"  # the limits scope every new Health task and report is charged on
FILE_SIG = "health.file_sig"
FILE_ALL = "health.file"
REPORT = "health.report"
# registry_metadata per signature: {task, keys, count, cleared, severity, action, fp, gen, acked_at, acked_fp, acked_gen,
# task_rev}
TASK_PREFIX = "health-task:"
WAKE_KEY = "health-wake:pending"  # registry_metadata: the task ids whose Agent Ops wake waits (gate refused / resting)
OFFLINE_STATE = "health-offline:state"  # registry_metadata: per offline finding, the computers its last text named
WATERMARK_KEY = "health_monitor:watermark"
VERDICTS_KEY = "health_monitor:verdicts"
DEFERRED_KEY = "health-deferred"
FENCE_KEY = "health_monitor:fence"  # {scan: writes of a scan, task: a person's closes and every reopen}
ACK = ("acked_at", "acked_fp", "acked_gen")
RECHECK_HOURS = 24  # a plain warning Decide left alone is asked about again after this long, changed or not
FILE, LEAVE_ALONE = "file", "leave_alone"
ACTIONS = (FILE, LEAVE_ALONE)
TITLE_CHARS = 200
NAME = "Health"

# How fast a check files. "urgent": on the first run that finds it (and part of the floor). Any check not listed is
# "noisy": it files on the second run that finds it, so a blip does not wake anyone. Page checks are listed by their
# Health page id (the part before the first colon: `disk:<computer>` is `disk`).
TAGS: dict[str, str] = {
    # urgent: Tico's own pipeline is failing (a push, a worktree, the event stream, runner requests), a busy process
    # the runner already confirmed over two samples, the database and its write lock, backups, and sign-in
    "push_stuck": "urgent",
    "worktree_error": "urgent",
    "worktree_fallback": "urgent",
    "cannot_fetch": "urgent",
    "event_stream": "urgent",
    "worker_died": "urgent",  # a server's background worker is dead until a restart: nothing comes back on its own
    "readiness_403": "urgent",
    "local_busy": "urgent",
    "lease_overdue": "urgent",
    "sign_in_held": "urgent",
    "long_holds": "urgent",
    "runner_errors": "urgent",
    "backups": "urgent",
    "credential_kms": "urgent",
    "github_auth": "urgent",
    "computer_signin": "urgent",
    "models": "urgent",
    "gateway": "urgent",
    "hook_relay": "urgent",
    "never_stuck": "urgent",  # a rule that holds at all times is broken (never_stuck.rules_hold): an engine bug
    "update_stuck": "urgent",  # already held 45 minutes or still 15 (runner_versions.stuck): no blip
    # noisy (the default for anything else): a state that can be a blip, a slow or idle computer, a usage limit, a version
    "runner_outdated": "noisy",
    "limited_no_fallback": "noisy",
    "default_login_limited": "noisy",
    "runner_restarting": "noisy",
    "stuck_setup": "noisy",
    "computer_silent": "noisy",
    "queue_idle": "noisy",
    "server_cpu": "noisy",
    "run_hold": "noisy",
    "new_sessions": "noisy",
    "turn_budget": "noisy",
    "reviewer_holds_tasks": "noisy",
    "responder_has_tasks": "noisy",
    "doer_idle": "noisy",
    "org_rules_unchecked": "noisy",
    "refused_again": "noisy",
    "webhook_stuck": "noisy",
    "automation_overdue": "noisy",
    "automation_failing": "noisy",
    "relay_silent": "noisy",
    "recorder_drops": "noisy",
    "queue": "noisy",
    "computer_logins": "noisy",
    "tokens": "noisy",
    "slow": "noisy",
    "runner_load": "noisy",
    "performance": "noisy",
    "disk": "noisy",
    "disk_headroom_trajectory": "noisy",
    "pool_membership_integrity": "noisy",
    "turns": "noisy",
    "turn_limit": "noisy",  # most often a limit lowered while the bot's turns ran: it clears as they end
}

DEFAULT_ASK = (
    "Does this health signal need an Agent Ops task now, rather than waiting for the next hourly check "
    "to see whether it clears on its own?"
)
# Checks whose key names one bot (`<check>:<bot>[:...]`) or one task (`<check>:<task>`): their pauses are the bot's
# or the task's own.
BOT_KEYED = frozenset(
    {
        "limited_no_fallback",
        "run_hold",
        "turn_budget",
        "new_sessions",
        "claim_failed",
        "claim_check",
        "stuck_setup",
        "queue_idle",
        "queue_refused",
        "worktree_error",
    }
)
TASK_KEYED = frozenset({"check_limited"})
# Checks a company pause explains: no turn starts while it is on, so queued, held and limited work waits on purpose.
PAUSE_SENSITIVE = frozenset(
    {
        "limited_no_fallback",
        "stuck_setup",
        "queue_idle",
        "queue_refused",
        "check_limited",
        "automation_failing",
        "page:turns",
        "page:queue",
        "page:waiting",
        "page:queue_refused",
    }
)
# Checks a usage limit on a login the bot signs in with explains, while it lasts.
LOGIN_KEYED = frozenset({"limited_no_fallback", "queue_idle", "queue_refused"})
# Holds that are a wait with an end: a limit's deferral (limits.LIMITED) and a login's usage limit (holds.LOGIN_LIMIT).
WAIT_HOLDS = ("limited", "usage_limit")


# ----------------------------------------------------------------------------- the Monitor row
def monitor(conn: Any) -> Row | None:
    """The Health Rule as Decide is asked it: the row when it is active, the built-in plain `ask` when an install has
    no row yet, None when the row is retired/inactive or has blank `ask` ($0 always-file without calling Decide)."""
    from . import stage_rules

    found: Any = stage_rules.get(conn, HEALTH_ID)
    if found is None:
        return {"id": HEALTH_ID, "name": NAME, "ask": DEFAULT_ASK, "do": FILE}
    row = cast(Row, found)
    if row.get("retired_at") or row.get("status") != "active":
        return None
    ask_text = str(row.get("ask") or row.get("jev") or "").strip()
    if not ask_text:
        return None
    return {**row, "ask": ask_text, "do": FILE}


def engine(store: "Store") -> Any:
    """The decision model the Monitor asks, or None (Decide unconfigured, a demo, a rehearsal, over the spend cap)."""
    from . import stage_rule_timers

    timers: Any = stage_rule_timers
    try:
        return timers._engine(store)
    except Exception:  # noqa: BLE001 - no engine is Decide down: the floor still files and plain warnings file as before
        return None


# ----------------------------------------------------------------------------- signals
def tag_of(check_id: str) -> str:
    """`urgent` or `noisy` for a finding's check id: a page check by its Health page id (`page:disk:<computer>` is
    `disk`), a production check by its own id (`inv:lease_overdue` is `lease_overdue`)."""
    if check_id.startswith("page:"):
        base = check_id[len("page:") :].split(":", 1)[0]
    elif check_id.startswith("inv:"):
        base = check_id[len("inv:") :]
    else:
        base = check_id
    return TAGS.get(base, "noisy")


def urgent(check_id: str) -> bool:
    return tag_of(check_id) == "urgent"


def immediate(item: Mapping[str, Any]) -> bool:
    """Whether a finding files on the run that first finds it: an urgent check, a bad one, or a production check."""
    check = str(item.get("check_id") or "")
    return urgent(check) or item.get("severity") == MH.BAD or check.startswith("inv:")


def pending_on_run(was_present: bool, item: Mapping[str, Any]) -> bool:
    """Whether a finding seen this run stays pending (first sighting of a noisy warning) rather than filing now."""
    return not (was_present or immediate(item))


def _title(item: Mapping[str, Any]) -> str:
    """A signal's fixed words: its check's meaning or label, never a finding's own title, which can name a bot, a
    computer, a person or a task."""
    from . import invariants

    check = str(item.get("check_id") or "")
    if check.startswith("page:"):
        return f"Health page check: {check[len('page:') :].replace('_', ' ')}"[:TITLE_CHARS]
    if check.startswith("inv:"):
        found: Any = invariants.BY_ID.get(check[len("inv:") :])
        return (f"Production check: {found.label}" if found is not None else check)[:TITLE_CHARS]
    return str(MH.MEANING.get(check) or check)[:TITLE_CHARS]


def _part(key: str, at: int) -> str:
    parts = key.split(":")
    return parts[at] if len(parts) > at else ""


def resting(conn: Any, item: Mapping[str, Any], now: str) -> bool:
    """Whether a finding is an intentional pause or an expected wait now (module docstring)."""
    check, key = str(item.get("check_id") or ""), str(item.get("key") or "")
    if check in PAUSE_SENSITIVE and _company_paused(conn):
        return True
    if item.get("until_at"):
        until = H.parse_ts(str(item["until_at"]))
        if until is not None:
            at = H.parse_ts(now)
            until = until.replace(tzinfo=at.tzinfo) if until.tzinfo is None else until
            return until > at and int(item.get("outlived") or 0) < int(MH.LOGIN_LIMITS)
    if check in TASK_KEYED and (task_id := _part(key, 1)):
        if conn.execute(
            "SELECT 1 FROM snoozes WHERE task_id=? AND ended_at IS NULL AND (until_at IS NULL OR until_at>?)",
            (task_id, now),
        ).fetchone():
            return True
        if check == "check_limited" and _check_held(conn, task_id, now):
            return True
        return _waits(conn, "task", task_id, now)
    if check in BOT_KEYED and (bot := _part(key, 1)):
        return _bot_resting(conn, bot, now, logins=check in LOGIN_KEYED)
    if check == "automation_failing" and (aid := _part(key, 1)):
        from . import cloud_access

        if cloud_access.routines_paused(conn):
            return True
        auto = conn.execute("SELECT owner_id FROM automations WHERE id=?", (aid,)).fetchone()
        owner = str(auto[0]) if auto else ""
        if owner.startswith("bot:"):
            return _bot_resting(conn, owner[4:], now, logins=True)
    return False


def _bot_resting(conn: Any, bot: str, now: str, *, logins: bool) -> bool:
    row = conn.execute("SELECT state FROM bots WHERE id=? OR slug=?", (bot, bot)).fetchone()
    if row and row[0] == "paused":
        return True
    if conn.execute(
        "SELECT 1 FROM holds WHERE kind='paused' AND holdable_type='bot' AND holdable_id=? AND released_at IS NULL",
        (bot,),
    ).fetchone():
        return True
    return _waits(conn, "bot", bot, now, logins=logins)


def _company_paused(conn: Any) -> bool:
    """A person paused the whole company (backend/company_pause.py): no turn starts, so queued work waits on purpose."""
    return (
        conn.execute(
            "SELECT 1 FROM holds WHERE kind='paused' AND holdable_type='company' AND released_at IS NULL LIMIT 1"
        ).fetchone()
        is not None
    )


def _check_held(conn: Any, task_id: str, now: str) -> bool:
    """A check subtask a usage limit holds until its reset (check_models.hold): `check-limited:<task>`'s `until`."""
    row = conn.execute("SELECT value FROM registry_metadata WHERE key=?", ("check-limited:" + task_id,)).fetchone()
    until = str(_loads(row[0] if row else None, {}).get("until") or "")
    return bool(until) and until > now


def _waits(conn: Any, kind: str, ident: str, now: str, *, logins: bool = False) -> bool:
    """Whether a wait with an end still ahead holds a bot or a task: its own `limited` or usage-limit hold and, with
    `logins`, a usage-limit hold on a login the bot signs in with (its computer's own, or a plan it is given)."""
    marks = ",".join("?" * len(WAIT_HOLDS))
    if conn.execute(
        f"SELECT 1 FROM holds WHERE kind IN ({marks}) AND released_at IS NULL AND until_at>? AND "
        "((holdable_type=? AND holdable_id=?) OR coalesce(bot_id,'')=?) LIMIT 1",
        (*WAIT_HOLDS, now, kind, ident, ident if kind == "bot" else "\x00"),
    ).fetchone():
        return True
    return kind == "bot" and logins and login_wait(conn, now, bot=ident) is not None


def login_wait(
    conn: Any, now: str, *, bot: str = "", runner_id: str = "", plans: bool = False, every: bool = False
) -> str | None:
    """The earliest end still ahead of an open usage-limit hold on a login (backend/login_holds.py): a bot's (its
    computer's own logins and the plans it is given), a computer's own logins, with `plans` any plan's, with `every`
    any login's. None when no such hold waits."""
    where: list[str] = ["1"] if every else []
    args: list[Any] = []
    if bot:
        # A login's holdable_id starts with its computer (`<runner>|<profile>|<runtime>`) or its plan (`sub:<id>|...`).
        where.append(
            "EXISTS (SELECT 1 FROM assignments s WHERE s.bot=? AND substr(holdable_id,1,length(s.runner_id)+1)="
            "s.runner_id || '|') OR EXISTS (SELECT 1 FROM agent_subscriptions a WHERE a.bot=? AND "
            "a.subscription_id<>'' AND substr(holdable_id,1,length(a.subscription_id)+5)='sub:' || a.subscription_id "
            "|| '|')"
        )
        args += [bot, bot]
    if runner_id:
        where.append("substr(holdable_id,1,length(?)+1)=? || '|'")
        args += [runner_id, runner_id]
    if plans:
        where.append("substr(holdable_id,1,4)='sub:'")
    if not where:
        return None
    row = conn.execute(
        "SELECT min(until_at) FROM holds WHERE kind='usage_limit' AND holdable_type='login' AND released_at IS NULL "
        f"AND until_at>? AND ({' OR '.join(where)})",
        (now, *args),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def registry(conn: Any, sig: str) -> Row:
    """The registry entry for `sig` (`health-task:<sig>`), or {}."""
    return cast(Row, _get(conn, TASK_PREFIX + sig, {}))


def save_registry(conn: Any, sig: str, reg: Mapping[str, Any]) -> None:
    """Persist the registry entry for `sig` (`health-task:<sig>`)."""
    _set(conn, TASK_PREFIX + sig, dict(reg))


def registered_signatures(conn: Any) -> set[str]:
    """Every signature with an Agent Ops task registered (open or not)."""
    rows = conn.execute("SELECT key FROM registry_metadata WHERE key LIKE ?", (TASK_PREFIX + "%",)).fetchall()
    return {str(row[0])[len(TASK_PREFIX) :] for row in rows}


def wake_waiting(conn: Any) -> list[str]:
    """The task ids whose Agent Ops wake waits (`health-wake:pending`)."""
    found: Any = _get(conn, WAKE_KEY, [])
    return [str(t) for t in found if isinstance(t, str) and t]


def set_wake_waiting(conn: Any, ids: Sequence[str]) -> None:
    """Save the pending wake task ids, or clear the key when empty."""
    cleaned = [str(t) for t in ids if t]
    if cleaned:
        _set(conn, WAKE_KEY, cleaned)
    else:
        conn.execute("DELETE FROM registry_metadata WHERE key=?", (WAKE_KEY,))


def offline_state(conn: Any) -> dict[str, list[str]]:
    """Per offline aggregate key, the computers its last text named (`health-offline:state`)."""
    return cast(dict[str, list[str]], _get(conn, OFFLINE_STATE, {}))


def save_offline_state(conn: Any, state: Mapping[str, Sequence[str]]) -> None:
    """Persist the offline aggregate state (`health-offline:state`)."""
    _set(conn, OFFLINE_STATE, {str(k): list(v) for k, v in state.items()})


def _registry(conn: Any, sig: str) -> Row:
    return registry(conn, sig)


def _task_state(conn: Any, reg: Mapping[str, Any]) -> tuple[str, str, str]:
    """(open task id, closed task id, its closed_at) of a signature's registered Agent Ops task (`reg`)."""
    task_id = str(reg.get("task") or "")
    if not task_id:
        return "", "", ""
    row = conn.execute("SELECT owner_id, status, closed_at FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        return "", "", ""
    if row[1] == "open" and row[0] == "bot:" + str(MH.AGENT_OPS):
        return task_id, "", ""
    return "", task_id, str(row[2] or "")


def fingerprint(items: Iterable[Mapping[str, Any]]) -> str:
    """A signal's private fingerprint: its affected keys, its worst severity and its fix with spacing normalized. Two
    places swapped for two others change it; a pause, a resume or a repeat does not."""
    listed = list(items)
    keys = sorted({str(i.get("key") or "") for i in listed})
    severity = MH.BAD if any(i.get("severity") == MH.BAD for i in listed) else MH.WARN
    fixes = sorted({" ".join(str(i.get("fix") or "").split()) for i in listed})
    return hashlib.sha256(json.dumps([keys, severity, fixes]).encode()).hexdigest()[:16]


def _acked(reg: Mapping[str, Any], signal: Mapping[str, Any]) -> bool:
    """Whether a person's close acknowledged this very signal: the same fingerprint and generation, off the floor."""
    return (
        bool(reg.get("acked_at"))
        and reg.get("acked_fp") == signal["fingerprint"]
        and int(reg.get("acked_gen") or 0) == signal["gen"]
        and not floor(signal)
    )


def signals(conn: Any, found: Iterable[Mapping[str, Any]], now: str, *, written: bool = True) -> dict[str, Row]:
    """The findings seen now, one allowlisted record per signature (module docstring), by signature. Its fingerprint
    covers the places filed this run: read after the run wrote its findings (`written`), those no longer pending;
    read before, those seen on an earlier run or filing at once (check_health.apply's rule)."""
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for item in found:
        grouped.setdefault(str(item["signature"]), []).append(item)
    out: dict[str, Row] = {}
    for sig, items in sorted(grouped.items()):
        keys = sorted({str(i["key"]) for i in items})
        marks = ",".join("?" * len(keys))
        rows = conn.execute(
            f"SELECT key, first_seen_at, last_seen_at, present, pending FROM health_findings WHERE key IN ({marks})",
            keys,
        ).fetchall()
        live = [r for r in rows if r[3]]
        state = {str(r[0]): (bool(r[3]), bool(r[4])) for r in rows}
        filed = [
            i
            for i in items
            if (written and state.get(str(i["key"])) == (True, False))
            or (not written and (state.get(str(i["key"]), (False, False))[0] or immediate(i)))
        ]
        first = min([str(r[1]) for r in live if r[1]] or [now])
        last = max([str(r[2]) for r in live if r[2]] or [now])
        head = items[0]
        check = str(head.get("check_id") or "")
        fixes = sorted({str(i.get("fix") or "") for i in items})
        reg = _registry(conn, sig)
        open_task, closed_task, closed_at = _task_state(conn, reg)
        signal: Row = {
            "signature": sig,
            "check_id": check,
            "kind": str(head.get("kind") or ""),
            "severity": MH.BAD if any(i.get("severity") == MH.BAD for i in items) else MH.WARN,
            "title": _title(head),
            "affected_count": len(keys),
            "fix_hash": hashlib.sha256("\n".join(fixes).encode()).hexdigest()[:12],
            "first_seen": first,
            "last_seen": last,
            # Resting only while every place rests: one place that needs a hand makes the signal actionable.
            "resting": all(resting(conn, i, now) for i in items),
            "urgent": urgent(check),
            "is_invariant": check.startswith("inv:"),
            # On an earlier run: this run files it (a noisy check's second run), so Decide may be asked.
            "seen_before": bool(live),
            "open_task_id": open_task,
            "closed_task_id": closed_task,
            "recent_closed_at": closed_at,
            "fingerprint": fingerprint(filed),
            "gen": int(reg.get("gen") or 0),
        }
        signal["acked"] = _acked(reg, signal)
        out[sig] = signal
    return out


def floor(signal: Mapping[str, Any]) -> bool:
    """Whether a signal files whatever Decide says: bad, a production check, or an urgent check."""
    return bool(signal["severity"] == MH.BAD or signal["is_invariant"] or signal["urgent"])


def _tuple(signal: Mapping[str, Any]) -> list[Any]:
    return [
        signal.get("signature"),
        signal.get("severity"),
        signal.get("fingerprint"),
        signal.get("gen") or 0,
        bool(signal.get("resting")),
        signal.get("open_task_id") or "",
        signal.get("recent_closed_at") or "",
        bool(signal.get("acked")),
    ]


def watermark(found: Mapping[str, Mapping[str, Any]]) -> str:
    """The hash of every signal's tuple: it changes when anything that could change a decision changes."""
    rows = sorted(_tuple(s) for s in found.values())
    return hashlib.sha256(json.dumps(rows, default=str).encode()).hexdigest()[:24]


def _mark(signal: Mapping[str, Any]) -> str:
    """One signal's own tuple, without its task: the verdict Decide gave holds while this stays."""
    return hashlib.sha256(json.dumps(_tuple(signal)[:5], default=str).encode()).hexdigest()[:16]


# ----------------------------------------------------------------------------- state in registry_metadata
def _loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    try:
        found = json.loads(str(value))
    except ValueError:
        return default
    return found if isinstance(found, type(default)) else default


def _get(conn: Any, key: str, default: Any) -> Any:
    row = conn.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()
    return _loads(row[0] if row else None, default)


def _set(conn: Any, key: str, value: Any) -> None:
    conn.execute(
        "INSERT INTO registry_metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)),
    )


def deferred(conn: Any) -> dict[str, Row]:
    """The signals a limit deferred: {signature: {retry_after, since}}."""
    return cast(dict[str, Row], _get(conn, DEFERRED_KEY, {}))


def verdicts(conn: Any) -> dict[str, Row]:
    return cast(dict[str, Row], _get(conn, VERDICTS_KEY, {}))


def _verdict_due(stored: Mapping[str, Any] | None, signal: Mapping[str, Any], now: str) -> bool:
    if not stored or stored.get("mark") != _mark(signal):
        return True
    return H.shift(str(stored.get("at") or now), hours=RECHECK_HOURS) <= now


def to_ask(conn: Any, found: Iterable[Mapping[str, Any]], now: str) -> tuple[list[Row], bool]:
    """Read in the run's snapshot: the plain warnings Decide is asked about this run (each one a person has not
    acknowledged whose signal moved since Decide last answered, or whose answer is RECHECK_HOURS old), and whether the run is quiet: the watermark as the
    last full run wrote it, no deferred signal due and nothing to ask."""
    current = signals(conn, found, now, written=False)
    kept = verdicts(conn)
    asked = [
        s
        for s in current.values()
        if s["kind"] == MH.SETUP
        and not s["resting"]
        and not floor(s)
        and not s["acked"]
        and not s["open_task_id"]
        and s["seen_before"]
        and _verdict_due(kept.get(s["signature"]), s, now)
    ]
    due = any(str(d.get("retry_after") or "") <= now for d in deferred(conn).values())
    still = _get(conn, WATERMARK_KEY, {}).get("hash") == watermark(current)
    return asked, still and not due and not asked


# ----------------------------------------------------------------------------- asking Decide
class SignalTarget:
    """One signal as Decide reads it: allowlisted fields only, no detail and no evidence."""

    def __init__(self, signal: Mapping[str, Any]) -> None:
        self.signal = signal

    @property
    def id(self) -> str:
        return str(self.signal["signature"])

    @property
    def private(self) -> bool:
        return False

    @property
    def reader_key(self) -> str:
        return ON

    def blob(self) -> Row:
        s = self.signal
        return {
            "target": {"kind": "health_signal", "check": s["check_id"], "title": s["title"]},
            "facts": {k: s[k] for k in ("severity", "affected_count", "kind", "first_seen", "last_seen", "resting")},
            "evidence": [],
        }

    def evidence_mark(self) -> str:
        return _mark(self.signal)


def ask(store: "Store", asked: Sequence[Mapping[str, Any]], *, engine_: Any = ...) -> dict[str, Row]:
    """Decide's verdict per signature for `asked`, with no transaction held: {action: FILE or LEAVE_ALONE, mark: the
    signal's mark as Decide judged it}. A signal Decide could not answer gets none: it files as it did before
    Monitors."""
    if not asked:
        return {}
    with store.read() as c:
        found = monitor(c)
    if found is None:
        return {}
    asks = engine(store) if engine_ is ... else engine_
    if asks is None:
        return {}
    result = monitor_core.ask(store, asks, found, [SignalTarget(s) for s in asked])
    out: dict[str, Row] = {}
    for signal, answer in zip(asked, result.answers, strict=True):
        if isinstance(answer, BaseException):
            continue
        verdict = monitor_core.verdict(answer)
        action = LEAVE_ALONE if verdict["word"] == "no" else FILE
        out[str(signal["signature"])] = {"action": action, "mark": _mark(signal)}
    return out


def judged(
    fresh: Mapping[str, Mapping[str, Any]], current: Mapping[str, Mapping[str, Any]]
) -> tuple[dict[str, str], set[str]]:
    """Decide's answers this run, split by the mark each judged: ({signature: action} for the signals that still have
    that mark, the signatures whose signal moved since, which wait for the next run's question)."""
    valid: dict[str, str] = {}
    moved: set[str] = set()
    for sig, answer in fresh.items():
        if sig not in current:
            continue
        if answer.get("mark") == _mark(current[sig]):
            valid[sig] = str(answer.get("action") or FILE)
        else:
            moved.add(sig)
    return valid, moved


def keep_verdicts(
    conn: Any,
    fresh: Mapping[str, str],
    current: Mapping[str, Mapping[str, Any]],
    now: str,
    *,
    complete: bool,
    keep: Iterable[str] = (),
) -> None:
    """The verdicts Decide gave this run (`fresh`, from `judged`: only those whose judged mark is still the signal's),
    kept with that mark. On a run every reader read (`complete`), the
    verdicts of signals gone are dropped; otherwise a gone signal may only be unread. `keep`: signals not seen now that
    are not gone either (an offline finding held while its computers are silent)."""
    held = set(keep)
    kept = {sig: v for sig, v in verdicts(conn).items() if sig in current or sig in held or not complete}
    for sig, action in fresh.items():
        if sig in current:
            kept[sig] = {"action": action, "mark": _mark(current[sig]), "at": now}
    _set(conn, VERDICTS_KEY, kept)


# ----------------------------------------------------------------------------- the gate and the limit
def left_alone(conn: Any, signal: Mapping[str, Any], fresh: Mapping[str, str], now: str) -> bool:
    """Whether Decide left a plain warning alone (this run, or earlier for the same signal, not yet due again)."""
    if floor(signal):
        return False
    if signal["signature"] in fresh:
        return fresh[signal["signature"]] == LEAVE_ALONE
    stored = verdicts(conn).get(str(signal["signature"]))
    return bool(stored and stored.get("action") == LEAVE_ALONE and not _verdict_due(stored, signal, now))


def take(conn: Any, sig: str, now: str) -> tuple[str, limits.Limited | None]:
    """Charge a new Health task for `sig` (both scopes, or neither). Returns the action id and None when admitted, or
    the Limited answer, after keeping the signal deferred until its `retry_after`."""
    waiting = deferred(conn)
    held = waiting.get(sig)
    action_id = f"health.file:{sig}:{uuid.uuid4().hex[:12]}"
    if held and str(held.get("retry_after") or "") > now:
        return action_id, limits.Limited(action_id, limits.ms(str(held["retry_after"])))
    taken = limits.take(conn, action_id, {f"health_sig:{sig}": FILE_SIG, SCOPE: FILE_ALL}, now_ms=limits.ms(now))
    if isinstance(taken, limits.Limited):
        waiting[sig] = {"retry_after": taken.until, "since": str((held or {}).get("since") or now)}
        _set(conn, DEFERRED_KEY, waiting)
        return action_id, taken
    if held:
        waiting.pop(sig, None)
        _set(conn, DEFERRED_KEY, waiting)
    return action_id, None


def undefer(conn: Any, sig: str) -> None:
    """A signal a person acknowledged retries no deferral: its waiting entry goes."""
    waiting = deferred(conn)
    if waiting.pop(sig, None) is not None:
        _set(conn, DEFERRED_KEY, waiting)


def give_back(conn: Any, action_id: str) -> None:
    """A task the limit admitted but that could not be filed takes no room."""
    limits.release_action(conn, action_id)


def overflow_notice(count: int) -> str:
    if count <= 0:
        return ""
    return f"{count} more {'finding' if count == 1 else 'findings'} waiting for tomorrow's limit."


# ----------------------------------------------------------------------------- after the lifecycle
def finish(
    conn: Any,
    found: Iterable[Mapping[str, Any]],
    now: str,
    *,
    record: bool,
    complete: bool,
    keep: Iterable[str] = (),
) -> Row:
    """After a run's lifecycle: drop the deferred signals that got their task, and, on a run every reader read
    (`complete`), those that are gone (not those in `keep`: held, not gone). A real pass (`record`) that is complete
    writes the watermark: a run with a reader down sees only part of the list. Returns
    {watermark, waiting}: the signals still deferred."""
    current = signals(conn, found, now)
    waiting = deferred(conn)
    held = set(keep)
    kept = {
        sig: d
        for sig, d in waiting.items()
        if (sig in current and not current[sig]["open_task_id"])
        or (sig not in current and (not complete or sig in held))
    }
    if kept != waiting:
        _set(conn, DEFERRED_KEY, kept)
    mark = watermark(current)
    if record and complete:
        _set(conn, WATERMARK_KEY, {"hash": mark, "at": now})
    return {"watermark": mark, "waiting": sorted(kept)}


# ----------------------------------------------------------------------------- the fence and acknowledgment
def fence(conn: Any) -> dict[str, int]:
    """{scan, task} as a scan reads it with its findings: `scan` counts the scans written, `task` a person's closes
    of a Health task and every reopen of one."""
    found = cast(Row, _get(conn, FENCE_KEY, {}))
    return {"scan": int(found.get("scan") or 0), "task": int(found.get("task") or 0)}


def _bump(conn: Any, field: str) -> int:
    marks = fence(conn)
    marks[field] += 1
    _set(conn, FENCE_KEY, marks)
    return marks[field]


def stale(conn: Any, read: Mapping[str, int] | None) -> bool:
    """In a scan's write transaction: True when another scan wrote since this one read (`read`, its `fence`), and the
    write is refused; otherwise the scan takes its turn. `read` None: the caller read in this transaction."""
    if read is not None and fence(conn)["scan"] != int(read.get("scan") or 0):
        return True
    _bump(conn, "scan")
    return False


def moved_since(reg: Mapping[str, Any], read: Mapping[str, int] | None) -> bool:
    """Whether a person closed the signature's task, or anyone reopened it, after the scan read: the next scan
    decides it."""
    return read is not None and int(reg.get("task_rev") or 0) > int(read.get("task") or 0)


def cleared(reg: Row) -> None:
    """A confirmed clear (every place gone on a read of its reader): the next showing is a new incident, a new
    generation, and the acknowledgment ends with it."""
    reg["cleared"] = True
    reg["gen"] = int(reg.get("gen") or 0) + 1
    reg.pop("fp", None)  # nothing the task shows is current any more: closing it acknowledges nothing
    for field in ACK:
        reg.pop(field, None)


def _naming(conn: Any, task_id: str) -> list[tuple[str, Row]]:
    rows = conn.execute(
        "SELECT key, value FROM registry_metadata WHERE key LIKE ? AND json_valid(value) "
        "AND json_extract(value, '$.task')=?",
        (TASK_PREFIX + "%", task_id),
    ).fetchall()
    return [(str(row[0]), cast(Row, _loads(row[1], {}))) for row in rows]


def on_task_closed(conn: Any, task_id: str, actor: str, now: str) -> None:
    """The engine's close of `task_id` by a person, in its own transaction: the Health task the registry still names
    for a signature acknowledges the fingerprint and generation it last showed. A task whose problem cleared since it
    last showed one (no `fp`) acknowledges nothing, and neither does anyone else's close."""
    if not H.is_human(actor):
        return
    for key, reg in _naming(conn, task_id):
        if reg.get("fp") and not reg.get("cleared"):
            reg.update(acked_at=now, acked_fp=reg["fp"], acked_gen=int(reg.get("gen") or 0))
        reg["task_rev"] = _bump(conn, "task")
        _set(conn, key, reg)


def on_task_reopened(conn: Any, task_id: str) -> None:
    """The engine's reopen of `task_id`, whoever closed it: any acknowledgment its close gave is taken back, and a scan
    that read before the reopen leaves the signature alone."""
    for key, reg in _naming(conn, task_id):
        for field in ACK:
            reg.pop(field, None)
        reg["task_rev"] = _bump(conn, "task")
        _set(conn, key, reg)
