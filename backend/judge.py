"""Decisions as a Tico tool: `POST /api/v2/decisions`, the door behind `tico_decision_ask` and `tico decision ask`
(the route, the `judge.call` audit events and this module keep their old name, `judge`).

The server asks its decision providers in this order:
1. the Tico AI Gateway as `tico-decide-low`, using the tier's current model and the gateway key
   (`TICO_GATEWAY_KEY` or `TICO_GATEWAY_SECRET_ARN`, at
   `TICO_GATEWAY_URL`, Tico HQ's decisions endpoint by default), else the key and URL saved in Settings > Computers
   (backend/gateway_connection.py), read at each call;
2. a customer's own TypeSafe key (`TYPESAFE_API_KEY` or `TICO_TYPESAFE_SECRET_ARN`) for Jev direct, never set by default;
3. only when neither of those is set up, one language model of the team's own (backend/decide_own.py): the one the
   environment names (`TICO_DECIDE_PROVIDER` / `TICO_DECIDE_BASE_URL`), else the company's API key saved in Settings >
   Providers. It never answers in place of a Gateway or TypeSafe that failed;
4. off: with none of them it is unconfigured, and callers carry on without it. When the configured providers fail or time out the call fails
   (`J.JudgeError`), and each caller treats that as no answer: a person decides, or the item waits. A bot or a person
   sends a JSON state and typed questions with their own credential and gets calibrated answers back; no bot ever
   carries the key, and nothing here decides anything with the answers. The contract and the validation are
   `clients/judge.py`, shared with the direct transport, so a call that this route would refuse is refused the same way
   before it is sent.

What is kept: one `judge.call` event per call with the label, the question count, the value and
confidence per answer, the provider and model that answered, the token usage and the latency. Never the state: mail
bodies and transcripts pass through here, and the audit is not the place for them. The label
(`questions/README.md`, a set's `id@version`) is how a month of calls is read back per decision.

A budget per actor in `backend/limits.py` (`decide.call`, `decide.rules`, `decide.screen`, `decide.rank`, plus the
reserved `decide.gate` / `decide.gate_author` rooms for enforcing bot rules), so a loop cannot spend the key: a call
over its ceiling is a 429 that says when to try again. And a spend cap for the team per UTC month
(`TICO_DECISIONS_MONTHLY_USD`, $50 by default), summed from each call's `cost_usd` in the audit: at the cap every
server-side caller (this route, listening, learnings, live meetings, the Slack gateway) carries on as if Decide were
off. Each of them gets its model from `server_engine`, and shares the same provider order. The Slack gateway's routing
counts against the sender's `decide.call`.

Each answer carries `ref`, its `judge.call` event's id. The caller that then acts on the answer writes what it did with
`POST /api/v2/decisions/outcome` ({ref, verdict, action}, `tico decision outcome`, `tico_decision_outcome`): one
`decision.outcome` event per call, target the ref, with the call's label, so a month of a set's answers can be read
against what was done with them. Only the caller that asked records it, and a second write for the same ref returns the
first. Short words only, never the state. Decisions Tico makes on the server (stale suggestions, listening, live
meetings, topic change, idea triage) keep their own outcome records.

`GET /api/v2/decisions/readout` reads the audit back per question set: calls, cost, decision model usage, answer spread and the month's spend against the cap (backend/decide_readout.py).
"""

import json
import logging
import math
import threading
from typing import Any

from fastapi import FastAPI, Request
from pydantic import Field

from clients import gateway as G
from clients import judge as J
from . import api_routing, decide_own, gateway_connection, limits, providers, row_clock

# Who the Gateway's ledger counts the server's own decisions under (gateway_connection.bot_header): no bot has this slug.
DECIDE_BOT = "tico:decide"
from .models import Contract
from .deps import Injected
from .store import H, Problem

LOG = logging.getLogger("tico.judge")
# `backend/limits.py` actions for non-gate Decide callers; enforcing bot checks keep `decide.gate` + `decide.gate_author`.
DECIDE_CALL = "decide.call"
DECIDE_RULES = "decide.rules"
DECIDE_DRAFT = "decide.draft"
DECIDE_SCREEN = "decide.screen"
DECIDE_RANK = "decide.rank"
# The Gateway and TypeSafe each get one short try from the server; when the Gateway is slow, down or refuses the
# key, TypeSafe is asked, so a caller never waits through several long attempts only to receive a 503.
JEV_TIMEOUT = 8
# The most one chain takes, both tries together: each is asked with what is left (`J.within`), so the server answers
# before its slowest caller stops waiting (`J.HUB_WAIT`, 45 s: `tico decision ask`, the MCP tools, `J.from_env`).
CHAIN_SECONDS = 25
# Tico Decide's price in USD per 1M input and output tokens (Tico AI Gateway lineup 1.0): what the team's monthly cap
# counts a Gateway call at when its answer carries no cost.
GATEWAY_USD_PER_MTOK = (0.06, 0.0)


def reserve_call(store, scope, action=DECIDE_CALL, *, now_ms=None):
    """Reserve one Decide call on `(scope, action)` in a short write transaction (`limits.take`). Returns the action id
    when admitted, or the `limits.Limited` that refused."""
    action_id = f"{action}:{H.new_id()}"
    with store.transaction() as c:
        taken = limits.take(c, action_id, {scope: action}, now_ms=now_ms)
    return taken if isinstance(taken, limits.Limited) else action_id


def release_call(store, action_id):
    """Give back a reserved Decide call that never reached a provider."""
    if not action_id:
        return
    with store.transaction() as c:
        limits.release_action(c, action_id)


_skipped = set()


def _skip(provider, why):
    # Once per process and reason: this runs on every config read and every Slack message.
    if (provider, why) not in _skipped:
        _skipped.add((provider, why))
        LOG.info("Decide skips %s: %s", provider, why)


def _count(value):
    """Whether `value` is a usable count or cost from a provider: a finite number, not negative."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _listed_id(model):
    """`model` as `providers.PRICES` lists it: OpenRouter's `vendor/model` id without the vendor when only that has a
    price. Only this meter reads it: a bot's run keeps the price of the exact id it reported."""
    bare = str(model or "").rsplit("/", 1)[-1]
    return bare if providers.price_of(model) is None and providers.price_of(bare) is not None else model


def tokens(usage):
    """(uncached input, cached input, output) tokens from a provider's usage, whichever names it uses. A count that is
    not a finite, non-negative number is not read."""
    usage = usage if isinstance(usage, dict) else {}

    def first(*keys, within=usage):
        for key in keys:
            value = within.get(key)
            if _count(value):
                return int(value)
        return 0

    details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    cached = first("cache_read_input_tokens", "cachedContentTokenCount") or first("cached_tokens", within=details)
    if "prompt_tokens" in usage:  # OpenAI-style counts include the cached tokens
        return max(0, first("prompt_tokens") - cached), cached, first("completion_tokens")
    return (
        first("input_tokens", "promptTokenCount"),
        cached,
        # Gemini counts its thinking apart from its answer and bills both as output.
        first("output_tokens", "completion_tokens", "candidatesTokenCount") + first("thoughtsTokenCount"),
    )


def cache_writes(usage):
    """Anthropic's cache-write tokens (`cache_creation_input_tokens`) from a provider's usage; 0 when it sends none."""
    value = usage.get("cache_creation_input_tokens") if isinstance(usage, dict) else None
    return int(value) if isinstance(value, int | float) and _count(value) else 0


def cache_write_split(usage):
    """(5-minute, 1-hour) of `cache_writes(usage)`, from Anthropic's `cache_creation.ephemeral_1h_input_tokens`; a call
    that does not say is an API-key call, whose writes are 5-minute unless asked otherwise."""
    writes = cache_writes(usage)
    split = usage.get("cache_creation") if isinstance(usage, dict) else None
    hour = split.get("ephemeral_1h_input_tokens") if isinstance(split, dict) else None
    hour = min(int(hour), writes) if isinstance(hour, int | float) and _count(hour) else 0
    return writes - hour, hour


def _list_cost(model, fresh, cached, out, usage):
    """The list-price USD of one call to a priced `model`, or None when it has no price. Cache writes are input, plus
    Anthropic's write premium on a Claude model (providers.CACHE_WRITE). A model in `providers.PER_REQUEST_LONG_TIER` is
    one request: its prompt is the uncached input, the cache writes and the cache reads, and it pays the long tier when
    over the limit."""
    model = _listed_id(model)
    prompt, split = fresh + cache_writes(usage), cache_write_split(usage)
    requests = [(prompt, cached, out)] if providers.per_request_long_tier(model) else None
    return providers.estimate(model, prompt, cached, out, requests, cache_writes=split)[0]


# The dearest list price in `providers.PRICES` (USD per 1M input, output tokens): what a call to a model with no known
# price is counted at, so no paid call counts $0 toward the cap.
CEILING = (max(p[0] for p in providers.PRICES.values()), max(p[2] for p in providers.PRICES.values()))
# A call's output is at most what every transport asks for (clients/judge.py); a call in flight is held at all of it.
MAX_OUTPUT_TOKENS = J.MAX_OUTPUT_TOKENS


def priced(settings, model):
    """Whether `model` has a known price: a Tico model at `GATEWAY_USD_PER_MTOK`, Jev at the settings' rates, any other
    at `providers.PRICES`."""
    if J.is_gateway_decision_model(model):
        return True
    if str(model or "").lower().startswith("jev"):
        return bool(settings.decisions_jev_usd_per_mtok_input or settings.decisions_jev_usd_per_mtok_output)
    return providers.estimate_cost(_listed_id(model), 1, 0, 1) is not None


def cost_usd(settings, model, usage):
    """What one call cost in USD: the provider's own figure when it sends one (OpenRouter's `usage.cost`), else its
    tokens at list price (Jev at the settings' rates, the company's models at `providers.PRICES`), else, for a model
    with no known price, its tokens at `CEILING`. Never None: an unknown price is counted high, not as nothing."""
    usage = usage if isinstance(usage, dict) else {}
    for key in ("cost_usd", "cost"):
        value = usage.get(key)
        if _count(value):
            return round(float(value), 6)
    fresh, cached, out = tokens(usage)
    if J.is_gateway_decision_model(model):
        # Every Decide tier has a catalog price. The flat rate covers an id the catalog lacks. Cached
        # input is billed at the catalog's cached rate, as `providers.estimate` bills every other model's.
        if (listed := providers.price_of(model)) is None:
            listed = (GATEWAY_USD_PER_MTOK[0], GATEWAY_USD_PER_MTOK[0], GATEWAY_USD_PER_MTOK[1])
        rate_in, rate_cached, rate_out = listed
    elif priced(settings, model) and str(model or "").lower().startswith("jev"):
        rate_in, rate_out = settings.decisions_jev_usd_per_mtok_input, settings.decisions_jev_usd_per_mtok_output
        rate_cached = rate_in
    elif priced(settings, model) and (listed := _list_cost(model, fresh, cached, out, usage)) is not None:
        return round(listed, 6)
    else:
        rate_in, rate_out = CEILING
        rate_cached = rate_in
    return round((fresh * rate_in + cached * rate_cached + out * rate_out) / 1_000_000, 6)


# The month's total per (database file, month): (total, rowid of the newest judge.spend row counted, that row's id). A call
# sums only the rows after that rowid. judge.spend rows are never changed and deleted only after 62 days
# (store.EVENT_LATER_TIERS), never in the month counted, and a new row always gets a higher rowid than every row kept, so
# the total stays exact. If the newest counted row is gone or renumbered (a VACUUM), the month is summed again, from
# events_spend_cost alone: the cost is in that index, where summing it from the rows read every row of the month (22 s
# cold). INDEXED BY, since its statistics count only judge.spend rows, so the planner rates the action index above it.
# The incremental sum filters rowids in that same covering index. A rowid range on events reads every unrelated
# event since the last paid decision, even on repeated checks with no new spend.
_SPEND, _SPEND_LOCK = {}, threading.Lock()
MONTH_SPEND_SQL = (
    "SELECT coalesce(sum(json_extract(detail,'$.cost_usd')),0), max(rowid) FROM events INDEXED BY events_spend_cost "
    "WHERE action='judge.spend' AND created_at>=?"
)
NEW_SPEND_SQL = MONTH_SPEND_SQL + " AND rowid>?"
# One budget for every decision call, org rule checks included: its cap is `monthly_cap_usd` saved in Automations >
# Maintenance, else the `decisions_monthly_usd` setting, and its spend rows are `judge.spend`.
SPEND_ACTION = "judge.spend"


def saved_cap(c):
    """The monthly cap saved in Automations > Routines > Maintenance (registry_metadata `maintenance`, `monthly_cap_usd`), or None
    when none is saved: the environment's setting then holds."""
    row = c.execute("SELECT value FROM registry_metadata WHERE key='maintenance'").fetchone()
    try:
        stored = json.loads(row[0]) if row else {}
    except (TypeError, ValueError):
        return None
    cap = stored.get("monthly_cap_usd") if isinstance(stored, dict) else None
    return float(cap) if isinstance(cap, (int, float)) and not isinstance(cap, bool) and cap >= 0 else None


def budget_cap(c, settings):
    """The cap Decide enforces: the saved cap when one is saved, else `decisions_monthly_usd` (the environment's)."""
    saved = saved_cap(c)
    if saved is not None:
        return saved
    return float(getattr(settings, "decisions_monthly_usd", 0) or 0)


def spent_this_month(c, at=None):
    """USD the team's decision calls have cost since the 1st of this UTC month: the sum of the `judge.spend` rows
    `metered` writes after every paid call, whoever made it, org rule checks included. (`judge.call` rows repeat the
    cost for reading.)"""
    month, action = (at or H.now())[:7], SPEND_ACTION
    since, path = month + "-01T00:00:00", next((r[2] for r in c.execute("PRAGMA database_list") if r[1] == "main"), "")
    # A writer can still roll back. Independent in-memory databases share the same empty path.
    if not path or row_clock._written(c):
        return round(float(c.execute(MONTH_SPEND_SQL, (since,)).fetchone()[0]), 6)
    with _SPEND_LOCK:
        total, last, last_id = _SPEND.get((path, month, action), (0.0, 0, None))
        if last:
            held = c.execute("SELECT id FROM events WHERE rowid=?", (last,)).fetchone()
            if held is None or held[0] != last_id:
                total, last = 0.0, 0
        if last:
            added, newest = c.execute(NEW_SPEND_SQL, (since, last)).fetchone()
            total += float(added or 0)
        else:
            added, newest = c.execute(MONTH_SPEND_SQL, (since,)).fetchone()
            total = float(added or 0)
        if newest is not None:
            last = newest
            last_id = c.execute("SELECT id FROM events WHERE rowid=?", (last,)).fetchone()[0]
        _SPEND[path, month, action] = (total, last, last_id)
    return round(total, 6)  # a float sum of cents can land a hair under the cap


# Non-gate Decide callers stop at 80% of the team's monthly USD cap, reserving the top 20% headroom strictly for
# enforcing Block/Escalate org-rule gates (`gate=True`).
NON_GATE_SPEND_SHARE = 0.8


def spend_limit(c, settings, *, gate: bool = False):
    """The USD monthly spend limit in force for this caller: 100% of `budget_cap` for enforcing gates (`gate=True`),
    80% for every non-gate caller so non-gate traffic never starves Block/Escalate gates. 0 is no cap."""
    cap = budget_cap(c, settings)
    if cap <= 0:
        return 0.0
    return cap if gate else round(cap * NON_GATE_SPEND_SHARE, 6)


def over_spend_cap(c, settings, at=None, *, gate: bool = False):
    """(spent, limit) when the month's decision spend has reached the caller's cap, else None. A cap of 0 is no cap."""
    limit = spend_limit(c, settings, gate=gate)
    if limit <= 0:
        return None
    spent = spent_this_month(c, at)
    if spent < limit:
        return None
    _skip("every caller", f"the month's decision spend ${spent:.2f} has reached the ${limit:.2f} cap")
    return spent, limit


# Keep in-flight reservations in whole millionths of a dollar, the precision of cost_usd. Overlapping calls
# can release in any order without leaving a floating-point residue in the process-wide balance.
_MICRO_USD_PER_USD = 1_000_000
_METER, _RESERVED = threading.Lock(), {0: 0}


def reservation(settings, models, state, questions):
    """The most one call can cost: all of its input and MAX_OUTPUT_TOKENS of output at each of `models`, the providers
    a chain asks in turn. Each can be paid: an answer that comes back unusable still costs, and the next is asked."""
    size = len(json.dumps(state, default=str)) + len(json.dumps(questions, default=str))
    usage = {"input_tokens": size // 3 + 1000, "output_tokens": MAX_OUTPUT_TOKENS}
    return sum(cost_usd(settings, model, usage) for model in models or [""])


class _AtCap(Problem):
    """The decisions route reports an exhausted budget before counting or auditing a model attempt."""

    def __init__(self, spent, limit):
        super().__init__(
            "spend_cap",
            f"Decide has cost ${spent:.2f} this month; the team's cap is "
            f"${limit:.2f} until the 1st (UTC). Carry on without it.",
            429,
        )


def metered(store, models, state, questions, label, call, *, gate: bool = False, free: bool = False, for_request=False):
    """One paid decision call under the team's monthly cap, for every caller (server and Slack gateway alike).

    Non-gate callers (`gate=False`) stop at `NON_GATE_SPEND_SHARE` (80%) of the monthly cap, reserving 20% headroom
    for enforcing Block/Escalate gates (`gate=True`).

    Under one lock per process: read the month's spend from the audit, add the reservations of calls in flight here
    and this call's own most, refuse `spend_cap` if that is over the caller's limit, else reserve it. After the call
    its real cost is written as `judge.spend` rows before the reservation is released, so the next check sees one or
    the other: one for the answer, and one for each answer before it that came back unusable (`paid`), even when no
    step answered. Another process (the Slack gateway's container) sees this one's calls once they are written, and
    admits its own only if they fit too; so the cap can be passed by at most one process's calls in flight, each at
    most its reservation. That bound is for the two processes that ask today, the server and the Slack gateway: each
    further process with its own meter can add its own calls in flight on top. A call stays within its reservation
    because every transport caps the answer at MAX_OUTPUT_TOKENS; a provider's own reported cost can still be higher.
    `free`: a model server on the team's own network (`free_steps`), so nothing is held for the call."""
    settings = store.settings
    with store.read() as c:
        cap = spend_limit(c, settings, gate=gate)
    reserved = (
        round(reservation(settings, models, state, questions) * _MICRO_USD_PER_USD) if cap > 0 and not free else 0
    )
    with _METER:
        if cap > 0:
            with store.read() as c:
                spent = spent_this_month(c)
            if for_request and spent >= cap:
                raise _AtCap(spent, cap)
            if spent + (_RESERVED[0] + reserved) / _MICRO_USD_PER_USD > cap:
                _skip(
                    "every caller", f"the month's decision spend ${spent:.2f} leaves no room under the ${cap:.2f} cap"
                )
                raise J.JudgeError(
                    "spend_cap",
                    f"Decide has cost ${spent:.2f} this month; the cap is ${cap:.2f} until the 1st (UTC)",
                    429,
                )
        _RESERVED[0] += reserved
    try:
        try:
            result = call()
        except J.JudgeError as exc:
            if getattr(exc, "paid", None):
                exc.cost_usd = _spend(store, label, exc.paid, state, questions)
            raise
        result = dict(result)
        paid = result.pop("paid", None) or []
        return {**result, "cost_usd": _spend(store, label, paid + [result], state, questions)}
    finally:
        with _METER:
            _RESERVED[0] -= reserved


def _spend(store, label, attempts, state, questions):
    """One `judge.spend` row per paid attempt (the answer is the last; any before it were unusable), in one
    transaction. Returns their total USD. An attempt whose usage gives neither a cost nor any tokens is counted at its
    most (`reservation`), not as nothing, and says `usage: unknown`."""
    settings, total = store.settings, 0.0
    with store.transaction() as c:
        for attempt in attempts:
            model, usage = attempt.get("model"), attempt.get("usage")
            known = _own_cost(attempt) or any(tokens(usage))
            cost = cost_usd(settings, model, usage) if known else reservation(settings, [model], state, questions)
            total += cost
            H.event(
                c,
                H.TICO_ACTOR,
                SPEND_ACTION,
                label or "",
                {
                    "label": label,
                    "model": model,
                    "cost_usd": cost,
                    **({} if "answers" in attempt else {"unusable": True}),
                    **({} if known else {"usage": "unknown"}),
                    **({} if priced(settings, model) or _own_cost(attempt) else {"price": "ceiling"}),
                },
            )
    return round(total, 6)


def _own_cost(result):
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    return any(_count(usage.get(k)) for k in ("cost_usd", "cost"))


def gateway(settings, store=None, vault=None):
    """The Tico AI Gateway as the server asks it: Jev (`J.GATEWAY_MODEL`), one try of at most `J.GATEWAY_TIMEOUT`
    seconds. The environment's key
    wins; without one, and with a `store`, the key saved in Settings > Computers, read at each call so saving or
    clearing it counts at once (`saved` marks that step; `live` leaves it out while no key is saved). None in rehearsal
    or with neither."""
    if settings.rehearsal:
        return None
    if settings.gateway_key and not settings.gateway_url:
        return None
    if settings.gateway_key and store is None:
        return J.gateway(settings.gateway_key, settings.gateway_url)
    if store is None:
        return None

    def engine(state, questions, label=None):
        from .credentials import Vault

        with store.read() as c:
            if settings.gateway_key:
                secret, url, bot = settings.gateway_key, settings.gateway_url, None
            else:
                keys = vault or Vault(store)
                secret, url, _ = gateway_connection.target(c, keys, settings) if keys.configured else ("", "", "")
                url = G.decisions_url(url)
                bot = gateway_connection.bot_header(c, keys, DECIDE_BOT)
        if not secret:
            raise J.JudgeError("unconfigured", "no Tico AI Gateway key is saved")
        return J.gateway(secret, url, headers=bot)(state, questions, label)

    engine.model, engine.provider, engine.saved = J.GATEWAY_MODEL, J.GATEWAY_PROVIDER, not settings.gateway_key
    return engine


# The strict call (skill screening, backend/skill_screening.py): one language model asked once for up to STRICT_SECONDS,
# and nothing else: the Gateway at one level (`strict_engine`), or on a server with no Gateway the team's own model
# (`own_strict_engine`). A failure is the caller's to show; no other provider answers in its place, since a lower-quality
# answer is not a screen.
STRICT_LEVEL = "high"
STRICT_SECONDS = 90


def strict_engine(store, c, level=STRICT_LEVEL, timeout=STRICT_SECONDS, vault=None):
    """`engine(state, questions, label=None, evidence=False)` for the Tico AI Gateway at `level` alone, or None when the
    Gateway is not set up, this is rehearsal, or the month's decision spend is at the cap (`over_spend_cap`). It is
    metered like every decision (`metered`: the cap counts the call, its cost is a `judge.spend` row) and audited as one
    `judge.call` row (label, counts, tokens, cost, the answers; never the state, never the evidence). A failure raises
    `J.JudgeError` after its audit row: no Jev, TypeSafe or company model is asked. Call the engine outside any
    transaction, since it writes its own."""
    settings = store.settings
    if settings.rehearsal or over_spend_cap(c, settings):
        return None
    if settings.gateway_key:
        if not settings.gateway_url:
            return None
        secret, url, bot = settings.gateway_key, settings.gateway_url, None
    else:
        from .credentials import Vault

        keys = vault or Vault(store)
        if not keys.configured:
            return None
        secret, url, _ = gateway_connection.target(c, keys, settings)
        url = G.decisions_url(url)
        bot = gateway_connection.bot_header(c, keys, DECIDE_BOT)
    if not secret:
        return None
    model = J.decide_model(level)
    return _strict(store, J.gateway(secret, url, model=model, timeout=timeout, headers=bot), model, J.GATEWAY_PROVIDER)


def own_strict_engine(store, c, timeout=STRICT_SECONDS, vault=None):
    """`strict_engine` on the team's own language model (backend/decide_own.py: the environment's, else the company's saved
    API key), for a server with no Gateway: the caller asks this only then. None with no such model, in rehearsal or a
    demo, or at the monthly cap. A TypeSafe key does not stand in: Jev is not a language model and gives no evidence."""
    settings = store.settings
    if settings.rehearsal or settings.demo or settings.demo_build or over_spend_cap(c, settings):
        return None
    steps = decide_own.live(decide_own.steps(settings, store, vault, timeout), c)
    if not steps:
        return None
    return _strict(store, steps[0], steps[0].model, steps[0].provider, free=free_steps(steps))


def _strict(store, call, model, provider, *, free=False):
    """`call` as a strict engine: metered, and audited as one `judge.call` row whether it answers or fails."""

    def engine(state, questions, label=None, evidence=False):
        detail = {
            "label": label or "",
            "questions": len(questions),
            "types": sorted({q["type"] for q in questions.values()}),
        }
        try:
            result = metered(
                store,
                [model],
                state,
                questions,
                label,
                lambda: call(state, questions, label, evidence=evidence),
                free=free,
            )
        except J.JudgeError as exc:
            with store.transaction() as t:
                H.event(
                    t,
                    H.TICO_ACTOR,
                    "judge.call",
                    label or "",
                    {
                        **detail,
                        "error": J.error_code(exc),
                        **({"cost_usd": exc.cost_usd} if getattr(exc, "cost_usd", None) else {}),
                    },
                )
            raise
        with store.transaction() as t:
            H.event(
                t,
                H.TICO_ACTOR,
                "judge.call",
                label or "",
                {**detail, **audit_detail(result), "answers": J.summary(result["answers"])},
            )
        return result

    engine.model, engine.provider = model, provider
    return engine


def live(primary, c, settings):
    """`primary`'s steps that can ask now: the saved-key Gateway step only while a key is saved in Settings, and the
    team's own model (`own`) only when no Gateway or TypeSafe step can ask."""
    steps = list(getattr(primary, "steps", None) or [primary]) if primary else []
    saved = gateway_connection.source(c, settings) == "settings"
    own = [step for step in steps if getattr(step, "own", "")]
    jevs = [step for step in steps if step not in own and (saved or not getattr(step, "saved", False))]
    return jevs or decide_own.live(own, c)


def jev(settings):
    """A customer's own TypeSafe key as the server asks it: one try of at most JEV_TIMEOUT seconds. None without one."""
    if not settings.typesafe_api_key or settings.rehearsal:
        return None
    return J.direct(settings.typesafe_api_key, timeout=JEV_TIMEOUT, retries=0)


def ordered(steps):
    """One engine that asks each of `steps` in turn and returns the first answer, or None when there are none.

    The request is checked against the contract once, first: a request the contract refuses is `invalid` and no
    provider is asked. After that every failure moves on to the next step, a provider's own 422 too: the request was
    valid, so that refusal is the provider's. All of them answer within CHAIN_SECONDS together (`J.within`). An answer
    after a failure says `fallback` with the first failure's code, and `paid` lists the unusable answers before it
    (`metered` counts them); when every step fails, the last error is raised, carrying all of `paid`."""
    steps = [step for step in steps if step is not None]
    if len(steps) < 2:
        return steps[0] if steps else None

    def engine(state, questions, label=None):
        J.validate(state, questions, label)
        failed, first, paid = None, None, []
        with J.within(CHAIN_SECONDS):
            for i, step in enumerate(steps):
                try:
                    result = step(state, questions, label)
                except J.JudgeError as exc:
                    paid += getattr(exc, "paid", None) or []
                    if i == len(steps) - 1:
                        exc.paid = paid
                        raise
                    if not failed:
                        failed, first = J.error_code(exc), getattr(step, "provider", "") or ""
                    continue
                # `fallback_from` is the provider that failed first, for the System routines row's words.
                result = {**result, "fallback": failed, "fallback_from": first} if failed else result
                return {**result, "paid": paid} if paid else result

    engine.steps = steps
    engine.model, engine.provider = step_models(steps)[0], getattr(steps[0], "provider", "")
    return engine


def step_models(steps, default=J.MODEL):
    """The model each of `steps` asks as (`default` for one that does not say: a test's fake)."""
    return [getattr(step, "model", "") or default for step in steps]


def free_steps(steps):
    """Whether asking `steps` costs nothing: every one is a model server on the team's own network."""
    return bool(steps) and all(getattr(step, "free", False) for step in steps)


def primary_engine(settings, store=None, vault=None):
    """Every provider this server could ask, in order: Jev on the Gateway (the environment's key, else with a `store`
    the one saved in Settings), Jev on a customer's own TypeSafe key, then the team's own model (backend/decide_own.py),
    left out when a key in the environment already settles that Jev answers. `live` picks the ones that can ask now."""
    jevs = [step for step in (gateway(settings, store, vault), jev(settings)) if step is not None]
    if any(not getattr(step, "saved", False) for step in jevs):
        return ordered(jevs)
    return ordered(jevs + decide_own.steps(settings, store, vault, CHAIN_SECONDS))


def summary(primary, c, settings):
    """Which provider answers Decide now, for Settings (`GET /api/v2/providers`): `mode` and a `label` that names no
    key and no address."""
    steps = [] if settings.rehearsal else live(primary, c, settings)
    if not steps:
        label = "Off (rehearsal)" if settings.rehearsal else decide_own.off_label(settings)
        return {"mode": "off", "label": label}
    first = steps[0]
    own = getattr(first, "own", "")
    if own:
        return {"mode": "byo_env" if own == decide_own.ENV else "byo_key", "label": decide_own.label(first)}
    if getattr(first, "provider", "") == J.TYPESAFE_PROVIDER:
        return {"mode": "typesafe", "label": f"Own TypeSafe key ({first.model})"}
    return {"mode": "gateway", "label": J.GATEWAY_PROVIDER}


def server_engine(store, c, primary=None, first_only=False, *, gate: bool = False, for_request=False):
    """The decision model every server-side caller uses, or None for "carry on as if Decide were off": rehearsal, no
    model at all, a demo, or the month's spend at the cap. `primary` is `primary_engine(settings, store)`, or the test's
    fake. If all configured decision providers fail, the call raises `J.JudgeError` and the caller
    treats it as no answer. Each call goes through `metered`, so a batch that reuses one engine (listening, learnings)
    stops at the cap call by call; each result carries `cost_usd`. `first_only`: ask only the first provider, never
    another after it fails (a link check's one call, backend/rule_links.py: a failure is unchecked). `gate`: True only
    for a bot's enforcing Block/Escalate org-rule check, which may draw from the top 20% reserved monthly headroom.
    The decisions route (`for_request`) asks once and needs the reason for a refusal. Its cap check happens at
    reservation time under the meter, including for a free model."""
    settings = store.settings
    # A demo's provider keys are made up (demo_sections/services.py): asking with them is a refused key or a timeout,
    # never an answer, and a seed that waits on either builds a different company from run to run. The seed's own app
    # runs with `demo` off (it takes writes), so it says `demo_build`.
    if settings.rehearsal or settings.demo or settings.demo_build:
        return None
    if not for_request and over_spend_cap(c, settings, gate=gate):
        return None
    steps = live(primary, c, settings)[: 1 if first_only else None]
    chain = ordered(steps)
    if chain is None:
        return None
    asks_as = step_models(steps)

    free = free_steps(steps)

    def engine(state, questions, label=None):
        return metered(
            store,
            asks_as,
            state,
            questions,
            label,
            lambda: chain(state, questions, label),
            gate=gate,
            free=free,
            for_request=for_request,
        )

    engine.model, engine.provider = asks_as[0], getattr(chain, "provider", "")
    return engine


# What a caller is told when the call fails: a fixed sentence per code, never the provider's text, which can carry more
# than the caller's own request.
FAILED = {
    "auth": "The decision model refused the server's key",
    "budget": "This caller's Decide calls for the hour or day are used up",
    "http": "The decision model answered with an error",
    "invalid": "The decision model refused the request; check the state and questions against the contract",
    "not_found": "The decision model was not found",
    "shape": "The decision model's answer could not be read",
    "spend_cap": "Decide has reached the team's monthly spend cap until the 1st (UTC). Carry on without it.",
    "unavailable": "The decision model did not answer; try again shortly",
    "unconfigured": "No decision model is configured on this server",
    "unreadable": "The decision call failed",
}


def audit_detail(result):
    """What a `judge.call` row keeps of one answer: provider, model, tokens, latency, cost and any fallback. Never the
    state."""
    detail = {
        "ms": result.get("ms"),
        "model": result.get("model"),
        "usage": result.get("usage") or {},
        "cost_usd": result.get("cost_usd"),
    }
    if result.get("provider"):
        detail["provider"] = result["provider"]
    if result.get("fallback"):
        detail["fallback"] = result["fallback"]
    return detail


class Outcome(Contract):
    ref: str = Field(min_length=1, max_length=64)
    verdict: str = Field(min_length=1, max_length=60)
    action: str = Field(min_length=1, max_length=200)
    label: str | None = Field(default=None, max_length=J.MAX_LABEL)


def record_outcome(c, actor, body):
    """The one `decision.outcome` for the caller's own `judge.call` `body.ref`: written once, the first returned after."""
    call = c.execute(
        "SELECT target FROM events WHERE id=? AND action='judge.call' AND actor=?", (body.ref, actor)
    ).fetchone()
    if not call:
        raise Problem("not_found", f"no decision call {body.ref} of yours to record an outcome for", 404)
    done = c.execute(
        "SELECT id, detail FROM events WHERE target=? AND action='decision.outcome' LIMIT 1", (body.ref,)
    ).fetchone()
    if done:
        return {"id": done[0], "ref": body.ref, **json.loads(done[1] or "{}"), "recorded": False}
    detail = {
        "label": body.label or call[0] or "",
        "verdict": " ".join(body.verdict.split()),
        "action": " ".join(body.action.split()),
    }
    row = H.event(c, actor, "decision.outcome", body.ref, detail)
    return {"id": row["id"], "ref": body.ref, **detail, "recorded": True}


class Ask(Contract):
    state: Any
    questions: dict[str, dict] = Field(
        min_length=1, max_length=J.MAX_QUESTIONS
    )  # and within J.MAX_CALL_CHARS (`J.validate`)
    label: str | None = Field(default=None, max_length=J.MAX_LABEL)


def wire(app: FastAPI) -> None:
    """The app's decision engine, made where the old install stood; other modules read it from `app.state.judge`."""
    store = app.state.deps.store
    settings = store.settings
    app.state.judge = primary_engine(settings, store, getattr(app.state, "vault", None))


router = api_routing.router()


@router.get("/api/v2/decisions")
def config(request: Request, deps: Injected):
    store = deps.store
    auth = deps.auth
    settings = store.settings
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        used = limits.count(c, who.actor, DECIDE_CALL, limits.clock_ms() - limits.WINDOWS["day"] * 1000)
        steps = [] if settings.rehearsal else live(request.app.state.judge, c, settings)
        first = steps[0] if steps else None
        spent = spent_this_month(c)
    engine = first
    return {
        "configured": engine is not None,
        "model": step_models([first])[0] if first else "",
        "provider": getattr(first, "provider", "") if first else "",
        "daily_calls": limits.ceilings(DECIDE_CALL).get("day", 0),
        "used_today": used,
        "monthly_usd": float(settings.decisions_monthly_usd or 0),
        "spent_this_month_usd": round(spent, 4),
        "max_questions": J.MAX_QUESTIONS,
        "max_state_chars": J.MAX_STATE_CHARS,
        "max_call_chars": J.MAX_CALL_CHARS,
    }


@router.get("/api/v2/decisions/readout")
def readout(request: Request, deps: Injected, days: int = 7, monitor_id: str | None = None):
    """The Decide readout over the last `days` (backend/decide_readout.py): the same readers as the config above,
    since it names no caller, no state and no free-text label. `monitor_id`: one Monitor's calls only."""
    from .decide_readout import MAX_DAYS, readout as build

    store = deps.store
    auth = deps.auth
    settings = store.settings
    who = request.state.identity
    auth.domain(who)
    if not 1 <= days <= MAX_DAYS:
        raise Problem("invalid", f"days is 1 to {MAX_DAYS}", 422)
    with store.read() as c:
        return build(c, settings, days, monitor_id=monitor_id)


def _check_request_cap(store):
    """An exhausted team budget takes precedence even on requests that stop before reaching the meter."""
    with store.read() as c:
        capped = over_spend_cap(c, store.settings)
    if capped:
        raise _AtCap(*capped)


@router.post("/api/v2/decisions")
def ask(request: Request, body: Ask, deps: Injected):
    store = deps.store
    auth = deps.auth
    settings = store.settings
    who = request.state.identity
    auth.domain(who)
    if settings.rehearsal:
        raise Problem("rehearsal", "Decisions are off in rehearsal mode; nothing is sent to a provider", 503)
    with store.read() as c:
        engine = server_engine(store, c, request.app.state.judge, for_request=True)
    if engine is None:
        _check_request_cap(store)
        raise Problem(
            "judge_unconfigured",
            "No decision model is configured on this server: connect the Tico AI Gateway, set your own TypeSafe key, or "
            "name your own model with TICO_DECIDE_PROVIDER or TICO_DECIDE_BASE_URL",
            503,
        )
    try:
        J.validate(body.state, body.questions, body.label)
    except J.JudgeError as exc:
        _check_request_cap(store)
        raise Problem("invalid", exc.detail, 422) from exc
    taken = reserve_call(store, who.actor, DECIDE_CALL)
    if isinstance(taken, limits.Limited):
        _check_request_cap(store)
        raise Problem("budget", f"{who.actor} is at the Decide limit: {taken.words()}", 429)
    label = body.label or ""
    detail = {
        "label": label,
        "questions": len(body.questions),
        "types": sorted({q["type"] for q in body.questions.values()}),
    }
    try:
        result = engine(body.state, body.questions, body.label)
    except _AtCap:
        release_call(store, taken)
        raise
    except J.JudgeError as exc:
        code = J.error_code(exc)
        if code in ("spend_cap", "unconfigured") or (code == "invalid" and not exc.status):
            release_call(store, taken)
        with store.transaction() as c:
            H.event(
                c,
                who.actor,
                "judge.call",
                label,
                {
                    **detail,
                    "error": code,
                    **({"cost_usd": exc.cost_usd} if getattr(exc, "cost_usd", None) else {}),
                },
            )
        if code == "spend_cap":
            raise Problem("spend_cap", FAILED[code], 429) from exc
        if code == "invalid" and not exc.status:
            # The app's own contract check, before any provider was asked: the caller's request is wrong. A
            # provider's own 422 carries its status and is the provider's failure, below.
            raise Problem("judge_invalid", FAILED[code], 422) from exc
        if code in ("unavailable", "unconfigured"):
            raise Problem("judge_" + code, FAILED[code], 503) from exc
        # Any other failure is the providers' (a refused key, an error, an unreadable answer) and none after it
        # answered: Decide is off for this call, as when every provider is down, and the caller carries on. The
        # audit row above keeps the real code for an admin.
        raise Problem(
            "judge_unavailable", f"{FAILED[code]}. Decide is off for this call; carry on without it.", 503
        ) from exc
    with store.transaction() as c:
        call = H.event(
            c,
            who.actor,
            "judge.call",
            label,
            {**detail, **audit_detail(result), "answers": J.summary(result["answers"])},
        )
    return {
        "model": result["model"],
        "answers": result["answers"],
        "usage": result.get("usage") or {},
        "ms": result["ms"],
        "label": body.label,
        "ref": call["id"],
    }


@router.post("/api/v2/decisions/outcome")
def outcome(request: Request, body: Outcome, deps: Injected):
    """What the caller did with one of its decision calls (`ref`, from the call's answer): one `decision.outcome`."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    with store.transaction() as c:
        return record_outcome(c, who.actor, body)
