# pyright: strict
"""The answers of the Bots routes (backend/people_routes.py, bot_settings_routes.py, bot_tools.py, profiles.py,
turn_budgets.py and the other bot pages' routes)."""

from __future__ import annotations

from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import Field
from typing_extensions import TypeAliasType

from ._base import answer, hand_written


@hand_written
class Access(TypedDict):
    """A stand-in: backend/api_schemas/team_chart.py declares Access by hand."""


@hand_written
class Audience(TypedDict):
    """A stand-in: backend/api_schemas/team_chart.py declares Audience by hand."""


@answer
class TaskFlow(TypedDict):
    going: int
    waiting: int


# What a bot's tasks run on (backend/task_models.py stored): an empty model is the bot's own model.
@answer
class TaskModelSetting(TypedDict):
    harness: str
    """Empty without a model, or for the model's own"""
    model: str
    """Empty: the bot's own model runs its tasks"""
    reasoning_effort: str
    runtime: str
    """Empty without a model"""
    compact_at: int | None
    """Where a task's conversation compacts, in tokens; null is the model's default"""


@answer
class ModelReadinessComputer(TypedDict):
    id: str
    label: str | None


# Whether a bot's computer can run a runtime and model now (backend/readiness.py can_run, task_models.readiness).
@answer
class ModelReadiness(TypedDict):
    can_run: bool | None
    """null: not known yet (offline, no report)"""
    applicable: bool
    """false for a bot an external agent runs"""
    computer: ModelReadinessComputer | None
    runtime: str | None
    online: NotRequired[bool]
    bot_ready: NotRequired[bool]
    bot_problems: NotRequired[list[str]]
    reported: NotRequired[bool]
    """The computer reports this runtime and model for the bot"""
    problem: NotRequired[str]
    """Why it cannot run, or cannot be told yet"""
    fix: NotRequired[str]
    """With can_run false: what a person does"""
    link: NotRequired[str]
    """With can_run false: where they do it"""
    sign_in: NotRequired[bool]
    """The model has no working sign-in on this computer"""
    until: NotRequired[str]
    """When the provider's hold on its payer ends"""
    warning: NotRequired[str]
    """A sign-in that works now but needs attention"""
    gateway: NotRequired[str]
    """Its turns run on the Tico Gateway until it is signed in"""


@answer
class BotTaskModelSaved(TypedDict):
    bot: str
    """The bot's id"""
    task_model: TaskModelSetting | None
    """What its tasks run on now; null: the same as the bot"""
    revision: int
    """The bot's configuration revision after the save"""
    readiness: ModelReadiness | None
    """With a task model: whether the bot's computer can run it now (its tasks run on the bot's own model until it can); else null"""
    warning: str
    """Plain words for a cheaper task model on a bot that sends, spends, publishes or writes; it saved all the same. Empty otherwise"""


@answer
class BotOwner(TypedDict):
    id: str
    name: str
    email: str
    photo: NotRequired[str]
    photo_url: NotRequired[str]


@answer
class BotOwnerBot(TypedDict):
    id: str
    name: str


@answer
class Bot(TypedDict):
    id: NotRequired[str]
    """The bot's stable id (its slug for a bot made before ids, else a UUIDv7); the slug is a renameable label. Absent on a bot the caller may only see: match that one by its slug"""
    slug: str
    display_name: str
    state: Literal["active", "paused", "planned", "quarantined", "archived"]
    online: NotRequired[bool]
    queued: NotRequired[int]
    description: NotRequired[str]
    folder: NotRequired[str]
    """Its checkout's folder on a computer; clients find its files by this, never by its slug."""
    reports_to: NotRequired[str | None]
    team: NotRequired[str | None]
    owner_id: NotRequired[str | None]
    owners: list[BotOwner]
    """The people it works for (its primary users)"""
    bot_owners: NotRequired[list[BotOwnerBot]]
    """Its creator and co-owners, who may manage it"""
    created_at: NotRequired[str | None]
    last_turn_at: NotRequired[str | None]
    revision: NotRequired[int | None]
    """Its settings' revision; null with none saved"""
    model: NotRequired[str]
    runtime: NotRequired[str]
    host: NotRequired[str]
    effort: NotRequired[str | None]
    harness: NotRequired[str]
    repo: NotRequired[str]
    repo_url: NotRequired[str]
    private_tasks_default: NotRequired[bool]
    template: NotRequired[str]
    template_version: NotRequired[str]
    update_subscriptions: NotRequired[list[str]]
    shared: NotRequired[bool]
    shared_from: NotRequired[str]
    """The bot this one is a shared copy of, else empty"""
    session: NotRequired[dict[str, Any] | None]
    """On a shared copy: the original's session settings"""
    fallback: NotRequired[dict[str, Any] | None]
    """On a shared copy: the original's fallback"""
    temp: NotRequired[bool]
    output_style: NotRequired[Literal["Concise", "Explanatory", "Learning", "Proactive"] | None]
    verbosity: NotRequired[Literal["low", "medium", "high"] | None]
    task_model_warning: NotRequired[str]
    manages_reports: NotRequired[bool]
    wake: NotRequired[dict[str, Any]]
    """Its waits (backend/wake_presets.py waits)"""
    profile: NotRequired[dict[str, Any]]
    """Its profile and the values it runs on (backend/profiles.py)"""
    thread_mode: NotRequired[str]
    draining: NotRequired[bool]
    claim_scoped: NotRequired[bool]
    """Its claims are limited to one task"""
    claim_task: NotRequired[str | None]
    """That task, when the caller may read it"""
    assignment: NotRequired[dict[str, Any] | None]
    """The computer it is on, or null"""
    notes: NotRequired[int]
    agent: NotRequired[dict[str, Any] | None]
    """An external agent's presence, or null"""
    goal_active: NotRequired[bool]
    status: NotRequired[dict[str, Any] | None]
    turns_at_once: NotRequired[int | None]
    task_model: NotRequired[TaskModelSetting | None]
    """On a bot whose configuration the caller may read: what its tasks run on; null is the same as the bot"""
    compact_at: NotRequired[int | None]
    """On a bot whose configuration the caller may read: where its conversation compacts, in tokens (its saved size, else its model's default)"""
    task_flow: NotRequired[TaskFlow]
    access: Access
    onboarding_state: NotRequired[str]
    stage: NotRequired[Literal["onboarding", "active"]]
    """Onboarding (learns only: no tasks, routines or sends) until a person above it marks onboarding complete, then active"""
    can_complete_onboarding: NotRequired[bool]
    """While onboarding: whether the caller may mark its onboarding complete"""
    onboarding_ready: NotRequired[dict[str, Any] | None]
    """While onboarding: the bot's "I'm ready" ({at, summary}), or null"""


@answer
class BotDetailRoutines(TypedDict):
    id: NotRequired[str]
    name: NotRequired[str]
    on: NotRequired[bool]


@answer
class BotDetailCantRunTask(TypedDict):
    id: NotRequired[str]
    title: NotRequired[str]


@answer
class BotDetailCantRunAsk(TypedDict):
    kind: NotRequired[Literal["ok"]]
    mine: NotRequired[bool]
    line: NotRequired[str]


@answer
class BotDetailCantRun(TypedDict):
    cause: NotRequired[str]
    fix: NotRequired[
        Literal[
            "resume",
            "release_quarantine",
            "finish_setup",
            "assign_computer",
            "release_hold",
            "resume_company",
            "unlock_cloud",
            "add_credit",
            "open_computers",
            "open_ask",
        ]
        | None
    ]
    task: NotRequired[BotDetailCantRunTask]
    """The task a planned bot is being made on, for a caller who may open it"""
    ask: NotRequired[BotDetailCantRunAsk]
    """The ask on that task the bot waits on: whether it is the caller's, and its words for a caller who may open the task"""


@answer
class BotDetailWaitFix(TypedDict):
    label: NotRequired[str]
    href: NotRequired[str | None]
    post: NotRequired[str]


@answer
class BotDetailWait(TypedDict):
    detail: NotRequired[str]
    code: NotRequired[str]
    fix: NotRequired[BotDetailWaitFix | None]
    until: NotRequired[str | None]


@answer
class BotDetail(TypedDict):
    id: NotRequired[str]
    """The bot's stable id (its slug for a bot made before ids, else a UUIDv7); the slug is a renameable label"""
    slug: str
    display_name: str
    description: NotRequired[str]
    state: str
    online: NotRequired[bool]
    queued: NotRequired[int]
    status: NotRequired[dict[str, Any] | None]
    reports_to: NotRequired[str | None]
    reports_to_name: NotRequired[str]
    owner_id: NotRequired[str | None]
    owner_name: NotRequired[str]
    team: NotRequired[str | None]
    owners: list[Any]
    goals: NotRequired[str]
    turns_at_once: NotRequired[int | None]
    revision: NotRequired[int | None]
    """Its settings' revision (null with none saved): a definition write sends it back"""
    compact_at: NotRequired[int | None]
    """For a caller who can read it: where its conversation compacts, in tokens"""
    task_flow: NotRequired[TaskFlow]
    routines: NotRequired[list[BotDetailRoutines]]
    """For a caller who can read it: the bot's routines (its automations, the first 20) and whether each is on now"""
    cant_run: NotRequired[BotDetailCantRun | None]
    """For a caller who can read it: why the bot can't run (a sentence) and the one fix, or null while it can run. A bot being made on a task names it (`task`) and the ask it waits on (`ask`); `open_ask` opens that ask on its task"""
    wait: NotRequired[BotDetailWait | None]
    """For a caller who can read it: what stops the bot's queued work, in the words its chat says (backend/wait_reasons.py), with the claim's `code`, the one fix (a page to open, or `post` for an action such as Wake now) and, at a usage limit, `until` its reset. Null when it has no queued work or nothing stops it. The plan and the computer holding its work are named only to a caller who may change the bot"""
    access: Access
    onboarding_state: NotRequired[str]
    template: NotRequired[str]
    template_version: NotRequired[str]
    stage: NotRequired[Literal["onboarding", "active"]]
    """Onboarding (learns only: no tasks, routines or sends) until a person above it marks onboarding complete, then active"""
    can_complete_onboarding: NotRequired[bool]
    """While onboarding: whether the caller may mark its onboarding complete"""
    onboarding_ready: NotRequired[dict[str, Any] | None]
    """While onboarding: the bot's "I'm ready" ({at, summary}), or null"""


@answer
class BotAccessViewTeams(TypedDict):
    id: str
    name: str


@answer
class BotAccessView(TypedDict):
    bot: str
    see: Audience
    read: Audience
    write: Audience
    revision: int
    you: NotRequired[Access]
    teams: NotRequired[list[BotAccessViewTeams]]
    """On a read: the teams an Access editor may name (the ones the caller may see)"""


@answer
class BotInstructions(TypedDict):
    bot: str
    content: str
    published: bool
    updated_at: str | None
    source: str


@answer
class BotOnboarded(TypedDict):
    bot: str
    onboarding_state: str
    stage: NotRequired[str]
    changed: bool
    ready: NotRequired[dict[str, Any] | None]
    """The bot's own call: its "I'm ready" ({at, summary})"""
    routine: NotRequired[str | None]
    """The first of the template's routines this call turned on (one a person turned off stays off); null when it turned none on"""


@answer
class BotTool(TypedDict):
    id: str
    service: str
    name: str
    logo_key: str | None
    identity: str
    can: list[str]
    scope: dict[str, Any]
    """Service-specific fields, a string or a list of strings each: database, channels, project, mailbox, sites, repo, page, effort ... (any short lowercase name)"""
    note: str
    status: Literal["ready", "problem", "unknown", "pending"]
    env: NotRequired[str]
    """The environment variable's name, never its value"""
    detail: NotRequired[str]
    """One sentence on what the tool is or how it was checked"""
    problem: NotRequired[str]
    """Why status is `problem`, in words a person can act on"""
    url: NotRequired[str]
    """Where the tool opens, when it has an address (the repository)"""
    pending: NotRequired[Literal["add", "remove", "update"]]
    """A request Agent Ops has not finished: `add` on a tool that is not on the bot yet (status `pending`), `remove` on a declared one being taken out, `update` on one whose can, scope or note is being changed"""
    task_id: NotRequired[str]
    """The Agent Ops task carrying the request"""
    granted: NotRequired[dict[str, Any]]
    """The bot can use this tool through a grant in Tools: `level` (read or read_write), `kind` (api, mcp, website, or key for a key on no tool), `href` (where it opens in Tools), `tool_id`, and `default` true when it reads the tool because Everyone can read, with no grant of its own. A tool both declared in bot.yaml and granted is one row with this set"""
    kind: NotRequired[Literal["mcp"]]
    """`mcp` when the tool is a remote MCP server (see `mcp`)"""
    choose: NotRequired[list[str]]
    """Several tools anyone can read give this variable (`env`), so the bot gets none of them until a person grants one: their ids. Shown to the bot, its managers and credential admins"""
    mcp: NotRequired[dict[str, Any]]
    """A remote MCP server: `host` (its URL's host), `transport` (http or sse) and `status` from the runner's cheap check (reachable, auth_failed, unreachable, unchecked). Never the headers"""


@answer
class BotToolRegistered(TypedDict):
    tool: BotTool
    task_id: str | None
    yaml: str
    credentials: str
    granted: bool
    """The bot already holds this tool through a grant in Tools: no entry is needed, so no task was opened (`task_id` null) and `tool` is the granted row"""


@answer
class BotToolUpdated(TypedDict):
    task_id: str
    yaml: NotRequired[str]
    credentials: NotRequired[str]
    update: NotRequired[bool]
    tool: NotRequired[str]


@answer
class BotToolRemoval(TypedDict):
    task_id: NotRequired[str]
    canceled: NotRequired[bool]
    removal: NotRequired[bool]
    tool: NotRequired[str]
    detail: NotRequired[str]


@answer
class BotTools(TypedDict):
    bot: str
    tools: list[BotTool]
    computer: str | None
    online: bool
    reported_at: str | None


@answer
class Recent(TypedDict):
    actor: str
    since: str
    bots: list[Any]


@answer
class BotBrowserExitViewBrowserExit(TypedDict):
    runner_id: NotRequired[str]
    name: NotRequired[str]


@answer
class BotBrowserExitViewChoices(TypedDict):
    runner_id: str
    label: str
    owner_id: str


@answer
class BotBrowserExitView(TypedDict):
    browser_exit: BotBrowserExitViewBrowserExit | None
    choices: NotRequired[list[BotBrowserExitViewChoices]]
    may_change: NotRequired[bool]


# Failed-run back-off and run budgets (backend/run_failures.py, backend/turn_budgets.py).
@answer
class BotBudgetState(TypedDict):
    bot: str
    turns_per_hour: int
    turns_per_day: int
    own: dict[str, Any]
    team: dict[str, Any]
    runs: dict[str, Any]
    held: dict[str, Any] | None
    run_hold: dict[str, Any] | None
    revision: int
    released: bool


@answer
class BotReleased(TypedDict):
    bot: str
    released: dict[str, Any]


@answer
class TeamBudgetState(TypedDict):
    turns_per_hour: int
    turns_per_day: int
    defaults: dict[str, Any]


# Bot profiles (backend/profiles.py).
@answer
class ProfileChoice(TypedDict):
    name: str
    label: str
    description: str
    digest_hour: int | None
    pulls: str
    sweeps: bool
    takes: str
    rules: list[dict[str, Any]]


@answer
class ProfileChoices(TypedDict):
    profiles: list[ProfileChoice]


@answer
class BotProfileState(TypedDict):
    bot: str
    profile: dict[str, Any]
    wake: dict[str, Any]
    rules: int
    revision: int


@answer
class BotDreamViewDreamQuestions(TypedDict):
    task_id: str
    message_id: str
    """The bot's comment on the task's chat that @mentions its requester"""
    text: str
    mine: bool
    """The question is put to the caller, who answers it with a reply on the task's chat"""


@answer
class BotDreamViewDream(TypedDict):
    task: str
    status: str
    state: Literal["starting", "dreaming", "asking", "done", "stopped"]
    questions: BotDreamViewDreamQuestions | None
    summary: str | None
    doing: str | None
    """While dreaming: the bot's one line on what it is doing now (the task note)"""
    closed_at: str | None
    started_at: str
    auto: bool
    """Started by the nightly run (Auto dream), not by a person"""
    reason: str | None
    """An auto dream's reason: the first line of its body"""


@answer
class BotDreamView(TypedDict):
    dream: BotDreamViewDream | None


@answer
class SlackMessage(TypedDict):
    event_id: str
    channel: str
    thread_ts: str
    ts: str
    author: str
    text: str
    """Empty for a deleted message"""
    deleted: bool
    edited: bool
    state: str
    reason: str | None
    url: str
    """The message in Slack: its permalink, or Slack's channel redirect"""


@answer
class SlackThread(TypedDict):
    channel: str
    thread_ts: str
    messages: list[SlackMessage]


@answer
class SlackPass(TypedDict):
    id: str
    created_at: str
    count: int
    skipped: int
    messages: list[SlackMessage]


@answer
class BotSidebarWidgets(TypedDict):
    id: str
    """A built-in (updates, tasks, files, tools) or a pinned page (page:<file id>), whose content GET /api/v2/places/bot:<bot> gives the caller"""
    hidden: bool
    height: int | None
    """The most it grows to, in pixels; null is its natural height"""


@answer
class BotSidebarTabsConditions(TypedDict):
    field: str
    value: int | str | list[str]


@answer
class BotSidebarTabs(TypedDict):
    key: Literal["needs", "active", "blocked", "others"]
    builtin: NotRequired[Literal["needs", "active", "blocked", "done"] | None]
    name: str
    show_count: bool
    conditions: NotRequired[list[BotSidebarTabsConditions]]


@answer
class BotSidebar(TypedDict):
    bot: str
    widgets: list[BotSidebarWidgets]
    tabs: list[BotSidebarTabs]
    saved: bool
    personal: bool
    """The Assistant's: each person keeps their own"""
    can_edit: bool
    updated_at: str | None
    updated_by: str | None


@answer
class BotPauseStatePausedBy(TypedDict):
    name: NotRequired[str]
    at: NotRequired[str]


# backend/bot_settings_routes.py bot_pause_state: the pause banner, without billing amounts.
@answer
class BotPauseState(TypedDict):
    state: str
    revision: int | None
    """Its settings' revision (null with none saved): a pause or resume sends it back"""
    can_control: bool
    owner_id: NotRequired[str]
    """Its operator's name (or id) for the banner"""
    paused_by: NotRequired[BotPauseStatePausedBy | None]
    """The person who paused it and when, or null"""
    open_tasks: int
    company_paused: bool


@answer
class ModelChoiceTier(TypedDict):
    level: str | None
    fast: bool
    version: str
    auto: bool


# backend/people_routes.py models: the model catalog (providers.MODEL_CATALOG with harnesses attached) and the
# harnesses (harnesses.HARNESS_CATALOG).
@answer
class ModelChoice(TypedDict):
    id: str
    label: str
    runtime: NotRequired[str]
    provider: NotRequired[str]
    context_tokens: NotRequired[int]
    efforts: NotRequired[list[str]]
    default_effort: NotRequired[str]
    deprecated: NotRequired[bool]
    recommended: NotRequired[bool]
    harnesses: NotRequired[list[str]]
    compact_default: NotRequired[int | None]
    maker: NotRequired[str]
    description: NotRequired[str]
    meeting: NotRequired[bool]
    """Meetings may reply on it"""
    codex_min_version: NotRequired[str]
    """A Codex model's oldest Codex release that runs it"""
    tier: NotRequired[ModelChoiceTier]
    """A Tico Gateway tier's version: its level (gateway.levels), fast or not"""


@answer
class ModelHarnessCapabilities(TypedDict):
    api_key_check: NotRequired[bool]
    api_key_in_turn: NotRequired[bool]
    api_key_login: NotRequired[bool]
    browser_sign_in: NotRequired[bool]
    compaction: NotRequired[bool]
    compaction_events: NotRequired[bool]
    goal_runs_across_turns: NotRequired[bool]
    isolated_user: NotRequired[bool]
    own_compaction: NotRequired[bool]
    own_config_home: NotRequired[bool]
    paste_code: NotRequired[bool]
    persistent_session: NotRequired[bool]
    readiness: NotRequired[bool]
    repo_commands: NotRequired[bool]
    repo_permission_lint: NotRequired[bool]
    resume_after_interrupt: NotRequired[bool]
    serial_cold_start: NotRequired[bool]
    sign_out: NotRequired[bool]
    skill_events: NotRequired[bool]
    steer: NotRequired[bool]
    subscription_connect: NotRequired[bool]
    subscription_profiles: NotRequired[bool]
    tool_events: NotRequired[bool]
    voice_session: NotRequired[bool]
    account: NotRequired[str]
    api_keys: NotRequired[str]
    container_login: NotRequired[str]
    mcp_unsupported: NotRequired[str]
    model_list: NotRequired[str]
    profile_home: NotRequired[str]
    resume_command: NotRequired[str]
    sign_in_status: NotRequired[str]
    subscription_marker: NotRequired[str]
    terminal_login: NotRequired[str]
    voice_session_runner: NotRequired[str]
    weekly_usage: NotRequired[str]
    api_key_env: NotRequired[list[str]]
    mcp_transports: NotRequired[list[str]]
    profile_home_overrides: NotRequired[list[str]]
    switch_unavailable_on: NotRequired[list[str]]


@answer
class ModelHarness(TypedDict):
    id: str
    label: NotRequired[str]
    name: str
    runtime: NotRequired[str]
    offered: NotRequired[bool]
    external: NotRequired[bool]
    capabilities: NotRequired[ModelHarnessCapabilities]
    """What the harness can do (backend/harnesses.py): each set only where it applies"""


@answer
class ModelChoicesGatewayLevels(TypedDict):
    id: str
    name: str


@answer
class ModelChoicesGatewayTiersVersionsPrice(TypedDict):
    input: NotRequired[float]
    output: NotRequired[float]
    cached_input: NotRequired[float]


@answer
class ModelChoicesGatewayTiersVersions(TypedDict):
    version: str
    id: str
    model: str
    price: ModelChoicesGatewayTiersVersionsPrice
    context: NotRequired[int]


@answer
class ModelChoicesGatewayTiers(TypedDict):
    name: str
    level: str
    fast: bool
    current: str
    versions: list[ModelChoicesGatewayTiersVersions]


@answer
class ModelChoicesGateway(TypedDict):
    as_of: str
    levels: list[ModelChoicesGatewayLevels]
    tiers: dict[str, ModelChoicesGatewayTiers]
    """Each Tico Gateway tier by id"""


@answer
class ModelChoicesDefault(TypedDict):
    runtime: NotRequired[str | None]
    model: NotRequired[str | None]


@answer
class ModelChoices(TypedDict):
    models: list[ModelChoice]
    harnesses: list[ModelHarness]
    gateway: NotRequired[ModelChoicesGateway]
    enabled_providers: list[str]
    default: ModelChoicesDefault


BotList = TypeAliasType(
    "BotList",
    Annotated[
        list[Bot],
        Field(
            description="Each bot as Bot; with ?fields=, each row holds only the named fields it has, none required. A bot the caller may only see has its profile fields only (id, slug, names, team, owners, access, stage)"
        ),
    ],
)
