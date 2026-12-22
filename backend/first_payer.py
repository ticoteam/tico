"""What an agent starts on before anyone picks its Paid by (agent_subscriptions.py).

A new agent starts on its human owner's plans. On a self-hosted server with no Gateway and no computer signed in to the
tool, a plan or an API key saved in Tico is all there is, so the agents nobody picked a payer for start on that. The
built-in agents are there before the owner's first run connects a model; without this they would wait for a sign-in on
their computer with a working key already saved.

Such a row is Tico's own pick (`set_by` is TICO_ACTOR), not a person's: the agent still follows its owner's plans to
another tool (plan_models.py), and moves to the next key when its key is removed. A company key starts only agents whose
owner is an owner or admin, who could assign it themselves: a member's agent can run on the member's own computer."""

from sqlite3 import Connection
from typing import Any

from . import agent_subscriptions as paid_by
from . import hubdb, models_preset, providers, readiness
from . import model_subscriptions as model_subs
from .store import Problem

H: Any = hubdb
MS: Any = model_subs
PRESET: Any = models_preset
PROVIDERS: Any = providers
READY: Any = readiness
Row = dict[str, Any]
Affected = list[tuple[str, str]]


def _gateway(c: Connection, settings: Any) -> bool:
    return bool(PRESET.gateway_on(PROVIDERS.load(c, settings)))


def _signed_in(c: Connection, runtime: str) -> bool:
    """Whether a computer is signed in to the tool itself. A sign-in it could not check may be a good one, so it counts."""
    for (document,) in c.execute("SELECT readiness FROM runners_with_state WHERE revoked_at IS NULL"):
        login = READY.computer_login(READY.local_sign_ins(H._json(document, {}) or {}), runtime)
        if (login.get("authenticated") or "missing") not in ("missing", "rejected"):
            return True
    return False


def nothing_pays(c: Connection, settings: Any, runtime: str) -> bool:
    """Whether an agent with Paid by unset has nothing to run `runtime` on."""
    return not _gateway(c, settings) and not _signed_in(c, runtime)


def _cleared(c: Connection, bot: str, runtime: str) -> bool:
    """Whether a person had the last word on the agent's payer for this tool: they cleared it, or the provider they
    picked is gone. Tico picks nothing in its place."""
    last = c.execute(
        "SELECT json_extract(detail,'$.default') FROM events WHERE target=? "
        "AND action IN ('agent_subscription.changed','agent_subscription.cleared') "
        "AND json_extract(detail,'$.runtime')=? ORDER BY rowid DESC LIMIT 1",
        (bot, runtime),
    ).fetchone()
    return last is not None and not last[0]


def _may_spend(c: Connection, auth: Any, person: str, sub: Row) -> bool:
    """Whether the agents `person` owns may start on `sub`: it is theirs, or the company's and they may assign it."""
    if sub["owner_id"]:
        return sub["owner_id"] == person
    try:
        return paid_by.can_assign(auth, auth.identity_for_actor(c, person), "")
    except Problem:
        return False


def _start(c: Connection, bots: list[str], sub: Row, actor: str, now: str) -> None:
    runtime, pool = MS.KINDS[sub["kind"]]["runtime"], MS.owned(sub["kind"])
    kind = "pool" if pool else "key"
    for bot in bots:
        c.execute(
            "INSERT INTO agent_subscriptions(bot,runtime,kind,person,subscription_id,set_by,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (bot, runtime, kind, sub["owner_id"], "" if pool else sub["id"], H.TICO_ACTOR, now),
        )
        H.event(c, actor, "agent_subscription.changed", bot, {"runtime": runtime, "kind": kind, "default": True})


def seed_new(c: Connection, settings: Any, auth: Any, bot: str, owner: str | None, actor: str, now: str) -> None:
    """Start a newly created agent on its human owner's pool; with no plan there, on the oldest API key of each tool
    that nothing else pays for (the owner's own, else the company's)."""
    paid_by.seed_owner_pool(c, bot, owner, actor, now)
    if paid_by.picks(c, bot):
        return
    try:
        person = MS.owner_of(c, owner)
    except Problem:
        return
    keys: dict[str, Row] = {}
    for row in c.execute(
        "SELECT id,kind,owner_id,credential_id FROM model_subscriptions WHERE owner_id IN (?,'') "
        "AND status<>'needs_reconnect' ORDER BY owner_id='',created_at,id",
        (person,),
    ).fetchall():
        if row["kind"] in MS.KINDS and not MS.owned(row["kind"]) and paid_by.portable(c, row):
            keys.setdefault(MS.KINDS[row["kind"]]["runtime"], dict(row))
    for runtime, sub in sorted(keys.items()):
        if _may_spend(c, auth, person, sub) and nothing_pays(c, settings, runtime):
            _start(c, [bot], sub, actor, now)


def saved(c: Connection, settings: Any, auth: Any, sub: Row, actor: str, now: str) -> None:
    """Start the agents that had nothing to run a tool on, on the plan or key just saved for it: a person's pool or key
    for the agents they own, a company key for the agents owners and admins own. An agent a person picked any payer for
    keeps just that, and one whose payer they cleared stays clear. Nothing changes while the Gateway or a computer's own
    sign-in can run the tool, but for a plan: the agents Tico itself started on another provider may have just moved to
    the plan's tool (plan_models.py), and their computer need not be the one signed in to it."""
    runtime, plan = str(MS.KINDS[sub["kind"]]["runtime"]), MS.owned(sub["kind"])
    if (plan and not sub["owner_id"]) or _gateway(c, settings):
        return
    signed_in = _signed_in(c, runtime)
    if signed_in and not plan:
        return
    waiting: dict[str, list[str]] = {}
    for bot, owner in c.execute(
        "SELECT b.id,o.owner_id FROM bots b JOIN bot_config o ON o.bot=b.id WHERE b.state<>'archived' "
        "AND NOT EXISTS (SELECT 1 FROM agent_subscriptions p WHERE p.bot=b.id AND (p.runtime=? OR p.set_by<>?)) "
        "AND (?=0 OR EXISTS (SELECT 1 FROM agent_subscriptions p WHERE p.bot=b.id)) ORDER BY b.id",
        (runtime, H.TICO_ACTOR, signed_in),
    ).fetchall():
        if not _cleared(c, bot, runtime):
            waiting.setdefault(f"human:{H.actor_id(owner)}", []).append(bot)
    for person, bots in waiting.items():
        if _may_spend(c, auth, person, sub):
            _start(c, bots, sub, actor, now)


def next_key(c: Connection, settings: Any, sub: Row, affected: Affected, actor: str, now: str) -> Affected:
    """Move Tico's own picks off the API key being removed onto the same owner's oldest other key for the tool, when
    nothing else can run it. Returns the picks that are left to clear, among them every pick a person made."""
    if sub["kind"] not in MS.KINDS or MS.owned(sub["kind"]):
        return affected
    runtime = str(MS.KINDS[sub["kind"]]["runtime"])
    if not nothing_pays(c, settings, runtime):
        return affected
    other = next(
        (
            row["id"]
            for row in c.execute(
                "SELECT id,kind,credential_id FROM model_subscriptions WHERE owner_id=? AND id<>? "
                "AND status<>'needs_reconnect' ORDER BY created_at,id",
                (sub["owner_id"], sub["id"]),
            ).fetchall()
            if row["kind"] in MS.KINDS
            and not MS.owned(row["kind"])
            and MS.KINDS[row["kind"]]["runtime"] == runtime
            and paid_by.portable(c, row)
        ),
        None,
    )
    if not other:
        return affected
    moved = {
        (row["bot"], row["runtime"])
        for row in c.execute(
            "UPDATE agent_subscriptions SET subscription_id=?,updated_at=? WHERE subscription_id=? AND kind='key' "
            "AND set_by=? RETURNING bot,runtime",
            (other, now, sub["id"], H.TICO_ACTOR),
        ).fetchall()
    }
    for bot, tool in sorted(moved):
        H.event(c, actor, "agent_subscription.changed", bot, {"runtime": tool, "kind": "key", "default": True})
    return [pick for pick in affected if pick not in moved]
