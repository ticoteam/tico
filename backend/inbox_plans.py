# pyright: strict
"""Personal subscription pool eligibility and per-turn credential handoff for Inbox rewrites."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from sqlite3 import Connection
from typing import Any

from clients import harness_manifests

from . import (
    agent_subscriptions,
    cloud_machines,
    gateway_connection,
    hubdb,
    inbox_marks,
    model_subscriptions,
    plan_exits,
    providers,
    read_cache,
    releases,
    runner_online,
)
from .store import Problem

PLAN_POOL = "claude-plan"
CAPABILITY = "inbox_rewrites_v1"
V2_CAPABILITY = "inbox_rewrites_v2"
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
_POOL_BOT = "__inbox_plan__"
_MODEL_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")
_CODEX_MODEL_PREFIXES = ("gpt-", "codex-", "o1-", "o3-", "o4-")
_SEMVER_RE = re.compile(r"(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)")
# Antigravity inbox rewrites require ACP permission handling and unified file-storage isolation (1.5.30+).
_ANTIGRAVITY_MIN_VERSION = "1.5.30"

CM: Any = cloud_machines
H: Any = hubdb
HM: Any = harness_manifests
MS: Any = model_subscriptions
P: Any = providers
R: Any = releases
Row = dict[str, Any]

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
    """Mirror `runner-rs/src/inbox_rewrites.rs::valid_model` so personal-plan saves match runner validation."""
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
    if agent_subscriptions.CAPABILITY not in caps or SUBSCRIPTION_CAPABILITY not in caps or CAPABILITY not in caps:
        return False
    if runtime != "claude" and V2_CAPABILITY not in caps:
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
    """Bind one direct personal-plan rewrite handoff to its subscription, runtime, and plan-exit state."""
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
