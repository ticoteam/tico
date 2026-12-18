# pyright: strict
"""The answers of the Rules routes (backend/org_rules.py, stage_rules_api.py, rule_links.py, rule_breaks.py), and
HeldWrite: what any write a company rule held answers (backend/org_rule_check.py)."""

from __future__ import annotations

from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import Field
from typing_extensions import TypeAliasType

from ._base import answer


@answer
class RulesByTeammateRules(TypedDict):
    id: str
    kind: Literal["internal", "external"]
    text: str
    if_broken: Literal["block", "escalate", "warn"] | None
    can_edit: bool


@answer
class RulesByTeammate(TypedDict):
    rules: list[RulesByTeammateRules]
    bots: list[RulesByTeammateBots]
    people: list[RulesByTeammatePeople]


@answer
class RuleViewSource(TypedDict):
    id: str
    name: str
    kind: str | None
    """vendor, customer, government or other"""


@answer
class RuleViewDue(TypedDict):
    id: str
    title: NotRequired[str]
    basis: NotRequired[str]
    due_on: str
    status: str
    repeats: NotRequired[str]
    task_days: NotRequired[int | None]


@answer
class RuleList(TypedDict):
    rules: list[RuleView]
    next_cursor: str | None
    bot: NotRequired[str]
    settings: NotRequired[list[Any]]


@answer
class RuleDropped(TypedDict):
    reason: str
    file_id: str


@answer
class RuleNotAdded(TypedDict):
    rule: None
    dropped: RuleDropped


@answer
class RuleDecidedDue(TypedDict):
    id: str
    rule_id: NotRequired[str]
    title: NotRequired[str]
    basis: NotRequired[str]
    task_id: NotRequired[str | None]
    first_due_on: NotRequired[str]
    repeats: str
    timezone: NotRequired[str]
    owner: NotRequired[str | None]
    routine_id: NotRequired[str | None]
    task_days: NotRequired[int | None]
    ended_on: NotRequired[str | None]
    retired_at: NotRequired[str | None]
    due_on: str
    status: str
    open: NotRequired[int]
    history: NotRequired[list[Any]]


@answer
class RuleDecided(TypedDict):
    rule: RuleView
    due: list[RuleDecidedDue]


@answer
class RuleCountsConstitution(TypedDict):
    id: str
    title: str


@answer
class RuleCounts(TypedDict):
    internal: int
    external: int
    due: int
    suggested: int
    constitution: RuleCountsConstitution | None
    """The company's constitution doc (no body), or null"""


@answer
class RuleHistoryVersions(TypedDict):
    id: str
    created_at: str
    actor: NotRequired[str]


@answer
class RuleHistoryHolds(TypedDict):
    id: str
    state: NotRequired[str]


@answer
class RuleHistory(TypedDict):
    versions: list[RuleHistoryVersions]
    versions_next: str | None
    holds: list[RuleHistoryHolds]
    holds_next: str | None


@answer
class RuleDueListDueRule(TypedDict):
    id: str
    text: str
    kind: NotRequired[str]
    source: NotRequired[dict[str, Any] | None]


@answer
class RuleDueListDue(TypedDict):
    id: str
    rule_id: NotRequired[str]
    title: NotRequired[str]
    basis: NotRequired[str]
    task_id: NotRequired[str | None]
    first_due_on: NotRequired[str]
    repeats: str
    timezone: NotRequired[str]
    owner: NotRequired[str | None]
    routine_id: NotRequired[str | None]
    task_days: NotRequired[int | None]
    ended_on: NotRequired[str | None]
    retired_at: NotRequired[str | None]
    due_on: str
    status: str
    open: NotRequired[int]
    history: NotRequired[list[Any]]
    rule: RuleDueListDueRule
    can_edit: NotRequired[bool]
    can_satisfy: NotRequired[bool]


@answer
class RuleDueList(TypedDict):
    due: list[RuleDueListDue]
    next_cursor: str | None


@answer
class RuleDueRule(TypedDict):
    id: str
    text: str
    kind: NotRequired[str]
    status: NotRequired[str]


@answer
class RuleDueChain(TypedDict):
    id: str
    satisfied: NotRequired[list[Any]]


@answer
class RuleDue(TypedDict):
    """One due date in full: its status, open occurrences and its chain of edits"""

    id: str
    rule_id: NotRequired[str]
    title: NotRequired[str]
    basis: NotRequired[str]
    task_id: NotRequired[str | None]
    first_due_on: NotRequired[str]
    repeats: str
    timezone: NotRequired[str]
    owner: NotRequired[str | None]
    routine_id: NotRequired[str | None]
    task_days: NotRequired[int | None]
    ended_on: NotRequired[str | None]
    retired_at: NotRequired[str | None]
    due_on: str
    status: str
    open: NotRequired[int]
    history: NotRequired[list[Any]]
    rule: RuleDueRule
    can_edit: bool
    can_satisfy: bool
    open_days: list[str]
    """The open occurrences, oldest first, at most 20"""
    replaces: NotRequired[str | None]
    replaced_by: str | None
    """The row an edit started from this one"""
    chain: NotRequired[list[RuleDueChain]]


@answer
class RuleDueSaved(TypedDict):
    """The due date as saved; an edit that started a new row names the row it replaces"""

    id: str
    rule_id: NotRequired[str]
    title: NotRequired[str]
    basis: NotRequired[str]
    task_id: NotRequired[str | None]
    first_due_on: NotRequired[str]
    repeats: str
    timezone: NotRequired[str]
    owner: NotRequired[str | None]
    routine_id: NotRequired[str | None]
    task_days: NotRequired[int | None]
    ended_on: NotRequired[str | None]
    retired_at: NotRequired[str | None]
    due_on: str
    status: str
    open: NotRequired[int]
    history: NotRequired[list[Any]]
    replaces: NotRequired[str | None]


@answer
class RuleDueRemoved(TypedDict):
    id: str
    retired_at: str


@answer
class RuleDueSatisfied(TypedDict):
    due: RuleDueSaved
    satisfied: str
    mark: dict[str, Any]
    state: NotRequired[str]


@answer
class RuleSource(TypedDict):
    id: str
    name: str
    kind: NotRequired[str]


@answer
class RuleSources(TypedDict):
    sources: list[RuleSource]
    next_cursor: str | None


@answer
class RuleSourceSaved(TypedDict):
    source: RuleSource


@answer
class RuleDocumentReadFile(TypedDict):
    id: str
    version: NotRequired[int | None]
    title: NotRequired[str | None]


@answer
class RuleDocumentRead(TypedDict):
    task_id: str
    source: NotRequired[RuleSource]
    file: NotRequired[RuleDocumentReadFile]
    suggested_who: NotRequired[dict[str, Any]]
    truncated: NotRequired[bool]
    screening: NotRequired[str | None]
    existing: bool


@answer
class RuleBreaks(TypedDict):
    tally: RuleBreaksTally
    breaks: list[dict[str, Any]]


@answer
class HeldWriteHeld(TypedDict):
    id: str
    reason: str
    state: str
    can_withdraw: bool
    too_large: NotRequired[bool]
    """The check could not read the whole text"""


# A write a company rule held (org_rule_check.held_answer): nothing was sent. `held` is the hold as its author
# reads it (view_hold) and the reason they were told.
@answer
class HeldWrite(TypedDict):
    held: HeldWriteHeld


@answer
class RuleHold(TypedDict):
    id: str
    state: str
    created_at: NotRequired[str]


@answer
class RuleHolds(TypedDict):
    holds: list[RuleHold]
    next_cursor: str | None


@answer
class RuleGroup(TypedDict):
    key: str
    label: str
    count: int


@answer
class RuleGroupsWakes(TypedDict):
    id: str
    name: str
    enabled: bool


@answer
class RuleGroupsAutomations(TypedDict):
    id: str
    name: str
    enabled: bool


@answer
class RuleGroupsBuiltIn(TypedDict):
    name: str
    what: NotRequired[str]


@answer
class RuleGroups(TypedDict):
    groups: list[RuleGroup]
    wakes: list[RuleGroupsWakes]
    automations: list[RuleGroupsAutomations]
    built_in: list[RuleGroupsBuiltIn]


@answer
class StageRuleView(TypedDict):
    id: str
    name: str
    pipeline_id: str
    pipeline_name: NotRequired[str]
    stages: list[str]
    stage_names: NotRequired[list[str]]
    scope: Literal["stage", "pipeline", "company"]
    event: str
    events: NotRequired[list[str]]
    timer: NotRequired[dict[str, Any] | None]
    cond: NotRequired[dict[str, Any] | None]
    jev: NotRequired[str | None]
    then: str
    then_params: NotRequired[dict[str, Any] | None]
    reason: NotRequired[str | None]
    status: str
    revision: int
    created_by: NotRequired[str]
    updated_at: NotRequired[str]
    can_edit: bool
    not_acting: NotRequired[str | None]
    suggests: NotRequired[str | None]


@answer
class StagePreviewAnswerItemsWatchResults(TypedDict):
    rule_id: str
    name: str
    do: str
    result: Literal["fires", "quiet", "unsure", "unavailable"]
    reason: str | None
    free: bool


@answer
class StagePreviewAnswerItems(TypedDict):
    task_id: str
    title: str
    status: str
    current_stage_id: str | None
    gates_met: bool | None
    skip_result: Literal["skips", "runs", "vetoed"] | None
    skip_reason: str | None
    veto_reason: str | None
    previous_skip_result: Literal["skips", "runs", "vetoed"] | None
    exit_result: Literal["ready", "not_yet"] | None
    exit_reason: str | None
    failed_parts: list[str]
    previous_exit_result: Literal["ready", "not_yet"] | None
    watch_results: list[StagePreviewAnswerItemsWatchResults]


@answer
class StagePreviewAnswerOpenImpactEvaluated(TypedDict):
    tasks: int
    skips: int
    runs: int
    vetoed: int
    ready: int
    not_yet: int


@answer
class StagePreviewAnswerOpenImpact(TypedDict):
    open_tasks_in_stage: int
    could_leave_now: int
    open_tasks_before_stage: int
    could_skip_now: int
    evaluated: StagePreviewAnswerOpenImpactEvaluated


@answer
class StagePreviewAnswer(TypedDict):
    pipeline_id: str
    stage_id: str
    items: list[StagePreviewAnswerItems]
    open_impact: StagePreviewAnswerOpenImpact
    truncated_or_capped: bool
    notices: list[str]


@answer
class StageRuleList(TypedDict):
    items: list[StageRuleView]
    built_in: list[RuleGroupsBuiltIn]
    may_add: bool
    may_suggest: bool


@answer
class BotRulesSettings(TypedDict):
    text: str
    source: str
    edit: NotRequired[dict[str, Any] | None]
    """Where it is changed"""


@answer
class BotRulesInternal(TypedDict):
    rules: list[RuleView]
    next_cursor: str | None


@answer
class BotRulesExternal(TypedDict):
    rules: list[RuleView]
    next_cursor: str | None


# backend/org_rules.py bot_rules: a bot's Rules tab, its settings as sentences, then each kind's page of rules.
@answer
class BotRules(TypedDict):
    bot: str
    settings: list[BotRulesSettings]
    internal: BotRulesInternal
    external: BotRulesExternal


@answer
class RuleLinkCounts(TypedDict):
    passed: int
    refused: int
    held: int
    unchecked: int


# backend/rule_links.py listing: every way out, its mode, and its checked writes over `days` (null where it is
# not covered).
@answer
class RuleLink(TypedDict):
    id: str
    name: str
    mode: Literal["enforced", "informed", "not_covered"]
    counts: RuleLinkCounts | None


@answer
class RuleLinkList(TypedDict):
    links: list[RuleLink]
    days: int


RulesByTeammateBots = answer(
    TypedDict(
        "RulesByTeammateBots",
        {
            "slug": str,
            "who": list[str],
            "with": list[str],
        },
    )
)


RulesByTeammatePeople = answer(
    TypedDict(
        "RulesByTeammatePeople",
        {
            "id": str,
            "who": list[str],
            "with": list[str],
        },
    )
)


RuleView = answer(
    TypedDict(
        "RuleView",
        {
            "id": str,
            "kind": Literal["internal", "external"],
            "text": str,
            "description": NotRequired[str | None],
            "who": NotRequired[dict[str, Any] | None],
            "with": NotRequired[dict[str, Any] | None],
            "source": NotRequired[RuleViewSource | None],
            "if_broken": NotRequired[Literal["block", "escalate", "warn"] | None],
            "reviewer": NotRequired[dict[str, Any] | None],
            "exact_check": NotRequired[dict[str, Any] | None],
            "status": str,
            "suggested_by": NotRequired[str | None],
            "decided_by": NotRequired[str | None],
            "decided_at": NotRequired[str | None],
            "version": int,
            "created_at": NotRequired[str],
            "updated_at": NotRequired[str],
            "due": list[RuleViewDue],
            "due_more": int,
            "can_edit": bool,
            "cite": NotRequired[
                Annotated[
                    dict[str, Any], Field(description="The part of a document it rests on; quote only where readable")
                ]
            ],
        },
    )
)


RuleAdded = TypeAliasType(
    "RuleAdded",
    Annotated[
        RuleView | RuleNotAdded,
        Field(description="The rule as added; or, when its quote is not in its file, no rule and why it was dropped"),
    ],
)


RuleBreaksTally = answer(
    TypedDict(
        "RuleBreaksTally",
        {
            "breaks": int,
            "block": int,
            "pass": int,
            "open": int,
        },
    )
)
