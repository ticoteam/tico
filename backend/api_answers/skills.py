# pyright: strict
"""The answers of the Skills routes (backend/skills.py, backend/skill_usage.py)."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict


from ._base import answer


@answer
class SkillActor(TypedDict):
    type: Literal["Bot", "Human"]
    id: str
    name: str | None


@answer
class SkillFileText(TypedDict):
    path: str
    content: str


@answer
class SkillVersion(TypedDict):
    number: int
    sha256: str
    description: str
    approved_at: str
    approved_by_id: str | None
    files: NotRequired[list[SkillFileText]]


@answer
class SkillVersionFiles(TypedDict):
    number: int
    sha256: str
    description: str
    approved_at: str
    approved_by_id: str | None
    files: list[SkillFileText]


# The list's latest version: only its number, hash and when it was approved (skills._directory_details).
@answer
class SkillLatest(TypedDict):
    number: int
    sha256: str
    approved_at: str


# skills_list: the directory's rows, then each skill Tico ships that the directory does not have (no id).
@answer
class SkillRow(TypedDict):
    id: str | None
    name: str
    description: str
    function: str | None
    source: Literal["directory", "tico"]
    """`directory`: the company's skills directory; `tico`: only a role Tico ships has it"""
    from_tico: bool
    latest: SkillLatest | None
    installs_count: int
    on_count: int
    on: list[SkillActor]


@answer
class SkillListFunctions(TypedDict):
    function: str
    count: int


@answer
class SkillList(TypedDict):
    skills: list[SkillRow]
    functions: list[SkillListFunctions]


@answer
class SkillProposalSource(TypedDict):
    kind: NotRequired[Literal["bot", "person", "url"]]
    repo_path: NotRequired[str]
    url: NotRequired[str]


@answer
class SkillProposalProposedBy(TypedDict):
    type: Literal["Bot", "Human"]
    id: str


# skills._proposal_view. A not_screened proposal says why and what to do (screen_reason, screen_action).
@answer
class SkillProposal(TypedDict):
    id: str
    name: str
    status: Literal["pending", "approved", "declined", "withdrawn"]
    screen_status: Literal["pending", "screened", "not_screened"]
    screen_reason: str | None
    screen_action: str | None
    screen_failures: int
    judge_call_id: str | None
    sha256: str
    description: str
    note: str
    source: SkillProposalSource
    base_version: int | None
    version: int | None
    proposed_by: SkillProposalProposedBy
    task_id: str | None
    decided_by_id: str | None
    decided_at: str | None
    decline_reason: str | None
    created_at: str
    updated_at: str


@answer
class SkillProposals(TypedDict):
    proposals: list[SkillProposal]


# propose, decline, withdraw and rescreen answer the proposal as it is now.
@answer
class SkillProposalResult(TypedDict):
    proposal: SkillProposal


@answer
class SkillApproved(TypedDict):
    proposal: SkillProposal
    version: SkillLatest


# skills._screening_view: a not_screened row has a reason and no verdict, risk or summary.
@answer
class SkillScreening(TypedDict):
    id: str
    sha256: str
    base_version_id: str | None
    question_set: str
    status: Literal["screened", "not_screened"]
    reason: str | None
    verdict: str | None
    risk: str | None
    summary: str | None
    findings: list[Any]
    patterns: list[Any]
    judge_call_id: str | None
    created_at: str


# skill_proposal: `diff_latest` only when the skill moved on since the version it was based on (`stale`).
@answer
class SkillProposalDetail(TypedDict):
    proposal: SkillProposal
    files: list[SkillFileText]
    diff: str
    diff_latest: NotRequired[str]
    stale: bool
    screening: SkillScreening | None


@answer
class SkillInstallViewDesired(TypedDict):
    number: int
    sha256: str


@answer
class SkillInstallViewStaged(TypedDict):
    sha256: str
    staged_at: str
    source: str | None


# skills._install_view: `desired` is null while the skill has no version to give; `staged` until the target
# reports it has one.
@answer
class SkillInstallView(TypedDict):
    id: str
    name: str
    version_policy: Literal["latest", "pinned"]
    pinned_version: int | None
    target: SkillActor
    desired: SkillInstallViewDesired | None
    staged: SkillInstallViewStaged | None
    created_at: str
    updated_at: str


@answer
class SkillShippedRoles(TypedDict):
    template: str
    name: str


# skills._shipped_view: the roles that ship it and the bots made from them the caller may see; its files only
# when the directory has no version of it.
@answer
class SkillShipped(TypedDict):
    roles: list[SkillShippedRoles]
    bots: list[SkillActor]
    bots_count: int
    files: NotRequired[list[SkillFileText]]


@answer
class SkillDetailSkill(TypedDict):
    id: str | None
    name: str
    description: str
    function: str | None
    source: Literal["directory", "tico"]
    """`directory`: the company's skills directory; `tico`: only a role Tico ships has it"""
    from_tico: bool
    latest: SkillVersion | None


@answer
class SkillDetail(TypedDict):
    skill: SkillDetailSkill
    versions: list[SkillVersion]
    installs: list[SkillInstallView]
    shipped: NotRequired[SkillShipped]


# getSkillVersion reads a version with its files.
@answer
class SkillVersionResult(TypedDict):
    skill: str
    version: SkillVersionFiles


@answer
class SkillUninstalled(TypedDict):
    id: str
    deleted: bool


@answer
class SkillInstallTargetsMe(TypedDict):
    type: Literal["Bot", "Human"]
    id: str


@answer
class SkillInstallTargetsBots(TypedDict):
    id: str
    name: str


@answer
class SkillInstallTargetsPeople(TypedDict):
    id: str
    name: str


@answer
class SkillInstallTargetsTeamsTargets(TypedDict):
    target_type: Literal["Bot", "Human"]
    target_id: str


@answer
class SkillInstallTargetsTeams(TypedDict):
    id: str
    name: str
    targets: list[SkillInstallTargetsTeamsTargets]


# skill_usage.targets: who the caller may install for.
@answer
class SkillInstallTargets(TypedDict):
    admin: bool
    me: SkillInstallTargetsMe
    bots: list[SkillInstallTargetsBots]
    people: list[SkillInstallTargetsPeople]
    teams: list[SkillInstallTargetsTeams]


@answer
class SkillUsageOverviewSkillsByTrigger(TypedDict):
    model: int
    person: int
    nested: int


@answer
class SkillUsageOverviewSkillsTop(TypedDict):
    type: Literal["Bot", "Human"]
    id: str
    name: str
    uses: int


@answer
class SkillUsageOverviewSkills(TypedDict):
    name: str
    uses: int
    by_trigger: SkillUsageOverviewSkillsByTrigger | None
    people: int | None
    bots: int
    last_used_at: str | None
    top: list[SkillUsageOverviewSkillsTop]


@answer
class SkillUsageOverviewPopularElsewhere(TypedDict):
    name: str
    uses: int
    bots_count: int
    bots: list[SkillUsageOverviewSkillsTop]


# skill_usage.overview: per skill; a skill Tico ships has no trigger or people counts (null, unknown).
@answer
class SkillUsageOverview(TypedDict):
    days: int
    admin: bool
    skills: list[SkillUsageOverviewSkills]
    popular_elsewhere: list[SkillUsageOverviewPopularElsewhere] | None
    """Admins only: the skills bots use most that the directory does not have"""


@answer
class SkillUsageDetailTotals(TypedDict):
    uses: int
    by_trigger: SkillUsageOverviewSkillsByTrigger | None
    people: int | None
    bots: int
    last_used_at: str | None


@answer
class SkillUsageDetailActors(TypedDict):
    type: Literal["Bot", "Human"]
    id: str
    name: str
    uses: int
    by_trigger: SkillUsageOverviewSkillsByTrigger | None
    last_used_at: str | None


@answer
class SkillUsageDetailRecent(TypedDict):
    actor: SkillActor
    requested_by: SkillActor | None
    trigger: str
    source: str
    used_at: str
    task_id: str | None
    thread_id: str | None


@answer
class SkillUsageDetailInstalls(TypedDict):
    id: str
    target: SkillActor
    uses_30d: int
    coverage: Literal["used", "unused", "unknown"]
    pinned_version: int | None
    removable: bool


# skill_usage.detail, or shipped_detail (`source: tico`, no single uses and no installs) for a skill Tico ships
# that the directory does not have.
@answer
class SkillUsageDetail(TypedDict):
    skill: str
    source: NotRequired[Literal["tico"]]
    days: int
    admin: bool
    totals: SkillUsageDetailTotals
    actors: list[SkillUsageDetailActors]
    recent: list[SkillUsageDetailRecent]
    installs: list[SkillUsageDetailInstalls]
