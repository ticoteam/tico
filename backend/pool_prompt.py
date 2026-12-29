# pyright: strict
"""Shared platform primitive for stateless one-shot prompts on a person's personal subscription pool.

Supports personal Claude (`claude_token`, `claude_login`), Codex (`codex_login`), and Antigravity
(`antigravity_login`) subscriptions routed to one of the person's own online runners without touching
API keys, Gateway spend, assistant tools, or persistent sessions.

Two layers in one module:
1. Pool eligibility & per-turn credential handoff (`has_plan`, `connected_runtimes`, `pool_name`,
   `model_choices`, `model_runtime`, `valid_model`, `eligible_runner_ids`, `plan_exit_binding`,
   `complete_binding_valid`, `turn_subscription`).
2. Bounded per-store in-memory job broker (`enqueue`, `has_pending_for`, `pending_for`, `forget_person`,
   `recent_status`, `prune`, `clear`, `claim`, `complete`). Callers supply a `PromptHooks` triple
   (`prepare`, `complete`, `cancel`) so this module stays domain-agnostic and reusable across features.

Wire protocol (rolling-upgrade compatible):
- Runners discover pending jobs via `"pool_prompts": true` (and legacy `"inbox_rewrites": true`) on
  `POST /api/v2/runner-claude-logins` (zero DB lookups on idle polls).
- Runners claim one job at a time via `POST /api/v2/runner-pool-prompts/claim` (alias
  `/api/v2/runner-inbox-rewrites/claim`) and deliver raw text via `POST /api/v2/runner-pool-prompts/complete`
  (alias `/api/v2/runner-inbox-rewrites/complete`).
- Runner capability `pool_prompt_v1` covers all runtimes; legacy `inbox_rewrites_v2` (all runtimes)
  and `inbox_rewrites_v1` (Claude only) remain accepted for rolling runner upgrades.

Security and consistency invariants:
- No lock is ever held across database, vault, cache, or rate-limit calls.
- Claiming is atomic (`pending` -> `claiming` -> `claimed`) so a job is never claimed twice, and
  completion is strictly bound to `(job.id, claiming_runner_id)`.
- Subscription credentials are never stored in the queue, DB, or logs; they are leased strictly at
  claim time via `model_subscriptions._lease_value`.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import threading
import time
import weakref
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from sqlite3 import Connection
from typing import Any, Literal

from clients import harness_manifests

from . import (
    agent_subscriptions,
    cloud_machines,
    gateway_connection,
    hubdb,
    inbox_marks,
    judge,
    limits,
    model_subscriptions,
    plan_exits,
    providers,
    read_cache,
    releases,
    runner_online,
)
from .store import Problem

LOG = logging.getLogger("tico.pool_prompt")

PLAN_POOL = "claude-plan"
CAPABILITY = "pool_prompt_v1"
LEGACY_CLAUDE_CAPABILITY = "inbox_rewrites_v1"
LEGACY_V2_CAPABILITY = "inbox_rewrites_v2"
SUBSCRIPTION_CAPABILITY = "model_subscriptions_v1"

RUNTIMES: tuple[str, ...] = ("claude", "codex", "antigravity")
_KINDS_BY_RUNTIME: dict[str, tuple[str, ...]] = {
    "claude": ("claude_token", "claude_login"),
    "codex": ("codex_login",),
    "antigravity": ("antigravity_login",),
}
_ALL_KINDS: tuple[str, ...] = tuple(kind for kinds in _KINDS_BY_RUNTIME.values() for kind in kinds)
_RUNTIME_ORDER: dict[str, int] = {runtime: index for index, runtime in enumerate(RUNTIMES)}
_PREFERRED_MODEL = "claude-haiku-5-5"
_POOL_BOT = "__pool_prompt__"
_MODEL_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")
_CODEX_MODEL_PREFIXES = ("gpt-", "codex-", "o1-", "o3-", "o4-")
_SEMVER_RE = re.compile(r"(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)")
# Antigravity one-shot prompts require ACP permission handling and unified file-storage isolation (1.5.30+).
_ANTIGRAVITY_MIN_VERSION = "1.5.30"

MAX_PENDING_PER_PERSON = 8
MAX_JOBS_PER_STORE = 128
PENDING_TTL_SECONDS = 90.0
CLAIMED_TTL_SECONDS = 60.0
MAX_RESULT_BYTES = 4096
STATUS_WINDOW_SECONDS = 600.0
MAX_STATUS_SCOPES = 256
MAX_STATUS_EVENTS_PER_SCOPE = 128

CM: Any = cloud_machines
H: Any = hubdb
HM: Any = harness_manifests
MS: Any = model_subscriptions
P: Any = providers
R: Any = releases
Row = dict[str, Any]
JobState = Literal["pending", "claiming", "claimed"]
PrepareStatus = Literal["ok", "stale", "secret"]
StatusScope = tuple[str, ...]

_CLOCK: Callable[[], float] = time.monotonic


def _now() -> float:
    return _CLOCK()


_RUNNERS_SQL = (
    "SELECT r.id,r.label,r.owner_id,r.platform,r.capabilities,r.readiness,r.last_seen_at,r.accepts_member_bots,"
    f"(CASE WHEN {plan_exits.PERSONAL_RUNNER} THEN 1 ELSE 0 END) AS is_personal,"
    "EXISTS (SELECT 1 FROM cloud_machines m WHERE m.runner_id=r.id) AS is_cloud "
    "FROM runners_with_state r "
    "WHERE r.revoked_at IS NULL AND r.owner_id=? AND r.last_seen_at>? "
    "AND ("
    "EXISTS (SELECT 1 FROM cloud_machines m WHERE m.runner_id=r.id "
    "AND m.state IN ('starting','running') AND m.bot NOT LIKE '_burst:%') "
    "OR ("
    "NOT EXISTS (SELECT 1 FROM cloud_machines m WHERE m.runner_id=r.id) "
    "AND NOT EXISTS (SELECT 1 FROM enrollments e JOIN cloud_machine_codes m USING(code_hash) "
    "WHERE e.runner_id=r.id)"
    "))"
)


# ------------------------------------------------------------------ eligibility & leasing


def _live_person(c: Connection, person: str) -> str | None:
    """Validate canonical `'human:<id>'` against live company membership and sign-in standing."""
    if not isinstance(person, str) or not person.startswith("human:"):
        return None
    try:
        owner = str(MS.owner_of(c, person))
    except Problem:
        return None
    return owner if owner == person else None


def _person_from_identity(c: Connection, who: Any) -> str | None:
    """Resolve an interactive human principal, excluding support, bot, view, and scoped/agent identities."""
    if (
        not hasattr(who, "role")
        or not hasattr(who, "actor")
        or getattr(who, "scope", "")
        or getattr(who, "agent_token", "")
        or getattr(who, "agent", "")
        or getattr(who, "runner_id", "")
    ):
        return None
    try:
        actor = inbox_marks.person(who)
    except Problem:
        return None
    return _live_person(c, actor)


def _personal_plans(c: Connection, person: str, *, runtime: str | None = None, count_live: bool = True) -> list[Row]:
    if not MS._present(c):
        return []
    kinds = _KINDS_BY_RUNTIME.get(runtime, ()) if runtime is not None else _ALL_KINDS
    if not kinds:
        return []
    ids = [
        sid
        for sid, kind, status in agent_subscriptions._pool_members(c, {person}).get(person, ())
        if kind in kinds and status != "needs_reconnect"
    ]
    if not ids:
        return []
    subs = agent_subscriptions._providers(c, ids, count_live=count_live)
    return [sub for sid in ids if (sub := subs.get(sid)) is not None and sub["owner_id"] == person]


def connected_runtimes(c: Connection, who: Any) -> frozenset[str]:
    """Subscription runtimes for which `who` has a connected personal plan (even if held, busy, or offline)."""
    person = _person_from_identity(c, who)
    if not person:
        return frozenset()
    return frozenset(
        str(MS.KINDS[sub["kind"]]["runtime"])
        for sub in _personal_plans(c, person, count_live=False)
        if sub.get("kind") in MS.KINDS and MS.payer_readable(c, sub)
    )


def has_plan(c: Connection, who: Any, *, runtime: str | None = None) -> bool:
    """Whether `who` has a configured personal plan (optionally for `runtime`, even if held, busy, or offline)."""
    person = _person_from_identity(c, who)
    if not person:
        return False
    return any(MS.payer_readable(c, sub) for sub in _personal_plans(c, person, runtime=runtime, count_live=False))


def pool_name(c: Connection, who: Any) -> str:
    """Display label for `who`'s personal subscription pool (`"<Name>'s pool"`, matching Paid by, never an email)."""
    person = _person_from_identity(c, who)
    label = str(MS._name_of(c, person)) if person else "A teammate"
    return f"{label}'s pool"


def _model_label(row: Row) -> str:
    raw = str(row.get("label") or row["id"]).strip()
    if not any(ch.isupper() for ch in raw):
        raw = " ".join("GPT" if part == "gpt" else part[:1].upper() + part[1:] for part in raw.split())
    return raw if row.get("runtime") != "claude" or raw.startswith("Claude ") else f"Claude {raw}"


def _offered_rows(c: Connection | None) -> Any:
    return P.offered(c).values() if c is not None and MS._present(c) else P.MODEL_CATALOG


def _runner_accepts_model(runtime: str, model: str) -> bool:
    """Mirror `runner-rs/src/pool_prompt.rs::valid_model` so personal-plan saves match runner validation."""
    if not _MODEL_ID_RE.fullmatch(model):
        return False
    if runtime == "claude":
        return model.startswith("claude-")
    if runtime == "codex":
        return model.startswith(_CODEX_MODEL_PREFIXES)
    if runtime == "antigravity":
        return model.startswith("gemini-") and "orchestrator" not in model
    return False


def _parse_version(text: Any) -> tuple[Any, ...] | None:
    if not isinstance(text, str) or not text:
        return None
    match = _SEMVER_RE.search(text)
    if not match:
        return None
    parsed: tuple[Any, ...] | None = R.parse(match.group(1))
    return parsed


def _readiness_version(ready: Row, runtime: str) -> tuple[Any, ...] | None:
    runtimes = ready.get("runtimes")
    rt_row: Row = (
        runtimes.get(runtime) if isinstance(runtimes, dict) and isinstance(runtimes.get(runtime), dict) else {}
    )
    harnesses = ready.get("harnesses")
    h_row: Row = (
        harnesses.get(runtime) if isinstance(harnesses, dict) and isinstance(harnesses.get(runtime), dict) else {}
    )
    return _parse_version(rt_row.get("version")) or _parse_version(h_row.get("version"))


def _min_version_for(c: Connection, runtime: str, model: str) -> tuple[Any, ...] | None:
    floors: list[tuple[Any, ...]] = []
    if runtime == "codex":
        catalog = P.accepted(c) if MS._present(c) else P.MODEL_BY_ID
        row: Any = catalog.get(model)
        if isinstance(row, dict):
            parsed = _parse_version(row.get("codex_min_version"))
            if parsed is not None:
                floors.append(parsed)
        manifest_min = _parse_version((HM.get("codex") or {}).get("minimum"))
        if manifest_min is not None:
            floors.append(manifest_min)
    elif runtime == "antigravity":
        for text in (_ANTIGRAVITY_MIN_VERSION, (HM.get("antigravity") or {}).get("minimum")):
            parsed = _parse_version(text)
            if parsed is not None:
                floors.append(parsed)
    return max(floors) if floors else None


def model_choices(c: Connection | None = None, *, runtimes: Iterable[str] | None = None) -> list[dict[str, str]]:
    """Active bot-catalog models for personal subscription runtimes, Haiku first when Claude is included."""
    allowed = set(RUNTIMES) if runtimes is None else (set(runtimes) & set(RUNTIMES))
    if not allowed:
        return []
    choices: list[dict[str, str]] = []
    for row in _offered_rows(c):
        runtime = str(row.get("runtime") or "")
        model_id = str(row.get("id") or "")
        if (
            runtime in allowed
            and row.get("provider") == P.runtime_provider(runtime)
            and not row.get("deprecated")
            and not row.get("held")
            and not row.get("meeting")
            and _runner_accepts_model(runtime, model_id)
        ):
            choices.append({"id": model_id, "name": _model_label(row), "runtime": runtime})
    choices.sort(key=lambda item: (0 if item["id"] == _PREFERRED_MODEL else 1, _RUNTIME_ORDER.get(item["runtime"], 99)))
    return choices


def model_runtime(c: Connection | None, model: str) -> str | None:
    """Subscription runtime (`'claude'`, `'codex'`, `'antigravity'`) for an active catalog `model`, or None."""
    if not isinstance(model, str) or not model or gateway_connection.is_tico(model):
        return None
    catalog = P.accepted(c) if c is not None and MS._present(c) else P.MODEL_BY_ID
    row: Any = catalog.get(model)
    if not isinstance(row, dict) or str(row.get("id") or "") != model:
        return None
    runtime = str(row.get("runtime") or "")
    if (
        runtime not in _KINDS_BY_RUNTIME
        or row.get("provider") != P.runtime_provider(runtime)
        or row.get("deprecated")
        or row.get("held")
        or row.get("meeting")
        or not _runner_accepts_model(runtime, model)
    ):
        return None
    return runtime


def valid_model(c: Connection | None, model: str) -> bool:
    return model_runtime(c, model) is not None


def _configured_exit_id(c: Connection, person_id: str) -> str | None:
    if not plan_exits.enabled(c):
        return None
    row = c.execute("SELECT runner_id FROM plan_exits WHERE person_id=?", (person_id,)).fetchone()
    return str(row["runner_id"]) if row and row["runner_id"] else None


def _owned_runners(c: Connection, person_id: str, runner_id: str | None = None) -> list[Any]:
    if runner_id is None:
        return c.execute(
            _RUNNERS_SQL + " ORDER BY r.last_seen_at DESC, r.id", (person_id, runner_online.cutoff())
        ).fetchall()
    return c.execute(_RUNNERS_SQL + " AND r.id=?", (person_id, runner_online.cutoff(), runner_id)).fetchall()


def _runner_ready(c: Connection, runner: Any, runtime: str, model: str) -> bool:
    if runner["is_cloud"] and CM.held(c, runner["id"]):
        return False
    caps: list[str] = H._json(runner["capabilities"], []) or []
    if agent_subscriptions.CAPABILITY not in caps or SUBSCRIPTION_CAPABILITY not in caps:
        return False
    has_all = CAPABILITY in caps or (LEGACY_CLAUDE_CAPABILITY in caps and LEGACY_V2_CAPABILITY in caps)
    if runtime == "claude":
        if not (has_all or LEGACY_CLAUDE_CAPABILITY in caps):
            return False
    elif not has_all:
        return False
    ready = read_cache.readiness(c, runner["id"], runner["readiness"])
    runtime_ready: Row = (ready.get("runtimes") or {}).get(runtime) or {}
    if not runtime_ready.get("installed"):
        return False
    min_ver = _min_version_for(c, runtime, model)
    if min_ver is not None:
        have = _readiness_version(ready, runtime)
        # Fail closed on missing or older CLI versions, matching `model_subscriptions.cli_current`.
        if have is None or have < min_ver:
            return False
    return True


def _resolve_for_runner(
    c: Connection, person: str, runtime: str, model: str, runner: Any, subs: list[Row]
) -> Row | None:
    if not _runner_ready(c, runner, runtime, model):
        return None
    kinds = _KINDS_BY_RUNTIME[runtime]
    candidates = [
        {"bot": _POOL_BOT, "runtime": runtime, "payer_parent": None, **sub}
        for sub in subs
        if sub.get("kind") in kinds and MS._runner_takes(runner, sub)
    ]
    if not candidates:
        return None
    snapshot = agent_subscriptions.Inputs(
        picks={
            _POOL_BOT: {
                runtime: {
                    "bot": _POOL_BOT,
                    "runtime": runtime,
                    "kind": "pool",
                    "person": person,
                    "subscription_id": "",
                    "parent_grant": None,
                }
            }
        },
        candidates={(_POOL_BOT, runtime): candidates},
    )
    payment = agent_subscriptions.resolve(
        c, _POOL_BOT, runtime, model, inputs=snapshot, enforce_live_limit=True, runner=runner
    )
    if payment is None or payment.subscription is None or payment.delivery != "claim":
        return None
    sub: Row = payment.subscription
    if sub.get("owner_id") != person or sub.get("kind") not in kinds:
        return None
    return sub


def _eligible_runners(c: Connection, owner: str, runtime: str, model: str, subs: list[Row]) -> list[tuple[Any, Row]]:
    person_id = owner.removeprefix("human:")
    uses_exit = any(kind in plan_exits.PLAN_KINDS for kind in _KINDS_BY_RUNTIME[runtime])
    exit_id = _configured_exit_id(c, person_id) if uses_exit else None
    runners = _owned_runners(c, person_id, exit_id)
    if not runners:
        return []
    eligible = [
        (runner, sub)
        for runner in runners
        if (sub := _resolve_for_runner(c, owner, runtime, model, runner, subs)) is not None
    ]
    if not eligible:
        return []
    # Prefer own non-cloud personal computers (private first), then dedicated owned cloud/hosted,
    # keeping shared computer dispatch conservative when a narrower owned computer is eligible.
    for predicate in (
        lambda r: bool(r["is_personal"]) and not bool(r["accepts_member_bots"]),
        lambda r: bool(r["is_personal"]),
        lambda r: not bool(r["accepts_member_bots"]),
    ):
        preferred = [pair for pair in eligible if predicate(pair[0])]
        if preferred:
            return preferred
    return eligible


def eligible_runner_ids(c: Connection, person: str, model: str) -> list[str]:
    """Online runner IDs owned by `person` (`'human:<id>'`) eligible for a direct personal-plan turn."""
    owner = _live_person(c, person)
    runtime = model_runtime(c, model)
    if not owner or runtime is None:
        return []
    subs = _personal_plans(c, owner, runtime=runtime)
    if not subs:
        return []
    return [str(runner["id"]) for runner, _ in _eligible_runners(c, owner, runtime, model, subs)]


@dataclass(frozen=True)
class PlanExitBinding:
    subscription_id: str
    runtime: str
    enabled: bool
    policy: tuple[bool, int] | None
    route: plan_exits.Route | None
    exit_row: tuple[str | None, int] | None


def _policy_of(c: Connection) -> tuple[bool, int] | None:
    raw = getattr(c, "plan_exit_policy", None)
    if isinstance(raw, tuple) and len(raw) == 2:
        return (bool(raw[0]), int(raw[1]))
    return None


def _personal_plan(c: Connection, person: str, subscription_id: str) -> Row | None:
    """Recheck that the same personal subscription still exists, is owned by `person`, and is readable."""
    if not subscription_id or not MS._present(c):
        return None
    sub: Row | None = MS.row(c, subscription_id)
    if (
        sub is None
        or sub["owner_id"] != person
        or sub["kind"] not in _ALL_KINDS
        or sub["status"] == "needs_reconnect"
        or not agent_subscriptions.portable(c, sub)
    ):
        return None
    if sub["credential_id"] is None:
        if not sub["sealed"]:
            return None
    elif not c.execute(
        "SELECT 1 FROM credentials WHERE id=? AND ciphertext IS NOT NULL", (sub["credential_id"],)
    ).fetchone():
        return None
    if not MS.payer_readable(c, sub):
        return None
    return sub


def _runner_exit_state(
    c: Connection, person_id: str, runner_id: str
) -> tuple[bool, tuple[str | None, int] | None] | None:
    if not runner_id or not person_id:
        return None
    row = c.execute(
        "SELECT r.id, "
        f"(CASE WHEN {plan_exits.PERSONAL_RUNNER} THEN 1 ELSE 0 END) AS is_personal "
        "FROM runners r "
        "WHERE r.id=? AND r.owner_id=? AND r.revoked_at IS NULL",
        (runner_id, person_id),
    ).fetchone()
    if row is None:
        return None
    exit_db = c.execute("SELECT runner_id, generation FROM plan_exits WHERE person_id=?", (person_id,)).fetchone()
    exit_row: tuple[str | None, int] | None = (
        (str(exit_db["runner_id"]) if exit_db["runner_id"] else None, int(exit_db["generation"]))
        if exit_db is not None
        else None
    )
    return bool(row["is_personal"]), exit_row


def plan_exit_binding(
    c: Connection, person: str, subscription_id: str, runner_id: str, *, runtime: str | None = None
) -> PlanExitBinding | None:
    """Bind one direct personal-plan one-shot handoff to its subscription, runtime, and plan-exit state."""
    owner = _live_person(c, person)
    if not owner:
        return None
    sub = _personal_plan(c, owner, subscription_id)
    if sub is None:
        return None
    sub_runtime = str(MS.KINDS[sub["kind"]]["runtime"])
    if runtime is not None and sub_runtime != runtime:
        return None
    state = _runner_exit_state(c, owner.removeprefix("human:"), runner_id)
    if state is None:
        return None
    is_personal, exit_row = state
    routed_kind = sub["kind"] in plan_exits.PLAN_KINDS
    enabled = plan_exits.enabled(c) if routed_kind else False
    route = plan_exits.for_turn(c, sub, runner_id) if routed_kind else None
    if enabled:
        if exit_row is not None:
            pinned = exit_row[0]
            if pinned is not None:
                if pinned != runner_id:
                    return None
            elif is_personal:
                return None
        if route is not None and route.runner_id != runner_id:
            return None
    return PlanExitBinding(
        subscription_id=subscription_id,
        runtime=sub_runtime,
        enabled=enabled,
        policy=_policy_of(c) if routed_kind else None,
        route=route,
        exit_row=exit_row if enabled else None,
    )


def complete_binding_valid(
    c: Connection, person: str, runner_id: str, binding: PlanExitBinding, *, runtime: str | None = None
) -> bool:
    """Verify the same personal subscription, runtime, runner ownership, and plan-exit state still match."""
    owner = _live_person(c, person)
    if not owner:
        return False
    sub = _personal_plan(c, owner, binding.subscription_id)
    if sub is None:
        return False
    sub_runtime = str(MS.KINDS[sub["kind"]]["runtime"])
    if sub_runtime != binding.runtime or (runtime is not None and sub_runtime != runtime):
        return False
    state = _runner_exit_state(c, owner.removeprefix("human:"), runner_id)
    if state is None:
        return False
    if sub["kind"] not in plan_exits.PLAN_KINDS:
        return True
    is_personal, exit_row = state
    enabled = plan_exits.enabled(c)
    if enabled != binding.enabled:
        return False
    policy = _policy_of(c)
    if binding.policy is not None and policy != binding.policy:
        return False
    route = plan_exits.for_turn(c, sub, runner_id)
    if not plan_exits.matches(route, runner_id, binding.route.generation if binding.route else None):
        return False
    if enabled:
        if exit_row != binding.exit_row:
            return False
        if exit_row is not None:
            pinned = exit_row[0]
            if pinned is not None:
                if pinned != runner_id:
                    return False
            elif is_personal:
                return False
    return True


def turn_subscription(c: Connection, vault: Any, person: str, model: str, runner_id: str) -> dict[str, Any] | None:
    """Strictly recheck eligibility and return `model_subscriptions._lease_value` for one personal-plan turn."""
    if vault is None or getattr(vault, "cipher", None) is None or not isinstance(runner_id, str) or not runner_id:
        return None
    owner = _live_person(c, person)
    runtime = model_runtime(c, model)
    if not owner or runtime is None:
        return None
    subs = _personal_plans(c, owner, runtime=runtime)
    if not subs:
        return None
    match = next(((r, s) for r, s in _eligible_runners(c, owner, runtime, model, subs) if r["id"] == runner_id), None)
    if match is None:
        return None
    runner, sub = match
    route = plan_exits.for_turn(c, sub, runner["id"])
    if route is not None and route.runner_id != runner["id"]:
        return None
    given: Row = {
        "runtime": runtime,
        "exit_generation": route.generation if route else None,
        "capabilities": runner["capabilities"],
        "readiness": runner["readiness"],
    }
    leased: dict[str, Any] | None = MS._lease_value(c, vault, given, sub, "claim")
    return leased


# ------------------------------------------------------------------ one-shot prompt broker


@dataclass(frozen=True)
class PromptHooks:
    """Domain-specific callbacks supplied by a caller when enqueuing a one-shot pool prompt.

    - `prepare(c, scan_secrets)`: builds `(status, system, source_json)` off/on the write lock.
    - `parse(result)`: decodes/validates raw runner text outside the SQLite write transaction.
    - `complete(c, store, parsed, binding_ok)`: persists under the write lock, returning `(outcome, post_commit_fn)`
      where `post_commit_fn` runs strictly after SQLite commits (e.g. ending cache flights and notifying viewers).
    - `cancel(key, negative)`: ends the caller's flight on drop/expiry/cancellation or error.
    """

    prepare: Callable[[Any, bool], tuple[PrepareStatus, str, str]]
    parse: Callable[[str | None], Any]
    complete: Callable[[Any, Any, Any, bool], tuple[str | None, Callable[[], None] | None]]
    cancel: Callable[[Any, bool], None]


@dataclass
class PendingJob:
    id: str
    person: str
    model: str
    key: Any
    runner_ids: frozenset[str]
    taken: str | None
    hooks: PromptHooks
    status_scope: StatusScope | None
    created_at: float
    notified_runners: frozenset[str] = frozenset()
    claimed_by: str | None = None
    claimed_at: float | None = None
    state: JobState = "pending"
    binding: PlanExitBinding | None = None


@dataclass(frozen=True)
class _ExpiredCleanup:
    key: Any
    taken: str | None
    cancel: Callable[[Any, bool], None]
    claimed_job_id: str | None = None
    claimed_by: str | None = None


class PromptJobQueue:
    """Bounded per-store queue of short-lived one-shot pool prompt jobs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: OrderedDict[str, PendingJob] = OrderedDict()
        self._status: OrderedDict[tuple[str, StatusScope], deque[tuple[float, str]]] = OrderedDict()

    def record_outcome(self, person: str, scope: StatusScope, outcome: str) -> None:
        now = _now()
        cutoff = now - STATUS_WINDOW_SECONDS
        key = (person, scope)
        with self._lock:
            events = self._status.get(key)
            if events is None:
                events = deque(maxlen=MAX_STATUS_EVENTS_PER_SCOPE)
                self._status[key] = events
            else:
                self._status.move_to_end(key)
            while events and events[0][0] <= cutoff:
                events.popleft()
            events.append((now, outcome))
            while len(self._status) > MAX_STATUS_SCOPES:
                self._status.popitem(last=False)

    def recent_status(self, person: str, scope: StatusScope) -> dict[str, Any] | None:
        now = _now()
        cutoff = now - STATUS_WINDOW_SECONDS
        key = (person, scope)
        with self._lock:
            events = self._status.get(key)
            if not events:
                return None
            while events and events[0][0] <= cutoff:
                events.popleft()
            if not events:
                self._status.pop(key, None)
                return None
            counts: dict[str, int] = {"kept": 0, "abstain": 0, "rejected": 0, "no_result": 0}
            for _, outcome in events:
                counts[outcome] = counts.get(outcome, 0) + 1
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
                    expired.append(_ExpiredCleanup(job.key, job.taken, job.hooks.cancel))
            elif job.claimed_at is not None and now - job.claimed_at >= CLAIMED_TTL_SECONDS:
                self._jobs.pop(jid, None)
                expired.append(
                    _ExpiredCleanup(
                        job.key,
                        job.taken,
                        job.hooks.cancel,
                        job.id if job.state == "claimed" else None,
                        job.claimed_by,
                    )
                )
        return expired

    def try_add(
        self,
        *,
        person: str,
        model: str,
        key: Any,
        runner_ids: Iterable[str],
        taken: str | None,
        hooks: PromptHooks,
        status_scope: StatusScope | None,
        max_per_person: int = MAX_PENDING_PER_PERSON,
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
            if person_count >= max_per_person:
                return None, expired
            job = PendingJob(
                id=secrets.token_urlsafe(24),
                person=person,
                model=model,
                key=key,
                runner_ids=rids,
                taken=taken,
                hooks=hooks,
                status_scope=status_scope,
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

    def pending_for(self, person: str, besides: Iterable[Any] = ()) -> tuple[int, list[_ExpiredCleanup]]:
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

    def promote_claimed(self, job_id: str, runner_id: str, *, binding: PlanExitBinding | None = None) -> bool:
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
                    expired.append(_ExpiredCleanup(job.key, job.taken, job.hooks.cancel))
            for key in [k for k in self._status if k[0] == person]:
                self._status.pop(key, None)
            return expired

    def prune(self) -> list[_ExpiredCleanup]:
        now = _now()
        with self._lock:
            return self._collect_expired_locked(now)

    def clear(self) -> list[_ExpiredCleanup]:
        with self._lock:
            items = [_ExpiredCleanup(job.key, job.taken, job.hooks.cancel) for job in self._jobs.values()]
            self._jobs.clear()
            self._status.clear()
            return items


_QUEUES_LOCK = threading.Lock()
_QUEUES: weakref.WeakKeyDictionary[Any, PromptJobQueue] = weakref.WeakKeyDictionary()


def _queue_for(store: Any, *, create: bool = False) -> PromptJobQueue | None:
    with _QUEUES_LOCK:
        q = _QUEUES.get(store)
        if q is None and create:
            q = PromptJobQueue()
            _QUEUES[store] = q
        return q


def _release_taken(store: Any, taken: str, *, c: Any = None) -> None:
    try:
        if c is not None:
            limits.release_action(c, taken)
        else:
            judge.release_call(store, taken)
    except Exception as exc:  # noqa: BLE001 - best-effort release; failed rate slots expire naturally
        LOG.warning("Failed to release pool prompt rate-limit slot: %s", type(exc).__name__)


def _cleanup(store: Any, items: list[_ExpiredCleanup], *, c: Any = None) -> None:
    token = getattr(store, "token", None)
    for item in items:
        item.cancel(item.key, False)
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


def _wake_job_runners(store: Any, q: PromptJobQueue, job_id: str, runner_ids: frozenset[str]) -> None:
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
    *,
    person: str,
    model: str,
    key: Any,
    runner_ids: Iterable[str],
    taken: str | None,
    hooks: PromptHooks,
    status_scope: StatusScope | None = None,
    max_per_person: int = MAX_PENDING_PER_PERSON,
) -> bool:
    """Enqueue a personal subscription one-shot prompt job and wake eligible runners via `claude_login._tell`."""
    q = _queue_for(store, create=True)
    assert q is not None
    job, expired = q.try_add(
        person=person,
        model=model,
        key=key,
        runner_ids=runner_ids,
        taken=taken,
        hooks=hooks,
        status_scope=status_scope,
        max_per_person=max_per_person,
    )
    _cleanup(store, expired)
    if job is None:
        return False
    try:
        _wake_job_runners(store, q, job.id, job.runner_ids)
    except Exception as exc:  # noqa: BLE001 - never leave an unnotified orphan job on DB error
        LOG.warning("Failed to wake runner for pool prompt: %s", type(exc).__name__)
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


def pending_for(store: Any, person: str, *, besides: Iterable[Any] = ()) -> int:
    """Jobs `person` has in `store`'s queue, leaving out `besides` (counted elsewhere by the caller)."""
    q = _queue_for(store, create=False)
    if q is None:
        return 0
    count, expired = q.pending_for(person, besides)
    if expired:
        _cleanup(store, expired)
    return count


def forget_person(store: Any, person: str, *, c: Any = None) -> None:
    """Drop all pending/claimed jobs and recent status for `person`."""
    q = _queue_for(store, create=False)
    if q is None:
        return
    dropped = q.drop_person(person)
    if dropped:
        _cleanup(store, dropped, c=c)


def recent_status(store: Any, person: str, scope: StatusScope) -> dict[str, Any] | None:
    """Return bounded recent completion counts for `(person, scope)`, or None."""
    if store.settings.demo or store.settings.rehearsal:
        return None
    q = _queue_for(store, create=False)
    if q is None:
        return None
    return q.recent_status(person, scope)


def prune(store: Any) -> int:
    """Expire stale pending/claimed jobs on `store`, cancelling caller flights and releasing unclaimed limits."""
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
                item.cancel(item.key, False)
        return
    agent_subscriptions.clear_live_turns()
    with _QUEUES_LOCK:
        queues = list(_QUEUES.values())
        _QUEUES.clear()
    for q in queues:
        for item in q.clear():
            item.cancel(item.key, False)


def parse_json_result(result: str | None) -> tuple[Literal["ok", "no_result", "rejected"], Any]:
    """Decode bounded raw JSON text (<=MAX_RESULT_BYTES UTF-8, optional markdown fence) from a runner completion."""
    if result is None:
        return "no_result", None
    if not isinstance(result, str) or len(result.encode("utf-8")) > MAX_RESULT_BYTES:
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
        return "ok", json.loads(text)
    except (ValueError, RecursionError):
        return "rejected", None


def _cancel_job(store: Any, q: PromptJobQueue, job: PendingJob, *, negative: bool = False) -> None:
    dropped = q.drop_job(job.id)
    if dropped is None:
        return
    dropped.hooks.cancel(dropped.key, negative)
    if dropped.taken:
        _release_taken(store, dropped.taken)


def claim(store: Any, vault: Any, runner_id: str) -> dict[str, Any]:
    """Claim at most one verified personal-plan one-shot prompt job for `runner_id`, or return `{}`."""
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
            pre_status: PrepareStatus = "ok"
            with store.read() as c:
                if not valid_model(c, job.model):
                    pre_status = "stale"
                else:
                    pre_status, _, _ = job.hooks.prepare(c, True)
            if pre_status == "secret":
                _cancel_job(store, q, job, negative=True)
                handled = True
                continue
            if pre_status == "stale":
                _cancel_job(store, q, job)
                handled = True
                continue

            system_text = ""
            source_text = ""
            subscription: dict[str, Any] | None = None
            other_runners: frozenset[str] = frozenset()
            status = "stale"
            # Serialize final eligibility, plan-exit binding, and live-turn reservation with ordinary admission and
            # policy cutovers. Vault key was prepared outside so no external IO runs under the transaction.
            with store.transaction() as c:
                rt = model_runtime(c, job.model)
                if rt is None:
                    status = "stale"
                else:
                    prep_status, prep_sys, prep_src = job.hooks.prepare(c, False)
                    if prep_status != "ok":
                        status = "stale"
                    else:
                        live_runners = [str(r) for r in eligible_runner_ids(c, job.person, job.model) if r]
                        if runner_id not in live_runners:
                            other_runners = frozenset(live_runners)
                            status = "retarget" if other_runners else "stale"
                        else:
                            sub_payload = turn_subscription(c, vault, job.person, job.model, runner_id)
                            if sub_payload is None:
                                other_runners = frozenset(
                                    r for r in live_runners if r in job.runner_ids and r != runner_id
                                )
                                status = "retarget" if other_runners else "stale"
                            else:
                                sub_id = str(sub_payload.get("id") or "")
                                sub_runtime = str(sub_payload.get("runtime") or "")
                                binding = plan_exit_binding(c, job.person, sub_id, runner_id, runtime=rt)
                                if binding is None or sub_runtime != rt or not store.plan_exit_current(c):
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
                                        system_text = prep_sys
                                        source_text = prep_src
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
                        LOG.warning("Failed to wake replacement runner for pool prompt: %s", type(exc).__name__)
                        dropped = q.drop_pending(job.id)
                        if dropped is not None:
                            dropped.hooks.cancel(dropped.key, False)
                            if dropped.taken:
                                _release_taken(store, dropped.taken)
                continue
            handled = True
            assert subscription is not None
            return {
                "job": {
                    "id": job.id,
                    "model": job.model,
                    "system": system_text,
                    "source": source_text,
                    "subscription": subscription,
                }
            }
        finally:
            if not handled:
                if held_job_id is not None:
                    agent_subscriptions.release_live_turn(token, held_job_id, runner_id=runner_id)
                _cancel_job(store, q, job)


def complete(store: Any, runner_id: str, job_id: str, result: str | None) -> dict[str, Any]:
    """Complete a claimed one-shot prompt job bound to `(job_id, runner_id)`. Always returns `{}`."""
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
    post_commit: Callable[[], None] | None = None
    try:
        if store.settings.demo or store.settings.rehearsal or job.binding is None:
            job.hooks.cancel(job.key, False)
            settled = True
            return {}
        # Parse/validate result and prepare vault strictly outside the SQLite write lock.
        parsed = job.hooks.parse(result)
        _prepare_vault(store, getattr(store, "credential_vault", None))
        recorded_outcome: str | None = None
        try:
            with store.transaction() as c:
                rt = model_runtime(c, job.model)
                binding_ok = (
                    rt is not None
                    and store.plan_exit_current(c)
                    and complete_binding_valid(c, job.person, runner_id, job.binding, runtime=rt)
                )
                recorded_outcome, post_commit = job.hooks.complete(c, store, parsed, binding_ok)
        except sqlite3.Error as exc:
            LOG.warning("Pool prompt completion DB error: %s", type(exc).__name__)
            post_commit = None
            recorded_outcome = None
        else:
            # Transaction committed: run caller's post-commit hook (flight finish + notify).
            if post_commit is not None:
                try:
                    post_commit()
                except sqlite3.Error as exc:
                    LOG.warning("Pool prompt post-commit notify failed: %s", type(exc).__name__)
            settled = True
        if not settled:
            job.hooks.cancel(job.key, False)
            settled = True
        if recorded_outcome is not None and job.status_scope is not None:
            q.record_outcome(job.person, job.status_scope, recorded_outcome)
        return {}
    finally:
        agent_subscriptions.release_live_turn(token, job.id, runner_id=runner_id)
        if not settled:
            job.hooks.cancel(job.key, False)
