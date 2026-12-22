# pyright: strict
"""Short-lived, bounded in-memory broker for personal subscription pool Inbox rewrite jobs.

Each store owns an isolated in-memory queue (never persisted to SQLite, never storing prompts or credentials).
Workers in `backend/inbox_rewrite.py` enqueue eligible jobs non-blockingly and wake eligible runners through
`claude_login._tell`. Runners discover work via the optional `inbox_rewrites` boolean on
`POST /api/v2/runner-claude-logins` (zero DB lookups on idle polls), claim one job at a time via
`POST /api/v2/runner-inbox-rewrites/claim`, and deliver the model's raw JSON text via
`POST /api/v2/runner-inbox-rewrites/complete`.

Security and consistency invariants:
- No lock is ever held across database, vault, cache, or rate-limit calls.
- Live viewer identity, current config (plan and model), item permissions, source digest/version, secret scan, and
  runner eligibility are rechecked immediately before claim; on completion, live identity, config, plan, item
  permissions, source digest, and runner ownership/revocation/plan-exit pin are rechecked without rejecting already-
  claimed jobs for transient preference, live-turn capacity, or offline heartbeat changes.
- Claiming is atomic (`pending` -> `claiming` -> `claimed`) so a job is never claimed twice, and completion is strictly
  bound to `(job.id, claiming_runner_id)`.
- Subscription credentials are never stored in the queue, DB, or logs; they are leased strictly at claim time via
  `inbox_plans.turn_subscription`.
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import threading
import time
import weakref
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal

from . import agent_subscriptions, inbox_plans, inbox_rewrite, judge, limits

LOG = logging.getLogger("tico.inbox_rewrite_jobs")

MAX_PENDING_PER_PERSON = inbox_rewrite.MAX_ITEMS_PER_READ
MAX_JOBS_PER_STORE = 128
PENDING_TTL_SECONDS = 90.0
CLAIMED_TTL_SECONDS = 60.0
MAX_RESULT_BYTES = 4096
STATUS_WINDOW_SECONDS = 600.0
MAX_STATUS_SCOPES = 256
MAX_STATUS_EVENTS_PER_SCOPE = 128

JobState = Literal["pending", "claiming", "claimed"]
StatusScope = tuple[str, str, str, str]

_CLOCK: Callable[[], float] = time.monotonic


def _now() -> float:
    return _CLOCK()


def _status_scope_of(key: inbox_rewrite.RewriteKey) -> StatusScope:
    return (key[0], key[1], key[6], key[7])


@dataclass
class PendingJob:
    id: str
    person: str
    auth: Any
    who: Any
    cfg: dict[str, Any]
    cand: inbox_rewrite.Candidate
    key: inbox_rewrite.RewriteKey
    runner_ids: frozenset[str]
    taken: str | None
    created_at: float
    notified_runners: frozenset[str] = frozenset()
    claimed_by: str | None = None
    claimed_at: float | None = None
    state: JobState = "pending"
    binding: inbox_plans.PlanExitBinding | None = None


@dataclass(frozen=True)
class _ExpiredCleanup:
    key: inbox_rewrite.RewriteKey
    taken: str | None
    claimed_job_id: str | None = None
    claimed_by: str | None = None


class RewriteJobQueue:
    """Bounded per-store queue of short-lived subscription rewrite jobs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: OrderedDict[str, PendingJob] = OrderedDict()
        self._status: OrderedDict[StatusScope, deque[tuple[float, inbox_rewrite.RewriteOutcome]]] = OrderedDict()

    def record_outcome(self, scope: StatusScope, outcome: inbox_rewrite.RewriteOutcome) -> None:
        now = _now()
        cutoff = now - STATUS_WINDOW_SECONDS
        with self._lock:
            events = self._status.get(scope)
            if events is None:
                events = deque(maxlen=MAX_STATUS_EVENTS_PER_SCOPE)
                self._status[scope] = events
            else:
                self._status.move_to_end(scope)
            while events and events[0][0] <= cutoff:
                events.popleft()
            events.append((now, outcome))
            while len(self._status) > MAX_STATUS_SCOPES:
                self._status.popitem(last=False)

    def recent_status(self, scope: StatusScope) -> dict[str, Any] | None:
        now = _now()
        cutoff = now - STATUS_WINDOW_SECONDS
        with self._lock:
            events = self._status.get(scope)
            if not events:
                return None
            while events and events[0][0] <= cutoff:
                events.popleft()
            if not events:
                self._status.pop(scope, None)
                return None
            counts: dict[inbox_rewrite.RewriteOutcome, int] = {
                "kept": 0,
                "abstain": 0,
                "rejected": 0,
                "no_result": 0,
            }
            for _, outcome in events:
                counts[outcome] += 1
            last = events[-1][1]
        return {
            "window_seconds": int(STATUS_WINDOW_SECONDS),
            "last": last,
            "kept": counts["kept"],
            "abstain": counts["abstain"],
            "rejected": counts["rejected"],
            "no_result": counts["no_result"],
        }

    def _rearm_locked(self, runner_ids: Iterable[str]) -> None:
        rids = frozenset(runner_ids)
        if not rids:
            return
        for job in self._jobs.values():
            if job.notified_runners and (job.notified_runners & rids):
                job.notified_runners = job.notified_runners - rids

    def _collect_expired_locked(self, now: float) -> list[_ExpiredCleanup]:
        expired: list[_ExpiredCleanup] = []
        for jid, job in list(self._jobs.items()):
            if job.state == "pending":
                if now - job.created_at >= PENDING_TTL_SECONDS:
                    self._jobs.pop(jid, None)
                    expired.append(_ExpiredCleanup(job.key, job.taken))
            elif job.claimed_at is not None and now - job.claimed_at >= CLAIMED_TTL_SECONDS:
                self._jobs.pop(jid, None)
                expired.append(
                    _ExpiredCleanup(
                        job.key,
                        job.taken,
                        job.id if job.state == "claimed" else None,
                        job.claimed_by,
                    )
                )
        return expired

    def try_add(
        self,
        *,
        person: str,
        auth: Any,
        who: Any,
        cfg: dict[str, Any],
        cand: inbox_rewrite.Candidate,
        key: inbox_rewrite.RewriteKey,
        runner_ids: Iterable[str],
        taken: str | None,
    ) -> tuple[PendingJob | None, list[_ExpiredCleanup]]:
        rids = frozenset(str(r) for r in runner_ids if r)
        now = _now()
        with self._lock:
            expired = self._collect_expired_locked(now)
            if not rids or len(self._jobs) >= MAX_JOBS_PER_STORE:
                return None, expired
            person_count = 0
            for existing in self._jobs.values():
                if existing.key == key:
                    return None, expired
                if existing.person == person:
                    person_count += 1
            if person_count >= MAX_PENDING_PER_PERSON:
                return None, expired
            job = PendingJob(
                id=secrets.token_urlsafe(24),
                person=person,
                auth=auth,
                who=who,
                cfg=dict(cfg),
                cand=cand,
                key=key,
                runner_ids=rids,
                taken=taken,
                created_at=now,
            )
            self._jobs[job.id] = job
            return job, expired

    def has_pending_for(self, runner_id: str) -> tuple[bool, list[_ExpiredCleanup]]:
        now = _now()
        with self._lock:
            expired = self._collect_expired_locked(now)
            self._rearm_locked((runner_id,))
            found = any(job.state == "pending" and runner_id in job.runner_ids for job in self._jobs.values())
            return found, expired

    def pending_for(
        self, person: str, besides: Iterable[inbox_rewrite.RewriteKey] = ()
    ) -> tuple[int, list[_ExpiredCleanup]]:
        skip = frozenset(besides)
        now = _now()
        with self._lock:
            expired = self._collect_expired_locked(now)
            count = sum(1 for job in self._jobs.values() if job.person == person and job.key not in skip)
            return count, expired

    def reserve_for_claim(self, runner_id: str) -> tuple[PendingJob | None, list[_ExpiredCleanup]]:
        now = _now()
        with self._lock:
            expired = self._collect_expired_locked(now)
            self._rearm_locked((runner_id,))
            for job in self._jobs.values():
                if job.state == "pending" and runner_id in job.runner_ids:
                    job.state = "claiming"
                    job.claimed_by = runner_id
                    job.claimed_at = now
                    job.notified_runners = frozenset()
                    return job, expired
            return None, expired

    def promote_claimed(
        self, job_id: str, runner_id: str, *, binding: inbox_plans.PlanExitBinding | None = None
    ) -> bool:
        now = _now()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state != "claiming" or job.claimed_by != runner_id:
                return False
            job.state = "claimed"
            job.claimed_at = now
            job.taken = None
            job.binding = binding
            return True

    def release_claiming(self, job_id: str, runner_id: str, next_runners: frozenset[str]) -> bool:
        """Return a `claiming` job to `pending` for replacement runners and re-arm wakes for them."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state != "claiming" or job.claimed_by != runner_id:
                return False
            job.state = "pending"
            job.claimed_by = None
            job.claimed_at = None
            job.runner_ids = next_runners
            job.notified_runners = frozenset()
            self._rearm_locked(next_runners)
            return True

    def runners_to_wake(self, job_id: str, runner_ids: frozenset[str]) -> frozenset[str]:
        """Return `runner_ids` not already covered by another successfully notified still-pending job."""
        now = _now()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state != "pending" or job.runner_ids != runner_ids:
                return frozenset()
            already_notified: set[str] = set()
            for other in self._jobs.values():
                if (
                    other.id != job_id
                    and other.state == "pending"
                    and now - other.created_at < PENDING_TTL_SECONDS
                    and other.notified_runners
                ):
                    already_notified.update(other.notified_runners)
            return runner_ids - already_notified

    def mark_notified(self, job_id: str, runner_ids: frozenset[str], woken: frozenset[str]) -> None:
        """Mark `woken` on `job_id` after `_tell` succeeds only if the same pending job and `runner_ids` match."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state != "pending" or job.runner_ids != runner_ids:
                return
            job.notified_runners = job.notified_runners | (woken & job.runner_ids)

    def drop_job(self, job_id: str, *, runner_id: str | None = None) -> PendingJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if runner_id is not None and job.claimed_by != runner_id:
                return None
            return self._jobs.pop(job_id, None)

    def drop_pending(self, job_id: str) -> PendingJob | None:
        """Drop `job_id` only while still `pending` so a wake error never removes an already-claimed job."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state != "pending":
                return None
            return self._jobs.pop(job_id, None)

    def pop_claimed(self, job_id: str, runner_id: str) -> tuple[PendingJob | None, list[_ExpiredCleanup]]:
        """Atomically pop a claimed job strictly bound to `runner_id`. Wrong runners never remove or alter it."""
        now = _now()
        with self._lock:
            expired = self._collect_expired_locked(now)
            job = self._jobs.get(job_id)
            if job is None or job.state != "claimed" or job.claimed_by != runner_id:
                return None, expired
            return self._jobs.pop(job_id, None), expired

    def drop_person(self, person: str) -> list[_ExpiredCleanup]:
        now = _now()
        with self._lock:
            expired = self._collect_expired_locked(now)
            for jid, job in list(self._jobs.items()):
                if job.person == person:
                    self._jobs.pop(jid, None)
                    expired.append(_ExpiredCleanup(job.key, job.taken))
            for scope in [s for s in self._status if s[1] == person]:
                self._status.pop(scope, None)
            return expired

    def prune(self) -> list[_ExpiredCleanup]:
        now = _now()
        with self._lock:
            return self._collect_expired_locked(now)

    def clear(self) -> list[_ExpiredCleanup]:
        with self._lock:
            items = [_ExpiredCleanup(job.key, job.taken) for job in self._jobs.values()]
            self._jobs.clear()
            self._status.clear()
            return items


_QUEUES_LOCK = threading.Lock()
_QUEUES: weakref.WeakKeyDictionary[Any, RewriteJobQueue] = weakref.WeakKeyDictionary()


def _queue_for(store: Any, *, create: bool = False) -> RewriteJobQueue | None:
    with _QUEUES_LOCK:
        q = _QUEUES.get(store)
        if q is None and create:
            q = RewriteJobQueue()
            _QUEUES[store] = q
        return q


def _release_taken(store: Any, taken: str, *, c: Any = None) -> None:
    try:
        if c is not None:
            limits.release_action(c, taken)
        else:
            judge.release_call(store, taken)
    except Exception as exc:  # noqa: BLE001 - best-effort release; failed rate slots expire naturally
        LOG.warning("Failed to release inbox rewrite rate-limit slot: %s", type(exc).__name__)


def _cleanup(store: Any, items: list[_ExpiredCleanup], *, c: Any = None) -> None:
    token = getattr(store, "token", None)
    for item in items:
        inbox_rewrite.CACHE.cancel(item.key)
        if item.claimed_job_id is not None:
            agent_subscriptions.release_live_turn(token, item.claimed_job_id, runner_id=item.claimed_by)
    for item in items:
        if item.taken:
            _release_taken(store, item.taken, c=c)


def _prepare_vault(store: Any, vault: Any) -> None:
    if vault is None or not getattr(vault, "configured", False):
        return
    cipher = getattr(vault, "cipher", None)
    if cipher is not None and getattr(cipher, "cached", True) is None:
        cipher.prepare(store)


def _wake_job_runners(store: Any, q: RewriteJobQueue, job_id: str, runner_ids: frozenset[str]) -> None:
    """Wake `runner_ids` for pending `job_id` via `claude_login._tell`, deduping against notified pending jobs."""
    from . import claude_login

    to_wake = q.runners_to_wake(job_id, runner_ids)
    if not to_wake:
        return
    with store.transaction(notify=True) as c:
        claude_login._tell(c, to_wake)
    q.mark_notified(job_id, runner_ids, to_wake)


def enqueue(
    store: Any,
    auth: Any,
    who: Any,
    person: str,
    cfg: dict[str, Any],
    cand: inbox_rewrite.Candidate,
    key: inbox_rewrite.RewriteKey,
    runner_ids: Iterable[str],
    taken: str | None,
) -> bool:
    """Enqueue a personal subscription rewrite job and wake eligible runners via `claude_login._tell`."""
    q = _queue_for(store, create=True)
    assert q is not None
    job, expired = q.try_add(
        person=person,
        auth=auth,
        who=who,
        cfg=cfg,
        cand=cand,
        key=key,
        runner_ids=runner_ids,
        taken=taken,
    )
    _cleanup(store, expired)
    if job is None:
        return False
    try:
        _wake_job_runners(store, q, job.id, job.runner_ids)
    except Exception as exc:  # noqa: BLE001 - never leave an unnotified orphan job on DB error
        LOG.warning("Failed to wake runner for inbox rewrite: %s", type(exc).__name__)
        return q.drop_pending(job.id) is None
    return True


def has_pending_for(store: Any, runner_id: str) -> bool:
    """Pure in-memory check used by `claude_login.runner_poll`; zero DB lookups on idle polls."""
    q = _queue_for(store, create=False)
    if q is None:
        return False
    found, expired = q.has_pending_for(runner_id)
    if expired:
        _cleanup(store, expired)
    return found


def pending_for(store: Any, person: str, *, besides: Iterable[inbox_rewrite.RewriteKey] = ()) -> int:
    """Jobs `person` has in `store`'s queue, leaving out the keys in `besides` (counted elsewhere by the caller)."""
    q = _queue_for(store, create=False)
    if q is None:
        return 0
    count, expired = q.pending_for(person, besides)
    if expired:
        _cleanup(store, expired)
    return count


def forget_viewer(store: Any, person: str, *, c: Any = None) -> None:
    """Drop all pending/claimed jobs and recent status for `person` when config changes or rewrites are disabled."""
    q = _queue_for(store, create=False)
    if q is None:
        return
    dropped = q.drop_person(person)
    if dropped:
        _cleanup(store, dropped, c=c)


def recent_status(store: Any, workspace_id: str, person: str, cfg: dict[str, Any]) -> dict[str, Any] | None:
    """Return bounded recent personal-plan completion counts for `(workspace, person, model, config)`, or None."""
    norm = inbox_rewrite.normalize_config(cfg)
    if not norm["enabled"] or norm["pool"] != inbox_plans.PLAN_POOL:
        return None
    if store.settings.demo or store.settings.rehearsal:
        return None
    q = _queue_for(store, create=False)
    if q is None:
        return None
    scope: StatusScope = (workspace_id, person, norm["model"], inbox_rewrite.config_digest(norm))
    return q.recent_status(scope)


def prune(store: Any) -> int:
    """Expire stale pending/claimed jobs on `store`, cancelling cache flights and releasing unclaimed limits."""
    q = _queue_for(store, create=False)
    if q is None:
        return 0
    expired = q.prune()
    if expired:
        _cleanup(store, expired)
    return len(expired)


def clear(store: Any = None) -> None:
    """Clear in-memory pending/claimed jobs (tests, shutdown)."""
    if store is not None:
        agent_subscriptions.clear_live_turns(getattr(store, "token", None))
        q = _queue_for(store, create=False)
        if q is not None:
            for item in q.clear():
                inbox_rewrite.CACHE.cancel(item.key)
        return
    agent_subscriptions.clear_live_turns()
    with _QUEUES_LOCK:
        queues = list(_QUEUES.values())
        _QUEUES.clear()
    for q in queues:
        for item in q.clear():
            inbox_rewrite.CACHE.cancel(item.key)


def classify_result_text(result: str | None) -> tuple[inbox_rewrite.RewriteOutcome, inbox_rewrite.Rewrite | None]:
    """Classify and parse raw model-generated JSON text (<=4096 UTF-8 bytes) from a runner completion."""
    if result is None:
        return "no_result", None
    if not isinstance(result, str):
        return "rejected", None
    if len(result.encode("utf-8")) > MAX_RESULT_BYTES:
        return "rejected", None
    if inbox_rewrite.contains_secret(result):
        return "rejected", None
    text = result.strip()
    if not text:
        return "rejected", None
    if text.startswith("```"):
        text = text.strip("`").strip()
        if text.lower().startswith("json"):
            rest = text[4:]
            if not rest or rest[0].isspace() or rest[0] == "{":
                text = rest.strip()
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        return "rejected", None
    return inbox_rewrite.classify_rewrite(obj)


def parse_result_text(result: str | None) -> inbox_rewrite.Rewrite | None:
    """Parse raw model-generated JSON text (<=4096 UTF-8 bytes) from a runner completion."""
    _, parsed = classify_result_text(result)
    return parsed


def _cancel_job(store: Any, q: RewriteJobQueue, job: PendingJob, *, negative: bool = False) -> None:
    dropped = q.drop_job(job.id)
    if dropped is None:
        return
    if negative:
        inbox_rewrite.CACHE.mark_failed(dropped.key)
    else:
        inbox_rewrite.CACHE.cancel(dropped.key)
    if dropped.taken:
        _release_taken(store, dropped.taken)


def claim(store: Any, vault: Any, runner_id: str) -> dict[str, Any]:
    """Claim at most one verified personal-plan rewrite job for `runner_id`, or return `{}`."""
    q = _queue_for(store, create=False)
    if q is None:
        return {}
    token = getattr(store, "token", None)
    while True:
        job, expired = q.reserve_for_claim(runner_id)
        if expired:
            _cleanup(store, expired)
        if job is None:
            return {}
        handled = False
        held_job_id: str | None = None
        try:
            if store.settings.demo or store.settings.rehearsal:
                _cancel_job(store, q, job)
                handled = True
                continue
            _prepare_vault(store, vault)
            # Pre-read authorization, source freshness, and secret scan off the write lock.
            pre_status = "ok"
            with store.read() as c:
                if not inbox_plans.valid_model(c, job.cfg["model"]):
                    pre_status = "stale"
                else:
                    live_who = inbox_rewrite._live_authorized(c, job.auth, job.who, job.person, job.cfg)
                    if live_who is None:
                        pre_status = "stale"
                    else:
                        extracted = inbox_rewrite.read_source(c, job.auth, live_who, job.cand)
                        if extracted is None or extracted[1] != job.key[4]:
                            pre_status = "stale"
                        elif inbox_rewrite.contains_secret(inbox_rewrite._source_text_blob(extracted[0])):
                            pre_status = "secret"
            if pre_status == "secret":
                _cancel_job(store, q, job, negative=True)
                handled = True
                continue
            if pre_status == "stale":
                _cancel_job(store, q, job)
                handled = True
                continue

            source: dict[str, Any] | None = None
            subscription: dict[str, Any] | None = None
            other_runners: frozenset[str] = frozenset()
            status = "stale"
            # Serialize final eligibility, plan-exit binding, and live-turn reservation with ordinary admission and
            # policy cutovers. Vault key was prepared outside so no external IO runs under the transaction.
            with store.transaction() as c:
                model_runtime = inbox_plans.model_runtime(c, job.cfg["model"])
                live_who = (
                    inbox_rewrite._live_authorized(c, job.auth, job.who, job.person, job.cfg)
                    if model_runtime is not None
                    else None
                )
                if live_who is None or model_runtime is None:
                    status = "stale"
                else:
                    extracted = inbox_rewrite.read_source(c, job.auth, live_who, job.cand)
                    if extracted is None or extracted[1] != job.key[4]:
                        status = "stale"
                    else:
                        live_runners = [
                            str(r) for r in inbox_plans.eligible_runner_ids(c, job.person, job.cfg["model"]) if r
                        ]
                        if runner_id not in live_runners:
                            other_runners = frozenset(live_runners)
                            status = "retarget" if other_runners else "stale"
                        else:
                            sub_payload = inbox_plans.turn_subscription(
                                c, vault, job.person, job.cfg["model"], runner_id
                            )
                            if sub_payload is None:
                                other_runners = frozenset(
                                    r for r in live_runners if r in job.runner_ids and r != runner_id
                                )
                                status = "retarget" if other_runners else "stale"
                            else:
                                sub_id = str(sub_payload.get("id") or "")
                                sub_runtime = str(sub_payload.get("runtime") or "")
                                binding = inbox_plans.plan_exit_binding(
                                    c, job.person, sub_id, runner_id, runtime=model_runtime
                                )
                                if binding is None or sub_runtime != model_runtime or not store.plan_exit_current(c):
                                    status = "stale"
                                elif not agent_subscriptions.hold_live_turn(
                                    store,
                                    binding.subscription_id,
                                    job.id,
                                    runner_id=runner_id,
                                    ttl=CLAIMED_TTL_SECONDS,
                                    clock=_now,
                                ):
                                    status = "stale"
                                else:
                                    held_job_id = job.id
                                    if not q.promote_claimed(job.id, runner_id, binding=binding):
                                        agent_subscriptions.release_live_turn(token, job.id, runner_id=runner_id)
                                        held_job_id = None
                                        status = "dropped"
                                    else:
                                        source = extracted[0]
                                        subscription = sub_payload
                                        status = "ready"
            if status == "dropped":
                handled = True
                continue
            if status == "stale":
                _cancel_job(store, q, job)
                handled = True
                continue
            if status == "retarget":
                retargeted = q.release_claiming(job.id, runner_id, other_runners)
                handled = True
                if retargeted:
                    try:
                        _wake_job_runners(store, q, job.id, other_runners)
                    except Exception as exc:  # noqa: BLE001 - never leave an unnotified retargeted job on DB error
                        LOG.warning("Failed to wake replacement runner for inbox rewrite: %s", type(exc).__name__)
                        dropped = q.drop_pending(job.id)
                        if dropped is not None:
                            inbox_rewrite.CACHE.cancel(dropped.key)
                            if dropped.taken:
                                _release_taken(store, dropped.taken)
                continue
            handled = True
            assert source is not None and subscription is not None
            return {
                "job": {
                    "id": job.id,
                    "model": job.cfg["model"],
                    "system": inbox_rewrite.system_prompt(job.cfg),
                    "source": json.dumps(source, ensure_ascii=False, sort_keys=True),
                    "subscription": subscription,
                }
            }
        finally:
            if not handled:
                if held_job_id is not None:
                    agent_subscriptions.release_live_turn(token, held_job_id, runner_id=runner_id)
                _cancel_job(store, q, job)


def complete(store: Any, runner_id: str, job_id: str, result: str | None) -> dict[str, Any]:
    """Complete a claimed rewrite job bound to `(job_id, runner_id)`. Always returns `{}`."""
    token = getattr(store, "token", None)
    q = _queue_for(store, create=False)
    if q is None:
        agent_subscriptions.release_live_turn(token, job_id, runner_id=runner_id)
        return {}
    job, expired = q.pop_claimed(job_id, runner_id)
    if expired:
        _cleanup(store, expired)
    if job is None:
        agent_subscriptions.release_live_turn(token, job_id, runner_id=runner_id)
        return {}
    settled = False
    notify_person = False
    try:
        if store.settings.demo or store.settings.rehearsal:
            inbox_rewrite.CACHE.cancel(job.key)
            settled = True
            return {}
        if job.cfg.get("pool") != inbox_plans.PLAN_POOL or job.binding is None:
            inbox_rewrite.CACHE.cancel(job.key)
            settled = True
            return {}
        outcome, parsed = classify_result_text(result)
        _prepare_vault(store, getattr(store, "credential_vault", None))
        recorded_outcome: inbox_rewrite.RewriteOutcome | None = None
        try:
            with store.transaction() as c:
                model_runtime = inbox_plans.model_runtime(c, job.cfg["model"])
                live_who = (
                    inbox_rewrite._live_authorized(c, job.auth, job.who, job.person, job.cfg)
                    if model_runtime is not None
                    else None
                )
                if (
                    live_who is None
                    or model_runtime is None
                    or not store.plan_exit_current(c)
                    or not inbox_plans.complete_binding_valid(
                        c, job.person, runner_id, job.binding, runtime=model_runtime
                    )
                ):
                    fresh = False
                else:
                    after = inbox_rewrite.read_source(c, job.auth, live_who, job.cand)
                    fresh = after is not None and after[1] == job.key[4]
                if not fresh:
                    inbox_rewrite.CACHE.cancel(job.key)
                    settled = True
                elif parsed is None:
                    if inbox_rewrite.CACHE.land_negative(job.key):
                        recorded_outcome = outcome
                    settled = True
                else:
                    if inbox_rewrite._keep_rewrite(c, store, job.key, parsed):
                        notify_person = True
                        recorded_outcome = "kept"
        except sqlite3.Error as exc:
            LOG.warning("Inbox rewrite completion DB error: %s", type(exc).__name__)
            notify_person = False
            recorded_outcome = None
        if not settled:
            inbox_rewrite.CACHE.finish_flight(job.key)
            settled = True
        if recorded_outcome is not None:
            q.record_outcome(_status_scope_of(job.key), recorded_outcome)
        if notify_person:
            try:
                inbox_rewrite._tell(store, job.person)
            except sqlite3.Error as exc:
                LOG.warning("Inbox rewrite notify failed: %s", type(exc).__name__)
        return {}
    finally:
        agent_subscriptions.release_live_turn(token, job.id, runner_id=runner_id)
        if not settled:
            inbox_rewrite.CACHE.cancel(job.key)
