"""Check health: the Maintenance run's plain-code step (no bot, no model). It finds what is wrong with this install now.

Three readers feed it, each one read in the run's snapshot:
  - the code checks in backend/maintenance_health.py (the Health Monitor's old checks), and the busy-process records a
    computer posts hourly (`local_busy`, written by the server route, read here while fresh);
  - the production checks, backend/invariants.py CHECKS, through their `read` functions. The invariant sweep keeps only the
    Health page's state for them and files no task: every finding goes through this step's lifecycle, as `inv:<check id>`;
  - the Health page's own checks (backend/health.py `view`), warn and bad ones, read as the owner (a read, no write).

The Health System Monitor (backend/health_monitor.py) decides which signature may get a new Agent Ops task: never a
resting one (a pause or a wait with an end ahead), always a bad one, a production check or an urgent check (the floor),
and a plain warning unless Decide, asked outside every transaction, left it alone. Each new task takes the `health.file`
limits (one a signature a day, ten a day in all); a signature they defer waits, with its `retry_after`, for a later run.

Lifecycle, per finding (its local key) and per signature (what it is, never where):
  - an urgent, bad or production check files on the first run that finds it; any other files on the second run (`pending`
    holds the first);
  - a setup finding files one Agent Ops task per signature, and never a second while one is open (an open Agent Ops task
    whose body names the signature is taken back into the registry). A repeat adds to the task's count, a new computer
    with the same problem comments once, a rise to bad comments and wakes, and a problem that clears closes its task as
    Tico, waking nobody (its open questions clear with it). A task a person wrote on gets a "cleared" comment instead and
    stays open for them. A closed task is not opened again: a new one opens the next time the problem shows, unless a
    person closed it and the problem is still the one it showed (health_monitor's acknowledgment). A task a
    person was given since is not Agent Ops's any more: nothing is written to it, and a new Agent Ops task opens when the
    problem shows;
  - Agent Ops is woken once per run, not once per task: a new task, a back, or a cleared one adds to the run's wake, and the
    wake is one comment, on one of those tasks, that lists them (`_wake`). The gate `_wake_allowed` may refuse it, or
    only a task at its daily cap: refused tasks wait in the marker `health-wake:pending` for the next allowed run. Every other comment is quiet;
  - a Tico bug is not a task: it goes through the report path (backend/maintenance_health.py `report`). `run` calls it after
    its write transaction, for the signatures in `details.reports_due`, and the answers go to `details.reports`;
  - with no active Agent Ops bot nothing is written: the findings are listed in `details.unrouted` on the step's row.

Check health never writes to a person. The one exception is the Tico bug report path, which the team rule
`health_monitor_reports` decides: a support approval a person reads first when that rule is off.

The step result is {status, reason, checked, found, woke, cost_usd, details}; `woke` is 1 when the run's Agent Ops wake went
out, else 0.
"""

import json
import logging
from datetime import datetime, timezone

from .. import health, hosted_updates, invariants, maintenance_limits, providers, replication, runner_versions
from .. import health_monitor as HM
from .. import maintenance_health as MH
from .. import run_triggers as RT
from .. import sources as SRC
from ..store import H

log = logging.getLogger("tico.maintenance.check_health")

AGENT_OPS = MH.AGENT_OPS
REGISTRY_PREFIX = HM.TASK_PREFIX  # registry_metadata key per signature: {task, keys, count, cleared, severity, action}
BUSY_FRESH_HOURS = 2  # a busy process not posted this long clears: its computer stopped sampling
REREPORT_HOURS = 24  # a Tico bug already reported is reported again (a comment) at most this often
WAKE_KEY = "health-wake:pending"  # registry_metadata: the task ids whose Agent Ops wake waits (the gate refused it, or a comment failed)
WAKE_LIST = 20  # the wake comment names this many tasks; the rest are counted

# How fast a check files. "urgent": on the first run that finds it. Any check not listed is "noisy": it files on the second
# run that finds it, so a problem that comes and goes in one run does not wake anyone. Page checks are listed by their
# Health page id (the part before the first colon: `disk:<computer>` is `disk`).
TAGS = {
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
    "relay_silent": "noisy",
    "recorder_drops": "noisy",
    "queue": "noisy",
    "computer_logins": "noisy",
    "tokens": "noisy",
    "slow": "noisy",
    "runner_load": "noisy",
    "performance": "noisy",
    "disk": "noisy",
    "turns": "noisy",
    "turn_limit": "noisy",  # most often a limit lowered while the bot's turns ran: it clears as they end
}
# Health page checks this step files another way, so the page reader leaves them out: `invariant:<id>` rows are the
# production checks, which the invariant reader files as `inv:<id>`; refused queued work is the code check's per-bot
# `queue_refused` task, and slow runner requests are the code check's `runner_route_latency` Tico bug report.
PAGE_LEFT_OUT = {"invariant", "queue_refused", "runner_route_latency"}
FIX_PAGE = (
    "Agent Ops: open the check on Settings > Health for the detail, fix the cause it names, and the check clears on the "
    "next run. A fix only a person can make: one ❓ on this task to the person who can make it, with the link to the "
    "check or the page where they fix it."
)
FIX_RUN = "Agent Ops: nothing to do by hand; the check clears when the next run no longer finds it."
# A production check whose fix is a person's, not the next run's: what Agent Ops does instead of FIX_RUN.
FIX_PERSON = {
    "worker_died": "Agent Ops: only a restart of the server starts the worker again, and the check clears then. One ❓ on "
    "this task to the person who runs the server, naming the worker and the time.",
}


def tag_of(check_id):
    """`urgent` or `noisy` for a finding's check id: a page check by its Health page id (`page:disk:<computer>` is `disk`),
    a production check by its own id (`inv:lease_overdue` is `lease_overdue`)."""
    if check_id.startswith("page:"):
        base = check_id[len("page:") :].split(":", 1)[0]
    elif check_id.startswith("inv:"):
        base = check_id[len("inv:") :]
    else:
        base = check_id
    return TAGS.get(base, "noisy")


def task_of(c, signature):
    """The Agent Ops task open for a signature, or None (a closed one is not open)."""
    task = _open(c, _reg_get(c, _reg_key(signature)).get("task"))
    return task["id"] if task else None


def run(c, ctx):
    """The step, as the Maintenance engine calls it. `c` is a pooled read connection with no transaction open: every reader
    reads it. The lifecycle writes in the store's own write transaction (ctx["store"]). The Tico bug reports are filed after
    that transaction, outside any write lock, for the signatures it named (`details.reports_due`); their answers go to
    `details.reports`. The engine needs to know none of this."""
    store = ctx["store"]
    if store.settings.rehearsal or store.settings.demo:
        return {
            "status": "skipped",
            "reason": "rehearsal or demo copy",
            "checked": 0,
            "found": 0,
            "woke": 0,
            "cost_usd": 0.0,
            "details": {},
        }
    ctx = dict(ctx, settings=store.settings)  # the app's settings: the engine's ctx["settings"] is the step's own row
    # One snapshot for every reader (the stuck updates and the computers they skip), on the engine's own read connection:
    # no second one from the pool. It ends before the findings are written.
    c.execute("BEGIN")
    try:
        checked, found, notes = gather(c, ctx)
        asked, quiet = HM.to_ask(c, found, _now(ctx))
        read = HM.fence(c)
    finally:
        c.rollback()
    # Decide is asked with no transaction held, and only about plain warnings whose signal moved since it last answered:
    # a quiet run (the watermark unchanged, nothing deferred due) asks nothing.
    fresh = HM.ask(store, asked)
    with store.transaction() as w:
        if asked and HM.fence(w)["scan"] == read["scan"]:
            # Re-read live findings after Decide so a source that cleared or moved while Decide ran cannot write stale
            # findings or keep a pre-clear leave_alone verdict (`HM.judged` drops verdicts whose signal moved).
            checked, found, notes = gather(w, ctx)
        result = apply(w, ctx, checked, found, notes, fresh=fresh, record=True, read=read)
    result["details"]["asked"], result["details"]["quiet"] = len(asked), quiet
    support = getattr(store, "report_support", None)  # support.py sets it on the app's store; none without an app
    # Always called: it sends the reports a person approved since the last run, and the due ones (none, if nothing is due).
    result["details"]["reports"] = MH.file_reports(
        store, ctx["auth"], ctx["settings"], support, result["details"].get("reports_due", [])
    )
    return result


def file_check_now(store, check_id):
    """One production check read and filed now, outside the Maintenance run, for a check whose cause can stop that run
    itself: a dead scheduler (`worker_died`, filed by backend/lifespan_workers.py when a worker dies). Every other
    reader counts as unread, so nothing else is filed, pended or cleared. It takes no `health.file` limit and asks no
    Decide: a dead worker files even when the day's Health tasks are used up. Returns the step result, or None on a
    rehearsal or demo copy."""
    settings = store.settings
    if settings.rehearsal or settings.demo:
        return None
    check = invariants.BY_ID[check_id]
    ctx = context(None, settings, store)
    notes = {"unread": ["code", "busy", "page", "inv"]}
    with store.transaction() as c:
        _, found = _invariant_findings(c, _now(ctx), _at(ctx), notes, checks=[check])
        return apply(c, ctx, 1, found, notes, limit=False)


def run_once(store, auth, settings):
    """An explicit diagnostic pass: the readers in one read snapshot (no write lock while the page and the checks read),
    then the lifecycle in one short write transaction. The caller (MH.check) files the Tico bug reports."""
    ctx = context(auth, settings, store)
    with store.read_transaction() as r:
        checked, found, notes = gather(r, ctx)
        read = HM.fence(r)
    with store.transaction() as c:
        return apply(c, ctx, checked, found, notes, record=True, read=read)


def context(auth, settings, store=None):
    """The run context: the same shape the Maintenance run gives a step (with `store`, the write transaction and the
    report path go through it); with no store, the caller handles reads and writes."""
    now = H.now()
    return {
        "run_id": "diagnostic",
        "window_start": None,
        "window_end": now,
        "settings": settings,
        "now": now,
        "cap": None,
        "auth": auth,
        "store": store,
    }


# --------------------------------------------------------------------------------------------------------------- readers
def gather(c, ctx):
    """Every reader, in the caller's snapshot. Returns (checks read, findings seen now, notes). A reader that fails is
    noted and skipped: the others still run, and nothing it would have cleared is cleared on its account."""
    settings, now, notes = ctx["settings"], _now(ctx), {}
    checked, found = 0, []
    # Computers whose update has its own finding (update_stuck), read once: every reader leaves them out.
    stuck = runner_versions.stuck(c)
    found += _code_findings(c, settings, notes, stuck)
    checked += 1
    found += _busy_findings(c, now)
    count, items = _invariant_findings(c, now, _at(ctx), notes)
    checked += count
    found += items
    count, items = _page_findings(c, ctx, notes, frozenset(stuck))
    if "offline" in notes:  # what the offline aggregates must not name any more (`apply`)
        notes["offline"]["stuck"] = sorted(stuck)
    checked += count
    found += items
    checked += 1
    return checked, found, notes


def _code_findings(c, settings, notes, stuck=None):
    try:
        return MH.findings(c, settings, stuck)
    except Exception as exc:  # noqa: BLE001 - one reader's failure must not stop the others or clear their findings
        log.warning("Check health: the code checks failed", exc_info=True)
        notes["code"] = f"failed: {type(exc).__name__}"
        _unread(notes, "code")
        return []


def _busy_findings(c, now):
    """Busy processes a computer posted in its hourly list (server route, MH.record_idle), while they are fresh. A busy
    process whose list stopped coming clears on its own once it is older than BUSY_FRESH_HOURS."""
    cutoff = H.shift(now, hours=-BUSY_FRESH_HOURS)
    out = []
    for row in c.execute(
        "SELECT * FROM health_findings WHERE check_id='local_busy' AND present=1 AND last_seen_at>=?", (cutoff,)
    ).fetchall():
        out.append(_row_item(row))
    return out


def _invariant_findings(c, now, at, notes, checks=None):
    """Each production check's readers' hits (`checks`, all of them by default). The check is one finding: its count and
    examples are in its detail."""
    ictx = invariants.Ctx(now=now, at=at)
    out, read = [], 0
    for check in invariants.CHECKS if checks is None else checks:
        read += 1
        try:
            hits = check.read(c, ictx)
        except Exception:  # noqa: BLE001 - a check that cannot be read is not a finding, and not a clear either
            log.warning("Check health: production check %s could not be read", check.id, exc_info=True)
            _unread(notes, f"inv:{check.id}")
            continue
        if hits:
            shown = ", ".join(hits[: invariants.EXAMPLES])
            detail = f"{check.says}\n\n{len(hits)} found. Examples: {shown}."
            out.append(
                MH._finding(
                    f"inv:{check.id}",
                    f"inv:{check.id}",
                    MH.SETUP,
                    f"Production check: {check.label}",
                    detail,
                    f"{check.look} {FIX_PERSON.get(check.id, FIX_RUN)}",
                    severity=MH.WARN,
                )
            )
    return read, out


# The Health page's offline checks (computers, waiting) file as they describe the computers no silent-computer finding
# reports (health.view `filing`): a silent computer's outage is its own finding's (computer_silent). `apply` holds one of
# these findings, not clears it, while the computers its last text named are silent: that is no recovery.
OFFLINE_KEYS = ("page:computers", "page:waiting")
OFFLINE_STATE = "health-offline:state"  # registry_metadata: per offline finding, the computers its last text named


def _page_findings(c, ctx, notes, stuck=frozenset()):
    """The Health page's warn and bad checks, read as the owner (a read). Their id and summary are the finding."""
    auth = ctx.get("auth")
    if auth is None:
        notes["page"] = "no auth in the step context"
        _unread(notes, "page")
        return 0, []
    try:
        who = auth.owner_identity(c)
        config = {"update": hosted_updates.notice(c, ctx["settings"]), "backup": replication.status()}
        github = getattr(
            ctx.get("store"), "github_app", None
        )  # install_github_app sets it: the App's health, no network
        page = health.view(c, who, ctx["settings"], auth, github, config, filing=True, updates_stuck=stuck)
    except Exception as exc:  # noqa: BLE001 - the page's own checks may fail on an install; the other readers still run
        log.warning("Check health: the Health page checks failed", exc_info=True)
        notes["page"] = f"failed: {type(exc).__name__}"
        _unread(notes, "page")
        return 0, []
    out = []
    for check in page.get("checks", []):
        base = str(check.get("id", "")).split(":", 1)[0]
        if check.get("status") not in ("warn", "bad") or base in PAGE_LEFT_OUT:
            continue
        summary = str(check.get("summary", ""))
        if base == "models" and not providers.configured(providers.load(c, ctx["settings"])):
            continue  # no AI provider chosen: setup asks the owner, and Agent Ops itself cannot run until there is one
        if base == "never_stuck":
            # Its `no_one` count (private tasks no one who reads them can move) is the owner's and Admins' on Health
            # only: an Agent Ops task is read more widely, and no bot can move such a task. Only a rule break files, in
            # words without that count.
            breaks = int((check.get("counts") or {}).get("broken") or 0)
            if not breaks:
                continue
            summary = f"{breaks} never-stuck rule {'break' if breaks == 1 else 'breaks'}."
        fixes = "; ".join(str(f.get("label", "")) for f in check.get("fixes", []) if f.get("label"))
        fix = FIX_PAGE + (f" The page offers: {fixes}." if fixes else "")
        out.append(
            MH._finding(
                f"page:{check['id']}",
                f"page:{base}",
                MH.SETUP,
                str(check.get("label") or base),
                summary[:1500],
                fix,
                severity=MH.BAD if check.get("status") == "bad" else MH.WARN,
            )
            # Its way out: a line whose fix changes under the same id (Connect GitHub, then Choose a repository) tells
            # the open Agent Ops task the new fix (_task_for).
            | ({"action": fixes} if fixes else {})
            | _page_wait(c, str(check["id"]), _now(ctx))
        )
    offline = page.get("offline") or {}
    notes["offline"] = {
        "silent": list(offline.get("silent", [])),
        "named": {key: list(offline.get(key.split(":", 1)[1], [])) for key in OFFLINE_KEYS},
    }
    return len(page.get("checks", [])), out


# Page checks a login's usage limit explains while its hold lasts: the Health Monitor rests them until the hold's end
# (health_monitor.resting), then they file as before.
PAGE_WAITS = ("computer_plan_held", "turns", "limited_no_fallback", "default_login_limited")


def _page_wait(c, check_id, now):
    """A page check's expected wait: {until_at, wait} when a usage-limit hold on the login it is about ends ahead."""
    base, _, computer = check_id.partition(":")
    if base not in PAGE_WAITS:
        return {}
    if base == "computer_plan_held":
        until = HM.login_wait(c, now, plans=True)
    elif computer:
        until = HM.login_wait(c, now, runner_id=computer)
    else:
        until = HM.login_wait(c, now, every=True)
    return {"until_at": until, "wait": "login_limit"} if until else {}


def _unread(notes, reader):
    """Marks a reader (or one production check) that failed this run: its findings were not read, so none of them clears."""
    notes.setdefault("unread", []).append(reader)


def _unread_key(key, unread):
    """Whether the reader of a finding failed this run, or the finding's own production check did."""
    if not unread:
        return False
    reader = next(
        (
            name
            for prefix, name in (("page:", "page"), ("inv:", "inv"), ("local_busy:", "busy"))
            if key.startswith(prefix)
        ),
        "code",
    )
    return key in unread or reader in unread


def _row_item(row):
    return {
        "key": row["key"],
        "signature": row["signature"],
        "check_id": row["check_id"],
        "kind": row["kind"],
        "title": row["title"],
        "detail": row["detail"],
        "fix": row["fix"],
        "severity": row["severity"],
    }


# ------------------------------------------------------------------------------------------------------------- lifecycle
def apply(c, ctx, checked, found, notes, fresh=None, record=False, limit=True, read=None):
    """Records what the readers found, files it as the tags and the Health Monitor say, and writes the tasks and
    comments. `fresh`: Decide's answers this run (HM.ask: {signature: {action, mark}}); `record`: a real pass, which
    writes the watermark; `limit`: whether a new task takes the `health.file` limits; `read`: the Health fence as the
    readers read it (HM.fence), None when they read in this transaction. A scan another scan wrote after is refused
    whole (`skipped`), and a signature a person closed or reopened since it read is left for the next scan. Returns
    the step result."""
    if HM.stale(c, read):
        return {
            "status": "skipped",
            "reason": "a newer Health scan was written first",
            "checked": checked,
            "found": len(found),
            "woke": 0,
            "cost_usd": 0.0,
            "details": {"stale": True},
        }
    now, agent_ops = _now(ctx), _agent_ops_active(c)
    details = {
        "notes": notes,
        "botops": agent_ops,
        "filed": [],
        "pending": [],
        "cleared": [],
        "tasks": {},
        "unrouted": [],
        "reports_due": [],
        "resting": [],
        "left_alone": [],
        "deferred": [],
        "acked": [],
        "rejudge": [],
        "fenced": [],
    }
    # A signature whose task a person closed, or anyone reopened, after the readers read is left whole for the next
    # scan: its findings are neither written nor cleared, and its task is not touched.
    fenced = {sig for sig in _registered_signatures(c) if HM.moved_since(_reg_get(c, _reg_key(sig)), read)}
    details["fenced"] = sorted(fenced)
    found = [item for item in found if item["signature"] not in fenced]
    seen = {item["key"]: item for item in found}
    wakes = []  # Agent Ops tasks whose change wakes Agent Ops this run: new, back, cleared

    # 1. A finding no reader saw now is gone. A filed one clears (its signature may get a comment below); a pending one just drops.
    # An offline aggregate (OFFLINE_KEYS) is held instead while the computers it last named are silent: computer_silent files
    # that outage, so the aggregate is not cleared for it. Without the page's read this run, the offline state is left as it is.
    gone_sigs = set()
    unread = set(notes.get("unread", []))
    offline = notes.get("offline")
    silent = set(offline["silent"]) if offline is not None else set()
    named = _reg_get(c, OFFLINE_STATE) if offline is not None else {}
    stuck = set(offline.get("stuck", [])) if offline is not None else set()  # its own finding's: no aggregate names it
    held, held_sigs, kept_offline = {}, set(), {}
    for row in c.execute("SELECT key,signature,pending FROM health_findings WHERE present=1").fetchall():
        if row["key"] in seen or _unread_key(row["key"], unread):
            continue
        if row["signature"] in fenced:
            if row["key"] in OFFLINE_KEYS and row["key"] in named:
                kept_offline[row["key"]] = named[row["key"]]
            continue
        members = set(named.get(row["key"], []))
        # Held while a computer it named is silent for its own outage, and none of the computers it named is stuck
        # updating (a stuck update has its own finding, so an aggregate naming it must clear).
        if row["key"] in OFFLINE_KEYS and members & silent and not members & stuck:
            held[row["key"]] = named[row["key"]]
            held_sigs.add(row["signature"])
            continue
        c.execute("UPDATE health_findings SET present=0, pending=0 WHERE key=?", (row["key"],))
        if not row["pending"]:
            gone_sigs.add(row["signature"])
            details["cleared"].append(row["key"])
    details["held"] = sorted(held)

    # 2. What the readers found now: urgent files now, noisy on its second run.
    filed_sigs = set()
    for key, item in seen.items():
        row = c.execute("SELECT * FROM health_findings WHERE key=?", (key,)).fetchone()
        was_present = bool(row and row["present"])
        # Urgent, bad and production checks file now. Any other files on its second run (its row was pending), and a
        # repeat of a filed one counts.
        filed = was_present or HM.immediate(item)
        pending = 0 if filed else 1
        first_seen = row["first_seen_at"] if was_present else now
        # A busy process keeps the sample time its computer posted (MH.record_idle): a run does not refresh it, so the process
        # clears when that time is too old (_busy_findings), not when a run happens to see it.
        sampled = row["last_seen_at"] if row and item["check_id"] == "local_busy" else now
        occurrences = (row["occurrences"] if row else 0) + 1
        c.execute(
            "INSERT INTO health_findings(key,signature,check_id,kind,title,detail,fix,first_seen_at,last_seen_at,"
            "present,occurrences,severity,pending) VALUES(?,?,?,?,?,?,?,?,?,1,?,?,?) ON CONFLICT(key) DO UPDATE SET "
            "signature=excluded.signature,check_id=excluded.check_id,kind=excluded.kind,title=excluded.title,"
            "detail=excluded.detail,fix=excluded.fix,first_seen_at=excluded.first_seen_at,"
            "last_seen_at=excluded.last_seen_at,present=1,occurrences=excluded.occurrences,"
            "severity=excluded.severity,pending=excluded.pending",
            (
                key,
                item["signature"],
                item["check_id"],
                item["kind"],
                item["title"],
                item["detail"],
                item["fix"],
                first_seen,
                sampled,
                occurrences,
                item["severity"],
                pending,
            ),
        )
        if filed:
            details["filed"].append(key)
            filed_sigs.add(item["signature"])
        else:
            details["pending"].append(key)

    if offline is not None:  # what each offline finding names now, for the next run's hold (kept for held or fenced)
        state = {**kept_offline, **held}
        state.update({key: offline["named"][key] for key in OFFLINE_KEYS if key in seen})
        _reg_set(c, OFFLINE_STATE, state)

    # 3. Setup findings: one Agent Ops task per signature. Tico bugs are reported (returned for the caller to file). A task
    # registered for a signature with nothing filed left (a task seeded by the Health Monitor's retirement, or one whose
    # rows were lost) clears too, so Agent Ops is never left a task that nothing will ever close. Skipped on a run where a
    # reader failed: its rows are unread, not gone.
    registered = set() if unread else _registered_signatures(c)
    current = HM.signals(c, found, now)
    # Decide's answers count only for the mark each judged: one whose signal moved since is asked again next run.
    valid, moved = HM.judged(fresh or {}, current)
    # Every pass keeps this run's verdicts and, when every reader read, drops those of signals gone: a diagnostic pass
    # (no Decide) that sees a warning clear leaves no old leave_alone behind for its next showing.
    HM.keep_verdicts(c, valid, current, now, complete=not unread, keep=held_sigs | fenced)
    gate = {"current": current, "fresh": valid, "moved": moved, "limit": limit, "waiting": set(HM.deferred(c))}
    for sig in sorted(filed_sigs | gone_sigs | (registered - fenced)):
        rows = _filed_rows(c, sig)
        if not rows:
            # Nothing filed is left: it cleared, unless a place still has it (pending, or unread this run) or an offline
            # finding of it is held.
            if sig not in held_sigs and not _present(c, sig):
                _cleared_comment(c, sig, now, wakes)
            continue
        if sig not in filed_sigs:  # another place still has it; nothing new was filed here
            continue
        if rows[0]["kind"] == MH.BUG:
            if _report_due(c, sig, now):
                details["reports_due"].append(sig)
            continue
        if not agent_ops:
            details["unrouted"].append({"signature": sig, "titles": [r["title"] for r in rows]})
            continue
        _task_for(c, sig, rows, now, details, wakes, seen, gate)

    details["open"] = c.execute("SELECT count(*) FROM health_findings WHERE present=1 AND pending=0").fetchone()[0]
    deferred = details["deferred"]
    resting = {sig for sig, signal in current.items() if signal["resting"]}
    woke = _wake(c, wakes, details, HM.overflow_notice(len(deferred)), any(d["new"] for d in deferred), resting)
    details.update(HM.finish(c, found, now, record=record, complete=not unread, keep=held_sigs | fenced))
    return {
        "status": "ran",
        "reason": "",
        "checked": checked,
        "found": len(seen),
        "woke": woke,
        "cost_usd": 0.0,
        "details": details,
    }


def _action(seen, rows):
    """The way-out key a finding read now carries (maintenance_health update_stuck `action`), or None."""
    return (seen.get(rows[0]["key"]) or {}).get("action")


def _task_for(c, sig, rows, now, details, wakes, seen, gate):
    """Opens or updates the Agent Ops task of a setup signature with its filed rows. A task that is new, comes back, gets
    worse or clears is added to `wakes` (one Agent Ops wake per run, `_wake`). A comment moves its marker only when it is
    written: a comment that fails is tried again on the next run. A new task needs the Health Monitor's yes (`_may_open`)."""
    reg = _reg_get(c, _reg_key(sig))
    task = _open(c, reg.get("task"))
    signal = gate["current"].get(sig) or {}
    total = sum(r["occurrences"] for r in rows)
    places = len(rows)
    # What the task shows: the fingerprint of its filed places. It moves to the registry only with a body or a comment
    # that shows those places, so a person's close acknowledges only what the task showed them (HM.on_task_closed).
    gen, showing = int(reg.get("gen") or 0), HM.fingerprint([dict(r) for r in rows])
    if task is None and (adopted := _adopt(c, sig)):
        # One open Agent Ops task a signature: one the registry lost (or never had) is taken back, not filed again.
        task = adopted
        reg = {"task": adopted["id"], "keys": places, "count": total, "cleared": False, "gen": gen, "fp": showing}
    if task is None:
        action_id = _may_open(c, sig, signal, now, details, gate)
        if action_id is False:
            return
        body = _task_body(sig, rows, total, now)
        # The task's title is the signal's fixed words; where it is (a bot, a computer, a task) is in the body.
        made = _task_create(c, signal.get("title") or HM._title(dict(rows[0])), body)
        if made is None:
            if action_id:
                HM.give_back(c, action_id)
            details["unrouted"].append({"signature": sig, "titles": [r["title"] for r in rows], "refused": True})
            return
        reg = {"task": made["id"], "keys": places, "count": total, "cleared": False, "severity": _severity(rows)}
        reg.update(gen=gen, fp=showing)
        if action := _action(seen, rows):
            reg["action"] = action
        _reg_set(c, _reg_key(sig), reg)
        details["tasks"][sig] = made["id"]
        wakes.append(made["id"])
        return
    resting = bool(signal.get("resting"))
    where = _places(rows)
    shown = False  # a comment this run showed the task's current places
    # A finding whose way out changed (a stuck update's turns stopped moving, say): the same task hears the new fix,
    # then the marker moves, and Agent Ops wakes. A finding that comes back says its current fix too.
    action, row = _action(seen, rows), rows[0]
    if action and not reg.get("cleared") and reg.get("action", action) != action:
        if _comment(
            c, task["id"], f"Now: {row['title']}\n{row['detail']}\n\nFix:\n{row['fix']}\n\n{where}", wake=False
        ):
            reg["action"] = action
            shown = True
            wakes.append(task["id"])
    elif action and not reg.get("cleared"):
        reg["action"] = action
    severity = _severity(rows)
    if reg.get("cleared"):
        # A problem back while it rests (a pause, a wait with an end) wakes nobody: the task hears it once it needs a hand.
        if not resting and _comment(
            c,
            task["id"],
            f"Back: {rows[0]['title']} (seen {total} times, last at {now[:16]} UTC). "
            f"The task was marked cleared; this is the same problem again.\n\nFix:\n{rows[0]['fix']}\n\n{where}",
            wake=False,
        ):
            reg["cleared"] = False
            shown = True
            reg["severity"] = severity
            if action:
                reg["action"] = action
            wakes.append(task["id"])
    elif severity == MH.BAD and reg.get("severity") == MH.WARN and not resting:
        if _comment(
            c, task["id"], f"Worse: {row['title']} is bad now (last seen {now[:16]} UTC).\n\n{where}", wake=False
        ):
            reg["severity"] = severity
            shown = True
            wakes.append(task["id"])
    elif not shown and (places > int(reg.get("keys") or 1) or (reg.get("fp") and reg["fp"] != showing)):
        # More places, or the places, severity or fix the task shows changed (one place swapped for another): said on
        # the task, quietly, before a person's close can acknowledge it.
        said = "Also on" if places > int(reg.get("keys") or 1) else "Now on"
        noun = "place" if places == 1 else "places"
        if _comment(
            c,
            task["id"],
            f"{said} {places} {noun} now (last seen {now[:16]} UTC): {rows[0]['title']}.\n\n{where}\n\nFix:\n"
            f"{rows[0]['fix']}",
            wake=False,
        ):
            shown = True
    reg.setdefault("severity", severity)
    reg["count"] = total
    reg["gen"] = gen
    if shown:
        reg.update(fp=showing, keys=places)
    _reg_set(c, _reg_key(sig), reg)
    details["tasks"][sig] = task["id"]


def _places(rows):
    """The places a signature's task shows now: every filed finding's own title, so a close never acknowledges an
    unnamed place."""
    return "Places now: " + "; ".join(str(r["title"]) for r in rows) + "."


def _severity(rows):
    return MH.BAD if any(r["severity"] == MH.BAD for r in rows) else MH.WARN


def _may_open(c, sig, signal, now, details, gate):
    """Whether a new Agent Ops task may open for `sig` now: not while it rests, not while a person's close acknowledged
    this very signal (its deferral goes too), not when Decide's answer judged an older mark (asked again next run) or
    left a plain warning alone, and only within the `health.file` limits (unless `gate["limit"]` is off). Returns the
    limit's action id (None when no limit was taken) or False when it may not; a deferred signature is listed in
    `details.deferred`."""
    if signal.get("resting"):
        details["resting"].append(sig)
        return False
    if signal.get("acked"):
        details["acked"].append(sig)
        HM.undefer(c, sig)
        return False
    if sig in gate.get("moved", ()) and not HM.floor(signal):
        details["rejudge"].append(sig)
        return False
    if signal and HM.left_alone(c, signal, gate["fresh"], now):
        details["left_alone"].append(sig)
        return False
    if not gate["limit"]:
        return None
    action_id, limited = HM.take(c, sig, now)
    if limited is not None:
        details["deferred"].append({"signature": sig, "retry_after": limited.until, "new": sig not in gate["waiting"]})
        return False
    return action_id


def _adopt(c, sig):
    """An open Agent Ops task this step filed for `sig` that the registry does not name, or None. The task body names
    the signature; Tico's words to a bot are its instructions, a message on the task (task_wakes.instructions)."""
    said = f"Signature: {sig}\n"
    row = c.execute(
        "SELECT t.id FROM tasks t WHERE t.owner_id=? AND t.status='open' AND t.title LIKE 'Health:%' AND "
        "(instr(coalesce(t.body,''), ?)>0 OR EXISTS (SELECT 1 FROM messages m WHERE json_extract(m.refs,'$.task')=+t.id "
        "AND m.sender_id=? AND m.deleted_at IS NULL AND instr(m.body, ?)>0)) ORDER BY t.created_at, t.id LIMIT 1",
        ("bot:" + AGENT_OPS, said, H.TICO_ACTOR, said),
    ).fetchone()
    return _open(c, row["id"]) if row else None


def _cleared_comment(c, sig, now, wakes):
    """A setup signature with no filed finding left: its open task closes as Tico with a cleared note, and nobody is woken.
    A task a person wrote on is theirs to settle: it gets a cleared comment instead, stays open, and Agent Ops is woken
    for it. A task that is gone for Agent Ops (closed, or given to a person) is only marked cleared. The marker moves only
    with the close or the comment."""
    reg = _reg_get(c, _reg_key(sig))
    if not reg or reg.get("cleared"):
        return
    task = _open(c, reg.get("task"))
    # A confirmed clear ends the incident: a new generation, and a person's acknowledgment ends with it (HM.cleared).
    if task is None:
        HM.cleared(reg)
        _reg_set(c, _reg_key(sig), reg)
        return
    said = f"Cleared at {now[:16]} UTC: the check passes now. {str(task['title']).removeprefix('Health: ')}"
    if not _person_wrote(c, task["id"]):
        if _close(c, task["id"], said):
            HM.cleared(reg)
            _reg_set(c, _reg_key(sig), reg)
        return
    if not _comment(c, task["id"], said + " A person wrote here, so it stays open: close it with them.", wake=False):
        return
    wakes.append(task["id"])
    HM.cleared(reg)
    _reg_set(c, _reg_key(sig), reg)


def _report_due(c, sig, now):
    """A Tico bug the team should hear of: never reported, or seen more since its last report (a ticket or a comment), at most
    once a day from that report."""
    filed = c.execute("SELECT * FROM health_reports WHERE signature=?", (sig,)).fetchone()
    if filed is None:
        return True
    row = c.execute(
        "SELECT max(occurrences) n FROM health_findings WHERE signature=? AND present=1 AND pending=0", (sig,)
    ).fetchone()
    return bool(
        row
        and row["n"]
        and row["n"] > filed["reported_occurrences"]
        and _elapsed(filed["reported_at"] or filed["created_at"], now, REREPORT_HOURS)
    )


def _present(c, sig):
    return (
        c.execute("SELECT 1 FROM health_findings WHERE signature=? AND present=1 LIMIT 1", (sig,)).fetchone()
        is not None
    )


def _filed_rows(c, sig):
    return c.execute(
        "SELECT * FROM health_findings WHERE signature=? AND present=1 AND pending=0 ORDER BY key", (sig,)
    ).fetchall()


def _task_body(sig, rows, total, now):
    lines = [f"{r['title']}\n{r['detail']}\n\nFix:\n{r['fix']}" for r in rows]
    return (
        f"{rows[0]['title']}\n\nSignature: {sig}\nSeen: {total} time(s) on {len(rows)} place(s), first at "
        f"{min(r['first_seen_at'] for r in rows)[:16]} UTC (opened {now[:16]} UTC).\n\n"
        + "\n\n".join(lines)
        + "\n\nGreen: the check no longer finds this, and Health shows it passing. This task stays open while the check "
        "finds it and closes itself when the check passes, unless a person wrote here: then it gets a cleared comment and "
        "stays open for them."
    )


def _task_create(c, title, body):
    """The Agent Ops task for a setup signature. Filing it wakes Agent Ops once, as any task for a bot does."""
    try:
        c.execute("SAVEPOINT check_health_task")
        with SRC.writing_as("check-health"):  # the task shows it came from the Health check (sources.filers)
            # Each signature is its own task: two signals may share a title (a check's fixed meaning), so no title dedupe.
            made = H.task_create(
                c,
                H.TICO_ACTOR,
                f"Health: {title}"[:200],
                body,
                H.bot_actor(AGENT_OPS),
                deduplicate=False,
                lint=False,
            )
        c.execute("RELEASE check_health_task")
        return made
    except Exception:  # noqa: BLE001 - a refusal to file one task must not undo the check's record
        c.execute("ROLLBACK TO check_health_task")
        c.execute("RELEASE check_health_task")
        log.warning("Check health: could not file the Agent Ops task for %s", title, exc_info=True)
        return None


def _person_wrote(c, task_id):
    """Whether a person has written on the task: then it is theirs to close, not the check's."""
    return (
        c.execute(
            "SELECT 1 FROM messages WHERE json_extract(refs,'$.task')=? AND sender_id LIKE 'human:%' "
            "AND deleted_at IS NULL LIMIT 1",
            (task_id,),
        ).fetchone()
        is not None
    )


def _close(c, task_id, note):
    """Close a cleared task as Tico, its note said on the task first (a close's reason is not a message); its open
    questions clear with it. True when closed; otherwise neither is written, the marker stays as it was and the next
    run tries again."""
    try:
        c.execute("SAVEPOINT check_health_close")
        H.task_comment(c, H.TICO_ACTOR, task_id, note, wake=False)
        H.task_close(c, H.TICO_ACTOR, task_id, note)
        c.execute("RELEASE check_health_close")
        return True
    except Exception:  # noqa: BLE001 - a task that cannot be closed now waits for the next run
        c.execute("ROLLBACK TO check_health_close")
        c.execute("RELEASE check_health_close")
        log.warning("Check health: could not close task %s", task_id, exc_info=True)
        return False


def _comment(c, task_id, text, wake):
    """A comment as Tico. True when written (and, for a wake, queued for Agent Ops); otherwise the caller keeps its
    marker as it was and the next run tries again."""
    try:
        c.execute("SAVEPOINT check_health_comment")
        # A problem Health found is a blocker the bot is there to clear: it wakes (rules.WAKE_EVENTS), never a note.
        refs = RT.stamp({"wake": "blocker", "no_mentions": True}, "other", "check_health") if wake else None
        message = H.task_comment(c, H.TICO_ACTOR, task_id, text, wake=wake, extra_refs=refs)
        queued = (
            not wake
            or c.execute("SELECT 1 FROM jobs WHERE message_id=? AND bot_id=?", (message["id"], AGENT_OPS)).fetchone()
            is not None
        )
        c.execute("RELEASE check_health_comment")
        return queued
    except Exception:  # noqa: BLE001 - a comment that cannot be written waits for the next run
        c.execute("ROLLBACK TO check_health_comment")
        c.execute("RELEASE check_health_comment")
        log.warning("Check health: could not comment on task %s", task_id, exc_info=True)
        return False


def _wake(c, wakes, details, notice="", overflowed=False, resting=frozenset()):
    """Agent Ops is woken once per run, however many of its tasks changed: one comment, on one of those tasks, that lists them.
    The tasks the gate refused (or whose comment failed) wait in the marker for the next run. `notice` (how many
    signatures the `health.file` limits deferred) ends the wake; when nothing else changed but a signature was newly
    deferred (`overflowed`), the wake goes on the newest open Health task for the notice alone. Returns 1 when the wake
    went out, else 0. `resting`: the signatures that rest this run; their tasks' wakes wait in the marker."""
    waiting = _wake_waiting(c)
    ids, rests = [], []
    for task_id in waiting + wakes:
        if task_id in ids or task_id in rests or not _open(c, task_id):
            continue
        # A task whose signal rests now (a pause or an expected wait) waits in the marker until it is actionable.
        (rests if _rests(c, task_id, resting) else ids).append(task_id)
    if not ids and notice and overflowed and (newest := _newest_open(c)):
        ids.append(newest)
    if ids and notice:
        details["overflow"] = notice
    if not ids:
        if rests:
            _reg_set(c, WAKE_KEY, rests)
            details["wake_waiting"] = rests
        elif waiting:
            c.execute("DELETE FROM registry_metadata WHERE key=?", (WAKE_KEY,))
        return 0
    allowed = _wake_allowed(c, ids)
    held = [task_id for task_id in ids if task_id not in allowed] + rests
    if allowed and _comment(c, allowed[0], _wake_text(c, allowed), wake=True):
        maintenance_limits.record(c, AGENT_OPS, allowed)
        if held:
            _reg_set(c, WAKE_KEY, held)
            details["wake_waiting"] = held
        elif waiting:
            c.execute("DELETE FROM registry_metadata WHERE key=?", (WAKE_KEY,))
        details["woke_tasks"] = allowed
        return 1
    _reg_set(c, WAKE_KEY, ids + rests)
    details["wake_waiting"] = ids + rests
    return 0


def _rests(c, task_id, resting):
    """Whether a signal the Health task is registered for rests this run."""
    return any(_reg_get(c, _reg_key(sig)).get("task") == task_id for sig in resting)


def _wake_allowed(c, ids):
    """The tasks this run may wake Agent Ops for: the bot and fleet caps gate the whole wake, each task's daily cap only
    itself, so one capped task waits alone and never holds the rest of the group."""
    return [task_id for task_id in ids if maintenance_limits.allow(c, AGENT_OPS, task_id)]


def _wake_waiting(c):
    """The task ids whose wake waits. A marker that is not a list of ids (an older or damaged one) waits for nothing."""
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (WAKE_KEY,)).fetchone()
    try:
        found = json.loads(row["value"]) if row else []
    except ValueError:
        return []
    return [str(t) for t in found if isinstance(t, str) and t] if isinstance(found, list) else []


def _newest_open(c):
    """The newest open Agent Ops task this step registered, or None."""
    newest = None
    for sig in _registered_signatures(c):
        task = _open(c, _reg_get(c, _reg_key(sig)).get("task"))
        if task and (newest is None or (task["created_at"], task["id"]) > (newest["created_at"], newest["id"])):
            newest = task
    return newest["id"] if newest else None


def _wake_text(c, ids):
    # This list may land in a shared task's conversation: private tasks contribute neither their title nor their id.
    parts = [
        "a private health task" if H.task_private(c, task) else f"{task['title']} (task {task['id']})"
        for task in (H.task(c, task_id) for task_id in ids[:WAKE_LIST])
    ]
    more = f" and {len(ids) - WAKE_LIST} more" if len(ids) > WAKE_LIST else ""
    notice = HM.overflow_notice(len(HM.deferred(c)))
    return (
        "Health wake: these Agent Ops tasks changed since Agent Ops last looked: "
        + "; ".join(parts)
        + more
        + ". Each task says what changed; close the ones marked cleared."
        + (f" {notice}" if notice else "")
    )


# ------------------------------------------------------------------------------------------------------------- helpers
def _open(c, task_id):
    """The task, when Agent Ops still owns it and it is open (not done, closed or declined), else None. A task given to a person
    since is not Agent Ops's to comment on: nothing is written to it, and a new Agent Ops task opens when the problem shows."""
    row = H.task(c, task_id) if task_id else None
    if row is None or row["owner_id"] != "bot:" + AGENT_OPS:
        return None
    return row if row["status"] == "open" else None


def _agent_ops_active(c):
    return (H.bot(c, AGENT_OPS) or {}).get("state") == "active"


def _reg_key(sig):
    return REGISTRY_PREFIX + sig


def _registered_signatures(c):
    """Every signature with an Agent Ops task registered (open or not): the step's registry, one row per signature."""
    return {
        row["key"][len(REGISTRY_PREFIX) :]
        for row in c.execute("SELECT key FROM registry_metadata WHERE key LIKE ?", (REGISTRY_PREFIX + "%",)).fetchall()
    }


def _reg_get(c, key):
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()
    try:
        found = json.loads(row["value"]) if row else {}
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _reg_set(c, key, value):
    c.execute(
        "INSERT INTO registry_metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)),
    )


def _elapsed(since, now, hours):
    """True when `now` is at least `hours` after `since` (an ISO UTC stamp), or `since` is missing."""
    if not since:
        return True
    return H.shift(since, hours=hours) <= now


def _now(ctx):
    now = ctx.get("now")
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    return now or H.now()


def _at(ctx):
    now = ctx.get("now")
    return now.astimezone(timezone.utc) if isinstance(now, datetime) else datetime.now(timezone.utc)
