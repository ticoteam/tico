# pyright: strict
"""The answers of the Model subscriptions routes (backend/model_subscriptions.py, plan_exits.py)."""

from __future__ import annotations

from typing import Annotated, Literal, NotRequired, TypedDict

from pydantic import Field

from ._base import answer

# Written out, not imported from backend.model_subscriptions: that module's imports would put every route's
# answer behind it in the test map (scripts/pr_checks.py). test_antigravity_plan checks both match KINDS and RUNTIMES.
SubscriptionKind = Literal[
    "claude_token", "claude_login", "codex_login", "antigravity_login", "anthropic_key", "openai_key"
]
Runtime = Literal["claude", "codex", "antigravity"]


@answer
class ModelSubscriptionUsageModels(TypedDict):
    model: str
    used_percent: float
    resets_at: str


@answer
class ModelSubscriptionUsageResetCreditsOptions(TypedDict):
    kind: Literal["session", "weekly", "fable", "full"]
    count: int
    expires_at: str | None


@answer
class ModelSubscriptionUsageResetCredits(TypedDict):
    available: int
    next_expires_at: str | None
    options: list[ModelSubscriptionUsageResetCreditsOptions]


@answer
class ModelSubscriptionUsage(TypedDict):
    window: Literal["5h", "week"] | None
    used_pct: float | None
    cost_usd_month: float | None
    resets_at: NotRequired[str | None]
    quota_hold_until: NotRequired[str]
    """Reset of an active quota hold"""
    capacity_until: NotRequired[str]
    """End of a temporary provider capacity hold"""
    reason: NotRequired[str | None]
    weekly_resets_at: NotRequired[str | None]
    weekly_used_pct: NotRequired[float | None]
    near: NotRequired[bool]
    models: NotRequired[list[ModelSubscriptionUsageModels]]
    reset_credits: NotRequired[ModelSubscriptionUsageResetCredits]
    """A Claude plan's reset credits it can use now, from its last usage read"""


@answer
class ModelSubscriptionUsageRefresh(TypedDict):
    state: Literal["requested", "succeeded", "failed", "unavailable", "expired"]
    requested_at: str


@answer
class ModelSubscription(TypedDict):
    id: str
    name: str
    kind: SubscriptionKind
    max_live_turns: NotRequired[Annotated[int, Field(ge=1, le=200)]]
    """Maximum live turns across all computers. Present for plans, which default to 20."""
    runtime: Runtime
    label: str
    status: Literal["new", "working", "needs_reconnect"]
    status_detail: str
    status_at: str | None
    problem: NotRequired[str]
    """What a person must fix on a plan that still counts, in a few words ("Payment past due"), else empty"""
    preview: str
    """Visible to the provider owner and admins"""
    revision: int
    computers: list[str]
    usage: ModelSubscriptionUsage | None
    usage_refresh: ModelSubscriptionUsageRefresh | None
    """The last usage read asked of the plan's computer (Refresh), or null when never asked"""
    available: bool
    """Whether the credential can be selected now"""
    added_by: str
    added_by_name: str
    owner_id: str
    owner_name: str
    created_at: str
    updated_at: str
    expired: bool
    reconnect_by: NotRequired[str | None]


@answer
class ListedModelSubscriptionAgents(TypedDict):
    id: str
    name: str
    fallback: bool


@answer
class ListedModelSubscription(TypedDict):
    id: str
    name: str
    kind: SubscriptionKind
    max_live_turns: NotRequired[Annotated[int, Field(ge=1, le=200)]]
    """Maximum live turns across all computers. Present for plans, which default to 20."""
    runtime: Runtime
    label: str
    status: Literal["new", "working", "needs_reconnect"]
    status_detail: str
    status_at: str | None
    problem: NotRequired[str]
    """What a person must fix on a plan that still counts, in a few words ("Payment past due"), else empty"""
    preview: str
    """Visible to the provider owner and admins"""
    revision: int
    computers: list[str]
    usage: ModelSubscriptionUsage | None
    usage_refresh: ModelSubscriptionUsageRefresh | None
    """The last usage read asked of the plan's computer (Refresh), or null when never asked"""
    available: bool
    """Whether the credential can be selected now"""
    added_by: str
    added_by_name: str
    owner_id: str
    owner_name: str
    created_at: str
    updated_at: str
    expired: bool
    reconnect_by: NotRequired[str | None]
    can_remove: bool
    can_assign: bool
    """Whether the viewer may assign this provider to an agent they manage"""
    order: int | None
    """Its place in its owner's pool for its tool; null when it is not an available plan"""
    place: int | None
    """Its place among all its owner's available plans, every tool; null otherwise"""
    in_use_on: list[str]
    """The computers running a turn on it now"""
    next_in_rotation: bool
    """An agent using another plan from this pool can use this plan next"""
    agents: list[ListedModelSubscriptionAgents]
    """Agents the viewer can read whose Paid by selects this provider or its pool"""
    removal_agents: NotRequired[int]
    """Readable agents whose Paid by would be cleared by removal, for viewers who can remove it"""


@answer
class PlanExit(TypedDict):
    person_id: str
    runner_id: str | None
    runner_label: str | None
    generation: int
    can_change: bool


@answer
class PlanExitSettingsComputers(TypedDict):
    id: str
    label: str


@answer
class PlanExitSettings(TypedDict):
    person_id: str
    runner_id: str | None
    runner_label: str | None
    generation: int
    can_change: bool
    computers: list[PlanExitSettingsComputers]
    next_after: str | None


@answer
class ModelSubscriptionListKinds(TypedDict):
    kind: SubscriptionKind
    label: str
    runtime: Runtime
    secret_label: str
    help: str
    connect: bool
    paste: bool
    owned: bool


@answer
class ModelSubscriptionList(TypedDict):
    subscriptions: list[ListedModelSubscription]
    plan_exits: list[PlanExit]
    """Each personal plan pool's exit computer; empty when no saved plan has an owner"""
    connect: list[SubscriptionKind]
    """The kinds a person can Connect now: a computer can sign in"""
    actors: NotRequired[dict[str, str]]
    """On reads: display names for every actor id in the answer, {"human:ana": "Ana Alvarez"}"""
    kinds: list[ModelSubscriptionListKinds]


@answer
class ModelSubscriptionDeleted(TypedDict):
    deleted: bool
    id: str
    computers: int
    stopped: int
    sessions_reset: int


@answer
class ComputerSubscriptionListAssignmentsSetWhy(TypedDict):
    kind: Literal["soonest", "held", "reconnect", "all_held", "none"]
    plan: str | None
    until: str | None


@answer
class ComputerSubscriptionListAssignmentsSet(TypedDict):
    person: str
    person_name: str
    plans: int
    on: str | None
    on_name: str | None
    why: ComputerSubscriptionListAssignmentsSetWhy


@answer
class ComputerSubscriptionListAssignments(TypedDict):
    runner_id: str
    runtime: Runtime
    subscription_id: str
    person: str
    set: ComputerSubscriptionListAssignmentsSet | None
    mixed: bool


@answer
class ComputerSubscriptionListPeople(TypedDict):
    id: str
    name: str
    claude: NotRequired[int]
    codex: NotRequired[int]
    antigravity: NotRequired[int]


@answer
class ComputerSubscriptionList(TypedDict):
    assignments: list[ComputerSubscriptionListAssignments]
    capable: list[str]
    people: list[ComputerSubscriptionListPeople]


@answer
class AgentSubscriptionListLastTurnWaits(TypedDict):
    reason: str
    until: str | None
    fixer: str


@answer
class AgentSubscriptionListLastTurn(TypedDict):
    payers: list[str]
    at: str | None
    waits: list[AgentSubscriptionListLastTurnWaits]


@answer
class AgentSubscriptionListSubscriptions(TypedDict):
    bot: str
    runtime: Runtime
    kind: Literal["pool", "plan", "key"]
    person: str
    subscription_id: str
    set_by: str
    updated_at: str


@answer
class AgentSubscriptionList(TypedDict):
    can_edit: NotRequired[bool]
    last_turn: NotRequired[AgentSubscriptionListLastTurn | None]
    subscriptions: dict[str, AgentSubscriptionListSubscriptions]


@answer
class ConfirmRestartProblemErrorAgents(TypedDict):
    bot: str
    runtime: Runtime


@answer
class ConfirmRestartProblemError(TypedDict):
    code: Literal["confirm_restart"]
    detail: str
    retryable: NotRequired[bool]
    running: int
    sessions: int
    computers: int
    agents: NotRequired[list[ConfirmRestartProblemErrorAgents]]


@answer
class ConfirmRestartProblem(TypedDict):
    error: ConfirmRestartProblemError
