"""Requests about where the company is going (backend/models.py re-exports each): goals, KPIs and their targets, goal
proposals, the market and the strategy."""

# pyright: strict

from typing import Annotated, Any, Literal

from pydantic import Field

from .models_base import ID, Contract


# Goals (backend/goals.py). `owner` is a bot slug, a person id,
# `me` or `company`; the colour is the owner's word with one sentence; a reading is a fact with an author.
class GoalCreate(Contract):
    title: str = Field(min_length=1, max_length=300)
    owner: ID
    parent_id: ID | None = None
    body: str = Field(default="", max_length=100_000)
    top: bool = False
    bet_id: ID | None = None  # the strategy bet this goal serves (backend/strategy.py)


class GoalStatus(Contract):
    status: Literal["red", "yellow", "green", "done", "dropped"]
    note: str = Field(default="", max_length=2000)


class GoalReopen(Contract):
    status: Literal["red", "yellow", "green", "auto"] | None = None
    note: str = Field(default="", max_length=300)
    undo: bool = False


class GoalUpdate(Contract):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    body: str | None = Field(default=None, max_length=100_000)
    parent_id: str | None = Field(default=None, max_length=200)  # "" unlinks it
    owner: ID | None = None
    rank: int | None = None
    top: bool = False
    bet_id: str | None = Field(default=None, max_length=200)  # "" unlinks it from its strategy bet
    # The owner's goals top to bottom once this one is placed (after a move, the new owner's): every rank it changes
    # is written with the move, in one transaction, or nothing is.
    order: list[ID] | None = Field(default=None, min_length=1, max_length=500)


class GoalRefresh(Contract):
    goal_ids: list[ID] | None = Field(default=None, max_length=500)


class GoalCheckin(Contract):
    body: str = Field(min_length=1, max_length=4000)
    signal: Literal["on_track", "at_risk", "off_track"] | None = None
    from_actor: str | None = Field(default=None, max_length=200)  # whose words these are, when recorded for them
    kpi_id: str | None = Field(default=None, max_length=200)


# KPIs (backend/kpis.py). A target lives on the link between a goal and a KPI: `kind` improve wants a
# target and a deadline (and may name a baseline), `kind` maintain wants a min, a max or both.
class KpiTarget(Contract):
    kind: Literal["none", "improve", "maintain"] = "none"
    baseline: float | None = None
    baseline_at: str | None = Field(default=None, max_length=40)
    target: float | None = None
    deadline: str | None = Field(default=None, max_length=40)
    min: float | None = None
    max: float | None = None


class KpiCreate(KpiTarget):
    name: str = Field(min_length=1, max_length=300)
    definition: str = Field(default="", max_length=2000)
    unit: str = Field(default="", max_length=40)
    direction: Literal["up", "down", "range"] = "up"
    cadence: Literal["daily", "weekly", "monthly"] = "weekly"
    source_note: str = Field(default="", max_length=2000)
    owner: str | None = Field(default=None, max_length=200)  # me, company, a bot slug or a person id
    goal_id: str | None = Field(default=None, max_length=200)  # link it to this goal, with the target above


class KpiUpdate(Contract):
    name: str | None = Field(default=None, min_length=1, max_length=300)
    definition: str | None = Field(default=None, max_length=2000)
    unit: str | None = Field(default=None, max_length=40)
    direction: Literal["up", "down", "range"] | None = None
    cadence: Literal["daily", "weekly", "monthly"] | None = None
    source_note: str | None = Field(default=None, max_length=2000)
    owner: str | None = Field(default=None, max_length=200)
    # The KPI tree (backend/modules/growth/growth.py): sent as null, a field is cleared. At most one KPI is the North Star.
    parent_kpi_id: str | None = Field(default=None, max_length=200)
    growth_role: (
        Literal["north_star", "input", "guardrail", "check_signups", "check_new_customers", "check_cost"] | None
    ) = None
    stage: Literal["reach", "acquire", "activate", "retain", "refer"] | None = None
    loop_name: str | None = Field(default=None, max_length=80)
    loop_step: int | None = Field(default=None, ge=1, le=50)


class GoalKpiLink(KpiTarget):
    kpi_id: str | None = Field(default=None, max_length=200)  # an existing KPI, or leave it out and name a new one
    name: str | None = Field(default=None, min_length=1, max_length=300)
    definition: str = Field(default="", max_length=2000)
    unit: str = Field(default="", max_length=40)
    direction: Literal["up", "down", "range"] = "up"
    cadence: Literal["daily", "weekly", "monthly"] = "weekly"
    source_note: str = Field(default="", max_length=2000)
    owner: str | None = Field(default=None, max_length=200)


class KpiReading(Contract):
    value: float
    period_start: str | None = Field(default=None, max_length=40)
    period_end: str | None = Field(default=None, max_length=40)
    collected_at: str | None = Field(default=None, max_length=40)
    evidence: str = Field(default="", max_length=2000)
    quality: Literal["measured", "estimate", "partial"] | None = None
    source: str = Field(default="", max_length=40)
    note: str = Field(default="", max_length=2000)
    definition_version: int | None = Field(default=None, ge=1)
    supersedes: str | None = Field(default=None, max_length=200)
    at: str | None = Field(default=None, max_length=40)  # the old name of period_end


class GoalProposalCreate(Contract):
    kind: Literal[
        "goal_wording",
        "goal_kpi",
        "kpi_definition",
        "kpi_target",
        "flag",
        "goal_why",
        "recovery",
        "strategy_draft",
        "brand_draft",
    ]
    goal_id: str | None = Field(default=None, max_length=200)
    kpi_id: str | None = Field(default=None, max_length=200)
    payload: dict[Any, Any] = Field(default_factory=dict)
    reason: str = Field(default="", max_length=1000)


GoalProposal = GoalProposalCreate


class GoalProposalDecision(Contract):
    decision: Literal["confirm", "reject"]
    note: str = Field(default="", max_length=1000)
    why: str | None = Field(default=None, max_length=1000)  # a Why proposal confirmed as edited
    option: int | None = Field(default=None, ge=0, le=9)  # the option a recovery is confirmed with (its pick if none)
    # A strategy realignment, per goal on the card: keep (the default), retire, or the id of the bet it moves to.
    moves: dict[str, str] | None = Field(default=None, max_length=200)
    target: KpiTarget | None = None  # an Add a KPI suggestion confirmed with the person's own target on the link


class GoalProposalReason(Contract):
    note: str = Field(max_length=1000)  # one line; backend/goals.py add_reason caps it at REASON_MAX after trimming


class GoalReadBack(Contract):
    """The whole plan the owner's Assistant reads back in their chat (backend/goal_read_back.py): each change an object
    with a `kind` (goal_create, goal_update, measure_add, target_set, measure_remove, suggestion) and its fields. The
    bound is against runaway input, not a plan size (goal_read_back.MOST)."""

    changes: list[dict[Any, Any]] = Field(min_length=1, max_length=500)


class GoalWhy(Contract):
    why: str = Field(default="", max_length=1000)  # "" clears it: the goal is not tied to the vision


# Market (backend/modules/market/market.py). Reporters send prose. The Librarian (the curator) and the owner write the graph.
class MarketReport(Contract):
    kind: Literal["new-entity", "edge", "property-change", "correction", "question", "other"]
    about: str = Field(default="", max_length=300)
    claim: str = Field(min_length=1, max_length=20_000)
    source_url: str = Field(default="", max_length=2000)
    quote: str = Field(default="", max_length=20_000)
    confidence: Literal["high", "medium", "low"] = "medium"
    urgent: bool = False
    source_ref: str | None = Field(default=None, max_length=200)


class MarketAsk(Contract):
    question: str = Field(min_length=1, max_length=2000)


# The team's strategy (backend/strategy.py): it is edited a field at a time against the revision the writer read, the
# bets one by one, and every save is live. Lengths and shapes are checked there, where the refusal is recorded.
class StrategyDraft(Contract):
    revision: int
    guide: str | None = Field(default=None, max_length=40)
    summary: str | None = Field(default=None, max_length=2000)
    vision: str | None = Field(default=None, max_length=2000)
    sections: dict[Any, Any] | None = (
        None  # {serve, sell, proof, now, know, how, not, extra: {key: {title, body}}}, any
    )
    task: str | None = Field(default=None, max_length=128)  # the Strategy Owner's: the task holding the owner's words


class StrategyVision(Contract):
    """The Strategy Owner saves the vision the owner sent on its vision question (backend/strategy.py
    save_asked_vision): the task that asks it and the vision, in the owner's words."""

    task: str = Field(min_length=1, max_length=128)
    vision: str = Field(min_length=1, max_length=2000)


class StrategyPublish(Contract):
    """Kept for older callers (backend/strategy.py publish): every save is live already."""

    note: str = Field(default="", max_length=2000)
    revision: int | None = None
    task: str | None = Field(default=None, max_length=128)  # the Strategy Owner's: the task holding the owner's words


class StrategyDraftFrom(Contract):
    """Setup's research job: the team's website, the owner's own words, or both (backend/strategy_setup.py)."""

    url: str = Field(default="", max_length=2000)
    text: str = Field(default="", max_length=4000)


class LensRun(Contract):
    """Start a lens run (backend/lenses.py): the answers by step key, on the published version or the owner's draft."""

    answers: dict[str, Any] = Field(default_factory=dict)
    on: Literal["published", "draft"] = "published"


class LensApply(Contract):
    """Add one change of a lens run to the draft, against the draft revision the page showed."""

    index: Annotated[int, Field(strict=True, ge=0, le=100)]
    revision: Annotated[int, Field(strict=True, ge=0)]


class StrategyBetCreate(Contract):
    statement: str = Field(min_length=1, max_length=2000)
    why: str = Field(default="", max_length=20_000)
    rules_out: str = Field(default="", max_length=20_000)
    wrong_if: dict[Any, Any] | None = (
        None  # {kind: kpi|thesis|text, kpi_id?, direction?, threshold?, market_id?, text?, check_by?}
    )
    cites: list[str] | None = Field(default=None, max_length=100)
    status: Literal["proposed", "active", "retired"] = "proposed"
    rank: int | None = None
    revision: int | None = None  # the draft's, when the writer wants a stale page refused
    task: str | None = Field(default=None, max_length=128)  # the Strategy Owner's: the task holding the owner's words


class StrategyBetUpdate(Contract):
    statement: str | None = Field(default=None, max_length=2000)
    why: str | None = Field(default=None, max_length=20_000)
    rules_out: str | None = Field(default=None, max_length=20_000)
    wrong_if: dict[Any, Any] | None = None  # {} clears it
    cites: list[str] | None = Field(default=None, max_length=100)
    status: Literal["proposed", "active", "retired"] | None = None
    rank: int | None = None
    revision: int | None = None
    task: str | None = Field(default=None, max_length=128)  # the Strategy Owner's: the task holding the owner's words


class MarketEvidenceCreate(Contract):
    source_url: str = Field(default="", max_length=2000)
    source_kind: str = Field(default="other", max_length=40)
    captured_at: str | None = None
    quote: str = Field(default="", max_length=100_000)
    our_read: str = Field(default="", max_length=20_000)
    insight_id: str | None = Field(default=None, max_length=80)


class MarketEntityCreate(Contract):
    id: str | None = Field(default=None, max_length=200)
    type: Literal["organization", "product", "person", "segment", "channel", "place", "document", "event"]
    name: str = Field(min_length=1, max_length=300)
    aliases: list[str] = Field(default_factory=list, max_length=50)
    external_ids: dict[Any, Any] = Field(default_factory=dict)
    tier: Literal["core", "lookalike", "phrase-stealer", "secondary"] | None = None
    summary: str = Field(default="", max_length=20_000)
    properties: dict[Any, Any] = Field(default_factory=dict)
    last_verified_at: str | None = None
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    force: bool = False
    insight_id: str | None = Field(default=None, max_length=80)


class MarketEntityWrite(Contract):
    name: str | None = Field(default=None, max_length=300)
    aliases: list[str] | None = None
    external_ids: dict[Any, Any] | None = None
    tier: Literal["core", "lookalike", "phrase-stealer", "secondary"] | None = None
    clear_tier: bool = False
    summary: str | None = Field(default=None, max_length=20_000)
    properties: dict[Any, Any] | None = None
    last_verified_at: str | None = None
    status: Literal["active", "retired", "merged"] | None = None
    evidence_ids: list[str] | None = None
    insight_id: str | None = Field(default=None, max_length=80)
    into: str | None = Field(default=None, max_length=200)


class MarketEdgeCreate(Contract):
    id: str | None = Field(default=None, max_length=200)
    src: str = Field(min_length=1, max_length=200)
    rel: str = Field(min_length=1, max_length=40)
    dst: str = Field(min_length=1, max_length=200)
    since: str | None = None
    until: str | None = None
    confidence: Literal["high", "medium", "low"] = "medium"
    properties: dict[Any, Any] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    insight_id: str | None = Field(default=None, max_length=80)


class MarketResolve(Contract):
    status: Literal["applied", "merged", "rejected", "needs-human"]
    resolution: str = Field(default="", max_length=2000)
    applied_events: list[str] = Field(default_factory=list, max_length=50)


class MarketApply(Contract):
    evidence: MarketEvidenceCreate
    entity: MarketEntityCreate | None = None
    edge: MarketEdgeCreate | None = None
    entity_id: str | None = Field(default=None, max_length=200)
    summary: str | None = Field(default=None, max_length=20_000)
    properties: dict[Any, Any] | None = None
    tier: Literal["core", "lookalike", "phrase-stealer", "secondary"] | None = None
    aliases: list[str] | None = None
    last_verified_at: str | None = None


class MarketImport(Contract):
    """A verified batch, one JSON object per line (backend/market.py `import_batch`)."""

    name: str = Field(default="", max_length=300)
    lines: str = Field(min_length=1, max_length=20_000_000)
    note: str = Field(default="", max_length=2000)
    dry_run: bool = False


class MarketUnverified(Contract):
    id: str = Field(min_length=1, max_length=200)
    look_for: str = Field(default="", max_length=2000)


class MarketSweep(Contract):
    today: str | None = None
    unverified: list[MarketUnverified] = Field(default_factory=list, max_length=100)


class MarketRefresh(Contract):
    today: str | None = None


class MarketPage(Contract):
    """A market page rewritten by the Librarian, the curator (backend/market.py `PAGES`), whole, in Markdown."""

    body: str = Field(min_length=1, max_length=100_000)
