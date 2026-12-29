# pyright: strict
"""Answers of the Limits catalog routes (backend/limits_catalog.py)."""

from typing import Literal, NotRequired, TypedDict

LimitScopeKind = Literal["company", "team", "bot"]
LimitBlockerKind = Literal[
    "company_paused",
    "runaway",
    "spend",
    "finance",
    "pace",
    "routine_guard",
    "provider_quota",
]
LimitActionKind = Literal[
    "raise",
    "release_runaway",
    "routine_guard",
    "resume_company",
    "link",
    "none",
]
LimitOrigin = Literal["company", "team", "own", "default"]
LimitBehavior = Literal["waits", "says_no", "try_again", "stops_review", "skips_step"]


class LimitScopeRef(TypedDict):
    kind: LimitScopeKind
    id: str
    label: str


class LimitTeamChoice(TypedDict):
    id: str
    name: str


class LimitAgentChoice(TypedDict):
    slug: str
    name: str
    own_count: int


class LimitScopeChoices(TypedDict):
    teams: list[LimitTeamChoice]
    agents: list[LimitAgentChoice]


class LimitActiveItem(TypedDict):
    id: str
    kind: LimitBlockerKind
    subject_kind: str
    subject_id: str
    subject_name: str
    sentence: str
    detail: str
    action_label: str | None
    action_kind: LimitActionKind
    can_act: bool
    target: str | None
    scope_id: str | None
    period: str | None
    href: str | None
    hold_id: NotRequired[str | None]


class LimitMoneyPeriod(TypedDict):
    period: str
    label: str
    reset_label: str
    cap_usd: float | None
    spent_usd: float | None
    origin: LimitOrigin


class LimitMoneyRow(TypedDict):
    id: str
    target: str
    scope_id: str
    title: str
    subtitle: str
    summary: str
    window_label: str
    behavior: str
    cap_usd: float | None
    spent_usd: float | None
    percent: int | None
    origin: LimitOrigin
    overrides_count: int
    can_edit: bool
    redacted: bool
    supported_periods: list[str]
    periods: list[LimitMoneyPeriod]
    href: str | None


class LimitMoneySection(TypedDict):
    rows: list[LimitMoneyRow]
    count_subscription: bool
    can_toggle_subscription: bool


class LimitPairCap(TypedDict):
    sender: str
    sender_name: str
    receiver: str
    receiver_name: str
    per_day: int
    used_today: int
    can_edit: bool


class LimitPaceWindow(TypedDict):
    window: str
    label: str
    ceiling: int
    default_ceiling: int
    origin: LimitOrigin
    revision: int


class LimitPaceRow(TypedDict):
    id: str
    enforcer_id: str
    title: str
    subtitle: str
    summary: str
    window_label: str
    behavior: LimitBehavior
    behavior_label: str
    can_edit: bool
    target: str | None
    action: NotRequired[str | None]
    scope_id: NotRequired[str | None]
    origin: NotRequired[LimitOrigin]
    windows: NotRequired[list[LimitPaceWindow]]
    pairs: NotRequired[list[LimitPairCap]]


class LimitPaceSection(TypedDict):
    rows: list[LimitPaceRow]


class LimitRunawaySection(TypedDict):
    turns_per_hour: int
    turns_per_day: int
    own_hour: int | None
    own_day: int | None
    team_hour: int
    team_day: int
    origin_hour: LimitOrigin
    origin_day: LimitOrigin
    runs_hour: int | None
    runs_day: int | None
    held: bool
    held_sentence: str | None
    hold_id: NotRequired[str | None]
    revision: int | None
    can_edit: bool
    can_release: bool
    routine_summary: str


class LimitElsewhereLink(TypedDict):
    label: str
    detail: str
    href: str


class LimitsCatalogAnswer(TypedDict):
    scope: LimitScopeRef
    scopes: LimitScopeChoices
    active: list[LimitActiveItem]
    money: LimitMoneySection
    pace: LimitPaceSection
    safety: LimitRunawaySection
    set_elsewhere: list[LimitElsewhereLink]
    person_rule: str


class LimitsReleaseAnswer(TypedDict):
    bot: str
    released: bool
    catalog: LimitsCatalogAnswer
