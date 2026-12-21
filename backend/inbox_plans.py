# pyright: strict
"""Personal Claude Code subscription eligibility and per-turn credential handoff for Inbox rewrites."""

from __future__ import annotations

from sqlite3 import Connection
from typing import Any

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
    runner_online,
)
from .store import Problem

PLAN_POOL = "claude-plan"
CAPABILITY = "inbox_rewrites_v1"
SUBSCRIPTION_CAPABILITY = "model_subscriptions_v1"

_RUNTIME = "claude"
_KINDS = ("claude_token", "claude_login")
_PREFERRED_MODEL = "claude-haiku-5-5"
_POOL_BOT = "__inbox_plan__"

CM: Any = cloud_machines
H: Any = hubdb
MS: Any = model_subscriptions
P: Any = providers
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


def _personal_plans(c: Connection, person: str) -> list[Row]:
    if not MS._present(c):
        return []
    ids = [
        sid
        for sid, kind, status in agent_subscriptions._pool_members(c, {person}).get(person, ())
        if kind in _KINDS and status != "needs_reconnect"
    ]
    if not ids:
        return []
    subs = agent_subscriptions._providers(c, ids)
    return [sub for sid in ids if (sub := subs.get(sid)) is not None and sub["owner_id"] == person]


def has_plan(c: Connection, who: Any) -> bool:
    """Whether `who` has a configured personal Claude plan (even if temporarily held, busy, or offline)."""
    person = _person_from_identity(c, who)
    if not person:
        return False
    return any(MS.payer_readable(c, sub) for sub in _personal_plans(c, person))


def _model_label(row: Row) -> str:
    raw = str(row.get("label") or row["id"]).strip()
    if not any(ch.isupper() for ch in raw):
        raw = " ".join(part[:1].upper() + part[1:] for part in raw.split())
    return raw if raw.startswith("Claude ") else f"Claude {raw}"


def model_choices() -> list[dict[str, str]]:
    """Stable direct Claude models from the catalog, Haiku first."""
    choices = [
        {"id": str(row["id"]), "name": _model_label(row)}
        for row in P.MODEL_CATALOG
        if row.get("runtime") == _RUNTIME
        and row.get("provider") == "anthropic"
        and not row.get("deprecated")
        and not row.get("held")
        and not row.get("meeting")
    ]
    choices.sort(key=lambda item: 0 if item["id"] == _PREFERRED_MODEL else 1)
    return choices


def _valid_model(model: str) -> bool:
    if not isinstance(model, str) or not model or gateway_connection.is_tico(model):
        return False
    return any(choice["id"] == model for choice in model_choices())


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


def _runner_ready(c: Connection, runner: Any) -> bool:
    if runner["is_cloud"] and CM.held(c, runner["id"]):
        return False
    caps: list[str] = H._json(runner["capabilities"], []) or []
    if agent_subscriptions.CAPABILITY not in caps or SUBSCRIPTION_CAPABILITY not in caps or CAPABILITY not in caps:
        return False
    ready = read_cache.readiness(c, runner["id"], runner["readiness"])
    claude_ready: Row = (ready.get("runtimes") or {}).get(_RUNTIME) or {}
    return bool(claude_ready.get("installed"))


def _resolve_for_runner(c: Connection, person: str, model: str, runner: Any, subs: list[Row]) -> Row | None:
    if not _runner_ready(c, runner):
        return None
    candidates = [
        {"bot": _POOL_BOT, "runtime": _RUNTIME, "payer_parent": None, **sub}
        for sub in subs
        if MS._runner_takes(runner, sub)
    ]
    if not candidates:
        return None
    snapshot = agent_subscriptions.Inputs(
        picks={
            _POOL_BOT: {
                _RUNTIME: {
                    "bot": _POOL_BOT,
                    "runtime": _RUNTIME,
                    "kind": "pool",
                    "person": person,
                    "subscription_id": "",
                    "parent_grant": None,
                }
            }
        },
        candidates={(_POOL_BOT, _RUNTIME): candidates},
    )
    payment = agent_subscriptions.resolve(
        c, _POOL_BOT, _RUNTIME, model, inputs=snapshot, enforce_live_limit=True, runner=runner
    )
    if payment is None or payment.subscription is None or payment.delivery != "claim":
        return None
    sub: Row = payment.subscription
    if sub.get("owner_id") != person or sub.get("kind") not in _KINDS:
        return None
    return sub


def _eligible_runners(c: Connection, owner: str, model: str, subs: list[Row]) -> list[tuple[Any, Row]]:
    person_id = owner.removeprefix("human:")
    exit_id = _configured_exit_id(c, person_id)
    runners = _owned_runners(c, person_id, exit_id)
    if not runners:
        return []
    eligible = [
        (runner, sub) for runner in runners if (sub := _resolve_for_runner(c, owner, model, runner, subs)) is not None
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
    """Online runner IDs owned by `person` (`'human:<id>'`) eligible for a direct Claude plan turn."""
    owner = _live_person(c, person)
    if not owner or not _valid_model(model):
        return []
    subs = _personal_plans(c, owner)
    if not subs:
        return []
    return [str(runner["id"]) for runner, _ in _eligible_runners(c, owner, model, subs)]


def turn_subscription(c: Connection, vault: Any, person: str, model: str, runner_id: str) -> dict[str, Any] | None:
    """Strictly recheck eligibility and return `model_subscriptions._lease_value` for one direct Claude turn."""
    if vault is None or getattr(vault, "cipher", None) is None or not isinstance(runner_id, str) or not runner_id:
        return None
    owner = _live_person(c, person)
    if not owner or not _valid_model(model):
        return None
    subs = _personal_plans(c, owner)
    if not subs:
        return None
    match = next(((r, s) for r, s in _eligible_runners(c, owner, model, subs) if r["id"] == runner_id), None)
    if match is None:
        return None
    runner, sub = match
    route = plan_exits.for_turn(c, sub, runner["id"])
    if route is not None and route.runner_id != runner["id"]:
        return None
    given: Row = {
        "runtime": _RUNTIME,
        "exit_generation": route.generation if route else None,
        "capabilities": runner["capabilities"],
        "readiness": runner["readiness"],
    }
    leased: dict[str, Any] | None = MS._lease_value(c, vault, given, sub, "claim")
    return leased
