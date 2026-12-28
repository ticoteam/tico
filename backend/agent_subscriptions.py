# pyright: strict
"""Paid by selections and the payer for the next turn."""

import re
import threading
import time
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from sqlite3 import Connection
from typing import Any, Literal

from pydantic import Field, model_validator

from . import claude_login, gateway_connection, holds, login_holds, plan_exits, providers, read_cache, row_clock
from . import hubdb
from . import model_subscriptions as model_subs
from .auth import Identity
from .models import ID, Contract
from .store import Problem, encode

MS: Any = model_subs
H: Any = hubdb
RC: Any = read_cache
CLOCK: Any = row_clock
GATEWAY: Any = gateway_connection
PROVIDERS: Any = providers
Row = dict[str, Any]
Window = tuple[str, str, float, datetime, datetime]
HOLD: Any = login_holds
CAPABILITY = "attempt_credentials_v1"
# Written as the model_subscriptions_plan_pool index's own condition is, so the pool read can use it (INDEXED BY).
POOL_KINDS_SQL = ",".join(f"'{kind}'" for kind in MS.POOL_KINDS)


class Pick(Contract):
    kind: Literal["pool", "plan", "key"]
    person: str = Field(default="", max_length=120)
    subscription_id: ID | Literal[""] = ""

    @model_validator(mode="after")
    def target(self) -> "Pick":
        if self.kind == "pool":
            if not self.person.strip() or self.subscription_id:
                raise ValueError("Choose a person for the pool")
        elif not self.subscription_id or self.person:
            raise ValueError("Choose one plan or key")
        return self


class ChangePicks(Contract):
    subscriptions: dict[str, Pick | None] = Field(max_length=len(MS.RUNTIMES))


def can_edit(c: Connection, auth: Any, who: Identity, bot: str) -> bool:
    return not who.support and auth.bot_manager(c, who, bot)


def can_assign(auth: Any, who: Identity, person: str) -> bool:
    return not who.support and (person == who.actor or MS._may_manage(auth, who))


# A pick on a retired runtime (`musecode`) is not read: no turn runs there, and the Paid by list has no line for it.
PICKS = (
    "SELECT bot,runtime,kind,person,subscription_id,set_by,updated_at "
    f"FROM agent_subscriptions WHERE bot=? AND runtime IN ({MS.KNOWN_RUNTIMES_SQL}) ORDER BY runtime"
)


def picks(c: Connection, bot: str) -> dict[str, Row]:
    return {r["runtime"]: dict(r) for r in RC.rows(c, PICKS, (bot,))}


def prime_picks(c: Connection, bots: list[str]) -> None:
    """Seed `picks` for these agents, one query for all."""
    for part in H.chunks(sorted(set(bots))):
        found: dict[str, list[Any]] = {bot: [] for bot in part}
        for row in c.execute(PICKS.replace("bot=?", f"bot IN ({','.join('?' * len(part))})", 1), part):
            found[row["bot"]].append(row)
        RC.prime_rows(c, PICKS, {(bot,): rows for bot, rows in found.items()})


def wait_fixer(c: Connection, runner: Any, pick: Row, payment: "Payment") -> str:
    owner = runner["owner_id"] if payment.update else pick["person"]
    return f"{MS._name_of(c, owner)} or an admin" if owner else "An admin"


def loaded_picks(c: Connection, bot: str, loads: Any = None) -> dict[str, Row]:
    snapshot = loads.payers if loads is not None else None
    if snapshot is not None and bot in snapshot.picks:
        return snapshot.picks[bot]
    return picks(c, bot)


def seed_owner_pool(c: Connection, bot: str, owner: str | None, actor: str, now: str) -> None:
    """Start a newly created agent on its human owner's pool."""
    try:
        person = MS.owner_of(c, owner)
    except Problem:
        return
    tools = {
        MS.KINDS[kind]["runtime"]
        for (kind,) in c.execute(
            "SELECT DISTINCT s.kind FROM model_subscriptions s LEFT JOIN credentials v ON v.id=s.credential_id "
            "WHERE s.owner_id=? AND s.status<>'needs_reconnect' AND (v.source IS NULL OR v.source NOT LIKE 'computer:%')",
            (person,),
        )
        if MS.owned(kind)
    }
    c.executemany(
        "INSERT INTO agent_subscriptions(bot,runtime,kind,person,set_by,updated_at) VALUES(?,?,'pool',?,?,?)",
        [(bot, runtime, person, actor, now) for runtime in sorted(tools)],
    )


def plan_runtimes() -> set[str]:
    return {spec["runtime"] for spec in MS.KINDS.values() if spec["billing"] == "subscription"}


def _own(c: Connection, auth: Any, who: Identity, had: Row) -> None:
    """A person who picks the payer Tico had already started the agent on (first_payer.py) makes it their own choice."""
    if had["set_by"] != H.TICO_ACTOR or not can_assign(auth, who, had["person"]):
        return
    c.execute(
        "UPDATE agent_subscriptions SET set_by=? WHERE bot=? AND runtime=?", (who.actor, had["bot"], had["runtime"])
    )
    H.event(c, who.actor, "agent_subscription.changed", had["bot"], {"runtime": had["runtime"], "kind": had["kind"]})


def save(c: Connection, auth: Any, who: Identity, bot: str, changes: dict[str, Pick | None]) -> dict[str, Row]:
    """Patch only the supplied tools, with permission checked on each changed payer."""
    MS._reader(who)
    if not can_edit(c, auth, who, bot):
        raise Problem("forbidden", "You may change Paid by only for agents you manage", 403)
    current = picks(c, bot)
    for runtime, pick in changes.items():
        if pick is None:
            # Clearing works for a retired runtime's pick too, which `picks` no longer reads.
            if c.execute("DELETE FROM agent_subscriptions WHERE bot=? AND runtime=?", (bot, runtime)).rowcount:
                H.event(c, who.actor, "agent_subscription.cleared", bot, {"runtime": runtime})
            continue
        if runtime not in MS.RUNTIMES:
            raise Problem("wrong_runtime", "Choose a supported AI tool", 422)
        had = current.get(runtime)
        if pick.kind == "pool":
            if runtime not in plan_runtimes():
                raise Problem("wrong_runtime", "This AI tool has no plans", 422)
            pid = H.actor_id(pick.person.strip())
            person = (
                "human:" + pid if pid and (":" not in pick.person or pick.person.strip().startswith("human:")) else ""
            )
            if had and had["kind"] == "pool" and had["person"] == person:
                _own(c, auth, who, had)
                continue
            person = MS.owner_of(c, pick.person)
        else:
            if had and had["kind"] == pick.kind and had["subscription_id"] == pick.subscription_id:
                _own(c, auth, who, had)
                continue
            sub = MS.row(c, pick.subscription_id)
            if not sub:
                raise Problem("not_found", "Provider not found", 404)
            if not portable(c, sub):
                raise Problem("computer_local", "This key belongs to its computer", 422)
            spec = MS.KINDS[sub["kind"]]
            if spec["runtime"] != runtime or pick.kind != ("plan" if spec["billing"] == "subscription" else "key"):
                raise Problem("wrong_runtime", "Choose a provider of that kind for this AI tool", 422)
            person = sub["owner_id"]
            if person:
                person = MS.owner_of(c, person)
        if not can_assign(auth, who, person):
            raise Problem("forbidden", "Only the pool's owner or an admin can assign it or one of its providers", 403)
        c.execute(
            "INSERT INTO agent_subscriptions(bot,runtime,kind,person,subscription_id,set_by,updated_at) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(bot,runtime) DO UPDATE SET kind=excluded.kind,person=excluded.person,"
            "subscription_id=excluded.subscription_id,set_by=excluded.set_by,updated_at=excluded.updated_at,parent_grant=NULL",
            (bot, runtime, pick.kind, person, pick.subscription_id, who.actor, H.now()),
        )
        H.event(c, who.actor, "agent_subscription.changed", bot, {"runtime": runtime, "kind": pick.kind})
    return picks(c, bot)


def exact(c: Connection, sid: str) -> list[tuple[str, str]]:
    return [
        (r[0], r[1])
        for r in c.execute(
            "SELECT bot,runtime FROM agent_subscriptions WHERE subscription_id=? AND subscription_id<>'' ORDER BY bot,runtime",
            (sid,),
        )
    ]


def for_removal(c: Connection, sub: Row) -> list[tuple[str, str]]:
    sid, owner = sub["id"], sub["owner_id"]
    spec = MS.KINDS.get(sub["kind"]) or {}  # a retired kind (`meta_key`) has exact picks only
    affected = exact(c, sid)
    if owner and spec.get("billing") == "subscription":
        siblings = [
            k for k, v in MS.KINDS.items() if v["runtime"] == spec["runtime"] and v["billing"] == "subscription"
        ]
        if not c.execute(
            f"SELECT 1 FROM model_subscriptions WHERE owner_id=? AND id<>? AND kind IN ({','.join('?' * len(siblings))})",
            (owner, sid, *siblings),
        ).fetchone():
            affected += [
                (r[0], r[1])
                for r in c.execute(
                    "SELECT bot,runtime FROM agent_subscriptions WHERE kind='pool' AND person=? AND runtime=?",
                    (owner, spec["runtime"]),
                )
            ]
    return sorted(affected)


def for_removal_map(c: Connection, subs: Sequence[Row]) -> dict[str, list[tuple[str, str]]]:
    """{provider id: `for_removal`} for these providers, in three reads at most however many there are."""
    affected: dict[str, list[tuple[str, str]]] = {sub["id"]: [] for sub in subs}
    if not affected:
        return affected
    among = "IN (SELECT value FROM json_each(?))"
    for r in c.execute(
        "SELECT subscription_id,bot,runtime FROM agent_subscriptions "
        f"WHERE subscription_id<>'' AND subscription_id {among}",
        (encode(list(affected)),),
    ):
        affected[r[0]].append((r[1], r[2]))
    runtimes: dict[str, str] = {kind: MS.KINDS[kind]["runtime"] for kind in MS.POOL_KINDS}
    pools = {s["id"]: (s["owner_id"], runtimes[s["kind"]]) for s in subs if s["owner_id"] and s["kind"] in runtimes}
    if pools:
        # Every plan of these owners, not only `subs`: a list leaves some out, and each still keeps its pool going.
        plans: dict[tuple[str, str], set[str]] = {}
        owners = encode(sorted({owner for owner, _ in pools.values()}))
        for r in c.execute(f"SELECT id,owner_id,kind FROM model_subscriptions WHERE owner_id {among}", (owners,)):
            if r[2] in runtimes:
                plans.setdefault((r[1], runtimes[r[2]]), set()).add(r[0])
        pools = {sid: pool for sid, pool in pools.items() if not plans.get(pool, set()) - {sid}}
    if pools:
        picked: dict[tuple[str, str], list[tuple[str, str]]] = {}
        owners = encode(sorted({owner for owner, _ in pools.values()}))
        for r in c.execute(
            f"SELECT person,runtime,bot FROM agent_subscriptions WHERE kind='pool' AND person<>'' AND person {among}",
            (owners,),
        ):
            picked.setdefault((r[0], r[1]), []).append((r[2], r[1]))
        for sid, pool in pools.items():
            affected[sid] += picked.get(pool, [])
    return {sid: sorted(picks) for sid, picks in affected.items()}


def unset_removed(c: Connection, actor: str, affected: list[tuple[str, str]]) -> None:
    c.executemany("DELETE FROM agent_subscriptions WHERE bot=? AND runtime=?", affected)
    for bot, runtime in affected:
        H.event(c, actor, "agent_subscription.provider_removed", bot, {"runtime": runtime})


def revoke_parent(c: Connection, actor: str, grant: str) -> None:
    """Retire the converted choices that depended on this delegated grant."""
    from . import quarantine_stops

    for pick in c.execute(
        "DELETE FROM agent_subscriptions WHERE parent_grant=? RETURNING bot,runtime", (grant,)
    ).fetchall():
        H.event(c, actor, "agent_subscription.provider_removed", pick["bot"], {"runtime": pick["runtime"]})
    for attempt in c.execute(
        "SELECT DISTINCT a.* FROM attempts a JOIN attempt_subscriptions s ON s.attempt_id=a.id "
        "WHERE s.parent_grant=? AND a.state IN ('leased','running') AND a.stop_requested_at IS NULL",
        (grant,),
    ).fetchall():
        quarantine_stops.restart(c, attempt, "The model key grant was revoked")


@dataclass(frozen=True)
class Payment:
    subscription: Row | None
    reason: str = ""
    until: datetime | None = None
    update: bool = False
    held_subscription: str = ""
    delivery: Literal["claim", "model_exit"] = "claim"
    exit_computer: Any = None
    # The plan's name when its usage limit holds it: until it resets at `until` (the chat says so,
    # backend/wait_reasons.py), or with no `until` while one turn checks it after the reset.
    limited: str = ""
    # True when every readable plan is at its max_live_turns limit (waits for a running turn to finish).
    full: bool = False
    # True while its sign-in is being refreshed, which takes seconds.
    refreshing: bool = False

    def wait_text(self, auth: Any, who: Any) -> str:
        return plan_exits.waiting(self.exit_computer, auth, who) if self.exit_computer else self.reason


def portable(c: Connection, sub: Row) -> bool:
    return not c.execute(
        "SELECT 1 FROM credentials WHERE id=? AND source LIKE 'computer:%'", (sub["credential_id"],)
    ).fetchone()


def _known(loads: Any) -> Callable[[], Any]:
    try:
        return weakref.ref(loads)
    except TypeError:  # a plain stand-in for a Loads (SimpleNamespace) takes none, and holds no Inputs to cycle with
        return lambda: loads


@dataclass
class Inputs:
    picks: dict[str, dict[str, Row]]
    candidates: dict[tuple[str, str], list[Row]]
    parked: set[tuple[str, str]] = field(default_factory=set)
    reconnecting: set[tuple[str, str]] = field(default_factory=set)
    # Each provider's answers in `resolve` (available, probing, its usage windows), asked once however many agents
    # pick it: 181 agents on one pool asked each member's once per agent. Kept while the connection writes nothing.
    memo: dict[Any, Any] = field(default_factory=dict, repr=False, compare=False)
    # The answers asked with one Loads, by its id. A Loads holds this object (`payers`), so it is known here by a weak
    # reference: a cycle would keep every row of both until the cyclic collector ran, with all threads stopped.
    memo_loads: dict[int, tuple[Callable[[], Any], dict[Any, Any]]] = field(
        default_factory=dict, repr=False, compare=False
    )
    memo_changes: int = field(default=-1, repr=False, compare=False)

    def remembered(self, c: Connection, key: Any, ask: Any, *args: Any, loads: Any = None) -> Any:
        """`ask(*args)`, once per `(key, loads)` until `c` writes anything."""
        if self.memo_changes != c.total_changes:
            self.memo.clear()
            self.memo_loads.clear()
            self.memo_changes = c.total_changes
        memo = self.memo
        if loads is not None:
            kept = self.memo_loads.get(id(loads))
            if kept is None or kept[0]() is not loads:  # a new object can take the id of one that is gone
                kept = self.memo_loads[id(loads)] = (_known(loads), {})
            memo = kept[1]
        if key not in memo:
            memo[key] = ask(*args)
        return memo[key]


def prime(c: Connection, bots: list[str]) -> None:
    """Share payer inputs across readiness views in this snapshot."""
    values = RC.cache(c)
    if values is None:
        return
    bots = [bot for bot in bots if ("agent_subscriptions.inputs", bot) not in values]
    snapshot = read(c, bots)
    for bot in bots:
        values[("agent_subscriptions.inputs", bot)] = snapshot
    logins = {
        HOLD._login("", HOLD.subscription_login(sub["id"]), runtime)
        for (_, runtime), candidates in snapshot.candidates.items()
        for sub in candidates
    }
    holds.prime(c, holds.LOGIN_LIMIT, "login", logins)


def read(c: Connection, bots: list[str], job: str | None = None, *, count_live: bool = True) -> Inputs:
    """Read the selected agents, providers and their usage together for one claim snapshot.

    Each provider is read once however many agents pick it: a person's pool is picked by most of a team's agents, and
    joining the providers to every (agent, pool member) pair read each wide provider row once per agent (181 agents on
    one pool took 0.6 s a read). Each candidate is its own dict, the provider's columns beside the pick's. Without
    `count_live` it carries no `live_turns` (`_providers`)."""
    result = Inputs({bot: {} for bot in bots}, {})
    reconnect_owners: dict[tuple[str, str], str] = {}
    for batch in H.chunks(bots):
        marks = ",".join("?" for _ in batch)
        for row in c.execute(
            "SELECT p.*,s.owner_id AS reconnect_owner,s.kind AS reconnect_kind FROM agent_subscriptions p "
            "LEFT JOIN model_subscriptions s ON s.id=p.subscription_id AND s.status='needs_reconnect' "
            "AND p.kind='plan' AND p.parent_grant IS NULL "
            f"WHERE p.bot IN ({marks}) AND p.runtime IN ({MS.KNOWN_RUNTIMES_SQL})",
            batch,
        ):
            pick = dict(row)
            owner, kind = pick.pop("reconnect_owner"), pick.pop("reconnect_kind")
            if kind in MS.POOL_KINDS and MS.KINDS[kind]["runtime"] == pick["runtime"]:
                reconnect_owners[(pick["bot"], pick["runtime"])] = owner
            result.picks[pick["bot"]][pick["runtime"]] = pick
    chosen = [pick for bot in bots for pick in result.picks[bot].values()]
    if not chosen:
        return result
    people = {p["person"] for p in chosen if p["kind"] == "pool"} | set(reconnect_owners.values())
    members = _pool_members(c, people)
    for pick in chosen:
        if (
            pick["kind"] == "pool"
            and pick["parent_grant"] is None
            and any(
                status == "needs_reconnect" and MS.KINDS[kind]["runtime"] == pick["runtime"]
                for _, kind, status in members.get(pick["person"], ())
            )
        ):
            reconnect_owners[(pick["bot"], pick["runtime"])] = pick["person"]
    if reconnect_owners and "" not in people:
        members.update(_pool_members(c, {""}))

    selected: dict[tuple[str, str], list[str]] = {}
    for pick in chosen:
        key = (pick["bot"], pick["runtime"])
        person = pick["person"]
        if pick["kind"] == "pool":
            ids = [sid for sid, _, _ in members.get(person, ())]
        else:
            ids = [pick["subscription_id"]]
        if key in reconnect_owners:
            # Personal plans belong to their pool, while legacy plans without an owner are shared.
            owner = reconnect_owners[key]
            spares = [
                sid
                for pool_owner in dict.fromkeys((owner, ""))
                for sid, kind, status in members.get(pool_owner, ())
                if status != "needs_reconnect" and MS.KINDS[kind]["runtime"] == pick["runtime"]
            ]
            ids = list(dict.fromkeys([*ids, *spares]))
        selected[key] = ids
    result.reconnecting.update(reconnect_owners)
    subs = _providers(c, sorted({sid for ids in selected.values() for sid in ids}), count_live=count_live)
    grants = _grants(c, [p for p in chosen if p["parent_grant"] is not None])
    for pick in chosen:
        ids = selected[(pick["bot"], pick["runtime"])]
        parent = pick["parent_grant"]
        for sid in ids:
            sub = subs.get(sid)
            if sub is None:
                continue
            # The delegated grant must still stand, for this provider's credential and the agent's owner.
            if parent is not None and (
                sub["credential_id"] is None or grants.get((pick["bot"], pick["runtime"])) != sub["credential_id"]
            ):
                continue
            candidate: Row = {"bot": pick["bot"], "runtime": pick["runtime"], "payer_parent": parent}
            candidate.update(sub)
            result.candidates.setdefault((pick["bot"], pick["runtime"]), []).append(candidate)
    for batch in H.chunks(bots):
        if any(
            row["kind"] == "claude_login" for bot in batch for row in result.candidates.get((bot, "claude"), [])
        ) or (
            plan_exits.enabled(c)
            and any(
                row["kind"] == plan_exits.CODEX_KIND
                for bot in batch
                for row in result.candidates.get((bot, "codex"), [])
            )
        ):
            result.parked.update(claude_login.paid_parks(c, batch, job))
    return result


def _pool_members(c: Connection, people: set[str]) -> dict[str, list[tuple[str, str, str]]]:
    """{person: (id, kind, status) for each plan}, in the model_subscriptions_plan_pool index's order."""
    found: dict[str, list[tuple[str, str, str]]] = {}
    for batch in H.chunks(sorted(people)):
        for owner, sid, kind, status in c.execute(
            "SELECT owner_id,id,kind,status FROM model_subscriptions INDEXED BY model_subscriptions_plan_pool "
            f"WHERE owner_id IN ({','.join('?' * len(batch))}) AND kind IN ({POOL_KINDS_SQL}) ORDER BY owner_id,kind,id",
            batch,
        ):
            found.setdefault(owner, []).append((sid, kind, status))
    return found


@dataclass
class _LiveHold:
    subscription_id: str
    runner_id: str
    expires_at: float
    clock: Callable[[], float]


@dataclass
class _StoreHolds:
    by_job: dict[str, _LiveHold] = field(default_factory=dict)
    by_sub: dict[str, set[str]] = field(default_factory=dict)


_LIVE_HOLDS_LOCK = threading.Lock()
_LIVE_HOLDS: dict[object, _StoreHolds] = {}
_FINALIZED_STORES: weakref.WeakSet[Any] = weakref.WeakSet()
_MAX_LIVE_HOLDS_PER_STORE = 256


def _prune_sub_locked(bucket: _StoreHolds, sid: str) -> int:
    jids = bucket.by_sub.get(sid)
    if not jids:
        return 0
    expired = [jid for jid in jids if (h := bucket.by_job.get(jid)) is None or h.clock() >= h.expires_at]
    for jid in expired:
        jids.discard(jid)
        bucket.by_job.pop(jid, None)
    if not jids:
        bucket.by_sub.pop(sid, None)
        return 0
    return len(jids)


def _prune_store_locked(bucket: _StoreHolds) -> None:
    for jid, hold in list(bucket.by_job.items()):
        if hold.clock() >= hold.expires_at:
            bucket.by_job.pop(jid, None)
            jids = bucket.by_sub.get(hold.subscription_id)
            if jids is not None:
                jids.discard(jid)
                if not jids:
                    bucket.by_sub.pop(hold.subscription_id, None)


def hold_live_turn(
    store: Any,
    subscription_id: str,
    job_id: str,
    *,
    runner_id: str,
    ttl: float,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Reserve one bounded, expiring in-memory live-turn hold for a claimed rewrite job."""
    token = getattr(store, "token", None)
    if token is None or not subscription_id or not job_id or not runner_id or ttl <= 0:
        return False
    expires_at = clock() + ttl
    with _LIVE_HOLDS_LOCK:
        bucket = _LIVE_HOLDS.get(token)
        if bucket is None:
            bucket = _StoreHolds()
            _LIVE_HOLDS[token] = bucket
        else:
            _prune_store_locked(bucket)
        if job_id not in bucket.by_job and len(bucket.by_job) >= _MAX_LIVE_HOLDS_PER_STORE:
            if not bucket.by_job:
                _LIVE_HOLDS.pop(token, None)
            return False
        prev = bucket.by_job.get(job_id)
        if prev is not None:
            old_jids = bucket.by_sub.get(prev.subscription_id)
            if old_jids is not None:
                old_jids.discard(job_id)
                if not old_jids:
                    bucket.by_sub.pop(prev.subscription_id, None)
        bucket.by_job[job_id] = _LiveHold(subscription_id, runner_id, expires_at, clock)
        bucket.by_sub.setdefault(subscription_id, set()).add(job_id)
        try:
            if store not in _FINALIZED_STORES:
                _FINALIZED_STORES.add(store)
                weakref.finalize(store, clear_live_turns, token)
        except TypeError:
            pass
    return True


def release_live_turn(store_token: object | None, job_id: str, *, runner_id: str | None = None) -> bool:
    """Release an in-memory live-turn hold bound to `job_id` (and `runner_id` when given)."""
    if store_token is None or not job_id:
        return False
    with _LIVE_HOLDS_LOCK:
        bucket = _LIVE_HOLDS.get(store_token)
        if bucket is None:
            return False
        hold = bucket.by_job.get(job_id)
        if hold is None:
            return False
        if runner_id is not None and hold.runner_id != runner_id:
            return False
        bucket.by_job.pop(job_id, None)
        jids = bucket.by_sub.get(hold.subscription_id)
        if jids is not None:
            jids.discard(job_id)
            if not jids:
                bucket.by_sub.pop(hold.subscription_id, None)
        if not bucket.by_job:
            _LIVE_HOLDS.pop(store_token, None)
        return True


def clear_live_turns(store_token: object | None = None) -> None:
    """Clear in-memory live-turn holds for one store token or all stores."""
    with _LIVE_HOLDS_LOCK:
        if store_token is None:
            _LIVE_HOLDS.clear()
        else:
            _LIVE_HOLDS.pop(store_token, None)


def live_turns(c: Connection, subscription_ids: list[str], *, exclude: str | None = None) -> dict[str, int]:
    """{subscription_id: turns holding a place} across the team, excluding shell sign-ins. Parked managed starts (no
    unexpired start_until) and expired leases do not count; active in-memory rewrite holds for the same store do.
    A read snapshot counts each subscription's attempts once; the holds are not in the snapshot, so each call adds them."""
    if not subscription_ids:
        return {}
    now = H.now()
    found: dict[str, int] = {}
    counted: dict[str, int] | None = None
    if exclude is None and not CLOCK._written(c) and (values := RC.cache(c)) is not None:
        counted = values.setdefault("agent_subscriptions.live_turns", {})
    for batch in H.chunks([sid for sid in subscription_ids if counted is None or sid not in counted]):
        marks = ",".join("?" * len(batch))
        exclude_sql = "AND a.id<>? " if exclude is not None else ""
        params: tuple[Any, ...] = (now, now, *([exclude] if exclude is not None else []), *batch)
        for sid, turns in c.execute(
            "SELECT s.subscription_id,count(*) FROM attempts a INDEXED BY attempts_live_lease "
            "CROSS JOIN attempt_subscriptions s ON s.attempt_id=a.id "
            "LEFT JOIN start_places p ON p.attempt_id=a.id "
            "WHERE a.state IN ('leased','running') AND s.delivery<>'shell' "
            "AND (a.state='running' OR (a.lease_until>? AND (p.start_until>? OR p.attempt_id IS NULL OR p.managed=0))) "
            f"{exclude_sql}"
            f"AND coalesce(a.handed_runtime,s.runtime)=s.runtime AND s.subscription_id IN ({marks}) "
            "GROUP BY s.subscription_id",
            params,
        ):
            found[sid] = turns
        if counted is not None:
            counted.update({sid: found.get(sid, 0) for sid in batch})
    if counted is not None:
        found = {sid: turns for sid in subscription_ids if (turns := counted[sid])}
    token = getattr(c, "store_token", None)
    if token is not None:
        with _LIVE_HOLDS_LOCK:
            bucket = _LIVE_HOLDS.get(token)
            if bucket is not None:
                for sid in set(subscription_ids):
                    extra = _prune_sub_locked(bucket, sid)
                    if extra:
                        found[sid] = found.get(sid, 0) + extra
                if not bucket.by_job:
                    _LIVE_HOLDS.pop(token, None)
    return found


def plan_at_limit(c: Connection, aid: str, handed_runtime: str | None) -> bool:
    """Whether `aid`'s bound owned plan already holds at least `max_live_turns` other active turns.

    Only per-turn deliveries (`claim`, `model_exit`) enforce the limit.
    During `claim`, `start_places.admit` runs before `attempt_subscriptions` is written (the claim just checked
    `for_runner`), so no row exists yet and this returns False.
    """
    row = c.execute(
        "SELECT s.subscription_id,m.kind,m.max_live_turns FROM attempt_subscriptions s "
        "JOIN model_subscriptions m ON m.id=s.subscription_id "
        "WHERE s.attempt_id=? AND s.delivery IN ('claim','model_exit') "
        "AND coalesce(?,s.runtime)=s.runtime",
        (aid, handed_runtime),
    ).fetchone()
    if not row or not MS.owned(row["kind"]):
        return False
    return live_turns(c, [row["subscription_id"]], exclude=aid).get(row["subscription_id"], 0) >= row["max_live_turns"]


def _providers(c: Connection, ids: list[str], *, count_live: bool = True) -> dict[str, Row]:
    """{id: provider} for the payable providers among `ids`: not a computer's own key, and with a value to hand out.
    Each carries its plan usage (`payer_usage`) and its live turns across the team (`live_turns`),
    a key left out when not `count_live`: a reader that needs the count then fails instead of reading it as none."""
    from .subscription_refresh import PLAN_PREFIX

    found: dict[str, Row] = {}
    for batch in H.chunks(ids):
        marks = ",".join("?" * len(batch))
        live = live_turns(c, batch) if count_live else {}
        for row in c.execute(
            f"SELECT s.*,m.value AS payer_usage FROM {MS.SUBS} s "
            "LEFT JOIN credentials v ON v.id=s.credential_id LEFT JOIN registry_metadata m ON m.key=?||s.id "
            f"WHERE s.id IN ({marks}) AND (v.source IS NULL OR v.source NOT LIKE 'computer:%') "
            "AND ((s.credential_id IS NULL AND s.sealed<>'') OR v.ciphertext IS NOT NULL)",
            (PLAN_PREFIX, *batch),
        ):
            sub = dict(row)
            if count_live:
                sub["live_turns"] = live.get(sub["id"], 0)
            found[sub["id"]] = sub
    return found


def _grants(c: Connection, picks: list[Row]) -> dict[tuple[str, str], str]:
    """{(bot, runtime): the credential its delegated grant gives} for each pick whose grant stands: not revoked, and
    given to the agent's owner."""
    found: dict[tuple[str, str], str] = {}
    for batch in H.chunks(sorted({p["bot"] for p in picks})):
        for bot, runtime, credential in c.execute(
            "SELECT p.bot,p.runtime,parent.credential_id FROM agent_subscriptions p "
            "JOIN credential_grants parent ON parent.id=p.parent_grant LEFT JOIN bot_config bc ON bc.bot=p.bot "
            f"WHERE p.bot IN ({','.join('?' * len(batch))}) AND parent.revoked_at IS NULL "
            "AND parent.subject='human:'||bc.owner_id",
            batch,
        ):
            found[(bot, runtime)] = credential
    return found


def _matches_model(label: str, model: str) -> bool:
    named = re.findall(r"[a-z]+|\d+", label.lower().removeprefix("claude"))
    running = re.findall(r"[a-z]+|\d+", model.lower().removeprefix("claude"))
    # A provider can report a family-wide window, such as "Sonnet", or name one version in that family.
    return bool(named) and running[: len(named)] == named


def _windows(c: Connection, sub: Row, runtime: str) -> list[Window]:
    """The plan's usage windows, from its reading (`payer_usage`) as `_providers` read it."""
    windows: list[Window] = []
    MS._plan_usage(c, sub, runtime, MS.payer_usage_context(sub), windows=windows)
    return windows


def _usage(windows: list[Window], model: str) -> tuple[datetime | None, datetime | None]:
    """The next reset among `windows` that apply to `model`, and the reset of one at its limit (it blocks until then)."""
    now = datetime.now(timezone.utc)
    latest: dict[tuple[str, str], Window] = {}
    for window, label, used, reset, reported in windows:
        key = (window, label.casefold())
        if key not in latest or latest[key][4] <= reported:
            latest[key] = (window, label, used, reset, reported)
    relevant = [
        (used, reset)
        for window, label, used, reset, _ in latest.values()
        if reset > now and (window != "model" or _matches_model(label, model))
    ]
    next_reset = min((reset for _, reset in relevant), default=None)
    blocked = max((reset for used, reset in relevant if used >= 99.5), default=None)
    return next_reset, blocked


def resolve(
    c: Connection,
    bot: str,
    runtime: str,
    model: str,
    *,
    loads: Any = None,
    job: str | None = None,
    inputs: Inputs | None = None,
    exclude: str = "",
    enforce_live_limit: bool = True,
    runner: Any = None,
) -> Payment | None:
    """None means unset. A choice without a payable subscription must wait."""
    snapshot = inputs if inputs is not None else (loads.payers if loads is not None else None)
    if snapshot is None and job is None and (values := RC.cache(c)) is not None:
        # A page primed every bot's inputs in this snapshot (prime); parked sign-ins are read per job, so only without one.
        snapshot = values.get(("agent_subscriptions.inputs", bot))
    if snapshot is None or bot not in snapshot.picks:
        snapshot = read(c, [bot], job, count_live=enforce_live_limit)
    pick = snapshot.picks[bot].get(runtime)
    if pick is None:
        return None
    pool = pick["kind"] == "pool"
    reconnecting = (bot, runtime) in snapshot.reconnecting

    def payer_label() -> str:
        if pool:
            return f"{MS._name_of(c, pick['person'])}'s pool"
        return str(rows[0]["name"]) if rows and rows[0]["id"] == pick["subscription_id"] else "Paid by"

    rows = snapshot.candidates.get((bot, runtime), [])
    catalog = PROVIDERS.MODEL_BY_ID.get(model)
    if GATEWAY.is_tico(model) or (catalog and not PROVIDERS.serves(PROVIDERS.runtime_provider(runtime), catalog)):
        return Payment(None, f"{payer_label()}: choose a model this provider can run")
    if not rows:
        return Payment(None, f"{payer_label()}: no provider for {MS.RUNTIME_LABELS.get(runtime, runtime)}")
    eligible: list[tuple[bool, datetime, str, str, Row]] = []
    full: list[tuple[bool, datetime, str, str, Row]] = []
    resets: list[tuple[datetime, str]] = []
    probing = refreshing = False
    for sub in rows:
        if sub["id"] == exclude or sub["status"] == "needs_reconnect" or MS.KINDS[sub["kind"]]["runtime"] != runtime:
            continue
        sid = sub["id"]
        # Every candidate of one provider is the same provider row beside a different pick: its answers are shared.
        if not snapshot.remembered(c, ("available", sid, runtime), MS.available, c, sub, runtime, loads, loads=loads):
            end = H.parse_ts(
                snapshot.remembered(c, ("hold_end", sid, runtime), MS._hold_end, c, sid, runtime, loads, loads=loads)
            )
            if end and end > H.parse_ts(H.now()):
                resets.append((end, sid))
            continue
        if (job, sid) in snapshot.parked:
            refreshing = True
            continue
        if (
            snapshot.remembered(
                c,
                ("holding", sid, runtime, job),
                HOLD.holding,
                c,
                "",
                HOLD.subscription_login(sid),
                runtime,
                job,
                None,
                loads,
                loads=loads,
            )
            == "probing"
        ):
            probing = True
            continue
        if pool or reconnecting:
            windows = snapshot.remembered(c, ("windows", sid, runtime), _windows, c, sub, runtime)
            next_reset, blocked = _usage(windows, model)
        else:
            next_reset, blocked = None, None
        if blocked:
            resets.append((blocked, ""))
            continue
        rank = (
            reconnecting and not sub["owner_id"],
            next_reset or datetime.max.replace(tzinfo=timezone.utc),
            sub["created_at"],
            sub["id"],
            sub,
        )
        if enforce_live_limit and MS.owned(sub["kind"]) and sub["live_turns"] >= sub["max_live_turns"]:
            full.append(rank)
        else:
            eligible.append(rank)
    cannot_deliver = None
    for entry in sorted(eligible, key=lambda entry: entry[:4]):
        sub = entry[-1]
        if MS.payer_readable(c, sub):
            payment = Payment(sub) if runner is None else _runner_payment(c, runner, runtime, Payment(sub))
            if payment.subscription or not reconnecting:
                return payment
            cannot_deliver = cannot_deliver or payment
    if cannot_deliver:
        return cannot_deliver
    readable_full = [
        entry[-1] for entry in sorted(full, key=lambda entry: entry[:4]) if MS.payer_readable(c, entry[-1])
    ]
    if readable_full:
        turns = sum(sub["live_turns"] for sub in readable_full)
        label = payer_label() if pool else readable_full[0]["name"]
        return Payment(
            None,
            f"{label} is running {turns} {'turn' if turns == 1 else 'turns'}; waits for one to finish",
            full=True,
        )
    if eligible or full:
        return Payment(None, MS.PAYER_UNAVAILABLE)
    if resets:
        reset, held = min(resets)
        hold: Row = HOLD.get(c, "", HOLD.subscription_login(held), runtime, loads) if held else {}
        when = MS._when(reset.isoformat())
        limited = ""
        if HOLD.payment(hold.get("error")):
            reason = f"payment past due, retry at {when}"
        elif HOLD.key_refused(hold.get("error")):
            reason = f"the provider refused this API key. Replace it in Settings > Providers, or retry at {when}"
        elif hold.get("capacity"):
            reason = f"busy until {when}"
        else:
            reason, limited = f"next reset {when}", payer_label()
        return Payment(None, f"{payer_label()}: {reason}", reset, held_subscription=held, limited=limited)
    if probing:
        return Payment(None, f"{payer_label()}: checking usage after the reset", limited=payer_label())
    if refreshing:
        return Payment(None, f"{payer_label()}: refreshing sign-in", refreshing=True)
    return Payment(None, f"{payer_label()}: no provider can sign in. Check Settings > Providers")


def for_runner(
    c: Connection,
    runner: Any,
    bot: str,
    config: Row,
    *,
    loads: Any = None,
    job: str | None = None,
    inputs: Inputs | None = None,
    enforce_live_limit: bool = True,
) -> Payment | None:
    """The next turn's payer, including whether this computer can carry it."""
    runtime = str(config.get("runtime") or "")
    snapshot = inputs if inputs is not None else (loads.payers if loads is not None else None)
    if snapshot is None and job is None and (values := RC.cache(c)) is not None:
        snapshot = values.get(("agent_subscriptions.inputs", bot))
    if snapshot is None or bot not in snapshot.picks:
        snapshot = read(c, [bot], job, count_live=enforce_live_limit)
    if runtime not in snapshot.picks[bot]:
        return None
    caps: list[str] = H._json(runner["capabilities"], []) or []
    # A turn's payer reaches it only as that turn's own credential (attempt_credentials_v1), whatever the plans' state.
    if CAPABILITY not in caps:
        return Payment(None, f"Update {runner['label'] or 'this computer'}", update=True)
    return resolve(
        c,
        bot,
        runtime,
        str(config.get("model") or ""),
        loads=loads,
        job=job,
        inputs=snapshot,
        enforce_live_limit=enforce_live_limit,
        runner=runner,
    )


def _runner_payment(c: Connection, runner: Any, runtime: str, payment: Payment) -> Payment:
    sub = payment.subscription
    assert sub is not None
    caps: list[str] = H._json(runner["capabilities"], []) or []
    if not MS.carries(sub["kind"], caps):
        return Payment(None, f"Update {runner['label'] or 'this computer'}", update=True)
    if MS.KINDS[sub["kind"]].get("capability") and not MS.cli_current(runner, runtime):
        # The CLI there is older than Tico runs a plan on.
        return Payment(
            None, f"Update {MS.RUNTIME_LABELS[runtime]} on {runner['label'] or 'this computer'}", update=True
        )
    route = plan_exits.for_turn(c, sub, runner["id"])
    if route and sub["kind"] == plan_exits.CODEX_KIND and not plan_exits.carries(runner, sub):
        return Payment(None, f"Update Codex and Tico on {runner['label'] or 'this computer'}", update=True)
    if route and route.runner_id != runner["id"]:
        if plan_exits.MODEL_CAPABILITY not in caps or not plan_exits.carries(runner, sub):
            return Payment(None, f"Update {runner['label'] or 'this computer'}", update=True)
        if not plan_exits.remotely_ready(c, sub, route):
            exit_computer = plan_exits.selected(c, sub)
            return Payment(None, plan_exits.waiting(exit_computer), exit_computer=exit_computer)
        return replace(payment, delivery="model_exit")
    if route is None and sub["kind"] == plan_exits.CODEX_KIND and plan_exits.selected(c, sub):
        from . import claude_login

        if claude_login.refresh_pending(c, sub["id"]):
            return Payment(None, f"{sub['name']}: refreshing sign-in", refreshing=True)
    return payment


def claim_entry(runtime: str, payment: Payment) -> Row:
    assert payment.subscription is not None
    return {
        "runtime": runtime,
        "subscription": payment.subscription,
        "delivery": payment.delivery,
    }


def provider_runners(c: Connection, sub: Row) -> set[str]:
    """Computers that can run a configured provider, including a plan waiting to be refreshed."""
    spec = MS.KINDS[sub["kind"]]
    rows = c.execute(
        "SELECT DISTINCT r.id,r.capabilities FROM agent_subscriptions p "
        "JOIN bots b ON b.id=p.bot AND b.state='active' JOIN assignments a ON a.bot=p.bot "
        "JOIN runners_with_state r ON r.id=a.runner_id AND r.revoked_at IS NULL "
        "LEFT JOIN credential_grants parent ON parent.id=p.parent_grant LEFT JOIN bot_config bc ON bc.bot=p.bot "
        "WHERE (p.parent_grant IS NULL OR (parent.id IS NOT NULL AND parent.revoked_at IS NULL "
        "AND parent.subject='human:'||bc.owner_id AND parent.credential_id=?)) AND p.runtime=? AND (p.subscription_id=? OR "
        "(?='subscription' AND p.kind='pool' AND p.person=?))",
        (sub["credential_id"], spec["runtime"], sub["id"], spec["billing"], sub["owner_id"]),
    )
    return {
        r["id"]
        for r in rows
        if CAPABILITY in (caps := H._json(r["capabilities"], []) or []) and MS.carries(sub["kind"], caps)
    }
